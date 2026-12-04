"""Finite startup milestones; same process monotonic clock survives execv.

This file observes the launcher and extension entry, not HTTP readiness. A
missing later milestone stays missing. Observer I/O never changes startup.
"""
import json
import os
from pathlib import Path
import time

NAMES = (
    "bootstrap_entered", "native_utils_import_started", "native_utils_import_finished",
    "workspace_prepare_started", "workspace_prepare_finished",
    "configuration_started", "configuration_finished",
    "handlers_import_started", "handlers_import_finished",
    "project_prepare_started", "project_prepare_finished", "prepared_proof_finished",
    "agentserver_exec_requested", "native_extension_entered", "before_ws_start",
)
COMPLETION = "startup_milestones_only_readiness_observed_by_controller"


class StartupObservation:
    def __init__(self, path, binding, *, resume=False):
        self.path = Path(path)
        if resume:
            self.state = json.loads(self.path.read_bytes())
            if (self.state["run_id"] != binding["run_id"]
                    or self.state["task_id"] != binding["task_id"]
                    or self.state["pid"] != os.getpid()
                    or self.state["schema_version"] != 1):
                raise ValueError("startup observation identity differs")
        else:
            before = time.monotonic_ns()
            unix = time.time_ns()
            after = time.monotonic_ns()
            self.state = dict(schema_version=1, run_id=binding["run_id"], task_id=binding["task_id"],
                              pid=os.getpid(), clock_domain="jiuwen-startup-" + os.urandom(16).hex(),
                              origin_monotonic_ns=before + (after - before) // 2,
                              origin_unix_ns=unix, anchor_before_monotonic_ns=before,
                              anchor_after_monotonic_ns=after, events=[], recording_errors=0,
                              completion=COMPLETION)

    def mark(self, name, *, monotonic_ns=None):
        try:
            # Reject duplicates/out-of-order calls; never fill skipped milestones.
            events = self.state["events"]
            if name not in NAMES or (events and NAMES.index(name) <= NAMES.index(events[-1]["name"])):
                raise ValueError("invalid startup milestone order")
            offset = (time.monotonic_ns() if monotonic_ns is None else monotonic_ns) - self.state["origin_monotonic_ns"]
            if offset < 0 or (events and offset < events[-1]["offset_ns"]):
                raise ValueError("invalid startup clock")
            events.append(dict(sequence=len(events) + 1, name=name, offset_ns=offset))
            self._save()
        except Exception:
            self.state["recording_errors"] += 1
            try:
                self._save()
            except Exception:
                pass

    def _save(self):
        temporary = self.path.with_suffix(".json.tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(self.state, stream, separators=(",", ":"))
            stream.write("\n")
        os.replace(temporary, self.path)


def begin(path, binding):
    try:
        observer = StartupObservation(path, binding)
        observer.mark("bootstrap_entered")
        return observer
    except Exception:
        return None


def extension_entered(registry, binding, entered_ns):
    """Register the real pre-WS hook; AGENT_SERVER_STARTED is per-connection."""
    try:
        path = Path(os.environ["JIUWENSWARM_DATA_DIR"]).parent / "startup-observation.json"
        observer = StartupObservation(path, binding, resume=True)
        observer.mark("native_extension_entered", monotonic_ns=entered_ns)
        from jiuwenswarm.extensions.hook_event import AgentServerHookEvents

        async def before_ws_start(*args, **kwargs):
            observer.mark("before_ws_start")

        registry.register(AgentServerHookEvents.BEFORE_WS_SERVER_START, before_ws_start)
    except Exception:
        # Missing/invalid raw evidence is classified by the collector, never a
        # replacement exception for the native extension or server startup.
        return False
    return True
