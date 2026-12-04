"""Pinned Model.stream and Model.invoke lifecycle observation; no payloads."""
import asyncio
from contextvars import ContextVar
from functools import wraps
import json
import re
import time
import uuid

import httpx

ATTRIBUTE = "aries.model.observation"
HEADER = "X-Aries-Native-LLM-Call-ID"
HTTP_HEADER = "X-Aries-Model-HTTP-Request-ID"
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}\Z")
_current = ContextVar("aries_model_observation", default=None)
_http_send = ContextVar("aries_model_http_send", default=None)
_clock = None
_HTTP_EXTENSION = "aries.model.http"
_TRANSPORT_EVENTS = {
    prefix + "." + operation + "." + result
    for prefix, operations in (
        ("connection", ("connect_tcp", "connect_unix_socket", "start_tls", "retry")),
        ("proxy", ("start_tls",)),
        ("http11", ("send_request_headers", "send_request_body", "receive_response_headers",
                    "receive_response_body", "response_closed")),
        ("http2", ("send_connection_init", "send_request_headers", "send_request_body",
                   "receive_response_headers", "receive_response_body", "response_closed",
                   "receive_remote_settings")))
    for operation in operations for result in ("started", "complete", "failed")
}


def _http_error(observation, name):
    if observation is not None and observation.data is not None:
        data = observation.data.setdefault("http", dict(schema_version=1, requests=[], observation_errors=[]))
        if name not in data["observation_errors"]:
            data["observation_errors"].append(name)
        observation._publish()


class _HTTPRequest:
    def __init__(self, observation):
        self.observation = observation
        self.terminal_outcome = None
        self.data = dict(request_id=uuid.uuid4().hex, start_offset_ns=self.offset(),
                         transport_events=[], terminal_observed=False,
                         body=dict(calls=0, yielded=0, exhausted=0, failed=0, cancelled=0, duration_ns=0, bytes=0),
                         close=dict(calls=0, returned=0, failed=0, cancelled=0, duration_ns=0))

    def offset(self):
        return time.monotonic_ns() - self.observation.data["clock"]["origin_monotonic_ns"]

    def finish(self, outcome):
        # EOF is a body fact, even when a later close fails. The endpoint includes that close.
        if self.terminal_outcome in (None, "consumer_closed"):
            self.terminal_outcome = outcome
        self.data.update(terminal_observed=True, outcome=self.terminal_outcome, end_offset_ns=self.offset())
        self.observation._publish()


class _HTTPBodyIterator:
    def __init__(self, iterator, request):
        self.iterator, self.request = iterator, request

    def __aiter__(self):
        return self

    async def __anext__(self):
        stats = self.request.data["body"]
        stats["calls"] += 1
        started = time.monotonic_ns()
        outcome = None
        try:
            result = await self.iterator.__anext__()
        except StopAsyncIteration:
            finished = time.monotonic_ns()
            stats["exhausted"] += 1
            outcome = "exhausted"
            raise
        except asyncio.CancelledError:
            finished = time.monotonic_ns()
            stats["cancelled"] += 1
            outcome = "cancelled"
            raise
        except BaseException:
            finished = time.monotonic_ns()
            stats["failed"] += 1
            outcome = "error"
            raise
        else:
            finished = time.monotonic_ns()
            stats["yielded"] += 1
            stats["bytes"] += len(result)
            return result
        finally:
            stats["duration_ns"] += finished - started
            if outcome is not None:
                self.request.finish(outcome)


