package performance

import (
	"encoding/json"
	"math"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func TestJiuwenNativeObservationSnapshotAndBothExports(t *testing.T) {
	root, directory, index := jiuwenSnapshotFixture(t)
	rows := index["spans"].([]map[string]any)
	rows = append(rows, map[string]any{
		"file": rows[0]["file"], "line": 3, "trace_id": rows[0]["trace_id"], "span_id": strings.Repeat("3", 16),
		"parent_span_id": rows[0]["span_id"], "start_time_unix_nano": "1793000000000002123", "end_time_unix_nano": "1793000000000005123",
		"operation": "chat", "matched_attempt": true, "native_status_code": 1,
		"native_observation": map[string]any{"schema_version": 1, "semantic_role": "llm_call", "llm_call_id": "original-call-id",
			"streaming": true, "first_chunk_elapsed_ms": 1.25, "finalization_elapsed_ms": 9.5, "retained_event_count": 2, "dropped_event_count": 3},
	})
	index["spans"], index["records_seen"], index["matched_spans"] = rows, 3, 3
	writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
	snapshot, err := BuildSnapshot(directory)
	if err != nil || snapshot.IntegrityStatus != "complete" || snapshot.CoverageStatus != "incomplete" {
		t.Fatalf("valid evidence of lost span events: %v %+v", err, snapshot.Coverage)
	}
	if len(snapshot.NativeSpans) != 3 || snapshot.NativeSpans[2].DurationNS != 3000 || snapshot.NativeSpans[2].Observation.LLMCallID != "original-call-id" {
		t.Fatal("native identity, independent wall timing or LLM metadata lost")
	}
	var sourceEvents *SourceCoverage
	for i := range snapshot.Coverage {
		if snapshot.Coverage[i].Source == "jiuwen_native_span_events" {
			sourceEvents = &snapshot.Coverage[i]
		}
	}
	if sourceEvents == nil || sourceEvents.Status != "incomplete" || sourceEvents.ObservedEvents != 2 || sourceEvents.DroppedEvents != nil {
		t.Fatal("missing counts from other spans became known zero, or actual event loss was hidden")
	}
	trace, err := ProjectTraceDomain(snapshot, "jiuwen-wall/run/occ")
	if err != nil {
		t.Fatal(err)
	}
	otlp, err := ProjectOTLP(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	var attrs map[string]any
	spanCount := 0
	for _, event := range trace.Events {
		if event.Category != "native_span" {
			continue
		}
		spanCount++
		if event.Args["native_llm_call_id"] == "original-call-id" {
			attrs = event.Args
			if event.Timestamp != 2 || *event.Duration != 3 || attrs["native_llm_first_chunk_elapsed_ms"] != 1.25 {
				t.Fatal("monotonic callback duration replaced the original wall interval")
			}
		}
	}
	if spanCount != 3 || attrs == nil || attrs["native_dropped_event_count"] != int64(3) {
		t.Fatal("metadata lost or callback durations fabricated extra spans")
	}
	var projected *OTLPSpan
	for _, resource := range otlp.Request.ResourceSpans {
		for _, scope := range resource.ScopeSpans {
			for i := range scope.Spans {
				if scope.Spans[i].SpanID == snapshot.NativeSpans[2].SpanID {
					projected = &scope.Spans[i]
				}
			}
		}
	}
	if projected == nil || len(projected.Events) != 0 || projected.StartTimeUnixNano != snapshot.NativeSpans[2].Start {
		t.Fatal("OTLP missing native span or invented unretained events")
	}
	want := map[string]any{}
	for key, value := range attrs {
		if strings.HasPrefix(key, "native_llm_") || key == "native_semantic_role" || key == "native_retained_event_count" || key == "native_dropped_event_count" || key == "native_span_event_scope" {
			want[key] = value
		}
	}
	expected, err := otlpAttributes(want)
	if err != nil {
		t.Fatal(err)
	}
	for _, attribute := range expected {
		found := false
		for _, actual := range projected.Attributes {
			found = found || reflect.DeepEqual(attribute, actual)
		}
		if !found {
			t.Fatalf("both exports disagree for %s", attribute.Key)
		}
	}
	writeSummaryJSON(t, root, "snapshot.json", snapshot)
	loaded, err := LoadSnapshot(filepath.Join(root, "snapshot.json"))
	if err != nil {
		t.Fatal(err)
	}
	after, err := ProjectOTLP(loaded)
	if err != nil || !reflect.DeepEqual(after, otlp) {
		t.Fatal("immutable snapshot roundtrip changed export", err)
	}
}

func TestJiuwenNativeObservationMissingAndZeroAreDistinct(t *testing.T) {
	for _, text := range []string{
		`{"schema_version":1,"semantic_role":"llm_call","retained_event_count":0}`,
		`{"schema_version":1,"semantic_role":"llm_call","retained_event_count":0,"streaming":false,"dropped_event_count":0,"finalization_elapsed_ms":0}`,
	} {
		var o JiuwenNativeObservation
		if json.Unmarshal([]byte(text), &o) != nil || !o.Valid() {
			t.Fatal("valid optional measurement rejected")
		}
		attrs := map[string]any{}
		o.attributes(attrs)
		if _, ok := attrs["native_llm_first_chunk_elapsed_ms"]; ok {
			t.Fatal("missing first chunk became zero")
		}
		_, hasDrop := attrs["native_dropped_event_count"]
		if hasDrop != (o.DroppedEventCount != nil) {
			t.Fatal("source omitted drop counter became zero")
		}
		_, hasStreaming := attrs["native_llm_streaming"]
		if hasStreaming != (o.Streaming != nil) {
			t.Fatal("missing streaming became false")
		}
	}
	zero := int64(0)
	for name, change := range map[string]func(*JiuwenNativeObservation){
		"missing_count":  func(o *JiuwenNativeObservation) { o.RetainedEventCount = nil },
		"negative_count": func(o *JiuwenNativeObservation) { n := int64(-1); o.RetainedEventCount = &n },
		"invalid_role":   func(o *JiuwenNativeObservation) { o.Role = "private text" },
		"infinite":       func(o *JiuwenNativeObservation) { n := math.Inf(1); o.FinalizationElapsedMS = &n },
		"nan":            func(o *JiuwenNativeObservation) { n := math.NaN(); o.FinalizationElapsedMS = &n },
	} {
		t.Run(name, func(t *testing.T) {
			o := JiuwenNativeObservation{Schema: 1, Role: "llm_call", RetainedEventCount: &zero}
			change(&o)
			if o.Valid() {
				t.Fatal("invalid observation accepted")
			}
		})
	}
}
