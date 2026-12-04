"""Read-only slot recovery; historical job, report and ownership ledgers stay intact."""
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess

from gray_provider import GrayError, atomic_json, checked_id, utc
from native_jobs import GLOBAL_LOCK
from native_reconciliation import (Refused, identities, inspect_containers,
                                   inspect_ports, inspect_processes, read_object)
from native_worker import managed, unit_name, create_once
from slot_config import slot_ports, valid_slot

SCHEMA = 'backend-slot-reconciliation-v1'
NEVER_STARTED_SCHEMA = 'backend-never-started-v1'


def never_started_snapshot(jobdir, native_state):
    """Bind a complete published reservation with no durable launch intent."""
    folder, state = Path(jobdir).resolve(), Path(native_state).resolve()
    job, job_sha = read_object(folder / 'job.json')
    jid = checked_id(job.get('id'))
    execution = job.get('execution') or {}
    slot = execution.get('slot') if isinstance(execution, dict) else None
    if (not valid_slot(slot) or not managed(job) or execution.get('unit') != unit_name(jid)
            or not isinstance(execution.get('nonce'), str) or not re.fullmatch(r'[a-f0-9]{32}', execution['nonce'])
            or job.get('kind') != 'ppt_replay' or job.get('sandbox_mode') != 'temporary'
            or folder != state.parents[2] / 'jobs' / jid
            or state != state.parents[2] / 'slots' / str(slot) / 'native'
            or job.get('started_at') or job.get('result')):
        raise Refused('backend_never_started_identity_unconfirmed')
    original_path = folder / 'never-started-original-job.json'
    original_sha = None
    if os.path.lexists(original_path):
        original, original_sha = read_object(original_path)
        if (original.get('status') != 'queued' or original.get('id') != jid
                or original.get('execution') != execution or original.get('started_at') or original.get('result')):
            raise Refused('backend_never_started_identity_unconfirmed')
    if job.get('status') != 'queued':
        if (job.get('status') != 'cancelled' or job.get('execution_started') is not False
                or job.get('admission_recovery') != 'never_started' or original_sha is None):
            raise Refused('backend_never_started_identity_unconfirmed')
    for path in (folder / 'worker-launch.json', folder / 'worker-started.json', state / 'native-private' / jid):
        if os.path.lexists(path):
            raise Refused('backend_never_started_launch_possible')
    config, config_sha = read_object(folder / 'config.private.json')
    immutable_reservation = os.path.lexists(folder / 'reservation.json')
    reservation, reservation_sha = read_object(folder / ('reservation.json' if immutable_reservation else 'backend-submission.json'))
    from native_jobs import GRAY
    reservation_valid = (reservation.get('schema') == 'backend-reservation-v1'
                         and reservation.get('job_id') == jid and reservation.get('execution') == execution
                         and reservation.get('launch_requires_intent') is True) if immutable_reservation else (
                         reservation.get('state') == 'unknown' and reservation.get('launch_attempted') is False)
    if (config.get('api_url') != GRAY or config.get('native', {}).get('execution_slot') != slot
            or not reservation_valid):
        raise Refused('backend_never_started_identity_unconfirmed')
    spec_sha = None
    if os.path.lexists(folder / 'worker-spec.json'):
        spec, spec_sha = read_object(folder / 'worker-spec.json')
        expected = {'job_id': jid, 'execution': execution, 'job_dir': str(folder),
                    'config': str(folder / 'config.private.json'), 'native_config': str(folder / 'config.private.json'),
                    'state': str(state.parents[2])}
        if spec != expected:
            raise Refused('backend_never_started_identity_unconfirmed')
    return job, {'job_id': jid, 'execution': execution, 'job_sha256': job_sha,
                 'config_sha256': config_sha, 'reservation_sha256': reservation_sha,
                 'worker_spec_sha256': spec_sha, 'original_job_sha256': original_sha}


