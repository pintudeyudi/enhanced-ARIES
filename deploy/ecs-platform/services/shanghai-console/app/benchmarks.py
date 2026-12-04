"""Shanghai console benchmark catalog and host orchestration.

All measured workloads run in the supplied sandbox, never on the control host.
The caller must own and cancel/delete its sandbox. No lifecycle or LLM calls occur here.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shlex
import threading
import time
import uuid

MIB = 1024 ** 2
PROBES = Path('/opt/aries-gray-console/app/probes')  # Read-only versioned probe assets; no gray transport or state.
DEFAULTS = {'size_mib': 512, 'qd': 1, 'duration_seconds': 10, 'stream_array_mib': 512, 'file_count': 1000}
OPTIONS = {'size_mib': [128, 256, 512], 'qd': [1, 4, 16], 'duration_seconds': list(range(1, 11)), 'stream_array_mib': [32, 64, 128, 256, 512], 'file_count': [100, 1000, 5000]}
CATALOG = []
for threads in (1, 4):
    CATALOG.append({'id': f'cpu-sysbench-{threads}', 'name': f'CPU 素数计算 · {threads} 线程', 'label': f'CPU {threads} 线程', 'category': 'cpu', 'description': 'sysbench cpu 素数上限 20000；缺少 sysbench 时明确标记 Native prime，两个工具成绩不可混排。', 'method': 'sysbench cpu prime limit 20000; bounded seconds; explicit native fallback if missing', 'tool': 'sysbench / explicitly labeled native-prime-v1 fallback', 'default_parameters': {'duration_seconds': 10, 'threads': threads}, 'parameter_options': {'duration_seconds': OPTIONS['duration_seconds']}, 'units': ['events/s', 's'], 'expected_budget_seconds': 30})
for threads in (1, 4):
    CATALOG.append({'id': f'memory-stream-{threads}', 'name': f'内存 STREAM · {threads} 线程', 'label': f'STREAM {threads} 线程', 'category': 'memory', 'description': 'Copy/Scale/Add/Triad，同时显示 MB/s 和 ms。默认每数组 512MiB，3 数组共 1.5GiB，10 次迭代剔除首轮；LLC/计时精度合规性未确认。', 'method': 'unmodified STREAM 5.10; -O2 -fopenmp NTIMES=10; 9 reported samples; formal run-rule compliance unverified', 'tool': 'STREAM 5.10 source', 'default_parameters': {'stream_array_mib': 512, 'threads': threads}, 'parameter_options': {'stream_array_mib': OPTIONS['stream_array_mib']}, 'units': ['MB/s', 'ms'], 'expected_budget_seconds': 180})
for cid, name in [('io-seq-read', '磁盘顺序读'), ('io-seq-write', '磁盘顺序写'), ('io-rand-read', '磁盘随机读'), ('io-rand-write', '磁盘随机写')]:
    CATALOG.append({'id': cid, 'name': name, 'label': name, 'category': 'io', 'description': '每例先完整写入所选大小的文件并 fsync，再测累计最多 1GiB 或 10 秒。顺序 1MiB 块、随机 4KiB 块；direct=1 不等于持久化。QD1=psync，QD4/16=可用异步引擎。', 'method': 'fio direct=1, numjobs=1, randseed=20261031; psync QD1, tested libaio/io_uring for QD>1; no sync fallback', 'tool': 'Flexible I/O Tester; bundled fio 3.39 if absent', 'default_parameters': {'size_mib': 512, 'qd': 1, 'duration_seconds': 10}, 'parameter_options': {k: OPTIONS[k] for k in ('size_mib', 'qd', 'duration_seconds')}, 'units': ['MiB/s', 'IOPS', 'MiB', 'ms', 's'], 'expected_budget_seconds': 210, 'first_offline_build_budget_seconds': 540})
CATALOG.append({'id': 'fs-smallfiles', 'name': '文件系统 · 4KiB 小文件', 'label': '小文件创建/元数据/读/重命名/删除', 'category': 'filesystem', 'description': '串行创建、stat、校验读取、重命名和删除默认 1000 个 4KiB 文件，写入和读取各 3.90625MiB；不 fsync，包含 Python 封装开销。', 'method': 'Python stdlib, monotonic_ns; sequential owned files; no fsync; content validation', 'tool': 'Python 3 stdlib', 'default_parameters': {'file_count': 1000}, 'parameter_options': {'file_count': OPTIONS['file_count']}, 'units': ['ops/s', 'ms'], 'expected_budget_seconds': 150})
BY_ID = {x['id']: x for x in CATALOG}


def utc():
    return datetime.now(timezone.utc).isoformat()


def validate_parameters(case_ids, parameters=None):
    if not isinstance(case_ids, list) or not 1 <= len(case_ids) <= len(CATALOG):
        raise ValueError('select 1 to 9 benchmark cases')
    if any(not isinstance(x, str) or x not in BY_ID for x in case_ids) or len(set(case_ids)) != len(case_ids):
        raise ValueError('unknown or duplicate benchmark case')
    if parameters is None:
        parameters = {}
    if not isinstance(parameters, dict) or set(parameters) - set(DEFAULTS):
        raise ValueError('unsupported benchmark parameter')
    result = dict(DEFAULTS)
    for key, value in parameters.items():
        if type(value) is not int or value not in OPTIONS[key]:
            raise ValueError('invalid ' + key + '; allowed: ' + ', '.join(map(str, OPTIONS[key])))
        result[key] = value
    return result


def _save(path, obj):
    path = Path(path)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + '\n')
    temp.replace(path)


def _parse_response(row):
    if not isinstance(row, dict) or row.get('exit_code') != 0:
        raise RuntimeError('guest worker command failed; inspect transport evidence')
    obj = json.loads(row.get('stdout', ''))
    if not isinstance(obj, dict):
        raise ValueError('guest worker did not return an object')
    return obj


def run_suite(provider, sandbox_id, job_dir, case_ids, parameters=None, progress_callback=None, cancel_event=None, *, borrowed=False, _smoke=False):
    """Run selected cases serially in one already-created owned sandbox.

    progress_callback receives event dictionaries. cancel_event is checked before
    each remote operation. Borrowed sandboxes use cooperative cancellation: wait
    for the current command's confirmed return, then clean only this suite's
    unique scratch. An ambiguous command outcome prevents further commands and
    scratch deletion; the caller must quarantine the retained sandbox.
    _smoke is a server-only test hook, not accepted by validate_parameters/API.
    """
    effective = validate_parameters(case_ids, parameters)
    if _smoke:
        effective.update(size_mib=8, duration_seconds=1, stream_array_mib=8, file_count=20)
    cancel = cancel_event or threading.Event()
    callback = progress_callback or (lambda event: None)
    folder = Path(job_dir)
    folder.mkdir(parents=True, exist_ok=True)
    root = '/tmp/aries-gray-bench-' + uuid.uuid4().hex  # Existing probe path contract; the sandbox itself is Shanghai-only.
    report = {'schema': 1, 'suite': 'aries-shanghai-resource-bench-v1', 'sandbox_id': sandbox_id, 'started_at': utc(), 'status': 'running', 'parameters': effective, 'smoke': bool(_smoke), 'case_ids': list(case_ids), 'cases': [], 'environment': {}, 'notes': ['No model calls. All benchmarks execute in the selected cloud sandbox.', 'One sandbox occurrence, serial cases. Results are short-test diagnostics, not a steady-state SLA.', 'MiB/s is binary; STREAM MB/s is decimal. Timings and bandwidth remain separate metrics.', 'Guest-visible architecture is recorded; server/provider validates Shanghai template architecture before suite start.', 'Backend tuning values and physical disk durability are not inferred from these guest metrics.'], 'source_sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in PROBES.iterdir() if p.is_file()}}
    scratch_created = False
    execution_stopped = True
    report.update(sandbox_mode='reused' if borrowed else 'temporary', retained=bool(borrowed),
                  source_sandbox_id=sandbox_id if borrowed else None,
                  cache_state='reused_uncontrolled' if borrowed else 'new_sandbox_not_cold_verified')
    if borrowed:
        report['notes'].append('Existing sandbox reused. Page/cache state and background state carry over; no drop_caches or cold-cache reset is performed. Compare like-for-like reused runs, not a fresh sandbox baseline.')

    def save():
        _save(folder / 'report.json', report)

    def emit(event, **fields):
        callback({'event': event, 'at': utc(), **fields})

    def check_cancel():
        if cancel.is_set():
            raise InterruptedError('benchmark cancelled')

    def remote(command, timeout):
        nonlocal execution_stopped
        check_cancel()
        execution_stopped = False
        row = provider.run(sandbox_id, command, timeout=timeout, user='root', cwd='/')
        # A returned successful worker has joined its subprocesses. A failed
        # transport or killed worker can leave independently-grouped children.
        execution_stopped = isinstance(row, dict) and type(row.get('exit_code')) is int and row['exit_code'] == 0
        return row

    def upload(name, content):
        nonlocal execution_stopped
        check_cancel()
        execution_stopped = False
        provider.write_file(sandbox_id, root + '/' + name, content)
        execution_stopped = True

    def execute(cfg, timeout):
        upload('case-config.json', json.dumps(cfg).encode())
        return _parse_response(remote('python3 ' + shlex.quote(root + '/guest_probe.py') + ' ' + shlex.quote(root + '/case-config.json'), timeout))

    save()
    try:
        emit('preparing', message='上传离线探针；不会在跳板机执行性能负载', completed=0, total=len(case_ids))
        row = remote('mkdir -m 700 -- ' + shlex.quote(root), 20)
        if row.get('exit_code') != 0:
            raise RuntimeError('cannot create owned guest scratch')
        scratch_created = True
        required = {'guest_probe.py'}
        if any(x.startswith('cpu-') for x in case_ids):
            required.add('resource_native.c')
        if any(x.startswith('memory-') for x in case_ids):
            required.add('stream.c')
        if any(x.startswith('io-') for x in case_ids):
            required.update(SOURCES_TO_UPLOAD)
        for name in sorted(required):
            upload(name, (PROBES / name).read_bytes())
        report['environment'] = execute({'action': 'environment'}, 30)
        for number, cid in enumerate(case_ids, 1):
            check_cancel()
            info = BY_ID[cid]
            emit('case_start', id=cid, name=info['name'], completed=number - 1, total=len(case_ids), message=info['description'])
            start = time.monotonic()
            try:
                result = execute({'root': root, 'id': cid, 'parameters': effective, 'smoke': bool(_smoke)}, 780 if cid.startswith('io-') else 260)
                if result.get('id') != cid or result.get('status') not in ('passed', 'failed', 'unavailable'):
                    raise ValueError('invalid case response')
                if not isinstance(result.get('metrics'), list):
                    raise ValueError('missing case metrics')
            except InterruptedError:
                raise
            except Exception as exc:
                if borrowed and not execution_stopped:
                    raise RuntimeError('guest execution outcome unknown; retained sandbox requires quarantine') from exc
                if cancel.is_set():
                    raise InterruptedError('benchmark cancelled')
                result = {'id': cid, 'status': 'failed', 'reason': type(exc).__name__ + ': ' + str(exc), 'metrics': [], 'parameters': effective, 'warnings': ['Guest/transport execution failed; no score is manufactured.']}
            result.update(name=info['name'], category=info['category'], orchestration_wall_seconds=time.monotonic() - start)
            result.setdefault('method', info['method'])
            result.setdefault('tool', info['tool'])
            result.setdefault('duration_seconds', None)
            report['cases'].append(result)
            _save(folder / (cid + '.json'), result)
            save()
            emit('case_end', id=cid, name=info['name'], status=result['status'], completed=number, total=len(case_ids), result=result)
        statuses = [c['status'] for c in report['cases']]
        report['status'] = 'completed' if all(x == 'passed' for x in statuses) else 'partial' if 'passed' in statuses else 'failed'
    except InterruptedError:
        report['status'] = 'cancelled'
        report['reason'] = ('Cancellation requested; stopped before the next command; sandbox retained.' if borrowed else 'Cancellation requested; job manager terminates the owned sandbox.')
    except Exception as exc:
        report.update(status='failed', reason=type(exc).__name__ + ': ' + str(exc))
    finally:
        report['finished_at'] = utc()
        report['scratch_cleanup'] = {'status': 'not_created' if not scratch_created else 'pending', 'path': root, 'scope': 'unique_suite_scratch_only'}
        if borrowed and not execution_stopped:
            report['scratch_cleanup']['status'] = 'skipped_execution_unknown'
        elif scratch_created and (borrowed or not cancel.is_set()):
            try:
                # This path is generated locally and is never supplied by a user.
                execution_stopped = False
                result = provider.run(sandbox_id, 'rm -rf -- ' + shlex.quote(root) + ' && test ! -e ' + shlex.quote(root), timeout=30, user='root', cwd='/')
                execution_stopped = isinstance(result, dict) and type(result.get('exit_code')) is int
                report['scratch_cleanup']['status'] = 'removed' if result.get('exit_code') == 0 else 'failed'
            except Exception:
                report['scratch_cleanup']['status'] = 'unconfirmed; retained sandbox requires quarantine' if borrowed else 'unconfirmed; owned sandbox deletion required'
        elif scratch_created:
            report['scratch_cleanup']['status'] = 'cancelled; owned sandbox deletion required'
        report['execution_stopped'] = execution_stopped
        report['safe_to_reuse'] = bool(borrowed and execution_stopped and report['scratch_cleanup']['status'] in ('removed', 'not_created'))
        save()
        emit('suite_end', status=report['status'], completed=len(report['cases']), total=len(case_ids))
    return deepcopy(report)


SOURCES_TO_UPLOAD = {'fio-3.39.tar.gz', 'libaio-source.tar.gz'}
