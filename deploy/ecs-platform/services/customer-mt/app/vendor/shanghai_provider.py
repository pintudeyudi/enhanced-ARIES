"""Shanghai-only AgentSphere adapter. Never imports or mutates gray routing.

The MT worker can use this adapter in its existing per-provider subprocess.
Connection tickets are stored privately; no public method returns credentials.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import threading
import time
import uuid
from urllib.parse import urlsplit

ENVIRONMENT = 'huawei-shanghai-prod'
API = 'https://agentsandbox.cn-east-3.myhuaweicloud.com'
HOST = 'agentsandbox.cn-east-3.myhuaweicloud.com'
GATEWAY_ID = 'd3521ffe-585a-40c4-8972-34202f7653cb'
GATEWAY = 'https://default-sandbox-gateway-mqztkmrrmz.agentgateway.cn-east-3.huaweicloud-agentnetwork.com'
ID = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
GATEWAY_HOST = re.compile(r'[a-z0-9-]+\.agentgateway\.cn-east-3\.huaweicloud-agentnetwork\.com\Z')
MAX_RESPONSE = 4 << 20


class ShanghaiError(Exception):
    def __init__(self, code, status=502):
        self.code, self.status = code, status
        super().__init__(code)


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def ident(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ShanghaiError('invalid_identifier', 400)
    return value


def number(value, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        raise ShanghaiError('invalid_number', 400)
    return value


def atomic(path, value):
    path = Path(path)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(value, out, ensure_ascii=False, allow_nan=False)
            out.flush(); os.fsync(out.fileno())
        os.replace(tmp, path)
        d = os.open(path.parent, os.O_RDONLY)
        try: os.fsync(d)
        finally: os.close(d)
    finally: tmp.unlink(missing_ok=True)


class ShanghaiProvider:
    def __init__(self, config_path, state_dir):
        p = Path(config_path)
        if p.is_symlink() or p.stat().st_mode & 0o077:
            raise ShanghaiError('private_configuration_permissions_required', 500)
        cfg = json.loads(p.read_text())
        if cfg.get('api_url') != API or cfg.get('environment') != ENVIRONMENT:
            raise ShanghaiError('shanghai_environment_required', 500)
        if cfg.get('gateway_id') != GATEWAY_ID:
            raise ShanghaiError('shanghai_gateway_identity_required', 500)
        self.gateway_url = cfg.get('gateway_url') or None
        if self.gateway_url:
            parsed = urlsplit(self.gateway_url)
            if (self.gateway_url != GATEWAY or parsed.scheme != 'https' or parsed.netloc != parsed.hostname or
                    not GATEWAY_HOST.fullmatch(parsed.hostname or '') or
                    parsed.path or parsed.query or parsed.fragment):
                raise ShanghaiError('shanghai_gateway_hostname_required', 500)
        self._api_key = cfg.get('api_key')
        if not isinstance(self._api_key, str) or not self._api_key or any(c in self._api_key for c in '\r\n'):
            raise ShanghaiError('private_credential_invalid', 500)
        self._lock = threading.RLock()
        self._secrets = {self._api_key}
        self._config = cfg
        self.templates, self.native_templates = {}, {}
        self.state_dir = Path(state_dir)
        if 'gray-console' in str(self.state_dir.resolve()):
            raise ShanghaiError('shared_gray_state_forbidden', 500)
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.state_dir.is_symlink(): raise ShanghaiError('state_symlink_forbidden', 500)
        os.chmod(self.state_dir, 0o700)
        self._state_path = self.state_dir / 'provider.private.json'
        if self._state_path.exists():
            if self._state_path.is_symlink() or self._state_path.stat().st_mode & 0o077:
                raise ShanghaiError('private_state_permissions_required', 500)
            self._state = json.loads(self._state_path.read_text())
            if self._state.get('api_url') != API or self._state.get('environment') != ENVIRONMENT:
                raise ShanghaiError('state_environment_mismatch', 500)
        else:
            self._state = {'api_url': API, 'environment': ENVIRONMENT,
                           'owner': 'shanghai-console-' + uuid.uuid4().hex, 'sandboxes': {}, 'attempts': {}}
            self._save()
        for row in self._state['sandboxes'].values():
            self._remember(row.get('connection', {}))

    def _save(self): atomic(self._state_path, self._state)

    def _remember(self, tokens):
        for key in ('envdAccessToken', 'trafficAccessToken'):
            if isinstance(tokens.get(key), str) and tokens[key]: self._secrets.add(tokens[key])

    def redact(self, value):
        text = str(value)
        with self._lock: secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets: text = text.replace(secret, '[REDACTED]')
        return text

    def _request(self, method, path, payload=None, timeout=25):
        allowed = ((method == 'GET' and path in ('/v2/templates', '/v2/sandboxes?limit=100')) or
                   (method == 'POST' and path == '/sandboxes') or
                   (method in ('GET', 'DELETE') and re.fullmatch(r'/sandboxes/[A-Za-z0-9_-]{1,128}', path or '')) or
                   (method == 'POST' and re.fullmatch(r'/sandboxes/[A-Za-z0-9_-]{1,128}/timeout', path or '')) or
                   (method == 'GET' and re.fullmatch(r'/templates/[A-Za-z0-9_-]{1,128}(?:/builds/[A-Za-z0-9_-]{1,128})?', path or '')))
        if not allowed: raise ShanghaiError('control_route_forbidden', 403)
        connection = http.client.HTTPSConnection(HOST, 443, timeout=timeout, context=ssl.create_default_context())
        status = request_id = None
        try:
            connection.connect()
            if connection.sock.server_hostname != HOST:
                raise ShanghaiError('tls_hostname_mismatch')
            headers = {'Host': HOST, 'X-API-Key': self._api_key, 'Accept': 'application/json', 'Accept-Encoding': 'identity'}
            body = None
            if payload is not None:
                body = json.dumps(payload, separators=(',', ':')).encode()
                headers['Content-Type'] = 'application/json'
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            status = response.status
            request_id = response.getheader('x-request-id')
            if 300 <= status < 400: raise ShanghaiError('control_redirect_forbidden')
            if response.getheader('Content-Encoding', '').lower() not in ('', 'identity'):
                raise ShanghaiError('unexpected_control_encoding')
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE: raise ShanghaiError('control_response_too_large')
            return status, json.loads(raw) if raw else None
        except ShanghaiError: raise
        except Exception: raise ShanghaiError('shanghai_control_transport_failed') from None
        finally:
            connection.close()
            row = {'at': utc(), 'environment': ENVIRONMENT, 'host': HOST, 'tls_server_hostname': HOST,
                   'method': method, 'path': path, 'status': status,
                   'request_id': request_id if isinstance(request_id, str) and ID.fullmatch(request_id) else None}
            with self._lock:
                fd = os.open(self.state_dir / 'control-audit.jsonl', os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                with os.fdopen(fd, 'a') as out: out.write(json.dumps(row) + '\n')

    def resolve_template(self, architecture, sandbox_profile='resources', template_id=None, build_id=None):
        if architecture != 'x86': raise ShanghaiError('shanghai_architecture_not_verified', 409)
        if sandbox_profile != 'resources': raise ShanghaiError('shanghai_harness_not_configured', 409)
        tid, bid = ident(template_id), ident(build_id)
        s, t = self._request('GET', '/templates/' + tid)
        if s != 200 or not isinstance(t, dict) or t.get('templateID') != tid:
            raise ShanghaiError('shanghai_template_not_found', 404 if s == 404 else 502)
        if t.get('gatewayID') != GATEWAY_ID or t.get('arch') != 'x86_64':
            raise ShanghaiError('template_environment_architecture_mismatch', 409)
        s, b = self._request('GET', '/templates/' + tid + '/builds/' + bid)
        if s != 200 or not isinstance(b, dict) or (b.get('templateID'), b.get('buildID')) != (tid, bid):
            raise ShanghaiError('template_build_identity_mismatch', 409)
        if b.get('status') != 'ready': raise ShanghaiError('template_build_not_ready', 409)
        image = b.get('fromImage')
        if not isinstance(image, str) or not re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', image):
            raise ShanghaiError('immutable_image_required', 409)
        names = t.get('names') or t.get('aliases') or [tid]
        return {'template_id': tid, 'build_id': bid, 'architecture': 'x86', 'name': self.redact(str(names[0]))[:200],
                'cpu_count': number(b.get('cpuCount'), 1, 256), 'memory_mb': number(b.get('memoryMB'), 128, 1048576),
                'image': self.redact(image), 'gateway_id': GATEWAY_ID, 'catalog_source': API,
                'environment': ENVIRONMENT, 'status': 'ready', 'ready': True, 'role': 'benchmark'}

    def template_inventory(self, refresh=False):
        s, rows = self._request('GET', '/v2/templates')
        if s != 200 or not isinstance(rows, list) or len(rows) > 100:
            raise ShanghaiError('template_inventory_unavailable')
        def one(row):
            tid, bid = ident(row.get('templateID')), ident(row.get('buildID'))
            try: return self.resolve_template('x86', 'resources', tid, bid)
            except ShanghaiError as exc:
                names = row.get('names') or row.get('aliases') or [tid]
                return {'template_id': tid, 'build_id': bid, 'name': self.redact(str(names[0]))[:200],
                        'architecture': 'x86', 'ready': False, 'status': exc.code, 'reason': exc.code,
                        'environment': ENVIRONMENT, 'catalog_source': API}
        with ThreadPoolExecutor(max_workers=4) as pool: return list(pool.map(one, rows))

    def _owned(self, sid):
        ident(sid)
        with self._lock: row = self._state['sandboxes'].get(sid)
        if not row: raise ShanghaiError('sandbox_not_owned_by_this_service', 403)
        if row.get('environment') != ENVIRONMENT: raise ShanghaiError('sandbox_environment_mismatch', 409)
        return row

    def _detail(self, sid, *, gate=True):
        row = self._owned(sid)
        s, d = self._request('GET', '/sandboxes/' + sid)
        if s == 404: raise ShanghaiError('sandbox_not_found', 404)
        if s != 200 or not isinstance(d, dict): raise ShanghaiError('sandbox_readback_failed')
        if (d.get('sandboxID'), d.get('templateID'), d.get('buildID')) != (sid, row['template_id'], row['build_id']):
            raise ShanghaiError('sandbox_identity_mismatch', 409)
        if (d.get('cpuCount'), d.get('memoryMB')) != (row['cpu_count'], row['memory_mb']):
            raise ShanghaiError('sandbox_resource_mismatch', 409)
        return d

    def _public(self, row):
        keys = ('id', 'sandbox_id', 'template_id', 'build_id', 'architecture', 'cpu_count', 'memory_mb',
                'created_at', 'deleted_at', 'environment', 'image', 'ttl_seconds', 'connection_check', 'connectable', 'purpose')
        return {k: v for k, v in row.items() if k in keys}

    def list_sandboxes(self):
        s, rows = self._request('GET', '/v2/sandboxes?limit=100')
        if s != 200 or not isinstance(rows, list): raise ShanghaiError('sandbox_inventory_unavailable')
        result = []
        for d in rows:
            sid = ident(d.get('sandboxID'))
            own = self._state['sandboxes'].get(sid)
            result.append({'id': sid, 'template_id': d.get('templateID'), 'build_id': d.get('buildID'),
                           'state': d.get('state'), 'started_at': d.get('startedAt'), 'expires_at': d.get('endAt'),
                           'cpu_count': d.get('cpuCount'), 'memory_mb': d.get('memoryMB'), 'environment': ENVIRONMENT,
                           'owned': bool(own), 'connectable': bool(own and own.get('connectable') and not own.get('deleted_at')),
                           'connection_check': own.get('connection_check') if own else None})
        return result

    def create(self, architecture, purpose='interactive', ttl_seconds=1800, job_id=None,
               operation_id=None, sandbox_profile='resources', template_id=None, build_id=None,
               on_created=None, retain_failed=True, **unused):
        ttl_seconds = number(ttl_seconds, 180, 3600)
        operation_id = ident(operation_id or job_id or uuid.uuid4().hex)
        definition = self.resolve_template(architecture, sandbox_profile, template_id, build_id)
        with self._lock:
            if operation_id in self._state['attempts']:
                raise ShanghaiError('creation_already_attempted', 409)
            self._state['attempts'][operation_id] = {'at': utc(), 'state': 'submitted', 'template_id': template_id, 'build_id': build_id}
            self._save()
        sid = None
        try:
            s, created = self._request('POST', '/sandboxes', {'templateID': template_id + ':' + build_id,
                'timeout': ttl_seconds, 'autoPause': False, 'autoResume': {'enabled': False}, 'secure': True,
                'allow_internet_access': True, 'envVars': {},
                'metadata': {'aries_environment': ENVIRONMENT, 'aries_operation': operation_id, 'aries_owner': self._state['owner']}})
            if s != 201 or not isinstance(created, dict):
                raise ShanghaiError('sandbox_creation_rejected' if 400 <= s < 500 else 'sandbox_creation_unconfirmed')
            sid = ident(created.get('sandboxID'))
            tokens = {k: created[k] for k in ('envdAccessToken', 'trafficAccessToken', 'envdVersion', 'domain') if k in created}
            row = {**definition, 'id': sid, 'sandbox_id': sid, 'purpose': purpose, 'created_at': utc(),
                   'ttl_seconds': ttl_seconds, 'connection': tokens, 'connection_check': {'status': 'pending'},
                   'connectable': False}
            with self._lock:
                self._remember(tokens); self._state['sandboxes'][sid] = row
                self._state['attempts'][operation_id].update(state='created', sandbox_id=sid); self._save()
            if on_created: on_created(self._public(row))
            detail = self._detail(sid)
            if detail.get('state') != 'running': raise ShanghaiError('sandbox_not_running', 409)
            try:
                box = self._sdk(sid, tokens)
                r = box.commands.run('uname -m', user='root', cwd='/', timeout=15, request_timeout=20)
                if r.exit_code != 0 or r.stdout.strip() != 'x86_64': raise ShanghaiError('guest_architecture_unconfirmed')
                row.update(connectable=True, connection_check={'status': 'verified', 'architecture': 'x86_64', 'checked_at': utc()})
            except Exception as exc:
                row.update(connection_check={'status': 'unverified', 'code': getattr(exc, 'code', 'guest_connection_unverified'), 'checked_at': utc()})
            with self._lock:
                self._state['sandboxes'][sid] = row
                self._state['attempts'][operation_id]['state'] = 'ready' if row['connectable'] else 'created_connection_unverified'
                self._save()
            return self._public(row)
        except Exception as exc:
            with self._lock:
                self._state['attempts'][operation_id].update(state='unknown' if sid is None else 'created_readback_failed',
                    error=getattr(exc, 'code', 'creation_unconfirmed')); self._save()
            raise

    def _sdk(self, sid, tokens):
        ident(sid)
        if not self.gateway_url: raise ShanghaiError('shanghai_data_gateway_not_configured', 503)
        from importlib.metadata import version
        if version('e2b') != '2.42.0' or version('agentsphere-e2b-patch') != '0.1.0':
            raise ShanghaiError('sdk_version_mismatch', 500)
        import agentsphere_e2b_patch
        agentsphere_e2b_patch.install()
        from e2b import Sandbox
        from e2b.connection_config import ConnectionConfig
        from packaging.version import Version
        for key in ('envdAccessToken', 'trafficAccessToken', 'envdVersion'):
            if not isinstance(tokens.get(key), str) or not tokens[key]: raise ShanghaiError('connection_ticket_missing', 409)
        config = ConnectionConfig(api_key=self._api_key, api_url=API, sandbox_url=self.gateway_url, debug=False,
            validate_api_key=False, request_timeout=30, extra_sandbox_headers={
                'X-API-Key': self._api_key, 'X-Access-Token': tokens['envdAccessToken'], 'E2b-Sandbox-Id': sid, 'E2b-Sandbox-Port': '49983'})
        box = Sandbox(sandbox_id=sid, sandbox_domain=urlsplit(self.gateway_url).hostname,
            envd_version=Version(tokens['envdVersion']), envd_access_token=tokens['envdAccessToken'],
            traffic_access_token=tokens['trafficAccessToken'], connection_config=config)
        headers = {k.lower(): v for k, v in box.connection_config.sandbox_headers.items()}
        if (box.connection_config.api_url != API or box.envd_api_url != self.gateway_url or
                headers.get('e2b-sandbox-id') != sid or headers.get('x-access-token') != tokens['envdAccessToken'] or
                headers.get('e2b-traffic-access-token') != tokens['trafficAccessToken']):
            raise ShanghaiError('sdk_environment_mismatch')
        return box

    def _box(self, sid):
        row = self._owned(sid)
        self._detail(sid)
        if row.get('deleted_at') or row.get('connection_check', {}).get('status') != 'verified':
            raise ShanghaiError('guest_connection_not_verified', 409)
        return self._sdk(sid, row['connection'])

    def run(self, sid, command, timeout=60, user='root', cwd='/'):
        number(timeout, 1, 900)
        if not isinstance(command, str) or len(command) > 65536: raise ShanghaiError('invalid_command', 400)
        start = time.monotonic()
        try: r = self._box(sid).commands.run(command, user=user, cwd=cwd, timeout=timeout, request_timeout=timeout + 10)
        except Exception as exc:
            if not all(hasattr(exc, k) for k in ('exit_code', 'stdout', 'stderr')): raise
            r = exc
        return {'exit_code': r.exit_code, 'stdout': self.redact(r.stdout)[:2<<20], 'stderr': self.redact(r.stderr)[:2<<20],
                'duration_seconds': time.monotonic() - start}

    def write_file(self, sid, path, data):
        if not isinstance(path, str) or not path.startswith('/') or '\x00' in path: raise ShanghaiError('invalid_path', 400)
        return self._box(sid).files.write(path, data, user='root', request_timeout=60)

    def delete(self, sid, owner=None):
        row = self._owned(sid)
        try: self._detail(sid)
        except ShanghaiError as exc:
            if exc.status != 404: raise
        else:
            s, _ = self._request('DELETE', '/sandboxes/' + sid)
            if s not in (200, 204, 404): raise ShanghaiError('sandbox_delete_unconfirmed')
        for _ in range(8):
            s, _ = self._request('GET', '/sandboxes/' + sid)
            if s == 404:
                with self._lock:
                    row['deleted_at'] = utc(); row['connectable'] = False; self._save()
                return {'sandbox_id': sid, 'absence_confirmed': True}
            time.sleep(1)
        raise ShanghaiError('sandbox_delete_unconfirmed')

    def renew(self, sid, ttl_seconds, **kwargs):
        ttl_seconds = number(ttl_seconds, 180, 3600)
        self._detail(sid)
        s, _ = self._request('POST', '/sandboxes/' + sid + '/timeout', {'timeout': ttl_seconds})
        if s not in (200, 204): raise ShanghaiError('sandbox_renewal_unconfirmed')
        return self._detail(sid)