def verified_never_started(jobdir, native_state, job):
    try:
        receipt, _ = read_object(Path(jobdir) / 'backend-reconciliation.json')
        current, binding = never_started_snapshot(jobdir, native_state)
        return (current == job and job.get('status') == 'cancelled'
                and receipt.get('schema') == NEVER_STARTED_SCHEMA and receipt.get('status') == 'resolved'
                and receipt.get('worker_never_started') is True and receipt.get('binding') == binding)
    except (Refused, GrayError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return False


def reconcile_never_started(jobdir, native_state, worker, legacy_lock_path=GLOBAL_LOCK, *, run=subprocess.run):
    """Caller holds admission through this operation; launch holds it as well.

    No launcher may race this proof. Unknown ACK or any durable launch intent
    uses the ordinary stricter cleanup path, never this no-execution shortcut.
    """
    folder, state = Path(jobdir).resolve(), Path(native_state).resolve()
    job, _ = read_object(folder / 'job.json')
    if (job.get('status') != 'queued' and job.get('admission_recovery') != 'never_started'):
        return None
    if any(os.path.lexists(folder / name) for name in ('worker-launch.json', 'worker-started.json')):
        return None
    receipt = {'schema': NEVER_STARTED_SCHEMA, 'status': 'blocked', 'checked_at': utc(), 'checks': [],
               'deleted_sandboxes': False, 'terminated_processes': False,
               'scope': 'backend_slot_admission', 'worker_never_started': False,
               'historical_evidence_unchanged': True}
    try:
        job, binding = never_started_snapshot(folder, state)
        with ExitStack() as stack:
            state.mkdir(parents=True, exist_ok=True, mode=0o700)
            for lock_path in (Path(legacy_lock_path), state / 'execution.lock'):
                try:
                    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                    lock = stack.enter_context(os.fdopen(fd, 'r+'))
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Refused('backend_reconciliation_native_busy') from None
                except OSError:
                    raise Refused('backend_reconciliation_lock_unconfirmed') from None
            if not worker.unit_absent(job):
                raise Refused('backend_never_started_unit_unconfirmed')
            receipt['checks'].extend(inspect_host(job['id'], [], job['execution']['slot'], run))
            if never_started_snapshot(folder, state)[1] != binding or not worker.unit_absent(job):
                raise Refused('reconciliation_state_changed')
            original_path = folder / 'never-started-original-job.json'
            if not original_path.exists():
                create_once(original_path, job)
            if job.get('status') == 'queued':
                job.update(status='cancelled', execution_started=False, admission_recovery='never_started',
                           finished_at=utc(), updated_at=utc(),
                           progress={'message': '预留后中断，未启动执行；名额已释放', 'percent': 0})
                atomic_json(folder / 'job.json', job)
            _, final_binding = never_started_snapshot(folder, state)
            receipt.update(status='resolved', code='backend_never_started_resolved', checked_at=utc(),
                           worker_never_started=True, binding=final_binding,
                           original_job_preserved=True, historical_evidence_unchanged=False)
    except Refused as exc:
        receipt['code'] = exc.code
    except (GrayError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, subprocess.SubprocessError):
        receipt['code'] = 'backend_never_started_unconfirmed'
    atomic_json(folder / 'backend-reconciliation.json', receipt)
    return receipt


def snapshot(jobdir, native_state):
    folder, state = Path(jobdir).resolve(), Path(native_state).resolve()
    job, job_sha = read_object(folder / 'job.json')
    jid = checked_id(job.get('id'))
    execution = job.get('execution') or {}
    if not isinstance(execution, dict):
        raise Refused('backend_reconciliation_identity_unconfirmed')
    slot = execution.get('slot')
    if (not managed(job) or not valid_slot(slot)
            or execution.get('unit') != unit_name(jid)
            or job.get('kind') != 'ppt_replay' or job.get('sandbox_mode') != 'temporary'
            or folder != state.parents[2] / 'jobs' / jid
            or state != state.parents[2] / 'slots' / str(slot) / 'native'):
        raise Refused('backend_reconciliation_identity_unconfirmed')
    private = state / 'native-private' / jid
    original, state_sha = read_object(private / 'state.json')
    counter, counter_sha = read_object(private / 'adapter-count.json')
    if original.get('job_id') != jid:
        raise Refused('backend_reconciliation_identity_unconfirmed')
    binding = {'job_id': jid, 'execution': execution, 'job_sha256': job_sha,
               'state_sha256': state_sha, 'counter_sha256': counter_sha}
    return job, counter, binding


def verified_receipt(jobdir, native_state, job):
    try:
        receipt, _ = read_object(Path(jobdir) / 'backend-reconciliation.json')
        if receipt.get('schema') == NEVER_STARTED_SCHEMA:
            return verified_never_started(jobdir, native_state, job)
        current, _, binding = snapshot(jobdir, native_state)
        return (current == job and receipt.get('schema') == SCHEMA
                and receipt.get('status') == 'resolved' and receipt.get('binding') == binding)
    except (Refused, GrayError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return False


def inspect_networks(run=subprocess.run):
    try:
        result = run(['docker', 'network', 'ls', '--no-trunc', '--format', '{{json .}}'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     timeout=8, check=False)
        if result.returncode or len(result.stdout) > 2 * 1024 * 1024:
            raise ValueError()
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        for row in rows:
            if not isinstance(row, dict) or any(not isinstance(row.get(k), str) for k in ('Name', 'Labels')):
                raise ValueError()
            if row['Name'].startswith('aries-') or 'aries.' in row['Labels']:
                raise Refused('backend_reconciliation_network_present')
        return {'name': 'host_networks', 'status': 'passed', 'networks_checked': len(rows)}
    except Refused:
        raise
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        raise Refused('backend_reconciliation_network_scan_unconfirmed') from None


def inspect_host(job_id, run_ids, slot, run):
    # shortcut: recovery waits for all native jobs to finish; use exact peer
    # ownership evidence before permitting recovery alongside another live slot.
    return [inspect_processes(job_id, run_ids), inspect_containers(job_id, run_ids),
            inspect_ports(slot_ports(slot)), inspect_networks(run)]


def reconcile(jobdir, native_state, worker, provider, legacy_lock_path=GLOBAL_LOCK,
              *, run=subprocess.run):
    """Caller holds backend admission; provider requests must use isolated job state."""
    folder, state = Path(jobdir).resolve(), Path(native_state).resolve()
    receipt = {'schema': SCHEMA, 'status': 'blocked', 'checked_at': utc(), 'checks': [],
               'historical_evidence_unchanged': True, 'deleted_sandboxes': False,
               'terminated_processes': False, 'scope': 'backend_slot_admission'}
    try:
        job, counter, binding = snapshot(folder, state)
        receipt['binding'] = binding
        if worker.status(job, folder) != 'dead':
            raise Refused('backend_reconciliation_worker_not_dead')
        with ExitStack() as stack:
            for lock_path in (Path(legacy_lock_path), state / 'execution.lock'):
                try:
                    fd = os.open(lock_path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
                    lock = stack.enter_context(os.fdopen(fd, 'r+'))
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Refused('backend_reconciliation_native_busy') from None
                except OSError:
                    raise Refused('backend_reconciliation_lock_unconfirmed') from None
            receipt['checks'].append({'name': 'execution_locks', 'status': 'passed'})
            sandbox_ids, run_ids = identities(job, counter)
            receipt['checks'].append({'name': 'creation_identities', 'status': 'passed',
                                      'sandbox_ids': sandbox_ids})
            receipt['checks'].extend(inspect_host(job['id'], run_ids, job['execution']['slot'], run))
            for sid in sandbox_ids:
                try:
                    status, _ = provider._request('GET', '/sandboxes/' + sid, timeout=8)
                except Exception:
                    raise Refused('reconciliation_cloud_readback_unconfirmed') from None
                receipt['checks'].append({'name': 'gray_exact_sandbox_absence', 'sandbox_id': sid,
                                          'http_status': status, 'status': 'passed' if status == 404 else 'blocked'})
                if status != 404:
                    raise Refused('reconciliation_sandbox_present' if status == 200
                                  else 'reconciliation_cloud_readback_unconfirmed')
            receipt['checks'].extend(inspect_host(job['id'], run_ids, job['execution']['slot'], run))
            if worker.status(job, folder) != 'dead' or snapshot(folder, state)[2] != binding:
                raise Refused('reconciliation_state_changed')
            receipt.update(status='resolved', code='backend_reconciliation_resolved', checked_at=utc())
            atomic_json(folder / 'backend-reconciliation.json', receipt)
            return receipt
    except Refused as exc:
        receipt['code'] = exc.code
    except (GrayError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, subprocess.SubprocessError):
        receipt['code'] = 'backend_reconciliation_unconfirmed'
    atomic_json(folder / 'backend-reconciliation.json', receipt)
    return receipt
