"""Concrete, opt-in Linux tool captures; no workload execution except run_fio.

The owner polls captures and calls stop after its workload has quiesced. Each
directory belongs to one tool instance. Outputs are raw evidence, not analysis.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import socket
import stat
import subprocess
import threading
import time


TOOLS = ("vmstat", "iostat", "mpstat", "sar", "pidstat", "numastat",
         "dmesg", "strace", "bpftrace", "blktrace")


def process_identity(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return {"pid": int(pid), "start_ticks": int(fields[19]),
            "ppid": int(fields[1]), "pgrp": int(fields[2]),
            "session": int(fields[3]), "state": fields[0]}


def _group_members(pgid):
    result = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            identity = process_identity(int(entry.name))
            if (identity["pgrp"] == pgid and identity["session"] == pgid
                    and identity["state"] not in ("Z", "X")):
                result.append(identity)
        except (OSError, ValueError, IndexError):
            continue
    return result


def _ordinary_args(name, args):
    # Explicit options keep target selection, executable arguments and outputs
    # owned by this module; unknown options can be added when a caller needs them.
    flags, values = {
        "vmstat": ({"-a", "-n", "-w", "-t"}, {"-S"}),
        "iostat": ({"-c", "-d", "-x", "-m", "-k", "-t", "-y", "-z", "-h", "-N"}, set()),
        "mpstat": ({"-A", "-u"}, {"-P", "-I"}),
        "sar": ({"-A", "-B", "-b", "-d", "-H", "-p", "-R", "-S", "-u", "-v", "-W", "-w", "-y"},
                {"-n", "-P", "-I", "-m", "-r", "-q", "--dev", "--fs", "--iface", "--dec"}),
        "pidstat": ({"-u", "-r", "-d", "-w", "-t", "-h", "-l", "-v", "-I"}, {"-T"}),
        "numastat": ({"-c", "-m", "-n", "-v", "-z"}, {"-s"}),
        "dmesg": ({"--decode", "--kernel", "--userspace"}, {"--facility", "--level"}),
        "strace": ({"-f", "-ttt", "-T", "-yy", "-y", "-v", "-x", "-xx"}, {"-e", "-s"}),
        "bpftrace": ({"-v"}, set()),
        "blktrace": (set(), {"-a", "-A", "-b", "-n"}),
    }[name]
    if not isinstance(args, list) or any(not isinstance(a, str) or "\0" in a for a in args):
        raise ValueError("args must be a list of strings")
    index = 0
    while index < len(args):
        option, equal, value = args[index].partition("=")
        if option in flags and not equal:
            index += 1
            continue
        if option not in values:
            raise ValueError(f"{name} option is not supported: {option}")
        if not equal:
            index += 1
            if index >= len(args):
                raise ValueError(f"{option} needs a value")
            value = args[index]
        if not value or value.startswith("-"):
            raise ValueError(f"invalid value for {option}")
        if name == "strace" and option == "-e" and not value.startswith(
                ("trace=", "signal=", "read=", "write=", "abbrev=", "verbose=", "raw=", "decode-fds=")):
            raise ValueError("strace -e must select reporting, not fault injection")
        index += 1
    return list(args)


class ToolCapture:
    def __init__(self, spec, directory, target, limits):
        self.spec = dict(spec)
        self.directory = Path(directory).absolute()
        self.target = dict(target)
        self.limit = int(limits.get("max_file_bytes", 2147483648))
        self.name = self.spec.get("name", "")
        self.scope = self.spec.get("scope", "runtime" if self.name == "strace" else "guest")
        self.mode = self.spec.get("mode") or ("snapshot" if self.name in ("dmesg", "numastat") else "attach" if self.name == "strace" else "sample")
        self.process = None
        self.streams = []
        self.notify_socket = None
        self.started = self.sealed = False
        self.last_sample = self.last_identity = 0.0
        self.sample_number = 0
        self.state = {
            "name": self.name, "scope": self.scope, "mode": self.mode,
            "requested": self.spec,
            "status": "starting" if self.spec.get("enabled", True) else "disabled",
            "target": self.target, "argv": [], "invocations": [], "artifacts": {},
            "return_code": None, "termination_confirmed": True,
            "data_status": "not_observed", "ready_evidence": None, "native_ready": False,
            "forced_termination": False, "max_file_bytes": self.limit,
        }

    def _write(self, name, value):
        data = value.encode() if isinstance(value, str) else value
        if len(data) > self.limit:
            raise ValueError(f"{name} exceeds max_file_bytes")
        with open(self.directory / name, "xb") as stream:
            stream.write(data)
        os.chmod(self.directory / name, 0o600)

    def _target_current(self):
        try:
            current = process_identity(int(self.target["pid"]))
            return (current["start_ticks"] == int(self.target["start_ticks"])
                    and current["state"] not in ("Z", "X"))
        except (OSError, ValueError, KeyError, IndexError):
            return False

    def _ready(self, evidence):
        self.state["native_ready"] = True
        self.state.pop("readiness_error", None)
        if "ready_monotonic_ns" not in self.state:
            self.state.update(ready_monotonic_ns=time.monotonic_ns(), ready_evidence=evidence)

    def _launch(self, argv, output, error, env=None):
        self._close_streams()
        for name in (output, error):
            stream = open(self.directory / name, "xb")
            os.chmod(self.directory / name, 0o600)
            self.streams.append(stream)
        limit = self.limit
        child_env = dict(os.environ, LC_ALL="C", S_COLORS="never")
        child_env.pop("NOTIFY_SOCKET", None)
        if env:
            child_env.update(env)
        started = time.monotonic_ns()
        self.process = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=self.streams[0], stderr=self.streams[1],
            cwd=self.directory, env=child_env, start_new_session=True,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit)))
        identity = process_identity(self.process.pid)
        invocation = {"argv": argv, "pid": self.process.pid,
                      "start_ticks": identity["start_ticks"], "started_monotonic_ns": started,
                      "stdout": output, "stderr": error}
        self.state["invocations"].append(invocation)
        self.state.update(pid=self.process.pid, tool_starttime_ticks=identity["start_ticks"],
                          termination_confirmed=False)
        return invocation

    def _close_streams(self):
        for stream in self.streams:
            stream.close()
        self.streams = []

    def _terminate(self):
        if self.process is None:
            return True
        pgid = self.process.pid
        for sig, timeout in ((signal.SIGINT, 3), (signal.SIGTERM, 1), (signal.SIGKILL, 2)):
            members = _group_members(pgid)
            if not members:
                break
            if any(member["pid"] == self.target.get("pid") for member in members):
                self.state["error"] = "refused to signal group containing the workload target"
                return False
            if sig == signal.SIGKILL:
                self.state["forced_termination"] = True
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                pass
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                self.process.poll()
                if not _group_members(pgid):
                    break
                time.sleep(0.03)
        self.process.poll()
        remaining = _group_members(pgid)
        self.state["remaining_processes"] = remaining
        confirmed = not remaining and self.process.returncode is not None
        self.state["termination_confirmed"] = confirmed
        return confirmed

    def _finish_invocation(self):
        invocation = self.state["invocations"][-1]
        invocation.update(return_code=self.process.poll(), exited_monotonic_ns=time.monotonic_ns(),
                          termination_confirmed=self.state["termination_confirmed"])
        self._close_streams()
        return invocation

    def _run(self, argv, output, error, timeout=10):
        self._launch(argv, output, error)
        try:
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.state["timed_out"] = True
        self._terminate()
        result = self._finish_invocation()
        if not self.state["termination_confirmed"]:
            raise OSError("owned tool process group is still running")
        return result

    def _text(self, name, tail=False):
        try:
            with open(self.directory / name, "rb") as stream:
                if tail:
                    stream.seek(max(0, os.fstat(stream.fileno()).st_size - 131072))
                return stream.read(131072).decode("utf-8", "replace")
        except OSError:
            return ""

    def _failure(self, message, text=""):
        unsupported = ("permission denied", "operation not permitted", "function not implemented",
                       "not supported", "no such file or directory", "cannot open /proc",
                       "failed to create map", "couldn't create the named map")
        self.state.update(status="unsupported" if any(x in text.lower() for x in unsupported) else "failed",
                          error=message)

    def _devices(self):
        devices = []
        for path in sorted(Path("/sys/class/block").glob("*")):
            try:
                devices.append({"name": path.name, "major_minor": (path / "dev").read_text().strip(),
                                "sysfs": str(path.resolve())})
            except OSError:
                continue
        self._write("devices.json", json.dumps(devices, sort_keys=True))
        return devices

    def _argv(self):
        args = _ordinary_args(self.name, self.spec.get("args", []))
        interval = self.spec.get("interval_seconds", 1)
        if not isinstance(interval, int) or isinstance(interval, bool) or interval < 1:
            raise ValueError("interval_seconds must be a positive integer")
        self.interval = interval
        self.state["interval_seconds"] = interval
        if self.scope not in ("guest", "runtime"):
            raise ValueError("scope must be guest or runtime")
        if self.name in ("vmstat", "iostat", "mpstat", "sar", "dmesg", "blktrace") and self.scope != "guest":
            raise ValueError(f"{self.name} requires guest scope")
        if self.scope == "runtime" and not self._target_current():
            raise ValueError("target PID birth identity is missing or no longer matches")
        pid = str(self.target.get("pid", ""))
        executable = shutil.which(self.name)
        if not executable:
            raise FileNotFoundError(f"{self.name} executable is unavailable")
        self.executable = executable
        self.state["coverage"] = "guest global, includes unrelated processes and collectors"
        if self.scope == "runtime":
            self.state["coverage"] = "selected runtime PID; descendants are not implied"
        if self.name == "vmstat":
            self.state["first_report"] = "cumulative since boot; excluded from interval readiness"
            return [executable, "-w", "-t", *args, str(interval)]
        if self.name == "iostat":
            devices = self._devices()
            if not devices:
                raise FileNotFoundError("no guest-visible block devices")
            device = self.spec.get("device")
            if device and Path(device).name not in {entry["name"] for entry in devices}:
                raise ValueError("iostat device is not a guest-visible block device")
            self.state["first_report"] = "initial cumulative report suppressed with -y"
            return [executable, "-x", "-t", "-y", *args, *([device] if device else []), str(interval)]
        if self.name == "mpstat":
            self.state["cpu_online"] = Path("/sys/devices/system/cpu/online").read_text().strip()
            return [executable, "-P", "ALL", *args, str(interval)]
        if self.name == "sar":
            return [executable, *(args or ["-A"]), "-o", str(self.directory / "sar.data"), str(interval)]
        if self.name == "pidstat":
            self.state["coverage"] += "; short-lived tasks may be missed; identities are poll snapshots"
            return [executable, "-u", "-r", "-d", "-w", "-t", *args,
                    "-p", pid if self.scope == "runtime" else "ALL", str(interval)]
        if self.name == "numastat":
            if self.mode not in ("snapshot", "periodic"):
                raise ValueError("numastat mode must be snapshot or periodic")
            self.state["numa_nodes"] = [p.name for p in sorted(Path("/sys/devices/system/node").glob("node[0-9]*"))]
            return [executable, *args, *(["-p", pid] if self.scope == "runtime" else ["-m"])]
        if self.name == "dmesg":
            if self.mode not in ("snapshot", "follow"):
                raise ValueError("dmesg mode must be snapshot or follow")
            self.state["ring_buffer_coverage"] = "overwritten historical messages cannot be recovered"
            self.state["kernel_timestamp_format"] = "default seconds since boot"
            return [executable, "--color=never", "--nopager", *args]
        if self.name == "strace":
            if self.scope != "runtime" or self.mode != "attach":
                raise ValueError("strace supports runtime attach mode only")
            self.state["coverage"] = "attaches to the existing target, follows threads and future descendants; exec timing requires the owner's launch-gate evidence"
            return [executable, "-f", "-ttt", "-T", "-yy", *args,
                    "-p", pid, "-o", str(self.directory / "strace.log")]
        if self.name == "bpftrace":
            script = self.spec.get("script")
            if not isinstance(script, str) or not script.strip():
                raise ValueError("bpftrace requires explicit script text")
            self._write("script.bt", script)
            self.state["script_sha256"] = hashlib.sha256(script.encode()).hexdigest()
            self.state["coverage"] = "defined by the supplied script; -p restricts uprobes/USDT and lifetime, not all kernel probes"
            self.state["script_contract"] = "operator-supplied script, native safe mode; fixed stdout/stderr do not sandbox script semantics"
            script_args = [pid] if self.scope == "runtime" else []
            self.state["script_arguments"] = script_args
            return [executable, "-B", "line", *args,
                    *(["-p", pid] if self.scope == "runtime" else []), str(self.directory / "script.bt"), *script_args]
        device = self.spec.get("device")
        if not isinstance(device, str) or not Path(device).is_absolute():
            raise ValueError("blktrace requires an explicit resolved block device")
        device_stat = os.stat(device)
        if not stat.S_ISBLK(device_stat.st_mode):
            raise ValueError("blktrace device must be a block device")
        self.state["device"] = {"path": str(Path(device).resolve()),
                                "major": os.major(device_stat.st_rdev), "minor": os.minor(device_stat.st_rdev)}
        self._devices()
        return [executable, "-d", device, *args, "-o", "trace", "-D", str(self.directory)]

    def _snapshot(self, label):
        if self.scope == "runtime" and not self._target_current():
            self.state["end_snapshot_status"] = "target_exited"
            return
        invocation = self._run(self.state["argv"], f"{label}.stdout.txt", f"{label}.stderr.txt")
        self.state["return_code"] = invocation["return_code"]
        if invocation["return_code"] != 0:
            self._failure(f"{self.name} snapshot exited with {invocation['return_code']}",
                          self._text(f"{label}.stderr.txt"))
        else:
            content = self._text(f"{label}.stdout.txt")
            if self.name == "numastat" and not re.search(r"Node\s+\d+", content):
                self.state.update(status="partial", error="numastat exited without a native node table")
            else:
                self._ready("native snapshot command exited successfully")
                self.state.update(data_status="snapshot_complete" if self.state["data_status"] == "not_observed" else self.state["data_status"], first_data_monotonic_ns=self.state.get(
                    "first_data_monotonic_ns", time.monotonic_ns()))
        self.process = None
        self.last_sample = time.monotonic()

    def start(self):
        if self.started or self.state["status"] == "disabled":
            return dict(self.state)
        self.started = True
        try:
            if self.limit < 1:
                raise ValueError("max_file_bytes must be positive")
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._write(".capture-started", b"")
            self.state.update(start_requested_monotonic_ns=time.monotonic_ns(),
                              start_requested_unix_ns=time.time_ns(), collector_pid=os.getpid(),
                              collector_starttime_ticks=process_identity(os.getpid())["start_ticks"],
                              boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                              clock_ticks_per_second=os.sysconf("SC_CLK_TCK"))
            if self.name not in TOOLS:
                raise FileNotFoundError("fio is an explicit workload; call run_fio" if self.name == "fio" else f"unsupported tool: {self.name}")
            self.state["argv"] = self._argv()
            version_flag = "--version" if self.name in ("dmesg", "strace", "bpftrace") else "-V"
            version = self._run([self.executable, version_flag], "version.stdout.txt", "version.stderr.txt", 3)
            self.state["version"] = {"return_code": version["return_code"],
                                     "text": (self._text("version.stdout.txt") + self._text("version.stderr.txt")).strip()}
            self.process = None
            self.state["status"] = "running"
            if self.name in ("numastat", "dmesg"):
                self._snapshot("start")
                if self.state["status"] != "running" or self.mode != "follow":
                    return dict(self.state)
            argv = self.state["argv"]
            env = None
            if self.name == "dmesg":
                argv = [*argv, "--follow"]
                self.state["follow_argv"] = argv
                self.state["follow_replays_ring_buffer"] = True
                # The initial snapshot does not prove the following stream is ready.
                self.state.pop("ready_monotonic_ns", None)
                self.state["ready_evidence"] = None
                self.state["native_ready"] = False
            if self.name == "bpftrace":
                address = f"aries-profile-{os.getpid()}-{time.monotonic_ns()}"
                self.notify_socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                self.notify_socket.bind("\0" + address)
                self.notify_socket.setblocking(False)
                # 0.20 predates sd_notify; its native test barrier is emitted
                # after both probe-attachment loops, immediately before polling.
                env = {"NOTIFY_SOCKET": "@" + address, "__BPFTRACE_NOTIFY_PROBES_ATTACHED": "1"}
                self.state["readiness_environment"] = env
            self._launch(argv, "stdout.txt", "stderr.txt", env)
            self.state["started_monotonic_ns"] = time.monotonic_ns()
            if self.scope == "runtime" and not self._target_current():
                self.state["target_exited_during_start"] = True
            return self.poll()
        except FileNotFoundError as exc:
            self.state.update(status="unsupported", error=str(exc))
        except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError) as exc:
            self.state.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        self._terminate()
        self._close_streams()
        return dict(self.state)

    def _identity_snapshot(self):
        if time.monotonic() - self.last_identity < self.interval:
            return
        self.last_identity = time.monotonic()
        pids = [self.target["pid"]] if self.scope == "runtime" else [int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit()]
        records = []
        for pid in pids:
            try:
                record = process_identity(pid)
                record["tids"] = [process_identity(int(p.name)) for p in Path(f"/proc/{pid}/task").iterdir()]
                records.append(record)
            except (OSError, ValueError, IndexError):
                continue
        line = json.dumps({"monotonic_ns": time.monotonic_ns(), "processes": records}, sort_keys=True) + "\n"
        path = self.directory / "pid-identities.jsonl"
        if (path.stat().st_size if path.exists() else 0) + len(line.encode()) > self.limit:
            self.state["truncated"] = True
            return
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(line)

    def _observe_strace_attachment(self):
        if not self._target_current():
            self.state["readiness_error"] = "strace target PID birth identity is not current"
            return
        tasks = Path(f"/proc/{self.target['pid']}/task")
        try:
            tids = sorted(int(path.name) for path in tasks.iterdir() if path.name.isdigit())
            attached = []
            for tid in tids:
                status = (tasks / str(tid) / "status").read_text()
                if re.search(rf"^TracerPid:\s+{self.process.pid}$", status, re.M):
                    attached.append(tid)
            # Permission errors and thread-set changes cannot count as attached.
            # A launch gate keeps the pre-exec target stable while this is checked.
            current = sorted(int(path.name) for path in tasks.iterdir() if path.name.isdigit())
        except OSError as exc:
            self.state["readiness_error"] = f"strace attachment inspection: {type(exc).__name__} (errno={exc.errno})"
            return
        if int(self.target["pid"]) in tids and attached == tids == current and self._target_current():
            self.state["attached_tids"] = attached
            self._ready("TracerPid identifies this strace process for every current target thread; PID birth identity rechecked")

    def _observe_data(self):
        text = self._text("stdout.txt", tail=True)
        if self.name == "strace":
            self._observe_strace_attachment()
            if re.search(r"\d+\.\d+\s+\w+\(", self._text("strace.log", tail=True)):
                self.state["data_status"] = "syscalls_observed"
        elif self.name == "bpftrace":
            if "__BPFTRACE_NOTIFY_PROBES_ATTACHED" in self._text("stderr.txt").splitlines():
                self._ready("bpftrace native __BPFTRACE_NOTIFY_PROBES_ATTACHED barrier")
                self.state["data_status"] = "probes_attached_event_count_unknown"
            try:
                while True:
                    notice = self.notify_socket.recv(4096)
                    if b"READY=1" in notice.splitlines():
                        self._ready("bpftrace native sd_notify READY=1 after probe attachment")
                        self.state["data_status"] = "probes_attached_event_count_unknown"
            except BlockingIOError:
                pass
        elif self.name == "blktrace":
            if any(p.stat().st_size >= 48 for p in self.directory.glob("trace.blktrace.*")):
                self._ready("native block trace record bytes observed; decode checked at stop")
                self.state["data_status"] = "trace_bytes_observed"
        elif self.name == "dmesg":
            try:
                if any(os.readlink(p) in ("/dev/kmsg", "/proc/kmsg")
                       for p in Path(f"/proc/{self.process.pid}/fd").iterdir()):
                    self._ready("dmesg follow has opened the kernel message stream")
                    self.state["data_status"] = "follow_open_event_count_unknown"
            except OSError:
                pass
            if re.search(r"^\s*\[\s*\d+\.\d+\]", text, re.M):
                self._ready("follow stream contains a kernel timestamped message")
                self.state["data_status"] = "messages_observed"
        else:
            if self.name == "vmstat":
                rows = re.findall(r"^[ \t]*\d+(?:[ \t]+\d+){10,}", text, re.M)
                observed = len(rows) >= 2
            elif self.name == "iostat":
                observed = bool(re.search(r"^\S+[ \t]+\d+\.\d+(?:[ \t]+\d+\.\d+){2,}", text, re.M))
            else:
                observed = bool(re.search(r"^\d\d:\d\d:\d\d[ \t]+(?:AM[ \t]+|PM[ \t]+)?(?:\S+[ \t]+)+\d+\.\d+", text, re.M))
            if observed:
                self.state["data_status"] = "interval_report_observed"
                ready = True
                if self.name == "pidstat" and self.scope == "runtime":
                    ready = self._target_current()
                    if ready:
                        try:
                            with Path(f"/proc/{self.target['pid']}/io").open("rb") as stream:
                                stream.read(1)
                            self.state["runtime_io_counters_readable"] = True
                            ready = self._target_current()
                        except OSError as exc:
                            ready = False
                            if self._target_current():
                                self.state["runtime_io_counters_readable"] = False
                                self.state["readiness_error"] = f"pidstat runtime IO counters unreadable: {type(exc).__name__} (errno={exc.errno})"
                if ready:
                    self._ready("native interval report observed")
        if self.state["data_status"] not in ("not_observed", "snapshot_complete"):
            self.state.setdefault("first_data_monotonic_ns", time.monotonic_ns())

    def poll(self):
        if self.sealed or self.state["status"] != "running":
            return dict(self.state)
        try:
            if self.name == "numastat" and self.mode == "periodic" and time.monotonic() - self.last_sample >= self.interval:
                self.sample_number += 1
                self._snapshot(f"sample-{self.sample_number:06d}")
            if self.name == "pidstat":
                self._identity_snapshot()
            oversized = [p.name for p in self.directory.iterdir() if p.is_file() and p.stat().st_size >= self.limit]
            if oversized or self.state.get("truncated"):
                self.state.update(truncated=True, error="tool output reached max_file_bytes", status="partial", limited_files=oversized)
                return self.stop("file_limit")
            if self.process is not None:
                self._observe_data()
                code = self.process.poll()
                if code is not None:
                    self.state.update(return_code=code, natural_exit=True,
                                      exited_monotonic_ns=time.monotonic_ns())
                    self._terminate()
                    self._finish_invocation()
                    if code == 0:
                        # Script-selected termination and target exit are expected;
                        # endless sampling tools exiting early lose the remaining window.
                        expected = self.name == "bpftrace" or (self.scope == "runtime" and not self._target_current())
                        self.state["status"] = "completed" if expected else "partial"
                        if not expected:
                            self.state["error"] = "collector exited before owner stop while its scope remained active"
                    else:
                        self._failure(f"{self.name} exited with {code}", self._text("stderr.txt"))
                        if code in (-signal.SIGXFSZ, 128 + signal.SIGXFSZ):
                            self.state.update(status="partial", truncated=True)
            return dict(self.state)
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
            self.state.update(status="partial", error=f"poll: {type(exc).__name__}: {exc}")
            return self.stop("poll_failed")

    def _decode(self):
        if self.name == "sar" and (self.directory / "sar.data").exists():
            argv = [self.executable, "-A", "-f", str(self.directory / "sar.data")]
            self.state["decode_version"] = self.state.get("version")
        elif self.name == "blktrace" and list(self.directory.glob("trace.blktrace.*")):
            decoder = shutil.which("blkparse")
            if not decoder:
                self.state.update(decode_status="unsupported", status="partial", error="blkparse is unavailable")
                return
            version = self._run([decoder, "-V"], "decode-version.stdout.txt", "decode-version.stderr.txt", 3)
            self.state["decode_version"] = {"return_code": version["return_code"], "text": (
                self._text("decode-version.stdout.txt") + self._text("decode-version.stderr.txt")).strip()}
            argv = [decoder, "-i", str(self.directory / "trace")]
        else:
            return
        result = self._run(argv, "decoded.txt", "decode.stderr.txt", timeout=10)
        self.state.update(decode_status="completed" if result["return_code"] == 0 else "failed",
                          decode_return_code=result["return_code"])
        if result["return_code"] != 0:
            self.state.update(status="partial", error="native artifact decode failed")

    def stop(self, reason="owner_requested"):
        if self.sealed or self.state["status"] == "disabled":
            return dict(self.state)
        was_running = self.state["status"] == "running"
        self.state.update(stop_requested_monotonic_ns=time.monotonic_ns(), stop_reason=reason)
        try:
            if self.process is not None:
                if self.name in TOOLS and was_running:
                    self._observe_data()
                self._terminate()
                if self.name in TOOLS and was_running:
                    self._observe_data()
                result = self._finish_invocation()
                self.state["return_code"] = result["return_code"]
                if self.state["termination_confirmed"]:
                    self.process = None
            self.state["stopped_monotonic_ns"] = time.monotonic_ns()
            if was_running:
                self.state["status"] = "completed"
                code = self.state["return_code"]
                if code not in (None, 0, -signal.SIGINT, 128 + signal.SIGINT):
                    self._failure(f"{self.name} exited with {code}", self._text("stderr.txt"))
                if code in (-signal.SIGXFSZ, 128 + signal.SIGXFSZ):
                    self.state.update(status="partial", truncated=True)
            if self.started and was_running and self.state["termination_confirmed"] and self.name in ("numastat", "dmesg"):
                self._snapshot("end")
            if self.started and self.state["termination_confirmed"] and self.state["status"] in ("completed", "partial"):
                self._decode()
            if self.state.get("forced_termination") or not self.state["termination_confirmed"]:
                self.state.update(status="partial", error="tool process group did not stop gracefully")
            if self.name in ("vmstat", "iostat", "mpstat", "sar", "pidstat") and self.state["data_status"] == "not_observed" and self.state["status"] == "completed":
                self.state.update(status="partial", data_status="no_interval_report", error="no completed sampling interval observed")
            if self.name in ("vmstat", "iostat", "mpstat", "sar", "pidstat") and not self.state["native_ready"] and self.state["status"] == "completed":
                self.state.update(status="partial", error=self.state.get("readiness_error", "native interval readiness was not observed"))
            if self.name == "pidstat" and self.state.get("runtime_io_counters_readable") is False and self.state["status"] == "completed":
                self.state.update(status="partial", error=self.state.get("readiness_error", "pidstat runtime IO counters unavailable"))
            if self.name in ("strace", "bpftrace", "blktrace") and not self.state.get("ready_evidence") and self.state["status"] == "completed":
                self.state.update(status="partial", error="native attachment or event readiness was not observed")
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
            self.state.update(status="partial", error=f"stop: {type(exc).__name__}: {exc}")
            self._terminate()
        finally:
            self._close_streams()
            if self.notify_socket is not None:
                self.notify_socket.close()
                self.notify_socket = None
            self.state["artifacts"] = {}
            if self.directory.exists():
                for path in sorted(self.directory.iterdir()):
                    if not path.is_file() or path.name.startswith("."):
                        continue
                    try:
                        digest = hashlib.sha256()
                        with open(path, "rb") as stream:
                            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                digest.update(chunk)
                        self.state["artifacts"][path.name] = {"bytes": path.stat().st_size, "sha256": digest.hexdigest()}
                    except OSError as exc:
                        self.state.setdefault("artifact_errors", {})[path.name] = str(exc)
                        self.state["status"] = "partial"
                limited = [name for name, record in self.state["artifacts"].items() if record["bytes"] >= self.limit]
                if limited:
                    self.state.update(truncated=True, limited_files=limited,
                                      status="failed" if self.name == "fio" else "partial",
                                      error="tool output reached max_file_bytes")
            self.state["sealed_monotonic_ns"] = time.monotonic_ns()
            self.sealed = True
        return dict(self.state)


def run_fio(spec, directory, limits):
    """Run one explicitly selected fio workload synchronously, preserving JSON.

    Only argv job options are accepted: no default job, jobfile, command hook,
    daemon, or secondary log output. The caller chooses every workload parameter.
    KeyboardInterrupt cancels only fio's own process group.
    """
    capture = ToolCapture(dict(spec, name="fio", scope="guest"), directory, {}, limits)
    if not spec.get("enabled", True):
        capture.state["status"] = "disabled"
        return capture.state
    handlers = {}

    def cancelled(signum, frame):
        capture.state.update(status="failed", error="fio workload cancelled", cancelled=True, cancel_signal=signum)

    try:
        args = spec.get("args", [])
        if not isinstance(args, list) or not args:
            raise ValueError("fio requires explicit job arguments")
        prohibited = {"output", "output-format", "append-terse", "eta", "eta-newline", "status-interval",
                      "client", "server", "daemonize", "remote-config", "trigger", "trigger-file",
                      "trigger-remote", "trigger-timeout", "exec_prerun", "exec_postrun", "aux-path",
                      "write_iolog", "read_iolog", "merge_blktrace_file", "replay_redirect",
                      "write_bw_log", "write_lat_log", "write_iops_log", "write_hist_log", "program"}
        for arg in args:
            if not isinstance(arg, str) or "\0" in arg or not arg.startswith("--") or "=" not in arg:
                raise ValueError("fio args must be explicit --job-option=value entries")
            option = arg[2:].partition("=")[0]
            if option in prohibited or option.startswith(("exec_", "trigger")) or arg == "--ioengine=exec":
                raise ValueError(f"fio option is owned by the collector or executes another command: {option}")
        if sum(arg.startswith("--name=") for arg in args) != 1:
            raise ValueError("fio requires exactly one explicit --name job")
        destinations = [arg.partition("=")[2] for arg in args if arg.startswith(("--filename=", "--directory="))]
        if not destinations:
            raise ValueError("fio requires explicit --filename or --directory outside its output directory")
        for destination in destinations:
            for path in destination.split(":"):
                resolved = Path(path).resolve()
                if not Path(path).is_absolute() or resolved == capture.directory or capture.directory in resolved.parents:
                    raise ValueError("fio workload paths must be absolute and outside its output directory")
        capture.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        capture._write(".capture-started", b"")
        capture.started = True
        capture.state.update(start_requested_monotonic_ns=time.monotonic_ns(), start_requested_unix_ns=time.time_ns(),
                             collector_pid=os.getpid(), collector_starttime_ticks=process_identity(os.getpid())["start_ticks"],
                             workload=True, coverage="only explicitly configured fio jobs")
        executable = shutil.which("fio")
        if not executable:
            capture.state.update(status="unsupported", error="fio executable is unavailable")
            return capture.stop("workload_unavailable")
        version = capture._run([executable, "--version"], "version.stdout.txt", "version.stderr.txt", 3)
        capture.state["version"] = {"return_code": version["return_code"], "text": capture._text("version.stdout.txt").strip()}
        capture._write("job-args.json", json.dumps(args))
        argv = [executable, *args, "--output-format=json", "--output=" + str(capture.directory / "fio.json")]
        capture.state.update(argv=argv, status="running")
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                handlers[sig] = signal.signal(sig, cancelled)
        capture._launch(argv, "stdout.txt", "stderr.txt")
        while capture.process.poll() is None and not capture.state.get("cancelled"):
            if any(p.stat().st_size >= capture.limit for p in capture.directory.iterdir() if p.is_file()):
                capture.state.update(status="failed", truncated=True, error="fio output exceeded max_file_bytes")
                break
            time.sleep(0.1)
        capture._terminate()
        result = capture._finish_invocation()
        capture.state["return_code"] = result["return_code"]
        if capture.state["status"] == "running":
            capture.state["status"] = "completed" if result["return_code"] == 0 else "failed"
            if result["return_code"] != 0:
                capture.state["error"] = f"fio workload exited with {result['return_code']}"
        if capture.state["status"] == "completed":
            with open(capture.directory / "fio.json", encoding="utf-8") as stream:
                report = json.load(stream)
            if (not isinstance(report, dict) or not isinstance(report.get("jobs"), list)
                    or not report["jobs"] or any(not isinstance(job, dict) or job.get("error", 0) for job in report["jobs"])):
                capture.state.update(status="failed", error="fio JSON has no successful jobs")
            else:
                capture.state["data_status"] = "native_json_valid"
    except KeyboardInterrupt:
        capture.state.update(status="failed", error="fio workload cancelled", cancelled=True)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        capture.state.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    try:
        return capture.stop("workload_finished")
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
