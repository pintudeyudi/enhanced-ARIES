package jiuwenswarm

import (
	"bytes"
	"encoding/json"
	"testing"
)

func nativeLLMTestAttribute(key, kind string, value any) any {
	return map[string]any{"key": key, "value": map[string]any{kind: value}}
}

func nativeLLMTestLine(t *testing.T, name string, attrs []any, fields map[string]any) []byte {
	t.Helper()
	var request map[string]any
	if err := json.Unmarshal(nativeTestLine("1111111111111111", "", "s", "r", ""), &request); err != nil {
		t.Fatal(err)
	}
	resource := request["resourceSpans"].([]any)[0].(map[string]any)
	scope := resource["scopeSpans"].([]any)[0].(map[string]any)
	span := scope["spans"].([]any)[0].(map[string]any)
	span["name"] = name
	span["attributes"] = append(span["attributes"].([]any), attrs...)
	for key, value := range fields {
		span[key] = value
	}
	raw, err := json.Marshal(request)
	if err != nil {
		t.Fatal(err)
	}
	return append(raw, '\n')
}

func readNativeLLMTestIndex(line []byte) nativeSpanIndex {
	index := newNativeSpanIndex("s", "r")
	index.read("traces-2026-10-29.jsonl", line)
	index.associate()
	return index
}

func TestNativeLLMObservationPreservesMeasurementsAndPrivateBoundary(t *testing.T) {
	attrs := []any{
		nativeLLMTestAttribute("gen_ai.request.id", "stringValue", "llm-call-1"),
		nativeLLMTestAttribute("gen_ai.request.stream", "boolValue", true),
		nativeLLMTestAttribute("gen_ai.response.time_to_first_token_ms", "doubleValue", 1.25),
		nativeLLMTestAttribute("openjiuwen.gen_ai.response.total_latency_ms", "doubleValue", 12.5),
		nativeLLMTestAttribute("private.prompt", "stringValue", "PRIVATE_PAYLOAD"),
	}
	line := nativeLLMTestLine(t, "llm.call", attrs, map[string]any{
		"droppedEventsCount": 7,
		"events": []any{
			map[string]any{"name": "llm.chunk", "attributes": []any{nativeLLMTestAttribute("chunk", "stringValue", "PRIVATE_PAYLOAD")}},
			map[string]any{"name": "not_a_chunk_PRIVATE_EVENT", "timeUnixNano": "1793000000000000005"},
		},
	})
	index := readNativeLLMTestIndex(line)
	if index.Invalid != 0 || index.Matched != 1 || len(index.Spans) != 1 {
		t.Fatal("valid LLM observation did not retain exact attempt association")
	}
	span, o := index.Spans[0], index.Spans[0].Observation
	if o == nil || !o.Valid() || o.Schema != 1 || o.Role != "llm_call" || o.LLMCallID != "llm-call-1" ||
		o.Streaming == nil || !*o.Streaming || o.FirstChunkElapsedMS == nil || *o.FirstChunkElapsedMS != 1.25 ||
		o.FinalizationElapsedMS == nil || *o.FinalizationElapsedMS != 12.5 ||
		o.RetainedEventCount == nil || *o.RetainedEventCount != 2 || o.DroppedEventCount == nil || *o.DroppedEventCount != 7 {
		t.Fatal("typed measurements or all-event denominator changed")
	}
	if span.Start != "1793000000000000001" || span.End != "1793000000000000009" || span.File != "traces-2026-10-29.jsonl" || span.Line != 1 {
		t.Fatal("callback elapsed values changed original wall timestamps or source identity")
	}
	encoded, err := json.Marshal(index)
	if err != nil || bytes.Contains(encoded, []byte("PRIVATE_")) || bytes.Contains(encoded, []byte("llm.chunk")) {
		t.Fatal("raw event names or private content escaped into the safe index")
	}
}

