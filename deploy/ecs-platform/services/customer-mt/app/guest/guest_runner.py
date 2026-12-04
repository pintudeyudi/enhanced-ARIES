#!/usr/bin/env python3
"""CASE-NPM-001, stdlib-only guest worker. No cloud APIs or global tool installs.

Upload this file plus fixture/ into /tmp/aries-mt-npm-<run_id> and execute it.
stdout is bounded NDJSON; all measurement data is also checkpointed to result.json.
Only the worker's uniquely owned work-* directory is removed on exit.
"""
import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import posixpath
import re
import selectors
import shlex
import shutil
import signal
import ssl
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid

SCHEMA = "mt-npm-console-v1"
REGISTRIES = {"official": "https://registry.npmjs.org/", "npmmirror": "https://registry.npmmirror.com/"}
PACKAGE_SHA = "cd7162bf8fc0b52c48269a70d583a75121c8a8f1d706953e304ae7062b827f6a"
LOCK_SHA = "5526dadc6601e0d970989311df717010ec8ace576f8902c8a8918ad77b758f30"
DEPS = ("express", "lodash", "typescript", "commander", "dayjs", "axios", "eslint", "prettier", "vite")
MAX_LOG_BYTES = 256 * 1024  # stdout+stderr across the entire invocation
MAX_LOG_CHUNK = 4096
MIN_FREE_BYTES = 512 * 1024 * 1024
NODE_VERSION = "v22.15.0"
NODE_DISTS = {
    "x86_64": ("x64", "dafe2e8f82cb97de1bd10db9e2ec4c07bbf53389b0799b1e095a918951e78fd4"),
    "aarch64": ("arm64", "d68adf72c531f1118bee75b20ffbc5911accfda5e73454a798625464b40a4adf"),
}
MAX_NODE_DOWNLOAD = 80 * 1024 * 1024
MAX_NODE_EXTRACTED = 500 * 1024 * 1024


class Cancelled(Exception):
    pass


class BudgetExceeded(Exception):
    pass


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def plain_path(path):
    """Reject symlinks in every existing path component; never resolve through one."""
    path = Path(os.path.abspath(str(path)))
    for component in (path,) + tuple(path.parents):
        if component.is_symlink():
            raise ValueError("symlink path refused: " + str(component))
    return path


def atomic_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write("\n")
    os.replace(str(tmp), str(path))


def redact(text):
    # npm output must not accidentally disclose registry credentials inherited in URLs.
    text = re.sub(r"(https?://)[^\s/@]+(?::[^\s/@]*)?@", r"\1[redacted]@", str(text))
    return re.sub(r"(?i)((?:_authToken|authorization|password|token)\s*[=:]\s*)\S+", r"\1[redacted]", text)


def tree_size(path, check=lambda: None):
    files = logical = symlinks = 0
    path = Path(path)
    if not path.exists():
        return {"files": 0, "logical_bytes": 0, "symlinks": 0}
    if path.is_symlink():
        raise ValueError("tree root is a symlink")
    for root, dirs, names in os.walk(str(path), followlinks=False):
        check()
        kept = []
        for name in dirs:
            p = Path(root) / name
            if p.is_symlink():
                symlinks += 1
            else:
                kept.append(name)
        dirs[:] = kept
        for name in names:
            p = Path(root) / name
            if p.is_symlink():
                symlinks += 1
            elif p.is_file():
                files += 1
                logical += p.stat().st_size
    return {"files": files, "logical_bytes": logical, "symlinks": symlinks}


def stats(records):
    passed = [r["wall_ms"] for r in records if r["status"] == "passed"]
    return {"attempted": len(records), "successful": len(passed),
            "failed": sum(r["status"] == "failed" for r in records),
            "success_rate": len(passed) / len(records) if records else None,
            "mean_wall_ms": statistics.mean(passed) if passed else None,
            "median_wall_ms": statistics.median(passed) if passed else None,
            "min_wall_ms": min(passed) if passed else None,
            "max_wall_ms": max(passed) if passed else None,
            "p95_wall_ms": sorted(passed)[math.ceil(.95 * len(passed)) - 1] if passed else None,
            "population": "successful installs only; failures retained in rounds",
            "percentile_method": "nearest-rank; n<=10 is not a stable tail estimate"}


