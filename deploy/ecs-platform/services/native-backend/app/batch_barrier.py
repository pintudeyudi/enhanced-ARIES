"""Durable, host-local all-ready barrier. No cloud calls or peer process control."""
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time

from gray_provider import atomic_json, checked_id, utc
from slot_config import MAX_SLOTS

WAIT_SECONDS = 600
POLL_SECONDS = .25
TERMINAL = {'completed', 'failed', 'cancelled', 'needs_attention'}


def read(path):
    path = Path(path)
    if path.is_symlink() or path.stat().st_size > 4 << 20:
        raise ValueError('invalid barrier evidence')
    return json.loads(path.read_text())


def epoch(value):
    # Go uses RFC3339Nano; Python 3.9 only accepts 3/6 fractional digits.
    # Truncate beyond microseconds for projection/ordering, preserving the
    # original evidence timestamp in every report and decision.
    value = re.sub(r'\.(\d{1,9})(?=Z|[+-]\d\d:\d\d$)',
                   lambda match: '.' + (match.group(1) + '000000')[:6], value)
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('barrier timestamp needs timezone')
    return parsed.timestamp()


def iso(value):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()


def identity(items):
    return 'batch-' + hashlib.sha256(json.dumps([x['job_id'] for x in items], separators=(',', ':')).encode()).hexdigest()[:32]


