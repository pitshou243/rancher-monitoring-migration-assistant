import argparse
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import migration_assistant as m
import import_assistant as imp


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.obj = {'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'ServiceMonitor',
                    'metadata': {'name': 'app', 'namespace': 'apps'}, 'spec': {'endpoints': [{'port': 'http'}]}}
        m.dump(self.root / 'baseline.json', {'schema': 1, 'cluster_uid': 'abc', 'namespace': 'cattle-monitoring-system', 'errors': []})
        self.write('independent-resources.json', [self.obj])
        self.write('helm-owned-review.json', [])
        self.args = argparse.Namespace(baseline=str(self.root), namespace='cattle-monitoring-system', context='target',
                                       helm_resource=[], include_secrets=False, apply=False)
        self.calls = []
        self.live = ''
        self.uid = 'abc'
        self.fail_dry_run = False

    def write(self, name, items):
        m.dump(self.root / name, {'apiVersion': 'v1', 'kind': 'List', 'items': items})
        m.checksums(self.root)

    def fake_run(self, cmd):
        self.calls.append(cmd)
        if 'namespaces' in cmd:
            return json.dumps({'items': [{'metadata': {'name': 'kube-system', 'uid': self.uid}}, {'metadata': {'name': 'apps'}}]})
        if 'get' in cmd:
            return self.live
        if '--dry-run=server' in cmd and self.fail_dry_run:
            raise m.Failure('invalid schema')
        return 'ok'

    def execute(self):
        with patch.object(imp, 'run', side_effect=self.fake_run):
            return imp.import_config(self.args)

    def writes(self):
        return [c for c in self.calls if 'create' in c and '--dry-run=server' not in c]

    def test_default_dry_run(self):
        self.execute()
        self.assertFalse(self.writes())
        self.assertTrue(any('--dry-run=server' in c for c in self.calls))

    def test_apply(self):
        self.args.apply = True
        self.execute()
        self.assertEqual(len(self.writes()), 1)

    def test_identity_rejected(self):
        self.uid = 'wrong'
        with self.assertRaises(m.Failure): self.execute()
        self.assertFalse(self.writes())

    def test_conflict(self):
        other = copy.deepcopy(self.obj)
        other['spec'] = {}
        self.live = json.dumps(other)
        self.args.apply = True
        with self.assertRaises(m.Failure): self.execute()
        self.assertFalse(self.writes())

    def test_existing_identical_skipped(self):
        self.live = json.dumps(self.obj)
        self.args.apply = True
        self.execute()
        self.assertFalse(self.writes())

    def test_helm_target_rejected(self):
        other = copy.deepcopy(self.obj)
        other['metadata']['annotations'] = {'meta.helm.sh/release-name': 'new'}
        self.live = json.dumps(other)
        with self.assertRaises(m.Failure): self.execute()

    def test_dry_run_failure_no_writes(self):
        self.args.apply = True
        self.fail_dry_run = True
        with self.assertRaises(m.Failure): self.execute()
        self.assertFalse(self.writes())

    def test_checksum_tampering(self):
        (self.root / 'independent-resources.json').write_text('{}')
        with self.assertRaises(m.Failure): self.execute()
        self.assertFalse(self.calls)

    def test_helm_opt_in(self):
        self.write('independent-resources.json', [])
        self.write('helm-owned-review.json', [self.obj])
        self.args.apply = True
        self.execute()
        self.assertFalse(self.writes())
        self.args.helm_resource = [m.identity(self.obj)]
        self.execute()
        self.assertEqual(len(self.writes()), 1)

    def test_secrets_opt_in(self):
        self.write('independent-resources.json', [])
        self.args.include_secrets = True
        with self.assertRaises(m.Failure): self.execute()
        self.write('secrets.json', [{'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': 'credentials', 'namespace': 'apps'}, 'data': {'key': 'eA=='}}])
        self.args.apply = True
        self.execute()
        self.assertEqual(len(self.writes()), 1)
