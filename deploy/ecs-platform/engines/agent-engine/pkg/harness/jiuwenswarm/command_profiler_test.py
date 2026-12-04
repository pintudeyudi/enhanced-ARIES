"""ECS-only tests; ARIES_TEST_REAL_PERF=1 exercises real attach and cleanup."""
import importlib.util
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).with_name("command_profiler.py")
SPEC = importlib.util.spec_from_file_location("command_profiler", SOURCE)
PROFILE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROFILE)


class CollectorTests(unittest.TestCase):
    def session_args(self, temporary, config):
        config_path = Path(temporary) / "config.json"
        config_path.write_text(json.dumps(config))
        return SimpleNamespace(output=str(Path(temporary) / "capture"), config=str(config_path),
                               run_id="r", task_id="t", placement="external", pid=os.getpid(),
                               expected_start_ticks=PROFILE.process_start_ticks(os.getpid()),
                               frequency_hz=99, call_graph="fp")

    def exited_perf(self, directory, live_descendant=False, target_live=False):
        pid = os.getpid() if target_live else 2 ** 30
        capture = PROFILE.CommandProfiler(directory, {}, pid, enabled=True, spec={"name": "perf", "mode": "stat"})
        capture.state.update(status="collecting", target_starttime_ticks=PROFILE.process_start_ticks(os.getpid()) if target_live else 1,
                             ready_monotonic_ns=1, attached_tids=[])
        capture.process = SimpleNamespace(returncode=0, poll=lambda: 0)
        if live_descendant:
            capture.observed_processes[os.getpid()] = PROFILE.process_start_ticks(os.getpid())
        (Path(directory) / "perf.stat").write_text("1 task-clock\n")
        return capture

    def test_perf_zero_exit_requires_target_and_observed_descendants_gone(self):
        for target_live, descendant_live, expected in ((False, False, "completed"), (True, False, "partial"), (False, True, "partial")):
            with self.subTest(target_live=target_live, descendant_live=descendant_live), tempfile.TemporaryDirectory() as temporary:
                capture = self.exited_perf(temporary, descendant_live, target_live)
                state = capture.stop("perf_exited")
                self.assertEqual(state["status"], expected)
                self.assertTrue(state["perf_stopped"])
                self.assertEqual(state["exit_classification"], "observed_target_set_exited" if expected == "completed" else "unexpected_early_exit")

    def test_owner_stop_does_not_hide_prior_unexpected_perf_exit(self):
        with tempfile.TemporaryDirectory() as temporary:
            capture = self.exited_perf(temporary, target_live=True)
            self.assertEqual(capture.stop()["status"], "partial")

    def test_perf_rejects_workload_and_output_overrides(self):
        for arguments in (["sh", "-c", "true"], ["--", "true"], ["-o", "/tmp/unowned"], ["--pid=1"]):
            with self.subTest(arguments=arguments):
                capture = PROFILE.CommandProfiler("/unused", {}, os.getpid(), enabled=True,
                                                  spec={"name": "perf", "args": arguments})
                capture.state["attached_tids"] = [os.getpid()]
                with self.assertRaises(ValueError):
                    capture.command([3, 4])

    def test_partial_tool_failure_does_not_prevent_other_tool_or_cleanup(self):
        captures = []
        class FakeCapture:
            def __init__(self, spec, directory, target, limits):
                self.directory = directory
                self.spec = spec
                self.state = {"name": spec["name"], "status": "starting", "termination_confirmed": True}
                captures.append(self)
            def start(self):
                self.directory.mkdir(parents=True)
                (self.directory / "raw.log").write_text("raw evidence\n")
                self.state.update(status="failed" if self.spec["name"] == "broken" else "running",
                                  termination_confirmed=self.spec["name"] == "broken")
                return dict(self.state)
            def poll(self):
                return dict(self.state)
            def stop(self, reason="owner_requested"):
                self.state.update(status="failed" if self.spec["name"] == "broken" else "completed",
                                  termination_confirmed=True)
                return dict(self.state)
        with tempfile.TemporaryDirectory() as temporary, patch.object(PROFILE, "tools_module", return_value=SimpleNamespace(ToolCapture=FakeCapture)):
            session = PROFILE.ProfileSession(self.session_args(temporary, {"tools": [{"name": "broken"}, {"name": "vmstat"}],
                                                                           "identity": {"attempt_id": "a1", "execution_domain": "ecs"}}))
            state = session.start()
            self.assertEqual(len(captures), 2)
            self.assertEqual(state["status"], "partial")
            self.assertEqual(state["session_state"], "collecting")
            self.assertNotIn("ready_monotonic_ns", state)
            self.assertIn("launch_complete_monotonic_ns", state)
            self.assertFalse(state["tools_stopped"])
            self.assertEqual(state["target_role"], "harness")
            self.assertEqual(state["binding"]["attempt_id"], "a1")
            state = session.stop()
            self.assertEqual(state["status"], "partial")
            self.assertTrue(state["tools_stopped"])
            self.assertFalse(state["collector_stopped"])
            self.assertIn("01-vmstat/raw.log", state["artifacts"])
            self.assertIn("README.txt", state["artifacts"])
            self.assertEqual(state["artifacts"]["01-vmstat/raw.log"]["bytes"], 13)
            self.assertEqual(len(state["artifacts"]["01-vmstat/raw.log"]["sha256"]), 64)

    def test_empty_tools_never_launches_perf(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(PROFILE, "CommandProfiler") as perf:
            session = PROFILE.ProfileSession(self.session_args(temporary, {"tools": []}))
            session.start()
            self.assertEqual(session.stop()["status"], "completed")
            perf.assert_not_called()

    @unittest.skipUnless(shutil.which("vmstat") and shutil.which("iostat"), "native samplers required on ECS")
    def test_enospc_checkpoint_does_not_skip_native_tool_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = PROFILE.ProfileSession(self.session_args(temporary, {"tools": [{"name": "vmstat"}, {"name": "iostat"}]}))
            session.start()
            identities = [(capture.state["pid"], capture.state["tool_starttime_ticks"]) for capture in session.captures]
            try:
                time.sleep(1.1)
                full = OSError(errno.ENOSPC, "No space left on device")
                with patch.object(session, "checkpoint", side_effect=full), patch.object(PROFILE, "artifact_index", side_effect=full):
                    state = session.stop()
                self.assertEqual(state["status"], "partial")
                self.assertTrue(state["tools_stopped"])
                self.assertEqual(state["session_state"], "stopped")
                self.assertIn("No space left", state["persistence_error"])
                for pid, birth in identities:
                    self.assertFalse(PROFILE.process_running(pid, birth))
            finally:
                for capture in session.captures:
                    capture.stop("test_cleanup")

    def test_perf_observation_and_checkpoint_failure_still_stops_owned_process(self):
        with tempfile.TemporaryDirectory() as temporary:
            capture = PROFILE.CommandProfiler(temporary, {}, os.getpid(), enabled=True, spec={"name": "perf", "mode": "stat"})
            capture.state.update(status="collecting", target_starttime_ticks=PROFILE.process_start_ticks(os.getpid()), ready_monotonic_ns=1)
            capture.process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                               start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            (Path(temporary) / "perf.stat").write_text("1 task-clock\n")
            try:
                full = OSError(errno.ENOSPC, "No space left on device")
                with patch.object(capture, "observe_processes", side_effect=full), \
                        patch.object(capture, "checkpoint", side_effect=full), patch.object(capture, "control_command"):
                    state = capture.stop()
                self.assertEqual(state["status"], "partial")
                self.assertTrue(state["termination_confirmed"])
                self.assertIsNotNone(capture.process.poll())
                self.assertTrue(any("process/symbol observation" in error for error in state["stop_errors"]))
                self.assertTrue(any("checkpoint" in error for error in state["stop_errors"]))
            finally:
                if capture.process.poll() is None:
                    os.killpg(capture.process.pid, signal.SIGKILL)
                    capture.process.wait(timeout=5)

    def abandoned_state(self, process):
        return {"status": "collecting", "session_state": "collecting", "collector_pid": 2 ** 30,
                "collector_starttime_ticks": 1, "collector_stopped": False,
                "boot_id": PROFILE.capture_environment()["boot_id"],
                "tools": [{"name": "perf", "status": "collecting", "termination_confirmed": False,
                           "perf_pid": process.pid, "perf_starttime_ticks": PROFILE.process_start_ticks(process.pid)}]}

    def test_absent_collector_never_signals_live_tool_and_confirms_only_after_exit(self):
        with tempfile.TemporaryDirectory() as temporary:
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
            try:
                state = self.abandoned_state(process)
                (Path(temporary) / PROFILE.INDEX).write_text(json.dumps(state))
                args = SimpleNamespace(output=temporary, compact_receipt=False)
                with patch.object(PROFILE.os, "kill") as kill, patch.object(PROFILE, "print_receipt") as printed:
                    self.assertEqual(PROFILE.cli_stop(args), 1)
                    blocked = printed.call_args.args[1]
                    self.assertTrue(blocked["collector_stopped"])
                    self.assertFalse(blocked["tools_stopped"])
                    self.assertEqual(blocked["status"], "partial")
                    self.assertIsNone(process.poll())
                    kill.assert_not_called()
                process.terminate(); process.wait(timeout=5)
                with patch.object(PROFILE.os, "kill") as kill, patch.object(PROFILE, "print_receipt") as printed:
                    self.assertEqual(PROFILE.cli_stop(args), 1)
                    confirmed = printed.call_args.args[1]
                    self.assertTrue(confirmed["collector_stopped"])
                    self.assertTrue(confirmed["tools_stopped"])
                    self.assertTrue(confirmed["perf_stopped"])
                    self.assertEqual(confirmed["status"], "partial")
                    self.assertNotIn("stop_recovery_error", confirmed)
                    kill.assert_not_called()
            finally:
                if process.poll() is None:
                    process.kill(); process.wait(timeout=5)

    def test_reused_collector_pid_and_unknown_tool_birth_do_not_grant_signal_authority(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = self.abandoned_state(SimpleNamespace(pid=os.getpid()))
            state.update(collector_pid=os.getpid(), collector_starttime_ticks=PROFILE.process_start_ticks(os.getpid()) + 1)
            state["tools"][0].pop("perf_starttime_ticks")
            (Path(temporary) / PROFILE.INDEX).write_text(json.dumps(state))
            with patch.object(PROFILE.os, "kill") as kill, patch.object(PROFILE, "print_receipt") as printed:
                self.assertEqual(PROFILE.cli_stop(SimpleNamespace(output=temporary, compact_receipt=False)), 1)
                self.assertTrue(printed.call_args.args[1]["collector_stopped"])
                self.assertFalse(printed.call_args.args[1]["tools_stopped"])
                kill.assert_not_called()

    def test_absent_tool_leader_does_not_hide_a_live_native_group_member(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = "import os,sys,time\nsys.stdin.readline()\npid=os.fork()\nif pid: print(pid,flush=True)\nelse: time.sleep(60)\n"
            leader = subprocess.Popen([sys.executable, "-c", source], start_new_session=True,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            child = None
            try:
                state = self.abandoned_state(leader)
                leader.stdin.write("fork\n"); leader.stdin.flush()
                child = int(leader.stdout.readline())
                child_birth = PROFILE.process_start_ticks(child)
                leader.wait(timeout=5)
                result = PROFILE.abandoned_collector_receipt(temporary, state)
                self.assertTrue(result["collector_stopped"])
                self.assertFalse(result["tools_stopped"])
                self.assertIn(child, [entry["pid"] for entry in result["tools"][0]["remaining_processes"]])
                self.assertTrue(PROFILE.process_running(child, child_birth))
            finally:
                try:
                    os.killpg(leader.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                leader.wait(timeout=5)
                leader.stdin.close(); leader.stdout.close()

    def test_uncheckpointed_native_invocation_keeps_abandoned_cleanup_unconfirmed(self):
        with tempfile.TemporaryDirectory() as temporary:
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                       cwd=temporary, start_new_session=True)
            try:
                state = self.abandoned_state(process)
                state["tools"] = []
                result = PROFILE.abandoned_collector_receipt(temporary, state)
                self.assertFalse(result["tools_stopped"])
                self.assertIn(process.pid, [entry["pid"] for entry in result["remaining_collector_processes"]])
                self.assertIsNone(process.poll())
            finally:
                process.kill(); process.wait(timeout=5)

    def test_abandoned_startup_without_complete_identity_set_remains_blocked(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = self.abandoned_state(SimpleNamespace(pid=os.getpid()))
            state.update(session_state="starting", tools=[])
            result = PROFILE.abandoned_collector_receipt(temporary, state)
            self.assertFalse(result["tools_stopped"])
            self.assertIn("complete tool identity", result["stop_recovery_error"])

    def test_zombie_leader_with_live_native_thread_keeps_cleanup_unconfirmed(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = "import ctypes,threading,time\nthreading.Thread(target=time.sleep,args=(60,)).start()\nprint('READY',flush=True)\nctypes.CDLL(None).pthread_exit(None)\n"
            process = subprocess.Popen([sys.executable, "-c", source], cwd=temporary, start_new_session=True,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(), "READY")
                state = self.abandoned_state(process)
                deadline = time.monotonic() + 5
                while Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                    self.assertLess(time.monotonic(), deadline, "native leader did not enter zombie state")
                    time.sleep(.02)
                result = PROFILE.abandoned_collector_receipt(temporary, state)
                self.assertFalse(result["tools_stopped"])
                self.assertIn(process.pid, [entry["pid"] for entry in result["tools"][0]["remaining_processes"]])
                self.assertIn(process.pid, [entry["pid"] for entry in result["remaining_collector_processes"]])
            finally:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
                process.stdout.close()

    def test_stop_receipt_enospc_preserves_independent_exit_confirmation(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = {"status": "completed", "collector_pid": 2 ** 30, "collector_starttime_ticks": 1,
                     "tools_stopped": True, "perf_stopped": True}
            with patch.object(Path, "write_text", side_effect=OSError(errno.ENOSPC, "No space left on device")):
                result = PROFILE.stopped_receipt(temporary, state)
            self.assertTrue(result["collector_stopped"])
            self.assertTrue(result["tools_stopped"])
            self.assertEqual(result["status"], "partial")
            self.assertIn("stop receipt", result["persistence_error"])

    def test_successful_cleanup_does_not_erase_a_poll_failure(self):
        class BrokenPoll:
            def __init__(self, *args):
                pass
            def start(self):
                return {"status": "running", "termination_confirmed": False}
            def poll(self):
                raise RuntimeError("observation failed")
            def stop(self, reason="owner_requested"):
                return {"status": "completed", "termination_confirmed": True}
        with tempfile.TemporaryDirectory() as temporary, patch.object(PROFILE, "tools_module", return_value=SimpleNamespace(ToolCapture=BrokenPoll)):
            session = PROFILE.ProfileSession(self.session_args(temporary, {"tools": [{"name": "vmstat"}]}))
            session.start()
            self.assertEqual(session.poll()["status"], "partial")
            state = session.stop()
            self.assertEqual(state["status"], "partial")
            self.assertTrue(state["tools_stopped"])
            self.assertIn("observation failed", state["tools"][0]["error"])

    def test_artifact_index_excludes_staged_code_private_config_and_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("config.json", "collector.py", "profiling_tools.py", "profiling_launch.py", "launcher.py", "raw.log", PROFILE.INDEX):
                (root / name).write_text("evidence")
            (root / "outside").symlink_to("/etc/passwd")
            self.assertEqual(set(PROFILE.artifact_index(root)), {"raw.log"})

    def test_startup_coverage_requires_native_readiness_observed_exec_and_non_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.session_args(temporary, {"tools": []})
            args.launch_directory = temporary
            session = PROFILE.ProfileSession(args)
            session.state["launch_gate"] = {"phase": "exec_requested", "exec_requested_monotonic_ns": 20,
                                            "exec_observed_monotonic_ns": 21}
            session.state["tools"] = [
                {"name": "perf", "spec": {}, "native_ready": True, "ready_monotonic_ns": 10},
                {"name": "vmstat", "spec": {}, "native_ready": False, "ready_monotonic_ns": 10},
                {"name": "iostat", "spec": {}, "native_ready": True, "ready_monotonic_ns": 30},
                {"name": "numastat", "spec": {}, "mode": "snapshot", "native_ready": True, "ready_monotonic_ns": 10},
            ]
            session.startup_coverage()
            self.assertEqual([item["initialization_covered"] for item in session.state["tools"]], [True, False, False, False])
            self.assertEqual(session.state["tools"][3]["startup_coverage"], "pre_exec_snapshot")
            self.assertEqual(session.state["startup_coverage"], "partial")
            session.state["launch_gate"]["phase"] = "exec_failed"
            session.startup_coverage()
            self.assertFalse(any(item["initialization_covered"] for item in session.state["tools"]))

    def test_compact_cli_receipt_preserves_large_index_without_false_cleanup_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.session_args(temporary, {"tools": [], "identity": {"large_metadata": "x" * (128 * 1024)}})
            command = [sys.executable, "-I", str(SOURCE)]
            try:
                started = subprocess.run(command + ["start", "--output", args.output, "--pid", str(args.pid),
                                         "--run-id", "r", "--task-id", "t", "--config", args.config, "--compact-receipt"],
                                         capture_output=True, text=True, timeout=20)
                self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                ready = json.loads(started.stdout)
                self.assertEqual(ready["session_state"], "collecting")
                self.assertLess(len(started.stdout), 1024)
                self.assertGreater((Path(args.output) / PROFILE.INDEX).stat().st_size, 64 * 1024)
                stopped = subprocess.run(command + ["stop", "--output", args.output, "--compact-receipt"],
                                         capture_output=True, text=True, timeout=20)
                self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
                receipt = json.loads(stopped.stdout)
                self.assertTrue(receipt["collector_stopped"])
                self.assertTrue(receipt["tools_stopped"])
                self.assertLess(len(stopped.stdout), 1024)
                complete = json.loads(Path(receipt["index_path"]).read_text())
                self.assertEqual(len(complete["binding"]["large_metadata"]), 128 * 1024)
            finally:
                if PROFILE.read_index(args.output):
                    subprocess.run(command + ["stop", "--output", args.output, "--compact-receipt"],
                                   capture_output=True, timeout=20)

    def test_disabled_has_no_files_or_process(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "not-created"
            collector = PROFILE.CommandProfiler(path, {}, os.getpid())
            self.assertEqual(collector.start()["status"], "disabled")
            self.assertEqual(collector.stop()["status"], "disabled")
            self.assertFalse(path.exists())

    def test_missing_perf_is_observation_failure_with_no_zero_loss_claim(self):
        with tempfile.TemporaryDirectory() as temporary:
            collector = PROFILE.CommandProfiler(temporary, {"run_id": "r", "task_id": "t"}, os.getpid(),
                                                enabled=True, perf_binary="/aries-no-perf")
            state = collector.start()
            self.assertEqual(state["status"], "unavailable")
            self.assertIn("FileNotFoundError", state["startup_error"])
            self.assertTrue(state["perf_stopped"])
            self.assertIsNone(state["lost_samples"])
            self.assertEqual(json.loads((Path(temporary) / PROFILE.INDEX).read_text()), state)

    def test_stale_target_identity_never_launches_perf(self):
        with tempfile.TemporaryDirectory() as temporary:
            collector = PROFILE.CommandProfiler(temporary, {}, os.getpid(), enabled=True,
                                                expected_start_ticks=PROFILE.process_start_ticks(os.getpid()) + 1)
            self.assertEqual(collector.start()["status"], "unavailable")
            self.assertIsNone(collector.process)
            self.assertTrue(collector.state["perf_stopped"])

    def test_missing_target_still_records_collector_cleanup_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            collector = PROFILE.CommandProfiler(temporary, {}, 2 ** 30, enabled=True)
            state = collector.start()
            self.assertEqual(state["status"], "unavailable")
            self.assertEqual(state["collector_pid"], os.getpid())
            self.assertTrue(state["perf_stopped"])

    @unittest.skipUnless(os.environ.get("ARIES_TEST_REAL_PERF") == "1", "real perf explicitly selected on ECS")
    def test_real_perf_natural_parent_then_descendant_exit(self):
        source = """
import subprocess,sys,time
print('READY',flush=True)
sys.stdin.readline()
child=subprocess.Popen([sys.executable,'-c','import time; end=time.monotonic()+1.2\\nwhile time.monotonic()<end: pass'])
print(child.pid,flush=True)
time.sleep(0.4)
"""
        with tempfile.TemporaryDirectory() as temporary:
            target = subprocess.Popen([sys.executable, "-u", "-c", source], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            capture = PROFILE.CommandProfiler(temporary, {}, target.pid, enabled=True)
            try:
                self.assertEqual(target.stdout.readline().strip(), "READY")
                self.assertEqual(capture.start()["status"], "collecting")
                target.stdin.write("run\n")
                target.stdin.flush()
                child_pid = int(target.stdout.readline().strip())
                deadline = time.monotonic() + 10
                while not capture.finished and time.monotonic() < deadline:
                    capture.poll()
                    time.sleep(0.05)
                self.assertTrue(capture.finished, capture.state)
                self.assertEqual(capture.state["status"], "completed", capture.state)
                self.assertEqual(capture.state["exit_classification"], "observed_target_set_exited")
                self.assertIn(child_pid, [item["pid"] for item in capture.state["observed_processes"]])
                target.wait(timeout=5)
                self.assertEqual(target.returncode, 0)
            finally:
                capture.stop()
                if target.poll() is None:
                    target.kill()
                target.communicate(timeout=5)

    @unittest.skipUnless(os.environ.get("ARIES_TEST_REAL_PERF") == "1", "real perf explicitly selected on ECS")
    def test_real_perf_stat_and_per_file_output_limit(self):
        for spec, maximum, expected in (({"name": "perf", "mode": "stat"}, PROFILE.DEFAULT_MAX_FILE_BYTES, "completed"),
                                        ({"name": "perf", "mode": "stat", "scope": "guest"}, PROFILE.DEFAULT_MAX_FILE_BYTES, "completed"),
                                        ({"name": "perf", "scope": "guest"}, PROFILE.DEFAULT_MAX_FILE_BYTES, "completed"),
                                        ({"name": "perf"}, 16384, "limited")):
            with self.subTest(spec=spec), tempfile.TemporaryDirectory() as temporary:
                target = subprocess.Popen([sys.executable, "-c", "import time; end=time.monotonic()+10\nwhile time.monotonic()<end: pass"])
                capture = PROFILE.CommandProfiler(temporary, {}, target.pid, enabled=True, spec=spec, max_file_bytes=maximum)
                try:
                    state = capture.start()
                    if expected != "limited":
                        self.assertEqual(state["status"], "collecting", state)
                        time.sleep(0.2)
                    else:
                        deadline = time.monotonic() + 5
                        while not capture.finished and time.monotonic() < deadline:
                            capture.poll()
                            time.sleep(0.05)
                    state = capture.stop()
                    if expected == "limited":
                        self.assertIn(state["status"], ("partial", "unavailable"), state)
                        self.assertTrue(state["truncated"])
                        self.assertEqual(state["output_limit_reason"], "RLIMIT_FSIZE")
                    else:
                        self.assertEqual(state["status"], expected, state)
                    self.assertTrue(state["termination_confirmed"])
                    self.assertIsNone(target.poll())
                    self.assertTrue(all(info["bytes"] <= maximum for name, info in state["artifacts"].items()
                                        if name.startswith("perf.")), state["artifacts"])
                finally:
                    capture.stop()
                    target.kill()
                    target.wait(timeout=5)

    @unittest.skipUnless(os.environ.get("ARIES_TEST_REAL_PERF") == "1", "real perf explicitly selected on ECS")
    def test_root_attach_to_uid60000_threads_descendants_and_cli_stop(self):
        self.assertEqual(os.geteuid(), 0)
        self.assertIsNotNone(shutil.which("perf"))
        target_source = r'''
import os,queue,subprocess,sys,threading,time
jobs=queue.Queue()
def burn():
    end=time.monotonic()+0.5
    while time.monotonic()<end: pass
def thread():
    os.write(1,f'THREAD {threading.get_native_id()}\n'.encode())
    while jobs.get() is not None:
        burn();os.write(1,b'THREAD_DONE\n')
worker=threading.Thread(target=thread)
worker.start()
os.write(1,f'READY {os.getpid()} {os.getuid()}\n'.encode())
for command in sys.stdin:
    if command.strip()=='run':
        jobs.put(True)
        child=subprocess.Popen([sys.executable,'-c',
          'import time;end=time.monotonic()+0.5\nwhile time.monotonic()<end: pass'])
        os.write(1,f'CHILD {child.pid}\n'.encode())
        child.wait();os.write(1,b'CHILD_DONE\n')
    elif command.strip()=='exit':
        break
jobs.put(None);worker.join()
'''
        with tempfile.TemporaryDirectory() as temporary:
            capture = Path(temporary) / "capture"
            def drop_uid():
                os.setgroups([])
                os.setgid(60000)
                os.setuid(60000)
            target = subprocess.Popen([sys.executable, "-u", "-c", target_source], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                      preexec_fn=drop_uid, cwd="/tmp")
            try:
                header = [target.stdout.readline().strip(), target.stdout.readline().strip()]
                if not all(header):
                    self.fail(str(header) + target.stderr.read())
                thread_id = int(next(line.split()[1] for line in header if line.startswith("THREAD ")))
                self.assertTrue(any(line == f"READY {target.pid} 60000" for line in header), header)
                started = subprocess.run([sys.executable, str(SOURCE), "start", "--pid", str(target.pid),
                                          "--expected-start-ticks", str(PROFILE.process_start_ticks(target.pid)),
                                          "--output", str(capture), "--run-id", "test-run", "--task-id", "test-task",
                                          "--placement", "embedded"], capture_output=True, text=True, timeout=30)
                self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                ready = json.loads(started.stdout)
                self.assertEqual(ready["status"], "collecting")
                self.assertIn(thread_id, ready["attached_tids"])
                self.assertEqual(ready["target_role"], "harness")
                target.stdin.write("run\n")
                target.stdin.flush()
                output = [target.stdout.readline().strip() for _ in range(3)]
                child_pid = int(next(line.split()[1] for line in output if line.startswith("CHILD ")))
                self.assertIn("THREAD_DONE", output)
                self.assertIn("CHILD_DONE", output)
                stopped = subprocess.run([sys.executable, str(SOURCE), "stop", "--output", str(capture)],
                                         capture_output=True, text=True, timeout=110)
                self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
                result = json.loads(stopped.stdout)
                self.assertEqual(result["status"], "completed")
                self.assertTrue(result["collector_stopped"])
                self.assertTrue(result["perf_stopped"])
                self.assertEqual(result["decode_returncode"], 0)
                script = (capture / "perf.script").read_text()
                self.assertRegex(script, rf"{target.pid}/{thread_id}\s+\d+\.\d+:.*cpu-clock:")
                self.assertRegex(script, rf"{child_pid}/{child_pid}\s+\d+\.\d+:.*cpu-clock:")
                self.assertIn(f"PERF_RECORD_FORK({child_pid}:{child_pid})", script)
                self.assertFalse(PROFILE.process_running(result["perf_pid"], result["perf_starttime_ticks"]))
                # Collector stop must not signal the target or change its stdout/exit semantics.
                self.assertIsNone(target.poll())
                target.stdin.write("exit\n")
                target.stdin.flush()
                target.wait(timeout=10)
                self.assertEqual(target.returncode, 0)
                repeat = subprocess.run([sys.executable, str(SOURCE), "stop", "--output", str(capture)],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(repeat.returncode, 0, repeat.stdout)
            finally:
                state = PROFILE.read_index(capture)
                if state and state.get("status") in ("collecting", "starting"):
                    subprocess.run([sys.executable, str(SOURCE), "stop", "--output", str(capture)],
                                   capture_output=True, timeout=110)
                if target.poll() is None:
                    target.kill()
                target.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
