#!/usr/bin/env python3
"""Explicit monitoring state operations. Standard library only; Python 3.9+."""
import argparse
import configparser
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import ssl
import tempfile
import urllib.parse
import urllib.request
from migration_assistant import Failure, dump

MODES = ('silences-export', 'silences-restore', 'tsdb-export', 'tsdb-restore',
         'grafana-discover', 'grafana-backup', 'grafana-restore')


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for part in iter(lambda: f.read(1024 * 1024), b''):
            h.update(part)
    return h.hexdigest()


def files(root):
    if root.is_symlink() or not root.is_dir():
        raise Failure('Expected a real directory')
    result = []
    for p in root.rglob('*'):
        if p.is_symlink() or not (p.is_file() or p.is_dir()):
            raise Failure('Links and special files are not accepted')
        if p.is_file():
            result.append(p)
    return result


def seal(root, kind, metadata):
    dump(root / 'manifest.json', {'schema': 1, 'kind': kind,
         'captured_at': datetime.now(timezone.utc).isoformat(), 'metadata': metadata,
         'files': {str(p.relative_to(root)): digest(p) for p in files(root)}})


def verify(path, kind):
    root = Path(path)
    actual = {str(p.relative_to(root)) for p in files(root)} - {'manifest.json'}
    m = json.loads((root / 'manifest.json').read_text())
    if m.get('schema') != 1 or m.get('kind') != kind or not m.get('files'):
        raise Failure('Unsupported or incorrect bundle type')
    if actual != set(m['files']):
        raise Failure('Bundle inventory differs from manifest')
    for name, value in m['files'].items():
        if digest(root / name) != value:
            raise Failure('Bundle checksum mismatch')
    return root, m


@contextmanager
def new_bundle(output):
    target = Path(output).absolute()
    if target.exists() or target.is_symlink():
        raise Failure('Output already exists')
    target.mkdir(mode=0o700)
    try:
        yield target
    except BaseException:
        (target / 'manifest.json').unlink(missing_ok=True)
        raise


def api(args, endpoint, payload=None):
    u = urllib.parse.urlsplit(args.url)
    if u.scheme not in ('http', 'https') or not u.netloc or u.username or u.password or u.query or u.fragment:
        raise Failure('Use an HTTP(S) base URL without embedded credentials, query or fragment')
    headers = {'Content-Type': 'application/json'}
    if args.token_file:
        if u.scheme != 'https':
            raise Failure('Bearer tokens require HTTPS')
        headers['Authorization'] = 'Bearer ' + Path(args.token_file).read_text().strip()
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(
        context=ssl.create_default_context(cafile=args.ca_file)))
    req = urllib.request.Request(args.url.rstrip('/') + endpoint, headers=headers,
        data=None if payload is None else json.dumps(payload).encode())
    try:
        with opener.open(req, timeout=60) as response:
            return json.load(response)
    except Exception as e:
        raise Failure('API failed; check endpoint/auth/TLS. A POST may have completed: inspect destination before retrying.') from e


def timestamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise Failure('Silence timestamps require a timezone')
    return dt.astimezone(timezone.utc)


def silence_payload(s):
    fields = ('matchers', 'startsAt', 'endsAt', 'createdBy', 'comment')
    if not isinstance(s, dict) or any(k not in s for k in fields):
        raise Failure('Incomplete silence')
    if not isinstance(s['matchers'], list) or not s['matchers']:
        raise Failure('Silence must have matchers')
    for m in s['matchers']:
        if not isinstance(m, dict) or not isinstance(m.get('name'), str) or not m['name'] or not isinstance(m.get('value'), str) or type(m.get('isRegex')) is not bool:
            raise Failure('Invalid silence matcher')
        if 'isEqual' in m and type(m['isEqual']) is not bool:
            raise Failure('Invalid matcher equality')
    if not all(isinstance(s[k], str) for k in fields[1:]) or timestamp(s['startsAt']) >= timestamp(s['endsAt']):
        raise Failure('Invalid silence fields/time range')
    return {k: s[k] for k in fields}


def silence_key(s):
    p = silence_payload(s)
    start = timestamp(p['startsAt'])
    p['startsAt'] = 'active' if start <= datetime.now(timezone.utc) else start.isoformat()
    p['endsAt'] = timestamp(p['endsAt']).isoformat()
    p['matchers'] = sorted([dict(m, isEqual=m.get('isEqual', True)) for m in p['matchers']], key=lambda m: json.dumps(m, sort_keys=True))
    return json.dumps(p, sort_keys=True)


