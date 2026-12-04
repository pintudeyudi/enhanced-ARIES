"""Run on ECS, including the pinned image's real LOCAL operations."""
import asyncio
import inspect
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace

import native_sandbox_operation as observer


async def ordinary(value: str = "unchanged", *, timeout: int = 9) -> str:
    await asyncio.sleep(0)
    return value


async def protocol(events):
    try:
        value = yield "first"
        try:
            yield value
        except ValueError as error:
            yield error
    finally:
        events.append("closed")


async def cancelled(events):
    try:
        await asyncio.sleep(3600)
    finally:
        events.append("cancelled")


class OperationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rows = []
        self.token = observer.set_sink({"run_id": "run", "task_id": "task", "tool_call_id": "tool",
                                       "session_id": "session", "request_id": "request", "invocation_id": "invocation"}, self.rows)

    def tearDown(self):
        observer.reset_sink(self.token)

    async def test_defaults_annotations_return_and_async_generator_protocol_unchanged(self):
        wrapped = observer.instrument(ordinary, "fs", "read_file")
        self.assertEqual(inspect.signature(wrapped), inspect.signature(ordinary))
        self.assertEqual(wrapped.__annotations__, ordinary.__annotations__)
        self.assertIs(wrapped.__defaults__, ordinary.__defaults__)
        self.assertIs(wrapped.__kwdefaults__, ordinary.__kwdefaults__)
        self.assertEqual(await wrapped(), "unchanged")
        self.assertTrue(inspect.iscoroutinefunction(wrapped))
        stream_fn = observer.instrument(protocol, "shell", "execute_cmd_stream")
        self.assertTrue(inspect.isasyncgenfunction(stream_fn))
        events, marker = [], ValueError("original object")
        stream = stream_fn(events)
        self.assertEqual(await stream.__anext__(), "first")
        await asyncio.sleep(0.02)
        self.assertEqual(await stream.asend("second"), "second")
        self.assertIs(await stream.athrow(marker), marker)
        await stream.aclose()
        self.assertEqual(events, ["closed"])
        self.assertEqual(self.rows[-1]["outcome"], "closed")
        self.assertGreaterEqual(self.rows[-1]["end_offset_ns"] - self.rows[-1]["start_offset_ns"], 20_000_000)

    async def test_cancellation_preserves_native_finally(self):
        events = []
        task = asyncio.create_task(observer.instrument(cancelled, "shell", "execute_cmd")(events))
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(events, ["cancelled"])
        self.assertEqual(self.rows[-1]["outcome"], "cancelled")

    async def test_native_tool_parent_and_failed_publish_still_ends_span(self):
        from opentelemetry.trace import SpanContext, TraceFlags
        # Its imported accessor must not capture this test's temporary mock.
        from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler
        parent = mock.Mock()
        parent.get_span_context.return_value = SpanContext(1, 2, False, TraceFlags(1))
        parent.attributes = {"gen_ai.tool.call.id": "tool"}
        span, tracer = mock.Mock(), mock.Mock()
        tracer.start_span.return_value = span
        span.set_attribute.side_effect = RuntimeError("observer sink failed")
        token = observer._sink.set(None)
        try:
            with mock.patch("openjiuwen.core.foundation.tool.base.get_current_tool_call_id", return_value="tool"), \
                 mock.patch("openjiuwen.extensions.observability.span_context.get_current_tool_span", return_value=parent), \
                 mock.patch("openjiuwen.extensions.observability.setup.get_tracer", return_value=tracer):
                with observer.Observation("fs", "read_file") as operation:
                    self.assertEqual(operation.data["identity"]["native_span_id"], "0000000000000002")
                    self.assertEqual(operation.data["identity"]["native_trace_id"], "00000000000000000000000000000001")
            span.end.assert_called_once()
            self.assertIsNotNone(tracer.start_span.call_args.kwargs["context"])
        finally:
            observer._sink.reset(token)

    async def test_real_flash_tool_callback_parent_identity(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from openjiuwen.core.runner import Runner
        from openjiuwen.core.runner.callback.events import ToolCallEvents
        from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
        from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler
        from openjiuwen.extensions.observability.config import ObservabilityConfig
        from openjiuwen.extensions.observability import span_context
        from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperation, SysOperationCard
        from jiuwenswarm.agents.harness.flash.tools.flash_bash_tool import FlashBashTool
        from openjiuwen.harness.observability.rail import AgentObservabilityRail
        provider = TracerProvider(shutdown_on_exit=False)
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("real-tool-fixture")
        root = tracer.start_span("fixture-root", attributes={"openjiuwen.trace.root": True,
                                "openjiuwen.session.id": "session", "openjiuwen.request.id": "request"})
        span_context.set_root_span(root)
        span_context.set_current_agent_span(root)
        framework = AsyncCallbackFramework()
        handler = OtelCallbackHandler(ObservabilityConfig(backend="otlp"), tracer=tracer)
        for event, callback in ((ToolCallEvents.TOOL_CALL_STARTED, handler.on_tool_call_started),
                                (ToolCallEvents.TOOL_CALL_FINISHED, handler.on_tool_call_finished),
                                (ToolCallEvents.TOOL_CALL_ERROR, handler.on_tool_call_error)):
            framework.register_sync(event, callback)
        token = observer._sink.set(None)
        try:
            observer.install()
            with tempfile.TemporaryDirectory() as directory, \
                 mock.patch.object(Runner, "callback_framework", framework), \
                 mock.patch("openjiuwen.extensions.observability.setup.get_tracer", return_value=tracer):
                op = SysOperation(SysOperationCard(id="operation-fixture", mode=OperationMode.LOCAL,
                    work_config=LocalWorkConfig(work_dir=directory, shell_allowlist=None, restrict_to_sandbox=False)))
                tool = FlashBashTool(op, language="en")
                arguments = {"command": "printf real-flash-tool", "workdir": directory}
                context = SimpleNamespace(agent=SimpleNamespace(ability_manager=SimpleNamespace(get=lambda name: tool.card)), extra={}, exception=None,
                    inputs=SimpleNamespace(tool_name=tool.card.name, tool_call=SimpleNamespace(id="fixture-tool-id"), tool_args=arguments))
                rail = AgentObservabilityRail(tracer=tracer)
                await rail.before_tool_call(context)
                result = await tool.invoke(arguments, tool_call_id="fixture-tool-id")
                context.inputs.tool_result = result
                await rail.after_tool_call(context)
                self.assertTrue(result.success, result)
            spans = exporter.get_finished_spans()
            tools = [span for span in spans if span.attributes.get("openjiuwen.tool.authoritative")]
            operations = [span for span in spans if observer.ATTRIBUTE in span.attributes]
            self.assertEqual(len(tools), 1)
            self.assertGreater(len(operations), 0)
            for span in operations:
                data = json.loads(span.attributes[observer.ATTRIBUTE])
                self.assertEqual(data["identity"]["tool_call_id"], "fixture-tool-id")
                self.assertEqual(data["identity"].get("native_span_id"), f"{tools[0].context.span_id:016x}",
                    [(s.name, s.attributes.get("gen_ai.tool.call.id")) for s in spans])
                self.assertEqual(data["identity"]["native_trace_id"], f"{tools[0].context.trace_id:032x}")
                self.assertEqual(span.parent.span_id, tools[0].context.span_id)
                self.assertTrue(data["terminal_observed"])
        finally:
            observer._sink.reset(token)
            root.end()
            provider.shutdown()
            span_context.set_current_agent_span(None)
            span_context.clear_root_span()

    async def test_real_pinned_local_methods_preserve_results_and_shape(self):
        from openjiuwen.core.sys_operation.base import OperationMode
        from openjiuwen.core.sys_operation.config import LocalWorkConfig
        from openjiuwen.core.sys_operation.local.fs_operation import FsOperation
        from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
        originals = [(cls, name, getattr(cls, name)) for kind, cls in (("fs", FsOperation), ("shell", ShellOperation))
                     for name in observer.METHODS[kind]]
        config = LocalWorkConfig(shell_allowlist=None, restrict_to_sandbox=False)
        fs = FsOperation("fs", OperationMode.LOCAL, "test", config)
        shell = ShellOperation("shell", OperationMode.LOCAL, "test", config)
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "content.txt"
            file.write_text("真实工具内容\n", encoding="utf-8")
            before = await fs.read_file(str(file))
            observer.install()
            observer.install()
            for cls, name, native in originals:
                self.assertEqual(inspect.signature(getattr(cls, name)), inspect.signature(native))
                self.assertEqual(inspect.isasyncgenfunction(getattr(cls, name)), inspect.isasyncgenfunction(native))
            after = await fs.read_file(str(file))
            self.assertEqual(before.model_dump(), after.model_dump())
            result = await shell.execute_cmd("printf native-operation", cwd=directory)
            self.assertEqual(result.data.exit_code, 0)
            chunks = [item async for item in shell.execute_cmd_stream("printf native-stream", cwd=directory)]
            self.assertEqual(chunks[-1].data.exit_code, 0)
            self.assertIn("native-stream", "".join(item.data.text or "" for item in chunks))
        self.assertTrue(all(row["terminal_observed"] for row in self.rows))
        self.assertTrue(all(row["identity"]["tool_call_id"] == "tool" for row in self.rows))
        self.assertTrue(any(row["method"] == "execute_cmd_stream" for row in self.rows))


if __name__ == "__main__":
    unittest.main()
