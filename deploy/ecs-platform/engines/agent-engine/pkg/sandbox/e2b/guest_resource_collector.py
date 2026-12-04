"""Read-only guest kernel sampling; scope is evidence, never inferred isolation."""
import datetime
import errno
import json
import os
from pathlib import Path
import re
import selectors
import resource
import signal
import sys
import time


def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def error_code(error):
    if isinstance(error, OSError):
        return "errno_" + str(error.errno or 0)
    return "invalid_kernel_value"


def text(path):
    return Path(path).read_text(encoding="ascii").strip()


def number(raw):
    if not raw or not raw.isascii() or not raw.isdigit():
        raise ValueError("invalid counter")
    return int(raw)


def value(name, amount, unit="ns", kind="cumulative_counter"):
    return dict(name=name, value=amount, unit=unit, kind=kind)


def reading(source, scope, owner, **extra):
    return dict(source=source, scope=scope, owner=owner, status="unsupported",
                values=[], unavailable=[], errors=[], **extra)


def finish(row):
    row["status"] = ("partial" if row["values"] else "failed") if row["errors"] else (
        "collected" if row["values"] else "unsupported")
    return row


def read_into(row, path, parse, name=None):
    name = name or Path(path).name
    try:
        parse(text(path))
    except FileNotFoundError:
        row["unavailable"].append(name + ":missing")
    except (OSError, ValueError, UnicodeError, IndexError) as error:
        row["errors"].append(name + ":" + error_code(error))


def unescape_mount(raw):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), raw)


def discover_cgroups(proc=Path("/proc")):
    """Resolve this process's membership against actual mount roots, including v1."""
    memberships = {}
    for line in text(proc / "self/cgroup").splitlines():
        _, controllers, path = line.split(":", 2)
        for controller in controllers.split(","):
            memberships[controller] = path
    owners = []
    seen = set()
    for line in text(proc / "self/mountinfo").splitlines():
        left, right = line.split(" - ", 1)
        fields, fs = left.split(), right.split()
        if fs[0] not in ("cgroup", "cgroup2"):
            continue
        root, mount = unescape_mount(fields[3]), unescape_mount(fields[4])
        controllers = [""] if fs[0] == "cgroup2" else [
            c for c in fs[2].split(",") if c in memberships]
        for controller in controllers:
            member = memberships.get(controller)
            if member is None:
                continue
            if member == root:
                relative = ""
            elif root == "/":
                relative = member.lstrip("/")
            elif member.startswith(root.rstrip("/") + "/"):
                relative = member[len(root):].lstrip("/")
            elif member == "/":
                # A cgroup namespace may report '/' while mountinfo retains the
                # host mount root. The visible mount itself is the readable owner.
                relative = ""
            else:
                continue
            path = os.path.normpath(os.path.join(mount, relative))
            if os.path.commonpath((mount, path)) != os.path.normpath(mount):
                raise ValueError("cgroup mount escape")
            key = (fs[0], controller, path)
            if key in seen:
                continue
            seen.add(key)
            owners.append(dict(version=2 if fs[0] == "cgroup2" else 1,
                               controller=controller, path=path,
                               inode=str(os.stat(path).st_ino), scope="collector_cgroup"))
    return owners


def pair_counters(raw):
    result = {}
    for line in raw.splitlines():
        key, amount = line.split()
        if key in result:
            raise ValueError("duplicate counter")
        result[key] = number(amount)
    return result


def owner_key(owner):
    return owner["path"] + "#" + owner["inode"] + "/" + owner["controller"]


def cpu_stat(raw, row):
    fields = pair_counters(raw)
    for key, name in (("usage_usec", "cpu_usage_ns"), ("user_usec", "cpu_user_ns"),
                      ("system_usec", "cpu_system_ns")):
        if key in fields:
            row["values"].append(value(name, fields[key] * 1000))
        else:
            row["unavailable"].append("cpu.stat:" + key + ":missing")


