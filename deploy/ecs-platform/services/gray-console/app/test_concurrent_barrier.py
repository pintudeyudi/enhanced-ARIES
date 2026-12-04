"""Public barrier evidence, compatibility and single-dispatch contracts; no cloud."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
import uuid

import concurrent_backend_rpc as rpc
import concurrent_replays as bridge
from test_concurrent_replays import CloudFake, job

BID='batch-'+'a'*32
AT='2026-11-16T08:00:00.123456789Z'

def barrier(ids,status='preparing'):
    rows=[{'job_id':jid,'ready_at':AT if status=='released' or i==0 else None,
           'harness_run_invoked_at':None,'wait_ms':None,'start_offset_ms':None} for i,jid in enumerate(ids)]
    return {'batch_id':BID,'mode':'barrier','status':status,'expected':len(ids),
        'ready':sum(x['ready_at'] is not None for x in rows),'observed_starts':0,'start_spread_ms':None,
        'created_at':AT,'deadline_at':AT,'release_at':AT if status=='released' else None,
        'abort_reason':'member failed' if status=='aborted' else None,'members':rows}

class BarrierEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.rid=str(uuid.uuid4());self.ids=['parallel-'+self.rid+'-'+str(i) for i in (1,2)]
        self.raw=[job(jid,slot=i) for i,jid in enumerate(self.ids,1)]
        for row in self.raw:row.update(start_mode='barrier',batch_id=BID)
        self.snapshot=barrier(self.ids)
        self.calls=[];self.lock=self.root/'legacy';self.lock.touch();self.jobs=self.root/'jobs';self.jobs.mkdir()
        import threading
        self.backend=NS(jobs=self.jobs,admission=lambda:threading.Lock(),get=lambda jid:deepcopy(next(j for j in self.raw if j['id']==jid)),
            inventory_snapshot=lambda:{'occupied':[1,2],'occupied_job_ids':self.ids,'jobs':self.raw,'batches':[self.snapshot]},
            batch_snapshots=self.snapshots)
        self.config={'native_templates':{a:{'template_id':a,'build_id':a} for a in ('arm','x86')}}
    def snapshots(self,ids):self.calls.append(ids);return [self.snapshot]
    def test_bulk_read_scans_each_unique_batch_once_and_keeps_members_out_of_job_list(self):
        result=rpc.dispatch({'action':'get_jobs','job_ids':self.ids},self.backend,self.config,self.lock)
        self.assertEqual(self.calls,[[BID]]);self.assertEqual(len(result['barriers'][0]['members']),2)
        self.assertNotIn('members',result['jobs'][0]['batch_barrier'])
        self.assertIsNone(result['barriers'][0]['start_spread_ms'])
    def test_inventory_reuses_backend_snapshots_and_detail_includes_batch_evidence(self):
        value=rpc.dispatch({'action':'inventory'},self.backend,self.config,self.lock)
        self.assertEqual(self.calls,[]);self.assertEqual(value['barriers'][0]['ready'],1)
        detail=rpc.dispatch({'action':'get_job','job_id':self.ids[0]},self.backend,self.config,self.lock)
        self.assertEqual(len(detail['batch_barrier']['members']),2)
    def test_projection_does_not_export_tokens_paths_or_unvalidated_measurements(self):
        self.snapshot.update(token='private-token',directory='/opt/private',abort_reason='at /opt/private bearer SECRET')
        self.snapshot['members'][0]['token']='private-token'
        value=rpc.public_barrier(self.snapshot);encoded=json.dumps(value)
        self.assertNotIn('private-token',encoded);self.assertNotIn('/opt/',encoded);self.assertNotIn('SECRET',encoded)
        for key,value in [('ready',True),('expected',101),('observed_starts',2),('start_spread_ms',float('nan')),('release_at','bad')]:
            row=deepcopy(self.snapshot);row[key]=value
            with self.subTest(key=key),self.assertRaises(rpc.RPCError):rpc.public_barrier(row)
        row=deepcopy(self.snapshot);row['members'][1]=row['members'][0]
        with self.assertRaises(rpc.RPCError):rpc.public_barrier(row)
    def test_release_and_actual_start_are_separate_and_negative_offset_is_preserved(self):
        row=barrier(self.ids,'released');row['members'][0].update(harness_run_invoked_at=AT,wait_ms=1234.5,start_offset_ms=-0.1)
        row.update(observed_starts=1,start_spread_ms=0)
        public=rpc.public_barrier(row)
        self.assertEqual(public['observed_starts'],1);self.assertEqual(public['members'][0]['start_offset_ms'],-0.1)
        self.assertIsNone(public['members'][1]['harness_run_invoked_at'])
    def test_rfc3339_nano_trimmed_fractions_are_preserved_on_python39(self):
        for fraction in ('','1','12','123','1234','12345','123456','1234567','12345678','123456789'):
            value='2026-11-16T08:00:00'+('.'+fraction if fraction else '')+'Z'
            row=deepcopy(self.snapshot);row['members'][0]['ready_at']=value
            with self.subTest(fraction=fraction):self.assertEqual(rpc.public_barrier(row)['members'][0]['ready_at'],value)
    def test_rpc_forwards_mode_and_rejects_wrong_mode_ack_without_restarting(self):
        def submit(items,start_mode):
            self.calls.append(start_mode)
            return {'jobs':self.raw,'submissions':[{'id':j['id'],'architecture':j['architecture'],'state':'submitted'} for j in self.raw]}
        self.backend.submit_batch=submit
        body={'action':'submit_batch','start_mode':'barrier','jobs':[{'job_id':j['id'],'architecture':j['architecture']} for j in self.raw]}
        reply=rpc.dispatch(body,self.backend,self.config,self.lock)
        self.assertEqual(self.calls[0],'barrier');self.assertEqual(reply['barriers'][0]['ready'],1)
        body['start_mode']='invalid'
        with self.assertRaises(rpc.RPCError):rpc.dispatch(body,self.backend,self.config,self.lock)
        body['start_mode']='independent'
        with self.assertRaises(rpc.RPCError):rpc.dispatch(body,self.backend,self.config,self.lock)

class BridgeBarrierTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.cloud=CloudFake();self.rid=str(uuid.uuid4());self.body={'request_id':self.rid,'architectures':['x86','arm'],'start_mode':'barrier'}
        self.snap=None
        def call(action,**fields):
            reply=self.cloud(action,**fields)
            if action in ('submit_batch','inventory','get_jobs'):
                for raw in self.cloud.jobs.values():raw['batch_id']=BID
                for raw in reply.get('jobs',[]):raw['batch_id']=BID
                self.snap=self.snap or barrier(list(self.cloud.jobs)) if self.cloud.jobs else None
                reply['barriers']=[self.snap] if self.snap else []
            return reply
        self.service=bridge.ConcurrentReplays(self.root,call)
    def test_live_barrier_projection_never_rewrites_durable_receipt_or_relaunches(self):
        reply=self.service.submit(self.body);self.assertEqual(reply['batch']['barrier']['ready'],1)
        historical=(self.root/(self.rid+'.json')).read_bytes()
        self.snap=barrier(list(self.cloud.jobs),'released')
        reply=self.service.get_batch(self.rid);self.assertEqual(reply['batch']['barrier']['status'],'released')
        self.assertEqual((self.root/(self.rid+'.json')).read_bytes(),historical)
        self.service.submit(self.body);self.assertEqual(len([c for c in self.cloud.calls if c[0]=='submit_batch']),1)
    def test_foreign_member_cannot_be_misreported_as_this_batch_readiness(self):
        self.service.submit(self.body);self.snap['members'][1]['job_id']='foreign-job'
        reply=self.service.get_batch(self.rid)['batch']
        self.assertNotIn('barrier',reply);self.assertEqual(reply['barrier_observation_error'],'concurrent_barrier_state_unconfirmed')
    def test_aborted_snapshot_still_preserves_task_results_and_no_replay_retry(self):
        self.service.submit(self.body);self.snap=barrier(list(self.cloud.jobs),'aborted')
        reply=self.service.inventory()['batches'][0]
        self.assertEqual(reply['barrier']['status'],'aborted');self.assertEqual(reply['status'],'submitted')
        self.assertEqual(reply['barrier']['abort_reason'],'member failed')

if __name__=='__main__':unittest.main()
