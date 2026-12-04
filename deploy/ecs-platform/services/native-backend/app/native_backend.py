#!/usr/bin/env python3
"""ECS-local admission for up to 200 isolated, durable PPT replay workers."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import json
import os
import shutil
import uuid
from pathlib import Path
import sys
from urllib.parse import urlsplit

from gray_provider import GrayProvider, atomic_json, checked_id, utc
from native_jobs import GLOBAL_LOCK
from native_worker import SystemdWorkerBackend, create_once, managed
from slot_config import MAX_SLOTS, valid_slot, slot_subnet
from batch_barrier import Barrier, identity as batch_identity

BATCH_LAUNCH_WORKERS = 16
BATCH_LAUNCH_TIMEOUT_SECONDS = 4
SCRIPT_BATCHES = Path('/opt/aries-gray-console/state/script-batches')

def selected_pair(value):
    if not isinstance(value, dict) or set(value) != {'template_id', 'build_id'}:
        raise ValueError('invalid template selection')
    return {key: checked_id(value[key]) for key in ('template_id', 'build_id')}


class Backend:
    def __init__(self, config, state, worker_factory=SystemdWorkerBackend, provider_factory=GrayProvider):
        self.config = Path(config).resolve()
        self.state = Path(state).resolve()
        self.jobs = self.state / 'jobs'
        self.jobs.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.worker_factory = worker_factory
        self.provider_factory = provider_factory

    @contextmanager
    def admission(self):
        with (self.state / 'admission.lock').open('a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def get(self, job_id):
        return json.loads((self.jobs / checked_id(job_id) / 'job.json').read_text())

    def worker(self, job):
        config = self.jobs / job['id'] / 'config.private.json'
        return self.worker_factory(config, config, self.state)

    def list(self):
        return [json.loads(path.read_text()) for path in sorted(self.jobs.glob('*/job.json'))]

    def inventory_snapshot(self):
        from backend_reconciliation import verified_receipt
        jobs = self.list()
        busy = set()
        occupied_jobs = set()
        eligible = {}
        for job in jobs:
            slot = (job.get('execution') or {}).get('slot')
            if not managed(job) or not valid_slot(slot):
                raise RuntimeError('backend ownership record unconfirmed')
            result = job.get('result') or {}
            clean = (job.get('status') in ('completed', 'failed', 'cancelled')
                     and result.get('cleanup_confirmed') is True
                     and result.get('native_cleanup_confirmed') is True
                     and result.get('adapter_stopped') is True)
            # ACK loss or a remaining child keeps this slot occupied, never relaunches.
            native_state = self.state / 'slots' / str(slot) / 'native'
            recovered = False if clean else verified_receipt(self.jobs / job['id'], native_state, job)
            eligible[job['id']] = clean or recovered
            if not eligible[job['id']]:
                busy.add(slot)
                occupied_jobs.add(job['id'])
        # Only a clean/reconciled job can release a slot. Others stay occupied
        # without expensive status probes. All candidates share one bulk query.
        candidates = [job for job in jobs if eligible[job['id']]]
        if candidates:
            worker = self.worker(candidates[0])
            if hasattr(worker, 'statuses'):
                statuses = worker.statuses(candidates, self.jobs)
            else:  # Alternate worker implementations retain conservative checks.
                statuses = {job['id']: self.worker(job).status(job, self.jobs / job['id']) for job in candidates}
            for job in candidates:
                if statuses.get(job['id']) != 'dead':
                    busy.add(job['execution']['slot'])
                    occupied_jobs.add(job['id'])
        return {'occupied': sorted(busy), 'occupied_job_ids': sorted(occupied_jobs), 'jobs': jobs,
                'batches': self.batch_snapshots(jobs=jobs)}

    def batch_snapshots(self, batch_ids=None, jobs=None):
        jobs = self.list() if jobs is None else jobs
        ids = sorted(set(batch_ids if batch_ids is not None else
                         [job['batch_id'] for job in jobs if job.get('start_mode') == 'barrier']))
        result = []
        for batch_id in ids:
            barrier = Barrier(self.state, batch_id)
            if (barrier.directory / 'manifest.json').exists():
                result.append(barrier.snapshot(jobs))
        return result

    def occupied(self):
        return set(self.inventory_snapshot()['occupied'])

    def _base_config(self):
        # An exclusive script worker lock can disappear after a crash. Its
        # durable ownership must also be clean before admitting any PPT work.
        if SCRIPT_BATCHES.is_symlink():
            raise RuntimeError('script batch ownership unconfirmed')
        if SCRIPT_BATCHES.exists():
            if not SCRIPT_BATCHES.is_dir():
                raise RuntimeError('script batch ownership unconfirmed')
            for folder in SCRIPT_BATCHES.iterdir():
                if not folder.is_dir() and not folder.is_symlink():
                    continue
                path = folder / 'batch.json'
                try:
                    if folder.is_symlink() or path.is_symlink() or path.stat().st_size > 4 << 20:
                        raise ValueError('invalid script ownership record')
                    row = json.loads(path.read_text())
                    if (row.get('status') not in ('passed', 'failed', 'cancelled', 'needs_attention')
                            or row.get('cleanup_confirmed') is not True
                            or type(row.get('unknown_creation_count')) is not int
                            or row['unknown_creation_count'] != 0):
                        raise ValueError('script ownership cleanup unconfirmed')
                except (OSError, ValueError, TypeError, AttributeError) as exc:
                    raise RuntimeError('script batch ownership unconfirmed') from exc
        config = deepcopy(json.loads(self.config.read_text()))
        native = config['native']
        origin = native['public_model_url'].rstrip('/')
        parsed = urlsplit(origin)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.path
                or parsed.query or parsed.fragment or parsed.username or parsed.password):
            raise ValueError('backend requires HTTPS model origin')
        # Validate the shared immutable executable once per submitted batch.
        binary = native['concurrent_binary']
        expected = native['concurrent_binary_sha256']
        from native_jobs import sha, GRAY
        if config.get('api_url') != GRAY:
            raise ValueError('backend requires fixed gray control API')
        if not isinstance(expected, str) or len(expected) != 64 or sha(Path(binary)) != expected:
            raise ValueError('concurrent CLI hash mismatch')
        native.update(binary=binary, public_model_url=origin)
        return config

    def _resolve_selected(self, items):
        """Resolve each unique selection afresh before reserving any worker."""
        from template_catalog import snapshot_valid
        requested = {(item['architecture'], item['template_selection']['template_id'], item['template_selection']['build_id'])
                     for item in items if 'template_selection' in item}
        resolved = {}
        if not requested:
            return resolved
        provider = self.provider_factory(self.config, self.state / 'template-validation')
        for arch, tid, bid in sorted(requested):
            row = provider.resolve_template(arch, 'harness', tid, bid)
            if (not snapshot_valid(row) or row.get('role') != 'ppt'
                    or row.get('harness_compatibility') not in ('configured', 'precheck_required')
                    or (row.get('architecture'), row.get('template_id'), row.get('build_id'), row.get('cpu_count'), row.get('memory_mb'))
                    != (arch, tid, bid, 4, 8192)):
                raise ValueError('selected gray PPT template identity/resources unconfirmed')
            resolved[(arch, tid, bid)] = row
        return resolved

    def _reserve(self, job_id, architecture, slot, base, batch_id=None, start_mode="independent", template_selection=None, template_snapshot=None):
        folder = self.jobs / job_id
        if folder.exists():
            raise FileExistsError('job identity already reserved')
        staging_root = self.state / 'reservations'
        staging_root.mkdir(mode=0o700, exist_ok=True)
        staging = staging_root / uuid.uuid4().hex
        staging.mkdir(mode=0o700)
        config = deepcopy(base)
        config['native'].update(execution_slot=slot,
            docker_network_subnet=slot_subnet(slot),
            public_model_url=base['native']['public_model_url'] + '/model-slots/s' + str(slot))
        job = {'id': job_id, 'kind': 'ppt_replay', 'architecture': architecture,
               'name': 'Backend concurrent PPT replay', 'sandbox_mode': 'temporary',
               'profiling': {'enabled': False}, 'status': 'queued', 'logs': [],
               'created_at': utc(), 'updated_at': utc(),
               'progress': {'message': 'queued', 'percent': 0}}
        job['start_mode'] = start_mode
        if template_selection is not None:
            job['template_selection'] = deepcopy(template_selection)
            job['template_snapshot'] = deepcopy(template_snapshot)
            config.setdefault('native_templates', {})[architecture] = deepcopy(template_snapshot)
        if batch_id:
            job['batch_id'] = batch_id
        job['execution'] = {**self.worker(job).prepare(job, folder), 'slot': slot}
        try:
            create_once(staging / 'config.private.json', config)
            create_once(staging / 'job.json', job)
            create_once(staging / 'reservation.json',
                        {'schema': 'backend-reservation-v1', 'job_id': job_id,
                         'execution': job['execution'], 'launch_requires_intent': True})
            create_once(staging / 'backend-submission.json',
                        {'state': 'unknown', 'reserved_at': utc(), 'launch_attempted': False})
            # A published directory is complete. Crashes before this rename
            # only leave private staging data, never a partial inventory entry.
            os.rename(staging, folder)
            for parent in (self.jobs, staging_root):
                descriptor = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except BaseException:
            if staging.exists():
                shutil.rmtree(staging)
            raise
        return job

    def submit(self, job_id, architecture, template_selection=None):
        checked_id(job_id)
        if template_selection is not None:
            template_selection = selected_pair(template_selection)
        if architecture not in ('x86', 'arm'):
            raise ValueError('unsupported architecture')
        with self.admission():
            folder = self.jobs / job_id
            if folder.exists():
                job = self.get(job_id)
                if job.get('architecture') != architecture or job.get('kind') != 'ppt_replay' or job.get('template_selection') != template_selection:
                    raise ValueError('job identity conflict')
                return job
            busy = self.occupied()
            slot = next((n for n in range(1, MAX_SLOTS + 1) if n not in busy), None)
            if slot is None:
                raise RuntimeError('backend capacity occupied; no job created')
            # Coordinate with the unchanged legacy Console while admitting a worker.
            with open(GLOBAL_LOCK, 'a+') as legacy_lock:
                fcntl.flock(legacy_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                config = self._base_config()
                selected = {'template_selection': template_selection} if template_selection is not None else {}
                resolved = self._resolve_selected([{'architecture': architecture, **selected}])
                template = next(iter(resolved.values()), None)
                job = self._reserve(job_id, architecture, slot, config, template_selection=template_selection, template_snapshot=template)
                self.worker(job).launch(job, folder)
                atomic_json(folder / 'backend-submission.json', {'state': 'submitted', 'checked_at': utc()})
            return self.get(job_id)

    def submit_batch(self, items, start_mode="independent"):
        """Reserve once, then launch with bounded parallelism and no retries."""
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_SLOTS:
            raise ValueError('batch must contain 1 to 200 jobs')
        if start_mode not in ("independent", "barrier"):
            raise ValueError("invalid start mode")
        ids = []
        for item in items:
            if not isinstance(item, dict) or set(item) - {'job_id', 'architecture', 'template_selection'} or not {'job_id', 'architecture'}.issubset(item):
                raise ValueError('invalid batch item')
            if 'template_selection' in item:
                selected_pair(item['template_selection'])
            ids.append(checked_id(item['job_id']))
            if item['architecture'] not in ('x86', 'arm'):
                raise ValueError('unsupported architecture')
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate batch job identity')
        batch_id = batch_identity(items) if start_mode == 'barrier' else None
        existing, reserved = {}, []
        # Shared legacy admission blocks an ordinary single-port run until all
        # newly launched workers have taken their own shared lifecycle locks.
        with self.admission(), open(GLOBAL_LOCK, 'a+') as legacy_lock:
            fcntl.flock(legacy_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            inventory = self.inventory_snapshot()
            known = {job['id']: job for job in inventory['jobs']}
            new = []
            for item in items:
                job = known.get(item['job_id'])
                if job is not None:
                    if (job.get('architecture') != item['architecture'] or job.get('kind') != 'ppt_replay'
                            or job.get('template_selection') != item.get('template_selection')
                            or job.get('start_mode', 'independent') != start_mode
                            or (start_mode == 'barrier' and job.get('batch_id') != batch_id)):
                        raise ValueError('job identity conflict')
                    existing[item['job_id']] = job
                else:
                    new.append(item)
            if start_mode == 'barrier' and existing and new:
                raise RuntimeError('partial batch reservation; reconcile before a new batch')
            free = [slot for slot in range(1, MAX_SLOTS + 1) if slot not in inventory['occupied']]
            if len(new) > len(free):
                raise RuntimeError('backend capacity occupied; no job created')
            if new:
                config = self._base_config()
                resolved = self._resolve_selected(new)
                for item, slot in zip(new, free):
                    choice = item.get('template_selection')
                    template = resolved[(item['architecture'], choice['template_id'], choice['build_id'])] if choice is not None else None
                    reserved.append(self._reserve(item['job_id'], item['architecture'], slot, config, batch_id, start_mode, choice, template))
            if start_mode == 'barrier':
                all_jobs = {**existing, **{job['id']: job for job in reserved}}
                barrier = Barrier(self.state, batch_id)
                barrier.freeze([all_jobs[job_id] for job_id in ids])
            # Keep admission until every launch is settled. Recovery taking
            # this lock can then prove no submitter will launch a reservation
            # later; read-only inventory does not acquire this lock.
            def launch(job):
                folder = self.jobs / job['id']
                outcome = {'id': job['id'], 'architecture': job['architecture'],
                           'state': 'unknown', 'error': 'worker_launch_ack_unknown'}
                try:
                    self.worker(job).launch(job, folder, timeout=BATCH_LAUNCH_TIMEOUT_SECONDS)
                    outcome.update(state='submitted', error=None)
                except Exception:
                    # Never expose raw subprocess args or reinterpret timeout
                    # as a failed create. Repeated calls observe, never relaunch.
                    pass
                atomic_json(folder / 'backend-submission.json', {**outcome, 'checked_at': utc()})
                return outcome
            with ThreadPoolExecutor(max_workers=BATCH_LAUNCH_WORKERS) as pool:
                outcomes = {item['id']: item for item in pool.map(launch, reserved)}
        for job_id, job in existing.items():
            state = 'unknown'
            try:
                launch_receipt = json.loads((self.jobs / job_id / 'worker-launch.json').read_text())
                if launch_receipt.get('ack') == 'accepted':
                    state = 'submitted'
            except (OSError, ValueError, TypeError):
                pass
            # A previous submitted receipt is also durable positive evidence.
            try:
                saved = json.loads((self.jobs / job_id / 'backend-submission.json').read_text())
                if saved.get('state') == 'submitted':
                    state = 'submitted'
            except (OSError, ValueError, TypeError):
                pass
            outcomes[job_id] = {'id': job_id, 'architecture': job['architecture'],
                                'state': state, 'error': None if state == 'submitted' else 'worker_launch_ack_unknown'}
        return {'jobs': [self.get(job_id) for job_id in ids],
                'submissions': [outcomes[job_id] for job_id in ids]}

    def cancel(self, job_id):
        with self.admission():
            job = self.get(job_id)
            if job['status'] not in ('completed', 'failed', 'cancelled', 'needs_attention'):
                if job.get('start_mode') == 'barrier' and (self.state / 'batches' / job['batch_id'] / 'manifest.json').exists():
                    barrier = Barrier(self.state, job['batch_id'])
                    with barrier.lock():
                        self.worker(job).cancel(job, self.jobs / job_id)
                        barrier._decide(barrier.manifest(), 'abort', 'member_cancelled:' + job_id)
                else:
                    self.worker(job).cancel(job, self.jobs / job_id)
            return self.get(job_id)

    def reconcile(self, job_id):
        from backend_reconciliation import reconcile, reconcile_never_started
        from gray_provider import GrayProvider
        with self.admission():
            job = self.get(job_id)
            worker = self.worker(job)
            native_state = self.state / 'slots' / str(job['execution']['slot']) / 'native'
            unstarted = reconcile_never_started(self.jobs / job_id, native_state, worker, GLOBAL_LOCK)
            if unstarted is not None:
                return unstarted
            if worker.status(job, self.jobs / job_id) != 'dead':
                raise RuntimeError('worker is not confirmed stopped; reconciliation refused')
            provider = GrayProvider(self.jobs / job_id / 'config.private.json',
                                    self.state / 'worker-provider' / job_id)
            native_state = self.state / 'slots' / str(job['execution']['slot']) / 'native'
            return reconcile(self.jobs / job_id, native_state, worker, provider)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--state', type=Path, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    submit = commands.add_parser('submit')
    submit.add_argument('--id', required=True)
    submit.add_argument('--architecture', choices=('x86', 'arm'), required=True)
    commands.add_parser('list')
    for name in ('get', 'cancel', 'reconcile'):
        commands.add_parser(name).add_argument('--id', required=True)
    args = parser.parse_args()
    if sys.platform != 'linux':
        raise RuntimeError('backend execution belongs on the designated Linux ECS')
    os.umask(0o077)
    backend = Backend(args.config, args.state)
    if args.command == 'submit':
        value = backend.submit(args.id, args.architecture)
    elif args.command == 'list':
        value = backend.list()
    else:
        value = getattr(backend, args.command)(args.id)
    print(json.dumps(value, ensure_ascii=False))


if __name__ == '__main__':
    main()
