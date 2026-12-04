"""Pinned ECS SDK; loopback/MockTransport only, never a model service."""
import asyncio
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk

import native_model_observation_test as native

extension = native.extension
_integration_fixtures = []


class BytesStream(httpx.AsyncByteStream):
    def __init__(self, actions, *, clock=None, close_error=None):
        self.actions = iter(actions)
        self.clock, self.close_error = clock, close_error
        self.closed = 0
        self.tasks = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        self.tasks.append(asyncio.current_task())
        if self.clock:
            self.clock.now += 7
        value = next(self.actions, None)
        if value is None:
            raise StopAsyncIteration
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, asyncio.Event):
            await value.wait()
            return b"released"
        return value

    async def aclose(self):
        self.tasks.append(asyncio.current_task())
        self.closed += 1
        if self.clock:
            self.clock.now += 11
        if self.close_error:
            raise self.close_error


class HTTPObservationTests(unittest.IsolatedAsyncioTestCase):
    model = native.ModelObservationTests.model
    observations = native.ModelObservationTests.observations

    def setUp(self):
        native.ModelObservationTests.setUp(self)
        self.fixture_names = {}

    def fixture(self, name, span, data, *, source="finished_sdk_span"):
        if not os.environ.get("ARIES_MODEL_HTTP_INTEGRATION_FIXTURES"):
            return
        _integration_fixtures.append(dict(name=name, source=source,
            observation=json.loads(json.dumps(data)),
            sdk_span=dict(trace_id=f"{span.context.trace_id:032x}", span_id=f"{span.context.span_id:016x}",
                parent_span_id=f"{span.parent.span_id:016x}" if span.parent else None,
                start_unix_ns=span.start_time, end_unix_ns=span.end_time)))

    def name_latest(self, name):
        self.fixture_names[self.observations()[-1][0].context.span_id] = name

    def tearDown(self):
        try:
            for index, (span, data) in enumerate(self.observations()):
                if "http" in data:
                    name = self.fixture_names.get(span.context.span_id, self._testMethodName + "/" + str(index + 1))
                    self.fixture(name, span, data)
            destination = os.environ.get("ARIES_MODEL_HTTP_INTEGRATION_FIXTURES")
            if destination:
                Path(destination).write_text(json.dumps(dict(schema_version=1, fixtures=_integration_fixtures), indent=2) + "\n")
        finally:
            native.ModelObservationTests.tearDown(self)

    def client(self, transport=None, **kwargs):
        http = httpx.AsyncClient(transport=transport, **kwargs)
        sdk = AsyncOpenAI(api_key="offline-fixture", base_url="http://127.0.0.1:9/v1", http_client=http, max_retries=0)
        extension._install_http_client(sdk)
        extension._install_http_client(sdk)
        self.addAsyncCleanup(sdk.close)
        return sdk

    def source(self, sdk, *, url="http://127.0.0.1:9/data", trace=None, headers=None):
        async def produce(**kwargs):
            request = httpx.Request("GET", url, headers=headers, extensions={"trace": trace} if trace else {})
            response = await sdk._send_request(request, stream=True)
            try:
                async for body in response.aiter_raw():
                    yield AssistantMessageChunk(content=body.decode())
            finally:
                await response.aclose()
        return produce

    def http(self, index=-1):
        data = self.observations()[index][1]
        self.assertEqual(data["http"]["observation_errors"], [])
        for row in data["http"]["requests"]:
            self.assertRegex(row["request_id"], r"^[0-9a-f]{32}$")
            self.assertNotEqual(row["request_id"], "0" * 32)
            self.assertEqual(row["body"]["calls"], sum(row["body"][key] for key in ("yielded", "exhausted", "failed", "cancelled")))
            self.assertEqual(row["close"]["calls"], sum(row["close"][key] for key in ("returned", "failed", "cancelled")))
        return data, data["http"]["requests"]

    async def test_direct_await_counts_exclude_consumer_gap_and_preserve_shared_client(self):
        clock, headers, traces = native.Clock(), [], []
        body = BytesStream([b"one", b"two"], clock=clock)

        async def transport(request):
            headers.append((request.headers[extension.HEADER], request.headers[extension.HTTP_HEADER]))
            callback = request.extensions["trace"]
            await callback("http11.receive_response_headers.started", {"headers": "PRIVATE_HEADER"})
            clock.now += 13
            await callback("http11.receive_response_headers.complete", {"return_value": "PRIVATE_BODY"})
            return httpx.Response(200, stream=body)

        async def old_trace(event, info):
            traces.append(event)

        sdk = self.client(httpx.MockTransport(transport))
        task = asyncio.current_task()
        with patch.object(extension, "time", clock):
            stream = self.model(self.source(sdk, trace=old_trace)).stream("private prompt")
            self.assertEqual((await anext(stream)).content, "one")
            clock.now += 100
            self.assertEqual((await anext(stream)).content, "two")
            clock.now += 200
            with self.assertRaises(StopAsyncIteration):
                await anext(stream)
        data, rows = self.http()
        row = rows[0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(row["response_headers_offset_ns"] - row["start_offset_ns"], 13)
        self.assertEqual(row["send_end_offset_ns"], row["response_headers_offset_ns"])
        self.assertEqual(row["body"], dict(calls=3, yielded=2, exhausted=1, failed=0, cancelled=0, duration_ns=21, bytes=6))
        self.assertEqual(row["close"], dict(calls=1, returned=1, failed=0, cancelled=0, duration_ns=11))
        self.assertEqual(data["consumer_pull_gap"]["duration_ns"], 300)
        self.assertEqual(row["end_offset_ns"] - row["start_offset_ns"], 345)
        self.assertEqual(row["outcome"], "exhausted")
        self.assertEqual(headers, [(data["identity"]["llm_call_id"], row["request_id"])])
        self.assertEqual(traces, [entry["event"] for entry in row["transport_events"]])
        self.assertTrue(all(item is task for item in body.tasks))
        self.assertEqual(body.closed, 1)
        self.assertFalse(sdk.is_closed())
        self.assertEqual(sdk._client.event_hooks["request"].count(extension._http_request_hook), 1)
        self.assertNotIn("PRIVATE_", json.dumps(data))

    async def test_real_httpcore_headers_body_and_slow_consumer_boundaries(self):
        received = []
        async def serve(reader, writer):
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                received.append(request)
                await asyncio.sleep(0.025)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\nConnection: close\r\n\r\n")
                await writer.drain()
                await asyncio.sleep(0.025)
                writer.write(b"onetwo")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        sdk = self.client(trust_env=False)
        stream = self.model(self.source(sdk, url=f"http://127.0.0.1:{port}/safe")).stream("fixture")
        self.assertEqual((await anext(stream)).content, "onetwo")
        await asyncio.sleep(0.05)
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        data, rows = self.http()
        row = rows[0]
        self.assertGreaterEqual(row["response_headers_offset_ns"] - row["start_offset_ns"], 20_000_000)
        self.assertGreaterEqual(row["body"]["duration_ns"], 20_000_000)
        self.assertGreaterEqual(data["consumer_pull_gap"]["duration_ns"], 45_000_000)
        events = {item["event"]: item["offset_ns"] for item in row["transport_events"]}
        self.assertIn("connection.connect_tcp.complete", events)
        self.assertIn("http11.receive_response_headers.complete", events)
        # The official receive_response_body trace spans yield; our await counter does not.
        elapsed = events["http11.receive_response_body.complete"] - events["http11.receive_response_body.started"]
        self.assertGreaterEqual(elapsed - row["body"]["duration_ns"], 40_000_000)
        self.assertIn(row["request_id"].encode(), received[0])
        self.name_latest("loopback_httpcore_delayed_headers_body_slow_consumer")

    async def test_sdk_status_retry_and_redirect_have_fresh_ids_and_one_old_callback(self):
        seen, traces = [], []
        async def retry_transport(request):
            seen.append(request.headers[extension.HTTP_HEADER])
            if len(seen) == 1:
                return httpx.Response(500, stream=BytesStream([b'{"error":{"message":"fixture"}}']))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=BytesStream([
                b'data: {"id":"fixture","object":"chat.completion.chunk","created":1,"model":"fixture","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n',
                b'data: [DONE]\n\n']))
        sdk = self.client(httpx.MockTransport(retry_transport))
        sdk.max_retries = 1
        async def source(**kwargs):
            response = await sdk.chat.completions.create(model="fixture", messages=[], stream=True)
            async for chunk in response:
                yield AssistantMessageChunk(content=chunk.choices[0].delta.content or "")
        with patch.object(sdk, "_calculate_retry_timeout", return_value=0):
            self.assertEqual([chunk.content async for chunk in self.model(source).stream("fixture")], ["ok"])
        _, rows = self.http()
        self.assertEqual([row["http_status"] for row in rows], [500, 200])
        self.assertEqual(len(set(seen)), 2)
        self.assertEqual([row["request_id"] for row in rows], seen)
        self.assertTrue(all(row["terminal_observed"] for row in rows))
        self.name_latest("sdk_status_retry")

        attempts = []
        async def retry_connection(request):
            attempts.append(request.headers[extension.HTTP_HEADER])
            if len(attempts) == 1:
                raise httpx.ConnectError("private connection detail", request=request)
            return await retry_transport(request)
        sdk = self.client(httpx.MockTransport(retry_connection))
        sdk.max_retries = 1
        with patch.object(sdk, "_calculate_retry_timeout", return_value=0):
            self.assertEqual([chunk.content async for chunk in self.model(source).stream("fixture")], ["ok"])
        _, rows = self.http()
        self.assertEqual([row["send_outcome"] for row in rows], ["failed", "succeeded"])
        self.assertNotIn("response_headers_offset_ns", rows[0])
        self.assertEqual(len(set(attempts)), 2)
        self.assertEqual([row["request_id"] for row in rows], attempts)
        self.name_latest("sdk_connection_retry")

        async def redirect_transport(request):
            seen.append(request.headers[extension.HTTP_HEADER])
            await request.extensions["trace"]("http11.send_request_headers.started", {})
            if request.url.path == "/data":
                return httpx.Response(302, headers={"location": "/final"}, stream=BytesStream([b"redirect"]))
            return httpx.Response(200, stream=BytesStream([b"final"]))
        async def old(event, info):
            traces.append(event)
        sdk = self.client(httpx.MockTransport(redirect_transport), follow_redirects=True)
        self.assertEqual([c.content async for c in self.model(self.source(sdk, trace=old)).stream("fixture")], ["final"])
        _, rows = self.http()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row["request_id"] for row in rows}), 2)
        self.assertEqual([len(row["transport_events"]) for row in rows], [1, 1])
        self.assertEqual(len(traces), 2)
        self.assertNotIn("send_end_offset_ns", rows[0])
        self.assertEqual(rows[1]["send_outcome"], "succeeded")
        self.name_latest("httpx_redirect")

    async def test_parallel_shared_sdk_keeps_request_and_native_identity_separate(self):
        headers = []
        async def transport(request):
            headers.append((request.headers[extension.HEADER], request.headers[extension.HTTP_HEADER]))
            await asyncio.sleep(0)
            return httpx.Response(200, stream=BytesStream([b"ok"]))
        sdk = self.client(httpx.MockTransport(transport))
        model = self.model(self.source(sdk))
        async def consume():
            return [c.content async for c in model.stream("fixture")]
        self.assertEqual(await asyncio.gather(consume(), consume()), [["ok"], ["ok"]])
        rows = [data for _, data in self.observations()]
        self.assertEqual(len(rows), 2)
        self.assertEqual({(data["identity"]["llm_call_id"], data["http"]["requests"][0]["request_id"]) for data in rows}, set(headers))
        self.assertEqual(len({pair[0] for pair in headers}), 2)
        self.assertEqual(len({pair[1] for pair in headers}), 2)
        self.assertIsNone(extension._http_send.get())

    async def test_send_body_and_close_exceptions_preserve_original_objects(self):
        for stage in ("send", "body", "close", "old_trace"):
            failure = RuntimeError("PRIVATE_FAILURE_" + stage)
            body = BytesStream([failure] if stage == "body" else [b"ok"], close_error=failure if stage == "close" else None)
            async def transport(request):
                if stage == "send":
                    raise failure
                if stage == "old_trace":
                    await request.extensions["trace"]("http11.send_request_headers.started", {})
                return httpx.Response(200, stream=body)
            async def old(event, info):
                raise failure
            sdk = self.client(httpx.MockTransport(transport))
            with self.assertRaises(RuntimeError) as caught:
                _ = [c async for c in self.model(self.source(sdk, trace=old if stage == "old_trace" else None)).stream("fixture")]
            self.assertIs(caught.exception, failure)
            data, rows = self.http()
            row = rows[0]
            self.assertTrue(row["terminal_observed"])
            if stage in ("send", "old_trace"):
                self.assertEqual(row["send_outcome"], "failed")
                self.assertNotIn("response_headers_offset_ns", row)
                self.assertEqual(row["body"]["calls"], 0)
            elif stage == "body":
                self.assertEqual(row["body"]["failed"], 1)
                self.assertEqual(row["outcome"], "error")
            else:
                self.assertEqual(row["close"]["failed"], 1)
                self.assertEqual(row["outcome"], "exhausted")
            self.assertNotIn("PRIVATE_FAILURE", json.dumps(data))
            self.name_latest(stage + "_exception")

    async def test_cancel_send_body_close_and_unclosed_early_break_are_truthful(self):
        for stage in ("send", "body", "close"):
            entered, blocked = asyncio.Event(), asyncio.Event()
            class BlockingStream(BytesStream):
                async def __anext__(self):
                    if stage == "body":
                        entered.set()
                        await blocked.wait()
                    return await super().__anext__()
                async def aclose(self):
                    if stage == "close":
                        entered.set()
                        await blocked.wait()
                    return await super().aclose()
            async def transport(request):
                if stage == "send":
                    entered.set()
                    await blocked.wait()
                return httpx.Response(200, stream=BlockingStream([]))
            sdk = self.client(httpx.MockTransport(transport))
            stream = self.model(self.source(sdk)).stream("fixture")
            task = asyncio.create_task(anext(stream))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            _, rows = self.http()
            row = rows[0]
            if stage == "send":
                self.assertEqual(row["send_outcome"], "cancelled")
            else:
                self.assertEqual(row[stage]["cancelled"], 1)
            self.assertEqual(row["outcome"], "exhausted" if stage == "close" else "cancelled")
            self.name_latest(stage + "_cancelled")
        sdk = self.client(httpx.MockTransport(lambda request: httpx.Response(200, stream=BytesStream([b"one", b"two"]))))
        stream = self.model(self.source(sdk)).stream("fixture")
        await anext(stream)
        self.tracker.flush_all_spans()
        _, rows = self.http()
        self.assertFalse(rows[0]["terminal_observed"])
        self.assertNotIn("end_offset_ns", rows[0])
        self.name_latest("early_break_forced_sdk_close")
        await stream.aclose()

    async def test_unknown_event_no_payload_and_existing_identity_conflict_not_overwritten(self):
        seen = []
        async def transport(request):
            seen.append(request.headers.get(extension.HTTP_HEADER))
            if "trace" in request.extensions:
                await request.extensions["trace"]("PRIVATE_URL_EVENT", {"payload": "PRIVATE_BODY"})
            return httpx.Response(200, stream=BytesStream([b"ok"]))
        sdk = self.client(httpx.MockTransport(transport))
        _ = [c async for c in self.model(self.source(sdk)).stream("fixture")]
        data = self.observations()[-1][1]
        self.assertEqual(data["completeness"], "complete")
        self.assertEqual(data["http"]["observation_errors"], ["unsupported_transport_event"])
        self.assertNotIn("PRIVATE_", json.dumps(data))
        _ = [c async for c in self.model(self.source(sdk, headers={extension.HTTP_HEADER: "untouched"})).stream("fixture")]
        data = self.observations()[-1][1]
        self.assertEqual(seen[-1], "untouched")
        self.assertEqual(data["http"]["requests"], [])
        self.assertEqual(set(data["http"]["observation_errors"]), {"request_identity_conflict", "send_without_request"})

    async def test_eof_pending_close_keeps_partial_and_nonstream_send_has_real_last_endpoint(self):
        entered, release = asyncio.Event(), asyncio.Event()
        class ClosingStream(BytesStream):
            async def aclose(self):
                entered.set()
                await release.wait()
                return await super().aclose()
        sdk = self.client(httpx.MockTransport(lambda request: httpx.Response(200, stream=ClosingStream([]))))
        stream = self.model(self.source(sdk)).stream("fixture")
        task = asyncio.create_task(anext(stream))
        await entered.wait()
        exported = json.loads(stream.span.attributes[extension.ATTRIBUTE])
        row = exported["http"]["requests"][0]
        self.assertEqual(row["body"]["exhausted"], 1)
        self.assertEqual(row["close"]["calls"], 1)
        self.assertEqual(row["close"]["returned"], 0)
        self.assertFalse(row["terminal_observed"])
        self.assertNotIn("outcome", row)
        self.assertNotIn("end_offset_ns", row)
        self.fixture("eof_pending_close", stream.span, exported, source="live_attribute")
        release.set()
        with self.assertRaises(StopAsyncIteration):
            await task
        _, rows = self.http()
        self.assertTrue(rows[0]["terminal_observed"])
        self.assertEqual(rows[0]["outcome"], "exhausted")
        self.assertEqual(rows[0]["close"]["returned"], 1)
        self.name_latest("eof_then_close_returned")

        sdk = self.client(httpx.MockTransport(lambda request: httpx.Response(200, stream=BytesStream([b"ok"]))))
        async def nonstream(**kwargs):
            response = await sdk._send_request(httpx.Request("GET", "http://127.0.0.1:9/"), stream=False)
            yield AssistantMessageChunk(content=response.text)
        self.assertEqual([c.content async for c in self.model(nonstream).stream("fixture")], ["ok"])
        _, rows = self.http()
        self.assertEqual(rows[0]["end_offset_ns"], rows[0]["send_end_offset_ns"])
        self.assertEqual(rows[0]["outcome"], "exhausted")
        self.name_latest("nonstream_send_after_body_close")

    async def test_no_observation_or_lost_current_identity_does_not_inject_ids(self):
        seen = []
        async def transport(request):
            seen.append((request.headers.get(extension.HEADER), request.headers.get(extension.HTTP_HEADER)))
            return httpx.Response(200, stream=BytesStream([b"ok"]))
        sdk = self.client(httpx.MockTransport(transport))
        response = await sdk._send_request(httpx.Request("GET", "http://127.0.0.1:9/"), stream=True)
        await response.aclose()
        self.assertEqual(seen, [(None, None)])
        async def source(**kwargs):
            current = extension._current.get()
            current.capture_identity()
            with patch.object(extension, "_native_identity", return_value=None):
                response = await sdk._send_request(httpx.Request("GET", "http://127.0.0.1:9/"), stream=True)
                await response.aclose()
            yield AssistantMessageChunk(content="ok")
        _ = [c async for c in self.model(source).stream("fixture")]
        self.assertEqual(seen[-1], (None, None))
        data = self.observations()[-1][1]
        self.assertEqual(data["http"]["requests"], [])
        self.assertIn("request_identity_conflict", data["http"]["observation_errors"])

    async def test_real_native_factory_is_idempotent_without_changing_client_ownership(self):
        from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
        original = OpenAIModelClient._create_async_openai_client
        extension._install_http_factory()
        self.assertIs(OpenAIModelClient._create_async_openai_client, original)
        with patch("openjiuwen.core.foundation.llm.model_clients.openai_model_client.UrlUtils.get_global_proxy_url", return_value=None):
            model = native.Model(native.ModelClientConfig(client_provider="OpenAI", api_key="fixture", api_base="http://127.0.0.1:9/v1"), native.ModelRequestConfig(model="fixture"))
            first = model._client._create_async_openai_client()
            second = model._client._create_async_openai_client()
        self.addAsyncCleanup(first.close)
        self.assertIs(first, second)
        self.assertTrue(first._aries_http_observation)
        self.assertEqual(first._client.event_hooks["request"].count(extension._http_request_hook), 1)
        self.assertFalse(first.is_closed())

    async def test_safe_sdk_fixture_export(self):
        destination = os.environ.get("ARIES_MODEL_HTTP_FIXTURE_OUTPUT")
        sdk = self.client(httpx.MockTransport(lambda request: httpx.Response(200, stream=BytesStream([b"safe"])) ))
        _ = [c async for c in self.model(self.source(sdk)).stream("safe")]
        data, _ = self.http()
        if destination:
            Path(destination).write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    assert os.environ.get("ARIES_JIUWEN_NATIVE_FIXTURE") == "1", "run only in the pinned ECS fixture"
    unittest.main()
