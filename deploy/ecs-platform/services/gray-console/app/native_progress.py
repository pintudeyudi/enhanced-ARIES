"""Bounded, read-only progress projection from existing native JSONL evidence.

This is a UI snapshot, never a lifecycle decision or a replacement for final
checks. ``evidence_complete`` means all discovered bytes were read as valid
records at this snapshot; it does not assert producer completeness or success.
"""
from collections import OrderedDict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import stat
import threading
import time


TERMINAL = {"succeeded", "completed", "failed", "canceled", "cancelled", "needs_attention"}
PHASES = {
    "sandbox.create": "创建 Sandbox", "sandbox.start": "创建 Sandbox",
    "sandbox.prepare": "准备工作目录", "bridge.register": "准备工具 Bridge",
    "harness.start": "启动 Harness", "harness.run": "Harness 执行任务",
    "agent.run": "Harness 执行任务", "harness.stop": "停止 Harness",
    "bridge.revoke": "撤销工具授权", "candidate.capture": "收集任务产物",
    "benchmark.evaluate": "处理产物与验收", "verifier.prepare": "准备独立评分",
    "verifier.exec": "执行独立评分", "verifier.report": "收集评分结果",
    "sandbox.stop": "清理 Sandbox",
}


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z") if value is not None else None


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _elapsed(job, current):
    start = _timestamp(job.get("started_at")) or _timestamp(job.get("created_at"))
    if job.get("status") in TERMINAL:
        duration = job.get("duration_seconds")
        if _number(duration) and duration >= 0:
            return duration
        end = _timestamp(job.get("finished_at"))
        return max(0, end - start) if end is not None and start is not None else None
    return max(0, current - start) if start is not None else None


def _open_relative(root_fd, parts, directory=False):
    """Open each component beneath a pinned root; never follow a symlink."""
    parent = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = next_fd
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if directory:
            flags |= os.O_DIRECTORY
        fd = os.open(parts[-1], flags, dir_fd=parent)
        if not directory and not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError("Not a regular evidence file")
        return fd
    finally:
        os.close(parent)


class _Stream:
    def __init__(self, kind):
        self.kind = kind
        self.identity = None
        self.offset = 0
        self.pending = b""
        self.discard_line = False
        self.anchor = b""
        self.head = b""
        self.mtime_ns = None
        self.last_write = None
        self.last_event = None
        self.records = 0
        self.invalid = False
        self.limited = False
        self.behind = False
        self.missing = False
        self.rebuilt = False
        self.started = 0
        self.finished = 0
        self.model_seen = False
        self.model_state = "unknown"
        self.active = OrderedDict()
        self.last_phase = None
        self.sequence = 0

    def consume(self, row):
        if not isinstance(row, dict):
            self.invalid = True
            return
        self.records += 1
        self.sequence += 1
        observed = _timestamp(row.get("observed_at_utc"))
        if observed is not None:
            self.last_event = max(observed, self.last_event or observed)
        if self.kind == "runner":
            operation, event = row.get("operation"), row.get("event_type")
            if not isinstance(operation, str) or operation not in PHASES or event not in {"operation_started", "operation_finished"}:
                return
            ident = row.get("operation_id")
            if not isinstance(ident, str) or not ident or len(ident) > 1024:
                self.invalid = True
                return
            if event == "operation_started":
                self.active[ident] = (operation, self.sequence)
            else:
                self.active.pop(ident, None)
            outcome = row.get("status")
            if outcome is not None and not isinstance(outcome, str):
                self.invalid = True
                outcome = None
            self.last_phase = (operation, event, outcome)
        else:
            event = row.get("event")
            if not isinstance(event, str):
                self.invalid = True
                return
            turn = row.get("turn")
            turn = turn if isinstance(turn, int) and not isinstance(turn, bool) and turn >= 0 else None
            ident = row.get("model_request_instance_id")
            if not isinstance(ident, str) or not ident or len(ident) > 1024:
                ident = "turn:" + str(turn) if turn is not None else None
            if event == "session_started":
                self.model_seen, self.model_state = True, "waiting"
            elif event == "request_started":
                self.model_seen = True
                self.started += 1
                self.model_state = "requesting"
                if ident is not None:
                    self.active[ident] = (turn, self.sequence)
                else:
                    self.invalid = True
            elif event == "request_finished":
                self.model_seen = True
                self.finished += 1
                if ident is not None:
                    self.active.pop(ident, None)
                self.model_state = "failed" if row.get("status") == "failed" else "between_requests"
            elif event == "session_finished":
                self.model_seen = True
                self.model_state = "finished" if row.get("status") == "succeeded" else "incomplete"
                # A session terminal record does not synthesize request finishes.
                if self.active:
                    self.invalid = True
            elif event == "request_rejected":
                self.model_seen, self.model_state = True, "failed"
            elif event in {"first_sse", "frame_sent", "first_reasoning", "first_content", "first_tool_call_delta"}:
                self.model_seen = True
                self.model_state = "streaming"
        if len(self.active) > 256:
            self.active.popitem(last=False)
            self.limited = True

    def read(self, root_fd, parts, budget, line_limit):
        self.missing = False
        self.rebuilt = False
        try:
            fd = _open_relative(root_fd, parts)
        except OSError:
            self.missing = True
            return 0
        try:
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            changed = self.mtime_ns is not None and info.st_mtime_ns != self.mtime_ns
            rewritten = self.identity is not None and (
                identity != self.identity or info.st_size < self.offset or
                (changed and info.st_size <= self.offset) or
                (self.head and os.pread(fd, len(self.head), 0) != self.head) or
                (self.anchor and os.pread(fd, len(self.anchor), self.offset-len(self.anchor)) != self.anchor))
            if rewritten:
                self.__init__(self.kind)
                self.rebuilt = True
            self.identity = identity
            self.mtime_ns = info.st_mtime_ns
            self.last_write = info.st_mtime
            amount = min(budget, max(0, info.st_size - self.offset))
            raw = os.pread(fd, amount, self.offset)
            self.offset += len(raw)
            self.behind = self.offset < info.st_size
            # Fixed checkpoints detect replacement/truncate-and-regrow without
            # retaining the file or rereading its content on each UI poll.
            self.head = os.pread(fd, min(128, self.offset), 0)
            self.anchor = os.pread(fd, min(128, self.offset), max(0, self.offset-128))
            parts_read = raw.split(b"\n")
            for index, piece in enumerate(parts_read):
                complete_line = index < len(parts_read)-1
                if self.discard_line:
                    if complete_line:
                        self.discard_line = False
                    continue
                if len(self.pending) + len(piece) > line_limit:
                    self.pending = b""
                    self.invalid = self.limited = True
                    self.discard_line = not complete_line
                    continue
                self.pending += piece
                if complete_line:
                    line, self.pending = self.pending, b""
                    if not line.strip():
                        continue
                    try:
                        self.consume(json.loads(line))
                    except (ValueError, TypeError, RecursionError, OverflowError):
                        self.invalid = True
            return len(raw)
        except OSError:
            self.missing = True
            return 0
        finally:
            os.close(fd)


