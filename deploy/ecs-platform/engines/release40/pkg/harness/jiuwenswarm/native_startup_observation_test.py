"""ECS-only bounded startup observer tests; no model or cloud dependency."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import native_startup_observation as subject


class StartupObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "startup-observation.json"
        self.binding = dict(run_id="fixture-run", task_id="fixture-task")

    def read(self):
        return json.loads(self.path.read_bytes())

    def test_partial_and_complete_finite_milestones(self):
        observer = subject.begin(self.path, self.binding)
        partial = self.read()
        self.assertEqual([p["name"] for p in partial["events"]], ["bootstrap_entered"])
        self.assertNotIn("before_ws_start", self.path.read_text())
        for name in subject.NAMES[1:]:
            observer.mark(name)
        result = self.read()
        self.assertEqual([p["sequence"] for p in result["events"]], list(range(1, 16)))
        self.assertEqual([p["name"] for p in result["events"]], list(subject.NAMES))
        self.assertEqual(result["recording_errors"], 0)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result["origin_monotonic_ns"], result["anchor_before_monotonic_ns"] +
                         (result["anchor_after_monotonic_ns"] - result["anchor_before_monotonic_ns"]) // 2)

    def test_write_failure_and_duplicate_are_observation_only(self):
        observer = subject.begin(self.path, self.binding)
        with patch.object(observer, "_save", side_effect=OSError("private exception payload")):
            observer.mark("native_utils_import_started")
        observer.mark("native_utils_import_finished")
        observer.mark("native_utils_import_finished")
        result = self.read()
        self.assertEqual(result["recording_errors"], 2)
        self.assertEqual(len(result["events"]), 3)
        self.assertNotIn("private exception payload", self.path.read_text())
        self.assertNotIn("before_ws_start", self.path.read_text())

    def test_resume_rejects_different_identity_and_pid(self):
        subject.begin(self.path, self.binding)
        with self.assertRaises(ValueError):
            subject.StartupObservation(self.path, dict(run_id="other", task_id="fixture-task"), resume=True)
        with patch.object(subject.os, "getpid", return_value=os.getpid()+1), self.assertRaises(ValueError):
            subject.StartupObservation(self.path, self.binding, resume=True)

    def test_same_pid_clock_survives_actual_exec(self):
        # Re-exec a real child interpreter; no mock may manufacture the clock continuity.
        code = """
import importlib.util,json,os,sys
spec=importlib.util.spec_from_file_location('startup',sys.argv[1])
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
binding={'run_id':'fixture-run','task_id':'fixture-task'}
o=m.StartupObservation(sys.argv[2],binding,resume=True)
o.mark('native_extension_entered')
"""
        first = """
import importlib.util,json,os,sys
spec=importlib.util.spec_from_file_location('startup',sys.argv[1])
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
o=m.begin(sys.argv[2],{'run_id':'fixture-run','task_id':'fixture-task'})
o.mark('agentserver_exec_requested')
os.execv(sys.executable,[sys.executable,'-c',sys.argv[3],sys.argv[1],sys.argv[2]])
"""
        subprocess.run([sys.executable, "-c", first, subject.__file__, str(self.path), code], check=True, timeout=20)
        result = self.read()
        self.assertEqual([p["name"] for p in result["events"]],
                         ["bootstrap_entered", "agentserver_exec_requested", "native_extension_entered"])
        self.assertEqual(result["recording_errors"], 0)
        self.assertGreater(result["events"][2]["offset_ns"], result["events"][1]["offset_ns"])


if __name__ == "__main__":
    unittest.main()
