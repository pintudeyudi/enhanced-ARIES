"""ECS-only real native callback/SDK/file-exporter capacity regression.

The model client is a deterministic in-process chunk producer. Native Model,
callbacks, SpanLimits, BatchSpanProcessor and TraceFileExporter are unchanged.
Separate processes compare the default and configured limits, with and without
the native trajectory consumer. No model API or network is used.
"""
import argparse
import asyncio
from dataclasses import asdict
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import resource
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch


async def exercise(args):
    from openjiuwen.core.foundation.llm.model import Model
    from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
    from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
    from openjiuwen.extensions.observability import callback_handler, demand, setup, span_context
    from openjiuwen.extensions.observability.config import ObservabilityConfig
    from jiuwenswarm.observability.config import load_trajectory_store_settings
    from jiuwenswarm.observability.runtime import start_trajectory_runtime, shutdown_trajectory_runtime

    root = args.root
    spec = importlib.util.spec_from_file_location("capacity_audit", Path(__file__).with_name("native_audit.py"))
    audit_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit_module)
    audit = audit_module.AuditProcessor(root / "audit", dict(
        schema_version=1, run_id="native-capacity", task_id=args.consumer))
    processor = demand.get_span_record_processor()
    config = ObservabilityConfig(enabled=True, exporter="file", backend="otlp",
        redact_prompts=True, redact_completions=True, max_attributes=200,
        attribute_value_max_length=10240, traces_dir=str(root / "traces"), file_retention_days=0)
    audit.state["registered_before_provider"] = not setup.is_initialized()
    setup.init_observability(config, additional_span_processors=(audit, processor))
    audit.state["attached"] = True
    sink = None
    if args.consumer == "native":
        settings = load_trajectory_store_settings({"trajectory_ui": {"enabled": True}}, workspace=root)
        sink = start_trajectory_runtime(settings)
        assert sink is not None
    tracer = setup.get_tracer("aries.native.capacity.fixture")
    parent = tracer.start_span("capacity.root", attributes={"openjiuwen.trace.root": True,
        "openjiuwen.session.id": "capacity-session", "openjiuwen.request.id": "capacity-request"})
    span_context.set_root_span(parent)
    span_context.set_current_agent_span(parent)
    publish_count = publish_ns = 0
    original_publish = callback_handler.publish_span_snapshot

    def measured_publish(span, update_kind):
        nonlocal publish_count, publish_ns
        started = time.monotonic_ns()
        try:
            return original_publish(span, update_kind)
        finally:
            publish_count += 1
            publish_ns += time.monotonic_ns() - started

    llm = None

    async def source(**kwargs):
        nonlocal llm
        llm = span_context.get_current_llm_span()
        assert llm is not None and llm.is_recording()
        for _ in range(args.chunks):
            yield AssistantMessageChunk(content="x")

    with patch("openjiuwen.core.foundation.llm.model.create_model_client",
               return_value=SimpleNamespace(stream=source, invoke=None)):
        model = Model(ModelClientConfig(client_provider="OpenAI", api_key="offline-fixture",
            api_base="http://127.0.0.1:9/v1"), ModelRequestConfig(model="offline-fixture"))
    baseline_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    began, cpu = time.monotonic_ns(), time.process_time_ns()
    with patch.object(callback_handler, "publish_span_snapshot", measured_publish):
        consumed = 0
        async for chunk in model.stream("capacity fixture"):
            assert chunk.content == "x"
            consumed += 1
    stream_ns, stream_cpu_ns = time.monotonic_ns() - began, time.process_time_ns() - cpu
    assert consumed == args.chunks and llm is not None and not llm.is_recording()
    native_count, native_dropped = len(llm.events), llm.dropped_events
    expected = args.chunks * 2
    assert native_count + native_dropped == expected
    assert native_count == min(expected, args.expected_limit)
    assert llm.attributes["gen_ai.request.id"]
    first_ms = llm.attributes["gen_ai.response.time_to_first_token_ms"]
    span_context.set_current_agent_span(None)
    span_context.clear_root_span()
    parent.end()
    drain_start = time.monotonic_ns()
    setup.force_flush_provider()
    setup.shutdown_observability()
    sink_closed = shutdown_trajectory_runtime(timeout=60) if sink is not None else None
    audit.finalize()
    drain_ns = time.monotonic_ns() - drain_start
    execution_peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024

    files, exported = [], {}
    for path in sorted((root / "traces").glob("*.jsonl")):
        raw = path.read_bytes()
        files.append(dict(path=str(path), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()))
        for line in raw.splitlines():
            payload = json.loads(line)
            for group in payload["resourceSpans"]:
                for scope in group["scopeSpans"]:
                    for span in scope["spans"]:
                        key = (span["traceId"], span["spanId"])
                        assert key not in exported
                        exported[key] = span
    assert exported
    ledger_bytes = (root / "audit/events.jsonl").read_bytes()
    rows = [json.loads(line) for line in ledger_bytes.splitlines()]
    starts = {(r["trace_id"], r["span_id"]) for r in rows if r["event"] == "start"}
    ends = {(r["trace_id"], r["span_id"]) for r in rows if r["event"] == "end"}
    assert starts == ends == set(exported)
    for row in rows:
        if row["event"] in ("start", "end"):
            span = exported[(row["trace_id"], row["span_id"])]
            assert span["startTimeUnixNano"] == row["start_time_unix_nano"]
            if row["event"] == "end":
                assert span["endTimeUnixNano"] == row["end_time_unix_nano"]
    actual = exported[(f"{llm.context.trace_id:032x}", f"{llm.context.span_id:016x}")]
    assert len(actual.get("events", [])) == native_count
    assert actual.get("droppedEventsCount", 0) == native_dropped
    attrs = {item["key"]: item["value"] for item in actual["attributes"]}
    assert attrs["gen_ai.request.id"]["stringValue"] == llm.attributes["gen_ai.request.id"]
    audit_status = json.loads((root / "audit/status.json").read_text())
    assert audit_status["status"] == "complete" and audit_status["dropped_records"] == 0
    assert audit_status["ledger_sha256"] == hashlib.sha256(ledger_bytes).hexdigest()
    total = sum(item["bytes"] for item in files)
    result = dict(status="PASS_NATIVE_CAPACITY_EVIDENCE", consumer=args.consumer,
        configured_event_limit=os.environ.get("OTEL_SPAN_EVENT_COUNT_LIMIT"),
        effective_event_limit=llm._limits.max_events, chunks=consumed,
        expected_events=expected, retained_events=native_count, dropped_events=native_dropped,
        dropped_events_json_present="droppedEventsCount" in actual,
        llm_trace_id=actual["traceId"], llm_span_id=actual["spanId"],
        llm_call_id=llm.attributes["gen_ai.request.id"], first_chunk_elapsed_ms=first_ms,
        stream_duration_ns=stream_ns, stream_process_cpu_ns=stream_cpu_ns,
        snapshot_publish_calls=publish_count, snapshot_publish_duration_ns=publish_ns,
        export_and_consumer_drain_ns=drain_ns, baseline_peak_rss_bytes=baseline_rss,
        execution_peak_rss_bytes=execution_peak_rss, native_files=files,
        native_total_bytes=total, collector_budget_bytes=64 << 20,
        within_collector_byte_budget=total <= 64 << 20,
        audit_started_spans=len(starts), audit_ended_spans=len(ends), exported_spans=len(exported),
        audit_exact_id_and_time_reconciliation=True,
        native_consumer_closed=sink_closed,
        native_consumer_stats=asdict(sink.stats()) if sink is not None else None,
        fixture_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        scope="Deterministic Model client; unchanged native Model/callback/SDK/BSP/file exporter; no real model or cloud performance claim")
    (root / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    assert total <= 64 << 20, "actual native file exceeds the existing collector budget"
    assert sink is None or sink_closed, "native consumer did not finish draining"
    print(json.dumps({k: result[k] for k in ("status", "consumer", "retained_events", "dropped_events",
        "native_total_bytes", "stream_duration_ns", "snapshot_publish_duration_ns", "execution_peak_rss_bytes")}))


if __name__ == "__main__":
    assert sys.platform.startswith("linux") and os.environ.get("ARIES_JIUWEN_NATIVE_FIXTURE") == "1"
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--chunks", type=int, default=40000)
    parser.add_argument("--consumer", choices=("none", "native"), required=True)
    parser.add_argument("--expected-limit", type=int, required=True)
    arguments = parser.parse_args()
    assert 0 < arguments.chunks <= 140000
    arguments.root.mkdir()
    asyncio.run(exercise(arguments))
