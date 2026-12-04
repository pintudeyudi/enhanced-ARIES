import json,tempfile,threading,unittest,urllib.request,urllib.error
from pathlib import Path
from unittest.mock import Mock
from server import Server
class Routes(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.scripts=Mock();self.engine=Mock();self.server=Server(('127.0.0.1',0),self.engine,'a'*40,'https://console.example',Mock(),self.scripts);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.http=urllib.request.build_opener(urllib.request.ProxyHandler({}));self.rid='12345678-1234-1234-1234-123456789abc'
 def tearDown(self):self.server.shutdown();self.server.server_close();self.thread.join();self.temp.cleanup()
 def call(self,path,body=None,headers=None):
  h={'X-Aries-Proxy-Token':'a'*40,'X-Aries-Console':'1','Content-Type':'application/json','Origin':'https://console.example'};h.update(headers or {});r=urllib.request.Request('http://127.0.0.1:'+str(self.server.server_port)+path,headers=h,data=None if body is None else json.dumps(body).encode())
  try:
   with self.http.open(r) as f:return f.status,f.read(),dict(f.headers)
  except urllib.error.HTTPError as f:return f.code,f.read(),dict(f.headers)
 def test_scripts_dispatch_does_not_use_engine(self):
  self.scripts.inventory.return_value={'max_concurrency':200,'batches':[]};self.assertEqual(self.call('/api/script-batches')[0],200)
  b={'request_id':self.rid,'count':200,'script':{'mode':'inline','content':'printf hi'}};self.scripts.submit.return_value={'batch':b};self.assertEqual(self.call('/api/script-batches',b)[0],202);self.scripts.submit.assert_called_once_with(b);self.engine.start.assert_not_called()
  self.scripts.get.return_value={'batch':b};self.assertEqual(self.call('/api/script-batches/'+self.rid)[0],200);self.scripts.get.assert_called_once_with(self.rid)
 def test_cancel_reconcile_only_explicit_batch(self):
  for method in ['cancel','reconcile']:
   getattr(self.scripts,method).return_value={'batch':{'id':self.rid}};self.assertEqual(self.call('/api/script-batches/'+self.rid+'/'+method,{})[0],200);getattr(self.scripts,method).assert_called_once_with(self.rid)
  self.engine.cancel.assert_not_called();self.assertEqual(self.call('/api/script-batches/'+self.rid+'/cancel',{'all':True})[0],400)
 def test_download_has_attachment_content_type(self):
  for kind,ctype in [('json','application/json'),('csv','text/csv; charset=utf-8')]:
   p=Path(self.temp.name)/('result.'+kind);p.write_text('safe');self.scripts.artifact.return_value=(p,p.name,ctype);code,data,headers=self.call('/api/script-batches/'+self.rid+'/artifacts/'+kind);self.assertEqual(code,200);self.assertEqual(data,b'safe');self.assertIn('attachment;',headers['Content-Disposition'])
 def test_reject_query_cross_origin_and_unauthed(self):
  self.assertEqual(self.call('/api/script-batches?endpoint=production')[0],400)
  self.assertEqual(self.call('/api/script-batches',{}, {'Origin':'https://evil.test'})[0],403)
  self.assertEqual(self.call('/api/script-batches',None,{'X-Aries-Proxy-Token':'wrong'})[0],401);self.scripts.submit.assert_not_called()
 def test_missing_backend_keeps_health_working(self):
  self.server.script_batches=None;self.assertEqual(self.call('/api/script-batches')[0],503);self.assertEqual(self.call('/api/health')[0],200)
if __name__=='__main__':unittest.main()
