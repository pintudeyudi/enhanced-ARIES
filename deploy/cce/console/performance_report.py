"""Read-only, bounded projection of native ARIES timing evidence.

This is a console view, not a replacement for aries-perf acceptance analysis.
Only explicit allowlisted measurements/identifiers leave this module. It never
reads Tape, model request bodies, log output, or generated workload files.
"""
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import stat


MAX_FILE = 64 * 1024 * 1024
MAX_JSON = 16 * 1024 * 1024
MAX_LINE = 4 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_ROWS = 100000
MAX_TASKS = 64
LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,299}$")
NOTES = [
    "各层耗时分别统计，存在包含和重叠关系，不能相加或相减来计算网络、调度或内核开销。",
    "工具 span 是 Harness 观察到的一次工具调用，可包含通信、等待和封装开销；并非沙箱进程执行时间。",
    "Worker 耗时从沙箱内服务接收调用到写出结果；文件操作与 shell 服务均可能包含准备和序列化。",
    "命令耗时来自沙箱内 connection_made 到 direct child exit 回调，是直接子进程墙钟时间；不是 CPU 时间，也不保证所有后代进程结束。",
    "不同 clock_domain 不做相减。原生工具 span 使用未对齐的原生墙钟，worker 和进程使用各自单调时钟。",
    "模型耗时采用原始 request_finished.duration_ns；与离线 snapshot 的请求边界区间口径可能有细小差异，不相互替换。Worker 和模型事件保留文件指纹，但其原始索引没有对应事件文件的独立校验哈希，覆盖状态保守标为部分。",
    "失败、取消、缺少结束记录均保留；缺失计量为 null。统计和覆盖率只针对已列出的证据，不表示全部系统活动可见。",
    "本报告不包含命令正文、提示词、模型推理或原始工具输出。当前证据不能直接定位 CPU 调度、块设备、网络重传或系统调用瓶颈。",
]


def label(value):
    return value if isinstance(value, str) and LABEL.fullmatch(value) else None


def number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2**63 - 1 else None


