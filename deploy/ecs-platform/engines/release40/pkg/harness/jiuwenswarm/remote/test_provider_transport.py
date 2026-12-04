"""Pinned ECS image: real aiohttp hooks, SDK export and isolated loopback delays."""
import asyncio
from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('aries_remote', ROOT / 'extension.py',
                                             submodule_search_locations=[str(ROOT)])
package = importlib.util.module_from_spec(spec)
sys.modules['aries_remote'] = package
spec.loader.exec_module(package)
from aries_remote import provider


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.001)


class Resolver(aiohttp.abc.AbstractResolver):
    def __init__(self, *, blocked=False):
        self.entered, self.release, self.finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        if not blocked:
            self.release.set()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        self.entered.set()
        await self.release.wait()
        await asyncio.sleep(.05)
        self.finished.set()
        return [dict(hostname=host, host='127.0.0.1', port=port,
                     family=socket.AF_INET, proto=0, flags=0)]

    async def close(self):
        pass


class ProviderTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tp = TracerProvider(shutdown_on_exit=False)
        self.exporter = InMemorySpanExporter()
        self.tp.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer_patch = patch.object(provider, 'get_tracer', return_value=self.tp.get_tracer('fixture'))
        self.tracer_patch.start()
        self.delay_headers = self.delay_body = 0
        self.cancel_count = 0
        self.handler_entered, self.hold_release = asyncio.Event(), asyncio.Event()
        self.app = web.Application()
        self.app.router.add_post('/call', self.call)
        self.app.router.add_post('/cancel', self.cancel)
        self.app.router.add_get('/hold', self.hold)
        self.app.router.add_get('/ok', lambda request: web.Response(text='safe fixture'))
        self.server = web.AppRunner(self.app, handler_cancellation=True)
        await self.server.setup()
        self.site = web.TCPSite(self.server, '127.0.0.1', 0)
        await self.site.start()
        self.port = self.site._server.sockets[0].getsockname()[1]
        self.base = 'http://127.0.0.1:' + str(self.port)
        self.client = SimpleNamespace(kind='fs', binding=dict(run_id='run', task_id='task',
            binding_id='binding', base_url=self.base, access_token='PRIVATE_TOKEN'))

    async def asyncTearDown(self):
        self.hold_release.set()
        await self.server.cleanup()
        self.tp.shutdown()
        self.tracer_patch.stop()

    async def call(self, request):
        body = await request.json()
        self.handler_entered.set()
        await asyncio.sleep(self.delay_headers)
        response = web.StreamResponse()
        await response.prepare(request)
        await asyncio.sleep(self.delay_body)
        for frame in (dict(event='result', invocation_id=body['invocation_id'], result='safe fixture'),
                      dict(event='end', invocation_id=body['invocation_id'])):
            await response.write((json.dumps(frame) + '\n').encode())
        return response

    async def cancel(self, request):
        self.cancel_count += 1
        return web.json_response({})

    async def hold(self, request):
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(b'first')
        await self.hold_release.wait()
        await response.write(b'last')
        return response

    def observation(self, invocation):
        return provider._RequestObservation({}, invocation, 'fs', 'read_file')

    def exported(self):
        return [json.loads(s.attributes['aries.provider.observation'])
                for s in self.exporter.get_finished_spans() if s.name == 'aries.provider.request']

    def phases(self, data):
        transport = data['transport_observation']
        self.assertEqual(transport['recording_errors'], 0)
        self.assertEqual(transport['completion'], 'callbacks_observed_until_provider_exit_later_callbacks_unknown')
        rows = transport['phases']
        self.assertEqual([p['sequence'] for p in rows], list(range(1, len(rows) + 1)))
        offsets = [data['start_offset_ns']] + [p['offset_ns'] for p in rows] + [data['end_offset_ns']]
        self.assertEqual(offsets, sorted(offsets))
        self.assertTrue(all(set(p) <= {'sequence', 'name', 'offset_ns', 'failed'} for p in rows))
        self.assertTrue(all(p.get('failed') is True if p['name'] == 'request_exception' else 'failed' not in p for p in rows))
        return rows

    async def run_provider(self, consumer_delay=0):
        # Decoding is independently covered by test_remote's actual native models.
        with patch.object(provider, 'native_result', side_effect=lambda kind, method, frame: frame['result']):
            stream = provider._Remote._frames(self.client, 'read_file', {'path': 'PRIVATE_PATH'})
            self.assertEqual(await anext(stream), 'safe fixture')
            await asyncio.sleep(consumer_delay)
            with self.assertRaises(StopAsyncIteration):
                await anext(stream)
        return self.exported()[-1]

    async def test_service_body_and_consumer_delays_have_distinct_boundaries(self):
        cases = []
        for headers, body, consumer in ((.06, 0, 0), (0, .06, 0), (0, 0, .06)):
            self.delay_headers, self.delay_body = headers, body
            data = await self.run_provider(consumer)
            points = {p['name']: p['offset_ns'] for p in self.phases(data)}
            old = {p['name']: p['offset_ns'] for p in data['phases']}
            self.assertEqual(list(old), ['http_submit', 'response_headers', 'first_frame', 'terminal_frame'])
            self.assertLessEqual(points['request_end'], old['response_headers'])
            self.assertNotIn('response_chunk_received', points)
            self.assertIn('connection_create_start', points)
            self.assertNotIn('connection_reuseconn', points)  # Per-call sessions remain unchanged.
            if headers:
                self.assertGreaterEqual(points['request_end'] - points['request_headers_sent'], 45_000_000)
            if body:
                self.assertGreaterEqual(old['first_frame'] - points['request_end'], 45_000_000)
            if consumer:
                self.assertGreaterEqual(old['terminal_frame'] - old['first_frame'], 45_000_000)
            self.assertNotIn('PRIVATE_', json.dumps(data))
            cases.append(data)
        output = os.environ.get('ARIES_PROVIDER_FIXTURE_OUTPUT')
        if output:
            Path(output).write_text(json.dumps(dict(schema_version=1, aiohttp_version=aiohttp.__version__,
                cases=[dict(case=name, observation=data) for name, data in zip(('service', 'body', 'consumer'), cases)]), indent=2) + '\n')

    async def test_real_dns_pool_queue_and_connection_reuse(self):
        resolver = Resolver()
        connector = aiohttp.TCPConnector(limit=1, resolver=resolver)
        base = 'http://fixture.invalid:' + str(self.port)
        with ExitStack() as stack:
            observations = [stack.enter_context(self.observation(str(i))) for i in range(3)]
            configs = [config for observation in observations for config in observation.trace_configs()]
            async with aiohttp.ClientSession(connector=connector, trace_configs=configs) as client:
                first = await client.get(base + '/hold', trace_request_ctx=observations[0])
                second = asyncio.create_task(client.get(base + '/ok', trace_request_ctx=observations[1]))
                await until(lambda: any(p['name'] == 'connection_queued_start' for p in observations[1].data['transport_observation']['phases']))
                await asyncio.sleep(.06)
                self.hold_release.set()
                await first.read()
                response = await second
                await response.read()
                async with client.get(base + '/ok', trace_request_ctx=observations[2]) as response:
                    await response.read()
        rows = {r['invocation_id']: r for r in self.exported()}
        dns = {p['name']: p['offset_ns'] for p in self.phases(rows['0'])}
        queue = {p['name']: p['offset_ns'] for p in self.phases(rows['1'])}
        reused = {p['name']: p['offset_ns'] for p in self.phases(rows['2'])}
        self.assertGreaterEqual(dns['dns_resolvehost_end'] - dns['dns_resolvehost_start'], 40_000_000)
        self.assertGreaterEqual(dns['connection_create_end'] - dns['connection_create_start'], dns['dns_resolvehost_end'] - dns['dns_resolvehost_start'])
        self.assertGreaterEqual(queue['connection_queued_end'] - queue['connection_queued_start'], 45_000_000)
        self.assertIn('connection_reuseconn', reused)
        self.assertNotIn('connection_create_start', reused)
        self.assertNotIn('dns_resolvehost_start', reused)

    async def test_cancel_preserves_error_and_excludes_cancel_rpc(self):
        self.delay_headers = 60
        stream = provider._Remote._frames(self.client, 'read_file', {})
        task = asyncio.create_task(anext(stream))
        await self.handler_entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.cancel_count, 1)
        data = self.exported()[0]
        names = [p['name'] for p in self.phases(data)]
        self.assertEqual(data['outcome'], 'cancelled')
        self.assertEqual(names.count('request_start'), 1)
        self.assertEqual(names.count('request_exception'), 1)
        output = os.environ.get('ARIES_PROVIDER_FIXTURE_OUTPUT')
        if output:
            Path(output).with_name('provider-cancel-fixture.json').write_text(
                json.dumps(dict(schema_version=1, aiohttp_version=aiohttp.__version__, observation=data), indent=2) + '\n')

    async def test_observation_failure_preserves_old_phases_and_result(self):
        with patch.object(provider.aiohttp, 'TraceConfig', side_effect=RuntimeError('PRIVATE_FAILURE')):
            data = await self.run_provider()
        self.assertEqual(data['outcome'], 'returned')
        self.assertEqual(len(data['phases']), 4)
        self.assertEqual(data['transport_observation']['recording_errors'], 1)
        self.assertEqual(data['transport_observation']['phases'], [])
        self.assertNotIn('PRIVATE_', json.dumps(data))

    async def test_late_dns_callback_cannot_rewrite_closed_observation(self):
        resolver = Resolver(blocked=True)
        observation = self.observation('late-dns')
        with observation:
            client = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=resolver),
                                           trace_configs=observation.trace_configs())
            task = asyncio.create_task(client.get('http://fixture.invalid:' + str(self.port) + '/ok',
                                                  trace_request_ctx=observation))
            await resolver.entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        before = json.dumps(observation.data, sort_keys=True)
        try:
            resolver.release.set()
            await resolver.finished.wait()
            await asyncio.sleep(.01)
            self.assertEqual(json.dumps(observation.data, sort_keys=True), before)
            names = [p['name'] for p in self.phases(self.exported()[0])]
            self.assertIn('dns_resolvehost_start', names)
            self.assertNotIn('dns_resolvehost_end', names)
        finally:
            await client.close()


if __name__ == '__main__':
    assert os.environ.get('ARIES_JIUWEN_NATIVE_FIXTURE') == '1', 'ECS pinned image only'
    unittest.main(verbosity=2)
