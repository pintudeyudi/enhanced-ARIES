"""Worker timing contract with pinned native operations; execute only on ECS."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from worker import Worker
from wire import result_frame


class CapturedResponse:
    def __init__(self, prepare_delay=0, write_delay=0, fail_prepare=False, fail_write=None):
        self.prepare_delay = prepare_delay
        self.write_delay = write_delay
        self.fail_prepare = fail_prepare
        self.fail_write = fail_write
        self.prepared = False
        self.frames = []
        self.attempts = 0

    async def prepare(self, request):
        await asyncio.sleep(self.prepare_delay)
        if self.fail_prepare:
            raise ValueError('fixture prepare failure')
        self.prepared = True

    async def write(self, value):
        self.attempts += 1
        if not self.prepared:
            raise RuntimeError('Cannot call write() before prepare()')
        await asyncio.sleep(self.write_delay)
        if self.fail_write is not None:
            self.fail_write(self.attempts, value)
        self.frames.append(value)


class WorkerObservationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.binding = {'schema_version': 1, 'binding_id': 'fixture-binding',
                        'run_id': 'fixture-run', 'task_id': 'fixture-task',
                        'workdir': str(self.root), 'home': str(self.root),
                        'worker_token': 'fixture-token',
                        'evidence_path': str(self.root / 'events.jsonl'),
                        'worker_observation': True}
        self.worker = Worker(self.binding)

    async def asyncTearDown(self):
        self.assertFalse(self.worker.active)
        self.tmp.cleanup()

    def request(self, method='read_file', **params):
        body = {'schema_version': 1, 'binding_id': 'fixture-binding',
                'invocation_id': 'fixture-invocation', 'identity': {
                    'run_id': 'fixture-run', 'task_id': 'fixture-task',
                    'tool_call_id': 'fixture-tool', 'session_id': 'fixture-session'},
                'operation': {'kind': 'fs', 'method': method},
                'stream': method.endswith('_stream'), 'params': params}
        return SimpleNamespace(headers={'X-Aries-Worker-Token': 'fixture-token'},
                               json=mock.AsyncMock(return_value=body))

    def observed(self):
        rows = [json.loads(line) for line in (self.root / 'events.jsonl').read_text().splitlines()]
        self.assertEqual(rows[0]['event'], 'invocation_start')
        self.assertEqual(rows[-1]['event'], 'invocation_terminal')
        data = rows[-1]['worker_observation']
        self.assertEqual(data['clock_domain'], self.worker.ledger.clock['clock_domain'])
        previous = rows[0]['monotonic_ns']
        for sequence, phase in enumerate(data['phases'], 1):
            self.assertEqual(phase['sequence'], sequence)
            self.assertGreaterEqual(phase['monotonic_ns'], previous)
            self.assertLessEqual(phase['monotonic_ns'], data['finalized_monotonic_ns'])
            previous = phase['monotonic_ns']
        self.assertLessEqual(data['finalized_monotonic_ns'], rows[-1]['monotonic_ns'])
        for stats in data['stages'].values():
            self.assertEqual(stats['calls'], sum(stats[name] for name in (
                'succeeded', 'failed', 'cancelled', 'exhausted')))
            self.assertGreaterEqual(stats['duration_ns'], 0)
        self.assertEqual(self.worker.ledger.attempted, len(rows))
        return rows, data

    async def test_native_result_bytes_and_disjoint_controlled_delays(self):
        target = self.root / 'native.txt'
        target.write_text('原生输出\n')
        native = self.worker.operations['fs']
        expected = await native.read_file(str(target))

        async def delayed_native(**params):
            await asyncio.sleep(.02)
            return await native.read_file(**params)

        def delayed_encoding(result, invocation):
            time.sleep(.01)
            return result_frame(result, invocation)

        self.worker.operations['fs'] = SimpleNamespace(read_file=delayed_native)
        response = CapturedResponse(prepare_delay=.02, write_delay=.02)
        with mock.patch('aiohttp.web.StreamResponse', return_value=response), \
                mock.patch('worker.result_frame', side_effect=delayed_encoding):
            self.assertIs(await self.worker.call(self.request(path=str(target))), response)
        expected_result = (json.dumps(result_frame(expected, 'fixture-invocation'),
                                      ensure_ascii=False) + '\n').encode()
        self.assertEqual(response.frames, [expected_result,
            b'{"event": "end", "invocation_id": "fixture-invocation"}\n'])
        rows, data = self.observed()
        self.assertEqual([row['event'] for row in rows], [
            'invocation_start', 'invocation_returned', 'invocation_terminal'])
        self.assertEqual(rows[-1]['outcome'], 'returned')
        self.assertEqual(data['mode'], 'ordinary')
        for name in ('response_prepare', 'native_handler', 'result_write', 'end_write'):
            self.assertEqual(data['stages'][name]['succeeded'], 1)
            self.assertGreaterEqual(data['stages'][name]['duration_ns'], 10_000_000)
        self.assertGreaterEqual(data['stages']['result_encode']['duration_ns'], 5_000_000)
        self.assertEqual(data['stages']['error_write']['calls'], 0)
        total = sum(stats['duration_ns'] for stats in data['stages'].values())
        self.assertLessEqual(total, rows[-1]['monotonic_ns'] - rows[0]['monotonic_ns'])

    async def test_native_stream_keeps_frames_and_measures_final_exhaustion(self):
        target = self.root / 'native.bin'
        target.write_bytes(b'\x00\xff\x80\n' * 128)
        native = self.worker.operations['fs']
        expected = [x async for x in native.read_file_stream(str(target), mode='bytes', chunk_size=16)]
        response = CapturedResponse()
        with mock.patch('aiohttp.web.StreamResponse', return_value=response):
            await self.worker.call(self.request('read_file_stream', path=str(target), mode='bytes', chunk_size=16))
        encoded = [(json.dumps(result_frame(value, 'fixture-invocation'), ensure_ascii=False) + '\n').encode()
                   for value in expected]
        self.assertEqual(response.frames[:-1], encoded)
        rows, data = self.observed()
        self.assertEqual(len(rows), 3)
        self.assertEqual(data['mode'], 'streaming')
        self.assertEqual(data['stages']['native_handler']['calls'], len(expected) + 1)
        self.assertEqual(data['stages']['native_handler']['succeeded'], len(expected))
        self.assertEqual(data['stages']['native_handler']['exhausted'], 1)
        self.assertEqual(data['stages']['result_encode']['calls'], len(expected))
        self.assertEqual(data['stages']['result_write']['calls'], len(expected))
        self.assertEqual(len(data['phases']), 8)  # Independent of the number of native chunks.

    async def test_empty_stream_has_no_invented_result_or_process_terminal(self):
        async def empty(**params):
            if False:
                yield None
        self.worker.operations['fs'] = SimpleNamespace(read_file_stream=empty)
        response = CapturedResponse()
        with mock.patch('aiohttp.web.StreamResponse', return_value=response):
            await self.worker.call(self.request('read_file_stream'))
        rows, data = self.observed()
        self.assertEqual(data['stages']['native_handler']['exhausted'], 1)
        self.assertEqual(data['stages']['result_write']['calls'], 0)
        self.assertNotIn('native_code', rows[1])
        self.assertNotIn('first_result_ready', [p['name'] for p in data['phases']])
        self.assertEqual(len(response.frames), 1)

    async def test_cancelled_native_wait_preserves_terminal_and_missing_results(self):
        entered = asyncio.Event()
        async def blocked(**params):
            entered.set()
            await asyncio.Event().wait()
        self.worker.operations['fs'] = SimpleNamespace(read_file=blocked)
        response = CapturedResponse()
        with mock.patch('aiohttp.web.StreamResponse', return_value=response):
            task = asyncio.create_task(self.worker.call(self.request()))
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        rows, data = self.observed()
        self.assertEqual([row['event'] for row in rows], [
            'invocation_start', 'invocation_cancelled', 'invocation_terminal'])
        self.assertEqual(rows[-1]['outcome'], 'canceled')
        self.assertEqual(data['stages']['native_handler']['cancelled'], 1)
        self.assertEqual(data['stages']['result_write']['calls'], 0)
        self.assertEqual(data['stages']['end_write']['calls'], 0)
        finished = next(p for p in data['phases'] if p['name'] == 'native_call_finished')
        self.assertEqual(finished['outcome'], 'cancelled')

    async def test_prepare_failure_keeps_error_write_failure_evidence(self):
        response = CapturedResponse(fail_prepare=True)
        with mock.patch('aiohttp.web.StreamResponse', return_value=response):
            with self.assertRaisesRegex(RuntimeError, 'before prepare'):
                await self.worker.call(self.request())
        rows, data = self.observed()
        self.assertEqual(rows[-1]['outcome'], 'error')
        self.assertEqual(data['stages']['response_prepare']['failed'], 1)
        self.assertEqual(data['stages']['native_handler']['calls'], 0)
        self.assertEqual(data['stages']['error_write']['failed'], 1)
        self.assertEqual(data['stages']['end_write']['calls'], 0)

    async def test_disconnection_does_not_become_successful_write(self):
        target = self.root / 'native.txt'
        target.write_text('native')
        def disconnect(attempt, value):
            raise ConnectionResetError('fixture disconnected')
        response = CapturedResponse(fail_write=disconnect)
        with mock.patch('aiohttp.web.StreamResponse', return_value=response):
            with self.assertRaises(ConnectionResetError):
                await self.worker.call(self.request(path=str(target)))
        rows, data = self.observed()
        self.assertEqual(rows[-1]['outcome'], 'disconnected')
        self.assertEqual(data['stages']['result_write']['failed'], 1)
        self.assertEqual(data['stages']['end_write']['calls'], 0)
        self.assertNotIn('first_result_written', [p['name'] for p in data['phases']])

    async def test_failed_end_frame_and_error_recovery_retain_both_attempts(self):
        target = self.root / 'native.txt'
        target.write_text('native')
        def fail_first_end(attempt, value):
            if attempt == 2:
                raise RuntimeError('fixture 结束帧失败')
        response = CapturedResponse(fail_write=fail_first_end)
        with mock.patch('aiohttp.web.StreamResponse', return_value=response):
            await self.worker.call(self.request(path=str(target)))
        rows, data = self.observed()
        self.assertEqual([row['event'] for row in rows], [
            'invocation_start', 'invocation_returned', 'invocation_error', 'invocation_terminal'])
        self.assertEqual(rows[-1]['outcome'], 'error')
        self.assertEqual(data['stages']['end_write']['calls'], 2)
        self.assertEqual(data['stages']['end_write']['failed'], 1)
        self.assertEqual(data['stages']['end_write']['succeeded'], 1)
        ends = [p for p in data['phases'] if p['name'] == 'end_frame_finished']
        self.assertEqual([(p['attempt'], p['outcome']) for p in ends], [(1, 'failed'), (2, 'succeeded')])
        expected_error = {'event': 'error', 'invocation_id': 'fixture-invocation',
                          'error': {'type': 'RuntimeError', 'message': 'fixture 结束帧失败'}}
        self.assertEqual(response.frames[1], (json.dumps(expected_error) + '\n').encode())

    async def test_disabled_observation_adds_no_terminal_field(self):
        self.worker.binding['worker_observation'] = False
        target = self.root / 'native.txt'
        target.write_text('native')
        with mock.patch('aiohttp.web.StreamResponse', return_value=CapturedResponse()):
            await self.worker.call(self.request(path=str(target)))
        rows = [json.loads(line) for line in (self.root / 'events.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all('worker_observation' not in row for row in rows))


if __name__ == '__main__':
    unittest.main()