def silences(args):
    if args.mode == 'silences-export':
        data = api(args, '/api/v2/silences')
        if not isinstance(data, list):
            raise Failure('Expected silence list')
        for s in data:
            silence_payload(s)
        with new_bundle(args.output) as root:
            dump(root / 'silences.json', data)
            seal(root, 'silences', {'source_url': args.url})
        return
    root, _ = verify(args.bundle, 'silences')
    data = json.loads((root / 'silences.json').read_text())
    pending = [silence_payload(s) for s in data]
    pending = [s for s in pending if timestamp(s['endsAt']) > datetime.now(timezone.utc)]
    existing = api(args, '/api/v2/silences')
    keys = {silence_key(s) for s in existing if timestamp(s['endsAt']) > datetime.now(timezone.utc)}
    count = 0
    for s in pending:
        key = silence_key(s)
        if key in keys:
            continue
        if args.execute and not api(args, '/api/v2/silences', s).get('silenceID'):
            raise Failure('Silence creation response missing ID; inspect destination')
        keys.add(key)
        count += 1
    if args.execute:
        after = {silence_key(s) for s in api(args, '/api/v2/silences')}
        expected = {silence_key(s) for s in pending if timestamp(s['endsAt']) > datetime.now(timezone.utc)}
        if not expected <= after:
            raise Failure('Silence verification incomplete; inspect and retry')
    print(f'{"RESTORED" if args.execute else "DRY RUN"}: {count} new silences; expired/exact duplicates skipped')


def offline(args):
    if not args.offline:
        raise Failure('--offline required: stop all application writers before filesystem operations')


def restore_files(args, root, sources):
    dest = Path(args.destination).absolute()
    if dest.is_symlink() or not dest.is_dir() or any(dest.iterdir()):
        raise Failure('Destination must be an existing empty directory, not a link')
    if dest.resolve() == root.resolve() or root.resolve() in dest.resolve().parents or dest.resolve() in root.resolve().parents:
        raise Failure('Bundle and destination must be separate')
    size = sum(p.stat().st_size for p in files(root))
    if shutil.disk_usage(dest).free < size * 1.2:
        raise Failure('Insufficient space: restore requires a 20% buffer')
    if args.execute:
        offline(args)
    print(f'{"RESTORE" if args.execute else "DRY RUN"}: {dest}; application must remain stopped')
    if not args.execute:
        return
    with tempfile.TemporaryDirectory(prefix='.monitoring-restore-', dir=dest.parent) as tmp:
        stage = Path(tmp)
        for source in sources:
            target = stage / source.name
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copyfile(source, target)
                target.chmod(0o600)
        if any(dest.iterdir()):
            raise Failure('Destination changed during restore')
        moved = []
        try:
            for p in stage.iterdir():
                p.rename(dest / p.name)
                moved.append(dest / p.name)
        except BaseException:
            for p in moved:
                p.rename(stage / p.name)
            raise
    print('Copied. Set target UID/GID ownership before starting; verify application health and data afterward.')


def tsdb_check(root):
    files(root)
    blocks = list(root.iterdir())
    if not blocks:
        raise Failure('No TSDB blocks found')
    windows = []
    for b in blocks:
        if not b.is_dir() or not re.fullmatch('[0-9A-HJKMNP-TV-Z]{26}', b.name):
            raise Failure('Expected only TSDB block directories')
        m = json.loads((b / 'meta.json').read_text())
        if m.get('ulid') != b.name or m.get('version') != 1 or m['minTime'] >= m['maxTime']:
            raise Failure('Invalid block metadata')
        if not (b / 'index').is_file() or not (b / 'chunks').is_dir():
            raise Failure('Incomplete TSDB block')
        windows.append({'ulid': b.name, 'minTime': m['minTime'], 'maxTime': m['maxTime']})
    return windows


def tsdb(args):
    if args.mode == 'tsdb-export':
        output = Path(args.output).absolute()
        if output.exists() or output.is_symlink() or not output.parent.is_dir():
            raise Failure('Output must be new with an existing parent')
        data = Path(args.data_dir).resolve()
        if not data.is_dir() or not (data / 'snapshots').is_dir() or (data / 'snapshots').is_symlink():
            raise Failure('--data-dir must expose the source TSDB including a real snapshots/ directory')
        if output.resolve() == data or data in output.resolve().parents:
            raise Failure('Output must be outside the TSDB')
        build = api(args, '/api/v1/status/buildinfo')
        if build.get('status') != 'success':
            raise Failure('Cannot read source version')
        result = api(args, '/api/v1/admin/tsdb/snapshot?skip_head=false', {})
        name = result.get('data', {}).get('name', '')
        if result.get('status') != 'success' or not re.fullmatch('[A-Za-z0-9_-]+', name):
            raise Failure('Invalid snapshot response')
        source = data / 'snapshots' / name
        windows = tsdb_check(source)
        with new_bundle(args.output) as root:
            shutil.copytree(source, root / 'blocks')
            for p in files(root):
                p.chmod(0o600)
            seal(root, 'tsdb', {'source_version': build['data']['version'], 'snapshot': name, 'blocks': windows,
                               'cutoff_note': 'Samples after snapshot creation are excluded.'})
        print('Exported; source snapshot retained. Remove it manually after verifying the bundle.')
    else:
        root, m = verify(args.bundle, 'tsdb')
        tsdb_check(root / 'blocks')
        if args.target_version != m['metadata']['source_version']:
            raise Failure('Restore to the exact source Prometheus version; upgrade separately')
        if args.execute and not args.retention_reviewed:
            raise Failure('--retention-reviewed required: retention can delete restored history')
        restore_files(args, root, list((root / 'blocks').iterdir()))


