import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from gray_provider import GrayProvider, GrayError, GRAY_API, GATEWAY_ID
from template_catalog import snapshot_valid
from test_gray_provider import config, detail, tokens

IMAGE = 'registry/new-kernel@sha256:' + 'a' * 64

def template():
    return {'templateID': 'tpl-new', 'buildID': 'build-new', 'arch': 'x86_64', 'gatewayID': GATEWAY_ID,
            'names': ['kernel experiment'], 'builds': [{'buildID': 'build-new', 'status': 'ready'}]}

def build():
    return {'templateID': 'tpl-new', 'buildID': 'build-new', 'status': 'ready', 'fromImage': IMAGE,
            'cpuCount': 4, 'memoryMB': 8192, 'createdAt': '2026-11-09T00:00:00Z'}

class TemplateSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.cfg = self.root / 'config.json'
        self.cfg.write_text(json.dumps(config())); self.cfg.chmod(0o600)
        self.p = GrayProvider(self.cfg, self.root / 'state')
        self.t = template(); self.b = build()
        self.list_rows = [{'templateID': 'tpl-new', 'buildID': 'build-new'}]
        self.deleted = False; self.posts = []
        self.sdk = SimpleNamespace(commands=SimpleNamespace(run=Mock(return_value=SimpleNamespace(exit_code=0, stdout='x86_64\n', stderr=''))))

    def tearDown(self): self.tmp.cleanup()

    def request(self, method, path, payload=None, **kwargs):
        if path == '/v2/templates':
            self.assertEqual(method, 'GET'); return 200, self.list_rows
        if path == '/templates/tpl-new': return 200, self.t
        if path.startswith('/templates/tpl-new/builds/'):
            return 200, self.b if path.endswith('build-new') else dict(self.b, buildID='build-old')
        if method == 'POST' and path == '/sandboxes':
            self.posts.append(payload)
            persisted = json.loads(self.p._state_path.read_text())
            self.assertEqual(persisted['attempts'][-1]['state'], 'reserved')
            self.assertEqual(persisted['attempts'][-1]['template_snapshot']['build_id'], 'build-new')
            return 201, tokens()
        if method == 'DELETE': self.deleted = True; return 204, None
        if path == '/sandboxes/sandbox-one':
            if self.deleted: return 404, None
            persisted = json.loads(self.p._state_path.read_text())
            self.assertEqual(persisted['sandboxes']['sandbox-one']['template_snapshot']['image'], IMAGE)
            return 200, dict(detail(), templateID='tpl-new', buildID='build-new')
        self.fail((method, path))

    def create(self, **kwargs):
        with patch.object(self.p, '_request', side_effect=self.request), patch.object(self.p, '_sdk', return_value=self.sdk):
            return self.p.create('x86', template_id='tpl-new', build_id='build-new', **kwargs)

    def test_catalog_all_builds_cache_refresh_without_expanding_allowlist(self):
        self.t['builds'].append({'buildID': 'build-old', 'status': 'ready'})
        original = dict(self.p._allow)
        with patch.object(self.p, '_request', side_effect=self.request) as request:
            rows = self.p.template_inventory(); count = request.call_count
            self.assertEqual(self.p.template_inventory(), rows)
            self.assertEqual(request.call_count, count)
            self.p.template_inventory(refresh=True)
            self.assertGreater(request.call_count, count)
        self.assertEqual({r['build_id'] for r in rows}, {'build-new', 'build-old'})
        self.assertEqual(rows[0]['supported_profiles'], ['resources', 'harness'])
        self.assertEqual(rows[0]['harness_compatibility'], 'precheck_required')
        self.assertEqual(rows[0]['name'], 'kernel experiment')
        self.assertEqual(self.p._allow, original)
        self.assertIsNone(self.p._matching_template(dict(detail(), templateID='tpl-new', buildID='build-new')))

    def test_catalog_failure_no_default_fallback(self):
        with patch.object(self.p, '_request', return_value=(503, {})):
            with self.assertRaisesRegex(GrayError, 'gray_template_inventory_failed'): self.p.template_inventory()

    def test_create_pins_new_pair_persists_snapshot_restart_and_borrow(self):
        result = self.create()
        self.assertEqual(self.posts[0]['templateID'], 'tpl-new:build-new')
        self.assertEqual(result['image'], IMAGE); self.assertTrue(result['can_benchmark'])
        self.p = GrayProvider(self.cfg, self.root / 'state')
        with patch.object(self.p, '_request', side_effect=self.request):
            self.assertTrue(self.p.get('sandbox-one')['can_benchmark'])
            self.p.reserve_job('sandbox-one', 'x86', 'job-one')
        self.assertEqual(self.p._state['sandboxes']['sandbox-one']['borrow']['owner'], 'job-one')
        self.assertIsNone(self.p._matching_template(dict(detail('foreign'), templateID='tpl-new', buildID='build-new')))

    def test_temporary_benchmark_selected_build_keeps_job_identity_and_owned_cleanup(self):
        job_id = 'job-template-benchmark'

        def transport(method, path, payload=None, **kwargs):
            if method == 'POST' and path == '/sandboxes':
                # Ownership and the exact selection must survive an unknown POST
                # outcome; verify the durable receipt before the fake create.
                attempt = json.loads(self.p._state_path.read_text())['attempts'][-1]
                self.assertEqual(attempt['job_id'], job_id)
                self.assertEqual((attempt['template_id'], attempt['build_id']), ('tpl-new', 'build-new'))
                self.assertEqual(payload['metadata']['purpose'], 'benchmark')
                self.assertEqual(payload['metadata']['aries_gray_console_job_id'], job_id)
            return self.request(method, path, payload, **kwargs)

        with patch.object(self.p, '_request', side_effect=transport) as request, \
             patch.object(self.p, '_sdk', return_value=self.sdk):
            result = self.p.create('x86', purpose='benchmark', job_id=job_id,
                                   template_id='tpl-new', build_id='build-new')
            sid = result['sandbox_id']
            self.assertEqual(self.posts[0]['templateID'], 'tpl-new:build-new')
            self.assertEqual(result['purpose'], 'benchmark')
            self.assertFalse(result['can_benchmark'])  # Temporary Guest is not a reusable resident.
            record = self.p._state['sandboxes'][sid]
            self.assertEqual((record['purpose'], record['job_id']), ('benchmark', job_id))
            self.assertEqual(record['template_snapshot']['image'], IMAGE)

            self.p.acquire(sid, job_id)
            self.assertEqual(self.p._locks[sid], job_id)
            actual = self.p._detail(sid)
            self.assertEqual((actual['templateID'], actual['buildID']), ('tpl-new', 'build-new'))
            self.assertEqual(self.p._definition(actual)['image'], IMAGE)
            self.assertEqual(self.p.run(sid, 'printf benchmark-probe')['exit_code'], 0)
            self.assertEqual(self.sdk.commands.run.call_args.args[0], 'printf benchmark-probe')

            # A different job cannot delete this in-flight temporary sandbox.
            call_count = request.call_count
            with self.assertRaisesRegex(GrayError, 'sandbox_busy'):
                self.p.delete(sid, owner='job-other')
            self.assertEqual(request.call_count, call_count)
            cleanup = self.p.delete(sid, owner=job_id)

        self.assertTrue(cleanup['absence_confirmed'])
        self.assertEqual([c.args[:2] for c in request.call_args_list if c.args[0] == 'DELETE'],
                         [('DELETE', '/sandboxes/' + sid)])
        self.assertNotIn(sid, self.p._locks)
        self.assertNotIn(sid, self.p._connections)
        persisted = json.loads(self.p._state_path.read_text())['sandboxes'][sid]
        self.assertEqual(persisted['job_id'], job_id)
        self.assertIn('deleted_at', persisted)
        self.assertNotIn('connection', persisted)

    def test_harness_selection_marks_precheck_without_changing_defaults(self):
        defaults = dict(self.p.templates)
        result = self.create(sandbox_profile='harness')
        snap = self.p._state['sandboxes']['sandbox-one']['template_snapshot']
        self.assertEqual(snap['role'], 'ppt'); self.assertEqual(snap['harness_compatibility'], 'precheck_required')
        self.assertTrue(result['can_harness']); self.assertEqual(self.p.templates, defaults); self.assertEqual(self.p.native_templates, {})

    def test_pair_and_url_ids_rejected_before_network(self):
        with patch.object(self.p, '_request') as request:
            for kwargs in ({'template_id': 'tpl-new'}, {'build_id': 'build-new'}, {'template_id': '../evil', 'build_id': 'build-new'},
                           {'template_id': 'https://production', 'build_id': 'build-new'}):
                with self.assertRaises(GrayError): self.p.create('x86', **kwargs)
            request.assert_not_called()
        for method in ('POST', 'DELETE'):
            with self.assertRaisesRegex(GrayError, 'control_route_forbidden'): self.p._request(method, '/v2/templates')

    def test_fresh_gate_blocks_stale_build_before_post(self):
        with patch.object(self.p, '_request', side_effect=self.request):
            self.assertTrue(self.p.template_inventory()[0]['ready']); self.b['status'] = 'failed'
            with self.assertRaisesRegex(GrayError, 'gray_build_not_ready'):
                self.p.create('x86', template_id='tpl-new', build_id='build-new')
        self.assertFalse(self.posts); self.assertFalse(self.p._state['attempts'])

    def test_identity_arch_gateway_digest_and_resources_rejections(self):
        cases = [('template', 'gatewayID', 'production-gateway', 'architecture_unconfirmed'),
                 ('template', 'arch', 'arm64', 'architecture_mismatch'),
                 ('template', 'templateID', 'other', 'identity_unconfirmed'),
                 ('build', 'buildID', 'other', 'identity_unconfirmed'),
                 ('build', 'templateID', 'other', 'identity_unconfirmed'),
                 ('build', 'fromImage', 'registry/image:latest', 'digest_required'),
                 ('build', 'cpuCount', True, 'resources_unconfirmed')]
        for which, field, value, error in cases:
            with self.subTest(which=which, field=field):
                self.t = template(); self.b = build(); (self.t if which == 'template' else self.b)[field] = value
                with patch.object(self.p, '_request', side_effect=self.request):
                    with self.assertRaisesRegex(GrayError, error): self.p.create('x86', template_id='tpl-new', build_id='build-new')
        self.assertFalse(self.posts)

    def test_unlisted_template_or_build_not_synthesized(self):
        with patch.object(self.p, '_request', side_effect=self.request):
            with self.assertRaisesRegex(GrayError, 'gray_build_not_listed'): self.p.create('x86', template_id='tpl-new', build_id='build-old')
            self.list_rows = []
            with self.assertRaisesRegex(GrayError, 'gray_template_not_listed'): self.p.create('x86', template_id='tpl-new', build_id='build-new')
        self.assertFalse(self.posts)

    def test_harness_resources_required(self):
        self.b['memoryMB'] = 4096
        with patch.object(self.p, '_request', side_effect=self.request):
            self.assertEqual(self.p.template_inventory()[0]['supported_profiles'], ['resources'])
            with self.assertRaisesRegex(GrayError, 'sandbox_harness_resources_required'):
                self.p.create('x86', sandbox_profile='harness', template_id='tpl-new', build_id='build-new')

    def test_cleanup_after_template_disappears(self):
        self.create(); self.list_rows = []
        with patch.object(self.p, '_request', side_effect=self.request): self.assertTrue(self.p.delete('sandbox-one')['absence_confirmed'])

    def test_cross_environment_snapshot_rejected(self):
        self.create(); record = self.p._state['sandboxes']['sandbox-one']
        self.assertTrue(snapshot_valid(record['template_snapshot']))
        record['template_snapshot']['catalog_source'] = 'https://agentsandbox.cn-southwest-2.myhuaweicloud.com'; self.p._save()
        restarted = GrayProvider(self.cfg, self.root / 'state')
        self.assertIsNone(restarted._matching_template(dict(detail(), templateID='tpl-new', buildID='build-new')))

    def test_dynamic_harness_snapshot_cannot_upgrade_resource_profile_on_reload(self):
        self.create(sandbox_profile='harness')
        self.p._state['sandboxes']['sandbox-one']['sandbox_profile'] = 'resources'
        self.p._save()
        restarted = GrayProvider(self.cfg, self.root / 'state')
        self.assertIsNone(restarted._matching_template(dict(detail(), templateID='tpl-new', buildID='build-new')))

    def test_missing_build_in_listing_fetches_owned_dynamic_identity(self):
        self.create(); row = dict(detail(), templateID='tpl-new'); row.pop('buildID')
        def request(method, path, payload=None, **kwargs):
            if path == '/v2/sandboxes?limit=100': return 200, [row]
            return self.request(method, path, payload, **kwargs)
        with patch.object(self.p, '_request', side_effect=request): self.assertTrue(self.p.list_sandboxes()[0]['can_benchmark'])

if __name__ == '__main__': unittest.main()
