import json,unittest,tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
import test_service
from provider import Error
from sync_proxy import SyncProxy
class ManagementTests(unittest.TestCase):
    setUp=test_service.ServiceTests.setUp
    tearDown=test_service.ServiceTests.tearDown
    request=test_service.ServiceTests.request
    def test_delete_auth_confirmation_and_strict_fields(self):
        backend=Mock();backend.create.return_value={'request_id':'delete-test-0001','state':'validating'};self.server.deletions=backend
        b={'sandbox_id':'sid-one','confirm_sandbox_id':'sid-one','request_id':'delete-test-0001'}
        self.assertEqual(self.request('/api/sandbox-deletions','POST',b,{})[0],401)
        self.assertEqual(self.request('/api/sandbox-deletions','POST',b,self.auth)[0],403)
        self.assertEqual(self.request('/api/sandbox-deletions','POST',{**b,'api_url':'https://wrong'},self.mutation)[0],400)
        self.assertEqual(self.request('/api/sandbox-deletions','POST',{**b,'confirm_sandbox_id':'wrong-sid'},self.mutation)[0],400)
        backend.create.assert_not_called()
        status,_,raw=self.request('/api/sandbox-deletions','POST',b,self.mutation)
        self.assertEqual(status,202);backend.create.assert_called_once_with('sid-one','sid-one','delete-test-0001')
        backend.get.return_value={'state':'stopped'}
        self.assertEqual(self.request('/api/sandbox-deletions/delete-test-0001')[0],200)
        backend.get.assert_called_once_with('delete-test-0001')
    def test_sync_strict_path_and_fields_keep_browser_from_choosing_routes(self):
        self.server.sync_proxy=Mock();self.server.sync_proxy.call.return_value={'ok':True}
        self.assertEqual(self.request('/api/template-sync/preview','POST',{'template_id':'t','build_id':'b','image':'bad'},self.mutation)[0],400)
        self.assertEqual(self.request('/api/template-sync/preview','POST',{'template_id':'t','build_id':'b'},self.auth)[0],403)
        self.server.sync_proxy.call.assert_not_called()
        self.assertEqual(self.request('/api/template-sync/preview','POST',{'template_id':'t','build_id':'b'},self.mutation)[0],200)
        self.server.sync_proxy.call.assert_called_once_with('POST','/api/preview',{'template_id':'t','build_id':'b'})
        self.assertEqual(self.request('/api/template-sync/source-templates?url=bad')[0],400)
    def test_sync_submission_requires_exact_plan_rid_and_origin_before_proxy(self):
        self.server.sync_proxy=Mock();self.server.sync_proxy.call.return_value={'request_id':'sync-request-123','state':'queued'}
        base={'request_id':'sync-request-123','plan_id':'a'*64}
        for payload in ({},{**base,'plan_id':None},{**base,'plan_id':'short'},{**base,'plan_id':'A'*64},
                        {**base,'request_id':'bad'},{**base,'image':'not-browser-controlled'}):
            self.assertEqual(self.request('/api/template-sync/sync-jobs','POST',payload,self.mutation)[0],400)
        self.assertEqual(self.request('/api/template-sync/sync-jobs','POST',base,{**self.mutation,'Origin':'https://evil'})[0],403)
        self.server.sync_proxy.call.assert_not_called()
        self.assertEqual(self.request('/api/template-sync/sync-jobs','POST',base,self.mutation)[0],202)
        self.server.sync_proxy.call.assert_called_once_with('POST','/api/sync-jobs',base)
    def test_sync_get_head_and_unknown_response_never_trigger_post_retry(self):
        self.server.sync_proxy=Mock();self.server.sync_proxy.call.return_value={'request_id':'sync-request-123','state':'unknown'}
        for method in ('GET','HEAD'):
            self.assertEqual(self.request('/api/template-sync/sync-jobs/sync-request-123',method)[0],200)
        self.assertEqual([call.args[0]for call in self.server.sync_proxy.call.call_args_list],['GET','GET'])
        self.server.sync_proxy.call.side_effect=Error('template_sync_result_unconfirmed',502)
        status,_,body=self.request('/api/template-sync/sync-jobs','POST',{'request_id':'sync-request-123','plan_id':'a'*64},self.mutation)
        self.assertEqual(status,502);self.assertEqual(json.loads(body)['error'],'template_sync_result_unconfirmed')
        self.assertEqual(self.server.sync_proxy.call.call_count,3)