func TestNativeLLMObservationOTLPDefaultCounterPreservesMissingMeasurements(t *testing.T) {
	for _, mode := range []string{"missing", "nonstream_zero", "stream_zero"} {
		t.Run(mode, func(t *testing.T) {
			var attrs []any
			fields := map[string]any{}
			if mode != "missing" {
				attrs = append(attrs, nativeLLMTestAttribute("gen_ai.request.stream", "boolValue", mode == "stream_zero"),
					nativeLLMTestAttribute("openjiuwen.gen_ai.response.total_latency_ms", "doubleValue", 0))
				fields["droppedEventsCount"] = 0
			}
			if mode == "stream_zero" {
				attrs = append(attrs, nativeLLMTestAttribute("gen_ai.response.time_to_first_token_ms", "doubleValue", 0))
			}
			index := readNativeLLMTestIndex(nativeLLMTestLine(t, "llm.call", attrs, fields))
			if index.Invalid != 0 || index.Matched != 1 || len(index.Spans) != 1 || index.Spans[0].Observation == nil {
				t.Fatal("valid missing/zero observation rejected")
			}
			o := index.Spans[0].Observation
			if o.RetainedEventCount == nil || *o.RetainedEventCount != 0 || o.LLMCallID != "" {
				t.Fatal("empty retained event array or absent call ID changed")
			}
			encoded, err := json.Marshal(o)
			if err != nil {
				t.Fatal(err)
			}
			if mode == "missing" {
				if o.Streaming != nil || o.FirstChunkElapsedMS != nil || o.FinalizationElapsedMS != nil ||
					o.DroppedEventCount == nil || *o.DroppedEventCount != 0 ||
					bytes.Contains(encoded, []byte(`"streaming"`)) || !bytes.Contains(encoded, []byte(`"dropped_event_count":0`)) {
					t.Fatal("OTLP default counter or genuinely missing callback measurements changed")
				}
				return
			}
			if o.Streaming == nil || *o.Streaming != (mode == "stream_zero") || o.FinalizationElapsedMS == nil || *o.FinalizationElapsedMS != 0 ||
				o.DroppedEventCount == nil || *o.DroppedEventCount != 0 || !bytes.Contains(encoded, []byte(`"dropped_event_count":0`)) ||
				!bytes.Contains(encoded, []byte(`"finalization_elapsed_ms":0`)) {
				t.Fatal("explicit false or zero was omitted")
			}
			if mode == "stream_zero" {
				if o.FirstChunkElapsedMS == nil || *o.FirstChunkElapsedMS != 0 {
					t.Fatal("explicit first chunk zero lost")
				}
			} else if o.FirstChunkElapsedMS != nil || !bytes.Contains(encoded, []byte(`"streaming":false`)) {
				t.Fatal("nonstream observation invented a first chunk or lost false")
			}
		})
	}
}

func TestNativeLLMObservationRolesDoNotExposeRawNames(t *testing.T) {
	provider := `{"schema_version":1,"invocation_id":"provider-call","operation":{"kind":"shell","method":"execute_cmd"},"clock":{"emitter_id":"agent","clock_domain":"jiuwen-provider/agent","origin_monotonic_ns":1000,"origin_unix_ns":1793000000000000000,"anchor_before_monotonic_ns":998,"anchor_after_monotonic_ns":1002},"start_offset_ns":1,"end_offset_ns":9,"outcome":"error","phases":[]}`
	for _, tc := range []struct {
		name, role string
		attrs      []any
	}{
		{"PRIVATE_ROOT_NAME", "root", []any{nativeLLMTestAttribute("openjiuwen.trace.root", "boolValue", true)}},
		{"PRIVATE_TOOL_NAME", "tool", []any{nativeLLMTestAttribute("openjiuwen.tool.authoritative", "boolValue", true), nativeLLMTestAttribute("gen_ai.tool.call.id", "stringValue", "tool-call")}},
		{"PRIVATE_PROVIDER_NAME", "provider", []any{nativeLLMTestAttribute("gen_ai.operation.name", "stringValue", "aries_provider_request"), nativeLLMTestAttribute("aries.provider.observation", "stringValue", provider)}},
		{"agent.PRIVATE_AGENT.react_iteration.3", "react_step", nil},
		{"agent.PRIVATE_AGENT.task_iteration.1", "task_iteration", nil},
		{"agent.PRIVATE_AGENT.invoke", "agent_invoke", nil},
		{"llm.reasoning", "llm_reasoning", nil},
		{"PRIVATE_UNKNOWN_NAME", "other", nil},
		{"agent.PRIVATE_AGENT.react_iteration.invalid", "other", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			attrs := append(tc.attrs, nativeLLMTestAttribute("gen_ai.request.id", "stringValue", "PRIVATE_INHERITED_LLM_ID"))
			index := readNativeLLMTestIndex(nativeLLMTestLine(t, tc.name, attrs, nil))
			if index.Invalid != 0 || index.Matched != 1 || len(index.Spans) != 1 || index.Spans[0].Observation == nil || index.Spans[0].Observation.Role != tc.role {
				t.Fatal("native role classification or association changed")
			}
			if tc.role == "provider" && index.Spans[0].Provider == nil || tc.role == "tool" && index.Tools != 1 {
				t.Fatal("role classification lost existing provider/tool evidence")
			}
			encoded, err := json.Marshal(index)
			if err != nil || bytes.Contains(encoded, []byte("PRIVATE_")) {
				t.Fatal("raw span name or inherited non-call LLM metadata exposed")
			}
		})
	}
}

