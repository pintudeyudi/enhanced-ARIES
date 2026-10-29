#!/usr/bin/env python3
"""Small trusted launcher for the existing ARIES CLI; stdlib only.

The service is private to the Controller Pod. Caddy supplies authentication.
Catalogs are operator supplied, not browser editable. Native ARIES owns all
sandbox/Harness lifecycle actions. Uncertain cleanup fails closed.
"""
import copy
from collections import OrderedDict
import datetime as dt
import fcntl
import hashlib
import hmac
import http.server
import json
import mimetypes
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

from progress import ProgressReader
from performance_report import build_report


ACTIVE = {"preparing", "running", "canceling", "cleaning", "needs_attention"}
TERMINAL = {"succeeded", "completed", "failed", "canceled"}
PROFILE_FIELDS = {"id", "name", "description", "workload", "provider", "harness", "mode", "ready", "blocked_reason", "cost_hint", "resources", "task_timeout", "requires_isolation_assumption", "tape_id", "timing", "tags", "custom_prompt", "prompt_max_bytes"}
PROMPT_TEMPLATE_FIELDS = {"id", "name", "category", "description", "prompt", "task_name", "profile_id", "expected_artifacts", "focus"}
TAPE_FIELDS = {"id", "name", "description", "sha256", "workload", "harness", "provider", "mode", "turns", "tool_calls", "created_at", "compatible_profiles", "ready", "blocked_reason", "size_bytes", "run_id"}
ENV_FIELDS = {"name", "cluster", "namespace", "version", "execution_policy", "description", "region", "harness_placement", "sandbox_placement", "max_concurrent_runs"}
HISTORY_METADATA_FIELDS = {"provider", "workload", "harness", "mode"}
ARTIFACT_NAMES = {"run-result.json", "report.xml", "intervals.py", "native-spans-index.json", "native-events-index.json", "jiuwen-process-index.json", "remote-worker-index.json", "pptx-report.json"}
STATIC_NAMES = {"index.html", "app.js", "style.css"}
SECRET_KEY = re.compile(r"(?:password|passwd|secret|token|credential|api[_-]?key|authorization)", re.I)
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$")
MAX_JSON = 16 * 1024
MAX_LOG = 16 * 1024 * 1024
MAX_LOG_READ = 64 * 1024
MAX_ARTIFACT = 8 * 1024 * 1024
MAX_PROMPT_BYTES = 8192
MAX_CUSTOM_FILE = 64 * 1024 * 1024
MAX_CUSTOM_TOTAL = 128 * 1024 * 1024
MAX_REPLAY_TAPE = 512 * 1024 * 1024
CUSTOM_OUTPUT_SUFFIXES = {".pptx", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".txt", ".md", ".json", ".csv", ".tsv", ".py", ".html", ".css", ".js", ".sql", ".db", ".sqlite", ".sqlite3", ".xlsx", ".docx", ".zip"}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


class APIError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message
        super().__init__(message)


def checked_path(root, relative, must_exist=True):
    """Reject traversal and every symlink component, even links within root."""
    root = Path(root).absolute()
    rel = Path(relative)
    if rel.is_absolute() or not rel.parts or any(p in {"..", "."} for p in str(relative).split("/")) or "\x00" in str(relative):
        raise APIError(400, "非法路径")
    cursor = root
    if root.is_symlink():
        raise APIError(400, "不允许符号链接")
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise APIError(400, "不允许符号链接")
    if not cursor.resolve().is_relative_to(root.resolve()):
        raise APIError(400, "路径超出允许范围")
    if must_exist and not cursor.is_file():
        raise APIError(404, "文件不存在")
    return cursor


def static_path(root, name):
    """Permit Kubernetes ConfigMap projection links, inside the static mount.

    This exception is exclusively for the three operator-provided frontend
    files. Run artifacts retain checked_path's strict no-symlink policy.
    """
    if name not in STATIC_NAMES:
        raise APIError(404, "静态文件不存在")
    root = Path(root).resolve()
    try:
        path = (root / name).resolve(strict=True)
    except (FileNotFoundError, RuntimeError):
        raise APIError(404, "静态文件不存在")
    if not path.is_relative_to(root):
        raise APIError(403, "静态文件路径超出允许范围")
    if not path.is_file():
        raise APIError(404, "静态文件不存在")
    return path


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path, limit=MAX_ARTIFACT):
    if Path(path).stat().st_size > limit:
        raise ValueError("JSON file too large")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class Redactor:
    def __init__(self, environment):
        self.values = sorted({v for k, v in environment.items() if SECRET_KEY.search(k) and len(v) >= 4}, key=len, reverse=True)
        self.overlap = max([len(v.encode()) for v in self.values] + [0])

    def text(self, value):
        for secret in self.values:
            value = value.replace(secret, "[REDACTED]")
        # Cover credentials embedded in generic log messages and URLs too.
        value = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", value)
        value = re.sub(r"(?i)((?:password|passwd|secret|token|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"']?)[^\s,\"'&}]+", r"\1[REDACTED]", value)
        value = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1[REDACTED]@", value)
        return value

    def object(self, value):
        if isinstance(value, dict):
            return {k: ("[REDACTED]" if SECRET_KEY.search(k) else self.object(v)) for k, v in value.items()}
        if isinstance(value, list):
            return [self.object(v) for v in value]
        return self.text(value) if isinstance(value, str) else value


def safe_walk(root, depth=7):
    root = Path(root)
    if not root.exists() or root.is_symlink():
        return
    for parent, dirs, names in os.walk(root, followlinks=False):
        relative = Path(parent).relative_to(root)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (Path(parent) / d).is_symlink())
        if len(relative.parts) >= depth:
            dirs[:] = []
        for name in sorted(names):
            path = Path(parent) / name
            if not path.is_symlink():
                yield path


def aggregate_status(values):
    values = list(values)
    if not values or any(v is None for v in values):
        return "unknown"
    if all(v in {"succeeded", "confirmed"} for v in values):
        return "succeeded"
    if any(v in {"failed", "error", "blocked", "timed_out"} for v in values):
        return "failed"
    if any(v in {"canceled", "cancelled"} for v in values):
        return "canceled"
    return "unknown"


