"""Native Tencent template creation tests: fake cloud only, no sandbox calls."""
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


def raw_template(tid='sdt-selected', status='ACTIVE', kind='custom', ports=True):
    return {'ToolId':tid,'ToolName':'selected template','Status':status,'ToolType':kind,
            'NetworkConfiguration':{'NetworkMode':'PUBLIC'},
            'CustomConfiguration':{'Resources':{'CPU':'4','Memory':'8Gi'},
                'Ports':[{'Port':49983,'Protocol':'TCP'}] if ports else None,
                'Env':[{'Name':'secret','Value':'DO-NOT-EXPOSE'}],
                'ImageCredential':{'Password':'DO-NOT-EXPOSE'}}}


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.config=self.root/'config.json'
        self.write_config(native_secret_id='fake-native-secret-id',native_secret_key='fake-native-secret-key',native_token='fake-native-token')
        self.client=p.TencentClient(self.config);self.managers=[]
    def write_config(self,**native):
        self.config.write_text(json.dumps({'api_url':p.API,'api_key':'fake-e2b-api-key',**native}));self.config.chmod(0o600)
    def tearDown(self):
        for m in self.managers:m.shutdown(2)
        self.tmp.cleanup()
    def manager(self,client=None):
        m=p.SandboxCreations(client or self.client,self.root/'state');self.managers.append(m);return m
    def error(self,code,fn,*args,**kw):
        with self.assertRaises(p.Error) as caught:fn(*args,**kw)
        self.assertEqual(caught.exception.code,code)
    def fake_cloud(self,*,status='RUNNING',tool_id='sdt-selected'):
        calls=[]
        def native(action,data):
            calls.append((action,copy.deepcopy(data)))
            if action=='DescribeSandboxToolList':
                return {'SandboxToolSet':[raw_template(tid=data.get('ToolIds',['sdt-selected'])[0])],'TotalCount':1}
            if action=='StartSandboxInstance':return {'Instance':{'InstanceId':'sandbox-created','Token':'DO-NOT-EXPOSE'},'RequestId':'native-request'}
            if action=='DescribeSandboxInstanceList':return {'InstanceSet':[{'InstanceId':'sandbox-created','ToolId':tool_id,'Status':status,'Token':'DO-NOT-EXPOSE'}]}
            self.fail('unexpected native action')
        self.client.native_call=native
        self.client.info=lambda sid:{'sandboxID':sid,'templateID':tool_id,'state':'running','domain':p.DOMAIN,
                                      'envdVersion':'0.2.10','envdAccessToken':'DO-NOT-EXPOSE'}
        return calls
    def wait(self,m,rid='request-test-123'):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            with m.lock:busy=bool(m.threads)
            if not busy:return m.get(rid,refresh=False)
            time.sleep(.01)
        self.fail('worker did not finish')

    def test_optional_credentials_disable_only_template_api(self):
        for cfg in ({},{'native_secret_id':'id'}, {'native_secret_id':'id','native_secret_key':'key','native_token':'bad\n'}):
            self.write_config(**cfg);client=p.TencentClient(self.config)
            self.assertFalse(client.templates()['enabled'])
            self.assertEqual(client.templates()['templates'],[])
            with patch.object(client,'get',return_value=([],{})):
                self.assertEqual(client.list()['sandboxes'],[])
            self.error('tencent_template_credentials_unavailable',client.template,'sdt-selected')

    def test_signature_fixed_vector_and_headers(self):
        headers=self.client.native_headers('DescribeSandboxToolList',b'{"Offset":0,"Limit":100}',1794387600)
        self.assertEqual(headers['Host'],'ags.tencentcloudapi.com')
        self.assertEqual(headers['X-TC-Region'],'ap-guangzhou')
        self.assertEqual(headers['X-TC-Version'],'2025-09-20')
        self.assertEqual(headers['X-TC-Token'],'fake-native-token')
        self.assertTrue(headers['Authorization'].endswith('Signature=5d5fd8b2a5055f8df68af98835d0ba8a0462e7130e2092106f2e4d853178129b'))
        self.error('native_action_forbidden',self.client.native_headers,'UpdateSandboxTool',b'{}')
        self.assertEqual(self.client.redact('fake-native-secret-key / fake-native-token'),'[REDACTED] / [REDACTED]')

    def test_native_transport_never_redirects_or_retries_and_marks_ambiguity(self):
        calls=[]
        class Connection:
            def __init__(self,host,**kw):calls.append(('host',host))
            def request(self,method,path,**kw):calls.append(('request',method,path,kw))
            def getresponse(self):raise TimeoutError('DO-NOT-EXPOSE')
            def close(self):calls.append(('close',))
        with patch.object(p.http.client,'HTTPSConnection',Connection):
            with self.assertRaises(p.NativeError) as caught:self.client.start_template('sdt-selected',300,'client-token')
        self.assertTrue(caught.exception.ambiguous)
        self.assertNotIn('DO-NOT-EXPOSE',str(caught.exception))
        self.assertEqual([c for c in calls if c[0]=='host'],[('host','ags.tencentcloudapi.com')])
        self.assertEqual(len([c for c in calls if c[0]=='request']),1)
        self.assertEqual(calls[-1],('close',))

    def test_http_error_response_is_not_leaked_and_rejections_are_definite(self):
        def mock_connection(raw,status):
            class Connection:
                def __init__(self,*a,**kw):pass
                def request(self,*a,**kw):pass
                def getresponse(self):return NS(status=status,read=lambda n:raw[:n])
                def close(self):pass
            return Connection
        for status,body,ambiguous in [(302,{},True),(200,{'Response':{'Error':{'Code':'InvalidParameterValue.ToolId','Message':'DO-NOT-EXPOSE'}}},False),
                                      (200,{'Response':{'Error':{'Code':'InternalError','Message':'DO-NOT-EXPOSE'}}},True)]:
            with self.subTest(status=status,body=body),patch.object(p.http.client,'HTTPSConnection',mock_connection(json.dumps(body).encode(),status)):
                with self.assertRaises(p.NativeError) as caught:self.client.start_template('sdt-selected',300,'client-token')
                self.assertEqual(caught.exception.ambiguous,ambiguous)
                self.assertNotIn('DO-NOT-EXPOSE',str(caught.exception))

    def test_catalogue_fields_and_active_custom_without_ports_are_allowed(self):
        rows=[raw_template(),raw_template('sdt-noports',ports=False),raw_template('sdt-code',kind='code-interpreter',ports=False),raw_template('sdt-inactive',status='CREATING')]
        with patch.object(self.client,'native_call',return_value={'SandboxToolSet':rows,'TotalCount':4}) as native:
            data=self.client.templates()
        native.assert_called_once_with('DescribeSandboxToolList',{'Offset':0,'Limit':100})
        self.assertTrue(data['enabled']);self.assertEqual(data['ttl'],{'min':300,'max':3600,'default':1800})
        a,b,c,d=data['templates']
        self.assertEqual((a['cpu'],a['memory']),('4','8Gi'))
        self.assertEqual(a['terminal_support'],'declared')
        self.assertTrue(b['creatable']);self.assertFalse(b['connectable']);self.assertEqual(b['terminal_support'],'unconfirmed')
        self.assertTrue(c['creatable']);self.assertEqual(c['terminal_support'],'standard')
        self.assertFalse(d['creatable'])
        rendered=json.dumps(data);self.assertNotIn('DO-NOT-EXPOSE',rendered);self.assertNotIn('ImageCredential',rendered);self.assertNotIn('Env',rendered)

    def test_catalogue_pagination_is_bounded_and_duplicates_fail(self):
        first=[raw_template('sdt-'+str(i)) for i in range(100)]
        with patch.object(self.client,'native_call',side_effect=[{'SandboxToolSet':first,'TotalCount':101},{'SandboxToolSet':[raw_template('sdt-last')],'TotalCount':101}]) as native:
            self.assertEqual(len(self.client.templates()['templates']),101)
            self.assertEqual(native.call_args_list[-1].args[1],{'Offset':100,'Limit':100})
        with patch.object(self.client,'native_call',return_value={'SandboxToolSet':[raw_template(),raw_template()]}):
            self.error('duplicate_tencent_template_identity',self.client.templates)

    def test_create_rereads_selected_id_inherits_resources_and_confirms_identity(self):
        calls=self.fake_cloud();m=self.manager()
        m.create('sdt-selected',300,'request-test-123');r=self.wait(m)
        self.assertEqual(calls[0],('DescribeSandboxToolList',{'ToolIds':['sdt-selected']}))
        start=next(c[1] for c in calls if c[0]=='StartSandboxInstance')
        self.assertEqual(start['ToolId'],'sdt-selected');self.assertEqual(start['Timeout'],'300s');self.assertEqual(start['AuthMode'],'TOKEN')
        self.assertNotIn('CustomConfiguration',start);self.assertNotIn('StartMode',start)
        self.assertLessEqual(len(start['ClientToken']),64)
        self.assertEqual((r['state'],r['sandbox_id'],r['connectable']),('running','sandbox-created',True))
        self.assertNotIn('DO-NOT-EXPOSE',json.dumps(r));self.assertNotIn('ClientToken',json.dumps(r))
        self.assertEqual((m.journal.stat().st_mode&0o777),0o600)

    def test_missing_inactive_or_changed_template_is_rejected_before_start(self):
        m=self.manager()
        for rows,code in [([], 'tencent_template_not_found'),([raw_template(status='DELETING')],'tencent_template_not_active'),([raw_template('sdt-other')],'tencent_template_identity_mismatch')]:
            with self.subTest(code=code),patch.object(self.client,'native_call',return_value={'SandboxToolSet':rows}) as native:
                self.error(code,m.create,'sdt-selected',1800,'request-test-123')
                self.assertEqual(native.call_count,1)
        self.assertEqual(json.loads(m.journal.read_text())['operations'],{})

    def test_explicit_validation_rejects_null_boolean_url_and_ttl(self):
        m=self.manager()
        for tid,ttl,rid in [('https://other',300,'request-test-123'),('sdt-selected',True,'request-test-123'),('sdt-selected',299,'request-test-123'),('sdt-selected',3601,'request-test-123'),('sdt-selected',None,'request-test-123'),('sdt-selected',300,'short')]:
            with self.subTest(tid=tid,ttl=ttl,rid=rid),patch.object(self.client,'template') as lookup:
                with self.assertRaises(p.Error):m.create(tid,ttl,rid)
                lookup.assert_not_called()

    def test_concurrent_same_id_submits_once_and_different_payload_conflicts(self):
        calls=self.fake_cloud();m=self.manager();barrier=threading.Barrier(8);errors=[]
        def go():
            try:barrier.wait();m.create('sdt-selected',1800,'request-test-123')
            except Exception as ex:errors.append(ex)
        threads=[threading.Thread(target=go) for _ in range(8)]
        for t in threads:t.start()
        for t in threads:t.join(3)
        self.wait(m);self.assertEqual(errors,[])
        self.assertEqual(sum(a=='StartSandboxInstance' for a,_ in calls),1)
        self.error('request_id_conflict',m.create,'sdt-other',1800,'request-test-123')
        self.error('request_id_conflict',m.create,'sdt-selected',300,'request-test-123')
        self.assertEqual(sum(a=='StartSandboxInstance' for a,_ in calls),1)

    def test_timeout_and_restart_never_resubmit_start(self):
        calls=self.fake_cloud();original=self.client.native_call
        def broken(action,data):
            if action=='StartSandboxInstance':
                calls.append((action,copy.deepcopy(data)));raise p.NativeError('tencent_native_request_unconfirmed',ambiguous=True)
            return original(action,data)
        self.client.native_call=broken;m=self.manager()
        m.create('sdt-selected',1800,'request-test-123');r=self.wait(m)
        self.assertEqual(r['state'],'unknown');self.assertIsNone(r['sandbox_id'])
        restarted=self.manager()
        for _ in range(3):
            self.assertEqual(restarted.create('sdt-selected',1800,'request-test-123')['state'],'unknown')
            restarted.get('request-test-123')
        self.assertEqual(sum(a=='StartSandboxInstance' for a,_ in calls),1)

    def test_restart_mid_request_and_late_result_do_not_duplicate(self):
        calls=self.fake_cloud();original=self.client.native_call;entered=threading.Event();release=threading.Event()
        def delayed(action,data):
            if action=='StartSandboxInstance':entered.set();release.wait(2)
            return original(action,data)
        self.client.native_call=delayed;m=self.manager()
        m.create('sdt-selected',1800,'request-test-123');self.assertTrue(entered.wait(1))
        restarted=self.manager()
        self.assertEqual(restarted.create('sdt-selected',1800,'request-test-123')['state'],'unknown')
        release.set();self.wait(m)
        self.assertEqual(restarted.get('request-test-123')['state'],'running')
        self.assertEqual(sum(a=='StartSandboxInstance' for a,_ in calls),1)

    def test_known_sid_survives_poll_timeout_and_readonly_recovery(self):
        calls=self.fake_cloud();m=self.manager();m.create('sdt-selected',1800,'request-test-123');self.wait(m)
        with patch.object(self.client,'native_instance',side_effect=p.Error('tencent_native_unreachable')):
            self.assertEqual(m.get('request-test-123')['state'],'unknown')
        restarted=self.manager();r=restarted.get('request-test-123')
        self.assertEqual((r['state'],r['sandbox_id']),('running','sandbox-created'))
        self.assertEqual(sum(a=='StartSandboxInstance' for a,_ in calls),1)

    def test_native_wrong_template_and_e2b_unconfirmed_do_not_enable_terminal(self):
        self.fake_cloud(tool_id='sdt-other');m=self.manager();m.create('sdt-selected',1800,'request-test-123');r=self.wait(m)
        self.assertEqual(r['state'],'unknown');self.assertFalse(r['connectable']);self.assertEqual(r['error_code'],'created_template_mismatch')
        self.fake_cloud();self.client.info=lambda sid:{'sandboxID':sid,'templateID':'sdt-selected','state':'running','domain':'evil.example','envdVersion':'0.2.10','envdAccessToken':'token'}
        r=m.get('request-test-123');self.assertEqual(r['state'],'running');self.assertFalse(r['connectable'])

    def test_definite_native_rejection_is_failed_without_new_request(self):
        calls=self.fake_cloud();m=self.manager()
        with patch.object(self.client,'start_template',side_effect=p.NativeError('tencent_native_request_rejected',ambiguous=False)) as create:
            m.create('sdt-selected',1800,'request-test-123');r=self.wait(m)
            self.assertEqual(r['state'],'failed')
            m.create('sdt-selected',1800,'request-test-123');create.assert_called_once()

    def test_starting_and_failed_states_are_not_running(self):
        self.fake_cloud(status='STARTING');m=self.manager();m.create('sdt-selected',1800,'request-test-123');r=self.wait(m)
        self.assertEqual(r['state'],'creating');self.assertFalse(r['connectable'])
        self.fake_cloud(status='FAILED');r=m.get('request-test-123')
        self.assertEqual(r['state'],'failed');self.assertFalse(r['connectable'])

    def seed_creation(self,m,rid='request-inventory',sid='native-created',age_seconds=10):
        created=p.dt.datetime.now(p.dt.timezone.utc)-p.dt.timedelta(seconds=age_seconds)
        with m.transaction() as rows:
            rows[rid]={'request_id':rid,'sandbox_id':sid,'state':'running','template_id':'sdt-selected',
                       'created_at':created.isoformat(),'ttl_seconds':300,'terminal_support':'declared'}
    def instance(self,sid='native-created',**changes):
        now=p.dt.datetime.now(p.dt.timezone.utc)
        return {'InstanceId':sid,'ToolId':'sdt-selected','Status':'RUNNING',
                'CreateTime':(now-p.dt.timedelta(seconds=8)).isoformat(),
                'ExpiresAt':(now+p.dt.timedelta(seconds=292)).isoformat(),
                'CustomConfiguration':{'Resources':{'CPU':'4000m','Memory':'8192Mi'},'Env':[{'Value':'DO-NOT-EXPOSE'}]},
                'Token':'DO-NOT-EXPOSE',**changes}
    def test_native_list_fills_missing_console_creation_from_one_fresh_query(self):
        m=self.manager();self.seed_creation(m);self.seed_creation(m,'request-expired','old-expired',age_seconds=400)
        instance=self.instance()
        with patch.object(self.client,'native_call',return_value={'InstanceSet':[instance]}) as native:
            extra=m.inventory_extra()
        native.assert_called_once_with('DescribeSandboxInstanceList',{'InstanceIds':['native-created'],'Offset':0,'Limit':100})
        self.assertEqual(extra['checked_ids'],['native-created'])
        row=extra['sandboxes'][0]
        self.assertEqual((row['cpu_count'],row['memory_mb'],row['state']),(4,8192,'running'))
        self.assertEqual((row['started_at'],row['end_at']),(instance['CreateTime'],instance['ExpiresAt']))
        self.assertEqual(row['source'],'native-console-journal');self.assertNotIn('DO-NOT-EXPOSE',json.dumps(extra))
        with patch.object(self.client,'list',return_value={'sandboxes':[{'id':'old-paused','state':'paused'}],'next_cursor':None}):
            t=p.Terminals(self.client,self.root/'terminals');listed=t.inventory('',extra)
        self.assertEqual([r['id'] for r in listed['sandboxes']],['old-paused','native-created'])
        self.assertTrue(listed['sandboxes'][1]['connectable'])
    def test_native_list_deduplicates_uses_actual_resources_and_keeps_terminal_occupancy(self):
        m=self.manager();self.seed_creation(m)
        with patch.object(self.client,'native_call',return_value={'InstanceSet':[self.instance()]}):extra=m.inventory_extra()
        old={'id':'native-created','state':'running','cpu_count':99,'memory_mb':99}
        with patch.object(self.client,'list',return_value={'sandboxes':[old],'next_cursor':'next'}):
            t=p.Terminals(self.client,self.root/'terminals')
            t.sessions['terminal-held']={'id':'terminal-held','sid':'native-created','state':'running'}
            result=t.inventory('cursor',extra)
        self.assertEqual(len(result['sandboxes']),1);row=result['sandboxes'][0]
        self.assertEqual((row['cpu_count'],row['memory_mb']),(4,8192))
        self.assertFalse(row['connectable']);self.assertEqual(row['terminal_id'],'terminal-held')
        self.assertEqual(result['next_cursor'],'next')
    def test_native_list_does_not_resurrect_missing_expired_stopped_or_wrong_identity(self):
        m=self.manager();self.seed_creation(m)
        expired=(p.dt.datetime.now(p.dt.timezone.utc)-p.dt.timedelta(seconds=1)).isoformat()
        variants=[[],[self.instance(ExpiresAt=expired)],[self.instance(Status='STOPPED')],
                  [self.instance(ToolId='sdt-other')],[self.instance(),self.instance()],[self.instance(sid='unrequested')]]
        for rows in variants:
            with self.subTest(rows=rows),patch.object(self.client,'native_call',return_value={'InstanceSet':rows}):
                extra=m.inventory_extra()
            self.assertEqual(extra['sandboxes'],[]);self.assertEqual(extra['checked_ids'],['native-created'])
            with patch.object(self.client,'list',return_value={'sandboxes':[{'id':'native-created','state':'running'},{'id':'legacy','state':'paused'}],'next_cursor':None}):
                result=p.Terminals(self.client,self.root/'terminals').inventory('',extra)
            self.assertEqual([r['id'] for r in result['sandboxes']],['legacy'])
    def test_native_list_bounded_to_100_and_optional_failure_preserves_legacy(self):
        m=self.manager()
        for i in range(105):self.seed_creation(m,'inventory-request-'+str(i),'sandbox-'+str(i))
        with patch.object(self.client,'native_call',return_value={'InstanceSet':[]}) as native:
            extra=m.inventory_extra()
        self.assertEqual(native.call_count,1);self.assertEqual(len(native.call_args.args[1]['InstanceIds']),100)
        with patch.object(self.client,'native_call',side_effect=p.Error('tencent_native_unreachable')):
            failed=m.inventory_extra()
        self.assertEqual(failed['checked_ids'],[]);self.assertEqual(failed['warnings'],['native_inventory_unavailable'])
        with patch.object(self.client,'list',return_value={'sandboxes':[{'id':'legacy','state':'running'}],'next_cursor':None}):
            self.assertTrue(p.Terminals(self.client,self.root/'terminals').inventory('',failed)['sandboxes'][0]['connectable'])
        self.client.native_enabled=False
        with patch.object(self.client,'native_call') as native:
            self.assertFalse(m.inventory_extra()['enabled']);native.assert_not_called()
    def test_native_list_partial_page_does_not_remove_existing_rows(self):
        m=self.manager();self.seed_creation(m)
        for meta in ({'TotalCount':2},{'NextToken':'opaque-page-token'}):
            with self.subTest(meta=meta),patch.object(self.client,'native_call',return_value={'InstanceSet':[self.instance()],**meta}):
                extra=m.inventory_extra()
            self.assertEqual(extra['sandboxes'],[]);self.assertEqual(extra['checked_ids'],[])
            self.assertEqual(extra['warnings'],['native_inventory_partial'])
            with patch.object(self.client,'list',return_value={'sandboxes':[{'id':'native-created','state':'running'}],'next_cursor':None}):
                result=p.Terminals(self.client,self.root/'terminals').inventory('',extra)
            self.assertEqual([r['id'] for r in result['sandboxes']],['native-created'])


