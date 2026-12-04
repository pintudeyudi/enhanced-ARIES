"""Case Center execution boundary. Only server-resolved manifests enter this module.

Every invocation owns its guest, provider ledger, artifacts, and native private directory.
Environment credentials are consumed exclusively by the original provider implementations.
"""
import base64
import fcntl
import hashlib
import importlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sys
import tarfile
import tempfile
import threading
import time

ENVS = {'huawei-gray-x86': 'huawei-x86', 'huawei-gray-arm': 'huawei-arm',
        'huawei-shanghai': 'huawei-shanghai-prod', 'tencent': 'tencent', 'volc': 'volc'}
DEFAULT_ENV = 'huawei-gray-x86'
GRAY = set(list(ENVS)[:2])
CLOUD_APP = '/data/aries/customer-mt/app'
GRAY_APP = '/opt/aries-gray-console/app'
GRAY_CONFIG = '/opt/aries-gray-console/config/provider.private.json'
HISTORY = '/opt/aries-gray-console/state/native/native-private'
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
SHA = re.compile(r'[a-f0-9]{64}\Z')
NATIVE_REASON = {'huawei-shanghai': '上海一缺少已绑定该区域控制面和数据网关的自定义 Harness 执行器',
                 'volc': '火山已有固定 PPT Tape 适配，尚需支持本用例自定义 Tape 协议的执行器',
                 'tencent': '腾讯适配器支持 tencent-ags，当前已部署的自定义 Tape CLI 缺少此后端'}
_IMPORT_LOCK = threading.Lock()


class Unavailable(Exception):
    """Only operator-readable reasons, never raw provider exceptions."""