class _HTTPBodyStream(httpx.AsyncByteStream):
    def __init__(self, stream, request):
        self.stream, self.request = stream, request

    def __aiter__(self):
        return _HTTPBodyIterator(self.stream.__aiter__(), self.request)

    async def aclose(self):
        stats = self.request.data["close"]
        stats["calls"] += 1
        self.request.data["terminal_observed"] = False
        self.request.data.pop("end_offset_ns", None)
        self.request.data.pop("outcome", None)
        self.request.observation._publish()
        started = time.monotonic_ns()
        outcome = "consumer_closed"
        try:
            result = await self.stream.aclose()
        except asyncio.CancelledError:
            finished = time.monotonic_ns()
            stats["cancelled"] += 1
            outcome = "cancelled"
            raise
        except BaseException:
            finished = time.monotonic_ns()
            stats["failed"] += 1
            outcome = "error"
            raise
        else:
            finished = time.monotonic_ns()
            stats["returned"] += 1
            return result
        finally:
            stats["duration_ns"] += finished - started
            self.request.finish(outcome)


class _SSEEvents:
    def __init__(self, iterator, request):
        self.iterator, self.request = iterator, request

    def __aiter__(self):
        return self

    async def __anext__(self):
        event = await self.iterator.__anext__()
        # Observe the SDK's own stopping rule, without draining or parsing bodies.
        if event.data.startswith("[DONE]"):
            try:
                self.request.data["sse"]["done_offset_ns"] = self.request.offset()
                self.request.observation._publish()
            except Exception:
                _http_error(self.request.observation, "sdk_stream_hook_failed")
        return event


def _observe_sse(stream):
    from openai import AsyncStream
    if not isinstance(stream, AsyncStream) or getattr(stream, "_aries_sse_observation", False):
        return
    recorded = stream.response.request.extensions.get(_HTTP_EXTENSION)
    if not isinstance(recorded, _HTTPRequest):
        return
    original = stream._iter_events
    recorded.data["sse"] = {}
    stream._iter_events = lambda: _SSEEvents(original(), recorded)
    stream._aries_sse_observation = True
    recorded.observation._publish()


async def _http_request_hook(request):
    state = _http_send.get()
    if state is None:
        return
    state["last"] = None
    observation = state["observation"]
    try:
        observation.capture_identity()
        if observation.data is None or observation.data["identity_status"] != "exact":
            return
        if _native_identity() != observation.data["identity"]:
            _http_error(observation, "request_identity_conflict")
            return
        call = observation.data["identity"]["llm_call_id"]
        previous = request.extensions.get(_HTTP_EXTENSION)
        inherited_id = previous.data["request_id"] if isinstance(previous, _HTTPRequest) else None
        if (request.headers.get(HEADER, call) != call or
                request.headers.get(HTTP_HEADER) not in (None, inherited_id)):
            _http_error(observation, "request_identity_conflict")
            return
        recorded = _HTTPRequest(observation)
        base_trace = request.extensions.get("trace")
        # HTTPX redirects copy extensions: replace our old binding, not the user's callback.
        base_trace = getattr(base_trace, "_aries_http_base_trace", base_trace)

        async def trace(event, info):
            try:
                if event in _TRANSPORT_EVENTS:
                    recorded.data["transport_events"].append(dict(event=event, offset_ns=recorded.offset()))
                else:
                    _http_error(observation, "unsupported_transport_event")
            except Exception:
                _http_error(observation, "transport_hook_failed")
            if base_trace is not None:
                await base_trace(event, info)  # Existing callback failures retain their native meaning.

        trace._aries_http_base_trace = base_trace
        request.headers[HEADER] = call
        request.headers[HTTP_HEADER] = recorded.data["request_id"]
        request.extensions.update({_HTTP_EXTENSION: recorded, "trace": trace})
        state["last"] = recorded
        observation.data.setdefault("http", dict(schema_version=1, requests=[], observation_errors=[]))["requests"].append(recorded.data)
        observation._publish()
    except Exception:
        _http_error(observation, "request_hook_failed")


async def _http_response_hook(response):
    recorded = response.request.extensions.get(_HTTP_EXTENSION)
    state = _http_send.get()
    if not isinstance(recorded, _HTTPRequest) or state is None or state["last"] is not recorded:
        return
    try:
        recorded.data.update(response_headers_offset_ns=recorded.offset(), http_status=response.status_code)
        response.stream = _HTTPBodyStream(response.stream, recorded)
        recorded.observation._publish()
    except Exception:
        _http_error(recorded.observation, "response_hook_failed")


