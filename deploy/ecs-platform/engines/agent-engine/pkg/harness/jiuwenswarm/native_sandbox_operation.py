"""Observe the pinned LOCAL method body without wrapping its generator protocol.

The measured lifecycle includes native awaits and, for streams, consumer pauses.
It is neither process CPU nor command exit/pipe-drain time.
"""
import ast
import asyncio
from contextvars import ContextVar
from functools import update_wrapper
import inspect
import json
import sys
import textwrap
import time
from types import FunctionType
import uuid

VERSION = "jiuwen-local-operation-v1"
ATTRIBUTE = "aries.sandbox.operation"
METHODS = {"fs": ("read_file", "read_file_stream", "write_file", "upload_file",
                  "upload_file_stream", "download_file", "download_file_stream",
                  "list_files", "list_directories", "search_files"),
           "shell": ("execute_cmd", "execute_cmd_stream", "execute_cmd_background")}
_sink = ContextVar("aries_sandbox_operation_sink", default=None)
_clock = None


def set_sink(identity, records):
    return _sink.set((dict(identity), records))


def reset_sink(token):
    _sink.reset(token)


def clock():
    global _clock
    if _clock is None:
        before, epoch, after = time.monotonic_ns(), time.time_ns(), time.monotonic_ns()
        emitter = uuid.uuid4().hex
        _clock = dict(emitter_id=emitter, clock_domain="jiuwen-operation/" + emitter,
                      origin_monotonic_ns=(before + after) // 2, origin_unix_ns=epoch,
                      anchor_before_monotonic_ns=before, anchor_after_monotonic_ns=after)
    return _clock


class Observation:
    def __init__(self, kind, method):
        self.kind, self.method, self.data, self.span = kind, method, None, None

    def __enter__(self):
        try:
            c = clock()
            sink = _sink.get()
            if sink is None:
                from openjiuwen.core.foundation.tool.base import get_current_tool_call_id
                from openjiuwen.core.sys_operation.shell_process_registry import resolve_shell_session_id
                from openjiuwen.extensions.observability.span_context import get_current_request_id, get_current_tool_span
                from opentelemetry import trace
                from openjiuwen.extensions.observability.setup import get_tracer
                identity = dict(tool_call_id=get_current_tool_call_id(),
                                session_id=resolve_shell_session_id(), request_id=get_current_request_id())
                parent_span = get_current_tool_span()
                parent = parent_span.get_span_context() if parent_span is not None else None
                if (parent is not None and parent.is_valid and identity["tool_call_id"] and
                        (parent_span.attributes or {}).get("gen_ai.tool.call.id") == identity["tool_call_id"]):
                    identity.update(native_trace_id=f"{parent.trace_id:032x}",
                                    native_span_id=f"{parent.span_id:016x}")
                attributes = {"gen_ai.operation.name": "aries_sandbox_operation"}
                for source, target in (("tool_call_id", "gen_ai.tool.call.id"),
                                       ("session_id", "openjiuwen.session.id"),
                                       ("request_id", "openjiuwen.request.id")):
                    if identity.get(source):
                        attributes[target] = identity[source]
                self.span = get_tracer("aries.jiuwen.sandbox").start_span("aries.sandbox.operation", attributes=attributes,
                    context=trace.set_span_in_context(parent_span) if "native_span_id" in identity else None)
            else:
                identity = sink[0]
            self.data = dict(schema_version=1, instrumentation_version=VERSION, clock=c,
                operation_id=uuid.uuid4().hex, kind=self.kind, method=self.method,
                identity=identity, streaming=self.method.endswith("_stream"),
                start_offset_ns=time.monotonic_ns() - c["origin_monotonic_ns"],
                terminal_observed=False)
            if sink is not None:
                sink[1].append(self.data)
            self._publish()
        except Exception:
            # Collection can be missing; the native operation must still execute.
            pass
        return self

    def _publish(self):
        if self.span is not None and self.data is not None:
            self.span.set_attribute(ATTRIBUTE, json.dumps(self.data, separators=(",", ":")))

    def __exit__(self, typ, value, traceback):
        try:
            if self.data is not None:
                outcome = ("returned" if typ is None else "cancelled" if issubclass(typ, asyncio.CancelledError)
                           else "closed" if issubclass(typ, GeneratorExit) else "error")
                self.data.update(end_offset_ns=time.monotonic_ns() - self.data["clock"]["origin_monotonic_ns"],
                                 terminal_observed=True, outcome=outcome)
                self._publish()
        except Exception:
            pass
        finally:
            if self.span is not None:
                try:
                    self.span.end()
                except Exception:
                    pass
        return False


def instrument(function, kind, method):
    """Pinned plain methods only; keep the original yield/asend/throw/close body."""
    if getattr(function, "_aries_local_operation", None) == VERSION:
        return function
    if function.__code__.co_freevars or not (inspect.iscoroutinefunction(function) or inspect.isasyncgenfunction(function)):
        raise ValueError("unsupported LOCAL method shape")
    source, first_line = inspect.getsourcelines(function)
    node = ast.parse(textwrap.dedent("".join(source))).body[0]
    if not isinstance(node, ast.AsyncFunctionDef) or node.decorator_list:
        raise ValueError("unsupported LOCAL method declaration")
    # Do not reevaluate the native defaults or annotations while compiling its body.
    node.args.defaults = [ast.Constant(None) for _ in node.args.defaults]
    node.args.kw_defaults = [None if v is None else ast.Constant(None) for v in node.args.kw_defaults]
    for argument in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
        argument.annotation = None
    for argument in (node.args.vararg, node.args.kwarg):
        if argument is not None:
            argument.annotation = None
    node.returns = None
    node.body = [ast.With(items=[ast.withitem(context_expr=ast.Call(
        func=ast.Attribute(value=ast.Name(id="_aries_local_operation_observer", ctx=ast.Load()),
                           attr="Observation", ctx=ast.Load()),
        args=[ast.Constant(kind), ast.Constant(method)], keywords=[]))], body=node.body)]
    module = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    ast.increment_lineno(module, first_line - 1)
    namespace = {}
    exec(compile(module, function.__code__.co_filename, "exec"), function.__globals__, namespace)
    result = FunctionType(namespace[function.__name__].__code__, function.__globals__,
                          function.__name__, function.__defaults__)
    update_wrapper(result, function)
    result.__kwdefaults__ = function.__kwdefaults__
    result._aries_local_operation = VERSION
    function.__globals__["_aries_local_operation_observer"] = sys.modules[__name__]
    return result


def install():
    from openjiuwen.core.sys_operation.local.fs_operation import FsOperation
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

    # Validate all 13 inspected methods before replacing any of them.
    replacements = [(cls, method, instrument(getattr(cls, method), kind, method))
                    for kind, cls in (("fs", FsOperation), ("shell", ShellOperation))
                    for method in METHODS[kind]]
    for cls, method, replacement in replacements:
        setattr(cls, method, replacement)
    return VERSION
