#!/usr/bin/env python3
"""Render the bounded CCE research deployment; never read or emit credentials.

Prepare node-local directories and the four named Secrets separately. The
controller profiles ConfigMap is supplied by the deployment procedure. This
renderer neither contacts Kubernetes nor creates cloud/provider allocations.
"""

import argparse
import json
from pathlib import Path
import re
from urllib.parse import urlparse


NAMESPACE = "aries-cce"
IMAGE_KEYS = ("runner", "e2b_adapter", "huawei_adapter", "caddy", "prometheus", "jaeger", "grafana")
CAPACITIES = {"runs": 8, "caddy": 1, "e2b": 1, "agentsphere": 1, "prometheus": 6, "jaeger": 4, "grafana": 1}


def metadata(name, namespaced=True):
    result = {"name": name, "labels": {"app.kubernetes.io/part-of": "aries-cce"}}
    if namespaced:
        result["namespace"] = NAMESPACE
    return result


def configmap(name, data):
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": metadata(name), "data": data}


def pvc_volume(name, claim):
    return {"name": name, "persistentVolumeClaim": {"claimName": "aries-" + claim}}


def cm_volume(name, config):
    return {"name": name, "configMap": {"name": config}}


def mount(name, path, readonly=False):
    return {"name": name, "mountPath": path, "readOnly": readonly}


def resources(cpu, memory, cpu_limit, memory_limit):
    return {"requests": {"cpu": cpu, "memory": memory}, "limits": {"cpu": cpu_limit, "memory": memory_limit}}


def container(name, image, resource):
    return {"name": name, "image": image, "imagePullPolicy": "IfNotPresent", "resources": resource,
            "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}}


def service(name, ports, selector=None):
    return {"apiVersion": "v1", "kind": "Service", "metadata": metadata(name),
            "spec": {"type": "ClusterIP", "selector": {"app": selector or name},
                     "ports": [{"name": label, "port": port, "targetPort": port} for label, port in ports]}}


def deployment(name, containers, volumes, node, account=None, host_network=False):
    pod = {"nodeSelector": {"kubernetes.io/hostname": node}, "automountServiceAccountToken": bool(account),
           "enableServiceLinks": False, "terminationGracePeriodSeconds": 300,
           "containers": containers, "volumes": volumes}
    if host_network:
        pod["hostNetwork"] = True
        pod["dnsPolicy"] = "ClusterFirstWithHostNet"
    if account:
        pod["serviceAccountName"] = account
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": metadata(name),
            "spec": {"replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": {"app": name, "app.kubernetes.io/part-of": "aries-cce"}}, "spec": pod}}}


def storage(name, capacity, node):
    pv_name = "aries-cce-" + name
    return [
        {"apiVersion": "v1", "kind": "PersistentVolume", "metadata": metadata(pv_name, False),
         "spec": {"capacity": {"storage": str(capacity) + "Gi"}, "volumeMode": "Filesystem",
                  "accessModes": ["ReadWriteOnce"], "persistentVolumeReclaimPolicy": "Retain",
                  "storageClassName": "", "claimRef": {"namespace": NAMESPACE, "name": "aries-" + name},
                  "local": {"path": "/var/lib/aries-cce/" + name},
                  "nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [
                      {"key": "kubernetes.io/hostname", "operator": "In", "values": [node]}]}]}}}},
        {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": metadata("aries-" + name),
         "spec": {"storageClassName": "", "volumeName": pv_name, "accessModes": ["ReadWriteOnce"],
                  "resources": {"requests": {"storage": str(capacity) + "Gi"}}}},
    ]


def adapter(name, image, provider, port, secret, token_env, state, node):
    health = (
        "import json,os,urllib.request; "
        f"r=urllib.request.Request('http://127.0.0.1:{port}/v1/health',data=b'{{}}',"
        "headers={'Content-Type':'application/json','Authorization':'Bearer '+os.environ["
        + repr(token_env) + "]}); "
        "d=json.load(urllib.request.urlopen(r,timeout=3)); "
        f"assert d['schema']==1 and d['provider']=={provider!r} and not d['stopping']"
    )
    c = container(name, image, resources("50m", "128Mi", "500m", "512Mi"))
    c["securityContext"].update(runAsUser=10001, runAsGroup=10001, runAsNonRoot=True, readOnlyRootFilesystem=True)
    c.update(envFrom=[{"secretRef": {"name": secret}}],
             env=[{"name": "PYTHONDONTWRITEBYTECODE", "value": "1"}, {"name": "PYTHONUNBUFFERED", "value": "1"}],
             args=["--listen", f"127.0.0.1:{port}", "--max-sandboxes", "4", "--max-timeout", "3600"],
             ports=[{"containerPort": port}], volumeMounts=[mount("state", "/state"), mount("tmp", "/tmp")],
             readinessProbe={"exec": {"command": ["python", "-c", health]}, "periodSeconds": 10, "timeoutSeconds": 5},
             startupProbe={"exec": {"command": ["python", "-c", health]}, "periodSeconds": 5, "timeoutSeconds": 5, "failureThreshold": 60})
    return [deployment(name, [c], [pvc_volume("state", state), {"name": "tmp", "emptyDir": {}}], node, host_network=True)]


