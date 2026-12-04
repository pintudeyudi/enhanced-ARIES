"""Provider tests: fake HTTPS and fake SDK only; no sandbox is contacted."""
import contextlib
import importlib.metadata
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import patch

import provider as p


def sdk_modules(constructor=None):
    modules = {name: ModuleType(name) for name in (
        'e2b', 'e2b.connection_config', 'e2b.sandbox.commands.command_handle',
        'packaging', 'packaging.version')}
    modules['e2b'].Sandbox = constructor
    modules['e2b.connection_config'].ConnectionConfig = lambda **kw: NS(**kw)
    modules['e2b.sandbox.commands.command_handle'].PtySize = lambda **kw: NS(**kw)
    modules['packaging.version'].Version = lambda value: value
    return modules


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'config.json'
        self.path.write_text(json.dumps({'api_url': p.API, 'domain': p.DOMAIN,
                                         'api_key': 'fake-api-key-123'}))
        self.path.chmod(0o600)
        self.client = p.TencentClient(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def assert_error(self, code, fn, *args, **kw):
        with self.assertRaises(p.Error) as caught:
            fn(*args, **kw)
        self.assertEqual(caught.exception.code, code)

    def http(self, data, status=200, headers=()):
        calls = []
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        class Connection:
            def __init__(self, host, **kw): calls.append(('connect', host, kw))
            def request(self, method, path, **kw): calls.append(('request', method, path, kw))
            def getresponse(self): return NS(status=status, read=lambda n: raw[:n], getheaders=lambda: headers)
            def close(self): calls.append(('close',))
        return patch.object(p.http.client, 'HTTPSConnection', Connection), calls

    def test_https_fixed_endpoint_get_and_bounded_encoded_cursor(self):
        mock, calls = self.http([{'sandboxID': 'sid', 'state': 'running', 'memoryMB': 1024}],
                                headers=[('X-Next-Token', 'next-value')])
        with mock:
            result = self.client.list('value&nextToken=evil')
        self.assertEqual(calls[0][1], p.HOST)
        self.assertEqual(calls[1][1:3], ('GET', '/v2/sandboxes?limit=50&nextToken=value%26nextToken%3Devil'))
        self.assertEqual(calls[-1], ('close',))
        self.assertEqual(result['next_cursor'], 'next-value')
        self.assert_error('invalid_cursor', self.client.list, 'x' * 4097)
        self.assert_error('invalid_cursor', self.client.list, 'x\n')

    def test_http_errors_no_retry_redirect_or_response_body_exposure(self):
        for status, expected in [(302, 'tencent_api_unavailable'), (401, 'tencent_credential_rejected'),
                                 (404, 'sandbox_not_found'), (503, 'tencent_api_unavailable')]:
            with self.subTest(status=status):
                mock, calls = self.http({'secret': 'DO-NOT-PRINT'}, status)
                with mock: self.assert_error(expected, self.client.get, '/sandboxes/sid')
                self.assertEqual(sum(c[0] == 'request' for c in calls), 1)
                self.assertEqual(calls[-1], ('close',))
        for raw, expected in [(b'x' * ((4 << 20) + 1), 'provider_response_too_large'),
                              (b'invalid-json', 'tencent_api_unreachable')]:
            mock, _ = self.http(raw)
            with mock: self.assert_error(expected, self.client.get, '/sandboxes/sid')

    def test_listing_projects_fields_and_rejects_nested_or_bad_scalars(self):
        row = {'sandboxID': 'sid', 'state': 'running', 'templateID': 'template',
               'envdAccessToken': 'DO-NOT-PRINT', 'metadata': {'secret': 'DO-NOT-PRINT'}}
        with patch.object(self.client, 'get', return_value=([row], {})):
            result = self.client.list()
        self.assertNotIn('DO-NOT-PRINT', json.dumps(result))
        for field, value in [('templateID', {'nested': 'secret'}), ('state', []),
                             ('memoryMB', True), ('cpuCount', -1), ('endAt', '\n')]:
            with self.subTest(field=field), patch.object(self.client, 'get', return_value=([{**row, field:value}], {})):
                self.assert_error('invalid_tencent_listing', self.client.list)

    def test_private_configuration_and_endpoint_are_required(self):
        self.path.chmod(0o644)
        self.assert_error('private_file_permissions_required', p.TencentClient, self.path)
        self.path.chmod(0o600)
        self.path.write_text(json.dumps({'api_url': 'https://evil.example', 'api_key': 'key'}))
        self.assert_error('unapproved_tencent_endpoint', p.TencentClient, self.path)
        self.path.write_text(json.dumps({'api_url': p.API, 'api_key': 'key\r\nheader:bad'}))
        self.assert_error('invalid_credential', p.TencentClient, self.path)

    def test_construct_existing_sdk_from_get_without_connect_or_lifecycle_request(self):
        data = {'sandboxID': 'sid', 'state': 'running', 'domain': p.DOMAIN,
                'envdVersion': '0.4.2', 'envdAccessToken': 'fake-envd-token',
                'trafficAccessToken': 'fake-traffic-token'}
        built = []
        def construct(**kw):
            built.append(kw)
            return NS(sandbox_id=kw['sandbox_id'], sandbox_domain=kw['sandbox_domain'],
                      envd_api_url='https://49983-sid.' + p.DOMAIN)
        mock, calls = self.http(data)
        with mock, patch.dict('sys.modules', sdk_modules(construct)), \
                patch('importlib.metadata.version', return_value='2.58.0'), \
                patch.dict(os.environ, {}, clear=True):
            box = self.client.connect('sid')
        self.assertEqual(box.sandbox_id, 'sid')
        self.assertEqual([(c[1],c[2]) for c in calls if c[0]=='request'], [('GET','/sandboxes/sid')])
        self.assertEqual(len(built), 1)
        cc = built[0]['connection_config']
        self.assertEqual((cc.api_url, cc.retries, cc.debug, cc.http_version), (p.API, 0, False, '1.1'))
        self.assertEqual(cc.extra_sandbox_headers['E2b-Sandbox-Id'], 'sid')
        self.assertEqual(self.client.redact('fake-envd-token fake-traffic-token'), '[REDACTED] [REDACTED]')

    def test_connect_fails_closed_for_metadata_or_ambient_route(self):
        data = {'sandboxID': 'sid', 'state': 'running', 'domain': p.DOMAIN,
                'envdVersion': '0.4.2', 'envdAccessToken': 'fake-envd-token'}
        for changes, expected in [({'state':'paused'},'sandbox_not_running'),
                                  ({'domain':'production.example'},'sandbox_domain_unconfirmed'),
                                  ({'envdAccessToken':None},'envd_token_unconfirmed'),
                                  ({'envdVersion':'unknown'},'envd_version_unconfirmed')]:
            with self.subTest(changes=changes), patch.object(self.client,'info',return_value={**data,**changes}):
                self.assert_error(expected,self.client.connect,'sid')
        with patch.object(self.client,'info',return_value=data), patch.dict(os.environ, {'E2B_SANDBOX_URL':'https://other'}):
            self.assert_error('ambient_sandbox_route_forbidden', self.client.connect,'sid')

    def test_stream_redaction_short_prompt_and_split_secrets(self):
        self.client.secrets = {'abcd-secret', 'other-token'}
        self.assertEqual(self.client.redact_chunk('', 'root@box:/# '), ('root@box:/# ', ''))
        self.assertEqual(self.client.redact_chunk('', 'abcd-secret'), ('[REDACTED]', ''))
        pending = ''; output = ''
        for chunk in ['ok ab', 'cd-se', 'cret and oth', 'er-token done']:
            visible, pending = self.client.redact_chunk(pending,chunk)
            output += visible
        visible, pending = self.client.redact_chunk(pending,'',final=True)
        self.assertEqual(output+visible, 'ok [REDACTED] and [REDACTED] done')
        self.assertEqual(pending,'')

    def test_regional_contract_lists_paused_tencent_without_loading_account_credentials(self):
        # Shape observed from the read-only Tencent API probe, with opaque
        # identifiers replaced. A paused instance is shown but never resumed.
        row={'sandboxID':'tencent-existing','templateID':'sdt-existing',
             'state':'paused','cpuCount':2,'memoryMB':4096,
             'startedAt':'2026-08-27T11:20:14+08:00',
             'endAt':'2077-01-01T00:00:00Z'}
        mock,calls=self.http([row])
        with mock,patch.dict(os.environ,{'TENCENTCLOUD_SECRET_ID':'unused-account-id',
                                        'TENCENTCLOUD_SECRET_KEY':'unused-account-key'},clear=True):
            result=self.client.list()
        self.assertEqual(result['provider'],'tencent')
        self.assertEqual(result['sandboxes'][0]['state'],'paused')
        request=next(c for c in calls if c[0]=='request')
        self.assertEqual(calls[0][1],'api.ap-guangzhou.tencentags.com')
        self.assertEqual(request[3]['headers'],{'X-API-Key':'fake-api-key-123','Accept':'application/json'})
        self.assertNotIn('unused-account',json.dumps(calls,default=str))
        tmp=Path(self.tmp.name)/'state'
        with patch.object(self.client,'list',return_value=result):
            self.assertFalse(p.Terminals(self.client,tmp).inventory()['sandboxes'][0]['connectable'])
        with patch.object(self.client,'info',return_value={**row,'domain':p.DOMAIN,
                          'envdVersion':'0.2.10','envdAccessToken':'fake-envd-token'}), \
                patch.dict('sys.modules',sdk_modules(lambda **kw:self.fail('paused instance constructed'))):
            self.assert_error('sandbox_not_running',self.client.connect,'tencent-existing')

    def test_cross_provider_region_and_missing_domain_are_rejected(self):
        for endpoint,domain in [('https://api.vefaas-e2b.sandbox-cn-beijing.volcapig.com',p.DOMAIN),
                                (p.API,'agentsandbox-gray.cn-southwest-2.myhuaweicloud.com'),
                                ('https://api.ap-shanghai.tencentags.com','ap-shanghai.tencentags.com')]:
            with self.subTest(endpoint=endpoint,domain=domain):
                self.path.write_text(json.dumps({'api_url':endpoint,'domain':domain,'api_key':'fake-key'}))
                self.assert_error('unapproved_tencent_endpoint',p.TencentClient,self.path)
        with patch.object(self.client,'info',return_value={'sandboxID':'sid','state':'running',
                          'envdVersion':'0.2.10','envdAccessToken':'fake-token'}):
            self.assert_error('sandbox_domain_unconfirmed',self.client.connect,'sid')

    def test_detail_identity_and_constructed_data_plane_are_checked(self):
        data={'sandboxID':'wrong-sid','state':'running','domain':p.DOMAIN,
              'envdVersion':'0.2.10','envdAccessToken':'fake-token'}
        mock,_=self.http(data)
        with mock:self.assert_error('sandbox_identity_mismatch',self.client.connect,'sid')
        data['sandboxID']='sid'
        def construct(**kw):
            return NS(sandbox_id='sid',sandbox_domain=p.DOMAIN,
                      envd_api_url='https://49983-sid.attacker.invalid')
        with patch.object(self.client,'info',return_value=data), \
                patch.dict('sys.modules',sdk_modules(construct)), \
                patch('importlib.metadata.version',return_value='2.58.0'), \
                patch.dict(os.environ,{},clear=True):
            self.assert_error('sandbox_domain_unconfirmed',self.client.connect,'sid')


class FakeHandle:
    def __init__(self, pid=321):
        self.pid=pid; self.finish=threading.Event(); self.started=threading.Event()
        self.chunks=[]; self.error=None; self.exit_code=0
    def wait(self, on_pty, on_stdout, on_stderr):
        self.started.set()
        if not self.finish.wait(5): raise RuntimeError('fake-test-timeout')
        for kind, data in self.chunks:
            {'pty':on_pty,'stdout':on_stdout,'stderr':on_stderr}[kind](data)
        if self.error: raise self.error
        return NS(exit_code=self.exit_code)


class FakeBox:
    def __init__(self):
        self.handle=FakeHandle(); self.calls=[]; self.processes=[]; self.kill_result=True
        self.create_error=None; self.kill_error=None
        self.create_gate=None; self.list_gate=None; self.input_gate=None
        self.create_entered=threading.Event(); self.list_entered=threading.Event(); self.input_entered=threading.Event()
        self.pty=NS(create=self.create,kill=self.kill,send_stdin=self.send_stdin,resize=self.resize)
        self.commands=NS(list=self.list)
    def create(self, size, **kw):
        self.calls.append(('create',size,kw)); self.create_entered.set()
        if self.create_gate: self.create_gate.wait(3)
        if self.create_error: raise self.create_error
        self.processes=[NS(pid=self.handle.pid,envs=kw['envs'])]
        return self.handle
    def list(self, **kw):
        self.calls.append(('list',kw)); self.list_entered.set()
        if self.list_gate: self.list_gate.wait(3)
        return self.processes
    def kill(self, pid, **kw):
        self.calls.append(('kill',pid,kw))
        if self.kill_error: raise self.kill_error
        if self.kill_result is True:
            self.processes=[]; self.handle.finish.set()
        return self.kill_result
    def send_stdin(self,pid,data,**kw):
        self.calls.append(('input',pid,data,kw)); self.input_entered.set()
        if self.input_gate:self.input_gate.wait(3)
    def resize(self,pid,size,**kw):self.calls.append(('resize',pid,size,kw))


class FakeClient:
    redact=p.TencentClient.redact
    redact_chunk=p.TencentClient.redact_chunk
    def __init__(self):
        self.secrets={'fake-api-secret-123'}; self.secret_lock=threading.RLock()
        self.box=FakeBox(); self.calls=[]; self.connect_gate=None; self.connect_error=None
        self.connect_entered=threading.Event()
    def connect(self,sid):
        self.calls.append(sid); self.connect_entered.set()
        if self.connect_gate:self.connect_gate.wait(3)
        if self.connect_error:raise self.connect_error
        return self.box
    def list(self,cursor):return {'sandboxes':[{'id':'sid','state':'running'}],'next_cursor':None}


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)/'state'
        self.client=FakeClient(); self.box=self.client.box
        self.term=p.Terminals(self.client,self.root)
        self.patch=patch.dict('sys.modules',sdk_modules()); self.patch.start()
        self.threads=[]
    def tearDown(self):
        for event in (self.client.connect_gate,self.box.create_gate,self.box.list_gate,self.box.input_gate):
            if event:event.set()
        self.box.handle.finish.set()
        for thread in self.threads:thread.join(2)
        deadline=time.monotonic()+2
        while (self.term.creating or any('handle' in s for s in self.term.sessions.values())) and time.monotonic()<deadline:time.sleep(.005)
        self.patch.stop(); self.tmp.cleanup()
    def async_call(self,fn,*args):
        result=[]
        def call():
            try:result.append(fn(*args))
            except Exception as error:result.append(error)
        thread=threading.Thread(target=call);thread.start();self.threads.append(thread)
        return thread,result
    def joined(self,thread,result):
        thread.join(2);self.assertFalse(thread.is_alive());self.assertEqual(len(result),1);return result[0]
    def assert_error(self,code,fn,*args):
        with self.assertRaises(p.Error) as caught:fn(*args)
        self.assertEqual(caught.exception.code,code)
    def opened(self):
        result=self.term.open('sid');self.assertTrue(self.box.handle.started.wait(1));return result['id']
    def finish(self):
        self.box.handle.finish.set();deadline=time.monotonic()+2
        while any('handle' in s for s in self.term.sessions.values()) and time.monotonic()<deadline:time.sleep(.005)
        self.assertFalse(any('handle' in s for s in self.term.sessions.values()))
    def count(self,kind):return sum(c[0]==kind for c in self.box.calls)
    def recovered(self,pid=321):
        record={'id':'tencent-recovered','sid':'sid','state':'unknown','pid':pid,
                'created_at':'2026-11-09','marker':'tencent-recovered','reason':'terminal_open_unconfirmed'}
        p.atomic(self.root/'sessions.private.json',{'sessions':[record]})
        self.term=p.Terminals(self.client,self.root);return record['id']

    def test_one_create_with_concurrent_open_and_idempotent_running_open(self):
        self.client.connect_gate=threading.Event()
        thread,result=self.async_call(self.term.open,'sid')
        self.assertTrue(self.client.connect_entered.wait(1))
        self.assert_error('terminal_opening',self.term.open,'sid')
        self.client.connect_gate.set();opened=self.joined(thread,result)
        self.assertEqual(self.term.open('sid')['id'],opened['id'])
        self.assertEqual(self.count('create'),1)
        kw=next(c[2] for c in self.box.calls if c[0]=='create')
        self.assertEqual((kw['timeout'],kw['request_timeout'],kw['user'],kw['cwd']),(3600,15,'root','/'))
        self.assertEqual(kw['envs'],{'ARIES_TENCENT_TERMINAL_SESSION':opened['id']})

    def test_connect_failure_closed_and_create_failure_unknown_no_retry(self):
        self.client.connect_error=p.Error('sandbox_not_found',404)
        self.assert_error('sandbox_not_found',self.term.open,'sid')
        self.assertEqual(self.count('create'),0)
        self.assertEqual(json.loads((self.root/'sessions.private.json').read_text())['sessions'],[])
        self.client.connect_error=None;self.box.create_error=TimeoutError('lost-response')
        self.assert_error('terminal_open_unconfirmed',self.term.open,'sid')
        self.assertEqual(self.count('create'),1)
        restarted=p.Terminals(self.client,self.root)
        self.assert_error('terminal_state_unconfirmed',restarted.open,'sid')
        self.assertEqual(self.count('create'),1)
        row=restarted.inventory()['sandboxes'][0]
        self.assertFalse(row['connectable']);self.assertEqual(row['terminal_state'],'unknown')
        self.assertIn(row['terminal_id'],restarted.sessions)

    def test_concurrent_close_signals_once_and_checks_marker(self):
        tid=self.opened();self.box.list_gate=threading.Event()
        first,a=self.async_call(self.term.close,tid);self.assertTrue(self.box.list_entered.wait(1))
        second,b=self.async_call(self.term.close,tid)
        self.box.list_gate.set()
        self.assertEqual(self.joined(first,a)['state'],'closed')
        self.assertEqual(self.joined(second,b)['state'],'closed')
        self.assertEqual(self.count('kill'),1);self.assertEqual(self.count('list'),1)

    def test_pid_reuse_marker_mismatch_never_signals(self):
        tid=self.opened();self.box.processes=[NS(pid=321,envs={'ARIES_TENCENT_TERMINAL_SESSION':'another'})]
        self.assert_error('terminal_identity_unconfirmed',self.term.close,tid)
        self.assertEqual(self.count('kill'),0);self.assertEqual(self.term.sessions[tid]['state'],'unknown')

    def test_close_unknown_result_or_exception_persisted_without_retry(self):
        tid=self.opened();self.box.kill_result=None
        self.assert_error('terminal_close_unconfirmed',self.term.close,tid)
        self.assertEqual(self.count('kill'),1)
        record=json.loads((self.root/'sessions.private.json').read_text())['sessions'][0]
        self.assertEqual(record['state'],'unknown')
        self.assertNotIn('box',record);self.assertNotIn('data',record)
        self.box.kill_error=TimeoutError('secret-error')
        self.assert_error('terminal_close_unconfirmed',self.term.close,tid)
        self.assertEqual(self.count('kill'),2)

    def test_recovered_unknown_close_gets_box_and_verifies_exact_pid(self):
        tid=self.recovered();self.box.processes=[NS(pid=321,envs={'ARIES_TENCENT_TERMINAL_SESSION':tid})]
        self.assertEqual(self.term.close(tid)['state'],'closed')
        self.assertEqual(self.client.calls,['sid']);self.assertEqual(self.count('create'),0);self.assertEqual(self.count('kill'),1)

    def test_recovered_lost_create_uses_unique_marker_and_no_match_stays_unknown(self):
        tid=self.recovered(None)
        self.assert_error('terminal_identity_unconfirmed',self.term.close,tid)
        self.assertEqual(self.count('kill'),0);self.assertEqual(self.term.sessions[tid]['state'],'unknown')
        self.box.processes=[NS(pid=321,envs={'ARIES_TENCENT_TERMINAL_SESSION':tid})]
        self.assertEqual(self.term.close(tid)['state'],'closed')
        self.assertEqual(self.count('kill'),1);self.assertEqual(self.count('create'),0)

    def test_recovered_sandbox_missing_closes_without_signal(self):
        tid=self.recovered();self.client.connect_error=p.Error('sandbox_not_found',404)
        self.assertEqual(self.term.close(tid)['state'],'closed')
        self.assertEqual(self.count('list'),0);self.assertEqual(self.count('kill'),0)

    def test_input_and_close_serialized(self):
        tid=self.opened();self.box.input_gate=threading.Event()
        first,a=self.async_call(self.term.write,tid,'test\n');self.assertTrue(self.box.input_entered.wait(1))
        second,b=self.async_call(self.term.close,tid)
        self.assertFalse(self.box.list_entered.wait(.03))
        self.box.input_gate.set()
        self.assertEqual(self.joined(first,a),{'ok':True});self.assertEqual(self.joined(second,b)['state'],'closed')
        self.assert_error('terminal_not_running',self.term.write,tid,'again')
        self.assertEqual(self.count('input'),1)

    def test_shutdown_while_connect_inflight_does_not_create(self):
        self.client.connect_gate=threading.Event()
        opening,a=self.async_call(self.term.open,'sid');self.assertTrue(self.client.connect_entered.wait(1))
        shutting,b=self.async_call(self.term.shutdown)
        deadline=time.monotonic()+1
        while not self.term.stopping and time.monotonic()<deadline:time.sleep(.001)
        self.client.connect_gate.set()
        self.assertEqual(self.joined(opening,a).code,'service_stopping');self.joined(shutting,b)
        self.assertEqual(self.count('create'),0)

    def test_shutdown_while_create_inflight_closes_one_marked_pty(self):
        self.box.create_gate=threading.Event()
        opening,a=self.async_call(self.term.open,'sid');self.assertTrue(self.box.create_entered.wait(1))
        shutting,b=self.async_call(self.term.shutdown)
        deadline=time.monotonic()+1
        while not self.term.stopping and time.monotonic()<deadline:time.sleep(.001)
        self.box.create_gate.set()
        self.assertEqual(self.joined(opening,a).code,'service_stopping');self.joined(shutting,b)
        self.assertEqual(self.count('create'),1);self.assertEqual(self.count('kill'),1)

    def test_open_timeout_keeps_unknown_barrier_and_closes_late_handle_once(self):
        self.box.create_gate=threading.Event()
        with patch.object(p,'CREATE_WAIT_SECONDS',.02):
            self.assert_error('terminal_open_unconfirmed',self.term.open,'sid')
        tid=next(iter(self.term.sessions))
        self.assertEqual(self.term.sessions[tid]['state'],'unknown')
        self.assertEqual(self.term.creating,1)
        self.assert_error('terminal_state_unconfirmed',self.term.open,'sid')
        # Empty list while original create is still outstanding must not unlock.
        self.assert_error('terminal_identity_unconfirmed',self.term.close,tid)
        self.assertEqual(self.count('create'),1);self.assertEqual(self.count('kill'),0)
        self.box.create_gate.set();deadline=time.monotonic()+2
        while self.term.creating and time.monotonic()<deadline:time.sleep(.005)
        self.assertEqual(self.term.creating,0)
        self.assertEqual(self.count('create'),1);self.assertEqual(self.count('kill'),1)
        self.assertEqual(self.term.sessions[tid]['state'],'closed')

    def test_open_timeout_then_late_error_remains_unknown_without_retry(self):
        self.box.create_gate=threading.Event();self.box.create_error=TimeoutError('lost-response')
        with patch.object(p,'CREATE_WAIT_SECONDS',.02):
            self.assert_error('terminal_open_unconfirmed',self.term.open,'sid')
        self.box.create_gate.set();deadline=time.monotonic()+2
        while self.term.creating and time.monotonic()<deadline:time.sleep(.005)
        self.assertEqual(self.term.creating,0);self.assertEqual(self.count('create'),1)
        self.assertEqual(self.count('kill'),0)
        self.assert_error('terminal_state_unconfirmed',self.term.open,'sid')

    def test_output_buffer_cursor_and_closed_large_output_drain(self):
        tid=self.opened();session=self.term.sessions[tid]
        with patch.object(p,'MAX_OUTPUT',20):self.term.append(session,'0123456789'*4)
        chunk=self.term.read(tid,0)
        self.assertTrue(chunk['truncated']);self.assertEqual(chunk['cursor'],40);self.assertEqual(len(chunk['output']),20)
        self.assert_error('invalid_cursor',self.term.read,tid,41)
        self.assert_error('invalid_number',self.term.read,tid,True)
        self.term.append(session,'z'*100000)
        self.finish()
        first=self.term.read(tid,20);self.assertEqual(len(first['output']),65536);self.assertFalse(first['closed'])
        last=self.term.read(tid,first['cursor']);self.assertTrue(last['closed']);self.assertEqual(first['output']+last['output'],'0123456789'*2+'z'*100000)

    def test_pump_decodes_split_utf8_and_redacts_split_secret_before_closed(self):
        self.box.handle.chunks=[('pty',b'\xe4\xb8'),('pty',b'\xad fake-api-'),('stdout','secret-123 tail')]
        tid=self.opened();self.finish()
        result=self.term.read(tid)
        self.assertEqual(result['output'],'中 [REDACTED] tail');self.assertTrue(result['closed'])
        self.assertEqual(result['exit_code'],0)

    def test_stream_failure_is_unknown_and_blocks_recreate(self):
        self.box.handle.error=TimeoutError('lost-stream');tid=self.opened();self.finish()
        self.assertEqual(self.term.sessions[tid]['state'],'unknown')
        self.assert_error('terminal_state_unconfirmed',self.term.open,'sid')
        self.assertIn('终端输出流已结束',self.term.read(tid)['output'])


if __name__=='__main__':unittest.main()