def safe_extract_node(archive, destination, root_name, check):
    """Extract ordinary files/dirs and tree-contained Node npm/npx relative symlinks."""
    destination = plain_path(destination)
    destination.mkdir(mode=0o700)
    deferred_links, names = [], set()
    total = count = 0
    with tarfile.open(str(archive), "r:xz") as bundle:
        for entry in bundle:
            check()
            count += 1
            name = entry.name.rstrip("/")
            parts = Path(name).parts
            if count > 40000 or not parts or parts[0] != root_name or name.startswith("/") or ".." in parts:
                raise ValueError("unsafe Node archive member")
            if name in names:
                raise ValueError("duplicate Node archive member")
            names.add(name)
            target = destination / name
            plain_path(target.parent)
            if entry.isdir():
                target.mkdir(mode=entry.mode & 0o755, parents=True, exist_ok=True)
            elif entry.isfile():
                total += entry.size
                if entry.size < 0 or total > MAX_NODE_EXTRACTED:
                    raise ValueError("Node archive extracted-size limit exceeded")
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(str(target), flags, entry.mode & 0o755)
                with os.fdopen(fd, "wb") as output, bundle.extractfile(entry) as source:
                    written = 0
                    while True:
                        check()
                        chunk = source.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > entry.size:
                            raise ValueError("Node archive member size mismatch")
                        output.write(chunk)
                if written != entry.size:
                    raise ValueError("truncated Node archive member")
            elif entry.issym() or entry.islnk():
                if not entry.linkname or entry.linkname.startswith("/"):
                    raise ValueError("absolute Node archive link refused")
                normalized = posixpath.normpath(posixpath.join(posixpath.dirname(name), entry.linkname)) if entry.issym() else posixpath.normpath(entry.linkname)
                if normalized != root_name and not normalized.startswith(root_name + "/"):
                    raise ValueError("escaping Node archive link refused")
                deferred_links.append((entry, target, destination / normalized))
            else:
                raise ValueError("special Node archive entry refused")
    # Install links only after all regular files, preventing write-through-symlink attacks.
    for entry, target, normalized in deferred_links:
        check()
        plain_path(target.parent)
        if target.exists() or target.is_symlink():
            raise ValueError("Node archive link collision")
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if entry.issym():
            target.symlink_to(entry.linkname)
        else:
            plain_path(normalized)
            if not normalized.is_file():
                raise ValueError("invalid Node archive hardlink target")
            os.link(str(normalized), str(target))
    root = destination / root_name
    # Symlink chains may never lead outside the private extracted tree.
    for _, target, _ in deferred_links:
        resolved = target.resolve(strict=True)
        if root != resolved and root not in resolved.parents:
            raise ValueError("Node archive link chain escapes runtime")
    return {"members": count, "regular_file_bytes": total, "root": str(root)}


