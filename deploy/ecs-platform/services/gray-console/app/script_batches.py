"""Gray-only, durable all-ready script batches. Python 3.9; no SDK lifecycle calls.

Console imports ScriptBatches; systemd invokes this same file as an independent
worker. A lost launch/create/execute acknowledgement is never retried. Recovery
is cleanup-only and operates exclusively on each member's private owned ledger.
"""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
import csv
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid

from gray_provider import GrayProvider, GrayError, GRAY_API, atomic_json, utc

GLOBAL_LOCK = '/opt/aries-artifacts/e2b-platform-deployment-1/deployment.lock'
NATIVE_JOBS = '/opt/aries-native-backend/state/jobs'
MAX_CONCURRENCY = 200
MAX_SCRIPT_TIMEOUT = 2400
MAX_PREPARE_TIMEOUT = 600
OUTPUT_BYTES = 65536
PREVIEW_BYTES = 4096
MODE = 'systemd-script-v1'
TERMINAL = {'passed', 'failed', 'cancelled', 'needs_attention'}
TEMPLATE_KEYS = ('architecture', 'template_id', 'build_id', 'image', 'cpu_count', 'memory_mb')


def _read(path):
    if path.is_symlink():
        raise GrayError('script_state_symlink', 409)
    return json.loads(path.read_text())


def _once(path, value):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _locked(path, nonblocking=False):
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield
    finally:
        os.close(fd)


