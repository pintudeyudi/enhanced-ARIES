"""Pure renderer for the independent console UI and gateway workloads.

This module reads no files, contacts no cluster, and performs no deployment.
The installer owns the idle check and the handover of the gateway's host ports.
"""
import copy
import hashlib
import json
import re


# Explicit operator ceiling for this CCE console, below both adapters' 3600s cap.
# This is independent of each profile's requested TTL (short tasks keep 600s).
SANDBOX_TIMEOUT_CEILING = 1800


def _digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _resource(kind, name, namespace, **fields):
    return {"apiVersion": "v1", "kind": kind,
            "metadata": {"name": name, "namespace": namespace}, **fields}


def _config_map(prefix, data, namespace):
    return _resource("ConfigMap", prefix + "-" + _digest(data)[:12], namespace,
                     immutable=True, data=copy.deepcopy(data))


def _one(items, name, label):
    matches = [item for item in items if item.get("name") == name]
    if len(matches) != 1:
        raise ValueError("Expected exactly one " + label + ": " + name)
    return matches[0]


def _deployment(name, namespace, pod_spec, annotations=None):
    labels = {"app": name, "app.kubernetes.io/part-of": "aries-cce"}
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": namespace},
            "spec": {"replicas": 1, "revisionHistoryLimit": 5,
                     "strategy": {"type": "Recreate"},
                     "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": labels, "annotations": annotations or {}},
                                  "spec": pod_spec}}}


def _console_route(caddyfile, namespace):
    begin, end = "# ARIES console begin", "# ARIES console end"
    if caddyfile.count(begin) != 1 or caddyfile.count(end) != 1:
        raise ValueError("Caddyfile must contain exactly one existing console route block")
    pattern = re.compile(r"(?m)^[ \t]*# ARIES console begin.*?^[ \t]*# ARIES console end", re.S)
    route = """\t# ARIES console begin
\t@console path /console /console/*
\thandle @console {
\t\troute {
\t\t\tbasic_auth {
\t\t\t\t{$ARIES_CONSOLE_USER} {$ARIES_CONSOLE_PASSWORD_HASH}
\t\t\t}
\t\t\tredir /console /console/ 308
\t\t\t@console_api path /console/api /console/api/*
\t\t\thandle @console_api {
\t\t\t\turi strip_prefix /console
\t\t\t\treverse_proxy 127.0.0.1:8088 {
\t\t\t\t\theader_up -Authorization
\t\t\t\t}
\t\t\t}
\t\t\thandle {
\t\t\t\turi strip_prefix /console
\t\t\t\treverse_proxy aries-console.NAMESPACE.svc.cluster.local:8080 {
\t\t\t\t\theader_up -Authorization
\t\t\t\t}
\t\t\t}
\t\t}
\t}
\t# ARIES console end""".replace("NAMESPACE", namespace)
    result, count = pattern.subn(lambda match: route, caddyfile)
    if count != 1:
        raise ValueError("Cannot replace existing Caddy console route")
    return result


