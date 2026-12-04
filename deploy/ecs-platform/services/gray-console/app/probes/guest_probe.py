#!/usr/bin/env python3
"""Bounded, offline Linux guest benchmark worker. Never run on the controller."""
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import resource
import shutil
import signal
import subprocess
import sys
import tarfile
import time

MIB = 1024 ** 2
SOURCES = {'fio-3.39.tar.gz': 'e2f4ff137061b44ceb83a55eb9ca8856fe188db6d9b00cb59f8629c9162afe0a', 'libaio-source.tar.gz': '2c44d1c5fd0d43752287c9ae1eb9c023f04ef848ea8d4aafa46e9aedb678200b'}
COMMON = ['--output-format=json', '--numjobs=1', '--thread=1', '--group_reporting=1', '--randrepeat=1', '--randseed=20261031', '--refill_buffers=1', '--buffer_compress_percentage=0', '--lat_percentiles=1', '--percentile_list=50:95:99']


def metric(label, value, unit):
    return {'label': label, 'value': value, 'unit': unit}


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(MIB), b''):
            h.update(chunk)
    return h.hexdigest()


def read(path):
    try:
        return Path(path).read_text(errors='replace')[:65536]
    except OSError:
        return None


SYSCTL_KEYS = (
    'kernel.numa_balancing', 'kernel.sched_autogroup_enabled',
    'kernel.sched_migration_cost_ns', 'kernel.sched_min_granularity_ns',
    'kernel.sched_wakeup_granularity_ns', 'kernel.sched_latency_ns',
    'vm.swappiness', 'vm.dirty_ratio', 'vm.dirty_bytes',
    'vm.dirty_background_ratio', 'vm.dirty_background_bytes',
    'vm.dirty_expire_centisecs', 'vm.dirty_writeback_centisecs',
    'vm.vfs_cache_pressure', 'vm.min_free_kbytes', 'vm.watermark_scale_factor',
    'vm.watermark_boost_factor', 'vm.compaction_proactiveness',
    'vm.overcommit_memory', 'vm.overcommit_ratio', 'vm.zone_reclaim_mode',
    'vm.page-cluster',
)
SYSFS_PATHS = {
    'transparent_hugepage_enabled': '/sys/kernel/mm/transparent_hugepage/enabled',
    'transparent_hugepage_defrag': '/sys/kernel/mm/transparent_hugepage/defrag',
    'cpu_max': '/sys/fs/cgroup/cpu.max',
    'memory_max': '/sys/fs/cgroup/memory.max',
    'cpuset_cpus_effective': '/sys/fs/cgroup/cpuset.cpus.effective',
    'cpuset_mems_effective': '/sys/fs/cgroup/cpuset.mems.effective',
}