def _check_native_slot(module):
    """Advisory pre-allocation check. NativeRunner still takes the same lock at dispatch."""
    try:
        with open(module.GLOBAL_LOCK, 'rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Unavailable('原生 Harness 正在运行其他任务，当前共享模型代理和沙箱适配端口被占用') from None
    except FileNotFoundError:
        # NativeRunner creates the file on its first dispatch.
        pass


def _id(value):
    if not isinstance(value, str) or not ID.fullmatch(value) or value in ('.', '..'):
        raise Unavailable('标识符无效')
    return value


def _hash(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _json(path):
    return json.loads(Path(path).read_bytes())


def _save(path, value):
    target = Path(path)
    tmp = target.with_name(target.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as out:
        os.fchmod(out.fileno(), 0o600)
        json.dump(value, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, target)


def _module(directory, name):
    directory = str(Path(directory).resolve())
    with _IMPORT_LOCK:
        if directory not in sys.path:
            sys.path.insert(0, directory)
        mod = importlib.import_module(name)
    if Path(mod.__file__).resolve().parent != Path(directory):
        raise Unavailable('本地运行模块路径与已配置版本不一致')
    return mod


def _cloud(config, work):
    if 'cloud_factory' in config:
        return config['cloud_factory'](work)
    mod = _module(config.get('cloud_app_dir', CLOUD_APP), 'cloud')
    return mod.Cloud(work)



def _instance_resource_options(run, config, source_file_sha256):
    # Operator-frozen allowlist, never a global Tencent allocation override.
    if run.get('environment') != 'tencent' or run.get('mode') != 'replay' or not config.get('tencent_instance_resource_plan'):
        return None
    module = _module(config['app_dir'], 'capacity_plan')
    try:
        return module.options(run, config, source_file_sha256)
    except (ValueError, OSError, KeyError, TypeError):
        raise Unavailable('本次实例资源计划与请求、源 Tape 或私有适配器不一致') from None


def _guest_resource_evidence(guest, allocation, config):
    module = _module(config['app_dir'], 'capacity_plan')
    facts = json.loads(guest.quick('python3 -IB -c ' + shlex.quote(module.GUEST_FACTS)))
    # Persist facts before rejecting a capacity mismatch so failure remains
    # diagnosable without starting the Harness or changing any guest setting.
    return facts, module


def _public_template(row):
    keys = ('name', 'id', 'template_id', 'build_id', 'architecture', 'cpu_count', 'memory_mb',
            'cpu', 'memory', 'ready', 'creatable', 'image', 'image_url', 'reason', 'kind', 'supported_profiles',
            'catalog_notice', 'catalog_loading', 'catalog_stale', 'catalog_verified', 'verified_at', 'available', 'status')
    out = {k: row[k] for k in keys if k in row}
    out['id'] = out['template_id'] = row.get('template_id') or row.get('id')
    return out


def templates(environment, config):
    if environment not in ENVS:
        raise Unavailable('未知环境')
    if environment in GRAY and 'cloud_factory' not in config:
        import gray_catalog_cache
        rows = gray_catalog_cache.cached_rows(environment, config,
            lambda: _gray_provider(config, Path(config['state_dir']) / 'catalog-gray-provider'))
        return [_public_template(r) for r in rows]
    cloud = _cloud(config, Path(config['state_dir']) / 'catalog-provider')
    rows = cloud.templates(ENVS[environment])
    if isinstance(rows, dict):
        rows = rows['templates']
    return [_public_template(r) for r in rows]


def _crosscloud(environment, config):
    if environment not in NATIVE_REASON or environment not in config.get('crosscloud_replay_environments', ()):
        return None
    release = Path(config.get('crosscloud_release') or '.')
    if not release.is_absolute() or release.is_symlink():
        raise Unavailable('跨云 Tape 执行器尚未配置')
    manifest = release / 'manifest.json'
    if manifest.is_symlink() or not manifest.is_file() or _hash(manifest) != config.get('crosscloud_manifest_sha256'):
        raise Unavailable('跨云 Tape 发布清单未通过校验')
    module = release / 'crosscloud_replay.py'
    if module.is_symlink() or not module.is_file() or _hash(module) != _json(manifest).get('files', {}).get(module.name):
        raise Unavailable('跨云 Tape 执行器摘要不一致')
    return _module(release, 'crosscloud_replay')


def _evidence_file(spec):
    """Read only operator-pinned evidence. An absent receipt only affects presentation."""
    if not isinstance(spec, dict) or not SHA.fullmatch(str(spec.get('sha256', ''))):
        return {}
    p = Path(spec.get('path') or '.')
    try:
        if not p.is_absolute() or p.is_symlink() or not p.is_file() or p.stat().st_size > 16 * 1024 * 1024:
            return {}
        raw = p.read_bytes()
        if hashlib.sha256(raw).hexdigest() == spec['sha256']:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
    except (OSError, ValueError):
        pass
    return {}


def _crosscloud_offline(config):
    receipt = _evidence_file(config.get('crosscloud_offline_receipt'))
    verified = {env: [] for env in NATIVE_REASON}
    if (receipt.get('scope') != 'source_complete_native_offline_replay_validation; no provider lifecycle or business rerun'
            or receipt.get('release_manifest_sha256') != config.get('crosscloud_manifest_sha256')
            or receipt.get('model_calls') != 0 or receipt.get('cloud_mutations') != 0):
        return verified
    for row in receipt.get('rows', []):
        if row.get('source_status') != 'verified' or not SHA.fullmatch(str(row.get('file_sha256', ''))):
            continue
        for env, checks in verified.items():
            proof = row.get('providers', {}).get(env, {})
            if proof.get('status') == 'passed' and type(proof.get('turns')) is int and proof['turns'] > 0 and SHA.fullmatch(str(proof.get('logical_sha256', ''))):
                checks.append(row['file_sha256'])
    return verified


def _crosscloud_smoke_record(environment, config):
    # The optional reference names an immutable result of a completed physical replay.
    # It never grants execution permission and only applies to that Tape and template.
    spec = (config.get('crosscloud_smoke_receipts') or {}).get(environment, {})
    if not spec or spec.get('release_manifest_sha256') != config.get('crosscloud_manifest_sha256'):
        return {}
    result = _evidence_file(spec)
    source = result.get('source_validation') or {}
    cleanup = result.get('cleanup') or {}
    absent = cleanup.get('status') == 'deleted' and cleanup.get('absence_confirmed') is True
    terminated = (environment == 'tencent' and cleanup.get('release_confirmed') is True
                  and (cleanup.get('status'), cleanup.get('provider_terminal_status')) in (('stopped','STOPPED'),('expired','EXPIRED'))
                  and cleanup.get('lookup') == 'DescribeSandboxInstanceList' and cleanup.get('template_id') == result.get('template_id')
                  and cleanup.get('absence_confirmed') is False)
    if (result.get('mode') != 'replay' or result.get('environment') != environment
            or result.get('status') != 'completed' or result.get('execution_completed') is not True
            or result.get('model_calls') != 0 or result.get('native_cleanup_confirmed') is not True
            or not result.get('native_run_id') or not result.get('sandbox_id')
            or not (absent or terminated)
            or cleanup.get('sandbox_id') != result['sandbox_id']
            or source.get('ok') is not True or source.get('mode') != 'replay' or source.get('timing') != 'zero'
            or source.get('replay_policy') != 'workload' or not SHA.fullmatch(str(source.get('file_sha256', '')))
            or not result.get('tools') or not result.get('commands') or not result.get('template_id')):
        return {}
    return {'file_sha256': source['file_sha256'], 'template_id': result['template_id'], 'build_id': result.get('build_id')}


def capabilities(config):
    result = {env: {mode: {'available': env in GRAY or mode == 'script', 'reason': ''}
                    for mode in ('record', 'replay', 'script')} for env in ENVS}
    offline = _crosscloud_offline(config)
    enabled = set(config.get('crosscloud_replay_environments') or ()) & NATIVE_REASON.keys()
    error = ''
    if enabled:
        try:
            plugin = _crosscloud(next(iter(enabled)), config)
            plugin.installed(config)
        except Exception as exc:
            error = str(exc) if isinstance(exc, Unavailable) else '跨云回放组件核验失败'
    for env in NATIVE_REASON:
        result[env]['record']['reason'] = '该环境尚未接入调用真实模型的自定义 Harness 录制'
        active = env in enabled and not error
        result[env]['replay'] = {
            'available': active, 'reason': '' if active else (error if env in enabled else '该环境的跨云 Tape 回放尚未启用'),
            'engine': 'external_native_zero', 'offline_source_sha256': offline[env],
            'verified_smoke': _crosscloud_smoke_record(env, config)
        }
    return result


def _cap(case, config):
    if 'tape_replay' in case and 'record' in case:
        return case
    rows = config.get('capability_rows')
    if rows is None:
        path = Path(config.get('capability_manifest', Path(config.get('app_dir', '.')) / 'catalog-capabilities.json'))
        rows = _json(path)['cases'] if path.is_file() else []
    return next((c for c in rows if c.get('case_id') == (case.get('id') or case.get('case_id'))), {})


def _asset(asset, config, *, full=True):
    if not isinstance(asset, dict) or not SHA.fullmatch(str(asset.get('sha256', ''))):
        raise Unavailable('缺少冻结输入或其 SHA-256')
    sha = asset['sha256']
    # Manifest paths are private, reviewed configuration, never from the HTTP request.
    candidates = [config.get('assets_by_sha', {}).get(sha), asset.get('remote_path'), asset.get('path'), asset.get('local_path')]
    for root in config.get('asset_dirs', []):
        candidates.extend((str(Path(root)/sha), str(Path(root)/sha/Path(asset.get('path') or 'data').name)))
    for value in filter(None, candidates):
        p = Path(value)
        if p.is_absolute() and p.is_file() and not p.is_symlink():
            if full and _hash(p) != sha:
                raise Unavailable('冻结输入校验失败 '+sha[:12])
            return p
    raise Unavailable('当前部署缺少冻结输入 '+sha[:12])


def _recording(run, case, cap):
    rid = run.get('recording_id')
    selected = (cap.get('tape_replay') or {}).get('selected_tape') or {}
    offline = (cap.get('tape_replay') or {}).get('offline_validation') or {}
    matches = {selected.get(k) for k in ('id', 'job_id', 'native_run_id', 'sha256', 'logical_tape_sha256')}
    for r in case.get('recordings', []):
        if rid in [r.get(k) for k in ('id','recording_id','job_id','native_run_id','sha256')] and rid:
            if r.get('tape_path') and r.get('file_sha256'):
                return ({'job_id':r['job_id'],'native_run_id':r['native_run_id'],'sha256':r['file_sha256'],
                         'logical_tape_sha256':r['tape_sha256'],'remote_path':r['tape_path'],'complete':True},
                        {'source_profile_sha256':r['profile_sha256'],'versions_sha256':r['versions_sha256']})
            tape = r.get('selected_tape') or r.get('tape_source')
            if tape and tape.get('remote_path'):
                return tape, r.get('offline_validation') or offline
            if r.get('job_id') == selected.get('job_id') or r.get('native_run_id') == selected.get('native_run_id'):
                matches.add(rid)
    if rid and rid not in matches:
        raise Unavailable('所选录制版本尚未绑定可校验的原始 Tape')
    if not selected.get('remote_path') or not selected.get('complete'):
        raise Unavailable('当前版本缺少完整 Tape')
    return selected, offline


def _source(run, case, cap, config, *, full):
    tape, proof = _recording(run, case, cap)
    job = _id(tape.get('job_id'))
    native = _id(tape.get('native_run_id'))
    roots = [Path(config.get('source_private_root', HISTORY)), Path(config['state_dir'])/'execution'/job/'native/native-private',
             *map(Path, config.get('additional_source_roots', []))]
    path = Path(tape['remote_path'])
    matched = next((root/job for root in roots if (root/job/'runs'/native) in path.parents), None)
    if matched is None or path.name != 'tape.json' or path.parent.name != 'model' or path.parents[3] != matched/'runs':
        raise Unavailable('Tape 路径与源任务身份不一致')
    # /opt may itself be an operator-owned mount/symlink. Containment starts at the approved root.
    private = matched.resolve(strict=True)
    members = [path, matched/'profile.private.json']
    if any(not p.is_file() or p.is_symlink() or private not in p.resolve().parents for p in members):
        raise Unavailable('历史 Tape 或源配置不可读取')
    if not all(SHA.fullmatch(str(v or '')) for v in (tape.get('sha256'), proof.get('source_profile_sha256'), proof.get('versions_sha256'))):
        raise Unavailable('缺少历史 Tape、配置或版本的固定摘要')
    if full and (_hash(path) != tape['sha256'] or _hash(members[1]) != proof['source_profile_sha256']):
        raise Unavailable('历史 Tape 或配置与已冻结摘要不一致')
    prof = _json(members[1])
    versions = Path(prof['versions_file'])
    if not versions.is_absolute():
        versions = private / versions
    if versions.is_symlink() or not versions.is_file() or private not in versions.resolve().parents:
        raise Unavailable('历史版本文件不属于该录制')
    if full and _hash(versions) != proof['versions_sha256']:
        raise Unavailable('历史版本文件摘要不一致')
    instruction = prof.get('custom_prompt') or {}
    if (prof.get('workload') != 'custom-prompt-v1' or prof.get('model', {}).get('mode') != 'record' or
            hashlib.sha256(instruction.get('instruction','').encode()).hexdigest() != instruction.get('sha256')):
        raise Unavailable('历史提示词或录制模式不匹配')
    return tape, path, prof, versions


def _import_tape(src, runner):
    tape, path, prof, versions = src
    dest = runner.private / _id(tape['job_id'])
    dest.mkdir(mode=0o700)
    for old, name in ((path,'tape.json'), (versions,'versions.private.json')):
        shutil.copyfile(old, dest/name)
        os.chmod(dest/name, 0o400)
    prof = dict(prof, versions_file=str(dest/'versions.private.json'))
    _save(dest/'profile.private.json', prof)
    replay = dict(prof, model={k:v for k,v in prof['model'].items() if k not in ('base_url','api_key_env','synthetic_initial_delay','synthetic_frame_interval')})
    replay['model'].update(mode='replay', timing='zero', replay_policy='workload', tape_file=str(dest/'tape.json'))
    result = runner._validate(runner._borrowed_binary('custom_replay'), replay, dest)
    exp = {'ok':True, 'source_run_id':tape['native_run_id'], 'source_attempt_id':tape['native_run_id']+'/'+path.parents[1].name,
           'prompt_sha256':prof['custom_prompt']['sha256'], 'mode':'replay','timing':'zero','replay_policy':'workload'}
    if any(result.get(k) != v for k,v in exp.items()) or not result.get('turns') or result.get('tape_sha256') != tape['logical_tape_sha256']:
        raise Unavailable('原生离线回放校验未确认源任务、提示词或 Tape 身份')
    _save(dest/'replay-index.private.json', {'eligible':True,'source_kind':'custom','native_run_id':tape['native_run_id'],
          'tape_file':str(dest/'tape.json'),'tape_sha256':tape['sha256'],'profile_sha256':_hash(dest/'profile.private.json'),
          'versions_sha256':_hash(dest/'versions.private.json'),'prompt_sha256':result['prompt_sha256']})
    return exp


def scenario_from_tape(tape):
    """Export every native call. Parallel groups and unimplemented semantics remain visible."""
    if tape.get('complete') is not True or not isinstance(tape.get('turns'), list):
        raise Unavailable('Tape 未完整封存')
    steps = []
    blockers = []
    for number, turn in enumerate(tape['turns'], 1):
        calls = turn.get('tool_calls') or []
        if not isinstance(calls,list):
            raise Unavailable('Tape 工具调用结构异常')
        if len(calls)>1:
            blockers.append('同一轮含多工具，当前顺序剧本无法还原并行关系')
        for c in calls:
            name = c.get('name')
            try:
                args = json.loads(c['arguments']) if isinstance(c.get('arguments'),str) else c['arguments']
            except (KeyError, TypeError, ValueError):
                args = None
            step = {'turn':number,'tool':name,'call_id':c.get('id'),'arguments':args,'op':'unsupported'}
            # Only commands with known foreground semantics are executable. Unknown options are preserved.
            if (name=='bash' and isinstance(args,dict) and isinstance(args.get('command'),str)
                    and not (set(args)-{'command','description','call_goal'}) and args['command']):
                step.update(op='exec',command=args['command'],cwd='/workspace/aries-case',
                            timeout_seconds=300, expect_exit=None)
            elif name=='write_file' and isinstance(args,dict) and not (set(args)-{'file_path','content','call_goal'}) and isinstance(args.get('content'),str) and isinstance(args.get('file_path'),str) and PurePosixPath(args['file_path']).is_absolute():
                data=args['content'].encode()
                step.update(op='write',path=args['file_path'],content_b64=base64.b64encode(data).decode(),
                            sha256=hashlib.sha256(data).hexdigest(),expect_exit=None)
            elif name=='read_file' and isinstance(args,dict) and set(args)<= {'file_path','call_goal'} and isinstance(args.get('file_path'),str) and PurePosixPath(args['file_path']).is_absolute():
                step.update(op='exec',command='cat -- '+shlex.quote(args['file_path']),cwd='/workspace/aries-case',expect_exit=None,
                            equivalence='file byte read; display formatting excluded')
            else:
                blockers.append('缺少工具等价执行器：'+str(name))
            steps.append(step)
    return {'schema':'aries-case-scenario/v1','origin':'native_tape_tool_calls','steps':steps,
            'complete':True,'executable':bool(steps) and not blockers,'reasons':list(dict.fromkeys(blockers)),
            'status_policy':'记录每步实际退出码；历史预期退出码未知', 'logical_tape_sha256':tape.get('sha256')}


def scenario_for_recording(case, recording, config):
    # This download is a local read. It must never create a guest, contact a model,
    # or substitute a fixed workload recipe for the selected trace.
    run={'case_id':case.get('id') or case.get('case_id'), 'recording_id':recording['id']}
    selected=dict(case,recordings=[recording])
    tape,path,_,_=_source(run,selected,_cap(case,config),config,full=True)
    scenario=scenario_from_tape(_json(path))
    if scenario['logical_tape_sha256']!=tape['logical_tape_sha256']:
        raise Unavailable('剧本源 Tape 内部摘要不一致')
    return dict(scenario,case_id=run['case_id'],recording_id=recording['id'],source_file_sha256=tape['sha256'])


def _scenario(run, case, cap, config):
    spec = case.get('script') or {}
    if not run.get('recording_id') and spec.get('steps') and spec.get('available',True) and spec.get('executable',True):
        return dict(spec, origin=spec.get('origin','fixed_case_recipe'))
    if spec.get('scenario_asset'):
        obj = _json(_asset(spec['scenario_asset'],config))
        if obj.get('steps') and obj.get('executable') is True:
            return obj
    src = _source(run,case,cap,config,full=True)
    scenario = scenario_from_tape(_json(src[1]))
    if not scenario['executable']:
        raise Unavailable('；'.join(scenario['reasons']) or '缺少可执行剧本')
    return scenario


def _recipe(run, case, cap, config):
    mapping = case.get('prepare') or {}
    meta = cap.get('record') or {}
    prompt_meta = case.get('prompt') or meta.get('prompt')
    if run['mode']!='record':
        prompt=None
    elif isinstance(prompt_meta, dict) and 'text' in prompt_meta:
        prompt = prompt_meta['text']
        if not isinstance(prompt,str) or hashlib.sha256(prompt.encode()).hexdigest()!=prompt_meta.get('sha256'):
            try:
                prompt = _asset(prompt_meta,config).read_bytes().decode('utf-8')
            except Unavailable:
                recording = next((r for r in case.get('recordings', []) if r.get('prompt_sha256') == prompt_meta.get('sha256')),None)
                if not recording:
                    raise Unavailable('冻结提示词摘要不匹配')
                profile=_source(dict(run,recording_id=recording['id']),case,cap,config,full=True)[2]
                prompt=profile['custom_prompt']['instruction']
            if hashlib.sha256(prompt.encode()).hexdigest()!=prompt_meta.get('sha256'):
                raise Unavailable('无法恢复原始提示词字节')
    elif run['mode']=='record' and isinstance(prompt_meta, dict):
        prompt = _asset(prompt_meta,config).read_bytes().decode('utf-8')
    elif isinstance(prompt_meta,str):
        prompt = prompt_meta
    else:
        prompt = None
    if run['mode']=='record' and (not prompt or len(prompt.encode())>8192):
        raise Unavailable('缺少已冻结且可用于 Harness 的用例提示词')
    if mapping.get('blocked_reason'):
        raise Unavailable(str(mapping['blocked_reason']))
    if mapping.get('setup_command') is not None:
        setup = mapping['setup_command']
    elif (meta.get('config') or {}).get('sha256'):
        setup = _json(_asset(meta['config'],config)).get('setup_command') or ''
    else:
        setup = ''
    blob = meta.get('input_bundle') or {}
    if mapping.get('archive_sha256'):
        blob = {'sha256':mapping['archive_sha256'],'path':mapping.get('archive_path')}
    elif isinstance(mapping.get('archive'),dict):
        blob = mapping['archive']
    recipe={'setup':setup,'prompt':prompt,'archive':None,'assets':[],
            'probe':mapping.get('required_check_command') or '', 'probe_user':mapping.get('required_check_user','aries-agent'),
            'timeout':int(mapping.get('setup_timeout_seconds') or 750)}
    cid=case.get('id') or case.get('case_id')
    if cid in ('CASE-015','CASE-026','CASE-028','CASE-029','CASE-030'):
        raise Unavailable('本次新任务尚未绑定专属外部测试资源：'+cid)
    arch='arm' if run.get('environment')=='huawei-gray-arm' else 'x86'
    variant=(mapping.get('architecture_variants') or {}).get(arch)
    if variant:
        recipe['setup']=variant['setup_command']
        recipe['timeout']=max(800,recipe['timeout'])
    if arch=='arm' and cid in ('CASE-016','CASE-024','CASE-025','CASE-027'):
        raise Unavailable('冻结用例含 x86_64 原生程序；ARM 需匹配的运行输入')
    if mapping.get('swe') and arch!='x86':
        raise Unavailable('SWE 冻结运行环境为 x86_64，ARM 需要同版本原生依赖包')
    if variant or mapping.get('swe') or cid in ('CASE-016','CASE-024','CASE-025','CASE-027'):
        recipe['required_machine']='aarch64' if arch=='arm' else 'x86_64'
    if blob.get('sha256'):
        recipe['archive']=(_asset(blob,config),blob['sha256'])
    for a in mapping.get('assets',[]):
        if a.get('archive_member') and recipe['archive']:
            continue
        if variant and str(a.get('name','')).endswith('-guest-install.py') and a['sha256']!=variant['installer']['sha256']:
            continue
        recipe['assets'].append((_asset(a,config),a['guest_path']))
    if not recipe['assets'] and not recipe['archive'] and not mapping.get('inputs_not_required'):
        raise Unavailable('此用例尚缺可装入新沙箱的冻结输入包')
    if mapping.get('swe'):
        swe=mapping['swe']
        agent_probe='/opt/aries-case-input/case-center-agent-preflight.py'
        recipe['assets'].append((_asset(swe['current_preflight_artifact'],config),agent_probe))
        cmd='python3 -IB '+agent_probe
        repositories={'CASE-009':('xarray','pydata/xarray'),'CASE-010':('django','django/django'),
                      'CASE-011':('sklearn','scikit-learn/scikit-learn'),'CASE-012':('pylint','pylint-dev/pylint'),
                      'CASE-013':('sphinx','sphinx-doc/sphinx')}
        module,repo=repositories[cid]
        conf={'base_commit':swe['base_commit'],'module':module,'repo':repo,'test_argv':swe['public_test_argv']}
        recipe['after_setup']=cmd+' grant'
        recipe['additional_probe']=cmd+' check '+shlex.quote(json.dumps(conf))
    if cid in ('CASE-001','CASE-009','CASE-010','CASE-011','CASE-012','CASE-013') and not recipe['probe']:
        raise Unavailable('需要绑定该架构的工具链或真实测试用户的公开环境预检')
    return recipe


def _validate_scenario(scenario):
    if not isinstance(scenario.get('steps'), list) or not scenario['steps'] or len(scenario['steps'])>5000:
        raise Unavailable('剧本步骤数无效')
    for step in scenario['steps']:
        op=step.get('op')
        if op=='exec':
            if not isinstance(step.get('command'),str) or not step['command'] or len(step['command'].encode())>1<<20:
                raise Unavailable('剧本命令无效')
            cwd=step.get('cwd','/workspace/aries-case')
            if not PurePosixPath(cwd).is_absolute() or '..' in PurePosixPath(cwd).parts:
                raise Unavailable('剧本运行目录无效')
        elif op=='write':
            raw=base64.b64decode(step['content_b64'],validate=True)
            path=PurePosixPath(step['path'])
            if not path.is_absolute() or '..' in path.parts or hashlib.sha256(raw).hexdigest()!=step.get('sha256'):
                raise Unavailable('剧本写文件路径或摘要无效')
        else:
            raise Unavailable('剧本包含尚未实现的操作：'+str(op))
        if type(step.get('timeout_seconds',300)) is not int or not 1<=step.get('timeout_seconds',300)<=2400:
            raise Unavailable('剧本步骤超时参数无效')


def _check(run, case, config, check_template=True):
    env=run.get('environment',DEFAULT_ENV);mode=run.get('mode')
    if env not in ENVS or mode not in ('record','replay','script'):
        raise Unavailable('未知运行环境或模式')
    if mode!='script' and env not in GRAY:
        raise Unavailable('该环境的跨云 Tape 回放尚未启用' if mode=='replay' else '该环境尚未接入调用真实模型的自定义 Harness 录制')
    if run.get('case_id') != (case.get('id') or case.get('case_id')):
        raise Unavailable('用例绑定不一致')
    if not run.get('template_id'):
        raise Unavailable('请先选择目标环境的模板')
    if env in GRAY and not run.get('build_id'):
        raise Unavailable('请先选择该模板的 Build')
    if check_template:
        if env in GRAY and 'cloud_factory' not in config:
            import gray_pins
            arch='arm' if env=='huawei-gray-arm' else 'x86'
            with tempfile.TemporaryDirectory(dir=config['state_dir']) as tmp:
                provider=_gray_provider(config,Path(tmp))
                try:
                    row=gray_pins.selected_row(provider,arch,'resources' if mode=='script' else 'harness',
                                               _id(run['template_id']),_id(run['build_id']))
                except Exception as exc:
                    reason=getattr(exc,'code',None)
                    if not reason and isinstance(exc,ValueError) and exc.args and ID.fullmatch(str(exc.args[0])):
                        reason=exc.args[0]
                    last=getattr(getattr(provider,'_request_context',None),'last',None) or {}
                    status=last.get('http_status')
                    detail=f'（HTTP {status}）' if type(status) is int else ''
                    raise Unavailable('目标灰度模板/Build 的精确读回未通过：'+str(reason or 'gray_template_read_failed')+detail) from None
        else:
            row=next((r for r in templates(env,config) if r['id']==run['template_id'] and
                      (not run.get('build_id') or r.get('build_id')==run['build_id'])),None)
        if not row or row.get('ready',row.get('creatable',False)) is not True:
            raise Unavailable('所选模板、Build 或其当前可用状态不匹配')
        if mode!='script' and (row.get('cpu_count'),row.get('memory_mb'))!=(4,8192):
            raise Unavailable('当前原生 Harness 适配器要求 4 vCPU / 8192 MiB')
    cap=_cap(case,config)
    recipe=_recipe(run,case,cap,config)
    source=_source(run,case,cap,config,full=True) if mode=='replay' else None
    scenario=_scenario(run,case,cap,config) if mode=='script' else None
    if scenario:
        _validate_scenario(scenario)
    return recipe,source,scenario


def preflight(run, case, config):
    try:
        if run.get('mode') == 'replay' and run.get('environment') in NATIVE_REASON:
            plugin = _crosscloud(run['environment'], config)
            if plugin is None:
                raise Unavailable('该环境的跨云 Tape 回放尚未启用')
            return plugin.preflight(run, case, config)
        _check(run,case,config)
        return {'ready':True,'reason':'','checks':['environment','template','frozen_inputs','mode_binding'],
                'scope':'控制端只读预检；新实例内依赖在启动后核验','environment':run.get('environment',DEFAULT_ENV),'mode':run.get('mode')}
    except Exception as exc:
        return {'ready':False,'reason':str(exc) if isinstance(exc,Unavailable) else '预检失败：'+type(exc).__name__,
                'environment':run.get('environment',DEFAULT_ENV),'mode':run.get('mode')}


# This helper operates INSIDE a fresh, task-owned guest. Host never evaluates case commands.
# Foreground RPCs stay short, including on providers with a 60-second per-call limit.
GUEST_JOB = r"""
import base64,hashlib,json,os,pathlib,pwd,resource,signal,subprocess,sys,time
D=pathlib.Path(__file__).parent
s=json.loads((D/(sys.argv[1]+'.input')).read_bytes());tag=sys.argv[1]
started=time.monotonic()
env=dict(os.environ)
if s['user']:
 u=pwd.getpwnam('aries-agent')
 if u.pw_uid!=60000:raise ValueError('unexpected tool UID')
 env={k:v for k,v in env.items() if k in ('PATH','LANG','LC_ALL','TZ','TERM')}
 env.update(HOME=u.pw_dir,USER=u.pw_name,LOGNAME=u.pw_name)
 def drop():
  os.setgroups([]);os.setgid(u.pw_gid);os.setuid(u.pw_uid)
else:drop=None
argv=['/bin/bash','-c',s['command']]
if s.get('write') is not None:
 w=s['write'];argv=[sys.executable,'-I','-c',
  'import base64,pathlib,sys; p=pathlib.Path(sys.argv[1]);p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(base64.b64decode(sys.stdin.buffer.read(),validate=True))',w['path']]
inp=s['write']['content_b64'].encode() if s.get('write') else None
with (D/(tag+'.out')).open('wb') as out,(D/(tag+'.err')).open('wb') as err:
 p=subprocess.Popen(argv,cwd=s['cwd'],env=env,stdin=subprocess.PIPE if inp is not None else subprocess.DEVNULL,stdout=out,stderr=err,preexec_fn=drop,start_new_session=True)
 (D/(tag+'.pid')).write_text(str(p.pid))
 try:p.communicate(input=inp,timeout=s['timeout'])
 except subprocess.TimeoutExpired:
  try:os.killpg(p.pid,signal.SIGKILL)
  except ProcessLookupError:pass
  p.wait();code=124
 else:code=p.returncode
def output(suffix):
 p=D/(tag+suffix);h=hashlib.sha256()
 with p.open('rb') as f:
  first=f.read(65536);h.update(first)
  for v in iter(lambda:f.read(1<<20),b''):h.update(v)
 return {'text':first.decode(errors='replace'),'bytes':p.stat().st_size,'sha256':h.hexdigest(),'truncated':p.stat().st_size>len(first)}
result={'exit_code':code,'elapsed_seconds':time.monotonic()-started,'stdout':output('.out'),'stderr':output('.err')}
tmp=D/(tag+'.tmp');tmp.write_text(json.dumps(result));tmp.rename(D/(tag+'.result'))
"""

GUEST_EXTRACT = r"""
import hashlib,os,pathlib,shutil,sys,tarfile
D=pathlib.Path(sys.argv[1]);root=pathlib.Path('/opt/aries-case-input')
root.mkdir(mode=0o755,parents=True,exist_ok=True)
if root.resolve()!=root:raise ValueError('input root')
h=hashlib.sha256()
with (D/'inputs.tar.gz').open('xb') as out:
 for i in range(int(sys.argv[2])):
  with (D/('part-%05d'%i)).open('rb') as src:
   for b in iter(lambda:src.read(1<<20),b''):out.write(b);h.update(b)
if h.hexdigest()!=sys.argv[3]:raise ValueError('archive SHA')
with tarfile.open(D/'inputs.tar.gz','r:gz') as t:
 for member in t:
  rel=pathlib.PurePosixPath(member.name);target=root/rel
  if rel.is_absolute() or '..' in rel.parts or target.resolve()!=target or not(member.isfile() or member.isdir()):raise ValueError('archive member')
  if member.isdir():target.mkdir(parents=True,exist_ok=True);continue
  target.parent.mkdir(parents=True,exist_ok=True)
  with t.extractfile(member) as src,target.open('xb') as out:shutil.copyfileobj(src,out)
  target.chmod((member.mode&0o555)|0o444)
"""

GUEST_RESOURCES = r"""
import json,pathlib,sys,time
D=pathlib.Path(__file__).parent
def nums(path,keys):
 rows={}
 for line in pathlib.Path(path).read_text().splitlines():
  k,_,v=line.partition(':')
  if k in keys:rows[k]=int(v.split()[0])*1024
 return rows
with (D/'resources.jsonl').open('w') as f:
 for i in range(3600):
  if (D/'resources.stop').exists():break
  proc=pathlib.Path('/proc')
  v={'t':time.time(),'cpu_ticks':list(map(int,(proc/'stat').read_text().splitlines()[0].split()[1:9])),
     'memory_bytes':nums('/proc/meminfo',('MemTotal','MemAvailable')),
     'interfaces':{},'disks':{}}
  for line in (proc/'net/dev').read_text().splitlines()[2:]:
   k,_,x=line.partition(':');q=x.split();v['interfaces'][k.strip()]=[int(q[0]),int(q[8])]
  for line in (proc/'diskstats').read_text().splitlines():
   x=line.split()
   if len(x)>9:v['disks'][x[2]]=[int(x[5])*512,int(x[9])*512]
  f.write(json.dumps(v,separators=(',',':'))+'\n');f.flush();time.sleep(1)
(D/'resources.done').touch()
"""


class Guest:
    def __init__(self, command, upload, control, cancel):
        self.command=command
        self.upload=upload
        self.control=control
        self.cancel=cancel
        self.count=0

    def quick(self, command):
        r=self.command(command)
        if r.get('exit_code')!=0:
            raise Unavailable('沙箱控制命令失败，退出码 '+str(r.get('exit_code')))
        return str(r.get('stdout') or '')

    def run(self, cmd, *, user=True, cwd='/workspace/aries-case', timeout=300, write=None):
        self.count+=1
        tag='s%05d'%self.count
        token=self.control+'/'+tag
        spec={'command':cmd,'cwd':cwd,'timeout':timeout,'user':user,'write':write}
        self.upload(token+'.input',json.dumps(spec).encode())
        # Record launcher failures too (invalid directory, missing tool user, bad exec).
        script='python3 -IB '+self.control+'/job.py '+tag
        fallback={'exit_code':125,'elapsed_seconds':None,'stdout':{'text':'','bytes':0},
                  'stderr':{'text':'Guest command launcher failed','bytes':29}}
        script+=' || { printf %s '+shlex.quote(json.dumps(fallback))+' > '+token+'.failed && mv '+token+'.failed '+token+'.result; }'
        self.quick('nohup /bin/sh -c '+shlex.quote(script)+' </dev/null >/dev/null 2>&1 &')
        until=time.monotonic()+timeout+50
        while time.monotonic()<until:
            if self.cancel.is_set():
                # The owned sandbox cleanup below is the authoritative process termination.
                raise Unavailable('运行已取消')
            reply=self.quick('if test -e '+token+'.result; then cat '+token+'.result; fi')
            if reply.strip():
                return json.loads(reply)
            self.cancel.wait(0.75)
        raise Unavailable('沙箱命令结果超时')

    def prepare(self, recipe):
        self.quick('umask 077; mkdir '+self.control)
        self.upload(self.control+'/job.py',GUEST_JOB.encode())
        self.quick("""set -e
if ! id aries-agent >/dev/null 2>&1; then useradd -u 60000 -m -s /bin/bash aries-agent; fi
test "$(id -u aries-agent)" = 60000
test ! -L /workspace && test ! -L /workspace/aries-case
mkdir -p /workspace/aries-case
chown aries-agent /workspace/aries-case
runuser -u aries-agent -- test -w /workspace/aries-case""")
        if recipe['archive']:
            src,sha=recipe['archive'];n=0
            with src.open('rb') as stream:
                for chunk in iter(lambda:stream.read(2<<20),b''):
                    if self.cancel.is_set():raise Unavailable('准备已取消')
                    self.upload(self.control+'/part-%05d'%n,chunk);n+=1
            self.upload(self.control+'/extract.py',GUEST_EXTRACT.encode())
            outcome=self.run('python3 -IB '+self.control+'/extract.py '+self.control+' '+str(n)+' '+sha,
                             user=False,cwd='/',timeout=750)
            if outcome['exit_code']!=0:raise Unavailable('输入包在沙箱内校验或解包失败')
        for local,dest in recipe['assets']:
            if not PurePosixPath(dest).is_absolute() or '..' in PurePosixPath(dest).parts:raise Unavailable('例内资产路径无效')
            self.quick('mkdir -p '+shlex.quote(str(PurePosixPath(dest).parent)))
            if local.stat().st_size>4<<20:raise Unavailable('独立文件超过接口上限，需要分块资产绑定')
            self.upload(dest,local.read_bytes())
            self.quick('chmod 0644 '+shlex.quote(dest))
        for phase,cmd,user in (('准备',recipe['setup'],False),('权限准备',recipe.get('after_setup'),False),
                               ('环境预检',recipe['probe'],recipe.get('probe_user')=='aries-agent'),
                               ('公开冒烟测试',recipe.get('additional_probe'),True)):
            if cmd:
                o=self.run(cmd,user=user,cwd='/opt/aries-case-input' if recipe['archive'] else '/',timeout=recipe['timeout'])
                if o['exit_code']!=0:raise Unavailable(phase+'命令失败，退出码 '+str(o['exit_code']))
                if phase=='公开冒烟测试' and json.loads(o['stdout']['text']).get('ready') is not True:
                    raise Unavailable('真实工具用户未通过公开冒烟测试')


def _profiling_requested(run):
    p=run.get('profiling',False)
    return p is True or (isinstance(p,dict) and p.get('enabled') is True)


def _start_profile(g):
    g.upload(g.control+'/sample.py',GUEST_RESOURCES.encode())
    g.quick('nohup python3 -IB '+g.control+'/sample.py </dev/null >/dev/null 2>&1 &')


def _finish_profile(g, artifacts):
    g.quick('touch '+g.control+'/resources.stop; for n in 1 2 3 4; do test -f '+g.control+'/resources.done && break; sleep .5; done')
    file=g.control+'/resources.jsonl'
    n=int(g.quick('wc -c < '+file).strip())
    if n>32<<20:raise Unavailable('采集文件超过 32 MiB')
    path=artifacts/'guest-resources.jsonl'
    with path.open('xb') as out:
        for offset in range(0,n,48<<10):
            raw=g.quick('dd if='+file+' bs=49152 skip='+str(offset//49152)+' count=1 status=none | base64 -w0')
            out.write(base64.b64decode(raw,validate=True))
    if path.stat().st_size!=n:raise Unavailable('采集文件截断')
    with path.open() as f:
        count=sum(1 for line in f if isinstance(json.loads(line).get('cpu_ticks'),list))
    return {'status':'measured' if count else 'no_samples','scope':'guest_proc','samples':count,
            'file':path.name,'harness_observation':'native artifacts when present','host_observation':'unmeasured'}


def _gray_provider(config,path):
    import gray_pins
    cls=_module(config.get('gray_app_dir',GRAY_APP),'gray_provider').GrayProvider
    provider=cls(config.get('gray_config',GRAY_CONFIG),path)
    gray_pins.install_exact_resolution(provider)
    return provider


def _native_objects(config,work):
    if 'native_factory' in config:return config['native_factory'](work)
    root=config.get('gray_app_dir',GRAY_APP)
    module=_module(root,'native_jobs')
    _check_native_slot(module)
    conf=config.get('gray_config',GRAY_CONFIG)
    provider=_gray_provider(config,work/'provider')
    return provider,module.NativeRunner(provider,work/'native',conf)


def _native_guest(provider,sid):
    sdk=provider._connection(sid,allow_reconnect=False)
    def command(cmd):
        try:r=sdk.commands.run(cmd,user='root',cwd='/',timeout=45,request_timeout=55)
        except Exception as e:
            if not hasattr(e,'exit_code'):raise
            r=e
        return {'exit_code':r.exit_code,'stdout':r.stdout,'stderr':r.stderr}
    return command, lambda p,b:sdk.files.write(p,b,user='root',request_timeout=100)


def _gray_create(provider, arch, run, identify, profile='harness'):
    """The deployed console and MT vendor fork share on_progress, not on_created."""
    job=run['id']
    def remember():
        value=provider.creation_operation_snapshot(job)
        if (value.get('owned') is True and value.get('identity_matches') is True
                and value.get('architecture')==arch and value.get('template_id')==run['template_id']
                and value.get('build_id')==run['build_id']):
            identify({'id':value['sandbox_id']})
    def progress(phase):
        if phase=='instance_verify':remember()
    try:
        row=provider.create(arch,purpose='interactive',ttl_seconds=3600,
                            operation_id=job,sandbox_profile=profile,template_id=run['template_id'],
                            build_id=run['build_id'],on_progress=progress)
    finally:
        remember()
    return row


def _artifact(path):
    return {'name':path.name,'path':'artifacts/'+path.name,'bytes':path.stat().st_size,'sha256':_hash(path)}


GUEST_OUTPUTS = r"""
import hashlib,io,json,os,stat,sys,tarfile
names=json.loads(sys.argv[1]); rows=[]; remaining=32<<20
root=os.open('/workspace/aries-case',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
def add(tar,key,data):
 item=tarfile.TarInfo(key);item.size=len(data);item.mode=0o600
 tar.addfile(item,io.BytesIO(data))
with tarfile.open(fileobj=sys.stdout.buffer,mode='w|gz') as tar:
 for name in names:
  row={'name':name};rows.append(row)
  try:
   fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=root)
   with os.fdopen(fd,'rb') as f:
    st=os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):row['status']='not_regular';continue
    row['bytes']=st.st_size
    if st.st_size>remaining:row['status']='size_limit';continue
    data=f.read(st.st_size+1)
    end=os.fstat(fd)
    if len(data)!=st.st_size or end.st_mtime_ns!=st.st_mtime_ns:row['status']='changed';continue
    remaining-=len(data)
    row.update(status='captured',sha256=hashlib.sha256(data).hexdigest())
    add(tar,'files/'+name,data)
  except FileNotFoundError:row['status']='missing'
  except OSError:row['status']='unreadable'
 add(tar,'manifest.json',json.dumps(rows,separators=(',',':')).encode())
os.close(root)
"""


def _collect_outputs(guest, expected, artifacts):
    # Expose only fully verified files, including when transfer fails halfway.
    with tempfile.TemporaryDirectory(dir=artifacts.parent) as tmp:
        staging=Path(tmp)
        result=_read_outputs(guest,expected,staging)
        for src in staging.iterdir():src.replace(artifacts/src.name)
        return result


def _read_outputs(guest, expected, artifacts):
    names=list(dict.fromkeys(expected))
    if len(names)>150 or not all(isinstance(n,str) and ID.fullmatch(n) for n in names):
        raise Unavailable('用例产物名称超出已允许的目录或范围')
    receipt=guest.control+'/outputs.tgz'
    guest.quick('umask 077; runuser -u aries-agent -- python3 -IB -c '+shlex.quote(GUEST_OUTPUTS)
                +' '+shlex.quote(json.dumps(names))+' > '+receipt)
    size=int(guest.quick('wc -c < '+receipt).strip())
    if not 0<size<=33<<20:
        raise Unavailable('用例产物压缩包大小异常')
    rows={}
    with tempfile.TemporaryFile(dir=artifacts.parent) as packed:
        for offset in range(0,size,48<<10):
            raw=guest.quick('dd if='+receipt+' bs=49152 skip='+str(offset//49152)+' count=1 status=none | base64 -w0')
            packed.write(base64.b64decode(raw,validate=True))
        if packed.tell()!=size:raise Unavailable('用例产物下载截断')
        packed.seek(0)
        total=0
        with tarfile.open(fileobj=packed,mode='r:gz') as tar:
            for member in tar:
                if not member.isfile() or member.name in rows or member.size<0:
                    raise Unavailable('用例产物包结构异常')
                total+=member.size
                if total>33<<20:raise Unavailable('解压用例产物超出限制')
                if member.name=='manifest.json':
                    if member.size>128<<10:raise Unavailable('用例产物清单过大')
                    rows[member.name]=json.loads(tar.extractfile(member).read())
                elif member.name.startswith('files/') and member.name[6:] in names:
                    target=artifacts/('output-'+member.name[6:])
                    with target.open('xb') as out:shutil.copyfileobj(tar.extractfile(member),out)
                    rows[member.name]=_hash(target)
                else:raise Unavailable('用例产物包包含未请求的文件')
    manifest=rows.get('manifest.json',[])
    if [row['name'] for row in manifest]!=names:
        raise Unavailable('用例产物清单与请求不一致')
    for row in manifest:
        actual=rows.get('files/'+row['name'])
        if row.get('status')=='captured':
            path=artifacts/('output-'+row['name'])
            if not actual or actual!=row.get('sha256') or path.stat().st_size!=row.get('bytes'):
                raise Unavailable('用例产物摘要不一致')
        elif actual is not None:
            raise Unavailable('用例产物来源状态不一致')
    _save(artifacts/'output-manifest.json',manifest)
    return {'expected':len(names),'captured':sum(row.get('status')=='captured' for row in manifest)}


def _export_recording(result,runner,jid,artifacts):
    private=runner.private/jid
    run_id=result.get('native_run_id')
    if not run_id:return None
    root=private/'runs'/_id(run_id)
    found=list(root.glob('*/model/tape.json'))
    if len(found)!=1 or found[0].is_symlink() or root.resolve() not in found[0].resolve().parents or found[0].stat().st_size>256<<20:
        return None
    obj=_json(found[0])
    if obj.get('complete') is not True:return None
    scenario=scenario_from_tape(obj)
    shutil.copyfile(found[0],artifacts/'tape.json');os.chmod(artifacts/'tape.json',0o600)
    _save(artifacts/'scenario.json',scenario)
    profile=private/'profile.private.json';p=_json(profile)
    versions=Path(p['versions_file']);versions=versions if versions.is_absolute() else private/versions
    if versions.is_symlink() or private.resolve() not in versions.resolve().parents:raise Unavailable('新录制版本源不属于本次任务')
    logical=obj.get('sha256')
    if not isinstance(logical,str) or not SHA.fullmatch(logical):raise Unavailable('新 Tape 缺少内部摘要')
    selected={'job_id':jid,'native_run_id':run_id,'complete':True,'sha256':_hash(found[0]),'logical_tape_sha256':logical,
              'bytes':found[0].stat().st_size,'remote_path':str(found[0])}
    meta={'source_profile_sha256':_hash(profile),'versions_sha256':_hash(versions)}
    probe=dict(p,model=dict(p['model'],mode='replay',timing='zero',replay_policy='workload',tape_file=str(found[0])),versions_file=str(versions))
    for key in ('api_key_env','base_url','synthetic_initial_delay','synthetic_frame_interval'):
        probe['model'].pop(key,None)
    try:
        v=runner._validate(runner._borrowed_binary('custom_replay'),probe,private)
        meta['passed']=(v.get('ok') is True and v.get('source_run_id')==run_id and v.get('tape_sha256')==logical
                        and v.get('source_attempt_id')==run_id+'/'+found[0].parents[1].name and v.get('prompt_sha256')==p['custom_prompt']['sha256'])
    except (ValueError,TimeoutError,OSError):
        meta['passed']=False
    # Private registry ingredients are separate from the result passed to the HTTP layer.
    _save(private/'case-center-recording.json',{'selected_tape':selected,'offline_validation':meta})
    return {'id':jid,'job_id':jid,'native_run_id':run_id,'file_sha256':selected['sha256'],'tape_sha256':logical,
            'profile_sha256':meta['source_profile_sha256'],'versions_sha256':meta['versions_sha256'],
            'tape_path':str(found[0]),'prompt_sha256':p['custom_prompt']['sha256'],'source_attempt_id':run_id+'/'+found[0].parents[1].name,
            'state':'verified' if meta['passed'] else 'validation_failed','offline_validation':meta,
            'turns':len(obj['turns']),'offline_validated':meta['passed'],'tool_calls':len(scenario['steps']),
            'script_executable':scenario['executable'],'script_reasons':scenario['reasons']}


def _exec_steps(guest, scenario, result, emit, cancel):
    for i,s in enumerate(scenario['steps'],1):
        if cancel.is_set():raise Unavailable('运行已取消')
        command=s.get('command','')
        ok=guest.run(command,cwd=s.get('cwd','/workspace/aries-case'),timeout=s.get('timeout_seconds',300),
                     write=s if s['op']=='write' else None)
        row={'step':i,'turn':s.get('turn'),'tool':s.get('tool',s['op']),'command':command or None,
             'path':s.get('path'),'exit_code':ok['exit_code'],'duration_seconds':ok['elapsed_seconds'],
             'stdout':ok['stdout'],'stderr':ok['stderr']}
        result['commands'].append(row)
        emit({'event':'step_finished','step':i,'total':len(scenario['steps']),'duration_seconds':ok['elapsed_seconds'],'exit_code':ok['exit_code']})
        expected=s.get('expect_exit',0)
        if expected is not None and ok['exit_code']!=expected:
            raise Unavailable('剧本第 '+str(i)+' 步退出码与用例预期不同')
    result['status']='completed'
    result['execution_completed']=True
    result['business_validation']={'status':'not_evaluated','note':'逐步执行结果；业务评分需对应原用例的独立断言。'}


def execute(run,case,emit,cancel_event,config):
    if run.get('mode') == 'replay' and run.get('environment') in NATIVE_REASON:
        plugin = _crosscloud(run['environment'], config)
        if plugin is None:
            raise Unavailable('该环境的跨云 Tape 回放尚未启用')
        return plugin.execute(run, case, emit, cancel_event, config)
    env=run.get('environment',DEFAULT_ENV);mode=run['mode'];job=_id(run['id'])
    if mode=='record' and run.get('acknowledge_real_model') is not True:
        raise Unavailable('录制需要明确选择调用模型')
    work=Path(config['state_dir'])/'execution'/job
    work.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    # Never relaunch when a prior process might have acted on this request.
    if work.exists():
        if (work/'result.json').is_file():return _json(work/'result.json')
        raise Unavailable('该请求已有执行回执，请查看原运行记录')
    recipe,source,scenario=_check(run,case,config)
    work.mkdir(mode=0o700)
    artifacts=work/'artifacts';artifacts.mkdir(mode=0o700)
    result={'status':'preparing','mode':mode,'environment':env,'case_id':run['case_id'],
            'template_id':run['template_id'],'build_id':run.get('build_id'),'commands':[],'tools':[],
            'artifacts':[],'cleanup':{'status':'not_created'},'profiling':{'status':'not_requested'},
            'execution_completed':False,'business_validation':{'status':'not_evaluated'}}
    sid=None;provider=None;cloud=None;runner=None;g=None;profile_started=False;reserved=False
    created={'id':None}
    def identify(row):
        new=_id(row['id'])
        if created['id']==new:return
        if created['id'] not in (None,new):raise Unavailable('创建回执实例 ID 变化')
        created['id']=new
        _save(work/'owned.json',{'id':new,'run_id':job,'environment':env,'template_id':run['template_id'],'build_id':run.get('build_id')})
        result['sandbox_id']=new
        emit({'event':'guest_created','sandbox_id':new,'environment':env})
    try:
        if cancel_event.is_set():raise Unavailable('运行已取消')
        if mode=='script' and env in GRAY and 'cloud_factory' not in config:
            arch='arm' if env=='huawei-gray-arm' else 'x86'
            provider=_gray_provider(config,work/'provider')
            row=_gray_create(provider,arch,run,identify,profile='resources')
            sid=created['id']
            if not sid or (row.get('id'),row.get('template_id'),row.get('build_id'),row.get('architecture'))!=(sid,run['template_id'],run['build_id'],arch):
                raise Unavailable('新实例的架构、模板或 Build 与选定项不匹配')
            command,upload=_native_guest(provider,sid)
        elif mode in ('record','replay'):
            arch='arm' if env=='huawei-gray-arm' else 'x86'
            kind='custom' if mode=='record' else 'custom_replay'
            provider,runner=_native_objects(config,work)
            if source:result['source_validation']=_import_tape(source,runner)
            row=_gray_create(provider,arch,run,identify)
            if not created['id']:
                raise Unavailable('灰度创建回执与该请求的实例归属记录不匹配')
            sid=created['id']
            if row['id']!=sid or row.get('template_id')!=run['template_id'] or row.get('build_id')!=run['build_id']:
                raise Unavailable('灰度实例与请求模板、Build 不匹配')
            provider.reserve_job(sid,arch,job,kind=kind);reserved=True
            provider.prepare_harness(sid,arch,job)
            depcheck=config.get('native_dependency_check')
            if not depcheck:
                depcheck=_module(config.get('gray_app_dir',GRAY_APP),'sandbox_fingerprint').check_harness_dependencies
            check=depcheck(provider,sid,kind)
            if check.get('status')!='passed' or check.get('execution_stopped') is not True:
                raise Unavailable('新沙箱未通过 Harness 依赖预检')
            command,upload=_native_guest(provider,sid)
        else:
            cloud=_cloud(config,work)
            name=ENVS[env]
            row=cloud.create(name,run['template_id'],job,ttl=3600,on_created=identify,build_id=run.get('build_id'))
            if not created['id']:identify(row)
            sid=created['id']
            if row['id']!=sid or row.get('template_id')!=run['template_id'] or (run.get('build_id') and row.get('build_id')!=run['build_id']):
                raise Unavailable('实际创建的沙箱模板或 Build 与选择不一致')
            command=lambda cmd:cloud.run(name,sid,cmd,timeout=45)
            upload=lambda p,b:cloud.upload(name,sid,p,b)
        g=Guest(command,upload,'/tmp/aries-case-center-'+job,cancel_event)
        if recipe.get('required_machine'):
            machine=g.quick('uname -m').strip()
            if machine!=recipe['required_machine']:
                raise Unavailable('实例实际指令集与本次冻结的程序或工具链不匹配')
            result['guest_architecture']=machine
        g.prepare(recipe)
        emit({'event':'workspace_ready','sandbox_id':sid})
        if _profiling_requested(run):
            try:
                _start_profile(g);profile_started=True
            except Exception as exc:
                result['profiling']={'status':'unavailable','scope':'guest_proc','reason':type(exc).__name__}
        if cancel_event.is_set():raise Unavailable('运行已取消')
        if mode=='script':
            _exec_steps(g,scenario,result,emit,cancel_event)
            _save(artifacts/'script-steps.json',{'scope':'script','steps':result['commands']})
        else:
            payload={'id':job,'sandbox_mode':'reused','sandbox_id':sid,'architecture':arch,'kind':kind,'request_id':run['request_id']}
            if mode=='replay':payload['source_job_id']=_id(source[0]['job_id'])
            else:payload.update(prompt=recipe['prompt'],task_name=case.get('name',run['case_id']),acknowledge_real_model=True)
            def progress(event):
                emit({k:v for k,v in event.items() if k in ('at','phase','event','status','completed','total')})
            report=runner.run(payload,work/'native-output',progress,cancel_event)
            for key in ('status','native_run_id','execution_completed','native_cleanup_confirmed','safe_to_reuse','adapter_stopped','replay_available','started_at','finished_at'):
                if key in report:result[key]=report[key]
            if result['execution_completed'] is True and result['status'] in ('succeeded','passed'):
                result['status']='completed'
            if report.get('reason'):result['reason']=str(report['reason'])[:700]
            perf=report.get('performance') or {}
            result['commands']=perf.get('commands',[])
            result['tools']=perf.get('tools',[])
            for name in ('performance.json','native-summary.json'):
                source_path=work/'native-output'/name
                if source_path.is_file() and not source_path.is_symlink():
                    shutil.copyfile(source_path,artifacts/name)
            if mode=='record':
                result['recording']=_export_recording(result,runner,job,artifacts)
                if not result['recording'] or not result['recording']['offline_validated']:
                    result.update(status='needs_attention',reason='录制结束但未确认完整可回放 Tape')
    except Exception as exc:
        if not created['id']:
            ambiguous=getattr(exc,'ambiguous',False)
            if provider is not None:
                try:
                    state=provider.creation_operation_snapshot(job).get('attempt_status')
                    ambiguous=ambiguous or state in ('reserved','ambiguous','identified')
                except Exception:
                    ambiguous=True
            if ambiguous:
                result['cleanup']={'status':'creation_unconfirmed','request_id':run['request_id']}
        if not created['id'] and getattr(exc,'sandbox_id',None) and cloud is not None:
            # Cloud only returns the SID after its own disk ledger verifies run ownership.
            if (getattr(exc,'row',None) or {}).get('run_id')==job:
                identify(exc.row)
        code=getattr(exc,'code',None)
        result.update(status='cancelled' if cancel_event.is_set() else 'failed',
                      reason=str(exc) if isinstance(exc,Unavailable) else code
                      if isinstance(code,str) and ID.fullmatch(code) else type(exc).__name__)
    finally:
        if profile_started:
            try:result['profiling']=_finish_profile(g,artifacts)
            except Exception as exc:result['profiling']={'status':'collection_failed','scope':'guest_proc','reason':type(exc).__name__}
        expected=(case.get('prepare') or {}).get('expected_outputs') or []
        if g and expected and result['execution_completed'] and not cancel_event.is_set():
            try:result['business_validation']['outputs']=_collect_outputs(g,expected,artifacts)
            except Exception as exc:
                result['business_validation']['outputs']={'expected':len(expected),'status':'collection_failed',
                                                         'reason':str(exc) if isinstance(exc,Unavailable) else type(exc).__name__}
        sid=created['id']
        if sid:
            try:
                if provider is not None:
                    if reserved:
                        provider.release(sid,job)
                    cleaned=provider.delete(sid)
                else:cleaned=cloud.delete(ENVS[env],sid)
                result['cleanup']={'status':'deleted' if cleaned.get('absence_confirmed') is True else 'unconfirmed',
                                   'sandbox_id':sid,'absence_confirmed':cleaned.get('absence_confirmed') is True}
            except Exception as exc:
                result['cleanup']={'status':'unconfirmed','sandbox_id':sid,'reason':type(exc).__name__}
            if result['cleanup']['status']!='deleted' and result['status']=='completed':
                result['status']='needs_attention'
        if result.get('reason'):
            result['message']=result['error']=result['reason']
        result['business_result']=result['business_validation']
        result['artifacts']=[_artifact(p) for p in sorted(artifacts.iterdir()) if p.is_file() and not p.is_symlink()]
        _save(work/'result.json',result)
    return result
