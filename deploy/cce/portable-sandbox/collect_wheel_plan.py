#!/usr/bin/env python3
"""Inspect a mounted native image with its Python (read-only; no downloads)."""
import email
import hashlib
import json
import pathlib
import sys
import tomllib
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from urllib.parse import unquote, urlparse

ROOT = pathlib.Path('/opt/jiuwenswarm')
SITE = ROOT / '.venv/lib/python3.12/site-packages'
platforms = [f'manylinux_2_{n}_aarch64' for n in range(36, 16, -1)] + ['manylinux2014_aarch64', 'linux_aarch64']
tags = list(cpython_tags((3, 12), platforms=platforms)) + list(compatible_tags((3, 12), 'cp312', platforms))
ranks = {v: i for i, v in enumerate(tags)}
lock = tomllib.loads((ROOT / 'uv.lock').read_text())
by = {(canonicalize_name(v['name']), v['version']): v for v in lock['package']}
result = {'schema': 1, 'python': 'CPython 3.12', 'architecture': 'aarch64',
          'libc': 'glibc >= 2.36', 'validated_on_arm': False,
          'source_uv_lock_sha256': hashlib.sha256((ROOT/'uv.lock').read_bytes()).hexdigest(),
          'wheels': [], 'installed_source_packages': [], 'missing_wheels': []}
for info in sorted(SITE.glob('*.dist-info')):
    meta = email.message_from_string((info / 'METADATA').read_text())
    name, version = meta['Name'], meta['Version']
    package = by[(canonicalize_name(name), version)]
    record = {'name': name, 'version': version}
    if 'git' in package['source'] or 'editable' in package['source']:
        result['installed_source_packages'].append({**record, 'source': package['source'], 'dist_info': info.name})
        continue
    choices = []
    for w in package.get('wheels', []):
        filename = unquote(urlparse(w['url']).path.rsplit('/', 1)[-1])
        _, _, _, wt = parse_wheel_filename(filename)
        matching = [ranks[t] for t in wt if t in ranks]
        if matching:
            choices.append((min(matching), filename, w))
    if choices:
        _, filename, wheel = sorted(choices)[0]
        result['wheels'].append({**record, 'filename': filename, 'url': wheel['url'],
                                 'sha256': wheel['hash'].removeprefix('sha256:'), 'bytes': wheel.get('size')})
    else:
        result['missing_wheels'].append({**record, 'source': package['source'], 'sdist': package.get('sdist')})
json.dump(result, sys.stdout, indent=2)
print()
