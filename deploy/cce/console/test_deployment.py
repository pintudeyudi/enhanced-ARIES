"""Deployment boundary and migration contracts; run on the Linux test host."""
import copy
import json
import unittest

from deployment import render


SHA = "a" * 64
MODEL_ROUTE = """\t@model {
\t\tpath /v1/chat/completions /v1/models
\t\tmethod GET POST
\t}
\thandle @model {
\t\trequest_body {
\t\t\tmax_size 67108864
\t\t}
\t\treverse_proxy 127.0.0.1:8082 {
\t\t\tlb_retries 0
\t\t}
\t}
"""
CADDY = """{
\tadmin off
\tdefault_sni {$ARIES_MODEL_PROXY_TLS_NAME:localhost}
}
{$ARIES_MODEL_PROXY_PUBLIC_URL} {
\ttls {
\t\tissuer acme https://acme-v02.api.letsencrypt.org/directory
\t}
\t# ARIES console begin
\t@console path /console /console/*
\thandle @console {
\t\tbasic_auth {
\t\t\t{$ARIES_CONSOLE_USER} {$ARIES_CONSOLE_PASSWORD_HASH}
\t\t}
\t\treverse_proxy 127.0.0.1:8088
\t}
\t# ARIES console end
""" + MODEL_ROUTE + "\thandle {\n\t\trespond \"Not found\" 404\n\t}\n}\n"


