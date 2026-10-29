"""Run only on the designated remote Linux host: python3 -m unittest discover ..."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("portable", Path(__file__).with_name("portable.py"))
m = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(m)
DIGEST = "a" * 64


def config():
    return {"namespace": "internal-replay-test", "node": "internal-node-1", "storage_class": "test-rwo",
            "model_origin": "https://replay.internal.example", "sandbox_template": "arm-template:build-1",
            "sandbox_architecture": "arm64", "assume_network_isolation": False,
            "replay_policy": "workload", "timing": "zero", "images": {k: "registry.example/" + k + "@sha256:" + DIGEST for k in ("runner", "huawei_adapter", "caddy")},
            "expected_sha256": {k: DIGEST for k in m.INPUTS}, "tls_secret": "new-tls", "adapter_secret": "new-adapter",
            "runs_size": "20Gi", "ledger_size": "1Gi"}


def source():
    prompt = "做一个测试 PPT。\n不要修改此换行。"
    return {"name": "recorded", "agent_type": "jiuwenswarm", "placement": "external", "sandbox_backend": "huawei-agentsphere",
            "workload": "custom-prompt-v1", "versions_file": "/old/versions.json", "output_dir": "/old/results",
            "custom_prompt": {"instruction": prompt, "sha256": hashlib.sha256(prompt.encode()).hexdigest(), "evaluation": "observation-only"},
            "sandbox": {"template": "old-template:build-0", "timeout_seconds": 7200},
            "harness": {"jiuwen_image": "registry.example/native:exact@sha256:" + DIGEST, "bridge_host": "192.168.1.1",
                        "kubernetes": {"namespace": "old", "host_network": True, "image_pull_secret": "old-credential"}},
            "model": {"mode": "record", "id": "source-model", "base_url": "https://old-model.example", "max_turns": 128},
            "execution": {"concurrency": 1, "attempts": 1, "task_timeout": "60m", "verifier_timeout": "2m"}}


class PortableTests(unittest.TestCase):
    def test_rebind_changes_only_explicit_environment_and_replay_fields(self):
        original = source(); untouched = copy.deepcopy(original)
        p, changes = m.rebind(original, config())
        self.assertEqual(original, untouched)
        for key in ("custom_prompt", "execution"):
            self.assertEqual(p[key], original[key])
        self.assertEqual(p["harness"]["jiuwen_image"], original["harness"]["jiuwen_image"])
        self.assertEqual(p["model"]["id"], original["model"]["id"])
        self.assertEqual(p["model"]["max_turns"], original["model"]["max_turns"])
        self.assertEqual(p["sandbox"]["timeout_seconds"], 7200)
        self.assertFalse(p["harness"]["kubernetes"]["host_network"])
        self.assertEqual(p["harness"]["bridge_host"], "")
        self.assertNotIn("image_pull_secret", p["harness"]["kubernetes"])
        self.assertIn("sandbox.template", {c["field"] for c in changes})
        self.assertEqual(p["model"]["base_url"], "")
        self.assertEqual(p["model"]["api_key_env"], "ARIES_DISABLED_UPSTREAM_KEY")

    def test_strict_is_never_downgraded(self):
        c = config(); c["replay_policy"] = "strict"; c["timing"] = "recorded"
        p, _ = m.rebind(source(), c)
        self.assertEqual(p["model"]["replay_policy"], "strict")
        self.assertEqual(p["model"]["timing"], "recorded")

    def test_reject_mismatched_prompt_or_concurrency_or_unpinned_image(self):
        for path, value in ((["custom_prompt", "instruction"], "changed"), (["execution", "concurrency"], 2),
                            (["harness", "jiuwen_image"], "latest"), (["sandbox", "timeout_seconds"], 0)):
            s = source(); s[path[0]][path[1]] = value
            with self.assertRaises(ValueError): m.rebind(s, config())

    def test_configuration_rejects_secrets_and_old_owner(self):
        m.check_config(config())
        for key, val in (("namespace", "aries-cce"), ("model_origin", "https://user:password@example.com"),
                         ("assume_network_isolation", "false"), ("sandbox_architecture", "amd64"),
                         ("sandbox_template", "latest")):
            c = config(); c[key] = val
            with self.assertRaises(ValueError): m.check_config(c)
        c = config(); c["HUAWEI_AGENTSPHERE_API_KEY"] = "not-allowed"
        with self.assertRaises(ValueError): m.check_config(c)

    def test_fresh_manifest_has_no_run_or_host_network_and_isolated_credentials(self):
        c = config(); p, _ = m.rebind(source(), c)
        doc, staging = m.manifests(c, p, json.dumps(p), "{}")
        deployment = next(x for x in doc["items"] if x["kind"] == "Deployment")
        self.assertEqual(deployment["spec"]["replicas"], 0)
        pod = deployment["spec"]["template"]["spec"]
        self.assertFalse(pod["hostNetwork"])
        self.assertFalse(pod["automountServiceAccountToken"])
        runner, adapter, tls = pod["containers"]
        self.assertEqual(runner["env"][-1]["valueFrom"]["fieldRef"]["fieldPath"], "status.podIP")
        for container in (adapter, tls):
            self.assertNotIn("sa-token", [v["name"] for v in container["volumeMounts"]])
        self.assertEqual([e["name"] for e in runner["env"] if "secretKeyRef" in e.get("valueFrom", {})], ["ARIES_HUAWEI_ADAPTER_TOKEN"])
        self.assertNotIn("DEEPSEEK_API_KEY", json.dumps(doc))
        self.assertEqual(adapter["args"][-1], "7200")
        self.assertTrue(all(x["imagePullPolicy"] == "Never" for x in pod["containers"]))
        self.assertEqual(staging["spec"]["volumes"], [{"name": "runs", "persistentVolumeClaim": {"claimName": "replay-runs"}}])
        guard = pod["initContainers"][0]["command"][-1]
        self.assertIn("test ! -e /state/agentsphere.state.json", guard)
        self.assertIn("\n" + DIGEST + "  /app/runs/import/aries\n", guard)
        self.assertNotIn("rm ", guard)

    def test_smoke_policy_stays_strict_and_cannot_silently_fallback(self):
        s = source(); s["workload"] = "merge-ranges-portable-v1"; s.pop("custom_prompt")
        with self.assertRaisesRegex(ValueError, "requires strict"):
            m.rebind(s, config())
        c = config(); c["replay_policy"] = "strict"
        p, _ = m.rebind(s, c)
        self.assertEqual(p["workload"], "merge-ranges-portable-v1")
        self.assertNotIn("custom_prompt", p)

    def test_transfer_integrity_and_new_output_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); bundle = root / "bundle"
            contents = {"tape": b'{"opaque":"must remain byte exact"}\n', "source_profile": json.dumps(source()).encode(),
                        "versions": b'{}\n', "aries": b'fake-test-binary-no-execution'}
            c = config()
            for key, rel in m.INPUTS.items():
                path = bundle / rel; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(contents[key])
                c["expected_sha256"][key] = m.sha(path)
            cfg = root / "env.json"; cfg.write_text(json.dumps(c))
            output = root / "prepared"
            proof = m.prepare(cfg, bundle, output)
            self.assertEqual((output / "import/tape.json").read_bytes(), contents["tape"])
            self.assertFalse(proof["cloud_execution_performed"])
            smoke = bundle / "inputs/smoke"; smoke.mkdir()
            for key in ("tape", "source_profile", "versions"):
                (smoke / Path(m.INPUTS[key]).name).write_bytes(contents[key])
            m.prepare(cfg, bundle, root / "smoke-prepared", "inputs/smoke")
            self.assertEqual((root / "smoke-prepared/import/tape.json").read_bytes(), contents["tape"])
            with self.assertRaisesRegex(ValueError, "relative directory"):
                m.prepare(cfg, bundle, root / "escape", "../elsewhere")
            with self.assertRaises(ValueError): m.prepare(cfg, bundle, output)
            (bundle / m.INPUTS["tape"]).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "hash mismatch"): m.prepare(cfg, bundle, root / "different")
            self.assertFalse((root / "different").exists())


if __name__ == "__main__":
    unittest.main()
