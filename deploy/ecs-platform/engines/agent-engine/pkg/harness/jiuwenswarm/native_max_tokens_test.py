"""ECS image10 bootstrap and native SDK serialization; no external model calls."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import patch


async def native_requests(expected):
    import httpx
    from openai import AsyncOpenAI
    from jiuwenswarm.common.config import get_config
    from jiuwenswarm.server.runtime.agent_adapter.interface_flash import JiuwenSwarmFlashAdapter
    from openjiuwen.harness.agent_ras.agents.react_adapter import ReActAgentAdapter

    assert not os.environ.get('OPENJIUWEN_LLM_MAX_OUTPUT_TOKENS')
    requests = []
    scope = 'main'

    async def respond(request):
        body = json.loads(request.content)
        assert body.get('max_tokens') == expected
        assert ('max_tokens' in body) == (expected is not None)
        requests.append(dict(scope=scope, stream=body.get('stream', False),
                             max_tokens_present='max_tokens' in body, max_tokens=body.get('max_tokens')))
        verdict = json.dumps(dict(abnormal=False, primary_fault='none', confidence=0.9,
                                  rationale='offline native parameter fixture'))
        choice = dict(index=0, finish_reason='stop')
        if body.get('stream'):
            choice['delta'] = dict(role='assistant', content=verdict)
            payload = dict(id='fixture', object='chat.completion.chunk', created=1,
                           model='fixture-model', choices=[choice])
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content='data: '+json.dumps(payload)+'\n\ndata: [DONE]\n\n')
        choice['message'] = dict(role='assistant', content=verdict)
        return httpx.Response(200, json=dict(id='fixture', object='chat.completion', created=1,
            model='fixture-model', choices=[choice], usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2)))

    sdk = AsyncOpenAI(api_key='fixture-token', base_url='https://fixture.invalid/v1', max_retries=0,
                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    adapter = JiuwenSwarmFlashAdapter()
    model = adapter._create_model(get_config())
    assert model.model_config.model_name == 'fixture-model'
    assert model.model_config.max_tokens == expected
    model._client._create_async_openai_client = lambda **kwargs: sdk
    try:
        async for _ in model.stream([{'role': 'user', 'content': 'main parameter fixture'}]):
            pass
        scope = 'subagent_model_resolver'
        child, error = adapter._resolve_model_for_subagent()
        assert error is None and child.model_config.max_tokens == expected
        await child.invoke([{'role': 'user', 'content': 'subagent parameter fixture'}])
        ras = ReActAgentAdapter(model)
        for role in ('detection', 'recovery'):
            scope = 'ras_'+role
            result = await ras.run(role=role, skill_name='llm-loop-review', query='Return the fixture verdict JSON.')
            assert isinstance(result, dict) and result.get('abnormal') is False
        assert [row['scope'] for row in requests] == ['main', 'subagent_model_resolver', 'ras_detection', 'ras_recovery']
        return requests
    finally:
        await sdk.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--placement', choices=('external', 'embedded'), required=True)
    parser.add_argument('--max-tokens', choices=('native', '0', '1234'), required=True)
    args = parser.parse_args()
    assert sys.platform.startswith('linux') and os.geteuid() == 0
    root, native = args.root.resolve(), Path('/opt/jiuwenswarm')
    root.mkdir()
    work = root/'work'
    work.mkdir()
    runtime = root/'runtime'
    here = Path(__file__).parent
    spec = dict(source_dir=str(native), python_path=str(native/'.venv/bin/python'),
                bootstrap=(here/'bootstrap.py').read_text(), native_audit=(here/'native_audit.py').read_text(),
                native_observation=False, native_process_observation=False,
                model_proxy_url='https://fixture.invalid/v1', proxy_token='fixture-token',
                model='fixture-model', workdir=str(work))
    if args.max_tokens != 'native':
        spec['max_tokens'] = int(args.max_tokens)
    if args.placement == 'external':
        spec['remote_binding'] = dict(base_url='http://127.0.0.1:9')
        spec['remote_sources'] = {name: (here/'remote'/name).read_text()
                                  for name in ('extension.py', 'provider.py', 'identity.py', 'wire.py')}
    subprocess.run([sys.executable, '-I', str(here/'bootstrap.py'), 'stage', str(runtime)],
                   input=json.dumps(spec).encode(), check=True, timeout=30)
    with patch.object(sys, 'argv', [str(here/'bootstrap.py'), 'run', str(runtime)]), \
            patch('os.geteuid', return_value=60000), patch('os.execv') as final_exec:
        runpy.run_path(str(here/'bootstrap.py'), run_name='__main__')
    final_exec.assert_called_once()
    expected = 32768 if args.max_tokens == 'native' else None if args.max_tokens == '0' else 1234
    # Native environment interpolation stays a string until ModelRequestConfig
    # validates it; the explicit YAML integer/null retain their original types.
    raw_expected = str(expected) if args.max_tokens == 'native' else expected
    proof = json.loads((runtime/'home/prepared.json').read_text())
    assert proof['model_generation']['default_model_max_tokens'] == [raw_expected]
    assert proof['model_generation']['max_tokens_selection'] == {
        'native': 'native_default', '0': 'provider_default', '1234': 'explicit'}[args.max_tokens]
    # Complete the AgentServer's dotenv step after intercepting the final exec.
    from jiuwenswarm.dotenv_early import load_dotenv_runtime
    from jiuwenswarm.common.config import clear_config_cache, get_config
    load_dotenv_runtime(dotenv_path=runtime/'home/data/config/.env', override=True)
    clear_config_cache()
    assert get_config()['models']['defaults'][0]['model_config_obj']['max_tokens'] == raw_expected
    assert get_config()['models']['defaults'][0]['model_client_config']['model_name'] == 'fixture-model'
    requests = asyncio.run(native_requests(expected))
    site = next((native/'.venv/lib').glob('python*/site-packages'))
    sources = [native/'jiuwenswarm/resources/config.yaml',
               native/'jiuwenswarm/server/runtime/agent_adapter/interface_deep.py',
               site/'openjiuwen/core/foundation/llm/model_clients/base_model_client.py',
               site/'openjiuwen/core/foundation/llm/schema/config.py',
               site/'openjiuwen/harness/agent_ras/agents/react_adapter.py']
    result = dict(status='PASS_NATIVE_BOOTSTRAP_AND_HTTP_TOKEN_SELECTION', placement=args.placement,
        selection=args.max_tokens, prepared_model_generation=proof['model_generation'], requests=requests,
        real_upstream_calls=0, source_sha256={str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources},
        scope='Actual bootstrap stage/config; UID gate and final exec mocked. Native main streaming model, subagent model resolver, and RAS detection/recovery ReAct agents use real SDK serialization through in-process MockTransport. Not a live task-tool or cloud run.')
    (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
