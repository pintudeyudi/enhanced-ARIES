"""Pinned ECS SDK/core; actual JSON requests against loopback or MockTransport."""
import asyncio
import inspect
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage

import native_model_observation_test as native
from native_model_http_observation_test import BytesStream

extension = native.extension
fixtures = []


class InvokeObservationTests(unittest.IsolatedAsyncioTestCase):
    setUp = native.ModelObservationTests.setUp
    model = native.ModelObservationTests.model
    header = native.ModelObservationTests.header

    def observations(self):
        return [(span, json.loads(span.attributes[extension.ATTRIBUTE]))
                for span in self.exporter.get_finished_spans()
                if span.name == "aries.model.invoke_observation"]

    def tearDown(self):
        destination = os.environ.get("ARIES_MODEL_INVOKE_FIXTURES")
        if destination:
            for span, data in self.observations():
                fixtures.append(dict(test=self._testMethodName, observation=data,
                    native_span_id=f"{span.context.span_id:016x}"))
            Path(destination).write_text(json.dumps(fixtures, indent=2) + "\n")
        native.ModelObservationTests.tearDown(self)

    async def test_real_sdk_json_retry_and_parallel_calls_have_exact_http_ids(self):
        seen = []
        task_ids = {}
        attempts = {}
        response = dict(id="offline", object="chat.completion", created=1,
            model="fixture", choices=[dict(index=0, finish_reason="stop",
                message=dict(role="assistant", content="PRIVATE_RESULT"))])

        async def transport(request):
            body = json.loads(request.content)
            self.assertFalse(body["stream"])
            call, http_id = request.headers[extension.HEADER], request.headers[extension.HTTP_HEADER]
            seen.append((call, http_id))
            task_ids.setdefault(call, set()).add(asyncio.current_task())
            attempts[call] = attempts.get(call, 0) + 1
            await asyncio.sleep(0)
            if attempts[call] == 1:
                return httpx.Response(500, stream=BytesStream([b'{"error":{"message":"retry fixture"}}']))
            return httpx.Response(200, headers={"content-type": "application/json"},
                                  stream=BytesStream([json.dumps(response).encode()]))

        sdk = AsyncOpenAI(api_key="offline", base_url="http://127.0.0.1:9/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport)), max_retries=1)
        extension._install_http_client(sdk)
        self.addAsyncCleanup(sdk.close)
        model = Model(ModelClientConfig(client_provider="OpenAI", api_key="offline",
            api_base="http://127.0.0.1:9/v1"), ModelRequestConfig(model="fixture"))
        self.assertTrue(inspect.iscoroutinefunction(Model.invoke))
        installed = Model.invoke
        self.assertTrue(extension.install(self.registry))
        self.assertIs(installed, Model.invoke)
        with patch.object(OpenAIModelClient, "_create_async_openai_client", return_value=sdk), \
             patch.object(OpenAIModelClient, "_use_shared_client", return_value=True), \
             patch.object(sdk, "_calculate_retry_timeout", return_value=0):
            results = await asyncio.gather(model.invoke("PRIVATE_PROMPT_1"), model.invoke("PRIVATE_PROMPT_2"))
        self.assertEqual([r.content for r in results], ["PRIVATE_RESULT", "PRIVATE_RESULT"])
        rows = self.observations()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(set(c for c, _ in seen)), 2)
        self.assertEqual(len(set(h for _, h in seen)), 4)
        llms = {f"{s.context.span_id:016x}": s for s in self.exporter.get_finished_spans() if s.name == "llm.call"}
        for _, data in rows:
            self.assertEqual((data["schema_version"], data["method"], data["outcome"], data["completeness"]),
                             (2, "invoke", "returned", "complete"))
            self.assertNotIn("pull", data)
            self.assertNotIn("consumer_pull_gap", data)
            self.assertNotIn("PRIVATE_", json.dumps(data))
            call = data["identity"]["llm_call_id"]
            self.assertEqual(len(task_ids[call]), 1)
            llm = llms[data["identity"]["native_span_id"]]
            self.assertFalse(llm.attributes["gen_ai.request.stream"])
            self.assertEqual(data["http"]["observation_errors"], [])
            requests = data["http"]["requests"]
            self.assertEqual([r["http_status"] for r in requests], [500, 200])
            self.assertEqual([r["request_id"] for r in requests], [h for c, h in seen if c == call])
            self.assertTrue(all(r["terminal_observed"] and r["send_outcome"] == "succeeded" for r in requests))
            self.assertTrue(all(data["start_offset_ns"] <= r["start_offset_ns"] <= r["end_offset_ns"] <= data["end_offset_ns"] for r in requests))
        self.assertIsNone(extension._current.get())
        self.assertFalse(sdk.is_closed())

    async def test_return_error_cancellation_and_disabled_install_preserve_semantics(self):
        task, headers = asyncio.current_task(), []
        value = AssistantMessage(content="unchanged")

        async def invoke(**kwargs):
            self.assertIs(asyncio.current_task(), task)
            headers.append(await self.header())
            return value

        async def source(**kwargs):
            yield

        self.assertIs(await self.model(source, invoke=invoke).invoke("fixture"), value)
        data = self.observations()[-1][1]
        self.assertEqual(headers[0][extension.HEADER], data["identity"]["llm_call_id"])
        failure = RuntimeError("PRIVATE_EXCEPTION")

        async def failed(**kwargs):
            await self.header()
            raise failure

        with self.assertRaises(RuntimeError) as caught:
            await self.model(source, invoke=failed).invoke("fixture")
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.observations()[-1][1]["outcome"], "error")
        entered = asyncio.Event()

        async def blocked(**kwargs):
            await self.header()
            entered.set()
            await asyncio.Event().wait()

        running = asyncio.create_task(self.model(source, invoke=blocked).invoke("fixture"))
        await entered.wait()
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running
        self.assertEqual(self.observations()[-1][1]["outcome"], "cancelled")
        self.assertIsNone(extension._current.get())
        with patch.object(extension, "_new_span", side_effect=RuntimeError("observer failure")):
            with self.assertRaises(RuntimeError) as caught:
                await self.model(source, invoke=failed).invoke("fixture")
        self.assertIs(caught.exception, failure)
        Model.invoke = self.original_invoke
        self.assertFalse(extension.install(self.registry, enabled=False))
        self.assertIs(Model.invoke, self.original_invoke)

    async def test_json_httpcore_waits_for_complete_body(self):
        response = json.dumps(dict(id="fixture", object="chat.completion", created=1,
            model="fixture", choices=[dict(index=0, finish_reason="stop",
                message=dict(role="assistant", content="json complete"))])).encode()
        headers = []

        async def serve(reader, writer):
            try:
                headers.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " +
                             str(len(response)).encode() + b"\r\nConnection: close\r\n\r\n")
                await writer.drain()
                writer.write(response[:20])
                await writer.drain()
                await asyncio.sleep(0.04)
                writer.write(response[20:])
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        address = "http://127.0.0.1:" + str(server.sockets[0].getsockname()[1]) + "/v1"
        sdk = AsyncOpenAI(api_key="offline", base_url=address,
                         http_client=httpx.AsyncClient(trust_env=False), max_retries=0)
        extension._install_http_client(sdk)
        self.addAsyncCleanup(sdk.close)
        model = Model(ModelClientConfig(client_provider="OpenAI", api_key="offline", api_base=address),
                      ModelRequestConfig(model="fixture"))
        with patch.object(OpenAIModelClient, "_create_async_openai_client", return_value=sdk), \
             patch.object(OpenAIModelClient, "_use_shared_client", return_value=True):
            self.assertEqual((await model.invoke("fixture")).content, "json complete")
        data = self.observations()[0][1]
        request = data["http"]["requests"][0]
        self.assertGreaterEqual(request["body"]["duration_ns"], 30_000_000)
        self.assertGreater(request["send_end_offset_ns"], request["response_headers_offset_ns"])
        self.assertEqual(request["body"]["bytes"], len(response))
        self.assertIn("http11.receive_response_body.complete", [e["event"] for e in request["transport_events"]])
        self.assertIn(request["request_id"].encode(), headers[0])
        self.assertEqual(data["outcome"], "returned")


if __name__ == "__main__":
    unittest.main()
