"""Pinned image10 native RAS routing; HTTP is an in-process MockTransport."""
import asyncio
from contextvars import ContextVar
import importlib.util
import json
import logging
import os
from pathlib import Path
import tempfile
import unittest


@unittest.skipUnless(os.getenv("ARIES_JIUWEN_NATIVE_FIXTURE") == "1", "requires pinned native image on ECS")
class NativeAuxiliaryBranchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import httpx
        from openai import AsyncOpenAI
        from jiuwenswarm.extensions.registry import ExtensionRegistry
        from jiuwenswarm.llm_sse_patch import apply_before_model_http_hook_patch
        from openjiuwen.core.foundation.llm.call_scope import get_current_llm_call_id
        from openjiuwen.core.foundation.llm.model import Model
        from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
        from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
        from openjiuwen.harness.agent_ras.agents.ras_agents import RASAgents
        from openjiuwen.harness.agent_ras.detectors.llm_thinking_loop import LlmThinkingLoopDetector, L3_STREAM_CHANNELS
        from openjiuwen.harness.agent_ras.models import Signal, SignalKind
        from openjiuwen.harness.tools.subagent.task_tool import TaskTool

        self.native_id = get_current_llm_call_id
        self.detector_class, self.agents_class = LlmThinkingLoopDetector, RASAgents
        self.signal_class, self.signal_kind = Signal, SignalKind
        self.assertEqual(L3_STREAM_CHANNELS, {"llm_reasoning", "llm_output"})
        self.registry_class = ExtensionRegistry
        self.originals = [(TaskTool, "invoke", TaskTool.invoke),
                          (LlmThinkingLoopDetector, "_run_semantic_eval", LlmThinkingLoopDetector._run_semantic_eval),
                          (RASAgents, "invoke_skill", RASAgents.invoke_skill)]
        self.temp = tempfile.TemporaryDirectory()
        module_path = Path(self.temp.name) / "extension.py"
        module_path.write_bytes(Path(__file__).with_name("model_branches.py").read_bytes())
        module_path.with_name("protocol.txt").write_text("jiuwen-model-branches-v2")
        spec = importlib.util.spec_from_file_location("native_auxiliary_fixture_extension", module_path)
        self.extension = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.extension)
        ExtensionRegistry.reset_instance()
        registry = ExtensionRegistry.create_instance(AsyncCallbackFramework(), {}, logging.getLogger("auxiliary-fixture"))
        await self.extension.register_extensions(registry)
        apply_before_model_http_hook_patch()
        self.requests, self.contexts = [], []
        self.abnormal, self.block = False, False
        self.entered = asyncio.Event()

        async def respond(request):
            body = json.loads(request.content)
            headers = {name: value for name, value in request.headers.items() if name.startswith("x-aries-")}
            self.requests.append({"headers": headers, "stream": body["stream"]})
            self.assertEqual(request.headers["authorization"], "Bearer fixture-key")
            if body["stream"]:
                chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 1,
                         "model": "fixture-model", "choices": [{"index": 0,
                         "delta": {"role": "assistant", "content": self.parent_text}, "finish_reason": "stop"}]}
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      content="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")
            self.entered.set()
            if self.block:
                await asyncio.Event().wait()
            abnormal = self.abnormal and headers["x-aries-auxiliary-role"] == "detection"
            verdict = {"abnormal": abnormal, "primary_fault": "semantic_deadlock" if abnormal else "none",
                       "confidence": 0.9, "rationale": "native routing fixture"}
            return httpx.Response(200, json={"id": "fixture", "object": "chat.completion", "created": 1,
                "model": "fixture-model", "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": json.dumps(verdict)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

        self.sdk = AsyncOpenAI(api_key="fixture-key", base_url="https://fixture.invalid/v1", max_retries=0,
                               http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        self.model = Model(ModelClientConfig(client_provider="OpenAI", api_key="fixture-key", api_base="https://fixture.invalid/v1"),
                           ModelRequestConfig(model="fixture-model"))
        self.model._client._create_async_openai_client = lambda **kwargs: self.sdk
        self.sentinel = ContextVar("native_empty_context_probe", default=None)
        fixture = self

        class Adapter:
            async def run(self, *, role, skill_name, query):
                fixture.contexts.append({"sentinel": fixture.sentinel.get(), "role": role, "skill": skill_name})
                result = await fixture.model.invoke([{"role": "user", "content": query}])
                return json.loads(result.content)

        self.agents = RASAgents(Adapter())

    async def asyncTearDown(self):
        await self.sdk.close()
        for owner, name, original in self.originals:
            setattr(owner, name, original)
        self.registry_class.reset_instance()
        self.temp.cleanup()

    async def exercise(self, *, total, abnormal=False, cancel=False):
        self.abnormal, self.block = abnormal, cancel
        self.entered.clear()
        start = len(self.requests)
        detector = self.detector_class(agents=self.agents)
        # A real streamed delta reaches observe; distinct near-window characters
        # keep this routing fixture out of the independent repetition detector.
        self.parent_text = "".join(chr(0x4e00 + i % 20000) for i in range(total))
        recovery = []

        async def recover(anomaly, chunk_type):
            self.assertEqual(chunk_type, "llm_output")
            # Native monitor also starts a new Reviewer task that inherits Context.
            result = await asyncio.create_task(self.agents.invoke_skill(
                role="recovery", skill_name="llm-loop-review", payload="review fixture", timeout=5))
            recovery.append(result)

        detector.set_async_recovery_handler(recover)
        token = self.extension._branch.set("main/native-task")
        marker = self.sentinel.set("must-not-cross-empty-context")
        try:
            launched = False
            async for chunk in self.model.stream([{"role": "user", "content": "parent fixture"}]):
                if launched:
                    continue
                launched = True
                parent_id = self.native_id()
                self.assertTrue(parent_id)
                self.assertEqual(chunk.content, self.parent_text)
                result = await detector.observe(self.signal_class(
                    kind=self.signal_kind.STREAM_CHUNK, member_name="fixture-member",
                    chunk_type="llm_output", chunk_text=chunk.content))
                self.assertIsNone(result)
                channel = detector._plan_exec["llm_output"]
                self.assertEqual(channel.total_length, total)
                self.assertEqual(len(channel.buffer), 20000)
                tasks = tuple(detector._eval_tasks)
                self.assertEqual(len(tasks), 1)
                if cancel:
                    await asyncio.wait_for(self.entered.wait(), 5)
                    tasks[0].cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await tasks[0]
                else:
                    results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
                    self.assertEqual(results, [None])
                self.assertEqual(self.native_id(), parent_id)
                self.assertIsNone(self.extension._auxiliary.get())
                self.assertEqual(self.sentinel.get(), "must-not-cross-empty-context")
            rows = self.requests[start:]
            self.assertEqual(rows[0]["headers"]["x-aries-native-llm-call-id"], parent_id)
            self.assertNotIn("x-aries-auxiliary-parent-call-id", rows[0]["headers"])
            self.assertEqual(len(rows), 3 if abnormal else 2)
            for row in rows[1:]:
                h = row["headers"]
                self.assertFalse(row["stream"])
                self.assertEqual(h["x-aries-model-branch"], "main/native-task")
                self.assertEqual(h["x-aries-auxiliary-parent-call-id"], parent_id)
                self.assertEqual(h["x-aries-auxiliary-trigger"], f"llm_thinking_loop.llm_output.{total}")
                self.assertNotEqual(h["x-aries-native-llm-call-id"], parent_id)
            self.assertEqual(rows[1]["headers"]["x-aries-auxiliary-role"], "detection")
            self.assertEqual(rows[1]["headers"]["x-aries-auxiliary-skill"], "llm-loop-detection")
            if abnormal:
                self.assertEqual(rows[2]["headers"]["x-aries-auxiliary-role"], "recovery")
                self.assertEqual(rows[2]["headers"]["x-aries-auxiliary-skill"], "llm-loop-review")
                self.assertEqual(len(recovery), 1)
                self.assertFalse(recovery[0]["abnormal"])
            else:
                self.assertFalse(channel.eval_in_flight)
                self.assertEqual(channel.last_evaluated_pos, 20000)
        finally:
            await detector.aclose()
            self.sentinel.reset(marker)
            self.extension._branch.reset(token)
        self.assertTrue(all(item["sentinel"] is None for item in self.contexts))
        self.assertIsNone(self.extension._auxiliary.get())
        self.assertEqual(self.extension._branch.get(), "main")

    async def test_native_stream_detached_detection_and_reviewer(self):
        await self.exercise(total=90001)
        await self.exercise(total=120003, abnormal=True)
        output = os.getenv("ARIES_AUXILIARY_FIXTURE_OUTPUT")
        if output:
            Path(output).write_text(json.dumps({"status": "PASS", "requests": self.requests,
                                               "detached_contexts": self.contexts}, indent=2) + "\n")

    async def test_native_cancellation_preserves_context_and_result(self):
        await self.exercise(total=150007, cancel=True)


if __name__ == "__main__":
    unittest.main()