class Runner:
    def __init__(self, args):
        self.args = args
        self.started = time.monotonic()
        self.deadline = self.started + args.overall_timeout_seconds
        self.active = None
        self.work = None
        self.owner_token = uuid.uuid4().hex
        self.log_bytes = 0
        self.log_truncated = False
        self.log_events = 0
        self.log_handle = None
        self.owns_workspace_lock = False
        self.unconfirmed_processes = set()
        self.workspace = Path(args.workspace_root or ("/tmp/aries-mt-npm-" + args.run_id))
        self.cancel_file = self.workspace / "cancel.request"
        self.result_path = self.workspace / "result.json"
        self.result = {"schema": SCHEMA, "case_id": "CASE-NPM-001", "run_id": args.run_id,
                       "status": "running", "started_at": self.timestamp(), "rounds": [],
                       "parameters": {k: v for k, v in vars(args).items() if k != "fixture_dir"},
                       "registry": REGISTRIES[args.registry], "environment": {},
                       "fixture": {"package_sha256": PACKAGE_SHA, "lock_sha256": LOCK_SHA},
                       "download_bytes": None,
                       "download_bytes_note": "Not instrumented: cache/filesystem bytes are not HTTP transfer bytes.",
                       "reference_target_ms": 3000,
                       "reference_target_note": "Customer performance goal, not an automatic pass/fail threshold.",
                       "timeout_policy_source": "Explicit runner safety parameters; not customer acceptance requirements.",
                       "timing_scope": "wall_ms measures only npm subprocess; removal, stats, validation and preflight excluded.",
                       "cleanup": {"status": "pending"}}

    @staticmethod
    def timestamp():
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def emit(self, event, **payload):
        row = {"schema": SCHEMA, "event": event, "run_id": self.args.run_id,
               "ts": self.timestamp(), **payload}
        try:
            print(json.dumps(row, ensure_ascii=False, allow_nan=False), flush=True)
        except BrokenPipeError:
            raise Cancelled("event output disconnected")

    def checkpoint(self):
        self.result["updated_at"] = self.timestamp()
        if self.owns_workspace_lock:
            atomic_json(self.result_path, self.result)

    def check(self):
        if time.monotonic() >= self.deadline:
            raise BudgetExceeded("overall timeout reached")
        if self.cancel_file.is_symlink():
            raise Cancelled("invalid symlink cancellation marker")
        if self.cancel_file.exists():
            with self.cancel_file.open() as stream:
                if stream.read(200).strip() == self.args.run_id:
                    raise Cancelled("cancellation requested by controller")

    def workspace_setup(self):
        expected = Path("/tmp") / ("aries-mt-npm-" + self.args.run_id)
        if self.workspace != expected:
            raise ValueError("workspace-root must equal " + str(expected))
        # /tmp is commonly a system symlink on macOS; guest hosts are Linux.
        if not self.workspace.exists():
            self.workspace.mkdir(mode=0o700)
        self.workspace = plain_path(self.workspace)
        if not self.workspace.is_dir() or self.workspace.stat().st_uid != os.geteuid():
            raise ValueError("workspace must be a directory owned by the worker UID")
        if self.result_path.exists() or self.result_path.is_symlink():
            raise ValueError("run ID already used; use a new run ID")
        lock = self.workspace / ".running"
        fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(self.owner_token)
        self.owns_workspace_lock = True
        self.work = Path(tempfile.mkdtemp(prefix="work-", dir=str(self.workspace)))
        (self.work / ".owner").write_text(self.owner_token)
        self.log_handle = (self.work / "npm-output.log").open("w")
        self.result.update(workspace_root=str(self.workspace), work_root=str(self.work),
                           cancel_file=str(self.cancel_file), result_path=str(self.result_path))
        self.checkpoint()

    def clean_env(self):
        home = self.work / "home"
        home.mkdir(exist_ok=True)
        user_config, global_config = self.work / "user.npmrc", self.work / "global.npmrc"
        user_config.write_text("")
        global_config.write_text("")
        # Intentionally exclude cloud credentials, user npm config, NODE_OPTIONS and proxy credentials.
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
               "HOME": str(home), "TMPDIR": str(self.work / "tmp"), "LANG": "C.UTF-8", "CI": "true",
               "npm_config_userconfig": str(user_config), "npm_config_globalconfig": str(global_config),
               "npm_config_prefix": str(self.work / "npm-prefix"), "npm_config_update_notifier": "false",
               "npm_config_progress": "false", "npm_config_color": "false"}
        Path(env["TMPDIR"]).mkdir(exist_ok=True)
        return env

    def stop_process(self, proc):
        # All npm children inherit a newly created session, so only this owned process group is signalled.
        if proc is None:
            return True
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        # A child may survive after the npm parent has exited; never leave that group running.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        confirmed = proc.poll() is not None
        if not confirmed:
            self.unconfirmed_processes.add(proc.pid)
        else:
            self.unconfirmed_processes.discard(proc.pid)
        return confirmed

    def log(self, label, channel, data):
        if self.log_bytes >= MAX_LOG_BYTES or self.log_events >= 1024:
            if not self.log_truncated:
                self.log_truncated = True
                self.emit("progress", phase="log", label=label, truncated=True,
                          message="Live/raw npm output capped at 256 KiB or 1024 chunks for this run.")
            return
        allowed = min(len(data), MAX_LOG_CHUNK, MAX_LOG_BYTES - self.log_bytes)
        text = redact(data[:allowed].decode("utf-8", errors="replace"))
        self.log_bytes += allowed
        self.log_events += 1
        if self.log_handle:
            self.log_handle.write("[%s %s] %s" % (label, channel, text))
            self.log_handle.flush()
        self.emit("progress", phase="log", label=label, stream=channel, text=text)

    def command(self, argv, cwd, env, timeout, label, stream=True):
        self.check()
        begin = time.monotonic()
        deadline = min(begin + timeout, self.deadline)
        proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        self.active = proc
        selector = selectors.DefaultSelector()
        captured = {"stdout": bytearray(), "stderr": bytearray()}
        for channel, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ, channel)
        timed_out = False
        interrupted = None
        last_tick = begin
        try:
            while selector.get_map() or proc.poll() is None:
                self.check()
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    self.stop_process(proc)
                    break
                for key, _ in selector.select(timeout=min(.25, max(.001, deadline - now))):
                    chunk = os.read(key.fileobj.fileno(), MAX_LOG_CHUNK)
                    if chunk:
                        channel = key.data
                        if channel == "stderr":
                            captured[channel].extend(chunk)
                            del captured[channel][:-4096]  # npm usually reports the final error at the end.
                        else:
                            room = 4096 - len(captured[channel])
                            if room > 0:
                                captured[channel].extend(chunk[:room])
                        if stream:
                            self.log(label, channel, chunk)
                    else:
                        selector.unregister(key.fileobj)
                if stream and now - last_tick >= 2:
                    self.emit("progress", phase="install", label=label,
                              elapsed_ms=round((now - begin) * 1000, 3),
                              remaining_budget_seconds=max(0, round(self.deadline - now, 2)))
                    last_tick = now
        except (Cancelled, BudgetExceeded) as exc:
            interrupted = exc
            self.stop_process(proc)
        finally:
            # Normal npm must not leave daemon children holding pipes or writing after measurement.
            self.stop_process(proc)
            selector.close()
            for pipe in (proc.stdout, proc.stderr):
                pipe.close()
            self.active = None
        elapsed = (time.monotonic() - begin) * 1000
        receipt = {"command": argv, "command_display": shlex.join(argv), "cwd": str(cwd),
                   "exit_code": proc.returncode, "timed_out": timed_out, "wall_ms": round(elapsed, 3),
                   "process_exit_confirmed": proc.poll() is not None,
                   "excerpt_scope": "stdout first 4096 bytes; stderr last 4096 bytes",
                   "stdout_excerpt": redact(captured["stdout"].decode(errors="replace")),
                   "stderr_excerpt": redact(captured["stderr"].decode(errors="replace"))}
        if interrupted:
            receipt.update(interrupted=True, interruption_type=type(interrupted).__name__)
            interrupted.receipt = receipt
            raise interrupted
        return receipt

    def load_fixture(self):
        source = plain_path(self.args.fixture_dir or (Path(__file__).parent / "fixture"))
        for name, expected in (("package.json", PACKAGE_SHA), ("package-lock.json", LOCK_SHA)):
            path = plain_path(source / name)
            if not path.is_file() or sha256(path) != expected:
                raise ValueError("fixed fixture SHA mismatch: " + name)
        package = json.loads((source / "package.json").read_text())
        lock = json.loads((source / "package-lock.json").read_text())
        if set(package["dependencies"]) != set(DEPS):
            raise ValueError("unexpected dependency fixture")
        expected = {dep: lock["packages"]["node_modules/" + dep]["version"] for dep in DEPS}
        self.result["fixture"].update(top_level_versions=expected, package_entries=len(lock["packages"]) - 1,
                                      manifest_note="Original manifest contains '*'; the supplied fixed lock freezes versions and integrity.")
        project = self.work / "project"
        project.mkdir()
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(source / name, project / name)
        return project, expected

    def registry_probe(self):
        self.check()
        begin = time.monotonic()
        url = REGISTRIES[self.args.registry]
        # No npm invocation/cache, no custom host, no credentials, TLS verification enabled.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, request, fp, code, msg, headers, newurl):
                return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                            urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        try:
            request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "aries-mt-preflight/1"})
            timeout = min(10, max(.1, self.deadline - time.monotonic()))
            with opener.open(request, timeout=timeout) as response:
                code = response.status
            return {"ok": True, "http_status": code, "url": url, "method": "HEAD",
                    "wall_ms": round((time.monotonic() - begin) * 1000, 3), "fills_npm_cache": False}
        except urllib.error.HTTPError as exc:
            # 405 means HEAD is unsupported, but HTTPS route is reachable. npm install can still proceed.
            return {"ok": exc.code == 405, "http_status": exc.code, "url": url, "method": "HEAD",
                    "wall_ms": round((time.monotonic() - begin) * 1000, 3), "fills_npm_cache": False,
                    "error": "registry returned HTTP " + str(exc.code)}
        except (OSError, urllib.error.URLError) as exc:
            return {"ok": False, "url": url, "method": "HEAD", "error": redact(str(exc))[:500],
                    "wall_ms": round((time.monotonic() - begin) * 1000, 3), "fills_npm_cache": False}

    def prepare_node(self, env):
        self.check()
        architecture = platform.machine().lower()
        architecture = {"amd64": "x86_64", "arm64": "aarch64"}.get(architecture, architecture)
        if platform.system() != "Linux" or architecture not in NODE_DISTS:
            raise ValueError("no verified pinned Node distribution for " + platform.system() + "/" + architecture)
        dist_arch, digest = NODE_DISTS[architecture]
        root_name = "node-" + NODE_VERSION + "-linux-" + dist_arch
        url = "https://nodejs.org/dist/" + NODE_VERSION + "/" + root_name + ".tar.xz"
        receipt = {"status": "running", "source_url": url, "sha256_expected": digest,
                   "version": NODE_VERSION, "architecture": architecture, "scope": "private work/runtime",
                   "included_in_npm_wall_ms": False}
        self.result["node_preparation"] = receipt
        self.emit("progress", phase="runtime-preparation", runtime=receipt)
        self.checkpoint()
        begin = time.monotonic()
        archive = self.work / "node.tar.xz"
        downloaded = 0
        hasher = hashlib.sha256()
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, request, fp, code, msg, headers, newurl):
                return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                            urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        try:
            self.check()
            request = urllib.request.Request(url, headers={"User-Agent": "aries-mt-runtime/1"})
            timeout = min(10, max(.1, self.deadline - time.monotonic()))
            with opener.open(request, timeout=timeout) as response, archive.open("xb") as output:
                length = response.headers.get("Content-Length")
                if length and int(length) > MAX_NODE_DOWNLOAD:
                    raise ValueError("pinned Node download exceeds 80 MiB")
                last_progress = begin
                while True:
                    self.check()
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_NODE_DOWNLOAD:
                        raise ValueError("pinned Node download exceeds 80 MiB")
                    hasher.update(chunk)
                    output.write(chunk)
                    now = time.monotonic()
                    if now - last_progress >= 2:
                        self.emit("progress", phase="runtime-download", downloaded_bytes=downloaded,
                                  elapsed_ms=round((now - begin) * 1000, 3))
                        last_progress = now
            receipt.update(download_bytes=downloaded, download_wall_ms=round((time.monotonic() - begin) * 1000, 3),
                           sha256_actual=hasher.hexdigest())
            if receipt["sha256_actual"] != digest:
                raise ValueError("pinned Node SHA256 mismatch; archive will not execute")
            extract_begin = time.monotonic()
            receipt["extraction"] = safe_extract_node(archive, self.work / "runtime", root_name, self.check)
            receipt["extract_wall_ms"] = round((time.monotonic() - extract_begin) * 1000, 3)
            bin_dir = Path(receipt["extraction"]["root"]) / "bin"
            plain_path(bin_dir / "node")
            if not (bin_dir / "node").is_file() or not (bin_dir / "npm").exists():
                raise ValueError("pinned Node bundle lacks node/npm")
            env["PATH"] = str(bin_dir) + ":" + env["PATH"]
            receipt.update(status="passed", total_wall_ms=round((time.monotonic() - begin) * 1000, 3))
            self.emit("progress", phase="runtime-prepared", runtime=receipt)
            self.checkpoint()
        except Exception as exc:
            receipt.update(status="failed", download_bytes=downloaded,
                           total_wall_ms=round((time.monotonic() - begin) * 1000, 3), error=redact(str(exc))[:500])
            self.checkpoint()
            raise

    def preflight(self, env):
        reasons, warnings = [], []
        node = shutil.which("node", path=env["PATH"])
        npm = shutil.which("npm", path=env["PATH"])
        environment = {"architecture": platform.machine(), "os": platform.system(),
                       "kernel": platform.release(), "node_path": node, "npm_path": npm,
                       "cpu_count_visible": os.cpu_count(), "disk_free_bytes": shutil.disk_usage(self.work).free}
        observed = {"amd64": "x86_64", "arm64": "aarch64"}.get(environment["architecture"].lower(), environment["architecture"].lower())
        environment["architecture_normalized"] = observed
        environment["expected_architecture"] = self.args.expected_arch
        if self.args.expected_arch and observed != self.args.expected_arch:
            self.result["environment"] = environment
            self.result["preflight"] = {"ready": False, "blocking_reasons": ["guest_architecture_mismatch"],
                                        "warnings": [], "expected_architecture": self.args.expected_arch,
                                        "observed_architecture": observed}
            self.checkpoint()
            self.emit("preflight", **self.result["preflight"], environment=environment,
                      fixture=self.result["fixture"], workspace_root=str(self.workspace), work_root=str(self.work),
                      cancel_file=str(self.cancel_file), result_path=str(self.result_path))
            return npm, False
        for name, executable in (("node", node), ("npm", npm)):
            if not executable:
                reasons.append(name + "_missing")
                continue
            receipt = self.command([executable, "--version"], self.work, env, 10, name + "-version", stream=False)
            if receipt["exit_code"] != 0 or receipt["timed_out"]:
                reasons.append(name + "_version_probe_failed")
            environment[name + "_version"] = receipt["stdout_excerpt"].strip()[:100]
        if self.args.prepare_node and (environment.get("node_version") != NODE_VERSION or not npm or reasons):
            environment["original_tools"] = {name: environment.get(name) for name in
                                              ("node_path", "npm_path", "node_version", "npm_version")}
            self.prepare_node(env)
            node = shutil.which("node", path=env["PATH"])
            npm = shutil.which("npm", path=env["PATH"])
            reasons = []
            environment.update(node_path=node, npm_path=npm)
            for name, executable in (("node", node), ("npm", npm)):
                receipt = self.command([executable, "--version"], self.work, env, 10, name + "-prepared-version", stream=False)
                environment[name + "_version"] = receipt["stdout_excerpt"].strip()[:100]
                expected_version = NODE_VERSION if name == "node" else "10.9.2"
                if receipt["exit_code"] != 0 or receipt["timed_out"] or environment[name + "_version"] != expected_version:
                    reasons.append(name + "_pinned_runtime_verification_failed")
        match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", environment.get("node_version", ""))
        if node and (not match or tuple(map(int, match.groups())) < (22, 15, 0)):
            reasons.append("node_22_15_or_newer_required_by_fixed_fixture")
        if environment.get("node_version") != "v22.15.0" or environment.get("npm_version") != "10.9.2":
            warnings.append("Tool versions differ from original MT baseline Node v22.15.0/npm 10.9.2; compare with this difference visible.")
        if environment["disk_free_bytes"] < MIN_FREE_BYTES:
            reasons.append("less_than_512MiB_disk_free")
        environment["registry_probe"] = self.registry_probe()
        if not environment["registry_probe"]["ok"]:
            reasons.append("registry_preflight_failed")
        self.result["environment"] = environment
        self.result["preflight"] = {"ready": not reasons, "blocking_reasons": reasons, "warnings": warnings}
        self.checkpoint()
        self.emit("preflight", **self.result["preflight"], environment=environment,
                  fixture=self.result["fixture"], workspace_root=str(self.workspace), work_root=str(self.work),
                  cancel_file=str(self.cancel_file), result_path=str(self.result_path))
        return npm, not reasons

    def assert_fixture(self, project):
        return all(not (project / name).is_symlink() and (project / name).is_file()
                   and sha256(project / name) == expected
                   for name, expected in (("package.json", PACKAGE_SHA), ("package-lock.json", LOCK_SHA)))

    def remove_modules(self, project):
        if project.parent != self.work or plain_path(project) != project:
            raise ValueError("unowned project")
        modules = project / "node_modules"
        if modules.is_symlink():
            modules.unlink()  # Do not follow an install-created symlink.
        elif modules.exists():
            shutil.rmtree(modules)
        if modules.exists() or modules.is_symlink():
            raise ValueError("node_modules removal failed")

    def installed(self, project, expected):
        versions = {}
        for dep in DEPS:
            path = project / "node_modules" / dep / "package.json"
            try:
                plain_path(path)
                versions[dep] = json.loads(path.read_text())["version"]
            except (ValueError, OSError, KeyError):
                continue
        count = 0
        root = project / "node_modules"
        if root.exists() and not root.is_symlink():
            for parent, dirs, files in os.walk(str(root), followlinks=False):
                self.check()
                dirs[:] = [d for d in dirs if not (Path(parent) / d).is_symlink()]
                # Count package root manifests, not arbitrary bundled fixture package.json files.
                pp = Path(parent)
                if "package.json" in files and (pp.parent.name == "node_modules" or
                   (pp.parent.name.startswith("@") and pp.parent.parent.name == "node_modules")):
                    count += 1
        return {"top_level_versions": versions, "versions_match": versions == expected, "installed_package_count": count}

    def one_install(self, npm, env, project, expected, cache, temperature, index, attempt):
        self.check()
        if not self.assert_fixture(project):
            raise ValueError("fixed package/lock was changed; no further installs allowed")
        self.remove_modules(project)
        before = tree_size(cache, self.check)
        if temperature in ("cold", "cache-preparation") and before["files"]:
            raise ValueError("fresh install requires an empty cache")
        label = "%s-%02d-attempt-%02d" % (temperature, index, attempt)
        command = [npm, "install", "--no-audit", "--no-fund", "--registry=" + REGISTRIES[self.args.registry],
                   "--cache=" + str(cache), "--fetch-timeout=" + str(self.args.fetch_timeout_ms),
                   "--fetch-retries=" + str(self.args.fetch_retries), "--loglevel=http"]
        record = {"label": label, "temperature": temperature, "round": index, "attempt": attempt,
                  "measured": temperature != "cache-preparation", "status": "running", "started_at": self.timestamp(),
                  "cache_condition": "empty" if temperature != "hot" else "retained-from-verified-successful-install",
                  "cache_path": str(cache), "cache_before": before, "node_modules_removed_before_timing": True,
                  "command": command, "command_display": shlex.join(command),
                  "timeout_seconds": self.args.attempt_timeout_seconds, "download_bytes": None}
        self.result["rounds"].append(record)
        self.checkpoint()
        self.emit("progress", phase="install-start", **record)
        try:
            receipt = self.command(command, project, env, self.args.attempt_timeout_seconds, label)
        except (Cancelled, BudgetExceeded) as exc:
            record.update(getattr(exc, "receipt", {}), status="cancelled" if isinstance(exc, Cancelled) else "timeout",
                          finished_at=self.timestamp())
            self.emit("round", round_result=record)
            self.checkpoint()
            raise
        # The excerpts are bounded but raw logs already stream separately; keep each round's stderr for diagnosis.
        record.update(receipt, finished_at=self.timestamp())
        validation = self.installed(project, expected)
        record.update(validation, fixture_unchanged=self.assert_fixture(project), cache_after=tree_size(cache, self.check),
                      node_modules=tree_size(project / "node_modules", self.check))
        passed = receipt["exit_code"] == 0 and not receipt["timed_out"] and record["fixture_unchanged"] and validation["versions_match"]
        record["status"] = "passed" if passed else "failed"
        record["reference_3s_met"] = passed and record["wall_ms"] <= 3000
        record["npm_error_codes"] = sorted(set(re.findall(r"npm (?:ERR!|error) (?:code|errno) ([A-Z0-9_]+)", record["stderr_excerpt"])))
        self.emit("round", round_result=record)
        self.checkpoint()
        if not record["fixture_unchanged"]:
            raise ValueError("fixed fixture mutated by npm; refusing further installs")
        return passed

    def run_installs(self, npm, env, project, expected):
        # Even hot-only starts from a private clean preparation; it never reads an unrelated user's cache.
        initial_temperature = "cache-preparation" if self.args.mode == "hot" else "cold"
        succeeded, cache = False, None
        for attempt in range(1, self.args.max_attempts + 1):
            cache = self.work / ("empty-cache-%02d" % attempt)
            cache.mkdir()
            succeeded = self.one_install(npm, env, project, expected, cache, initial_temperature, 1, attempt)
            if succeeded:
                break
        if not succeeded:
            self.result.update(status="failed", hot_not_run_reason="no verified successful cache seed")
            return
        if self.args.mode in ("hot", "both"):
            for index in range(1, self.args.hot_runs + 1):
                for attempt in range(1, self.args.max_attempts + 1):
                    if self.one_install(npm, env, project, expected, cache, "hot", index, attempt):
                        break
        measured = [r for r in self.result["rounds"] if r["measured"]]
        last_by_round = {(r["temperature"], r["round"]): r for r in measured}
        self.result["status"] = "passed" if all(r["status"] == "passed" for r in last_by_round.values()) else "failed"
        self.result["passed_after_retry"] = any(r["status"] != "passed" for r in self.result["rounds"]) and self.result["status"] == "passed"

    def cleanup(self):
        if self.log_handle:
            self.log_handle.close()
        if self.unconfirmed_processes:
            self.result["status"] = "needs_attention"
            self.result["cleanup"] = {"status": "unconfirmed", "work_removed": False,
                                      "reason": "owned npm process did not confirm exit after TERM/KILL grace",
                                      "unconfirmed_process_ids": sorted(self.unconfirmed_processes),
                                      "evidence_path": str(self.work) if self.work else None}
            return
        if not self.work:
            self.result["cleanup"] = {"status": "not_needed"}
            return
        try:
            if self.work.parent != self.workspace or not self.work.name.startswith("work-"):
                raise ValueError("unexpected cleanup root")
            plain_path(self.work)
            marker = plain_path(self.work / ".owner")
            if marker.read_text() != self.owner_token:
                raise ValueError("work directory ownership mismatch")
            if self.args.keep_evidence:
                # Preserve only bounded text and fixture. Never leave an accidentally reusable measured cache.
                for path in list(self.work.iterdir()):
                    if path.name in (".owner", "npm-output.log", "project"):
                        continue
                    if path.is_symlink() or path.is_file():
                        path.unlink()
                    else:
                        shutil.rmtree(path)
                if (self.work / "project").exists():
                    self.remove_modules(self.work / "project")
                    for path in list((self.work / "project").iterdir()):
                        if path.name in ("package.json", "package-lock.json") and path.is_file() and not path.is_symlink():
                            continue
                        if path.is_symlink() or path.is_file():
                            path.unlink()
                        else:
                            shutil.rmtree(path)
                self.result["cleanup"] = {"status": "passed", "work_removed": False, "cache_removed": True,
                                          "node_modules_removed": True, "evidence_path": str(self.work),
                                          "note": "Only fixture and bounded log retained; no reusable npm cache."}
            else:
                shutil.rmtree(self.work)
                self.result["cleanup"] = {"status": "passed", "work_removed": True, "cache_removed": True,
                                          "node_modules_removed": True}
        except Exception as exc:
            self.result["cleanup"] = {"status": "failed", "error": redact(str(exc))[:500]}
            if self.result["status"] in ("passed", "ready"):
                self.result["status"] = "needs_attention"

    def run(self):
        old_handlers = {}
        def cancel(_signal, _frame):
            raise Cancelled("received signal " + str(_signal))
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                old_handlers[sig] = signal.signal(sig, cancel)
            self.workspace_setup()
            self.check()
            env = self.clean_env()
            project, expected = self.load_fixture()
            npm, ready = self.preflight(env)
            self.check()
            if not ready:
                self.result["status"] = "blocked"
            elif self.args.preflight_only:
                self.result["status"] = "ready"
            else:
                self.run_installs(npm, env, project, expected)
        except Cancelled as exc:
            self.result.update(status="cancelled", error=redact(str(exc)))
        except BudgetExceeded as exc:
            self.result.update(status="timeout", error=redact(str(exc)))
        except Exception as exc:
            self.result.update(status="failed" if self.result["rounds"] else "blocked",
                               error_type=type(exc).__name__, error=redact(str(exc))[:1000])
        finally:
            if self.active:
                self.stop_process(self.active)
            # Repeated termination requests should not interrupt owned cleanup/checkpoint publication.
            for sig in old_handlers:
                signal.signal(sig, signal.SIG_IGN)
            for record in self.result["rounds"]:
                if record["status"] == "running":
                    record["status"] = "incomplete"
            self.cleanup()
            self.result.update(finished_at=self.timestamp(), total_wall_ms=round((time.monotonic() - self.started) * 1000, 3),
                               output_bytes_emitted=self.log_bytes, output_truncated=self.log_truncated)
            self.result["statistics"] = {t: stats([r for r in self.result["rounds"] if r["temperature"] == t])
                                         for t in ("cold", "hot", "cache-preparation")}
            self.result["budget_note"] = "Overall budget covers preparation and installs; process termination and mandatory cleanup may add bounded process grace plus filesystem cleanup time."
            try:
                self.checkpoint()
                if self.owns_workspace_lock:
                    lock = plain_path(self.workspace / ".running")
                    if lock.read_text() == self.owner_token:
                        lock.unlink()
            finally:
                for sig, handler in old_handlers.items():
                    signal.signal(sig, handler)
        self.emit("result", result=self.result)
        return 0 if self.result["status"] in ("passed", "ready") else 2


