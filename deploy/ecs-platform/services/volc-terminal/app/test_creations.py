"""Template creation tests use fake HTTPS/SDK only, never real cloud resources."""
import copy
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import provider as p
from server import Server
from test_service import FakeTerminals


def template(tid='tpl_selected',status='ready'):
    return {'templateID':tid,'buildID':'build-selected','functionID':'function-selected','buildStatus':status,'cpuCount':4,'memoryMB':8192,
            'names':['selected template'],'aliases':['friendly-alias'],'envdVersion':'0.6.1',
            'envVars':{'secret':'DO-NOT-EXPOSE'},'imageCredentials':{'password':'DO-NOT-EXPOSE'}}


class CreationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        config=self.root/'config.json';config.write_text(json.dumps({'api_url':p.API,'api_key':'fake-api-key'}));config.chmod(0o600)
        self.client=p.VolcClient(config);self.managers=[]
    def tearDown(self):
        for m in self.managers:m.shutdown(2)
        self.tmp.cleanup()
    def manager(self):
        m=p.SandboxCreations(self.client,self.root/'state');self.managers.append(m);return m
    def error(self,code,fn,*args):
        with self.assertRaises(p.Error) as caught:fn(*args)
        self.assertEqual(caught.exception.code,code)
    def cloud(self,*,info_changes=None):
        calls=[]
        def get(path):
            calls.append(('GET',path))
            if path=='/templates':return [template()],{}
            if path=='/templates/tpl_selected':return template(),{}
            if path=='/sandboxes/sid-created':return {'sandboxID':'sid-created','templateID':'tpl_selected','domain':p.DOMAIN,
                'state':'running','envdVersion':'0.6.1','envdAccessToken':'DO-NOT-EXPOSE',**(info_changes or {})},{}
            self.fail('unexpected path: '+path)
        def start(tid,ttl,rid):calls.append(('POST',tid,ttl,rid));return {'sandboxID':'sid-created','envdAccessToken':'DO-NOT-EXPOSE'}
        self.client.get=get;self.client.start_template=start
        return calls
    def wait(self,m,rid='request-test-123'):
        end=time.monotonic()+3
        while time.monotonic()<end:
            with m.lock:busy=bool(m.threads)
            if not busy:return m.get(rid,refresh=False)
            time.sleep(.01)
        self.fail('worker did not finish')
    def http(self,body,status=201,timeout=False):
        calls=[];raw=body if isinstance(body,bytes) else json.dumps(body).encode()
        class Connection:
            def __init__(self,host,**kw):calls.append(('connect',host,kw))
            def request(self,method,path,**kw):calls.append(('request',method,path,kw))
            def getresponse(self):
                if timeout:raise TimeoutError('DO-NOT-EXPOSE')
                return NS(status=status,read=lambda n:raw[:n])
            def close(self):calls.append(('close',))
        return patch.object(p.http.client,'HTTPSConnection',Connection),calls

    def test_catalogue_uses_verified_legacy_endpoint_and_projects_fields(self):
        calls=self.cloud();data=self.client.templates()
        self.assertEqual(calls,[('GET','/templates')]);self.assertTrue(data['enabled'])
        row=data['templates'][0]
        self.assertEqual((row['id'],row['name'],row['cpu'],row['memory'],row['build_id']),('tpl_selected','selected template','4','8192Mi','build-selected'))
        self.assertTrue(row['creatable']);self.assertEqual(row['terminal_support'],'declared')
        self.assertEqual(row['function_id'],'function-selected')
        self.assertNotIn('DO-NOT-EXPOSE',json.dumps(data));self.assertNotIn('imageCredentials',json.dumps(data))
        self.assertEqual(data['ttl'],{'min':300,'max':3600,'default':1800})
    def test_catalogue_disables_unready_and_rejects_partial_or_duplicate_list(self):
        for status in ('building','error','waiting','unknown'):
            self.assertFalse(self.client.template_public(template(status=status))['creatable'])
        row=template();row.pop('envdVersion')
        self.assertTrue(self.client.template_public(row)['creatable']);self.assertFalse(self.client.template_public(row)['connectable'])
        with patch.object(self.client,'get',return_value=([template()],{'x-next-token':'partial'})):
            self.error('volc_template_catalog_incomplete',self.client.templates)
        with patch.object(self.client,'get',return_value=([template(),template()],{})):
            self.error('duplicate_volc_template_identity',self.client.templates)
    def test_create_body_fixed_route_template_default_resources_and_seconds(self):
        mock,calls=self.http({'sandboxID':'sid'})
        with mock:self.assertEqual(self.client.start_template('tpl_selected',1800,'request-test-123'),{'sandboxID':'sid'})
        self.assertEqual(calls[0][1],p.HOST);self.assertEqual(calls[0][2]['timeout'],30)
        request=calls[1];self.assertEqual(request[1:3],('POST','/v2/sandboxes'))
        self.assertEqual(json.loads(request[3]['body']),{'templateID':'tpl_selected','timeout':1800,'metadata':{'aries_console_request_id':'request-test-123'},'envVars':{}})
        self.assertEqual(request[3]['headers']['X-API-Key'],'fake-api-key')
        self.assertNotIn('Idempotency-Key',request[3]['headers'])
        self.assertEqual(calls[-1],('close',))
    def test_creation_transport_failure_ambiguity_no_retry_and_no_error_body(self):
        for status,body,ambiguous in [(302,{},True),(503,{},True),(400,{'error':'DO-NOT-EXPOSE'},False),(429,{},False),(201,b'invalid-json',True)]:
            with self.subTest(status=status):
                mock,calls=self.http(body,status)
                with mock,self.assertRaises(p.CreationError) as caught:self.client.start_template('tpl_selected',300,'request-test-123')
                self.assertEqual(caught.exception.ambiguous,ambiguous);self.assertNotIn('DO-NOT-EXPOSE',str(caught.exception))
                self.assertEqual(len([x for x in calls if x[0]=='request']),1)
        mock,calls=self.http({},timeout=True)
        with mock,self.assertRaises(p.CreationError) as caught:self.client.start_template('tpl_selected',300,'request-test-123')
        self.assertTrue(caught.exception.ambiguous)
    def test_creation_rechecks_template_and_persists_sid_before_detail(self):
        calls=self.cloud();m=self.manager();old_get=self.client.get
        def get(path):
            if path.startswith('/sandboxes/'):
                record=json.loads(m.journal.read_text())['operations']['request-test-123']
                self.assertEqual(record['sandbox_id'],'sid-created');self.assertTrue(record['submission_attempted'])
            return old_get(path)
        self.client.get=get;m.create('tpl_selected',300,'request-test-123');r=self.wait(m)
        self.assertEqual(calls[0],('GET','/templates/tpl_selected'))
        self.assertEqual(calls[1],('POST','tpl_selected',300,'request-test-123'))
        self.assertEqual((r['state'],r['sandbox_id'],r['connectable']),('running','sid-created',True))
        self.assertEqual(r['build_id'],'build-selected');self.assertNotIn('DO-NOT-EXPOSE',json.dumps(r))
        self.assertEqual(m.journal.stat().st_mode&0o777,0o600)
    def test_function_alias_requires_presubmission_mapping_and_exact_request_marker(self):
        rid='request-test-123';changes={'templateID':'function-selected','metadata':{'aries_console_request_id':rid}}
        calls=self.cloud(info_changes=changes);m=self.manager();original_start=self.client.start_template
        def start(*args):
            saved=json.loads(m.journal.read_text())['operations'][rid]
            self.assertEqual(saved['function_id'],'function-selected')
            return original_start(*args)
        self.client.start_template=start;m.create('tpl_selected',300,rid);r=self.wait(m)
        self.assertEqual((r['state'],r['template_id'],r['provider_template_id']),('running','tpl_selected','function-selected'))
        restarted=self.manager();self.assertEqual(restarted.get(rid)['state'],'running')
        self.assertEqual(sum(c[0]=='POST' for c in calls),1)
        for bad in ({'metadata':None},{'metadata':{}},{'metadata':{'aries_console_request_id':'request-other'}},{'templateID':'function-other'}):
            self.cloud(info_changes={**changes,**bad});r=restarted.get(rid)
            self.assertEqual(r['state'],'unknown');self.assertFalse(r['connectable']);self.assertEqual(r['sandbox_id'],'sid-created')
        with m.transaction() as rows:rows[rid].pop('function_id')
        self.cloud(info_changes=changes);self.assertEqual(m.get(rid)['error_code'],'created_template_mismatch')
    def test_inventory_maps_only_known_sid_exact_function_and_marker_without_changing_terminal_state(self):
        rid='request-test-123';self.cloud();m=self.manager();m.create('tpl_selected',300,rid);self.wait(m)
        base={'id':'sid-created','template_id':'function-selected','creation_request_id':rid,'state':'running',
              'connectable':False,'terminal_id':'term-owned','terminal_state':'running'}
        result={'sandboxes':[base],'next_cursor':'next','provider':'volcengine'}
        decorated=m.decorate_inventory(result);row=decorated['sandboxes'][0]
        self.assertEqual((row['template_id'],row['provider_template_id']),('tpl_selected','function-selected'))
        self.assertEqual(row['terminal_id'],'term-owned');self.assertFalse(row['connectable']);self.assertEqual(decorated['next_cursor'],'next')
        self.assertEqual(base['template_id'],'function-selected')
        for change in ({'id':'sid-not-owned'},{'template_id':'function-other'},{'creation_request_id':None},{'creation_request_id':'request-other'}):
            raw={**base,**change};row=m.decorate_inventory({'sandboxes':[raw]})['sandboxes'][0]
            self.assertEqual(row['template_id'],raw['template_id']);self.assertNotIn('template_name',row)
        raw={**base,'template_id':'tpl_selected','creation_request_id':None}
        self.assertEqual(m.decorate_inventory({'sandboxes':[raw]})['sandboxes'][0]['template_name'],'selected template')
    def test_inventory_metadata_projection_exposes_only_valid_correlation_marker(self):
        raw={'sandboxID':'sid-created','templateID':'function-selected','state':'running',
             'metadata':{'aries_console_request_id':'request-test-123','secret':'DO-NOT-EXPOSE'}}
        with patch.object(self.client,'get',return_value=([raw],{})):
            result=self.client.list();self.assertEqual(result['sandboxes'][0]['creation_request_id'],'request-test-123')
            self.assertNotIn('DO-NOT-EXPOSE',json.dumps(result))
        raw['metadata']['aries_console_request_id']={'bad':'DO-NOT-EXPOSE'}
        with patch.object(self.client,'get',return_value=([raw],{})):
            self.assertIsNone(self.client.list()['sandboxes'][0]['creation_request_id'])
    def seed_inventory(self,m,count=1):
        with m.transaction() as rows:
            for n in range(count):
                rid='request-inventory-'+str(n)
                rows[rid]={'request_id':rid,'template_id':'tpl_selected','template_name':'selected template','function_id':'function-selected',
                           'sandbox_id':'sid-'+str(n),'created_at':p.utc(),'ttl_seconds':300,'state':'running'}
    def inventory_info(self,sid,**changes):
        return {'sandboxID':sid,'templateID':'function-selected','domain':p.DOMAIN,'state':'running','envdVersion':'0.6.1',
                'envdAccessToken':'DO-NOT-EXPOSE','metadata':{'aries_console_request_id':'request-inventory-'+sid.split('-')[-1]},
                'cpuCount':6,'memoryMB':12288,'startedAt':'2026-11-12T01:01:00Z','endAt':'2026-11-12T01:06:00Z',**changes}
    def test_missing_inventory_uses_fresh_details_then_applies_terminal_occupancy(self):
        m=self.manager();self.seed_inventory(m);term=p.Terminals(self.client,self.root/'terminal-state')
        term.sessions={'terminal-owned':{'id':'terminal-owned','sid':'sid-0','state':'running'}}
        base={'sandboxes':[],'next_cursor':'next-page','provider':'volcengine'}
        with patch.object(self.client,'list',return_value=base),patch.object(self.client,'info',side_effect=self.inventory_info) as info:
            result=term.inventory('',m);info.assert_called_once_with('sid-0')
            row=result['sandboxes'][0]
            self.assertEqual((row['template_id'],row['provider_template_id'],row['cpu_count'],row['memory_mb']),('tpl_selected','function-selected',6,12288))
            self.assertEqual(row['end_at'],'2026-11-12T01:06:00Z');self.assertEqual(row['source'],'console_created_detail')
            self.assertFalse(row['connectable']);self.assertEqual(row['terminal_id'],'terminal-owned');self.assertEqual(result['next_cursor'],'next-page')
            self.assertNotIn('DO-NOT-EXPOSE',json.dumps(result));self.assertEqual(base['sandboxes'],[])
            info.reset_mock();self.assertEqual(term.inventory('next-page',m)['sandboxes'],[]);info.assert_not_called()
        listed={'sandboxes':[{'id':'sid-0','template_id':'function-selected','creation_request_id':'request-inventory-0','state':'running'}]}
        with patch.object(self.client,'info') as info:
            self.assertEqual(len(m.supplement_inventory(listed)['sandboxes']),1);info.assert_not_called()
    def test_missing_inventory_fails_closed_for_expired_missing_and_bad_identity(self):
        m=self.manager();self.seed_inventory(m);base={'sandboxes':[{'id':'existing','state':'running'}],'next_cursor':'next'}
        for change in ({'sandboxID':'wrong'},{'templateID':'function-wrong'},{'metadata':{}},{'domain':'evil.example'},{'cpuCount':True}):
            with self.subTest(change=change),patch.object(self.client,'info',return_value=self.inventory_info('sid-0',**change)):
                result=m.supplement_inventory(base);self.assertEqual(result['sandboxes'],base['sandboxes'])
                self.assertIn('known_sandbox_inventory_partial',result['warnings'])
        with patch.object(self.client,'info',side_effect=p.Error('sandbox_not_found',404)):
            self.assertEqual(m.supplement_inventory(base)['sandboxes'],base['sandboxes'])
        with patch.object(self.client,'info',return_value=self.inventory_info('sid-0',state='stopped')):
            result=m.supplement_inventory(base);self.assertEqual(result['sandboxes'],base['sandboxes']);self.assertNotIn('warnings',result)
        with m.transaction() as rows:rows['request-inventory-0']['created_at']='2020-01-01T00:00:00+00:00'
        with patch.object(self.client,'info') as info:
            self.assertEqual(m.supplement_inventory(base)['sandboxes'],base['sandboxes']);info.assert_not_called()
        m.journal.write_text('invalid-json')
        term=p.Terminals(self.client,self.root/'terminal-state')
        with patch.object(self.client,'list',return_value=base):
            result=term.inventory('',m)
            self.assertEqual(result['sandboxes'],base['sandboxes']);self.assertTrue(result['sandboxes'][0]['connectable'])
            self.assertEqual(result['warnings'],['known_sandbox_inventory_unavailable'])
    def test_missing_inventory_rolls_past_four_but_caps_total_and_concurrency(self):
        m=self.manager();self.seed_inventory(m,40);lock=threading.Lock();active=0;peak=0;calls=[]
        def info(sid):
            nonlocal active,peak
            with lock:active+=1;peak=max(peak,active);calls.append(sid)
            time.sleep(.003)
            with lock:active-=1
            return self.inventory_info(sid)
        with patch.object(self.client,'info',side_effect=info):result=m.supplement_inventory({'sandboxes':[]})
        self.assertEqual(len(calls),32);self.assertEqual(len(result['sandboxes']),32);self.assertLessEqual(peak,4)
        self.assertIn('known_sandbox_inventory_partial',result['warnings'])
    def test_missing_inventory_deadline_keeps_shared_slots_until_requests_end(self):
        m=self.manager();self.seed_inventory(m,8);release=threading.Event();done=threading.Event();calls=[];lock=threading.Lock();finished=0
        def info(sid):
            nonlocal finished
            with lock:calls.append(sid)
            release.wait(2)
            with lock:
                finished+=1
                if finished==4:done.set()
            return self.inventory_info(sid)
        try:
            with patch.object(self.client,'info',side_effect=info),patch.object(p,'INVENTORY_DETAIL_WAIT_SECONDS',.03):
                start=time.monotonic();result=m.supplement_inventory({'sandboxes':[]})
                self.assertLess(time.monotonic()-start,.5);self.assertEqual(len(calls),4)
                self.assertEqual(result['sandboxes'],[]);self.assertIn('known_sandbox_inventory_partial',result['warnings'])
                second=m.supplement_inventory({'sandboxes':[]});self.assertEqual(len(calls),4);self.assertIn('warnings',second)
                release.set();self.assertTrue(done.wait(1))
        finally:release.set()
    def test_missing_alias_or_not_ready_rejected_without_sandbox_post(self):
        m=self.manager()
        for data,code in [(template('tpl_other'),'volc_template_identity_mismatch'),(template(status='building'),'volc_template_not_ready')]:
            with self.subTest(code=code),patch.object(self.client,'get',return_value=(data,{})),patch.object(self.client,'start_template') as start:
                self.error(code,m.create,'tpl_selected',1800,'request-test-123');start.assert_not_called()
        with patch.object(self.client,'get',side_effect=p.Error('sandbox_not_found',404)):
            self.error('volc_template_not_found',m.create,'tpl_selected',1800,'request-test-123')
        self.assertEqual(json.loads(m.journal.read_text())['operations'],{})
    def test_concurrent_same_request_has_one_post_and_conflicting_payload_409(self):
        calls=self.cloud();m=self.manager();barrier=threading.Barrier(8);errors=[]
        def go():
            try:barrier.wait();m.create('tpl_selected',1800,'request-test-123')
            except Exception as ex:errors.append(ex)
        ts=[threading.Thread(target=go) for _ in range(8)]
        for t in ts:t.start()
        for t in ts:t.join(2)
        self.wait(m);self.assertEqual(errors,[])
        self.error('request_id_conflict',m.create,'tpl_other',1800,'request-test-123')
        self.error('request_id_conflict',m.create,'tpl_selected',300,'request-test-123')
        self.assertEqual(sum(c[0]=='POST' for c in calls),1)
    def test_timeout_unknown_without_sid_restart_does_not_post_again(self):
        self.cloud();m=self.manager()
        with patch.object(self.client,'start_template',side_effect=p.CreationError('volc_creation_unconfirmed')) as start:
            m.create('tpl_selected',1800,'request-test-123');r=self.wait(m)
            self.assertEqual(r['state'],'unknown');self.assertIsNone(r['sandbox_id'])
            restarted=self.manager()
            for _ in range(3):
                self.assertEqual(restarted.create('tpl_selected',1800,'request-test-123')['state'],'unknown')
                restarted.get('request-test-123')
            start.assert_called_once()
    def test_overlapping_restart_and_late_result_still_only_one_post(self):
        calls=self.cloud();m=self.manager();old_start=self.client.start_template;entered=threading.Event();release=threading.Event()
        def delayed(*args):entered.set();release.wait(2);return old_start(*args)
        self.client.start_template=delayed;m.create('tpl_selected',1800,'request-test-123');self.assertTrue(entered.wait(1))
        restarted=self.manager();self.assertEqual(restarted.create('tpl_selected',1800,'request-test-123')['state'],'unknown')
        release.set();self.wait(m)
        self.assertEqual(restarted.get('request-test-123')['state'],'running');self.assertEqual(sum(c[0]=='POST' for c in calls),1)
    def test_known_sid_survives_detail_mismatch_and_readonly_recovery(self):
        calls=self.cloud(info_changes={'templateID':'tpl_other'});m=self.manager();m.create('tpl_selected',1800,'request-test-123');r=self.wait(m)
        self.assertEqual((r['state'],r['sandbox_id'],r['connectable']),('unknown','sid-created',False))
        self.assertEqual(r['error_code'],'created_template_mismatch')
        post_count=sum(c[0]=='POST' for c in calls)
        second_calls=self.cloud();restarted=self.manager();self.assertEqual(restarted.get('request-test-123')['state'],'running')
        self.assertEqual(post_count,1);self.assertFalse(any(c[0]=='POST' for c in second_calls))
    def test_domain_token_and_paused_state_never_enable_connect(self):
        m=self.manager();self.cloud();m.create('tpl_selected',1800,'request-test-123');self.wait(m)
        for changes,expected in [({'domain':'evil.example'},'unknown'),({'envdAccessToken':None},'running'),({'state':'paused'},'unknown'),({'state':'starting'},'creating')]:
            with self.subTest(changes=changes):
                self.cloud(info_changes=changes);r=m.get('request-test-123')
                self.assertEqual(r['state'],expected);self.assertFalse(r['connectable'])
    def test_invalid_creation_response_and_definite_rejection_preserve_single_dispatch(self):
        self.cloud();m=self.manager()
        with patch.object(self.client,'start_template',return_value={'domain':p.DOMAIN}) as start:
            m.create('tpl_selected',1800,'request-missing-sid');r=self.wait(m,'request-missing-sid')
            self.assertEqual(r['state'],'unknown');m.create('tpl_selected',1800,'request-missing-sid');start.assert_called_once()
        with patch.object(self.client,'start_template',side_effect=p.CreationError('volc_creation_rejected',ambiguous=False)) as start:
            m.create('tpl_selected',1800,'request-rejected');r=self.wait(m,'request-rejected')
            self.assertEqual(r['state'],'failed');m.create('tpl_selected',1800,'request-rejected');start.assert_called_once()
    def test_invalid_fields_fail_before_template_lookup(self):
        m=self.manager()
        for tid,ttl,rid in [('https://evil',300,'request-test-123'),('tpl_selected',True,'request-test-123'),('tpl_selected',None,'request-test-123'),('tpl_selected',299,'request-test-123'),('tpl_selected',3601,'request-test-123'),('tpl_selected',300,'bad')]:
            with self.subTest(tid=tid,ttl=ttl,rid=rid),patch.object(self.client,'template') as lookup:
                with self.assertRaises(p.Error):m.create(tid,ttl,rid)
                lookup.assert_not_called()


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.calls=[];self.token='proxy-private-'+'a'*40;self.origin='https://console.example'
        self.manager=NS(templates=lambda:{'enabled':True,'templates':[]},create=lambda *a:self.record('create',*a),get=lambda *a:self.record('get',*a),decorate_inventory=lambda data:{**data,'decorated':True})
        self.server=Server(('127.0.0.1',0),FakeTerminals(),self.token,self.origin,self.manager)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.auth={'X-Aries-Proxy-Token':self.token};self.mutation={**self.auth,'Origin':self.origin,'Content-Type':'application/json','X-Aries-Console':'1'}
    def record(self,*args):self.calls.append(args);return {'id':'request-test-123','state':'creating'}
    def tearDown(self):self.server.shutdown();self.server.server_close();self.thread.join()
    def request(self,path,method='GET',body=None,headers=None):
        c=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=3)
        try:
            c.request(method,path,json.dumps(body).encode() if body is not None else None,headers or self.auth)
            r=c.getresponse();return r.status,json.loads(r.read() or b'{}')
        finally:c.close()
    def test_creation_routes_auth_defaults_and_readonly_poll_contract(self):
        self.assertEqual(self.request('/api/templates'),(200,{'enabled':True,'templates':[]}))
        self.assertTrue(self.request('/api/sandboxes')[1]['decorated'])
        self.assertEqual(self.request('/api/sandboxes','POST',{'template_id':'tpl_selected','request_id':'request-test-123'},self.mutation)[0],202)
        self.assertEqual(self.calls[-1],('create','tpl_selected',1800,'request-test-123'))
        self.assertEqual(self.request('/api/sandbox-operations/request-test-123')[0],200)
        self.assertEqual(self.calls[-1],('get','request-test-123'))
        for route in ('/api/templates','/api/sandbox-operations/request-test-123'):
            self.assertEqual(self.request(route,headers={'X-Aries-Proxy-Token':'wrong'})[0],401)
            self.assertEqual(self.request(route+'?url=https://other')[0],400)
    def test_create_request_validation_and_no_cpu_memory_override(self):
        base={'template_id':'tpl_selected','request_id':'request-test-123'}
        for body in ({},{**base,'template_id':None},{**base,'ttl_seconds':None},{**base,'ttl_seconds':True},{**base,'ttl_seconds':299},{**base,'ttl_seconds':3601},{**base,'cpu_count':2},{**base,'memory_mb':4096},{**base,'api_url':'https://evil'}):
            self.assertEqual(self.request('/api/sandboxes','POST',body,self.mutation)[0],400)
        self.assertEqual(self.request('/api/sandboxes','POST',base,{**self.mutation,'Origin':'https://evil'})[0],403)
        self.assertEqual(self.calls,[])


if __name__=='__main__':unittest.main()