def render(args, images):
    url = urlparse(args.public_url)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("--public-url must be a credential-free HTTPS origin")
    items = [{"apiVersion": "v1", "kind": "Namespace", "metadata": metadata(NAMESPACE, False)},
             {"apiVersion": "v1", "kind": "LimitRange", "metadata": metadata("aries-runtime-defaults"),
              "spec": {"limits": [{"type": "Container", "default": {"cpu": "1500m", "memory": "1536Mi"},
                                    "defaultRequest": {"cpu": "100m", "memory": "128Mi"}}]}}]
    for name, size in CAPACITIES.items():
        items.extend(storage(name, size, args.node))
    for name in ("aries-controller", "aries-prometheus"):
        items.append({"apiVersion": "v1", "kind": "ServiceAccount", "metadata": metadata(name)})
    items.extend([
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": metadata("aries-controller"),
         "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "get", "list", "watch", "delete"]},
                   {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create", "get"]},
                   {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
                   {"apiGroups": ["networking.k8s.io"], "resources": ["networkpolicies"], "verbs": ["create", "get", "delete"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": metadata("aries-controller"),
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "aries-controller"},
         "subjects": [{"kind": "ServiceAccount", "name": "aries-controller", "namespace": NAMESPACE}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole", "metadata": metadata("aries-cce-node-metrics", False),
         "rules": [{"apiGroups": [""], "resources": ["nodes/proxy"], "resourceNames": [args.node], "verbs": ["get"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding", "metadata": metadata("aries-cce-node-metrics", False),
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "aries-cce-node-metrics"},
         "subjects": [{"kind": "ServiceAccount", "name": "aries-prometheus", "namespace": NAMESPACE}]},
    ])
    items.append(configmap("aries-caddy", {"Caddyfile": (Path(__file__).resolve().parents[1] / "e2b/Caddyfile").read_text()}))
    runner = container("runner", images["runner"], resources("100m", "128Mi", "1", "512Mi"))
    runner.update(command=["/bin/sh", "-c", "trap 'exit 0' TERM INT; while :; do sleep 3600 & wait $!; done"], workingDir="/app", envFrom=[{"secretRef": {"name": "runner-settings"}}],
                  env=[{"name": "HOME", "value": "/tmp"}, {"name": "ARIES_ECS_PRIVATE_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}},
                       {"name": "ARIES_E2B_ADAPTER_URL", "value": "http://127.0.0.1:8787"},
                       {"name": "ARIES_HUAWEI_ADAPTER_URL", "value": "http://127.0.0.1:8788"},
                       {"name": "ARIES_MODEL_PROXY_PUBLIC_URL", "value": args.public_url.rstrip("/")}],
                  volumeMounts=[mount("runs", "/app/runs"), mount("profiles", "/app/profiles/cce", True), mount("tmp", "/tmp")])
    runner["securityContext"]["readOnlyRootFilesystem"] = True
    caddy = container("caddy", images["caddy"], resources("25m", "64Mi", "250m", "128Mi"))
    caddy["securityContext"].update(readOnlyRootFilesystem=True)
    caddy["securityContext"]["capabilities"]["add"] = ["NET_BIND_SERVICE"]
    caddy.update(env=[{"name": "ARIES_MODEL_PROXY_PUBLIC_URL", "value": args.public_url.rstrip("/")},
                      {"name": "ARIES_MODEL_PROXY_TLS_NAME", "value": url.hostname}],
                 ports=[{"name": "http", "containerPort": 80}, {"name": "https", "containerPort": 443}],
                 volumeMounts=[mount("caddy-config", "/etc/caddy", True), mount("caddy-data", "/data"), mount("caddy-temp", "/config"), mount("caddy-tmp", "/tmp")])
    items.append(deployment("aries-controller", [runner, caddy], [pvc_volume("runs", "runs"), pvc_volume("caddy-data", "caddy"),
                            cm_volume("profiles", "cce-profiles"), cm_volume("caddy-config", "aries-caddy"),
                            {"name": "tmp", "emptyDir": {}}, {"name": "caddy-tmp", "emptyDir": {}}, {"name": "caddy-temp", "emptyDir": {}}], args.node, "aries-controller", host_network=True))
    items.append(service("aries-controller", [("http", 80), ("https", 443)]))
    items.extend(adapter("aries-e2b-adapter", images["e2b_adapter"], "e2b-cloud", 8787, "e2b-settings", "ARIES_E2B_ADAPTER_TOKEN", "e2b", args.node))
    items.extend(adapter("aries-huawei-adapter", images["huawei_adapter"], "huawei-agentsphere", 8788, "huawei-settings", "ARIES_HUAWEI_ADAPTER_TOKEN", "agentsphere", args.node))

    prometheus_config = {
        "global": {"scrape_interval": "15s", "evaluation_interval": "15s"},
        "scrape_configs": [{"job_name": "cce-node-cadvisor", "scheme": "https",
                            "metrics_path": f"/api/v1/nodes/{args.node}/proxy/metrics/cadvisor",
                            "authorization": {"type": "Bearer", "credentials_file": "/var/run/secrets/kubernetes.io/serviceaccount/token"},
                            "tls_config": {"ca_file": "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"},
                            "static_configs": [{"targets": ["kubernetes.default.svc:443"]}],
                            "metric_relabel_configs": [{"source_labels": ["namespace"], "regex": NAMESPACE, "action": "keep"}]}],
    }
    # JSON is YAML-compatible and avoids a third-party renderer dependency.
    items.append(configmap("aries-prometheus-config", {"prometheus.yml": json.dumps(prometheus_config, indent=2)}))
    prom = container("prometheus", images["prometheus"], resources("100m", "256Mi", "500m", "768Mi"))
    prom["securityContext"].update(runAsUser=65534, runAsGroup=65534, runAsNonRoot=True)
    prom.update(args=["--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.path=/prometheus", "--storage.tsdb.retention.time=7d",
                      "--storage.tsdb.retention.size=5GB", "--web.enable-otlp-receiver"], ports=[{"containerPort": 9090}],
                volumeMounts=[mount("data", "/prometheus"), mount("config", "/etc/prometheus", True)],
                readinessProbe={"httpGet": {"path": "/-/ready", "port": 9090}, "initialDelaySeconds": 5})
    items.extend([deployment("aries-prometheus", [prom], [pvc_volume("data", "prometheus"), cm_volume("config", "aries-prometheus-config")], args.node, "aries-prometheus"),
                  service("aries-prometheus", [("http", 9090)])])

    jaeger_config = {
        "service": {"extensions": ["jaeger_storage", "jaeger_query"],
                    "pipelines": {"traces": {"receivers": ["otlp"], "processors": ["batch"], "exporters": ["jaeger_storage_exporter"]}}},
        "extensions": {"jaeger_query": {"storage": {"traces": "local"}, "max_clock_skew_adjust": "0s"},
                       "jaeger_storage": {"backends": {"local": {"badger": {"directories": {"keys": "/data/keys", "values": "/data/values"},
                                                                                  "ephemeral": False, "ttl": {"spans": "168h"}}}}}},
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}, "grpc": {"endpoint": "0.0.0.0:4317"}}}},
        "processors": {"batch": {}}, "exporters": {"jaeger_storage_exporter": {"trace_storage": "local"}},
    }
    items.append(configmap("aries-jaeger-config", {"config.yaml": json.dumps(jaeger_config, indent=2)}))
    jaeger = container("jaeger", images["jaeger"], resources("100m", "128Mi", "500m", "512Mi"))
    jaeger.update(args=["--config=/etc/jaeger/config.yaml"], ports=[{"containerPort": p} for p in (4317, 4318, 16686)],
                  volumeMounts=[mount("data", "/data"), mount("config", "/etc/jaeger", True)],
                  readinessProbe={"tcpSocket": {"port": 16686}, "initialDelaySeconds": 10})
    items.extend([deployment("aries-jaeger", [jaeger], [pvc_volume("data", "jaeger"), cm_volume("config", "aries-jaeger-config")], args.node),
                  service("aries-jaeger", [("otlp-grpc", 4317), ("otlp-http", 4318), ("query", 16686)])])

    datasources = {"apiVersion": 1, "datasources": [
        {"name": "Prometheus", "uid": "aries-prometheus", "type": "prometheus", "access": "proxy", "url": "http://aries-prometheus:9090", "isDefault": True}]}
    providers = {"apiVersion": 1, "providers": [{"name": "ARIES", "type": "file", "options": {"path": "/var/lib/aries-dashboards"}}]}
    dashboard = {"uid": "aries-cce-resources", "title": "ARIES CCE Pod Resources", "schemaVersion": 39,
                 "refresh": "15s", "time": {"from": "now-1h", "to": "now"}, "panels": []}
    for index, (title, expr, unit) in enumerate([
        ("CPU cores", 'sum by (pod) (rate(container_cpu_usage_seconds_total{namespace="aries-cce",container!="",container!="POD"}[2m]))', "cores"),
        ("Memory working set", 'sum by (pod) (container_memory_working_set_bytes{namespace="aries-cce",container!="",container!="POD"})', "bytes"),
    ]):
        dashboard["panels"].append({"id": index + 1, "type": "timeseries", "title": title,
                                     "gridPos": {"x": 0, "y": index * 9, "w": 24, "h": 9},
                                     "datasource": {"type": "prometheus", "uid": "aries-prometheus"},
                                     "targets": [{"refId": "A", "expr": expr, "legendFormat": "{{pod}}"}],
                                     "fieldConfig": {"defaults": {"unit": unit}, "overrides": []}})
    items.extend([configmap("aries-grafana-datasources", {"datasources.yaml": json.dumps(datasources)}),
                  configmap("aries-grafana-providers", {"dashboards.yaml": json.dumps(providers)}),
                  configmap("aries-grafana-dashboards", {"resources.json": json.dumps(dashboard)})])
    grafana = container("grafana", images["grafana"], resources("50m", "128Mi", "500m", "384Mi"))
    grafana["securityContext"].update(runAsUser=472, runAsGroup=472, runAsNonRoot=True)
    grafana.update(env=[{"name": "GF_SECURITY_ADMIN_USER", "valueFrom": {"secretKeyRef": {"name": "grafana-admin", "key": "admin-user"}}},
                       {"name": "GF_SECURITY_ADMIN_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "grafana-admin", "key": "admin-password"}}},
                       {"name": "GF_AUTH_ANONYMOUS_ENABLED", "value": "false"}, {"name": "GF_ANALYTICS_REPORTING_ENABLED", "value": "false"},
                       {"name": "GF_ANALYTICS_CHECK_FOR_UPDATES", "value": "false"}], ports=[{"containerPort": 3000}],
                   volumeMounts=[mount("data", "/var/lib/grafana"), mount("sources", "/etc/grafana/provisioning/datasources", True),
                                 mount("providers", "/etc/grafana/provisioning/dashboards", True), mount("dashboards", "/var/lib/aries-dashboards", True)],
                   readinessProbe={"httpGet": {"path": "/api/health", "port": 3000}, "initialDelaySeconds": 10})
    items.extend([deployment("aries-grafana", [grafana], [pvc_volume("data", "grafana"), cm_volume("sources", "aries-grafana-datasources"),
                            cm_volume("providers", "aries-grafana-providers"), cm_volume("dashboards", "aries-grafana-dashboards")], args.node),
                  service("aries-grafana", [("http", 3000)])])
    if args.offline_images:
        # Single-node lab mode: verified imports, no registry resolution. The
        # digest lock remains explicit in Pod annotations and is checked before
        # apply by prepare-cache.py; tags cannot be replaced by a remote pull.
        for item in items:
            if item["kind"] != "Deployment":
                continue
            template = item["spec"]["template"]
            locked = {}
            for current in template["spec"]["containers"]:
                ref, digest = current["image"].split("@")
                locked[current["name"]] = digest
                current["image"] = ref
                current["imagePullPolicy"] = "Never"
            template["metadata"]["annotations"] = {"aries.dev/locked-images": json.dumps(locked, sort_keys=True)}
    return {"apiVersion": "v1", "kind": "List", "items": items}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default="192.168.0.119", help="exact Node name and kubernetes.io/hostname label")
    parser.add_argument("--public-url", default="https://119.13.108.208")
    parser.add_argument("--image-lock", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--offline-images", action="store_true", help="Use verified node-local image tags with pull Never; run prepare-cache.py first")
    args = parser.parse_args()
    try:
        images = json.loads(args.image_lock.read_text())
        if not isinstance(images, dict):
            raise ValueError("image-lock must be a JSON object")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", args.node):
            raise ValueError("--node must be the exact Kubernetes node name")
        for name in IMAGE_KEYS:
            if not isinstance(images.get(name), str) or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", images[name]):
                raise ValueError(f"image-lock {name} must be a complete sha256-pinned image reference")
        result = render(args, images)
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