def integer(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2**31 else None


def numeric_text(value):
    if isinstance(value, str) and value.isdigit() and len(value) <= 19:
        return number(int(value))
    return number(value)


def mapping(value):
    return value if isinstance(value, dict) else {}


def sequence(value):
    return value if isinstance(value, list) else []


def identity(value):
    value = mapping(value)
    return {"occurrence_id": label(value.get("task_id")),
            "session_id": label(value.get("session_id")),
            "request_id": label(value.get("request_id")),
            "tool_call_id": label(value.get("tool_call_id"))}


def identity_key(row):
    return tuple(row.get(k) for k in ("occurrence_id", "session_id", "request_id", "tool_call_id"))


def elapsed(start, end):
    a, b = number(start), number(end)
    return b - a if a is not None and b is not None and b >= a else None


def event_fields(row):
    """Discard payloads immediately while streaming, before retaining records."""
    keep = {"sequence", "event", "clock_domain", "monotonic_ns", "process_id", "pid", "returncode",
            "invocation_id", "outcome", "exit_code", "status", "schema_version", "source"}
    out = {k: v for k, v in row.items() if k in keep and isinstance(v, (int, str, bool, type(None)))
           and (not isinstance(v, str) or len(v) <= 300)}
    out["identity"] = {k: v for k, v in mapping(row.get("identity")).items()
                       if k in {"run_id", "task_id", "session_id", "request_id", "tool_call_id", "invocation_id", "identity_status"}
                       and label(v) is not None}
    out["operation"] = {k: label(v) for k, v in mapping(row.get("operation")).items() if k in {"kind", "method"}}
    return out


def stats(rows, field="duration_ns"):
    values = [r[field] for r in rows if number(r.get(field)) is not None]
    return {"count": len(rows), "measured_count": len(values),
            "sum_ns": sum(values) if values else None,
            "maximum_ns": max(values) if values else None,
            "failed_count": sum(r.get("status") in {"failed", "canceled", "timeout", "spawn_failed"}
                                or r.get("outcome") in {"error", "canceled", "disconnected"}
                                or (r.get("exit_code") is not None and r["exit_code"] != 0)
                                for r in rows)}


class Reader:
    """Open every directory and leaf with O_NOFOLLOW; reject special files."""
    def __init__(self, root):
        self.root = Path(root).absolute()
        self.sources = []
        self.warnings = []
        self.total = 0

    def warn(self, code, relative):
        item = code + ": " + str(relative)
        if item not in self.warnings:
            self.warnings.append(item)

    def open(self, relative, limit):
        parts = str(relative).split("/")
        if not parts or any(not p or p in {".", ".."} for p in parts) or Path(relative).is_absolute():
            raise ValueError("unsafe_path")
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in self.root.parts[1:] + tuple(parts[:-1]):
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
            leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                info = os.fstat(leaf)
                if not stat.S_ISREG(info.st_mode) or info.st_size > limit or self.total + info.st_size > MAX_TOTAL:
                    raise ValueError("file_limit_or_type")
                self.total += info.st_size
                return os.fdopen(leaf, "rb")
            except Exception:
                os.close(leaf)
                raise
        finally:
            os.close(fd)

    def read(self, relative, jsonl=False, hash_only=False, select=None):
        limit = MAX_FILE if jsonl or hash_only else MAX_JSON
        source = {"path": str(relative), "bytes": None, "sha256": None, "status": "unavailable"}
        self.sources.append(source)
        result = [] if jsonl else {}
        try:
            with self.open(relative, limit) as handle:
                digest, total = hashlib.sha256(), 0
                if hash_only:
                    while True:
                        chunk = handle.read(min(1024 * 1024, limit - total + 1))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > limit:
                            raise ValueError("file_limit")
                        digest.update(chunk)
                elif jsonl:
                    for line_index in range(MAX_ROWS + 1):
                        raw = handle.readline(MAX_LINE + 1)
                        if not raw:
                            break
                        total += len(raw)
                        if total > limit or len(raw) > MAX_LINE or line_index >= MAX_ROWS:
                            raise ValueError("row_or_file_limit")
                        digest.update(raw)
                        try:
                            row = json.loads(raw)
                            if not isinstance(row, dict):
                                raise ValueError("not_object")
                        except (ValueError, UnicodeError):
                            self.warn("invalid_jsonl_record", relative)
                            continue
                        if select is not None:
                            row = select(row)
                        if row is not None:
                            result.append(row)
                else:
                    raw = handle.read(limit + 1)
                    if len(raw) > limit:
                        raise ValueError("file_limit")
                    total = len(raw)
                    digest.update(raw)
                    result = json.loads(raw)
                    if not isinstance(result, dict):
                        raise ValueError("not_object")
                source.update(bytes=total, sha256=digest.hexdigest(), status="read")
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            self.warn("missing_invalid_or_unsafe_evidence", relative)
            return [] if jsonl else {}
        return result

    def source(self, relative):
        return next((s for s in self.sources if s["path"] == relative), {})


def coverage(source, occurrence, expected, rows, reader, relative, integrity=True, exact=None):
    measured = sum(number(r.get("duration_ns")) is not None for r in rows)
    known = number(expected)
    ok = integrity and known is not None and known == len(rows) and measured == len(rows)
    return {"source": source, "occurrence_id": occurrence, "expected_count": known,
            "observed_count": len(rows), "complete_count": measured,
            "exact_match_count": exact, "status": "complete" if ok else "partial",
            "evidence_path": relative}


def same_binding(value, run_id, task_id):
    return value.get("run_id") == run_id and value.get("task_id") == task_id


def load_process(reader, task, run_id):
    prefix = task + "/bridge/"
    idx = reader.read(prefix + "jiuwen-process-index.json")
    path = prefix + "jiuwen-process-events.jsonl"
    events = reader.read(path, jsonl=True, select=event_fields)
    counters = mapping(idx.get("counters"))
    clock = mapping(idx.get("clock"))
    domain = label(clock.get("clock_domain"))
    source = reader.source(path)
    bound = (domain is not None and same_binding(mapping(idx.get("binding")), run_id, task)
                 and idx.get("ledger_sha256") == source.get("sha256")
                 and idx.get("written_bytes") == source.get("bytes") and source.get("status") == "read")
    integrity = (bound and idx.get("observer_closed") is True and idx.get("pending_processes") == 0
                 and counters.get("events_attempted") == counters.get("events_written") == len(events)
                 and all(counters.get(k) == 0 for k in ("dropped", "write_failed", "index_write_failed", "late_events", "identity_failed")))
    groups = defaultdict(list)
    for seq, row in enumerate(events, 1):
        if row.get("sequence") != seq or row.get("clock_domain") != domain:
            integrity = False
        if not same_binding(mapping(row.get("identity")), run_id, task):
            integrity = False
            continue
        if label(row.get("process_id")):
            groups[row["process_id"]].append(row)
    rows = []
    for pid, records in groups.items():
        first = records[0]
        points = {label(r.get("event")): r for r in records}
        consistent = (bound and len(points) == len(records)
                      and None not in points
                      and all(r.get("identity") == first.get("identity") and r.get("clock_domain") == domain for r in records))
        start, end = points.get("connection_made", {}), points.get("child_exit", {})
        duration = elapsed(start.get("monotonic_ns"), end.get("monotonic_ns")) if consistent else None
        code = integer(end.get("returncode")) if consistent else None
        failed_spawn = "spawn_failed" in points and not start
        row = {**identity(first.get("identity")), "process_id": pid,
               "invocation_id": label(mapping(first.get("identity")).get("invocation_id")),
               "clock_domain": domain, "duration_ns": duration, "exit_code": code,
               "identity_valid": consistent,
               "creation_duration_ns": elapsed(points.get("spawn_requested", {}).get("monotonic_ns"), start.get("monotonic_ns")) if consistent else None,
               "status": "spawn_failed" if failed_spawn else ("incomplete" if duration is None else "succeeded" if code == 0 else "failed" if code is not None else "unknown"),
               "pipe_closure_observed": "stdout_closed" in points and "stderr_closed" in points,
               "source": path, "source_line": number(first.get("sequence"))}
        if not consistent:
            integrity = False
            reader.warn("process_identity_or_lifecycle_conflict", path)
        rows.append(row)
    if not integrity:
        reader.warn("process_recording_integrity_partial", path)
    for row in rows:
        row["recording_integrity"] = "complete" if integrity else "partial"
    cov = coverage("sandbox_process", task, counters.get("spawn_attempted"), rows, reader, path, integrity)
    cov["dropped_events"] = number(counters.get("dropped"))
    return rows, cov


def load_worker(reader, task, run_id):
    prefix = task + "/bridge/"
    idx = reader.read(prefix + "remote-worker-index.json")
    path = prefix + "remote-worker-events.jsonl"
    events = reader.read(path, jsonl=True, select=event_fields)
    domain = label(mapping(idx.get("clock")).get("clock_domain"))
    bound = domain is not None and same_binding(idx, run_id, task)
    integrity = (bound and idx.get("admitted") == idx.get("terminal")
                 and idx.get("active") == 0 and idx.get("attempted") == idx.get("written") == len(events)
                 and all(idx.get(k) == 0 for k in ("dropped", "write_failures", "index_write_failures")))
    groups = defaultdict(list)
    for seq, row in enumerate(events, 1):
        if row.get("sequence") != seq or row.get("clock_domain") != domain:
            integrity = False
        if not same_binding(mapping(row.get("identity")), run_id, task):
            integrity = False
            continue
        if label(row.get("invocation_id")):
            groups[row["invocation_id"]].append(row)
    rows = []
    for inv, records in groups.items():
        first = records[0]
        points = {label(r.get("event")): r for r in records}
        consistent = bound and None not in points and len(points) == len(records) and all(r.get("identity") == first.get("identity") and r.get("clock_domain") == domain and r.get("operation") == first.get("operation") for r in records)
        start, end = points.get("invocation_start", {}), points.get("invocation_terminal", {})
        duration = elapsed(start.get("monotonic_ns"), end.get("monotonic_ns")) if consistent else None
        op = mapping(first.get("operation"))
        outcome = label(end.get("outcome")) if consistent else None
        rows.append({**identity(first.get("identity")), "invocation_id": inv,
                     "kind": label(op.get("kind")), "method": label(op.get("method")),
                     "clock_domain": domain, "duration_ns": duration, "outcome": outcome,
                     "identity_valid": consistent,
                     "status": "succeeded" if outcome == "returned" else "canceled" if outcome == "canceled" else "failed" if outcome in {"error", "disconnected"} else "incomplete",
                     "exit_code": integer(points.get("invocation_returned", {}).get("exit_code")),
                     "source": path, "source_line": number(first.get("sequence"))})
        if not consistent:
            integrity = False
            reader.warn("worker_identity_or_lifecycle_conflict", path)
    if not integrity:
        reader.warn("worker_recording_integrity_partial", path)
    for row in rows:
        row["recording_integrity"] = "complete" if integrity else "partial"
    cov = coverage("sandbox_worker", task, idx.get("admitted"), rows, reader, path, integrity)
    cov["dropped_events"] = number(idx.get("dropped"))
    cov["timing_ledger_integrity"] = "producer_counters_reconciled_no_independent_hash" if integrity else "partial"
    cov["status"] = "partial"
    return rows, cov


def load_tools(reader, task, expected_session=None):
    prefix = task + "/harness/"
    path = prefix + "native-spans-index.json"
    idx = reader.read(path)
    files = {}
    for f in sequence(idx.get("files"))[:128]:
        if not isinstance(f, dict) or not label(f.get("name")) or "/" in f["name"]:
            continue
        relative = prefix + "native-spans/" + f["name"]
        reader.read(relative, hash_only=True)
        raw = reader.source(relative)
        files[f["name"]] = raw.get("sha256") == f.get("retained_sha256") and raw.get("bytes") == f.get("retained_bytes") and raw.get("status") == "read"
    rows = []
    seen = set()
    bound = expected_session is None or expected_session == idx.get("native_session_id")
    valid = bound and bool(files) and all(files.values()) and idx.get("truncated") is False and idx.get("invalid_records") == 0
    for s in sequence(idx.get("spans"))[:MAX_ROWS]:
        if not isinstance(s, dict) or not s.get("authoritative_tool") or not s.get("matched_attempt"):
            continue
        key = (label(s.get("trace_id")), label(s.get("span_id")))
        consistent = (bound and all(key) and files.get(label(s.get("file")), False) and key not in seen
                      and s.get("native_session_id") == idx.get("native_session_id")
                      and s.get("native_request_id") == idx.get("native_request_id"))
        seen.add(key)
        duration = elapsed(numeric_text(s.get("start_time_unix_nano")), numeric_text(s.get("end_time_unix_nano"))) if consistent else None
        row = {"occurrence_id": task, "session_id": label(s.get("native_session_id")),
               "request_id": label(s.get("native_request_id")), "tool_call_id": label(s.get("tool_call_id")),
               "tool_name": label(s.get("tool_name")), "native_span_id": label(s.get("span_id")),
               "clock_domain": "jiuwen-native-wall/" + (label(idx.get("native_session_id")) or "unknown"),
               "duration_ns": duration, "native_duration_ns": duration,
               "native_status_code": integer(s.get("native_status_code")),
               "status": "failed" if s.get("native_status_code") == 2 else "succeeded" if s.get("native_status_code") == 1 else "unknown",
               "forced_close": s.get("forced_close") is True, "native_complete": s.get("complete") is True,
               "worker_duration_ns": None, "command_duration_ns": None, "exit_codes": [],
               "source": prefix + "native-spans/" + s["file"] if label(s.get("file")) and "/" not in s["file"] else path,
               "source_line": number(s.get("line"))}
        rows.append(row)
        valid = valid and consistent
    cov = coverage("native_tool_spans", task, idx.get("matched_authoritative_tool_spans"), rows, reader, path, valid)
    cov["denominator_scope"] = "collector_matched_authoritative_tool_spans_not_all_possible_calls"
    cov["producer_status"] = label(mapping(idx.get("producer_audit")).get("status"))
    cov["collection_coverage"] = label(idx.get("coverage"))
    cov["integrity_status"] = "complete" if valid else "partial"
    # A complete archive of sampled spans still does not cover uninstrumented calls.
    if idx.get("coverage") != "complete":
        cov["status"] = "partial"
    if not valid:
        reader.warn("native_span_recording_integrity_partial", path)
    return rows, cov


def load_model(reader, task, run_id):
    path = task + "/model/events.jsonl"
    keys = {"event", "identity", "model_request_instance_id", "turn", "status", "duration_ns", "mode", "timing_source"}
    def select(row):
        if label(row.get("event")) not in {"request_started", "request_finished"}:
            return None
        out = {k: v for k, v in row.items() if k in keys and
               (number(v) is not None or label(v) is not None)}
        out["identity"] = {k: label(v) for k, v in mapping(row.get("identity")).items()
                           if k in {"run_id", "attempt_id", "session_id"}}
        return out
    events = reader.read(path, jsonl=True, select=select)
    groups = defaultdict(list)
    valid = True
    for row in events:
        if row.get("event") not in {"request_started", "request_finished"}:
            continue
        ident = mapping(row.get("identity"))
        if ident.get("run_id") != run_id or ident.get("attempt_id") != run_id + "/" + task:
            valid = False
            continue
        rid = label(row.get("model_request_instance_id"))
        if rid:
            groups[rid].append(row)
    rows = []
    for rid, records in groups.items():
        starts = [r for r in records if r.get("event") == "request_started"]
        ends = [r for r in records if r.get("event") == "request_finished"]
        first = (starts or ends)[0]
        paired = len(starts) == len(ends) == 1 and starts[0].get("identity") == ends[0].get("identity")
        end = ends[0] if len(ends) == 1 else {}
        rows.append({"occurrence_id": task, "request_id": rid, "turn": number(first.get("turn")),
                     "session_id": label(mapping(first.get("identity")).get("session_id")),
                     "clock_domain": "model-session/" + (label(mapping(first.get("identity")).get("session_id")) or "unknown"),
                     "duration_ns": number(end.get("duration_ns")) if paired else None,
                     "mode": label(end.get("mode")), "timing_source": label(end.get("timing_source")),
                     "status": label(end.get("status")) or "incomplete", "source": path})
        valid = valid and paired
    # Request-boundaries index is the independent admitted-request denominator;
    # its huge request-body ledger is deliberately not loaded by this UI view.
    idx = reader.read(task + "/model/request-boundaries-index.json")
    ident = mapping(idx.get("identity"))
    valid = valid and ident.get("run_id") == run_id and ident.get("attempt_id") == run_id + "/" + task
    cov = coverage("model_requests", task, idx.get("requests_received"), rows, reader, path, valid)
    cov["boundary_ledger_integrity"] = "not_checked_request_bodies_excluded"
    cov["timing_ledger_integrity"] = "no_independent_hash_for_model_events"
    cov["status"] = "partial"
    return rows, cov


def associate(tools, workers, commands):
    native = defaultdict(list)
    for row in tools:
        native[identity_key(row)].append(row)
    worker_by_invocation = defaultdict(list)
    for w in workers:
        worker_by_invocation[(w.get("occurrence_id"), w.get("invocation_id"))].append(w)
    for layer, rows in (("worker", workers), ("command", commands)):
        for row in rows:
            key = identity_key(row)
            matches = native.get(key, [])
            status = "conflicting_identity" if row.get("identity_valid") is False else "missing_identity" if not all(key) else "exact_id" if len(matches) == 1 else "ambiguous_native_tool" if matches else "native_tool_not_found"
            if layer == "command":
                inv = worker_by_invocation.get((row.get("occurrence_id"), row.get("invocation_id")), [])
                row["worker_association_status"] = "exact_id" if len(inv) == 1 and inv[0].get("identity_valid") is True and identity_key(inv[0]) == key else "missing_or_conflicting_invocation"
                if status == "exact_id" and row["worker_association_status"] != "exact_id":
                    status = "worker_invocation_not_matched"
            row["association_status"] = status
    for tool in tools:
        key = identity_key(tool)
        tool["association_status"] = "exact_id" if all(key) and len(native[key]) == 1 else "ambiguous_or_missing_identity"
        for name, rows in (("worker", workers), ("command", commands)):
            matches = [r for r in rows if identity_key(r) == key and r["association_status"] == "exact_id"]
            tool[name + "_count"] = len(matches)
            measured = [r["duration_ns"] for r in matches if r["duration_ns"] is not None]
            tool[name + "_duration_ns"] = sum(measured) if matches and len(measured) == len(matches) else None
            if name == "command":
                tool["exit_codes"] = [r["exit_code"] for r in matches]


def build_report(native_root, run):
    """Return a public, JSON-serializable report; never run subprocesses/workloads."""
    reader = Reader(native_root)
    result = reader.read("run-result.json")
    run_id = label(result.get("run_id"))
    report = {"schema_version": 1, "run_id": run_id, "console_run_id": label(run.get("id")),
              "status": "unavailable", "summary": {}, "phases": [], "model_requests": [],
              "tools": [], "worker_calls": [], "commands": [], "attempts": [], "coverage": [],
              "sources": reader.sources, "warnings": reader.warnings, "measurement_notes": NOTES[:]}
    if not run_id:
        reader.warn("missing_native_run_identity", "run-result.json")
        return report
    expected_run = run.get("native_run_id")
    if expected_run and expected_run != run_id:
        reader.warn("run_identity_conflict", "run-result.json")
        return report
    phase_names = ("sandbox_create", "sandbox_prepare", "bridge_prepare", "harness_start",
                   "runtime_execution", "stop_revoke", "verifier", "cleanup")
    attempts = sequence(result.get("attempts"))
    attempt_sessions = {}
    for attempt in attempts[:MAX_TASKS]:
        if not isinstance(attempt, dict):
            continue
        aid, tid = label(attempt.get("attempt_id")), label(attempt.get("occurrence_id"))
        if not aid or not tid or aid != run_id + "/" + tid:
            reader.warn("invalid_attempt_binding", "run-result.json")
            continue
        attempt_sessions[tid] = label(attempt.get("agent_session_id"))
        report["attempts"].append({"attempt_id": aid, "occurrence_id": tid,
                                   "status": label(attempt.get("status")),
                                   "executed": attempt.get("executed") if isinstance(attempt.get("executed"), bool) else None,
                                   "duration_ns": number(attempt.get("duration")),
                                   "evaluation_status": label(attempt.get("evaluation_status")),
                                   "cleanup_status": label(attempt.get("cleanup_status"))})
    tasks = result.get("tasks", [])
    if not isinstance(tasks, list):
        tasks = []
    if len(tasks) > MAX_TASKS:
        reader.warn("task_limit", "run-result.json")
    seen_tasks = set()
    for task in tasks[:MAX_TASKS]:
        if not isinstance(task, dict):
            continue
        task_id = label(task.get("task_id"))
        if not task_id or "/" in task_id or task_id in seen_tasks:
            reader.warn("invalid_or_duplicate_task_identity", "run-result.json")
            continue
        seen_tasks.add(task_id)
        timing = mapping(task.get("timing"))
        for name in phase_names:
            duration = number(timing.get(name + "_duration"))
            report["phases"].append({"occurrence_id": task_id, "name": name,
                                     "duration_ns": duration, "status": "observed" if duration is not None else "unavailable",
                                     "clock_domain": "controller_task_timing", "source": "run-result.json"})
        for key, loader in (("model_requests", load_model), ("worker_calls", load_worker), ("commands", load_process)):
            rows, cov = loader(reader, task_id, run_id)
            report[key].extend(rows)
            report["coverage"].append(cov)
        rows, cov = load_tools(reader, task_id, attempt_sessions.get(task_id))
        report["tools"].extend(rows)
        report["coverage"].append(cov)
    associate(report["tools"], report["worker_calls"], report["commands"])
    for cov in report["coverage"]:
        key = {"sandbox_worker": "worker_calls", "sandbox_process": "commands", "native_tool_spans": "tools"}.get(cov["source"])
        if key:
            subset = [r for r in report[key] if r["occurrence_id"] == cov["occurrence_id"]]
            cov["exact_match_count"] = sum(r.get("association_status") == "exact_id" for r in subset)
    # Mapping denominators come from the other layer; no requirement that every
    # tool should create a child process (read_file and failed calls often do not).
    bash = [r for r in report["tools"] if r.get("tool_name") == "bash"]
    native_denominator_known = any(c["source"] == "native_tool_spans" and c["expected_count"] is not None for c in report["coverage"])
    for source, rows, field in (("native_tool_to_worker", report["tools"], "worker_count"),
                                ("native_bash_to_process", bash, "command_count")):
        matched = sum(r.get(field, 0) > 0 for r in rows)
        report["coverage"].append({"source": source, "expected_count": len(rows) if native_denominator_known else None,
                                    "observed_count": matched, "complete_count": matched,
                                    "exact_match_count": matched,
                                    "status": "complete" if native_denominator_known and matched == len(rows) else "partial",
                                    "denominator_scope": "native_call_mapping_not_proof_every_call_spawns_process"})
    report["summary"] = {"runtime_ns": number(result.get("duration")),
                         "model": stats(report["model_requests"]), "tools": stats(report["tools"]),
                         "workers": stats(report["worker_calls"]), "commands": stats(report["commands"])}
    report["status"] = "available" if not reader.warnings and all(c["status"] == "complete" for c in report["coverage"]) else "partial"
    if not any(report[k] for k in ("phases", "model_requests", "tools", "worker_calls", "commands")):
        report["status"] = "unavailable"
    return report
