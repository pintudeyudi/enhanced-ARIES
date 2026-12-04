"""MT-only sandbox adapters, with SDK/version isolation in bounded child processes.

No provider client in this module is used in the web process. AgentSphere's
2.42 compatibility patch is global; Tencent/Volc require an unpatched 2.58 SDK.
Each RPC runs under its configured interpreter with a scrubbed environment.
Private credentials remain in existing server files and are never returned.
"""
from __future__ import annotations
import base64
from contextlib import contextmanager
import datetime as dt
from decimal import Decimal
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import time
import uuid

PRODUCTION = 'huawei-shanghai-prod'
PRODUCTION_HOST = 'agentsandbox.cn-east-3.myhuaweicloud.com'
PROVIDERS = ('huawei-x86', 'huawei-arm', PRODUCTION, 'tencent', 'volc')
CONFIG_PATHS = {
    PRODUCTION: '/opt/aries-shanghai-console/config/provider.private.json',
    'huawei-x86': '/opt/aries-gray-console/config/provider.private.json',
    'huawei-arm': '/opt/aries-gray-console/config/provider.private.json',
    'tencent': '/opt/aries-tencent-terminal/config/provider.private.json',
    'volc': '/opt/aries-volc-terminal/config/provider.private.json',
}
PYTHON_PATHS = {
    PRODUCTION: '/opt/aries-artifacts/agentsphere-compatibility-1/venv/bin/python',
    'huawei-x86': '/opt/aries-artifacts/agentsphere-compatibility-1/venv/bin/python',
    'huawei-arm': '/opt/aries-artifacts/agentsphere-compatibility-1/venv/bin/python',
    'tencent': '/data/aries/customer-mt/venv/bin/python',
    'volc': '/data/aries/customer-mt/venv/bin/python',
}
ID = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
MAX_DATA = 4 << 20
MAX_OUTPUT = 2 << 20


class CloudError(Exception):
    def __init__(self, code, status=502, sandbox_id=None, ambiguous=False, row=None):
        self.code, self.status = code, status
        self.sandbox_id, self.ambiguous, self.row = sandbox_id, bool(ambiguous), row
        super().__init__(code)


