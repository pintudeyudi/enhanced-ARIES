"""Gray-only AgentSphere control/data transport. Never uses SDK lifecycle APIs.

Private config/state contains credentials. Every public response is an allowlisted
projection. A sandbox from the account's gray listing is visible, but connection
requires a configured or owned selected template/build and fresh gray readback.
"""
from __future__ import annotations
import codecs
import datetime as dt
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import threading
import time
import uuid
from urllib.parse import urlsplit

GRAY_API = "https://agentsandbox-gray.cn-southwest-2.myhuaweicloud.com"
GRAY_HOST = urlsplit(GRAY_API).hostname
GATEWAY_ID = "34097c21-1f1f-4653-9e7c-cc8ae1bc98a7"
GATEWAY = "https://default-sandbox-gateway-gm2daojxmm.agentgateway.cn-southwest-2.huaweicloud-agentnetwork.com"
ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
API_ARCH = {"x86": "x86_64", "arm": "arm64"}
GUEST_ARCH = {"x86": "x86_64", "arm": "aarch64"}
TOKEN_FIELDS = ("envdAccessToken", "trafficAccessToken", "envdVersion", "domain")
MAX_RESPONSE = 4 << 20
MAX_OUTPUT = 2 << 20


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()


class GrayError(Exception):
    def __init__(self, code, status=502):
        self.code, self.status = code, status
        super().__init__(code)


def checked_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise GrayError("invalid_identifier", 400)
    return value


