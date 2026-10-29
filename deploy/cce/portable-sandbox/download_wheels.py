#!/usr/bin/env python3
"""Download immutable lock entries only; never install or execute packages."""
import argparse
import concurrent.futures
import hashlib
import json
import pathlib
import urllib.parse
import urllib.request


def main():
    p = argparse.ArgumentParser()
    p.add_argument('plan', type=pathlib.Path)
    p.add_argument('destination', type=pathlib.Path)
    args = p.parse_args()
    plan = json.loads(args.plan.read_text())
    dest = args.destination
    dest.mkdir(parents=True, exist_ok=True)
    records = list(plan['wheels'])
    for row in plan['missing_wheels']:
        s = row.get('sdist')
        if s:
            records.append(dict(name=row['name'], version=row['version'], url=s['url'],
                                filename=urllib.parse.urlparse(s['url']).path.rsplit('/',1)[-1],
                                sha256=s['hash'].split(':',1)[1], bytes=s['size'], source_distribution=True))
    def fetch(row):
        row = dict(row)
        try:
            u = urllib.parse.urlparse(row['url'])
            if u.scheme != 'https' or u.hostname != 'files.pythonhosted.org' or pathlib.Path(row['filename']).name != row['filename']:
                raise ValueError('unexpected package origin/name')
            path = dest / row['filename']
            if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != row['sha256']:
                with urllib.request.urlopen(row['url'], timeout=120) as r:
                    data = r.read()
                if hashlib.sha256(data).hexdigest() != row['sha256'] or len(data) != row['bytes']:
                    raise ValueError('locked size/hash mismatch')
                path.with_suffix(path.suffix+'.part').write_bytes(data)
                path.with_suffix(path.suffix+'.part').replace(path)
            row['status'] = 'downloaded_hash_verified_not_arm_executed'
        except Exception as e:
            row['status'] = 'missing'
            row['error_type'] = type(e).__name__
        return row
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(fetch, records))
    result = {'schema': 1, 'validated_on_arm': False, 'files': receipts,
              'complete': all(r['status'] != 'missing' for r in receipts)}
    (dest.parent/'download-receipt.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps({'files': len(receipts), 'complete': result['complete'],
                      'missing': [r['name'] for r in receipts if r['status']=='missing']}))
    return 0 if result['complete'] else 1

if __name__ == '__main__':
    raise SystemExit(main())
