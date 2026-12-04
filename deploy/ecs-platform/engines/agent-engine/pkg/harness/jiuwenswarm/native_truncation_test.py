"""Pinned native ReAct truncation recovery through the actual streaming SDK."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


@unittest.skipUnless(os.getenv("ARIES_JIUWEN_NATIVE_FIXTURE") == "1", "requires pinned native image on ECS")
class NativeTruncationTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, variant):
        import httpx
        from openai import AsyncOpenAI
        from openjiuwen.core.foundation.llm.model import Model
        from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
        from openjiuwen.core.single_agent.agents.react_agent import ReActAgent, ReActAgentConfig
        from openjiuwen.core.single_agent.schema.agent_card import AgentCard
        from openjiuwen.harness.rails.llm_stability_rail import LLMStabilityRail
        from jiuwenswarm.agents.harness.common.rails.stream_event_rail import JiuSwarmStreamEventRail

        requests, frames = [], []
        async def respond(request):
            body = json.loads(request.content)
            requests.append(body)
            self.assertTrue(body["stream"])
            finish = "length" if len(requests) == 1 else "stop"
            delta = {"role": "assistant", "content": "partial text", "reasoning_content": "reasoning"}
            if variant == "reasoning-only":
                delta["content"] = ""
            if variant in ("partial-tool", "complete-tool", "fallback-tool"):
                arguments = {"partial-tool": '{"path":"unfinished',
                             "complete-tool": '{"path":"file","call_goal":"goal"}',
                             "fallback-tool": '{"path":"file"} {"content":"unfinished'}[variant]
                delta["tool_calls"] = [{"index": 0, "id": "call_native_1", "type": "function",
                                        "function": {"name": "read_file", "arguments": arguments}}]
            if finish == "stop":
                delta = {"role": "assistant", "content": "complete answer"}
            chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": "fixture-model",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                     "usage": {"prompt_tokens": 2, "completion_tokens": 123, "total_tokens": 125}}
            payload = "data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n"
            frames.append(payload)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=payload)

        sdk = AsyncOpenAI(api_key="fixture-key", base_url="https://fixture.invalid/v1", max_retries=0,
                          http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        model = Model(ModelClientConfig(client_provider="OpenAI", api_key="fixture-key", api_base="https://fixture.invalid/v1"),
                      ModelRequestConfig(model="fixture-model"))
        model._client._create_async_openai_client = lambda **kwargs: sdk
        agent = ReActAgent(card=AgentCard(name="native-truncation-fixture"))
        agent.configure(ReActAgentConfig(model_name="fixture-model", max_iterations=3))
        await agent.register_rail(LLMStabilityRail())
        await agent.register_rail(JiuSwarmStreamEventRail())
        messages = []
        context = MagicMock()
        async def add(message, **kwargs):
            messages.extend(message if isinstance(message, list) else [message])
        def pop(size):
            selected = messages[-size:]
            del messages[-size:]
            return selected
        context.add_messages = add
        context.pop_messages = pop
        context.get_messages = lambda: list(messages)
        context.get_context_window = AsyncMock(return_value=context)
        context.get_tools.return_value = []
        context.session_id.return_value = "fixture-session"
        engine = MagicMock()
        engine.save_contexts = AsyncMock()
        engine.create_context = AsyncMock(return_value=context)
        agent.context_engine = engine
        session = MagicMock()
        session.get_state.return_value = None
        session.get_session_id.return_value = "fixture-session"
        session.write_stream = AsyncMock()
        try:
            with patch.object(agent, "_get_llm", return_value=model):
                result = await agent.invoke({"query": "fixture task"}, session=session, _streaming=True)
            self.assertEqual(result["result_type"], "answer")
            self.assertEqual(result["finish_reason"], "stop")
            self.assertEqual(result["output"], "complete answer")
            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[1].get("max_tokens"), 123)
            self.assertTrue(any(m["role"] == "user" and "[TRUNCATION_NOTICE]" in m["content"]
                                for m in requests[1]["messages"]))
            return {"variant": variant, "requests": requests, "frames": frames, "result": result}
        finally:
            await sdk.close()

    async def test_real_native_stream_and_truncation_continuation(self):
        results = []
        for variant in ("text", "reasoning-only", "partial-tool", "complete-tool", "fallback-tool"):
            with self.subTest(variant=variant):
                results.append(await self.exercise(variant))
        destination = os.getenv("ARIES_TRUNCATION_FIXTURE_OUTPUT")
        if destination:
            Path(destination).write_text(json.dumps({"status": "PASS", "cases": results}, indent=2) + "\n")


if __name__ == "__main__":
    unittest.main()