def summarize_result(result, custom=False, capture_verified=False):
    """Individual contracts remain visible. CLI exit zero is insufficient."""
    tasks = result.get("tasks") or []
    infra = result.get("infrastructure") or {}
    sessions = result.get("model_sessions") or []
    cleanup = aggregate_status([infra.get("cleanup", {}).get("status")] + [t.get("cleanup", {}).get("status") for t in tasks])
    model = aggregate_status(s.get("status") for s in sessions)
    harness = aggregate_status(t.get("harness", {}).get("status") for t in tasks)
    evaluation = aggregate_status(t.get("evaluation", {}).get("status") for t in tasks)
    isolation = aggregate_status(t.get("isolation", {}).get("status") for t in tasks)
    scores = [t.get("evaluation", {}).get("score") for t in tasks]
    passed = bool(tasks) and all(isinstance(v, (int, float)) and not isinstance(v, bool) and v == 1 for v in scores)
    checks = {"model": model, "harness": harness, "evaluation": evaluation, "cleanup": cleanup, "task_isolation": isolation,
              "network_policy": infra.get("network_policy", "unknown"), "score": sum(scores) / len(scores) if scores and all(isinstance(v, (int, float)) for v in scores) else None}
    success = all(checks[k] == "succeeded" for k in ("model", "harness", "evaluation", "cleanup", "task_isolation")) and passed
    execution_completed = False
    if custom:
        observation_contract = bool(tasks) and all(t.get("evaluation", {}).get("status") == "not_enabled" and t.get("evaluation", {}).get("verifier_status") == "not_needed" for t in tasks)
        execution_completed = observation_contract and capture_verified and all(checks[k] == "succeeded" for k in ("model", "harness", "cleanup", "task_isolation"))
        checks.update(evaluation="not_scored" if observation_contract else "failed", score=None, artifacts="succeeded" if capture_verified else "failed")
        success = False  # Observation completion is never benchmark quality success.
    return {"native_run_id": result.get("run_id"), "name": result.get("name"), "duration_seconds": result.get("duration", 0) / 1e9,
            "started_at": tasks[0].get("started_at") if tasks else None, "checks": checks, "score": checks["score"],
            "task_count": len(tasks), "successful": success, "execution_completed": execution_completed,
            "verification_type": "observation_only" if custom else "independent_verifier", "quality_status": "not_scored" if custom else ("passed" if success else "not_passed"),
            "tasks": [{"task_id": t.get("task_id"), "harness_status": t.get("harness", {}).get("status", "unknown"),
                       "score": None if custom else t.get("evaluation", {}).get("score"), "evaluation_status": t.get("evaluation", {}).get("status", "unknown"),
                       "cleanup_status": t.get("cleanup", {}).get("status", "unknown"), "duration_seconds": t.get("duration", 0) / 1e9,
                       "runtime_seconds": t.get("harness", {}).get("runtime_execution_duration", 0) / 1e9,
                       "timing": t.get("timing", {})} for t in tasks]}


