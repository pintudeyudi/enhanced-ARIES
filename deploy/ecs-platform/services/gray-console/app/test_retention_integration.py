"""Real provider + durable operation lifecycle, with the cloud boundary mocked."""
import json,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from gray_provider import GrayProvider
from sandbox_operations import SandboxOperations
from server import public_sandbox
from test_gray_provider import config,detail,tokens

class NotFoundException(Exception):pass

class RetentionIntegrationTests(unittest.TestCase):
    def test_retained_failure_restart_recheck_then_explicit_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);cfg=root/'provider.private.json';cfg.write_text(json.dumps(config()));cfg.chmod(0o600)
            p=GrayProvider(cfg,root/'provider');calls=[];alive=False;healthy=False
            d={**detail(),'endAt':'2026-11-13T05:00:00+00:00'}
            def request(method,path,payload=None,**kw):
                nonlocal alive
                calls.append((method,path,payload))
                if (method,path)==('POST','/sandboxes'):
                    alive=True;d['metadata']=payload['metadata'];return 201,tokens()
                if (method,path)==('GET','/sandboxes/sandbox-one'):
                    return (200,dict(d))if alive else(404,None)
                if (method,path)==('DELETE','/sandboxes/sandbox-one'):
                    alive=False;return 204,None
                raise AssertionError('unexpected lifecycle mutation or endpoint: '+method+' '+path)
            def command(cmd,**kw):
                self.assertEqual(cmd,'uname -m')
                if not healthy:raise NotFoundException('sandbox not found\n')
                return SimpleNamespace(exit_code=0,stdout='x86_64\n',stderr='')
            sdk=SimpleNamespace(commands=SimpleNamespace(run=Mock(side_effect=command)))
            def wire(provider):
                provider._request=Mock(side_effect=request)
                provider._template_gate=Mock(side_effect=lambda t:t)
                provider._sdk=Mock(return_value=sdk)
            def settled(ops,status):
                deadline=time.monotonic()+4
                while time.monotonic()<deadline:
                    row=ops.get('retention-integration')
                    if row['status']==status and not ops.busy():return row
                    time.sleep(.01)
                self.fail('not settled: '+str(row))
            wire(p);ops=SandboxOperations(p,root/'operations',public_sandbox)
            ops.start({'request_id':'retention-integration','architecture':'x86','ttl_seconds':1800})
            row=settled(ops,'connection_failed')
            self.assertTrue(alive);self.assertTrue(row['diagnostic_retained'])
            self.assertEqual(row['sandbox']['expires_at'],d['endAt'])
            self.assertEqual(row['connection_check']['message'],'sandbox not found\n')
            self.assertFalse(row['sandbox']['can_benchmark']);self.assertFalse(row['sandbox']['can_connect'])
            self.assertEqual([c[0]for c in calls if c[0]!='GET'],['POST'])
            # Restart reads the durable retained identity; no repeated creation.
            p2=GrayProvider(cfg,root/'provider');wire(p2)
            ops2=SandboxOperations(p2,root/'operations',public_sandbox)
            row=settled(ops2,'connection_failed')
            ops2.recheck_connection('retention-integration');settled(ops2,'connection_failed')
            self.assertEqual([c[0]for c in calls if c[0]!='GET'],['POST'])
            healthy=True
            ops2.recheck_connection('retention-integration');row=settled(ops2,'ready')
            self.assertFalse(row['diagnostic_retained']);self.assertTrue(row['sandbox']['can_benchmark'])
            self.assertTrue(row['sandbox']['can_connect']);self.assertEqual(row['sandbox']['expires_at'],d['endAt'])
            self.assertEqual([c[0]for c in calls if c[0]!='GET'],['POST'])
            p2.delete('sandbox-one');row=ops2.get('retention-integration')
            self.assertEqual(row['status'],'failed');self.assertIsNone(row['sandbox'])
            self.assertTrue(row['absence_confirmed']);self.assertFalse(alive)
            self.assertEqual([c[0]for c in calls if c[0]!='GET'],['POST','DELETE'])

if __name__=='__main__':unittest.main()
