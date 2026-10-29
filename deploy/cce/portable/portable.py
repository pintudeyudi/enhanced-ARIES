#!/usr/bin/env python3
"""Prepare a fresh, offline-first CCE replay installation. Never apply or run a benchmark."""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
from urllib.parse import urlparse

SHA = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
KEYS = {"namespace", "node", "storage_class", "model_origin", "sandbox_template", "sandbox_architecture",
        "assume_network_isolation", "replay_policy", "timing", "images", "expected_sha256", "tls_secret",
        "adapter_secret", "runs_size", "ledger_size"}
INPUTS = {"tape": "inputs/tape.json", "source_profile": "inputs/source-profile.json",
          "versions": "inputs/versions.json", "aries": "bin/linux-amd64/aries"}


def sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def check_config(c):
    if set(c) != KEYS:
        raise ValueError("config keys must match environment.example.json exactly")
    for key in ("namespace", "tls_secret", "adapter_secret"):
        if not isinstance(c[key], str) or not NAME.fullmatch(c[key]):
            raise ValueError(key + " must be a Kubernetes DNS label")
    if c["namespace"] in ("default", "kube-system", "aries-cce"):
        raise ValueError("use a NEW dedicated namespace, not the original environment")
    for key in ("node", "storage_class", "sandbox_template"):
        if not isinstance(c[key], str) or not c[key] or any(x in c[key] for x in ("\n", "\r", "\0", "REPLACE")):
            raise ValueError(key + " must be replaced with the internal environment value")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", c["node"]):
        raise ValueError("node must be a hostname label value")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", c["sandbox_template"]):
        raise ValueError("sandbox_template must be the internal pinned template:build identity")
    if ":" not in c["sandbox_template"]:
        raise ValueError("sandbox_template requires an explicit build identity")
    if c["sandbox_architecture"] != "arm64":
        raise ValueError("this transfer targets ARM sandbox with amd64 control/Harness")
    if type(c["assume_network_isolation"]) is not bool:
        raise ValueError("assume_network_isolation must be explicit boolean")
    if c["replay_policy"] not in ("strict", "workload") or c["timing"] not in ("zero", "recorded"):
        raise ValueError("choose explicit strict/workload policy and zero/recorded timing")
    u = urlparse(c["model_origin"])
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.path not in ("", "/") or u.query or u.fragment:
        raise ValueError("model_origin must be an internal credential-free HTTPS origin")
    if u.hostname in ("localhost", "127.0.0.1", "::1") or "REPLACE" in c["model_origin"]:
        raise ValueError("model_origin must be reachable from the native Harness and sandbox")
    for key in ("runs_size", "ledger_size"):
        if not re.fullmatch(r"[1-9][0-9]*Gi", c[key]):
            raise ValueError(key + " must be a positive Gi size")
    if set(c["images"]) != {"runner", "huawei_adapter", "caddy"}:
        raise ValueError("images requires runner, huawei_adapter and caddy")
    for ref in c["images"].values():
        if not re.fullmatch(r"[A-Za-z0-9./:_-]+@sha256:[0-9a-f]{64}", ref):
            raise ValueError("infrastructure images must have exact imported SHA256 digest references")
    if set(c["expected_sha256"]) != set(INPUTS):
        raise ValueError("expected_sha256 requires all four transferred inputs")
    if any(not isinstance(v, str) or not SHA.fullmatch(v) for v in c["expected_sha256"].values()):
        raise ValueError("input SHA256 values must come from the transfer manifest")


