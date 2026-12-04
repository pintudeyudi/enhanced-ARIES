"""Reconcile shared admission separately from a retained sandbox's quarantine.

This module never terminates processes, deletes sandboxes or rewrites historical
results. Shared host resources must be quiescent. With durable evidence that
execution stopped and task bridges were revoked, independent resource cleanup
may remain pending; a retained sandbox stays behind durable quarantine.
"""
from copy import deepcopy
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess

ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z')
RUN_ID = re.compile(r'[A-Za-z0-9_.:/-]{1,512}\Z')
HANDLE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,512}\Z')
MESSAGES = {
    'reconciliation_state_unconfirmed': '无法确认原任务清理账本，保留阻断。',
    'reconciliation_state_not_eligible': '只有已结束且清理待确认的 Harness 任务可以复核。',
    'reconciliation_creation_unconfirmed': '存在身份不明或尚未确认的沙箱创建记录，保留阻断。',
    'reconciliation_task_identity_unconfirmed': '原任务沙箱身份不完整或不一致，保留阻断。',
    'reconciliation_borrowed_quarantine_unconfirmed': '复用沙箱隔离尚未确认，保留阻断。',
    'reconciliation_shared_lock_busy': '其他任务正在占用 Harness 执行锁，请稍后复核。',
    'reconciliation_shared_lock_unconfirmed': '无法确认 Harness 执行锁，保留阻断。',
    'reconciliation_process_present': '宿主机仍有相关 Harness、CLI 或 Adapter 进程，未停止任何进程。',
    'reconciliation_process_scan_unconfirmed': '无法完整检查宿主机进程，保留阻断。',
    'reconciliation_container_present': '宿主机仍有相关或无法归属的 Harness 容器，未停止任何容器。',
    'reconciliation_container_scan_unconfirmed': '无法完整检查 Docker 容器，保留阻断。',
    'reconciliation_shared_port_busy': 'Harness 的共享端口仍被占用，请等待原任务结束。',
    'reconciliation_shared_port_unconfirmed': '无法确认 Harness 共享端口状态，保留阻断。',
    'reconciliation_sandbox_present': '原任务或评分沙箱仍存在；本操作只复核，不删除沙箱。',
    'reconciliation_cloud_readback_unconfirmed': '灰度接口未明确确认沙箱不存在，保留阻断。',
    'reconciliation_state_changed': '复核期间任务账本发生变化，请稍后重试。',
    'reconciliation_failed': '本次复核未完成，保留阻断；可稍后重试。',
}