class ProgressReader:
    """Thread-safe bounded LRU. A cold large log catches up across UI polls.

    At defaults at most 8 MiB are consumed per snapshot, 8 runs are retained,
    each with 32 model streams and one runner stream. No commands are run.
    """
    def __init__(self, max_read_bytes=8*1024*1024, max_runs=8, max_models=32,
                 max_entries=512, max_line_bytes=32*1024, clock=time.time):
        self.max_read_bytes = max(1, max_read_bytes)
        self.max_runs = max(1, max_runs)
        self.max_models = max(1, max_models)
        self.max_entries = max(1, max_entries)
        self.max_line_bytes = max(1, max_line_bytes)
        self.clock = clock
        self.lock = threading.RLock()
        self.cache = OrderedDict()

    def snapshot(self, native_root, job):
        with self.lock:
            return self._snapshot(native_root, job)

    def _snapshot(self, native_root, job):
        current = self.clock()
        status = job.get("status", "unknown")
        default_phase = {"preparing": "准备启动", "running": "正在运行（等待阶段证据）",
                         "cleaning": "恢复配置与清理", "queued": "等待启动",
                         "completed": "执行完成", "succeeded": "执行完成",
                         "failed": "执行失败", "canceled": "已取消", "cancelled": "已取消",
                         "needs_attention": "需要处理"}.get(status, "等待运行证据")
        output = {"schema_version": 1, "phase": default_phase, "elapsed_seconds": _elapsed(job, current),
                  "last_activity_at": None, "idle_seconds": None,
                  "model": {"requests_started": None, "requests_completed": None,
                            "active_turn": None, "status": "unknown"},
                  "evidence_complete": False, "notes": []}
        notes = output["notes"]
        if native_root is None:
            notes.append("尚无可读取的原生运行目录；未将缺失数据视为零或完成。")
            return output
        try:
            root_fd = os.open(Path(native_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except (OSError, TypeError, ValueError):
            notes.append("原生运行目录不可读取；未将缺失数据视为零或完成。")
            return output
        try:
            info = os.fstat(root_fd)
            key = (str(native_root), info.st_dev, info.st_ino)
            streams = self.cache.pop(key, OrderedDict())
            self.cache[key] = streams
            while len(self.cache) > self.max_runs:
                self.cache.popitem(last=False)
            paths = [("performance", "runner-events.jsonl")]
            discovered = []
            discovery_complete = True
            with os.scandir(root_fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= self.max_entries:
                        discovery_complete = False
                        break
                    if entry.name.startswith(".") or entry.name == "performance":
                        continue
                    # A model directory symlink is not opened, even transiently.
                    if entry.is_symlink():
                        discovery_complete = False
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    candidate = (entry.name, "model", "events.jsonl")
                    try:
                        fd = _open_relative(root_fd, candidate)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        discovery_complete = False
                        continue
                    else:
                        os.close(fd)
                        discovered.append(candidate)
            discovered.sort()
            if len(discovered) > self.max_models:
                discovery_complete = False
            paths += discovered[:self.max_models]
            # Keep missing former streams visible as incomplete evidence instead
            # of silently reducing the denominator when a file disappears.
            for path in list(streams):
                if path not in paths and path[0] != "performance" and len(paths) <= self.max_models:
                    paths.append(path)
            for path in list(streams):
                if path not in paths:
                    del streams[path]
            budget = self.max_read_bytes
            for path in paths:
                stream = streams.setdefault(path, _Stream("runner" if path[0] == "performance" else "model"))
                used = stream.read(root_fd, path, budget, self.max_line_bytes)
                budget -= used
            runner = streams[paths[0]]
            models = [streams[path] for path in paths[1:]]
            available = [stream for stream in streams.values() if not stream.missing]
            valid_models = [stream for stream in models if not stream.missing and stream.model_seen]
            output["evidence_complete"] = discovery_complete and bool(models) and len(valid_models) == len(models) and all(
                not (stream.missing or stream.invalid or stream.limited or stream.behind or stream.pending or stream.discard_line)
                and stream.records > 0 for stream in streams.values())
            if valid_models:
                output["model"]["requests_started"] = sum(stream.started for stream in valid_models)
                output["model"]["requests_completed"] = sum(stream.finished for stream in valid_models)
                active = [stream for stream in valid_models if stream.active]
                latest = max(active or valid_models, key=lambda stream: stream.last_write or 0)
                output["model"]["status"] = latest.model_state
                if active:
                    turn = next(reversed(latest.active.values()))[0]
                    output["model"]["active_turn"] = turn+1 if turn is not None else None
                    if status in TERMINAL:
                        output["model"]["active_turn"] = None
                        output["model"]["status"] = "incomplete"
                        notes.append("任务已结束，但存在缺少结束事件的模型请求；未补算完成次数。")
            if status not in TERMINAL and status != "cleaning" and not runner.missing:
                if runner.active:
                    operation, _ = max(runner.active.values(), key=lambda value: value[1])
                    output["phase"] = PHASES[operation]
                elif runner.last_phase:
                    operation, event, outcome = runner.last_phase
                    suffix = "已结束" if outcome == "succeeded" else "已返回（" + {"failed": "失败", "canceled": "取消"}.get(outcome, "状态待确认") + "）"
                    output["phase"] = PHASES[operation] + suffix + "，等待下一阶段"
            activities = [value for stream in available for value in (stream.last_event, stream.last_write) if value is not None]
            if activities:
                last = max(activities)
                output["last_activity_at"] = _iso(last)
                output["idle_seconds"] = max(0, current-last)
                notes.append("最后活动包括已有日志文件的写入时间；持续写日志不等于工具已完成，暂无新日志也不等于卡死。")
            if not discovery_complete:
                notes.append("部分目录未能安全读取或超过发现限额，当前统计不完整。")
            if runner.missing:
                notes.append("阶段日志缺失或不可安全读取；当前阶段采用控制台状态。")
            if not models or len(valid_models) != len(models):
                notes.append("模型日志缺失、尚无有效事件或不可安全读取；未知计数不代表零次调用。")
            if any(stream.behind for stream in streams.values()):
                notes.append("正在增量追赶已有日志，当前计数仅为已读取部分，后续刷新继续更新。")
            if any(stream.pending or stream.discard_line for stream in streams.values()):
                notes.append("存在尚未换行的记录，暂不计入进度，等待完整写入。")
            if any(stream.invalid or stream.limited for stream in streams.values()):
                notes.append("部分日志格式异常或超过解析限额，计数可能不完整。")
            if any(stream.rebuilt for stream in streams.values()):
                notes.append("日志发生替换或截断，本次已从头重建该文件的计数。")
            if not discovery_complete or any(stream.behind or stream.missing or stream.invalid or stream.limited for stream in streams.values()):
                # Stale prefixes can show a request that already ended. Do not
                # present that prefix as the current model request or stage.
                output["model"]["status"] = "unknown"
                output["model"]["active_turn"] = None
                if status not in TERMINAL and status != "cleaning" and (runner.behind or runner.missing or runner.invalid or runner.limited):
                    output["phase"] = default_phase
            return output
        except OSError:
            notes.append("读取进度证据时发生异常；保留未知状态，不改变任务生命周期。")
            return output
        finally:
            os.close(root_fd)