def bounded_int(low, high):
    def convert(value):
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError("expected an integer")
        if not low <= number <= high:
            raise argparse.ArgumentTypeError("value must be between %d and %d" % (low, high))
        return number
    return convert


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--workspace-root")
    parser.add_argument("--fixture-dir")
    parser.add_argument("--registry", choices=sorted(REGISTRIES), default="npmmirror")
    parser.add_argument("--expected-arch", choices=("x86_64", "aarch64"),
                        help="block before tool preparation if the actual guest architecture does not match")
    parser.add_argument("--mode", choices=("cold", "hot", "both"), default="both")
    parser.add_argument("--hot-runs", type=bounded_int(1, 10), default=5)
    parser.add_argument("--max-attempts", type=bounded_int(1, 3), default=1)
    parser.add_argument("--attempt-timeout-seconds", type=bounded_int(5, 3600), default=900)
    parser.add_argument("--overall-timeout-seconds", type=bounded_int(10, 43200), default=7200)
    parser.add_argument("--fetch-timeout-ms", type=bounded_int(1000, 300000), default=300000)
    parser.add_argument("--fetch-retries", type=bounded_int(0, 3), default=2)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--prepare-node", action="store_true",
                        help="prepare SHA-pinned Node v22.15.0 privately if the sandbox lacks that version")
    parser.add_argument("--keep-evidence", action="store_true")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{7,79}", args.run_id):
        parser.error("run-id must be 8..80 safe alphanumeric/underscore/hyphen characters")
    return args


if __name__ == "__main__":
    raise SystemExit(Runner(parse_args()).run())
