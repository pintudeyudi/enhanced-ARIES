#!/usr/bin/env python3
"""Update the existing CCE console topology; never launch a benchmark.

--frontend-only changes only the stateless dashboard and is safe during runs.
A full update requires an idle executor and holds its persisted admission lock.
"""
import argparse
import copy
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess

from deployment import render

ROOT = Path(__file__).resolve().parent
NS = 'aries-cce'
K = ['kubectl', '-n', NS]
RUNS = Path('/var/lib/aries-cce/runs/console-workspace')


def command(args, data=None, timeout=90):
    p = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(p.stderr[:1500])
    return p.stdout


def read(kind, name, optional=False):
    args = K + ['get', kind, name, '-o', 'json']
    if optional:
        args.append('--ignore-not-found')
    raw = command(args)
    return json.loads(raw) if raw.strip() else None


def apply(obj):
    print(command(K + ['apply', '-f', '-'], json.dumps(obj)).strip(), flush=True)


def rollout(name):
    print(command(K + ['rollout', 'status', 'deployment/' + name, '--timeout=60s'], timeout=70).strip(), flush=True)


def check_idle():
    try:
        with socket.create_connection(('127.0.0.1', 8082), timeout=1):
            raise RuntimeError('Runner is active; wait for cleanup before updating executor')
    except ConnectionRefusedError:
        pass
    for provider in ('agentsphere', 'e2b'):
        for path in Path('/var/lib/aries-cce', provider).glob('*.json'):
            state = json.loads(path.read_text())
            if any(r.get('state') != 'absent' for r in state.get('records', {}).values()):
                raise RuntimeError('Cloud ownership remains active')
    for path in (RUNS / '.console/jobs').glob('*/state.json'):
        if json.loads(path.read_text()).get('status') not in {'succeeded', 'completed', 'failed', 'canceled'}:
            raise RuntimeError('Console run unresolved')


def acquire_admission_lock():
    path = RUNS / '.console/runner.lock'
    try:
        lock = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        owner = (RUNS / '.console').stat()
        os.fchown(lock, owner.st_uid, owner.st_gid)
    except FileExistsError:
        lock = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock)
        raise RuntimeError('An experiment owns the executor lock; wait for confirmed cleanup')
    return lock


def replace_template(before, desired):
    current = read('deployment', 'aries-controller')
    if current['metadata']['uid'] != before['metadata']['uid'] or current['spec']['template'] != before['spec']['template']:
        raise RuntimeError('Controller changed concurrently; refusing to overwrite it')
    if current['spec']['template'] == desired:
        return
    patch = [{'op': 'test', 'path': '/metadata/resourceVersion', 'value': current['metadata']['resourceVersion']},
             {'op': 'replace', 'path': '/spec/template', 'value': desired}]
    print(command(K + ['patch', 'deployment', 'aries-controller', '--type=json', '-p', json.dumps(patch)]).strip(), flush=True)


def legacy_service():
    service = read('service', 'aries-controller')
    if service['spec']['selector'] not in ({'app': 'aries-controller'}, {'app': 'aries-gateway'}):
        raise RuntimeError('Legacy gateway Service has an unexpected selector')
    if service['spec']['selector'] != {'app': 'aries-gateway'}:
        patch = [{'op': 'test', 'path': '/metadata/resourceVersion', 'value': service['metadata']['resourceVersion']},
                 {'op': 'replace', 'path': '/spec/selector', 'value': {'app': 'aries-gateway'}}]
        command(K + ['patch', 'service', 'aries-controller', '--type=json', '-p', json.dumps(patch)])
    return {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'aries-controller', 'namespace': NS},
            'spec': {**service['spec'], 'selector': {'app': 'aries-gateway'}}}


def repin_native(controller, previous_sha, target_sha):
    """Upgrade one known immutable binary pin; leave the live object untouched."""
    if not all(re.fullmatch(r'[0-9a-f]{64}', value or '') for value in (previous_sha, target_sha)):
        raise ValueError('Native upgrade requires exact previous and target SHA-256')
    desired = copy.deepcopy(controller)
    inits = [c for c in desired['spec']['template']['spec']['initContainers'] if c['name'] == 'console-binaries']
    if len(inits) != 1:
        raise ValueError('Expected exactly one native init container')
    init = inits[0]
    mounts = [m for m in init['volumeMounts'] if m.get('mountPath') == '/console/native']
    if len(mounts) != 1 or mounts[0].get('readOnly') is not True or mounts[0].get('subPath') != 'console-runtime/' + previous_sha:
        raise ValueError('Native runtime changed; previous pin does not match')
    command = init.get('command', [])
    checksum = previous_sha + '  /console/native/aries'
    if len(command) != 3 or command[1] != '-ec' or command[2].count(checksum) != 1:
        raise ValueError('Native checksum command does not match the expected pin')
    command[2] = command[2].replace(checksum, target_sha + '  /console/native/aries')
    mounts[0]['subPath'] = 'console-runtime/' + target_sha
    return desired