def process_identity(pid):
    """Linux birth identity; unknown and zombies never count as ready/alive."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        fields = (Path('/proc') / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] in ('Z', 'X'):
            return None
        return str(int(fields[19]))
    except (OSError, ValueError, IndexError):
        return None


class Barrier:
    def __init__(self, state, batch_id):
        self.state = Path(state).resolve()
        self.batch_id = checked_id(batch_id)
        self.directory = self.state / 'batches' / self.batch_id

    @contextmanager
    def lock(self):
        with (self.directory / 'decision.lock').open('a+') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def manifest(self):
        value = read(self.directory / 'manifest.json')
        if (value.get('schema') != 1 or value.get('batch_id') != self.batch_id
                or value.get('mode') != 'barrier' or not isinstance(value.get('members'), dict)
                or not 1 <= len(value['members']) <= MAX_SLOTS):
            raise ValueError('barrier manifest invalid')
        for job_id, member in value['members'].items():
            checked_id(job_id)
            if not isinstance(member, dict) or not isinstance(member.get('token'), str) or not member['token']:
                raise ValueError('barrier member invalid')
        epoch(value['deadline_at'])
        return value

    def freeze(self, jobs):
        if not isinstance(jobs, list) or not 1 <= len(jobs) <= MAX_SLOTS or len({job['id'] for job in jobs}) != len(jobs):
            raise ValueError('barrier membership invalid')
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        members = {job['id']: {'token': job['execution']['nonce'], 'slot': job['execution']['slot']} for job in jobs}
        now = time.time()
        value = {'schema': 1, 'batch_id': self.batch_id, 'mode': 'barrier',
                 'created_at': iso(now), 'deadline_at': iso(now + WAIT_SECONDS), 'members': members}
        with self.lock():
            if (self.directory / 'manifest.json').exists():
                if self.manifest()['members'] != members:
                    raise ValueError('barrier membership conflict')
            else:
                atomic_json(self.directory / 'manifest.json', value)
        return self.manifest()

    def bind(self, job):
        manifest = self.manifest()
        member = manifest['members'].get(job['id'])
        if (job.get('start_mode') != 'barrier' or job.get('batch_id') != self.batch_id
                or member != {'token': job['execution']['nonce'], 'slot': job['execution']['slot']}):
            raise ValueError('barrier job identity mismatch')
        return {'directory': str(self.directory), 'batch_id': self.batch_id,
                'job_id': job['id'], 'token': member['token'], 'timeout': '10m'}

    def register_controller(self, job, pid):
        binding = self.bind(job)
        ticks = process_identity(pid)
        if ticks is None:
            raise ValueError('barrier controller identity unconfirmed')
        with self.lock():
            path = self.directory / (job['id'] + '.controller.json')
            if path.exists():
                raise FileExistsError('controller already registered')
            atomic_json(path, {'job_id': job['id'], 'token': binding['token'],
                              'pid': pid, 'process_start_ticks': ticks})

    def decision(self, manifest=None):
        path = self.directory / 'decision.json'
        if not path.exists():
            return None
        value = read(path)
        manifest = manifest or self.manifest()
        if (value.get('schema') != 1 or value.get('batch_id') != self.batch_id
                or value.get('action') not in ('release', 'abort')
                or value.get('members') != {key: member['token'] for key, member in manifest['members'].items()}):
            raise ValueError('barrier decision identity mismatch')
        epoch(value['decided_at'])
        if value['action'] == 'release':
            epoch(value['release_at'])
        return value

    def _decide(self, manifest, action, reason=None):
        existing = self.decision(manifest)
        if existing:
            return existing
        now = time.time()
        value = {'schema': 1, 'batch_id': self.batch_id, 'action': action,
                 'decided_at': iso(now), 'members': {key: member['token'] for key, member in manifest['members'].items()}}
        if action == 'release':
            value['release_at'] = iso(now + 1)
        else:
            value['reason'] = reason or 'preparation_failed'
        # Lock serializes all decision writers; atomic rename prevents partial reads.
        atomic_json(self.directory / 'decision.json', value)
        return value

    def abort(self, reason):
        with self.lock():
            return self._decide(self.manifest(), 'abort', reason)

    def tick(self, force=False):
        """One global scan per interval, regardless of the number of monitors."""
        with self.lock():
            manifest = self.manifest()
            decision = self.decision(manifest)
            if decision:
                return decision
            now = time.time()
            if now >= epoch(manifest['deadline_at']):
                return self._decide(manifest, 'abort', 'readiness_deadline_exceeded')
            scan_path = self.directory / 'scan.json'
            if not force and scan_path.exists():
                scan = read(scan_path)
                if 0 <= now - scan.get('scanned_epoch', 0) < POLL_SECONDS:
                    return None
            ready = []
            for job_id, member in manifest['members'].items():
                folder = self.state / 'jobs' / job_id
                job = read(folder / 'job.json')
                if (job.get('id') != job_id or job.get('batch_id') != self.batch_id
                        or job.get('start_mode') != 'barrier' or (job.get('execution') or {}).get('nonce') != member['token']):
                    return self._decide(manifest, 'abort', 'member_identity_changed')
                if (folder / 'worker-cancel.json').exists() or job.get('status') in TERMINAL:
                    return self._decide(manifest, 'abort', 'member_cancelled_or_finished:' + job_id)
                started = folder / 'worker-started.json'
                if started.exists():
                    worker = read(started)
                    ticks = process_identity(worker.get('pid'))
                    if (ticks is None or ticks != str(worker.get('process_start_ticks'))
                            or (worker.get('execution') or {}).get('nonce') != member['token']):
                        return self._decide(manifest, 'abort', 'worker_lost:' + job_id)
                path = self.directory / (job_id + '.ready.json')
                controller_path = self.directory / (job_id + '.controller.json')
                if not path.exists():
                    # A controller that exits during setup cannot become ready later.
                    if controller_path.exists():
                        controller = read(controller_path)
                        if process_identity(controller.get('pid')) != str(controller.get('process_start_ticks')):
                            return self._decide(manifest, 'abort', 'controller_lost:' + job_id)
                    continue
                value = read(path)
                if (value.get('schema') != 1 or value.get('batch_id') != self.batch_id
                        or value.get('job_id') != job_id or value.get('token') != member['token']
                        or not value.get('run_id') or not value.get('task_id')):
                    return self._decide(manifest, 'abort', 'ready_identity_invalid:' + job_id)
                epoch(value['ready_at'])
                # Ready may race the Popen parent registering the child. Wait for it.
                if not controller_path.exists():
                    continue
                controller = read(controller_path)
                if (controller.get('job_id') != job_id or controller.get('token') != member['token']
                        or controller.get('pid') != value.get('pid')
                        or str(controller.get('process_start_ticks')) != str(value.get('process_start_ticks'))
                        or process_identity(value.get('pid')) != str(value.get('process_start_ticks'))):
                    return self._decide(manifest, 'abort', 'ready_controller_not_alive:' + job_id)
                ready.append(job_id)
            atomic_json(scan_path, {'scanned_epoch': now, 'ready': ready})
            if len(ready) == len(manifest['members']):
                return self._decide(manifest, 'release')
            return None

    def snapshot(self, jobs=None):
        manifest = self.manifest()
        decision = self.decision(manifest)
        known = {job['id']: job for job in jobs or []}
        members, starts = [], []
        for job_id, binding in manifest['members'].items():
            ready_at = None
            path = self.directory / (job_id + '.ready.json')
            if path.exists():
                value = read(path)
                if (value.get('batch_id') == self.batch_id and value.get('job_id') == job_id
                        and value.get('token') == binding['token']):
                    ready_at = value.get('ready_at')
            job = known.get(job_id)
            if job is None:
                try:
                    job = read(self.state / 'jobs' / job_id / 'job.json')
                except FileNotFoundError:
                    job = {}  # Preserve expected membership, never infer execution.
            tasks = ((job.get('result') or {}).get('native_summary') or {}).get('tasks') or []
            timings = tasks[0].get('timing', {}) if len(tasks) == 1 else {}
            actual = timings.get('harness_run_invoked_at')
            if actual and epoch(actual) < epoch(manifest['created_at']):
                actual = None  # Go zero time is not an observed start.
            wait = timings.get('start_barrier_wait_duration')
            if actual:
                starts.append(epoch(actual))
            members.append({'job_id': job_id, 'ready_at': ready_at,
                'harness_run_invoked_at': actual, 'wait_ms': wait / 1e6 if type(wait) is int else None,
                'start_offset_ms': (epoch(actual) - epoch(decision['release_at'])) * 1000
                    if actual and decision and decision['action'] == 'release' else None})
        return {'schema': 1, 'batch_id': self.batch_id, 'mode': 'barrier',
                'status': {'release': 'released', 'abort': 'aborted'}.get((decision or {}).get('action'), 'preparing'),
                'expected': len(members), 'ready': sum(x['ready_at'] is not None for x in members),
                'created_at': manifest['created_at'], 'deadline_at': manifest['deadline_at'],
                'release_at': (decision or {}).get('release_at'), 'abort_reason': (decision or {}).get('reason'),
                'observed_starts': len(starts), 'start_spread_ms': (max(starts) - min(starts)) * 1000 if starts else None,
                'members': members}


class Monitor:
    def __init__(self, state, job, cancel):
        self.barrier = Barrier(state, job['batch_id'])
        self.barrier.bind(job)
        self.job, self.cancel = job, cancel
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name='batch-start-barrier', daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        while not self.stopped.is_set():
            try:
                if self.cancel.is_set():
                    decision = self.barrier.abort('member_cancelled:' + self.job['id'])
                else:
                    decision = self.barrier.tick()
                if decision:
                    if decision['action'] == 'abort':
                        self.cancel.set()
                    return
            except Exception:
                # Invalid evidence must never silently turn into a release.
                try:
                    self.barrier.abort('barrier_evidence_unreadable')
                finally:
                    self.cancel.set()
                return
            self.stopped.wait(POLL_SECONDS)

    def finish(self):
        try:
            self.barrier.abort('member_finished_before_release:' + self.job['id'])
        finally:
            self.stopped.set()
            self.thread.join(timeout=2)