def _install_http_client(client):
    if getattr(client, "_aries_http_observation", False):
        return
    transport_client = client._client
    if not isinstance(transport_client, httpx.AsyncClient):
        raise TypeError("unsupported model HTTP client")
    if not getattr(transport_client, "_aries_http_observation", False):
        transport_client.event_hooks["request"].append(_http_request_hook)
        transport_client.event_hooks["response"].append(_http_response_hook)
        transport_client._aries_http_observation = True
    original = client._send_request
    original_response = client._process_response

    @wraps(original_response)
    async def process_response(*args, **kwargs):
        result = await original_response(*args, **kwargs)
        try:
            _observe_sse(result)
        except Exception:
            _http_error(_current.get(), "sdk_stream_hook_failed")
        return result

    @wraps(original)
    async def send(request, *, stream, **kwargs):
        observation = _current.get()
        if observation is None or observation.data is None:
            return await original(request, stream=stream, **kwargs)
        observation.capture_identity()
        if observation.data["identity_status"] != "exact":
            return await original(request, stream=stream, **kwargs)
        observation.data.setdefault("http", dict(schema_version=1, requests=[], observation_errors=[]))
        state = dict(observation=observation, last=None)
        token = _http_send.set(state)
        outcome = "succeeded"
        try:
            return await original(request, stream=stream, **kwargs)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except BaseException:
            outcome = "failed"
            raise
        finally:
            _http_send.reset(token)
            recorded = state["last"]
            if recorded is None:
                _http_error(observation, "send_without_request")
            else:
                recorded.data.update(send_end_offset_ns=recorded.offset(), send_outcome=outcome)
                if outcome != "succeeded":
                    recorded.finish("cancelled" if outcome == "cancelled" else "error")
                else:
                    if recorded.data["terminal_observed"]:
                        recorded.data["end_offset_ns"] = recorded.data["send_end_offset_ns"]
                    recorded.observation._publish()

    client._send_request = send
    client._process_response = process_response
    client._aries_http_observation = True


def _install_http_factory():
    from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient

    original = OpenAIModelClient._create_async_openai_client
    if getattr(original, "_aries_http_observation", False):
        return

    @wraps(original)
    def create(self, *args, **kwargs):
        client = original(self, *args, **kwargs)
        try:
            _install_http_client(client)
        except Exception:
            _http_error(_current.get(), "client_install_failed")
        return client

    create._aries_http_observation = True
    OpenAIModelClient._create_async_openai_client = create


def _new_span(method="stream"):
    from opentelemetry import context, trace
    from openjiuwen.extensions.observability.setup import get_tracer
    from openjiuwen.extensions.observability.span_context import get_bound_root_span, get_current_agent_span

    parent = get_current_agent_span()
    if parent is None or not parent.is_recording():
        parent = get_bound_root_span()
    if parent is None or not parent.is_recording():
        return None
    # Explicit parent, never install this observer as the current OTel span.
    return get_tracer("aries.jiuwen.model").start_span(
        "aries.model." + method + "_observation",
        context=trace.set_span_in_context(parent, context.get_current()),
        attributes={"gen_ai.operation.name": "aries_model_" + method + "_observation"})


def _native_identity():
    from openjiuwen.core.foundation.llm.call_scope import get_current_llm_call_id
    from openjiuwen.extensions.observability.span_context import get_current_llm_span

    call = get_current_llm_call_id()
    span = get_current_llm_span()
    if not call or span is None:
        return None
    if not isinstance(call, str) or not _ID.fullmatch(call):
        raise ValueError("invalid identity")
    context = span.get_span_context()
    if not context.is_valid or (span.attributes or {}).get("gen_ai.request.id") != call:
        raise ValueError("conflicting identity")
    return {"native_trace_id": f"{context.trace_id:032x}",
            "native_span_id": f"{context.span_id:016x}", "llm_call_id": call}