def cpu_limit(raw, row):
    quota, period = raw.split()
    period = number(period)
    if not period:
        raise ValueError("zero period")
    row["values"].append(value("cpu_period_ns", period * 1000, kind="gauge"))
    if quota in ("max", "-1"):
        row["unavailable"].append("cpu_limit:unlimited")
    else:
        quota = number(quota)
        row["values"].extend((value("cpu_quota_ns", quota * 1000, kind="gauge"),
                              value("cpu_limit_cores", quota / period, "cores", "gauge")))


def memory_limit(raw, row):
    if raw == "max":
        row["unavailable"].append("memory_limit:unlimited")
        return
    amount = number(raw)
    if amount >= 1 << 60:  # v1's effectively unlimited sentinel, not a usable quota.
        row["unavailable"].append("memory_limit:unlimited")
    else:
        row["values"].append(value("memory_limit_bytes", amount, "bytes", "gauge"))


def io_v2(raw):
    devices = {}
    for line in raw.splitlines():
        parts = line.split()
        if not re.fullmatch(r"\d+:\d+", parts[0]) or parts[0] in devices:
            raise ValueError("invalid device")
        fields = {}
        for entry in parts[1:]:
            key, amount = entry.split("=", 1)
            if key in fields:
                raise ValueError("duplicate io field")
            fields[key] = number(amount)
        devices[parts[0]] = [value("block_io_" + key, amount,
                                   "bytes" if key.endswith("bytes") else "count")
                             for key, amount in fields.items()
                             if key in ("rbytes", "wbytes", "dbytes", "rios", "wios", "dios")]
    return devices


def io_v1(raw, suffix):
    devices = {}
    for line in raw.splitlines():
        parts = line.split()
        if parts[0] == "Total":
            continue
        if len(parts) != 3 or not re.fullmatch(r"\d+:\d+", parts[0]):
            raise ValueError("invalid block io")
        if parts[1] not in ("Read", "Write", "Discard"):
            continue  # Sync/Async/Total overlap Read/Write; never sum them.
        key = {"Read": "r", "Write": "w", "Discard": "d"}[parts[1]] + suffix
        rows = devices.setdefault(parts[0], [])
        if any(v["name"] == "block_io_" + key for v in rows):
            raise ValueError("duplicate block io")
        rows.append(value("block_io_" + key, number(parts[2]), "bytes" if suffix == "bytes" else "count"))
    return devices


