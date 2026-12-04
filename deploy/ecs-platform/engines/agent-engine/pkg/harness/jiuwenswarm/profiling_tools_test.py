"""Linux/ECS checks for raw tool capture and owned-process teardown."""
import json
import errno
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from profiling_tools import ToolCapture, process_identity, run_fio


class ToolCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="profiling-tools-")
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.captures = []
        self.targets = []

    def tearDown(self):
        for capture in self.captures:
            capture.stop()
        for target in self.targets:
            if target.poll() is None:
                target.terminate()
            target.wait(timeout=5)
        self.temporary.cleanup()

    def executable(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\nimport sys, os, time, signal\n"
                        "if '--version' in sys.argv or '-V' in sys.argv:\n"
                        " print('capture-test 1.0'); sys.exit(0)\n" + body)
        path.chmod(0o700)
        return path

    def capture(self, name, target=None, **options):
        capture = ToolCapture(dict(name=name, **options), self.root / (name + str(len(self.captures))),
                              target or {}, {"max_file_bytes": 1024 * 1024})
        self.captures.append(capture)
        return capture

    def target(self, duration=30):
        process = subprocess.Popen([sys.executable, "-c", "import ctypes,time; ctypes.CDLL(None).prctl(0x59616d61,-1,0,0,0); time.sleep(" + str(duration) + ")"])
        self.targets.append(process)
        identity = process_identity(process.pid)
        return process, dict(pid=process.pid, start_ticks=identity["start_ticks"], tids=[process.pid])

    def wait_for(self, capture, predicate, timeout=4):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            state = capture.poll()
            if predicate(state):
                return state
            time.sleep(0.04)
        self.fail(str(capture.state))

    def test_disabled_and_fio_never_spawn_as_capture(self):
        with patch("profiling_tools.subprocess.Popen") as launch:
            self.assertEqual(self.capture("vmstat", enabled=False).start()["status"], "disabled")
            state = self.capture("fio").start()
            self.assertEqual(state["status"], "unsupported")
            self.assertIn("explicit workload", state["error"])
            launch.assert_not_called()

    def test_fixed_target_output_and_execution_options(self):
        for name, args in (("strace", ["-o", "/tmp/escape"]), ("strace", ["-p", "1"]),
                           ("strace", ["-e", "inject=write:error=EPERM"]),
                           ("pidstat", ["-p", "ALL"]), ("pidstat", ["-e", "sleep", "1"]),
                           ("sar", ["-o", "/tmp/escape"]), ("bpftrace", ["-c", "true"]),
                           ("blktrace", ["-D", "/tmp/escape"]), ("vmstat", ["1", "2"])):
            with self.subTest(name=name, args=args), patch("profiling_tools.subprocess.Popen") as launch:
                state = self.capture(name, args=args).start()
                self.assertEqual(state["status"], "failed")
                launch.assert_not_called()

    def test_pid_birth_mismatch_does_not_attach(self):
        target, identity = self.target()
        identity["start_ticks"] += 1
        with patch("profiling_tools.subprocess.Popen") as launch:
            state = self.capture("strace", identity, scope="runtime").start()
            self.assertEqual(state["status"], "failed")
            launch.assert_not_called()
        self.assertIsNone(target.poll())

    def test_missing_and_permission_failure_preserve_stderr(self):
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            missing = self.capture("mpstat")
            self.assertEqual(missing.start()["status"], "unsupported")
            missing.stop()
            self.executable("dmesg", "sys.stderr.write('dmesg: Operation not permitted\\n'); sys.exit(1)\n")
            denied = self.capture("dmesg")
            self.assertEqual(denied.start()["status"], "unsupported")
            state = denied.stop()
            self.assertTrue(state["termination_confirmed"])
            self.assertIn("start.stderr.txt", state["artifacts"])

    def test_process_group_stop_leaves_workload_alive(self):
        target, identity = self.target()
        self.executable("pidstat", "import subprocess\nchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                        "print('child=' + str(child.pid), flush=True)\nsignal.signal(signal.SIGINT, lambda *_: sys.exit(0))\ntime.sleep(30)\n")
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            capture = self.capture("pidstat", identity, scope="runtime")
            capture.start()
            self.wait_for(capture, lambda _: "child=" in capture._text("stdout.txt"))
            child = int(capture._text("stdout.txt").strip().split("=")[1])
            state = capture.stop()
            self.assertTrue(state["termination_confirmed"], state)
            self.assertIsNone(target.poll())
            try:
                self.assertIn(process_identity(child)["state"], ("Z", "X"))
            except FileNotFoundError:
                pass
            self.assertEqual(capture.stop(), state)

    def test_parent_tool_exit_does_not_leave_its_child(self):
        self.executable("vmstat", "import subprocess\nchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                        "print('child=' + str(child.pid), flush=True)\n")
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            capture = self.capture("vmstat")
            capture.start()
            state = self.wait_for(capture, lambda state: state["status"] != "running")
            self.assertEqual(state["status"], "partial")
            self.assertTrue(capture.stop()["termination_confirmed"])

    def test_file_limit_is_enforced_by_kernel(self):
        self.executable("vmstat", "signal.signal(signal.SIGXFSZ, signal.SIG_DFL)\nwhile True: os.write(1, b'x' * 4096)\n")
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            capture = self.capture("vmstat")
            capture.limit = 8192
            capture.start()
            state = self.wait_for(capture, lambda state: state["status"] != "running")
            state = capture.stop()
            self.assertTrue(state["truncated"], state)
            self.assertTrue(state["termination_confirmed"], state)
            self.assertLessEqual((capture.directory / "stdout.txt").stat().st_size, 8192)

    def test_bpftrace_uses_native_ready_notification_and_preserves_script(self):
        self.executable("bpftrace", "import socket\ns = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)\n"
                        "s.sendto(b'READY=1', '\\0' + os.environ['NOTIFY_SOCKET'][1:])\n"
                        "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\ntime.sleep(30)\n")
        target, identity = self.target()
        script = 'tracepoint:syscalls:sys_enter_read /pid == $1/ { @reads = count(); }\n'
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            capture = self.capture("bpftrace", identity, scope="runtime", script=script)
            capture.start()
            self.wait_for(capture, lambda state: state.get("ready_monotonic_ns"))
            state = capture.stop()
            self.assertEqual(state["status"], "completed", state)
            self.assertEqual((capture.directory / "script.bt").read_text(), script)
            self.assertEqual(state["script_sha256"], state["artifacts"]["script.bt"]["sha256"])
            self.assertEqual(state["argv"][-1], str(target.pid))
            self.assertIsNone(target.poll())

    def test_numastat_periodic_keeps_start_samples_and_end(self):
        self.executable("numastat", "print('Node 0\\nMemTotal 123.0')\n")
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            capture = self.capture("numastat", mode="periodic")
            capture.start()
            capture.last_sample -= 2
            capture.poll()
            state = capture.stop()
            self.assertEqual(state["status"], "completed", state)
            self.assertTrue({"start.stdout.txt", "sample-000001.stdout.txt", "end.stdout.txt"}.issubset(state["artifacts"]))

    def test_bpftrace_native_020_attach_barrier(self):
        self.executable("bpftrace", "print('__BPFTRACE_NOTIFY_PROBES_ATTACHED', file=sys.stderr, flush=True)\n"
                        "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\ntime.sleep(30)\n")
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            capture = self.capture("bpftrace", script="tracepoint:syscalls:sys_enter_read { @reads = count(); }")
            capture.start()
            self.wait_for(capture, lambda state: state.get("ready_monotonic_ns"))
            self.assertEqual(capture.stop()["status"], "completed")

    def test_sampler_spawn_and_headers_are_not_native_ready(self):
        _, identity = self.target()
        for name in ("vmstat", "iostat", "mpstat", "sar", "pidstat"):
            self.executable(name, "print('12:00:00 UID PID CPU device interval header', flush=True)\n"
                            "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\ntime.sleep(30)\n")
            with self.subTest(name=name), patch.dict(os.environ, {"PATH": str(self.bin)}), patch.object(
                    ToolCapture, "_devices", return_value=[{"name": "fixture"}]):
                capture = self.capture(name, identity if name == "pidstat" else None,
                                       scope="runtime" if name == "pidstat" else "guest")
                capture.start()
                state = self.wait_for(capture, lambda _: "header" in capture._text("stdout.txt"))
                self.assertFalse(state["native_ready"])
                self.assertIsNone(state["ready_evidence"])
                self.assertNotIn("ready_monotonic_ns", state)
                self.assertEqual(capture.stop()["status"], "partial")

    def test_vmstat_cumulative_first_row_cannot_release_exec(self):
        row = "0 0 0 100 0 100 0 0 0 0 0 0 0 0 100 0 0"
        self.executable("vmstat", f"print({row!r}, flush=True)\n"
                        "while not os.path.exists('second-interval'): time.sleep(0.01)\n"
                        f"print({row!r}, flush=True)\n"
                        "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\ntime.sleep(30)\n")
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            capture = self.capture("vmstat")
            capture.start()
            state = self.wait_for(capture, lambda _: bool(capture._text("stdout.txt")))
            self.assertFalse(state["native_ready"])
            (capture.directory / "second-interval").touch()
            state = self.wait_for(capture, lambda s: s["native_ready"])
            self.assertEqual(state["ready_evidence"], "native interval report observed")
            self.assertEqual(capture.stop()["status"], "completed")

    def test_strace_unreadable_current_thread_cannot_appear_attached(self):
        capture = self.capture("strace", {"pid": 100, "start_ticks": 1, "tids": [100]}, scope="runtime")
        task = Path("/proc/100/task")
        tracer = SimpleNamespace(pid=900)

        def status(path, *args, **kwargs):
            if path == task / "101/status":
                raise PermissionError(errno.EACCES, "permission denied")
            return "TracerPid:\t900\n"

        with patch.object(capture, "process", tracer), patch.object(capture, "_target_current", return_value=True), patch.object(
                Path, "iterdir", return_value=iter((task / "100", task / "101"))), patch.object(Path, "read_text", status):
            capture._observe_data()
        self.assertFalse(capture.state["native_ready"])
        self.assertIn("PermissionError", capture.state["readiness_error"])
        with patch.object(capture, "process", tracer), patch.object(capture, "_target_current", return_value=True), patch.object(
                Path, "iterdir", side_effect=lambda: iter((task / "100", task / "101"))), patch.object(
                Path, "read_text", return_value="TracerPid:\t900\n"):
            capture._observe_data()
        self.assertTrue(capture.state["native_ready"])
        self.assertEqual(capture.state["attached_tids"], [100, 101])
        self.assertNotIn("readiness_error", capture.state)

    def test_strace_thread_set_change_does_not_release_exec(self):
        capture = self.capture("strace", {"pid": 100, "start_ticks": 1, "tids": [100]}, scope="runtime")
        task = Path("/proc/100/task")
        with patch.object(capture, "process", SimpleNamespace(pid=900)), patch.object(
                capture, "_target_current", return_value=True), patch.object(Path, "iterdir", side_effect=(
                    iter((task / "100",)), iter((task / "100", task / "101")))), patch.object(
                Path, "read_text", return_value="TracerPid:\t900\n"):
            capture._observe_data()
        self.assertFalse(capture.state["native_ready"])

    def test_pidstat_runtime_io_denied_is_partial_not_ready(self):
        _, identity = self.target()
        self.executable("pidstat", f"print('12:00:00 60000 {identity['pid']} - 1.00 2.00 0.00 0 python', flush=True)\n"
                        "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\ntime.sleep(30)\n")
        original_open = Path.open

        def opened(path, *args, **kwargs):
            if path == Path(f"/proc/{identity['pid']}/io"):
                raise PermissionError(errno.EACCES, "permission denied")
            return original_open(path, *args, **kwargs)

        with patch.dict(os.environ, {"PATH": str(self.bin)}), patch.object(Path, "open", opened):
            capture = self.capture("pidstat", identity, scope="runtime")
            capture.start()
            state = self.wait_for(capture, lambda s: s.get("runtime_io_counters_readable") is False)
            self.assertFalse(state["native_ready"])
            self.assertEqual(state["data_status"], "interval_report_observed")
            self.assertIn("PermissionError", state["readiness_error"])
            state = capture.stop()
        self.assertEqual(state["status"], "partial")
        self.assertTrue(state["termination_confirmed"])

    def test_pidstat_normal_target_exit_preserves_observed_readiness(self):
        target, identity = self.target()
        self.executable("pidstat", f"print('12:00:00 60000 {identity['pid']} - 1.00 2.00 0.00 0 python', flush=True)\n"
                        "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\ntime.sleep(30)\n")
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            capture = self.capture("pidstat", identity, scope="runtime")
            capture.start()
            self.wait_for(capture, lambda s: s["native_ready"])
            target.terminate()
            target.wait(timeout=5)
            state = capture.stop()
        self.assertTrue(state["native_ready"])
        self.assertTrue(state["runtime_io_counters_readable"])
        self.assertEqual(state["status"], "completed")

    @unittest.skipUnless(shutil.which("dmesg"), "dmesg unavailable")
    def test_real_dmesg_snapshot_preserves_kernel_time(self):
        capture = self.capture("dmesg")
        state = capture.start()
        if state["status"] == "unsupported":
            self.skipTest(state["error"])
        state = capture.stop()
        self.assertEqual(state["status"], "completed", state)
        self.assertIn("start.stdout.txt", state["artifacts"])
        self.assertIn("end.stdout.txt", state["artifacts"])

    @unittest.skipUnless(shutil.which("vmstat"), "vmstat unavailable")
    def test_real_vmstat_interval_and_manifest(self):
        capture = self.capture("vmstat")
        capture.start()
        self.wait_for(capture, lambda state: state.get("ready_monotonic_ns"))
        state = capture.stop()
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(state["data_status"], "interval_report_observed")
        self.assertTrue(state["termination_confirmed"])
        self.assertEqual(len(state["artifacts"]["stdout.txt"]["sha256"]), 64)

    @unittest.skipUnless(shutil.which("strace"), "strace unavailable")
    def test_real_strace_attach_stops_without_signalling_tracee(self):
        target, identity = self.target()
        capture = self.capture("strace", identity, scope="runtime")
        capture.start()
        state = self.wait_for(capture, lambda state: state.get("ready_monotonic_ns") or state["status"] != "running")
        if state["status"] == "unsupported":
            self.skipTest(state["error"])
        self.assertTrue(state.get("ready_monotonic_ns"), state)
        state = capture.stop()
        self.assertEqual(state["status"], "completed", state)
        self.assertIsNone(target.poll())
        self.assertTrue(state["termination_confirmed"])
        self.assertIn("strace.log", state["artifacts"])

    def test_fio_is_explicit_preserves_json_and_blocks_hooks(self):
        self.executable("fio", "import json\noutput = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--output='))\n"
                        "with open(output, 'w') as f: json.dump({'jobs': [{'error': 0, 'read': {'io_bytes': 4096}}]}, f)\n")
        args = ["--name=read", "--filename=/tmp/explicit-fio-input", "--rw=read", "--size=4096"]
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            state = run_fio({"args": args}, self.root / "fio-workload", {"max_file_bytes": 1048576})
            self.assertEqual(state["status"], "completed", state)
            self.assertEqual(state["data_status"], "native_json_valid")
            self.assertIn("fio.json", state["artifacts"])
            for index, arg in enumerate(("--output=/tmp/escape", "--exec_prerun=touch /tmp/escape", "--ioengine=exec", "--server=1")):
                state = run_fio({"args": args + [arg]}, self.root / f"fio-reject-{index}", {})
                self.assertEqual(state["status"], "failed", state)
            state = run_fio({"args": ["--name=implicit"]}, self.root / "fio-implicit", {})
            self.assertEqual(state["status"], "failed", state)

    def test_fio_sigterm_cancels_workload_and_restores_handler(self):
        self.executable("fio", "os.kill(os.getppid(), signal.SIGTERM)\ntime.sleep(30)\n")
        previous = signal.getsignal(signal.SIGTERM)
        args = ["--name=read", "--filename=/tmp/explicit-fio-input", "--rw=read", "--size=4096"]
        with patch.dict(os.environ, {"PATH": str(self.bin)}):
            state = run_fio({"args": args}, self.root / "fio-cancel", {})
        self.assertTrue(state["cancelled"], state)
        self.assertEqual(state["status"], "failed", state)
        self.assertTrue(state["termination_confirmed"], state)
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)

    def test_blktrace_fixed_device_chunks_and_native_decode(self):
        self.executable("blktrace", "from pathlib import Path\nPath('trace.blktrace.0').write_bytes(b'x' * 64)\n"
                        "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\ntime.sleep(30)\n")
        self.executable("blkparse", "print('native decoder output')\n")
        device = self.root / "selected-device"
        device.touch()
        with patch.dict(os.environ, {"PATH": str(self.bin)}), patch("profiling_tools.stat.S_ISBLK", return_value=True):
            capture = self.capture("blktrace", device=str(device))
            capture.start()
            self.wait_for(capture, lambda state: state.get("ready_monotonic_ns"))
            state = capture.stop()
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(state["decode_status"], "completed", state)
        self.assertTrue(state["termination_confirmed"])
        self.assertEqual(state["argv"][state["argv"].index("-d") + 1], str(device))
        self.assertTrue({"trace.blktrace.0", "decoded.txt"}.issubset(state["artifacts"]))


if __name__ == "__main__":
    unittest.main()
