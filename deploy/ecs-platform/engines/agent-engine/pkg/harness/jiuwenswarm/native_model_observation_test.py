"""ECS pinned Jiuwen image only; real SDK/core, deterministic in-process producers."""
import asyncio
import importlib.util
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.callback.events import LLMCallEvents
from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability import span_context
from jiuwenswarm.extensions.registry import ExtensionRegistry
from jiuwenswarm.extensions.hook_event import AgentServerHookEvents

spec = importlib.util.spec_from_file_location("native_model_candidate", Path(__file__).with_name("native_model_observation.py"))
extension = importlib.util.module_from_spec(spec)
spec.loader.exec_module(extension)


class Registry:
    def __init__(self):
        self.hooks = []

    def register(self, event, hook):
        self.hooks.append(hook)


class Clock:
    now = 1000

    def monotonic_ns(self):
        return self.now

    def time_ns(self):
        return 1_000_000


class ModelObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.original_stream = Model.stream
        self.original_invoke = Model.invoke
        self.provider = TracerProvider(shutdown_on_exit=False)
        self.tracker = span_context.ActiveSpanTracker()
        self.exporter = InMemorySpanExporter()
        self.provider.add_span_processor(self.tracker)
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        span_context.set_active_span_tracker(self.tracker)
        self.tracer = self.provider.get_tracer("model-phase-fixture")
        self.root = self.tracer.start_span("fixture-root", attributes={
            "openjiuwen.trace.root": True, "openjiuwen.session.id": "session", "openjiuwen.request.id": "request"})
        span_context.set_root_span(self.root)
        span_context.set_current_agent_span(self.root)
        self.framework = AsyncCallbackFramework()
        handler = OtelCallbackHandler(ObservabilityConfig(backend="otlp"), tracer=self.tracer)
        for event, fn in ((LLMCallEvents.LLM_INVOKE_INPUT, handler.on_llm_invoke_input),
                          (LLMCallEvents.LLM_INVOKE_OUTPUT, handler.on_llm_invoke_output),
                          (LLMCallEvents.LLM_INPUT, handler.on_llm_input),
                          (LLMCallEvents.LLM_OUTPUT, handler.on_llm_output),
                          (LLMCallEvents.LLM_STREAM_INPUT, handler.on_llm_stream_input),
                          (LLMCallEvents.LLM_STREAM_OUTPUT, handler.on_llm_stream_output),
                          (LLMCallEvents.LLM_STREAM_COMPLETED, handler.on_llm_stream_completed),
                          (LLMCallEvents.LLM_CALL_ERROR, handler.on_llm_call_error)):
            self.framework.register_sync(event, fn)
        self.patches = [patch.object(Runner, "callback_framework", self.framework),
                        patch("openjiuwen.extensions.observability.setup.get_tracer", return_value=self.tracer)]
        for item in self.patches:
            item.start()
        self.registry = Registry()
        extension._clock = None
        self.assertTrue(extension.install(self.registry))

    def tearDown(self):
        Model.stream = self.original_stream
        Model.invoke = self.original_invoke
        self.tracker.flush_all_spans()
        self.root.end()
        self.provider.shutdown()
        span_context.set_current_agent_span(None)
        span_context.clear_root_span()
        span_context.set_active_span_tracker(None)
        for item in reversed(self.patches):
            item.stop()

    def model(self, source, invoke=None):
        with patch("openjiuwen.core.foundation.llm.model.create_model_client", return_value=SimpleNamespace(stream=source, invoke=invoke)):
            return Model(ModelClientConfig(client_provider="OpenAI", api_key="offline-fixture",
                                          api_base="http://127.0.0.1:9/v1"),
                         ModelRequestConfig(model="offline-fixture"))

    async def header(self):
        context = SimpleNamespace(headers={}, extra_body={})
        await self.registry.hooks[0](context)
        return context.headers

    def observations(self):
        return [(span, json.loads(span.attributes[extension.ATTRIBUTE])) for span in self.exporter.get_finished_spans()
                if span.name == "aries.model.stream_observation"]

    async def test_real_model_same_task_exact_identity_and_disjoint_direct_times(self):
        clock = Clock()
        task = asyncio.current_task()
        headers = []

        async def source(**kwargs):
            self.assertIs(asyncio.current_task(), task)
            headers.append(await self.header())
            for text in ("PRIVATE_CONTENT_ONE", "PRIVATE_CONTENT_TWO"):
                clock.now += 7
                yield AssistantMessageChunk(content=text)
            clock.now += 11  # The final exhausted pull is real producer work.

        model = self.model(source)
        with patch.object(extension, "time", clock):
            stream = model.stream("PRIVATE_PROMPT")
            self.assertEqual((await anext(stream)).content, "PRIVATE_CONTENT_ONE")
            clock.now += 30
            self.assertEqual((await anext(stream)).content, "PRIVATE_CONTENT_TWO")
            clock.now += 40
            with self.assertRaises(StopAsyncIteration):
                await anext(stream)
        observed, data = self.observations()[0]
        llm = next(s for s in self.exporter.get_finished_spans() if s.name == "llm.call")
        self.assertEqual(observed.parent.span_id, self.root.context.span_id)
        self.assertEqual(llm.parent.span_id, self.root.context.span_id)
        self.assertLessEqual(llm.end_time, observed.end_time)
        self.assertEqual(data["identity"], dict(native_trace_id=f"{llm.context.trace_id:032x}",
                         native_span_id=f"{llm.context.span_id:016x}", llm_call_id=llm.attributes["gen_ai.request.id"]))
        self.assertEqual(headers[0][extension.HEADER], data["identity"]["llm_call_id"])
        self.assertEqual(data["pull"], dict(calls=3, yielded=2, exhausted=1, failed=0, cancelled=0, closed=0, duration_ns=25))
        self.assertEqual(data["consumer_pull_gap"], dict(count=2, duration_ns=70))
        self.assertEqual(data["completeness"], "complete")
        self.assertEqual(data["outcome"], "exhausted")
        self.assertNotIn("PRIVATE_", json.dumps(dict(observed.attributes)))
        self.assertIsNone(extension._current.get())

    async def test_asend_athrow_aclose_preserve_values_and_control_exceptions(self):
        closed = []
        marker = object()
        failure = ValueError("private exception must not be observed")

        async def source():
            try:
                sent = yield marker
                self.assertIs(sent, marker)
                try:
                    yield sent
                except ValueError as error:
                    self.assertIs(error, failure)
                    yield marker
            finally:
                closed.append(asyncio.current_task())

        stream = extension._ObservedStream(source())
        self.assertIs(await anext(stream), marker)
        self.assertIs(await stream.asend(marker), marker)
        self.assertIs(await stream.athrow(failure), marker)
        self.assertIsNone(await stream.aclose())
        self.assertEqual(closed, [asyncio.current_task()])
        data = self.observations()[0][1]
        self.assertEqual(data["pull"]["yielded"], 3)
        self.assertEqual(data["consumer_pull_gap"]["count"], 2)
        self.assertEqual(data["close"]["returned"], 1)
        self.assertTrue(data["pending_consumer_yield"])
        self.assertEqual(data["completeness"], "partial")
        self.assertNotIn("private exception", json.dumps(data))

    async def test_invalid_control_arguments_do_not_end_live_iterator(self):
        async def source():
            yield 1
            yield 2
        stream = extension._ObservedStream(source())
        self.assertEqual(await anext(stream), 1)
        with self.assertRaises(TypeError):
            stream.asend()
        with self.assertRaises(TypeError):
            stream.aclose("invalid")
        self.assertFalse(stream.terminal)
        self.assertEqual(await anext(stream), 2)
        with self.assertRaises(GeneratorExit):
            await stream.athrow(GeneratorExit)
        self.assertEqual(self.observations()[0][1]["pull"]["closed"], 1)

    async def test_unstarted_close_and_early_break_keep_missing_terminal(self):
        async def source():
            yield 1
        unstarted = extension._ObservedStream(source())
        await unstarted.aclose()
        with self.assertRaises(StopAsyncIteration):
            await anext(unstarted)
        self.assertFalse(unstarted.started)
        stream = extension._ObservedStream(source())
        async for _ in stream:
            break
        self.assertEqual(self.observations(), [])
        self.tracker.flush_all_spans()
        span, data = self.observations()[0]
        self.assertTrue(span.attributes[span_context.OJ_SPAN_FORCED_CLOSE])
        self.assertFalse(data["terminal_observed"])
        self.assertNotIn("pull", data)
        self.assertNotIn("end_offset_ns", data)
        await stream.aclose()

    async def test_cancelled_pull_is_not_success_and_observer_failure_preserves_error(self):
        entered = asyncio.Event()
        closed = []

        async def source():
            try:
                entered.set()
                await asyncio.Event().wait()
                yield 1
            finally:
                closed.append(True)

        stream = extension._ObservedStream(source())
        task = asyncio.create_task(anext(stream))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(closed, [True])
        data = self.observations()[0][1]
        self.assertEqual(data["outcome"], "cancelled")
        self.assertEqual(data["pull"]["cancelled"], 1)
        self.assertEqual(data["pull"]["exhausted"], 0)
        failure = RuntimeError("PRIVATE_EXCEPTION")

        async def failed():
            raise failure
            yield

        with patch.object(extension, "_new_span", side_effect=RuntimeError("observer unavailable")):
            with self.assertRaises(RuntimeError) as caught:
                await anext(extension._ObservedStream(failed()))
        self.assertIs(caught.exception, failure)

    async def test_parallel_real_calls_keep_separate_native_ids(self):
        headers = []

        async def source(**kwargs):
            headers.append(await self.header())
            await asyncio.sleep(0)
            yield AssistantMessageChunk(content="parallel fixture")

        model = self.model(source)

        async def consume():
            return [chunk.content async for chunk in model.stream("parallel")]

        self.assertEqual(await asyncio.gather(consume(), consume()), [["parallel fixture"], ["parallel fixture"]])
        rows = [data for _, data in self.observations()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({r["identity"]["llm_call_id"] for r in rows}), 2)
        self.assertEqual({r["identity"]["llm_call_id"] for r in rows}, {h[extension.HEADER] for h in headers})
        self.assertTrue(all(r["completeness"] == "complete" for r in rows))

    async def test_empty_and_failed_native_calls_keep_terminal_pull(self):
        failure = RuntimeError("PRIVATE_FAILURE")

        async def empty(**kwargs):
            await self.header()
            if False:
                yield

        async def failed(**kwargs):
            await self.header()
            raise failure
            yield

        self.assertEqual([chunk async for chunk in self.model(empty).stream("fixture")], [])
        data = self.observations()[0][1]
        self.assertEqual(data["pull"]["calls"], 1)
        self.assertEqual(data["pull"]["exhausted"], 1)
        self.assertEqual(data["pull"]["yielded"], 0)
        self.assertEqual(data["identity_status"], "exact")
        with self.assertRaises(RuntimeError) as caught:
            await anext(self.model(failed).stream("fixture"))
        self.assertIs(caught.exception, failure)
        data = self.observations()[-1][1]
        self.assertEqual(data["pull"]["failed"], 1)
        self.assertEqual(data["outcome"], "error")
        self.assertEqual(data["identity_status"], "exact")
        self.assertNotIn("PRIVATE_FAILURE", json.dumps(data))

    async def test_identity_conflict_header_conflict_and_idempotent_l0(self):
        installed = Model.stream
        self.assertFalse(extension.install(self.registry, enabled=False))
        self.assertTrue(extension.install(self.registry))
        self.assertIs(Model.stream, installed)
        self.assertEqual(len(self.registry.hooks), 1)

        async def source(**kwargs):
            context = SimpleNamespace(headers={extension.HEADER.lower(): "unchanged"})
            await self.registry.hooks[0](context)
            self.assertEqual(context.headers, {extension.HEADER.lower(): "unchanged"})
            yield AssistantMessageChunk(content="one")

        model = self.model(source)
        stream = model.stream("fixture")
        await anext(stream)
        identity = dict(stream.data["identity"], llm_call_id="different")
        with patch.object(extension, "_native_identity", return_value=identity):
            stream.capture_identity()
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        data = self.observations()[0][1]
        self.assertEqual(data["identity_status"], "conflict")
        self.assertEqual(data["completeness"], "partial")
        self.assertEqual(set(data["observation_errors"]), {"native_identity_conflict", "header_identity_conflict"})

    async def test_actual_registry_l0_and_same_iterator_reentry(self):
        Model.stream = self.original_stream
        registry = ExtensionRegistry(self.framework, {}, logging.getLogger("fixture"))
        self.assertFalse(extension.install(registry, enabled=False))
        self.assertIs(Model.stream, self.original_stream)
        self.assertTrue(extension.install(registry))
        self.assertTrue(extension.install(registry))
        entered, release = asyncio.Event(), asyncio.Event()

        async def source(**kwargs):
            context = SimpleNamespace(headers={})
            await registry.trigger(AgentServerHookEvents.BEFORE_MODEL_HTTP, context)
            self.assertIn(extension.HEADER, context.headers)
            from jiuwenswarm.llm_sse_patch import _trigger_before_model_http
            request = {}
            with patch.object(ExtensionRegistry, "_instance", registry):
                await _trigger_before_model_http(SimpleNamespace(), request)
            self.assertEqual(request["custom_headers"], context.headers)
            self.assertNotIn("extra_body", request)
            entered.set()
            await release.wait()
            yield AssistantMessageChunk(content="fixture")

        stream = self.model(source).stream("fixture")
        task = asyncio.create_task(anext(stream))
        await entered.wait()
        with self.assertRaises(RuntimeError):
            await anext(stream)
        self.assertFalse(stream.terminal)
        release.set()
        await task
        # Continue on the original producer task's context only in ordinary use;
        # this deliberately invalid concurrent consumer remains marked partial.
        await stream.aclose()
        data = self.observations()[0][1]
        self.assertIn("concurrent_iterator_operation", data["observation_errors"])
        self.assertEqual(data["completeness"], "partial")

    async def test_sdk_export_fixtures(self):
        destination = os.environ.get("ARIES_MODEL_FIXTURE_OUTPUT")
        rows = []
        for mode in ("exhausted", "error", "cancelled", "early_break"):
            entered = asyncio.Event()
            failure = RuntimeError("safe fixture failure")

            async def source(**kwargs):
                await self.header()
                entered.set()
                if mode == "cancelled":
                    await asyncio.Event().wait()
                if mode == "error":
                    raise failure
                yield AssistantMessageChunk(content="safe fixture")

            stream = self.model(source).stream("safe fixture")
            if mode == "cancelled":
                task = asyncio.create_task(anext(stream))
                await entered.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            elif mode == "exhausted":
                self.assertEqual(len([chunk async for chunk in stream]), 1)
            elif mode == "error":
                with self.assertRaises(RuntimeError) as caught:
                    await anext(stream)
                self.assertIs(caught.exception, failure)
            else:
                async for _ in stream:
                    break
                self.tracker.flush_all_spans()
            # Native cancellation/early-break may rely on native forced-close.
            self.tracker.flush_all_spans()
            identity = stream.data["identity"]
            spans = [span for span in self.exporter.get_finished_spans()
                     if span.context.span_id == stream.span.context.span_id or
                     f"{span.context.span_id:016x}" == identity["native_span_id"]]
            self.assertEqual(len(spans), 2)
            data = json.loads(next(span for span in spans if span.name ==
                                   "aries.model.stream_observation").attributes[extension.ATTRIBUTE])
            self.assertEqual(data["terminal_observed"], mode != "early_break")
            rows.append(dict(case=mode, spans=[json.loads(span.to_json()) for span in spans]))
            await stream.aclose()
        if destination:
            Path(destination).write_text(json.dumps(dict(schema_version=1, cases=rows), indent=2) + "\n")


if __name__ == "__main__":
    assert os.environ.get("ARIES_JIUWEN_NATIVE_FIXTURE") == "1", "run only in the pinned ECS native fixture"
    unittest.main()