def rebind(source, c):
    """Keep workload, prompt, model, budgets and native source/image identity exact."""
    if (source.get("agent_type"), source.get("placement"), source.get("sandbox_backend")) != (
            "jiuwenswarm", "external", "huawei-agentsphere"):
        raise ValueError("only archived external Jiuwen Huawei profiles are supported")
    if source.get("workload") not in ("custom-prompt-v1", "merge-ranges-portable-v1"):
        raise ValueError("supported inputs are custom PPT or the archived merge-ranges-portable-v1 smoke")
    if source["workload"] == "custom-prompt-v1":
        prompt = source.get("custom_prompt", {})
        if hashlib.sha256(prompt.get("instruction", "").encode()).hexdigest() != prompt.get("sha256"):
            raise ValueError("exact prompt checksum mismatch")
        if prompt.get("evaluation") != "observation-only":
            raise ValueError("custom prompt must retain observation-only evaluation")
    elif c["replay_policy"] != "strict":
        raise ValueError("native merge-ranges Jiuwen smoke requires strict policy; no automatic downgrade")
    if not re.search(r"@sha256:[0-9a-f]{64}$", source.get("harness", {}).get("jiuwen_image", "")):
        raise ValueError("source Jiuwen image must be pinned; do not replace the native image")
    if source.get("execution", {}).get("concurrency") != 1 or source["execution"].get("attempts") != 1:
        raise ValueError("single-owner deployment requires recorded concurrency=attempts=1")
    timeout = source.get("sandbox", {}).get("timeout_seconds")
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise ValueError("archived profile must have an explicit supported sandbox TTL")
    p = copy.deepcopy(source)
    changes = []

    def replace(path, value, reason):
        target = p
        for part in path[:-1]:
            target = target.setdefault(part, {})
        old = target.get(path[-1])
        if old != value:
            changes.append({"field": ".".join(path), "before": old, "after": value, "reason": reason})
        target[path[-1]] = value

    replace(["name"], c["namespace"] + "-custom-replay", "new independent run owner")
    replace(["versions_file"], "versions.json", "byte-identical transferred catalog")
    replace(["output_dir"], "/app/runs/results", "results stay inside the internal environment")
    replace(["sandbox", "template"], c["sandbox_template"], "explicit ARM test subject change; no historical baseline rewrite")
    replace(["sandbox", "adapter_url"], "http://127.0.0.1:8788", "new co-located adapter")
    replace(["sandbox", "token_env"], "ARIES_HUAWEI_ADAPTER_TOKEN", "new Secret, no inherited credentials")
    replace(["sandbox", "assume_network_isolation"], c["assume_network_isolation"], "explicit operator assumption, not verified isolation")
    replace(["harness", "backend"], "kubernetes", "internal CCE runs native amd64 Harness")
    replace(["harness", "bridge_host"], "", "resolve fresh Controller PodIP through Downward API")
    replace(["harness", "kubernetes"], {"namespace": c["namespace"], "host_network": False,
             "node_selector": {"kubernetes.io/hostname": c["node"], "kubernetes.io/arch": "amd64"},
             "kubectl_path": "/usr/local/bin/kubectl"}, "new cluster; imported exact native image, ordinary Pod networking")
    if p["harness"].get("docker_socket"):
        raise ValueError("source requires a Docker socket; unsupported portable profile")
    for key, value in {"mode": "replay", "replay_policy": c["replay_policy"], "timing": c["timing"],
                       "tape_file": "tape.json", "proxy_public_url": c["model_origin"].rstrip("/"),
                       "proxy_listen": "127.0.0.1:8082", "base_url": "", "api_key_env": "ARIES_DISABLED_UPSTREAM_KEY"}.items():
        replace(["model", key], value, "explicit offline model replay; no upstream credentials or fallback")
    return p, changes


