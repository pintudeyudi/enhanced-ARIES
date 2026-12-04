"""Selected templates and 200-member contract, entirely fake RPC."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
import uuid

import concurrent_replays as bridge
import concurrent_backend_rpc as rpc
from gray_provider import GrayError
from test_concurrent_replays import CloudFake, job
import test_concurrent_replays as fixtures
from test_concurrent_barrier import barrier


class SelectedBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.cloud=CloudFake()
        self.service=bridge.ConcurrentReplays(self.root,self.cloud)
        self.body={'request_id':str(uuid.uuid4()),'architectures':['x86','arm']*100,
                   'template_selections':{a:{'template_id':'chosen-'+a,'build_id':'build-'+a} for a in ('x86','arm')}}

    def test_two_hundred_selected_jobs_and_restart_do_not_resubmit(self):
        result=self.service.submit(self.body)
        self.assertEqual(result['batch']['status'],'submitted')
        self.assertEqual(len(result['jobs']),200)
        for row in result['jobs']:
            self.assertEqual(row['template_selection'],self.body['template_selections'][row['architecture']])
        stored=(self.root/(self.body['request_id']+'.json')).read_bytes()
        restarted=bridge.ConcurrentReplays(self.root,self.cloud)
        self.assertEqual(len(restarted.submit(self.body)['jobs']),200)
        self.assertEqual(sum(action=='submit_batch' for action,_ in self.cloud.calls),1)
        self.assertEqual((self.root/(self.body['request_id']+'.json')).read_bytes(),stored)
        changed=deepcopy(self.body);changed['template_selections']['arm']['build_id']='another'
        with self.assertRaises(GrayError) as error:restarted.submit(changed)
        self.assertEqual(error.exception.code,'request_id_conflict')

    def test_invalid_pairs_maps_and_201_never_dispatch(self):
        good=self.body['template_selections']
        for value in (None,{}, {'x86':good['x86']}, {**good,'ppc':good['x86']},
                      {**good,'arm':{'template_id':'x'}},
                      {**good,'arm':{**good['arm'],'image':'untrusted'}},
                      {**good,'arm':{'template_id':'../bad','build_id':'x'}}):
            with self.subTest(value=value),self.assertRaises(GrayError):
                self.service.submit({**self.body,'template_selections':value})
        with self.assertRaises(GrayError):self.service.submit({**self.body,'architectures':['x86']*201})
        self.assertEqual(self.cloud.calls,[]);self.assertEqual(list(self.root.glob('*.json')),[])

    def test_wrong_selected_template_receipt_remains_unknown(self):
        def bad(action,**fields):
            reply=self.cloud(action,**fields)
            if action=='submit_batch':reply['jobs'][0]['template_selection']['build_id']='wrong'
            return reply
        service=bridge.ConcurrentReplays(self.root,bad)
        result=service.submit({**self.body,'architectures':['x86']})
        self.assertEqual(result['batch']['status'],'unknown')
        self.assertEqual(sum(a=='submit_batch' for a,_ in self.cloud.calls),1)

    def test_public_barrier_accepts_200_but_rejects_201(self):
        for count in (100,200):
            self.assertEqual(rpc.public_barrier(barrier(['job-'+str(n) for n in range(count)]))['expected'],count)
        with self.assertRaises(rpc.RPCError):rpc.public_barrier(barrier(['job-'+str(n) for n in range(201)]))


class SelectedRPCTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.RPCTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)

    def test_selected_pair_forwarded_and_mismatched_receipt_rejected(self):
        f=self.fixture;pair={'template_id':'chosen','build_id':'ready'}
        items=[{'job_id':'parallel-'+str(uuid.uuid4())+'-1','architecture':'x86','template_selection':pair}]
        calls=[]
        def submit(rows,**kwargs):
            calls.append(deepcopy(rows));row=job(rows[0]['job_id']);row['template_selection']=dict(pair)
            return {'jobs':[row],'submissions':[{'id':row['id'],'architecture':'x86','state':'submitted'}]}
        f.backend.submit_batch=submit
        result=rpc.dispatch({'action':'submit_batch','jobs':items},f.backend,f.config,f.legacy)
        self.assertEqual(calls,[items]);self.assertEqual(result['jobs'][0]['template_selection'],pair)
        def wrong(rows,**kwargs):
            result=submit(rows,**kwargs);result['jobs'][0]['template_selection']['build_id']='wrong';return result
        f.backend.submit_batch=wrong
        with self.assertRaises(rpc.RPCError):rpc.dispatch({'action':'submit_batch','jobs':items},f.backend,f.config,f.legacy)

    def test_preflight_failure_evidence_is_in_detail(self):
        row=job('test');row['result']={'template_preflight':[{'status':'blocked','missing_required':['command:node']}],
                                    'status':'failed','reason':'harness_template_dependencies_unavailable'}
        self.assertEqual(rpc.public_job(row)['result']['template_preflight'][0]['status'],'blocked')
