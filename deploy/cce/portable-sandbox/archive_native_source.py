#!/usr/bin/env python3
"""Archive original Python sources and patches, excluding x86 interpreter/libs."""
import argparse
import csv
import email
import hashlib
import json
from pathlib import Path
import tarfile


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('image_root', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    root = args.image_root.resolve()
    site = root/'opt/jiuwenswarm/.venv/lib/python3.12/site-packages'
    selected = set()
    source = root/'opt/jiuwenswarm'
    for base in (source, root/'opt/aries-template'):
        for p in base.rglob('*'):
            relative = p.relative_to(base)
            if any(v in ('.venv','.git','__pycache__') for v in relative.parts) or p.name == '.env':
                continue
            if p.is_file():
                selected.add(p)
    distributions = {'jiuwenswarm', 'openjiuwen', 'openjiuwen-runtime-foundation', 'openjiuwen-deepsearch', 'jieba'}
    found = set()
    for info in site.glob('*.dist-info'):
        meta = email.message_from_string((info/'METADATA').read_text())
        if meta['Name'] not in distributions:
            continue
        found.add(meta['Name'])
        for row in csv.reader((info/'RECORD').read_text().splitlines()):
            p = (site/row[0]).resolve()
            if not p.is_relative_to(source) or not p.is_file():
                raise ValueError('source RECORD escaped native root or missing file')
            if '__pycache__' in p.parts or p.suffix == '.pyc':
                continue
            selected.add(p)
    if found != distributions:
        raise ValueError('source distribution missing')
    manifest = []
    args.destination.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(args.destination, 'w:gz') as archive:
        for p in sorted(selected):
            if p.is_symlink() or p.suffix in ('.so','.dll','.dylib','.pyd'):
                raise ValueError('unexpected native file or symlink in source payload')
            data = p.read_bytes()
            if data.startswith(b'\x7fELF'):
                raise ValueError('ELF binary in source payload')
            name = p.relative_to(root).as_posix()
            item = archive.gettarinfo(str(p), arcname=name)
            item.uid = item.gid = 0
            item.uname = item.gname = 'root'
            item.mode &= ~0o022
            with p.open('rb') as f:
                archive.addfile(item, f)
            manifest.append({'path': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
    proof = {'schema':1, 'contains_elf':False, 'validated_on_arm':False,
             'source_distributions': sorted(found), 'files': manifest,
             'archive_sha256': hashlib.sha256(args.destination.read_bytes()).hexdigest()}
    args.destination.with_suffix('.manifest.json').write_text(json.dumps(proof,indent=2)+'\n')
    print(json.dumps({'files':len(manifest),'bytes':args.destination.stat().st_size,'sha256':proof['archive_sha256']}))

if __name__ == '__main__':
    main()