class CreateHTTPTests(unittest.TestCase):
    def setUp(self):
        self.calls=[];self.origin='https://console.example';self.token='private-proxy-'+'x'*40
        self.manager=NS(templates=lambda:{'enabled':True,'templates':[]},
            create=lambda *args:self.record('create',*args),get=lambda *args:self.record('get',*args))
        self.server=Server(('127.0.0.1',0),FakeTerminals(),self.token,self.origin,self.manager)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.auth={'X-Aries-Proxy-Token':self.token};self.mutate={**self.auth,'Origin':self.origin,'Content-Type':'application/json','X-Aries-Console':'1'}
    def record(self,*args):self.calls.append(args);return {'id':'request-123','state':'creating'}
    def tearDown(self):self.server.shutdown();self.server.server_close();self.thread.join()
    def request(self,path,method='GET',body=None,headers=None):
        c=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=3)
        try:
            c.request(method,path,json.dumps(body).encode() if body is not None else None,headers or self.auth)
            r=c.getresponse();return r.status,json.loads(r.read() or b'{}')
        finally:c.close()
    def test_template_and_operation_endpoints_auth_and_schema(self):
        self.assertEqual(self.request('/api/templates'),(200,{'enabled':True,'templates':[]}))
        self.assertEqual(self.request('/api/sandboxes','POST',{'template_id':'sdt-selected','request_id':'request-123'},self.mutate)[0],202)
        self.assertEqual(self.calls[-1],('create','sdt-selected',1800,'request-123'))
        self.assertEqual(self.request('/api/sandbox-operations/request-123')[0],200)
        self.assertEqual(self.calls[-1],('get','request-123'))
        for endpoint in ('/api/templates','/api/sandbox-operations/request-123'):
            self.assertEqual(self.request(endpoint,headers={'X-Aries-Proxy-Token':'wrong'})[0],401)
            self.assertEqual(self.request(endpoint+'?url=https://other')[0],400)
    def test_creation_fields_ttl_and_origin_validated_before_backend(self):
        base={'template_id':'sdt-selected','request_id':'request-123'}
        for body in ({},{**base,'template_id':None},{**base,'ttl_seconds':None},{**base,'ttl_seconds':True},{**base,'ttl_seconds':299},{**base,'cpu':2},{**base,'api_url':'https://evil'}):
            with self.subTest(body=body):self.assertEqual(self.request('/api/sandboxes','POST',body,self.mutate)[0],400)
        self.assertEqual(self.request('/api/sandboxes','POST',base,{**self.mutate,'Origin':'https://evil'})[0],403)
        self.assertEqual(self.calls,[])


if __name__=='__main__':unittest.main()
