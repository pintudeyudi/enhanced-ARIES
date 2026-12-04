"""A bounded, same-PID pre-exec gate for an already contained UID 60000 runtime."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import sys
import time


MAX_RECEIPT_BYTES = 16384


def identity(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    if fields[0] in ("Z", "X"):
        raise RuntimeError("launch target is no longer running")
    status = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
    if any(int(value) != 60000 for value in status["Uid"].split()):
        raise RuntimeError("launch target is not the dedicated UID")
    return int(fields[19])


def checked_directory(value):
    directory = Path(value)
    info = directory.lstat()
    if not directory.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("launch directory must be an absolute root-owned, non-writable directory")
    return directory


def read_json(path, owner):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1:
            raise RuntimeError("launch receipt ownership or type differs")
        raw = stream.read(MAX_RECEIPT_BYTES + 1)
        if len(raw) > MAX_RECEIPT_BYTES:
            raise RuntimeError("launch receipt exceeds its bound")
    return json.loads(raw)


def write_target(directory, state):
    raw = (json.dumps(state, sort_keys=True) + "\n").encode()
    if len(raw) > MAX_RECEIPT_BYTES:
        raise RuntimeError("launch receipt exceeds its bound")
    fd = os.open(directory / "target.json", os.O_WRONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "wb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 60000 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
            raise RuntimeError("launch target receipt must be a dedicated UID-owned 0600 regular file")
        stream.write(raw)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())


def run(args):
    if os.getuid() != 60000 or os.geteuid() != 60000:
        raise RuntimeError("launch gate requires the existing dedicated UID 60000")
    directory = checked_directory(args.directory)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command or not command[0] or any("\0" in value for value in command):
        raise ValueError("launch gate requires the original argv")
    if not 0 < args.timeout_seconds <= 180:
        raise ValueError("launch timeout must be within (0, 180] seconds")
    if (directory / "target.json").stat().st_size:
        raise RuntimeError("launch target receipt is already occupied")
    pid = os.getpid()
    entered = time.monotonic_ns()
    state = {"schema_version": 1, "pid": pid, "start_ticks": identity(pid), "uid": os.geteuid(),
             "pgid": os.getpgid(0), "sid": os.getsid(0), "phase": "waiting",
             "entered_monotonic_ns": entered,
             "deadline_monotonic_ns": entered + int(args.timeout_seconds * 1_000_000_000),
             "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
             "launcher_cmdline_sha256": hashlib.sha256(Path("/proc/self/cmdline").read_bytes()).hexdigest(),
             "command_argv_sha256": hashlib.sha256(json.dumps(command).encode()).hexdigest()}

    def abort_signal(signum, _frame):
        state.update(phase="aborted", abort_signal=signum, finished_monotonic_ns=time.monotonic_ns())
        write_target(directory, state)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, abort_signal)
    signal.signal(signal.SIGINT, abort_signal)
    write_target(directory, state)
    while True:
        try:
            release = read_json(directory / "release.json", 0)
        except (FileNotFoundError, json.JSONDecodeError):
            release = None
        if release is not None:
            if release.get("pid") != pid or release.get("start_ticks") != state["start_ticks"]:
                raise RuntimeError("launch release belongs to another process birth")
            if release.get("action") == "abort":
                state.update(phase="aborted", finished_monotonic_ns=time.monotonic_ns())
                write_target(directory, state)
                return 125
            if release.get("action") != "release":
                raise RuntimeError("invalid launch control action")
            state.update(phase="exec_requested", exec_requested_monotonic_ns=time.monotonic_ns(),
                         release_monotonic_ns=release["released_monotonic_ns"])
            write_target(directory, state)
            try:
                os.execvpe(command[0], command, os.environ)
            except OSError as exc:
                state.update(phase="exec_failed", exec_error=type(exc).__name__ + ": " + str(exc),
                             finished_monotonic_ns=time.monotonic_ns())
                write_target(directory, state)
                return 127
        if time.monotonic_ns() >= state["deadline_monotonic_ns"]:
            state.update(phase="timed_out", finished_monotonic_ns=time.monotonic_ns())
            write_target(directory, state)
            return 124
        time.sleep(0.02)


def release(args):
    if os.geteuid() != 0:
        raise RuntimeError("launch control requires root")
    directory = checked_directory(args.directory)
    target = read_json(directory / "target.json", 60000)
    if target.get("pid") != args.pid or target.get("start_ticks") != args.expected_start_ticks or identity(args.pid) != args.expected_start_ticks:
        raise RuntimeError("launch target PID birth differs; no control written")
    action = "abort" if args.abort else "release"
    try:
        previous = read_json(directory / "release.json", 0)
    except FileNotFoundError:
        previous = None
    if previous is not None:
        if previous.get("pid") != args.pid or previous.get("start_ticks") != args.expected_start_ticks:
            raise RuntimeError("launch control belongs to another process birth")
        if previous.get("action") == action:
            print(json.dumps(previous))
            return 0
        if previous.get("action") == "abort":
            raise RuntimeError("an aborted launch cannot be released")
    state = {"schema_version": 1, "pid": args.pid, "start_ticks": args.expected_start_ticks,
             "action": action, "released_monotonic_ns": time.monotonic_ns()}
    temporary = directory / f".release-{os.getpid()}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o644)
            json.dump(state, stream)
            stream.write("\n")
        os.replace(temporary, directory / "release.json")
    finally:
        temporary.unlink(missing_ok=True)
    print(json.dumps(state))
    return 0


def main():
    controlling = sys.argv[1:2] == ["release"]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True)
    if controlling:
        parser.add_argument("--pid", type=int, required=True)
        parser.add_argument("--expected-start-ticks", type=int, required=True)
        parser.add_argument("--abort", action="store_true")
    else:
        parser.add_argument("--timeout-seconds", type=float, default=180)
        parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(sys.argv[2:] if controlling else None)
    return release(args) if controlling else run(args)


if __name__ == "__main__":
    raise SystemExit(main())
