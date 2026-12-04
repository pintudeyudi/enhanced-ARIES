import json
import unittest
from unittest.mock import patch

import native_jobs as native
import test_native_jobs as fixtures
from slot_config import slot_ports, slot_subnet, MAX_SLOTS


class SlotTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.NativeTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def runner(self, slot):
        f = self.fixture
        f.config['native'].update(execution_slot=slot, concurrent_binary_sha256=native.BINARY_SHA,
                                  public_model_url='https://model.example/model-slots/s' + str(slot))
        f.configfile.write_text(json.dumps(f.config))
        return native.NativeRunner(f.provider, f.root / ('slot-' + str(slot)), f.configfile)

    def test_ports_profile_and_blockers_are_slot_local(self):
        f = self.fixture
        one, two = self.runner(1), self.runner(2)
        for slot, runner in ((1, one), (2, two), (3,self.runner(3)),(8,self.runner(8)),(100,self.runner(100)),(200,self.runner(200))):
            directory=f.directory/str(slot);directory.mkdir()
            with patch.object(native, 'sha', side_effect=f.mock_sha):
                profile, *_ = runner._profile({'id': 'test', 'kind': 'ppt_replay',
                    'architecture': 'x86', 'sandbox_mode': 'temporary'}, directory)
            self.assertEqual(profile['model']['proxy_listen'], '127.0.0.1:' + str(slot_ports(slot)[0]))
            self.assertEqual(profile['sandbox']['adapter_url'], 'http://127.0.0.1:' + str(slot_ports(slot)[1]))
            self.assertEqual(profile['model']['proxy_public_url'],
                             'https://model.example/model-slots/s' + str(slot))
            self.assertEqual(profile['harness']['docker_network_subnet'],slot_subnet(slot))
        pending = one.private / 'unknown-create'
        pending.mkdir()
        native.atomic(pending / 'state.json', {'status': 'needs_attention'})
        self.assertEqual(one._blocked_jobs(), ['unknown-create'])
        self.assertEqual(two._blocked_jobs(), [])

    def test_barrier_profile_uses_persistent_manifest_and_extended_wait_budget(self):
        from pathlib import Path
        from batch_barrier import Barrier
        f = self.fixture
        f.config['native'].update(execution_slot=1, concurrent_binary_sha256=native.BINARY_SHA,
                                  public_model_url='https://model.example/model-slots/s1')
        f.configfile.write_text(json.dumps(f.config))
        root = f.root / 'backend'
        runner = native.NativeRunner(f.provider, root / 'slots' / '1' / 'native', f.configfile)
        directory = runner.private / 'test-barrier'
        directory.mkdir()
        job = {'id': 'test-barrier', 'kind': 'ppt_replay', 'architecture': 'x86',
               'sandbox_mode': 'temporary', 'start_mode': 'barrier', 'batch_id': 'batch-test',
               'execution': {'nonce': 'a'*32, 'slot': 1}}
        barrier = Barrier(root, 'batch-test')
        barrier.freeze([job])
        with patch.object(native, 'sha', side_effect=f.mock_sha):
            profile, *_ = runner._profile(job, directory)
        self.assertEqual(profile['execution']['task_timeout'], '35m')
        self.assertEqual(profile['sandbox']['timeout_seconds'], 2700)
        self.assertEqual(profile['execution']['start_barrier'], barrier.bind(job))
        self.assertEqual(Path(profile['execution']['start_barrier']['directory']), barrier.directory)

    def test_two_hundred_slot_endpoints_are_unique_and_preserve_original_ports(self):
        self.assertEqual(MAX_SLOTS,200)
        self.assertEqual(slot_ports(1),(8083,38984))
        self.assertEqual(slot_ports(2),(8084,38985))
        self.assertEqual(slot_ports(3),(21103,22103))
        self.assertEqual(slot_ports(100),(21200,22200))
        self.assertEqual(slot_ports(200),(21300,22300))
        ports=[port for slot in range(1,201) for port in slot_ports(slot)]
        self.assertEqual(len(ports),len(set(ports)))
        self.assertNotIn(8090,ports)
        for invalid in (-1,201,True,'3',3.0):
            with self.subTest(slot=invalid),self.assertRaises(ValueError):
                self.runner(invalid)

    def test_subnet_pool_is_nonoverlapping_and_pinned_per_slot(self):
        import ipaddress
        self.assertEqual(slot_subnet(1),'10.253.0.0/28')
        self.assertEqual(slot_subnet(100),'10.253.6.48/28')
        self.assertEqual(slot_subnet(200),'10.253.12.112/28')
        subnets=[ipaddress.IPv4Network(slot_subnet(slot)) for slot in range(1,201)]
        self.assertEqual(len(subnets),len(set(subnets)))
        self.assertTrue(all(network.prefixlen==28 for network in subnets))
        self.assertTrue(all(not network.overlaps(other) for n,network in enumerate(subnets) for other in subnets[n+1:]))
        runner=self.runner(100)
        runner.cfg['docker_network_subnet']=slot_subnet(1)
        with patch.object(native,'sha',side_effect=self.fixture.mock_sha),self.assertRaisesRegex(ValueError,'subnet mismatch'):
            runner._profile({'id':'test','kind':'ppt_replay','architecture':'x86'},self.fixture.directory)

    def test_slot_cli_hash_and_unsupported_borrowed_are_rejected(self):
        runner = self.runner(1)
        job = {'id': 'test', 'kind': 'ppt_replay', 'architecture': 'x86'}
        runner.cfg['concurrent_binary_sha256'] = 'b' * 64
        with patch.object(native, 'sha', side_effect=self.fixture.mock_sha):
            with self.assertRaisesRegex(ValueError, 'CLI hash'):
                runner._profile(job, self.fixture.directory)
        with self.assertRaisesRegex(ValueError, 'temporary PPT'):
            runner._profile(dict(job, sandbox_mode='reused'), self.fixture.directory)


if __name__ == '__main__':
    unittest.main()
