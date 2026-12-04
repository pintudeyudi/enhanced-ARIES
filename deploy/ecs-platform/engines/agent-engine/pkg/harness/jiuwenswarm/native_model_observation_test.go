package jiuwenswarm

import (
	"bytes"
	"encoding/json"
	"testing"
)

func TestNativeModelObservationIndexPreservesUnknownAndMeasuredTerminal(t *testing.T) {
	initial := `{"schema_version":1,"clock":{"emitter_id":"agent","clock_domain":"jiuwen-model/agent","origin_monotonic_ns":1000,"origin_unix_ns":1793000000000000000,"anchor_before_monotonic_ns":998,"anchor_after_monotonic_ns":1002},"start_offset_ns":1,"terminal_observed":false,"completeness":"incomplete","identity_status":"unavailable","observation_errors":[]}`
	var measured map[string]any
	if err := json.Unmarshal([]byte(initial), &measured); err != nil {
		t.Fatal(err)
	}
	measured["terminal_observed"], measured["end_offset_ns"], measured["outcome"], measured["completeness"] = true, 100, "exhausted", "complete"
	measured["identity_status"] = "exact"
	measured["identity"] = map[string]any{"native_trace_id": "11111111111111111111111111111111", "native_span_id": "2222222222222222", "llm_call_id": "native-call-1"}
	measured["pull"] = map[string]any{"calls": 2, "yielded": 1, "exhausted": 1, "failed": 0, "cancelled": 0, "closed": 0, "duration_ns": 20}
	measured["consumer_pull_gap"] = map[string]any{"count": 1, "duration_ns": 30}
	measured["close"] = map[string]any{"calls": 0, "returned": 0, "failed": 0, "cancelled": 0, "duration_ns": 0}
	measured["pending_consumer_yield"] = false
	raw, err := json.Marshal(measured)
	if err != nil {
		t.Fatal(err)
	}
	measured["schema_version"], measured["method"], measured["outcome"] = 2, "invoke", "returned"
	for _, name := range []string{"pull", "consumer_pull_gap", "close", "pending_consumer_yield"} {
		delete(measured, name)
	}
	invoke, err := json.Marshal(measured)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, payload string
		terminal      bool
	}{
		{"forced_close", initial, false}, {"measured", string(raw), true}, {"invoke", string(invoke), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			method := "stream"
			if tc.name == "invoke" {
				method = "invoke"
			}
			attrs := []any{nativeLLMTestAttribute("gen_ai.operation.name", "stringValue", "aries_model_"+method+"_observation"),
				nativeLLMTestAttribute("aries.model.observation", "stringValue", tc.payload),
				nativeLLMTestAttribute("private.prompt", "stringValue", "PRIVATE_MODEL_PAYLOAD")}
			index := readNativeLLMTestIndex(nativeLLMTestLine(t, "aries.model."+method+"_observation", attrs, map[string]any{
				"attributes_unused": "PRIVATE_MODEL_PAYLOAD"}))
			if index.Invalid != 0 || index.Matched != 1 || len(index.Spans) != 1 {
				t.Fatal("model observation lost its exact native association")
			}
			span := index.Spans[0]
			if span.Model == nil || span.Observation.Role != "model_"+method || *span.Model.Terminal != tc.terminal {
				t.Fatal("missing typed model observation or terminal state")
			}
			if !tc.terminal && (span.Model.End != nil || span.Model.Pull != nil || span.Model.Gap != nil || span.Model.Close != nil) {
				t.Fatal("forced SDK close became a measured phase completion")
			}
			encoded, err := json.Marshal(index)
			if err != nil || bytes.Contains(encoded, []byte("PRIVATE_MODEL_PAYLOAD")) {
				t.Fatal("private payload escaped the collector")
			}
			attrs = append(attrs, nativeLLMTestAttribute("aries.model.observation", "stringValue", tc.payload))
			if invalid := readNativeLLMTestIndex(nativeLLMTestLine(t, "aries.model."+method+"_observation", attrs, nil)); invalid.Invalid == 0 {
				t.Fatal("duplicate model observation accepted")
			}
		})
	}
}