def deployment_fixture():
    runner = {"name": "runner", "image": "runner:original",
              "envFrom": [{"secretRef": {"name": "runner-settings"}}],
              "volumeMounts": [{"name": "runs", "mountPath": "/app/runs"}]}
    caddy = {"name": "caddy", "image": "caddy:cached", "imagePullPolicy": "Never",
             "env": [{"name": "ARIES_MODEL_PROXY_PUBLIC_URL", "value": "https://example.test"},
                     {"name": "ARIES_CONSOLE_USER", "valueFrom": {
                         "secretKeyRef": {"name": "aries-console-auth", "key": "ARIES_CONSOLE_USER"}}},
                     {"name": "ARIES_CONSOLE_PASSWORD_HASH", "valueFrom": {
                         "secretKeyRef": {"name": "aries-console-auth", "key": "ARIES_CONSOLE_PASSWORD_HASH"}}}],
             "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                 "capabilities": {"drop": ["ALL"], "add": ["NET_BIND_SERVICE"]}},
             "volumeMounts": [{"name": "caddy-config", "mountPath": "/etc/caddy", "readOnly": True},
                              {"name": "caddy-data", "mountPath": "/data"},
                              {"name": "caddy-tmp", "mountPath": "/tmp"}]}
    executor = {"name": "console", "image": "python:original", "command": ["python", "/console/server.py"],
                "envFrom": [{"secretRef": {"name": "runner-settings"}}],
                "env": [{"name": "ARIES_CONSOLE_WEB", "value": "/console/web"},
                        {"name": "ARIES_CONSOLE_PUBLIC_ORIGIN", "value": "https://example.test"},
                        {"name": "ARIES_HUAWEI_ADAPTER_URL", "value": "http://127.0.0.1:8788"}],
                "securityContext": {"runAsUser": 10001, "runAsGroup": 10001, "runAsNonRoot": True,
                                    "readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                    "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [{"name": "console-code", "mountPath": "/console", "readOnly": True},
                                 {"name": "console-web", "mountPath": "/console/web", "readOnly": True},
                                 {"name": "console-catalog", "mountPath": "/console/catalog", "readOnly": True},
                                 {"name": "console-bin", "mountPath": "/console/bin", "readOnly": True},
                                 {"name": "runs", "mountPath": "/app/runs", "subPath": "console-workspace"}]}
    init = {"name": "console-binaries", "image": "runner:original",
            "command": ["sh", "-ec", "check then copy validated runtime"],
            "volumeMounts": [{"name": "runs", "mountPath": "/console/native", "readOnly": True,
                              "subPath": "console-runtime/" + SHA},
                             {"name": "console-bin", "mountPath": "/console/bin"}]}
    pod = {"containers": [runner, caddy, executor], "initContainers": [init],
           "hostNetwork": True, "dnsPolicy": "ClusterFirstWithHostNet",
           "automountServiceAccountToken": True, "serviceAccountName": "aries-controller",
           "nodeSelector": {"kubernetes.io/hostname": "node3"}, "terminationGracePeriodSeconds": 420,
           "volumes": [{"name": "runs", "persistentVolumeClaim": {"claimName": "aries-runs"}},
                       {"name": "caddy-config", "configMap": {"name": "aries-caddy"}},
                       {"name": "caddy-data", "persistentVolumeClaim": {"claimName": "aries-caddy"}},
                       {"name": "caddy-tmp", "emptyDir": {}},
                       {"name": "console-code", "configMap": {"name": "old-code"}},
                       {"name": "console-catalog", "configMap": {"name": "old-catalog"}},
                       {"name": "console-web", "configMap": {"name": "old-web"}},
                       {"name": "console-bin", "emptyDir": {}}]}
    return {"metadata": {"name": "aries-controller", "namespace": "aries-cce"},
            "spec": {"selector": {"matchLabels": {"app": "aries-controller"}},
                     "template": {"metadata": {"labels": {"app": "aries-controller"},
                                                "annotations": {"custom-owner": "keep", "aries.dev/console-content-sha256": "old",
                                                                "aries.dev/console-native-sha256": SHA}},
                                  "spec": pod}}}


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.args = {
            "controller": deployment_fixture(), "huawei": {"sentinel": "unchanged-adapter"},
            "e2b": {"spec": {"template": {"spec": {"containers": [{"image": "python:cached"}]}}}},
            "caddy_config": {"data": {"Caddyfile": CADDY}},
            "catalog": {"profiles": [{"id": "custom", "ready": True}]},
            "code": {"server.py": "server source", "adapter_control.py": "helper source", "progress.py": "progress source", "performance_report.py": "report source"},
            "web": {"index.html": "<html>old UI</html>", "app.js": "old JS", "style.css": "old CSS"},
            "web_server_source": "static-only Python source", "runtime": {"binary_sha256": SHA}}

    def get_resource(self, result, kind, name):
        return next(r for r in result["resources"] if r["kind"] == kind and r["metadata"]["name"] == name)

    def test_custom_ttl_overrides_inherited_short_task_ceiling_only_in_executor(self):
        pod = self.args["controller"]["spec"]["template"]["spec"]
        pod["containers"][2]["env"].append({"name": "ARIES_SANDBOX_TIMEOUT_SECONDS", "value": "600"})
        self.args["catalog"]["profiles"] = [
            {"id": "short", "ready": True, "profile": {"sandbox": {"timeout_seconds": 600}}},
            {"id": "custom", "ready": True, "profile": {"sandbox": {"timeout_seconds": 1800}}}]
        before = copy.deepcopy(self.args)
        result = render(**self.args)
        containers = result["controller_template"]["spec"]["containers"]
        executor = next(c for c in containers if c["name"] == "executor")
        limits = [e for e in executor["env"] if e["name"] == "ARIES_SANDBOX_TIMEOUT_SECONDS"]
        self.assertEqual(limits, [{"name": "ARIES_SANDBOX_TIMEOUT_SECONDS", "value": "1800"}])
        self.assertEqual(containers[0], before["controller"]["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(executor["envFrom"], [{"secretRef": {"name": "runner-settings"}}])
        self.assertEqual(self.args, before)
        self.assertEqual(json.loads(next(r for r in result["resources"] if r["kind"] == "ConfigMap" and "catalog.json" in r["data"])["data"]["catalog.json"]), self.args["catalog"])

    def test_ready_profile_cannot_silently_raise_deployment_ceiling(self):
        self.args["catalog"]["profiles"][0]["profile"] = {"sandbox": {"timeout_seconds": 1801}}
        with self.assertRaisesRegex(ValueError, "TTL ceiling"):
            render(**self.args)

    def test_frontend_updates_do_not_roll_executor_or_gateway(self):
        original = render(**self.args)
        self.args["web"]["app.js"] = "new UI only"
        self.args["web_server_source"] = "updated static-only server"
        changed = render(**self.args)
        self.assertEqual(original["controller_template"], changed["controller_template"])
        self.assertEqual(original["gateway_deployment"], changed["gateway_deployment"])
        self.assertEqual(original["caddyfile"], changed["caddyfile"])
        self.assertNotEqual(original["frontend_deployment"], changed["frontend_deployment"])
        self.assertNotEqual(original["frontend_config_maps"], changed["frontend_config_maps"])

    def test_backend_update_does_not_roll_ui(self):
        original = render(**self.args)
        self.args["code"]["server.py"] += "\nnew API code"
        changed = render(**self.args)
        self.assertNotEqual(original["controller_template"], changed["controller_template"])
        self.assertEqual(original["frontend_deployment"], changed["frontend_deployment"])
        self.assertEqual(original["gateway_deployment"], changed["gateway_deployment"])

    def test_dashboard_has_no_execution_credentials_or_persistence(self):
        result = render(**self.args)
        pod = result["frontend_deployment"]["spec"]["template"]["spec"]
        self.assertIs(pod["hostNetwork"], False)
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertNotIn("serviceAccountName", pod)
        self.assertNotIn("initContainers", pod)
        self.assertEqual({v["name"] for v in pod["volumes"]}, {"ui-code", "ui-web"})
        self.assertTrue(all("configMap" in v for v in pod["volumes"]))
        self.assertEqual(len(pod["containers"]), 1)
        web = pod["containers"][0]
        self.assertNotIn("envFrom", web)
        self.assertTrue(all("valueFrom" not in e for e in web["env"]))
        self.assertEqual(web["securityContext"]["runAsUser"], 10001)
        self.assertIs(web["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual(web["securityContext"]["capabilities"], {"drop": ["ALL"]})
        self.assertTrue(all(m["readOnly"] for m in web["volumeMounts"]))
        self.assertTrue(all(r["kind"] not in {"Secret", "Role", "RoleBinding", "ServiceAccount"}
                            for r in result["frontend_resources"]))
        self.assertEqual(web["image"], "python:cached")
        self.assertEqual(web["readinessProbe"]["httpGet"]["path"], "/healthz")

    def test_executor_preserves_lifecycle_runtime_and_private_data(self):
        before = copy.deepcopy(self.args["controller"]["spec"]["template"]["spec"])
        result = render(**self.args)
        pod = result["controller_template"]["spec"]
        self.assertEqual([c["name"] for c in pod["containers"]], ["runner", "executor"])
        self.assertEqual(pod["containers"][0], before["containers"][0])
        self.assertEqual(pod["initContainers"], before["initContainers"])
        self.assertEqual(pod["terminationGracePeriodSeconds"], 420)
        self.assertEqual(pod["serviceAccountName"], "aries-controller")
        old, new = before["containers"][2], pod["containers"][1]
        self.assertEqual(old["securityContext"], new["securityContext"])
        self.assertEqual(old["envFrom"], new["envFrom"])
        old_mounts = [m for m in old["volumeMounts"] if m["name"] != "console-web"]
        self.assertEqual(old_mounts, new["volumeMounts"])
        env = {e["name"]: e for e in new["env"]}
        self.assertEqual(env["ARIES_CONSOLE_API_ONLY"]["value"], "1")
        self.assertNotIn("ARIES_CONSOLE_WEB", env)
        self.assertEqual(env["ARIES_HUAWEI_ADAPTER_URL"]["value"], "http://127.0.0.1:8788")
        annotations = result["controller_template"]["metadata"]["annotations"]
        self.assertEqual(annotations["custom-owner"], "keep")
        self.assertNotIn("aries.dev/console-content-sha256", annotations)
        self.assertNotIn("aries.dev/console-native-sha256", annotations)
        self.assertEqual(annotations["aries.dev/executor-native-sha256"], SHA)
        self.assertTrue(all(not v["name"].startswith("caddy-") and v["name"] != "console-web"
                            for v in pod["volumes"]))

    def test_gateway_keeps_auth_and_model_route_and_has_no_execution_identity(self):
        result = render(**self.args)
        text = result["caddyfile"]
        self.assertIn(MODEL_ROUTE, text)
        self.assertEqual(text.split("# ARIES console begin")[0], CADDY.split("# ARIES console begin")[0])
        self.assertEqual(text.split("# ARIES console end")[1], CADDY.split("# ARIES console end")[1])
        self.assertIn("@console path /console /console/*", text)
        self.assertIn("@console_api path /console/api /console/api/*", text)
        self.assertLess(text.index("basic_auth"), text.index("handle @console_api"))
        self.assertLess(text.index("handle @console_api"), text.index("reverse_proxy aries-console."))
        self.assertEqual(text.count("header_up -Authorization"), 2)
        gateway = result["gateway_deployment"]
        self.assertEqual(gateway["spec"]["strategy"], {"type": "Recreate"})
        pod = gateway["spec"]["template"]["spec"]
        self.assertIs(pod["hostNetwork"], True)
        self.assertEqual(pod["dnsPolicy"], "ClusterFirstWithHostNet")
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertNotIn("serviceAccountName", pod)
        self.assertNotIn("envFrom", pod["containers"][0])
        self.assertEqual(pod["containers"][0]["env"], self.args["controller"]["spec"]["template"]["spec"]["containers"][1]["env"])
        self.assertEqual({v["name"] for v in pod["volumes"]}, {"caddy-config", "caddy-data", "caddy-tmp"})
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/hostname": "node3"})

    def test_render_is_idempotent_after_split_and_does_not_mutate_inputs(self):
        before = copy.deepcopy(self.args)
        first = render(**self.args)
        self.assertEqual(self.args, before)
        after_args = copy.deepcopy(self.args)
        after_args["controller"]["spec"]["template"] = first["controller_template"]
        after_args["existing_gateway"] = first["gateway_deployment"]
        after_args["caddy_config"] = first["gateway_config_map"]
        second = render(**after_args)
        self.assertEqual(first, second)

    def test_shared_volume_and_unrelated_container_are_preserved(self):
        pod = self.args["controller"]["spec"]["template"]["spec"]
        observer = {"name": "unrelated-observer", "image": "observer:keep", "volumeMounts": [
            {"name": "caddy-data", "mountPath": "/observe-caddy", "readOnly": True}]}
        pod["containers"].append(observer)
        pod["volumes"].append({"name": "unrelated-volume", "emptyDir": {}})
        result = render(**self.args)["controller_template"]["spec"]
        self.assertIn(observer, result["containers"])
        self.assertIn("caddy-data", {v["name"] for v in result["volumes"]})
        self.assertIn("unrelated-volume", {v["name"] for v in result["volumes"]})

    def test_frontend_only_resource_set_cannot_mutate_executor_or_gateway(self):
        result = render(**self.args)
        resources = result["frontend_resources"]
        deployments = [r["metadata"]["name"] for r in resources if r["kind"] == "Deployment"]
        services = [r["metadata"]["name"] for r in resources if r["kind"] == "Service"]
        self.assertEqual(deployments, ["aries-console"])
        self.assertEqual(services, ["aries-console"])
        self.assertEqual({r["metadata"]["name"] for r in resources if r["kind"] == "ConfigMap"},
                         set(result["frontend_config_maps"].values()))
        self.assertTrue(all(r.get("immutable") is True for r in resources if r["kind"] == "ConfigMap"))

    def test_rejects_wrong_native_runtime_and_ambiguous_existing_executor(self):
        self.args["runtime"]["binary_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "does not pin"):
            render(**self.args)
        self.args["runtime"]["binary_sha256"] = SHA
        self.args["controller"]["spec"]["template"]["spec"]["containers"].append({"name": "executor"})
        with self.assertRaisesRegex(ValueError, "exactly one"):
            render(**self.args)

    def test_rejects_unknown_static_files_and_missing_route(self):
        self.args["web"]["credentials.txt"] = "must not be published"
        with self.assertRaisesRegex(ValueError, "Static files"):
            render(**self.args)
        del self.args["web"]["credentials.txt"]
        self.args["caddy_config"]["data"]["Caddyfile"] = MODEL_ROUTE
        with self.assertRaisesRegex(ValueError, "console route"):
            render(**self.args)


if __name__ == "__main__":
    unittest.main()