def _ident(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise CloudError('invalid_identifier', 400)
    return value


def _provider(value):
    if value not in PROVIDERS:
        raise CloudError('provider_not_allowed', 400)
    return value


def _integer(value, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        raise CloudError('invalid_number', 400)
    return value


def _path(value):
    if not isinstance(value, str) or not value.startswith('/') or '\x00' in value or len(value) > 4096:
        raise CloudError('invalid_guest_path', 400)
    return value


def _utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _atomic(path, obj):
    path = Path(path)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, ensure_ascii=False, allow_nan=False)
            f.flush(); os.fsync(f.fileno())
        os.replace(str(tmp), str(path))
        d = os.open(str(path.parent), os.O_RDONLY)
        try: os.fsync(d)
        finally: os.close(d)
    finally:
        tmp.unlink(missing_ok=True)


def _state_directory(path):
    p = Path(path)
    if not p.is_absolute():
        p = p.absolute()
    # Never share the console's state or resolve through its /opt symlink.
    resolved = str(p.resolve())
    if any(part in resolved for part in ('/aries-gray-console/', '/aries-tencent-terminal/', '/aries-volc-terminal/')):
        raise CloudError('shared_console_state_forbidden', 500)
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    if p.is_symlink():
        raise CloudError('state_symlink_forbidden', 500)
    return p


def _clean_env():
    # SDK routing variables and Python import injection must never cross clouds.
    allowed = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR')
    env = {k: os.environ[k] for k in allowed if k in os.environ}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['PYTHONNOUSERSITE'] = '1'
    return env


class Cloud:
    def __init__(self, root, config_paths=None, python_paths=None):
        self.root = _state_directory(Path(root).absolute() / 'cloud')
        self.config_paths = {**CONFIG_PATHS, **(config_paths or {})}
        self.python_paths = {**PYTHON_PATHS, **(python_paths or {})}
        if set(self.config_paths) != set(PROVIDERS) or set(self.python_paths) != set(PROVIDERS):
            raise CloudError('invalid_provider_configuration', 500)
        for p in PROVIDERS:
            if not Path(self.config_paths[p]).is_absolute() or not Path(self.python_paths[p]).is_absolute():
                raise CloudError('absolute_runtime_paths_required', 500)

    def availability(self):
        rows = []
        for p in PROVIDERS:
            cfg, runtime = Path(self.config_paths[p]), Path(self.python_paths[p])
            reason = None
            if not cfg.is_file() or cfg.is_symlink(): reason = 'provider_configuration_unavailable'
            elif cfg.stat().st_mode & 0o077: reason = 'private_configuration_permissions_required'
            elif not runtime.is_file() or not os.access(runtime, os.X_OK): reason = 'provider_runtime_unavailable'
            execution_reason = reason
            if p == PRODUCTION and reason is None:
                try:
                    data = json.loads(cfg.read_text())
                    if data.get('environment') != PRODUCTION or data.get('api_url') != 'https://' + PRODUCTION_HOST:
                        reason = execution_reason = 'production_environment_configuration_mismatch'
                    elif not data.get('gateway_url'): execution_reason = 'shanghai_gateway_not_configured'
                except (OSError, ValueError): reason = execution_reason = 'provider_configuration_invalid'
            rows.append({'id': p, 'provider': p, 'available': reason is None,
                         'enabled': reason is None, 'reason': reason,
                         'execution_ready': execution_reason is None, 'execution_reason': execution_reason,
                         'production': p == PRODUCTION,
                         'architecture': 'arm' if p == 'huawei-arm' else 'x86' if p in ('huawei-x86', PRODUCTION) else None,
                         'expected_sdk': '2.42.0 + agentsphere-e2b-patch 0.1.0' if p.startswith('huawei-') else '2.58.0'})
        return rows

    @contextmanager
    def _locked(self, provider, deadline):
        folder = self.root / _provider(provider)
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink(): raise CloudError('state_symlink_forbidden', 500)
        fd = os.open(str(folder / 'rpc.lock'), os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); break
                except BlockingIOError:
                    if time.monotonic() >= deadline: raise CloudError('provider_busy', 409)
                    time.sleep(.05)
            yield folder
        finally:
            os.close(fd)

    def _rpc(self, provider, action, args=None, timeout=90, on_created=None):
        _provider(provider)
        deadline = time.monotonic() + timeout
        with self._locked(provider, min(deadline, time.monotonic() + 10)) as folder:
            request = {'provider': provider, 'action': action, 'args': args or {},
                       'root': str(folder), 'config': self.config_paths[provider]}
            command = [self.python_paths[provider], '-B', str(Path(__file__).resolve()), '--rpc']
            try:
                proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        env=_clean_env(), start_new_session=True)
            except OSError:
                raise CloudError('provider_runtime_unavailable', 503) from None
            observed = None; selector = None
            try:
                proc.stdin.write((json.dumps(request, ensure_ascii=False) + '\n').encode()); proc.stdin.close()
                selector = selectors.DefaultSelector(); selector.register(proc.stdout, selectors.EVENT_READ)
                buffer = b''; result = None; received = 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise CloudError('cloud_operation_timeout', 504, sandbox_id=(observed or {}).get('id'),
                                         ambiguous=action == 'create', row=observed)
                    events = selector.select(min(remaining, 1))
                    if not events and proc.poll() is not None:
                        break
                    if not events: continue
                    raw = os.read(proc.stdout.fileno(), 65536)
                    if not raw: break
                    received += len(raw)
                    if received > 16 << 20: raise CloudError('cloud_rpc_response_too_large')
                    buffer += raw
                    while b'\n' in buffer:
                        line, buffer = buffer.split(b'\n', 1)
                        item = json.loads(line)
                        if item.get('event') == 'created':
                            observed = item['row']
                            if on_created is not None: on_created(observed)
                        elif item.get('event') == 'result': result = item['value']
                        elif item.get('event') == 'error':
                            raise CloudError(item.get('code', 'cloud_operation_failed'), item.get('status', 502),
                                             item.get('sandbox_id') or (observed or {}).get('id'),
                                             item.get('ambiguous', action == 'create'), item.get('row') or observed)
                        else: raise CloudError('cloud_rpc_invalid_response')
                proc.wait(timeout=max(.1, deadline - time.monotonic()))
                if result is None or proc.returncode != 0:
                    raise CloudError('cloud_worker_interrupted', sandbox_id=(observed or {}).get('id'),
                                     ambiguous=action == 'create', row=observed)
                return result
            except CloudError as exc:
                # The child may have durably saved a SID just before its event
                # reached this pipe. Surface that receipt even after timeout.
                if action == 'create' and not exc.sandbox_id:
                    try:
                        rid = _ident((args or {}).get('run_id'))
                        receipt = json.loads((folder / 'attempts' / (rid + '.json')).read_text())
                        sid = _ident(receipt.get('sandbox_id'))
                        row = json.loads((folder / 'instances' / (sid + '.json')).read_text())
                        if row.get('provider') == provider and row.get('id') == sid and row.get('run_id') == rid:
                            exc.sandbox_id, exc.row, exc.ambiguous = sid, row, False
                    except (OSError, ValueError, CloudError): pass
                raise
            except Exception:
                raise CloudError('cloud_rpc_failed', sandbox_id=(observed or {}).get('id'),
                                 ambiguous=action == 'create', row=observed) from None
            finally:
                if selector is not None: selector.close()
                if proc.poll() is None:
                    try: os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                    proc.wait(timeout=5)
                proc.stdout.close()
                if not proc.stdin.closed: proc.stdin.close()

    def templates(self, provider):
        return self._rpc(provider, 'templates', timeout=150)

    def create(self, provider, template_id, run_id, ttl=3600, on_created=None, build_id=None):
        return self._rpc(provider, 'create', {'template_id': _ident(template_id), 'run_id': _ident(run_id),
                         'ttl': _integer(ttl, 300, 3600), 'build_id': _ident(build_id) if build_id else None},
                         timeout=210, on_created=on_created)

    def connect(self, provider, sid):
        # A wrapper; SDK objects intentionally never escape their child process.
        self.inspect(provider, sid)
        return BoundSandbox(self, provider, _ident(sid))

    def inspect(self, provider, sid):
        return self._rpc(provider, 'inspect', {'sid': _ident(sid)})

    def upload(self, provider, sid, path, data):
        if isinstance(data, str): data = data.encode()
        if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_DATA:
            raise CloudError('upload_too_large', 413)
        return self._rpc(provider, 'upload', {'sid': _ident(sid), 'path': _path(path),
                         'data': base64.b64encode(data).decode()}, timeout=60)

    def read(self, provider, sid, path):
        return self._rpc(provider, 'read', {'sid': _ident(sid), 'path': _path(path)}, timeout=60)['text']

    def run(self, provider, sid, command, timeout=30, on_stdout=None, on_stderr=None):
        if not isinstance(command, str) or not command or '\x00' in command or len(command.encode()) > 65536:
            raise CloudError('invalid_command', 400)
        _integer(timeout, 1, 60)
        result = self._rpc(provider, 'run', {'sid': _ident(sid), 'command': command, 'timeout': timeout}, timeout=timeout + 70)
        if on_stdout: on_stdout(result['stdout'])
        if on_stderr: on_stderr(result['stderr'])
        return result

    def delete(self, provider, sid):
        return self._rpc(provider, 'delete', {'sid': _ident(sid)}, timeout=100)

    def renew(self, provider, sid, ttl=3600):
        return self._rpc(provider, 'renew', {'sid': _ident(sid), 'ttl': _integer(ttl, 300, 3600)}, timeout=100)


