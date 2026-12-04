import hashlib,json,tempfile,threading,unittest,urllib.request,urllib.error
from pathlib import Path
from unittest.mock import Mock
from server import Server

class Routes(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.parallel=Mock()
  self.engine=Mock();self.server=Server(('127.0.0.1',0),self.engine,'a'*40,'https://console.example',self.parallel)
  self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
  self.http=urllib.request.build_opener(urllib.request.ProxyHandler({}))
 def tearDown(self):
  self.server.shutdown();self.server.server_close();self.thread.join();self.tmp.cleanup()
 def call(self,path,body=None,headers=None):
  h={'X-Aries-Proxy-Token':'a'*40,'X-Aries-Console':'1','Content-Type':'application/json','Origin':'https://console.example'}
  if headers:h.update(headers)
  req=urllib.request.Request('http://127.0.0.1:'+str(self.server.server_port)+path,headers=h,data=None if body is None else json.dumps(body).encode())
  try:
   with self.http.open(req) as r:return r.status,r.read()
  except urllib.error.HTTPError as e:return e.code,e.read()
 def test_isolated_routes_and_batch(self):
  self.parallel.inventory.return_value={'available':True,'max_concurrency':100}
  self.assertEqual(self.call('/api/concurrent-replays')[0],200)
  body={'request_id':'12345678-1234-1234-1234-123456789abc','architectures':['x86','arm']}
  self.parallel.submit.return_value={'batch':body,'jobs':[]}
  code,raw=self.call('/api/concurrent-replays',body);self.assertEqual(code,202)
  self.parallel.submit.assert_called_once_with(body);self.engine.start.assert_not_called()
  self.parallel.get_batch.return_value={'batch':body,'jobs':[]}
  self.assertEqual(self.call('/api/concurrent-replays/batches/'+body['request_id'])[0],200)
  self.parallel.get_job.return_value={'id':'parallel-test','status':'completed'}
  self.assertEqual(json.loads(self.call('/api/concurrent-replays/jobs/parallel-test')[1])['job']['id'],'parallel-test')
 def test_hundred_member_batch_route_preserves_full_request(self):
  body={'request_id':'12345678-1234-1234-1234-123456789abc','architectures':['x86','arm']*50}
  self.parallel.submit.return_value={'batch':body,'jobs':[]}
  code,raw=self.call('/api/concurrent-replays',body)
  self.assertEqual(code,202);self.parallel.submit.assert_called_once_with(body)
 def test_actions_and_security(self):
  base='/api/concurrent-replays/jobs/parallel-test'
  self.parallel.cancel.return_value={'status':'cancelling'}
  self.assertEqual(self.call(base+'/cancel',{})[0],200)
  self.parallel.cancel.assert_called_once_with('parallel-test');self.engine.cancel.assert_not_called()
  self.parallel.reconcile.return_value={'status':'resolved'}
  self.assertEqual(self.call(base+'/reconcile',{})[0],200)
  for path,body,headers,status in [('/api/concurrent-replays',{}, {'Origin':'https://evil.example'},403),('/api/concurrent-replays',None,{'X-Aries-Proxy-Token':'wrong'},401),(base+'/cancel',{'delete':True},{},400),('/api/concurrent-replays?endpoint=evil',None,{},400)]:
   self.assertEqual(self.call(path,body,headers)[0],status)
 def test_artifact_hash_and_attachment(self):
  p=Path(self.tmp.name)/'report.json';p.write_bytes(b'{"safe":true}')
  digest=hashlib.sha256(p.read_bytes()).hexdigest();self.parallel.artifact.return_value=(p,'report.json')
  self.assertEqual(self.call('/api/concurrent-replays/jobs/parallel-test/artifacts/'+digest),(200,p.read_bytes()))
  self.assertEqual(self.call('/api/concurrent-replays/jobs/parallel-test/artifacts/'+'a'*64)[0],409)
 def test_optional_backend_does_not_break_existing_health(self):
  self.server.concurrent_replays=None
  self.assertEqual(self.call('/api/concurrent-replays')[0],503)
  self.assertEqual(self.call('/api/health')[0],200)

if __name__=='__main__':unittest.main()
