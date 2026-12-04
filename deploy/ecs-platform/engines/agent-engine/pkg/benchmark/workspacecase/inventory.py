"""Inventory stopped candidate outputs. No task input or private grader is read."""
import hashlib
import json
from pathlib import Path
import stat
import sys

root = Path(sys.argv[1])
record = {"schema_version": 1, "complete": False, "files": []}
try:
    if root.is_symlink():
        raise ValueError("output root is a symlink")
    total = 0
    for item in sorted(root.rglob("*")):
        info = item.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("output contains a nonregular file")
        if len(record["files"]) >= 512 or info.st_size > 64 << 20:
            raise ValueError("output count or per-file capture bound exceeded")
        total += info.st_size
        if total > 512 << 20:
            raise ValueError("output total capture bound exceeded")
        with item.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        record["files"].append({"path": item.relative_to(root).as_posix(), "size_bytes": info.st_size, "sha256": digest})
    record["complete"] = True
except (OSError, ValueError) as exc:
    record["error"] = str(exc)
print(json.dumps(record, ensure_ascii=False))
raise SystemExit(0 if record["complete"] else 1)
