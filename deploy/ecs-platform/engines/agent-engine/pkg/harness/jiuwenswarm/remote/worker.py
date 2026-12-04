"""Run pinned LOCAL operations inside the Runner-owned guest process group."""
import argparse
import asyncio
from contextlib import contextmanager, nullcontext
import hmac
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import uuid

# The harness invokes this trusted staged script with Python -I.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from wire import METHODS, PROTOCOL, decode_fields, result_frame


class WorkerObservation:
    """Bounded per-request timings, using the existing ledger monotonic clock."""
    STAGES = ('response_prepare', 'native_handler', 'result_encode', 'result_write',
              'error_encode', 'error_write', 'end_encode', 'end_write')

    def __init__(self, clock, streaming, enabled):
        self.enabled = enabled
        self.clock = clock
        self.mode = 'streaming' if streaming else 'ordinary'
        self.phases = []
        self.first_result_ready = self.first_result_written = False
        self.end_attempts = 0
        self.stages = {name: {'calls': 0, 'succeeded': 0, 'failed': 0,
                             'cancelled': 0, 'exhausted': 0, 'duration_ns': 0}
                       for name in self.STAGES} if enabled else {}

    def mark(self, name, stamp=None, **fields):
        if self.enabled:
            self.phases.append({'sequence': len(self.phases) + 1, 'name': name,
                                'monotonic_ns': time.monotonic_ns() if stamp is None else stamp,
                                **fields})

    def measure(self, stage=None, start=None, finish=None, **fields):
        if not self.enabled:
            return nullcontext()
        return self._measure(stage, start, finish, fields)

    @contextmanager
    def _measure(self, stage, start, finish, fields):
        began = time.monotonic_ns()
        if start:
            self.mark(start, began, **fields)
        stats = self.stages[stage] if stage is not None else None
        if stats is not None:
            stats['calls'] += 1
        outcome = 'succeeded'
        try:
            yield
        except StopAsyncIteration:
            outcome = 'exhausted' if stage == 'native_handler' and self.mode == 'streaming' else 'failed'
            raise
        except asyncio.CancelledError:
            outcome = 'cancelled'
            raise
        except BaseException:
            outcome = 'failed'
            raise
        finally:
            ended = time.monotonic_ns()
            if stats is not None:
                stats[outcome] += 1
                stats['duration_ns'] += ended - began
            if finish:
                self.mark(finish, ended, outcome=outcome, **fields)

    def result_ready(self):
        if not self.first_result_ready:
            self.mark('first_result_ready')
            self.first_result_ready = True

    def result_written(self):
        if not self.first_result_written:
            self.mark('first_result_written')
            self.first_result_written = True

    def snapshot(self):
        return {'schema_version': 1, 'clock_domain': self.clock['clock_domain'],
                'mode': self.mode, 'finalized_monotonic_ns': time.monotonic_ns(),
                'phases': self.phases, 'stages': self.stages}


class Ledger:
    def __init__(self, path):
        self.path = path
        self.bytes = 0
        self.failures = 0
        self.dropped = 0
        self.attempted = self.written = 0
        before = time.monotonic_ns()
        unix = time.time_ns()
        after = time.monotonic_ns()
        self.clock = {'emitter_id': uuid.uuid4().hex,
                      'origin_monotonic_ns': (before + after) // 2,
                      'origin_unix_ns': unix,
                      'anchor_before_monotonic_ns': before,
                      'anchor_after_monotonic_ns': after}
        self.clock['clock_domain'] = 'jiuwen-worker/' + self.clock['emitter_id']
        try:
            Path(path).touch(mode=0o600)
        except OSError:
            self.failures += 1

    def emit(self, event, request, **fields):
        self.attempted += 1
        row = {'schema_version': PROTOCOL, 'event': event,
               'sequence': self.attempted, 'clock_domain': self.clock['clock_domain'],
               'invocation_id': request.get('invocation_id'),
               'identity': request.get('identity'), 'operation': request.get('operation'),
               'monotonic_ns': time.monotonic_ns(), 'unix_ns': time.time_ns(), **fields}
        data = (json.dumps(row, separators=(',', ':')) + '\n').encode()
        if self.bytes + len(data) > 64 * 1024 * 1024:
            self.dropped += 1
            return
        try:
            with open(self.path, 'ab', buffering=0) as out:
                count = out.write(data)
            self.bytes += count
            if count != len(data):
                self.failures += 1
            else:
                self.written += 1
        except OSError:
            self.failures += 1


