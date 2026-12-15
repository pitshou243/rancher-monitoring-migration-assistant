import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import data_assistant as d
from migration_assistant import Failure, main

class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def silence(self, end='2099-01-01T00:00:00Z'):
        return {'id':'old', 'matchers':[{'name':'alertname','value':'Test','isRegex':False}],
                'startsAt':'2020-01-01T00:00:00Z','endsAt':end,'createdBy':'test','comment':'maintenance'}

    def bundle(self, kind, data):
        root = self.root / 'bundle'
        root.mkdir()
        (root / 'silences.json').write_text(json.dumps(data))
        d.seal(root, kind, {})
        return root

    def test_silences_default_dry_run(self):
        b = self.bundle('silences', [self.silence()])
        with patch.object(d, 'api', return_value=[]) as api:
            main(['silences-restore','--url','http://localhost','--bundle',str(b)])
        self.assertEqual(api.call_count,1)

    def test_silences_restore_and_verify(self):
        b = self.bundle('silences', [self.silence()])
        with patch.object(d, 'api', side_effect=[[],{'silenceID':'new'},[self.silence()]]) as api:
            main(['silences-restore','--url','http://localhost','--bundle',str(b),'--execute'])
        self.assertNotIn('id', api.call_args_list[1].args[2])

    def test_skip_expired_and_duplicates(self):
        b = self.bundle('silences', [self.silence(),self.silence('2021-01-01T00:00:00Z')])
        with patch.object(d, 'api', return_value=[self.silence()]) as api:
            main(['silences-restore','--url','http://localhost','--bundle',str(b),'--execute'])
        self.assertTrue(all(len(call.args)==2 for call in api.call_args_list))

    def test_active_start_clamping(self):
        self.assertEqual(d.silence_key(self.silence()),d.silence_key(dict(self.silence(), startsAt='2026-01-01T00:00:00Z')))

    def test_invalid_input_prevents_posts(self):
        b = self.bundle('silences', [dict(self.silence(),matchers=[])])
        with patch.object(d,'api') as api, self.assertRaises(Failure):
            main(['silences-restore','--url','http://localhost','--bundle',str(b),'--execute'])
        api.assert_not_called()

    def test_tamper(self):
        b = self.bundle('silences', [])
        (b/'silences.json').write_text('tampered')
        with self.assertRaises(Failure): d.verify(b,'silences')

    def test_links(self):
        b = self.bundle('silences', [])
        (b/'link').symlink_to(b/'silences.json')
        with self.assertRaises(Failure): d.verify(b,'silences')

    def test_extra_file(self):
        b = self.bundle('silences', [])
        (b/'extra').write_text('extra')
        with self.assertRaises(Failure): d.verify(b,'silences')

    def test_partial_export_invalid(self):
        b = self.root/'partial'
        with self.assertRaises(RuntimeError):
            with d.new_bundle(b): raise RuntimeError()
        self.assertFalse((b/'manifest.json').exists())

    def test_output_not_overwritten(self):
        with self.assertRaises(Failure):
            with d.new_bundle(self.root): pass

    def test_grafana_roundtrip_and_guards(self):
        source = self.root/'grafana.db'
        with sqlite3.connect(source) as conn:
            conn.executescript('CREATE TABLE dashboard(id INTEGER); CREATE TABLE user(id INTEGER); INSERT INTO dashboard VALUES (42);')
        b = self.root/'backup'
        backup=['grafana-backup','--database',str(source),'--output',str(b),'--source-version','11.0.0']
        with self.assertRaises(Failure): main(backup)
        main(backup+['--offline'])
        dest=self.root/'dest'
        dest.mkdir()
        args=['grafana-restore','--bundle',str(b),'--destination',str(dest),'--target-version','11.0.0']
        main(args)
        self.assertEqual(list(dest.iterdir()),[])
        with self.assertRaises(Failure): main(args+['--execute'])
        with self.assertRaises(Failure): main(args+['--execute','--encryption-config-preserved'])
        main(args+['--execute','--offline','--encryption-config-preserved'])
        with sqlite3.connect(dest/'grafana.db') as conn:
            self.assertEqual(conn.execute('SELECT id FROM dashboard').fetchone(),(42,))
        with self.assertRaises(Failure): main(args)

    def test_discovery_external_and_env(self):
        c=self.root/'grafana.ini'
        c.write_text('[database]\ntype=postgres\npassword=secret\n')
        args=d.parser().parse_args(['grafana-discover','--config',str(c)])
        self.assertEqual(d.grafana_config(args)['database_type'],'postgres')
        self.assertNotIn('secret',json.dumps(d.grafana_config(args)))
        e=self.root/'env.json'
        e.write_text('{"GF_DATABASE_TYPE":"mysql"}')
        args.env_file=str(e)
        self.assertEqual(d.grafana_config(args)['database_type'],'mysql')

    def test_discovery_unresolved(self):
        c=self.root/'grafana.ini'
        c.write_text('[database]\ntype=$__env{DB}\n')
        args=d.parser().parse_args(['grafana-discover','--config',str(c)])
        self.assertEqual(d.grafana_config(args)['database_type'],'unknown')

    def test_tsdb_export_restore(self):
        data=self.root/'data'
        snap=data/'snapshots'/'snapshot-1'
        name='01BKGV7JBM69T2G1BGBGM6KB12'
        block=snap/name
        (block/'chunks').mkdir(parents=True)
        (block/'index').write_bytes(b'fixture')
        (block/'meta.json').write_text(json.dumps({'ulid':name,'version':1,'minTime':0,'maxTime':1000}))
        b=self.root/'backup'
        with patch.object(d,'api',side_effect=[{'status':'success','data':{'version':'3.0.0'}},{'status':'success','data':{'name':'snapshot-1'}}]):
            main(['tsdb-export','--url','http://localhost','--data-dir',str(data),'--output',str(b)])
        dest=self.root/'dest'
        dest.mkdir()
        args=['tsdb-restore','--bundle',str(b),'--destination',str(dest),'--target-version','3.0.0']
        main(args)
        self.assertEqual(list(dest.iterdir()),[])
        with self.assertRaises(Failure): main(args+['--execute','--offline'])
        with self.assertRaises(Failure): main(args[:-1]+['4.0.0'])
        main(args+['--execute','--offline','--retention-reviewed'])
        self.assertTrue((dest/name/'index').exists())

    def test_http_token_rejected(self):
        args=d.parser().parse_args(['silences-export','--url','http://localhost','--output','unused','--token-file','missing'])
        with self.assertRaises(Failure): d.api(args,'/api/v2/silences')

    def test_url_credentials_rejected(self):
        args=d.parser().parse_args(['silences-export','--url','https://user:pass@host','--output','unused'])
        with self.assertRaises(Failure): d.api(args,'/api/v2/silences')

    def test_http_transport_and_redirect(self):
        import http.server
        import threading
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*a): pass
            def do_GET(self):
                self.send_response(302 if self.path=='/redirect' else 200)
                if self.path=='/redirect': self.send_header('Location','/silences')
                self.end_headers()
                self.wfile.write(b'[]')
            def do_POST(self):
                self.server.payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"silenceID":"new"}')
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        worker=threading.Thread(target=server.serve_forever,daemon=True)
        worker.start()
        try:
            args=d.parser().parse_args(['silences-export','--url','http://127.0.0.1:'+str(server.server_port),'--output','unused'])
            self.assertEqual(d.api(args,'/silences'),[])
            self.assertEqual(d.api(args,'/silences',{'test':True}),{'silenceID':'new'})
            self.assertEqual(server.payload,{'test':True})
            with self.assertRaises(Failure): d.api(args,'/redirect')
        finally:
            server.shutdown()
            server.server_close()
            worker.join()
