"""Wrap the frozen AgentSphere adapter; control-plane transport is GRAY only.

The original adapter owns its native ledger, lifecycle and SDK data plane.
This wrapper adds a separate durable two-POST budget and a token-free audit.
Restarting after any reserved POST permits cleanup but never another creation.
"""
import argparse
import datetime
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import ssl
import sys
import threading
import time
from urllib.parse import quote, urlsplit


GRAY = "https://agentsandbox-gray.cn-southwest-2.myhuaweicloud.com"
MAX_JSON = 2 << 20
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,512}\Z")
REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def template_preflight(sandbox, sandbox_id):
    """Reuse the fixed presence checks against this already-owned SDK client."""
    from sandbox_fingerprint import check_harness_dependencies
    class Guest:
        def run(self, sid, command, **kwargs):
            if sid != sandbox_id:
                raise ValueError('preflight sandbox identity changed')
            result = sandbox.commands.run(command, request_timeout=35, **kwargs)
            return {'exit_code': result.exit_code, 'stdout': result.stdout}
    return check_harness_dependencies(Guest(), sandbox_id, 'ppt_replay')


class GateState:
    def __init__(self, options):
        self.options = options
        self.mutex = threading.RLock()
        self.counter = Path(options.counter_file).absolute()
        self.audit_path = Path(options.audit_log).absolute()
        if self.counter == self.audit_path:
            raise ValueError("counter and audit paths must differ")
        if not self.counter.parent.is_dir() or not self.audit_path.parent.is_dir():
            raise ValueError("counter and audit parent directories must already exist")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        self.lock_fd = os.open(str(self.counter) + ".lock", os.O_CREAT | os.O_RDWR | nofollow, 0o600)
        fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.identity = {
            "schema": 1, "api_url": GRAY, "template_id": options.expected_template,
            "build_id": options.expected_build, "image": options.expected_image,
            "gateway_url": options.expected_gateway, "audit_log": str(self.audit_path),
            "api_architecture": options.expected_api_architecture, "guest_architecture": options.expected_guest_architecture,
        }
        if getattr(options, 'ppt_dependency_precheck', False):
            self.identity['ppt_dependency_precheck'] = True
        self.borrowed_sid=getattr(options,'borrowed_sandbox_id',None)
        self.max_creations=1 if self.borrowed_sid else 2
        if self.borrowed_sid:self.identity['borrowed_sandbox_id']=self.borrowed_sid
        if self.counter.exists():
            with os.fdopen(os.open(self.counter, os.O_RDONLY | nofollow)) as stream:
                self.data = json.load(stream)
            if self.data.get("identity") != self.identity or not isinstance(self.data.get("attempts"), list):
                raise ValueError("existing counter identity mismatch")
            if len(self.data["attempts"]) > self.max_creations:
                raise ValueError("invalid existing creation count")
            self.restart_closed = bool(self.data["attempts"] or self.data.get('borrowed',{}).get('handle'))
            self.audit_fd = os.open(self.audit_path, os.O_WRONLY | os.O_APPEND | nofollow)
        else:
            # Exclusive first creation prevents accidental mixing with an earlier run.
            self.audit_fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
            self.data = {"identity": self.identity, "attempts": [], "blocked": False}
            if self.borrowed_sid:self.data['borrowed']={'sandbox_id':self.borrowed_sid,'retained':True,'status':'unbound'}
            self.restart_closed = False
            self.persist()
        self.architecture_checked = False
        self.audit("adapter_start", restart_creation_blocked=self.restart_closed)

    def persist(self):
        temporary = str(self.counter) + ".tmp-" + str(os.getpid())
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(self.data, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.counter)
            directory = os.open(self.counter.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def audit(self, event, **fields):
        # Only caller-selected scalar values are admitted. Never dump objects,
        # HTTP bodies/headers, payloads, SDK instances or exception messages.
        allowed = {
            "host", "tls_server_hostname", "method", "path", "status", "request_id",
            "template_id", "build_id", "sandbox_id", "architecture", "seconds",
            "exception_type", "restart_creation_blocked", "reason", "creation_number",
            "source_sha256", "source_adapter", "timing_scope",
        }
        if set(fields) - allowed or any(isinstance(v, (dict, list, tuple)) for v in fields.values()):
            raise ValueError("invalid audit fields")
        row = {"time_utc": utc(), "event": event, **fields}
        raw = (json.dumps(row, sort_keys=True, ensure_ascii=True) + "\n").encode()
        with self.mutex:
            with os.fdopen(os.dup(self.audit_fd), "ab") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())

    def reserve(self, handle, timeout):
        with self.mutex:
            if self.restart_closed or self.data.get("blocked") or len(self.data["attempts"]) >= self.max_creations:
                raise RuntimeError("gray_creation_budget_closed")
            if any(x.get("handle") == handle for x in self.data["attempts"]):
                raise RuntimeError("gray_duplicate_create_forbidden")
            self.data["attempts"].append({"handle": handle, "timeout": timeout, "reserved_at": utc()})
            self.persist()  # Reservation precedes sending any POST, including ambiguity.
            self.audit("create_reserved", creation_number=len(self.data["attempts"]),
                       template_id=self.options.expected_template, build_id=self.options.expected_build)
            return len(self.data["attempts"]) - 1

    def remember(self, index, sandbox_id):
        with self.mutex:
            self.data["attempts"][index]["sandbox_id"] = sandbox_id
            self.persist()

    def owned(self, sandbox_id):
        if not isinstance(sandbox_id, str) or not sandbox_id:
            return None
        if sandbox_id==self.borrowed_sid:return self.data.get('borrowed')
        return next((x for x in self.data["attempts"] if x.get("sandbox_id") == sandbox_id), None)

    def block(self, reason):
        with self.mutex:
            self.data["blocked"] = True
            self.persist()
            self.audit("creation_blocked", reason=reason)