class _ObservedStream:
    method = "stream"

    def __init__(self, iterator):
        self.iterator = iterator
        self.span = self.data = None
        self.started = self.terminal = self.busy = False
        self.yielded_at = None
        self.pull = dict(calls=0, yielded=0, exhausted=0, failed=0, cancelled=0, closed=0, duration_ns=0)
        self.gaps = dict(count=0, duration_ns=0)
        self.close = dict(calls=0, returned=0, failed=0, cancelled=0, duration_ns=0)

    def __aiter__(self):
        return self

    def _error(self, name):
        if self.data is not None and name not in self.data["observation_errors"]:
            self.data["observation_errors"].append(name)

    def _publish(self):
        try:
            if self.span is not None and self.span.is_recording() and self.data is not None:
                self.span.set_attribute(ATTRIBUTE, json.dumps(self.data, separators=(",", ":")))
        except Exception:
            self._error("attribute_write_failed")

    def _begin(self):
        global _clock
        self.started = True
        try:
            self.span = _new_span(self.method)
            if self.span is None or not self.span.is_recording():
                return
            if _clock is None:
                before = time.monotonic_ns()
                unix = time.time_ns()
                after = time.monotonic_ns()
                emitter = uuid.uuid4().hex
                _clock = dict(emitter_id=emitter, clock_domain="jiuwen-model/" + emitter,
                              origin_monotonic_ns=(before + after) // 2, origin_unix_ns=unix,
                              anchor_before_monotonic_ns=before, anchor_after_monotonic_ns=after)
            self.data = dict(schema_version=1, clock=_clock,
                             start_offset_ns=time.monotonic_ns() - _clock["origin_monotonic_ns"],
                             terminal_observed=False, completeness="incomplete",
                             identity_status="unavailable", observation_errors=[])
            if self.method == "invoke":
                self.data.update(schema_version=2, method="invoke")
            self._publish()
        except Exception:
            self._error("observation_start_failed")

    def capture_identity(self):
        if self.data is None:
            return
        try:
            identity = _native_identity()
            if identity is None:
                return
            previous = self.data.get("identity")
            if previous is not None and previous != identity:
                self.data["identity_status"] = "conflict"
                self._error("native_identity_conflict")
                self._publish()
            elif previous is None:
                self.data.update(identity=identity, identity_status="exact")
                self._publish()
        except Exception:
            self.data["identity_status"] = "conflict"
            self._error("native_identity_invalid")

    def _finish(self, outcome, finished=None):
        self.terminal = True
        try:
            if self.data is not None:
                pending = self.yielded_at is not None
                self.data.update(terminal_observed=True,
                    end_offset_ns=(time.monotonic_ns() if finished is None else finished) - self.data["clock"]["origin_monotonic_ns"],
                    outcome=outcome, completeness="partial" if pending or self.data["observation_errors"] or
                    self.data["identity_status"] != "exact" else "complete")
                if self.method == "stream":
                    self.data.update(pull=dict(self.pull), consumer_pull_gap=dict(self.gaps),
                                     close=dict(self.close), pending_consumer_yield=pending)
                self._publish()
            if self.span is not None and self.span.is_recording():
                from opentelemetry.trace import Status, StatusCode
                self.span.set_status(Status(StatusCode.ERROR if outcome in ("error", "cancelled") else StatusCode.OK))
        except Exception:
            pass  # Audit/typed evidence expose missing observation; preserve the original result.
        finally:
            if self.span is not None:
                try:
                    if self.span.is_recording():
                        self.span.end()
                except Exception:
                    pass

    async def _advance(self, operation, *, closing=False):
        if self.terminal or self.iterator.ag_frame is None or closing and not self.started:
            return await operation
        if self.busy:
            self._error("concurrent_iterator_operation")
            return await operation  # Preserve the native async-generator rejection.
        if not self.started:
            self._begin()
        self.busy = True
        token = _current.set(self)
        entered = time.monotonic_ns()
        stats = self.close if closing else self.pull
        stats["calls"] += 1
        if not closing and self.yielded_at is not None:
            self.gaps["count"] += 1
            self.gaps["duration_ns"] += entered - self.yielded_at
            self.yielded_at = None
        outcome = None
        started = time.monotonic_ns()
        try:
            result = await operation
        except StopAsyncIteration:
            finished = time.monotonic_ns()
            stats["failed" if closing else "exhausted"] += 1
            outcome = "error" if closing else "exhausted"
            raise
        except asyncio.CancelledError:
            finished = time.monotonic_ns()
            stats["cancelled"] += 1
            outcome = "cancelled"
            raise
        except GeneratorExit:
            finished = time.monotonic_ns()
            stats["failed" if closing else "closed"] += 1
            outcome = "consumer_closed"
            raise
        except BaseException:
            finished = time.monotonic_ns()
            stats["failed"] += 1
            outcome = "error"
            raise
        else:
            finished = time.monotonic_ns()
            stats["returned" if closing else "yielded"] += 1
            if closing:
                outcome = "consumer_closed"
            else:
                self.capture_identity()
            return result
        finally:
            stats["duration_ns"] += finished - started
            _current.reset(token)
            self.busy = False
            # Bad asend/athrow/aclose arguments can fail without closing the generator.
            if outcome is not None and self.iterator.ag_frame is None:
                self._finish(outcome)
            elif outcome is None and not closing:
                self.yielded_at = time.monotonic_ns()

    def __anext__(self):
        return self._advance(self.iterator.__anext__())

    def asend(self, *args, **kwargs):
        return self._advance(self.iterator.asend(*args, **kwargs))

    def athrow(self, *args, **kwargs):
        return self._advance(self.iterator.athrow(*args, **kwargs))

    def aclose(self, *args, **kwargs):
        return self._advance(self.iterator.aclose(*args, **kwargs), closing=True)