def collect_cgroup(owner, ticks):
    source = "cgroup_v" + str(owner["version"])
    row = reading(source, "collector_cgroup", owner_key(owner))
    path = Path(owner["path"])
    if str(path.stat().st_ino) != owner["inode"]:
        row["errors"].append("cgroup_identity_changed")
        return [finish(row)]
    devices = {}
    if owner["version"] == 2:
        read_into(row, path / "cpu.stat", lambda raw: cpu_stat(raw, row))
        read_into(row, path / "cpu.max", lambda raw: cpu_limit(raw, row))
        memory = (("memory.current", "memory_current_bytes"),
                  ("memory.peak", "group_lifetime_memory_peak_bytes"))
        read_into(row, path / "memory.max", lambda raw: memory_limit(raw, row))
        def parse_io(raw):
            devices.update(io_v2(raw))
            if not raw:
                row["unavailable"].append("io.stat:empty_no_device_counters")
        read_into(row, path / "io.stat", parse_io)
    else:
        controller = owner["controller"]
        memory = ()
        if controller == "cpuacct":
            read_into(row, path / "cpuacct.usage", lambda raw: row["values"].append(value("cpu_usage_ns", number(raw))))
            def parse_stat(raw):
                for key, amount in pair_counters(raw).items():
                    if key in ("user", "system"):
                        row["values"].append(value("cpu_" + key + "_ns", amount * 1_000_000_000 // ticks))
            read_into(row, path / "cpuacct.stat", parse_stat)
        elif controller == "cpu":
            read_into(row, path / "cpu.cfs_quota_us",
                      lambda raw: cpu_limit(raw + " " + text(path / "cpu.cfs_period_us"), row))
        elif controller == "memory":
            memory = (("memory.usage_in_bytes", "memory_current_bytes"),
                      ("memory.max_usage_in_bytes", "group_lifetime_memory_peak_bytes"))
            read_into(row, path / "memory.limit_in_bytes", lambda raw: memory_limit(raw, row))
        elif controller == "blkio":
            for suffix, names in (("bytes", ("blkio.throttle.io_service_bytes", "blkio.io_service_bytes_recursive")),
                                  ("ios", ("blkio.throttle.io_serviced", "blkio.io_serviced_recursive"))):
                name = next((n for n in names if (path / n).exists()), names[0])
                def parse_v1(raw, suffix=suffix, name=name):
                    for device, values in io_v1(raw, suffix).items():
                        devices.setdefault(device, []).extend(values)
                    if not raw:
                        row["unavailable"].append(name + ":empty_no_device_counters")
                read_into(row, path / name, parse_v1)
        else:
            return []
    for filename, metric in memory:
        read_into(row, path / filename,
                  lambda raw, metric=metric: row["values"].append(value(metric, number(raw), "bytes", "gauge")))
    result = [finish(row)]
    for device, values in sorted(devices.items()):
        item = reading(source, "collector_cgroup_block_device", owner_key(owner) + "/device/" + device, device=device)
        item["values"] = values
        result.append(finish(item))
    return result


def proc_cpu(proc, ticks):
    row = reading("proc_stat", "guest_proc_system_unverified", "proc/system")
    def parse(raw):
        lines = raw.splitlines()
        fields = next(line.split()[1:] for line in lines if line.startswith("cpu "))
        if len(fields) < 4:
            raise ValueError("missing CPU fields")
        nums = [number(x) for x in fields[:8]]
        nums += [0] * (8 - len(nums))
        user, nice, system, idle, wait, irq, softirq, steal = nums
        for name, amount in (("usage", user + nice + system + irq + softirq),
                             ("user", user + nice), ("system", system + irq + softirq),
                             ("idle", idle), ("iowait", wait), ("steal", steal)):
            row["values"].append(value("cpu_" + name + "_ns", amount * 1_000_000_000 // ticks))
        row["values"].append(value("cpu_count", sum(bool(re.match(r"cpu\d+ ", line)) for line in lines), "count", "gauge"))
    read_into(row, proc / "stat", parse)
    return finish(row)


def proc_memory(proc):
    row = reading("proc_meminfo", "guest_proc_system_unverified", "proc/system")
    def parse(raw):
        fields = {}
        for line in raw.splitlines():
            key, amount = line.split(":", 1)
            if key in ("MemTotal", "MemAvailable"):
                count, unit = amount.split()
                if unit != "kB":
                    raise ValueError("unexpected memory unit")
                fields[key] = number(count) * 1024
        for key, name in (("MemTotal", "memory_total_bytes"), ("MemAvailable", "memory_available_bytes")):
            if key in fields:
                row["values"].append(value(name, fields[key], "bytes", "gauge"))
            else:
                row["unavailable"].append(key + ":missing")
        if len(fields) == 2:
            if fields["MemAvailable"] > fields["MemTotal"]:
                raise ValueError("memory exceeds total")
            row["values"].append(value("memory_used_bytes", fields["MemTotal"] - fields["MemAvailable"], "bytes", "gauge"))
    read_into(row, proc / "meminfo", parse)
    return finish(row)


def proc_disk(proc):
    parent = reading("proc_diskstats", "guest_proc_system_unverified", "proc/disks")
    rows = []
    def parse(raw):
        for line in raw.splitlines():
            fields = line.split()
            if len(fields) < 14:
                raise ValueError("invalid diskstats")
            major, minor, name = fields[:3]
            device = major + ":" + minor
            row = reading("proc_diskstats", "guest_proc_system_unverified", "proc/device/" + device,
                          device=device, device_name=name)
            row["values"] = [value("block_io_rios", number(fields[3]), "count"),
                             value("block_io_rbytes", number(fields[5]) * 512, "bytes"),
                             value("block_io_wios", number(fields[7]), "count"),
                             value("block_io_wbytes", number(fields[9]) * 512, "bytes")]
            rows.append(finish(row))
    read_into(parent, proc / "diskstats", parse)
    return rows if rows and not parent["errors"] else [finish(parent)]


def network(proc, namespace):
    parent = reading("proc_net_dev", "network_namespace", namespace)
    rows = []
    def parse(raw):
        if os.readlink(proc / "self/ns/net") != namespace:
            raise ValueError("network namespace changed")
        seen = set()
        for line in raw.splitlines():
            if ":" not in line:
                continue
            interface, counters = line.rsplit(":", 1)
            interface = interface.strip()
            fields = counters.split()
            if not interface or interface in seen or len(fields) != 16:
                raise ValueError("invalid network interface")
            seen.add(interface)
            nums = [number(x) for x in fields]
            row = reading("proc_net_dev", "network_namespace", namespace + "/interface/" + interface, interface=interface)
            for prefix, start in (("rx", 0), ("tx", 8)):
                for offset, field in enumerate(("bytes", "packets", "errors", "dropped")):
                    row["values"].append(value("network_" + prefix + "_" + field, nums[start + offset],
                                               "bytes" if field == "bytes" else "count"))
            rows.append(finish(row))
    read_into(parent, proc / "net/dev", parse)
    return rows if rows and not parent["errors"] else [finish(parent)]


class Sampler:
    def __init__(self, proc=Path("/proc")):
        self.proc = Path(proc)
        self.ticks = os.sysconf("SC_CLK_TCK")
        self.errors = []
        try:
            self.owners = discover_cgroups(self.proc)
        except (OSError, ValueError, UnicodeError) as error:
            self.owners = []
            self.errors.append("cgroup_discovery:" + error_code(error))
        try:
            self.namespace = os.readlink(self.proc / "self/ns/net")
        except OSError as error:
            self.namespace = "unknown"
            self.errors.append("network_namespace:" + error_code(error))
        try:
            self.boot_id = text(self.proc / "sys/kernel/random/boot_id")
        except OSError:
            self.boot_id = "unknown"

    def collect(self):
        rows = []
        for owner in self.owners:
            try:
                rows.extend(collect_cgroup(owner, self.ticks))
            except (OSError, ValueError, UnicodeError) as error:
                row = reading("cgroup_v" + str(owner["version"]), "collector_cgroup", owner_key(owner))
                row["errors"].append(error_code(error))
                rows.append(finish(row))
        # ARIES containment groups can be siblings of the collector's cgroup.
        # Keep the guest-visible system counters separately, even when this
        # process's cgroup has readable counters; never mistake it for all tools.
        rows.append(proc_cpu(self.proc, self.ticks))
        rows.append(proc_memory(self.proc))
        rows.extend(proc_disk(self.proc))
        rows.extend(network(self.proc, self.namespace))
        return rows


class BudgetExceeded(Exception):
    pass


class Journal:
    def __init__(self, path, maximum, identity):
        self.file = open(path, "xb", buffering=0)
        self.maximum, self.identity, self.bytes = maximum, identity, 0

    def write(self, row, terminal=False):
        payload = (json.dumps(dict(schema_version=1, **self.identity, **row),
                              separators=(",", ":"), ensure_ascii=True) + "\n").encode()
        if self.bytes + len(payload) + (0 if terminal else 2048) > self.maximum:
            raise BudgetExceeded()
        written = self.file.write(payload)
        if written != len(payload):
            raise OSError(errno.EIO, "short write")
        self.bytes += written


def identity(spec):
    return {k: spec[k] for k in ("collector_id", "sandbox_handle", "run_id", "task_id", "occurrence_id", "purpose")}


def process_state(pid):
    # comm may contain spaces or parentheses; starttime is field 22.
    fields = text(Path("/proc") / str(pid) / "stat").rsplit(")", 1)[1].split()
    return fields[0], int(fields[19])


def process_start(pid):
    return process_state(pid)[1]


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    with open(temporary, "x", encoding="ascii") as output:
        json.dump(value, output)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


def launch(spec):
    """Only the sampler is detached: SDK stream loss must not end observation."""
    os.umask(0o077)
    directory = Path(spec["directory"])
    directory.mkdir(mode=0o700)
    if os.fork():
        end = time.monotonic() + 10
        while not (directory / "ready.json").exists():
            if time.monotonic() >= end or (directory / "exit.json").exists():
                raise ValueError("sampler_not_ready")
            time.sleep(.05)
        ready = json.loads((directory / "ready.json").read_text())
        if (any(ready.get(k) != v for k, v in identity(spec).items()) or
                process_start(ready["pid"]) != ready["process_start_ticks"]):
            raise ValueError("sampler_identity_mismatch")
        return 0
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in range(3):
        os.dup2(null, fd)
    # fork retains the SDK wrapper's pipes, including CLOEXEC descriptors.
    for entry in os.listdir("/proc/self/fd"):
        fd = int(entry)
        if fd > 2:
            try:
                os.close(fd)
            except OSError:
                pass
    worker = os.fork()
    if worker == 0:
        code = 1
        try:
            code = run(dict(spec, control="file"))
        finally:
            os._exit(code)
    start = process_start(worker)
    end = time.monotonic_ns() + spec["max_duration_ns"] + 5_000_000_000
    timed_out = False
    while True:
        pid, status = os.waitpid(worker, os.WNOHANG)
        if pid:
            break
        if time.monotonic_ns() >= end:
            # This unreaped child cannot have its PID reused.
            os.kill(worker, signal.SIGKILL)
            _, status = os.waitpid(worker, 0)
            timed_out = True
            break
        time.sleep(.05)
    atomic_json(directory / "exit.json", dict(identity(spec), pid=worker,
                process_start_ticks=start, exit_code=os.waitstatus_to_exitcode(status), timed_out=timed_out,
                reaper_pid=os.getpid(), reaper_start_ticks=process_start(os.getpid())))
    os._exit(0)


def stop(spec):
    directory = Path(spec["directory"])
    ready = json.loads((directory / "ready.json").read_text())
    if any(ready.get(k) != v for k, v in identity(spec).items()):
        raise ValueError("sampler_identity_mismatch")
    # Atomic existence marker inside the sampler's exclusive root-owned directory.
    (directory / "stop").touch(mode=0o600, exist_ok=True)
    end = time.monotonic() + 20
    while not (directory / "exit.json").exists():
        if time.monotonic() >= end:
            raise ValueError("sampler_stop_timeout")
        time.sleep(.05)
    receipt = json.loads((directory / "exit.json").read_text())
    if any(receipt.get(k) != v for k, v in ready.items()):
        raise ValueError("sampler_exit_identity_mismatch")
    try:
        if process_start(ready["pid"]) == ready["process_start_ticks"]:
            raise ValueError("sampler_still_running")
    except FileNotFoundError:
        pass
    while True:
        try:
            state, start = process_state(receipt['reaper_pid'])
            if state == 'Z' or start != receipt['reaper_start_ticks']:
                break
        except FileNotFoundError:
            break
        if time.monotonic() >= end:
            raise ValueError("sampler_reaper_still_running")
        time.sleep(.01)
    print(json.dumps(receipt))
    return 0


def run(spec):
    os.umask(0o077)
    directory = Path(spec["directory"])
    directory.mkdir(mode=0o700, exist_ok=spec.get("control") == "file")
    journal = Journal(directory / "samples.jsonl", spec["max_bytes"], identity(spec))
    before, wall = time.monotonic_ns(), utc()
    after = time.monotonic_ns()
    anchor = (before + after) // 2
    interval = spec["interval_ns"]
    count = missed_total = 0
    previous = None
    status, reason, errors = "succeeded", "stop_requested", []
    selector = selectors.DefaultSelector()
    try:
        sampler = Sampler()
        journal.write(dict(kind="header", interval_ns=interval, max_bytes=spec["max_bytes"],
                           clock=dict(boot_id=sampler.boot_id, monotonic_anchor_ns=anchor, wall_anchor_utc=wall,
                                      anchor_before_ns=before, anchor_after_ns=after),
                           network_namespace=sampler.namespace, cgroup_owners=sampler.owners,
                           errors=sampler.errors, limitations=[
                               "collector cgroup is not yet verified as the exact Sandbox resource boundary",
                               "proc system fallback may include resources outside this Sandbox",
                               "network counters belong to the recorded namespace and interface, not a ToolCall",
                               "proc memory used is MemTotal minus MemAvailable",
                               "sampling misses sub-interval peaks; lifetime kernel peaks retain their own scope",
                               "collector CPU is cumulative process CPU; collection duration excludes journal writes"] ))
        atomic_json(directory / "ready.json", dict(identity(spec), pid=os.getpid(), process_start_ticks=process_start(os.getpid())))
        file_control = spec.get("control") == "file"
        if not file_control:
            selector.register(sys.stdin.fileno(), selectors.EVENT_READ)
        due = anchor
        stopping = False
        while True:
            now = time.monotonic_ns()
            if now - anchor >= spec["max_duration_ns"]:
                status, reason = "failed", "time_limit"
                errors.append("time_limit")
                stopping = True
            if file_control:
                stopping = stopping or (directory / "stop").exists()
                if not stopping and now < due:
                    time.sleep(min((due - now) / 1e9, .1))
                    continue
                events = []
            else:
                events = [] if stopping else selector.select(min(max(0, due - now), max(0, anchor + spec["max_duration_ns"] - now)) / 1e9)
            if events:
                content = os.read(sys.stdin.fileno(), 4096)
                if not content:
                    status, reason = "failed", "eof"
                    errors.append("unexpected_stdin_eof")
                    stopping = True
                elif content.strip() == b"stop":
                    stopping = True
                else:
                    status, reason = "failed", "invalid_stop_input"
                    errors.append("invalid_stop_input")
                    break
            started = time.monotonic_ns()
            missed = 0 if stopping else max(0, (started - due) // interval)
            scheduled = started if stopping else due + missed * interval
            rows = sampler.collect()
            ended = time.monotonic_ns()
            journal.write(dict(kind="sample", seq=count, scheduled_offset_ns=scheduled - anchor,
                               started_offset_ns=started - anchor, finished_offset_ns=ended - anchor,
                               observed_at_utc=utc(), actual_interval_ns=None if previous is None else started - previous,
                               missed_intervals=missed, collector_cpu_ns=time.process_time_ns(),
                               collector_lifetime_peak_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
                               final_sample=stopping, collection_duration_ns=ended - started, readings=rows))
            count += 1
            missed_total += missed
            previous, due = started, scheduled + interval
            if stopping:
                break
    except BudgetExceeded:
        status, reason = "failed", "byte_limit"
        errors.append("byte_limit")
    except (OSError, ValueError, UnicodeError) as error:
        status, reason = "failed", "read_or_write_error"
        errors.append(error_code(error))
    finally:
        selector.close()
        try:
            journal.write(dict(kind="terminal", sample_count=count, missed_intervals=missed_total,
                               bytes_before_terminal=journal.bytes, status=status, stop_reason=reason,
                               error_codes=errors, finished_offset_ns=time.monotonic_ns() - anchor,
                               collector_cpu_ns=time.process_time_ns()), terminal=True)
            os.fsync(journal.file.fileno())
        finally:
            journal.file.close()
    return 0 if status == "succeeded" else 1


if __name__ == "__main__":
    try:
        spec = json.loads(sys.argv[1])
        action = {"launch": launch, "stop": stop}.get(spec.get("action"), run)
        raise SystemExit(action(spec))
    except (OSError, ValueError, BudgetExceeded):
        # No paths, environment, or exception bodies in process output.
        raise SystemExit(1)
