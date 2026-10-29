import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from adapter_control import AdapterControl, ASSUMPTION, ControlError, PRIVATE_RECEIPT, main


class FakeCluster:
    def __init__(self, root):
        self.root = root
        self.document = {
            "metadata": {"name": "aries-huawei-adapter", "uid": "uid-1", "generation": 1},
            "spec": {"replicas": 1, "template": {"spec": {"containers": [{
                "name": "aries-huawei-adapter", "image": "image@sha256:original",
                "args": ["--listen", "127.0.0.1:8788"],
                "env": [{"name": "ANOTHER_SETTING", "value": "private-literal"}],
                "envFrom": [{"secretRef": {"name": "huawei-settings"}}],
            }]}}},
            "status": {"observedGeneration": 1, "replicas": 1, "updatedReplicas": 1,
                       "readyReplicas": 1, "availableReplicas": 1},
        }
        self.patches = []
        self.fail_after_apply = False
        self.health_available = True
        self.health_calls = []
        self.clock = 0

    def container(self):
        return self.document["spec"]["template"]["spec"]["containers"][0]

    def command(self, action, patch=None):
        if action == "get":
            return copy.deepcopy(self.document)
        if action != "patch":
            raise AssertionError("unexpected command")
        recovery = json.loads((self.root / PRIVATE_RECEIPT).read_text())
        assert recovery["phase"] in ("patch_planned", "restore_planned")
        assert recovery["before_env_present"] == ("env" in recovery["spec_before"]["template"]["spec"]["containers"][0])
        self.patches.append(copy.deepcopy(patch))
        updated = copy.deepcopy(self.document)
        for operation in patch:
            parts = operation["path"].split("/")[1:]
            target = updated
            for part in parts[:-1]:
                target = target[int(part)] if isinstance(target, list) else target[part]
            key = int(parts[-1]) if isinstance(target, list) else parts[-1]
            if operation["op"] == "test":
                if target[key] != operation["value"]:
                    raise ControlError("adapter_patch_failed")
            elif operation["op"] in ("replace", "add"):
                target[key] = copy.deepcopy(operation["value"])
            elif operation["op"] == "remove":
                del target[key]
            else:
                raise AssertionError(operation)
        updated["metadata"]["generation"] += 1
        updated["status"]["observedGeneration"] = updated["metadata"]["generation"]
        self.document = updated
        if self.fail_after_apply:
            self.fail_after_apply = False
            raise ControlError("adapter_patch_failed")
        return copy.deepcopy(updated)

    def health(self, provider):
        self.health_calls.append(provider)
        if not self.health_available:
            raise ControlError("adapter_health_unavailable")
        assumption = any(item.get("name") == ASSUMPTION and item.get("value") == "true"
                         for item in self.container().get("env", []))
        return {"provider": provider, "stopping": False, "assume_network_isolation": assumption}

    def sleep(self, value):
        self.clock += value


class AdapterControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.hw = self.root / "agentsphere" / "agentsphere.state.json"
        self.e2b = self.root / "e2b" / "adapter.state.json"
        self.hw.parent.mkdir()
        self.e2b.parent.mkdir()
        self.hw.write_text(json.dumps({"records": {"old-task": {"state": "absent"}, "old-verifier": {"state": "absent"}}, "creates": 2}))
        self.profile = {"sandbox_backend": "huawei-agentsphere", "sandbox": {"assume_network_isolation": True}}
        self.write_profile()
        self.env = {"ARIES_CONSOLE_HUAWEI_LEDGER": str(self.hw), "ARIES_CONSOLE_E2B_LEDGER": str(self.e2b),
                    "ARIES_CONSOLE_ADAPTER_WAIT_SECONDS": "2"}
        self.cluster = FakeCluster(self.root)

    def write_profile(self):
        (self.root / "profile.json").write_text(json.dumps(self.profile))

    def control(self):
        return AdapterControl(self.root, self.env, command=self.cluster.command,
                              health=self.cluster.health, sleep=self.cluster.sleep,
                              monotonic=lambda: self.cluster.clock)

    def test_custom_observation_checks_without_patching_or_assumption(self):
        path = self.root / "profile.json"
        profile = json.loads(path.read_text())
        profile.update(workload="custom-prompt-v1", custom_prompt={"evaluation": "observation-only"})
        profile["sandbox"]["assume_network_isolation"] = False
        path.write_text(json.dumps(profile))
        control = self.control()
        self.assertFalse(control.prepare()["assume_network_isolation"])
        self.assertEqual(control.restore()["state"], "unchanged")
        self.assertEqual(self.cluster.patches, [])

    def test_prepare_restores_exact_environment_and_retains_ledger(self):
        original = copy.deepcopy(self.cluster.document["spec"])
        ledger_before = self.hw.read_bytes()
        control = self.control()
        receipt = control.prepare()
        self.assertTrue(receipt["assume_network_isolation"])
        self.assertTrue(self.cluster.health("huawei-agentsphere")["assume_network_isolation"])
        self.assertEqual(len(self.cluster.patches), 1)
        self.assertEqual((self.root / PRIVATE_RECEIPT).stat().st_mode & 0o777, 0o600)
        control.restore()
        self.assertEqual(self.cluster.document["spec"], original)
        self.assertEqual(self.hw.read_bytes(), ledger_before)
        self.assertEqual(len(self.cluster.patches), 2)
        control.restore()
        self.assertEqual(len(self.cluster.patches), 2)

    def test_absent_env_field_is_restored_as_absent(self):
        del self.cluster.container()["env"]
        control = self.control()
        control.prepare()
        control.restore()
        self.assertNotIn("env", self.cluster.container())
        self.assertEqual(self.cluster.patches[-1][-1]["op"], "remove")

    def test_existing_false_override_is_restored(self):
        self.cluster.container()["env"].append({"name": ASSUMPTION, "value": "false"})
        original = copy.deepcopy(self.cluster.container()["env"])
        control = self.control()
        control.prepare()
        control.restore()
        self.assertEqual(self.cluster.container()["env"], original)

    def test_prepare_idempotency_does_not_patch_again(self):
        control = self.control()
        control.prepare()
        control.prepare()
        self.assertEqual(len(self.cluster.patches), 1)

    def test_ambiguous_patch_response_can_be_restored(self):
        self.cluster.fail_after_apply = True
        control = self.control()
        with self.assertRaisesRegex(ControlError, "adapter_patch_failed"):
            control.prepare()
        self.assertEqual(json.loads((self.root / PRIVATE_RECEIPT).read_text())["phase"], "patch_planned")
        control.restore()
        self.assertFalse(self.cluster.health("huawei-agentsphere")["assume_network_isolation"])

    def test_recovery_record_before_unsent_patch_is_harmless(self):
        control = self.control()
        with mock.patch.object(control, "patch_env", side_effect=ControlError("adapter_patch_failed")):
            with self.assertRaises(ControlError):
                control.prepare()
        control.restore()
        self.assertEqual(self.cluster.patches, [])

    def test_live_ledger_blocks_prepare_and_restore(self):
        control = self.control()
        self.e2b.write_text(json.dumps({"records": {"other": {"state": "active"}}}))
        with self.assertRaisesRegex(ControlError, "adapter_cleanup_unconfirmed"):
            control.prepare()
        self.e2b.unlink()
        control.prepare()
        self.hw.write_text(json.dumps({"records": {"owned": {"state": "deleting"}}}))
        with self.assertRaisesRegex(ControlError, "adapter_cleanup_unconfirmed"):
            control.restore()
        self.assertEqual(len(self.cluster.patches), 1)
        self.assertTrue(self.cluster.health("huawei-agentsphere")["assume_network_isolation"])

    def test_restore_fails_closed_on_other_operator_changes(self):
        control = self.control()
        control.prepare()
        self.cluster.container()["image"] = "image@sha256:other"
        with self.assertRaisesRegex(ControlError, "adapter_changed_by_another_operator"):
            control.restore()
        self.assertEqual(len(self.cluster.patches), 1)

    def test_restore_fails_closed_on_replaced_deployment(self):
        control = self.control()
        control.prepare()
        self.cluster.document["metadata"]["uid"] = "new-uid"
        with self.assertRaisesRegex(ControlError, "adapter_changed_by_another_operator"):
            control.restore()

    def test_profile_change_cannot_use_recovery_record(self):
        self.control().prepare()
        self.profile["name"] = "different-profile"
        self.write_profile()
        with self.assertRaisesRegex(ControlError, "recovery_record_mismatch"):
            self.control().restore()

    def test_healthy_old_generation_does_not_count_as_ready(self):
        self.cluster.document["metadata"]["generation"] = 2
        with self.assertRaisesRegex(ControlError, "adapter_readiness_timeout"):
            self.control().prepare()
        self.assertEqual(self.cluster.patches, [])

    def test_health_failure_after_patch_retains_recovery(self):
        original_command = self.cluster.command
        def command(action, payload=None):
            result = original_command(action, payload)
            if action == "patch":
                self.cluster.health_available = False
            return result
        control = self.control()
        control.command = command
        with self.assertRaisesRegex(ControlError, "adapter_readiness_timeout"):
            control.prepare()
        self.assertTrue((self.root / PRIVATE_RECEIPT).exists())
        self.cluster.health_available = True
        control.command = original_command
        control.restore()

    def test_e2b_only_checks_health_and_ledgers(self):
        self.profile = {"sandbox_backend": "e2b-cloud", "sandbox": {}}
        self.write_profile()
        control = self.control()
        control.prepare()
        control.restore()
        self.assertEqual(self.cluster.patches, [])
        self.assertEqual(self.cluster.health_calls, ["e2b-cloud", "e2b-cloud"])
        self.assertFalse((self.root / PRIVATE_RECEIPT).exists())

    def test_missing_or_malformed_ledgers_fail_closed(self):
        self.hw.unlink()
        with self.assertRaisesRegex(ControlError, "ledger_missing"):
            self.control().prepare()
        self.hw.write_text('{}')
        with self.assertRaisesRegex(ControlError, "invalid_ledger_records"):
            self.control().prepare()
        self.hw.write_text('{invalid')
        with self.assertRaisesRegex(ControlError, "invalid_or_unreadable_json"):
            self.control().prepare()

    def test_explicit_assumption_and_false_baseline_required(self):
        self.profile["sandbox"] = {}
        self.write_profile()
        with self.assertRaisesRegex(ControlError, "explicit_huawei_assumption_required"):
            self.control().prepare()
        self.profile["sandbox"]["assume_network_isolation"] = True
        self.write_profile()
        self.cluster.container()["env"].append({"name": ASSUMPTION, "value": "true"})
        with self.assertRaisesRegex(ControlError, "adapter_assumption_mismatch"):
            self.control().prepare()
        self.assertEqual(self.cluster.patches, [])

    def test_public_receipts_do_not_contain_private_environment(self):
        control = self.control()
        result = control.prepare()
        control.restore()
        public = json.dumps(result) + (self.root / "adapter-prepare.json").read_text() + (self.root / "adapter-restore.json").read_text()
        self.assertNotIn("private-literal", public)
        self.assertNotIn("before_env", public)
        self.assertNotIn("secretRef", public)

    def test_command_errors_never_expose_captured_output(self):
        control = self.control()
        response = mock.Mock(returncode=1, stdout="private-literal", stderr="private-literal")
        with mock.patch("adapter_control.subprocess.run", return_value=response):
            with self.assertRaisesRegex(ControlError, "^adapter_get_failed$"):
                control._command("get")

    def test_main_unexpected_exception_is_sanitized(self):
        stream = io.StringIO()
        with mock.patch("adapter_control.AdapterControl", side_effect=RuntimeError("private-literal")):
            with contextlib.redirect_stdout(stream):
                status = main(["prepare", str(self.root)])
        self.assertEqual(status, 1)
        self.assertNotIn("private-literal", stream.getvalue())
        self.assertEqual(json.loads(stream.getvalue())["error"], "adapter_control_internal_error")


if __name__ == "__main__":
    unittest.main()
