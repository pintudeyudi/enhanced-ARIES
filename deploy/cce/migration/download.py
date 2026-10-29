#!/usr/bin/env python3
"""Download a private transfer manifest over HTTPS and verify exact file hashes.

The input contains temporary read credentials. Do not commit it or log its URLs.
This command downloads files only; it never extracts, installs, or runs them.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


def validate(manifest):
    entries = manifest.get('files')
    if manifest.get('schema') != 1 or not isinstance(entries, list) or not entries:
        raise ValueError('invalid or empty transfer manifest')
    names = set()
    for entry in entries:
        name = entry.get('name', '')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', name) or name in names or name in ('.', '..'):
            raise ValueError('invalid or duplicate file name')
        names.add(name)
        if type(entry.get('size')) is not int or entry['size'] < 0:
            raise ValueError('invalid file size')
        if not re.fullmatch(r'[0-9a-f]{64}', entry.get('sha256', '')):
            raise ValueError('invalid SHA256')
        url = urllib.parse.urlparse(entry.get('url', ''))
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.fragment:
            raise ValueError('download URLs must be credential-free HTTPS origins with signed queries')
    return entries


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def download(manifest, directory, opener=urllib.request.urlopen):
    entries = validate(manifest)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for entry in entries:
        target = directory / entry['name']
        partial = directory / (entry['name'] + '.partial')
        if target.is_symlink() or partial.is_symlink():
            raise ValueError('refusing a symlink at destination')
        if target.exists():
            if target.stat().st_size == entry['size'] and digest(target) == entry['sha256']:
                print('verified existing: ' + entry['name'], flush=True)
                continue
            raise ValueError('existing file differs: ' + entry['name'])
        print('downloading: ' + entry['name'], flush=True)
        count = 0
        h = hashlib.sha256()
        created = False
        try:
            # Exclusive creation prevents following or overwriting a pre-existing path.
            with partial.open('xb') as out:
                created = True
                os.chmod(partial, 0o600)
                with opener(entry['url'], timeout=60) as response:
                    final = urllib.parse.urlparse(response.geturl())
                    if final.scheme != 'https':
                        raise ValueError('insecure redirect refused')
                    for block in iter(lambda: response.read(1024 * 1024), b''):
                        count += len(block)
                        if count > entry['size']:
                            raise ValueError('download exceeded expected size')
                        h.update(block)
                        out.write(block)
            if count != entry['size'] or h.hexdigest() != entry['sha256']:
                raise ValueError('download checksum mismatch')
            partial.rename(target)
        except Exception:
            if created and partial.exists() and not partial.is_symlink():
                partial.unlink()
            raise
        print('verified: ' + entry['name'], flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--manifest', type=Path, required=True)
    p.add_argument('--directory', type=Path, required=True)
    args = p.parse_args()
    try:
        download(json.loads(args.manifest.read_text()), args.directory)
    except urllib.error.HTTPError as exc:
        # Exception str/repr includes the signed URL; never display it.
        p.exit(1, 'OBS download failed with HTTP ' + str(exc.code) + '; check expiry and access.\n')
    except (OSError, ValueError, urllib.error.URLError) as exc:
        p.exit(1, 'Download failed (' + type(exc).__name__ + '); no unverified artifact installed.\n')


if __name__ == '__main__':
    main()
