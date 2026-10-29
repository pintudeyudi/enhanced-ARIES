"""Bounded output inventory; invoked only after native Harness/Bridge isolation."""
import hashlib
import json
import os
import pathlib
import stat
import sys

MAX_FILES = 128
MAX_FILE_BYTES = 64 << 20
MAX_TOTAL_BYTES = 128 << 20
MAX_ENTRIES = 4096
EXCLUDED_DIRECTORIES = {"__pycache__", "node_modules", "venv", "env"}


def capture(workspace):
    if not workspace.is_dir() or workspace.is_symlink() or workspace.resolve(strict=True) != workspace:
        raise ValueError("output must be a real absolute directory")
    files = []
    total = 0
    entries = 0

    def fail_scan(error):
        raise error

    for directory, subdirectories, names in os.walk(workspace, followlinks=False, onerror=fail_scan):
        entries += len(subdirectories) + len(names)
        if entries > MAX_ENTRIES or len(pathlib.Path(directory).relative_to(workspace).parts) > 32:
            raise ValueError("output inventory directory count or depth exceeds limit")
        subdirectories[:] = [name for name in subdirectories
                             if not name.startswith(".") and name not in EXCLUDED_DIRECTORIES]
        for name in subdirectories:
            if pathlib.Path(directory, name).is_symlink():
                raise ValueError("output inventory refuses symlink directories")
        for name in sorted(names):
            if name.startswith(".") or (pathlib.Path(directory) == workspace and name == "README.md"):
                continue
            candidate = pathlib.Path(directory, name)
            relative = candidate.relative_to(workspace).as_posix()
            if len(relative) > 1024 or any(char in relative for char in "\\\x00\r\n"):
                raise ValueError("output filename is unsupported")
            info = candidate.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("output must contain regular files without links")
            if len(files) >= MAX_FILES or info.st_size > MAX_FILE_BYTES:
                raise ValueError("output count or individual size exceeds capture limit")
            total += info.st_size
            if total > MAX_TOTAL_BYTES:
                raise ValueError("output total size exceeds capture limit")
            digest = hashlib.sha256()
            read_size = 0
            descriptor = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as source:
                opened = os.fstat(source.fileno())
                if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                    raise ValueError("output changed during inventory")
                for block in iter(lambda: source.read(1 << 20), b""):
                    read_size += len(block)
                    if read_size > info.st_size:
                        raise ValueError("output grew during inventory")
                    digest.update(block)
                if read_size != info.st_size:
                    raise ValueError("output size changed during inventory")
            files.append({"path": relative, "size_bytes": read_size, "sha256": digest.hexdigest()})
    return sorted(files, key=lambda item: item["path"])


def main():
    result = {"schema_version": 1, "complete": False, "files": [], "error": ""}
    try:
        result["files"] = capture(pathlib.Path(sys.argv[1]))
        result["complete"] = True
    except (OSError, ValueError) as exc:
        result["error"] = str(exc)
    destination = pathlib.Path(sys.argv[2])
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with destination.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, sort_keys=True)
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
