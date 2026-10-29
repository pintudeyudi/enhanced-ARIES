"""Read-only fixtures only. Run on remote Linux with the console unit suite."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from progress import ProgressReader


NOW = 1793232000.0


def runner(operation, event="operation_started", ident="op-1", status=None):
    row = {"operation": operation, "event_type": event, "operation_id": ident,
           "observed_at_utc": "2026-10-29T00:00:03Z"}
    if status:
        row["status"] = status
    return row


def model(event, turn=0, status=None, request=None):
    row = {"event": event, "turn": turn}
    if status:
        row["status"] = status
    if request:
        row["model_request_instance_id"] = request
    return row


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "run"
        self.root.mkdir()
        self.runner = self.root / "performance" / "runner-events.jsonl"
        self.model = self.root / "occurrence-1" / "model" / "events.jsonl"
        self.job = {"status": "running", "started_at": "2026-10-29T00:00:00Z"}
        self.reader = ProgressReader(clock=lambda: NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, rows, append=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab" if append else "wb") as file:
            for row in rows:
                file.write(json.dumps(row).encode()+b"\n")
        os.utime(path, (NOW-5, NOW-5))

    def seed(self):
        self.write(self.runner, [runner("agent.run")])
        self.write(self.model, [model("session_started")])

    def test_missing_is_unknown_and_job_untouched(self):
        before = dict(self.job)
        result = self.reader.snapshot(None, self.job)
        self.assertIsNone(result["model"]["requests_started"])
        self.assertIsNone(result["model"]["requests_completed"])
        self.assertIsNone(result["last_activity_at"])
        self.assertFalse(result["evidence_complete"])
        self.assertEqual(before, self.job)

    def test_counts_are_real_finishes_not_turn_maximum(self):
        self.seed()
        self.write(self.model, [model("request_started", 10), model("request_finished", 10, "succeeded"),
                                model("request_started", 23), model("frame_sent", 23)], append=True)
        result = self.reader.snapshot(self.root, self.job)
        self.assertEqual(result["model"], {"requests_started": 2, "requests_completed": 1,
                                          "active_turn": 24, "status": "streaming"})
        self.assertEqual(result["phase"], "Harness 执行任务")
        self.assertTrue(result["evidence_complete"])

    def test_append_incremental_read_and_thread_safe_counts(self):
        self.seed()
        self.reader.snapshot(self.root, self.job)
        self.write(self.model, [model("request_started"), model("request_finished", status="succeeded")], append=True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.reader.snapshot(self.root, self.job), range(16)))
        self.assertTrue(all(result["model"]["requests_completed"] == 1 for result in results))
        # Subsequent polls read only constant-sized replacement checkpoints.
        actual_pread = os.pread
        read_sizes = []
        def record(fd, amount, offset):
            read_sizes.append(amount)
            return actual_pread(fd, amount, offset)
        with patch("progress.os.pread", side_effect=record):
            self.reader.snapshot(self.root, self.job)
        self.assertLessEqual(max(read_sizes), 128)

    def test_partial_final_line_waits_then_finishes_once(self):
        self.seed()
        self.write(self.model, [model("request_started")], append=True)
        final = json.dumps(model("request_finished", status="succeeded")).encode()
        with self.model.open("ab") as file:
            file.write(final[:20])
        result = self.reader.snapshot(self.root, self.job)
        self.assertEqual(result["model"]["requests_completed"], 0)
        self.assertFalse(result["evidence_complete"])
        with self.model.open("ab") as file:
            file.write(final[20:]+b"\n")
        result = self.reader.snapshot(self.root, self.job)
        self.assertEqual(result["model"]["requests_completed"], 1)
        self.assertTrue(result["evidence_complete"])
        self.assertIsNone(result["model"]["active_turn"])

    def test_bounded_catch_up_does_not_claim_stale_active_turn(self):
        self.seed()
        self.write(self.model, [model("request_started", 5)]+[model("frame_sent", 5)]*30+
                   [model("request_finished", 5, "succeeded"), model("session_finished", status="succeeded")], append=True)
        limited = ProgressReader(max_read_bytes=200, clock=lambda: NOW)
        result = limited.snapshot(self.root, self.job)
        self.assertFalse(result["evidence_complete"])
        self.assertIsNone(result["model"]["active_turn"])
        self.assertEqual(result["model"]["status"], "unknown")
        self.assertTrue(any("追赶" in text for text in result["notes"]))
        for _ in range(100):
            result = limited.snapshot(self.root, self.job)
            if result["evidence_complete"]:
                break
        self.assertTrue(result["evidence_complete"])
        self.assertEqual(result["model"]["requests_completed"], 1)
        self.assertEqual(result["model"]["status"], "finished")

    def test_truncation_rebuilds_without_double_counting(self):
        self.seed()
        self.write(self.model, [model("request_started", 8), model("request_finished", 8, "succeeded")], append=True)
        self.assertEqual(self.reader.snapshot(self.root, self.job)["model"]["requests_completed"], 1)
        self.write(self.model, [model("session_started")])
        result = self.reader.snapshot(self.root, self.job)
        self.assertEqual(result["model"]["requests_started"], 0)
        self.assertEqual(result["model"]["requests_completed"], 0)
        self.assertTrue(any("重建" in text for text in result["notes"]))

    def test_inode_replacement_and_same_size_rewrite(self):
        self.seed()
        self.write(self.model, [model("request_started", 7)], append=True)
        self.reader.snapshot(self.root, self.job)
        replacement = self.model.with_name("new.jsonl")
        self.write(replacement, [model("session_started"), model("request_started", 9)])
        replacement.replace(self.model)
        result = self.reader.snapshot(self.root, self.job)
        self.assertEqual(result["model"]["active_turn"], 10)
        self.assertEqual(result["model"]["requests_started"], 1)
        # Same inode and same byte count: a changed checkpoint still rebuilds.
        self.write(self.model, [model("session_started"), model("request_started", 4)])
        result = self.reader.snapshot(self.root, self.job)
        self.assertEqual(result["model"]["active_turn"], 5)
        self.assertEqual(result["model"]["requests_started"], 1)

    def test_file_disappearance_is_not_cumulative_success(self):
        self.seed()
        self.write(self.model, [model("request_started")], append=True)
        self.reader.snapshot(self.root, self.job)
        self.model.unlink()
        result = self.reader.snapshot(self.root, self.job)
        self.assertIsNone(result["model"]["requests_started"])
        self.assertFalse(result["evidence_complete"])

    def test_root_directory_and_file_symlinks_are_rejected(self):
        self.seed()
        alias = Path(self.tmp.name) / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertIsNone(self.reader.snapshot(alias, self.job)["model"]["requests_started"])
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        self.write(outside / "events.jsonl", [model("request_started", 999)])
        self.model.unlink()
        self.model.symlink_to(outside / "events.jsonl")
        result = self.reader.snapshot(self.root, self.job)
        self.assertIsNone(result["model"]["requests_started"])
        self.assertFalse(result["evidence_complete"])
        self.model.unlink()
        self.model.parent.rmdir()
        self.model.parent.symlink_to(outside, target_is_directory=True)
        self.assertIsNone(self.reader.snapshot(self.root, self.job)["model"]["requests_started"])

    def test_fifo_is_rejected_without_waiting_for_writer(self):
        self.seed()
        self.model.unlink()
        os.mkfifo(self.model)
        result = self.reader.snapshot(self.root, self.job)
        self.assertIsNone(result["model"]["requests_started"])
        self.assertFalse(result["evidence_complete"])

    def test_bad_and_oversized_lines_do_not_hide_later_valid_finish(self):
        self.seed()
        self.write(self.model, [model("request_started")], append=True)
        with self.model.open("ab") as file:
            file.write(b"{bad json}\n" + b"x"*10000 + b"\n")
        self.write(self.model, [model("request_finished", status="succeeded")], append=True)
        limited = ProgressReader(max_read_bytes=200, max_line_bytes=256, clock=lambda: NOW)
        for _ in range(100):
            result = limited.snapshot(self.root, self.job)
            if result["model"]["requests_completed"] == 1:
                break
        self.assertEqual(result["model"]["requests_completed"], 1)
        self.assertFalse(result["evidence_complete"])
        self.assertTrue(any("异常" in note for note in result["notes"]))

    def test_nested_runner_phases_finish_and_cleanup(self):
        self.seed()
        self.write(self.runner, [runner("agent.run", "operation_finished", status="succeeded"),
                                runner("benchmark.evaluate", ident="evaluate"),
                                runner("candidate.capture", ident="capture")], append=True)
        self.assertEqual(self.reader.snapshot(self.root, self.job)["phase"], "收集任务产物")
        self.write(self.runner, [runner("candidate.capture", "operation_finished", "capture", "succeeded")], append=True)
        self.assertEqual(self.reader.snapshot(self.root, self.job)["phase"], "处理产物与验收")
        self.write(self.runner, [runner("benchmark.evaluate", "operation_finished", "evaluate", "succeeded"),
                                runner("sandbox.stop", ident="cleanup")], append=True)
        self.assertEqual(self.reader.snapshot(self.root, self.job)["phase"], "清理 Sandbox")
        self.assertEqual(self.reader.snapshot(self.root, dict(self.job, status="cleaning"))["phase"], "恢复配置与清理")

    def test_elapsed_terminal_does_not_keep_growing(self):
        running = self.reader.snapshot(None, self.job)
        self.assertEqual(running["elapsed_seconds"], NOW-1793232000.0)
        job = dict(self.job, status="completed", duration_seconds=17, finished_at="2026-10-29T00:00:19Z")
        self.assertEqual(self.reader.snapshot(None, job)["elapsed_seconds"], 17)
        job.pop("duration_seconds")
        self.assertEqual(self.reader.snapshot(None, job)["elapsed_seconds"], 19)
        job.pop("finished_at")
        self.assertIsNone(self.reader.snapshot(None, job)["elapsed_seconds"])

    def test_idle_activity_never_changes_lifecycle_or_claims_stuck(self):
        self.seed()
        os.utime(self.runner, (NOW-1000, NOW-1000))
        os.utime(self.model, (NOW-1000, NOW-1000))
        # Known event UTC is newer than file mtime and is retained.
        result = self.reader.snapshot(self.root, self.job)
        self.assertEqual(result["last_activity_at"], "2026-10-29T00:00:03Z")
        self.assertEqual(result["phase"], "Harness 执行任务")
        self.assertNotIn("status", result)

    def test_multiple_occurrences_are_aggregated_and_discovery_is_bounded(self):
        self.seed()
        self.write(self.model, [model("request_started"), model("request_finished", status="succeeded")], append=True)
        other = self.root / "occurrence-2" / "model" / "events.jsonl"
        self.write(other, [model("session_started"), model("request_started", 9)])
        self.assertEqual(self.reader.snapshot(self.root, self.job)["model"]["requests_started"], 2)
        limited = ProgressReader(max_models=1, clock=lambda: NOW)
        result = limited.snapshot(self.root, self.job)
        self.assertFalse(result["evidence_complete"])
        self.assertEqual(result["model"]["requests_started"], 1)

    def test_cache_is_bounded_across_many_runs(self):
        limited = ProgressReader(max_runs=2, clock=lambda: NOW)
        for index in range(6):
            root = Path(self.tmp.name) / str(index)
            root.mkdir()
            limited.snapshot(root, self.job)
        self.assertEqual(len(limited.cache), 2)

    def test_incomplete_session_does_not_synthesize_request_finish(self):
        self.seed()
        self.write(self.model, [model("request_started", 4), model("session_finished", status="incomplete")], append=True)
        result = self.reader.snapshot(self.root, dict(self.job, status="failed", duration_seconds=20))
        self.assertEqual(result["model"]["requests_completed"], 0)
        self.assertFalse(result["evidence_complete"])
        self.assertEqual(result["phase"], "执行失败")

    def test_terminal_job_does_not_display_old_request_as_still_running(self):
        self.seed()
        self.write(self.model, [model("request_started", 4)], append=True)
        result = self.reader.snapshot(self.root, dict(self.job, status="failed", duration_seconds=20))
        self.assertIsNone(result["model"]["active_turn"])
        self.assertEqual(result["model"]["status"], "incomplete")
        self.assertEqual(result["model"]["requests_completed"], 0)

    def test_malformed_status_and_non_event_json_do_not_crash_or_claim_complete(self):
        self.write(self.runner, [dict(runner("sandbox.start", "operation_finished"), status={"unexpected": True})])
        self.write(self.model, [{"unexpected": "json"}])
        result = self.reader.snapshot(self.root, self.job)
        self.assertIsNone(result["model"]["requests_started"])
        self.assertFalse(result["evidence_complete"])


if __name__ == "__main__":
    unittest.main()
