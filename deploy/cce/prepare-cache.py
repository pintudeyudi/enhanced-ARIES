#!/usr/bin/env python3
"""Verify imported image digests and their node-local CRI tags.

Run only on the target Linux CCE node after `ctr -n k8s.io images import`.
No registry credential or cluster configuration is read by this script.
"""
import argparse
import json
from pathlib import Path
import subprocess

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--image-lock', type=Path, required=True)
parser.add_argument('--profiles', type=Path, default=Path(__file__).parent / 'profiles')
args = parser.parse_args()
refs = set(json.loads(args.image_lock.read_text()).values())
for path in args.profiles.glob('*.json'):
    profile = json.loads(path.read_text())
    if profile['agent_type'] == 'jiuwenswarm':
        refs.add(profile['harness']['jiuwen_image'])
refs.add('ghcr.io/openclaw/openclaw:2026.7.1@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c')
raw = subprocess.check_output(['ctr', '-n', 'k8s.io', 'images', 'ls'], text=True)
found = {fields[0]: (fields[1], fields[2]) for line in raw.splitlines()[1:] if len(fields := line.split()) >= 3}
for ref in sorted(refs):
    source, digest = ref.split('@')
    if source not in found or found[source][1] != digest or found[source][0] not in (
        'application/vnd.oci.image.index.v1+json', 'application/vnd.oci.image.manifest.v1+json',
        'application/vnd.docker.distribution.manifest.list.v2+json', 'application/vnd.docker.distribution.manifest.v2+json'):
        raise SystemExit('Imported tag is absent or differs from its verified lock: ' + source)
    # CCE CRI can fail canonical digest aliases after an unsuccessful registry
    # lookup. Offline mode deliberately uses this already-verified local tag.
    # Do not alter registry configuration or restart the node runtime.
    result = subprocess.run(['crictl', 'inspecti', source], capture_output=True, text=True, check=True)
    status = json.loads(result.stdout)['status']
    if not status.get('id'):
        raise SystemExit('CRI has no runtime image for verified tag: ' + source)
print('Verified CRI references prepared:', len(refs))