def render(controller, huawei, e2b, caddy_config, catalog, code, web,
           web_server_source, runtime, existing_gateway=None):
    """Return desired resources while preserving the deployed native executor.

    ``huawei`` is intentionally unchanged: this UI migration never modifies
    Adapter configuration, RBAC, or its localhost-only listener.
    ``caddy_config`` is the old or current gateway ConfigMap. For a subsequent
    render, supply ``existing_gateway`` because Caddy has left the controller.
    """
    namespace = controller["metadata"].get("namespace", "aries-cce")
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", namespace):
        raise ValueError("Invalid namespace")
    native_sha = runtime.get("binary_sha256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", native_sha):
        raise ValueError("A validated native binary SHA-256 is required")
    if set(web) != {"index.html", "app.js", "style.css"}:
        raise ValueError("Static files must be exactly index.html, app.js, and style.css")
    if not isinstance(web_server_source, str) or not web_server_source:
        raise ValueError("Static server source is required")
    for profile in catalog.get("profiles", []):
        if profile.get("ready"):
            ttl = profile.get("profile", {}).get("sandbox", {}).get("timeout_seconds", 0)
            if type(ttl) is not int or not 0 <= ttl <= SANDBOX_TIMEOUT_CEILING:
                raise ValueError("Ready profile exceeds the console sandbox TTL ceiling: " + str(profile.get("id")))
    backend_code = {name: code[name] for name in ("server.py", "adapter_control.py", "progress.py", "performance_report.py")}
    cm_code = _config_map("aries-console-code", backend_code, namespace)
    cm_catalog = _config_map("aries-console-catalog", {
        "catalog.json": json.dumps(catalog, ensure_ascii=False, sort_keys=True)}, namespace)
    cm_web = _config_map("aries-console-web", web, namespace)
    cm_web_server = _config_map("aries-console-ui-code", {"web_server.py": web_server_source}, namespace)
    caddyfile = _console_route(caddy_config["data"]["Caddyfile"], namespace)
    cm_gateway = _config_map("aries-gateway-caddy", {
        **caddy_config["data"], "Caddyfile": caddyfile}, namespace)

    template = copy.deepcopy(controller["spec"]["template"])
    pod = template["spec"]
    old_containers = pod["containers"]
    executors = [c for c in old_containers if c.get("name") in {"console", "executor"}]
    if len(executors) != 1:
        raise ValueError("Expected exactly one existing console or executor container")
    executor = executors[0]
    executor["name"] = "executor"
    executor["env"] = [e for e in executor.get("env", [])
                       if e["name"] not in {"ARIES_CONSOLE_WEB", "ARIES_CONSOLE_API_ONLY", "ARIES_SANDBOX_TIMEOUT_SECONDS"}]
    executor["env"].append({"name": "ARIES_CONSOLE_API_ONLY", "value": "1"})
    executor["env"].append({"name": "ARIES_SANDBOX_TIMEOUT_SECONDS", "value": str(SANDBOX_TIMEOUT_CEILING)})
    executor["volumeMounts"] = [m for m in executor.get("volumeMounts", [])
                               if m["name"] != "console-web"]
    pod["containers"] = [c for c in old_containers if c.get("name") != "caddy"]
    native_init = _one(pod.get("initContainers", []), "console-binaries", "native init container")
    if not any(m.get("subPath") == "console-runtime/" + native_sha and m.get("readOnly") is True
               for m in native_init.get("volumeMounts", [])):
        raise ValueError("Native init container does not pin the requested validated runtime")

    # The existing gateway owns its own volume definitions after the first split.
    gateway_source = (existing_gateway or controller)["spec"]["template"]["spec"]
    gateway_container = copy.deepcopy(_one(gateway_source["containers"], "caddy", "gateway container"))
    gateway_mounts = {m["name"] for m in gateway_container.get("volumeMounts", [])}
    gateway_volumes = [copy.deepcopy(v) for v in gateway_source.get("volumes", [])
                       if v["name"] in gateway_mounts]
    if {v["name"] for v in gateway_volumes} != gateway_mounts:
        raise ValueError("Gateway is missing a mounted volume")
    caddy_mounts = [m for m in gateway_container.get("volumeMounts", []) if m["mountPath"] == "/etc/caddy"]
    if len(caddy_mounts) != 1:
        raise ValueError("Gateway must mount its Caddyfile at /etc/caddy")
    config_volume = _one(gateway_volumes, caddy_mounts[0]["name"], "Caddy config volume")
    if "configMap" not in config_volume:
        raise ValueError("Gateway configuration must use a ConfigMap")
    config_volume["configMap"]["name"] = cm_gateway["metadata"]["name"]

    # Remove only migrated volumes that no remaining workload still references.
    used = {m["name"] for c in pod["containers"] + pod.get("initContainers", [])
            for m in c.get("volumeMounts", [])}
    removable = gateway_mounts | {"console-web"}
    pod["volumes"] = [v for v in pod.get("volumes", [])
                      if v["name"] not in removable or v["name"] in used]
    for name, config in (("console-code", cm_code), ("console-catalog", cm_catalog)):
        volume = _one(pod["volumes"], name, "executor volume")
        volume["configMap"]["name"] = config["metadata"]["name"]
    annotations = template.setdefault("metadata", {}).setdefault("annotations", {})
    for name in ("aries.dev/console-content-sha256", "aries.dev/console-native-sha256"):
        annotations.pop(name, None)
    annotations["aries.dev/executor-content-sha256"] = _digest({
        "code": backend_code, "catalog": catalog, "native_sha256": native_sha, "api_only": True})
    annotations["aries.dev/executor-native-sha256"] = native_sha

    image = e2b["spec"]["template"]["spec"]["containers"][0]["image"]
    static_security = {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
                       "readOnlyRootFilesystem": True, "runAsNonRoot": True,
                       "runAsUser": 10001, "runAsGroup": 10001}
    ui_container = {
        "name": "web", "image": image, "imagePullPolicy": "Never",
        "command": ["python", "/console-ui/web_server.py"],
        "env": [{"name": k, "value": v} for k, v in {
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
            "ARIES_CONSOLE_WEB": "/console-ui/web", "ARIES_CONSOLE_PORT": "8080"}.items()],
        "securityContext": static_security,
        "resources": {"requests": {"cpu": "10m", "memory": "32Mi"},
                      "limits": {"cpu": "250m", "memory": "128Mi"}},
        "ports": [{"name": "http", "containerPort": 8080}],
        "volumeMounts": [{"name": "ui-code", "mountPath": "/console-ui", "readOnly": True},
                         {"name": "ui-web", "mountPath": "/console-ui/web", "readOnly": True}],
        "readinessProbe": {"httpGet": {"path": "/healthz", "port": "http"},
                           "initialDelaySeconds": 2, "periodSeconds": 5, "timeoutSeconds": 3}}
    ui_pod = {"hostNetwork": False, "dnsPolicy": "ClusterFirst",
              "automountServiceAccountToken": False, "enableServiceLinks": False,
              "nodeSelector": copy.deepcopy(pod.get("nodeSelector", {})),
              "containers": [ui_container],
              "volumes": [{"name": "ui-code", "configMap": {"name": cm_web_server["metadata"]["name"]}},
                          {"name": "ui-web", "configMap": {"name": cm_web["metadata"]["name"]}}]}
    ui_deployment = _deployment("aries-console", namespace, ui_pod, {
        "aries.dev/ui-content-sha256": _digest({"web": web, "server": web_server_source})})
    ui_deployment["spec"]["strategy"] = {"type": "RollingUpdate",
                                        "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}}
    ui_service = _resource("Service", "aries-console", namespace,
                           spec={"type": "ClusterIP", "selector": {"app": "aries-console"},
                                 "ports": [{"name": "http", "port": 8080, "targetPort": "http"}]})

    gateway_container.setdefault("readinessProbe", {
        "tcpSocket": {"port": 443}, "initialDelaySeconds": 2,
        "periodSeconds": 5, "timeoutSeconds": 3})
    gateway_pod = {"hostNetwork": True, "dnsPolicy": "ClusterFirstWithHostNet",
                   "automountServiceAccountToken": False, "enableServiceLinks": False,
                   "nodeSelector": copy.deepcopy(pod.get("nodeSelector", {})),
                   "terminationGracePeriodSeconds": 30,
                   "containers": [gateway_container], "volumes": gateway_volumes}
    for field in ("tolerations", "imagePullSecrets"):
        if field in gateway_source:
            gateway_pod[field] = copy.deepcopy(gateway_source[field])
    gateway = _deployment("aries-gateway", namespace, gateway_pod, {
        "aries.dev/gateway-content-sha256": _digest(cm_gateway["data"])})
    gateway_service = _resource("Service", "aries-gateway", namespace,
                                spec={"type": "ClusterIP", "selector": {"app": "aries-gateway"},
                                      "ports": [{"name": "http", "port": 80, "targetPort": 80},
                                                {"name": "https", "port": 443, "targetPort": 443}]})
    resources = [cm_code, cm_catalog, cm_web, cm_web_server, cm_gateway,
                 ui_service, ui_deployment, gateway_service, gateway]
    return {"resources": resources, "controller_template": template,
            "frontend_resources": [cm_web, cm_web_server, ui_service, ui_deployment],
            "frontend_deployment": ui_deployment,
            "frontend_config_maps": {"web": cm_web["metadata"]["name"],
                                     "ui_code": cm_web_server["metadata"]["name"]},
            "gateway_config_map": cm_gateway,
            "gateway_deployment": gateway, "caddyfile": caddyfile,
            "metadata": {"namespace": namespace, "native_sha256": native_sha,
                         "config_maps": {"code": cm_code["metadata"]["name"],
                                         "catalog": cm_catalog["metadata"]["name"],
                                         "web": cm_web["metadata"]["name"],
                                         "ui_code": cm_web_server["metadata"]["name"],
                                         "gateway": cm_gateway["metadata"]["name"]}}}
