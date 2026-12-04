"""Deployment check: no cloud lifecycle calls or model requests."""
import json
from pathlib import Path
import tempfile
from gray_provider import GrayProvider
from native_jobs import NativeRunner, sha, TAPE_SHA, BINARY_SHA


def main():
    config = '/opt/aries-gray-console/config/provider.private.json'
    root = Path('/opt/aries-gray-console/state/native-validation')
    root.mkdir(parents=True, exist_ok=True)
    provider = GrayProvider(config, root / 'provider')
    runner = NativeRunner(provider, root, config)
    checks = []
    with tempfile.TemporaryDirectory(prefix='offline-', dir=str(root)) as folder:
        for arch in ('x86', 'arm'):
            target = Path(folder) / arch
            target.mkdir()
            profile, binary, template, env, _ = runner._profile({'id': 'offline-' + arch, 'kind': 'ppt_replay', 'architecture': arch}, target)
            tape = Path(profile['model']['tape_file'])
            data = json.loads(tape.read_text())
            turns = len(data['turns'])
            calls = sum(len(x.get('tool_calls', [])) for x in data['turns'])
            assert sha(binary) == BINARY_SHA and sha(tape) == TAPE_SHA
            assert turns == 64 and calls == 78 and data.get('complete') is True
            assert profile['model']['mode'] == 'replay' and not env
            checks.append({'architecture': arch, 'fixed_ppt_profile_ready': True, 'pinned_binary_sha256': BINARY_SHA, 'pinned_tape_sha256': TAPE_SHA, 'turns': turns, 'tool_calls': calls, 'legacy_validation': 'Frozen release40 and exact previously successful Tape/Harness; native admission runs in that CLI. No cross-version custom CLI validation.'})
        target = Path(folder) / 'custom'
        target.mkdir()
        profile, binary, template, env, _ = runner._profile({'id': 'offline-custom', 'kind': 'custom', 'architecture': 'x86', 'prompt': '仅离线配置校验，不运行任务。', 'acknowledge_real_model': True}, target)
        assert profile['model']['mode'] == 'record' and env.get('DEEPSEEK_API_KEY')
        checks.append({'custom_record_profile_ready': True, 'model_key_loaded_in_process_only': True, 'real_model_calls': 0})
    print(json.dumps({'checks': checks, 'capabilities': runner.capabilities(), 'cloud_sandboxes_created': 0, 'real_model_calls': 0}, ensure_ascii=False))


if __name__ == '__main__':
    main()
