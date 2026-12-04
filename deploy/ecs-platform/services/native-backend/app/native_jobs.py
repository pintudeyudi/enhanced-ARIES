"""Native Jiuwen jobs on Jump1, with mandatory gray-only lifecycle wrapper.

Public job directories hold only safe reports and captured deliverables. Native
profiles, Tape, logs and credentials stay under the separate private state tree.
"""
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import threading
import time

from native_performance import build_report
from native_progress import ProgressReader
from native_profiling import selection, profile_config, archive_environment, public_receipt
from slot_config import slot_ports, slot_subnet

GRAY = 'https://agentsandbox-gray.cn-southwest-2.myhuaweicloud.com'
TAPE_SHA = '6a15976b408e008a238c34e60e417006a989963b42e4f4db1ea042bd13df9c17'
BINARY_SHA = '21ae8c0048cc1ba92b63ca21544f992426fbee28f7a7c12a3649ff2de62db7d7'
ADAPTER_SHA = 'b43a172d081c8de36b76aa63261f528fdcb1f06fe0ebc99501fe9790ca52247d'
CUSTOM_SHA = '99d38838e09ca35855c54a053ddb905decbdd9c9646e7cb27c87561ce8a9ce08'
LEGACY_HARNESS_IMAGE = 'swr.cn-southwest-2.myhuaweicloud.com/benchmark-zhoutao/aries-jiuwenswarm:0.2.3-e2c9d519-image8-presentation1@sha256:c6eca9c7caeb67f544148df444b5bfb0e1f2be2250090e530d0e619ec83a33dd'
HARNESS_IMAGE = 'swr.cn-southwest-2.myhuaweicloud.com/benchmark-zhoutao/aries-jiuwenswarm:0.2.3-e2c9d519-image8-presentation1-profiling-20261103-r2@sha256:b5229f0808e7bae98895da68c8dc4694801820464bc63d6d31bfff4e0033092e'
# The upstream revision/lock remains the Tape identity. The derived image and
# patch evidence separately identify this native bug fix; old recordings keep
# their exact source image on custom replay.
MODE_FIXED_HARNESS_IMAGE = 'aries-local/jiuwenswarm:mode-fix-20261118-r1@sha256:02251a96366c1f77341d288decedb7353c0fd7dfe4ef1e1e5fe93cf7c5845e74'
MODE_FIX_PATCH_NAME = 'jiuwenswarm-runtime-mode-display-v1'
MODE_FIX_PATCH_SHA256 = '395f5c516246e7badf7c4e726c7dbf11e4fe2503af90608025ae8a42ad0277e5'
MODE_FIX_MANIFEST_SHA256 = '5584dae689f553981e1e231d4bb046b2b7e63da1760d58907782f6c291690b48'
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z')
ADAPTER_PORT = 38983
GLOBAL_LOCK = '/opt/aries-artifacts/e2b-platform-deployment-1/deployment.lock'
KINDS = ('ppt_replay', 'custom', 'custom_replay')
MODEL_KEYS = ('DEEPSEEK_API_KEY', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY')
HERE = Path(__file__).resolve().parent


def utc():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(part)
    return h.hexdigest()


def atomic(path, value):
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def safe_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError('invalid job identity')
    return value


def harness_fix_receipt(job, profile):
    """Configuration evidence only; this does not attest to a running container."""
    if profile.get('harness', {}).get('jiuwen_image') != MODE_FIXED_HARNESS_IMAGE:
        return None
    if (not re.fullmatch(r'.+@sha256:[a-f0-9]{64}', MODE_FIXED_HARNESS_IMAGE)
            or not re.fullmatch(r'[a-f0-9]{64}', MODE_FIX_PATCH_SHA256)
            or not re.fullmatch(r'[a-f0-9]{64}', MODE_FIX_MANIFEST_SHA256)):
        raise ValueError('native mode fix build metadata is incomplete')
    return {'schema': 1, 'job_id': safe_id(job['id']),
            'status': 'configuration_selected', 'runtime_verified': False,
            'base_image': HARNESS_IMAGE, 'image': MODE_FIXED_HARNESS_IMAGE,
            'native_modified': True, 'patch_name': MODE_FIX_PATCH_NAME,
            'patch_sha256': MODE_FIX_PATCH_SHA256,
            'patch_manifest_sha256': MODE_FIX_MANIFEST_SHA256,
            'scope': 'native runtime prompt mode display fallback only',
            'tape_unchanged': True, 'replay_matcher_unchanged': True,
            'execution_mode_unchanged': True, 'tool_definitions_unchanged': True}


def write_harness_fix_receipt(job, profile, private, destination):
    receipt = harness_fix_receipt(job, profile)
    if receipt is None:
        return {}
    atomic(Path(private) / 'harness-fix-receipt.json', receipt)
    target = Path(destination) / 'artifacts' / 'harness-fix-receipt.json'
    target.parent.mkdir(exist_ok=True)
    atomic(target, receipt)
    artifact = {'name': target.name, 'path': 'artifacts/' + target.name,
                'bytes': target.stat().st_size, 'sha256': sha(target)}
    return {'harness_fix': receipt, 'artifacts': [artifact]}


def project_harness_fix(job, profile, private, destination):
    """A receipt read error must not replace actual execution/cleanup results."""
    expected = harness_fix_receipt(job, profile)
    if expected is None:
        return {}, []
    try:
        retained = Path(private) / 'harness-fix-receipt.json'
        target = Path(destination) / 'artifacts' / retained.name
        if (retained.is_symlink() or target.is_symlink()
                or json.loads(retained.read_text()) != expected
                or json.loads(target.read_text()) != expected):
            raise ValueError('native mode fix receipt mismatch')
        artifact = {'name': target.name, 'path': 'artifacts/' + target.name,
                    'bytes': target.stat().st_size, 'sha256': sha(target)}
        return {'harness_fix': expected}, [artifact]
    except (OSError, ValueError, TypeError):
        return {'harness_fix': {**expected, 'observation_status': 'receipt_unavailable_or_changed'},
                'harness_fix_warning': 'Native fix receipt could not be verified; execution and cleanup outcomes are retained.'}, []


def read_model_env(path):
    """Read an operator-selected local file only; never run/shell-source its text."""
    p = Path(path)
    if p.is_symlink() or not p.is_file() or p.stat().st_mode & 0o077:
        raise ValueError('model environment must be a private regular file')
    text = p.read_text()
    if p.suffix == '.json':
        source = json.loads(text)
    else:
        source = {}
        for line in text.splitlines():
            line = line.strip()
            if line.startswith('export '):
                line = line[7:]
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            if k.strip() not in MODEL_KEYS:
                continue
            parts = shlex.split(v, comments=True, posix=True)
            if len(parts) != 1:
                raise ValueError('invalid model key assignment')
            source[k.strip()] = parts[0]
    result = {k: source[k] for k in MODEL_KEYS if isinstance(source.get(k), str) and source[k] and '\n' not in source[k]}
    if not result.get('DEEPSEEK_API_KEY'):
        raise ValueError('DeepSeek model credential is not configured')
    return result


class NativeRunner:
    def __init__(self, provider, state_dir, config_path):
        self.provider = provider
        self.state = Path(state_dir).resolve()
        self.private = self.state / 'native-private'
        self.private.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.private, 0o700)
        self.config_path = Path(config_path)
        self.config = json.loads(self.config_path.read_text())
        if self.config.get('api_url') != GRAY:
            raise ValueError('native control API must be fixed gray')
        self.cfg = self.config.get('native', {})
        self.slot = self.cfg.get('execution_slot', 0)
        self.model_port, self.adapter_port = slot_ports(self.slot)
        self.templates = self.config.get('native_templates', {})
        self.mutex = threading.RLock()
        self.children = {}
        self.reconciling = False
        self.progress_reader = ProgressReader()

    def _paths(self, job=None):
        source = Path(self.cfg.get('source_root', '/opt/aries-artifacts/release40/source'))
        paths = {'source': source, 'binary': Path(self.cfg.get('binary', str(source / 'bin/aries'))), 'custom_binary': Path(self.cfg.get('custom_binary', '/opt/aries-gray-console/bin/aries-custom')), 'profile': Path(self.cfg.get('ppt_profile', '/opt/aries-artifacts/jiuwen-huawei-external-pptx-workload-replay-6/profile.json')), 'python': Path(self.cfg.get('python', '/opt/aries-artifacts/agentsphere-compatibility-1/venv/bin/python')), 'adapter': source / 'adapters/agentsphere/agentsphere.py'}
        if job and selection(job.get('profiling'))['enabled']:
            paths['source'] = Path(self.cfg['profiling_source_root'])
            paths['adapter'] = paths['source'] / 'adapters/agentsphere/agentsphere.py'
        return paths

    def profiling_binary(self, job, verify=True):
        if job['kind'] != 'ppt_replay':
            raise ValueError('profiling_only_supported_for_ppt_replay')
        key = 'profiling_binary'
        binary = Path(self.cfg.get(key, ''))
        expected = self.cfg.get(key + '_sha256', '')
        source = Path(self.cfg.get('profiling_source_root', ''))
        adapter = source / 'adapters/agentsphere/agentsphere.py'
        adapter_sha = self.cfg.get('profiling_adapter_sha256', '')
        if not re.fullmatch(r'[a-f0-9]{64}', expected) or not binary.is_file() or binary.is_symlink():
            raise ValueError('profiling_capable_controller_not_ready')
        if not re.fullmatch(r'[a-f0-9]{64}', adapter_sha) or not adapter.is_file():
            raise ValueError('profiling_adapter_not_ready')
        if verify and (sha(binary) != expected or sha(adapter) != adapter_sha):
            raise ValueError('profiling_runtime_hash_mismatch')
        return binary

    def _borrowed_binary(self,kind,verify=True):
        key='borrowed_binary' if kind=='ppt_replay' else 'borrowed_custom_binary'
        path=Path(self.cfg.get(key,''))
        expected=self.cfg.get(key+'_sha256','')
        if not re.fullmatch(r'[a-f0-9]{64}',expected) or not path.is_file() or path.is_symlink() or (verify and sha(path)!=expected):
            raise ValueError('explicit-task-lease native binary is missing or its pinned hash mismatches')
        return path

    def capabilities(self):
        paths = self._paths()
        base = all(paths[k].is_file() for k in ('binary', 'profile', 'python', 'adapter'))
        custom = base and paths['custom_binary'].is_file()
        model = False
        if self.cfg.get('model_env_file'):
            try:
                read_model_env(self.cfg['model_env_file'])
                model = True
            except (OSError, ValueError):
                pass
        pending = self._blocked_jobs()
        archs = [a for a in ('x86', 'arm') if a in self.templates]
        ready = base and len(archs) == 2 and not pending and not self.reconciling
        blocked_reason = ('正在复核前次任务清理，请稍候' if self.reconciling else
                          '前次任务清理待确认：' + '、'.join(pending) if pending else
                          '原生配置缺失')
        reusable={}
        for kind in KINDS:
            try:self._borrowed_binary(kind,verify=False);reusable[kind]=True
            except (ValueError,OSError):reusable[kind]=False
        common = {'architectures': archs, 'blocked_jobs': pending, 'api_url': GRAY, 'runner': 'Jump1 external Docker Harness'}
        return {'ppt_replay': {**common, 'available': ready, 'reusable':reusable['ppt_replay'], 'reason': '' if ready else blocked_reason, 'model_calls': False}, 'custom': {**common, 'available': ready and custom and model, 'reusable':reusable['custom'], 'reason': '' if ready and custom and model else blocked_reason if not ready else '需要兼容 CLI 和本机模型凭据', 'model_calls': True}, 'custom_replay': {**common, 'available': ready and custom, 'reusable':reusable['custom_replay'], 'reason': '' if ready and custom else blocked_reason if not ready else '需要兼容 CLI', 'model_calls': False}}

    def reconcile_cleanup(self, job):
        from native_reconciliation import reconcile, utc as reconciliation_time
        if not self.mutex.acquire(blocking=False):
            return {'status': 'blocked', 'code': 'reconciliation_busy', 'message': '已有任务状态正在核对，请稍后重试。', 'checked_at': reconciliation_time(), 'checks': []}
        try:
            if self.reconciling or self.children:
                return {'status': 'blocked', 'code': 'reconciliation_native_active', 'message': '仍有原生任务在执行，保留清理阻断。', 'checked_at': reconciliation_time(), 'checks': []}
            self.reconciling = True
            return reconcile(self, job, GLOBAL_LOCK, atomic)
        finally:
            self.reconciling = False
            self.mutex.release()

    def _blocked_jobs(self):
        pending = []
        for p in self.private.glob('*/state.json'):
            try:
                row = json.loads(p.read_text())
                if row.get('status') in ('running', 'preparing', 'cleaning', 'needs_attention'):
                    if self.slot:
                        from backend_reconciliation import verified_receipt
                        jobdir = self.state.parents[2] / 'jobs' / p.parent.name
                        if (jobdir / 'job.json').is_file():
                            job = json.loads((jobdir / 'job.json').read_text())
                            if verified_receipt(jobdir, self.state, job):
                                continue
                    pending.append(p.parent.name)
            except (ValueError, OSError):
                pending.append(p.parent.name)
        return pending

    def catalog(self):
        cap = self.capabilities()
        return [{'id': 'ppt_replay', 'name': '5 页 PPT · 固定 Tape 回放', 'ready': cap['ppt_replay']['available'], 'mode': 'replay', 'timing': 'zero', 'description': '64 个录制模型轮次、78 次工具调用；不调用真实模型，任务与评分使用灰度沙箱。'}, {'id': 'custom', 'name': '自定义提示词 · 录制', 'ready': cap['custom']['available'], 'mode': 'record', 'description': '真实模型调用，保存新 Tape 和产物；质量不自动评分，需要明确费用确认。'}, {'id': 'custom_replay', 'name': '自定义任务 · Tape 回放', 'ready': cap['custom_replay']['available'], 'mode': 'replay', 'description': '仅回放本控制台已成功录制并校验完整的 Tape；不调用真实模型。'}]

    def cancel(self, jobid):
        with self.mutex:
            entry = self.children.get(safe_id(jobid))
            if entry:
                entry['cancel'].set()
                child = entry.get('runner')
                if child is not None and child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass

    def _validate(self, binary, profile, private):
        path = private / 'validate-profile.private.json'
        atomic(path, profile)
        result = subprocess.run([str(binary), 'cloud', '--validate-replay', str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': '/root'}, timeout=60)
        if result.returncode or len(result.stdout) > 65536:
            raise ValueError('native offline replay validation rejected the source Tape/profile')
        value = json.loads(result.stdout)
        if value.get('ok') is not True or value.get('mode') != 'replay':
            raise ValueError('native replay validation did not confirm replay')
        return value

    def _profile(self, job, directory):
        kind, arch = job['kind'], job['architecture']
        if self.slot and (kind != 'ppt_replay' or job.get('sandbox_mode') == 'reused'
                          or selection(job.get('profiling'))['enabled']):
            raise ValueError('concurrent backend supports temporary PPT replay without profiling')
        if kind not in KINDS or arch not in ('x86', 'arm'):
            raise ValueError('unsupported native job kind/architecture')
        paths = self._paths()
        template = self.templates.get(arch)
        if job.get('template_selection') is not None:
            choice = job['template_selection']
            if (not isinstance(choice, dict) or set(choice) != {'template_id', 'build_id'}
                    or job.get('sandbox_mode') == 'reused'):
                raise ValueError('invalid native template selection')
            template = self.provider.resolve_template(arch, 'harness', choice['template_id'], choice['build_id'])
            expected = job.get('template_snapshot') or {}
            identity = ('template_id', 'build_id', 'architecture', 'image', 'cpu_count', 'memory_mb')
            if (any(template.get(key) != expected.get(key) for key in identity)
                    or template.get('architecture') != arch or template.get('role') != 'ppt'):
                raise ValueError('selected template changed after admission')
        if job.get('sandbox_mode') == 'reused':
            template = self.provider.borrowed_native_template(job['sandbox_id'], job['id'])
            if template['architecture'] != arch:
                raise ValueError('borrowed sandbox architecture mismatch')
        if not template or template.get('cpu_count', 4) != 4 or template.get('memory_mb', 8192) != 8192:
            raise ValueError('expected gray PPT template (4 CPU, 8192 MiB) is not configured')
        if sha(paths['adapter']) != ADAPTER_SHA:
            raise ValueError('frozen source adapter hash mismatch')
        model_env = {}
        validation = None
        if kind == 'custom_replay':
            source_id = safe_id(job.get('source_job_id'))
            source = self.private / source_id
            index = json.loads((source / 'replay-index.private.json').read_text())
            if index.get('eligible') is not True or index.get('source_kind') != 'custom':
                raise ValueError('source is not a successfully recorded custom job')
            src_profile = source / 'profile.private.json'
            tape = Path(index['tape_file']).resolve()
            if source not in tape.parents or tape.is_symlink() or sha(tape) != index['tape_sha256'] or sha(src_profile) != index['profile_sha256']:
                raise ValueError('source replay evidence changed')
            p = json.loads(src_profile.read_text())
            if p.get('workload') != 'custom-prompt-v1' or p.get('model', {}).get('mode') != 'record':
                raise ValueError('source is not a custom recording')
            if p.get('custom_prompt', {}).get('sha256') != index['prompt_sha256']:
                raise ValueError('source prompt identity mismatch')
            p['model'].update(mode='replay', timing='zero', replay_policy='workload', tape_file=str(tape))
            for k in ('base_url', 'api_key_env', 'synthetic_initial_delay', 'synthetic_frame_interval'):
                p['model'].pop(k, None)
            binary = paths['custom_binary']
        else:
            p = json.loads(paths['profile'].read_text())
            if p.get('workload') != 'llm-development-pptx-v1' or p.get('placement') != 'external' or p.get('model', {}).get('mode') != 'replay':
                raise ValueError('unexpected fixed PPT profile')
            if sha(Path(p['model']['tape_file'])) != TAPE_SHA:
                raise ValueError('fixed PPT Tape hash mismatch')
            binary = paths['binary'] if kind == 'ppt_replay' else paths['custom_binary']
            if kind == 'ppt_replay':
                expected = self.cfg.get('concurrent_binary_sha256') if self.slot else BINARY_SHA
                if not isinstance(expected, str) or not re.fullmatch(r'[a-f0-9]{64}', expected) or sha(binary) != expected:
                    raise ValueError('fixed PPT replay CLI hash mismatch')
                p['model'].update(mode='replay', timing='zero', replay_policy='workload')
                p['model'].pop('base_url', None)
                p['model'].pop('api_key_env', None)
            else:
                if job.get('acknowledge_real_model') is not True:
                    raise ValueError('real model use needs explicit confirmation')
                prompt = job.get('prompt')
                if not isinstance(prompt, str) or not prompt.strip() or '\x00' in prompt or len(prompt.encode()) > 8192:
                    raise ValueError('custom prompt must be 1-8192 UTF-8 bytes without NUL')
                model_env = read_model_env(self.cfg.get('model_env_file', ''))
                p['workload'] = 'custom-prompt-v1'
                p['custom_prompt'] = {'instruction': prompt, 'sha256': hashlib.sha256(prompt.encode()).hexdigest(), 'evaluation': 'observation-only'}
                p['model'].update(mode='record', max_turns=96, api_key_env='DEEPSEEK_API_KEY')
                for k in ('tape_file', 'timing', 'replay_policy', 'session_protocol'):
                    p['model'].pop(k, None)
        if kind in ('custom', 'custom_replay') and sha(binary) != CUSTOM_SHA:
            raise ValueError('custom-capable CLI hash mismatch')
        if job.get('sandbox_mode')=='reused':binary=self._borrowed_binary(kind)
        if p.get('harness', {}).get('jiuwen_image') not in (LEGACY_HARNESS_IMAGE, HARNESS_IMAGE, MODE_FIXED_HARNESS_IMAGE):
            raise ValueError('fixed x86 Harness image digest mismatch')
        versions = Path(p['versions_file'])
        if kind == 'custom_replay':
            if source not in versions.resolve().parents or sha(versions) != index.get('versions_sha256'):
                raise ValueError('source versions evidence changed')
        else:
            if versions.is_symlink() or not versions.is_file() or versions.stat().st_size > 1024 * 1024:
                raise ValueError('invalid versions source')
            frozen_versions = directory / 'versions.private.json'
            frozen_versions.write_bytes(versions.read_bytes())
            frozen_versions.chmod(0o400)
            p['versions_file'] = str(frozen_versions)
        # Historical profile/Tape/versions hashes above stay authoritative; only this new attempt changes.
        if kind != 'custom_replay':
            p['harness']['jiuwen_image'] = MODE_FIXED_HARNESS_IMAGE
        p['name'] = safe_id(job['id'])
        p['output_dir'] = str(directory / 'runs')
        p['sandbox'] = {'template': template['template_id'] + ':' + template['build_id'], 'timeout_seconds': 2100, 'adapter_url': 'http://127.0.0.1:' + str(self.adapter_port), 'token_env': 'ARIES_HUAWEI_ADAPTER_TOKEN', 'assume_network_isolation': kind == 'ppt_replay'}
        p['sandbox_backend'] = 'huawei-agentsphere'
        p['placement'] = 'external'
        p['execution'] = {'attempts': 1, 'concurrency': 1, 'task_timeout': '25m', 'verifier_timeout': '2m'}
        if job.get('start_mode') == 'barrier':
            from batch_barrier import Barrier
            if not self.slot or kind != 'ppt_replay':
                raise ValueError('barrier requires isolated PPT worker')
            backend_state = Path(directory).parents[4]
            p['execution']['start_barrier'] = Barrier(backend_state, job['batch_id']).bind(job)
            p['execution']['task_timeout'] = '35m'
            p['sandbox']['timeout_seconds'] = 2700
        p['harness'].pop('kubernetes', None)
        p['harness'].pop('backend', None)
        p['harness']['docker_socket'] = 'unix:///var/run/docker.sock'
        if self.slot:
            subnet = slot_subnet(self.slot)
            if self.cfg.get('docker_network_subnet', subnet) != subnet:
                raise ValueError('concurrent slot network subnet mismatch')
            p['harness']['docker_network_subnet'] = subnet
        p['harness']['bridge_host'] = self.cfg.get('bridge_host', '192.168.0.15')
        p['model']['proxy_listen'] = '127.0.0.1:' + str(self.model_port)
        p['model']['proxy_public_url'] = self.cfg.get('public_model_url', 'https://94.74.91.208')
        selected = selection(job.get('profiling'))
        # Every new request owns this choice, including replay of an enabled recording.
        p.pop('profiling', None)
        if selected['enabled']:
            binary = self.profiling_binary(job)
            p['profiling'] = profile_config(selected)
            model_env.update(archive_environment('/etc/aries/profiling-archive.env'))
        if kind == 'custom_replay':
            validation = self._validate(binary, p, directory)
            if validation.get('source_run_id') != index['native_run_id'] or validation.get('prompt_sha256') != index['prompt_sha256']:
                raise ValueError('native replay source/prompt binding mismatch')
        return p, binary, template, model_env, validation

    def _health(self, token):
        c = http.client.HTTPConnection('127.0.0.1', self.adapter_port, timeout=2)
        try:
            c.request('POST', '/v1/health', body='{}', headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
            r = c.getresponse()
            r.read(65536)
            return r.status == 200
        finally:
            c.close()

    @staticmethod
    def _terminate(process, first=signal.SIGINT):
        if process is None or process.poll() is not None:
            return False
        forced = False
        for sig, seconds in ((first, 60), (signal.SIGTERM, 15), (signal.SIGKILL, 15)):
            if process.poll() is not None:
                break
            try:
                if sig != signal.SIGINT:
                    forced = True
                os.killpg(process.pid, sig)
                process.wait(timeout=seconds)
            except ProcessLookupError:
                break
            except subprocess.TimeoutExpired:
                pass
        return forced

    def _project(self, root, job, destination, profile, private):
        result_path = root / 'run-result.json'
        result = json.loads(result_path.read_text())
        perf = build_report(root, {'id': job['id'], 'native_run_id': result.get('run_id')})
        tasks = result.get('tasks')
        sessions = result.get('model_sessions')
        tasks = [] if tasks is None else tasks
        sessions = [] if sessions is None else sessions
        if not isinstance(tasks, list) or not isinstance(sessions, list):
            raise ValueError('invalid native task or model-session list')
        infrastructure = result.get('infrastructure') or {}
        summary = {'run_id': result.get('run_id'), 'tasks': [], 'model_sessions': [{'mode': x.get('mode'), 'status': x.get('status'), 'timing': x.get('timing')} for x in sessions], 'infrastructure_cleanup': (infrastructure.get('cleanup') or {}).get('status')}
        if job.get('sandbox_mode')=='reused':
            summary.update(task_cleanup_scope='borrowed_task_lease_release',physical_task_sandbox_retained=True,
                           verifier_cleanup_scope='independent_created_sandbox_absence')
        for t in tasks:
            summary['tasks'].append({'task_id': t.get('task_id'), 'timing': t.get('timing'), 'harness_status': t.get('harness', {}).get('status'), 'evaluation_status': t.get('evaluation', {}).get('status'), 'evaluation_score': t.get('evaluation', {}).get('score') if job['kind'] == 'ppt_replay' else None, 'cleanup_status': t.get('cleanup', {}).get('status'), 'harness_stopped': t.get('isolation', {}).get('harness_stopped'), 'bridge_revoked': t.get('isolation', {}).get('bridge_revoked')})
        clean = summary['infrastructure_cleanup'] == 'succeeded' and bool(tasks) and all(t['cleanup_status'] in ('succeeded', 'not_needed') and t['harness_stopped'] is True and t['bridge_revoked'] is True for t in summary['tasks'])
        completed = bool(tasks) and all(t['harness_status'] == 'succeeded' for t in summary['tasks'])
        if job['kind'] == 'ppt_replay':
            completed = completed and all(t['evaluation_status'] == 'succeeded' and t['evaluation_score'] == 1 for t in summary['tasks'])
        metrics = []
        for field, label in (('commands', '沙箱命令累计耗时'), ('tools', '工具 span 累计耗时')):
            stats = perf.get('summary', {}).get(field, {})
            if isinstance(stats.get('sum_ns'), int):
                metrics.append({'label': label, 'value': stats['sum_ns'] / 1e9, 'unit': 's'})
            if isinstance(stats.get('measured_count'), int):
                metrics.append({'label': label + ' · 已计时数量', 'value': stats['measured_count'], 'unit': '次'})
        runtime = [t.get('timing', {}).get('runtime_execution_duration') for t in tasks]
        if runtime and all(type(v) is int for v in runtime):
            metrics.append({'label': 'Harness Runtime', 'value': sum(runtime) / 1e9, 'unit': 's'})
        artifacts = []
        artifact_dir = destination / 'artifacts'
        artifact_dir.mkdir(exist_ok=True)
        total = 0
        for path in sorted(root.rglob('*')):
            if path.suffix.lower() not in ('.pptx', '.docx', '.xlsx', '.pdf') or not path.is_file() or path.is_symlink() or root not in path.resolve().parents:
                continue
            size = path.stat().st_size
            if size > 32 << 20 or total + size > 128 << 20 or len(artifacts) >= 32:
                continue
            digest = sha(path)
            name = digest[:12] + '-' + path.name
            target = artifact_dir / name
            if target.exists():
                continue
            shutil.copyfile(path, target)
            total += size
            artifacts.append({'name': path.name, 'path': 'artifacts/' + name, 'bytes': size, 'sha256': digest})
        replay = {'eligible': False, 'source_kind': job['kind']}
        if job['kind'] == 'custom' and completed and clean:
            tapes = list(root.glob('*/model/tape.json'))
            if len(tapes) == 1 and not tapes[0].is_symlink() and tapes[0].stat().st_size <= 256 << 20:
                probe = deepcopy(profile)
                probe['model'].update(mode='replay', timing='zero', replay_policy='workload', tape_file=str(tapes[0]))
                for key in ('api_key_env', 'base_url'):
                    probe['model'].pop(key, None)
                try:
                    controller = self.profiling_binary(job) if selection(job.get('profiling'))['enabled'] else self._paths()['custom_binary']
                    verified = self._validate(controller, probe, private)
                    replay.update(eligible=verified.get('source_run_id') == result.get('run_id'), native_run_id=result.get('run_id'), tape_file=str(tapes[0]), tape_sha256=sha(tapes[0]), profile_sha256=sha(private / 'profile.private.json'), prompt_sha256=profile['custom_prompt']['sha256'], versions_sha256=sha(profile['versions_file']))
                except (ValueError, OSError, subprocess.TimeoutExpired):
                    replay['reason'] = 'native offline replay validation did not pass'
        atomic(private / 'replay-index.private.json', replay)
        atomic(destination / 'performance.json', perf)
        atomic(destination / 'native-summary.json', summary)
        profiling = public_receipt(root, job.get('profiling'))
        projection = {'profiling': profiling, 'performance': perf, 'native_summary': summary, 'native_cleanup_confirmed': clean, 'execution_completed': completed, 'artifacts': artifacts, 'replay_available': replay['eligible'], 'cases': [{'id': job['kind'], 'name': job.get('name') or job['kind'], 'category': 'harness', 'status': 'passed' if completed else 'failed', 'metrics': metrics, 'parameters': {'architecture': job['architecture'], 'mode': profile['model']['mode'], 'timing': profile['model'].get('timing'), 'workload': profile['workload']}, 'method': 'Native external Jiuwen Harness; real tool execution; fixed gray cloud sandbox lifecycle', 'warnings': ['自定义任务仅采集产物，质量未自动评分。'] if job['kind'] != 'ppt_replay' else ['独立评分沙箱的网络隔离沿用 assumed-unverified 标记。']}], 'native_run_id': result.get('run_id')}
        fix_projection, fix_artifacts = project_harness_fix(job, profile, private, destination)
        projection.update(fix_projection)
        projection['artifacts'].extend(fix_artifacts)
        errors = [result.get('error'), infrastructure.get('error')]
        attempts = result.get('attempts')
        if isinstance(attempts, list):
            errors.extend(x.get('error') for x in attempts if isinstance(x, dict))
        error = next((x for x in errors if isinstance(x, str) and x), None)
        if error:
            projection['reason'] = self.provider.redact(error)
        return projection

    def run(self, job, jobdir, progress, cancel):
        safe_id(job.get('id'))
        directory = self.private / job['id']
        if directory.exists():
            raise ValueError('native job identity already exists; retry forbidden')
        destination = Path(jobdir).resolve()
        destination.mkdir(parents=True, exist_ok=True)
        report = {'schema': 1, 'suite': 'aries-gray-native-v1', 'job_id': job['id'], 'kind': job.get('kind'), 'architecture': job.get('architecture'), 'started_at': utc(), 'status': 'preparing', 'cases': [], 'artifacts': [], 'cleanup_confirmed': False, 'native_cleanup_confirmed': False, 'notes': ['Sandbox lifecycle API is fixed to gray; selected template/build identities are verified server-side before creation and reuse.', 'Native Harness runs in Jump1 Docker; tool workloads run in gray cloud sandbox.', 'PPT replay uses frozen release40 and historical Tape; custom jobs use separately pinned custom-capable CLI.']}
        report['profiling'] = {**selection(job.get('profiling')), 'status': 'pending' if selection(job.get('profiling'))['enabled'] else 'disabled'}
        if report['profiling']['enabled']:
            report['notes'][2] = 'PPT retains the historical Tape and independent verifier; profiling uses a separately hash-pinned controller. Capture overhead is part of this run.'
        borrowed=job.get('sandbox_mode')=='reused'
        borrowed_sid=job.get('sandbox_id') if borrowed else None
        report.update(sandbox_mode='reused' if borrowed else 'temporary',retained=borrowed,
                      source_sandbox_id=borrowed_sid,cache_state='reused_uncontrolled' if borrowed else 'new_sandbox_not_cold_verified',
                      execution_stopped=False,safe_to_reuse=False)
        if borrowed:
            report['notes'][2]='PPT reuses the historical Tape with an explicitly patched, hash-pinned task-lease controller; custom recording/replay uses its separately pinned lease-capable build.'
            report['notes'].append('Task sandbox is retained. The original benchmark preparation resets /workspace/aries-case and its managed verifier-private directory on every run. Installed packages, other paths, OS and cache state remain; results are reused-runtime measurements, not cold starts. Independent evaluation sandboxes are newly created and deleted. Physical task deletion is never claimed.')
            report['workspace_policy']='benchmark_managed_workdir_reset'
            report['managed_workdir']='/workspace/aries-case'
            report['cleanup_scope']='created_verifier_absence_and_task_lease_release'
        runner = adapter = None
        lock = None
        slot_lock = None
        model_env = {}
        forced_stop = False
        acquired = set()
        def emit(event, **values):
            progress({'event': event, 'at': utc(), **values})
        def save():
            atomic(directory / 'state.json', {k: report.get(k) for k in ('job_id', 'status', 'started_at', 'finished_at', 'cleanup_confirmed', 'native_cleanup_confirmed')})
            atomic(destination / 'report.json', report)
        try:
            if cancel.is_set():
                raise InterruptedError('cancelled before native preparation')
            if self.slot:
                slot_lock = open(self.state / 'execution.lock', 'a+')
                fcntl.flock(slot_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock = open(GLOBAL_LOCK, 'a+')
                wait_until = time.monotonic() + 1800
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if cancel.wait(1):
                            raise InterruptedError('cancelled waiting for legacy execution')
                        if time.monotonic() >= wait_until:
                            raise RuntimeError('legacy execution lock wait deadline')
            if self._blocked_jobs():
                raise RuntimeError('another native job is active or has unconfirmed cleanup')
            directory.mkdir(mode=0o700, exist_ok=False)
            save()
            profile, binary, template, model_env, validation = self._profile(job, directory)
            report.update(write_harness_fix_receipt(job, profile, directory, destination))
            report.update(controller_binary_sha256=sha(binary),lease_protocol='borrowed_task_lease_v1' if borrowed else 'physical_lifecycle_v1')
            self.provider._template_gate({**template, 'architecture': job['architecture'], 'cpu_count': 4, 'memory_mb': 8192})
            paths = self._paths(job)
            if not self.slot:
                lock = open(GLOBAL_LOCK, 'a+')
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            report['execution_slot'] = self.slot
            for port in (self.model_port, self.adapter_port):
                with socket.socket() as sock:
                    sock.settimeout(2)
                    if sock.connect_ex(('127.0.0.1', port)) == 0:
                        raise RuntimeError('native shared port is busy; colleague workload not interrupted')
            atomic(directory / 'profile.private.json', profile)
            token = secrets.token_hex(32)
            env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'SSL_CERT_FILE', 'SSL_CERT_DIR')}
            env.update(ARIES_HUAWEI_ADAPTER_TOKEN=token, HUAWEI_AGENTSPHERE_API_URL=GRAY, HUAWEI_AGENTSPHERE_API_KEY=self.config['api_key'], HUAWEI_AGENTSPHERE_GATEWAY_URL=self.config['gateway_url'], HUAWEI_AGENTSPHERE_ASSUME_NETWORK_ISOLATION='true' if job['kind'] == 'ppt_replay' else 'false')
            argv = [str(paths['python']), str(HERE / 'native_gray_adapter.py'), '--source-adapter', str(paths['adapter']), '--expected-template', template['template_id'], '--expected-build', template['build_id'], '--expected-image', template['image'], '--expected-gateway', self.config['gateway_url'], '--expected-api-architecture', 'x86_64' if job['architecture'] == 'x86' else 'arm64', '--expected-guest-architecture', 'x86_64' if job['architecture'] == 'x86' else 'aarch64', '--audit-log', str(directory / 'adapter-wire.jsonl'), '--counter-file', str(directory / 'adapter-count.json'), '--state-file', str(directory / 'native-ledger.json'), '--template', profile['sandbox']['template'], '--max-timeout', str(profile['sandbox']['timeout_seconds']), '--max-sandboxes', '2', '--listen', '127.0.0.1:' + str(self.adapter_port)]
            if job.get('template_selection') is not None:
                argv.append('--ppt-dependency-precheck')
            if borrowed:
                connection=self.provider.borrowed_native_connection(borrowed_sid,job['id'])
                private_connection=directory/'borrowed-connection.private.json'
                atomic(private_connection,connection)
                argv+=['--borrowed-connection-file',str(private_connection)]
            with (directory / 'adapter.private.log').open('xb') as log:
                adapter = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            with self.mutex:
                self.children[job['id']] = {'adapter': adapter, 'cancel': cancel, 'runner': None}
            for _ in range(60):
                if cancel.is_set():
                    raise InterruptedError('cancelled during adapter start')
                if adapter.poll() is not None:
                    raise RuntimeError('gray adapter exited before readiness')
                try:
                    if self._health(token):
                        break
                except OSError:
                    pass
                time.sleep(.5)
            else:
                raise RuntimeError('gray adapter readiness deadline')
            runner_env = {k: v for k, v in env.items() if not k.startswith('HUAWEI_')}
            runner_env.update(ARIES_SANDBOX_TIMEOUT_SECONDS=str(profile['sandbox']['timeout_seconds']), ARIES_MAX_ATTEMPTS='1', ARIES_MAX_CONCURRENCY='1', **model_env)
            with (directory / 'native.private.log').open('xb') as log:
                runner = subprocess.Popen([str(binary), 'cloud', str(directory / 'profile.private.json')], cwd=paths['source'], env=runner_env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            if job.get('start_mode') == 'barrier':
                from batch_barrier import Barrier
                Barrier(Path(jobdir).resolve().parents[1], job['batch_id']).register_controller(job, runner.pid)
            with self.mutex:
                self.children[job['id']]['runner'] = runner
            report.update(status='running', native_validation=validation, model_mode=profile['model']['mode'], timing=profile['model'].get('timing'), verifier_egress_isolation='assumed-unverified' if job['kind'] == 'ppt_replay' else 'not_applicable')
            save()
            emit('native_start', status='running', message='原生 Jiuwen 已启动；灰度 ' + job['architecture'], completed=0, total=1)
            deadline = time.monotonic() + (2400 if job.get('start_mode') == 'barrier' else 1800)
            last = None
            while runner.poll() is None:
                if cancel.is_set() or time.monotonic() > deadline:
                    forced_stop = self._terminate(runner)
                    break
                count = directory / 'adapter-count.json'
                if count.exists():
                    for record in json.loads(count.read_text()).get('attempts', []):
                        sid = record.get('sandbox_id')
                        if sid and sid not in acquired:
                            self.provider.acquire(sid, job['id'])
                            acquired.add(sid)
                roots = [p for p in (directory / 'runs').iterdir() if p.is_dir()] if (directory / 'runs').exists() else []
                if len(roots) == 1:
                    snap = self.progress_reader.snapshot(roots[0], {'id': job['id'], 'started_at': report['started_at'], 'status': 'running'})
                    signature = json.dumps({k: snap.get(k) for k in ('phase', 'model', 'last_activity_at')}, sort_keys=True)
                    if signature != last:
                        emit('native_progress', progress=snap, completed=0, total=1, message=snap.get('phase'))
                        last = signature
                cancel.wait(3)
            report['exit_code'] = runner.poll()
            roots = list((directory / 'runs').glob('*/run-result.json'))
            if len(roots) == 1:
                report.update(self._project(roots[0].parent, job, destination, profile, directory))
            report['status'] = 'cancelled' if cancel.is_set() else 'completed' if report.get('execution_completed') and runner.returncode == 0 else 'failed'
        except InterruptedError:
            report.update(status='cancelled', reason='用户取消任务')
        except Exception as exc:
            report.update(status='failed', reason=type(exc).__name__ + ': ' + self.provider.redact(str(exc)))
        finally:
            forced_stop = self._terminate(runner) or forced_stop
            report['forced_controller_stop'] = forced_stop
            if forced_stop:
                report['native_cleanup_confirmed'] = False
            cleanup = []
            count = directory / 'adapter-count.json'
            # Native controller is stopped. Allow any already-reserved create
            # request to settle before stopping the adapter and taking the final
            # durable ownership snapshot; never discard ambiguous reservations.
            settle_deadline = time.monotonic() + 45
            while adapter is not None and adapter.poll() is None and count.exists():
                try:
                    pending = json.loads(count.read_text()).get('attempts', [])
                    if not isinstance(pending, list) or any(not isinstance(x, dict) for x in pending):
                        break
                except (OSError, ValueError, AttributeError):
                    break
                if not any(not x.get('sandbox_id') for x in pending) or time.monotonic() >= settle_deadline:
                    break
                time.sleep(1)
            self._terminate(adapter, signal.SIGTERM)
            counter_valid = False
            try:
                if count.is_symlink() or (adapter is not None and not count.is_file()):
                    raise ValueError('adapter counter unavailable')
                counter = json.loads(count.read_text()) if count.exists() else {}
                if (not isinstance(counter, dict) or not isinstance(counter.get('attempts', []), list)
                        or any(not isinstance(x, dict) for x in counter.get('attempts', []))
                        or not isinstance(counter.get('identity', {}), dict)
                        or not isinstance(counter.get('borrowed', {}), dict)):
                    raise ValueError('invalid adapter counter')
                attempts = counter.get('attempts', [])
                identity = counter.get('identity', {})
                counter_valid = count.is_file()
            except (OSError, ValueError):
                attempts = [{'sandbox_id': None}]
                identity = {}
                counter = {'blocked':True}
            preflight = [{'sandbox_id': item.get('sandbox_id'), **item['template_preflight']}
                         for item in attempts if isinstance(item.get('template_preflight'), dict)]
            if preflight:
                report['template_preflight'] = preflight
                if any(row.get('status') != 'passed' or row.get('execution_stopped') is not True for row in preflight):
                    report.update(status='failed', reason='harness_template_dependencies_unavailable')
            for item in attempts:
                sid = item.get('sandbox_id')
                if borrowed and sid==borrowed_sid:
                    # Defense in depth: even a malformed counter may never
                    # turn the selected existing sandbox into an owned delete.
                    cleanup.append({'sandbox_id':sid,'retained':True,'absence_confirmed':False,'reason':'borrowed_id_in_creation_counter_delete_forbidden'})
                    continue
                if not isinstance(sid,str) or not ID.fullmatch(sid):
                    cleanup.append({'absence_confirmed': False, 'reason': 'create identity was not confirmed'})
                    continue
                try:
                    status, detail = self.provider._request('GET', '/sandboxes/' + sid)
                    if status != 404:
                        if (status != 200 or not isinstance(detail, dict) or detail.get('sandboxID') != sid
                                or any(not isinstance(identity.get(key),str) or not identity[key].strip() for key in ('template_id','build_id'))
                                or detail.get('templateID') != identity.get('template_id')
                                or detail.get('buildID') != identity.get('build_id')):
                            cleanup.append({'sandbox_id': sid, 'absence_confirmed': False, 'reason': 'gray identity readback unconfirmed; delete withheld'})
                            continue
                        self.provider._request('DELETE', '/sandboxes/' + sid)
                        for _ in range(15):
                            status, _ = self.provider._request('GET', '/sandboxes/' + sid)
                            if status == 404:
                                break
                            time.sleep(2)
                    cleanup.append({'sandbox_id': sid, 'absence_confirmed': status == 404})
                except Exception:
                    cleanup.append({'sandbox_id': sid, 'absence_confirmed': False})
            for sid in acquired:
                if sid!=borrowed_sid:self.provider.release(sid, job['id'])
            if report['profiling']['status'] == 'pending':
                report['profiling'].update(status='no_artifacts', error='运行未产生可下载的 profiling 回执。')
            report.update(cleanup=cleanup, cleanup_confirmed=all(x['absence_confirmed'] for x in cleanup), finished_at=utc(), adapter_stopped=adapter is None or adapter.poll() is not None)
            if runner is None:
                report['native_cleanup_confirmed'] = True
            if borrowed:
                lease=counter.get('borrowed',{}) if isinstance(counter,dict) else {}
                release=lease.get('release',{})
                if not isinstance(release,dict):release={}
                released=(lease.get('sandbox_id')==borrowed_sid and lease.get('status')=='released' and
                          release.get('lease_released') is True and release.get('scope')=='borrowed_task' and
                          release.get('retained') is True and release.get('absence_confirmed') is False and
                          release.get('purpose')=='task' and release.get('run_id')==lease.get('run_id') and
                          release.get('task_id')==lease.get('task_id') and bool(lease.get('run_id')) and bool(lease.get('task_id')) and
                          release.get('execution_stopped') is True and release.get('processes_clear') is True)
                controller_stopped=runner is None or runner.poll() is not None
                unbound=(counter_valid and counter.get('blocked') is False and counter.get('attempts')==[] and
                         identity.get('borrowed_sandbox_id')==borrowed_sid and lease.get('sandbox_id')==borrowed_sid and
                         lease.get('retained') is True and lease.get('status')=='unbound' and
                         not any(key in lease for key in ('handle','run_id','task_id','release','admission_error')))
                no_task_admitted=unbound or (runner is None and adapter is None and not count.exists())
                execution_stopped=bool(controller_stopped and report['adapter_stopped'] and not forced_stop and
                                       (released or no_task_admitted))
                shared_cleanup=report.get('native_summary',{}).get('infrastructure_cleanup')
                if execution_stopped and no_task_admitted and (runner is None or shared_cleanup in ('succeeded','not_needed')):
                    report['native_cleanup_confirmed']=True
                report.update(borrowed_lease={k:lease[k] for k in ('sandbox_id','status','run_id','task_id','release') if k in lease},
                              execution_stopped=execution_stopped,
                              safe_to_reuse=bool(execution_stopped and report['cleanup_confirmed'] and report['native_cleanup_confirmed']))
                if not report['safe_to_reuse']:report['status']='needs_attention'
            if not report['cleanup_confirmed'] or not report['native_cleanup_confirmed'] or not report['adapter_stopped']:
                report['status'] = 'needs_attention'
            with self.mutex:
                self.children.pop(job['id'], None)
            if lock:
                lock.close()
            if slot_lock:
                slot_lock.close()
            # Final public projection cannot leak known model/provider credentials.
            encoded = json.dumps(report, ensure_ascii=False)
            for secret in [self.config.get('api_key')] + list(model_env.values()):
                if secret:
                    encoded = encoded.replace(secret, '[REDACTED]')
            report = json.loads(encoded)
            if directory.exists():
                save()
            else:
                atomic(destination / 'report.json', report)
            emit('native_end', status=report['status'], completed=1, total=1, message='原生任务已结束并完成清理检查')
        return report
