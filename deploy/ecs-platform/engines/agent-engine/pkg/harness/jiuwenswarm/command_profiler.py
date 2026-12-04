"""Opt-in runtime profiling; runs as a separate root-owned guest process.

No waitpid, output consumption, or workload signalling. An optional separate
same-PID launch gate lets the owner attach before native exec.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import resource
import select
import signal
import stat
import subprocess
import sys
import threading
import time


INDEX = "profile-index.json"
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024
ACTIVE = ("starting", "collecting", "stopping")


def artifact_index(directory):
    artifacts = {}
    for path in sorted(Path(directory).rglob("*")):
        if not path.is_file() or path.is_symlink() or path.name.endswith(".tmp") or path.name in (
                INDEX, "collector.py", "command_profiler.py", "profiling_tools.py", "profiling_launch.py", "launcher.py", "config.json") or "__pycache__" in path.parts:
            continue
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        artifacts[path.relative_to(directory).as_posix()] = {"bytes": path.stat().st_size,
                                                            "sha256": digest.hexdigest()}
    return artifacts


def capture_environment():
    return {"kernel": platform.release(), "architecture": platform.machine(),
            "system": platform.system(), "python_version": platform.python_version(),
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "clock_ticks_per_second": os.sysconf("SC_CLK_TCK"),
            "boottime_before_ns": time.clock_gettime_ns(time.CLOCK_BOOTTIME),
            "realtime_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns(),
            "boottime_after_ns": time.clock_gettime_ns(time.CLOCK_BOOTTIME)}


def limit_files(maximum):
    resource.setrlimit(resource.RLIMIT_FSIZE, (maximum, maximum))


def load_config(path):
    value = json.loads(Path(path).read_text()) if path else {}
    if not isinstance(value, dict):
        raise ValueError("profiling config must be an object")
    maximum = value.get("max_file_bytes", 0)
    if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum < 0:
        raise ValueError("max_file_bytes must be a positive integer (0 selects the 2 GiB default)")
    maximum = maximum or DEFAULT_MAX_FILE_BYTES
    value["max_file_bytes"] = maximum
    if value.get("tools") is not None:
        if not isinstance(value["tools"], list) or any(not isinstance(item, dict) for item in value["tools"]):
            raise ValueError("tools must be a list of tool objects")
    return value


def tools_module():
    # The launcher uses -I; import only the module staged beside this trusted script.
    directory = str(Path(__file__).resolve().parent)
    if directory not in sys.path:
        sys.path.insert(0, directory)
    import profiling_tools
    return profiling_tools


def write_readme(directory, startup=False):
    window = ("The owner attaches to a waiting same-PID launch gate before requesting native exec.\n"
              "Inspect per-tool initialization_covered and readiness evidence; launch alone is not readiness.\n"
              "exec_requested is a pre-exec timestamp, not the exact exec syscall time; command-line change confirms continuation.\n"
              "Guest creation before first executable access is excluded. Interval tools retain their sampling resolution.\n"
              if startup else "The owner attaches after runtime ready. Initialization and pre-exec are not covered.\n")
    (Path(directory) / "README.txt").write_text(
        "ARIES runtime profiling capture\n"
        + window +
        "Guest scope includes unrelated services and the collector. Runtime scope follows each tool's stated limits.\n"
        "profile-index.json records tool status, clocks, PID birth identities, stop evidence and SHA-256 artifacts.\n"
        "Collector exit and tool exits are independently confirmed; partial is an observation failure, not a workload result.\n"
        "Raw files and native guest decodes are supplied for offline analysis; no flamegraph or attribution is generated.\n"
        "perf.data retains native events; perf.script resolves symbols in the measured guest before deletion.\n"
        "symbols/ retains observed maps and available perf-PID.map files, not executable/library copies.\n"
        "Short-lived or later-loaded dynamic symbols can be missing; inspect symbol_capture and native decode errors.\n"
        "lost_samples=null means loss was not quantified, not zero. Output shares the observed filesystem unless proved otherwise.\n"
        "max_file_bytes is a hard per-file tool limit; reaching it marks partial. Multi-file captures can exceed it in total.\n"
        "The index excludes itself and mutable nested indexes from hashing. Archive the entire directory including this file.\n",
        encoding="utf-8")


def process_start_ticks(pid):
    # comm can contain spaces and parentheses; stat field 22 follows its last ')'.
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])


def process_running(pid, start_ticks):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[19]) == start_ticks and fields[0] not in ("Z", "X")
    except (FileNotFoundError, ProcessLookupError):
        return False


def read_index(directory):
    try:
        return json.loads((Path(directory) / INDEX).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def stop_io_error(state, operation, error):
    message = operation + ": " + type(error).__name__ + ": " + str(error)
    if message not in state.setdefault("stop_errors", []):
        state["stop_errors"].append(message)
    state["persistence_error"] = message
    if state["status"] != "unavailable":
        state["status"] = "partial"


def checkpoint_on_stop(capture):
    try:
        capture.checkpoint()
    except OSError as exc:
        # Disk failure must not become a prerequisite for stopping owned processes.
        stop_io_error(capture.state, "checkpoint", exc)


class CommandProfiler:
    def __init__(self, output_dir, binding, target_pid, placement="external",
                 enabled=False, frequency_hz=99, call_graph="fp", perf_binary="perf",
                 expected_start_ticks=None, spec=None, max_file_bytes=DEFAULT_MAX_FILE_BYTES):
        self.directory = Path(output_dir)
        self.enabled = enabled
        self.perf_binary = perf_binary
        self.process = None
        self.control = self.ack = None
        self.log = None
        self.expected_start_ticks = expected_start_ticks
        self.spec = spec or {"name": "perf"}
        self.max_file_bytes = max_file_bytes
        self.observed_processes = {}
        self.finished = False
        self.write_index = True
        self.state = {
            "schema_version": 1, "status": "disabled" if not enabled else "starting",
            "binding": binding, "placement": placement,
            "target_role": "harness" if placement == "embedded" or binding.get("execution_domain") == "ecs" else "worker",
            "target_pid": target_pid, "clockid": "monotonic", "event": "cpu-clock",
            "frequency_hz": frequency_hz, "call_graph": call_graph,
            "forced_termination": False, "loss_status": "pending_offline_decode",
            "lost_samples": None, "perf_returncode": None,
            "collector_stopped": False, "perf_stopped": True,
            "name": "perf", "mode": self.spec.get("mode", "record"),
            "scope": self.spec.get("scope", "runtime"), "max_file_bytes": max_file_bytes,
            "capture_window": "runtime_ready_attach_to_owner_stop_or_observed_target_exit",
            "initialization_covered": False, "termination_confirmed": True,
            "native_ready": False,
            "symbol_capture": "observed_process_maps_and_available_perf_maps_only",
            "descendant_coverage": "kernel inheritance after attach; existing descendant PIDs are identity evidence, not attached",
        }

    def checkpoint(self):
        if not self.write_index:
            return
        temporary = self.directory / (INDEX + ".tmp")
        with open(temporary, "w", encoding="utf-8") as stream:
            os.chmod(temporary, 0o600)
            json.dump(self.state, stream, sort_keys=True)
        os.replace(temporary, self.directory / INDEX)

    def control_command(self, command, timeout=10):
        os.write(self.control, (command + "\n").encode())
        end = time.monotonic() + timeout
        data = b""
        while time.monotonic() < end:
            ready, _, _ = select.select([self.ack], [], [], max(0, min(0.1, end - time.monotonic())))
            if ready:
                chunk = os.read(self.ack, 128)
                if not chunk:
                    raise RuntimeError("perf control acknowledgement closed")
                data += chunk
                if b"\n" in data:
                    if data not in (b"ack\n", b"ack\n\x00"):
                        raise RuntimeError("unexpected perf control acknowledgement " + repr(data))
                    return
            if self.process.poll() is not None:
                raise RuntimeError("perf exited before control acknowledgement")
        raise TimeoutError("perf control acknowledgement timeout")

    def observe_processes(self):
        """Preserve birth identities; polling supplements, never replaces, kernel events."""
        root = self.state["target_pid"]
        if not self.observed_processes and "target_starttime_ticks" in self.state:
            self.observed_processes[root] = self.state["target_starttime_ticks"]
            for tid in self.state.get("attached_tids", []):
                try:
                    self.observed_processes[tid] = process_start_ticks(tid)
                except FileNotFoundError:
                    pass
        candidates = {}
        for path in Path("/proc").iterdir():
            if not path.name.isdigit():
                continue
            try:
                fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
                candidates[int(path.name)] = (int(fields[1]), int(fields[19]), fields[0])
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        active = {pid for pid, birth in self.observed_processes.items() if process_running(pid, birth)}
        while True:
            children = {pid: birth for pid, (parent, birth, state) in candidates.items()
                        if parent in active and pid not in active and state not in ("Z", "X")}
            if not children:
                break
            self.observed_processes.update(children)
            active.update(children)
        self.state["observed_processes"] = [{"pid": pid, "start_ticks": birth}
                                             for pid, birth in sorted(self.observed_processes.items())]
        self.state["observed_live_pids"] = sorted(active)
        self.state["process_observation_monotonic_ns"] = time.monotonic_ns()
        symbols = self.directory / "symbols"
        symbols.mkdir(exist_ok=True, mode=0o700)
        for pid in active:
            birth = self.observed_processes[pid]
            for source, name in ((Path(f"/proc/{pid}/maps"), f"{pid}-{birth}.maps"),
                                 (Path(f"/tmp/perf-{pid}.map"), f"perf-{pid}.map")):
                try:
                    if source.stat().st_size > self.max_file_bytes:
                        self.state["symbol_capture_error"] = "symbol file exceeds max_file_bytes"
                        continue
                    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                        content = stream.read(self.max_file_bytes + 1)
                    if len(content) > self.max_file_bytes:
                        self.state["symbol_capture_error"] = "symbol file exceeds max_file_bytes"
                        continue
                    destination = symbols / name
                    if not destination.exists() or destination.read_bytes() != content:
                        destination.write_bytes(content)
                except OSError:
                    pass
        return active

    def command(self, descriptors):
        if self.state["scope"] not in ("runtime", "guest") or self.state["mode"] not in ("record", "stat"):
            raise ValueError("perf supports record/stat and runtime/guest scope")
        args = self.spec.get("args", [])
        if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
            raise ValueError("perf args must be strings")
        # Explicit options prevent perf's positional workload syntax from executing commands.
        valued = {"-e", "--event", "-F", "--freq", "-c", "--count", "--call-graph", "-m", "--mmap-pages",
                  "-I", "--interval-print", "-x", "--field-separator"}
        flags = {"-g", "--sample-cpu", "--all-user", "--all-kernel", "--strict-freq", "--sample-identifier",
                 "--no-buffering", "--no-aggr", "--json-output", "--metric-only", "-d", "--detailed"}
        pending = False
        for arg in args:
            if pending:
                if arg.startswith("-"):
                    raise ValueError("missing perf option value")
                pending = False
            elif arg in valued:
                pending = True
            elif arg in flags or ("=" in arg and arg.split("=", 1)[0] in valued):
                continue
            else:
                raise ValueError("unsupported perf argument or workload syntax: " + arg)
        if pending:
            raise ValueError("missing perf option value")
        ctl_read, ack_write = descriptors
        mode = self.state["mode"]
        target = ["-a"] if self.state["scope"] == "guest" else ["--tid", ",".join(map(str, self.state["attached_tids"]))]
        command = [self.perf_binary, mode, *target, "--delay=-1", "--control", f"fd:{ctl_read},{ack_write}"]
        if mode == "record":
            command += ["--clockid", "mono", "-e", "cpu-clock", "-F", str(self.state["frequency_hz"]),
                        "--call-graph", self.state["call_graph"], "--inherit", "--timestamp", "--no-buildid-cache",
                        "-o", str(self.directory / "perf.data")]
        else:
            command += ["-e", "task-clock", "-o", str(self.directory / "perf.stat")]
            self.state["event"] = "task-clock"
        return command + args

    def poll(self):
        if self.finished or not self.enabled:
            return dict(self.state)
        self.observe_processes()
        if self.process is not None and self.process.poll() is not None:
            return self.stop("perf_exited")
        if any(path.stat().st_size >= self.max_file_bytes for path in self.directory.rglob("*")
               if path.is_file() and not path.is_symlink()):
            return self.stop("output_limit")
        return dict(self.state)

    def start(self):
        if not self.enabled:
            return self.state
        descriptors = []
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.state.update(start_requested_monotonic_ns=time.monotonic_ns(),
                              collector_pid=os.getpid(),
                              collector_starttime_ticks=process_start_ticks(os.getpid()))
            self.state.update(capture_environment())
            self.state.update(target_starttime_ticks=process_start_ticks(self.state["target_pid"]))
            if self.expected_start_ticks is not None and self.expected_start_ticks != self.state["target_starttime_ticks"]:
                raise RuntimeError("target PID identity differs from owner receipt")
            self.state["boottime_before_ns"] = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
            self.state["monotonic_ns"] = time.monotonic_ns()
            self.state["boottime_after_ns"] = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
            tids = sorted(int(path.name) for path in Path(f"/proc/{self.state['target_pid']}/task").iterdir())
            self.state["attached_tids"] = tids
            self.observe_processes()
            write_readme(self.directory, self.state.get("capture_window") == "launch_gate_attach_to_owner_stop_or_observed_target_exit")
            version = subprocess.run([self.perf_binary, "--version"], capture_output=True, text=True, timeout=5)
            self.state["tool_version"] = (version.stdout + version.stderr).strip()[:4096]
            ctl_read, self.control = os.pipe()
            self.ack, ack_write = os.pipe()
            descriptors = [ctl_read, ack_write]
            command = self.command(descriptors)
            self.state["argv"] = command
            self.log = open(self.directory / "perf.stderr.log", "xb")
            os.chmod(self.directory / "perf.stderr.log", 0o600)
            self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=self.log, pass_fds=descriptors, start_new_session=True,
                                            preexec_fn=lambda: limit_files(self.max_file_bytes))
            for fd in descriptors:
                os.close(fd)
            descriptors = []
            self.state["perf_pid"] = self.process.pid
            self.state["perf_stopped"] = False
            self.state["termination_confirmed"] = False
            self.state["perf_starttime_ticks"] = process_start_ticks(self.process.pid)
            self.checkpoint()
            self.control_command("enable")
            # Re-check PID identity after attachment; PID reuse cannot qualify a capture.
            if process_start_ticks(self.state["target_pid"]) != self.state["target_starttime_ticks"]:
                raise RuntimeError("target PID identity changed while attaching")
            self.state.update(status="collecting", native_ready=True, ready_monotonic_ns=time.monotonic_ns())
            self.state["ready_evidence"] = "perf control enable acknowledgement"
            self.checkpoint()
        except Exception as exc:
            self.state.update(status="unavailable", startup_error=type(exc).__name__ + ": " + str(exc))
            self.stop("startup_failed")
        finally:
            for fd in descriptors:
                os.close(fd)
        return dict(self.state)

    def stop(self, reason="owner_requested"):
        if not self.enabled or self.finished:
            return self.state
        self.state.update(stop_requested_monotonic_ns=time.monotonic_ns(), stop_reason=reason)
        startup_failed = self.state["status"] == "unavailable"
        errors = self.state.setdefault("stop_errors", [])
        if reason == "output_limit":
            errors.append("capture output reached max_file_bytes")
        def observe_for_stop():
            try:
                return self.observe_processes() if "target_starttime_ticks" in self.state else set()
            except OSError as exc:
                stop_io_error(self.state, "process/symbol observation", exc)
                return None
        live = observe_for_stop()
        natural_exit = self.process is not None and self.process.poll() == 0 and live is not None and not live and \
            "ready_monotonic_ns" in self.state and self.state["scope"] == "runtime"
        if self.process is not None and self.process.poll() is not None and not startup_failed:
            self.state["exit_classification"] = "observed_target_set_exited" if natural_exit else "unexpected_early_exit"
            if not natural_exit:
                errors.append("perf exited before owner stop while target lifetime was not complete")
        if self.process is not None:
            if self.process.poll() is None:
                if not startup_failed:
                    try:
                        self.control_command("disable", timeout=3)
                        self.state["disabled_monotonic_ns"] = time.monotonic_ns()
                    except (OSError, RuntimeError, TimeoutError) as exc:
                        # Natural target exit can race the owner's disable request.
                        live = observe_for_stop()
                        if self.process.poll() != 0 or live is None or live or self.state["scope"] != "runtime":
                            errors.append(type(exc).__name__ + ": " + str(exc))
                try:
                    self.state["stop_signal"] = "SIGINT"
                    os.killpg(self.process.pid, signal.SIGINT)
                    self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self.state["forced_termination"] = True
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait(timeout=5)
                    errors.append("perf did not flush before stop timeout")
                except ProcessLookupError:
                    self.process.wait(timeout=5)
            self.state["perf_returncode"] = self.process.returncode
            self.state["perf_stopped"] = self.process.returncode is not None
            self.state["termination_confirmed"] = self.state["perf_stopped"]
            self.state["return_code"] = self.process.returncode
            if self.process.returncode in (-signal.SIGXFSZ, 128 + signal.SIGXFSZ):
                self.state["truncated"] = True
                self.state["output_limit_reason"] = "RLIMIT_FSIZE"
            expected_codes = (0, -signal.SIGINT) if self.state.get("stop_signal") == "SIGINT" else (0,)
            if self.process.returncode not in expected_codes:
                errors.append("perf exited with status " + str(self.process.returncode))
        for name in ("control", "ack"):
            fd = getattr(self, name)
            if fd is not None:
                os.close(fd)
                setattr(self, name, None)
        if self.log is not None:
            self.log.close()
            self.log = None
        data = self.directory / ("perf.data" if self.state["mode"] == "record" else "perf.stat")
        self.state["data_bytes"] = data.stat().st_size if data.exists() else 0
        if not startup_failed and not self.state["data_bytes"]:
            errors.append(data.name + " missing or empty")
        # Seal stop evidence before decode; decoding does not determine process isolation.
        self.state["tool_stopped_monotonic_ns"] = time.monotonic_ns()
        checkpoint_on_stop(self)
        if self.state["data_bytes"] and self.state["mode"] == "record":
            # Resolve against guest DSOs before sandbox deletion, never host substitutes.
            self.state["decode_started_monotonic_ns"] = time.monotonic_ns()
            try:
                with open(self.directory / "perf.script", "xb") as output, open(
                        self.directory / "perf-script.stderr.log", "xb") as log:
                    decoded = subprocess.run(
                        [self.perf_binary, "script", "-i", str(data), "--ns", "--show-task-events",
                         "--show-lost-events", "-F", "comm,pid,tid,time,event,ip,sym,dso"],
                        stdin=subprocess.DEVNULL, stdout=output, stderr=log, timeout=60,
                        preexec_fn=lambda: limit_files(self.max_file_bytes))
                self.state["decode_returncode"] = decoded.returncode
                self.state["decode_status"] = "completed" if decoded.returncode == 0 else "failed"
                if decoded.returncode:
                    errors.append("guest perf script failed with status " + str(decoded.returncode))
            except (OSError, subprocess.TimeoutExpired) as exc:
                self.state["decode_status"] = "failed"
                errors.append("guest decode: " + type(exc).__name__ + ": " + str(exc))
            self.state["decode_finished_monotonic_ns"] = time.monotonic_ns()
            self.state["loss_status"] = "native_decode_retained_not_quantified"
            if natural_exit and self.state.get("decode_returncode") == 0:
                forked, exited = set(), set()
                with (self.directory / "perf.script").open(errors="replace") as decoded_events:
                    for line in decoded_events:
                        event = re.search(r"PERF_RECORD_(FORK|EXIT)\(\d+:(\d+)\)", line)
                        if event:
                            (forked if event[1] == "FORK" else exited).add(int(event[2]))
                required = set(self.state.get("attached_tids", [])) | forked
                missing = sorted(required - exited)
                self.state["kernel_exit_evidence"] = {"required_tids": sorted(required),
                                                       "exited_tids": sorted(exited), "missing_tids": missing}
                if missing:
                    errors.append("natural perf exit lacks kernel exit events for captured tasks")
        self.state.update(stopped_monotonic_ns=time.monotonic_ns(), stop_errors=errors,
                          status="unavailable" if startup_failed else ("partial" if errors else "completed"))
        try:
            self.state["artifacts"] = artifact_index(self.directory)
        except OSError as exc:
            stop_io_error(self.state, "artifact index", exc)
        self.finished = True
        checkpoint_on_stop(self)
        return dict(self.state)


class ProfileSession:
    def __init__(self, args, stop_event=None):
        self.args = args
        self.directory = Path(args.output)
        self.config = load_config(args.config)
        self.legacy = self.config.get("tools") is None
        self.captures = []
        self.launch_directory = Path(args.launch_directory) if getattr(args, "launch_directory", None) else None
        self.stop_event = stop_event or threading.Event()
        binding = {"run_id": args.run_id, "task_id": args.task_id}
        binding.update(self.config.get("identity", {}))
        self.state = {"schema_version": 2, "status": "starting", "session_state": "starting",
                      "binding": binding, "placement": args.placement,
                      "target_role": "harness" if args.placement == "embedded" or binding.get("execution_domain") == "ecs" else "worker",
                      "target_pid": args.pid, "collector_pid": os.getpid(),
                      "collector_starttime_ticks": process_start_ticks(os.getpid()),
                      "collector_stopped": False, "tools_stopped": True, "perf_stopped": True,
                      "max_file_bytes": self.config["max_file_bytes"],
                      "capture_window": "runtime_ready_attach_to_owner_stop",
                      "readiness_contract": "collecting means launch attempts finished; native readiness is recorded per tool",
                      "initialization_covered": False, "tools": [], "artifacts": {}}
        if self.launch_directory:
            self.state["capture_window"] = "launch_gate_attach_to_owner_stop_or_observed_target_exit"
            self.state["readiness_contract"] = "native per-tool readiness precedes explicit owner release; no automatic workload release"

    def observe_launch(self):
        if not self.launch_directory:
            return
        try:
            directory_info = self.launch_directory.lstat()
            if not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != 0 or directory_info.st_mode & 0o022:
                raise ValueError("launch directory ownership or mode differs")
            with os.fdopen(os.open(self.launch_directory / "target.json", os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 60000 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
                    raise ValueError("launch receipt ownership or mode differs")
                raw = stream.read(16385)
            if len(raw) > 16384:
                raise ValueError("launch receipt exceeds its bound")
            gate = json.loads(raw)
            if gate.get("pid") != self.args.pid or gate.get("start_ticks") != self.args.expected_start_ticks or gate.get("uid") != 60000:
                raise ValueError("launch gate PID birth or UID differs")
            self.state.pop("launch_observation_error", None)
            previous = self.state.get("launch_gate", {})
            requested = gate.get("exec_requested_monotonic_ns")
            observed = previous.get("exec_observed_monotonic_ns")
            if requested and not observed and process_running(self.args.pid, gate["start_ticks"]):
                command = Path(f"/proc/{self.args.pid}/cmdline").read_bytes()
                if command and hashlib.sha256(command).hexdigest() != gate.get("launcher_cmdline_sha256"):
                    observed = time.monotonic_ns()
            if observed:
                gate["exec_observed_monotonic_ns"] = observed
                gate["exec_observed_evidence"] = "same PID birth with changed kernel command line after exec request"
            self.state["launch_gate"] = gate
            (self.directory / "launch-gate.json").write_text(json.dumps(gate, sort_keys=True))
        except (FileNotFoundError, ProcessLookupError, json.JSONDecodeError):
            # The UID-owned receipt is updated in place under a root-owned directory.
            return
        except (OSError, ValueError) as exc:
            self.state["launch_observation_error"] = str(exc)

    def startup_coverage(self):
        if not self.launch_directory:
            return
        gate = self.state.get("launch_gate", {})
        requested = gate.get("exec_requested_monotonic_ns")
        executed = gate.get("phase") == "exec_requested" and gate.get("exec_observed_monotonic_ns") is not None
        selected = [item for item in self.state["tools"] if item.get("spec", {}).get("enabled", True)]
        for item in selected:
            ready = item.get("ready_monotonic_ns")
            before_exec = bool(executed and item.get("native_ready") is True
                               and isinstance(ready, int) and ready <= requested)
            snapshot = item["name"] in ("numastat", "dmesg") and item.get("mode", "snapshot") == "snapshot"
            item["startup_capture_kind"] = "boundary_snapshot" if snapshot else "runtime_sampling"
            item["initialization_covered"] = before_exec and not snapshot
            item["startup_coverage"] = ("ready_before_exec" if item["initialization_covered"] else
                                       "pre_exec_snapshot" if before_exec and snapshot else
                                       "not_ready_before_exec" if executed else "exec_not_observed")
        for item, capture in zip(self.state["tools"], self.captures):
            if capture is not None and hasattr(capture, "state") and "initialization_covered" in item:
                changed = capture.state.get("initialization_covered") != item["initialization_covered"]
                capture.state.update(initialization_covered=item["initialization_covered"],
                                     startup_coverage=item["startup_coverage"])
                if changed and isinstance(capture, CommandProfiler):
                    if self.state["session_state"] == "stopping":
                        checkpoint_on_stop(capture)
                    else:
                        capture.checkpoint()
        self.state["initialization_covered"] = bool(selected) and all(item["initialization_covered"] for item in selected)
        self.state["startup_coverage"] = ("complete" if self.state["initialization_covered"] else
                                          "partial" if any(item.get("initialization_covered") for item in selected) else
                                          "not_observed")

    def wait_startup_readiness(self):
        if not self.launch_directory:
            return
        timeout = getattr(self.args, "startup_ready_timeout_seconds", 30)
        deadline = time.monotonic_ns() + int(timeout * 1_000_000_000)
        gate_deadline = self.state.get("launch_gate", {}).get("deadline_monotonic_ns")
        if isinstance(gate_deadline, int):
            deadline = min(deadline, gate_deadline)
        selected = [item for item in self.state["tools"] if item.get("spec", {}).get("enabled", True)]
        while not self.stop_event.is_set() and time.monotonic_ns() < deadline:
            pending = [item for item in selected if item.get("native_ready") is not True
                       and item.get("status") in ("starting", "running", "collecting")]
            if not pending:
                break
            self.poll()
            self.stop_event.wait(0.05)
        unready = [index for index, item in enumerate(self.state["tools"])
                   if item.get("spec", {}).get("enabled", True) and item.get("native_ready") is not True]
        self.state["startup_readiness"] = {
            "status": "partial" if unready or self.stop_event.is_set() else "ready",
            "deadline_monotonic_ns": deadline, "finished_monotonic_ns": time.monotonic_ns(),
            "unready_tool_indices": unready, "interrupted": self.stop_event.is_set()}

    def checkpoint(self):
        temporary = self.directory / (INDEX + ".tmp")
        temporary.write_text(json.dumps(self.state, sort_keys=True))
        os.replace(temporary, self.directory / INDEX)

    def refresh(self):
        if self.legacy and self.captures and self.captures[0] is not None:
            self.state.update({key: value for key, value in self.captures[0].state.items()
                               if key not in ("schema_version", "status", "binding", "target_role", "artifacts", "stop_errors",
                                              "capture_window", "initialization_covered")})
        self.startup_coverage()
        self.state["tools_stopped"] = all(item.get("termination_confirmed", False) for item in self.state["tools"])
        self.state["perf_stopped"] = all(item.get("termination_confirmed", False)
                                         for item in self.state["tools"] if item["name"] == "perf")
        failed = any(item.get("status") not in ("running", "collecting", "completed", "disabled")
                     for item in self.state["tools"])
        failed = failed or self.state.get("startup_readiness", {}).get("status") == "partial" or bool(self.state.get("launch_observation_error"))
        if self.launch_directory and self.state["session_state"] == "stopped" and not self.state["initialization_covered"]:
            failed = True
        if self.state["session_state"] == "collecting":
            self.state["status"] = "partial" if failed else "collecting"
        elif self.state["session_state"] == "stopped":
            self.state["status"] = "partial" if failed or self.state.get("stop_errors") else "completed"

    def start(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state.update(capture_environment())
        self.state["start_requested_monotonic_ns"] = time.monotonic_ns()
        write_readme(self.directory, bool(self.launch_directory))
        self.observe_launch()
        self.checkpoint()
        try:
            birth = process_start_ticks(self.args.pid)
            if self.args.expected_start_ticks is not None and self.args.expected_start_ticks != birth:
                raise RuntimeError("target PID identity differs from owner receipt")
            if self.launch_directory:
                if self.state.get("launch_observation_error") or self.state.get("launch_gate", {}).get("phase") != "waiting":
                    raise RuntimeError("launch gate is not confirmed waiting")
                uid = next(line.split()[1:] for line in Path(f"/proc/{self.args.pid}/status").read_text().splitlines() if line.startswith("Uid:"))
                if any(value != "60000" for value in uid):
                    raise RuntimeError("launch gate target is not the dedicated UID")
            target = {"pid": self.args.pid, "start_ticks": birth,
                      "tids": sorted(int(path.name) for path in Path(f"/proc/{self.args.pid}/task").iterdir())}
            self.state.update(target_starttime_ticks=birth, attached_tids=target["tids"])
        except (OSError, RuntimeError) as exc:
            self.state.update(startup_error=type(exc).__name__ + ": " + str(exc),
                              stop_errors=["target identity unavailable"], session_state="stopped", status="partial")
            self.checkpoint()
            return dict(self.state)
        specs = [{"name": "perf"}] if self.legacy else self.config["tools"]
        for index, spec in enumerate(specs):
            capture = None
            item = {"name": str(spec.get("name", "")), "spec": spec,
                    "termination_confirmed": True, "status": "disabled"}
            self.state["tools"].append(item)
            try:
                if spec.get("enabled", True):
                    name = item["name"]
                    if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
                        raise ValueError("tool name must be a simple tool identifier")
                    directory = self.directory if self.legacy else self.directory / (str(index).zfill(2) + "-" + name)
                    item["directory"] = directory.relative_to(self.directory).as_posix()
                    if name == "perf":
                        capture = CommandProfiler(directory, self.state["binding"], self.args.pid,
                                                  self.args.placement, enabled=True,
                                                  frequency_hz=self.args.frequency_hz, call_graph=self.args.call_graph,
                                                  expected_start_ticks=birth, spec=spec,
                                                  max_file_bytes=self.config["max_file_bytes"])
                        if self.launch_directory:
                            capture.state["capture_window"] = self.state["capture_window"]
                        capture.write_index = not self.legacy
                    else:
                        capture = tools_module().ToolCapture(spec, directory, target,
                                                            {"max_file_bytes": self.config["max_file_bytes"]})
                    item.update(capture.start())
            except Exception as exc:
                if capture is not None:
                    try:
                        item.update(capture.stop("startup_failed"))
                    except Exception as cleanup:
                        item.update(termination_confirmed=False, cleanup_error=str(cleanup))
                item.update(status="failed", error=type(exc).__name__ + ": " + str(exc))
            self.captures.append(capture)
        self.wait_startup_readiness()
        self.state["session_state"] = "collecting"
        self.state["launch_complete_monotonic_ns"] = time.monotonic_ns()
        self.refresh()
        self.checkpoint()
        if self.legacy and self.captures and self.captures[0].finished:
            return self.stop("startup_failed")
        return dict(self.state)

    def poll(self):
        self.observe_launch()
        for item, capture in zip(self.state["tools"], self.captures):
            if capture is None:
                continue
            try:
                item.update(capture.poll())
            except Exception as exc:
                try:
                    item.update(capture.stop("poll_failed"))
                except Exception as cleanup:
                    item.update(termination_confirmed=False, cleanup_error=str(cleanup))
                item.update(status="failed", error=type(exc).__name__ + ": " + str(exc))
        self.refresh()
        self.checkpoint()
        # System-wide tools and snapshots remain owned until explicit owner stop.
        if self.legacy and self.captures and self.captures[0].finished:
            return self.stop("perf_exited")
        return dict(self.state)

    def stop(self, reason="owner_requested"):
        if self.state["session_state"] == "stopped":
            return dict(self.state)
        self.state.update(session_state="stopping", stop_requested_monotonic_ns=time.monotonic_ns(), stop_reason=reason)
        self.observe_launch()
        checkpoint_on_stop(self)
        for item, capture in zip(self.state["tools"], self.captures):
            if capture is None:
                continue
            previous_status, previous_error = item["status"], item.get("error")
            try:
                item.update(capture.stop(reason))
            except Exception as exc:
                # A native stop may have confirmed exit before a later artifact write failed.
                item.update(getattr(capture, "state", {}))
                item.update(status="failed", cleanup_error=type(exc).__name__ + ": " + str(exc))
            if previous_status in ("failed", "partial", "unavailable", "unsupported"):
                if item["status"] in ("completed", "disabled"):
                    item["status"] = previous_status
                if previous_error:
                    item["error"] = previous_error
            self.refresh()
            checkpoint_on_stop(self)
        self.state.update(session_state="stopped", stopped_monotonic_ns=time.monotonic_ns())
        if reason == "output_limit":
            self.state.setdefault("stop_errors", []).append("capture file reached max_file_bytes")
        self.refresh()
        try:
            self.state["artifacts"] = artifact_index(self.directory)
        except OSError as exc:
            stop_io_error(self.state, "artifact index", exc)
        checkpoint_on_stop(self)
        return dict(self.state)


def serve(args):
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    profiler = ProfileSession(args, stop)
    reason = "owner_requested"
    try:
        if profiler.start()["session_state"] != "collecting":
            return 1
        while not stop.wait(0.2):
            if profiler.poll()["session_state"] == "stopped":
                return 0 if profiler.state["status"] == "completed" else 1
    except Exception as exc:
        reason = "collector_failed"
        profiler.state["stop_errors"] = [type(exc).__name__ + ": " + str(exc)]
    finally:
        profiler.stop(reason)
    return 0 if profiler.state["status"] == "completed" else 1


def cli_start(args):
    directory = Path(args.output)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A capture directory belongs to one collector; never replace earlier evidence.
    with open(directory / ".collector-started", "x"):
        pass
    forwarded = [sys.executable, "-I", str(Path(__file__).resolve()), "_serve", "--pid", str(args.pid),
                 "--output", str(directory.resolve()), "--run-id", args.run_id, "--task-id", args.task_id,
                 "--placement", args.placement, "--frequency-hz", str(args.frequency_hz),
                 "--call-graph", args.call_graph]
    if args.expected_start_ticks is not None:
        forwarded += ["--expected-start-ticks", str(args.expected_start_ticks)]
    if args.config:
        # Parse before launching, so malformed operator config cannot leave a daemon behind.
        load_config(args.config)
        forwarded += ["--config", str(Path(args.config).resolve())]
    if args.launch_directory:
        forwarded += ["--launch-directory", str(Path(args.launch_directory).resolve()),
                      "--startup-ready-timeout-seconds", str(args.startup_ready_timeout_seconds)]
    with open(directory / "collector.stderr.log", "xb") as log:
        daemon = subprocess.Popen(forwarded, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=log, start_new_session=True)
    end = time.monotonic() + 90
    while time.monotonic() < end:
        state = read_index(directory)
        if state and state.get("session_state", state["status"]) != "starting":
            if state.get("session_state", state["status"]) != "collecting":
                daemon.wait(timeout=5)
                state = stopped_receipt(directory, state)
            print_receipt(args, state)
            return 0 if state.get("session_state", state["status"]) == "collecting" else 1
        if daemon.poll() is not None:
            raise RuntimeError("collector exited without a ready receipt; see collector.stderr.log")
        time.sleep(0.05)
    daemon.terminate()
    raise TimeoutError("collector startup did not complete; stop requested")


def stopped_receipt(directory, state):
    end = time.monotonic() + 5
    while process_running(state["collector_pid"], state["collector_starttime_ticks"]):
        if time.monotonic() >= end:
            state["collector_stopped"] = False
            return state
        time.sleep(0.05)
    state["collector_stopped"] = True
    state["collector_exit_confirmed_monotonic_ns"] = time.monotonic_ns()
    state["collector_exit_evidence"] = "PID birth identity absent or zombie"
    try:
        state["artifacts"] = artifact_index(directory)
        temporary = Path(directory) / (INDEX + ".tmp")
        temporary.write_text(json.dumps(state, sort_keys=True))
        os.replace(temporary, Path(directory) / INDEX)
    except OSError as exc:
        stop_io_error(state, "stop receipt", exc)
    return state


def abandoned_collector_receipt(directory, state):
    """Confirm absence only; a stale index never grants new signalling authority."""
    state.update(status="partial", collector_stopped=True, stop_reason="collector_disappeared")
    state.pop("stop_recovery_error", None)
    state.setdefault("stop_errors", []).append("collector exited without a terminal receipt")
    tools = state.get("tools", [state])
    inspection_complete = False
    try:
        if state.get("session_state") == "starting":
            raise ValueError("collector startup did not publish a complete tool identity set")
        if state.get("boot_id") != Path("/proc/sys/kernel/random/boot_id").read_text().strip():
            raise ValueError("saved collector boot identity differs or is missing")
        processes = {}
        capture_directory = Path(directory).resolve()
        for path in Path("/proc").iterdir():
            if not path.name.isdigit():
                continue
            try:
                fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
                live_path = path
                if fields[0] in ("Z", "X"):
                    live_path = None
                    for thread in (path / "task").iterdir():
                        try:
                            thread_fields = (thread / "stat").read_text().rsplit(")", 1)[1].split()
                            if thread_fields[0] not in ("Z", "X"):
                                live_path = thread
                                break
                        except (FileNotFoundError, ProcessLookupError):
                            continue
                    if live_path is None:
                        continue
                identity = {"start_ticks": int(fields[19]), "pgid": int(fields[2])}
                processes[int(path.name)] = identity
                try:
                    cwd = Path(os.readlink(live_path / "cwd").removesuffix(" (deleted)"))
                    identity["capture_directory_member"] = cwd.is_relative_to(capture_directory)
                except (FileNotFoundError, ProcessLookupError):
                    pass
            except (FileNotFoundError, ProcessLookupError):
                continue
        for item in tools:
            if item.get("termination_confirmed") is True:
                continue
            perf = item.get("name", "perf") == "perf"
            pid = item.get("perf_pid" if perf else "pid")
            birth = item.get("perf_starttime_ticks" if perf else "tool_starttime_ticks")
            if type(pid) is not int or pid < 1 or type(birth) is not int or birth < 1:
                item.update(termination_confirmed=False, cleanup_error="tool birth identity unavailable; no signal sent")
                continue
            # All native collectors launch in their own session. A missing leader alone
            # does not prove its group is empty, including after PID reuse.
            remaining = [{"pid": member, **identity} for member, identity in processes.items()
                         if identity["pgid"] == pid or member == pid and identity["start_ticks"] == birth]
            item["remaining_processes"] = remaining
            item["termination_confirmed"] = not remaining
            item["termination_evidence"] = ("saved tool PID birth and native process group absent or zombie"
                                             if not remaining else "live process or group remains; no signal sent")
            if item.get("status") != "disabled":
                item["status"] = "partial"
            if perf:
                item["perf_stopped"] = not remaining
        # perf decoders inherit the collector group; other native invocations use
        # the owned capture directory, including launches not yet checkpointed.
        state["remaining_collector_processes"] = [
            {"pid": pid, **identity} for pid, identity in processes.items()
            if identity["pgid"] == state["collector_pid"] or identity.get("capture_directory_member")]
        inspection_complete = not state["remaining_collector_processes"]
    except (OSError, ValueError, IndexError) as exc:
        state["stop_recovery_error"] = type(exc).__name__ + ": " + str(exc)
        for item in tools:
            item["termination_confirmed"] = False
    state["tools_stopped"] = inspection_complete and all(item.get("termination_confirmed", False) for item in tools)
    state["perf_stopped"] = inspection_complete and all(item.get("termination_confirmed", False)
                                for item in tools if item.get("name", "perf") == "perf")
    if not state["tools_stopped"]:
        state.setdefault("stop_recovery_error", "native tool identities or live groups remain unconfirmed; no signal sent")
    state["session_state"] = "stopped" if state["tools_stopped"] else "stopping"
    return stopped_receipt(directory, state)


def print_receipt(args, state):
    if args.compact_receipt:
        state = {key: state[key] for key in ("status", "session_state", "collector_stopped", "tools_stopped", "perf_stopped",
                                            "stop_reason", "persistence_error", "stop_recovery_error")
                 if key in state}
        for key in ("persistence_error", "stop_recovery_error"):
            if key in state:
                state[key] = state[key][:1024]
        state["index_path"] = str(Path(args.output).resolve() / INDEX)
    print(json.dumps(state))


def cli_stop(args):
    state = read_index(args.output)
    if not state:
        raise RuntimeError("collector index not found")
    if state.get("session_state", state["status"]) not in ACTIVE:
        state = stopped_receipt(args.output, state)
        print_receipt(args, state)
        return 0 if state["status"] == "completed" and state["collector_stopped"] and state.get("tools_stopped", state.get("perf_stopped")) else 1
    pid = state["collector_pid"]
    if not process_running(pid, state["collector_starttime_ticks"]):
        print_receipt(args, abandoned_collector_receipt(args.output, state))
        return 1
    os.kill(pid, signal.SIGTERM)
    end = time.monotonic() + 180
    while time.monotonic() < end:
        state = read_index(args.output)
        if state and state.get("session_state", state["status"]) not in ACTIVE:
            state = stopped_receipt(args.output, state)
            print_receipt(args, state)
            return 0 if state["status"] == "completed" and state["collector_stopped"] and state.get("tools_stopped", state.get("perf_stopped")) else 1
        if state and not process_running(pid, state["collector_starttime_ticks"]):
            print_receipt(args, abandoned_collector_receipt(args.output, state))
            return 1
        time.sleep(0.05)
    raise TimeoutError("collector stop unconfirmed")


def cli_workload(args):
    config = load_config(args.config)
    specs = [spec for spec in config.get("tools", []) if spec.get("enabled", True)]
    if len(specs) != 1 or specs[0].get("name") != "fio":
        raise ValueError("workload requires exactly one enabled fio tool in --config")
    environment = capture_environment()
    directory = Path(args.output)
    state = tools_module().run_fio(specs[0], directory, {"max_file_bytes": config["max_file_bytes"]})
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    (directory / "README.txt").write_text(
        "ARIES explicit fio workload\n"
        "This invocation actively ran the configured I/O job. fio is never launched by profiling collectors.\n"
        "fio.json is the native job report; job-args.json records the requested workload.\n"
        "profile-index.json records environment, clocks, tool exit and artifact SHA-256.\n"
        "The CLI writes this receipt before its own exit; a later stop command independently confirms that exit.\n",
        encoding="utf-8")
    state.update(environment, schema_version=2, binding=config.get("identity", {}),
                 session_state="stopped", collector_stopped=False,
                 collector_pid=os.getpid(), collector_starttime_ticks=process_start_ticks(os.getpid()),
                 tools_stopped=state.get("termination_confirmed", False))
    state["artifacts"] = artifact_index(directory)
    (directory / INDEX).write_text(json.dumps(state, sort_keys=True))
    print(json.dumps(state))
    return 0 if state.get("status") == "completed" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop", "_serve", "workload"))
    parser.add_argument("--output", required=True)
    parser.add_argument("--pid", type=int)
    parser.add_argument("--config", help="JSON tools plan; omitted tools preserves legacy perf")
    parser.add_argument("--launch-directory", help="root-owned same-PID pre-exec gate directory")
    parser.add_argument("--startup-ready-timeout-seconds", type=float, default=30)
    parser.add_argument("--compact-receipt", action="store_true", help="return bounded lifecycle fields; full evidence remains in profile-index.json")
    parser.add_argument("--expected-start-ticks", type=int)
    parser.add_argument("--run-id")
    parser.add_argument("--task-id")
    parser.add_argument("--placement", choices=("external", "embedded"), default="external")
    parser.add_argument("--frequency-hz", type=int, default=99)
    parser.add_argument("--call-graph", choices=("fp", "dwarf"), default="fp")
    args = parser.parse_args()
    if args.action in ("start", "_serve") and (not args.pid or args.pid < 1 or not args.run_id or not args.task_id or args.frequency_hz < 1):
        parser.error("start requires a positive pid/frequency, run-id and task-id")
    if args.launch_directory and (args.expected_start_ticks is None or not 0 < args.startup_ready_timeout_seconds <= 60):
        parser.error("launch gate requires expected PID birth and a readiness timeout within (0, 60]")
    if args.action == "workload" and not args.config:
        parser.error("workload requires --config with exactly one fio tool")
    os.umask(0o077)
    try:
        return {"start": cli_start, "stop": cli_stop, "_serve": serve, "workload": cli_workload}[args.action](args)
    except Exception as exc:
        print(json.dumps({"status": "unavailable", "error": type(exc).__name__ + ": " + str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
