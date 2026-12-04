import hashlib,json,tempfile,threading,time,unittest
from pathlib import Path
from unittest.mock import Mock,patch
from gray_provider import GrayProvider,GrayError,atomic_json
from sandbox_operations import SandboxOperations

class Provider:
    def __init__(self):
        self.snapshot={'attempt_status':'identified','sandbox_id':'known-sid','owned':True,'deleted':False,'identity_matches':True}
        self.get=Mock(side_effect=GrayError('sandbox_not_found',404))
        self.create=Mock(side_effect=AssertionError('creation is forbidden in recovery'))
        self.delete=Mock(side_effect=AssertionError('deletion is forbidden in recovery'))
        self.redact=lambda value:str(value)
    def creation_operation_snapshot(self,request_id):return dict(self.snapshot)

def record(status='uncertain'):
    canonical={'architecture':'x86','ttl_seconds':3600,'template_id':'template-1','build_id':'build-1'}
    return {**canonical,'id':'old-request','sandbox_id':'known-sid','status':status,
            'created_at':'2026-11-12T10:38:06.788987+00:00','phase':'pending',
            'digest':hashlib.sha256(json.dumps(canonical,sort_keys=True).encode()).hexdigest()}

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.provider=Provider();self.ops=SandboxOperations(self.provider,self.temp.name,lambda box:box)
        self.old=record();self.ops.records[self.old['id']]=self.old;self.ops.update(self.old)
    def wait(self,ops=None):
        ops=ops or self.ops
        for _ in range(100):
            with ops.lock:done=not ops.rechecking and not ops.busy()
            if done:return
            time.sleep(.01)
        self.fail('read-only recovery did not finish')
    def no_mutations(self):self.provider.create.assert_not_called();self.provider.delete.assert_not_called()
    def test_identified_known_404_restart_unblocks_and_keeps_receipt(self):
        other=SandboxOperations(self.provider,self.temp.name,lambda box:box);self.wait(other)
        value=other.get('old-request')
        self.assertEqual(value['status'],'failed');self.assertTrue(value['absence_confirmed'])
        self.assertEqual(value['absence_confirmed_by'],'gray_exact_sid_get_404')
        self.assertEqual(value['sandbox_id'],'known-sid');self.assertEqual(self.provider.snapshot['attempt_status'],'identified')
        self.assertFalse(self.provider.snapshot['deleted'])
        with patch('threading.Thread.start'):
            admitted=other.start({'request_id':'new-request','architecture':'arm','ttl_seconds':3600})
        self.assertEqual(admitted['status'],'queued');self.no_mutations()
    def test_later_get_reconciles_known_sid_without_restart(self):
        value=self.ops.get('old-request');self.assertEqual(value['status'],'failed')
        self.provider.get.assert_called_once_with('known-sid');self.no_mutations()
    def test_list_recovery_is_background_and_deduplicated(self):
        started=threading.Event();release=threading.Event()
        def get(sid):started.set();release.wait(2);raise GrayError('sandbox_not_found',404)
        self.provider.get.side_effect=get
        try:
            before=time.monotonic();values=self.ops.list();self.assertLess(time.monotonic()-before,.2)
            self.assertEqual(values[0]['id'],'old-request');self.assertTrue(started.wait(1))
            for _ in range(4):self.ops.list();self.ops.get('old-request')
            self.assertEqual(self.provider.get.call_count,1)
        finally:release.set()
        self.wait();self.assertEqual(self.old['status'],'failed');self.no_mutations()
    def test_auth_transport_server_errors_do_not_unlock(self):
        for code,status in [('gray_control_transport_failed',502),('gray_sandbox_identity_unconfirmed',502),('unauthorized',401),('sandbox_not_found',403),('internal_error',500)]:
            with self.subTest(code=code,status=status):
                self.old.update(status='uncertain');self.ops.recheck_after.clear();self.provider.get.side_effect=GrayError(code,status)
                self.assertEqual(self.ops.get('old-request')['status'],'uncertain')
                with self.assertRaisesRegex(GrayError,'sandbox_creation_already_in_progress'):
                    self.ops.start({'request_id':'new-request','architecture':'arm'})
        self.no_mutations()
    def test_known_live_identified_does_not_fake_guest_verification(self):
        self.provider.get.side_effect=None;self.provider.get.return_value={'id':'known-sid','architecture':'x86','template_id':'template-1','build_id':'build-1','state':'running','allowed':True}
        row=self.ops.get('old-request');self.assertEqual(row['status'],'uncertain');self.assertNotIn('absence_confirmed',row)
        for _ in range(5):self.ops.get('old-request');self.ops.list()
        self.assertEqual(self.provider.get.call_count,1);self.no_mutations()
    def test_unowned_or_misbound_sid_never_queried_or_unlocked(self):
        for fields in [{'owned':False},{'identity_matches':False},{'sandbox_id':'another-sid'}]:
            with self.subTest(fields=fields):
                original=dict(self.provider.snapshot);self.provider.snapshot.update(fields);self.old.update(status='uncertain');self.ops.recheck_after.clear()
                row=self.ops.get('old-request');self.assertEqual(row['status'],'uncertain');self.assertEqual(row['error'],'recovered_creation_binding_unconfirmed')
                self.provider.snapshot=original
        self.provider.get.assert_not_called();self.no_mutations()
    def test_unknown_without_sid_stays_blocked(self):
        self.provider.snapshot={'attempt_status':'ambiguous'};self.old.pop('sandbox_id')
        self.assertEqual(self.ops.get('old-request')['status'],'uncertain')
        self.provider.get.assert_not_called();self.no_mutations()
    def test_live_wrong_identity_does_not_become_ready(self):
        for fields in [{'id':'other-sid'},{'architecture':'arm'},{'build_id':'wrong-build'}]:
            with self.subTest(fields=fields):
                self.old.update(status='uncertain');self.ops.recheck_after.clear();self.provider.get.side_effect=None
                self.provider.get.return_value={'id':'known-sid','architecture':'x86','template_id':'template-1','build_id':'build-1','state':'running','allowed':True,**fields}
                self.assertEqual(self.ops.get('old-request')['status'],'uncertain')
        self.no_mutations()
    def test_ready_ledger_preserves_existing_read_only_recovery(self):
        self.provider.snapshot['attempt_status']='ready';self.provider.get.side_effect=None
        self.provider.get.return_value={'id':'known-sid','architecture':'x86','template_id':'template-1','build_id':'build-1','state':'running','allowed':True}
        self.assertEqual(self.ops.get('old-request')['status'],'ready');self.no_mutations()
    def test_local_confirmed_deletion_bypasses_cloud_throttle(self):
        self.provider.get.side_effect=GrayError('gray_control_transport_failed')
        self.ops.get('old-request');self.provider.snapshot['deleted']=True
        self.assertEqual(self.ops.get('old-request')['status'],'failed');self.assertEqual(self.provider.get.call_count,1)
        self.no_mutations()
    def test_snapshot_error_cannot_impersonate_exact_sid_404(self):
        self.provider.creation_operation_snapshot=Mock(side_effect=GrayError('sandbox_not_found',404))
        self.ops.recover([self.old]);self.assertEqual(self.old['status'],'uncertain')
        self.provider.get.assert_not_called();self.no_mutations()

class BindingTests(unittest.TestCase):
    def test_snapshot_requires_same_durable_attempt_and_operation(self):
        p=GrayProvider.__new__(GrayProvider);p._lock=threading.RLock()
        attempt={'id':'attempt-1','operation_id':'old-request','state':'identified','sandbox_id':'known-sid','architecture':'x86','template_id':'template-1','build_id':'build-1'}
        owned={'attempt_id':'attempt-1','operation_id':'old-request','architecture':'x86','template_id':'template-1','build_id':'build-1'}
        p._state={'attempts':[attempt],'sandboxes':{'known-sid':owned}}
        self.assertTrue(p.creation_operation_snapshot('old-request')['identity_matches'])
        for key in ('attempt_id','operation_id','architecture','template_id','build_id'):
            value=owned[key];owned[key]='different'
            self.assertFalse(p.creation_operation_snapshot('old-request')['identity_matches']);owned[key]=value
        self.assertEqual(p.creation_operation_snapshot('other-request'),{'attempt_status':'not_found'})

if __name__=='__main__':unittest.main()
