"""Pinned native Model and OpenAI SSE SDK, with local transports only."""
import asyncio
import json
import os
import unittest

from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
import httpx
import native_model_http_observation_test as native_http


class SSEObservationTests(unittest.IsolatedAsyncioTestCase):
    setUp = native_http.HTTPObservationTests.setUp
    tearDown = native_http.HTTPObservationTests.tearDown
    model = native_http.HTTPObservationTests.model
    observations = native_http.HTTPObservationTests.observations
    client = native_http.HTTPObservationTests.client
    http = native_http.HTTPObservationTests.http
    fixture = native_http.HTTPObservationTests.fixture
    name_latest = native_http.HTTPObservationTests.name_latest

    def source(self, sdk):
        async def produce(**kwargs):
            stream = await sdk.chat.completions.create(model="fixture", messages=[], stream=True)
            async for chunk in stream:
                yield AssistantMessageChunk(content=chunk.choices[0].delta.content or "",
                                            finish_reason=chunk.choices[0].finish_reason)
        return produce

    def chunk(self):
        return b'data: '+json.dumps(dict(id="fixture", object="chat.completion.chunk", created=1,
            model="fixture", choices=[dict(index=0, delta=dict(content="[DONE] inside content"),
                                          finish_reason="stop")])).encode()+b'\n\n'

    async def test_real_httpcore_protocol_done_closes_without_body_eof(self):
        for done in (True, False):
            handlers = []
            async def serve(reader, writer):
                handlers.append(asyncio.current_task())
                try:
                    headers = await reader.readuntil(b"\r\n\r\n")
                    length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                                  if line.lower().startswith(b"content-length:"))
                    await reader.readexactly(length)
                    payload = self.chunk() + (b"data: [DONE]\n\n" if done else b"")
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n" +
                                 f"{len(payload):x}\r\n".encode()+payload+b"\r\n"+(b"" if done else b"0\r\n\r\n"))
                    await writer.drain()
                    await reader.read()  # DONE must close without waiting for a transport EOF.
                finally:
                    writer.close()
                    await writer.wait_closed()
            server = await asyncio.start_server(serve, "127.0.0.1", 0)
            sdk = self.client(trust_env=False)
            sdk.base_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
            try:
                chunks = await asyncio.wait_for(self.consume(sdk), 5)
                self.assertEqual(chunks, ["[DONE] inside content"])
                data, rows = self.http()
                row = rows[0]
                self.assertEqual(data["outcome"], "exhausted")
                self.assertEqual("done_offset_ns" in row["sse"], done)
                self.assertEqual(row["body"]["exhausted"], 0 if done else 1)
                self.assertEqual(row["outcome"], "consumer_closed" if done else "exhausted")
                self.assertEqual(row["close"]["returned"], 1)
                events = [e["event"] for e in row["transport_events"]]
                self.assertEqual("http11.receive_response_body.complete" in events, not done)
                self.assertIn("http11.response_closed.complete", events)
                self.name_latest("sse_done_without_eof" if done else "sse_eof_without_done")
            finally:
                await sdk.close()
                server.close()
                await server.wait_closed()
                await asyncio.gather(*handlers)

    async def consume(self, sdk):
        return [chunk.content async for chunk in self.model(self.source(sdk)).stream("fixture")]

    async def test_done_close_failure_and_cancel_before_done_keep_native_outcomes(self):
        failure = RuntimeError("private close failure")
        body = native_http.BytesStream([self.chunk(), b"data: [DONE]\n\n"], close_error=failure)
        sdk = self.client(httpx.MockTransport(lambda request: httpx.Response(200, stream=body)))
        with self.assertRaises(RuntimeError) as caught:
            await self.consume(sdk)
        self.assertIs(caught.exception, failure)
        data, rows = self.http()
        self.assertEqual(data["outcome"], "error")
        self.assertIn("done_offset_ns", rows[0]["sse"])
        self.assertEqual(rows[0]["close"]["failed"], 1)
        self.name_latest("sse_done_close_failure")

        entered = asyncio.Event()
        class Blocked(native_http.BytesStream):
            async def __anext__(self):
                entered.set()
                await asyncio.Event().wait()
        body = Blocked([])
        sdk = self.client(httpx.MockTransport(lambda request: httpx.Response(200, stream=body)))
        task = asyncio.create_task(self.consume(sdk))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        data, rows = self.http()
        self.assertEqual(data["outcome"], "cancelled")
        self.assertEqual(rows[0]["sse"], {})
        self.assertEqual(rows[0]["body"]["cancelled"], 1)
        self.name_latest("sse_cancel_before_done")


if __name__ == "__main__":
    assert os.environ.get("ARIES_JIUWEN_NATIVE_FIXTURE") == "1", "run only in the pinned ECS fixture"
    unittest.main()