def _uuid(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError()
        return value
    except (ValueError, AttributeError):
        raise GrayError('invalid_script_request_id', 400) from None


def _number(value, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        raise GrayError('invalid_script_number', 400)
    return value


def _path(value):
    if not isinstance(value, str) or not value.startswith('/') or '\x00' in value or len(value) > 4096:
        raise GrayError('invalid_script_path', 400)
    return value


def normalize(body):
    if not isinstance(body, dict) or set(body) - {'request_id', 'count', 'architecture', 'template_id', 'build_id', 'image', 'script', 'cwd', 'timeout_seconds', 'prepare_timeout_seconds'}:
        raise GrayError('invalid_script_request', 400)
    rid = _uuid(body.get('request_id'))
    arch = body.get('architecture')
    if arch not in ('x86', 'arm'):
        raise GrayError('architecture_not_allowed', 400)
    for key in ('template_id', 'build_id'):
        if not isinstance(body.get(key), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', body[key]):
            raise GrayError('template_build_pair_required', 400)
    script = body.get('script')
    if not isinstance(script, dict):
        raise GrayError('invalid_script', 400)
    args = script.get('args', [])
    if not isinstance(args, list) or len(args) > 256 or any(not isinstance(a, str) or '\x00' in a or len(a.encode()) > 8192 for a in args) or sum(len(a.encode()) for a in args) > 65536:
        raise GrayError('invalid_script_arguments', 400)
    mode = script.get('mode')
    if mode == 'path':
        if set(script) - {'mode', 'path', 'args', 'interpreter'}:
            raise GrayError('invalid_script', 400)
        spec = {'mode': mode, 'path': _path(script.get('path')), 'args': args}
        if script.get('interpreter'):
            if script['interpreter'] not in ('bash', 'sh', 'python3'):
                raise GrayError('invalid_script_interpreter', 400)
            spec['interpreter'] = script['interpreter']
    elif mode == 'inline':
        if set(script) - {'mode', 'content', 'interpreter', 'args'} or script.get('interpreter', 'bash') not in ('bash', 'sh', 'python3'):
            raise GrayError('invalid_script', 400)
        content = script.get('content')
        if not isinstance(content, str) or not content.strip() or '\x00' in content or len(content.encode()) > 65536:
            raise GrayError('invalid_inline_script', 400)
        spec = {'mode': mode, 'content': content, 'interpreter': script.get('interpreter', 'bash'), 'args': args}
    else:
        raise GrayError('invalid_script_mode', 400)
    value = {'request_id': rid, 'count': _number(body.get('count'), 1, MAX_CONCURRENCY), 'architecture': arch,
             'template_id': body['template_id'], 'build_id': body['build_id'], 'script': spec,
             'cwd': _path(body.get('cwd', '/')), 'timeout_seconds': _number(body.get('timeout_seconds', 300), 1, MAX_SCRIPT_TIMEOUT),
             'prepare_timeout_seconds': _number(body.get('prepare_timeout_seconds', 600), 1, MAX_PREPARE_TIMEOUT)}
    if body.get('image') is not None:
        if not isinstance(body['image'], str) or len(body['image']) > 4096:
            raise GrayError('invalid_script_image', 400)
        value['image'] = body['image']
    return value


def native_capacity_clear(jobs_path=NATIVE_JOBS):
    """Conservative persisted ownership gate; OS lock alone cannot survive a crash."""
    root = Path(jobs_path)
    if not root.exists():
        return True
    if root.is_symlink() or not root.is_dir():
        return False
    try:
        for folder in root.iterdir():
            if not folder.is_dir() or folder.is_symlink():
                return False
            job = _read(folder / 'job.json')
            result = job.get('result') or {}
            if (job.get('status') not in ('completed', 'failed', 'cancelled') or
                    any(result.get(k) is not True for k in ('cleanup_confirmed', 'native_cleanup_confirmed', 'adapter_stopped'))):
                return False
        return True
    except (OSError, ValueError, TypeError):
        return False


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def _start_ticks(pid):
    try:
        text = Path('/proc/' + str(int(pid)) + '/stat').read_text()
        return text[text.rfind(')') + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def _unit(rid, attempt):
    return 'aries-script-' + uuid.UUID(rid).hex + '-' + str(attempt) + '.service'


class SystemdScriptBackend:
    def __init__(self, run=subprocess.run):
        self.run = run

    @staticmethod
    def prepare(rid, attempt, mode):
        return {'mode': MODE, 'unit': _unit(rid, attempt), 'nonce': uuid.uuid4().hex,
                'attempt': attempt, 'action': mode}

    @staticmethod
    def description(rid, execution):
        return 'Aries script ' + rid + ' ' + execution['nonce']

    def launch(self, folder, spec):
        execution = spec['execution']
        prefix = 'worker-' + str(execution['attempt'])
        _once(folder / (prefix + '-spec.json'), spec)
        _once(folder / (prefix + '-launch.json'), {'ack': 'unknown', 'attempted_at': utc()})
        argv = ['systemd-run', '--unit=' + execution['unit'], '--description=' + self.description(spec['request_id'], execution),
                '--service-type=exec', '--property=Restart=no', '--property=RemainAfterExit=yes',
                '--property=KillMode=mixed', '--property=TimeoutStopSec=300', '--property=SendSIGKILL=no',
                '--property=UMask=0077', '--', sys.executable, str(Path(__file__).resolve()),
                '--spec', str(folder / (prefix + '-spec.json'))]
        result = self.run(argv, capture_output=True, text=True, timeout=15, check=False)
        if result.returncode != 0:
            raise GrayError('script_worker_launch_ack_unknown', 409)
        atomic_json(folder / (prefix + '-launch.json'), {'ack': 'accepted', 'attempted_at': utc()})

    def status(self, folder, rid, execution):
        """Only exact unit nonce + process start identity can prove a live worker."""
        try:
            if execution['unit'] != _unit(rid, execution['attempt']) or not re.fullmatch(r'[a-f0-9]{32}', execution['nonce']):
                return 'unknown'
            result = self.run(['systemctl', 'show', execution['unit'], '--property=Id,LoadState,ActiveState,SubState,MainPID,Description,ControlGroup'], capture_output=True, text=True, timeout=5, check=False)
            if result.returncode not in (0, 4):
                return 'unknown'
            fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
            marker_path = folder / ('worker-' + str(execution['attempt']) + '-started.json')
            marker = _read(marker_path) if marker_path.exists() else {}
            marker_live = bool(marker.get('process_start_ticks') and _start_ticks(marker.get('pid')) == marker.get('process_start_ticks'))
            if fields.get('Id') != execution['unit']:
                return 'unknown'
            if fields.get('LoadState') == 'not-found':
                launch = _read(folder / ('worker-' + str(execution['attempt']) + '-launch.json'))
                return 'dead' if launch.get('ack') == 'accepted' and not marker_live else 'unknown'
            if fields.get('Id') != execution['unit'] or fields.get('LoadState') != 'loaded' or fields.get('Description') != self.description(rid, execution):
                return 'unknown'
            expected = '/system.slice/' + execution['unit']
            if fields.get('ControlGroup') not in ('', expected):
                return 'unknown'
            pid = int(fields.get('MainPID', '-1'))
            if fields.get('ActiveState') in ('active', 'activating', 'deactivating') and fields.get('SubState') != 'exited':
                if marker.get('execution') == execution and marker.get('pid') == pid and marker_live:
                    return 'alive'
                return 'unknown'
            if fields.get('ActiveState') in ('inactive', 'failed') or fields.get('SubState') == 'exited':
                if pid != 0 or marker_live or not Path('/sys/fs/cgroup/cgroup.controllers').is_file():
                    return 'unknown'
                cgroup = Path('/sys/fs/cgroup') / expected.lstrip('/')
                if cgroup.exists():
                    files = list(cgroup.rglob('cgroup.procs'))
                    if not files or any(p.read_text().strip() for p in files):
                        return 'unknown'
                return 'dead'
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pass
        return 'unknown'


class ScriptBatches:
    def __init__(self, state_dir, config_path, provider=None, backend=None, native_jobs=NATIVE_JOBS):
        self.root = Path(state_dir).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config = str(Path(config_path).resolve())
        self.provider = provider
        self.backend = backend or SystemdScriptBackend()
        self.native_jobs = str(native_jobs)

    def _folder(self, rid):
        folder = self.root / _uuid(rid)
        if folder.is_symlink():
            raise GrayError('script_state_symlink', 409)
        return folder

    def _batch(self, rid):
        try:
            return _read(self._folder(rid) / 'batch.json')
        except FileNotFoundError:
            raise GrayError('script_batch_not_found', 404) from None

    def _view(self, batch, detail=True):
        value = json.loads(json.dumps(batch))
        value.pop('request', None)
        value.pop('request_sha256', None)
        folder = self._folder(batch['request_id'])
        proof_path = folder / ('worker-' + str(batch['execution']['attempt']) + '-dead.json')
        proof = _read(proof_path) if proof_path.exists() else {}
        worker = 'dead' if proof.get('execution') == batch['execution'] else self.backend.status(folder, batch['request_id'], batch['execution'])
        if worker == 'dead' and batch['status'] in TERMINAL and not proof:
            atomic_json(proof_path, {'execution': batch['execution'], 'confirmed_at': utc()})
        value['worker_state'] = worker
        value['worker_unit'] = batch['execution']['unit']
        value.pop('execution', None)
        if worker == 'dead' and batch['status'] not in TERMINAL:
            value['status'] = 'needs_attention'
            value['phase'] = 'worker_lost_cleanup_required'
        value['admission_reserved'] = not (worker == 'dead' and batch['status'] in TERMINAL and batch.get('cleanup_confirmed') is True and type(batch.get('unknown_creation_count')) is int and batch['unknown_creation_count'] == 0)
        value['cancel_requested'] = (folder / 'cancel.json').exists()
        if not detail:
            value.pop('members', None)
        value['artifacts'] = {kind: '/api/script-batches/' + batch['request_id'] + '/artifacts/' + kind for kind in ('json', 'csv') if (folder / ('result.' + kind)).exists()}
        return value

    def inventory(self):
        batches = []
        with _locked(self.root / '.admission.lock'):
            for folder in sorted(self.root.iterdir(), key=lambda p: p.name):
                if folder.is_dir() and not folder.is_symlink() and (folder / 'batch.json').is_file():
                    batches.append(self._view(_read(folder / 'batch.json'), False))
        batches.sort(key=lambda b: b['created_at'], reverse=True)
        active = [b['request_id'] for b in batches if b['admission_reserved']]
        return {'max_concurrency': MAX_CONCURRENCY, 'max_timeout_seconds': MAX_SCRIPT_TIMEOUT,
                'max_prepare_timeout_seconds': MAX_PREPARE_TIMEOUT, 'available': not active and native_capacity_clear(self.native_jobs),
                'native_capacity_clear': native_capacity_clear(self.native_jobs),
                'active_batch_id': active[0] if active else None, 'batches': batches[:200]}

    def get(self, request_id):
        return {'batch': self._view(self._batch(request_id))}

    def submit(self, body):
        with _locked(self.root / '.admission.lock'):
            try:
                request = normalize(body)
            except GrayError:
                # A malformed retry must not look like a resource-free rejection
                # when this UUID already has a durable (possibly ambiguous) intent.
                existing = None
                if isinstance(body, dict):
                    try:
                        existing = self._folder(body.get('request_id')) / 'batch.json'
                    except GrayError:
                        pass
                if existing is not None and existing.exists():
                    raise GrayError('script_request_id_conflict', 409) from None
                raise
            rid, digest = request['request_id'], _digest(request)
            folder = self._folder(rid)
            if (folder / 'batch.json').exists():
                old = self._batch(rid)
                if old.get('request_sha256') != digest:
                    raise GrayError('script_request_id_conflict', 409)
                return {'batch': self._view(old)}
            for entry in self.root.iterdir():
                if entry.is_dir() and not entry.is_symlink() and (entry / 'batch.json').exists():
                    if self._view(_read(entry / 'batch.json'), False)['admission_reserved']:
                        raise GrayError('script_batch_active_or_cleanup_unconfirmed', 409)
            if not native_capacity_clear(self.native_jobs):
                raise GrayError('script_native_capacity_unconfirmed', 409)
            if self.provider is None:
                raise GrayError('script_template_provider_unavailable', 503)
            try:
                template = self.provider.resolve_template(request['architecture'], 'resources', request['template_id'], request['build_id'])
            except Exception:
                raise GrayError('script_template_precheck_failed', 409) from None
            template = {k: template.get(k) for k in TEMPLATE_KEYS}
            if not isinstance(template.get('image'), str) or not re.search(r'@sha256:[a-f0-9]{64}$', template['image']):
                raise GrayError('script_template_digest_required', 409)
            if request.get('image') is not None and request['image'] != template['image']:
                raise GrayError('script_template_image_changed', 409)
            if template['architecture'] != request['architecture'] or (template['template_id'], template['build_id']) != (request['template_id'], request['build_id']):
                raise GrayError('script_template_identity_mismatch', 409)
            folder.mkdir(mode=0o700)
            script = request['script']
            summary = {k: v for k, v in script.items() if k != 'content'}
            if script['mode'] == 'inline':
                summary.update(content_sha256=hashlib.sha256(script['content'].encode()).hexdigest(), content_bytes=len(script['content'].encode()))
            execution = self.backend.prepare(rid, 0, 'run')
            batch = {'schema': 'aries-script-batch-v1', 'request_id': rid, 'id': rid, 'request_sha256': digest,
                     'request': request, 'status': 'queued', 'phase': 'worker_launch', 'created_at': utc(),
                     'count': request['count'], 'architecture': request['architecture'], 'template': template,
                     'script': summary, 'cwd': request['cwd'], 'timeout_seconds': request['timeout_seconds'],
                     'prepare_timeout_seconds': request['prepare_timeout_seconds'], 'execution': execution,
                     'ready_count': 0, 'completed_count': 0, 'cleanup_confirmed': False, 'cleanup_count': 0,
                     'unknown_creation_count': 0, 'members': [{'index': i, 'status': 'queued', 'cleanup_confirmed': False} for i in range(request['count'])],
                     'timing_definition': {'guest_duration_seconds': 'guest monotonic subprocess lifetime including output drain',
                       'transport_duration_seconds': 'controller monotonic command call including provider verification and transport',
                       'start_spread_ms': 'controller dispatch spread after all-ready barrier; not synchronized guest clocks'},
                     'output_limit_bytes_per_stream': OUTPUT_BYTES, 'preview_limit_bytes_per_stream': PREVIEW_BYTES}
            atomic_json(folder / 'batch.json', batch)
            spec = {'schema': MODE, 'request_id': rid, 'folder': str(folder), 'root': str(self.root), 'config': self.config, 'execution': execution}
            try:
                self.backend.launch(folder, spec)
            except Exception:
                # Do not rewrite the worker's concurrently updated batch or retry.
                atomic_json(folder / 'launch-error.json', {'error': 'script_worker_launch_ack_unknown', 'at': utc()})
        return self.get(rid)

    def cancel(self, request_id):
        batch = self._batch(request_id)
        atomic_json(self._folder(request_id) / 'cancel.json', {'request_id': request_id, 'requested_at': utc()})
        return self.get(batch['request_id'])

    def reconcile(self, request_id):
        folder = self._folder(request_id)
        with _locked(self.root / '.admission.lock'):
            batch = self._batch(request_id)
            if self.backend.status(folder, request_id, batch['execution']) != 'dead':
                raise GrayError('script_worker_not_proven_dead', 409)
            if batch.get('cleanup_confirmed') is True and type(batch.get('unknown_creation_count')) is int and batch['unknown_creation_count'] == 0:
                return {'batch': self._view(batch)}
            # Reconciliation can delete known owned resources, never create/run.
            attempt = batch['execution']['attempt'] + 1
            execution = self.backend.prepare(request_id, attempt, 'cleanup')
            batch.update(execution=execution, status='reconciling', phase='cleanup_only')
            atomic_json(folder / 'batch.json', batch)
            spec = {'schema': MODE, 'request_id': request_id, 'folder': str(folder), 'root': str(self.root), 'config': self.config, 'execution': execution}
            try:
                self.backend.launch(folder, spec)
            except Exception:
                atomic_json(folder / ('launch-error-' + str(attempt) + '.json'), {'error': 'script_worker_launch_ack_unknown', 'at': utc()})
        return self.get(request_id)

    def artifact(self, request_id, kind):
        if kind not in ('json', 'csv'):
            raise GrayError('script_artifact_not_found', 404)
        path = self._folder(request_id) / ('result.' + kind)
        if not path.is_file() or path.is_symlink():
            raise GrayError('script_artifact_not_ready', 404)
        if path.stat().st_size > 192 << 20:
            raise GrayError('script_artifact_too_large', 413)
        return path, 'script-batch-' + request_id + '.' + kind, ('application/json' if kind == 'json' else 'text/csv; charset=utf-8')


# The image needs Python 3; preparation checks that fact without executing the
# requested script. Output pipes are drained concurrently with bounded retention.
GUEST_WRAPPER = r'''import json, os, signal, subprocess, sys, threading, time
from datetime import datetime, timezone
p=json.load(open(sys.argv[1])); limit=p['output_limit']; streams={}
def drain(name, pipe):
    data=bytearray(); total=0
    while True:
        chunk=pipe.read(65536)
        if not chunk: break
        total+=len(chunk)
        if len(data)<limit: data.extend(chunk[:limit-len(data)])
    streams[name]={'text':bytes(data).decode('utf-8','replace'),'bytes':total,'truncated':total>limit}
start=time.monotonic(); wall=datetime.now(timezone.utc).isoformat(); code=None; timed_out=False; error=None
try:
    proc=subprocess.Popen(p['argv'],cwd=p['cwd'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
    threads=[threading.Thread(target=drain,args=(name,pipe),daemon=True) for name,pipe in [('stdout',proc.stdout),('stderr',proc.stderr)]]
    for thread in threads: thread.start()
    try: code=proc.wait(timeout=p['timeout'])
    except subprocess.TimeoutExpired:
        timed_out=True; os.killpg(proc.pid,signal.SIGKILL); code=proc.wait(timeout=10)
    # Descendants must not keep pipes or work alive after the selected script exits.
    try: os.killpg(proc.pid,signal.SIGKILL)
    except ProcessLookupError: pass
    for thread in threads: thread.join(timeout=10)
    if any(thread.is_alive() for thread in threads): error='output_drain_incomplete'
except Exception as exc: error=type(exc).__name__
result={'schema':'aries-guest-script-v1','started_at':wall,'finished_at':datetime.now(timezone.utc).isoformat(),'guest_duration_seconds':time.monotonic()-start,'exit_code':code,'timed_out':timed_out,'error':error}
for name in ('stdout','stderr'):
    value=streams.get(name,{'text':'','bytes':0,'truncated':False}); result[name]=value['text']; result[name+'_bytes']=value['bytes']; result[name+'_truncated']=value['truncated']
path=p['result_path']; tmp=path+'.tmp'
with open(tmp,'w') as f: json.dump(result,f); f.flush(); os.fsync(f.fileno())
os.replace(tmp,path)
'''


def _preview(text):
    data = text.encode('utf-8')
    return data[:PREVIEW_BYTES].decode('utf-8', 'ignore'), len(data) > PREVIEW_BYTES


def _csv_text(value):
    value = '' if value is None else str(value)
    if value.lstrip(' \t\r\n').startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')):
        return "'" + value
    return value


class BatchWorker:
    def __init__(self, spec, provider_factory=GrayProvider):
        self.spec = spec
        self.folder = Path(spec['folder']).resolve()
        self.batch = _read(self.folder / 'batch.json')
        self.request = self.batch['request']
        self.providers = {}
        self.provider_factory = provider_factory
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.cleanup_locks = [threading.Lock() for _ in self.batch['members']]
        self.prepare_deadline = time.monotonic() + self.request['prepare_timeout_seconds']
        self.dispatch_times = []
        self.ready_times = {}
        self.global_lock_path = spec.get('global_lock', GLOBAL_LOCK)

    def cancelled(self):
        return self.cancel_event.is_set() or (self.folder / 'cancel.json').exists()

    def save(self):
        self.batch['updated_at'] = utc()
        self.batch['ready_count'] = sum(m.get('ready') is True for m in self.batch['members'])
        self.batch['completed_count'] = sum(m.get('execution_finished') is True for m in self.batch['members'])
        self.batch['cleanup_count'] = sum(m.get('cleanup_confirmed') is True for m in self.batch['members'])
        self.batch['unknown_creation_count'] = sum(m.get('creation_unknown') is True for m in self.batch['members'])
        atomic_json(self.folder / 'batch.json', self.batch)

    def update(self, index=None, **fields):
        with self.lock:
            (self.batch if index is None else self.batch['members'][index]).update(fields)
            self.save()

    def provider(self, index):
        with self.lock:
            if index not in self.providers:
                folder = self.folder / 'members' / ('%03d' % index)
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                self.providers[index] = self.provider_factory(self.spec['config'], folder / 'provider')
            return self.providers[index]

    def operation(self, index):
        return 'script-' + uuid.UUID(self.batch['request_id']).hex + '-' + str(index)

    def snapshot(self, index):
        p = self.provider(index)
        snapshot = p.creation_operation_snapshot(self.operation(index))
        sid = snapshot.get('sandbox_id')
        if sid and snapshot.get('owned') and snapshot.get('identity_matches'):
            self.update(index, sandbox_id=sid, cleanup_confirmed=bool(snapshot.get('deleted')), creation_unknown=False)
        elif snapshot.get('attempt_status') not in ('not_found', 'rejected'):
            self.update(index, creation_unknown=True)
        return snapshot

    def cleanup(self, index):
        with self.cleanup_locks[index]:
            try:
                snapshot = self.snapshot(index)
                row = self.batch['members'][index]
                if row.get('creation_unknown'):
                    return
                sid = row.get('sandbox_id')
                if not sid:
                    self.update(index, cleanup_confirmed=snapshot.get('attempt_status') in ('not_found', 'rejected'))
                    return
                if row.get('cleanup_confirmed'):
                    return
                result = self.provider(index).delete(sid)
                self.update(index, cleanup_confirmed=result.get('absence_confirmed') is True,
                            deletion_confirmed_at=utc(), process_stopped_by_deletion=result.get('absence_confirmed') is True)
            except Exception as exc:
                self.update(index, cleanup_error=self.provider(index).redact(str(exc))[:512])

    def prepare(self, index):
        if self.cancelled() or time.monotonic() >= self.prepare_deadline:
            self.update(index, status='not_started', cleanup_confirmed=True)
            return False
        p = self.provider(index)
        req, template = self.request, self.batch['template']
        prepare_started = time.monotonic()
        self.update(index, status='creating', creation_started_at=utc())
        try:
            fresh = p.resolve_template(req['architecture'], 'resources', req['template_id'], req['build_id'])
            if any(fresh.get(k) != template.get(k) for k in TEMPLATE_KEYS):
                raise GrayError('script_template_snapshot_changed', 409)
            if self.cancelled() or time.monotonic() >= self.prepare_deadline:
                raise GrayError('script_prepare_deadline_or_cancel', 409)
            create_started = time.monotonic()
            created = p.create(req['architecture'], purpose='interactive', ttl_seconds=3600,
                     operation_id=self.operation(index), sandbox_profile='resources',
                     template_id=req['template_id'], build_id=req['build_id'])
            self.update(index, creation_duration_seconds=time.monotonic() - create_started)
            snapshot = self.snapshot(index)
            if (snapshot.get('identity_matches') is not True or snapshot.get('connection_check', {}).get('status') != 'verified'
                    or created.get('owned') is not True or created.get('connectable') is not True
                    or any(created.get(k) != template.get(k) for k in TEMPLATE_KEYS)):
                raise GrayError('script_sandbox_connection_unverified', 409)
            sid = snapshot['sandbox_id']
            if self.cancelled() or time.monotonic() >= self.prepare_deadline:
                raise GrayError('script_prepare_deadline_or_cancel', 409)
            directory = '/tmp/' + self.operation(index)
            script = req['script']
            target = script['path'] if script['mode'] == 'path' else directory + '/inline'
            interpreter = script.get('interpreter')
            # Only fixed utilities and metadata checks; no evaluation of script content.
            checks = ['command -v python3 >/dev/null', 'test -d ' + shlex.quote(req['cwd'])]
            if interpreter:
                checks.append('command -v ' + interpreter + ' >/dev/null')
            if script['mode'] == 'path':
                checks.append(('test -r ' if interpreter else 'test -x ') + shlex.quote(target))
                checks.append('test -f ' + shlex.quote(target))
            checks.append('mkdir -m 700 -- ' + shlex.quote(directory))
            checked = p.run(sid, ' && '.join(checks), timeout=30, cwd='/')
            if checked['exit_code'] != 0:
                raise GrayError('script_preflight_failed_python3_path_interpreter_or_cwd', 409)
            argv = ([interpreter] if interpreter else []) + [target] + script['args']
            payload = {'argv': argv, 'cwd': req['cwd'], 'timeout': req['timeout_seconds'],
                       'output_limit': OUTPUT_BYTES, 'result_path': directory + '/result.json'}
            if script['mode'] == 'inline':
                p.write_file(sid, target, script['content'].encode())
            p.write_file(sid, directory + '/wrapper.py', GUEST_WRAPPER.encode())
            p.write_file(sid, directory + '/payload.json', json.dumps(payload).encode())
            if self.cancelled() or time.monotonic() >= self.prepare_deadline:
                raise GrayError('script_prepare_deadline_or_cancel', 409)
            self.ready_times[index] = time.monotonic()
            self.update(index, status='ready', ready=True, ready_at=utc(), guest_directory=directory, prepare_duration_seconds=time.monotonic() - prepare_started)
            return True
        except Exception as exc:
            self.update(index, status='prepare_failed', error=p.redact(str(exc))[:512], prepare_duration_seconds=time.monotonic() - prepare_started)
            self.snapshot(index)
            self.cancel_event.set()
            return False

    def execute(self, index, barrier):
        p = self.provider(index)
        row = self.batch['members'][index]
        try:
            # Intent is durable before barrier: recovery never executes it again.
            self.update(index, status='waiting_at_barrier', execution_intent_at=utc())
            barrier.wait(timeout=30)
        except threading.BrokenBarrierError:
            self.update(index, status='not_executed', error='script_barrier_broken')
            return
        if self.cancelled():
            self.update(index, status='not_executed')
            return
        transport_error = None
        directory = row['guest_directory']
        command = 'python3 ' + shlex.quote(directory + '/wrapper.py') + ' ' + shlex.quote(directory + '/payload.json')
        dispatch_at = utc()
        started = time.monotonic()  # No state lock/fsync between this mark and dispatch.
        try:
            p.run(row['sandbox_id'], command, timeout=self.request['timeout_seconds'] + 45, cwd='/')
        except Exception as exc:
            transport_error = p.redact(str(exc))[:512]
        duration = time.monotonic() - started
        with self.lock:
            self.dispatch_times.append(started)
        self.update(index, dispatch_at=dispatch_at, barrier_wait_seconds=started - self.ready_times.get(index, started))
        try:
            raw = p.read_file(row['sandbox_id'], row['guest_directory'] + '/result.json')
            if len(raw) > 1 << 20:
                raise ValueError('script_result_too_large')
            value = json.loads(raw)
            if value.get('schema') != 'aries-guest-script-v1' or any(not isinstance(value.get(k), str) or len(value[k].encode()) > OUTPUT_BYTES * 3 for k in ('stdout', 'stderr')):
                raise ValueError('script_result_invalid')
            duration_value = value.get('guest_duration_seconds')
            if (type(duration_value) not in (int, float) or not math.isfinite(duration_value) or duration_value < 0
                    or not (type(value.get('exit_code')) is int or (value.get('exit_code') is None and isinstance(value.get('error'), str) and bool(value['error'])))
                    or type(value.get('timed_out')) is not bool
                    or any(type(value.get(k)) is not int or value[k] < 0 for k in ('stdout_bytes', 'stderr_bytes'))
                    or any(type(value.get(k)) is not bool for k in ('stdout_truncated', 'stderr_truncated'))
                    or any(not isinstance(value.get(k), str) or len(value[k]) > 80 for k in ('started_at', 'finished_at'))
                    or (value.get('error') is not None and (not isinstance(value['error'], str) or len(value['error']) > 512))):
                raise ValueError('script_result_metrics_invalid')
            allowed = ('schema', 'started_at', 'finished_at', 'guest_duration_seconds', 'exit_code', 'timed_out', 'error', 'stdout', 'stderr', 'stdout_bytes', 'stderr_bytes', 'stdout_truncated', 'stderr_truncated')
            full = {k: value.get(k) for k in allowed}
            for key in ('stdout', 'stderr', 'error'):
                if full.get(key) is not None:
                    full[key] = p.redact(full[key])
            full.update(index=index, sandbox_id=row['sandbox_id'], transport_duration_seconds=duration, transport_error=transport_error)
            atomic_json(self.folder / 'members' / ('%03d' % index) / 'result.json', full)
            public = {k: v for k, v in full.items() if k not in ('schema', 'stdout', 'stderr')}
            for key in ('stdout', 'stderr'):
                public[key], public[key + '_preview_truncated'] = _preview(full[key])
            passed = full['exit_code'] == 0 and not full['timed_out'] and not full['error'] and not transport_error
            self.update(index, status='passed' if passed else 'failed', execution_finished=True, **{k: v for k, v in public.items() if k != 'index'})
        except Exception as exc:
            self.update(index, status='execution_unknown', execution_finished=True, transport_duration_seconds=duration,
                        error=transport_error or p.redact(str(exc))[:512], execution_outcome_unknown=True)

    def artifacts(self):
        result = json.loads(json.dumps(self.batch))
        result.pop('request', None)
        result.pop('request_sha256', None)
        result.pop('execution', None)
        for row in result['members']:
            path = self.folder / 'members' / ('%03d' % row['index']) / 'result.json'
            if path.exists():
                row.update(_read(path))
        atomic_json(self.folder / 'result.json', result)
        columns = ['index', 'sandbox_id', 'status', 'exit_code', 'guest_duration_seconds', 'transport_duration_seconds', 'stdout_bytes', 'stderr_bytes', 'stdout_truncated', 'stderr_truncated', 'cleanup_confirmed', 'error', 'transport_error', 'stdout', 'stderr']
        stream = io.StringIO(newline='')
        writer = csv.writer(stream)
        writer.writerow(columns)
        for row in result['members']:
            writer.writerow([_csv_text(row.get(key)) for key in columns])
        path = self.folder / 'result.csv'
        temporary = self.folder / '.result.csv.tmp'
        with open(temporary, 'w', encoding='utf-8-sig', newline='') as f:
            os.chmod(temporary, 0o600)
            f.write(stream.getvalue())
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)

    def run(self):
        cleanup_only = self.spec['execution']['action'] == 'cleanup'
        outcome = 'failed'
        guard = None
        try:
            # EX is shared with legacy EX and PPT workers' SH lifetime locks.
            # Nonblocking failure allocates nothing and never schedules a replay.
            guard = os.open(self.global_lock_path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not cleanup_only and not native_capacity_clear(self.spec.get('native_jobs', NATIVE_JOBS)):
                raise GrayError('script_native_capacity_unconfirmed', 409)
            if not cleanup_only:
                self.update(status='preparing', phase='creating_and_preparing', started_at=utc())
                with ThreadPoolExecutor(max_workers=min(16, self.batch['count'])) as pool:
                    futures = [pool.submit(self.prepare, i) for i in range(self.batch['count'])]
                    prepared = [f.result() for f in futures]
                if all(prepared) and not self.cancelled() and time.monotonic() < self.prepare_deadline:
                    barrier = threading.Barrier(self.batch['count'] + 1)
                    self.update(status='running', phase='all_ready_barrier')
                    with ThreadPoolExecutor(max_workers=self.batch['count']) as pool:
                        futures = [pool.submit(self.execute, i, barrier) for i in range(self.batch['count'])]
                        try:
                            # Wait until every execution thread is parked, then persist release.
                            deadline = time.monotonic() + 30
                            while barrier.n_waiting < self.batch['count'] and time.monotonic() < deadline and not self.cancelled():
                                time.sleep(.01)
                            if barrier.n_waiting != self.batch['count'] or self.cancelled():
                                barrier.abort()
                            else:
                                with self.lock:
                                    for member in self.batch['members']:
                                        member['status'] = 'executing'
                                    self.update(phase='executing', release_at=utc())
                                barrier.wait(timeout=5)
                            pending = set(futures)
                            while pending:
                                _, pending = wait(pending, timeout=.25, return_when=FIRST_COMPLETED)
                                if self.cancelled():
                                    self.update(phase='cancelling_cleanup')
                                    with ThreadPoolExecutor(max_workers=16) as cleaners:
                                        list(cleaners.map(self.cleanup, range(self.batch['count'])))
                                    # Deletion confirmation, not this event, proves processes stopped.
                                    for f in pending:
                                        f.result()
                                    break
                        finally:
                            barrier.abort()
                        for f in futures:
                            f.result()
                    outcome = 'passed' if all(m['status'] == 'passed' for m in self.batch['members']) else 'failed'
                else:
                    self.update(phase='barrier_not_released')
                if (self.folder / 'cancel.json').exists():
                    outcome = 'cancelled'
            else:
                self.update(phase='cleanup_only')
                outcome = 'cancelled' if (self.folder / 'cancel.json').exists() else ('passed' if all(m.get('status') == 'passed' for m in self.batch['members']) else 'failed')
        except Exception as exc:
            self.update(error=('script_global_capacity_busy' if isinstance(exc, BlockingIOError) else 'script_global_guard_unavailable' if isinstance(exc, OSError) and guard is None else 'script_worker_failure:' + type(exc).__name__))
        finally:
            self.update(status='cleaning', phase='owned_cleanup')
            with ThreadPoolExecutor(max_workers=min(16, self.batch['count'])) as pool:
                list(pool.map(self.cleanup, range(self.batch['count'])))
            clean = all(m.get('cleanup_confirmed') for m in self.batch['members']) and not any(m.get('creation_unknown') for m in self.batch['members'])
            spread = (max(self.dispatch_times) - min(self.dispatch_times)) * 1000 if self.dispatch_times else self.batch.get('start_spread_ms')
            self.update(status=outcome if clean else 'needs_attention', phase='finished', cleanup_confirmed=clean,
                        finished_at=utc(), start_spread_ms=spread)
            try:
                self.artifacts()
            finally:
                if guard is not None:
                    os.close(guard)
        return self.batch


def run_worker(spec, provider_factory=GrayProvider):
    root = Path(spec['root']).resolve()
    rid = _uuid(spec['request_id'])
    folder = Path(spec['folder']).resolve()
    execution = spec['execution']
    if (folder != root / rid or spec.get('schema') != MODE or execution.get('unit') != _unit(rid, execution.get('attempt'))
            or execution.get('action') not in ('run', 'cleanup') or type(execution.get('attempt')) is not int or execution['attempt'] < 0
            or not re.fullmatch(r'[a-f0-9]{32}', execution.get('nonce', ''))):
        raise ValueError('script_worker_scope_mismatch')
    with _locked(folder / '.worker.lock', True):
        batch = _read(folder / 'batch.json')
        if batch.get('execution') != execution or batch.get('request_id') != rid or normalize(batch.get('request')) != batch.get('request') or _digest(batch['request']) != batch.get('request_sha256'):
            raise ValueError('script_worker_identity_mismatch')
        if execution['action'] == 'run' and (batch.get('status') != 'queued' or execution['attempt'] != 0):
            raise ValueError('script_worker_replay_forbidden')
        _once(folder / ('worker-' + str(execution['attempt']) + '-started.json'), {'at': utc(), 'pid': os.getpid(), 'process_start_ticks': _start_ticks(os.getpid()), 'execution': execution})
        worker = BatchWorker(spec, provider_factory)
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                signal.signal(signum, lambda *_: worker.cancel_event.set())
        return worker.run()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--spec', required=True)
    args = parser.parse_args()
    run_worker(_read(Path(args.spec)))
