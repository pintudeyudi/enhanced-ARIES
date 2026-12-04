import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gray_provider import GrayProvider, GrayError
from test_gray_provider import config, detail, tokens


class NotFoundException(Exception):
    pass


class ConnectionRetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "config.private.json"
        self.cfg.write_text(json.dumps(config()))
        self.cfg.chmod(0o600)
        self.provider = GrayProvider(self.cfg, self.root / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def sdk(self, error=None):
        return SimpleNamespace(commands=SimpleNamespace(run=Mock(side_effect=error,
            return_value=SimpleNamespace(exit_code=0, stdout="x86_64\n", stderr=""))))

    def create_failed(self, error=None, returned_tokens=None):
        error = error or NotFoundException("sandbox not found\n")
        sdk = self.sdk(error)
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", side_effect=[(201, returned_tokens or tokens()), (200, detail())]) as request, \
             patch.object(self.provider, "_sdk", return_value=sdk):
            box = self.provider.create("x86", operation_id="op-retained")
        self.assertEqual([c.args[:2] for c in request.call_args_list],
                         [("POST", "/sandboxes"), ("GET", "/sandboxes/sandbox-one")])
        return box, sdk

    def test_connection_failure_retains_exact_instance_tokens_ttl_and_redacts_details(self):
        error = NotFoundException("sandbox not found\nbackend-api-secret envd-private-secret traffic-private-secret "
                                  "https://gateway.example/path?access_token=unknown token=not-a-secret")
        error.status_code = 404
        box, _ = self.create_failed(error)
        self.assertTrue(box["allowed"])
        self.assertTrue(box["diagnostic_retained"])
        for key in ("connectable", "can_benchmark", "can_harness", "can_manage_residency"):
            self.assertFalse(box[key], key)
        check = box["connection_check"]
        self.assertEqual((check["status"], check["exception_type"], check["http_status"]),
                         ("failed", "NotFoundException", 404))
        self.assertIn("sandbox not found", check["message"])
        for secret in ("backend-api-secret", "envd-private-secret", "traffic-private-secret", "access_token=unknown"):
            self.assertNotIn(secret, json.dumps(box))
        record = self.provider._state["sandboxes"]["sandbox-one"]
        self.assertNotIn("deleted_at", record)
        self.assertEqual(record["timeout_seconds"], 1800)
        self.assertEqual(record["connection"]["trafficAccessToken"], "traffic-private-secret")
        snapshot = self.provider.creation_operation_snapshot("op-retained")
        self.assertEqual(snapshot["attempt_status"], "connection_failed")
        self.assertTrue(snapshot["identity_matches"])
        self.assertEqual(snapshot["connection_check"], check)

    def test_sdk_not_found_does_not_invent_http_status(self):
        box, _ = self.create_failed()
        self.assertIsNone(box["connection_check"]["http_status"])
        self.assertEqual(box["connection_check"]["code"], "sandbox_data_plane_not_found")

    def test_recheck_only_reads_and_uname_then_unlocks_existing_identity(self):
        self.create_failed()
        before = self.provider._state["sandboxes"]["sandbox-one"].copy()
        sdk = self.sdk()
        remaining = detail(); remaining["timeout"] = 1200
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", return_value=(200, remaining)) as request, \
             patch.object(self.provider, "_sdk", return_value=sdk):
            box = self.provider.recheck_connection("sandbox-one")
        self.assertTrue(all(c.args[0] == "GET" for c in request.call_args_list))
        sdk.commands.run.assert_called_once_with("uname -m", user="root", cwd="/", timeout=30, request_timeout=35)
        self.assertEqual(box["id"], "sandbox-one")
        self.assertEqual(box["connection_check"]["status"], "verified")
        self.assertFalse(box["diagnostic_retained"])
        self.assertTrue(box["connectable"])
        self.assertTrue(box["can_benchmark"])
        self.assertTrue(box["can_manage_residency"])
        record = self.provider._state["sandboxes"]["sandbox-one"]
        for key in ("created_at", "timeout_seconds", "connection", "attempt_id", "operation_id"):
            self.assertEqual(record[key], before[key])
        self.assertEqual(self.provider.creation_operation_snapshot("op-retained")["attempt_status"], "ready")
        with patch.object(self.provider, "_request") as request:
            with self.assertRaisesRegex(GrayError, "sandbox_connection_recheck_not_allowed"):
                self.provider.recheck_connection("sandbox-one")
            request.assert_not_called()

    def test_failed_rechecks_repeat_no_lifecycle_request_and_survive_restart(self):
        self.create_failed()
        self.provider = GrayProvider(self.cfg, self.root / "state")
        sdk = self.sdk(NotFoundException("sandbox not found\n"))
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", return_value=(200, detail())) as request, \
             patch.object(self.provider, "_sdk", return_value=sdk):
            for _ in range(2):
                box = self.provider.recheck_connection("sandbox-one")
                self.assertEqual(box["connection_check"]["status"], "failed")
                self.assertTrue(box["diagnostic_retained"])
        self.assertEqual(sdk.commands.run.call_count, 2)
        self.assertTrue(all(c.args[0] == "GET" for c in request.call_args_list))
        self.assertEqual(len(self.provider._state["attempts"]), 1)
        self.assertNotIn("sandbox-one", self.provider._locks)

    def test_missing_saved_tokens_never_refreshes_from_connect_or_detail(self):
        self.create_failed()
        self.provider._state["sandboxes"]["sandbox-one"]["connection"] = {}
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", return_value=(200, {**detail(), **tokens()})) as request, \
             patch.object(self.provider, "_sdk") as sdk:
            box = self.provider.recheck_connection("sandbox-one")
        self.assertEqual(box["connection_check"]["code"], "sandbox_connection_tokens_unavailable")
        self.assertTrue(box["diagnostic_retained"])
        self.assertTrue(all(c.args[0] == "GET" for c in request.call_args_list))
        sdk.assert_not_called()

    def test_pending_and_failed_gate_direct_terminal_borrow_prepare_and_renew(self):
        self.create_failed()
        record = self.provider._state["sandboxes"]["sandbox-one"]
        for state in ("pending", "failed"):
            record["connection_check"]["status"] = state
            with patch.object(self.provider, "_request") as request, patch.object(self.provider, "_sdk") as sdk:
                for action in (lambda: self.provider.reserve_job("sandbox-one", "x86", "job-one"),
                               lambda: self.provider.prepare_benchmark("sandbox-one", "x86", "job-one"),
                               lambda: self.provider.prepare_harness("sandbox-one", "x86", "job-one"),
                               lambda: self.provider.renew("sandbox-one", 300),
                               lambda: self.provider.run("sandbox-one", "pwd"),
                               lambda: self.provider.terminal_open("sandbox-one")):
                    with self.assertRaisesRegex(GrayError, "sandbox_connection_not_verified"):
                        action()
                request.assert_not_called()
                sdk.assert_not_called()

    def test_wrong_identity_and_busy_rechecks_fail_without_guest_call(self):
        self.create_failed()
        with patch.object(self.provider, "_request") as request:
            self.provider._locks["sandbox-one"] = "job-other"
            with self.assertRaisesRegex(GrayError, "sandbox_busy"):
                self.provider.recheck_connection("sandbox-one")
            self.provider._locks.clear()
            self.provider._state["attempts"][0]["build_id"] = "other-build"
            with self.assertRaisesRegex(GrayError, "recovered_creation_binding_unconfirmed"):
                self.provider.recheck_connection("sandbox-one")
            request.assert_not_called()

    def test_exact_cloud_identity_required_before_retention_and_recheck(self):
        self.create_failed()
        bad = detail(); bad["buildID"] = "other-build"
        with patch.object(self.provider, "_request", return_value=(200, bad)) as request, \
             patch.object(self.provider, "_sdk") as sdk:
            with self.assertRaises(GrayError):
                self.provider.recheck_connection("sandbox-one")
            sdk.assert_not_called()
        self.assertTrue(all(c.args[0] == "GET" for c in request.call_args_list))
        self.assertTrue(self.provider._state["sandboxes"]["sandbox-one"]["diagnostic_retained"])

    def test_temporary_benchmark_failure_still_rolls_back_owned_instance(self):
        sdk = self.sdk(NotFoundException("sandbox not found\n"))
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", side_effect=[(201, tokens()), (200, detail()),
                 (200, detail()), (204, None), (404, None)]) as request, \
             patch.object(self.provider, "_sdk", return_value=sdk):
            with self.assertRaisesRegex(GrayError, "guest_architecture_unconfirmed"):
                self.provider.create("x86", purpose="benchmark")
        self.assertTrue(any(c.args[:2] == ("DELETE", "/sandboxes/sandbox-one") for c in request.call_args_list))
        self.assertIn("deleted_at", self.provider._state["sandboxes"]["sandbox-one"])

    def test_explicit_delete_of_retained_instance_still_works(self):
        self.create_failed()
        with patch.object(self.provider, "_request", side_effect=[(200, detail()), (204, None), (404, None)]):
            result = self.provider.delete("sandbox-one")
        self.assertTrue(result["absence_confirmed"])
        self.assertEqual(self.provider.creation_operation_snapshot("op-retained")["deleted"], True)


if __name__ == "__main__":
    unittest.main()