class Refused(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def utc():
    return datetime.now(timezone.utc).isoformat()


def read_object(path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError()
        raw = path.read_bytes()
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError()
        return value, hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, TypeError):
        raise Refused('reconciliation_state_unconfirmed') from None


def inspect_processes(job_id, run_ids, proc_root=Path('/proc')):
    """Keep argv private; PID reuse or disappearing processes are not failures."""
    checked = 0
    try:
        if not (proc_root / 'self').exists():
            raise OSError('proc unavailable')
        entries = list(proc_root.iterdir())
        for entry in entries:
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                raw = (entry / 'cmdline').read_bytes()
                stat = (entry / 'stat').read_text()
            except FileNotFoundError:
                # A process can exit normally between enumeration and reading.
                if entry.exists():
                    raise Refused('reconciliation_process_scan_unconfirmed')
                continue
            checked += 1
            state = stat.rsplit(')', 1)[1].split()[0]
            if state == 'Z' or not raw:
                continue
            argv = [v.decode('utf-8', 'replace') for v in raw.split(b'\0') if v]
            joined = '\0'.join(argv)
            executable = Path(argv[0]).name
            adapter = any(Path(arg).name == 'native_gray_adapter.py' for arg in argv)
            native = executable.startswith('aries') and 'cloud' in argv[1:]
            # The reconciliation HTTP caller may itself carry the job ID in
            # argv; only a known Harness/adapter executable can be a residue.
            task_match = ((executable.startswith('aries') or adapter)
                          and any(value and value in joined for value in [job_id, *run_ids]))
            if task_match or adapter or native:
                raise Refused('reconciliation_process_present')
    except Refused:
        raise
    except (OSError, ValueError, IndexError):
        raise Refused('reconciliation_process_scan_unconfirmed') from None
    return {'name': 'host_processes', 'status': 'passed', 'processes_checked': checked}


def inspect_containers(job_id, run_ids):
    try:
        # The projection intentionally excludes command lines and environment.
        result = subprocess.run(
            ['docker', 'ps', '--no-trunc', '--format', '{{json .}}'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=8, check=False)
        if result.returncode != 0 or len(result.stdout) > 2 * 1024 * 1024:
            raise ValueError()
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        for row in rows:
            if not isinstance(row, dict) or any(not isinstance(row.get(k), str) for k in ('Names', 'Image', 'Labels')):
                raise ValueError()
            identity = ' '.join(row[k] for k in ('Names', 'Image', 'Labels')).lower()
            bound = any(v and v.lower() in identity for v in [job_id, *run_ids])
            managed = any(v in identity for v in ('harness', 'jiuwen', 'swarm'))
            # Unknown managed native containers are also a barrier. Frontend
            # caddy and unrelated observability services are not Harnesses.
            native_labels = any(v in row['Labels'].lower() for v in ('aries.run', 'aries.task', 'aries.harness'))
            if bound or managed or native_labels:
                raise Refused('reconciliation_container_present')
    except Refused:
        raise
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        raise Refused('reconciliation_container_scan_unconfirmed') from None
    return {'name': 'host_containers', 'status': 'passed', 'running_containers_checked': len(rows)}


def inspect_ports(ports=(8082, 38983)):
    for port in ports:
        try:
            with socket.socket() as connection:
                connection.settimeout(1)
                result = connection.connect_ex(('127.0.0.1', port))
            if result == 0:
                raise Refused('reconciliation_shared_port_busy')
            if result != errno.ECONNREFUSED:
                raise Refused('reconciliation_shared_port_unconfirmed')
        except Refused:
            raise
        except OSError:
            raise Refused('reconciliation_shared_port_unconfirmed') from None
    return {'name': 'shared_ports', 'status': 'passed', 'ports': list(ports)}


def inspect_host(job_id, run_ids):
    return [inspect_processes(job_id, run_ids), inspect_containers(job_id, run_ids), inspect_ports()]


def borrowed_identity(job, counter):
    if job.get('sandbox_mode') != 'reused':
        if counter.get('borrowed'):
            raise Refused('reconciliation_task_identity_unconfirmed')
        return None
    sid = job.get('sandbox_id') or job.get('source_sandbox_id')
    lease = counter.get('borrowed')
    identity = counter.get('identity')
    if (not isinstance(sid, str) or not ID.fullmatch(sid)
            or job.get('source_sandbox_id', sid) != sid or not isinstance(lease, dict)
            or lease.get('sandbox_id') != sid or lease.get('retained') is not True
            or not isinstance(identity, dict) or identity.get('borrowed_sandbox_id') != sid):
        raise Refused('reconciliation_task_identity_unconfirmed')
    if lease.get('status') == 'unbound':
        if counter.get('attempts') != [] or any(k in lease for k in ('handle', 'run_id', 'task_id', 'release', 'admission_error')):
            raise Refused('reconciliation_task_identity_unconfirmed')
        return {'sandbox_id': sid, 'lease_status': 'unbound', 'run_ids': []}
    if any(not isinstance(lease.get(k), str) or not RUN_ID.fullmatch(lease[k]) for k in ('handle', 'run_id', 'task_id')):
        raise Refused('reconciliation_task_identity_unconfirmed')
    return {'sandbox_id': sid, 'lease_status': lease.get('status'), 'run_ids': [lease['run_id']]}


def execution_isolated(job, counter):
    """Narrow proof needed to separate resource uncertainty from admission.

    This does not establish cloud absence or release a sandbox reservation.
    Interrupted jobs without a complete final report keep the stricter path.
    """
    result = job.get('result')
    if (not job.get('finished_at') or not isinstance(result, dict)
            or result.get('execution_stopped') is not True
            or result.get('adapter_stopped') is not True
            or result.get('forced_controller_stop') is not False):
        return False
    summary = result.get('native_summary')
    if not isinstance(summary, dict):
        return False
    tasks = summary.get('tasks')
    run_id = result.get('native_run_id')
    if (not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id)
            or summary.get('run_id') != run_id or not isinstance(tasks, list) or not tasks
            or any(not isinstance(task, dict) or not isinstance(task.get('task_id'), str)
                   or not RUN_ID.fullmatch(task['task_id'])
                   or task.get('harness_stopped') is not True
                   or task.get('bridge_revoked') is not True for task in tasks)):
        return False
    if job.get('sandbox_mode') == 'reused':
        lease = counter.get('borrowed')
        if not isinstance(lease, dict):
            return False
        release = lease.get('release')
        if (lease.get('status') != 'released' or lease.get('run_id') != run_id
                or not isinstance(release, dict)
                or release.get('lease_released') is not True
                or release.get('execution_stopped') is not True
                or release.get('processes_clear') is not True
                or release.get('scope') != 'borrowed_task' or release.get('purpose') != 'task'
                or release.get('retained') is not True or release.get('absence_confirmed') is not False
                or release.get('run_id') != run_id or release.get('task_id') != lease.get('task_id')
                or lease.get('task_id') not in {task['task_id'] for task in tasks}):
            return False
    return True


def unknown_reservation(attempt, index):
    """Validate the durable pre-POST reservation without publishing its handle."""
    reserved_at = attempt.get('reserved_at')
    try:
        instant = datetime.fromisoformat(reserved_at) if isinstance(reserved_at, str) else None
    except ValueError:
        instant = None
    if (not isinstance(attempt.get('handle'), str) or not HANDLE_ID.fullmatch(attempt['handle'])
            or type(attempt.get('timeout')) is not int or not 0 < attempt['timeout'] <= 86400
            or instant is None or instant.tzinfo is None):
        raise Refused('reconciliation_creation_unconfirmed')
    return {'attempt_index': index, 'reserved_at': reserved_at,
            'timeout_seconds': attempt['timeout'], 'status': 'unconfirmed'}


def identities(job, counter, allow_unresolved=False):
    attempts = counter.get('attempts')
    if (type(counter.get('blocked')) is not bool or (counter['blocked'] and not allow_unresolved)
            or not isinstance(attempts, list) or len(attempts) > 16):
        raise Refused('reconciliation_creation_unconfirmed')
    sandboxes = set()
    unknown = []
    for index, attempt in enumerate(attempts, 1):
        if not isinstance(attempt, dict):
            raise Refused('reconciliation_creation_unconfirmed')
        if 'sandbox_id' not in attempt and allow_unresolved:
            unknown.append(unknown_reservation(attempt, index))
            continue
        if not isinstance(attempt.get('sandbox_id'), str) or not ID.fullmatch(attempt['sandbox_id']):
            raise Refused('reconciliation_creation_unconfirmed')
        sandboxes.add(attempt['sandbox_id'])
    borrowed = borrowed_identity(job, counter)
    run_ids = borrowed['run_ids'] if borrowed else []
    if borrowed and borrowed['sandbox_id'] in sandboxes:
        raise Refused('reconciliation_task_identity_unconfirmed')
    # A verified preflight image-pull failure happens before cloud admission:
    # the counter has no attempts, the runner produced no native run, and the
    # recorded error is the provider's pull failure. It is safe to reconcile
    # this narrow no-create case without inventing a sandbox identity.
    result = job.get('result') if isinstance(job.get('result'), dict) else {}
    error = str(result.get('error') or result.get('reason') or '')
    if not sandboxes and not borrowed and not unknown:
        if (counter.get('blocked') is False and not counter.get('borrowed')
                and not result.get('native_run_id') and result.get('tasks') is None
                and not counter.get('attempts') and (('pull Docker image' in error)
                or result.get('reason') == "TypeError: 'NoneType' object is not iterable")):
            return [], [], []
        raise Refused('reconciliation_creation_unconfirmed')
    native_id = job.get('result', {}).get('native_run_id')
    if isinstance(native_id, str) and RUN_ID.fullmatch(native_id):
        run_ids.append(native_id)
    return sorted(sandboxes), sorted(set(run_ids)), unknown


def inspect_borrowed(provider, job, counter):
    borrowed = borrowed_identity(job, counter)
    if not borrowed:
        return None
    sid = borrowed['sandbox_id']
    try:
        status, detail = provider._request('GET', '/sandboxes/' + sid, timeout=8)
    except Exception:
        raise Refused('reconciliation_cloud_readback_unconfirmed') from None
    check = {'name': 'borrowed_sandbox_isolation', 'sandbox_id': sid,
             'lease_status': borrowed['lease_status'], 'http_status': status}
    if status == 404:
        return {**check, 'status': 'passed', 'absence_confirmed': True, 'quarantined': False}
    identity = counter['identity']
    if (status != 200 or not isinstance(detail, dict) or detail.get('sandboxID') != sid
            or not identity.get('template_id') or not identity.get('build_id')
            or detail.get('templateID') != identity['template_id'] or detail.get('buildID') != identity['build_id']):
        raise Refused('reconciliation_cloud_readback_unconfirmed')
    try:
        isolated = provider.quarantine_benchmark(sid, job['id'], 'native_cleanup_unconfirmed')
    except Exception:
        raise Refused('reconciliation_borrowed_quarantine_unconfirmed') from None
    if (not isinstance(isolated, dict) or isolated.get('sandbox_id') != sid
            or isolated.get('unsafe') is not True or isolated.get('reuse_blocked') is not True):
        raise Refused('reconciliation_borrowed_quarantine_unconfirmed')
    return {**check, 'status': 'passed', 'absence_confirmed': False, 'quarantined': True,
            'execution_status': 'unconfirmed; original sandbox remains unavailable'}


def reconcile(runner, job, lock_path, atomic):
    """Called with Runner mutex and Engine admission barrier held by caller."""
    checks = []
    result = {'schema': 1, 'status': 'blocked', 'checked_at': utc(), 'checks': checks,
              'scope': 'subsequent_harness_admission', 'historical_cleanup_unchanged': True,
              'admission_resolved': False, 'deleted_sandboxes': False, 'terminated_processes': False}
    lock = None
    try:
        jid = job.get('id')
        if not isinstance(jid, str) or not ID.fullmatch(jid):
            raise Refused('reconciliation_state_unconfirmed')
        directory = runner.private / jid
        if directory.is_symlink() or directory.resolve().parent != runner.private.resolve():
            raise Refused('reconciliation_state_unconfirmed')
        state_path = directory / 'state.json'
        original, original_hash = read_object(state_path)
        if original.get('job_id') != jid:
            raise Refused('reconciliation_state_unconfirmed')
        previous = original.get('reconciliation', {})
        if original.get('status') == 'reconciled' and isinstance(previous, dict) and previous.get('status') == 'resolved':
            return deepcopy(previous)
        ended = original.get('status') == 'needs_attention' and bool(original.get('finished_at'))
        interrupted = (job.get('status') in ('interrupted', 'failed', 'cancelled', 'cleanup_required')
                       and bool(job.get('finished_at'))
                       and original.get('status') in ('preparing', 'running', 'cleaning'))
        if not ended and not interrupted:
            raise Refused('reconciliation_state_not_eligible')
        counter_path = directory / 'adapter-count.json'
        counter, counter_hash = read_object(counter_path)
        allow_unresolved = ended and execution_isolated(job, counter)
        sandbox_ids, run_ids, unknown = identities(job, counter, allow_unresolved)
        resource_checks = []
        resource_cleanup = {'scope': 'independent_created_sandboxes',
                            'status': 'unconfirmed' if unknown or counter['blocked'] else 'confirmed',
                            'counter_blocked': counter['blocked'], 'sandboxes': resource_checks,
                            'unknown_creation_count': len(unknown)}
        result.update(unknown_creations=unknown, resource_cleanup=resource_cleanup)
        checks.append({'name': 'creation_identities', 'status': 'pending' if unknown else 'passed',
                       'sandbox_ids': sandbox_ids, 'unknown_creation_count': len(unknown)})
        if allow_unresolved:
            checks.append({'name': 'recorded_execution_isolation', 'status': 'passed'})
        try:
            fd = os.open(str(lock_path), os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
            lock = os.fdopen(fd, 'r+')
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('reconciliation_shared_lock_busy') from None
        except OSError:
            raise Refused('reconciliation_shared_lock_unconfirmed') from None
        checks.append({'name': 'execution_lock', 'status': 'passed'})
        checks.extend(inspect_host(jid, run_ids))
        for sid in sandbox_ids:
            try:
                status, _ = runner.provider._request('GET', '/sandboxes/' + sid, timeout=8)
            except Exception:
                status = None
            check = {'name': 'gray_exact_sandbox_absence', 'sandbox_id': sid,
                     'http_status': status, 'absence_confirmed': status == 404,
                     'status': 'passed' if status == 404 else 'pending' if allow_unresolved else 'blocked'}
            checks.append(check)
            resource_checks.append(deepcopy(check))
            if status != 404:
                if resource_cleanup['status'] != 'unconfirmed':
                    resource_cleanup['status'] = 'pending' if status == 200 else 'unconfirmed'
                if not allow_unresolved:
                    raise Refused('reconciliation_sandbox_present' if status == 200
                                  else 'reconciliation_cloud_readback_unconfirmed')
        borrowed_check = inspect_borrowed(runner.provider, job, counter)
        if borrowed_check:
            checks.append(borrowed_check)
        # Recheck after network I/O; do not rely on a stale process snapshot.
        final_host = inspect_host(jid, run_ids)
        checks.append({'name': 'host_recheck', 'status': 'passed', 'checks': final_host})
        if read_object(state_path)[1] != original_hash or read_object(counter_path)[1] != counter_hash:
            raise Refused('reconciliation_state_changed')
        result.update(status='resolved', admission_resolved=True, code='reconciliation_resolved',
                      message=(('已确认任务执行结束且共享执行资源空闲；独立资源清理仍待核对，后续任务可继续。'
                                + ('复用沙箱仍隔离不可复用。' if borrowed_check and borrowed_check.get('quarantined') else '')
                                + '原任务失败和清理证据保持不变。')
                               if resource_cleanup['status'] != 'confirmed' else
                               '已确认共享执行资源空闲、独立创建沙箱不存在；复用沙箱仍隔离不可复用，其他任务可继续。历史失败记录保持不变。'
                               if borrowed_check and borrowed_check.get('quarantined') else
                               '已确认原任务和评分沙箱均不存在，宿主机任务已结束；后续 Harness 阻断已解除。原任务的历史清理失败记录保持不变。'),
                      checked_at=utc(), original_state_sha256=original_hash,
                      counter_sha256=counter_hash, previous_status=original['status'])
        # Preserve immutable historical evidence before changing only the
        # scheduling ledger. Reports, result JSON and cleanup flags are untouched.
        evidence = directory / 'reconciliation-original-state.json'
        if evidence.exists():
            if read_object(evidence)[0] != original:
                raise Refused('reconciliation_state_changed')
        else:
            atomic(evidence, original)
        atomic(directory / 'reconciliation.json', result)
        atomic(state_path, {**original, 'status': 'reconciled', 'previous_status': original['status'], 'reconciliation': result})
        return result
    except Refused as exc:
        result.update(status='blocked', admission_resolved=False, code=exc.code, message=MESSAGES[exc.code])
    except Exception:
        result.update(status='blocked', admission_resolved=False, code='reconciliation_failed', message=MESSAGES['reconciliation_failed'])
    finally:
        if lock is not None:
            lock.close()
    return result
