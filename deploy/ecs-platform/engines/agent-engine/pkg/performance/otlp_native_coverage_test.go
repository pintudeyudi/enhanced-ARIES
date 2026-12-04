package performance

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

func nativeCoverageFixture(t *testing.T) AnalysisSnapshot {
	t.Helper()
	snapshot := otlpFixture(t)
	snapshot.NativeSpans = []AnalysisNativeSpan{
		{AnalysisIdentity: AnalysisIdentity{AttemptID: "run/a"}, ID: "native-a", TraceID: strings.Repeat("1", 32), SpanID: strings.Repeat("1", 16),
			Name: "native.chat", ClockDomain: "jiuwen-wall/run/a", Start: "1793000000000000123", End: "1793000000000001123", DurationNS: 1000, Complete: true},
		{AnalysisIdentity: AnalysisIdentity{AttemptID: "run/b"}, ID: "native-b", TraceID: strings.Repeat("2", 32), SpanID: strings.Repeat("2", 16),
			Name: "native.chat", ClockDomain: "jiuwen-wall/run/b", Start: "1793000000000002123", End: "1793000000000004123", DurationNS: 2000, Complete: true},
	}
	return snapshot
}

func TestProjectOTLPNativeCoveragePreservesGlobalAndExactAttemptSources(t *testing.T) {
	for _, test := range []struct{ integrity, global string }{
		{"complete", "incomplete"}, {"complete", "unknown"}, {"incomplete", "incomplete"},
	} {
		t.Run(test.integrity+"/"+test.global, func(t *testing.T) {
			snapshot := nativeCoverageFixture(t)
			global := test.global
			snapshot.IntegrityStatus, snapshot.CoverageStatus = test.integrity, global
			snapshot.Coverage = []SourceCoverage{
				{Source: "jiuwen_native_spans", AttemptID: "run/a", Integrity: "complete", Status: "unknown"},
				{Source: "jiuwen_native_span_events", AttemptID: "run/a", Integrity: "complete", Status: "incomplete"},
				{Source: "jiuwen_sampled_sdk_span_exports", AttemptID: "run/a", Integrity: "complete", Status: "complete"},
				{Source: "jiuwen_native_spans", AttemptID: "run/b", Integrity: "complete", Status: "unknown"},
				{Source: "jiuwen_sampled_sdk_span_exports", AttemptID: "run/b", Integrity: "complete", Status: "complete"},
				// A run-wide row must not fill the missing attempt-specific source.
				{Source: "jiuwen_native_span_events", Integrity: "complete", Status: "complete"},
			}
			if global == "unknown" {
				snapshot.Coverage[1].Status = "unknown"
			}
			snapshot = sealOTLPFixture(t, snapshot)
			before, _ := json.Marshal(snapshot)
			out, err := ProjectOTLP(snapshot)
			if (err != nil) != (test.integrity == "incomplete") {
				t.Fatal(err)
			}
			check := func(attrs []OTLPKeyValue, key, want string) {
				t.Helper()
				value, exists := otlpAttribute(attrs, "aries."+key)
				if !exists || value.StringValue == nil || *value.StringValue != want {
					t.Fatalf("%s: want %q, got %+v", key, want, value)
				}
			}
			count := 0
			for _, resource := range out.Request.ResourceSpans {
				for _, scope := range resource.ScopeSpans {
					if scope.Scope.Name != "aries.native_wall_spans" {
						continue
					}
					check(resource.Resource.Attributes, "integrity_status", test.integrity)
					check(resource.Resource.Attributes, "coverage_status", global)
					for i, span := range scope.Spans {
						count++
						check(span.Attributes, "integrity_status", test.integrity)
						check(span.Attributes, "coverage_status", global)
						check(span.Attributes, "native_span_integrity_status", "complete")
						check(span.Attributes, "native_span_coverage_status", "unknown")
						check(span.Attributes, "sampled_sdk_span_export_coverage_status", "complete")
						eventIntegrity, eventCoverage := "unknown", "unknown"
						if i == 0 {
							eventIntegrity, eventCoverage = "complete", global
						}
						check(span.Attributes, "native_span_event_integrity_status", eventIntegrity)
						check(span.Attributes, "native_span_event_coverage_status", eventCoverage)
						original := snapshot.NativeSpans[i]
						if span.TraceID != original.TraceID || span.SpanID != original.SpanID || span.StartTimeUnixNano != original.Start || span.EndTimeUnixNano != original.End {
							t.Fatal("coverage metadata changed native identity or timing")
						}
					}
				}
			}
			after, _ := json.Marshal(snapshot)
			if count != 2 || out.Manifest.CoverageStatus != global || !bytes.Equal(before, after) {
				t.Fatal("native coverage projection lost spans or changed snapshot/global status")
			}
		})
	}
}

func TestProjectOTLPNativeCoverageRejectsAmbiguousAttemptSource(t *testing.T) {
	snapshot := nativeCoverageFixture(t)
	snapshot.Coverage = []SourceCoverage{
		{Source: "jiuwen_native_span_events", AttemptID: "run/a", Integrity: "complete", Status: "unknown"},
		{Source: "jiuwen_native_span_events", AttemptID: "run/a", Integrity: "complete", Status: "complete"},
	}
	if _, err := ProjectOTLP(sealOTLPFixture(t, snapshot)); err == nil || !strings.Contains(err.Error(), "ambiguous native OTLP coverage") {
		t.Fatal("conflicting coverage rows selected by order", err)
	}
}
