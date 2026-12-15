"""Import exported configuration into the original cluster; never install charts."""
import json
from pathlib import Path
import tempfile
from migration_assistant import Failure, clean, identity, load_baseline, run, dump

KINDS = {'servicemonitors': 'ServiceMonitor', 'podmonitors': 'PodMonitor',
         'prometheusrules': 'PrometheusRule', 'alertmanagerconfigs': 'AlertmanagerConfig',
         'probes': 'Probe', 'scrapeconfigs': 'ScrapeConfig'}
ALLOWED = {v: k + '.monitoring.coreos.com' for k, v in KINDS.items()}
ALLOWED.update({'ConfigMap': 'configmaps', 'Secret': 'secrets'})


def import_config(args):
    baseline = load_baseline(args.baseline)
    if baseline.get('errors'):
        raise Failure('Incomplete baseline; resolve export errors before import')
    if baseline['namespace'] != args.namespace:
        raise Failure('Baseline namespace differs from --namespace')
    if not args.context:
        raise Failure('Import requires an explicit --context')
    k = ['kubectl', '--context', args.context, '--request-timeout=30s']
    namespaces = json.loads(run(k + ['get', 'namespaces', '-o', 'json']))['items']
    uid = next((n['metadata'].get('uid') for n in namespaces if n['metadata']['name'] == 'kube-system'), None)
    if not uid or uid != baseline.get('cluster_uid'):
        raise Failure('Import requires the original cluster UID')
    namespace_names = {n['metadata']['name'] for n in namespaces}
    root = Path(args.baseline)
    sums = json.loads((root / 'checksums.json').read_text())
    def read_items(name):
        if name not in sums:
            raise Failure(f'Import file not covered by checksums: {name}')
        data = json.loads((root / name).read_text())
        if data.get('kind') != 'List' or not isinstance(data.get('items'), list):
            raise Failure(f'Invalid resource list: {name}')
        return data['items']
    items = read_items('independent-resources.json')
    reviewed = read_items('helm-owned-review.json')
    requested = set(args.helm_resource)
    known = {identity(o) for o in reviewed}
    if requested - known:
        raise Failure('Unknown --helm-resource identity')
    items += [o for o in reviewed if identity(o) in requested]
    if args.include_secrets:
        items += read_items('secrets.json')
    seen, pending, unchanged = set(), [], []
    for original in items:
        obj = clean(original)
        kind, meta = obj.get('kind'), obj.get('metadata', {})
        key = identity(obj)
        if kind not in ALLOWED or not meta.get('name') or not meta.get('namespace'):
            raise Failure(f'Unsupported or unnamed import resource: {key}')
        # Accept served beta versions of evolving operator APIs; server dry-run validates them.
        if kind in ('Secret', 'ConfigMap') and obj.get('apiVersion') != 'v1' or kind not in ('Secret', 'ConfigMap') and not obj.get('apiVersion', '').startswith('monitoring.coreos.com/'):
            raise Failure(f'Unexpected API group: {key}')
        if key in seen:
            raise Failure(f'Duplicate import identity: {key}')
        seen.add(key)
        if meta['namespace'] not in namespace_names:
            raise Failure(f'Create required namespace before import: {meta["namespace"]}')
        # --ignore-not-found distinguishes absence from RBAC/connectivity errors.
        response = run(k + ['get', ALLOWED[kind], meta['name'], '-n', meta['namespace'], '--ignore-not-found', '-o', 'json']).strip()
        if response:
            live = json.loads(response)
            annotations = live.get('metadata', {}).get('annotations', {})
            if annotations.get('meta.helm.sh/release-name') or live.get('metadata', {}).get('ownerReferences'):
                raise Failure(f'Target resource has an owner; resolve manually: {key}')
            # Compare exported fields only; API defaults/additional metadata are allowed.
            def contains(actual, wanted):
                if isinstance(wanted, dict):
                    return isinstance(actual, dict) and all(n in actual and contains(actual[n], v) for n, v in wanted.items())
                return actual == wanted
            if not contains(clean(live), obj):
                raise Failure(f'Target resource differs; resolve manually: {key}')
            unchanged.append(key)
        else:
            pending.append(obj)
    # Validate every pending object before any write. create avoids overwriting races.
    with tempfile.TemporaryDirectory(prefix='monitoring-import-') as tmp:
        paths = []
        for index, obj in enumerate(sorted(pending, key=lambda x: (x['kind'] != 'Secret', identity(x)))):
            path = Path(tmp) / f'{index}.json'
            dump(path, obj)
            run(k + ['create', '--dry-run=server', '-f', str(path), '-o', 'name'])
            paths.append((path, identity(obj)))
        print(f'Import preflight: {len(paths)} to create, {len(unchanged)} already present')
        if not args.apply:
            print('Server dry-run complete; rerun with --apply to create resources')
            return 0
        for path, key in paths:
            run(k + ['create', '-f', str(path), '-o', 'name'])
            print(f'Created: {key}')
    print('Import complete; run validate and check selectors, targets, rules and notification delivery')
    return 0
