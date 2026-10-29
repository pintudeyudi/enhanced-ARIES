"""Synthetic evidence tests; no network, processes or cloud workload execution."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import performance_report as report


class PerformanceReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ident = {"run_id": "run-1", "task_id": "task-1", "session_id": "session-1",
                      "request_id": "request-1", "tool_call_id": "call-1", "identity_status": "known"}
        self.write("run-result.json", {"run_id": "run-1", "duration": 1000,
                    "tasks": [{"task_id": "task-1", "timing": {"runtime_execution_duration": 900}}]})
        self.tools()
        self.worker()
        self.process()
        self.model()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, value, lines=False):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = ("".join(json.dumps(v) + "\n" for v in value) if lines else json.dumps(value)).encode()
        path.write_bytes(data)
        return data

    def modify(self, name, fn):
        path = self.root / name
        value = json.loads(path.read_text())
        fn(value)
        self.write(name, value)

    def tools(self, duplicate=False):
        raw = self.write("task-1/harness/native-spans/trace.jsonl", [{"private": "do-not-expose-native-output"}], True)
        span = {"file": "trace.jsonl", "line": 1, "trace_id": "trace-1", "span_id": "span-1",
                "start_time_unix_nano": "100", "end_time_unix_nano": "200", "authoritative_tool": True,
                "matched_attempt": True, "native_status_code": 1, "native_session_id": "session-1",
                "native_request_id": "request-1", "tool_call_id": "call-1", "tool_name": "bash"}
        spans = [span]
        if duplicate:
            spans.append({**span, "span_id": "span-2"})
        self.write("task-1/harness/native-spans-index.json", {
            "native_session_id": "session-1", "native_request_id": "request-1", "coverage": "complete",
            "truncated": False, "invalid_records": 0, "matched_authoritative_tool_spans": len(spans),
            "files": [{"name": "trace.jsonl", "retained_bytes": len(raw), "retained_sha256": hashlib.sha256(raw).hexdigest()}], "spans": spans})

    def worker(self, missing_end=False, conflict=False, expected=1):
        rows = []
        for event, mono in [("invocation_start", 10), ("invocation_returned", 30), ("invocation_terminal", 50)]:
            if missing_end and event == "invocation_terminal":
                continue
            rows.append({"sequence": len(rows) + 1, "event": event, "clock_domain": "worker-clock",
                         "monotonic_ns": mono, "invocation_id": "inv-1", "identity": dict(self.ident),
                         "operation": {"kind": "shell", "method": "execute"}, "outcome": "returned", "exit_code": 7})
        if conflict:
            rows[-1]["identity"]["session_id"] = "other-session"
        self.write("task-1/bridge/remote-worker-events.jsonl", rows, True)
        self.write("task-1/bridge/remote-worker-index.json", {"run_id": "run-1", "task_id": "task-1",
                   "clock": {"clock_domain": "worker-clock"}, "admitted": expected, "terminal": 0 if missing_end else 1,
                   "active": 0, "attempted": len(rows), "written": len(rows), "dropped": 0,
                   "write_failures": 0, "index_write_failures": 0})

    def process(self, missing_exit=False, spawn_failed=False, different_clock=False, exit_code=7):
        points = [("spawn_requested", 100), ("connection_made", 110), ("spawn_return", 112),
                  ("child_exit", 140), ("stdout_closed", 141), ("stderr_closed", 142)]
        if spawn_failed:
            points = [("spawn_requested", 100), ("spawn_failed", 110)]
        rows = []
        for name, mono in points:
            if missing_exit and name == "child_exit":
                continue
            row = {"sequence": len(rows) + 1, "event": name, "monotonic_ns": mono,
                   "clock_domain": "process-clock", "process_id": "process-1",
                   "identity": {**self.ident, "invocation_id": "inv-1"}}
            if name == "child_exit":
                row["returncode"] = exit_code
                if different_clock:
                    row["clock_domain"] = "other-clock"
            rows.append(row)
        raw = self.write("task-1/bridge/jiuwen-process-events.jsonl", rows, True)
        self.write("task-1/bridge/jiuwen-process-index.json", {
            "binding": {"run_id": "run-1", "task_id": "task-1"}, "clock": {"clock_domain": "process-clock"},
            "observer_closed": True, "pending_processes": 0,
            "written_bytes": len(raw), "ledger_sha256": hashlib.sha256(raw).hexdigest(),
            "counters": {"spawn_attempted": 1, "started": 0 if spawn_failed else 1, "exited": 0 if missing_exit or spawn_failed else 1,
                         "events_attempted": len(rows), "events_written": len(rows), "dropped": 0, "write_failed": 0,
                         "index_write_failed": 0, "late_events": 0, "identity_failed": 0}})

    def model(self, missing_end=False):
        ident = {"run_id": "run-1", "attempt_id": "run-1/task-1", "session_id": "model-session"}
        rows = [{"event": "request_started", "model_request_instance_id": "model-http-1", "identity": ident, "turn": 0},
                {"event": "frame_sent", "payload": "secret-model-reasoning-" * 10000},
                {"event": "request_finished", "model_request_instance_id": "model-http-1", "identity": ident,
                 "turn": 0, "duration_ns": 600, "status": "failed", "response": "secret-final-answer"}]
        if missing_end:
            rows.pop()
        self.write("task-1/model/events.jsonl", rows, True)
        self.write("task-1/model/request-boundaries-index.json", {"identity": ident, "requests_received": 1})

    def build(self):
        return report.build_report(self.root, {"id": "console-1", "native_run_id": "run-1"})

    def test_distinct_layer_measurements_and_failed_exit_preserved(self):
        r = self.build()
        self.assertEqual(r["summary"]["runtime_ns"], 1000)
        self.assertEqual(r["summary"]["model"]["sum_ns"], 600)
        self.assertEqual(r["tools"][0]["native_duration_ns"], 100)
        self.assertEqual(r["tools"][0]["worker_duration_ns"], 40)
        self.assertEqual(r["tools"][0]["command_duration_ns"], 30)
        self.assertEqual(r["tools"][0]["exit_codes"], [7])
        self.assertEqual(r["summary"]["commands"]["failed_count"], 1)
        self.assertEqual(r["summary"]["model"]["failed_count"], 1)
        self.assertEqual(r["commands"][0]["worker_association_status"], "exact_id")

    def test_no_secrets_or_raw_payload_in_projection(self):
        r = json.dumps(self.build())
        for forbidden in ("secret-model", "secret-final", "do-not-expose", "payload", "response"):
            self.assertNotIn(forbidden, r)

    def test_unfinished_model_keeps_denominator_and_null(self):
        self.model(missing_end=True)
        r = self.build()
        self.assertIsNone(r["model_requests"][0]["duration_ns"])
        self.assertEqual(r["summary"]["model"]["count"], 1)
        self.assertIsNone(r["summary"]["model"]["sum_ns"])

    def test_missing_exit_is_not_zero_or_worker_duration(self):
        self.process(missing_exit=True)
        r = self.build()
        self.assertIsNone(r["commands"][0]["duration_ns"])
        self.assertIsNone(r["tools"][0]["command_duration_ns"])
        self.assertEqual(r["tools"][0]["worker_duration_ns"], 40)

    def test_spawn_failure_stays_in_denominator(self):
        self.process(spawn_failed=True)
        r = self.build()
        self.assertEqual(r["commands"][0]["status"], "spawn_failed")
        self.assertEqual(r["summary"]["commands"]["count"], 1)
        self.assertEqual(r["summary"]["commands"]["failed_count"], 1)

    def test_cross_clock_process_is_never_subtracted(self):
        self.process(different_clock=True)
        self.assertIsNone(self.build()["commands"][0]["duration_ns"])

    def test_process_hash_mismatch_rejects_measurement(self):
        self.modify("task-1/bridge/jiuwen-process-index.json", lambda x: x.update(ledger_sha256="bad"))
        self.assertIsNone(self.build()["commands"][0]["duration_ns"])

    def test_worker_missing_terminal_is_retained(self):
        self.worker(missing_end=True)
        r = self.build()
        self.assertEqual(len(r["worker_calls"]), 1)
        self.assertIsNone(r["worker_calls"][0]["duration_ns"])
        self.assertEqual(r["worker_calls"][0]["status"], "incomplete")

    def test_conflicting_worker_identity_not_paired(self):
        self.worker(conflict=True)
        r = self.build()
        self.assertIsNone(r["worker_calls"][0]["duration_ns"])
        self.assertEqual(r["worker_calls"][0]["association_status"], "conflicting_identity")
        self.assertIsNone(r["tools"][0]["command_duration_ns"])

    def test_independent_admission_denominator_detects_missing_call(self):
        self.worker(expected=2)
        cov = next(c for c in self.build()["coverage"] if c["source"] == "sandbox_worker")
        self.assertEqual((cov["expected_count"], cov["observed_count"], cov["status"]), (2, 1, "partial"))

    def test_duplicate_native_tool_identity_does_not_attach_worker(self):
        self.tools(duplicate=True)
        r = self.build()
        self.assertEqual(r["worker_calls"][0]["association_status"], "ambiguous_native_tool")
        self.assertTrue(all(t["worker_duration_ns"] is None for t in r["tools"]))

    def test_exact_identity_requires_session_not_just_tool_call(self):
        self.modify("task-1/harness/native-spans-index.json", lambda x: (x.update(native_session_id="other"), x["spans"][0].update(native_session_id="other")))
        r = self.build()
        self.assertEqual(r["worker_calls"][0]["association_status"], "native_tool_not_found")
        self.assertIsNone(r["tools"][0]["command_duration_ns"])

    def test_wrong_run_binding_rejected(self):
        r = report.build_report(self.root, {"native_run_id": "other-run"})
        self.assertEqual(r["status"], "unavailable")
        self.assertEqual(r["tools"], [])

    def test_native_span_source_hash_rejected(self):
        (self.root / "task-1/harness/native-spans/trace.jsonl").write_text("changed")
        self.assertIsNone(self.build()["tools"][0]["native_duration_ns"])

    def test_symlink_leaf_rejected_even_within_root(self):
        path = self.root / "task-1/bridge/jiuwen-process-events.jsonl"
        other = path.with_name("real.jsonl")
        path.rename(other)
        path.symlink_to(other)
        r = self.build()
        self.assertEqual(r["commands"], [])
        self.assertTrue(any("unsafe" in w for w in r["warnings"]))

    def test_symlink_parent_rejected(self):
        path = self.root / "task-1/bridge"
        other = path.with_name("real-bridge")
        path.rename(other)
        path.symlink_to(other)
        self.assertEqual(self.build()["worker_calls"], [])

    def test_limit_rejects_oversized_file_without_guessing(self):
        with patch.object(report, "MAX_FILE", 100):
            r = self.build()
        self.assertEqual(r["model_requests"], [])
        self.assertIsNone(r["summary"]["model"]["sum_ns"])

    def test_missing_all_measurements_returns_null_not_zero(self):
        self.write("run-result.json", {"run_id": "run-1", "tasks": []})
        r = self.build()
        self.assertEqual(r["status"], "unavailable")
        self.assertIsNone(r["summary"]["runtime_ns"])
        self.assertIsNone(r["summary"]["commands"]["sum_ns"])

    def test_path_traversal_task_is_ignored(self):
        self.write("run-result.json", {"run_id": "run-1", "tasks": [{"task_id": "../outside"}]})
        self.assertEqual(self.build()["tools"], [])

    def test_sampled_native_archive_is_not_full_coverage(self):
        self.modify("task-1/harness/native-spans-index.json", lambda x: x.update(coverage="partial"))
        r = self.build()
        cov = next(c for c in r["coverage"] if c["source"] == "native_tool_spans")
        self.assertEqual(cov["status"], "partial")
        self.assertEqual(cov["integrity_status"], "complete")
        self.assertEqual(r["status"], "partial")

    def test_malformed_span_fields_do_not_crash_or_produce_duration(self):
        self.modify("task-1/harness/native-spans-index.json", lambda x: x["spans"][0].update(file={"bad": 1}, trace_id=[]))
        r = self.build()
        self.assertIsNone(r["tools"][0]["duration_ns"])
        self.assertEqual(r["status"], "partial")

    def test_unstarted_attempt_stays_in_report(self):
        self.modify("run-result.json", lambda x: x.update(attempts=[{
            "attempt_id": "run-1/unstarted-1", "occurrence_id": "unstarted-1", "executed": False,
            "status": "not_started", "cleanup_status": "not_needed"}]))
        r = self.build()
        self.assertFalse(r["attempts"][0]["executed"])
        self.assertIsNone(r["attempts"][0]["duration_ns"])

    def test_wrong_native_attempt_session_rejects_time(self):
        self.modify("run-result.json", lambda x: x.update(attempts=[{
            "attempt_id": "run-1/task-1", "occurrence_id": "task-1", "agent_session_id": "wrong-session"}]))
        self.assertIsNone(self.build()["tools"][0]["native_duration_ns"])


if __name__ == "__main__":
    unittest.main()
