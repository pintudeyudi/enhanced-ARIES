"""Append the two pinned Office-read fixes; preserve earlier patch targets."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path('/opt/jiuwenswarm')
PATCHES = Path('/opt/aries-template/native-patches')
REVISION = 'e2c9d519498080e249e34f16a80c8c97f0cd1962'
CORE_REVISION = '3460150aa5f319b0b8f84a4ed10eec0a08b0feb1'
LOCK_SHA = 'f28fbbd9b208bcf4f6e421818969ed2b6570f0648bed25c2ed15ee5bd551e5c9'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-image', required=True)
    args = parser.parse_args()
    build_path, destination = ROOT / 'aries-build.json', ROOT / 'aries-patches.json'
    build = json.loads(build_path.read_text())
    assert build['revision'] == REVISION and build['git_dependencies']['agent-core'] == CORE_REVISION
    assert sha(ROOT / 'uv.lock') == build['uv_lock_sha256'] == LOCK_SHA
    previous_sha = sha(destination)
    record = json.loads(destination.read_text())
    assert record['schema_version'] == 1 and record['kind'] == 'aries_native_patch_overlay'
    assert record['native_modified'] is True and record['revision'] == REVISION
    assert record['uv_lock_sha256'] == LOCK_SHA and record['base_build_sha256'] == sha(build_path)
    assert [entry['name'] for entry in record['patches']] == [
        'agent-core-tool-context', 'jiuwenswarm-remote-tools', 'agent-core-process-observation']
    previous_targets = set()
    for entry in record['patches']:
        assert sha(entry['patch_file']) == entry['patch_sha256']
        for target, pins in entry['files'].items():
            assert target not in previous_targets and sha(target) == pins['after_sha256']
            previous_targets.add(target)
    purelib = Path(subprocess.check_output([str(ROOT / '.venv/bin/python'), '-B', '-I', '-c',
        'import sysconfig;print(sysconfig.get_paths()["purelib"])'], text=True).strip())
    assert purelib.is_relative_to(ROOT / '.venv')
    additions = []
    for name, root, revision, expected in [
        ('agent-core-remote-office-read', purelib, CORE_REVISION, 'openjiuwen/harness/tools/filesystem.py'),
        ('jiuwenswarm-remote-office-read', ROOT, REVISION, 'jiuwenswarm/agents/harness/flash/tools/flash_read_tool.py'),
    ]:
        patch = PATCHES / (name + '.patch')
        manifest = json.loads((PATCHES / (name + '.json')).read_text())
        assert manifest['upstream_revision'] == revision and manifest['patch_sha256'] == sha(patch)
        assert set(manifest['files']) == {expected}
        target, pins = root / expected, manifest['files'][expected]
        assert str(target) not in previous_targets and sha(target) == pins['before_sha256']
        subprocess.run(['git', 'apply', '--check', str(patch)], cwd=root, check=True)
        additions.append((root, {'name': name, 'upstream_revision': revision,
            'patch_file': str(patch), 'patch_sha256': sha(patch), 'files': {str(target): pins}}))
    history = PATCHES / 'image8-before-office-aries-patches.json'
    assert not history.exists(), 'office patches already applied'
    shutil.copyfile(destination, history)
    history.chmod(0o444)
    for root, entry in additions:
        subprocess.run(['git', 'apply', entry['patch_file']], cwd=root, check=True)
        for target, pins in entry['files'].items():
            assert sha(target) == pins['after_sha256']
            Path(target).chmod(0o444)
        record['patches'].append(entry)
    assert sha(build_path) == record['base_build_sha256'] and sha(ROOT / 'uv.lock') == LOCK_SHA
    record.update(office_base_image_reference=args.base_image,
                  office_base_patch_manifest_sha256=previous_sha)
    destination.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
    destination.chmod(0o444)
    print(json.dumps({'status': 'OFFICE_READ_PATCHES_INSTALLED',
                      'native_patch_manifest_sha256': sha(destination),
                      'prior_manifest_sha256': sha(history)}))


if __name__ == '__main__':
    main()
