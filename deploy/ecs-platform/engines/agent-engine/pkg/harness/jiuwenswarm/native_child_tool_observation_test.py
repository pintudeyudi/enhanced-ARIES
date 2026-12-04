"""Pinned ECS native TaskTool/ReAct/AbilityManager test; in-process model only."""
import argparse
import asyncio
from contextvars import Context
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys


async def run(root):
    import httpx
    from openai import AsyncOpenAI
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from native_audit_test import workspace
    workspace(root)
    from jiuwenswarm.agents.harness.agent_observability import sync_agent_observability
    from openjiuwen.extensions.observability import setup, span_context
    from openjiuwen.harness.observability import install_subagent_observability_hook
    from openjiuwen.harness.observability.run_span import open_agent_run_span, close_agent_run_span
    from openjiuwen.harness.observability.rail import AgentObservabilityRail
    from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
    from openjiuwen.core.foundation.tool import Tool, ToolCard
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard
    from openjiuwen.core.session.agent import Session
    from openjiuwen.harness import create_deep_agent
    from openjiuwen.harness.schema.config import SubAgentConfig
    from openjiuwen.harness.tools.subagent.task_tool import create_task_tool, TaskTool
    from jiuwenswarm.server.runtime.debug_trace.task_tool_patch import apply_task_tool_debug_patch

    spec = importlib.util.spec_from_file_location('audit_candidate', Path(__file__).with_name('native_audit.py'))
    audit_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit_module)
    audit = audit_module.AuditProcessor(root/'ledger', dict(schema_version=1, run_id='child-tools', task_id='native'))
    sync_agent_observability()
    setup.init_observability(setup.get_config(), additional_span_processors=(audit,))
    audit.state['registered_before_provider'] = True
    audit.state['attached'] = True
    memory = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(memory))
    # AgentServer applies this native timeout/debug wrapper before extensions.
    apply_task_tool_debug_patch()
    install_subagent_observability_hook()
    requests, executions = [], []
    blocked = asyncio.Event()

    class EchoTool(Tool):
        def __init__(self):
            super().__init__(ToolCard(id='fixture_echo', name='fixture_echo', description='Offline echo fixture',
                                     input_params=dict(type='object', properties={'value': {'type': 'string'}}, required=['value'])))

        async def invoke(self, inputs, **kwargs):
            executions.append(dict(id=kwargs.get('tool_call_id'), value=inputs['value']))
            if inputs['value'].endswith(':cancel'):
                blocked.set()
                await asyncio.Event().wait()
            if inputs['value'].endswith(':error'):
                raise ValueError('fixture tool failure')
            return {'echo': inputs['value']}

        async def stream(self, inputs, **kwargs):
            yield await self.invoke(inputs, **kwargs)

    async def respond(request):
        body = json.loads(request.content)
        assert not body.get('stream'), 'TaskTool child fixture must exercise native JSON invoke'
        label = next(message['content'].split('fixture:')[1].strip()
                     for message in body['messages']
                     if message.get('role') == 'user' and isinstance(message.get('content'), str)
                     and 'fixture:' in message['content'])
        tool_results = [message for message in body['messages'] if message['role'] == 'tool']
        requests.append(dict(label=label, tools=[dict(id=m['tool_call_id'], content=m['content']) for m in tool_results]))
        message = dict(role='assistant', content='fixture complete')
        finish = 'stop'
        if not tool_results:
            count = 5 if label.endswith('five') else 2 if 'parallel' in label else 1
            message['content'] = None
            message['tool_calls'] = [dict(id=f'{label}-{index}', type='function',
                function=dict(name='fixture_echo', arguments=json.dumps({'value': f'{label}:{index}' if count > 1 else label})))
                for index in range(count)]
            finish = 'tool_calls'
        return httpx.Response(200, json=dict(id='fixture-completion', object='chat.completion', created=1,
            model='fixture-model', choices=[dict(index=0, finish_reason=finish, message=message)],
            usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2)))

    sdk = AsyncOpenAI(api_key='offline-fixture', base_url='https://fixture.invalid/v1', max_retries=0,
                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    model = Model(model_client_config=ModelClientConfig(client_provider='OpenAI', api_key='offline-fixture',
                  api_base='https://fixture.invalid/v1'), model_config=ModelRequestConfig(model='fixture-model'))
    model._client._create_async_openai_client = lambda **kwargs: sdk

    def parent(label):
        child_spec = SubAgentConfig(agent_card=AgentCard(id='child-'+label, name='fixture_child'),
            system_prompt='Run the requested offline fixture.', tools=[EchoTool()], model=model,
            enable_read_image_multimodal=False, max_iterations=4)
        return create_deep_agent(model=model, card=AgentCard(id='parent-'+label, name='fixture_parent'),
            subagents=[child_spec], auto_create_workspace=False, enable_read_image_multimodal=False,
            agent_ras=False, enable_llm_retry_rail=False, enable_security_rail=False)

    async def dispatch(label, expect_cancel=False):
        sid = 'session-'+label
        root_span = open_agent_run_span(session_id=sid, request_id='request-'+label, run_id='run-'+label)
        assert root_span is not None
        native_parent = parent(label)
        task = create_task_tool(native_parent, 'fixture_child')[0]
        session = Session(session_id=sid)
        result = None
        error = None
        try:
            call = task.invoke(dict(subagent_type='fixture_child', task_description='fixture:'+label),
                               session=session, tool_call_id='dispatch-'+label)
            if expect_cancel:
                running = asyncio.create_task(call)
                await asyncio.wait_for(blocked.wait(), 20)
                running.cancel()
                try:
                    await running
                except asyncio.CancelledError as exc:
                    error = exc
                else:
                    raise AssertionError('native child cancellation was swallowed')
            else:
                result = await call
                assert result.success and result.data['output'] == 'fixture complete'
            assert audit_module._child_roots.get() == (), 'dispatch root binding leaked'
            child_sid = TaskTool._build_sub_session_id(sid, 'fixture_child', tool_call_id='dispatch-'+label)
            from types import SimpleNamespace
            assert AgentObservabilityRail._root_span_for(SimpleNamespace(session=Session(session_id=child_sid))) is None
            return dict(label=label, trace_id=f'{root_span.get_span_context().trace_id:032x}',
                        result=None if result is None else dict(success=result.success, output=result.data['output']),
                        canceled=error is not None)
        finally:
            close_agent_run_span(root_span, session_id=sid, exception=error)

    def isolated(label, **kwargs):
        # Match independent HTTP requests. Native run roots inherit the current
        # OTel context; reusing this fixture's outer context would nest unrelated
        # runs and let a run's native cascade-close terminate its sibling.
        return asyncio.create_task(dispatch(label, **kwargs), context=Context())

    try:
        baseline = await isolated('baseline-five')
        baseline_tools = [s for s in memory.get_finished_spans() if s.attributes.get('openjiuwen.tool.authoritative')]
        assert not baseline_tools, 'baseline no longer reproduces the pinned child Session gap'
        assert len([e for e in executions if e['id'].startswith('baseline-five-')]) == 5
        assert audit_module.install_child_tool_observation() == 'registered'
        installed = TaskTool._invoke_subagent
        audit_module.install_child_tool_observation()
        assert TaskTool._invoke_subagent is installed, 'duplicate installation'
        candidate = await isolated('candidate-five')
        parallel = await asyncio.gather(isolated('parallel-left'), isolated('parallel-right'))
        assert parallel[0]['trace_id'] != parallel[1]['trace_id']
        failed_tool = await isolated('tool:error')
        canceled = await isolated('tool:cancel', expect_cancel=True)
        spans = memory.get_finished_spans()
        authoritative = [s for s in spans if s.attributes.get('openjiuwen.tool.authoritative')]
        rows = []
        for result in [candidate, *parallel, failed_tool, canceled]:
            label = result['label']
            actual = [s for s in authoritative if str(s.attributes.get('gen_ai.tool.call.id', '')).startswith(label+'-')]
            expected = 5 if label.endswith('five') else 2 if 'parallel' in label else 1
            assert len(actual) == expected, (label, len(actual), expected)
            assert len({s.attributes['gen_ai.tool.call.id'] for s in actual}) == expected
            assert all(f'{s.context.trace_id:032x}' == result['trace_id'] for s in actual), 'cross-run span contamination'
            for span in actual:
                ancestor = next(s for s in spans if s.context.span_id == span.parent.span_id and s.context.trace_id == span.context.trace_id)
                assert ancestor.name.startswith('agent.fixture_child.'), ancestor.name
                while ancestor.parent is not None:
                    ancestor = next(s for s in spans if s.context.span_id == ancestor.parent.span_id and s.context.trace_id == span.context.trace_id)
                assert f'{ancestor.context.trace_id:032x}' == result['trace_id']
                assert span.attributes['gen_ai.tool.call.id'] in {item['id'] for item in executions}
            if label == 'tool:error':
                assert all(s.status.status_code.name == 'ERROR' for s in actual)
            if label == 'tool:cancel':
                assert all(s.status.status_code.name != 'OK' for s in actual), 'cancellation mislabeled success'
            rows.append(dict(result, authoritative_tools=[dict(id=s.attributes['gen_ai.tool.call.id'],
                span_id=f'{s.context.span_id:016x}', parent_span_id=f'{s.parent.span_id:016x}',
                status=s.status.status_code.name, forced_close=bool(s.attributes.get('openjiuwen.span.forced_close')))
                for s in actual]))
        site = next(Path('/opt/jiuwenswarm/.venv/lib').glob('python*/site-packages'))
        sources = [site/'openjiuwen/harness/tools/subagent/task_tool.py', site/'openjiuwen/harness/deep_agent.py',
                   site/'openjiuwen/harness/observability/rail.py', site/'openjiuwen/extensions/observability/span_context.py']
        result = dict(status='PASS_NATIVE_CHILD_TOOL_SPANS', baseline=baseline, candidate=rows,
                      executions=executions, model_requests=requests, real_upstream_calls=0,
                      scope='Native TaskTool.invoke → DeepAgent.create_subagent/invoke → ReAct → AbilityManager; SDK JSON via MockTransport. Parent dispatch supplied by fixture; no cloud task result.',
                      source_sha256={str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(json.dumps(dict(status=result['status'], authoritative_tools=len(authoritative), model_requests=len(requests))))
    finally:
        await sdk.close()
        from jiuwenswarm.agents.harness.agent_observability import shutdown_agent_observability
        shutdown_agent_observability()
        audit.finalize()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    args = parser.parse_args()
    assert sys.platform.startswith('linux'), 'Run only on ECS pinned image'
    args.root.mkdir()
    asyncio.run(run(args.root))
