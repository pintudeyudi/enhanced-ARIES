"""Check installed E2B constructor with fixtures; all socket connections denied."""
import contextlib,json,os,socket,tempfile
from pathlib import Path
from unittest.mock import patch
from provider import API,DOMAIN,TencentClient

def denied(*args,**kwargs):raise AssertionError('SDK constructor attempted network access')

with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
 stack.enter_context(patch.dict(os.environ,{},clear=True))
 stack.enter_context(patch.object(socket.socket,'connect',denied))
 stack.enter_context(patch.object(socket.socket,'connect_ex',denied))
 stack.enter_context(patch.object(socket,'getaddrinfo',denied))
 p=Path(directory)/'config.json'
 p.write_text(json.dumps({'api_url':API,'domain':DOMAIN,'api_key':'fixture-api-key'}));p.chmod(0o600)
 client=TencentClient(p)
 for version in ('0.2.10','0.2.11','0.5.14'):
  detail={'sandboxID':'fixture-sid','state':'running','domain':DOMAIN,'envdVersion':version,
          'envdAccessToken':'fixture-envd-token','trafficAccessToken':'fixture-traffic-token'}
  with patch.object(client,'info',return_value=detail):box=client.connect('fixture-sid')
  assert box.envd_api_url=='https://49983-fixture-sid.'+DOMAIN
  assert box.connection_config.sandbox_headers['X-Access-Token']=='fixture-envd-token'
  assert box.connection_config.sandbox_headers['E2b-Sandbox-Id']=='fixture-sid'
  assert box.traffic_access_token=='fixture-traffic-token'
 print(json.dumps({'sdk_constructor_checked':True,'envd_versions':['0.2.10','0.2.11','0.5.14'],'network_calls':0}))