def load_render(upgrade_native_from=None):
    controller = read('deployment', 'aries-controller')
    gateway = read('deployment', 'aries-gateway', optional=True)
    caddy_name = 'aries-caddy'
    if gateway:
        caddy_name = next(v['configMap']['name'] for v in gateway['spec']['template']['spec']['volumes'] if v['name'] == 'caddy-config')
    caddy = read('configmap', caddy_name)
    runtime = json.loads((ROOT / 'runtime-build.json').read_text())
    desired = repin_native(controller, upgrade_native_from, runtime['binary_sha256']) if upgrade_native_from else controller
    result = render(desired, read('deployment', 'aries-huawei-adapter'), read('deployment', 'aries-e2b-adapter'), caddy,
                    json.loads((ROOT / 'catalog.json').read_text()),
                    {n: (ROOT / n).read_text() for n in ('server.py', 'adapter_control.py', 'progress.py', 'performance_report.py')},
                    {n: (ROOT / 'web' / n).read_text() for n in ('index.html', 'app.js', 'style.css')},
                    (ROOT / 'web_server.py').read_text(), runtime,
                    existing_gateway=gateway)
    return controller, gateway, caddy, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frontend-only', action='store_true')
    parser.add_argument('--upgrade-native-from', metavar='SHA256', help='Upgrade the exact existing native pin to runtime-build.json, while idle')
    args = parser.parse_args()
    if args.frontend_only and args.upgrade_native_from:
        parser.error('--upgrade-native-from cannot be used with --frontend-only')
    lock = None
    if not args.frontend_only:
        lock = acquire_admission_lock()
    try:
        if not args.frontend_only:
            check_idle()
        controller, gateway, caddy, result = load_render(args.upgrade_native_from)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        backup = ROOT / 'backups' / stamp
        backup.mkdir(parents=True, exist_ok=False)
        for name, obj in [('controller', controller), ('gateway', gateway), ('caddy', caddy),
                          ('frontend', read('deployment', 'aries-console', optional=True)),
                          ('legacy-service', read('service', 'aries-controller'))]:
            (backup / (name + '.json')).write_text(json.dumps(obj, indent=2))
        if args.frontend_only:
            if not gateway or any(c['name'] == 'console' for c in controller['spec']['template']['spec']['containers']):
                raise RuntimeError('Initial topology migration must run without --frontend-only')
            manifest = {'apiVersion': 'v1', 'kind': 'List', 'items': result['frontend_resources']}
            command(K + ['apply', '--dry-run=server', '-f', '-'], json.dumps(manifest))
            for obj in result['frontend_resources']:
                apply(obj)
            rollout('aries-console')
            # This mode deliberately never writes executor or gateway resources.
            (ROOT / 'frontend-installation.json').write_text(json.dumps({'installed_at': stamp, 'backup': str(backup),
                'frontend_only': True, 'benchmark_started': False, 'config_maps': result['frontend_config_maps']}, indent=2))
            return
        native = Path('/var/lib/aries-cce/runs/console-runtime') / result['metadata']['native_sha256'] / 'aries'
        if native.is_symlink() or native.stat().st_uid != 0 or native.stat().st_mode & 0o222 or hashlib.sha256(native.read_bytes()).hexdigest() != result['metadata']['native_sha256']:
            raise RuntimeError('Native runtime is not the validated immutable binary')
        desired_controller = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': 'aries-controller', 'namespace': NS},
                              'spec': {**controller['spec'], 'template': result['controller_template']}}
        manifest = {'apiVersion': 'v1', 'kind': 'List', 'items': result['resources'] + [desired_controller]}
        command(K + ['apply', '--dry-run=server', '-f', '-'], json.dumps(manifest))
        old_caddy = any(c['name'] == 'caddy' for c in controller['spec']['template']['spec']['containers'])
        validation_target = 'aries-controller' if old_caddy else 'aries-gateway'
        command(K + ['exec', '-i', 'deployment/' + validation_target, '-c', 'caddy', '--', 'caddy', 'adapt', '--adapter', 'caddyfile', '--config', '-'], result['caddyfile'])
        # New UI is proven ready before touching either the executor or host ports.
        for obj in result['resources']:
            if obj['kind'] == 'Deployment' and obj['metadata']['name'] == 'aries-gateway':
                continue
            apply(obj)
        rollout('aries-console')
        executor_name = 'console' if any(c['name'] == 'console' for c in controller['spec']['template']['spec']['containers']) else 'executor'
        command(K + ['exec', 'deployment/aries-controller', '-c', executor_name, '--', 'python', '-c',
                    "import urllib.request; r=urllib.request.urlopen('http://aries-console.aries-cce.svc.cluster.local:8080/healthz',timeout=5); assert r.status==200"])
        if old_caddy:
            parked = copy.deepcopy(result['gateway_deployment'])
            parked['spec']['replicas'] = 0
            apply(parked)
        check_idle()
        replace_template(controller, result['controller_template'])
        rollout('aries-controller')
        apply(result['gateway_deployment'])
        rollout('aries-gateway')
        manifest['items'].append(legacy_service())
        (ROOT / 'console-resources.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        (ROOT / 'installation.json').write_text(json.dumps({'installed_at': stamp, 'backup': str(backup),
            'url': 'https://119.13.108.208/console/', 'benchmark_started': False, 'topology': 'independent-ui-api-gateway',
            **result['metadata']}, indent=2))
        print('Independent dashboard, execution API and gateway are deployed. Verify public HTTPS before use.', flush=True)
    finally:
        if lock is not None:
            os.close(lock)


if __name__ == '__main__':
    main()