class BoundSandbox:
    def __init__(self, cloud, provider, sid): self.cloud, self.provider, self.sandbox_id = cloud, provider, sid
    def run(self, command, timeout=30): return self.cloud.run(self.provider, self.sandbox_id, command, timeout)
    def upload(self, path, data): return self.cloud.upload(self.provider, self.sandbox_id, path, data)
    def read(self, path): return self.cloud.read(self.provider, self.sandbox_id, path)


def _emit(event, **payload):
    print(json.dumps({'event': event, **payload}, ensure_ascii=False, allow_nan=False), flush=True)


def _quantity(value, memory=False):
    # Providers expose native resource strings; unitless native memory is bytes.
    # An integer is already normalized by a caller (cores or MiB).
    if type(value) is int: return value if value > 0 else None
    if not isinstance(value, str) or len(value) > 40: return None
    match = re.fullmatch(r'(\d+(?:\.\d+)?)(Ki|Mi|Gi|Ti|K|M|G|T|m)?', value)
    if not match: return None
    suffix = match[2] or ''
    if memory:
        factors = {'': Decimal(1) / (1024 ** 2), 'm': Decimal('0.001') / (1024 ** 2),
                   **{unit: Decimal(1024) ** power / (1024 ** 2)
                      for power, unit in enumerate(('Ki', 'Mi', 'Gi', 'Ti'), 1)},
                   **{unit: Decimal(1000) ** power / (1024 ** 2)
                      for power, unit in enumerate(('K', 'M', 'G', 'T'), 1)}}
    else:
        factors = {'': Decimal(1), 'm': Decimal('0.001')}
    if suffix not in factors: return None
    number = Decimal(match[1]) * factors[suffix]
    if not 0 < number < 1 << 40: return None
    return int(number) if number == int(number) else float(number)


