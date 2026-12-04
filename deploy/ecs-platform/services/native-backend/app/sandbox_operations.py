"""Durable interactive creation status; polling never submits a cloud request."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
from gray_provider import GrayError, atomic_json, checked_id, utc

ACTIVE = {'queued', 'running'}
PHASES = {'template_check': '正在核对灰度模板和 build',
          'create_submit': '已提交灰度创建请求，等待平台分配',
          'instance_verify': '正在核对沙箱身份、规格和生命周期',
          'connection_check': '正在连接沙箱并核对实际架构'}

class SandboxOperations:
    def __init__(self, provider, root, project, residents=None):
        self.provider, self.root, self.project = provider, Path(root), project
        self.residents = residents
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.records = {}
        self.stopping = False
        for path in self.root.glob('*.json'):
            try:
                record = json.loads(path.read_text())
                checked_id(record['id'])
                self.records[record['id']] = record
            except Exception:
                continue
        interrupted = [r for r in self.records.values() if r['status'] in ACTIVE or r['status'] == 'uncertain']
        for record in interrupted:
            self.update(record, status='running', phase='服务重启，正在核对原创建请求；不会重复创建')
        if interrupted:
            threading.Thread(target=self.recover, args=(interrupted,), daemon=True).start()

    def update(self, record, **fields):
        with self.lock:
            record.update(fields)
            record['updated_at'] = utc()
            atomic_json(self.root / (record['id'] + '.json'), record)

    def public(self, record):
        value = {k: deepcopy(v) for k, v in record.items() if k != 'digest'}
        end = datetime.fromisoformat(record['finished_at']) if record.get('finished_at') else datetime.now(timezone.utc)
        value['elapsed_seconds'] = max(0, (end - datetime.fromisoformat(record['created_at'])).total_seconds())
        return value

    def list(self):
        with self.lock:
            records = sorted(self.records.values(), key=lambda r: (r['status'] in ACTIVE or r['status'] == 'uncertain', r['created_at']), reverse=True)
            return [self.public(r) for r in records[:20]]

    def busy(self):
        with self.lock:
            return any(r['status'] in ACTIVE for r in self.records.values())

    def get(self, request_id):
        checked_id(request_id)
        with self.lock:
            if request_id not in self.records:
                raise GrayError('sandbox_operation_not_found', 404)
            record = self.records[request_id]
        if record['status'] == 'uncertain':
            # An explicit dashboard deletion may have resolved the ambiguity.
            # Only the provider's confirmed-deletion ledger can unlock it.
            snapshot = self.provider.creation_operation_snapshot(request_id)
            if snapshot.get('deleted'):
                self.update(record, status='failed', phase='已确认原请求的沙箱已删除，可以重新创建',
                            error='previous_sandbox_deleted', finished_at=utc())
        with self.lock:
            return self.public(record)

    def start(self, body):
        if not isinstance(body, dict) or set(body) - {'request_id', 'architecture', 'ttl_seconds', 'keepalive_hours', 'sandbox_profile', 'template_id', 'build_id'}:
            raise GrayError('unknown_or_forbidden_request_field', 400)
        request_id = checked_id(body.get('request_id'))
        architecture, ttl = body.get('architecture'), body.get('ttl_seconds', 1800)
        if architecture not in ('x86', 'arm'):
            raise GrayError('architecture_not_allowed', 400)
        if type(ttl) is not int or not 60 <= ttl <= 3600:
            raise GrayError('invalid_sandbox_ttl', 400)
        profile = body.get('sandbox_profile', 'resources')
        if profile not in ('resources', 'harness'):
            raise GrayError('sandbox_profile_not_allowed', 400)
        selected = {}
        if 'template_id' in body or 'build_id' in body:
            if not body.get('template_id') or not body.get('build_id'):
                raise GrayError('template_and_build_required', 400)
            selected = {k: checked_id(body[k]) for k in ('template_id', 'build_id')}
        keepalive = body.get('keepalive_hours', 0)
        if type(keepalive) is not int or keepalive not in (0, 1, 4, 8):
            raise GrayError('invalid_keepalive_hours', 400)
        if keepalive and self.residents is None:
            raise GrayError('resident_manager_unavailable', 503)
        canonical = {'architecture': architecture, 'ttl_seconds': 3600 if keepalive else ttl}
        # Preserve old idempotency digests for the default, nonresident request.
        if keepalive:
            canonical['keepalive_hours'] = keepalive
        if profile != 'resources':
            canonical['sandbox_profile'] = profile
        canonical.update(selected)
        digest = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
        with self.lock:
            if request_id in self.records:
                old = self.records[request_id]
                if old['digest'] != digest:
                    raise GrayError('request_id_reused_with_different_payload', 409)
                return self.public(old)
            if self.stopping:
                raise GrayError('console_restarting', 503)
            if any(r['status'] in ACTIVE or r['status'] == 'uncertain' for r in self.records.values()):
                raise GrayError('sandbox_creation_already_in_progress', 409)
            record = {**canonical, 'id': request_id, 'digest': digest, 'status': 'queued',
                      'phase': '创建请求已保存，等待工作线程', 'created_at': utc()}
            self.update(record)
            self.records[request_id] = record
            threading.Thread(target=self.execute, args=(record,), daemon=True).start()
            return self.public(record)

    def execute(self, record):
        try:
            self.update(record, status='running', phase='正在准备创建灰度沙箱')
            box = self.provider.create(record['architecture'], ttl_seconds=record['ttl_seconds'],
                operation_id=record['id'], sandbox_profile=record.get('sandbox_profile', 'resources'),
                **{k: record[k] for k in ('template_id', 'build_id') if k in record},
                on_progress=lambda phase: self.update(record, phase=PHASES.get(phase, '正在创建灰度沙箱')))
            # Creation succeeded. Persist this identity before the independent
            # keepalive step so renewal failures never masquerade as creation
            # ambiguity or invite a duplicate sandbox creation.
            self.update(record, status='running', phase='沙箱已创建，正在完成保留设置',
                        sandbox_id=box['id'], sandbox=self.project(box))
            extras = {}
            if record.get('keepalive_hours'):
                try:
                    extras['residency'] = self.residents.set(box['id'], record['keepalive_hours'])
                    box = self.provider.get(box['id'])
                except Exception as exc:
                    extras['keepalive_error'] = exc.code if isinstance(exc, GrayError) else 'resident_renewal_failed'
                    extras['residency'] = self.residents.snapshot(box['id'])
            self.update(record, status='ready',
                        phase='沙箱已就绪，但保留续期未确认；请查看详情' if extras.get('keepalive_error') else '沙箱已就绪',
                        sandbox_id=box['id'], sandbox=self.project(box), finished_at=utc(), **extras)
        except Exception as exc:
            error = exc.code if isinstance(exc, GrayError) else self.provider.redact(str(exc))[:500]
            try:
                snapshot = self.provider.creation_operation_snapshot(record['id'])
            except Exception:
                snapshot = {'attempt_status': 'ambiguous'}
            ambiguous = (snapshot['attempt_status'] in ('reserved', 'ambiguous') or
                         (bool(snapshot.get('sandbox_id')) and not snapshot.get('deleted')) or
                         error == 'previous_creation_ambiguous')
            fields = {'sandbox_id': snapshot['sandbox_id']} if snapshot.get('sandbox_id') else {}
            self.update(record, status='uncertain' if ambiguous else 'failed',
                        phase='创建结果待核对，请勿重复创建' if ambiguous else '创建失败',
                        error=error, finished_at=utc(), **fields)

    def recover(self, records):
        """Read-only ledger recovery. Never replay POST or delete user sandboxes."""
        for record in records:
            try:
                snapshot = self.provider.creation_operation_snapshot(record['id'])
                sid = snapshot.get('sandbox_id')
                if snapshot['attempt_status'] == 'ready' and sid and not snapshot.get('deleted'):
                    box = self.provider.get(sid)
                    if not box.get('allowed') or box.get('architecture') != record['architecture']:
                        raise GrayError('recovered_sandbox_identity_unconfirmed')
                    if record.get('template_id') and any(box.get(k) != record[k] for k in ('template_id', 'build_id')):
                        raise GrayError('recovered_sandbox_template_mismatch')
                    extras = {}
                    if record.get('keepalive_hours'):
                        residency = self.residents.snapshot(sid) if self.residents else None
                        extras['residency'] = residency
                        if not residency or not residency.get('enabled') or residency.get('error'):
                            extras['keepalive_error'] = (residency or {}).get('error') or 'resident_setup_interrupted'
                    self.update(record, status='ready', phase='已找回创建成功的灰度沙箱；请核对保留状态' if extras.get('keepalive_error') else '已找回创建成功的灰度沙箱',
                                sandbox_id=sid, sandbox=self.project(box), finished_at=utc(), **extras)
                elif snapshot.get('deleted') or (not sid and snapshot['attempt_status'] in ('not_found', 'rejected')):
                    self.update(record, status='failed', phase='原请求已终止；没有需要继续等待的沙箱',
                                error='creation_interrupted', finished_at=utc())
                else:
                    fields = {'sandbox_id': sid} if sid else {}
                    self.update(record, status='uncertain', phase='服务重启前的创建结果待核对，请勿重复创建',
                                error='creation_interrupted_unknown_result', finished_at=utc(), **fields)
            except Exception as exc:
                error = exc.code if isinstance(exc, GrayError) else self.provider.redact(str(exc))[:500]
                self.update(record, status='failed' if error == 'sandbox_not_found' else 'uncertain',
                            phase='原沙箱已不存在' if error == 'sandbox_not_found' else '无法确认原创建结果，请勿重复创建',
                            error=error, finished_at=utc())
