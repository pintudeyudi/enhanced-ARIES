"""Remote-Linux integration fixtures; no CLI, cluster or cloud calls are made."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from server import APIError, Engine, make_server


SECRET = "never-expose-observation-secret-938127"


class ObservabilityAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps({"profiles": [], "environment": {}, "prompt_templates": []}))
        self.engine = Engine(catalog, self.root / "runs", environment={"CLOUD_API_TOKEN": SECRET}, check_port=0)
        self.engine.history_at = time.monotonic()
        self.http = None
        self.thread = None

    def tearDown(self):
        if self.http:
            self.http.shutdown()
            self.http.server_close()
            self.thread.join(2)
        # Jobs are metadata fixtures, never started; do not invoke shutdown's
        # cancellation/save path on intentionally incomplete in-memory states.
        self.temp.cleanup()

    def job(self, ident="console-observe-1", status="completed", native=True):
        output = self.engine.runs_root / ident / "results"
        output.mkdir(parents=True)
        job = {"id": ident, "status": status, "source": "console", "output_dir": str(output),
               "created_at": "2026-10-29T00:00:00Z", "started_at": "2026-10-29T00:00:00Z",
               "checks": {"model": "pending"}, "artifacts": []}
        run_root = output / "native-1"
        if native:
            (run_root / "performance").mkdir(parents=True)
            (run_root / "performance" / "runner-events.jsonl").write_text(
                '{"event_type":"operation_started","operation":"agent.run","operation_id":"run-1"}\n')
        if native and status in {"completed", "succeeded", "failed", "canceled"}:
            result = {"run_id": "native-1", "tasks": [], "duration": 1000000000}
            (run_root / "run-result.json").write_text(json.dumps(result))
            job.update(result_path=str(run_root / "run-result.json"), native_run_id="native-1",
                       duration_seconds=1, finished_at="2026-10-29T00:00:01Z")
        self.engine.jobs[ident] = job
        return job, run_root

    def request(self, path):
        if not self.http:
            self.http = make_server(self.engine, None, "https://console.example", port=0)
            self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
            self.thread.start()
        connection = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
        connection.request("GET", path)
        response = connection.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return result

    def test_current_native_root_found_before_result_exists(self):
        job, root = self.job(status="running")
        self.assertEqual(self.engine.native_root(job), root)
        self.assertFalse((root / "run-result.json").exists())

    def test_missing_or_ambiguous_running_roots_stay_unknown(self):
        job, root = self.job(status="running", native=False)
        self.assertIsNone(self.engine.native_root(job))
        for name in ("native-1", "native-2"):
            folder = root.parent / name / "performance"
            folder.mkdir(parents=True)
            (folder / "runner-events.jsonl").write_text("{}\n")
        self.assertIsNone(self.engine.native_root(job))

    def test_completed_root_uses_valid_result_path(self):
        job, root = self.job()
        self.assertEqual(self.engine.native_root(job), root)

    def test_native_identity_mismatch_is_not_used_as_selected_run(self):
        job, root = self.job()
        job["native_run_id"] = "another-run"
        self.assertIsNone(self.engine.native_root(job))

    def test_outside_root_and_symlink_result_are_rejected(self):
        job, root = self.job()
        outside = self.root / "external-result.json"
        outside.write_text('{"run_id":"native-1"}')
        job["result_path"] = str(outside)
        self.assertIsNone(self.engine.native_root(job))
        result = root / "run-result.json"
        result.unlink()
        result.symlink_to(outside)
        job["result_path"] = str(result)
        self.assertIsNone(self.engine.native_root(job))

    def test_running_output_symlink_is_rejected(self):
        job, root = self.job(status="running", native=False)
        outside = self.root / "outside-output"
        (outside / "native-1" / "performance").mkdir(parents=True)
        (outside / "native-1" / "performance" / "runner-events.jsonl").write_text("{}\n")
        output = Path(job["output_dir"])
        output.rmdir()
        output.symlink_to(outside, target_is_directory=True)
        self.assertIsNone(self.engine.native_root(job))

    def test_native_directory_symlink_is_rejected(self):
        job, root = self.job(status="running", native=False)
        outside = self.root / "outside-native"
        (outside / "performance").mkdir(parents=True)
        (outside / "performance" / "runner-events.jsonl").write_text("{}\n")
        root.symlink_to(outside, target_is_directory=True)
        self.assertIsNone(self.engine.native_root(job))

    def test_default_public_job_does_not_read_progress(self):
        job, _ = self.job()
        with patch("server.ProgressReader.snapshot", return_value={"schema_version": 1}) as snapshot:
            public = self.engine.public_job(job)
        snapshot.assert_not_called()
        self.assertNotIn("progress", public)
        self.assertNotIn("result_path", public)
        self.assertNotIn("output_dir", public)

    def test_selected_detail_progress_redacted_without_changing_checks(self):
        job, _ = self.job()
        before = dict(job["checks"])
        with patch("server.ProgressReader.snapshot", return_value={"schema_version": 1, "notes": [SECRET]}):
            public = self.engine.public_job(job, include_progress=True)
        self.assertIn("progress", public)
        self.assertNotIn(SECRET, json.dumps(public))
        self.assertEqual(job["checks"], before)

    def test_state_reads_progress_only_for_active_run(self):
        self.job(ident="console-old-1")
        self.job(ident="console-old-2")
        active, _ = self.job(ident="console-current", status="running")
        with patch("server.ProgressReader.snapshot", return_value={"schema_version": 1}) as snapshot:
            state = self.engine.state()
        self.assertEqual(snapshot.call_count, 1)
        self.assertEqual(state["active_run_id"], active["id"])
        with_progress = [run["id"] for run in state["runs"] if "progress" in run]
        self.assertEqual(with_progress, [active["id"]])

    def test_running_and_missing_report_do_not_invoke_builder(self):
        running, _ = self.job(status="running")
        missing, _ = self.job(ident="console-missing", native=False)
        attention, _ = self.job(ident="console-unknown", status="needs_attention")
        with patch("server.build_report") as build:
            for job, expected in ((running, 409), (attention, 409), (missing, 404)):
                with self.assertRaises(APIError) as caught:
                    self.engine.report(job["id"])
                self.assertEqual(caught.exception.status, expected)
        build.assert_not_called()

    def test_report_is_redacted_and_reuses_completed_cache(self):
        job, _ = self.job()
        fixture = {"schema_version": 1, "run_id": job["id"], "notes": ["canary " + SECRET], "tools": []}
        with patch("server.build_report", return_value=fixture) as build:
            first = self.engine.report(job["id"])
            second = self.engine.report(job["id"])
        self.assertEqual(build.call_count, 1)
        self.assertEqual(first, second)
        self.assertNotIn(SECRET, json.dumps(first))

    def test_report_cache_invalidates_when_result_file_replaced(self):
        job, root = self.job()
        with patch("server.build_report", return_value={"schema_version": 1}) as build:
            self.engine.report(job["id"])
            replacement = root / "new-result.json"
            replacement.write_text('{"run_id":"native-1","tasks":[]}')
            replacement.replace(root / "run-result.json")
            self.engine.report(job["id"])
        self.assertEqual(build.call_count, 2)

    def test_report_cache_remains_bounded_and_ttl_rebuilds(self):
        with patch("server.build_report", return_value={"schema_version": 1}) as build:
            jobs = [self.job(ident="console-history-" + str(index))[0] for index in range(6)]
            for job in jobs:
                self.engine.report(job["id"])
            self.assertLessEqual(len(self.engine.report_cache), 4)
            self.engine.report(jobs[0]["id"])
            self.assertEqual(build.call_count, 7)
            future = time.monotonic()+31
            with patch("server.time.monotonic", return_value=future):
                self.engine.report(jobs[0]["id"])
            self.assertEqual(build.call_count, 8)

    def test_report_cache_never_bypasses_new_path_boundary_failure(self):
        job, root = self.job()
        with patch("server.build_report", return_value={"schema_version": 1}) as build:
            self.engine.report(job["id"])
            outside = self.root / "outside-result.json"
            outside.write_text("{}")
            (root / "run-result.json").unlink()
            (root / "run-result.json").symlink_to(outside)
            with self.assertRaises(APIError) as caught:
                self.engine.report(job["id"])
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(build.call_count, 1)

    def test_report_http_wrapper_and_download_have_same_safe_payload(self):
        job, _ = self.job()
        fixture = {"schema_version": 1, "notes": [SECRET], "tools": []}
        with patch("server.build_report", return_value=fixture):
            status, headers, body = self.request("/api/runs/"+job["id"]+"/report")
            self.assertEqual(status, 200)
            payload = json.loads(body)["report"]
            self.assertNotIn(SECRET.encode(), body)
            status, headers, download = self.request("/api/runs/"+job["id"]+"/report?download=1")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(download), payload)
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")

    def test_http_report_conflict_not_found_and_selected_detail_progress(self):
        job, _ = self.job(status="running")
        self.assertEqual(self.request("/api/runs/"+job["id"]+"/report")[0], 409)
        self.assertEqual(self.request("/api/runs/unknown/report")[0], 404)
        with patch("server.ProgressReader.snapshot", return_value={"schema_version": 1}) as snapshot:
            status, headers, body = self.request("/api/runs/"+job["id"])
        self.assertEqual(status, 200)
        self.assertIn("progress", json.loads(body)["run"])
        snapshot.assert_called_once()


if __name__ == "__main__":
    unittest.main()