def grafana_config(args):
    conf = configparser.ConfigParser(interpolation=None)
    conf.read_string(Path(args.config).read_text())
    env = json.loads(Path(args.env_file).read_text()) if args.env_file else {}
    kind = env.get('GF_DATABASE_TYPE', conf.get('database', 'type', fallback='sqlite3'))
    path = env.get('GF_DATABASE_PATH', conf.get('database', 'path', fallback='grafana.db'))
    data = env.get('GF_PATHS_DATA', conf.get('paths', 'data', fallback='/var/lib/grafana'))
    if any(x in str(v) for v in (kind, path, data) for x in ('$', '%(', '__env{', '__file{')) or kind not in ('sqlite3', 'mysql', 'postgres'):
        return {'database_type': 'unknown', 'reason': 'Supply effective resolved configuration'}
    info = {'database_type': kind, 'scope': 'Supplied INI/env only; review runtime CLI and Secret overrides separately'}
    if kind == 'sqlite3':
        info['database_path'] = str(Path(path) if Path(path).is_absolute() else Path(data) / path)
        info['exists_locally'] = Path(info['database_path']).is_file()
    else:
        info['action'] = 'Use native database backup/restore tools; external DB automation excluded'
    return info


def sqlite_check(path):
    if path.is_symlink() or not path.is_file():
        raise Failure('Expected existing SQLite file, not a link')
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
        if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise Failure('SQLite integrity check failed')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'dashboard', 'user'} <= tables:
            raise Failure('Expected a Grafana SQLite database')


def grafana(args):
    if args.mode == 'grafana-discover':
        print(json.dumps(grafana_config(args), indent=2))
    elif args.mode == 'grafana-backup':
        offline(args)
        source = Path(args.database)
        sqlite_check(source)
        with new_bundle(args.output) as root:
            with sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True) as src:
                with sqlite3.connect(root / 'grafana.db') as dst:
                    src.backup(dst)
            (root / 'grafana.db').chmod(0o600)
            sqlite_check(root / 'grafana.db')
            seal(root, 'grafana-sqlite', {'source_version': args.source_version,
                 'dependencies': 'Preserve original encryption keys/configuration, plugins and provisioning separately.'})
    else:
        root, m = verify(args.bundle, 'grafana-sqlite')
        sqlite_check(root / 'grafana.db')
        if args.target_version != m['metadata']['source_version']:
            raise Failure('Restore to the exact source Grafana version; upgrade separately')
        if args.execute and not args.encryption_config_preserved:
            raise Failure('--encryption-config-preserved required: retain original keys/configuration')
        restore_files(args, root, [root / 'grafana.db'])


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='mode', required=True)
    for mode in MODES:
        c = sub.add_parser(mode)
        if mode.startswith('silences-') or mode == 'tsdb-export':
            c.add_argument('--url', required=True, help='Application base URL; port-forward separately')
            c.add_argument('--ca-file')
            c.add_argument('--token-file')
        if mode.endswith('-restore'):
            c.add_argument('--bundle', required=True)
            group = c.add_mutually_exclusive_group()
            group.add_argument('--execute', action='store_true')
            group.add_argument('--dry-run', action='store_true', help='Preflight only (default)')
            if mode != 'silences-restore':
                c.add_argument('--destination', required=True, help='Empty directory on an offline locally mounted volume')
                c.add_argument('--target-version', required=True)
                c.add_argument('--offline', action='store_true', help='Assert all writers are stopped; cannot be verified automatically')
        elif mode != 'grafana-discover':
            c.add_argument('--output', required=True)
        if mode == 'tsdb-export':
            c.add_argument('--data-dir', required=True, help='Local source TSDB mount for the exact instance at --url')
        if mode == 'tsdb-restore':
            c.add_argument('--retention-reviewed', action='store_true')
        if mode == 'grafana-discover':
            c.add_argument('--config', required=True)
            c.add_argument('--env-file', help='Protected JSON mapping of effective Grafana environment overrides')
        if mode == 'grafana-backup':
            c.add_argument('--database', required=True)
            c.add_argument('--offline', action='store_true')
            c.add_argument('--source-version', required=True)
        if mode == 'grafana-restore':
            c.add_argument('--encryption-config-preserved', action='store_true')
    return p


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        if args.mode.startswith('silences-'):
            silences(args)
        elif args.mode.startswith('tsdb-'):
            tsdb(args)
        else:
            grafana(args)
    except (ValueError, KeyError, TypeError, sqlite3.Error, configparser.Error) as e:
        raise Failure('Invalid protected input/configuration or database operation failed') from e
    return 0
