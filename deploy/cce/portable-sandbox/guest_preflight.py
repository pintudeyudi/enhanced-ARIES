#!/usr/bin/env python3
"""Read-only ARM/native worker prerequisites, never a cloud acceptance test."""
import ctypes
import hashlib
import importlib
import json
import os
from pathlib import Path
import platform
import pwd
import shutil
import sys

REVISION = 'e2c9d519498080e249e34f16a80c8c97f0cd1962'
LOCK = 'f28fbbd9b208bcf4f6e421818969ed2b6570f0648bed25c2ed15ee5bd551e5c9'
checks = []


def check(name, fn, required=True):
    try:
        value = fn()
        checks.append({'name': name, 'ok': bool(value), 'required': required})
    except Exception as e:
        checks.append({'name': name, 'ok': False, 'required': required, 'error_type': type(e).__name__})


def trusted(path):
    p = Path(path)
    for item in [p] + list(p.parents):
        st = item.stat()
        if st.st_uid != 0 or st.st_mode & 0o022:
            return False
    return True


def patches_match():
    source = Path('/opt/jiuwenswarm')
    proof = json.loads((source/'aries-patches.json').read_text())
    if proof['revision'] != REVISION or proof['uv_lock_sha256'] != LOCK:
        return False
    if proof['base_build_sha256'] != hashlib.sha256((source/'aries-build.json').read_bytes()).hexdigest():
        return False
    for patch in proof['patches']:
        p = Path(patch['patch_file'])
        if not trusted(p) or hashlib.sha256(p.read_bytes()).hexdigest() != patch['patch_sha256']:
            return False
        for name, hashes in patch['files'].items():
            p = Path(name)
            if not trusted(p) or hashlib.sha256(p.read_bytes()).hexdigest() != hashes['after_sha256']:
                return False
    return True


def glibc_ok():
    fn = ctypes.CDLL(None).gnu_get_libc_version
    fn.restype = ctypes.c_char_p
    return tuple(map(int, fn().decode().split('.'))) >= (2,36)


check('linux_aarch64', lambda: sys.platform == 'linux' and platform.machine() in ('aarch64','arm64'))
check('glibc_at_least_2_36', glibc_ok)
check('cpython_3_12', lambda: platform.python_implementation()=='CPython' and sys.version_info[:2]==(3,12))
check('native_python_path', lambda: sys.executable == '/opt/jiuwenswarm/.venv/bin/python')
check('agent_uid_gid_60000', lambda: pwd.getpwuid(60000).pw_gid == 60000)
check('root_owned_native_tree', lambda: trusted('/opt/jiuwenswarm') and trusted(sys.executable) and trusted(Path(sys.executable).resolve()))
check('original_uv_lock', lambda: hashlib.sha256(Path('/opt/jiuwenswarm/uv.lock').read_bytes()).hexdigest()==LOCK)
check('original_native_patches', patches_match)
for name in ['aiohttp', 'openjiuwen.core.sys_operation.local.fs_operation',
             'openjiuwen.core.sys_operation.local.shell_operation',
             'openjiuwen.core.sys_operation.local.aries_process_observer']:
    check('import:'+name, lambda n=name: importlib.import_module(n) is not None)
for name in ['bash','sh','python3','find','ls','cp','mkdir']:
    check('command:'+name, lambda n=name: shutil.which(n) is not None)
for name in ['node','npm','libreoffice','soffice','pdftoppm']:
    check('optional_command:'+name, lambda n=name: shutil.which(n) is not None, required=False)
check('cgroup_v2_mounted', lambda: Path('/sys/fs/cgroup/cgroup.controllers').exists())
check('proc_mounted', lambda: Path('/proc/self/status').exists())
check('workspace_exists', lambda: Path('/workspace/aries-case').is_dir())
passed = all(v['ok'] for v in checks if v['required'])
print(json.dumps({'schema':1, 'status':'READONLY_PREREQUISITES_PASS' if passed else 'BLOCKED',
                  'architecture':platform.machine(), 'checks':checks,
                  'provider_lifecycle_verified':False, 'cgroup_delegation_verified':False,
                  'real_tool_execution_verified':False, 'arm_performance_verified':False}, indent=2))
raise SystemExit(0 if passed else 1)