def manifests(c, p, profile_text, versions_text):
    ns = c["namespace"]
    def obj(kind, name, spec=None, api="v1"):
        d = {"apiVersion": api, "kind": kind, "metadata": {"name": name, "namespace": ns}}
        if spec is not None:
            d["spec"] = spec
        return d
    def cm(name, data):
        d = obj("ConfigMap", name); d.update(immutable=True, data=data); return d
    def mount(name, path, ro=False):
        return {"name": name, "mountPath": path, "readOnly": ro}
    def volume(name, claim):
        return {"name": name, "persistentVolumeClaim": {"claimName": claim}}
    def env(name, value):
        return {"name": name, "value": str(value)}
    def secret_env(name):
        return {"name": name, "valueFrom": {"secretKeyRef": {"name": c["adapter_secret"], "key": name}}}
    def container(name, image, cpu="1", memory="512Mi"):
        return {"name": name, "image": image, "imagePullPolicy": "Never",
                "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"cpu": cpu, "memory": memory}},
                "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}}
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}}
    items = [namespace]
    for name, size in (("replay-runs", c["runs_size"]), ("replay-ledger", c["ledger_size"])):
        items.append(obj("PersistentVolumeClaim", name, {"storageClassName": c["storage_class"], "accessModes": ["ReadWriteOnce"],
                     "resources": {"requests": {"storage": size}}}))
    items.append(obj("ServiceAccount", "replay-controller"))
    role = obj("Role", "replay-controller", api="rbac.authorization.k8s.io/v1")
    role["rules"] = [{"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "get", "list", "watch", "delete"]},
                     {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create", "get"]},
                     {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
                     {"apiGroups": ["networking.k8s.io"], "resources": ["networkpolicies"], "verbs": ["create", "get", "delete"]}]
    binding = obj("RoleBinding", "replay-controller", api="rbac.authorization.k8s.io/v1")
    binding.update(roleRef={"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "replay-controller"},
                   subjects=[{"kind": "ServiceAccount", "name": "replay-controller", "namespace": ns}])
    caddyfile = '''{\n admin off\n auto_https off\n}\n:8443 {\n tls /tls/tls.crt /tls/tls.key\n @model {\n  path /v1/chat/completions /v1/models\n  method GET POST\n }\n handle @model {\n  request_body {\n   max_size 67108864\n  }\n  reverse_proxy 127.0.0.1:8082 {\n   lb_retries 0\n  }\n }\n handle {\n  respond "Not found" 404\n }\n}\n'''
    items += [role, binding, cm("replay-config", {"replay-profile.json": profile_text, "versions.json": versions_text}),
              cm("replay-caddy", {"Caddyfile": caddyfile})]
    runner = container("runner", c["images"]["runner"], "2", "2Gi")
    runner.update(command=["/bin/sh", "-c", "trap 'exit 0' TERM INT; while :; do sleep 3600 & wait $!; done"],
                  workingDir="/app/runs/import", env=[secret_env("ARIES_HUAWEI_ADAPTER_TOKEN"),
                    env("HOME", "/tmp"), env("ARIES_SANDBOX_TIMEOUT_SECONDS", p["sandbox"]["timeout_seconds"]),
                    env("ARIES_MAX_CONCURRENCY", 1), env("ARIES_MAX_ATTEMPTS", 1),
                    {"name": "ARIES_ECS_PRIVATE_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}}],
                  volumeMounts=[mount("runs", "/app/runs"), mount("runtime", "/runtime", True), mount("runner-tmp", "/tmp"),
                                mount("sa-token", "/var/run/secrets/kubernetes.io/serviceaccount", True)])
    runner["securityContext"]["readOnlyRootFilesystem"] = True
    adapter = container("huawei-adapter", c["images"]["huawei_adapter"])
    adapter["securityContext"].update(runAsUser=10001, runAsGroup=10001, runAsNonRoot=True, readOnlyRootFilesystem=True)
    adapter.update(args=["--listen", "127.0.0.1:8788", "--max-sandboxes", "4", "--max-timeout", str(p["sandbox"]["timeout_seconds"])],
                   env=[secret_env(k) for k in ("HUAWEI_AGENTSPHERE_API_KEY", "HUAWEI_AGENTSPHERE_API_URL", "HUAWEI_AGENTSPHERE_GATEWAY_URL", "ARIES_HUAWEI_ADAPTER_TOKEN")] + [
                       env("HUAWEI_SANDBOX_TEMPLATE_ID", c["sandbox_template"]), env("HUAWEI_AGENTSPHERE_ASSUME_NETWORK_ISOLATION", str(c["assume_network_isolation"]).lower()),
                       env("PYTHONDONTWRITEBYTECODE", 1), env("PYTHONUNBUFFERED", 1)],
                   volumeMounts=[mount("ledger", "/state"), mount("adapter-tmp", "/tmp")])
    health = "import json,os,urllib.request; r=urllib.request.Request('http://127.0.0.1:8788/v1/health',data=b'{}',headers={'Content-Type':'application/json','Authorization':'Bearer '+os.environ['ARIES_HUAWEI_ADAPTER_TOKEN']}); d=json.load(urllib.request.urlopen(r,timeout=3)); assert d['provider']=='huawei-agentsphere' and not d['stopping']"
    adapter["readinessProbe"] = {"exec": {"command": ["python", "-c", health]}, "periodSeconds": 10, "timeoutSeconds": 5}
    caddy = container("model-tls", c["images"]["caddy"], "250m", "128Mi")
    caddy.update(ports=[{"containerPort": 8443}], volumeMounts=[mount("caddy-config", "/etc/caddy", True), mount("tls", "/tls", True),
                  mount("caddy-data", "/data"), mount("caddy-temp", "/config")], readinessProbe={"tcpSocket": {"port": 8443}})
    init = container("verify-import", c["images"]["runner"])
    # Immutable import file hashes + a fresh ownership marker; never import another adapter ledger.
    checks = "\n".join(c["expected_sha256"][key] + "  /app/runs/import/" + filename for key, filename in
                       (("tape", "tape.json"), ("aries", "aries")))
    script = "set -eu\nsha256sum -c - <<'IMPORT_HASHES'\n" + checks + "\nIMPORT_HASHES\n" + "\n".join([
        "if [ ! -e /state/portable-owner ]; then",
        "  test ! -e /state/agentsphere.state.json",
        "  printf '%s\\n' '" + ns + "' > /state/portable-owner",
        "fi", "test \"$(cat /state/portable-owner)\" = '" + ns + "'",
        "chown 10001:10001 /state", "chmod 0700 /state",
        "cp /app/runs/import/aries /runtime/aries", "chmod 0555 /runtime/aries",
        "cmp /app/runs/import/replay-profile.json /config/replay-profile.json",
        "cmp /app/runs/import/versions.json /config/versions.json"])
    init["securityContext"]["capabilities"]["add"] = ["CHOWN", "FOWNER", "DAC_OVERRIDE"]
    init.update(command=["/bin/sh", "-c", script], volumeMounts=[mount("runs", "/app/runs", True), mount("ledger", "/state"),
                mount("runtime", "/runtime"), mount("config", "/config", True)])
    # Only runner receives the projected Kubernetes identity; adapter/model TLS do not.
    volumes = [volume("runs", "replay-runs"), volume("ledger", "replay-ledger"), {"name": "config", "configMap": {"name": "replay-config"}},
               {"name": "caddy-config", "configMap": {"name": "replay-caddy"}}, {"name": "tls", "secret": {"secretName": c["tls_secret"]}},
               {"name": "sa-token", "projected": {"sources": [{"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}},
                 {"configMap": {"name": "kube-root-ca.crt", "items": [{"key": "ca.crt", "path": "ca.crt"}]}},
                 {"downwardAPI": {"items": [{"path": "namespace", "fieldRef": {"fieldPath": "metadata.namespace"}}]}}]}}]
    volumes += [{"name": name, "emptyDir": {}} for name in ("runtime", "runner-tmp", "adapter-tmp", "caddy-data", "caddy-temp")]
    pod = {"nodeSelector": {"kubernetes.io/hostname": c["node"], "kubernetes.io/arch": "amd64"},
           "serviceAccountName": "replay-controller", "automountServiceAccountToken": False, "hostNetwork": False,
           "enableServiceLinks": False, "terminationGracePeriodSeconds": 300, "initContainers": [init],
           "containers": [runner, adapter, caddy], "volumes": volumes}
    items.append(obj("Deployment", "replay-controller", {"replicas": 0, "strategy": {"type": "Recreate"},
                    "selector": {"matchLabels": {"app": "replay-controller"}},
                    "template": {"metadata": {"labels": {"app": "replay-controller"}}, "spec": pod}}, "apps/v1"))
    items.append(obj("Service", "replay-model", {"type": "ClusterIP", "selector": {"app": "replay-controller"},
                    "ports": [{"name": "https", "port": 443, "targetPort": 8443}]}))
    staging = obj("Pod", "replay-import", {"nodeSelector": pod["nodeSelector"], "restartPolicy": "Never", "automountServiceAccountToken": False,
                 "containers": [{"name": "import", "image": c["images"]["runner"], "imagePullPolicy": "Never", "command": ["sleep", "infinity"],
                                  "volumeMounts": [mount("runs", "/app/runs")]}], "volumes": [volume("runs", "replay-runs")]})
    return {"apiVersion": "v1", "kind": "List", "items": items}, staging


def prepare(config_path, bundle, output, inputs_dir="inputs"):
    c = json.loads(config_path.read_text()); check_config(c)
    selected = Path(inputs_dir)
    if selected.is_absolute() or ".." in selected.parts:
        raise ValueError("inputs-dir must be a relative directory inside the transfer bundle")
    paths = {k: bundle / (selected / Path(v).name if k != "aries" else Path(v)) for k, v in INPUTS.items()}
    for key, path in paths.items():
        if not path.is_file() or sha(path) != c["expected_sha256"][key]:
            raise ValueError("transfer hash mismatch: " + key)
    source = json.loads(paths["source_profile"].read_text())
    p, changes = rebind(source, c)
    profile_text = json.dumps(p, ensure_ascii=False, indent=2) + "\n"
    versions_text = paths["versions"].read_text()
    main, staging = manifests(c, p, profile_text, versions_text)
    if output.exists():
        raise ValueError("output directory already exists; use a new revision, never overwrite prepared evidence")
    output.mkdir(parents=True, mode=0o700)
    imp = output / "import"; imp.mkdir(mode=0o700)
    for key, dest in (("tape", "tape.json"), ("aries", "aries"), ("versions", "versions.json")):
        shutil.copyfile(paths[key], imp / dest)
        (imp / dest).chmod(0o555 if key == "aries" else 0o400)
    for filename, data in (("replay-profile.json", profile_text),):
        (imp / filename).write_text(data); (imp / filename).chmod(0o400)
    provenance = {"schema": 1, "control_architecture": "amd64", "sandbox_architecture_requested": c["sandbox_architecture"],
        "sandbox_architecture_verified": False, "source_input_sha256": c["expected_sha256"],
        "replay_profile_sha256": sha(imp / "replay-profile.json"), "environment_overrides": changes,
        "native_image": source["harness"]["jiuwen_image"], "input_selection": inputs_dir, "cloud_execution_performed": False,
        "caveats": ["Offline preflight does not prove network, ARM template, tool dependency or end-to-end readiness.",
                    "Only tool-message string differences are permitted in Workload; no tool command rewriting or automatic fallback."]}
    for name, value in (("resources.json", main), ("import-pod.json", staging), ("provenance.json", provenance)):
        (output / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n"); (output / name).chmod(0o600)
    shutil.copyfile(output / "provenance.json", imp / "provenance.json"); (imp / "provenance.json").chmod(0o400)
    return provenance


def preflight(directory):
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "amd64"):
        raise ValueError("run preflight on the designated Linux amd64 jump host, not the workstation or ARM sandbox")
    imp = directory.resolve() / "import"
    proof = json.loads((directory / "provenance.json").read_text())
    for key, name in (("aries", "aries"), ("tape", "tape.json"), ("versions", "versions.json")):
        if sha(imp / name) != proof["source_input_sha256"][key]:
            raise ValueError("prepared input hash mismatch: " + key)
    if sha(imp / "replay-profile.json") != proof["replay_profile_sha256"]:
        raise ValueError("prepared profile changed; regenerate a new revision")
    clean = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp"}
    r = subprocess.run([str(imp / "aries"), "cloud", "--validate-replay", str(imp / "replay-profile.json")],
                       env=clean, capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise ValueError("native offline replay validation failed: " + r.stderr[-4000:])
    report = json.loads(r.stdout)
    if not report.get("ok"):
        raise ValueError("native offline replay validation did not report success")
    path = directory / "offline-preflight.json"; path.write_text(json.dumps(report, indent=2) + "\n"); path.chmod(0o600)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare"); p.add_argument("--config", type=Path, required=True); p.add_argument("--bundle", type=Path, required=True); p.add_argument("--output", type=Path, required=True); p.add_argument("--inputs-dir", default="inputs")
    p = commands.add_parser("preflight"); p.add_argument("--prepared", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.config, args.bundle, args.output, args.inputs_dir)
            print(json.dumps({"ok": True, "prepared": str(args.output), "applied": False, "benchmark_started": False}))
        else:
            print(json.dumps(preflight(args.prepared)))
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