def number(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise GrayError("invalid_number", 400)
    return value


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class GrayProvider:
    def __init__(self, config_path, state_dir):
        p = Path(config_path)
        if p.is_symlink() or p.stat().st_mode & 0o077:
            raise GrayError("private_config_permissions_required", 500)
        self._config = json.loads(p.read_text())
        if self._config.get("api_url", GRAY_API) != GRAY_API:
            raise GrayError("production_endpoint_forbidden", 500)
        if self._config.get("gateway_url") != GATEWAY or self._config.get("gateway_id", GATEWAY_ID) != GATEWAY_ID:
            raise GrayError("unapproved_gateway", 500)
        self._api_key = self._config.get("api_key")
        if not isinstance(self._api_key, str) or not self._api_key or any(x in self._api_key for x in "\r\n"):
            raise GrayError("invalid_private_credential", 500)
        self._lock = threading.RLock()
        self._request_context = threading.local()
        self._creation_workers = set()
        self._connections = {}
        self._connecting = {}
        self._lifecycle_locks = {}
        self._locks = {}
        self._sessions = {}
        self._secrets = {self._api_key}
        self.templates = {}
        self.native_templates = {}
        self._allow = {}
        for role in ("templates", "native_templates"):
            for arch, raw in self._config.get(role, {}).items():
                if arch not in API_ARCH or not isinstance(raw, dict):
                    raise GrayError("invalid_template_configuration", 500)
                t = dict(raw)
                for key in ("template_id", "build_id"):
                    checked_id(t.get(key))
                if not isinstance(t.get("image"), str) or "@sha256:" not in t["image"]:
                    raise GrayError("template_image_digest_required", 500)
                t["cpu_count"] = number(t.get("cpu_count", 4), 1, 256)
                t["memory_mb"] = number(t.get("memory_mb", 8192), 128, 1048576)
                t.update(architecture=arch, role="benchmark" if role == "templates" else "ppt")
                self._allow[(t["template_id"], t["build_id"])] = t
                if role == "templates":
                    self.templates[arch] = t
                else:
                    self.native_templates[arch] = t
        if set(self.templates) != {"x86", "arm"}:
            raise GrayError("both_architectures_required", 500)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.state_dir.is_symlink():
            raise GrayError("invalid_state_directory", 500)
        os.chmod(self.state_dir, 0o700)
        self._state_path = self.state_dir / "provider.private.json"
        if self._state_path.exists():
            if self._state_path.is_symlink() or self._state_path.stat().st_mode & 0o077:
                raise GrayError("private_state_permissions_required", 500)
            self._state = json.loads(self._state_path.read_text())
            if self._state.get("api_url") != GRAY_API:
                raise GrayError("invalid_state_environment", 500)
        else:
            self._state = {"schema": 1, "api_url": GRAY_API, "owner": "gray-console-" + uuid.uuid4().hex,
                           "sandboxes": {}, "attempts": []}
            atomic_json(self._state_path, self._state)
        recovered_borrow = False
        for record in self._state["sandboxes"].values():
            self._remember_secrets(record.get("connection", {}))
            if record.get("borrow") and not record.get("deleted_at"):
                record["unsafe"] = {"reason": "benchmark_interrupted_by_restart", "at": utc(),
                                    "job_id": record["borrow"].get("owner")}
                record.pop("borrow", None)
                recovered_borrow = True
            if record.get("terminal") and not record.get("deleted_at"):
                record["unsafe"] = {"reason": "terminal_interrupted_by_restart", "at": utc(),
                                    "terminal_id": record["terminal"].get("id")}
                recovered_borrow = True
        if recovered_borrow:
            self._save()
        from .gray_template_catalog import TemplateCatalog
        self._template_catalog = TemplateCatalog(self)

    def _save(self):
        atomic_json(self._state_path, self._state)

    def _remember_secrets(self, value):
        for key in ("envdAccessToken", "trafficAccessToken"):
            if isinstance(value.get(key), str) and value[key]:
                self._secrets.add(value[key])

    def redact(self, value):
        text = str(value)
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            text = text.replace(secret, "[REDACTED]")
        return text

    def _diagnostic_text(self, value, limit=500):
        text = self.redact(value)
        text = re.sub(r"https?://[^\s<>\"']+", "[URL omitted]", text, flags=re.I)
        text = re.sub(r"(?i)(bearer\s+)[^\s,;]+", r"\1[REDACTED]", text)
        text = re.sub(r"(?i)((?:api[_-]?key|access[_-]?token|traffic[_-]?token|authorization|password|secret|cookie)\s*[=:]\s*)[^\s,;]+", r"\1[REDACTED]", text)
        return "".join(c for c in text if c in "\n\t" or ord(c) >= 32)[:limit]

    def _connection_diagnostic(self, status, exc=None):
        check = {"status": status, "code": None, "message": None, "http_status": None,
                 "exception_type": None, "checked_at": utc() if status != "pending" else None}
        if exc is None:
            return check
        original = getattr(exc, "connection_check", None)
        if isinstance(original, dict):
            return {k: original.get(k) for k in check}
        name = type(exc).__name__
        check["exception_type"] = self._diagnostic_text(name, 80)
        check["code"] = self._diagnostic_text(exc.code, 100) if isinstance(exc, GrayError) else {
            "NotFoundException": "sandbox_data_plane_not_found",
            "AuthenticationException": "sandbox_data_plane_authentication_failed",
            "TimeoutException": "sandbox_data_plane_timeout",
            "TimeoutError": "sandbox_data_plane_timeout",
        }.get(name, "sandbox_connection_check_failed")
        # The SDK may map both HTTP and Connect protocol errors to the same
        # exception class. Do not manufacture HTTP404 from NotFoundException.
        status_code = getattr(exc, "status_code", None)
        if status_code is None:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if type(status_code) is int and 100 <= status_code <= 599:
            check["http_status"] = status_code
        if name == "CommandExitException":
            check["message"] = "架构检查命令退出异常；退出码：" + str(getattr(exc, "exit_code", "unknown"))[:16]
        else:
            check["message"] = self._diagnostic_text(str(exc))
        return check

    @staticmethod
    def _require_connection_verified(record):
        # Existing records predate this check. Preserve their prior behavior;
        # only newly tracked pending/failed checks carry this explicit gate.
        check = record.get("connection_check")
        if isinstance(check, dict) and check.get("status") != "verified":
            raise GrayError("sandbox_connection_not_verified", 409)

    def _save_connection_check(self, sid, check, retained):
        with self._lock:
            record = self._state["sandboxes"][sid]
            record["connection_check"] = dict(check)
            record["diagnostic_retained"] = bool(retained)
            attempt = next((a for a in self._state["attempts"] if a.get("id") == record.get("attempt_id")
                            and a.get("sandbox_id") == sid), None)
            if attempt is not None:
                attempt["state"] = "ready" if check["status"] == "verified" else "connection_failed"
            self._save()

    def _audit(self, method, path, status=None, request_id=None):
        # Never log request bodies, response bodies, headers, or error messages.
        row = {"at": utc(), "host": GRAY_HOST, "tls_server_hostname": GRAY_HOST,
               "method": method, "path": path, "status": status}
        if isinstance(request_id, str) and ID.fullmatch(request_id) and self.redact(request_id) == request_id:
            row["request_id"] = request_id
        with self._lock:
            fd = os.open(self.state_dir / "control-audit.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT |
                         getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "a") as stream:
                stream.write(json.dumps(row) + "\n")

    def _request(self, method, path, payload=None, timeout=30):
        # No caller-configurable origin; reject URL/path traversal and redirects.
        if (method not in ("GET", "POST", "DELETE") or not isinstance(path, str)
                or not path.startswith("/") or path.startswith("//")
                or any(x in path for x in ("..", "\\", "\r", "\n", "#", ":"))):
            raise GrayError("control_route_forbidden", 403)
        allowed = (path in ("/sandboxes", "/v2/sandboxes?limit=100", "/v2/templates") or
                   re.fullmatch(r"/sandboxes/[A-Za-z0-9_-]+(?:/(?:connect|timeout))?", path) or
                   re.fullmatch(r"/templates/[A-Za-z0-9_-]+(?:/builds/[A-Za-z0-9_-]+)?", path))
        if not allowed or (path == "/v2/templates" and method != "GET"):
            raise GrayError("control_route_forbidden", 403)
        connection = http.client.HTTPSConnection(GRAY_HOST, 443, timeout=timeout, context=ssl.create_default_context())
        status = request_id = None
        try:
            connection.connect()
            if connection.sock.server_hostname != GRAY_HOST:
                raise GrayError("gray_tls_hostname_mismatch")
            body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
            headers = {"X-API-Key": self._api_key, "Host": GRAY_HOST, "Accept": "application/json",
                       "Accept-Encoding": "identity"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            status = response.status
            request_id = response.getheader("x-request-id")
            if 300 <= status < 400:
                raise GrayError("control_redirect_forbidden")
            if response.getheader("content-encoding", "").lower() not in ("", "identity"):
                raise GrayError("unexpected_control_encoding")
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise GrayError("control_response_too_large")
            return status, json.loads(raw) if raw else None
        except GrayError:
            raise
        except Exception:
            raise GrayError("gray_control_transport_failed") from None
        finally:
            connection.close()
            self._request_context.last = {"method": method, "path": path, "http_status": status,
                "request_id": request_id if isinstance(request_id, str) and ID.fullmatch(request_id)
                              and self.redact(request_id) == request_id else None, "at": utc()}
            self._audit(method, path, status, request_id)

    def _template_gate(self, t):
        path = "/templates/" + t["template_id"]
        status, template = self._request("GET", path)
        if status != 200 or not isinstance(template, dict) or template.get("templateID") != t["template_id"] or (template.get("arch") != API_ARCH[t["architecture"]] or template.get("gatewayID") != GATEWAY_ID):
            raise GrayError("gray_template_architecture_unconfirmed")
        status, build = self._request("GET", path + "/builds/" + t["build_id"])
        if (status != 200 or not isinstance(build, dict) or (build.get("templateID"), build.get("buildID")) != (t["template_id"], t["build_id"]) or build.get("status") != "ready" or
                (build.get("fromImage"), build.get("cpuCount"), build.get("memoryMB")) !=
                (t["image"], t["cpu_count"], t["memory_mb"])):
            raise GrayError("gray_build_identity_unconfirmed")
        return t

    def template_inventory(self, refresh=False):
        return self._template_catalog.inventory(refresh=refresh)

    def resolve_template(self, architecture, sandbox_profile="resources", template_id=None, build_id=None):
        """Resolve a concrete build at the fixed gray origin, never a fallback."""
        if architecture not in API_ARCH:
            raise GrayError("architecture_not_allowed", 400)
        if sandbox_profile not in ("resources", "harness"):
            raise GrayError("sandbox_profile_not_allowed", 400)
        if (template_id is None) != (build_id is None):
            raise GrayError("template_build_pair_required", 400)
        if template_id is not None:
            definition = self._template_catalog.resolve(architecture, sandbox_profile, template_id, build_id)
            return self._template_gate(definition)
        definitions = self.templates if sandbox_profile == "resources" else self.native_templates
        if architecture not in definitions:
            raise GrayError("harness_template_unavailable", 409)
        return self._template_gate(definitions[architecture])

    def _matching_template(self, detail):
        pair = (detail.get("templateID"), detail.get("buildID"))
        sid = detail.get("sandboxID")
        record = self._state["sandboxes"].get(sid)
        if record and not record.get("deleted_at") and "template_snapshot" in record:
            from .gray_template_catalog import snapshot_valid
            snapshot = record["template_snapshot"]
            if (not snapshot_valid(snapshot) or
                    pair != (snapshot.get("template_id"), snapshot.get("build_id")) or
                    pair != (record.get("template_id"), record.get("build_id")) or
                    snapshot.get("architecture") != record.get("architecture") or
                    (record.get("sandbox_profile") == "harness" and snapshot.get("role") != "ppt") or
                    (snapshot.get("role") == "ppt" and snapshot.get("harness_compatibility") == "precheck_required"
                     and record.get("sandbox_profile") != "harness")):
                return None
            return snapshot
        current = self._allow.get(pair)
        if current is not None:
            return current
        sid = detail.get("sandboxID")
        retained = self._config.get("retained_sandboxes", {}).get(sid)
        record = self._state["sandboxes"].get(sid)
        if not retained or not record or record.get("deleted_at") or record.get("purpose") != "interactive":
            return None
        if (pair != (retained.get("template_id"), retained.get("build_id")) or
                pair != (record.get("template_id"), record.get("build_id")) or
                retained.get("architecture") != record.get("architecture") or
                retained.get("role") != ("ppt" if record.get("sandbox_profile") == "harness" else "benchmark")):
            return None
        if (retained.get("architecture") not in API_ARCH or retained.get("role") not in ("benchmark", "ppt") or
                not isinstance(retained.get("image"), str) or "@sha256:" not in retained["image"] or
                type(retained.get("cpu_count")) is not int or type(retained.get("memory_mb")) is not int):
            raise GrayError("invalid_retained_sandbox_configuration", 500)
        return retained

    def _definition(self, detail):
        t = self._matching_template(detail)
        if t is None:
            raise GrayError("sandbox_template_not_allowlisted", 403)
        if (detail.get("cpuCount"), detail.get("memoryMB")) != (t["cpu_count"], t["memory_mb"]):
            raise GrayError("sandbox_resources_mismatch", 409)
        return t

    def _detail(self, sid, *, gate=True):
        checked_id(sid)
        status, detail = self._request("GET", "/sandboxes/" + sid)
        if status == 404:
            raise GrayError("sandbox_not_found", 404)
        if status != 200 or not isinstance(detail, dict) or detail.get("sandboxID") != sid:
            raise GrayError("gray_sandbox_identity_unconfirmed")
        if gate:
            self._definition(detail)
        self._remember_secrets(detail)
        return detail

    def _public(self, detail):
        sid = detail.get("sandboxID")
        with self._lock:
            record = dict(self._state["sandboxes"].get(sid, {}))
            terminal_active = any(s["sid"] == sid and s["state"] in ("opening", "running") for s in self._sessions.values())
            locked = sid in self._locks
        t = self._matching_template(detail)
        specs_match = bool(t) and (detail.get("cpuCount"), detail.get("memoryMB")) == (t["cpu_count"], t["memory_mb"])
        running = detail.get("state", "running") == "running"
        unsafe = bool(record.get("unsafe"))
        check = record.get("connection_check")
        unverified = isinstance(check, dict) and check.get("status") != "verified"
        row = {"id": sid, "sandbox_id": sid, "environment": "gray", "owned": bool(record),
               "architecture": t["architecture"] if t else "unknown", "allowed": specs_match,
               "connectable": specs_match and running and not unsafe and not unverified,
               "purpose": record.get("purpose", "external"), "locked": locked,
               "terminal_active": terminal_active, "unsafe": unsafe, "quarantined": unsafe,
               "can_benchmark": bool(specs_match and running and record and not record.get("deleted_at")
                   and record.get("purpose") == "interactive" and t["role"] in ("benchmark", "ppt")
                   and not unsafe and not locked and not terminal_active and not unverified)}
        if isinstance(check, dict):
            row["connection_check"] = {k: check.get(k) for k in (
                "status", "code", "message", "http_status", "exception_type", "checked_at")}
            row["diagnostic_retained"] = bool(record.get("diagnostic_retained"))
        if t:
            for source, target in (("name", "template_name"), ("image", "image"), ("harness_compatibility", "harness_compatibility")):
                if isinstance(t.get(source), str):
                    row[target] = self.redact(t[source])
        row["sandbox_profile"] = "harness" if t and t["role"] == "ppt" else "resources" if t else "unknown"
        row["compatible_kinds"] = ["resources", "ppt_replay", "custom", "custom_replay"] if t and t["role"] == "ppt" else ["resources"] if t else []
        row["can_harness"] = bool(row["can_benchmark"] and t and t["role"] == "ppt")
        row["can_manage_residency"] = bool(specs_match and running and record and not record.get("deleted_at")
            and record.get("purpose") == "interactive" and t["role"] in ("benchmark", "ppt") and not unsafe and not unverified)
        if unsafe:
            row["unsafe_reason"] = record["unsafe"].get("reason", "benchmark_state_unconfirmed")
        if not row["can_benchmark"]:
            row["benchmark_unavailable_reason"] = (
                "sandbox_benchmark_state_unsafe_delete_required" if unsafe else
                "sandbox_connection_not_verified" if unverified else
                "sandbox_busy" if locked else
                "sandbox_terminal_active" if terminal_active else
                "foreign_sandbox_reuse_forbidden" if not record else
                "sandbox_purpose_not_reusable" if record.get("purpose") != "interactive" else
                "sandbox_template_not_reusable" if not t or t["role"] not in ("benchmark", "ppt") else
                "sandbox_resources_mismatch" if not specs_match else "sandbox_not_running")
        for key, dest in (("templateID", "template_id"), ("buildID", "build_id"), ("state", "state"),
                          ("cpuCount", "cpu_count"), ("memoryMB", "memory_mb"), ("startedAt", "started_at"),
                          ("endAt", "end_at"), ("timeout", "timeout_seconds")):
            if isinstance(detail.get(key), (str, int, float)):
                row[dest] = self.redact(detail[key]) if isinstance(detail[key], str) else detail[key]
        row.setdefault("state", "running")
        if record.get("created_at"):
            row["created_at"] = record["created_at"]
        return row

    def list_sandboxes(self):
        status, rows = self._request("GET", "/v2/sandboxes?limit=100")
        if status != 200 or not isinstance(rows, list):
            raise GrayError("gray_inventory_failed")
        result = []
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("sandboxID"), str) and ID.fullmatch(row["sandboxID"]):
                # Standard E2B listings omit buildID. Fetch a fresh gray
                # detail for candidate configured templates before enabling connect.
                if not row.get("buildID") and (any(t["template_id"] == row.get("templateID") for t in self._allow.values()) or row["sandboxID"] in self._config.get("retained_sandboxes", {}) or row["sandboxID"] in self._state["sandboxes"]):
                    try:
                        row = {**row, **self._detail(row["sandboxID"], gate=False)}
                    except GrayError:
                        pass
                result.append(self._public(row))
        return result

    def get(self, sid):
        return self._public(self._detail(sid, gate=False))

    def acquire(self, sid, owner):
        checked_id(sid)
        checked_id(owner)
        with self._lock:
            if sid in self._locks and self._locks[sid] != owner:
                raise GrayError("sandbox_busy", 409)
            if any(s["sid"] == sid and s["state"] in ("opening", "running") for s in self._sessions.values()):
                raise GrayError("sandbox_terminal_active", 409)
            self._locks[sid] = owner

    def release(self, sid, owner):
        with self._lock:
            record = self._state["sandboxes"].get(sid, {})
            if record.get("unsafe") and not record.get("deleted_at"):
                raise GrayError("sandbox_quarantined", 409)
            if self._locks.get(sid) == owner:
                if record.get("borrow", {}).get("owner") == owner:
                    record.pop("borrow", None)
                    self._save()
                self._locks.pop(sid, None)

    def _lifecycle_mutex(self, sid):
        checked_id(sid)
        with self._lock:
            return self._lifecycle_locks.setdefault(sid, threading.RLock())

    def _owned_interactive(self, sid, detail=None, *, allow_unverified=False):
        record = self._state["sandboxes"].get(checked_id(sid))
        if not record or record.get("deleted_at"):
            raise GrayError("foreign_sandbox_reuse_forbidden", 403)
        if record.get("purpose") != "interactive":
            raise GrayError("sandbox_purpose_not_reusable", 409)
        if record.get("unsafe"):
            raise GrayError("sandbox_benchmark_state_unsafe_delete_required", 409)
        if not allow_unverified:
            self._require_connection_verified(record)
        detail = detail or self._detail(sid)
        t = self._definition(detail)
        if (t["role"] not in ("benchmark", "ppt") or (detail.get("templateID"), detail.get("buildID")) !=
                (record.get("template_id"), record.get("build_id"))):
            raise GrayError("sandbox_template_not_reusable", 409)
        if detail.get("state", "running") != "running":
            raise GrayError("sandbox_not_running", 409)
        # The durable POST receipt establishes ownership. If the API also returns
        # its owner metadata, it must agree; absent metadata is not synthesized.
        owner = (detail.get("metadata") or {}).get("aries_gray_console_owner")
        if owner is not None and owner != self._state["owner"]:
            raise GrayError("sandbox_owner_mismatch", 409)
        return record, detail, t

    def reserve_job(self, sid, architecture, owner, kind="resources"):
        """Local admission only; worker must verify actual cloud/guest identity.

        Persist before enqueue so a server restart cannot silently lend a possibly
        running sandbox to a second job. This method performs no network I/O.
        """
        checked_id(sid); checked_id(owner)
        if architecture not in self.templates:
            raise GrayError("architecture_not_allowed", 400)
        if kind not in ("resources", "ppt_replay", "custom", "custom_replay"):
            raise GrayError("job_kind_not_allowed", 400)
        with self._lock:
            record = self._state["sandboxes"].get(sid)
            if not record or record.get("deleted_at"):
                raise GrayError("foreign_sandbox_reuse_forbidden", 403)
            if record.get("purpose") != "interactive":
                raise GrayError("sandbox_purpose_not_reusable", 409)
            if record.get("unsafe"):
                raise GrayError("sandbox_benchmark_state_unsafe_delete_required", 409)
            self._require_connection_verified(record)
            t = self._matching_template({"sandboxID": sid, "templateID": record.get("template_id"), "buildID": record.get("build_id")})
            if not t or t["role"] not in ("benchmark", "ppt"):
                raise GrayError("sandbox_template_not_reusable", 409)
            if kind != "resources" and t["role"] != "ppt":
                raise GrayError("sandbox_harness_template_required", 409)
            if t["architecture"] != architecture or record.get("architecture") != architecture:
                raise GrayError("sandbox_architecture_mismatch", 409)
            previous_owner, previous_borrow = self._locks.get(sid), record.get("borrow")
            self.acquire(sid, owner)
            record["borrow"] = {"owner": owner, "kind": kind, "at": utc()}
            try:
                self._save()
            except Exception:
                if previous_borrow is None:
                    record.pop("borrow", None)
                else:
                    record["borrow"] = previous_borrow
                if previous_owner is None:
                    self._locks.pop(sid, None)
                else:
                    self._locks[sid] = previous_owner
                raise
            row = self._public({"sandboxID": sid, "templateID": t["template_id"], "buildID": t["build_id"],
                "cpuCount": t["cpu_count"], "memoryMB": t["memory_mb"], "state": "running"})
            row["identity_verification"] = "pending"
            return row

    def prepare_benchmark(self, sid, architecture, owner):
        return self._prepare_job(sid, architecture, owner, "resources")

    def prepare_harness(self, sid, architecture, owner):
        with self._lock:
            borrow = self._state["sandboxes"].get(sid, {}).get("borrow", {})
            kind = borrow.get("kind") if borrow.get("owner") == owner else None
        return self._prepare_job(sid, architecture, owner,
                                 kind if kind in ("ppt_replay", "custom", "custom_replay") else "custom")

    def _prepare_job(self, sid, architecture, owner, kind):
        self.reserve_job(sid, architecture, owner, kind)
        try:
            with self._lifecycle_mutex(sid):
                record, detail, t = self._owned_interactive(sid)
                if t["architecture"] != architecture:
                    raise GrayError("sandbox_architecture_mismatch", 409)
                if kind != "resources" and t["role"] != "ppt":
                    raise GrayError("sandbox_harness_template_required", 409)
                self._template_gate(t)
                # Always recheck guest architecture, even with a cached data link.
                sandbox = self._connection(sid, detail=detail)
                try:
                    result = sandbox.commands.run("uname -m", user="root", cwd="/", timeout=30, request_timeout=35)
                    if result.exit_code != 0 or result.stdout.strip() != GUEST_ARCH[architecture]:
                        raise GrayError("guest_architecture_mismatch")
                except GrayError:
                    raise
                except Exception:
                    raise GrayError("guest_architecture_unconfirmed") from None
                with self._lock:
                    if record.get("unsafe") or record.get("borrow", {}).get("owner") != owner:
                        raise GrayError("sandbox_borrow_lease_unconfirmed", 409)
                    record["borrow"].update(verified_at=utc())
                    self._save()
                return self._public(detail)
        except Exception:
            # Only read-only uname could have run during preparation. Preserve
            # quarantine and its original error while releasing this reservation.
            with self._lock:
                record = self._state["sandboxes"].get(sid, {})
                if record.get("borrow", {}).get("owner") == owner:
                    record.pop("borrow", None)
                    self._save()
                if self._locks.get(sid) == owner:
                    self._locks.pop(sid, None)
            raise

    def borrowed_native_template(self, sid, owner):
        """Select the owned Guest's actual template after its lease was verified."""
        with self._lifecycle_mutex(sid):
            record, _, template = self._owned_interactive(sid)
            borrow = record.get("borrow", {})
            if (self._locks.get(sid) != owner or borrow.get("owner") != owner or
                    not borrow.get("verified_at") or borrow.get("kind") not in ("ppt_replay", "custom", "custom_replay") or
                    template["role"] != "ppt"):
                raise GrayError("native_borrow_lease_unconfirmed", 409)
            return dict(template)

    def borrowed_native_connection(self, sid, owner):
        """Private lease export for the fixed-gray adapter subprocess only.

        Callers must write it to a private file, never an HTTP response or log.
        Existing tokens come from this console's authenticated creation/readback.
        """
        checked_id(sid); checked_id(owner)
        with self._lifecycle_mutex(sid):
            with self._lock:
                record = self._state["sandboxes"].get(sid, {})
                borrow = record.get("borrow", {})
                if (self._locks.get(sid) != owner or borrow.get("owner") != owner or
                        borrow.get("kind") not in ("ppt_replay", "custom", "custom_replay") or
                        not borrow.get("verified_at")):
                    raise GrayError("native_borrow_lease_unconfirmed", 409)
            record, detail, t = self._owned_interactive(sid)
            if t["role"] != "ppt":
                raise GrayError("sandbox_harness_template_required", 409)
            self._template_gate(t)
            tokens = record.get("connection", {})
            if not all(isinstance(tokens.get(k), str) and tokens[k] for k in ("envdAccessToken", "trafficAccessToken", "envdVersion")):
                raise GrayError("sandbox_connection_tokens_unavailable", 409)
            return {"sandboxID": sid, **{k: tokens.get(k) for k in TOKEN_FIELDS}}

    def quarantine_benchmark(self, sid, owner, reason="benchmark_execution_unconfirmed"):
        checked_id(sid); checked_id(owner)
        with self._lock:
            record = self._state["sandboxes"].get(sid)
            if not record or record.get("purpose") != "interactive":
                raise GrayError("sandbox_purpose_not_reusable", 409)
            borrow_owner = record.get("borrow", {}).get("owner")
            if self._locks.get(sid) not in (None, owner) or borrow_owner not in (None, owner):
                raise GrayError("sandbox_busy", 409)
            record["unsafe"] = {"reason": self.redact(str(reason))[:200], "at": utc(), "job_id": owner}
            record.pop("borrow", None)
            self._save()
            self._locks.pop(sid, None)
        return {"sandbox_id": sid, "unsafe": True, "reuse_blocked": True}

    def renew(self, sid, ttl_seconds, *, deadline=None):
        """E2B POST /sandboxes/{id}/timeout, without SDK lifecycle defaults.

        The SDK 2.42 generated client documents timeout as seconds from request,
        not an increment. This method verifies the same instance and new expiry.
        """
        number(ttl_seconds, 1, 3600)
        with self._lifecycle_mutex(sid):
            record, detail, t = self._owned_interactive(sid)
            self._template_gate(t)
            life = detail.get("lifecycle", {})
            if life.get("onTimeout") != "kill" or life.get("autoResume") is not False:
                raise GrayError("gray_lifecycle_unconfirmed")
            requested_at = dt.datetime.now(dt.timezone.utc)
            if deadline is not None:
                if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
                    raise GrayError("invalid_resident_deadline", 400)
                # Calculate immediately before POST, after potentially slow gates.
                ttl_seconds = min(ttl_seconds, int(deadline - requested_at.timestamp()) - 2)
                if ttl_seconds < 1:
                    raise GrayError("resident_deadline_reached", 409)
            status, _ = self._request("POST", "/sandboxes/" + sid + "/timeout", {"timeout": ttl_seconds})
            if status not in (200, 204):
                raise GrayError("sandbox_renewal_failed")
            record, detail, _ = self._owned_interactive(sid)
            if detail.get("timeout") != ttl_seconds:
                raise GrayError("sandbox_renewal_ttl_unconfirmed")
            # endAt protects against APIs returning the original creation TTL.
            try:
                end = dt.datetime.fromisoformat(detail["endAt"].replace("Z", "+00:00"))
                seconds = (end - requested_at).total_seconds()
                if not ttl_seconds - 10 <= seconds <= ttl_seconds + 10:
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise GrayError("sandbox_renewal_expiry_unconfirmed") from None
            life = detail.get("lifecycle", {})
            if life.get("onTimeout") != "kill" or life.get("autoResume") is not False:
                raise GrayError("gray_lifecycle_unconfirmed")
            with self._lock:
                record.update(timeout_seconds=ttl_seconds, renewed_at=utc(), end_at=detail["endAt"])
                self._save()
            return self._public(detail)

    def _reconcile_expired(self):
        # A passed TTL alone is not evidence of deletion. Reclaim admission slots
        # only after a gray GET confirms absence of an owned old sandbox.
        with self._lock:
            old = [(sid, r) for sid, r in self._state["sandboxes"].items() if not r.get("deleted_at")]
        for sid, record in old:
            try:
                now = dt.datetime.now(dt.timezone.utc)
                if record.get("end_at"):
                    expired = (now - dt.datetime.fromisoformat(record["end_at"].replace("Z", "+00:00"))).total_seconds() > 5
                else:
                    created = dt.datetime.fromisoformat(record["created_at"])
                    expired = (now - created).total_seconds() > record["timeout_seconds"] + 5
            except (KeyError, TypeError, ValueError):
                expired = False
            if not expired:
                continue
            status, _ = self._request("GET", "/sandboxes/" + checked_id(sid))
            if status == 404:
                with self._lock:
                    record["deleted_at"] = utc()
                    record["absence_confirmed_by"] = "ttl_reconciliation"
                    record.pop("connection", None)
                    self._connections.pop(sid, None)
                    self._locks.pop(sid, None)
                    self._save()

    def recover_benchmark_sandboxes(self):
        """Private owned ledger projection for restart recovery, never cloud-wide.

        Includes identified partial creations so the job->sandbox gap cannot hide
        an allocation. Interactive and validation instances are deliberately
        excluded. The Engine decides admission timing and performs delete().
        """
        with self._lock:
            return [{"sandbox_id": sid, "job_id": record.get("job_id"),
                     "architecture": record.get("architecture"), "created_at": record.get("created_at")}
                    for sid, record in self._state["sandboxes"].items()
                    if record.get("purpose") == "benchmark" and not record.get("deleted_at")]

    def creation_operation_snapshot(self, operation_id):
        """Safe durable reconciliation of one interactive creation operation."""
        checked_id(operation_id)
        with self._lock:
            attempt = next((r for r in reversed(self._state["attempts"])
                            if r.get("operation_id") == operation_id), None)
            if attempt is None:
                return {"attempt_status": "not_found"}
            value = {"attempt_status": attempt.get("state", "unknown"), "attempt_id": attempt.get("id"),
                     "creation_worker_active": attempt.get("id") in getattr(self, "_creation_workers", set())}
            for key in ("architecture", "template_id", "build_id", "execution_finished_at", "creation_error", "manual_release"):
                if key in attempt:
                    value[key] = json.loads(json.dumps(attempt[key]))
            sid = attempt.get("sandbox_id")
            if isinstance(sid, str) and ID.fullmatch(sid):
                record = self._state["sandboxes"].get(sid)
                value.update(sandbox_id=sid, owned=bool(record),
                             deleted=bool(record and record.get("deleted_at")),
                             identity_matches=bool(record and
                                 record.get("operation_id") == operation_id and
                                 record.get("attempt_id") == attempt.get("id") and
                                 all(record.get(key) == attempt.get(key) for key in
                                     ("architecture", "template_id", "build_id"))))
                if record and isinstance(record.get("connection_check"), dict):
                    value["connection_check"] = dict(record["connection_check"])
                    value["diagnostic_retained"] = bool(record.get("diagnostic_retained"))
            return value

    def release_unknown_creation(self, operation_id, attempt_id):
        """Explicit local acknowledgement; preserve one possible allocation in quota.

        Does not prove absence and never calls a cloud endpoint. The caller must
        also exclude an operation worker before transitioning the public record.
        """
        checked_id(operation_id)
        checked_id(attempt_id)
        with self._lock:
            matches = [a for a in self._state["attempts"] if a.get("operation_id") == operation_id]
            if len(matches) != 1 or matches[0].get("id") != attempt_id:
                raise GrayError("creation_release_binding_mismatch", 409)
            attempt = matches[0]
            if attempt.get("sandbox_id") or any(r.get("attempt_id") == attempt_id or
                    r.get("operation_id") == operation_id for r in self._state["sandboxes"].values()):
                raise GrayError("creation_release_has_sandbox_identity", 409)
            if attempt_id in getattr(self, "_creation_workers", set()):
                raise GrayError("creation_release_worker_active", 409)
            if attempt.get("state") == "operator_released_unknown":
                return self.creation_operation_snapshot(operation_id)
            if attempt.get("state") not in ("reserved", "ambiguous"):
                raise GrayError("creation_release_not_unknown", 409)
            before = dict(attempt)
            attempt["manual_release"] = {"at": utc(), "operation_id": operation_id,
                "attempt_id": attempt_id, "previous_state": attempt["state"],
                "outcome": "unknown", "potential_quota": 1,
                "action": "operator_acknowledged_unknown_creation"}
            attempt["state"] = "operator_released_unknown"
            try:
                self._save()
            except Exception:
                attempt.clear()
                attempt.update(before)
                raise
            return self.creation_operation_snapshot(operation_id)

    def create(self, architecture, purpose="interactive", ttl_seconds=1800, job_id=None,
               operation_id=None, on_progress=None, sandbox_profile="resources", template_id=None, build_id=None,
               on_created=None, retain_failed=False):
        if architecture not in self.templates:
            raise GrayError("architecture_not_allowed", 400)
        if sandbox_profile not in ("resources", "harness"):
            raise GrayError("sandbox_profile_not_allowed", 400)
        definitions = self.templates if sandbox_profile == "resources" else self.native_templates
        if architecture not in definitions and template_id is None:
            raise GrayError("harness_template_unavailable", 409)
        if (template_id is None) != (build_id is None):
            raise GrayError("template_build_pair_required", 400)
        if purpose not in ("interactive", "benchmark", "validation"):
            raise GrayError("purpose_not_allowed", 400)
        if job_id is not None:
            checked_id(job_id)
            if purpose != "benchmark":
                raise GrayError("job_binding_requires_benchmark", 400)
        if operation_id is not None:
            checked_id(operation_id)
            if purpose != "interactive":
                raise GrayError("operation_binding_requires_interactive", 400)
        if on_progress is not None and not callable(on_progress):
            raise GrayError("invalid_progress_callback", 400)
        def progress(phase):
            if on_progress is not None:
                try:
                    on_progress(phase)
                except Exception:
                    pass  # UI persistence is not part of cloud ownership safety.
        number(ttl_seconds, 60, 3600)
        progress("template_check")
        t = self.resolve_template(architecture, sandbox_profile, template_id, build_id)
        self._reconcile_expired()
        with self._lock:
            if operation_id is not None and any(a.get("operation_id") == operation_id for a in self._state["attempts"]):
                raise GrayError("creation_operation_already_recorded", 409)
            # Unknown POST outcomes must be reconciled by an operator before retry.
            if any(a.get("state") in ("reserved", "ambiguous") for a in self._state["attempts"]):
                raise GrayError("previous_creation_ambiguous", 409)
            active = sum(not r.get("deleted_at") for r in self._state["sandboxes"].values())
            active += sum(a.get("state") == "operator_released_unknown" for a in self._state["attempts"])
            if active >= 16:
                raise GrayError("console_sandbox_limit", 409)
            attempt = {"id": uuid.uuid4().hex, "state": "reserved", "at": utc(), "job_id": job_id, "operation_id": operation_id,
                       "architecture": architecture, "sandbox_profile": sandbox_profile,
                       "template_id": t["template_id"], "build_id": t["build_id"]}
            if template_id is not None:
                attempt["template_snapshot"] = dict(t)
            self._state["attempts"].append(attempt)
            self._save()
            self._creation_workers.add(attempt["id"])
        payload = {"templateID": t["template_id"] + ":" + t["build_id"], "timeout": ttl_seconds,
                   "autoPause": False, "autoResume": {"enabled": False}, "secure": True,
                   "allow_internet_access": True, "envVars": {},
                   "metadata": {"aries_gray_console_owner": self._state["owner"],
                                "aries_gray_console_attempt": attempt["id"], "purpose": purpose}}
        if job_id is not None:
            payload["metadata"]["aries_gray_console_job_id"] = job_id
        if operation_id is not None:
            payload["metadata"]["aries_gray_console_operation_id"] = operation_id
        sid = None
        lifecycle_guard = None
        creation_trace = None
        try:
            progress("create_submit")
            self._request_context.last = None
            status, created = self._request("POST", "/sandboxes", payload, timeout=90)
            creation_trace = getattr(self._request_context, "last", None)
            if isinstance(created, dict) and isinstance(created.get("sandboxID"), str) and ID.fullmatch(created["sandboxID"]):
                sid = created["sandboxID"]
                self._remember_secrets(created)
                # Publish a pending identity only while holding the same guard
                # as explicit deletion and rechecks. Never lend it to a job.
                lifecycle_guard = self._lifecycle_mutex(sid)
                lifecycle_guard.acquire()
                with self._lock:
                    self._state["sandboxes"][sid] = {"created_at": utc(), "purpose": purpose,
                        "architecture": architecture, "sandbox_profile": sandbox_profile,
                        "template_id": t["template_id"], "build_id": t["build_id"],
                        "timeout_seconds": ttl_seconds, "attempt_id": attempt["id"], "job_id": job_id, "operation_id": operation_id,
                        "connection": {k: created.get(k) for k in TOKEN_FIELDS},
                        "connection_check": self._connection_diagnostic("pending"),
                        "diagnostic_retained": False}
                    if template_id is not None:
                        self._state["sandboxes"][sid]["template_snapshot"] = dict(t)
                    attempt.update(state="identified", sandbox_id=sid)
                    self._save()
                if on_created is not None:
                    on_created({"id": sid, "template_id": t["template_id"], "build_id": t["build_id"],
                                "architecture": architecture, "state": "creating", "cpu_count": t["cpu_count"], "memory_mb": t["memory_mb"]})
            if status != 201 or sid is None:
                if 400 <= status < 500:
                    with self._lock:
                        attempt["state"] = "rejected"
                        self._save()
                raise GrayError("gray_creation_unconfirmed")
            progress("instance_verify")
            detail = self._detail(sid)
            life = detail.get("lifecycle", {})
            if (detail.get("templateID"), detail.get("buildID"), detail.get("timeout")) != (
                    t["template_id"], t["build_id"], ttl_seconds) or life.get("onTimeout") != "kill" or life.get("autoResume") is not False:
                raise GrayError("gray_lifecycle_unconfirmed")
            progress("connection_check")
            try:
                self._connection(sid, detail=detail, tokens=created, verification=True,
                                 allow_reconnect=purpose != "interactive")
            except Exception as exc:
                if purpose != "interactive":
                    raise
                # The cloud identity and original lifecycle are confirmed.
                # Preserve that exact allocation for diagnosis, without any
                # new connect, timeout, create or delete request.
                self._connections.pop(sid, None)
                self._save_connection_check(sid, self._connection_diagnostic("failed", exc), True)
                return self._public(detail)
            # A normal return is the connection verifier's success contract.
            # Persist the attempt and public check together, including when a
            # caller supplies a cached verifier implementation.
            self._save_connection_check(sid, self._connection_diagnostic("verified"), False)
            return self._public(detail)
        except Exception as exc:
            with self._lock:
                if attempt["state"] == "reserved":
                    attempt["state"] = "ambiguous"
                trace = creation_trace or getattr(self._request_context, "last", None) or {}
                trace = trace if trace.get("method") == "POST" and trace.get("path") == "/sandboxes" else {}
                attempt.setdefault("creation_error", {
                    "code": exc.code if isinstance(exc, GrayError) else "gray_creation_failed",
                    "http_status": trace.get("http_status", locals().get("status")),
                    "request_id": trace.get("request_id"), "at": trace.get("at") or utc()})
                attempt.setdefault("execution_finished_at", utc())
                self._save()
            if sid and not retain_failed:
                try:
                    self._delete_owned(sid, verify_identity=False)
                except Exception:
                    pass  # Owned identity stays durable and TTL always kills.
            if isinstance(exc, GrayError):
                raise
            raise GrayError("gray_creation_failed") from None
        finally:
            with self._lock:
                self._creation_workers.discard(attempt["id"])
            if lifecycle_guard is not None:
                lifecycle_guard.release()

    def _sdk(self, sid, tokens):
        # Constructor only: Sandbox.create/connect/kill/get_info are forbidden.
        from importlib.metadata import version
        if version("e2b") != "2.42.0" or version("agentsphere-e2b-patch") != "0.1.0":
            raise GrayError("sdk_version_mismatch", 500)
        import agentsphere_e2b_patch
        agentsphere_e2b_patch.install()
        from e2b import Sandbox
        from e2b.connection_config import ConnectionConfig
        from packaging.version import Version
        for key in ("envdAccessToken", "trafficAccessToken", "envdVersion"):
            if not isinstance(tokens.get(key), str) or not tokens[key]:
                raise GrayError("sandbox_connection_tokens_unavailable", 409)
        config = ConnectionConfig(api_key=self._api_key, api_url=GRAY_API, sandbox_url=GATEWAY,
            debug=False, validate_api_key=False, request_timeout=30,
            extra_sandbox_headers={"X-API-Key": self._api_key, "X-Access-Token": tokens["envdAccessToken"],
                                   "E2b-Sandbox-Id": sid, "E2b-Sandbox-Port": "49983"})
        sandbox = Sandbox(sandbox_id=sid, envd_version=Version(tokens["envdVersion"]),
            sandbox_domain=tokens.get("domain"), envd_access_token=tokens["envdAccessToken"],
            traffic_access_token=tokens["trafficAccessToken"], connection_config=config)
        headers = {k.lower(): v for k, v in sandbox.connection_config.sandbox_headers.items()}
        if (sandbox.connection_config.api_url != GRAY_API or sandbox.envd_api_url != GATEWAY or
                headers.get("e2b-sandbox-id") != sid or headers.get("x-access-token") != tokens["envdAccessToken"] or
                headers.get("e2b-traffic-access-token") != tokens["trafficAccessToken"]):
            raise GrayError("sdk_data_plane_configuration_rejected")
        return sandbox

    def _connection(self, sid, detail=None, tokens=None, *, verification=False, allow_reconnect=True):
        checked_id(sid)
        with self._lock:
            mutex = self._connecting.setdefault(sid, threading.RLock())
        with mutex:
            record = self._state["sandboxes"].get(sid, {})
            if not verification:
                self._require_connection_verified(record)
            detail = detail or self._detail(sid)
            t = self._definition(detail)
            if detail.get("state", "running") != "running":
                raise GrayError("sandbox_not_running", 409)
            if sid in self._connections:
                return self._connections[sid]
            self._template_gate(t)
            tokens = tokens if tokens is not None else record.get("connection") or detail
            if not all(tokens.get(k) for k in ("envdAccessToken", "trafficAccessToken", "envdVersion")):
                if not allow_reconnect:
                    raise GrayError("sandbox_connection_tokens_unavailable", 409)
                status, tokens = self._request("POST", "/sandboxes/" + sid + "/connect", {"timeout": 1})
                if status not in (200, 201) or not isinstance(tokens, dict) or tokens.get("sandboxID") != sid:
                    raise GrayError("gray_reconnect_unconfirmed")
                self._definition(self._detail(sid))
            self._remember_secrets(tokens)
            try:
                sandbox = self._sdk(sid, tokens)
                result = sandbox.commands.run("uname -m", user="root", cwd="/", timeout=30, request_timeout=35)
                if result.exit_code != 0 or result.stdout.strip() != GUEST_ARCH[t["architecture"]]:
                    raise GrayError("guest_architecture_mismatch")
            except Exception as exc:
                if isinstance(exc, GrayError):
                    raise
                error = GrayError("guest_architecture_unconfirmed")
                error.connection_check = self._connection_diagnostic("failed", exc)
                raise error from None
            with self._lock:
                self._connections[sid] = sandbox
                if record:
                    record["connection"] = {k: tokens.get(k) for k in TOKEN_FIELDS}
                    if isinstance(record.get("connection_check"), dict):
                        record["connection_check"] = self._connection_diagnostic("verified")
                        record["diagnostic_retained"] = False
                    self._save()
            return sandbox

    def recheck_connection(self, sid):
        """Read-only data-plane check of one retained interactive allocation.

        Never refresh missing tokens through POST /connect, change its TTL, or
        create/delete an instance. Explicit rechecks are serialized with delete.
        """
        checked_id(sid)
        reservation = "connection-check-" + uuid.uuid4().hex
        with self._lifecycle_mutex(sid):
            with self._lock:
                record = self._state["sandboxes"].get(sid)
                if not record or record.get("deleted_at") or record.get("purpose") != "interactive":
                    raise GrayError("foreign_sandbox_reuse_forbidden", 403)
                if not record.get("diagnostic_retained"):
                    raise GrayError("sandbox_connection_recheck_not_allowed", 409)
                if sid in self._locks or record.get("borrow"):
                    raise GrayError("sandbox_busy", 409)
                if record.get("terminal") or any(s["sid"] == sid and s["state"] in ("opening", "running")
                                                 for s in self._sessions.values()):
                    raise GrayError("sandbox_terminal_active", 409)
                attempt = next((a for a in self._state["attempts"] if a.get("id") == record.get("attempt_id")
                                and a.get("sandbox_id") == sid), None)
                if not attempt or any(attempt.get(k) != record.get(k) for k in
                                      ("operation_id", "template_id", "build_id", "architecture")):
                    raise GrayError("recovered_creation_binding_unconfirmed", 409)
                self._locks[sid] = reservation
            try:
                record, detail, t = self._owned_interactive(sid, allow_unverified=True)
                self._template_gate(t)
                life = detail.get("lifecycle", {})
                # A readback may expose the remaining timeout rather than the
                # originally requested duration. Rechecking must not extend it;
                # retain the original ledger value and issue no lifecycle write.
                if life.get("onTimeout") != "kill" or life.get("autoResume") is not False:
                    raise GrayError("gray_lifecycle_unconfirmed")
                tokens = dict(record.get("connection") or {})
                self._remember_secrets(tokens)
                self._connections.pop(sid, None)
                with self._lock:
                    record["connection_check"] = self._connection_diagnostic("pending")
                    self._save()
                try:
                    self._connection(sid, detail=detail, tokens=tokens, verification=True, allow_reconnect=False)
                except Exception as exc:
                    self._connections.pop(sid, None)
                    self._save_connection_check(sid, self._connection_diagnostic("failed", exc), True)
                else:
                    self._save_connection_check(sid, self._connection_diagnostic("verified"), False)
            finally:
                with self._lock:
                    if self._locks.get(sid) == reservation:
                        self._locks.pop(sid, None)
        return self._public(detail)

    def _delete_owned(self, sid, verify_identity=True):
        record = self._state["sandboxes"].get(sid)
        if not record:
            raise GrayError("foreign_sandbox_delete_forbidden", 403)
        status, detail = self._request("GET", "/sandboxes/" + sid)
        if status == 200:
            if not isinstance(detail, dict) or detail.get("sandboxID") != sid:
                raise GrayError("delete_identity_unconfirmed")
            if verify_identity and (detail.get("templateID"), detail.get("buildID")) != (
                    record["template_id"], record["build_id"]):
                raise GrayError("delete_identity_mismatch", 409)
            status, _ = self._request("DELETE", "/sandboxes/" + sid)
            if status not in (200, 204, 404):
                raise GrayError("gray_delete_failed")
            for _ in range(5):
                status, _ = self._request("GET", "/sandboxes/" + sid)
                if status == 404:
                    break
                time.sleep(0.3)
        if status != 404:
            raise GrayError("gray_deletion_unconfirmed")
        with self._lock:
            record["deleted_at"] = utc()
            record.pop("connection", None)
            self._connections.pop(sid, None)
            self._locks.pop(sid, None)
            self._save()
        return {"sandbox_id": sid, "deleted": True, "absence_confirmed": True}

    def delete(self, sid, owner=None):
        checked_id(sid)
        reservation = "delete-" + uuid.uuid4().hex
        with self._lock:
            if sid in self._locks and self._locks[sid] != owner:
                raise GrayError("sandbox_busy", 409)
            previous = self._locks.get(sid)
            self._locks[sid] = reservation
            sessions = [k for k, v in self._sessions.items() if v["sid"] == sid and v["state"] in ("opening", "running")]
        try:
            if any(self._sessions[k]["state"] == "opening" for k in sessions):
                raise GrayError("sandbox_terminal_active", 409)
            with self._lifecycle_mutex(sid):
                for session in sessions:
                    self.terminal_close(session)
                return self._delete_owned(sid)
        finally:
            with self._lock:
                if self._locks.get(sid) == reservation:
                    if previous is None:
                        self._locks.pop(sid, None)
                    else:
                        self._locks[sid] = previous

    def run(self, sid, command, timeout=60, cwd="/", user="root"):
        if not isinstance(command, str) or not command or len(command.encode()) > 1 << 20 or "\x00" in command:
            raise GrayError("invalid_command", 400)
        number(timeout, 1, 3600)
        self._guest_path(cwd)
        if user != "root":
            raise GrayError("guest_user_not_allowed", 400)
        sandbox = self._connection(sid)
        started = time.monotonic()
        try:
            result = sandbox.commands.run(command, timeout=timeout, request_timeout=timeout + 10, user=user, cwd=cwd)
        except Exception as exc:
            if all(hasattr(exc, k) for k in ("stdout", "stderr", "exit_code")):
                result = exc
            else:
                raise GrayError("sandbox_command_failed") from None
        stdout, stderr = self.redact(result.stdout), self.redact(result.stderr)
        return {"stdout": stdout[:MAX_OUTPUT], "stderr": stderr[:MAX_OUTPUT], "exit_code": result.exit_code,
                "duration_seconds": time.monotonic() - started,
                "truncated": len(stdout) > MAX_OUTPUT or len(stderr) > MAX_OUTPUT}

    @staticmethod
    def _guest_path(path):
        if not isinstance(path, str) or not path.startswith("/") or "\x00" in path or len(path) > 4096:
            raise GrayError("invalid_guest_path", 400)

    def write_file(self, sid, path, data):
        self._guest_path(path)
        if not isinstance(data, (bytes, bytearray)) or len(data) > 32 << 20:
            raise GrayError("invalid_upload", 400)
        sandbox = self._connection(sid)
        try:
            sandbox.files.write(path, bytes(data), user="root", request_timeout=120)
        except Exception:
            raise GrayError("sandbox_file_write_failed") from None
        return {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def read_file(self, sid, path):
        self._guest_path(path)
        sandbox = self._connection(sid)
        try:
            result = bytearray()
            with sandbox.files.read(path, format="stream", user="root", request_timeout=120) as stream:
                for chunk in stream:
                    result.extend(chunk)
                    if len(result) > 32 << 20:
                        raise GrayError("sandbox_file_too_large", 413)
            return bytes(result)
        except GrayError:
            raise
        except Exception:
            raise GrayError("sandbox_file_read_failed") from None

    def terminal_open(self, sid, cols=100, rows=30):
        checked_id(sid)
        number(cols, 20, 400)
        number(rows, 5, 200)
        with self._lock:
            if self._state["sandboxes"].get(sid, {}).get("unsafe"):
                raise GrayError("sandbox_benchmark_state_unsafe_delete_required", 409)
            if sid in self._locks:
                raise GrayError("sandbox_busy", 409)
            if sum(s["state"] in ("opening", "running") for s in self._sessions.values()) >= 12:
                raise GrayError("terminal_limit", 409)
            if any(s["sid"] == sid and s["state"] in ("opening", "running") for s in self._sessions.values()):
                raise GrayError("sandbox_terminal_active", 409)
            session_id = uuid.uuid4().hex
            session = {"id": session_id, "sid": sid, "state": "opening", "data": "", "base": 0,
                       "created_at": utc(), "last_used": time.monotonic(), "exit_code": None}
            self._sessions[session_id] = session
            record = self._state["sandboxes"].get(sid)
            if record:
                record["terminal"] = {"id": session_id, "at": utc()}
                self._save()
        pty_attempted = False
        try:
            sandbox = self._connection(sid)
            from e2b.sandbox.commands.command_handle import PtySize
            pty_attempted = True
            handle = sandbox.pty.create(PtySize(cols=cols, rows=rows), user="root", cwd="/", timeout=3600)
            session.update(sandbox=sandbox, handle=handle, state="running")
            threading.Thread(target=self._terminal_pump, args=(session,), daemon=True).start()
            return {"session_id": session_id, "sandbox_id": sid, "state": "running", "cursor": 0}
        except Exception as exc:
            session["state"] = "failed"
            self._terminal_record(session, confirmed=not pty_attempted, reason="terminal_create_result_unconfirmed")
            if isinstance(exc, GrayError):
                raise
            raise GrayError("terminal_open_failed") from None

    def _terminal_record(self, session, *, confirmed, reason="terminal_execution_unconfirmed"):
        with self._lock:
            record = self._state["sandboxes"].get(session["sid"])
            if not record or record.get("deleted_at"):
                return
            if record.get("terminal", {}).get("id") != session["id"]:
                return
            if confirmed:
                record.pop("terminal", None)
                if record.get("unsafe", {}).get("terminal_id") == session["id"]:
                    record.pop("unsafe", None)
            else:
                record["unsafe"] = {"reason": reason, "at": utc(), "terminal_id": session["id"]}
            self._save()

    def _terminal_append(self, session, text):
        with self._lock:
            session["data"] += self.redact(text)
            if len(session["data"]) > MAX_OUTPUT:
                excess = len(session["data"]) - MAX_OUTPUT
                session["base"] += excess
                session["data"] = session["data"][excess:]

    def _terminal_pump(self, session):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            result = session["handle"].wait(on_pty=lambda x: self._terminal_append(session, decoder.decode(x)),
                on_stdout=lambda x: self._terminal_append(session, x), on_stderr=lambda x: self._terminal_append(session, x))
            session["exit_code"] = result.exit_code
            session["state"] = "closed"
            self._terminal_record(session, confirmed=True)
        except Exception as exc:
            session["exit_code"] = getattr(exc, "exit_code", None)
            confirmed = bool(session.get("kill_confirmed") or session["exit_code"] is not None)
            session["state"] = "closed" if confirmed else "failed"
            self._terminal_record(session, confirmed=confirmed)
            if session["state"] == "failed":
                self._terminal_append(session, "\r\n[terminal disconnected]\r\n")
        finally:
            self._terminal_append(session, decoder.decode(b"", final=True))
            session.pop("handle", None)
            session.pop("sandbox", None)

    def _session(self, session_id, require_running=False):
        checked_id(session_id)
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise GrayError("terminal_not_found", 404)
            if require_running and session["state"] != "running":
                raise GrayError("terminal_not_running", 409)
            session["last_used"] = time.monotonic()
            return session

    def terminal_read(self, session_id, cursor=0):
        number(cursor, 0, 1 << 50)
        session = self._session(session_id)
        with self._lock:
            end = session["base"] + len(session["data"])
            if cursor > end:
                raise GrayError("invalid_terminal_cursor", 400)
            start = max(cursor, session["base"])
            return {"session_id": session_id, "sandbox_id": session["sid"], "state": session["state"],
                    "data": session["data"][start - session["base"]:], "cursor": end,
                    "truncated": cursor < session["base"], "exit_code": session["exit_code"]}

    def terminal_write(self, session_id, data):
        if not isinstance(data, str) or len(data.encode()) > 65536:
            raise GrayError("invalid_terminal_input", 400)
        session = self._session(session_id, True)
        try:
            session["sandbox"].pty.send_stdin(session["handle"].pid, data.encode(), request_timeout=15)
        except Exception:
            raise GrayError("terminal_write_failed") from None
        return {"ok": True}

    def terminal_resize(self, session_id, cols, rows):
        number(cols, 20, 400)
        number(rows, 5, 200)
        session = self._session(session_id, True)
        from e2b.sandbox.commands.command_handle import PtySize
        try:
            session["sandbox"].pty.resize(session["handle"].pid, PtySize(cols=cols, rows=rows), request_timeout=15)
        except Exception:
            raise GrayError("terminal_resize_failed") from None
        return {"ok": True}

    def terminal_close(self, session_id):
        session = self._session(session_id)
        if session["state"] == "running":
            session["closing"] = True
            try:
                sandbox, handle = session["sandbox"], session["handle"]
                outcome = sandbox.pty.kill(handle.pid, request_timeout=15)
                if type(outcome) is not bool:
                    raise GrayError("terminal_close_unconfirmed")
                # True means killed; False means the process was already absent.
                session["kill_confirmed"] = True
                self._terminal_record(session, confirmed=True)
            except Exception:
                if session.get("exit_code") is None:
                    self._terminal_record(session, confirmed=False, reason="terminal_close_unconfirmed")
                    raise GrayError("terminal_close_unconfirmed") from None
            session["state"] = "closed"
        return {"ok": True, "session_id": session_id, "state": session["state"]}