class Worker:
    def __init__(self, binding):
        from openjiuwen.core.sys_operation.base import OperationMode
        from openjiuwen.core.sys_operation.config import LocalWorkConfig
        from openjiuwen.core.sys_operation.local.fs_operation import FsOperation
        from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
        self.binding = binding
        self.operation_observer = None
        if binding.get('worker_observation'):
            try:
                import sandbox_operation
                sandbox_operation.install()
                self.operation_observer = sandbox_operation
            except Exception:
                pass  # The terminal record declares missing instrumentation.
        self.process_observer = None
        self.process_observation_status = 'not_enabled'
        if binding.get('process_observation'):
            module = importlib.util.find_spec('openjiuwen.core.sys_operation.local.aries_process_observer')
            verified = binding.get('process_observation_files', {})
            if module is None:
                if verified:
                    raise RuntimeError('verified native process observer module is missing')
                self.process_observation_status = 'unsupported_native_process_hook'
            else:
                shell = importlib.util.find_spec('openjiuwen.core.sys_operation.local.shell_operation')
                if len(verified) != 2 or {module.origin, shell.origin} != set(verified):
                    raise RuntimeError('native process observer lacks a verified creation hook')
                for filename, digest in verified.items():
                    if hashlib.sha256(Path(filename).read_bytes()).hexdigest() != digest:
                        raise RuntimeError('verified native process observer changed')
                from openjiuwen.core.sys_operation.local import aries_process_observer
                aries_process_observer.configure(binding, Path(binding['evidence_path']).with_name('process-events.jsonl'))
                self.process_observer = aries_process_observer
                self.process_observation_status = 'enabled'
        # This is the same unrestricted LOCAL config used by the native harness.
        config = LocalWorkConfig(shell_allowlist=None, restrict_to_sandbox=False)
        self.operations = {
            'fs': FsOperation('fs', OperationMode.LOCAL, 'Native filesystem', config),
            'shell': ShellOperation('shell', OperationMode.LOCAL, 'Native shell', config),
        }
        self.active = {}
        self.invocations = {}
        self.ledger = Ledger(binding['evidence_path'])
        self.closing = False
        self.terminal = 0
        self.index_failures = 0
        self.checkpoint()

    def checkpoint(self):
        index = {'schema_version': 1, 'run_id': self.binding['run_id'],
                 'task_id': self.binding['task_id'], 'binding_id': self.binding['binding_id'],
                 'clock': self.ledger.clock, 'admitted': len(self.invocations),
                 'terminal': self.terminal, 'active': len(self.active), 'closing': self.closing,
                 'attempted': self.ledger.attempted, 'written': self.ledger.written,
                 'dropped': self.ledger.dropped, 'write_failures': self.ledger.failures,
                 'index_write_failures': self.index_failures,
                 'measurement_scope': 'worker_request_prepare_to_native_result_write_not_process'}
        path = Path(self.binding['evidence_path']).with_name('worker-index.json')
        temporary = path.with_suffix('.tmp')
        try:
            temporary.write_text(json.dumps(index, separators=(',', ':')) + '\n')
            temporary.replace(path)
        except OSError:
            self.index_failures += 1

    def app(self):
        from aiohttp import web
        app = web.Application(client_max_size=0)
        app.router.add_get('/health', self.health)
        # /health can be intercepted by a provider gateway; this route reaches us.
        app.router.add_get('/aries/worker/health', self.health)
        app.router.add_post('/call', self.call)
        app.router.add_post('/cancel', self.cancel)
        app.router.add_post('/quiesce', self.quiesce)
        app.on_shutdown.append(self.shutdown)
        return app

    def authorize(self, request):
        from aiohttp import web
        expected = self.binding['worker_token']
        if not hmac.compare_digest(request.headers.get('X-Aries-Worker-Token', ''), expected):
            raise web.HTTPUnauthorized()

    def check_binding(self, body):
        from aiohttp import web
        if body.get('schema_version') != PROTOCOL or body.get('binding_id') != self.binding['binding_id']:
            raise web.HTTPConflict(text='binding mismatch')

    async def health(self, request):
        from aiohttp import web
        self.authorize(request)
        return web.json_response({'schema_version': PROTOCOL,
                                  'binding_id': self.binding['binding_id'],
                                  'pid': os.getpid(),
                                  'process_start_ticks': Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19],
                                  'closing': self.closing,
                                  'process_observation_enabled': self.process_observer is not None,
                                  'process_observation_status': self.process_observation_status,
                                  'observer_write_failures': self.ledger.failures,
                                  'observer_dropped': self.ledger.dropped})

    async def call(self, request):
        from aiohttp import web
        from openjiuwen.core.sys_operation.cwd import init_cwd
        from openjiuwen.core.sys_operation.shell_process_registry import (
            set_shell_session_id, reset_shell_session_id, kill_shell_processes_for_session,
        )
        self.authorize(request)
        body = await request.json()
        self.check_binding(body)
        identity = body.get('identity')
        if not isinstance(identity, dict) or any(
            identity.get(k) != self.binding[k] for k in ('run_id', 'task_id')
        ):
            raise web.HTTPConflict(text='attempt mismatch')
        invocation = body.get('invocation_id')
        if not isinstance(invocation, str) or not invocation or len(invocation) > 128:
            raise web.HTTPBadRequest(text='invocation required')
        if self.closing or invocation in self.invocations:
            raise web.HTTPConflict(text='closed or duplicate invocation')
        operation = body.get('operation', {})
        kind, method = operation.get('kind'), operation.get('method')
        if kind not in METHODS or method not in METHODS[kind]:
            raise web.HTTPBadRequest(text='unsupported native operation')
        streaming = method.endswith('_stream')
        if body.get('stream') is not streaming:
            raise web.HTTPBadRequest(text='stream mismatch')
        params = decode_fields(body.get('params', {}), body.get('params_bytes', []), ('content',))
        # Registry keys distinguish concurrent invocations; the native session is retained separately.
        registry_key = 'aries_' + invocation
        init_cwd(body.get('cwd') or self.binding['workdir'])
        self.invocations[invocation] = (registry_key, identity.get('session_id'))
        self.active[invocation] = asyncio.current_task()
        token = set_shell_session_id(registry_key)
        process_token = (self.process_observer.set_identity(dict(identity, invocation_id=invocation))
                         if self.process_observer is not None else None)
        operations = []
        operation_token = (self.operation_observer.set_sink(dict(identity, invocation_id=invocation), operations)
                           if self.operation_observer is not None else None)
        response = web.StreamResponse(headers={'Content-Type': 'application/x-ndjson'})
        self.ledger.emit('invocation_start', body)
        self.checkpoint()
        observation = WorkerObservation(self.ledger.clock, streaming,
                                        self.binding.get('worker_observation', False))
        outcome = 'unknown'
        async def send(value, kind='result', ensure_ascii=False):
            # Keep the original per-frame encoding and write/flush behavior.
            with observation.measure(kind + '_encode'):
                frame = result_frame(value, invocation) if kind == 'result' else value
                encoded = (json.dumps(frame, ensure_ascii=ensure_ascii) + '\n').encode()
            with observation.measure(kind + '_write'):
                await response.write(encoded)
            if kind == 'result':
                observation.result_written()

        async def send_end(ensure_ascii=False):
            observation.end_attempts += 1
            with observation.measure(start='end_frame_started', finish='end_frame_finished',
                                     attempt=observation.end_attempts):
                await send({'event': 'end', 'invocation_id': invocation},
                           'end', ensure_ascii=ensure_ascii)

        try:
            with observation.measure('response_prepare', 'response_prepare_started',
                                     'response_prepare_finished'):
                await response.prepare(request)
            handler = getattr(self.operations[kind], method)
            if streaming:
                # This outer window includes encoding/write between native iterations;
                # only native_handler durations measure the actual __anext__ awaits.
                with observation.measure(start='streaming_loop_started', finish='streaming_loop_finished'):
                    iterator = handler(**params).__aiter__()
                    try:
                        while True:
                            try:
                                with observation.measure('native_handler'):
                                    result = await iterator.__anext__()
                            except StopAsyncIteration:
                                break
                            observation.result_ready()
                            await send(result)
                    finally:
                        # Like async-for, release the iterator before error handling;
                        # do not add an aclose/extra await to native cancellation.
                        del iterator
            else:
                with observation.measure('native_handler', 'native_call_started', 'native_call_finished'):
                    result = await handler(**params)
                observation.result_ready()
                await send(result)
            # A background 'started' result is a launch result, never a process exit.
            fields = {'native_code': result.code} if 'result' in locals() else {}
            data = getattr(result, 'data', None) if 'result' in locals() else None
            for key in ('exit_code', 'pid', 'status'):
                value = getattr(data, key, None)
                if value is not None:
                    fields[key] = value
            self.ledger.emit('invocation_returned', body, **fields)
            await send_end()
            outcome = 'returned'
            return response
        except asyncio.CancelledError:
            outcome = 'canceled'
            kill_shell_processes_for_session(registry_key)
            self.ledger.emit('invocation_cancelled', body)
            raise
        except (ConnectionError, ConnectionResetError):
            outcome = 'disconnected'
            kill_shell_processes_for_session(registry_key)
            self.ledger.emit('transport_disconnected', body)
            raise
        except Exception as exc:
            outcome = 'error'
            self.ledger.emit('invocation_error', body, error_type=type(exc).__name__)
            await send({'event': 'error', 'invocation_id': invocation,
                        'error': {'type': type(exc).__name__, 'message': str(exc)}},
                       'error', ensure_ascii=True)
            await send_end(ensure_ascii=True)
            return response
        finally:
            details = {'worker_observation': observation.snapshot()} if observation.enabled else {}
            if observation.enabled:
                details['sandbox_operation_status'] = 'enabled' if operation_token is not None else 'unsupported'
                details['sandbox_operations'] = operations
            self.ledger.emit('invocation_terminal', body, outcome=outcome, **details)
            self.active.pop(invocation, None)
            self.terminal += 1
            self.checkpoint()
            reset_shell_session_id(token)
            if process_token is not None:
                self.process_observer.reset_identity(process_token)
            if operation_token is not None:
                self.operation_observer.reset_sink(operation_token)

    async def cancel(self, request):
        from aiohttp import web
        self.authorize(request)
        body = await request.json()
        self.check_binding(body)
        scope = body.get('scope', 'invocation')
        if scope == 'session_tree':
            sid = body.get('session_id')
            if not isinstance(sid, str) or not sid:
                raise web.HTTPBadRequest(text='session required')
            ids = [key for key, (_, native_sid) in self.invocations.items()
                   if native_sid == sid or (isinstance(native_sid, str) and native_sid.startswith(sid + '_'))]
        elif scope == 'invocation':
            ids = [body.get('invocation_id')]
        else:
            raise web.HTTPBadRequest(text='unsupported cancellation scope')
        known, signalled = await self.cancel_ids(ids)
        return web.json_response({'schema_version': PROTOCOL, 'binding_id': self.binding['binding_id'],
            'invocations_found': known, 'native_processes_signalled': signalled,
            'active_calls_joined': True, 'process_tree_absence': 'unconfirmed_until_group_stop'})

    async def cancel_ids(self, ids):
        from openjiuwen.core.sys_operation.shell_process_registry import kill_shell_processes_for_session
        known = signalled = 0
        tasks = []
        for invocation in ids:
            entry = self.invocations.get(invocation)
            if entry is None:
                continue
            known += 1
            signalled += kill_shell_processes_for_session(entry[0])
            task = self.active.get(invocation)
            if task is not None and task is not asyncio.current_task():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return known, signalled

    async def shutdown(self, app):
        self.closing = True
        await self.cancel_ids(list(self.invocations))
        await self.finish_process_observation()
        self.checkpoint()

    async def finish_process_observation(self):
        if self.process_observer is None:
            return None
        try:
            return await self.process_observer.wait_for_completion(2)
        finally:
            self.process_observer.finalize()

    async def quiesce(self, request):
        from aiohttp import web
        self.authorize(request)
        body = await request.json()
        self.check_binding(body)
        self.closing = True
        await self.cancel_ids(list(self.invocations))
        complete = await self.finish_process_observation()
        self.checkpoint()
        return web.json_response({'schema_version': PROTOCOL, 'binding_id': self.binding['binding_id'],
                                  'process_observation_complete': complete,
                                  'process_tree_absence': 'unconfirmed_until_group_stop'})


def main():
    from aiohttp import web
    parser = argparse.ArgumentParser()
    parser.add_argument('--binding', required=True)
    parser.add_argument('--listen', required=True)
    args = parser.parse_args()
    binding = json.loads(Path(args.binding).read_text())
    if binding['schema_version'] != PROTOCOL:
        raise ValueError('unsupported binding schema')
    os.environ['HOME'] = binding['home']
    # Restore the presentation image's native tools after contained launch.
    if Path('/opt/aries-presentation/node_modules').is_dir():
        os.environ['PATH'] = str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH']
        os.environ['NODE_PATH'] = '/opt/aries-presentation/node_modules'
    # The containment launcher clears inherited variables. Restore only the
    # task binding's declared environment; explicit task values win over image defaults.
    os.environ.update(binding.get('command_env') or {})
    os.chdir(binding['home'])
    host, port = args.listen.rsplit(':', 1)
    web.run_app(Worker(binding).app(), host=host, port=int(port),
                access_log=None, print=None, handler_cancellation=True)


if __name__ == '__main__':
    main()
