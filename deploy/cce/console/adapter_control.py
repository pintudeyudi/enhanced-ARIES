#!/usr/bin/env python3
"""Bounded adapter preparation/restoration for the single-run CCE console.

Only this helper patches the named Huawei Deployment. Recovery material is
private and must never be served by the console's artifact endpoints.
"""
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request


ASSUMPTION = "HUAWEI_AGENTSPHERE_ASSUME_NETWORK_ISOLATION"
DEPLOYMENT = "aries-huawei-adapter"
PRIVATE_RECEIPT = "adapter-state.private.json"


class ControlError(Exception):
    """A fixed, public error code; never include provider/command output."""


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def load_json(path):
    try:
        path = Path(path)
        if path.is_symlink():
            raise ControlError("symlink_not_allowed")
        result = json.loads(path.read_text())
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except ControlError:
        raise
    except Exception:
        raise ControlError("invalid_or_unreadable_json") from None


def write_private(path, content):
    """Atomic, durable 0600 write, including the recovery record before patch."""
    path = Path(path)
    if path.is_symlink():
        raise ControlError("symlink_not_allowed")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".adapter-", dir=path.parent)
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(content, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except ControlError:
        raise
    except Exception:
        raise ControlError("receipt_write_failed") from None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


class AdapterControl:
    def __init__(self, jobdir, environment=None, command=None, health=None,
                 sleep=time.sleep, monotonic=time.monotonic):
        self.env = dict(os.environ if environment is None else environment)
        self.root = Path(jobdir)
        if not self.root.is_dir() or self.root.is_symlink():
            raise ControlError("invalid_job_directory")
        self.profile = load_json(self.root / "profile.json")
        self.profile_sha = hashlib.sha256((self.root / "profile.json").read_bytes()).hexdigest()
        self.provider = self.profile.get("sandbox_backend")
        if self.provider not in ("huawei-agentsphere", "e2b-cloud"):
            raise ControlError("unsupported_provider")
        self.namespace = self.env.get("ARIES_CONSOLE_NAMESPACE", "aries-cce")
        self.kubectl = self.env.get("ARIES_CONSOLE_KUBECTL", "/usr/local/bin/kubectl")
        self.ledgers = {
            "huawei-agentsphere": Path(self.env.get("ARIES_CONSOLE_HUAWEI_LEDGER", "/console/ledgers/agentsphere/agentsphere.state.json")),
            "e2b-cloud": Path(self.env.get("ARIES_CONSOLE_E2B_LEDGER", "/console/ledgers/e2b/adapter.state.json")),
        }
        try:
            self.wait_seconds = float(self.env.get("ARIES_CONSOLE_ADAPTER_WAIT_SECONDS", "180"))
            if not 0 < self.wait_seconds <= 600:
                raise ValueError()
        except ValueError:
            raise ControlError("invalid_wait_timeout") from None
        self.command = command or self._command
        self.health = health or self._health
        self.sleep, self.monotonic = sleep, monotonic

    def check_ledgers(self):
        for provider, path in self.ledgers.items():
            if path.is_symlink():
                raise ControlError("ledger_symlink_not_allowed")
            if not path.exists():
                if provider == "e2b-cloud" and path.parent.is_dir():
                    continue
                raise ControlError("ledger_missing")
            state = load_json(path)
            records = state.get("records")
            if not isinstance(records, dict):
                raise ControlError("invalid_ledger_records")
            if any(not isinstance(value, dict) or value.get("state") != "absent"
                   for value in records.values()):
                raise ControlError("adapter_cleanup_unconfirmed")

    def _command(self, action, payload=None):
        args = [self.kubectl, "-n", self.namespace, action, "deployment", DEPLOYMENT]
        if action == "patch":
            args += ["--type=json", "--patch-file=/dev/stdin"]
        # Keep kubectl defaults so its in-cluster ServiceAccount fallback is used.
        # The subprocess deadline below still bounds every control operation.
        args += ["-o", "json"]
        try:
            result = subprocess.run(args, input=json.dumps(payload) if payload is not None else None,
                                    text=True, capture_output=True, timeout=25, check=False)
            if result.returncode != 0:
                raise ControlError("adapter_" + action + "_failed")
            document = json.loads(result.stdout)
            if not isinstance(document, dict):
                raise ValueError()
            return document
        except ControlError:
            raise
        except Exception:
            raise ControlError("adapter_" + action + "_failed") from None

    def _health(self, provider):
        huawei = provider == "huawei-agentsphere"
        token = self.env.get("ARIES_HUAWEI_ADAPTER_TOKEN" if huawei else "ARIES_E2B_ADAPTER_TOKEN", "")
        if not token:
            raise ControlError("adapter_token_missing")
        port = 8788 if huawei else 8787
        request = urllib.request.Request("http://127.0.0.1:%d/v1/health" % port,
                                         data=b"{}", method="POST",
                                         headers={"Authorization": "Bearer " + token,
                                                  "Content-Type": "application/json"})
        try:
            # A local control request must not use an inherited outbound proxy.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=10) as response:
                document = json.loads(response.read(65537))
            if not isinstance(document, dict):
                raise ValueError()
            return document
        except Exception:
            raise ControlError("adapter_health_unavailable") from None

    def checked_health(self, assumption=None):
        document = self.health(self.provider)
        if document.get("provider") != self.provider or document.get("stopping") is not False:
            raise ControlError("adapter_health_mismatch")
        if assumption is not None and document.get("assume_network_isolation") is not assumption:
            raise ControlError("adapter_assumption_mismatch")

    def get_deployment(self):
        document = self.command("get")
        try:
            if document["metadata"]["name"] != DEPLOYMENT or not document["metadata"]["uid"]:
                raise ValueError()
            containers = document["spec"]["template"]["spec"]["containers"]
            matches = [i for i, item in enumerate(containers) if item.get("name") == DEPLOYMENT]
            if len(matches) != 1 or document["spec"].get("replicas", 1) != 1:
                raise ValueError()
            return document, matches[0]
        except Exception:
            raise ControlError("unexpected_adapter_deployment") from None

    def receipt(self):
        path = self.root / PRIVATE_RECEIPT
        if not path.exists():
            return None
        record = load_json(path)
        if (record.get("schema") != 1 or record.get("profile_sha256") != self.profile_sha
                or record.get("provider") != self.provider or record.get("namespace") != self.namespace
                or record.get("deployment") != DEPLOYMENT):
            raise ControlError("recovery_record_mismatch")
        return record

    def save(self, record):
        record["updated_at"] = utc_now()
        write_private(self.root / PRIVATE_RECEIPT, record)

    def public(self, action, state):
        result = {"schema": 1, "action": action, "provider": self.provider,
                  "state": state, "ledger_absence_confirmed": True,
                  "assume_network_isolation": self.provider == "huawei-agentsphere" and action == "prepare" and self.profile.get("sandbox", {}).get("assume_network_isolation") is True,
                  "checked_at": utc_now()}
        write_private(self.root / ("adapter-" + action + ".json"), result)
        return result

    @staticmethod
    def matching(document, record, which):
        return (document.get("metadata", {}).get("uid") == record.get("uid")
                and document.get("spec") == record.get("spec_" + which))

    def wait_ready(self, record, which, assumption):
        deadline = self.monotonic() + self.wait_seconds
        while True:
            document, _ = self.get_deployment()
            if not self.matching(document, record, which):
                raise ControlError("adapter_changed_by_another_operator")
            status = document.get("status", {})
            generation = document.get("metadata", {}).get("generation")
            ready = (isinstance(generation, int)
                     and status.get("observedGeneration", 0) >= generation
                     and status.get("updatedReplicas", 0) == 1
                     and status.get("replicas", 0) == 1
                     and status.get("readyReplicas", 0) == 1
                     and status.get("availableReplicas", 0) == 1
                     and status.get("unavailableReplicas", 0) == 0)
            if ready:
                try:
                    self.checked_health(assumption)
                    self.check_ledgers()
                    return
                except ControlError as error:
                    if str(error) not in ("adapter_health_unavailable", "adapter_assumption_mismatch", "adapter_health_mismatch"):
                        raise
            if self.monotonic() >= deadline:
                raise ControlError("adapter_readiness_timeout")
            self.sleep(1)

    def patch_env(self, document, record, forward):
        before = "before" if forward else "after"
        if not self.matching(document, record, before):
            raise ControlError("adapter_changed_by_another_operator")
        self.check_ledgers()
        index = record["container_index"]
        base = "/spec/template/spec/containers/%d" % index
        current = document["spec"]["template"]["spec"]["containers"][index]
        patch = [{"op": "test", "path": "/metadata/uid", "value": record["uid"]},
                 {"op": "test", "path": "/spec", "value": record["spec_" + before]},
                 {"op": "test", "path": base + "/name", "value": DEPLOYMENT}]
        if "args" in current:
            patch.append({"op": "test", "path": base + "/args", "value": current["args"]})
        if "env" in current:
            patch.append({"op": "test", "path": base + "/env", "value": current["env"]})
        if forward:
            patch.append({"op": "replace" if "env" in current else "add", "path": base + "/env", "value": record["after_env"]})
        elif record["before_env_present"]:
            patch.append({"op": "replace", "path": base + "/env", "value": record["before_env"]})
        else:
            patch.append({"op": "remove", "path": base + "/env"})
        self.command("patch", patch)

    def prepare(self):
        self.check_ledgers()
        if self.provider == "e2b-cloud":
            if self.profile.get("sandbox", {}).get("assume_network_isolation", False) is not False:
                raise ControlError("e2b_assumption_forbidden")
            self.checked_health()
            self.check_ledgers()
            return self.public("prepare", "ready")
        if (self.profile.get("workload") == "custom-prompt-v1"
                and self.profile.get("custom_prompt", {}).get("evaluation") == "observation-only"
                and self.profile.get("sandbox", {}).get("assume_network_isolation", False) is False):
            # This explicit workload has no fresh verifier sandbox or egress claim.
            if self.receipt() is not None:
                raise ControlError("unexpected_custom_recovery_record")
            self.checked_health(False)
            self.check_ledgers()
            return self.public("prepare", "ready")
        if self.profile.get("sandbox", {}).get("assume_network_isolation") is not True:
            raise ControlError("explicit_huawei_assumption_required")
        previous = self.receipt()
        if previous is not None:
            if previous.get("phase") != "prepared":
                raise ControlError("prepare_already_attempted_restore_required")
            self.wait_ready(previous, "after", True)
            return self.public("prepare", "ready")
        self.checked_health(False)
        document, index = self.get_deployment()
        container = document["spec"]["template"]["spec"]["containers"][index]
        env = container.get("env", [])
        if not isinstance(env, list) or any(not isinstance(item, dict) for item in env):
            raise ControlError("invalid_adapter_environment")
        if len([item for item in env if item.get("name") == ASSUMPTION]) > 1:
            raise ControlError("duplicate_adapter_assumption")
        after_env = [item for item in env if item.get("name") != ASSUMPTION]
        after_env.append({"name": ASSUMPTION, "value": "true"})
        before = copy.deepcopy(document["spec"])
        after = copy.deepcopy(before)
        after["template"]["spec"]["containers"][index]["env"] = after_env
        record = {"schema": 1, "profile_sha256": self.profile_sha, "provider": self.provider,
                  "namespace": self.namespace, "deployment": DEPLOYMENT,
                  "uid": document["metadata"]["uid"], "container_index": index,
                  "before_env_present": "env" in container, "before_env": env,
                  "before_args_present": "args" in container, "before_args": container.get("args"),
                  "after_env": after_env, "spec_before": before, "spec_after": after,
                  "phase": "patch_planned", "created_at": utc_now()}
        self.wait_ready(record, "before", False)
        self.save(record)
        self.patch_env(document, record, True)
        self.wait_ready(record, "after", True)
        record["phase"] = "prepared"
        self.save(record)
        return self.public("prepare", "ready")

    def restore(self):
        self.check_ledgers()
        if self.provider == "e2b-cloud":
            self.checked_health()
            self.check_ledgers()
            return self.public("restore", "unchanged")
        record = self.receipt()
        if record is None:
            # Preparation cannot mutate before durable recovery material exists.
            self.checked_health(False)
            self.check_ledgers()
            return self.public("restore", "unchanged")
        document, _ = self.get_deployment()
        if self.matching(document, record, "before"):
            self.wait_ready(record, "before", False)
        elif self.matching(document, record, "after"):
            record["phase"] = "restore_planned"
            self.save(record)
            self.patch_env(document, record, False)
            self.wait_ready(record, "before", False)
        else:
            raise ControlError("adapter_changed_by_another_operator")
        record["phase"] = "restored"
        self.save(record)
        return self.public("restore", "restored")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] not in ("prepare", "restore"):
        print(json.dumps({"ok": False, "error": "usage_prepare_or_restore_jobdir"}))
        return 2
    try:
        control = AdapterControl(args[1])
        result = getattr(control, args[0])()
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
        return 0
    except ControlError as error:
        print(json.dumps({"ok": False, "action": args[0], "error": str(error)}))
        return 1
    except Exception:
        print(json.dumps({"ok": False, "action": args[0], "error": "adapter_control_internal_error"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
