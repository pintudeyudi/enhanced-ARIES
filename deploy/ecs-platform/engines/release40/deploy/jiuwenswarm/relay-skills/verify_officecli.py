"""UID60000, no-network fixture for the single OfficeCLI image overlay."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

OUT = Path('/output')
SKILLS = Path('/opt/jiuwenswarm/jiuwenswarm/resources/agent/workspace/skills')
XLSX = SKILLS / 'xlsx-craft'
PIN = 'f78563abc13cf70dcd420644019d2f11dc36ea2957ac738613a6911d652b5541'
sha = lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
record = {'status': 'RUNNING', 'steps': [], 'uid': os.getuid(), 'scope': 'Public XLSX read fixture; no real case score.'}


def run(name, args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=60)
    for suffix, value in (('stdout', result.stdout), ('stderr', result.stderr)):
        (OUT / (name + '.' + suffix)).write_text(value)
    record['steps'].append({'name': name, 'exit_code': result.returncode,
        'stdout_sha256': sha(OUT / (name + '.stdout')), 'stderr_sha256': sha(OUT / (name + '.stderr'))})
    assert result.returncode == 0, name
    return result.stdout


try:
    assert os.getuid() == 60000
    binary = Path('/usr/local/bin/officecli')
    assert shutil.which('officecli') == str(binary)
    assert stat.S_IMODE(binary.stat().st_mode) == 0o555 and binary.stat().st_uid == 0
    assert sha(binary) == sha(SKILLS / 'common_binary/linux/officecli-x64') == PIN
    os.environ['HOME'] = '/tmp/officecli-home'
    Path(os.environ['HOME']).mkdir()
    version = run('version', ['officecli', '--version']).strip()
    assert version == '1.0.142'
    run('help-xlsx', ['officecli', 'help', 'xlsx'])
    preflight = json.loads(run('check-env', [sys.executable, '-B', str(XLSX / 'scripts/env/check_env.py'),
                                           '--expected-os', 'linux', '--json']))
    assert preflight['ok'] and preflight['status'] == 'OK' and not preflight['installActions']
    assert all(row['ok'] for row in preflight['checks'])
    before = sha('/source.xlsx')
    wrapper = XLSX / 'scripts/officecli/invoke_officecli.py'
    run('workbook', [sys.executable, '-B', str(wrapper), '--expected-os', 'linux', 'export-workbook-json',
                     '--file-path', '/source.xlsx', '--output-path', str(OUT / 'workbook.json')])
    run('range', [sys.executable, '-B', str(wrapper), '--expected-os', 'linux', 'export-range-json',
                  '--file-path', '/source.xlsx', '--range-path', '/Sheet1/A1:C3', '--output-path', str(OUT / 'range.json')])
    run('records', [sys.executable, '-B', str(XLSX / 'scripts/officecli/officecli_range_to_rows.py'),
                    '--input-json', str(OUT / 'range.json'), '--records', '--typed', '--output-path', str(OUT / 'records.json')])
    records = json.loads((OUT / 'records.json').read_text())
    assert records == [{'岗位': '采购员', '权限': '只读', '数量': 12}, {'岗位': '主管', '权限': '审核', '数量': 34}]
    assert all(type(row['数量']) is int for row in records)
    range_result = json.loads((OUT / 'range.json').read_text())
    workbook = json.loads((OUT / 'workbook.json').read_text())
    assert range_result['success'] and workbook['success']
    assert range_result['data']['matches'] == workbook['data']['matches'] == 1
    expected = {'A1': ('岗位', 'String'), 'B1': ('权限', 'String'), 'C1': ('数量', 'String'),
                'A2': ('采购员', 'String'), 'B2': ('只读', 'String'), 'C2': ('12', 'Number'),
                'A3': ('主管', 'String'), 'B3': ('审核', 'String'), 'C3': ('34', 'Number')}
    cells = range_result['data']['results'][0]['children']
    assert len(cells) == 9
    assert {c['path'].removeprefix('/Sheet1/'): (c['text'], c['format']['type']) for c in cells} == expected
    sheet = workbook['data']['results'][0]['children'][0]
    assert sheet['path'] == '/Sheet1' and sheet['childCount'] == 3
    assert {c['path'].removeprefix('/Sheet1/'): (c['text'], c['format']['type'])
            for row in sheet['children'] for c in row['children']} == expected
    assert sha('/source.xlsx') == before
    inherited = ['/opt/jiuwenswarm/aries-patches.json', '/opt/aries-template/start.sh',
                 '/opt/aries-template/verify-office.py', '/opt/aries-skills/relay-skills-manifest.json',
                 '/opt/aries-skills/docx-dependencies.json']
    record.update(status='PASS_INSTALLED_OFFICECLI_XLSX_READ', actual_version=version, binary_sha256=sha(binary),
                  binary_path=str(binary), binary_mode='0555', environment_checks=preflight['checks'],
                  source_workbook_sha256=before, source_unchanged=True,
                  inherited_hashes={p: sha(p) for p in inherited},
                  output_sha256={name: sha(OUT / name) for name in ('workbook.json', 'range.json', 'records.json')})
except BaseException as error:
    record.update(status='FAIL', error_class=type(error).__name__, error=str(error))
    raise
finally:
    (OUT / 'evidence.json').write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'status': record['status'], 'actual_version': record.get('actual_version')}))
