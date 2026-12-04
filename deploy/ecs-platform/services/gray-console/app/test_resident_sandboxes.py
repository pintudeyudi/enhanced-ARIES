import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from datetime import datetime, timezone, timedelta

from gray_provider import GrayError, GrayProvider
from resident_sandboxes import ResidentSandboxes, epoch, timestamp
from test_gray_provider import config, detail, tokens


class ProviderReuseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = self.root / 'config.json'
        self.cfg.write_text(json.dumps(config())); self.cfg.chmod(0o600)
        self.p = GrayProvider(self.cfg, self.root / 'state')
        self.p._state['sandboxes']['sandbox-one'] = {
            'purpose':'interactive', 'template_id':'tpl-x86', 'build_id':'build-x86',
            'architecture':'x86', 'created_at':timestamp(1700000000), 'timeout_seconds':1800}
        self.p._save()
        self.sdk = SimpleNamespace(commands=SimpleNamespace(run=Mock(return_value=SimpleNamespace(exit_code=0,stdout='x86_64\n'))))
    def tearDown(self): self.tmp.cleanup()
    def prepare(self):
        with patch.object(self.p,'_detail',return_value=detail()), patch.object(self.p,'_template_gate'), patch.object(self.p,'_connection',return_value=self.sdk):
            return self.p.prepare_benchmark('sandbox-one','x86','job-one')
    def test_fresh_arch_and_durable_lock_and_success_release(self):
        box = self.prepare()
        self.assertTrue(box['locked']); self.assertFalse(box['can_benchmark'])
        self.sdk.commands.run.assert_called_once()
        persisted = json.loads(self.p._state_path.read_text())
        self.assertEqual(persisted['sandboxes']['sandbox-one']['borrow']['owner'],'job-one')
        with self.assertRaisesRegex(GrayError,'sandbox_busy'): self.p.terminal_open('sandbox-one')
        with self.assertRaisesRegex(GrayError,'sandbox_busy'): self.p.delete('sandbox-one')
        self.p.release('sandbox-one','job-one')
        self.assertNotIn('borrow',self.p._state['sandboxes']['sandbox-one'])
        self.assertTrue(self.p._public(detail())['can_benchmark'])
    def test_restart_quarantines_without_cloud_io_or_delete(self):
        self.prepare()
        with patch.object(GrayProvider,'_request') as request:
            restarted = GrayProvider(self.cfg,self.root/'state')
            request.assert_not_called()
        box = restarted._public(detail())
        self.assertTrue(box['quarantined']); self.assertFalse(box['can_benchmark']);self.assertFalse(box['connectable'])
        restarted.quarantine_benchmark('sandbox-one','job-one','restart_unconfirmed')
        with self.assertRaisesRegex(GrayError,'sandbox_quarantined'):restarted.release('sandbox-one','job-one')
        with self.assertRaisesRegex(GrayError,'unsafe_delete_required'): restarted.terminal_open('sandbox-one')
        with patch.object(restarted,'_detail',return_value=detail()):
            with self.assertRaisesRegex(GrayError,'unsafe_delete_required'): restarted.prepare_benchmark('sandbox-one','x86','other')
        with patch.object(restarted,'_delete_owned',return_value={'deleted':True}) as delete:
            restarted.delete('sandbox-one'); delete.assert_called_once()
    def test_foreign_ppt_noninteractive_resources_and_arch_denied(self):
        bads = [(None,'foreign_sandbox_reuse_forbidden'),('benchmark','sandbox_purpose_not_reusable')]
        record = self.p._state['sandboxes']['sandbox-one'].copy()
        for purpose, code in bads:
            if purpose is None:self.p._state['sandboxes'].pop('sandbox-one',None)
            else:self.p._state['sandboxes']['sandbox-one']={**record,'purpose':purpose}
            with self.assertRaisesRegex(GrayError,code):self.prepare()
        self.p._state['sandboxes']['sandbox-one']=record
        self.p.templates['x86']['role']='unsupported'
        with self.assertRaisesRegex(GrayError,'template_not_reusable'):self.prepare()
        self.p.templates['x86']['role']='benchmark'
        d=detail();d['memoryMB']=1024
        with patch.object(self.p,'_detail',return_value=d):
            with self.assertRaisesRegex(GrayError,'resources_mismatch'):self.p.prepare_benchmark('sandbox-one','x86','job')
        with patch.object(self.p,'_detail',return_value=detail()):
            with self.assertRaisesRegex(GrayError,'architecture_mismatch'):self.p.prepare_benchmark('sandbox-one','arm','job')
        self.assertFalse(self.p._locks)
    def test_terminal_and_guest_failure_deny_borrow(self):
        self.p._sessions['terminal']={'sid':'sandbox-one','state':'opening'}
        with self.assertRaisesRegex(GrayError,'terminal_active'):self.prepare()
        self.p._sessions.clear(); self.sdk.commands.run.return_value.stdout='aarch64'
        with self.assertRaisesRegex(GrayError,'guest_architecture_mismatch'):self.prepare()
        self.assertFalse(self.p._locks)
        self.assertNotIn('borrow',self.p._state['sandboxes']['sandbox-one'])
    def test_public_actual_specs_gate(self):
        d=detail();d['memoryMB']=1024
        box=self.p._public(d)
        self.assertFalse(box['allowed']);self.assertFalse(box['can_benchmark']);self.assertFalse(box['connectable'])
    def test_renew_fixed_timeout_path_identity_ttl_and_expiry(self):
        d=detail();d.update(timeout=100,endAt=(datetime.now(timezone.utc)+timedelta(seconds=100)).isoformat())
        with patch.object(self.p,'_request',side_effect=[(200,detail()),(204,None),(200,d)]) as request, patch.object(self.p,'_template_gate'):
            box=self.p.renew('sandbox-one',100)
        self.assertEqual(request.call_args_list[1].args,('POST','/sandboxes/sandbox-one/timeout',{'timeout':100}))
        self.assertEqual(box['timeout_seconds'],100)
        self.assertEqual(self.p._state['sandboxes']['sandbox-one']['end_at'],d['endAt'])
    def test_renew_does_not_release_borrow(self):
        self.prepare()
        d=detail();d.update(timeout=100,endAt=(datetime.now(timezone.utc)+timedelta(seconds=100)).isoformat())
        with patch.object(self.p,'_request',side_effect=[(200,detail()),(204,None),(200,d)]),patch.object(self.p,'_template_gate'):
            self.p.renew('sandbox-one',100)
        self.assertEqual(self.p._locks['sandbox-one'],'job-one')
    def test_renew_rejects_foreign_or_invalid_before_write(self):
        with patch.object(self.p,'_request') as request:
            for ttl in (True,0,3601):
                with self.assertRaises(GrayError):self.p.renew('sandbox-one',ttl)
            with self.assertRaisesRegex(GrayError,'foreign_sandbox_reuse_forbidden'):self.p.renew('foreign',100)
            request.assert_not_called()
    def test_renew_unconfirmed_expiry_not_reported_success(self):
        d=detail();d['timeout']=100
        with patch.object(self.p,'_request',side_effect=[(200,detail()),(204,None),(200,d)]),patch.object(self.p,'_template_gate'):
            with self.assertRaisesRegex(GrayError,'expiry_unconfirmed'):self.p.renew('sandbox-one',100)
        self.assertNotIn('renewed_at',self.p._state['sandboxes']['sandbox-one'])
    def test_renew_deadline_checked_after_gates_before_post(self):
        with patch.object(self.p,'_request',return_value=(200,detail())) as request,patch.object(self.p,'_template_gate'):
            with self.assertRaisesRegex(GrayError,'deadline_reached'):self.p.renew('sandbox-one',3600,deadline=0)
        self.assertEqual(request.call_count,1)

    def test_reserve_is_local_atomic_and_harness_profile_gate(self):
        with patch.object(self.p,'_request') as request:
            with self.assertRaisesRegex(GrayError,'harness_template_required'):
                self.p.reserve_job('sandbox-one','x86','job-native','custom')
            row=self.p.reserve_job('sandbox-one','x86','job-resource','resources')
            self.assertEqual(row['identity_verification'],'pending')
            with self.assertRaisesRegex(GrayError,'sandbox_busy'):
                self.p.reserve_job('sandbox-one','x86','other','resources')
            request.assert_not_called()
        self.p.release('sandbox-one','job-resource')
        self.p.templates['x86']['role']='ppt'
        with patch.object(self.p,'_request') as request:
            self.p.reserve_job('sandbox-one','x86','job-native','ppt_replay')
            request.assert_not_called()
        self.p.release('sandbox-one','job-native')
        public=self.p._public(detail())
        self.assertTrue(public['can_benchmark']);self.assertTrue(public['can_harness'])
        self.assertEqual(public['sandbox_profile'],'harness')
        with patch.object(self.p,'_detail',return_value=detail()),patch.object(self.p,'_template_gate'),patch.object(self.p,'_connection',return_value=self.sdk):
            self.p.prepare_harness('sandbox-one','x86','job-native')
        self.p.release('sandbox-one','job-native')
    def test_resource_profile_cannot_prepare_harness_and_unknown_profile_rejected(self):
        with patch.object(self.p,'_request') as request:
            with self.assertRaisesRegex(GrayError,'harness_template_required'):
                self.p.prepare_harness('sandbox-one','x86','native')
            with self.assertRaisesRegex(GrayError,'sandbox_profile_not_allowed'):
                self.p.create('x86',sandbox_profile='production')
            with self.assertRaisesRegex(GrayError,'harness_template_unavailable'):
                self.p.create('x86',sandbox_profile='harness')
            request.assert_not_called()
    def test_terminal_unknown_remote_state_and_restart_quarantine(self):
        record=self.p._state['sandboxes']['sandbox-one']
        record['terminal']={'id':'terminal-one','at':timestamp(1700000000)};self.p._save()
        session={'id':'terminal-one','sid':'sandbox-one','state':'running','data':'','base':0,
                 'handle':SimpleNamespace(wait=Mock(side_effect=Exception('transport broke')))}
        self.p._terminal_pump(session)
        self.assertTrue(self.p._public(detail())['unsafe'])
        with self.assertRaisesRegex(GrayError,'unsafe_delete_required'):self.prepare()
        self.p._terminal_record(session,confirmed=True)
        self.assertTrue(self.p._public(detail())['can_benchmark'])
        record['terminal']={'id':'terminal-two','at':timestamp(1700000000)};self.p._save()
        with patch.object(GrayProvider,'_request') as request:
            restarted=GrayProvider(self.cfg,self.root/'state');request.assert_not_called()
        self.assertEqual(restarted._public(detail())['unsafe_reason'],'terminal_interrupted_by_restart')
    def test_confirmed_terminal_exit_clears_marker(self):
        record=self.p._state['sandboxes']['sandbox-one'];record['terminal']={'id':'terminal-one'};self.p._save()
        session={'id':'terminal-one','sid':'sandbox-one','state':'running','data':'','base':0,
                 'handle':SimpleNamespace(wait=Mock(return_value=SimpleNamespace(exit_code=0)))}
        self.p._terminal_pump(session)
        self.assertNotIn('terminal',record);self.assertNotIn('unsafe',record)

    def test_harness_create_selects_native_template_and_labels_profile(self):
        t={**self.p.templates['x86'],'template_id':'native-tpl','build_id':'native-build','role':'ppt'}
        self.p.native_templates['x86']=t;self.p._allow[('native-tpl','native-build')]=t
        d=detail('native-box');d.update(templateID='native-tpl',buildID='native-build')
        with patch.object(self.p,'_template_gate',side_effect=lambda t:t),patch.object(self.p,'_reconcile_expired'),patch.object(self.p,'_request',side_effect=[(201,tokens('native-box')),(200,d)]) as request,patch.object(self.p,'_connection'):
            row=self.p.create('x86',sandbox_profile='harness')
        self.assertEqual(request.call_args_list[0].args[2]['templateID'],'native-tpl:native-build')
        self.assertEqual(row['sandbox_profile'],'harness');self.assertTrue(row['can_harness']);self.assertTrue(row['can_benchmark'])
        self.assertEqual(self.p._state['sandboxes']['native-box']['sandbox_profile'],'harness')
    def test_native_connection_export_requires_verified_native_lease(self):
        self.p.templates['x86']['role']='ppt'
        self.p._state['sandboxes']['sandbox-one']['connection']=tokens()
        with self.assertRaisesRegex(GrayError,'native_borrow_lease_unconfirmed'):
            self.p.borrowed_native_connection('sandbox-one','job-native')
        self.p.reserve_job('sandbox-one','x86','job-native','ppt_replay')
        with self.assertRaisesRegex(GrayError,'native_borrow_lease_unconfirmed'):
            self.p.borrowed_native_connection('sandbox-one','job-native')
        with patch.object(self.p,'_detail',return_value=detail()),patch.object(self.p,'_template_gate'),patch.object(self.p,'_connection',return_value=self.sdk):
            self.p.prepare_harness('sandbox-one','x86','job-native')
            exported=self.p.borrowed_native_connection('sandbox-one','job-native')
        self.assertEqual(self.p._state['sandboxes']['sandbox-one']['borrow']['kind'],'ppt_replay')
        self.assertEqual(exported['sandboxID'],'sandbox-one');self.assertEqual(exported['envdAccessToken'],'envd-private-secret')
        self.assertNotIn('envd-private-secret',json.dumps(self.p._public(detail())))
        self.p.quarantine_benchmark('sandbox-one','job-native')
        with self.assertRaises(GrayError):self.p.borrowed_native_connection('sandbox-one','job-native')