class _ObservedInvoke(_ObservedStream):
    method = "invoke"

    async def call(self, operation):
        self._begin()
        token = _current.set(self)
        outcome = "returned"
        try:
            return await operation
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except BaseException:
            outcome = "error"
            raise
        finally:
            finished = time.monotonic_ns()
            _current.reset(token)
            self._finish(outcome, finished)


async def before_model_http(context):
    observation = _current.get()
    if observation is None:
        return
    try:
        observation.capture_identity()
        if observation.data is None or observation.data["identity_status"] != "exact":
            return
        call = observation.data["identity"]["llm_call_id"]
        existing = [value for key, value in context.headers.items() if key.lower() == HEADER.lower()]
        if any(value != call for value in existing):
            observation._error("header_identity_conflict")
        elif not existing:
            context.headers[HEADER] = call
    except Exception:
        observation._error("header_hook_failed")


def install(registry, *, enabled=True):
    """Install only for L1/L2; repeated calls preserve one wrapper and one hook."""
    if not enabled:
        return False
    try:
        from openjiuwen.core.foundation.llm.model import Model
        from jiuwenswarm.extensions.hook_event import AgentServerHookEvents

        _install_http_factory()

        original = Model.stream
        hook = getattr(original, "_aries_model_observation_hook", None)
        wrapped = original
        if hook is None:
            @wraps(original)
            def wrapped(self, *args, **kwargs):
                return _ObservedStream(original(self, *args, **kwargs))
            hook = before_model_http
            wrapped._aries_model_observation_hook = hook
        if getattr(registry, "_aries_model_observation_hook", None) is not hook:
            registry.register(AgentServerHookEvents.BEFORE_MODEL_HTTP, hook)
            registry._aries_model_observation_hook = hook
        Model.stream = wrapped
        invoke = Model.invoke
        if not getattr(invoke, "_aries_model_observation_hook", None):
            @wraps(invoke)
            async def invoke_observed(self, *args, **kwargs):
                return await _ObservedInvoke(None).call(invoke(self, *args, **kwargs))
            invoke_observed._aries_model_observation_hook = hook
            Model.invoke = invoke_observed
        return True
    except Exception:
        return False
