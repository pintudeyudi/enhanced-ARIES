#!/usr/bin/env python3
"""Single-trial readiness/restore gate around the frozen AgentSphere adapter.

Run instead of /app/agentsphere/agentsphere.py with its original arguments.
Mount the trial's A/runs at /experiment/runs (read only), and control at
/experiment/control (read/write). No credential or experimental-group input.
release.json: status=ready, handle, api_session_id, release_mono_ns/epoch.
restore.json: status=restored, restoration_confirmed=true, handle, api_session_id.
The coordinator releases only after the host has confirmed binding.
"""

import importlib.util
import json
import hashlib
import re
from pathlib import Path
import shlex
import threading
import time


class TrialGate:
    def __init__(self, module, root):
        self.failure = module.Failure
        self.original_ready = getattr(module.AgentSphereAdapter, 'ready', None)
        self.original_start = getattr(module.AgentSphereAdapter, 'start', None)
        self.original_kill = module.AgentSphereAdapter.kill
        self.root = Path(root)
        self.control = self.root / "control"
        self.lock = threading.Lock()
        self.kill_lock = threading.Lock()
        self.roles = {}
        self.task = None
        self.phase = "initial"
        self.errors = []
        self.closing = False
        self.end = None

    def write(self, name, value):
        self.control.mkdir(parents=True, exist_ok=True)
        temporary = self.control / (name + ".tmp")
        temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")
        temporary.chmod(0o600)
        temporary.replace(self.control / name)

    def read(self, name):
        try:
            value = json.loads((self.control / name).read_text())
        except FileNotFoundError:
            return None
        return value if isinstance(value, dict) else None

    def role(self, handle):
        if handle in self.roles:
            return self.roles[handle]
        matches = set()
        sources = []
        for path in sorted((self.root / "runs").rglob("e2b-operations.jsonl")):
            with path.open() as stream:
                for number, line in enumerate(stream, 1):
                    # A concurrently appended last record is not yet evidence.
                    if not line.endswith("\n"):
                        continue
                    record = json.loads(line)
                    if record.get("sandbox_handle") != handle:
                        continue
                    if record.get("event") != "start":
                        continue
                    matches.add((record.get("purpose"), record.get("run_id"), record.get("task_id")))
                    sources.append({"path": str(path.relative_to(self.root)), "line": number})
        if not matches:
            raise self.failure("experiment_purpose_pending", 503)
        if len(matches) != 1:
            raise self.failure("experiment_purpose_ambiguous", 409)
        purpose, run_id, task_id = matches.pop()
        if purpose not in ("task", "evaluation") or not run_id or not task_id:
            raise self.failure("experiment_purpose_invalid", 409)
        result = {"purpose": purpose, "run_id": run_id, "task_id": task_id,
                  "ledger_sources": sources}
        self.roles[handle] = result
        return result

    def bind(self, adapter, body, role):
        handle, sandbox = adapter.entry(body)
        session = sandbox.sandbox_id
        with adapter.lock:
            cloud_id = adapter.records[handle].get("cloud_id")
        if not isinstance(session, str) or not session or session != cloud_id:
            raise self.failure("experiment_session_mismatch", 409)
        if self.task is None:
            self.task = {"schema_version": 1, "handle": handle,
                         "api_session_id": session, **role}
        elif (handle, session) != (self.task["handle"], self.task["api_session_id"]):
            raise self.failure("experiment_multiple_tasks", 409)
        return sandbox

    def checkpoint(self):
        self.write("gate.json", {**self.task, "phase": self.phase,
                                "closing": self.closing, "errors": list(self.errors)})

    def matches(self, receipt):
        return (isinstance(receipt, dict) and self.task is not None
                and receipt.get("handle") == self.task["handle"]
                and receipt.get("api_session_id") == self.task["api_session_id"])

    def ready(self, adapter, body):
        # A second HTTP request must not wait behind a five-second SDK nonce.
        if not self.lock.acquire(blocking=False):
            raise self.failure("experiment_ready_in_progress", 503)
        try:
            role = self.role(body.get("sandbox"))
            if role["purpose"] == "evaluation":
                return self.original_ready(adapter, body) if self.original_ready else {'ready': True}
            sandbox = self.bind(adapter, body, role)
            if self.closing or self.phase == "failed":
                raise self.failure("experiment_gate_failed", 503)
            if self.phase == "initial":
                if self.original_ready:
                    self.original_ready(adapter, body)
                self.task.update(ready_epoch=time.time(), ready_mono_ns=time.monotonic_ns())
                self.phase = "nonce_ready"
                self.checkpoint()
                raise self.failure("experiment_marker_pending", 503)
            if self.phase == "nonce_ready":
                # The marker gets its own RPC budget; a failed/ambiguous write
                # invalidates this trial instead of repeating the mutation.
                self.phase = "marker_attempted"
                self.checkpoint()
                command = shlex.join([
                    "/bin/sh", "-c",
                    'umask 077; printf "%s\\n" "$1" > /var/tmp/aries-host-session-identity',
                    "aries-host-session", self.task["api_session_id"],
                ])
                try:
                    timeout = min(4, adapter.request_timeout)
                    with adapter.sdk_measurement("experiment.identity_marker"):
                        result = sandbox.commands.run(command, cwd="/", user="root", background=False,
                                                      timeout=timeout, request_timeout=timeout)
                    if result.exit_code != 0 or result.stdout != "" or result.stderr != "":
                        raise ValueError("identity_marker_not_confirmed")
                    self.task.update(marker_written_epoch=time.time(), marker_written_mono_ns=time.monotonic_ns())
                    self.write("request.json", {**self.task, "status": "awaiting_release"})
                    self.phase = "awaiting_release"
                    self.checkpoint()
                except Exception as error:
                    self.phase = "failed"
                    self.errors.append("marker:" + type(error).__name__)
                    self.checkpoint()
                    raise self.failure("experiment_marker_failed", 503) from None
                raise self.failure("experiment_release_pending", 503)
            if self.phase == "awaiting_release":
                release = self.read("release.json")
                if not self.matches(release):
                    raise self.failure("experiment_release_pending", 503)
                if release.get("status") == "failed" or (release.get("status") == "ready" and release.get("binding_ready") is not True):
                    self.phase = "failed"
                    code = release.get("error_code")
                    if (release.get("status") != "failed" or not isinstance(code, str)
                            or code not in ("host_identity_ambiguous", "host_identity_not_found",
                                            "host_session_mismatch", "host_guard_failed")):
                        code = None
                    self.errors.append("binding:" + (code or "not_confirmed"))
                    self.checkpoint()
                    raise self.failure("experiment_" + (code or "binding_not_confirmed"), 503)
                if release.get("status") != "ready":
                    raise self.failure("experiment_release_pending", 503)
                self.task.update(release_receipt=release, release_observed_epoch=time.time(),
                                 release_observed_mono_ns=time.monotonic_ns())
                self.phase = "released"
                self.checkpoint()
            result = self.original_ready(adapter, body) if self.original_ready else {'ready': True, 'probe': 'first_start_gate'}
            if "ready_returned_mono_ns" not in self.task:
                self.task.update(ready_returned_epoch=time.time(), ready_returned_mono_ns=time.monotonic_ns())
                self.checkpoint()
            return result
        except self.failure:
            raise
        except Exception as error:
            self.errors.append("ready:" + type(error).__name__)
            self.phase = "failed"
            if self.task is not None:
                try:
                    self.checkpoint()
                except Exception:
                    pass
            raise self.failure("experiment_gate_error", 503) from None
        finally:
            self.lock.release()

    def start(self, adapter, body):
        # release40 has no ready RPC; hold its first start before executing any command.
        deadline = time.monotonic() + 35
        while True:
            try:
                self.ready(adapter, body)
                break
            except self.failure as error:
                if getattr(error, 'code', None) not in ('experiment_purpose_pending', 'experiment_ready_in_progress',
                                                       'experiment_marker_pending', 'experiment_release_pending'):
                    raise
                if time.monotonic() >= deadline:
                    raise self.failure('experiment_start_gate_timeout', 503) from None
                time.sleep(.1)
        return self.original_start(adapter, body)

    def wait_restore(self):
        deadline = time.monotonic() + 60
        while True:
            receipt = self.read("restore.json")
            if self.matches(receipt):
                if receipt.get("status") == "restored" and receipt.get("restoration_confirmed") is True:
                    return "restored", receipt
                if receipt.get("status") == "failed":
                    return "failed", receipt
            if time.monotonic() >= deadline:
                return "timeout", None
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def kill(self, adapter, body):
        handle = body.get("sandbox")
        # Recovery/unknown handles and evaluation always retain native cleanup.
        if self.task is None or handle != self.task["handle"]:
            return self.original_kill(adapter, body)
        with self.kill_lock:
            if self.end is not None and self.end.get("absence_confirmed"):
                return self.original_kill(adapter, body)
            restore_status, restore = "not_attempted", None
            hook_errors = []
            try:
                with self.lock:
                    self.closing = True
                    self.checkpoint()
                self.write("kill-request.json", {
                    "schema_version": 1, "handle": handle,
                    "api_session_id": self.task["api_session_id"],
                    "requested_epoch": time.time(), "requested_mono_ns": time.monotonic_ns(),
                })
                restore_status, restore = self.wait_restore()
            except Exception as error:
                restore_status = "hook_error"
                hook_errors.append(type(error).__name__)
            started = time.monotonic_ns()
            result, kill_error = None, None
            try:
                result = self.original_kill(adapter, body)
                return result
            except BaseException as error:
                kill_error = type(error).__name__
                raise
            finally:
                absent = isinstance(result, dict) and result.get("absence_confirmed") is True
                if kill_error is not None:
                    self.errors.append("kill:" + kill_error)
                if restore_status != "restored":
                    self.errors.append("restore:" + restore_status)
                passed = (absent and restore_status == "restored" and not self.errors
                          and not hook_errors and "ready_returned_mono_ns" in self.task)
                self.end = {**self.task, "status": "passed" if passed else "failed",
                            "restore_status": restore_status, "restore_receipt": restore,
                            "restore_observed_mono_ns": started if restore is not None else None,
                            "original_kill_started_mono_ns": started,
                            "original_kill_finished_mono_ns": time.monotonic_ns(),
                            "absence_confirmed": absent, "original_kill_error": kill_error,
                            "gate_errors": list(self.errors), "hook_errors": hook_errors}
                try:
                    self.write("end.json", self.end)
                except Exception:
                    # Missing end.json invalidates the experiment, not native deletion.
                    pass