class Worker:
    """Single RPC, always invoked while Cloud holds a cross-process lock."""
    def __init__(self, provider, root, config, client=None, emit=_emit):
        self.provider = _provider(provider)
        self.root = _state_directory(root)
        self.emit = emit
        self.gray = provider.startswith('huawei-')
        self.arch = 'x86' if provider == PRODUCTION else provider.removeprefix('huawei-') if self.gray else None
        self.observed = None
        if client is not None:
            self.client = client
            return
        from importlib.metadata import version
        expected = '2.42.0' if self.gray else '2.58.0'
        if version('e2b') != expected: raise CloudError('sdk_version_mismatch', 503)
        if self.gray:
            if version('agentsphere-e2b-patch') != '0.1.0': raise CloudError('sdk_patch_version_mismatch', 503)
            if provider == PRODUCTION:
                from vendor.shanghai_provider import ShanghaiProvider
                self.client = ShanghaiProvider(config, self.root / 'shanghai-owned-state')
            else:
                from vendor.gray_provider import GrayProvider
                self.client = GrayProvider(config, self.root / 'gray-owned-state')
        elif provider == 'tencent':
            from vendor.tencent_provider import TencentClient
            self.client = TencentClient(config)
        else:
            from vendor.volc_provider import VolcClient
            self.client = VolcClient(config)

    def _ledger_path(self, sid):
        directory = self.root / 'instances'; directory.mkdir(mode=0o700, exist_ok=True)
        return directory / (_ident(sid) + '.json')

    def owned(self, sid):
        p = self._ledger_path(sid)
        if not p.is_file() or p.is_symlink(): raise CloudError('foreign_sandbox_forbidden', 403)
        row = json.loads(p.read_text())
        if row.get('id') != sid or row.get('provider') != self.provider:
            raise CloudError('sandbox_ledger_identity_mismatch', 409)
        return row

    def remember(self, row):
        value = {**row, 'provider': self.provider}
        _atomic(self._ledger_path(value['id']), value)
        self.observed = value
        return value

    def templates(self):
        raw = self.client.template_inventory(refresh=True) if self.gray else self.client.templates()['templates']
        rows = []
        for row in raw:
            if self.gray and row.get('architecture') != self.arch: continue
            tid = row.get('template_id') if self.gray else row.get('id')
            _ident(tid)
            rows.append({'id': tid, 'template_id': tid, 'name': row.get('name') or tid,
                         'build_id': row.get('build_id'), 'architecture': self.arch,
                         'cpu_count': row.get('cpu_count') if self.gray else _quantity(row.get('cpu')),
                         'memory_mb': row.get('memory_mb') if self.gray else _quantity(row.get('memory'), True),
                         'image': row.get('image'), 'status': row.get('status'),
                         'cpu': row.get('cpu'), 'memory': row.get('memory'),
                         'kind': row.get('kind'), 'network': row.get('network'),
                         'terminal_support': row.get('terminal_support'),
                         'connectable': row.get('connectable'), 'reason': row.get('reason'),
                         # This catalogue states whether creation is allowed;
                         # npm readiness is established by the guest preflight.
                         'ready': bool(row.get('ready') if self.gray else row.get('creatable'))})
        return rows

    def create(self, template_id, run_id, ttl=3600, build_id=None):
        _ident(template_id); _ident(run_id); _integer(ttl, 300, 3600)
        folder = self.root / 'attempts'; folder.mkdir(mode=0o700, exist_ok=True)
        attempt_path = folder / (run_id + '.json')
        if attempt_path.exists():
            previous = json.loads(attempt_path.read_text())
            sid = previous.get('sandbox_id')
            raise CloudError('creation_already_attempted', 409, sid, True, self.owned(sid) if sid else None)
        if self.gray:
            if build_id is None:
                matches = [r for r in self.templates() if r['id'] == template_id and r['ready']]
                if len(matches) != 1: raise CloudError('explicit_build_id_required', 409)
                build_id = matches[0]['build_id']
            definition = self.client.resolve_template(self.arch, 'resources', template_id, _ident(build_id))
            template = {'id': template_id, 'build_id': build_id, 'cpu_count': definition['cpu_count'],
                        'memory_mb': definition['memory_mb'], 'image': definition['image']}
        else:
            template = self.client.template(template_id)
            if build_id and template.get('build_id') != build_id: raise CloudError('template_build_changed', 409)
        attempt = {'run_id': run_id, 'template_id': template_id, 'build_id': build_id,
                   'provider': self.provider, 'submission_attempted': True, 'created_at': _utc()}
        _atomic(attempt_path, attempt)

        def created(value):
            sid = _ident(value['id'])
            row = self.remember({'id': sid, 'sandbox_id': sid, 'provider': self.provider,
                                'template_id': template_id, 'build_id': value.get('build_id') or template.get('build_id'),
                                'function_id': template.get('function_id'),
                                'architecture': self.arch, 'state': 'creating', 'created_at': _utc(),
                                'run_id': run_id, 'ttl_seconds': ttl,
                                'cpu_count': value.get('cpu_count') or template.get('cpu_count') or _quantity(template.get('cpu')),
                                'memory_mb': value.get('memory_mb') or template.get('memory_mb') or _quantity(template.get('memory'), True),
                                'image': template.get('image'), 'deleted': False})
            attempt['sandbox_id'] = sid; _atomic(attempt_path, attempt)
            self.emit('created', row=row)
            return row

        try:
            if self.gray:
                result = self.client.create(self.arch, purpose='interactive', ttl_seconds=ttl,
                                            operation_id=run_id, sandbox_profile='resources', template_id=template_id,
                                            build_id=build_id, on_created=created, retain_failed=True)
                if not self.observed: raise CloudError('created_sandbox_identity_unconfirmed', ambiguous=True)
                if not result.get('connectable'):
                    raise CloudError('sandbox_readiness_unconfirmed', sandbox_id=self.observed['id'], row=self.observed)
                row = self.remember({**self.observed, 'state': 'running', 'verified_at': _utc()})
            else:
                reply = self.client.start_template(template_id, ttl, 'mt-' + hashlib.sha256(run_id.encode()).hexdigest()[:48])
                if self.provider == 'tencent':
                    instance = reply.get('Instance') if isinstance(reply, dict) else None
                    sid = instance.get('InstanceId') if isinstance(instance, dict) else None
                else: sid = reply.get('sandboxID') if isinstance(reply, dict) else None
                try:
                    _ident(sid)
                except CloudError:
                    # The create request was accepted or returned an incomplete
                    # response. No trustworthy SID is NOT a definite rejection.
                    raise CloudError('created_sandbox_identity_unconfirmed', 502, ambiguous=True) from None
                created({'id': sid})
                deadline = time.monotonic() + 80
                while True:
                    try:
                        row = self.inspect(sid)
                        if row['state'] == 'running':
                            box = self.client.connect(sid)
                            result = box.commands.run('uname -m', user='root', cwd='/', timeout=20, request_timeout=25)
                            arch = {'x86_64': 'x86', 'aarch64': 'arm'}.get(result.stdout.strip())
                            if result.exit_code != 0 or arch is None: raise CloudError('guest_architecture_unconfirmed')
                            row = self.remember({**self.observed, **row, 'architecture': arch, 'verified_at': _utc()})
                            break
                    except Exception as exc:
                        if isinstance(exc, CloudError) and exc.code in ('sandbox_template_mismatch', 'sandbox_ledger_identity_mismatch'): raise
                        if time.monotonic() >= deadline: raise
                    if time.monotonic() >= deadline: raise CloudError('sandbox_readiness_unconfirmed')
                    time.sleep(2)
            attempt['state'] = 'ready'; _atomic(attempt_path, attempt)
            return row
        except Exception as exc:
            sid = (self.observed or {}).get('id')
            code = getattr(exc, 'code', 'sandbox_creation_unconfirmed')
            ambiguous = bool(getattr(exc, 'ambiguous', True)) if sid is None else False
            attempt.update(state='identified_not_ready' if sid else 'unknown' if ambiguous else 'rejected', error=code)
            _atomic(attempt_path, attempt)
            raise CloudError(code, getattr(exc, 'status', 502), sid, ambiguous, self.observed) from None

    def inspect(self, sid):
        owned = self.owned(sid)
        if self.gray:
            detail = self.client._detail(sid)
        elif self.provider == 'tencent':
            native = self.client.native_instance(sid)
            if native.get('ToolId') != owned['template_id']: raise CloudError('sandbox_template_mismatch', 409)
            state = str(native.get('Status', 'UNKNOWN')).removeprefix('SANDBOX_INSTANCE_STATUS_').lower()
            if state != 'running': return {**owned, 'state': state}
            detail = self.client.info(sid)
        else:
            detail = self.client.info(sid)
        if detail.get('sandboxID') != sid: raise CloudError('sandbox_identity_mismatch', 409)
        allowed_templates = {owned['template_id']}
        if self.provider == 'volc' and owned.get('function_id'):
            allowed_templates.add(_ident(owned['function_id']))
        if detail.get('templateID') not in allowed_templates:
            # Volc's verified functionID is an alias for this selected template.
            raise CloudError('sandbox_template_mismatch', 409)
        if self.gray and detail.get('buildID') != owned['build_id']:
            raise CloudError('sandbox_build_mismatch', 409)
        return {**owned, 'state': detail.get('state', 'running' if self.gray else 'unknown'),
                'expires_at': detail.get('endAt'), 'started_at': detail.get('startedAt')}

    def box(self, sid):
        row = self.inspect(sid)
        if row['state'] != 'running' or row.get('deleted'): raise CloudError('sandbox_not_running', 409)
        if self.gray:
            # Initial creation has already verified uname inside this exact
            # allocation. Every RPC still checks SID/template/Build/resources
            # through authenticated gray GET above. Reusing its private ticket
            # avoids injecting a guest uname process on every log-file poll.
            # Never call _connection here: its recovery can POST /connect and
            # its cache is per process, so repeated RPCs would keep probing.
            record = self.client._state['sandboxes'].get(sid)
            if (not isinstance(record, dict) or record.get('deleted_at') or record.get('unsafe')
                    or record.get('purpose') != 'interactive' or not row.get('verified_at')
                    or record.get('connection_check', {}).get('status') != 'verified'):
                raise CloudError('sandbox_connection_not_verified', 409)
            if (record.get('template_id'), record.get('build_id'), record.get('architecture')) != (
                    row.get('template_id'), row.get('build_id'), self.arch):
                raise CloudError('sandbox_connection_identity_mismatch', 409)
            tokens = record.get('connection')
            if not isinstance(tokens, dict) or not all(isinstance(tokens.get(k), str) and tokens[k]
                    for k in ('envdAccessToken', 'trafficAccessToken', 'envdVersion')):
                raise CloudError('sandbox_connection_tokens_unavailable', 409)
            # _sdk validates the fixed gray API/gateway and SID/access headers.
            # Expired tickets fail visibly; no refresh, TTL change or fallback.
            return self.client._sdk(sid, dict(tokens))
        return self.client.connect(sid)

    def upload(self, sid, path, data):
        raw = base64.b64decode(data, validate=True)
        if len(raw) > MAX_DATA: raise CloudError('upload_too_large', 413)
        self.box(sid).files.write(_path(path), raw, user='root', request_timeout=30)
        return {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}

    def read(self, sid, path):
        result = bytearray()
        with self.box(sid).files.read(_path(path), format='stream', user='root', request_timeout=30) as stream:
            for chunk in stream:
                result.extend(chunk)
                if len(result) > MAX_DATA: raise CloudError('sandbox_file_too_large', 413)
        return {'text': self.client.redact(result.decode('utf-8', errors='replace')), 'bytes': len(result)}

    def run(self, sid, command, timeout=30):
        _integer(timeout, 1, 60)
        started = time.monotonic()
        try:
            r = self.box(sid).commands.run(command, timeout=timeout, request_timeout=timeout + 10, user='root', cwd='/')
        except Exception as exc:
            if not all(hasattr(exc, k) for k in ('stdout', 'stderr', 'exit_code')): raise
            r = exc
        stdout, stderr = self.client.redact(r.stdout), self.client.redact(r.stderr)
        return {'exit_code': r.exit_code, 'stdout': stdout[:MAX_OUTPUT], 'stderr': stderr[:MAX_OUTPUT],
                'duration_seconds': time.monotonic() - started,
                'truncated': len(stdout) > MAX_OUTPUT or len(stderr) > MAX_OUTPUT}

    def delete(self, sid):
        owned = self.owned(sid)
        try:
            row = self.inspect(sid)
        except Exception as exc:
            if getattr(exc, 'status', None) != 404: raise
            row = None
        if row is not None:
            if self.gray:
                result = self.client.delete(sid)
                if not result.get('absence_confirmed'): raise CloudError('sandbox_deletion_unconfirmed')
            elif self.provider == 'tencent':
                if row['state'] != 'stopped': self.client.stop_instance(sid)
                for i in range(10):
                    try: current = self.client.native_instance(sid)
                    except Exception as exc:
                        if getattr(exc, 'status', None) == 404: break
                        raise
                    if current.get('ToolId') != owned['template_id']: raise CloudError('sandbox_template_mismatch', 409)
                    if str(current.get('Status')).removeprefix('SANDBOX_INSTANCE_STATUS_') == 'STOPPED': break
                    if i == 9: raise CloudError('sandbox_deletion_unconfirmed')
                    time.sleep(2)
            else:
                # Source: e2b 2.58.0 SandboxApi._cls_kill sends DELETE
                # /sandboxes/{id}. Use this client's fixed API host/key rather
                # than requiring a healthy guest just to clean an owned SID.
                self._volc_mutation('DELETE', '/sandboxes/' + sid)
                for i in range(10):
                    try: self.client.info(sid)
                    except Exception as exc:
                        if getattr(exc, 'status', None) == 404: break
                        raise
                    if i == 9: raise CloudError('sandbox_deletion_unconfirmed')
                    time.sleep(2)
        self.remember({**owned, 'deleted': True, 'state': 'deleted', 'deleted_at': _utc()})
        return {'sandbox_id': sid, 'deleted': True, 'absence_confirmed': True}

    def _volc_mutation(self, method, path, data=None):
        import http.client, ssl
        from vendor.volc_provider import HOST
        conn = http.client.HTTPSConnection(HOST, timeout=20, context=ssl.create_default_context())
        try:
            headers = {'X-API-Key': self.client.key, 'Content-Type': 'application/json'}
            conn.request(method, path, body=json.dumps(data).encode() if data is not None else None, headers=headers)
            reply = conn.getresponse(); reply.read(MAX_DATA + 1)
            if reply.status not in ((200, 204, 404) if method == 'DELETE' else (200, 204)):
                raise CloudError('sandbox_lifecycle_unconfirmed')
        finally: conn.close()

    def renew(self, sid, ttl=3600):
        _integer(ttl, 300, 3600)
        self.inspect(sid)
        if self.gray:
            self.client.renew(sid, ttl)
        else:
            # SDK 2.58.0's instance method retains the client's pinned API URL.
            self.box(sid).set_timeout(ttl, request_timeout=25)
        row = self.inspect(sid)
        expires = row.get('expires_at')
        try:
            remaining = (dt.datetime.fromisoformat(expires.replace('Z', '+00:00')) - dt.datetime.now(dt.timezone.utc)).total_seconds()
            if not ttl - 40 <= remaining <= ttl + 40: raise ValueError()
        except (AttributeError, TypeError, ValueError): raise CloudError('sandbox_renewal_unconfirmed') from None
        return self.remember({**row, 'renewed_at': _utc(), 'ttl_seconds': ttl})

    def execute(self, action, args):
        if action not in ('templates', 'create', 'inspect', 'upload', 'read', 'run', 'delete', 'renew'):
            raise CloudError('cloud_action_forbidden', 400)
        return getattr(self, action)(**args)


def _rpc_main():
    worker = None
    try:
        raw = sys.stdin.buffer.readline(8 << 20)
        if len(raw) >= 8 << 20: raise CloudError('rpc_request_too_large', 413)
        req = json.loads(raw)
        worker = Worker(req['provider'], req['root'], req['config'])
        result = worker.execute(req['action'], req.get('args', {}))
        _emit('result', value=result)
    except Exception as exc:
        row = getattr(exc, 'row', None) or (worker.observed if worker else None)
        code = getattr(exc, 'code', None)
        if not isinstance(code, str) or not re.fullmatch(r'[a-zA-Z0-9_]{1,100}', code):
            code = 'sandbox_file_not_found' if 'NotFound' in type(exc).__name__ else 'cloud_operation_failed'
        _emit('error', code=code, status=getattr(exc, 'status', 404 if code == 'sandbox_file_not_found' else 502),
              sandbox_id=getattr(exc, 'sandbox_id', None) or (row or {}).get('id'),
              ambiguous=bool(getattr(exc, 'ambiguous', False)), row=row)


if __name__ == '__main__':
    if sys.argv[1:] != ['--rpc']: raise SystemExit(2)
    _rpc_main()
