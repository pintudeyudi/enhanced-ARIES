"""Durable interactive creation status; polling never submits a cloud request."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
import time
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
        self.rechecking = set()
        self.recheck_after = {}
        self.connection_rechecks = set()
        self.retained_checks = set()
        self.retained_check_after = {}
        self.creation_workers = set()
        self.persistence_failures = set()
        for path in self.root.glob('*.json'):
            try:
                record = json.loads(path.read_text())
                checked_id(record['id'])
                self.records[record['id']] = record
            except Exception:
                continue
        retained = [r for r in self.records.values() if r['status'] in ('connection_failed', 'rechecking')]
        for record in retained:
            self.update(record, status='connection_failed', retained_creation=True,
                        phase='沙箱已保留，正在只读核对状态；不会自动重新连接或创建')
        interrupted = [r for r in self.records.values() if r['status'] in ACTIVE or r['status'] == 'uncertain']
        for record in interrupted:
            self.update(record, status='running', phase='服务重启，正在核对原创建请求；不会重复创建')
        if interrupted:
            threading.Thread(target=self.recover, args=(interrupted,), daemon=True).start()
        for record in retained:
            self.refresh_retained(record, background=True, force=True)

    def update(self, record, **fields):
        with self.lock:
            if record.get('status') == 'manual_closed' and fields.get('status', 'manual_closed') != 'manual_closed':
                return
            if fields.get('finished_at'):
                end = record.get('execution_finished_at') or record.get('finished_at') or fields['finished_at']
                fields['execution_finished_at'] = end
                fields['finished_at'] = end
            if (fields and record['id'] not in self.persistence_failures and
                    all(record.get(k) == v for k, v in fields.items())):
                return
            record.update(fields)
            record['updated_at'] = utc()
            try:
                atomic_json(self.root / (record['id'] + '.json'), record)
            except Exception:
                self.persistence_failures.add(record['id'])
                raise
            self.persistence_failures.discard(record['id'])

    def public(self, record):
        value = {k: deepcopy(v) for k, v in record.items() if k != 'digest'}
        finished = record.get('execution_finished_at') or record.get('finished_at')
        end = datetime.fromisoformat(finished) if finished else datetime.now(timezone.utc)
        value['elapsed_seconds'] = max(0, (end - datetime.fromisoformat(record['created_at'])).total_seconds())
        value['can_release_unknown'] = False
        if record.get('status') == 'uncertain' and not record.get('sandbox_id'):
            try:
                snapshot = self.provider.creation_operation_snapshot(record['id'])
                value['attempt_id'] = snapshot.get('attempt_id')
                value['can_release_unknown'] = bool(snapshot.get('attempt_id') and
                    snapshot.get('attempt_status') in ('reserved', 'ambiguous') and
                    not snapshot.get('sandbox_id') and not snapshot.get('creation_worker_active') and
                    not self._operation_worker_active(record['id']))
            except Exception:
                pass
        return value

    def _operation_worker_active(self, request_id):
        return any(request_id in getattr(self, name, set()) for name in
                   ('creation_workers', 'connection_rechecks', 'rechecking', 'retained_checks'))

    def _close_released_unknown(self, record, snapshot):
        audit = snapshot.get('manual_release') or {}
        if (snapshot.get('attempt_status') != 'operator_released_unknown' or
                snapshot.get('sandbox_id') or record.get('sandbox_id') or
                not snapshot.get('attempt_id') or audit.get('operation_id') != record['id'] or
                audit.get('attempt_id') != snapshot['attempt_id'] or
                record.get('attempt_id') not in (None, snapshot['attempt_id']) or
                snapshot.get('architecture') != record['architecture'] or
                any(record.get(k) and record[k] != snapshot.get(k) for k in ('template_id', 'build_id'))):
            raise GrayError('creation_release_binding_mismatch', 409)
        error = record.get('creation_error') or snapshot.get('creation_error')
        end = record.get('execution_finished_at') or record.get('finished_at') or snapshot.get('execution_finished_at') or audit['at']
        self.update(record, status='manual_closed', manual_release=True,
                    manual_release_audit=deepcopy(audit), attempt_id=snapshot['attempt_id'],
                    phase='已人工关闭本地等待；云端创建结果仍未知，保留 1 个潜在沙箱配额',
                    unknown_remote_outcome=True, potential_quota=1,
                    finished_at=end, **({'creation_error':deepcopy(error), 'error':error['code']} if error else {}))

    def release_unknown(self, request_id, attempt_id):
        """Release one acknowledged unknown outcome; never submit cloud mutations."""
        checked_id(request_id)
        checked_id(attempt_id)
        with self.lock:
            record = self.records.get(request_id)
            if record is None:
                raise GrayError('sandbox_operation_not_found', 404)
            if self._operation_worker_active(request_id):
                raise GrayError('creation_release_worker_active', 409)
            snapshot = self.provider.creation_operation_snapshot(request_id)
            if (snapshot.get('attempt_id') != attempt_id or record.get('attempt_id') not in (None, attempt_id) or
                    snapshot.get('architecture') != record['architecture'] or
                    any(record.get(k) and record[k] != snapshot.get(k) for k in ('template_id', 'build_id'))):
                raise GrayError('creation_release_binding_mismatch', 409)
            if record.get('sandbox_id') or snapshot.get('sandbox_id'):
                raise GrayError('creation_release_has_sandbox_identity', 409)
            if record['status'] not in ('uncertain', 'manual_closed'):
                raise GrayError('creation_release_not_unknown', 409)
            # Provider ledger is the durable commit point. A crash before the
            # following operation write is recovered from this exact attempt.
            snapshot = self.provider.release_unknown_creation(request_id, attempt_id)
            self._close_released_unknown(record, snapshot)
            return self.public(record)

    def list(self):
        with self.lock:
            records = sorted(self.records.values(), key=lambda r: (r['status'] in ACTIVE or r['status'] == 'uncertain', r['created_at']), reverse=True)
            uncertain = [r for r in records if r['status'] == 'uncertain']
            retained = [r for r in records[:20] if self._retained_pollable(r)]
        for record in uncertain:
            self.recheck(record, background=True)
        for record in retained:
            self.refresh_retained(record, background=True)
        with self.lock:
            return [self.public(r) for r in records[:20]]

    def recheck(self, record, *, background=False, force=False):
        request_id = record['id']
        with self.lock:
            if (record['status'] != 'uncertain' or request_id in self.rechecking or
                    (not force and time.monotonic() < self.recheck_after.get(request_id, 0))):
                return
            self.rechecking.add(request_id)
        def run():
            try:self.recover([record])
            finally:
                with self.lock:
                    self.rechecking.discard(request_id)
                    self.recheck_after[request_id] = time.monotonic() + 30
        if background:
            try:threading.Thread(target=run, daemon=True).start()
            except Exception:
                with self.lock:self.rechecking.discard(request_id)
        else:run()

    def busy(self):
        with self.lock:
            return bool(self.connection_rechecks or self.creation_workers) or any(r['status'] in ACTIVE for r in self.records.values())

    def get(self, request_id):
        checked_id(request_id)
        with self.lock:
            if request_id not in self.records:
                raise GrayError('sandbox_operation_not_found', 404)
            record = self.records[request_id]
        if record['status'] == 'uncertain':
            # Polling can reconcile the original, durably owned SID by GET;
            # it must never submit a create/connect/delete or repeat setup.
            snapshot = self.provider.creation_operation_snapshot(request_id)
            self.recheck(record, force=bool(snapshot.get('deleted')))
        elif self._retained_pollable(record):
            try:snapshot = self.provider.creation_operation_snapshot(request_id)
            except Exception:snapshot = {}
            self.refresh_retained(record, force=bool(snapshot.get('deleted')))
        with self.lock:
            return self.public(record)

    @staticmethod
    def _retained_pollable(record):
        return (record['status'] == 'connection_failed' or
                record['status'] == 'ready' and record.get('retained_creation'))

    def refresh_retained(self, record, *, background=False, force=False):
        """Read-only refresh, separate from an explicitly requested guest check."""
        request_id = record['id']
        with self.lock:
            if (not self._retained_pollable(record) or request_id in self.retained_checks or
                    request_id in self.connection_rechecks or
                    not force and time.monotonic() < self.retained_check_after.get(request_id, 0)):
                return
            self.retained_checks.add(request_id)
        def run():
            try:self.recover([record])
            finally:
                with self.lock:
                    self.retained_checks.discard(request_id)
                    self.retained_check_after[request_id] = time.monotonic() + 30
        if background:
            try:threading.Thread(target=run, daemon=True).start()
            except Exception:
                with self.lock:self.retained_checks.discard(request_id)
        else:run()

    def _retained_update(self, record, generation, **fields):
        with self.lock:
            # A slow GET from before an explicit recheck cannot overwrite the
            # new result, including when the recheck has already completed.
            if (record.get('connection_recheck_generation', 0) != generation or
                    record['status'] == 'rechecking'):
                return
            self.update(record, **fields)

    def _validate_box(self, record, box, sid):
        if box.get('id') != sid or not box.get('allowed') or box.get('architecture') != record['architecture']:
            raise GrayError('recovered_sandbox_identity_unconfirmed')
        if record.get('template_id') and any(box.get(k) != record[k] for k in ('template_id', 'build_id')):
            raise GrayError('recovered_sandbox_template_mismatch')

    def _diagnostic_fields(self, box):
        check = deepcopy(box.get('connection_check') or {})
        retained = bool(box.get('diagnostic_retained')) or check.get('status') != 'verified'
        return {'status': 'connection_failed' if retained else 'ready',
                'phase': '云端沙箱已创建，但连接校验失败；已保留原实例，请检查诊断或手动复核' if retained else '连接复核已通过；原到期时间不变，如需延长请手动续期',
                'diagnostic_retained': retained, 'retained_creation': True,
                'connection_check': check, 'error': check.get('code') if retained else None,
                'sandbox_id': box['id'], 'sandbox': self.project(box),
                'finished_at': utc(), 'manual_renewal_required': True,
                'keepalive_suppressed': True, 'diagnostic_refresh_error': None}

    def recheck_connection(self, request_id):
        """Explicit asynchronous uname recheck; never create, delete or renew."""
        checked_id(request_id)
        with self.lock:
            if request_id not in self.records:
                raise GrayError('sandbox_operation_not_found', 404)
            record = self.records[request_id]
            if request_id in self.connection_rechecks or record['status'] == 'rechecking':
                return self.public(record)
            if record['status'] == 'ready' and record.get('retained_creation'):
                return self.public(record)
            if record['status'] != 'connection_failed' or not record.get('sandbox_id'):
                raise GrayError('sandbox_connection_recheck_not_available', 409)
            if self.stopping:
                raise GrayError('console_restarting', 503)
            sid = checked_id(record['sandbox_id'])
            self.connection_rechecks.add(request_id)
            try:
                self.update(record, status='rechecking', phase='正在复核同一沙箱连接；不会重新创建或修改到期时间',
                            connection_recheck_generation=record.get('connection_recheck_generation', 0) + 1,
                            connection_recheck_started_at=utc(), connection_recheck_error=None)
            except Exception:
                self.connection_rechecks.discard(request_id)
                raise
        def run():
            try:
                box = self.provider.recheck_connection(sid)
                self._validate_box(record, box, sid)
                fields = self._diagnostic_fields(box)
                if not box.get('diagnostic_retained') and box.get('connection_check', {}).get('status') != 'verified':
                    raise GrayError('sandbox_connection_recheck_unconfirmed')
                self.update(record, **fields, connection_recheck_finished_at=utc())
            except Exception as exc:
                error = exc.code if isinstance(exc, GrayError) else self.provider.redact(str(exc))[:500]
                absent = isinstance(exc, GrayError) and exc.code == 'sandbox_not_found' and exc.status == 404
                self.update(record, status='failed' if absent else 'connection_failed',
                            phase='灰度接口确认沙箱已不存在；不会重新创建' if absent else '连接复核未通过，原沙箱仍保留；未修改到期时间',
                            error=error, connection_recheck_error=error, connection_recheck_finished_at=utc(),
                            finished_at=utc(),
                            **({'sandbox':None,'diagnostic_retained':False,'absence_confirmed':True,
                                'absence_confirmed_by':'gray_exact_sid_get_404','absence_checked_at':utc()} if absent else {}))
            finally:
                with self.lock:self.connection_rechecks.discard(request_id)
        try:threading.Thread(target=run, daemon=True).start()
        except Exception:
            with self.lock:self.connection_rechecks.discard(request_id)
            self.update(record, status='connection_failed', phase='复核线程未启动；原沙箱保持不变',
                        connection_recheck_error='connection_recheck_worker_unavailable')
        with self.lock:return self.public(record)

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
            self.creation_workers.add(request_id)
            try:
                threading.Thread(target=self.execute, args=(record,), daemon=True).start()
            except Exception:
                self.creation_workers.discard(request_id)
                self.update(record, status='failed', error='creation_worker_unavailable', finished_at=utc())
                raise
            return self.public(record)

    def execute(self, record):
        try:
            self.update(record, status='running', phase='正在准备创建灰度沙箱')
            box = self.provider.create(record['architecture'], ttl_seconds=record['ttl_seconds'],
                operation_id=record['id'], sandbox_profile=record.get('sandbox_profile', 'resources'),
                **{k: record[k] for k in ('template_id', 'build_id') if k in record},
                on_progress=lambda phase: self.update(record, phase=PHASES.get(phase, '正在创建灰度沙箱')))
            if box.get('diagnostic_retained'):
                self.update(record, **self._diagnostic_fields(box))
                return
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
            if snapshot.get('attempt_id'):
                fields['attempt_id'] = snapshot['attempt_id']
            original = snapshot.get('creation_error') or {'code':error, 'http_status':None, 'request_id':None, 'at':utc()}
            self.update(record, status='uncertain' if ambiguous else 'failed',
                        phase='创建结果待核对，请勿重复创建' if ambiguous else '创建失败',
                        error=error, creation_error=deepcopy(original),
                        finished_at=snapshot.get('execution_finished_at') or utc(), **fields)
        finally:
            with self.lock:
                self.creation_workers.discard(record['id'])

    def recover(self, records):
        """Read-only ledger recovery. Never replay POST or delete user sandboxes."""
        for record in records:
            sid, looked_up = None, False
            with self.lock:
                if record.get('status') == 'manual_closed':
                    continue
                diagnostic = bool(record.get('retained_creation') or record.get('diagnostic_retained'))
                generation = record.get('connection_recheck_generation', 0)
            try:
                snapshot = self.provider.creation_operation_snapshot(record['id'])
                if snapshot.get('attempt_status') == 'operator_released_unknown':
                    with self.lock:
                        self._close_released_unknown(record, snapshot)
                    continue
                retained_fields = {}
                if snapshot.get('attempt_id'):
                    retained_fields['attempt_id'] = snapshot['attempt_id']
                if snapshot.get('creation_error') and not record.get('creation_error'):
                    retained_fields['creation_error'] = deepcopy(snapshot['creation_error'])
                if not record.get('execution_finished_at') and snapshot.get('execution_finished_at'):
                    retained_fields['execution_finished_at'] = snapshot['execution_finished_at']
                if retained_fields:
                    self.update(record, **retained_fields)
                diagnostic = bool(diagnostic or snapshot.get('diagnostic_retained') or
                                  snapshot.get('attempt_status') == 'connection_failed')
                sid = snapshot.get('sandbox_id')
                if sid and (not snapshot.get('owned') or not snapshot.get('identity_matches') or
                            record.get('sandbox_id') not in (None, sid)):
                    raise GrayError('recovered_creation_binding_unconfirmed')
                if diagnostic:
                    if snapshot.get('deleted'):
                        self._retained_update(record, generation, status='failed',
                            phase='原沙箱已删除或到期释放；不会自动重新创建', error='sandbox_not_found',
                            sandbox=None, diagnostic_retained=False, finished_at=utc(),
                            absence_confirmed=True, absence_confirmed_by='provider_deletion_ledger',
                            absence_checked_at=utc(), diagnostic_refresh_error=None)
                        continue
                    if not sid or snapshot.get('attempt_status') not in ('ready', 'connection_failed'):
                        raise GrayError('recovered_creation_binding_unconfirmed')
                    looked_up = True
                    box = self.provider.get(sid)
                    self._validate_box(record, box, sid)
                    if box.get('state') in ('deleted', 'expired', 'terminated', 'stopped', 'killed'):
                        self._retained_update(record, generation, status='failed', error='sandbox_not_running',
                            phase='灰度接口报告沙箱已停止或过期；不会自动重新创建', sandbox=self.project(box),
                            diagnostic_retained=False, finished_at=utc(), diagnostic_refresh_error=None)
                        continue
                    box = deepcopy(box)
                    if not box.get('connection_check') and snapshot.get('connection_check'):
                        box['connection_check'] = deepcopy(snapshot['connection_check'])
                    if snapshot.get('attempt_status') == 'connection_failed':
                        box['diagnostic_retained'] = True
                    fields = self._diagnostic_fields(box)
                    fields['finished_at'] = record.get('finished_at') or fields['finished_at']
                    self._retained_update(record, generation, **fields)
                    continue
                if snapshot['attempt_status'] == 'ready' and sid and not snapshot.get('deleted'):
                    looked_up = True
                    box = self.provider.get(sid)
                    if box.get('id') != sid or not box.get('allowed') or box.get('architecture') != record['architecture']:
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
                                error='creation_interrupted', finished_at=utc(),
                                **({'absence_confirmed':True, 'absence_confirmed_by':'provider_deletion_ledger'} if snapshot.get('deleted') else {}))
                else:
                    fields = {'sandbox_id': sid} if sid else {}
                    if sid:
                        # identified means POST returned a concrete SID but guest
                        # verification did not finish. A fresh 404 may unblock;
                        # a live instance must not be promoted to ready here.
                        looked_up = True
                        box = self.provider.get(sid)
                        if box.get('id') != sid or box.get('architecture') != record['architecture']:
                            raise GrayError('recovered_sandbox_identity_unconfirmed')
                        if record.get('template_id') and any(box.get(k) != record[k] for k in ('template_id', 'build_id')):
                            raise GrayError('recovered_sandbox_template_mismatch')
                    self.update(record, status='uncertain', phase='原创建请求结果仍待核对，请勿重复创建',
                                error=(record.get('creation_error') or {}).get('code') or record.get('error') or 'creation_interrupted_unknown_result',
                                finished_at=utc(), **fields)
            except Exception as exc:
                error = exc.code if isinstance(exc, GrayError) else self.provider.redact(str(exc))[:500]
                absent = bool(sid and looked_up and isinstance(exc, GrayError) and error == 'sandbox_not_found' and exc.status == 404)
                if diagnostic:
                    if absent:
                        self._retained_update(record, generation, status='failed',
                            phase='灰度接口确认原沙箱已不存在；不会自动重新创建', error=error,
                            sandbox=None, diagnostic_retained=False, finished_at=utc(),
                            absence_confirmed=True, absence_confirmed_by='gray_exact_sid_get_404',
                            absence_checked_at=utc(), diagnostic_refresh_error=None)
                    else:
                        # A failed read does not turn a durably identified
                        # diagnostic sandbox into a global ambiguous POST lock.
                        self._retained_update(record, generation,
                            status='ready' if record['status'] == 'ready' else 'connection_failed',
                            phase='保留沙箱的当前状态暂未查证；上次连接诊断仍保留，不会自动重建',
                            retained_creation=True, diagnostic_refresh_error=error)
                    continue
                self.update(record, status='failed' if absent else 'uncertain',
                            phase='已通过灰度接口确认原沙箱不存在，可以重新创建' if absent else '无法确认原创建结果，请勿重复创建',
                            error=error if absent or not record.get('creation_error') else record['creation_error']['code'],
                            recovery_error=error, finished_at=utc(),
                            **({'absence_confirmed':True, 'absence_confirmed_by':'gray_exact_sid_get_404',
                                'absence_checked_at':utc(), 'sandbox_id':sid} if absent else {}))