def install_connection(module, state):
    original = module.Connection
    Failure = module.Failure
    options = state.options
    expected = options.expected_template + ":" + options.expected_build

    class GrayConnection(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.api_url != GRAY or self.gateway_url != options.expected_gateway:
                raise ValueError("explicit endpoint does not match GRAY gate")

        def _direct(self, method, path, *, payload=None, timeout=30, gateway_headers=None):
            gateway = gateway_headers is not None
            host = urlsplit(self.gateway_url if gateway else GRAY).hostname
            headers = dict(gateway_headers) if gateway else {"X-API-Key": self.api_key}
            headers.update({"Host": host, "Accept": "application/json", "Accept-Encoding": "identity"})
            raw = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
            if raw is not None:
                headers["Content-Type"] = "application/json"
            connection = http.client.HTTPSConnection(host, 443, timeout=timeout,
                                                      context=ssl.create_default_context())
            started = time.monotonic()
            fields = {"host": host, "method": method, "path": path}
            try:
                connection.connect()
                fields["tls_server_hostname"] = connection.sock.server_hostname
                if fields["tls_server_hostname"] != host:
                    raise Failure("gray_tls_hostname_mismatch", 502)
                state.audit("request_started", **fields)
                # http.client neither uses environment proxies nor follows redirects.
                connection.request(method, path, body=raw, headers=headers)
                response = connection.getresponse()
                fields["status"] = response.status
                request_id = response.getheader("x-request-id") or response.getheader("x-openstack-request-id")
                private_values = [self.api_key] + [v for k, v in headers.items()
                                                   if "token" in k.lower() or k.lower() == "x-api-key"]
                if request_id and REQUEST_ID.fullmatch(request_id) and not any(v in request_id for v in private_values if v):
                    fields["request_id"] = request_id
                body = response.read(MAX_JSON + 1)
                if len(body) > MAX_JSON:
                    raise Failure("provider_response_too_large", 502)
                if response.getheader("content-encoding", "").lower().strip() not in ("", "identity"):
                    raise Failure("provider_response_encoding_unsupported", 502)
                try:
                    value = json.loads(body) if body else None
                except (ValueError, UnicodeError):
                    raise Failure("provider_response_invalid_json", 502) from None
                return response.status, value
            except BaseException as error:
                fields["exception_type"] = type(error).__name__
                raise
            finally:
                connection.close()
                state.audit("request_finished", **fields, seconds=time.monotonic() - started)

        def _template_gate(self, timeout):
            template_path = "/templates/" + quote(options.expected_template, safe="")
            status, template = self._direct("GET", template_path, timeout=timeout)
            if status != 200 or not isinstance(template, dict) or template.get("arch") != options.expected_api_architecture:
                raise Failure("gray_template_architecture_unconfirmed", 502)
            status, build = self._direct("GET", template_path + "/builds/" + quote(options.expected_build, safe=""), timeout=timeout)
            if (status != 200 or not isinstance(build, dict) or build.get("status") != "ready"
                    or (build.get("fromImage"), build.get("cpuCount"), build.get("memoryMB"))
                    != (options.expected_image, 4, 8192)):
                raise Failure("gray_build_identity_unconfirmed", 502)
            state.audit("template_gate_passed", template_id=options.expected_template,
                        build_id=options.expected_build, architecture=options.expected_guest_architecture)

        def request(self, method, path, *, payload=None, timeout=30, gateway_headers=None):
            if gateway_headers is not None:
                lowered = {k.lower(): v for k, v in gateway_headers.items()}
                sid = lowered.get("e2b-sandbox-id")
                if (method != "GET" or path != "/metrics" or not state.owned(sid)
                        or lowered.get("e2b-sandbox-port") != "49983"
                        or lowered.get("x-api-key") != self.api_key
                        or not lowered.get("x-access-token") or not lowered.get("e2b-traffic-access-token")):
                    raise Failure("gray_gateway_request_rejected", 403)
                return self._direct(method, path, timeout=timeout, gateway_headers=gateway_headers)
            if method == "POST" and path == "/sandboxes":
                if not isinstance(payload, dict) or payload.get("templateID") != expected:
                    raise Failure("gray_unexpected_template", 403)
                handle = payload.get("metadata", {}).get("aries_adapter_handle")
                if not isinstance(handle, str) or not IDENTIFIER.fullmatch(handle):
                    raise Failure("gray_invalid_owner_handle", 403)
                with state.mutex:
                    if state.restart_closed or state.data.get("blocked") or len(state.data["attempts"]) >= state.max_creations:
                        raise Failure("gray_creation_budget_closed", 409)
                    self._template_gate(timeout)
                    index = state.reserve(handle, payload.get("timeout"))
                    try:
                        status, created = self._direct(method, path, payload=payload, timeout=timeout)
                        if isinstance(created, dict) and isinstance(created.get("sandboxID"), str) and IDENTIFIER.fullmatch(created["sandboxID"]):
                            state.remember(index, created["sandboxID"])
                            state.audit("create_identity", sandbox_id=created["sandboxID"],
                                        template_id=options.expected_template, build_id=options.expected_build, status=status)
                        if status != 201 or not isinstance(created, dict) or not state.owned(created.get("sandboxID")):
                            state.block("create_unconfirmed")
                        return status, created
                    except BaseException:
                        state.block("create_transport_or_response_failed")
                        raise
            match = re.fullmatch(r"/sandboxes/([A-Za-z0-9_.:-]+)", path)
            if method not in ("GET", "DELETE") or not match or payload is not None or not state.owned(match.group(1)):
                raise Failure("gray_control_request_rejected", 403)
            sid = match.group(1)
            if method=='DELETE' and sid==state.borrowed_sid:
                raise Failure('borrowed_physical_delete_forbidden',403)
            status, detail = self._direct(method, path, timeout=timeout)
            if method == "GET" and status == 200:
                record = state.owned(sid)
                if (not isinstance(detail, dict) or detail.get("sandboxID", sid) != sid
                        or (detail.get("templateID"), detail.get("buildID"), detail.get("cpuCount"), detail.get("memoryMB"))
                        != (options.expected_template, options.expected_build, 4, 8192)
                        or (sid!=state.borrowed_sid and detail.get("timeout") != record["timeout"])
                        or detail.get("lifecycle", {}).get("onTimeout") != "kill"
                        or detail.get("lifecycle", {}).get("autoResume") is not False):
                    state.block("sandbox_readback_mismatch")
                    raise Failure("gray_sandbox_identity_unconfirmed", 502)
                state.audit("sandbox_gate_passed", sandbox_id=sid,
                            template_id=options.expected_template, build_id=options.expected_build)
            return status, detail

        def kill(self, sandbox_id, *, request_timeout):
            status, _ = self.request("DELETE", "/sandboxes/" + quote(sandbox_id, safe=""), timeout=request_timeout)
            if status == 404:
                return False
            if status != 204:
                raise Failure("provider_delete_failed", 502)
            return True

        def get_info(self, sandbox_id, *, request_timeout):
            from e2b.exceptions import SandboxNotFoundException
            status, detail = self.request("GET", "/sandboxes/" + quote(sandbox_id, safe=""), timeout=request_timeout)
            if status == 404:
                raise SandboxNotFoundException("sandbox absent at explicit GRAY endpoint")
            if status != 200 or not isinstance(detail, dict):
                raise Failure("provider_get_info_failed", 502)
            return detail  # Native Adapter.kill only distinguishes success/NotFound.

        def connect(self, created, request_timeout):
            sandbox = super().connect(created, request_timeout)
            sid = created["sandboxID"]
            headers = {k.lower(): v for k, v in sandbox.connection_config.sandbox_headers.items()}
            if (sandbox.connection_config.api_url != GRAY or sandbox.envd_api_url != options.expected_gateway
                    or headers.get("e2b-sandbox-id") != sid or not headers.get("x-access-token")
                    or not headers.get("e2b-traffic-access-token")):
                state.block("sdk_data_plane_configuration_mismatch")
                raise Failure("gray_sdk_data_plane_unconfirmed", 502)
            with state.mutex:
                if not state.architecture_checked:
                    started = time.monotonic()
                    try:
                        result = sandbox.commands.run("uname -m", user="root", cwd="/", timeout=30,
                                                      request_timeout=request_timeout)
                        if result.exit_code != 0 or result.stdout.strip() != options.expected_guest_architecture:
                            raise Failure("gray_guest_architecture_unconfirmed", 502)
                        state.architecture_checked = True
                        state.audit("guest_architecture_gate_passed", sandbox_id=sid, architecture=options.expected_guest_architecture,
                                    seconds=time.monotonic() - started, timing_scope="sandbox_connect_before_task")
                    except BaseException as error:
                        safe_error = str(error)
                        for value in [self.api_key, created.get("envdAccessToken"), created.get("trafficAccessToken")]:
                            if value: safe_error = safe_error.replace(value, "[REDACTED]")
                        state.audit("guest_architecture_gate_failed", reason=safe_error[:500], sandbox_id=sid,
                                    exception_type=type(error).__name__,
                                    seconds=time.monotonic() - started, timing_scope="sandbox_connect_before_task")
                        state.block("guest_architecture_gate_failed")
                        raise
                if getattr(options, 'ppt_dependency_precheck', False):
                    record = state.owned(sid)
                    if record is None:
                        raise Failure('gray_preflight_ownership_unconfirmed', 502)
                    evidence = record.get('template_preflight')
                    if evidence is None:
                        evidence = template_preflight(sandbox, sid)
                        record['template_preflight'] = evidence
                        state.persist()
                    if evidence.get('status') != 'passed' or evidence.get('execution_stopped') is not True:
                        state.block('harness_template_dependencies_unavailable')
                        raise Failure('harness_template_dependencies_unavailable', 409)
            return sandbox

    module.Connection = GrayConnection
    return GrayConnection


def load_frozen_adapter(source):
    """Pin the legacy unqualified `server` import to its sibling E2B adapter.

    The console also has a server.py. The frozen AgentSphere module inserts
    its dependency at sys.path[1], so merely executing its spec from this app
    would accidentally import the console at sys.path[0].
    """
    source = Path(source).resolve(strict=True)
    expected_server = (source.parents[1] / "e2b" / "server.py").resolve(strict=True)
    existing = sys.modules.get("server")
    if existing is not None and Path(getattr(existing, "__file__", "")).resolve() != expected_server:
        raise RuntimeError("frozen_adapter_server_module_already_bound_elsewhere")
    sys.path.insert(0, str(expected_server.parent))
    spec = importlib.util.spec_from_file_location("aries_gray_frozen_agentsphere", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    bound = sys.modules.get("server")
    if bound is None or Path(getattr(bound, "__file__", "")).resolve() != expected_server:
        raise RuntimeError("frozen_adapter_server_import_path_mismatch")
    return module


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--source-adapter", required=True)
    parser.add_argument("--expected-template", required=True)
    parser.add_argument("--expected-build", required=True)
    parser.add_argument("--expected-image", required=True)
    parser.add_argument("--expected-gateway", required=True)
    parser.add_argument("--expected-api-architecture", choices=("x86_64", "arm64"), required=True)
    parser.add_argument("--expected-guest-architecture", choices=("x86_64", "aarch64"), required=True)
    parser.add_argument("--audit-log", default=os.environ.get("ARIES_GRAY_AUDIT_LOG"))
    parser.add_argument("--counter-file", required=True)
    parser.add_argument("--borrowed-connection-file")
    parser.add_argument("--ppt-dependency-precheck", action="store_true")
    options, native_args = parser.parse_known_args()
    if not options.audit_log:
        parser.error("--audit-log or ARIES_GRAY_AUDIT_LOG is required")
    for value in (options.expected_template, options.expected_build):
        if not IDENTIFIER.fullmatch(value):
            parser.error("invalid expected template/build identifier")
    source = Path(options.source_adapter).resolve(strict=True)
    borrowed=None
    if options.borrowed_connection_file:
        p=Path(options.borrowed_connection_file)
        if p.is_symlink() or not p.is_file() or p.stat().st_mode & 0o077:
            parser.error('borrowed connection must be a private regular file')
        borrowed=json.loads(p.read_text())
        if (not isinstance(borrowed,dict) or set(borrowed)-{'sandboxID','envdVersion','envdAccessToken','trafficAccessToken','domain'}
                or any(not isinstance(borrowed.get(k),str) or not borrowed[k] for k in ('sandboxID','envdVersion','envdAccessToken','trafficAccessToken'))
                or not IDENTIFIER.fullmatch(borrowed['sandboxID'])):
            parser.error('invalid borrowed connection')
        options.borrowed_sandbox_id=borrowed['sandboxID']
    module = load_frozen_adapter(source)
    options.expected_gateway = module.https_origin(options.expected_gateway)
    if (options.expected_api_architecture, options.expected_guest_architecture) not in (("x86_64", "x86_64"), ("arm64", "aarch64")):
        parser.error("architecture pair mismatch")
    state = GateState(options)
    state.audit("frozen_source", source_adapter=str(source), source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    install_connection(module, state)
    if borrowed:
        from native_borrowed import install_borrowed_adapter
        install_borrowed_adapter(module,state,borrowed)
    from owner_affinity_gate import install_if_requested
    install_if_requested(module, options)
    sys.argv = [str(source), *native_args]
    module.main()


if __name__ == "__main__":
    main()
