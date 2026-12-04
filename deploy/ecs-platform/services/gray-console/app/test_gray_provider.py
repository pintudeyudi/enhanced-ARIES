import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock

from gray_provider import GrayProvider, GrayError, GRAY_API, GRAY_HOST, GATEWAY


def config():
    return {"api_key": "backend-api-secret", "api_url": GRAY_API, "gateway_url": GATEWAY,
            "templates": {"x86": {"template_id": "tpl-x86", "build_id": "build-x86", "image": "registry/cpu@sha256:123"},
                          "arm": {"template_id": "tpl-arm", "build_id": "build-arm", "image": "registry/arm@sha256:456"}}}


def detail(sid="sandbox-one", arch="x86"):
    return {"sandboxID": sid, "templateID": "tpl-" + arch, "buildID": "build-" + arch,
            "cpuCount": 4, "memoryMB": 8192, "timeout": 1800, "state": "running",
            "lifecycle": {"onTimeout": "kill", "autoResume": False}}


def tokens(sid="sandbox-one"):
    return {"sandboxID": sid, "envdVersion": "0.4.0", "envdAccessToken": "envd-private-secret",
            "trafficAccessToken": "traffic-private-secret", "domain": "ignored-e2b-default.example"}


class GrayProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "config.private.json"
        self.write_config(config())
        self.provider = GrayProvider(self.cfg, self.root / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, value):
        self.cfg.write_text(json.dumps(value))
        self.cfg.chmod(0o600)

    def test_production_origin_rejected_at_startup(self):
        for bad in ["https://agentsandbox.cn-southwest-2.myhuaweicloud.com", GRAY_API + "/", GRAY_API + ".evil"]:
            cfg = config(); cfg["api_url"] = bad; self.write_config(cfg)
            with self.assertRaisesRegex(GrayError, "production_endpoint_forbidden"):
                GrayProvider(self.cfg, self.root / "bad")

    def test_arbitrary_gateway_and_unprotected_config_rejected(self):
        cfg = config(); cfg["gateway_url"] = "https://evil.example"; self.write_config(cfg)
        with self.assertRaisesRegex(GrayError, "unapproved_gateway"):
            GrayProvider(self.cfg, self.root / "bad")
        self.write_config(config()); self.cfg.chmod(0o644)
        with self.assertRaisesRegex(GrayError, "private_config_permissions_required"):
            GrayProvider(self.cfg, self.root / "bad")

    def test_direct_transport_fixed_host_sni_no_proxy_and_no_redirect(self):
        response = Mock(status=302)
        response.getheader.return_value = None
        conn = Mock(sock=SimpleNamespace(server_hostname=GRAY_HOST))
        conn.getresponse.return_value = response
        with patch("gray_provider.http.client.HTTPSConnection", return_value=conn) as factory:
            with self.assertRaisesRegex(GrayError, "control_redirect_forbidden"):
                self.provider._request("GET", "/sandboxes/sandbox-one")
            self.assertEqual(factory.call_args.args[:2], (GRAY_HOST, 443))
            self.assertEqual(conn.request.call_args.kwargs["headers"]["Host"], GRAY_HOST)
            self.assertEqual(conn.request.call_count, 1)
            self.assertTrue(conn.close.called)
        audit = (self.root / "state/control-audit.jsonl").read_text()
        self.assertNotIn("backend-api-secret", audit)

    def test_untrusted_url_id_template_not_routable(self):
        with patch.object(self.provider, "_request") as request:
            for bad in ["../evil", "https://production/sandbox", "id\r\nHost: evil"]:
                with self.assertRaises(GrayError):
                    self.provider.get(bad)
            with self.assertRaises(GrayError):
                self.provider.create("https://production")
            request.assert_not_called()
        for bad in ["//evil/sandboxes", "/sandboxes/../templates", "https://evil/sandboxes"]:
            with self.assertRaisesRegex(GrayError, "control_route_forbidden"):
                self.provider._request("GET", bad)

    def test_foreign_delete_does_not_send_any_request(self):
        with patch.object(self.provider, "_request") as request:
            with self.assertRaisesRegex(GrayError, "foreign_sandbox_delete_forbidden"):
                self.provider.delete("foreign-id")
            request.assert_not_called()

    def test_foreign_unapproved_template_cannot_connect(self):
        d = detail("foreign-id"); d["templateID"] = "unapproved-template"
        with patch.object(self.provider, "_request", return_value=(200, d)) as request, patch.object(self.provider, "_sdk") as sdk:
            with self.assertRaisesRegex(GrayError, "sandbox_template_not_allowlisted"):
                self.provider.run("foreign-id", "uname -m")
            self.assertEqual(request.call_count, 1)
            sdk.assert_not_called()

    def test_public_details_do_not_include_credentials_or_metadata(self):
        d = {**detail(), **tokens(), "metadata": {"api_key": "backend-api-secret"}}
        with patch.object(self.provider, "_request", return_value=(200, d)):
            public = json.dumps(self.provider.get("sandbox-one"))
        for secret in ["backend-api-secret", "envd-private-secret", "traffic-private-secret", "metadata"]:
            self.assertNotIn(secret, public)

    def test_create_gated_and_tokens_durable_private_and_output_redacted(self):
        sdk = SimpleNamespace(commands=SimpleNamespace(run=Mock(return_value=SimpleNamespace(exit_code=0, stdout="x86_64\n", stderr=""))))
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", side_effect=[(201, tokens()), (200, detail())]) as request, \
             patch.object(self.provider, "_sdk", return_value=sdk):
            out = self.provider.create("x86")
        self.assertTrue(out["owned"])
        self.assertEqual(request.call_args_list[0].args[:2], ("POST", "/sandboxes"))
        sent = request.call_args_list[0].args[2]
        self.assertEqual(sent["templateID"], "tpl-x86:build-x86")
        self.assertFalse(sent["autoResume"]["enabled"])
        self.assertEqual((self.root / "state/provider.private.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(sdk.commands.run.call_args.args[0], "uname -m")
        sdk.commands.run.return_value = SimpleNamespace(exit_code=0, stdout="backend-api-secret envd-private-secret", stderr="traffic-private-secret")
        with patch.object(self.provider, "_request", return_value=(200, detail())):
            result = self.provider.run("sandbox-one", "echo test")
        self.assertEqual(result["stdout"], "[REDACTED] [REDACTED]")
        self.assertEqual(result["stderr"], "[REDACTED]")

    def test_partial_create_arch_failure_deletes_owned_sandbox(self):
        sdk = SimpleNamespace(commands=SimpleNamespace(run=Mock(return_value=SimpleNamespace(exit_code=0, stdout="aarch64\n"))))
        responses = [(201, tokens()), (200, detail()), (200, detail()), (204, None), (404, None)]
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", side_effect=responses) as request, \
             patch.object(self.provider, "_sdk", return_value=sdk):
            with self.assertRaisesRegex(GrayError, "guest_architecture_mismatch"):
                self.provider.create("x86", purpose="benchmark")
        self.assertIn("deleted_at", self.provider._state["sandboxes"]["sandbox-one"])
        self.assertTrue(any(c.args[:2] == ("DELETE", "/sandboxes/sandbox-one") for c in request.call_args_list))

    def test_ambiguous_post_durable_blocks_retry(self):
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", side_effect=GrayError("gray_control_transport_failed")) as request:
            with self.assertRaises(GrayError): self.provider.create("x86")
            with self.assertRaisesRegex(GrayError, "previous_creation_ambiguous"): self.provider.create("x86")
            self.assertEqual(request.call_count, 1)
        fresh = GrayProvider(self.cfg, self.root / "state")
        self.assertEqual(fresh._state["attempts"][0]["state"], "ambiguous")

    def test_job_binding_is_durable_before_create_and_filters_recovery(self):
        sdk = SimpleNamespace(commands=SimpleNamespace(run=Mock(return_value=SimpleNamespace(exit_code=0, stdout="x86_64\n", stderr=""))))
        def request(method, path, payload=None, **kwargs):
            if method == "POST":
                persisted = json.loads(self.provider._state_path.read_text())
                self.assertEqual(persisted["attempts"][-1]["job_id"], "job-smoke")
                self.assertEqual(payload["metadata"]["aries_gray_console_job_id"], "job-smoke")
                return 201, tokens()
            # Readback happens after the received cloud identity was fsynced.
            persisted = json.loads(self.provider._state_path.read_text())
            self.assertEqual(persisted["sandboxes"]["sandbox-one"]["job_id"], "job-smoke")
            return 200, detail()
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", side_effect=request), \
             patch.object(self.provider, "_sdk", return_value=sdk):
            self.provider.create("x86", purpose="benchmark", job_id="job-smoke")
        self.provider._state["sandboxes"]["interactive"] = {"purpose": "interactive"}
        self.provider._state["sandboxes"]["validation"] = {"purpose": "validation"}
        self.provider._state["sandboxes"]["deleted"] = {"purpose": "benchmark", "deleted_at": "earlier"}
        self.provider._save()
        restarted = GrayProvider(self.cfg, self.root / "state")
        rows = restarted.recover_benchmark_sandboxes()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["sandbox_id"], rows[0]["job_id"]), ("sandbox-one", "job-smoke"))
        self.assertNotIn("connection", rows[0])

    def test_bad_job_binding_rejected_before_network(self):
        with patch.object(self.provider, "_request") as request:
            with self.assertRaisesRegex(GrayError, "job_binding_requires_benchmark"):
                self.provider.create("x86", purpose="interactive", job_id="job")
            with self.assertRaisesRegex(GrayError, "invalid_identifier"):
                self.provider.create("x86", purpose="benchmark", job_id="../job")
            request.assert_not_called()

    def test_interactive_operation_persisted_before_post_and_progress(self):
        phases = []
        sdk = SimpleNamespace(commands=SimpleNamespace(run=Mock(return_value=SimpleNamespace(exit_code=0, stdout="x86_64\n", stderr=""))))
        def request(method, path, payload=None, **kwargs):
            if method == "POST":
                snap = self.provider.creation_operation_snapshot("op-123")
                self.assertEqual(snap['attempt_status'], 'reserved')
                self.assertEqual(snap['attempt_id'], self.provider._state['attempts'][-1]['id'])
                self.assertIs(snap['creation_worker_active'], True)
                self.assertNotIn('sandbox_id', snap)
                self.assertEqual(payload["metadata"]["aries_gray_console_operation_id"], "op-123")
                return 201, tokens()
            return 200, detail()
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", side_effect=request), patch.object(self.provider, "_sdk", return_value=sdk):
            self.provider.create("x86", operation_id="op-123", on_progress=phases.append)
        self.assertEqual(phases, ["template_check", "create_submit", "instance_verify", "connection_check"])
        self.assertEqual(self.provider._state["sandboxes"]["sandbox-one"]["operation_id"], "op-123")
        snapshot = self.provider.creation_operation_snapshot("op-123")
        self.assertEqual({k: snapshot[k] for k in ("attempt_status", "sandbox_id", "owned", "deleted", "identity_matches")},
                         {"attempt_status": "ready", "sandbox_id": "sandbox-one", "owned": True, "deleted": False, "identity_matches": True})
        self.assertEqual(snapshot["connection_check"]["status"], "verified")
        self.assertFalse(snapshot["diagnostic_retained"])
        self.assertEqual(self.provider.creation_operation_snapshot("op-new"), {"attempt_status": "not_found"})
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), patch.object(self.provider, "_request") as request:
            with self.assertRaisesRegex(GrayError, "creation_operation_already_recorded"):
                self.provider.create("x86", operation_id="op-123")
            request.assert_not_called()

    def test_progress_callback_failure_does_not_change_creation_or_cleanup(self):
        def failed_callback(phase):raise RuntimeError("broken UI callback")
        sdk = SimpleNamespace(commands=SimpleNamespace(run=Mock(return_value=SimpleNamespace(exit_code=0, stdout="aarch64\n"))))
        with patch.object(self.provider, "_template_gate", side_effect=lambda t: t), \
             patch.object(self.provider, "_request", side_effect=[(201,tokens()),(200,detail()),(200,detail()),(204,None),(404,None)]), \
             patch.object(self.provider, "_sdk", return_value=sdk):
            box = self.provider.create("x86", operation_id="op-failed", on_progress=failed_callback)
        self.assertTrue(box["diagnostic_retained"])
        self.assertEqual(box["connection_check"]["code"], "guest_architecture_mismatch")
        snapshot = self.provider.creation_operation_snapshot("op-failed")
        self.assertEqual({k: snapshot[k] for k in ("attempt_status", "sandbox_id", "owned", "deleted", "identity_matches")},
                         {"attempt_status": "connection_failed", "sandbox_id": "sandbox-one", "owned": True, "deleted": False, "identity_matches": True})

    def test_operation_binding_rejects_invalid_identity_or_purpose(self):
        with patch.object(self.provider, "_request") as request:
            with self.assertRaisesRegex(GrayError, "operation_binding_requires_interactive"):
                self.provider.create("x86", purpose="benchmark", operation_id="op-one")
            with self.assertRaisesRegex(GrayError, "invalid_identifier"):
                self.provider.creation_operation_snapshot("../bad")
            request.assert_not_called()

    def test_lock_prevents_terminal_and_foreign_job_delete(self):
        self.provider.acquire("sandbox-one", "job-one")
        with self.assertRaisesRegex(GrayError, "sandbox_busy"):
            self.provider.terminal_open("sandbox-one")
        with self.assertRaisesRegex(GrayError, "sandbox_busy"):
            self.provider.delete("sandbox-one")
        with self.assertRaisesRegex(GrayError, "sandbox_busy"):
            self.provider.acquire("sandbox-one", "job-two")
        self.provider.release("sandbox-one", "job-two")
        self.assertIn("sandbox-one", self.provider._locks)
        self.provider.release("sandbox-one", "job-one")
        self.assertNotIn("sandbox-one", self.provider._locks)

    def test_paused_sandbox_never_resumed(self):
        d = detail(); d["state"] = "paused"
        with patch.object(self.provider, "_request", return_value=(200, d)) as request:
            with self.assertRaisesRegex(GrayError, "sandbox_not_running"):
                self.provider.run("sandbox-one", "uname -m")
        self.assertEqual(request.call_count, 1)

    def test_sdk_command_exit_is_valid_result_but_transport_details_hidden(self):
        err = Exception("backend-api-secret gateway-private")
        sdk = SimpleNamespace(commands=SimpleNamespace(run=Mock(side_effect=err)))
        with patch.object(self.provider, "_connection", return_value=sdk):
            with self.assertRaisesRegex(GrayError, "^sandbox_command_failed$"):
                self.provider.run("sandbox-one", "false")
            err.stdout, err.stderr, err.exit_code = "", "expected failure", 2
            result = self.provider.run("sandbox-one", "false")
            self.assertEqual(result["exit_code"], 2)

    def test_terminal_buffer_cursor_and_input_routes_to_guest(self):
        sandbox = SimpleNamespace(pty=SimpleNamespace(send_stdin=Mock(), resize=Mock(), kill=Mock(return_value=True)))
        session = {"id": "session-one", "sid": "sandbox-one", "state": "running", "data": "", "base": 0,
                   "exit_code": None, "sandbox": sandbox, "handle": SimpleNamespace(pid=12)}
        self.provider._sessions["session-one"] = session
        self.provider._terminal_append(session, "hello backend-api-secret")
        out = self.provider.terminal_read("session-one")
        self.assertEqual(out["data"], "hello [REDACTED]")
        self.assertEqual(self.provider.terminal_read("session-one", out["cursor"])["data"], "")
        self.provider.terminal_write("session-one", "pwd\n")
        sandbox.pty.send_stdin.assert_called_once_with(12, b"pwd\n", request_timeout=15)
        self.provider.terminal_close("session-one")
        sandbox.pty.kill.assert_called_once_with(12, request_timeout=15)
        self.assertEqual(session["state"], "closed")

    def test_list_missing_build_fetches_gray_detail(self):
        listed = detail(); listed.pop("buildID")
        with patch.object(self.provider, "_request", side_effect=[(200, [listed]), (200, detail())]) as request:
            out = self.provider.list_sandboxes()
        self.assertTrue(out[0]["connectable"])
        self.assertEqual(request.call_args_list[1].args, ("GET", "/sandboxes/sandbox-one"))


if __name__ == "__main__":
    unittest.main()
