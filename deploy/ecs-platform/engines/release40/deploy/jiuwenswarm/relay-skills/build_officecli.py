"""ECS-only image10: add one pinned OfficeCLI binary to validated image9."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

BASE_TAG = 'aries-jiuwenswarm:0.2.3-e2c9d519-image9-relayskills1'
BASE_ID = 'sha256:d69bf647d8123579bbe79d7cead2ce2c58c969ef8d12620e6b89921242f1776d'
BASE_VALIDATION_SHA = 'f8116904269f1cf62e19b2418bd7c6e29a75587d92b5b6d3bbd72a85f262f5df'
BINARY_SHA = 'f78563abc13cf70dcd420644019d2f11dc36ea2957ac738613a6911d652b5541'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def reference(path):
    return {'path': str(path.resolve()), 'sha256': sha(path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--base-build', type=Path, required=True)
    parser.add_argument('--base-validation', type=Path, required=True)
    parser.add_argument('--fixture-xlsx', type=Path, required=True)
    parser.add_argument('--fixture-receipt', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--tag', default='aries-jiuwenswarm:0.2.3-e2c9d519-image10-officecli1')
    args = parser.parse_args()
    assert sys.platform.startswith('linux') and os.geteuid() == 0, 'authorized ECS only'
    assert sha(args.binary) == BINARY_SHA
    assert sha(args.base_validation) == BASE_VALIDATION_SHA
    old_build = json.loads(args.base_build.read_text())
    old_validation = json.loads(args.base_validation.read_text())
    assert old_build['image_id'] == old_validation['image_id'] == BASE_ID
    assert old_validation['build_receipt_sha256'] == sha(args.base_build)
    assert old_validation['status'] == 'PASS_IMAGE9_NATIVE_SKILLS269_AND_INSTALLED_DOCX'
    fixture_origin = json.loads(args.fixture_receipt.read_text())
    assert fixture_origin['status'] == 'PASS_COMMANDS_AWAITING_RECORD_CONTENT_CHECK'
    assert sha(args.fixture_xlsx) == fixture_origin['source_workbook_sha256']
    inspect = lambda value: json.loads(subprocess.check_output(['docker', 'image', 'inspect', value]))[0]
    base = inspect(BASE_TAG)
    assert base['Id'] == BASE_ID
    assert subprocess.run(['docker', 'image', 'inspect', args.tag], capture_output=True).returncode != 0
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=False)
    context = args.output / 'context'
    context.mkdir()
    shutil.copyfile(args.binary, context / 'officecli')
    (context / 'Dockerfile').write_text(
        'FROM ' + BASE_TAG + '\nCOPY --chown=0:0 --chmod=0555 officecli /usr/local/bin/officecli\n')
    build = {'status': 'RUNNING', 'base_image_id': BASE_ID, 'image_tag': args.tag,
             'base_build': reference(args.base_build), 'base_validation': reference(args.base_validation),
             'binary': reference(args.binary), 'destination': '/usr/local/bin/officecli', 'mode': '0555',
             'recipe_sha256': sha(context / 'Dockerfile'), 'builder_sha256': sha(__file__),
             'network': 'none', 'model_calls': 0, 'cloud_calls': 0,
             'scope': 'One binary overlay; image9 skills, runtime and native validation inherited by immutable base.'}
    for key in ('skills_manifest_sha256', 'skill_count', 'office_patch_recipe_sha256', 'docx_dependency_receipt_sha256'):
        build[key] = old_build[key]
    try:
        with (args.output / 'build.log').open('wb') as log:
            subprocess.run(['docker', 'buildx', 'build', '--load', '--pull=false', '--network=none',
                            '--progress=plain', '-t', args.tag, str(context)],
                           stdout=log, stderr=subprocess.STDOUT, check=True, timeout=300)
        image = inspect(args.tag)
        assert image['Config'] == base['Config'], 'runtime configuration changed'
        assert image['RootFS']['Layers'][:-1] == base['RootFS']['Layers'], 'expected exactly one added layer'
        assert inspect(BASE_TAG)['Id'] == BASE_ID and sha(args.binary) == BINARY_SHA
        build.update(status='PASS_SKILL_IMAGE_BUILD_ONLY', image_id=image['Id'], image_size_bytes=image['Size'],
                     base_layers_unchanged=True, added_layer=image['RootFS']['Layers'][-1], runtime_config_unchanged=True)
    except BaseException as error:
        build.update(status='FAIL', error_class=type(error).__name__)
        raise
    finally:
        (args.output / 'build.json').write_text(json.dumps(build, indent=2) + '\n')

    verifier = Path(__file__).with_name('verify_officecli.py')
    fixture = args.output / 'verify_officecli.py'
    shutil.copyfile(verifier, fixture)
    fixture.chmod(0o444)
    output = args.output / 'fixture'
    output.mkdir(mode=0o755)
    os.chown(output, 60000, 60000)
    name = 'aries-image10-officecli-' + uuid.uuid4().hex[:12]
    validation = {'status': 'RUNNING', 'image_id': build['image_id'], 'build_receipt_sha256': sha(args.output / 'build.json'),
                  'base_validation': reference(args.base_validation), 'fixture_source': reference(args.fixture_xlsx),
                  'verifier_sha256': sha(verifier), 'uid': 60000, 'network': 'none',
                  'model_calls': 0, 'cloud_calls': 0, 'started_at': datetime.now(timezone.utc).isoformat()}
    try:
        with (args.output / 'fixture.log').open('wb') as log:
            result = subprocess.run(['docker', 'run', '--rm', '--name', name, '--label', 'aries.fixture=' + name,
                '--network=none', '--read-only', '--user=60000:60000', '--cap-drop=ALL', '--security-opt=no-new-privileges',
                '--cpus=1', '--memory=768m', '--tmpfs=/tmp:rw,nosuid,nodev,uid=60000,gid=60000,size=64m', '--workdir=/tmp',
                '-v', str(fixture.resolve()) + ':/fixture.py:ro', '-v', str(args.fixture_xlsx.resolve()) + ':/source.xlsx:ro',
                '-v', str(output.resolve()) + ':/output', '--entrypoint', '/opt/jiuwenswarm/.venv/bin/python',
                build['image_id'], '-B', '-I', '/fixture.py'], stdout=log, stderr=subprocess.STDOUT, timeout=180)
        validation['exit_code'] = result.returncode
        assert result.returncode == 0, 'OfficeCLI fixture failed'
        observed = json.loads((output / 'evidence.json').read_text())
        assert observed['status'] == 'PASS_INSTALLED_OFFICECLI_XLSX_READ'
        assert observed['source_workbook_sha256'] == sha(args.fixture_xlsx)
        expected = {**old_validation['installed_hashes'],
                    '/opt/aries-skills/relay-skills-manifest.json': old_build['skills_manifest_sha256'],
                    '/opt/aries-skills/docx-dependencies.json': old_build['docx_dependency_receipt_sha256']}
        assert observed['inherited_hashes'] == expected
        validation.update(status='PASS_IMAGE10_OFFICECLI_XLSX_READ', actual_version=observed['actual_version'],
                          fixture_validation=reference(output / 'evidence.json'), inherited_metadata_unchanged=True,
                          inherited_native_269_validation='same image9 layers; not rerun')
    except BaseException as error:
        validation.update(status='FAIL', error_class=type(error).__name__)
        raise
    finally:
        present = subprocess.run(['docker', 'container', 'inspect', name], capture_output=True)
        if present.returncode == 0:
            assert json.loads(present.stdout)[0]['Config']['Labels']['aries.fixture'] == name
            subprocess.run(['docker', 'rm', '-f', name], check=True, stdout=subprocess.DEVNULL)
        validation.update(container_cleanup_confirmed=subprocess.run(['docker', 'inspect', name], capture_output=True).returncode != 0,
                          log_sha256=sha(args.output / 'fixture.log'), finished_at=datetime.now(timezone.utc).isoformat())
        (args.output / 'validation.json').write_text(json.dumps(validation, indent=2) + '\n')
    assert validation['container_cleanup_confirmed']
    ready = {'status': 'READY_FOR_SEPARATE_PUBLICATION', 'image_id': build['image_id'], 'local_tag': args.tag,
             'proposed_registry_tag': 'swr.cn-southwest-2.myhuaweicloud.com/benchmark-zhoutao/' + args.tag,
             'build': reference(args.output / 'build.json'), 'validation': reference(args.output / 'validation.json'),
             'validation_status': validation['status'], 'published': False, 'template_created': False,
             'profiles_modified': False, 'scope': 'Image-only readiness; cloud acceptance and real case scoring separate.'}
    (args.output / 'publication-ready.json').write_text(json.dumps(ready, indent=2) + '\n')
    print(json.dumps(ready, indent=2))


if __name__ == '__main__':
    main()