class Engine:
    def __init__(self, catalog_path, runs_root, state_dir=None, cli="/console/bin/aries", helper="/console/adapter_control.py", environment=None, check_port=8082):
        self.catalog_path = Path(catalog_path)
        self.runs_root = Path(runs_root).absolute()
        self.state_dir = Path(state_dir or self.runs_root / ".console").absolute()
        self.jobs_dir = self.state_dir / "jobs"
        self.environment = dict(os.environ if environment is None else environment)
        self.redactor = Redactor(self.environment)
        self.cli, self.helper, self.check_port = cli, helper, check_port
        for path in (self.runs_root, self.state_dir, self.jobs_dir):
            if path.is_symlink():
                raise RuntimeError("Console directories cannot be symlinks")
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.mutex = threading.RLock()
        self.progress_reader = ProgressReader()
        self.report_lock = threading.Lock()
        self.report_cache = OrderedDict()
        self.jobs, self.children, self.threads = {}, {}, {}
        self.history = {}
        self.history_at = 0
        self.shutting_down = False
        self.catalog = read_json(self.catalog_path)
        self._validate_catalog()
        self.artifact_key = self._load_artifact_key()
        for directory in sorted(self.jobs_dir.iterdir()):
            if directory.is_symlink() or not directory.is_dir():
                continue
            path = directory / "state.json"
            try:
                checked_path(self.jobs_dir, path.relative_to(self.jobs_dir))
                state = read_json(path)
                if not IDENTIFIER.fullmatch(state["id"]) or state["id"] != directory.name:
                    raise ValueError("invalid state id")
                if state.get("status") in ACTIVE:
                    state.update(status="needs_attention", error="服务重启：上次运行及清理状态未知，请由管理员核实；不会自动重试或终止未知进程。", updated_at=now())
                    atomic_json(path, state)
                self.jobs[state["id"]] = state
            except (OSError, ValueError, KeyError, APIError):
                # Corrupt state must not silently permit another cloud launch.
                ident = directory.name if IDENTIFIER.fullmatch(directory.name) else "corrupt-" + hashlib.sha256(str(directory).encode()).hexdigest()[:16]
                self.jobs[ident] = {"id": ident, "status": "needs_attention", "error": "持久化状态无法读取，请管理员核实。"}

    def _load_artifact_key(self):
        path = self.state_dir / "artifact-signing.key"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            path = checked_path(self.state_dir, path.name)
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(os.urandom(32))
                handle.flush()
                os.fsync(handle.fileno())
        key = path.read_bytes()
        if len(key) != 32:
            raise RuntimeError("Invalid private artifact signing key")
        return key

    def _validate_catalog(self):
        profiles = self.catalog.get("profiles", [])
        if not isinstance(profiles, list):
            raise ValueError("profiles must be a list")
        ids = set()
        for profile in profiles:
            ident = profile.get("id", "")
            if not IDENTIFIER.fullmatch(ident) or ident in ids:
                raise ValueError("invalid or duplicate profile id")
            ids.add(ident)
            if profile.get("ready") and not isinstance(profile.get("profile"), dict):
                raise ValueError("ready profile has no native profile")

    def _save(self, job):
        job["updated_at"] = now()
        atomic_json(self.jobs_dir / job["id"] / "state.json", job)

    def active(self):
        return next((j for j in self.jobs.values() if j.get("status") in ACTIVE), None)

    def _runner_busy(self):
        if not self.check_port:
            return False
        try:
            with socket.create_connection(("127.0.0.1", self.check_port), timeout=0.5):
                return True
        except OSError:
            return False

    def _persisted_blocker(self):
        # Another server process can finish with uncertain cleanup after this
        # process loaded its cache. Recheck disk *inside* the advisory lock.
        for directory in self.jobs_dir.iterdir():
            if directory.is_symlink():
                return True
            if not directory.is_dir():
                continue
            try:
                path = checked_path(self.jobs_dir, directory.name + "/state.json")
                state = read_json(path)
                if state.get("status") in ACTIVE:
                    return True
            except (APIError, OSError, ValueError, AttributeError):
                return True
        return False

    def start(self, payload):
        if not isinstance(payload, dict) or set(payload) - {"profile_id", "acknowledge_cost", "assume_network_isolation", "prompt", "task_name", "template_id"}:
            raise APIError(400, "仅接受预设配置及运行确认")
        if payload.get("acknowledge_cost") is not True:
            raise APIError(400, "请确认本次运行的云资源与模型消耗")
        assumed = payload.get("assume_network_isolation", False)
        if not isinstance(assumed, bool):
            raise APIError(400, "隔离确认必须是布尔值")
        profile = next((p for p in self.catalog["profiles"] if p["id"] == payload.get("profile_id")), None)
        if profile is None:
            raise APIError(404, "配置不存在")
        if profile.get("ready") is not True:
            raise APIError(409, profile.get("blocked_reason") or "该配置尚未就绪")
        custom = self._custom_input(profile, payload)
        required = bool(profile.get("requires_isolation_assumption"))
        if assumed != required:
            raise APIError(400, "请按该配置要求明确确认评分网络隔离限制")
        return self._start_profile(profile, custom, assumed)

    def _start_profile(self, profile, custom, assumed, replay=None):
        with self.mutex:
            if replay:
                existing = self._replay_request(replay["request_id"], replay["source_id"], replay["timing"], replay["policy"])
                if existing:
                    return self.public_job(existing)
            if self.shutting_down or self.active():
                raise APIError(409, "已有运行或未确认清理的任务，请先处理当前任务")
            lockpath = self.state_dir / "runner.lock"
            fd = os.open(lockpath, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise APIError(409, "Runner 正被其他控制台进程占用")
            try:
                if replay:
                    existing = self._replay_request(replay["request_id"], replay["source_id"], replay["timing"], replay["policy"], disk=True)
                    if existing:
                        os.close(fd)
                        return self.public_job(existing)
                if self._persisted_blocker():
                    raise APIError(409, "持久化状态中有活动或清理未确认的运行，请管理员核实")
                if self._runner_busy():
                    raise APIError(409, "8082 端口已有 Runner，暂不能启动新任务")
                ident = "console-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:10]
                directory = self.jobs_dir / ident
                directory.mkdir(mode=0o700)
                output = self.runs_root / ident / "results"
                output.mkdir(parents=True, mode=0o700)
                native = copy.deepcopy(profile["profile"])
                native["name"], native["output_dir"] = ident, str(output)
                native.setdefault("sandbox", {})["assume_network_isolation"] = assumed
                if replay:
                    # Freeze the verified source bytes in this new job. The
                    # native preflight rechecks this exact copy before effects.
                    try:
                        tape_path = directory / "source-tape.private.json"
                        with replay["tape_path"].open("rb") as source, tape_path.open("xb") as target:
                            digest = hashlib.sha256()
                            size = 0
                            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                                size += len(chunk)
                                if size > MAX_REPLAY_TAPE:
                                    raise APIError(409, "来源 Tape 超出回放大小上限")
                                target.write(chunk)
                                digest.update(chunk)
                        if digest.hexdigest() != replay["tape_sha256"]:
                            raise APIError(409, "来源 Tape 在提交期间发生变化，请重新检查")
                        os.chmod(tape_path, 0o400)
                        versions_path = directory / "versions.private.json"
                        versions_path.write_bytes(replay["versions_bytes"])
                        os.chmod(versions_path, 0o400)
                        native["versions_file"] = str(versions_path)
                        native["model"]["tape_file"] = str(tape_path)
                        self._validate_replay(native)
                    except Exception:
                        # No lifecycle process has started; leave no phantom
                        # job that could block the persisted ownership check.
                        for temporary in directory.iterdir():
                            temporary.unlink()
                        directory.rmdir()
                        output.rmdir()
                        output.parent.rmdir()
                        raise
                if custom:
                    native["custom_prompt"] = {"instruction": custom["prompt"], "sha256": custom["prompt_sha256"], "evaluation": "observation-only"}
                    atomic_json(directory / "task.private.json", custom)
                    os.chmod(directory / "task.private.json", 0o400)
                atomic_json(directory / "profile.json", native)
                # Created once; clients cannot overwrite immutable run inputs.
                os.chmod(directory / "profile.json", 0o400)
                job = {"id": ident, "name": profile["name"], "profile_id": profile["id"], "provider": profile.get("provider"),
                       "workload": profile.get("workload"), "harness": profile.get("harness"), "mode": profile.get("mode"),
                       "status": "preparing", "created_at": now(), "started_at": now(), "assume_network_isolation": assumed,
                       "checks": {"model": "pending", "harness": "pending", "evaluation": "pending", "cleanup": "pending", "network_policy": "assumed-unverified" if assumed else "pending"},
                       "output_dir": str(output), "cancel_requested": False, "artifacts": [], "source": "console"}
                if custom:
                    job.update(custom_prompt=True, task_name=custom["task_name"], name=custom["task_name"],
                               prompt_summary=custom["prompt"][:240], prompt_sha256=custom["prompt_sha256"],
                               template_id=custom.get("template_id"), verification_type="observation_only", quality_status="not_scored")
                if replay:
                    job.update(replay_source_run_id=replay["source_id"], replay_tape_sha256=replay["tape_sha256"],
                               replay_policy=replay["policy"], replay_timing=replay["timing"], replay_request_id=replay["request_id"],
                               replay_profile_sha256=replay["profile_sha256"], replay_versions_sha256=hashlib.sha256(replay["versions_bytes"]).hexdigest(),
                               replay_model_key_env=replay["model_key_env"])
                self.jobs[ident] = job
                self._save(job)
                thread = threading.Thread(target=self._execute, args=(ident, fd), daemon=False, name=ident)
                self.threads[ident] = thread
                thread.start()
                return self.public_job(job)
            except Exception:
                os.close(fd)
                raise

    def _replay_hint(self, job):
        reason = None
        if job.get("custom_prompt") is not True or job.get("mode") != "record":
            reason = "仅支持从自定义任务的原始录制发起回放"
        elif job.get("status") != "completed" or job.get("adapter_restored") is not True:
            reason = "需等待原始任务执行完成且资源清理和 Adapter 恢复确认"
        elif len(job.get("tapes", [])) != 1:
            reason = "来源任务缺少唯一的完整 Tape 登记"
        return {"available": reason is None, "blocked_reason": reason, "source_run_id": job["id"]}

    def _replay_request(self, request_id, source_id, timing, policy, disk=False):
        candidates = list(self.jobs.values())
        if disk:
            candidates = []
            for directory in self.jobs_dir.iterdir():
                if not directory.is_dir() or directory.is_symlink():
                    continue
                try:
                    candidates.append(read_json(checked_path(self.jobs_dir, directory.name + "/state.json")))
                except (APIError, OSError, ValueError):
                    continue  # _persisted_blocker still prevents unsafe starts.
        for job in candidates:
            if not isinstance(job, dict):
                continue
            if job.get("replay_request_id") != request_id:
                continue
            if job.get("replay_source_run_id") != source_id or job.get("replay_timing") != timing or job.get("replay_policy") != policy:
                raise APIError(409, "同一提交标识不能用于不同来源、回放策略或时序")
            return job
        return None

    def _validate_replay(self, native):
        """Native read-only validation, with no output directory or cloud owner.

        An unnamed file passes a private profile without creating a job, placing
        prompts on argv, or adding a public arbitrary-profile endpoint.
        """
        try:
            with tempfile.TemporaryFile() as profile:
                profile.write(json.dumps(native, ensure_ascii=False).encode("utf-8"))
                profile.flush()
                result = subprocess.run([self.cli, "cloud", "--validate-replay", "/proc/self/fd/" + str(profile.fileno())],
                                        pass_fds=(profile.fileno(),), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        env={k: v for k, v in self.environment.items() if not SECRET_KEY.search(k)}, timeout=60)
            if result.returncode or len(result.stdout) > 65536:
                raise ValueError()
            verified = json.loads(result.stdout)
            if verified.get("ok") is not True or verified.get("replay_policy") != native["model"]["replay_policy"] or verified.get("prompt_sha256") != native["custom_prompt"]["sha256"]:
                raise ValueError()
            return verified
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
            raise APIError(409, "原生回放校验未通过：请检查 Tape 完整性、原始提示词与 Harness 版本；不会启动任务或调用模型") from None

    def _replay_inputs(self, ident, timing, policy):
        with self.mutex:
            source = copy.deepcopy(self.get_job(ident))
        hint = self._replay_hint(source)
        if not hint["available"]:
            raise APIError(409, hint["blocked_reason"])
        try:
            root = self.native_root(source)
            if root is None:
                raise ValueError()
            profile_path = checked_path(self.runs_root, (root / "cloud-profile.json").relative_to(self.runs_root))
            if profile_path.stat().st_size > MAX_ARTIFACT:
                raise ValueError()
            profile_bytes = profile_path.read_bytes()
            if len(profile_bytes) > MAX_ARTIFACT:
                raise ValueError()
            native = json.loads(profile_bytes)
            private = read_json(checked_path(self.jobs_dir, ident + "/task.private.json"))
            prompt = private["prompt"]
            prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
            if (native.get("workload") != "custom-prompt-v1" or native.get("model", {}).get("mode") != "record"
                    or native.get("custom_prompt") != {"instruction": prompt, "sha256": prompt_sha, "evaluation": "observation-only"}
                    or prompt_sha != source.get("prompt_sha256") or prompt_sha != private.get("prompt_sha256")
                    or native.get("sandbox", {}).get("assume_network_isolation", False) is not False):
                raise ValueError()
            tape_entry = source["tapes"][0]
            tape_path = checked_path(root, Path(tape_entry["path"]).relative_to(root))
            if tape_path.stat().st_size > MAX_REPLAY_TAPE:
                raise ValueError()
            digest = hashlib.sha256()
            size = 0
            with tape_path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    size += len(chunk)
                    if size > MAX_REPLAY_TAPE:
                        raise ValueError()
                    digest.update(chunk)
            if digest.hexdigest() != tape_entry["sha256"]:
                raise ValueError()
            # LoadVersions previously used the submitted profile's directory.
            # Keep that resolution when using the private /proc descriptor.
            versions = Path(native["versions_file"])
            if not versions.is_absolute():
                versions = self.jobs_dir / ident / versions
            if versions.stat().st_size > MAX_ARTIFACT:
                raise ValueError()
            versions_bytes = versions.read_bytes()
            if len(versions_bytes) > MAX_ARTIFACT:
                raise ValueError()
            native["versions_file"] = str(versions.absolute())
            profile_sha = hashlib.sha256(profile_bytes).hexdigest()
            key_env = native["model"].get("api_key_env", "DEEPSEEK_API_KEY")
            native["model"].update(mode="replay", replay_policy=policy, timing=timing, tape_file=str(tape_path))
            for key in ("base_url", "api_key_env", "synthetic_initial_delay", "synthetic_frame_interval"):
                native["model"].pop(key, None)
        except (APIError, OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeEncodeError):
            raise APIError(409, "来源运行证据缺失或发生变化，无法绑定原始提示词、配置与 Tape") from None
        verified = self._validate_replay(native)
        if verified.get("source_run_id") != source.get("native_run_id"):
            raise APIError(409, "Tape 的来源运行身份与原始记录不匹配")
        return {"source": source, "native": native, "custom": private, "tape_path": tape_path,
                "source_id": ident, "timing": timing, "policy": policy, "tape_sha256": digest.hexdigest(), "profile_sha256": profile_sha,
                "versions_bytes": versions_bytes, "model_key_env": key_env, "verified": verified}

    def replay_options(self, ident, policy="workload"):
        # Used only when opening replay details, never in ordinary polling.
        if policy not in ("workload", "strict"):
            raise APIError(400, "回放策略仅支持 workload 或 strict")
        self.get_job(ident)
        base = {"ready": False, "source_run_id": ident, "policy": policy, "allowed_policies": ["workload", "strict"], "timing": "zero",
                "allowed_timings": ["zero", "recorded"], "requires_isolation_assumption": False}
        try:
            inputs = self._replay_inputs(ident, "zero", policy)
        except APIError as exc:
            base["blocked_reason"] = exc.message
            return base
        source, native = inputs["source"], inputs["native"]
        base.update(ready=True, blocked_reason=None, source_run_name=source["name"], prompt_summary=source.get("prompt_summary"),
                    prompt_sha256=source["prompt_sha256"], tape_sha256=inputs["tape_sha256"],
                    provider=source.get("provider"), harness=source.get("harness"),
                    harness_image=native.get("harness", {}).get("jiuwen_image"), sandbox_template=native["sandbox"].get("template"),
                    task_timeout=native.get("execution", {}).get("task_timeout"),
                    turns=inputs["verified"].get("turns"), tool_calls=inputs["verified"].get("tool_calls"),
                    validation_scope="offline_inputs_only", quality_status="not_scored")
        return self.redactor.object(base)

    def replay(self, ident, payload):
        if not isinstance(payload, dict) or set(payload) - {"policy", "timing", "acknowledge_cost", "request_id"}:
            raise APIError(400, "回放仅接受策略、时序、云资源确认和提交标识；不允许覆盖提示词或配置")
        if payload.get("acknowledge_cost") is not True:
            raise APIError(400, "请确认回放仍会创建云 sandbox 并真实执行工具")
        timing = payload.get("timing", "zero")
        if timing not in ("zero", "recorded"):
            raise APIError(400, "回放时序仅支持 zero 或 recorded")
        policy = payload.get("policy", "workload")
        if policy not in ("workload", "strict"):
            raise APIError(400, "回放策略仅支持 workload 或 strict")
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{15,127}", request_id):
            raise APIError(400, "请提供有效且可重试复用的提交标识")
        with self.mutex:
            existing = self._replay_request(request_id, ident, timing, policy, disk=True)
            if existing:
                return self.public_job(existing)
        inputs = self._replay_inputs(ident, timing, policy)
        inputs["request_id"] = request_id
        source = inputs["source"]
        profile = {key: source.get(key) for key in ("name", "provider", "workload", "harness")}
        profile.update(id=source["profile_id"], profile=inputs["native"], mode="replay")
        return self._start_profile(profile, inputs["custom"], False, replay=inputs)

    def _custom_input(self, profile, payload):
        supplied = {key for key in ("prompt", "task_name", "template_id") if key in payload}
        if profile.get("custom_prompt") is not True:
            if supplied:
                raise APIError(400, "固定 benchmark 与 Tape 回放配置不允许覆盖提示词")
            return None
        native = profile.get("profile", {})
        if native.get("workload") != "custom-prompt-v1" or native.get("model", {}).get("mode") != "record":
            raise APIError(409, "自定义任务配置尚未启用原生录制支持")
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt:
            raise APIError(400, "提示词不能为空，也不能包含 NUL 字符")
        try:
            encoded = prompt.encode("utf-8")
        except UnicodeEncodeError:
            raise APIError(400, "提示词包含无效 Unicode 字符")
        if len(encoded) > MAX_PROMPT_BYTES:
            raise APIError(413, "提示词不能超过 8192 UTF-8 字节")
        task_name = payload.get("task_name", "自定义任务")
        if not isinstance(task_name, str) or not task_name.strip() or len(task_name) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in task_name):
            raise APIError(400, "任务名称需为 1–120 个字符且不能包含控制字符")
        try:
            if len(task_name.encode("utf-8")) > 480:
                raise APIError(400, "任务名称过长")
        except UnicodeEncodeError:
            raise APIError(400, "任务名称包含无效 Unicode 字符")
        template_id = payload.get("template_id")
        if "template_id" in payload:
            template = next((t for t in self.catalog.get("prompt_templates", []) if t.get("id") == template_id and t.get("profile_id") == profile["id"]), None)
            if not isinstance(template_id, str) or template is None:
                raise APIError(400, "提示词模板来源与所选配置不匹配")
        return {"prompt": prompt, "prompt_sha256": hashlib.sha256(encoded).hexdigest(), "prompt_bytes": len(encoded),
                "task_name": task_name, "template_id": template_id, "verification_type": "observation_only"}

    def _hook(self, action, directory, log):
        if not self.helper:
            return
        # Fixed operator configuration; no browser supplied executable/arguments.
        result = subprocess.run([sys.executable, self.helper, action, str(directory)], env=self.environment,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=220)
        log.write(self.redactor.text(result.stdout.decode("utf-8", "replace"))[-MAX_LOG_READ:])
        log.flush()
        if result.returncode:
            raise RuntimeError("Adapter %s 检查失败（exit %s），请查看日志" % (action, result.returncode))

    def _drain(self, process, log):
        written = 0
        pending = b""
        # A complete secret is retained across read boundaries. Oversized lines
        # are bounded, while the child pipe continues draining after the cap.
        keep = max(self.redactor.overlap, 4096)
        while True:
            part = process.stdout.read1(8192)
            pending += part
            if not part:
                chunk, pending = pending, b""
            elif b"\n" in pending or len(pending) > keep:
                # Flush complete lines promptly. Very long unterminated lines
                # remain bounded, and known secrets cannot straddle the cut.
                cut = pending.rfind(b"\n") + 1
                if not cut:
                    cut = len(pending) - keep
                # Never split an exact environment credential at the output edge.
                for secret in self.redactor.values:
                    encoded = secret.encode()
                    start = pending.rfind(encoded, max(0, cut-len(encoded)), cut+len(encoded))
                    if start >= 0 and start < cut < start + len(encoded):
                        cut = min(cut, start)
                    # A multi-line environment value may be incomplete so far.
                    for length in range(min(len(encoded)-1, len(pending)), 0, -1):
                        if pending.endswith(encoded[:length]):
                            cut = min(cut, len(pending)-length)
                            break
                chunk, pending = pending[:cut], pending[cut:]
            else:
                chunk = b""
            if chunk and written < MAX_LOG:
                text = self.redactor.text(chunk.decode("utf-8", "replace"))
                remaining = MAX_LOG - written
                text = text[:remaining]
                log.write(text)
                log.flush()
                written += len(text.encode("utf-8"))
                if written >= MAX_LOG:
                    log.write("\n[日志达到 16 MiB 上限，后续输出已丢弃；原生结果仍单独保存]\n")
            if not part:
                break

    def _execute(self, ident, lock_fd):
        directory = self.jobs_dir / ident
        job = self.jobs[ident]
        launched = False
        prepared = False
        restore_ok = False
        returncode = None
        error = None
        try:
            fd = os.open(directory / "console.log", os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as log:
                try:
                    prepared = True  # even partial prepare must enter restoration
                    self._hook("prepare", directory, log)
                    with self.mutex:
                        if not job["cancel_requested"]:
                            child_environment = dict(self.environment)
                            if job.get("mode") == "replay":
                                # No upstream credential reaches replay. The
                                # native replay engine also forbids fallback.
                                for key in {job.get("replay_model_key_env"), "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"}:
                                    if key:
                                        child_environment.pop(key, None)
                            process = subprocess.Popen([self.cli, "cloud", str(directory / "profile.json")],
                                                       env=child_environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                       stdin=subprocess.DEVNULL, start_new_session=True, pass_fds=(lock_fd,))
                            self.children[ident] = process
                            launched = True
                            job.update(status="running", pid=process.pid)
                            self._save(job)
                    if launched:
                        try:
                            self._drain(process, log)
                        finally:
                            process.stdout.close()
                        returncode = process.wait()
                except Exception as exc:
                    error = self.redactor.text(str(exc))
                    log.write("\n[console] " + error + "\n")
                finally:
                    with self.mutex:
                        job.update(status="cleaning", exit_code=returncode)
                        self._save(job)
                    if prepared:
                        try:
                            self._hook("restore", directory, log)
                            restore_ok = True
                        except Exception as exc:
                            error = ((error + "; ") if error else "") + self.redactor.text(str(exc))
                            log.write("\n[console] " + self.redactor.text(str(exc)) + "\n")
            summaries = []
            captured_artifacts = []
            # The native CLI writes <output_dir>/<native-run-id>/run-result.json.
            # Generated files named run-result.json are user outputs, not runs.
            result_paths = [p for p in safe_walk(job["output_dir"], 1) if p.name == "run-result.json" and len(p.relative_to(job["output_dir"]).parts) == 2]
            for path in result_paths:
                result = read_json(path)
                capture_verified = False
                if job.get("custom_prompt"):
                    try:
                        captured_artifacts = self._captured_artifacts(result, path.parent, ident, job["prompt_sha256"])
                        capture_verified = True
                    except (OSError, ValueError, KeyError, TypeError, APIError) as exc:
                        error = "自定义产物证据未通过验证：" + self.redactor.text(str(exc))
                summary = summarize_result(result, custom=job.get("custom_prompt", False), capture_verified=capture_verified)
                summaries.append(summary)
            with self.mutex:
                if summaries:
                    job.update(summaries[-1])
                    if job.get("custom_prompt"):
                        job["name"] = job["task_name"]
                    job["result_path"] = str(result_paths[-1])
                    captured_paths = {a["relative_path"] for a in captured_artifacts}
                    job["artifacts"] = [a for a in self._artifacts(result_paths[-1].parent) if a["relative_path"] not in captured_paths] + captured_artifacts
                    self._register_tapes(job, result_paths[-1].parent)
                cleanup_ok = bool(summaries) and all(s["checks"]["cleanup"] == "succeeded" for s in summaries)
                job["adapter_restored"] = restore_ok
                if not restore_ok or (launched and not cleanup_ok):
                    status = "needs_attention"
                    error = error or "原生清理证据缺失或失败，已阻止后续启动，请管理员核实资源。"
                elif not launched and job["cancel_requested"]:
                    status = "canceled"
                elif not launched:
                    status = "failed"
                elif job["cancel_requested"]:
                    status = "canceled"
                elif job.get("custom_prompt") and error is None and returncode == 0 and summaries and all(s["execution_completed"] for s in summaries):
                    status = "completed"
                elif error is None and returncode == 0 and summaries and all(s["successful"] for s in summaries):
                    status = "succeeded"
                else:
                    status = "failed"
                    error = error or "运行未通过完整模型、Harness、评分、隔离与清理验收。"
                job.update(status=status, finished_at=now(), error=error)
                self._save(job)
        except Exception as exc:
            with self.mutex:
                job.update(status="needs_attention", error=self.redactor.text(str(exc)), finished_at=now())
                self._save(job)
        finally:
            with self.mutex:
                self.children.pop(ident, None)
                self.history_at = 0
            os.close(lock_fd)

    def _register_tapes(self, job, result_root):
        entries = []
        for path in safe_walk(result_root):
            relative_parts = path.relative_to(result_root).parts
            if path.name != "tape.json" or len(relative_parts) != 3 or relative_parts[1] != "model":
                continue
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            entries.append({"id": "tape-" + digest.hexdigest()[:16], "name": job["name"] + " / Tape", "sha256": digest.hexdigest(),
                            "workload": job.get("workload"), "provider": job.get("provider"), "harness": job.get("harness"),
                            "run_id": job["id"], "created_at": now(), "path": str(path), "size_bytes": path.stat().st_size,
                            "ready": False, "blocked_reason": "已保存，需由管理员固定兼容回放配置后使用"})
        if entries:
            atomic_json(self.jobs_dir / job["id"] / "tapes.json", entries)
            job["tapes"] = entries

    def _artifacts(self, root):
        return [{"id": hashlib.sha256(str(p.relative_to(root)).encode()).hexdigest()[:20], "name": str(p.relative_to(root)),
                 "size_bytes": p.stat().st_size, "relative_path": str(p.relative_to(root))}
                for p in safe_walk(root) if p.name in ARTIFACT_NAMES and p.stat().st_size <= MAX_ARTIFACT]

    def _artifact_signature(self, ident, entry):
        value = {key: entry[key] for key in ("id", "name", "relative_path", "size_bytes", "sha256", "kind")}
        value["run_id"] = ident
        return hmac.new(self.artifact_key, json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8"), hashlib.sha256).hexdigest()

    def _captured_artifacts(self, result, root, ident, prompt_sha256):
        """Validate the native controller's bounded capture, then seal downloads.

        The manifest SHA comes from evaluation.artifact, not from browser input.
        HMAC binds the private download registry to this run and immutable bytes.
        """
        root = Path(root).absolute()
        tasks = result.get("tasks") or []
        if not tasks:
            raise ValueError("missing custom task evidence")
        entries, total, seen = [], 0, set()
        for task in tasks:
            evaluation = task.get("evaluation", {})
            if evaluation.get("status") != "not_enabled" or evaluation.get("verifier_status") != "not_needed":
                raise ValueError("custom observation contract not satisfied")
            evidence = evaluation.get("artifact") or {}
            manifest_path = checked_path(root, Path(evidence["path"]).relative_to(root))
            if manifest_path.name != "manifest.json":
                raise ValueError("unexpected capture manifest name")
            if manifest_path.stat().st_size > MAX_ARTIFACT:
                raise ValueError("capture manifest too large")
            raw = manifest_path.read_bytes()
            if len(raw) > MAX_ARTIFACT or hashlib.sha256(raw).hexdigest() != evidence.get("sha256"):
                raise ValueError("capture manifest size or digest mismatch")
            manifest = json.loads(raw)
            if manifest.get("schema_version") != 1 or manifest.get("complete") is not True or manifest.get("evaluation") != "observation-only" or manifest.get("prompt_sha256") != prompt_sha256:
                raise ValueError("capture manifest identity mismatch")
            files = manifest.get("files")
            if not isinstance(files, list) or len(files) > 128:
                raise ValueError("invalid capture file count")
            for item in files:
                source_path = item["path"]
                if not isinstance(source_path, str) or not source_path or "\x00" in source_path or "\\" in source_path or Path(source_path).is_absolute() or any(p in {".", "..", ""} for p in source_path.split("/")):
                    raise ValueError("invalid captured relative path")
                if Path(item["local_path"]) != manifest_path.parent / "files" / source_path:
                    raise ValueError("capture local path does not match native files subtree")
                local = checked_path(root, Path(item["local_path"]).relative_to(root))
                relative = str(local.relative_to(root))
                size = item["size_bytes"]
                expected_sha = item["sha256"]
                if relative in seen or not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > MAX_CUSTOM_FILE or local.stat().st_size != size:
                    raise ValueError("capture size or duplicate path invalid")
                if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
                    raise ValueError("invalid capture digest")
                total += size
                if total > MAX_CUSTOM_TOTAL:
                    raise ValueError("capture exceeds 128 MiB total")
                digest = hashlib.sha256()
                with local.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() != expected_sha:
                    raise ValueError("captured file digest mismatch")
                seen.add(relative)
                if local.suffix.lower() not in CUSTOM_OUTPUT_SUFFIXES:
                    continue
                entry = {"id": hashlib.sha256(("custom:" + relative).encode()).hexdigest()[:20], "name": source_path,
                         "relative_path": relative, "size_bytes": size, "sha256": expected_sha, "kind": "custom-output"}
                entry["signature"] = self._artifact_signature(ident, entry)
                entries.append(entry)
        return entries

    def native_root(self, job):
        """Resolve only server-owned evidence, never a browser-supplied path."""
        def directory(path):
            path = Path(path).absolute()
            checked_path(self.runs_root, path.relative_to(self.runs_root) / ".root-check", must_exist=False)
            return path if path.is_dir() else None

        try:
            if job.get("result_path"):
                result = Path(job["result_path"]).absolute()
                checked_path(self.runs_root, result.relative_to(self.runs_root))
                root = directory(result.parent)
                if root and job.get("native_run_id") and root.name != job["native_run_id"]:
                    return None
                return root
            if not job.get("output_dir"):
                return None
            parent = directory(job["output_dir"])
            if parent is None:
                return None
            candidates = []
            with os.scandir(parent) as entries:
                for count, entry in enumerate(entries):
                    if count >= 128:
                        return None
                    if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
                        continue
                    root = directory(entry.path)
                    if root is not None and any((root / name).exists() and not (root / name).is_symlink()
                                                for name in ("performance", "run-result.json", "cloud-profile.json")):
                        candidates.append(root)
            if len(candidates) != 1:
                return None
            root = candidates[0]
            return root if not job.get("native_run_id") or root.name == job["native_run_id"] else None
        except (APIError, OSError, ValueError, TypeError):
            return None

    def report(self, ident):
        with self.mutex:
            job = copy.deepcopy(self.get_job(ident))
        if job.get("status") not in TERMINAL:
            raise APIError(409, "运行尚未结束；请查看实时进展，完成后再打开性能报告")
        root = self.native_root(job)
        if root is None:
            raise APIError(404, "本次运行没有可用的原生性能证据；启动前失败的任务不会产生工具耗时")
        try:
            st = (root / "run-result.json").stat()
            key = (ident, str(root), st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            raise APIError(404, "原生运行结果尚不可用")
        # Independent from the lifecycle lock: a report must not delay cancel
        # or status requests. Final evidence is cached briefly and bounded.
        with self.report_lock:
            cached = self.report_cache.get(key)
            if cached and time.monotonic() - cached[0] < 30:
                self.report_cache.move_to_end(key)
                return cached[1]
            value = self.redactor.object(build_report(root, job))
            self.report_cache[key] = (time.monotonic(), value)
            self.report_cache.move_to_end(key)
            while len(self.report_cache) > 4:
                self.report_cache.popitem(last=False)
            return value

    def public_job(self, job, include_progress=False):
        allowed = {"id", "name", "profile_id", "provider", "workload", "harness", "mode", "status", "created_at", "updated_at", "started_at", "finished_at", "duration_seconds", "native_run_id", "checks", "score", "task_count", "tasks", "cancel_requested", "assume_network_isolation", "adapter_restored", "exit_code", "error", "source", "custom_prompt", "task_name", "prompt_summary", "prompt_sha256", "template_id", "verification_type", "quality_status", "execution_completed"}
        allowed.update({"replay_source_run_id", "replay_tape_sha256", "replay_policy", "replay_timing", "replay_profile_sha256", "replay_versions_sha256"})
        public = {key: value for key, value in job.items() if key in allowed}
        public["replay"] = self._replay_hint(job)
        public["artifacts"] = [{"id": a["id"], "name": a["name"], "size_bytes": a["size_bytes"], "url": "api/runs/%s/artifacts/%s" % (job["id"], a["id"])} for a in job.get("artifacts", [])]
        public["can_cancel"] = job.get("status") in {"preparing", "running"} and job["id"] in self.jobs
        if include_progress:
            public["progress"] = self.progress_reader.snapshot(self.native_root(job), job)
        return self.redactor.object(public)

    def _refresh_history(self):
        if time.monotonic() - self.history_at < 15:
            return
        owned_outputs = {j.get("output_dir") for j in self.jobs.values()}
        found = {}
        count = 0
        for path in safe_walk(self.runs_root, 8):
            if path.name != "run-result.json" or "evaluation" in path.relative_to(self.runs_root).parts or any(str(path).startswith(o + "/") for o in owned_outputs if o):
                continue
            count += 1
            if count > 500:
                break
            try:
                result = read_json(path)
                summary = summarize_result(result)
                ident = "history-" + hashlib.sha256(str(path.relative_to(self.runs_root)).encode()).hexdigest()[:20]
                state = "succeeded" if summary["successful"] else "failed"
                if summary["checks"]["cleanup"] != "succeeded":
                    state = "needs_attention"
                metadata = self.catalog.get("history_metadata", {}).get(result.get("run_id"), {})
                metadata = metadata if isinstance(metadata, dict) else {}
                context = {key: metadata[key] for key in HISTORY_METADATA_FIELDS if isinstance(metadata.get(key), str)}
                # Native evidence wins when it provides these descriptive fields;
                # catalog annotations can never replace status, checks or score.
                context.update({key: result[key] for key in HISTORY_METADATA_FIELDS if isinstance(result.get(key), str)})
                found[ident] = {**context, **summary, "id": ident, "source": "imported", "status": state, "created_at": summary["started_at"],
                                "result_path": str(path), "artifacts": self._artifacts(path.parent)}
            except (OSError, ValueError, TypeError, KeyError):
                continue
        self.history, self.history_at = found, time.monotonic()

    def state(self):
        with self.mutex:
            self._refresh_history()
            tapes = list(self.catalog.get("tapes", []))
            for job in self.jobs.values():
                tapes.extend(job.get("tapes", []))
            environment = {k: v for k, v in self.catalog.get("environment", {}).items() if k in ENV_FIELDS}
            environment.update(max_concurrent_runs=1, shutting_down=self.shutting_down)
            active = self.active()
            runs = sorted([self.public_job(j, include_progress=bool(active and j["id"] == active["id"])) for j in list(self.jobs.values()) + list(self.history.values())], key=lambda j: j.get("created_at") or "", reverse=True)
            return self.redactor.object({"environment": environment,
                "profiles": [{k: v for k, v in p.items() if k in PROFILE_FIELDS} for p in self.catalog["profiles"]],
                "prompt_templates": [{k: v for k, v in t.items() if k in PROMPT_TEMPLATE_FIELDS} for t in self.catalog.get("prompt_templates", [])],
                "runs": runs[:500], "tapes": [{k: v for k, v in t.items() if k in TAPE_FIELDS} for t in tapes],
                "active_run_id": active["id"] if active else None})

    def get_job(self, ident):
        if not IDENTIFIER.fullmatch(ident):
            raise APIError(400, "非法运行 ID")
        with self.mutex:
            self._refresh_history()
            job = self.jobs.get(ident) or self.history.get(ident)
            if not job:
                raise APIError(404, "运行不存在")
            return job

    def cancel(self, ident):
        with self.mutex:
            job = self.get_job(ident)
            if ident not in self.jobs or job.get("status") not in {"preparing", "running", "canceling"}:
                raise APIError(409, "该运行不可取消；清理或未知状态需等待或人工核实")
            if not job.get("cancel_requested"):
                job.update(cancel_requested=True, status="canceling")
                self._save(job)
                process = self.children.get(ident)
                if process is not None and process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass
            return self.public_job(job)

    def log(self, ident, offset):
        job = self.get_job(ident)
        if offset < 0:
            raise APIError(400, "日志 offset 必须非负")
        if ident not in self.jobs:
            message = "历史导入仅提供验收结果与证据文件。"
            size = len(message.encode("utf-8"))
            return {"text": message if offset == 0 else "", "next_offset": size, "complete": True, "size_bytes": size}
        path = self.jobs_dir / ident / "console.log"
        if not path.exists():
            return {"text": "", "next_offset": 0, "complete": job["status"] in TERMINAL}
        checked_path(self.jobs_dir, path.relative_to(self.jobs_dir))
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            offset = min(offset, size)
            # Re-read a prefix to protect secret strings crossing HTTP chunks.
            start = max(0, offset - self.redactor.overlap)
            handle.seek(start)
            content = handle.read(MAX_LOG_READ + offset-start)
        text = content.decode("utf-8", "replace")
        safe = self.redactor.text(text)
        # Persisted log is already redacted; prefix overlap is normally zero.
        if start != offset:
            safe = self.redactor.text(content[offset-start:].decode("utf-8", "replace"))
        return {"text": safe, "next_offset": start + len(content), "complete": job["status"] in TERMINAL | {"needs_attention"} and start + len(content) >= size, "size_bytes": size}

    def artifact(self, ident, artifact_id):
        job = self.get_job(ident)
        artifact = next((a for a in job.get("artifacts", []) if a["id"] == artifact_id), None)
        if not artifact or not job.get("result_path"):
            raise APIError(404, "证据文件不存在")
        root = Path(job["result_path"]).parent
        # Verify both run-root boundary and artifact-relative boundary anew.
        checked_path(self.runs_root, root.relative_to(self.runs_root) / artifact["relative_path"])
        path = checked_path(root, artifact["relative_path"])
        if artifact.get("kind") == "custom-output":
            if not hmac.compare_digest(self._artifact_signature(ident, artifact), artifact.get("signature", "")):
                raise APIError(403, "自定义产物登记签名不匹配")
            if path.suffix.lower() not in CUSTOM_OUTPUT_SUFFIXES or path.stat().st_size != artifact["size_bytes"] or path.stat().st_size > MAX_CUSTOM_FILE:
                raise APIError(403, "自定义产物大小或类型不匹配")
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != artifact["sha256"]:
                raise APIError(409, "产物内容已改变，下载已阻止")
            # This is the exact bounded native output, including PPTX/PDF bytes.
            # Never decode or redact generated binary files as if they were logs.
            return Path(artifact["name"]).name, content
        if path.name not in ARTIFACT_NAMES or path.stat().st_size > MAX_ARTIFACT:
            raise APIError(403, "该文件不允许通过控制台下载")
        if path.suffix == ".json":
            content = json.dumps(self.redactor.object(read_json(path)), ensure_ascii=False, indent=2)
        else:
            content = self.redactor.text(path.read_text(encoding="utf-8", errors="replace"))
        return path.name, content.encode("utf-8")

    def shutdown(self, timeout=360):
        with self.mutex:
            self.shutting_down = True
            for ident, job in list(self.jobs.items()):
                if job.get("status") in {"preparing", "running"}:
                    self.cancel(ident)
        deadline = time.monotonic() + timeout
        for thread in list(self.threads.values()):
            thread.join(max(0, deadline - time.monotonic()))
        with self.mutex:
            for ident, thread in self.threads.items():
                if thread.is_alive():
                    self.jobs[ident].update(status="needs_attention", error="服务退出等待超时：未强制杀死任务，需管理员核实清理。")
                    self._save(self.jobs[ident])


class ConsoleHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Request URLs can contain credentials accidentally; do not access-log.
        pass

    @property
    def engine(self):
        return self.server.engine

    def send(self, status, data, content_type="application/json; charset=utf-8", extra=None):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def route(self):
        parsed = urllib.parse.urlsplit(self.path)
        decoded = urllib.parse.unquote(parsed.path)
        if "\x00" in decoded or "\\" in decoded or any(p in {"..", "."} for p in decoded.split("/")):
            raise APIError(400, "非法路径")
        return decoded, urllib.parse.parse_qs(parsed.query)

    def do_GET(self):
        try:
            path, query = self.route()
            if path == "/api/health":
                return self.send(200, {"ok": True})
            if path == "/api/state":
                return self.send(200, self.engine.state())
            parts = path.strip("/").split("/")
            if len(parts) >= 3 and parts[:2] == ["api", "runs"]:
                ident = parts[2]
                if len(parts) == 3:
                    return self.send(200, {"run": self.engine.public_job(self.engine.get_job(ident), include_progress=True)})
                if len(parts) == 4 and parts[3] == "replay":
                    if len(query.get("policy", [])) > 1:
                        raise APIError(400, "回放策略只能指定一次")
                    return self.send(200, {"replay": self.engine.replay_options(ident, query.get("policy", ["workload"])[0])})
                if len(parts) == 4 and parts[3] == "report":
                    report = self.engine.report(ident)
                    if query.get("download") == ["1"]:
                        data = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")
                        return self.send(200, data, "application/json; charset=utf-8", {"Content-Disposition": 'attachment; filename="' + ident + '-performance.json"'})
                    return self.send(200, {"report": report})
                if len(parts) == 4 and parts[3] == "log":
                    try:
                        offset = int(query.get("offset", ["0"])[0])
                    except ValueError:
                        raise APIError(400, "非法日志 offset")
                    return self.send(200, self.engine.log(ident, offset))
                if len(parts) == 5 and parts[3] == "artifacts":
                    name, content = self.engine.artifact(ident, parts[4])
                    return self.send(200, content, "application/octet-stream", {"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name)})
                raise APIError(404, "接口不存在")
            if path.startswith("/api/"):
                raise APIError(404, "接口不存在")
            if self.server.web_root is None:
                raise APIError(404, "执行服务仅提供 API")
            static = static_path(self.server.web_root, "index.html" if path == "/" else path.lstrip("/"))
            if static.stat().st_size > 4 * 1024 * 1024:
                raise APIError(413, "文件过大")
            return self.send(200, static.read_bytes(), mimetypes.guess_type(static.name)[0] or "application/octet-stream")
        except APIError as exc:
            self.send(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.send(500, {"error": "服务器处理失败，请联系管理员检查运行状态"})

    def _payload(self):
        if self.headers.get("X-Aries-Console") != "1":
            raise APIError(403, "缺少控制台请求标记")
        if self.headers.get_content_type() != "application/json":
            raise APIError(415, "请求必须使用 application/json")
        origin = self.headers.get("Origin")
        if not origin or origin != self.server.public_origin:
            raise APIError(403, "请求来源不匹配")
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise APIError(403, "不接受跨站请求")
        if self.headers.get("Transfer-Encoding"):
            raise APIError(400, "不支持分块请求体")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise APIError(400, "非法请求长度")
        if length < 1 or length > MAX_JSON:
            raise APIError(413, "请求体为空或超过 16 KiB")
        self.connection.settimeout(10)
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise APIError(400, "不完整请求体")
            return json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise APIError(400, "无效 JSON")

    def do_POST(self):
        try:
            path, _ = self.route()
            payload = self._payload()
            if path == "/api/runs":
                return self.send(202, {"run": self.engine.start(payload)})
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "replay":
                return self.send(202, {"run": self.engine.replay(parts[2], payload)})
            if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "cancel":
                if payload != {}:
                    raise APIError(400, "取消请求体必须为空对象")
                return self.send(202, {"run": self.engine.cancel(parts[2])})
            raise APIError(404, "接口不存在")
        except APIError as exc:
            self.close_connection = True  # unread rejected bodies must not become a second request
            self.send(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.close_connection = True
            self.send(500, {"error": "启动处理失败，请先检查当前运行状态"})


def make_server(engine, web_root, origin, port=8088):
    if urllib.parse.urlsplit(origin).scheme not in {"http", "https"}:
        raise ValueError("ARIES_CONSOLE_PUBLIC_ORIGIN must be an absolute http(s) origin")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), ConsoleHandler)
    server.engine, server.web_root, server.public_origin = engine, Path(web_root) if web_root is not None else None, origin.rstrip("/")
    return server


def main():
    os.umask(0o077)
    engine = Engine(os.environ.get("ARIES_CONSOLE_CATALOG", "/console/catalog.json"), os.environ.get("ARIES_CONSOLE_RUNS_ROOT", "/app/runs"),
                    state_dir=os.environ.get("ARIES_CONSOLE_STATE_DIR"), cli=os.environ.get("ARIES_CONSOLE_BIN", "/console/bin/aries"),
                    helper=os.environ.get("ARIES_CONSOLE_HELPER", "/console/adapter_control.py"))
    web_root = None if os.environ.get("ARIES_CONSOLE_API_ONLY") == "1" else os.environ.get("ARIES_CONSOLE_WEB", "/console/web")
    server = make_server(engine, web_root, os.environ["ARIES_CONSOLE_PUBLIC_ORIGIN"], int(os.environ.get("ARIES_CONSOLE_PORT", "8088")))
    stopping = threading.Event()

    def stop(signum, frame):
        if stopping.is_set():
            return
        stopping.set()
        def finish():
            server.shutdown()
            engine.shutdown(360)
        threading.Thread(target=finish, daemon=False).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
