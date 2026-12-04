"""Control one dedicated Agent UID in one Runner-owned sandbox.

This is a process-lifecycle boundary, not cgroup resource accounting. The
controller and envd stay root; all admitted Agent processes retain UID 60000.
"""
import ctypes
import fcntl
import json
import os
import pathlib
import pwd
import signal
import stat
import sys
import time

UID = 60000
OWNER = pathlib.Path("/run/aries-agent-60000.owner")


def trusted(path):
    path = pathlib.Path(path)
    for item in (path, *path.parents):
        value = item.lstat()
        if not stat.S_ISDIR(value.st_mode) or value.st_uid != 0 or value.st_mode & 0o022:
            raise RuntimeError("untrusted UID controller directory")


def process_status(pid):
    text = pathlib.Path(f"/proc/{pid}/status").read_text()
    fields = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
    uids = [int(value) for value in fields["Uid"].split()]
    if len(uids) != 4:
        raise RuntimeError("invalid process UID evidence")
    return fields, uids


def members():
    result = []
    for entry in pathlib.Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            _, uids = process_status(entry.name)
        except FileNotFoundError:
            continue
        if UID in uids:
            # A zombie-looking leader can still have live threads. Require the
            # entry to disappear; neither State=Z nor a signal receipt proves it.
            result.append(int(entry.name))
    return result


def drop_identity():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "no_new_privs failed")
    bounding = int(process_status(os.getpid())[0]["CapBnd"], 16)
    for capability in range(bounding.bit_length()):
        if bounding & (1 << capability) and libc.prctl(24, capability, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "clear capability bounding set failed")
    os.setgroups([])
    os.setresgid(UID, UID, UID)
    os.setresuid(UID, UID, UID)

    class Header(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

    class Data(ctypes.Structure):
        _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32), ("inheritable", ctypes.c_uint32)]

    header, data = Header(0x20080522, 0), (Data * 2)()
    if libc.capset(ctypes.byref(header), ctypes.byref(data)) != 0:
        raise OSError(ctypes.get_errno(), "clear capabilities failed")
    fields, uids = process_status(os.getpid())
    if (uids != [UID] * 4 or [int(value) for value in fields["Gid"].split()] != [UID] * 4
            or fields["NoNewPrivs"].strip() != "1" or fields["Groups"].strip()
            or any(int(fields[key], 16) for key in ("CapInh", "CapPrm", "CapEff", "CapAmb", "CapBnd"))):
        raise RuntimeError("dedicated UID privilege drop was not confirmed")


def owned(control):
    value = OWNER.lstat()
    if not stat.S_ISREG(value.st_mode) or value.st_uid != 0 or value.st_mode & 0o077:
        raise RuntimeError("invalid dedicated UID ownership")
    if OWNER.read_text() != control:
        raise RuntimeError("dedicated UID belongs to another controller")


def group_control(action, control, group, load_spec=None, workspace=None):
    if os.geteuid() != 0:
        raise RuntimeError("root UID controller required")
    trusted("/run")
    if action == "prepare":
        if pwd.getpwuid(UID).pw_name != "aries-agent":
            raise RuntimeError("dedicated agent account required")
        workspace = pathlib.Path(workspace)
        if workspace.is_symlink() or not workspace.is_dir() or str(workspace.resolve()) != str(workspace):
            raise RuntimeError("invalid workspace")
        os.mkdir(control, 0o700)
        with open(control + "/lock", "x"):
            pass
        # O_EXCL reserves this UID before any process may be admitted. A second
        # group cannot terminate the first group's processes or reuse its UID.
        pathlib.Path(control, "claim-attempted").touch(mode=0o600, exist_ok=False)
        descriptor = os.open(OWNER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as output:
            output.write(control)
        if members():
            OWNER.unlink()
            raise RuntimeError("dedicated agent identity already active")
        for root, dirs, files in os.walk(workspace, followlinks=False):
            os.chown(root, UID, UID, follow_symlinks=False)
            for name in dirs + files:
                os.chown(os.path.join(root, name), UID, UID, follow_symlinks=False)
        print("ARIES_UID_PREPARED", flush=True)
        return

    if action not in ("exec", "stop"):
        raise RuntimeError("invalid UID control operation")
    # Failure before claiming the UID admitted no process. Never kill an
    # unrelated UID when a partially prepared controller does not own it.
    if action == "stop" and not OWNER.exists():
        if pathlib.Path(control, "claim-attempted").exists():
            raise RuntimeError("dedicated UID ownership disappeared after claim")
        print("ARIES_GROUP_EMPTY", flush=True)
        return
    owned(control)
    trusted(control)
    with open(control + "/lock", "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "exec":
            if os.path.exists(control + "/revoked"):
                raise RuntimeError("agent admission revoked")
            spec = load_spec()
            os.chdir(spec["dir"])
            # The admission lock remains held through the complete privilege
            # drop. Stop cannot miss a root launcher that changes UID later.
            drop_identity()
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "USER": "aries-agent", "LOGNAME": "aries-agent"}
            env.update(spec.get("env") or {})
            fcntl.flock(lock, fcntl.LOCK_UN)
            os.execvpe(spec["path"], [spec["path"]] + (spec.get("args") or []), env)

        admission_error = None
        try:
            # Admission checks existence only. An empty marker needs no data
            # blocks, and an existing marker remains valid when the disk is full.
            with open(control + "/revoked", "a"):
                pass
        except OSError as error:
            admission_error = error
            print("ARIES_UID_STOP_DIAGNOSTIC " + json.dumps({
                "operation": "close_admission", "errno": error.errno,
                "error_class": type(error).__name__}), file=sys.stderr, flush=True)
        deadline = time.monotonic() + 10
        rounds = 0
        while members():
            if time.monotonic() >= deadline:
                raise TimeoutError("dedicated UID processes remain present")
            child = os.fork()
            if child == 0:
                try:
                    drop_identity()
                    try:
                        os.kill(-1, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    os._exit(0)
                except BaseException:
                    os._exit(1)
            _, status = os.waitpid(child, 0)
            if status != 0:
                raise RuntimeError("dedicated UID stop helper did not exit successfully")
            rounds += 1
            time.sleep(0.02)
        if admission_error is not None:
            # Terminating our UID is still useful, but future admission is not
            # closed. Never turn this into a positive isolation receipt.
            raise RuntimeError("dedicated UID stopped but admission closure is unconfirmed") from admission_error
        evidence = {"schema_version": 1, "mode": "dedicated_uid", "uid": UID,
                    "admission_closed": True, "signal_rounds": rounds,
                    "remaining_processes": 0, "termination_confirmed": True}
        try:
            pathlib.Path(control, "termination.json").write_text(json.dumps(evidence))
        except OSError as error:
            # This file is diagnostic; the locked admission and empty UID scan
            # above establish the stop result independently of storage health.
            print("ARIES_UID_STOP_DIAGNOSTIC " + json.dumps({
                "operation": "write_termination_evidence", "errno": error.errno,
                "error_class": type(error).__name__}), file=sys.stderr, flush=True)
        print("ARIES_GROUP_EMPTY", flush=True)


if __name__ == "__main__":
    action, control, group = sys.argv[1:4]
    group_control(action, control, group, lambda: json.loads(sys.argv[4]),
                  sys.argv[4] if action == "prepare" else None)