class FakeCloud:
    def __init__(self,clock): self.clock=clock; self.calls=[]; self.failure=None
    def get(self,sid):return {'id':sid,'owned':True,'purpose':'interactive','allowed':True,'state':'running'}
    def renew(self,sid,ttl,*,deadline=None):
        self.calls.append((sid,ttl,deadline))
        if self.failure:raise GrayError(self.failure)
        return {'end_at':timestamp(self.clock()+min(ttl,int(deadline-self.clock())-2))}


class ResidentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.now=1700000000
        self.clock=lambda:self.now;self.p=FakeCloud(self.clock)
        self.r=ResidentSandboxes(self.p,self.tmp.name,clock=self.clock,start_worker=False)
    def tearDown(self):self.r.close();self.tmp.cleanup()
    def test_empty_start_no_cloud_write(self):
        self.r.tick();self.assertEqual(self.p.calls,[]);self.assertEqual(self.r.snapshot(),{})
    def test_bounded_keepalive_restart_preserves_deadline_and_stop_no_delete(self):
        row=self.r.set('box',4);deadline=epoch(row['deadline_at'])
        self.assertEqual(deadline,self.now+14400);self.assertEqual(self.p.calls[0][1],3600)
        self.now+=1600
        restarted=ResidentSandboxes(self.p,self.tmp.name,clock=self.clock,start_worker=False)
        restarted.tick()
        self.assertEqual(epoch(restarted.snapshot('box')['deadline_at']),deadline)
        self.assertEqual(len(self.p.calls),2)
        end_at=restarted.snapshot('box')['end_at'];restarted.stop('box');self.now+=2000;restarted.tick()
        self.assertEqual(len(self.p.calls),2);self.assertEqual(restarted.snapshot('box')['end_at'],end_at)
    def test_hard_deadline_does_not_extend_or_create(self):
        self.r.set('box',1);deadline=epoch(self.r.snapshot('box')['deadline_at'])
        self.now=deadline-100;self.r.tick()
        self.assertLessEqual(epoch(self.r.snapshot('box')['end_at']),deadline)
        self.now=deadline+1;self.r.tick()
        self.assertFalse(self.r.snapshot('box')['enabled']);self.assertEqual(self.r.snapshot('box')['status'],'expired')
    def test_missing_instance_never_recreated_or_retried(self):
        self.p.failure='sandbox_not_found'
        with self.assertRaisesRegex(GrayError,'sandbox_not_found'):self.r.set('box',4)
        self.assertEqual(self.r.snapshot('box')['status'],'missing')
        self.now+=4000;self.r.tick();self.assertEqual(len(self.p.calls),1)
    def test_transport_error_visible_and_retry_bounded(self):
        self.p.failure='gray_control_transport_failed'
        with self.assertRaises(GrayError):self.r.set('box',4)
        row=self.r.snapshot('box');self.assertEqual(row['error'],'gray_control_transport_failed');self.assertTrue(row['enabled'])
        self.p.failure=None;self.now+=61;self.r.tick()
        self.assertEqual(self.r.snapshot('box')['status'],'active')
        self.assertEqual(self.r.snapshot('box')['deadline_at'],row['deadline_at'])
    def test_invalid_hours_and_unowned_do_not_authorize_renew(self):
        for hours in (True,0,2,24):
            with self.assertRaises(GrayError):self.r.set('box',hours)
        self.p.get=lambda sid:{'owned':False}
        with self.assertRaises(GrayError):self.r.set('box',1)
        self.assertEqual(self.p.calls,[]);self.assertEqual(self.r.snapshot(),{})
    def test_expired_restart_performs_no_cloud_write(self):
        self.r.set('box',1);self.now+=3601;self.p.calls.clear()
        restarted=ResidentSandboxes(self.p,self.tmp.name,clock=self.clock,start_worker=False)
        restarted.tick();self.assertEqual(self.p.calls,[])
        self.assertEqual(restarted.snapshot('box')['status'],'expired')

if __name__=='__main__':unittest.main()