func TestNativeLLMObservationRejectsMalformedMeasurements(t *testing.T) {
	first, total := "gen_ai.response.time_to_first_token_ms", "openjiuwen.gen_ai.response.total_latency_ms"
	cases := map[string]struct {
		attrs  []any
		fields map[string]any
	}{
		"stream_wrong_type":  {attrs: []any{nativeLLMTestAttribute("gen_ai.request.stream", "stringValue", "false")}},
		"stream_null":        {attrs: []any{nativeLLMTestAttribute("gen_ai.request.stream", "boolValue", nil)}},
		"id_wrong_type":      {attrs: []any{nativeLLMTestAttribute("gen_ai.request.id", "boolValue", true)}},
		"id_empty":           {attrs: []any{nativeLLMTestAttribute("gen_ai.request.id", "stringValue", "")}},
		"id_control":         {attrs: []any{nativeLLMTestAttribute("gen_ai.request.id", "stringValue", "bad\nID")}},
		"first_wrong_type":   {attrs: []any{nativeLLMTestAttribute(first, "stringValue", "1")}},
		"first_integer_tag":  {attrs: []any{nativeLLMTestAttribute(first, "intValue", "1")}},
		"first_null":         {attrs: []any{nativeLLMTestAttribute(first, "doubleValue", nil)}},
		"total_wrong_type":   {attrs: []any{nativeLLMTestAttribute(total, "stringValue", "1")}},
		"total_null":         {attrs: []any{nativeLLMTestAttribute(total, "doubleValue", nil)}},
		"negative_first":     {attrs: []any{nativeLLMTestAttribute(first, "doubleValue", -1)}},
		"negative_total":     {attrs: []any{nativeLLMTestAttribute(total, "doubleValue", -1)}},
		"first_after_total":  {attrs: []any{nativeLLMTestAttribute(first, "doubleValue", 2), nativeLLMTestAttribute(total, "doubleValue", 1)}},
		"nonstream_first":    {attrs: []any{nativeLLMTestAttribute("gen_ai.request.stream", "boolValue", false), nativeLLMTestAttribute(first, "doubleValue", 0)}},
		"negative_dropped":   {fields: map[string]any{"droppedEventsCount": -1}},
		"dropped_wrong_type": {fields: map[string]any{"droppedEventsCount": "1"}},
		"dropped_overflow":   {fields: map[string]any{"droppedEventsCount": uint64(1) << 32}},
	}
	for _, tc := range []struct {
		key, kind string
		value     any
	}{
		{"gen_ai.request.id", "stringValue", "llm-call"},
		{"gen_ai.request.stream", "boolValue", true},
		{first, "doubleValue", 1},
		{total, "doubleValue", 2},
	} {
		entry := cases["duplicate_"+tc.key]
		entry.attrs = []any{nativeLLMTestAttribute(tc.key, tc.kind, tc.value), nativeLLMTestAttribute(tc.key, tc.kind, tc.value)}
		cases["duplicate_"+tc.key] = entry
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			index := readNativeLLMTestIndex(nativeLLMTestLine(t, "llm.call", tc.attrs, tc.fields))
			if index.Invalid == 0 {
				t.Fatal("malformed observation accepted as measured or missing")
			}
		})
	}
}
