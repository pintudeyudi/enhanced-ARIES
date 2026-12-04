import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from server import Engine, GrayError, sandbox_identity


class CatalogProvider:
    def __init__(self):
        self.wait=threading.Event();self.calls=[];self.fail=False
    def redact(self,s):return str(s)
    def template_inventory(self,refresh=False):
        self.calls.append(refresh);self.wait.wait(2)
        if self.fail:raise GrayError('gray_template_discovery_failed')
        return [{'template_id':'new-tpl','build_id':'fixed-build','ready':True}]


class TemplateRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=CatalogProvider();self.e=Engine(self.p,self.tmp.name)
    def tearDown(self):
        self.p.wait.set();self.await_refresh();self.e.residents.close();self.tmp.cleanup()
    def await_refresh(self):
        for _ in range(300):
            if not self.e.template_refreshing:return
            time.sleep(.01)
        self.fail('catalog worker did not finish')
    def test_catalog_refresh_is_async_coalesced_and_error_visible(self):
        begin=time.monotonic();row=self.e.template_inventory(refresh=True)
        self.assertLess(time.monotonic()-begin,.25);self.assertTrue(row['refreshing'])
        self.e.template_inventory(refresh=True);self.p.wait.set();self.await_refresh()
        self.assertEqual(self.p.calls,[True])
        row=self.e.template_inventory();self.assertEqual(row['templates'][0]['build_id'],'fixed-build')
        self.assertIsNone(row['error']);self.assertIsNotNone(row['checked_at'])
        self.p.fail=True;self.e.template_last_refresh=0
        self.e.template_inventory(refresh=True);self.await_refresh()
        row=self.e.template_inventory()
        self.assertEqual(row['error'],'gray_template_discovery_failed')
        self.assertEqual(row['templates'][0]['template_id'],'new-tpl')
    def test_result_identity_is_allowlisted_and_persisted(self):
        box={'id':'chosen','template_id':'custom','build_id':'pinned','template_name':'kernel-B',
             'image':'repo@sha256:abcdef','architecture':'x86','cpu_count':4,'memory_mb':8192,
             'envdAccessToken':'DO_NOT_EXPORT','connection':{'api_key':'SECRET'}}
        identity=sandbox_identity(box)
        self.assertNotIn('envdAccessToken',identity);self.assertNotIn('connection',identity)
        for name,fn in {'create':lambda *a,**k:box,'acquire':lambda *a:None,'release':lambda *a:None,'delete':lambda *a,**k:{'absence_confirmed':True}}.items():
            setattr(self.p,name,fn)
        with patch('server.run_suite',return_value={'status':'completed','cases':[],'environment':{'kernel':'guest-test'}}):
            job=self.e.start({'kind':'resources','architecture':'x86','request_id':'one','cases':['cpu-sysbench-1']})
            for _ in range(300):
                got=self.e.get(job['id'])
                if got['status']=='completed':break
                time.sleep(.01)
            self.assertEqual(got['status'],'completed')
        result=got['result'];self.assertEqual(result['sandbox_identity']['build_id'],'pinned')
        stored=json.loads((Path(self.tmp.name)/job['id']/'report.json').read_text())
        self.assertEqual(stored['sandbox_identity'],identity)
        self.assertEqual(stored['environment']['kernel'],'guest-test')
        self.assertNotIn('DO_NOT_EXPORT',json.dumps(stored))


if __name__=='__main__':unittest.main()
