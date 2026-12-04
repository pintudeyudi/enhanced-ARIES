#!/usr/bin/env python3
"""One temporary native job per independent systemd unit; never retry a create."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

from gray_provider import GrayProvider, atomic_json, checked_id, utc
from slot_config import valid_slot

MODE = 'systemd-native-v1'
KINDS = {'ppt_replay', 'custom', 'custom_replay'}


def managed(job):
    return (job.get('execution') or {}).get('mode') == MODE


def unit_name(job_id):
    checked_id(job_id)
    return 'aries-native-' + hashlib.sha256(job_id.encode()).hexdigest()[:32] + '.service'


def create_once(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(Path(path).parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class SystemdWorkerBackend:
    def __init__(self, config, native_config, state, run=subprocess.run):
        self.config = str(Path(config).resolve())
        self.native_config = str(Path(native_config).resolve())
        self.state = str(Path(state).resolve())
        self.run = run

    def prepare(self, job, jobdir):
        return {'mode': MODE, 'unit': unit_name(job['id']), 'nonce': uuid.uuid4().hex}

    def launch(self, job, jobdir, timeout=15):
        folder = Path(jobdir).resolve()
        spec = {'job_id': job['id'], 'execution': job['execution'], 'job_dir': str(folder),
                'config': self.config, 'native_config': self.native_config, 'state': self.state}
        create_once(folder / 'worker-spec.json', spec)
        # A durable intent is not an ACK. Neither outcome permits a second launch.
        create_once(folder / 'worker-launch.json', {'attempted_at': utc(), 'ack': 'unknown'})
        execution = job['execution']
        argv = ['systemd-run', '--unit=' + execution['unit'],
                '--description=' + self.description(job), '--service-type=exec',
                '--property=Restart=no', '--property=RemainAfterExit=yes',
                '--property=KillMode=mixed', '--property=TimeoutStopSec=180',
                '--property=SendSIGKILL=no', '--property=UMask=0077',
                '--', sys.executable, str(Path(__file__).resolve()),
                '--spec', str(folder / 'worker-spec.json')]
        result = self.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        if result.returncode != 0:
            raise RuntimeError('worker_launch_ack_unknown')
        atomic_json(folder / 'worker-launch.json', {'attempted_at': utc(), 'ack': 'accepted'})

    @staticmethod
    def description(job):
        return 'Aries native ' + job['id'] + ' ' + job['execution']['nonce']

    def _status_fields(self, job, jobdir, fields):
        try:
            execution = job['execution']
            if execution['unit'] != unit_name(job['id']) or not re.fullmatch(r'[a-f0-9]{32}', execution['nonce']):
                return 'unknown'
            if fields.get('LoadState') == 'not-found':
                launch_path = Path(jobdir) / 'worker-launch.json'
                if os.path.lexists(launch_path):
                    launch = json.loads(launch_path.read_text())
                    return 'dead' if launch.get('ack') == 'accepted' else 'unknown'
                from backend_reconciliation import verified_never_started
                native_state = Path(self.state) / 'slots' / str(execution.get('slot')) / 'native'
                return 'dead' if verified_never_started(jobdir, native_state, job) else 'unknown'
            if fields.get('LoadState') != 'loaded' or fields.get('Description') != self.description(job):
                return 'unknown'
            active, sub = fields.get('ActiveState'), fields.get('SubState')
            pid = int(fields['MainPID'])
            if active in ('inactive', 'failed') or (active == 'active' and sub == 'exited'):
                group = fields.get('ControlGroup')
                expected_group = '/system.slice/' + execution['unit']
                if group not in ('', expected_group) or not Path('/sys/fs/cgroup/cgroup.controllers').is_file():
                    return 'unknown'
                cgroup = Path('/sys/fs/cgroup') / expected_group.lstrip('/')
                if cgroup.exists():
                    files = list(cgroup.rglob('cgroup.procs'))
                    if not files:
                        return 'unknown'
                    if any(path.read_text().strip() for path in files):
                        return 'alive'
                return 'dead' if pid == 0 else 'unknown'
            if active in ('activating', 'active', 'deactivating', 'reloading'):
                return 'alive'
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pass
        return 'unknown'

    def status(self, job, jobdir):
        try:
            execution = job['execution']
            if execution['unit'] != unit_name(job['id']) or not re.fullmatch(r'[a-f0-9]{32}', execution['nonce']):
                return 'unknown'
            result = self.run(['systemctl', 'show', execution['unit'],
                               '--property=LoadState,ActiveState,SubState,MainPID,Description,ControlGroup'],
                              capture_output=True, text=True, timeout=5, check=False)
            # systemctl returns 4 for missing units, including after reboot.
            # Its per-unit LoadState plus the durable accepted launch remains
            # authoritative; other command failures stay unknown.
            if result.returncode not in (0, 4):
                return 'unknown'
            fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
            return self._status_fields(job, jobdir, fields)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return 'unknown'

    def statuses(self, jobs, jobs_root):
        """One systemctl snapshot per 128 units, not one subprocess per job.

        Every row still passes the same nonce/description/cgroup ownership check.
        An omitted, duplicate or mismatched row remains unknown and reserves its
        slot. ACK-loss never authorizes another launch.
        """
        answer = {job['id']: 'unknown' for job in jobs}
        valid = []
        for job in jobs:
            execution = job.get('execution') or {}
            if (execution.get('unit') == unit_name(job['id'])
                    and isinstance(execution.get('nonce'), str)
                    and re.fullmatch(r'[a-f0-9]{32}', execution['nonce'])):
                valid.append(job)
        for offset in range(0, len(valid), 128):
            batch = valid[offset:offset + 128]
            units = [job['execution']['unit'] for job in batch]
            try:
                result = self.run(['systemctl', 'show', *units,
                                   '--property=Id,LoadState,ActiveState,SubState,MainPID,Description,ControlGroup'],
                                  capture_output=True, text=True, timeout=8, check=False)
                if result.returncode not in (0, 4) or len(result.stdout) > 2 * 1024 * 1024:
                    continue
                rows, duplicate = {}, set()
                for block in result.stdout.strip().split('\n\n'):
                    fields = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
                    unit = fields.get('Id')
                    if unit in rows:
                        duplicate.add(unit)
                    rows[unit] = fields
                for job in batch:
                    unit = job['execution']['unit']
                    if unit in rows and unit not in duplicate:
                        answer[job['id']] = self._status_fields(job, Path(jobs_root) / job['id'], rows[unit])
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                continue
        return answer

    def unit_absent(self, job):
        """Exact unit absence, separate from a launch ACK or missing local file."""
        try:
            execution = job['execution']
            if execution['unit'] != unit_name(job['id']) or not re.fullmatch(r'[a-f0-9]{32}', execution['nonce']):
                return False
            result = self.run(['systemctl', 'show', execution['unit'], '--property=Id,LoadState'],
                              capture_output=True, text=True, timeout=5, check=False)
            if result.returncode not in (0, 4):
                return False
            fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
            return fields.get('Id') == execution['unit'] and fields.get('LoadState') == 'not-found'
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return False

    def cancel(self, job, jobdir):
        # The worker polls this even before NativeRunner starts; no PID race or
        # Console-side deletion, and cancellation survives a Console restart.
        atomic_json(Path(jobdir) / 'worker-cancel.json',
                    {'job_id': job['id'], 'nonce': job['execution']['nonce'], 'requested_at': utc()})


class DurableCancel(threading.Event):
    def __init__(self, folder, job):
        super().__init__()
        self.path = Path(folder) / 'worker-cancel.json'
        self.job = job

    def is_set(self):
        if self.path.exists():
            # Malformed requests also stop admission; never ignore an uncertain cancel.
            self.set()
        return super().is_set()

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            super().wait(.25 if remaining is None else min(.25, remaining))
        return True


def run_job(spec, provider_factory=GrayProvider, native_factory=None):
    if native_factory is None:
        from native_jobs import NativeRunner
        native_factory = NativeRunner
    folder, state = Path(spec['job_dir']).resolve(), Path(spec['state']).resolve()
    job = json.loads((folder / 'job.json').read_text())
    checked_id(job['id'])
    if (folder != state / 'jobs' / job['id'] or spec['job_id'] != job['id']
            or job.get('execution') != spec['execution'] or not managed(job)
            or job['execution'].get('unit') != unit_name(job['id'])
            or not re.fullmatch(r'[a-f0-9]{32}', job['execution'].get('nonce', ''))
            or job.get('kind') not in KINDS or job.get('sandbox_mode') != 'temporary'
            or job.get('sandbox_id') or job.get('source_sandbox_id') or job.get('status') != 'queued'):
        raise ValueError('worker_job_identity_or_scope_mismatch')
    from batch_barrier import Monitor, process_identity
    create_once(folder / 'worker-started.json', {'at': utc(), 'pid': os.getpid(),
                'process_start_ticks': process_identity(os.getpid()), 'execution': spec['execution']})
    cancel = DurableCancel(folder, job)
    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, lambda *_: cancel.set())
    provider = None
    result = None
    barrier_monitor = None

    def save():
        job['updated_at'] = utc()
        atomic_json(folder / 'job.json', job)

    def progress(event):
        event = json.loads(provider.redact(json.dumps(event, ensure_ascii=False)))
        event.setdefault('at', utc())
        snapshot = event.get('progress') or {}
        message = event.get('message') or snapshot.get('phase') or event.get('event') or 'working'
        if isinstance(snapshot.get('model'), dict):
            suffix = ' / 64' if job['kind'] == 'ppt_replay' else ''
            mode = '回放' if job['kind'] in ('ppt_replay', 'custom_replay') else '模型请求'
            message += ' · ' + mode + '完成 ' + str(snapshot['model'].get('requests_completed', 0)) + suffix + ' 轮'
        event['message'] = message
        job['logs'] = (job.get('logs', []) + [event])[-1000:]
        completed, total = event.get('completed', 0), event.get('total', 1)
        job['progress'] = {'message': message, 'completed': completed, 'total': total,
                           'percent': round(100 * completed / total) if total else 0}
        if cancel.is_set():
            job['status'] = 'cancelling'
        save()

    try:
        if job.get('start_mode') == 'barrier':
            barrier_monitor = Monitor(state, job, cancel)
            barrier_monitor.start()
        # Separate provider state is mandatory: GrayProvider writes its full
        # in-memory document and must not compete with the Console's writer.
        provider = provider_factory(spec['config'], state / 'worker-provider' / job['id'])
        slot = job['execution'].get('slot')
        if slot is not None and not valid_slot(slot):
            raise ValueError('invalid execution slot')
        native_state = state / 'slots' / str(slot) / 'native' if slot else state / 'native'
        native = native_factory(provider, native_state, spec['native_config'])
        if slot is not None and native.slot != slot:
            raise ValueError('worker slot configuration mismatch')
        job.update(status='running', started_at=utc())
        save()
        result = native.run(job, folder, progress, cancel)
        job.update(status=result['status'], result=result, error=None,
                   replay_available=bool(result.get('replay_available')))
    except BaseException as exc:
        # No cleanup claim on an escaped error; the unchanged native ledger is
        # the authority for later reconciliation, not this process exit code.
        job.update(status='needs_attention', error=provider.redact(str(exc))[:500] if provider else 'worker_initialization_failed')
    finally:
        if barrier_monitor is not None:
            try:
                barrier_monitor.finish()
            except Exception:
                job.update(status='needs_attention', error='barrier_monitor_stop_unconfirmed')
        job.update(finished_at=utc(), progress={'message': job['status'],
                   'percent': 100 if job['status'] == 'completed' else job.get('progress', {}).get('percent', 0)})
        save()
    return 0 if result and result.get('status') == 'completed' else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--spec', required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    return run_job(json.loads(args.spec.read_text()))


if __name__ == '__main__':
    raise SystemExit(main())
