import tempfile,threading,unittest,json,urllib.request,urllib.error,hashlib
from pathlib import Path
from unittest.mock import patch
from server import Engine,Server,GrayError
class Provider:
 def redact(self,x):return str(x).replace('SECRET','[REDACTED]')
 def create(self,*args,**kw):return {'id':'owned-test','state':'running'}
 def acquire(self,*args):pass
 def release(self,*args):pass
 def delete(self,*args,**kw):return {'absence_confirmed':True}
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.e=Engine(Provider(),self.tmp.name)
 def tearDown(self):self.e.residents.close();self.tmp.cleanup()
 def test_no_endpoint_or_arbitrary_case_override(self):
  for extra in [{'api_url':'https://agentsandbox.cn-southwest-2.myhuaweicloud.com'},{'template_id':'other'},{'parameters':{'_smoke':True}},{'cases':['shell']}]:
   body={'kind':'resources','architecture':'x86','request_id':'x','cases':['io-seq-read'],**extra}
   with self.assertRaises(GrayError):self.e.start(body)
 def test_idempotency_and_completion(self):
  done=threading.Event()
  def suite(*args):done.wait(3);return {'status':'completed','cases':[]}
  with patch('server.run_suite',side_effect=suite):
   body={'kind':'resources','architecture':'x86','request_id':'same','cases':['cpu-sysbench-1']}
   a=self.e.start(body);b=self.e.start(body);self.assertEqual(a['id'],b['id'])
   with self.assertRaises(GrayError):self.e.start({**body,'architecture':'arm'})
   done.set()
   for _ in range(100):
    if self.e.get(a['id'])['status']=='completed':break
    threading.Event().wait(.01)
   j=self.e.get(a['id']);self.assertEqual(j['status'],'completed');self.assertTrue(j['cleanup']['absence_confirmed'])
 def test_native_idempotent_retry_works_while_capability_busy(self):
  body={'kind':'ppt_replay','architecture':'x86','request_id':'retry'}
  digest=hashlib.sha256(json.dumps(body,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
  self.e.jobs['existing']={**body,'id':'existing','status':'running','request_digest':digest}
  self.assertEqual(self.e.start(body)['id'],'existing')
 def test_native_progress_records_observed_turn_count(self):
  job={'id':'native-progress','kind':'ppt_replay','logs':[]}
  self.e.progress(job,{'event':'native_progress','message':'Harness 执行任务','progress':{'model':{'requests_completed':7}}})
  self.assertIn('7 / 64',job['progress']['message'])
 def test_cleanup_event_does_not_reset_native_completion(self):
  job={'id':'native-ended','kind':'ppt_replay','logs':[]}
  self.e.progress(job,{'event':'native_end','completed':1,'total':1})
  self.e.progress(job,{'event':'cleanup','message':'清理待核查'})
  self.assertEqual(job['progress']['percent'],100)
 def test_historical_attention_is_terminal_without_rewriting_evidence(self):
  job={'id':'old-ended','kind':'ppt_replay','status':'needs_attention','finished_at':'2026-11-13T08:45:28+00:00',
       'progress':{'percent':0,'message':'needs_attention'},'result':{'native_summary':{'tasks':[{'evaluation_status':'failed'}]}}}
  original=json.dumps(job,sort_keys=True)
  visible=self.e.public(job)
  self.assertTrue(visible['progress']['terminal']);self.assertIsNone(visible['progress']['percent'])
  self.assertIn('评分失败',visible['progress']['message']);self.assertEqual(json.dumps(job,sort_keys=True),original)
  job['reconciliation']={'status':'resolved','resource_cleanup':{'status':'unconfirmed'}}
  self.assertIn('后续任务已解阻',self.e.public(job)['progress']['message'])
 def test_proxy_auth_and_csrf_and_no_static_path_traversal(self):
  s=Server(('127.0.0.1',0),self.e,'a'*40,'https://console.example:9527')
  thread=threading.Thread(target=s.serve_forever,daemon=True);thread.start()
  def request(path,headers={},data=None):
   req=urllib.request.Request('http://127.0.0.1:'+str(s.server_port)+path,headers=headers,data=data)
   try:
    with urllib.request.urlopen(req) as r:return r.status,json.loads(r.read()) if '/api/' in path else r.read()
   except urllib.error.HTTPError as ex:return ex.code,ex.read()
  try:
   self.assertEqual(request('/api/state')[0],401)
   headers={'X-Aries-Proxy-Token':'a'*40}
   self.assertEqual(request('/api/state',headers)[0],200)
   self.assertEqual(request('/../server.py',headers)[0],404)
   mutate={**headers,'X-Aries-Console':'1','Content-Type':'application/json','Origin':'https://evil.example'}
   self.assertEqual(request('/api/jobs',mutate,b'{}')[0],403)
   mutate.pop('Origin');mutate.pop('X-Aries-Console')
   self.assertEqual(request('/api/jobs',mutate,b'{}')[0],403)
  finally:s.shutdown();s.server_close();thread.join()
 def test_async_creation_route_and_legacy_page_refresh(self):
  s=Server(('127.0.0.1',0),self.e,'a'*40,'https://console.example:9527')
  thread=threading.Thread(target=s.serve_forever,daemon=True);thread.start()
  body={'request_id':'request-1','architecture':'x86','ttl_seconds':1800}
  headers={'X-Aries-Proxy-Token':'a'*40,'X-Aries-Console':'1','Content-Type':'application/json'}
  opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
  try:
   with patch.object(self.e.sandbox_operations,'start',return_value={'id':'request-1','status':'queued'}) as start:
    req=urllib.request.Request('http://127.0.0.1:'+str(s.server_port)+'/api/sandbox-operations',data=json.dumps(body).encode(),headers=headers)
    with opener.open(req) as response:
     self.assertEqual(response.status,202);self.assertEqual(json.load(response)['operation']['status'],'queued')
    start.assert_called_once_with(body)
   req=urllib.request.Request('http://127.0.0.1:'+str(s.server_port)+'/api/sandboxes',data=b'{"architecture":"x86"}',headers=headers)
   with self.assertRaises(urllib.error.HTTPError) as error:opener.open(req)
   self.assertEqual(error.exception.code,409)
   self.assertEqual(json.load(error.exception)['error'],'console_refresh_required')
  finally:s.shutdown();s.server_close();thread.join()
 def test_residency_routes_and_failed_delete_preserve_renewal(self):
  s=Server(('127.0.0.1',0),self.e,'a'*40,'https://console.example:9527')
  thread=threading.Thread(target=s.serve_forever,daemon=True);thread.start()
  headers={'X-Aries-Proxy-Token':'a'*40,'X-Aries-Console':'1','Content-Type':'application/json'}
  opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
  def request(path,method,body):
   req=urllib.request.Request('http://127.0.0.1:'+str(s.server_port)+path,data=json.dumps(body).encode(),headers=headers,method=method)
   with opener.open(req) as response:return json.load(response)
  try:
   with patch.object(self.e.residents,'set',return_value={'sandbox_id':'box','enabled':True,'hours':4}) as enable:
    self.assertTrue(request('/api/sandboxes/box/residency','POST',{'hours':4})['residency']['enabled'])
    enable.assert_called_once_with('box',4)
   with patch.object(self.e.residents,'stop',return_value={'enabled':False}) as stop:
    request('/api/sandboxes/box/residency','DELETE',{})
    stop.assert_called_once_with('box')
   with patch.object(self.e.provider,'delete',side_effect=GrayError('sandbox_busy',409)), patch.object(self.e.residents,'stop') as stop:
    with self.assertRaises(urllib.error.HTTPError) as failure:request('/api/sandboxes/box','DELETE',{})
    self.assertEqual(failure.exception.code,409)
    stop.assert_not_called()
   with patch.object(self.e.provider,'delete',return_value={'absence_confirmed':True}), patch.object(self.e.residents,'stop') as stop:
    self.assertTrue(request('/api/sandboxes/box','DELETE',{})['absence_confirmed'])
    stop.assert_called_once_with('box')
   self.assertTrue(self.e.state()['features']['reusable_sandboxes'])
   self.assertTrue(self.e.state()['features']['resident_sandboxes'])
  finally:s.shutdown();s.server_close();thread.join()
if __name__=='__main__':unittest.main()
