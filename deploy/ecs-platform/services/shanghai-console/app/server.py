"""Isolated Shanghai production console; loopback only, proxy authenticated."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit
import uuid

from shanghai_provider import ShanghaiProvider, ShanghaiError, API, HOST, ENVIRONMENT, GATEWAY_ID, ident, number, atomic, utc

WEB = Path(__file__).parent / 'web'
ORIGIN = 'https://8.222.193.197'


def mutation_guard(headers):
    if (headers.get('X-Aries-Environment') != ENVIRONMENT or
            headers.get('X-Aries-Production-Confirm') != HOST):
        raise ShanghaiError('explicit_shanghai_selection_required', 403)
    origin = headers.get('Origin')
    if origin != ORIGIN: raise ShanghaiError('same_origin_required', 403)
    if headers.get('Sec-Fetch-Site') == 'cross-site': raise ShanghaiError('cross_site_forbidden', 403)


class Application:
    def __init__(self, provider, root):
        self.provider = provider
        self.root = Path(root)
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.root.is_symlink(): raise ShanghaiError('state_symlink_forbidden', 500)
        self._lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='shanghai')
        self.jobs = {}
        for path in self.root.glob('*/job.json'):
            row = json.loads(path.read_text())
            if row.get('environment') != ENVIRONMENT: raise ShanghaiError('job_environment_mismatch', 500)
            if row.get('state') in ('queued', 'running'):
                row.update(state='needs_attention', error='service_restarted_execution_unconfirmed', finished_at=utc())
                atomic(path, row)
            self.jobs[row['id']] = row

    def benchmark_module(self):
        import benchmarks
        return benchmarks

    def capabilities(self):
        ready = bool(self.provider.gateway_url)
        try:
            module = self.benchmark_module()
            cases = module.CATALOG
            probes_ready = all((module.PROBES / name).is_file() for name in ('guest_probe.py', 'resource_native.c', 'stream.c', 'fio-3.39.tar.gz', 'libaio-source.tar.gz'))
        except ImportError:
            cases, probes_ready = [], False
        return {'environment': ENVIRONMENT, 'name': '华为云上海一生产', 'api_url': API, 'gateway_id': GATEWAY_ID,
                'gateway_url': self.provider.gateway_url, 'architecture': 'x86', 'default': False,
                'capabilities': {'templates': True, 'sandboxes': True, 'commands': ready,
                                 'benchmarks': ready and probes_ready, 'harness': False, 'concurrent': False},
                'reasons': {'commands': None if ready else '上海一数据面网关尚未配置；不会使用贵阳网关。',
                            'benchmarks': '上海一数据面网关尚未配置。' if not ready else None if probes_ready else '离线性能探针尚未部署完整。',
                            'harness': '上海一尚未部署独立 Harness、回放 Tape 与评分链路；请先在贵阳一灰度环境执行。',
                            'concurrent': '上海一尚未接入独立并发协调器；生产请求不会转发到灰度协调器。'},
                'cases': cases}

    def _save(self, job):
        atomic(self.root / job['id'] / 'job.json', job)

    def history(self):
        with self._lock: return sorted(self.jobs.values(), key=lambda j: j['created_at'], reverse=True)[:200]

    def get(self, jid):
        ident(jid)
        with self._lock: job = self.jobs.get(jid)
        if job is None: raise ShanghaiError('job_not_found', 404)
        return job

    def submit(self, kind, body):
        if not isinstance(body, dict): raise ShanghaiError('invalid_request', 400)
        # A request ID is a submission identity, never an excuse to globally
        # block unrelated new requests when an earlier outcome is uncertain.
        jid = ident(body.get('request_id'))
        fingerprint = hashlib.sha256(json.dumps({'kind': kind, 'body': body}, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if kind in ('create', 'benchmark'):
            ident(body.get('template_id')); ident(body.get('build_id'))
            number(body.get('ttl_seconds', 1800), 180, 3600)
        elif kind in ('command', 'delete'):
            ident(body.get('sandbox_id'))
        else: raise ShanghaiError('operation_not_supported', 400)
        if kind == 'command':
            if not self.capabilities()['capabilities']['commands']: raise ShanghaiError('shanghai_data_gateway_not_configured', 503)
            if not isinstance(body.get('command'), str) or not body['command'].strip() or len(body['command']) > 65536:
                raise ShanghaiError('invalid_command', 400)
            number(body.get('timeout_seconds', 60), 1, 900)
        if kind == 'benchmark':
            if not self.capabilities()['capabilities']['benchmarks']: raise ShanghaiError('shanghai_benchmarks_not_ready', 503)
            try: self.benchmark_module().validate_parameters(body.get('cases'), body.get('parameters'))
            except ValueError: raise ShanghaiError('invalid_benchmark_parameters', 400) from None
        with self._lock:
            if jid in self.jobs:
                if self.jobs[jid].get('request_fingerprint') != fingerprint:
                    raise ShanghaiError('idempotency_conflict', 409)
                return self.jobs[jid]
            sid = body.get('sandbox_id')
            if sid and any(j.get('sandbox_id') == sid and j['state'] in ('queued', 'running') for j in self.jobs.values()):
                raise ShanghaiError('sandbox_busy_with_active_operation', 409)
            if sum(j['state'] in ('queued', 'running') for j in self.jobs.values()) >= 4:
                raise ShanghaiError('shanghai_console_busy', 409)
            job = {'id': jid, 'kind': kind, 'environment': ENVIRONMENT, 'api_url': API,
                   'architecture': 'x86', 'created_at': utc(), 'state': 'queued',
                   'template_id': body.get('template_id'), 'build_id': body.get('build_id'),
                   'sandbox_id': body.get('sandbox_id'), 'request_fingerprint': fingerprint}
            (self.root / jid).mkdir(mode=0o700)
            self.jobs[jid] = job; self._save(job)
        self.pool.submit(self._work, job, body)
        return job

    def _work(self, job, body):
        start = time.monotonic()
        sid = None
        with self._lock:
            job.update(state='running', started_at=utc()); self._save(job)
        try:
            if job['kind'] in ('create', 'benchmark'):
                def created(value):
                    nonlocal sid
                    sid = value['id']
                    with self._lock:
                        job.update(sandbox_id=sid, phase='verifying_guest'); self._save(job)
                result = self.provider.create('x86', ttl_seconds=body.get('ttl_seconds', 1800), operation_id=job['id'],
                    template_id=body['template_id'], build_id=body['build_id'], on_created=created, retain_failed=True)
                if job['kind'] == 'benchmark':
                    if not result.get('connectable'): raise ShanghaiError('sandbox_connection_not_verified', 409)
                    def progress(event):
                        with self._lock: job['progress'] = event; self._save(job)
                    result = self.benchmark_module().run_suite(self.provider, sid, self.root / job['id'],
                        body['cases'], body.get('parameters'), progress_callback=progress)
                    # Provider assertion above guarantees where the guest is.
                    result['control_environment'] = ENVIRONMENT
                    result['control_api_url'] = API
                    atomic(self.root / job['id'] / 'report.json', result)
                job.update(result=result, state='completed' if job['kind'] == 'create' or result.get('status') == 'completed' else 'needs_attention')
                if job['kind'] == 'create' and not result.get('connectable'):
                    job.update(state='needs_attention', error='created_guest_connection_unverified')
            elif job['kind'] == 'command':
                result = self.provider.run(body['sandbox_id'], body['command'], timeout=body.get('timeout_seconds', 60))
                job.update(result=result, state='completed' if result['exit_code'] == 0 else 'failed')
            else:
                job.update(result=self.provider.delete(body['sandbox_id']), state='completed')
        except Exception as exc:
            job.update(state='needs_attention', error=getattr(exc, 'code', 'operation_unconfirmed'))
        finally:
            # Only temporary benchmark sandboxes created by this exact job are
            # cleaned. Manual sandboxes are retained, including failed probes.
            if job['kind'] == 'benchmark' and sid:
                try: job['cleanup'] = self.provider.delete(sid)
                except Exception as exc:
                    job.update(state='needs_attention', cleanup={'absence_confirmed': False, 'error': getattr(exc, 'code', 'cleanup_unconfirmed')})
            with self._lock:
                job.update(finished_at=utc(), duration_seconds=time.monotonic() - start); self._save(job)


def handler(app, proxy_token):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'AriesShanghai'
        def log_message(self, fmt, *args): pass
        def _auth(self, mutation=False):
            token = self.headers.get('X-Aries-Shanghai-Token', '')
            if not hmac.compare_digest(token, proxy_token): raise ShanghaiError('proxy_authentication_required', 401)
            if mutation: mutation_guard(self.headers)
        def reply(self, status, data, ctype='application/json; charset=utf-8', attachment=None):
            raw = json.dumps(data, ensure_ascii=False).encode() if ctype.startswith('application/json') else data
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'")
            if attachment: self.send_header('Content-Disposition', 'attachment; filename="' + attachment + '"')
            self.end_headers(); self.wfile.write(raw)
        def _error(self, exc):
            self.reply(getattr(exc, 'status', 500), {'error': getattr(exc, 'code', 'server_error'), 'environment': ENVIRONMENT})
        def do_GET(self):
            try:
                self._auth()
                path = urlsplit(self.path).path
                if path in ('/', '/app.js', '/style.css'):
                    name = 'index.html' if path == '/' else path[1:]
                    ct = 'text/html; charset=utf-8' if name.endswith('.html') else 'text/javascript; charset=utf-8' if name.endswith('.js') else 'text/css; charset=utf-8'
                    return self.reply(200, (WEB / name).read_bytes(), ct)
                if path == '/api/environment': return self.reply(200, app.capabilities())
                if path == '/api/templates': return self.reply(200, {'templates': app.provider.template_inventory(refresh=True), 'environment': ENVIRONMENT})
                if path == '/api/sandboxes': return self.reply(200, {'sandboxes': app.provider.list_sandboxes(), 'environment': ENVIRONMENT})
                if path == '/api/jobs': return self.reply(200, {'jobs': app.history(), 'environment': ENVIRONMENT})
                m = re.fullmatch(r'/api/jobs/([A-Za-z0-9_-]{1,128})(/download)?', path)
                if m: return self.reply(200, app.get(m[1]), attachment=m[1] + '.json' if m[2] else None)
                raise ShanghaiError('not_found', 404)
            except Exception as exc: self._error(exc)
        def do_POST(self):
            try:
                self._auth(mutation=True)
                if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                    raise ShanghaiError('json_required', 400)
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 131072: raise ShanghaiError('invalid_request_size', 400)
                body = json.loads(self.rfile.read(length))
                paths = {'/api/sandboxes/create': 'create', '/api/sandboxes/delete': 'delete',
                         '/api/commands': 'command', '/api/benchmarks': 'benchmark'}
                kind = paths.get(self.path)
                if not kind: raise ShanghaiError('not_found', 404)
                return self.reply(202, app.submit(kind, body))
            except Exception as exc: self._error(exc)
    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/opt/aries-shanghai-console/config/provider.private.json')
    parser.add_argument('--state', default='/data/aries/shanghai-console/state')
    parser.add_argument('--token-file', default='/opt/aries-shanghai-console/config/proxy-token')
    parser.add_argument('--port', type=int, default=19534)
    args = parser.parse_args()
    os.umask(0o077)
    p = Path(args.token_file)
    if p.is_symlink() or p.stat().st_mode & 0o077: raise RuntimeError('private_proxy_token_required')
    token = p.read_text().strip()
    if len(token) < 32: raise RuntimeError('proxy_token_too_short')
    provider = ShanghaiProvider(args.config, Path(args.state) / 'provider')
    app = Application(provider, Path(args.state) / 'jobs')
    ThreadingHTTPServer(('127.0.0.1', args.port), handler(app, token)).serve_forever()


if __name__ == '__main__': main()