def install(module, root=Path("/experiment")):
    gate = TrialGate(module, root)
    if gate.original_ready:
        module.AgentSphereAdapter.ready = lambda adapter, body: gate.ready(adapter, body)
    else:
        if not callable(gate.original_start):
            raise ValueError('adapter has neither ready nor start')
        module.AgentSphereAdapter.start = lambda adapter, body: gate.start(adapter, body)
    module.AgentSphereAdapter.kill = lambda adapter, body: gate.kill(adapter, body)
    return gate


def install_if_requested(module, options):
    directory = Path(options.counter_file).resolve().parent
    job_file = directory.parents[2] / 'jobs' / directory.name / 'job.json'
    if not job_file.is_file():
        return None
    job = json.loads(job_file.read_text())
    request_id = job.get('request_id', '')
    parent = re.fullmatch(r'huawei-(arm|x86)-parent-(baseline|cpu-only|numa-local|cpu-numa-local)-[a-f0-9]{20}', request_id)
    if not parent and not re.fullmatch(r'huawei-owner8-gated-[a-f0-9]{24}', request_id):
        return None
    permit = Path(__file__).resolve().parent.parent / 'config' / 'owner-affinity-requests' / (request_id + '.json')
    if permit.is_symlink() or not permit.is_file() or permit.stat().st_mode & 0o077:
        raise ValueError('private affinity experiment permit missing')
    config = json.loads(permit.read_text())
    conditions = (parent.group(2),) if parent else ('baseline', 'affinity8')
    if (config.get('request_id') != request_id or config.get('condition') not in conditions
            or (parent and config.get('architecture') != parent.group(1))
            or config.get('architecture', 'x86') not in ('x86', 'arm')
            or job.get('architecture') != config.get('architecture', 'x86') or job.get('kind') != 'ppt_replay'
            or job.get('sandbox_id') or getattr(options, 'borrowed_connection_file', None)):
        raise ValueError('affinity experiment identity mismatch')
    host_identity = config.get('host_identity')
    if 'host_identity' in config and host_identity != 'node-env-v1':
        raise ValueError('unsupported affinity host identity protocol')
    connection = getattr(module, 'Connection', None)
    if host_identity and (not isinstance(connection, type) or not callable(getattr(connection, 'request', None))):
        raise ValueError('affinity host identity requires native Connection')
    profile = json.loads((directory / 'profile.private.json').read_text())
    tape = Path(profile['model']['tape_file'])
    if hashlib.sha256(tape.read_bytes()).hexdigest() != '6a15976b408e008a238c34e60e417006a989963b42e4f4db1ea042bd13df9c17':
        raise ValueError('affinity experiment tape mismatch')
    (directory / 'control').mkdir(mode=0o700, exist_ok=False)
    gate = install(module, directory)
    if host_identity:
        class HostIdentityConnection(connection):
            def request(self, method, path, *, payload=None, timeout=30, gateway_headers=None):
                if method == 'POST' and path == '/sandboxes':
                    metadata = payload.get('metadata') if isinstance(payload, dict) else None
                    handle = metadata.get('aries_adapter_handle') if isinstance(metadata, dict) else None
                    if not isinstance(handle, str) or not re.fullmatch('[a-f0-9]{32}', handle):
                        raise module.Failure('experiment_host_identity_invalid', 503)
                    environment = payload.get('envVars', {})
                    if not isinstance(environment, dict):
                        raise module.Failure('experiment_host_identity_invalid', 503)
                    if 'ARIES_HOST_BINDING_ID' in environment and environment['ARIES_HOST_BINDING_ID'] != handle:
                        raise module.Failure('experiment_host_identity_conflict', 503)
                    payload = {**payload, 'envVars': {**environment, 'ARIES_HOST_BINDING_ID': handle}}
                return super().request(method, path, payload=payload, timeout=timeout, gateway_headers=gateway_headers)
        module.Connection = HostIdentityConnection
    scope = {'scope': 'service parent cgroup (sandbox-ctl and VMM)'} if parent else {'cpu_mask': '8-15', 'scope': 'sandbox-ctl threads only'}
    gate.write('experiment.json', {**config, 'job_id': job['id'], **scope})
    return gate


def main():
    spec = importlib.util.spec_from_file_location("frozen_agentsphere", "/app/agentsphere/agentsphere.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    install(module)
    module.main()


if __name__ == "__main__":
    main()