class ProxyTests(unittest.TestCase):
    def test_sync_proxy_missing_config_and_forbidden_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=SyncProxy(Path(tmp)/'token')
            for method,path in [('POST','/api/evil'),('GET','https://evil'),('GET','/api/sync-jobs/a/../../')]:
                with self.assertRaises(Error)as e:p.call(method,path,{})
                self.assertEqual(e.exception.code,'sync_path_forbidden')
            with self.assertRaises(Error)as e:p.call('GET','/api/source-templates')
            self.assertEqual(e.exception.code,'template_sync_not_configured')
    def token(self,root):
        path=Path(root)/'proxy-token';path.write_text('private-token-'+'x'*40);path.chmod(0o600);return path
    def connection(self,raw=b'{}',status=200,failure=None):
        calls=[]
        class Connection:
            def __init__(self,host,port,**kw):calls.append(('connect',host,port,kw))
            def request(self,method,path,**kw):calls.append(('request',method,path,kw))
            def getresponse(self):
                if failure:raise failure
                return NS(status=status,read=lambda n:raw[:n])
            def close(self):calls.append(('close',))
        return Connection,calls
    def test_fixed_loopback_token_scope_and_single_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=self.token(tmp);proxy=SyncProxy(path);connection,calls=self.connection(b'{"state":"queued"}',202)
            with patch('sync_proxy.http.client.HTTPConnection',connection):
                self.assertEqual(proxy.call('POST','/api/sync-jobs',{'request_id':'sync-request-123','plan_id':'a'*64}),{'state':'queued'})
            self.assertEqual(calls[0],('connect','127.0.0.1',19531,{'timeout':90}))
            self.assertEqual(calls[1][1:3],('POST','/api/sync-jobs'))
            self.assertEqual(calls[1][3]['headers']['X-Aries-Proxy-Token'],path.read_text())
            self.assertEqual(calls[-1],('close',));self.assertEqual(len(calls),3)
    def test_timeout_is_unknown_for_mutating_submission_and_does_not_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            proxy=SyncProxy(self.token(tmp));connection,calls=self.connection(failure=TimeoutError('DO-NOT-EXPOSE'))
            with patch('sync_proxy.http.client.HTTPConnection',connection):
                with self.assertRaises(Error)as caught:proxy.call('POST','/api/sync-jobs',{'request_id':'sync-request-123'})
            self.assertEqual(caught.exception.code,'template_sync_result_unconfirmed')
            self.assertNotIn('DO-NOT-EXPOSE',str(caught.exception));self.assertEqual(len(calls),3)
    def test_corrupt_private_token_stops_before_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=self.token(tmp);proxy=SyncProxy(path)
            for content,mode in [('x'*40,0o644),('not valid\n',0o600)]:
                path.write_text(content);path.chmod(mode)
                with patch('sync_proxy.http.client.HTTPConnection')as connect:
                    with self.assertRaises(Error)as caught:proxy.call('POST','/api/sync-jobs',{})
                    self.assertEqual(caught.exception.code,'template_sync_not_configured');connect.assert_not_called()
    def test_response_limits_and_errors_are_sanitized_without_redirects(self):
        with tempfile.TemporaryDirectory() as tmp:
            proxy=SyncProxy(self.token(tmp))
            for raw,status,expected in [(b'[]',200,'template_sync_invalid_response'),(b'bad json',200,'template_sync_invalid_response'),
                (b'x'*((4<<20)+1),200,'template_sync_response_too_large'),
                (b'{"error":"private secret / token"}',503,'template_sync_request_failed'),
                (b'{"error":"sync_plan_blocked"}',409,'sync_plan_blocked')]:
                connection,calls=self.connection(raw,status)
                with patch('sync_proxy.http.client.HTTPConnection',connection):
                    with self.assertRaises(Error)as caught:proxy.call('POST','/api/sync-jobs',{})
                self.assertEqual(caught.exception.code,expected);self.assertEqual(len(calls),3)