def _read_kernel_value(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as stream:
            value = stream.read(4097)
        if len(value) > 4096:
            return {'status': 'unavailable', 'reason': 'value_too_large'}
        return {'status': 'observed', 'value': value.strip()}
    except OSError as exc:
        return {'status': 'unavailable', 'reason': type(exc).__name__}


def kernel_snapshot():
    """Read only fixed guest-visible knobs; never infer host Kuasar settings."""
    try:
        affinity = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        affinity = None
    return {
        'schema': 1, 'status': 'observed',
        'scope': 'guest-visible only; host kernel, NUMA placement and Kuasar cache settings are not verified',
        'kernel_release': platform.release(), 'kernel_version': platform.version(),
        'machine': platform.machine(), 'cpu_affinity': affinity,
        'sysctl': {key: _read_kernel_value('/proc/sys/' + key.replace('.', '/')) for key in SYSCTL_KEYS},
        'sysfs': {key: _read_kernel_value(path) for key, path in SYSFS_PATHS.items()},
        'collection': 'fixed allowlist, read-only; no sysctl writes, cache clearing, workload or host access',
    }


def environment():
    return {'machine': platform.machine(), 'kernel': platform.release(), 'cpu_count': os.cpu_count(), 'affinity': sorted(os.sched_getaffinity(0)), 'cpuinfo': read('/proc/cpuinfo'), 'meminfo': read('/proc/meminfo'), 'mountinfo': read('/proc/self/mountinfo'), 'cgroup': read('/proc/self/cgroup'), 'cpu_max': read('/sys/fs/cgroup/cpu.max'), 'memory_max': read('/sys/fs/cgroup/memory.max'), 'python': platform.python_version(), 'scope': 'guest-visible; host tuning and exclusive counter attribution unverified', 'kernel_snapshot': kernel_snapshot()}


def parse_fio(text):
    start = text.find('{')
    if start < 0:
        raise ValueError('fio did not return JSON')
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(obj.get('jobs'), list) or len(obj['jobs']) != 1:
        raise ValueError('exactly one fio job required')
    if obj['jobs'][0].get('error') != 0:
        raise ValueError('fio job reported an error')
    return obj


def fio_argv(binary, data, name, rw, size_mib, qd, engine, seconds=10, prepare=False, smoke=False):
    if qd not in (1, 4, 16) or (engine == 'psync' and qd != 1):
        raise ValueError('psync supports only effective QD1; async engine required for higher depth')
    if size_mib not in ((8,) if smoke else (128, 256, 512)):
        raise ValueError('invalid dataset size')
    size = size_mib * MIB
    argv = [str(binary)] + COMMON + ['--ioengine=' + engine, '--iodepth=' + str(qd), '--name=' + name, '--filename=' + str(data), '--rw=' + ('write' if prepare else rw), '--bs=' + ('1m' if prepare or rw in ('read', 'write') else '4k'), '--size=' + str(size), '--io_size=' + str(size if prepare else (16 if smoke else 1024) * MIB), '--direct=1']
    if prepare:
        argv += ['--end_fsync=1']
    else:
        argv += ['--runtime=' + str(seconds), '--allow_file_create=0']
        if rw in ('read', 'randread'):
            argv += ['--readonly']
    return argv


def stream_metrics(text, array_mib):
    if 'Solution Validates' not in text:
        raise ValueError('STREAM validation failed')
    rows = re.findall(r'^(Copy|Scale|Add|Triad):\s+([\d.eE+-]+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)', text, re.M)
    if len(rows) != 4:
        raise ValueError('STREAM missing a kernel')
    metrics = []
    kernels = []
    for name, rate, avg, minimum, maximum in rows:
        rate, avg, minimum, maximum = map(float, (rate, avg, minimum, maximum))
        if not all(math.isfinite(x) and x > 0 for x in (rate, avg, minimum, maximum)):
            raise ValueError('invalid STREAM metric')
        reads = array_mib * MIB * (2 if name in ('Add', 'Triad') else 1)
        writes = array_mib * MIB
        metrics += [metric(name + ' 带宽（最佳次）', rate, 'MB/s'), metric(name + ' 最短耗时', minimum * 1000, 'ms'), metric(name + ' 平均耗时', avg * 1000, 'ms'), metric(name + ' 最长耗时', maximum * 1000, 'ms')]
        kernels.append({'kernel': name, 'logical_read_bytes_per_iteration': reads, 'logical_write_bytes_per_iteration': writes, 'timed_samples': 9, 'iterations_total': 10, 'first_iteration_excluded': True, 'bandwidth_basis': 'logical bytes / minimum measured seconds; decimal MB/s', 'average_seconds': avg, 'minimum_seconds': minimum, 'maximum_seconds': maximum})
    return metrics, kernels


class Probe:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg['root']).resolve()
        if not re.fullmatch(r'/tmp/aries-gray-bench-[0-9a-f]{32}', str(self.root)) or not self.root.is_dir():
            raise ValueError('unexpected owned scratch directory')
        self.p = cfg['parameters']
        self.raw = []
        self.warnings = []

    def invoke(self, argv, timeout=30, cwd=None, env=None):
        start = time.monotonic()
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        entry = {'argv': list(map(str, argv)), 'timeout_seconds': timeout}
        try:
            p = subprocess.Popen(entry['argv'], cwd=str(cwd or self.root), env={**os.environ, 'LC_ALL': 'C', **(env or {})}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            try:
                out, err = p.communicate(timeout=timeout)
                entry.update(exit_code=p.returncode, stdout=out, stderr=err, timed_out=False)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                out, err = p.communicate()
                entry.update(exit_code=p.returncode, stdout=out, stderr=err, timed_out=True)
        except OSError as e:
            entry.update(exit_code=127, stdout='', stderr=str(e), timed_out=False)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        entry['duration_seconds'] = time.monotonic() - start
        entry['rusage_children_delta'] = {k: getattr(after, k) - getattr(before, k) for k in ('ru_utime', 'ru_stime', 'ru_minflt', 'ru_majflt', 'ru_inblock', 'ru_oublock', 'ru_nvcsw', 'ru_nivcsw')}
        entry['clock'] = 'guest monotonic wall; process startup/teardown included'
        self.raw.append(entry)
        return entry

    def checked(self, argv, timeout=30, cwd=None, env=None):
        row = self.invoke(argv, timeout, cwd, env)
        if row['exit_code'] != 0:
            raise RuntimeError('command failed or timed out: ' + str(argv[0]))
        return row

    def native(self):
        target = self.root / 'resource_native'
        if not target.exists():
            cc = shutil.which('gcc') or shutil.which('cc')
            if not cc:
                raise FileNotFoundError('sysbench and C compiler unavailable')
            self.checked([cc, '-O2', '-std=c11', '-pthread', str(self.root / 'resource_native.c'), '-o', str(target)], 90)
        return target

    def cpu(self):
        threads = int(self.cfg['id'].rsplit('-', 1)[1])
        seconds = self.p['duration_seconds']
        tool = shutil.which('sysbench')
        version = self.invoke([tool, '--version']) if tool else None
        if version and version['exit_code'] == 0 and re.match(r'^sysbench\s+\d', version['stdout']):
            row = self.checked([tool, 'cpu', '--threads=' + str(threads), '--time=' + str(seconds), '--cpu-max-prime=20000', 'run'], seconds + 15)
            m = re.search(r'events per second:\s*([\d.]+)', row['stdout'])
            if not m:
                raise ValueError('missing sysbench events per second')
            value = float(m.group(1))
            method = 'sysbench cpu, prime limit 20000, fixed time budget; events/s'
            actual_tool = version['stdout'].strip()
            metrics = [metric('CPU 事件速率', value, 'events/s')]
        else:
            target = self.native()
            row = self.checked([str(target), 'cpu', str(threads), str(seconds)], seconds + 15)
            obj = json.loads(row['stdout'])
            if not obj.get('validated'):
                raise ValueError('native prime validation failed')
            method = 'Native prime v1 fallback: primes <=20000, 2262 primes validated per event; NOT sysbench; compare only with same tool'
            actual_tool = 'native-prime-v1 (not sysbench)'
            self.warnings.append('sysbench unavailable; result is explicitly Native prime and must not be ranked against sysbench scores.')
            metrics = [metric('Native prime 事件速率（非 sysbench）', obj['events_per_second'], 'events/s'), metric('Native prime 内核计时', obj['wall_seconds'], 's')]
        return {'status': 'passed', 'metrics': metrics, 'tool': actual_tool, 'method': method, 'parameters': {**self.p, 'threads': threads, 'prime_limit': 20000}, 'duration_seconds': row['duration_seconds']}

    def stream(self):
        threads = int(self.cfg['id'].rsplit('-', 1)[1])
        array_mib = self.p['stream_array_mib']
        cc = shutil.which('gcc') or shutil.which('cc')
        if not cc:
            raise FileNotFoundError('STREAM requires guest compiler and OpenMP support')
        target = self.root / ('stream-' + str(array_mib))
        flags = ['-O2', '-fopenmp', '-DSTREAM_ARRAY_SIZE=' + str(array_mib * MIB // 8), '-DNTIMES=10']
        if not target.exists():
            self.checked([cc] + flags + [str(self.root / 'stream.c'), '-o', str(target)], 90)
        row = self.checked([str(target)], 150, env={'OMP_NUM_THREADS': str(threads), 'OMP_DYNAMIC': 'FALSE', 'OMP_PROC_BIND': 'FALSE'})
        metrics, kernels = stream_metrics(row['stdout'], array_mib)
        observed = re.search(r'Number of Threads counted\s*=\s*(\d+)', row['stdout'])
        if observed is None or int(observed.group(1)) != threads:
            raise ValueError('STREAM effective OpenMP thread count did not match requested')
        self.warnings += ['Based on unmodified STREAM 5.10 source; LLC and timer run-rule compliance unverified, not a formally certified STREAM score.', 'Logical bytes moved by the kernel; not physical DRAM bus traffic. No initial memory-capacity gate; allocation/validation failures remain failures.']
        return {'status': 'passed', 'metrics': metrics, 'tool': 'STREAM 5.10 source; run-rule compliance unverified', 'method': 'Copy/Scale/Add/Triad, 10 iterations, exclude first; best bandwidth uses shortest of 9 timed samples; decimal MB/s', 'parameters': {**self.p, 'threads': threads, 'array_count': 3, 'array_bytes': array_mib * MIB, 'total_allocation_bytes': 3 * array_mib * MIB, 'compiler_flags': flags, 'source_sha256': sha(self.root / 'stream.c'), 'binary_sha256': sha(target)}, 'kernels': kernels, 'duration_seconds': row['duration_seconds']}

    def fio_binary(self):
        target = self.root / 'fio-binary'
        for candidate in (str(target) if target.exists() else None, shutil.which('fio')):
            if candidate:
                row = self.invoke([candidate, '--version'], 15)
                if row['exit_code'] == 0 and re.match(r'^fio-\d', row['stdout'].strip()):
                    return candidate, row['stdout'].strip()
        if not shutil.which('gcc') or not shutil.which('make'):
            raise FileNotFoundError('fio unavailable and offline build requires gcc/make')
        build = self.root / 'build-fio'
        build.mkdir(exist_ok=True)
        for name, expected in SOURCES.items():
            source = self.root / name
            if sha(source) != expected:
                raise ValueError('bundled source checksum mismatch')
            with tarfile.open(source, 'r:gz') as tf:
                for member in tf.getmembers():
                    dest = (build / member.name).resolve()
                    if build.resolve() not in dest.parents or member.issym() or member.islnk() or member.isdev():
                        raise ValueError('unsafe archive member')
                tf.extractall(build)
        aio = build / 'libaio-0.3.113' / 'src'
        self.checked(['make', '-C', str(aio), '-j2', 'libaio.a'], 120)
        prefix = build / 'aio-static'
        (prefix / 'include').mkdir(parents=True, exist_ok=True)
        (prefix / 'lib').mkdir(exist_ok=True)
        shutil.copy2(aio / 'libaio.h', prefix / 'include/libaio.h')
        shutil.copy2(aio / 'libaio.a', prefix / 'lib/libaio.a')
        source = build / 'fio-fio-3.39'
        self.checked(['./configure', '--disable-native', '--extra-cflags=-I' + str(prefix / 'include')], 150, cwd=source, env={'LDFLAGS': '-L' + str(prefix / 'lib')})
        if 'CONFIG_LIBAIO=y' not in (source / 'config-host.mak').read_text().splitlines():
            raise RuntimeError('offline fio build has no libaio')
        self.checked(['make', '-C', str(source), '-j2', 'fio'], 240)
        shutil.copy2(source / 'fio', target)
        row = self.checked([str(target), '--version'])
        if row['stdout'].strip() != 'fio-3.39':
            raise ValueError('wrong offline fio version')
        return str(target), row['stdout'].strip()

    def fio(self):
        fio, version = self.fio_binary()
        qd, size, seconds = self.p['qd'], self.p['size_mib'], self.p['duration_seconds']
        smoke = self.cfg.get('smoke', False)
        case_id = self.cfg['id']
        rw = {'io-seq-read': 'read', 'io-seq-write': 'write', 'io-rand-read': 'randread', 'io-rand-write': 'randwrite'}[case_id]
        data = self.root / (case_id + '.bin')
        prep = self.checked(fio_argv(fio, data, case_id + '-prepare', rw, size, 1, 'psync', prepare=True, smoke=smoke), 180)
        prep_obj = parse_fio(prep['stdout'])
        if prep_obj['jobs'][0]['write']['io_bytes'] != size * MIB:
            raise ValueError('full dataset preparation did not complete')
        engine = 'psync'
        capability = []
        if qd > 1:
            inventory = self.checked([fio, '--enghelp'])['stdout']
            available = set(re.findall(r'^\s*([a-z0-9_]+)\s*$', inventory, re.M))
            engine = None
            for candidate in ('libaio', 'io_uring'):
                if candidate not in available:
                    continue
                argv = fio_argv(fio, data, 'async-capability', 'read', size, qd, candidate, 1, smoke=smoke)
                argv = [('--io_size=4194304' if x.startswith('--io_size=') else x) for x in argv]
                cap = self.invoke(argv, 15)
                capability.append(cap)
                try:
                    cap_obj = parse_fio(cap['stdout'])
                    if cap['exit_code'] == 0 and cap_obj['jobs'][0]['read']['io_bytes'] == 4 * MIB:
                        engine = candidate
                        break
                except (ValueError, KeyError):
                    pass
            if not engine:
                raise FileNotFoundError('requested QD>1: no working libaio/io_uring; no synchronous fallback permitted')
        row = self.checked(fio_argv(fio, data, case_id, rw, size, qd, engine, seconds, smoke=smoke), seconds + 20)
        obj = parse_fio(row['stdout'])
        job = obj['jobs'][0]
        direction = 'read' if rw in ('read', 'randread') else 'write'
        stats = job[direction]
        if stats.get('io_bytes', 0) <= 0 or stats.get('runtime', 0) <= 0:
            raise ValueError('fio no measured I/O')
        metrics = [metric('吞吐率', stats['bw_bytes'] / MIB, 'MiB/s'), metric('IOPS', stats['iops'], 'IOPS'), metric('实际完成数据量', stats['io_bytes'] / MIB, 'MiB'), metric('fio 内部计时', stats['runtime'] / 1000, 's')]
        latency = stats.get('lat_ns', {})
        if 'mean' in latency:
            metrics.append(metric('平均总延迟', latency['mean'] / 1e6, 'ms'))
        for pctl, ns in latency.get('percentile', {}).items():
            if float(pctl) in (50, 95, 99):
                metrics.append(metric('P' + str(int(float(pctl))) + ' 总延迟', ns / 1e6, 'ms'))
        self.warnings += ['Short test ends at cumulative I/O cap or runtime cap, whichever comes first; not steady-state saturation.', 'direct=1 bypasses guest page cache when supported; provider/host/base/diff caches can still serve I/O.', 'Measured writes do not fsync per operation: not durable storage performance. Preparation end_fsync is outside the measured case.', 'Fresh file and sandbox do not prove cold provider cache. Dataset is fully prewritten before each read/write case.']
        try:
            data.unlink()
        except OSError:
            pass
        return {'status': 'passed', 'metrics': metrics, 'tool': version, 'method': 'fio direct I/O; sequential bs=1MiB or random bs=4KiB, one job, bounded work, deterministic random seed', 'parameters': {**self.p, 'rw': rw, 'bs': '1m' if rw in ('read', 'write') else '4k', 'ioengine': engine, 'iodepth': qd, 'numjobs': 1, 'direct': 1, 'randseed': 20261031, 'file_bytes': size * MIB, 'io_size_bytes': (16 if smoke else 1024) * MIB, 'preparation_write_bytes': size * MIB, 'preparation_end_fsync': True, 'measurement_fsync': False, 'binary_sha256': sha(fio)}, 'duration_seconds': row['duration_seconds'], 'fio': obj, 'preparation': prep, 'actual_iodepth': {k: job.get(k) for k in ('iodepth_level', 'iodepth_submit', 'iodepth_complete')}, 'async_capability_attempts': len(capability)}

    def filesystem(self):
        n = self.p['file_count']
        directory = self.root / 'smallfiles'
        directory.mkdir()
        paths = [directory / ('f-%06d' % i) for i in range(n)]
        block = os.urandom(4096)
        phases = []
        deadline = time.monotonic() + 120
        def phase(name, fn):
            start = time.monotonic_ns()
            for i, p in enumerate(paths):
                if time.monotonic() > deadline:
                    raise TimeoutError('small-file case exceeded 120 second guest deadline')
                fn(i, p)
            elapsed = (time.monotonic_ns() - start) / 1e9
            phases.append({'name': name, 'operations': n, 'duration_seconds': elapsed, 'operations_per_second': n / elapsed})
        def create(i, p):
            with p.open('xb') as f:
                f.write(block)
        def stat(i, p):
            if p.stat().st_size != 4096:
                raise ValueError('file size validation failed')
        def read_file(i, p):
            if p.read_bytes() != block:
                raise ValueError('file content validation failed')
        start = time.monotonic()
        phase('create', create)
        phase('stat', stat)
        phase('read', read_file)
        phase('rename', lambda i, p: p.rename(directory / ('renamed-%06d' % i)))
        phase('delete', lambda i, p: (directory / ('renamed-%06d' % i)).unlink())
        directory.rmdir()
        metrics = []
        for p in phases:
            metrics += [metric(p['name'] + ' 速率', p['operations_per_second'], 'ops/s'), metric(p['name'] + ' 耗时', p['duration_seconds'] * 1000, 'ms')]
        self.warnings += ['Includes Python wrappers and content validation, not a pure kernel syscall benchmark.', 'Buffered creation does not force durability. stat/read immediately follow creation and can hit caches.']
        return {'status': 'passed', 'metrics': metrics, 'tool': 'Python ' + platform.python_version() + ' stdlib / perf_counter equivalent monotonic_ns', 'method': 'Create, stat, validated read, rename, delete own 4KiB files sequentially; no fsync', 'parameters': {**self.p, 'file_bytes': 4096, 'total_write_bytes': n * 4096, 'total_read_bytes': n * 4096, 'fsync': False}, 'phases': phases, 'duration_seconds': time.monotonic() - start}

    def run(self):
        cid = self.cfg['id']
        start = time.monotonic()
        try:
            if cid.startswith('cpu-'):
                result = self.cpu()
            elif cid.startswith('memory-'):
                result = self.stream()
            elif cid.startswith('io-'):
                result = self.fio()
            elif cid == 'fs-smallfiles':
                result = self.filesystem()
            else:
                raise ValueError('unknown case')
        except FileNotFoundError as e:
            result = {'status': 'unavailable', 'reason': str(e), 'metrics': [], 'parameters': self.p}
        except Exception as e:
            result = {'status': 'failed', 'reason': type(e).__name__ + ': ' + str(e), 'metrics': [], 'parameters': self.p}
        result.update(id=cid, raw={'commands': self.raw}, warnings=self.warnings, case_wall_seconds=time.monotonic() - start)
        return result


def main():
    if platform.system() != 'Linux':
        raise SystemExit('Linux guest required')
    cfg = json.loads(Path(sys.argv[1]).read_text())
    result = environment() if cfg.get('action') == 'environment' else Probe(cfg).run()
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == '__main__':
    main()
