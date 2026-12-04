"""Run on the designated root ECS; native perf is explicitly opt-in."""
import importlib.util
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


DIRECTORY = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("gate_collector", DIRECTORY / "command_profiler.py")
PROFILE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROFILE)


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0, "requires the designated root Linux ECS")
class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="aries-startup-gate-")
        self.root = Path(self.temporary.name)
        self.root.chmod(0o755)
        self.directory = self.root / "launch"
        self.directory.mkdir(mode=0o755)
        self.launcher = self.directory / "launcher.py"
        shutil.copyfile(DIRECTORY / "profiling_launch.py", self.launcher)
        self.launcher.chmod(0o444)
        target = self.directory / "target.json"
        target.touch(mode=0o600)
        os.chown(target, 60000, 60000)
        self.target = None
        self.capture = None

    def tearDown(self):
        if self.capture is not None:
            self.capture.stop()
        if self.target is not None:
            if self.target.poll() is None:
                os.killpg(self.target.pid, signal.SIGKILL)
            self.target.communicate(timeout=5)
        self.temporary.cleanup()

    def launch(self, timeout=5, command=None):
        payload = self.root / "payload.py"
        payload.write_text(
            "import json,os,sys,time\n"
            "def aries_startup_gate_probe():\n"
            " end=time.monotonic()+0.35\n"
            " while time.monotonic()<end: pass\n"
            "aries_startup_gate_probe()\n"
            "print(json.dumps(dict(pid=os.getpid(),uid=os.getuid(),pgid=os.getpgid(0),sid=os.getsid(0),"
            "argv=sys.argv[1:],cwd=os.getcwd(),env=os.environ.get('ARIES_GATE_NATIVE'),"
            "stdin=sys.stdin.readline().rstrip(),marker_monotonic_ns=time.monotonic_ns())),flush=True)\n"
            "time.sleep(1.0)\n")
        payload.chmod(0o444)
        original = command or [sys.executable, "-X", "perf", str(payload), "one two", "$(literal)"]
        self.target = subprocess.Popen(
            [sys.executable, "-I", str(self.launcher), "--directory", str(self.directory),
             "--timeout-seconds", str(timeout), "--", *original],
            cwd=self.root, env={**os.environ, "ARIES_GATE_NATIVE": "untouched"},
            user=60000, group=60000, extra_groups=[], start_new_session=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.target.stdin.write("original stdin\n")
        self.target.stdin.flush()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                state = json.loads((self.directory / "target.json").read_text())
                if state["phase"] == "waiting":
                    return state
            except (json.JSONDecodeError, FileNotFoundError):
                pass
            if self.target.poll() is not None:
                self.fail(self.target.communicate()[1])
            time.sleep(0.01)
        self.fail("launch gate did not publish its birth identity")

    def control(self, receipt, *, abort=False, wrong_birth=False):
        command = [sys.executable, "-I", str(self.launcher), "release", "--directory", str(self.directory),
                   "--pid", str(receipt["pid"]), "--expected-start-ticks",
                   str(receipt["start_ticks"] + int(wrong_birth))]
        if abort:
            command.append("--abort")
        return subprocess.run(command, capture_output=True, text=True, timeout=5)

    def session(self, tools, timeout=1, stop_event=None):
        receipt = json.loads((self.directory / "target.json").read_text())
        config = self.root / "config.json"
        config.write_text(json.dumps({"tools": tools}))
        args = SimpleNamespace(output=str(self.root / "capture"), config=str(config), pid=receipt["pid"],
                               expected_start_ticks=receipt["start_ticks"], run_id="r", task_id="t",
                               placement="external", frequency_hz=99, call_graph="fp",
                               launch_directory=str(self.directory), startup_ready_timeout_seconds=timeout)
        self.capture = PROFILE.ProfileSession(args, stop_event)
        return self.capture

    def test_release_preserves_pid_uid_process_group_argv_env_cwd_and_stdio(self):
        receipt = self.launch()
        self.assertEqual(select.select([self.target.stdout], [], [], 0.05)[0], [])
        self.assertEqual(self.control(receipt).returncode, 0)
        self.assertEqual(self.control(receipt).returncode, 0)
        output, error = self.target.communicate(timeout=5)
        result = json.loads(output)
        self.assertEqual(self.target.returncode, 0, error)
        self.assertEqual((result["pid"], result["pgid"], result["sid"], result["uid"]),
                         (receipt["pid"], receipt["pgid"], receipt["sid"], 60000))
        self.assertEqual(result["argv"], ["one two", "$(literal)"])
        self.assertEqual((result["env"], result["cwd"], result["stdin"]), ("untouched", str(self.root), "original stdin"))
        self.assertEqual(error, "")
        final = json.loads((self.directory / "target.json").read_text())
        self.assertEqual(final["phase"], "exec_requested")
        self.assertLess(final["exec_requested_monotonic_ns"], result["marker_monotonic_ns"])

    def test_abort_never_executes(self):
        receipt = self.launch()
        self.assertEqual(self.control(receipt, abort=True).returncode, 0)
        output, error = self.target.communicate(timeout=5)
        self.assertEqual((self.target.returncode, output, error), (125, "", ""))
        self.assertEqual(json.loads((self.directory / "target.json").read_text())["phase"], "aborted")

    def test_timeout_does_not_auto_release_when_controller_is_absent(self):
        self.launch(timeout=0.15)
        output, error = self.target.communicate(timeout=5)
        self.assertEqual((self.target.returncode, output, error), (124, "", ""))
        self.assertEqual(json.loads((self.directory / "target.json").read_text())["phase"], "timed_out")

    def test_cancellation_signal_never_executes(self):
        self.launch()
        self.target.send_signal(signal.SIGTERM)
        output, error = self.target.communicate(timeout=5)
        self.assertEqual((self.target.returncode, output, error), (143, "", ""))
        self.assertEqual(json.loads((self.directory / "target.json").read_text())["abort_signal"], signal.SIGTERM)

    def test_stale_birth_cannot_release_a_live_gate(self):
        receipt = self.launch()
        self.assertNotEqual(self.control(receipt, wrong_birth=True).returncode, 0)
        self.assertFalse((self.directory / "release.json").exists())
        self.assertIsNone(self.target.poll())
        self.assertEqual(json.loads((self.directory / "target.json").read_text())["phase"], "waiting")

    def test_exec_failure_is_retained_without_success_claim(self):
        receipt = self.launch(command=["/aries-no-native-program"])
        self.assertEqual(self.control(receipt).returncode, 0)
        output, error = self.target.communicate(timeout=5)
        self.assertEqual((self.target.returncode, output, error), (127, "", ""))
        final = json.loads((self.directory / "target.json").read_text())
        self.assertEqual(final["phase"], "exec_failed")
        self.assertIn("FileNotFoundError", final["exec_error"])

    def test_runtime_uid_cannot_create_its_own_release(self):
        self.launch()
        probe = subprocess.run([sys.executable, "-I", "-c",
                                "import pathlib,sys\ntry: pathlib.Path(sys.argv[1]).write_text('release')\n"
                                "except PermissionError: sys.exit(0)\nsys.exit(1)",
                                str(self.directory / "release.json")],
                               user=60000, group=60000, extra_groups=[], capture_output=True, timeout=5)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertFalse((self.directory / "release.json").exists())

    def test_collector_waits_for_native_readiness_and_preserves_partial_coverage(self):
        receipt = self.launch()
        class Capture:
            def __init__(self, spec, directory, target, limits):
                self.spec, self.polls = spec, 0
                self.state = {"name": spec["name"], "status": "failed" if spec["name"] == "broken" else "running",
                              "native_ready": False, "termination_confirmed": False}
            def start(self):
                return dict(self.state)
            def poll(self):
                self.polls += 1
                if self.spec["name"] != "broken" and self.polls >= 2 and not self.state["native_ready"]:
                    self.state.update(native_ready=True, ready_monotonic_ns=time.monotonic_ns(), ready_evidence="fixture native interval")
                return dict(self.state)
            def stop(self, reason="owner_requested"):
                self.state.update(status="completed", termination_confirmed=True)
                return dict(self.state)
        with patch.object(PROFILE, "tools_module", return_value=SimpleNamespace(ToolCapture=Capture)):
            session = self.session([{"name": "vmstat"}, {"name": "broken"}])
            state = session.start()
            self.assertEqual(state["status"], "partial")
            self.assertTrue(state["tools"][0]["native_ready"])
            self.assertFalse(state["initialization_covered"])
            self.assertEqual(self.control(receipt).returncode, 0)
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                state = session.poll()
                if state["tools"][0]["initialization_covered"]:
                    break
                time.sleep(0.02)
            self.assertTrue(state["tools"][0]["initialization_covered"], state)
            self.assertFalse(state["tools"][1]["initialization_covered"])
            self.assertEqual(state["startup_coverage"], "partial")
            self.assertEqual(session.stop()["status"], "partial")

    def test_readiness_timeout_does_not_stop_sampling_or_release_workload(self):
        receipt = self.launch()
        class Unready:
            def __init__(self, *args):
                self.state = {"status": "running", "native_ready": False, "termination_confirmed": False}
            def start(self): return dict(self.state)
            def poll(self): return dict(self.state)
            def stop(self, reason="owner_requested"):
                self.state.update(status="completed", termination_confirmed=True)
                return dict(self.state)
        with patch.object(PROFILE, "tools_module", return_value=SimpleNamespace(ToolCapture=Unready)):
            session = self.session([{"name": "vmstat"}], timeout=0.1)
            state = session.start()
            self.assertEqual(state["startup_readiness"]["status"], "partial")
            self.assertFalse(state["tools_stopped"])
            self.assertEqual(json.loads((self.directory / "target.json").read_text())["phase"], "waiting")
            self.assertFalse((self.directory / "release.json").exists())
            self.assertEqual(self.control(receipt).returncode, 0)
            self.assertEqual(self.target.communicate(timeout=5)[1], "")
            self.assertEqual(self.target.returncode, 0)
            self.assertEqual(session.stop()["status"], "partial")

    @unittest.skipUnless(os.environ.get("ARIES_TEST_REAL_PERF") == "1", "real perf explicitly selected on ECS")
    def test_real_perf_is_ready_before_native_exec_and_retains_startup_samples(self):
        receipt = self.launch(timeout=30)
        session = self.session([{"name": "perf", "mode": "record"}])
        state = session.start()
        self.assertEqual(state["startup_readiness"]["status"], "ready", state)
        self.assertEqual(self.control(receipt).returncode, 0)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            session.poll()
            time.sleep(0.02)
        output, error = self.target.communicate(timeout=5)
        self.assertEqual(self.target.returncode, 0, error)
        marker = json.loads(output)["marker_monotonic_ns"]
        state = session.stop()
        self.assertTrue(state["tools_stopped"], state)
        perf = state["tools"][0]
        self.assertTrue(perf["initialization_covered"], state)
        self.assertLess(perf["ready_monotonic_ns"], state["launch_gate"]["exec_requested_monotonic_ns"])
        self.assertEqual(perf["decode_returncode"], 0)
        text = (Path(session.args.output) / "00-perf/perf.script").read_text()
        self.assertIn("PERF_RECORD_COMM exec:", text)
        self.assertIn("aries_startup_gate_probe", text)
        self.assertGreater(marker, state["launch_gate"]["exec_requested_monotonic_ns"])


if __name__ == "__main__":
    unittest.main()
