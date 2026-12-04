package performance

import (
	"encoding/json"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// Safe observation attributes emitted by the real pinned SDK fixture on ECS,
// model-phase-validation-2-sdk-fixtures.json (SHA 3e59129ecb9394a63534e4f65282291d451a4d2c2becef9f1c2c97c332d0b09e).
// The surrounding native-index fixture below is synthetic; no payloads are kept.
const modelSDKExhausted = `{"schema_version":1,"clock":{"emitter_id":"a341d8547fe7468193a67f1623f49e36","clock_domain":"jiuwen-model/a341d8547fe7468193a67f1623f49e36","origin_monotonic_ns":257047510664637,"origin_unix_ns":1793243052085129772,"anchor_before_monotonic_ns":257047510664471,"anchor_after_monotonic_ns":257047510664804},"start_offset_ns":10974,"terminal_observed":true,"completeness":"complete","identity_status":"exact","observation_errors":[],"identity":{"native_trace_id":"b407470b1d40efe738b965b84cf119bf","native_span_id":"e5a64e214cfdf55b","llm_call_id":"4fe01beeaf8945b8a018080a9f1a47c8"},"end_offset_ns":1395231,"outcome":"exhausted","pull":{"calls":2,"yielded":1,"exhausted":1,"failed":0,"cancelled":0,"closed":0,"duration_ns":1328258},"consumer_pull_gap":{"count":1,"duration_ns":16283},"close":{"calls":0,"returned":0,"failed":0,"cancelled":0,"duration_ns":0},"pending_consumer_yield":false}`
const modelSDKCancelled = `{"schema_version":1,"clock":{"emitter_id":"a341d8547fe7468193a67f1623f49e36","clock_domain":"jiuwen-model/a341d8547fe7468193a67f1623f49e36","origin_monotonic_ns":257047510664637,"origin_unix_ns":1793243052085129772,"anchor_before_monotonic_ns":257047510664471,"anchor_after_monotonic_ns":257047510664804},"start_offset_ns":3014328,"terminal_observed":true,"completeness":"complete","identity_status":"exact","observation_errors":[],"identity":{"native_trace_id":"b407470b1d40efe738b965b84cf119bf","native_span_id":"7a0ee8cd955e9ec6","llm_call_id":"77f7f7c1d8c74bf7ac03be8b77232e8e"},"end_offset_ns":4062877,"outcome":"cancelled","pull":{"calls":1,"yielded":0,"exhausted":0,"failed":0,"cancelled":1,"closed":0,"duration_ns":1022039},"consumer_pull_gap":{"count":0,"duration_ns":0},"close":{"calls":0,"returned":0,"failed":0,"cancelled":0,"duration_ns":0},"pending_consumer_yield":false}`
const modelSDKEarlyBreak = `{"schema_version":1,"clock":{"emitter_id":"a341d8547fe7468193a67f1623f49e36","clock_domain":"jiuwen-model/a341d8547fe7468193a67f1623f49e36","origin_monotonic_ns":257047510664637,"origin_unix_ns":1793243052085129772,"anchor_before_monotonic_ns":257047510664471,"anchor_after_monotonic_ns":257047510664804},"start_offset_ns":5558278,"terminal_observed":false,"completeness":"incomplete","identity_status":"exact","observation_errors":[],"identity":{"native_trace_id":"b407470b1d40efe738b965b84cf119bf","native_span_id":"102b4eaecf531a7d","llm_call_id":"9ca909c96e134948b56a1ecdc25fb57c"}}`

func modelObservationFixture(t *testing.T, raw string) (string, string, map[string]any, *JiuwenModelObservation) {
	t.Helper()
	var o JiuwenModelObservation
	if err := json.Unmarshal([]byte(raw), &o); err != nil || !o.Valid() {
		t.Fatalf("SDK fixture rejected: %v %+v", err, o)
	}
	root, directory, index := jiuwenSnapshotFixture(t)
	rows := index["spans"].([]map[string]any)
	rows = append(rows, map[string]any{"file": rows[0]["file"], "line": 3, "trace_id": o.Identity.Trace, "span_id": o.Identity.Span,
		"start_time_unix_nano": "1793000000000002123", "end_time_unix_nano": "1793000000000005123", "operation": "chat", "matched_attempt": true, "native_status_code": 1,
		"native_observation": map[string]any{"schema_version": 1, "semantic_role": "llm_call", "llm_call_id": o.Identity.Call, "streaming": true, "retained_event_count": 0}},
		map[string]any{"file": rows[0]["file"], "line": 4, "trace_id": o.Identity.Trace, "span_id": strings.Repeat("4", 16),
			"start_time_unix_nano": "1793000000000001123", "end_time_unix_nano": "1793000000000006123", "operation": "aries_model_stream_observation", "matched_attempt": true, "native_status_code": 1,
			"native_observation": map[string]any{"schema_version": 1, "semantic_role": "model_stream", "retained_event_count": 0}, "model_observation": &o, "forced_close": !*o.Terminal})
	if o.IsInvoke() {
		rows[2]["native_observation"].(map[string]any)["streaming"] = false
		rows[3]["operation"] = "aries_model_invoke_observation"
		rows[3]["native_observation"].(map[string]any)["semantic_role"] = "model_invoke"
		index["model_invoke_observation_expected"] = true
	}
	index["spans"], index["records_seen"], index["matched_spans"], index["model_observation_expected"] = rows, 4, 4, true
	writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
	return root, directory, index, &o
}

func modelObservationCoverage(t *testing.T, s AnalysisSnapshot) SourceCoverage {
	t.Helper()
	for _, c := range s.Coverage {
		if c.Source == "jiuwen_model_stream_observation" {
			return c
		}
	}
	t.Fatal("missing sampled-streaming denominator")
	return SourceCoverage{}
}

func TestJiuwenModelObservationRealSDKFixturesAndBothExports(t *testing.T) {
	for name, raw := range map[string]string{"exhausted": modelSDKExhausted, "cancelled": modelSDKCancelled, "early_break": modelSDKEarlyBreak} {
		t.Run(name, func(t *testing.T) {
			root, dir, _, o := modelObservationFixture(t, raw)
			s, err := BuildSnapshot(dir)
			if err != nil || s.IntegrityStatus != "complete" {
				t.Fatalf("valid business outcome not observation corruption: %v %+v", err, s.Diagnostics)
			}
			c := modelObservationCoverage(t, s)
			if c.ExpectedOperations == nil || *c.ExpectedOperations != 1 || c.Started != 1 {
				t.Fatal("wrong sampled streaming denominator", c)
			}
			if *o.Terminal && (c.Status != "complete" || c.Paired != 1) || !*o.Terminal && c.Status != "incomplete" {
				t.Fatal("terminal/completeness confused", c)
			}
			intervals := 0
			for _, i := range s.Intervals {
				if i.Category == "jiuwen_model_stream" {
					intervals++
					if !*o.Terminal || i.StartNS != *o.Start || i.EndNS != *o.End || i.Attributes["model_iterator_outcome"] != o.Outcome {
						t.Fatal("fabricated model lifecycle")
					}
				}
			}
			if *o.Terminal && intervals != 1 || !*o.Terminal && intervals != 0 {
				t.Fatal("accumulators became spans or forced close fabricated terminal")
			}
			trace, err := ProjectTraceDomain(s, "jiuwen-wall/run/occ")
			if err != nil {
				t.Fatal(err)
			}
			otlp, err := ProjectOTLP(s)
			if err != nil {
				t.Fatal(err)
			}
			var native *OTLPSpan
			for _, r := range otlp.Request.ResourceSpans {
				for _, scope := range r.ScopeSpans {
					for i := range scope.Spans {
						if scope.Spans[i].SpanID == strings.Repeat("4", 16) {
							native = &scope.Spans[i]
						}
					}
				}
			}
			if native == nil || len(native.Events) != 0 || native.StartTimeUnixNano != "1793000000000001123" {
				t.Fatal("native wall measurement rewritten")
			}
			want := map[string]any{}
			o.attributes(want)
			attrs, err := otlpAttributes(want)
			if err != nil {
				t.Fatal(err)
			}
			for _, attr := range attrs {
				found := false
				for _, got := range native.Attributes {
					found = found || reflect.DeepEqual(got, attr)
				}
				if !found {
					t.Fatal("OTLP missing observation attribute", attr.Key)
				}
			}
			found := false
			for _, event := range trace.Events {
				if event.Category == "native_span" && event.Args["native_span_id"] == strings.Repeat("4", 16) {
					found = true
					for k, v := range want {
						if !reflect.DeepEqual(v, event.Args[k]) {
							t.Fatal("Trace and OTLP disagree", k)
						}
					}
				}
			}
			if !found {
				t.Fatal("missing native trace observation")
			}
			if *o.Terminal {
				monotonic, err := ProjectTraceDomain(s, o.Clock.Domain)
				if err != nil {
					t.Fatal(err)
				}
				x := 0
				for _, event := range monotonic.Events {
					if event.Phase == "X" {
						x++
					}
				}
				if x != 1 {
					t.Fatal("bounded accumulator fabricated child spans")
				}
				if len(monotonic.Metadata.IdentityLinks) != 2 {
					t.Fatal("missing exact identity-only links", monotonic.Metadata.IdentityLinks)
				}
			}
			writeSummaryJSON(t, root, "snapshot.json", s)
			loaded, err := LoadSnapshot(filepath.Join(root, "snapshot.json"))
			if err != nil {
				t.Fatal(err)
			}
			after, err := ProjectOTLP(loaded)
			if err != nil || !reflect.DeepEqual(otlp, after) {
				t.Fatal("snapshot roundtrip changed model export", err)
			}
		})
	}
}

func TestJiuwenModelObservationMissingDuplicateConflictingAndPartial(t *testing.T) {
	for _, name := range []string{"missing", "duplicate", "wrong_call", "wrong_target", "foreign_attempt", "partial"} {
		t.Run(name, func(t *testing.T) {
			root, dir, index, o := modelObservationFixture(t, modelSDKExhausted)
			rows := index["spans"].([]map[string]any)
			switch name {
			case "missing":
				rows = rows[:3]
			case "duplicate":
				copy := map[string]any{}
				for k, v := range rows[3] {
					copy[k] = v
				}
				copy["span_id"], copy["line"] = strings.Repeat("5", 16), 5
				rows = append(rows, copy)
			case "wrong_call":
				o.Identity.Call = "another-native-call"
			case "wrong_target":
				rows[2]["native_observation"] = map[string]any{"schema_version": 1, "semantic_role": "other", "retained_event_count": 0}
			case "foreign_attempt":
				rows[2]["matched_attempt"] = false
				index["unassociated_spans"] = 1
			case "partial":
				o.Errors = []string{"header_hook_failed"}
				o.Completeness = "partial"
			}
			matched := len(rows)
			if name == "foreign_attempt" {
				matched--
			}
			index["spans"], index["records_seen"], index["matched_spans"] = rows, len(rows), matched
			writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
			s, err := BuildSnapshot(dir)
			if err != nil {
				t.Fatal("truthful gap should remain analyzable", err)
			}
			if modelObservationCoverage(t, s).Status != "incomplete" {
				t.Fatal("missing/conflicting/partial observation claimed complete")
			}
			if name != "partial" {
				for _, e := range s.Edges {
					if e.Kind == "model_call_identity" {
						t.Fatal("guessed exact link", e)
					}
				}
			}
		})
	}
}

func TestJiuwenModelObservationRequiredCountersAndClockValidation(t *testing.T) {
	for _, name := range []string{"counter_missing", "counter_negative", "counter_mismatch", "duration_over_lifecycle", "bad_clock", "missing_terminal", "incomplete_with_end", "bad_identity", "unknown_error", "false_complete"} {
		t.Run(name, func(t *testing.T) {
			var o JiuwenModelObservation
			if err := json.Unmarshal([]byte(modelSDKExhausted), &o); err != nil {
				t.Fatal(err)
			}
			switch name {
			case "counter_missing":
				o.Pull.Failed = nil
			case "counter_negative":
				*o.Pull.Failed = -1
			case "counter_mismatch":
				*o.Pull.Calls++
			case "duration_over_lifecycle":
				*o.Pull.Duration = *o.End - *o.Start + 1
			case "bad_clock":
				o.Clock.Domain = "jiuwen-provider/" + o.Clock.Emitter
			case "missing_terminal":
				o.Terminal = nil
			case "incomplete_with_end":
				*o.Terminal = false
				o.Completeness = "incomplete"
			case "bad_identity":
				o.Identity.Call = "not a safe id"
			case "unknown_error":
				o.Errors = []string{"PRIVATE_RAW_ERROR"}
			case "false_complete":
				*o.PendingYield = true
			}
			if o.Valid() {
				t.Fatal("invalid observation accepted")
			}
		})
	}
}

func TestJiuwenModelRequestExactIdentitySupportsRetries(t *testing.T) {
	root, dir, _, o := modelObservationFixture(t, modelSDKExhausted)
	events, index := boundaryFixture(t, root)
	for _, e := range events {
		e["route"] = "chat_completions"
		if e["event"] != "http_request_received" {
			e["native_llm_call_id"], e["native_llm_identity_status"] = o.Identity.Call, "exact"
		}
	}
	writeBoundaryFixture(t, root, events, index)
	writeSummaryJSON(t, root, "run-result.json", map[string]any{"run_id": "run", "attempts": []traceAttempt{{AttemptID: "run/occ", OccurrenceID: "occ", AgentSessionID: "jiuwen-session", ModelSessionID: "model"}}})
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err)
	}
	links := 0
	for _, e := range s.Edges {
		if e.Kind == "model_request_identity" {
			links++
			if !identityOnlyEdge(e.Kind) {
				t.Fatal("model HTTP link became clock alignment")
			}
		}
	}
	if links != 2 {
		t.Fatal("retry one-to-many exact relation lost", links)
	}
	otlp, err := ProjectOTLP(s)
	if err != nil {
		t.Fatal(err)
	}
	links = 0
	for _, r := range otlp.Request.ResourceSpans {
		for _, scope := range r.ScopeSpans {
			for _, span := range scope.Spans {
				for _, link := range span.Links {
					for _, a := range link.Attributes {
						if a.Key == "aries.edge_kind" && a.Value.StringValue != nil && *a.Value.StringValue == "model_request_identity" {
							links++
						}
					}
				}
			}
		}
	}
	if links != 2 {
		t.Fatal("OTLP identity links missing", links)
	}
}

func TestJiuwenModelRequestIdentityCannotChangeOrLeak(t *testing.T) {
	for _, name := range []string{"changed", "removed", "invalid_to_exact", "invalid_payload", "initial_received", "wrong_route"} {
		t.Run(name, func(t *testing.T) {
			root, dir := traceFixture(t)
			events, index := boundaryFixture(t, root)
			for _, e := range events {
				e["route"] = "chat_completions"
				if e["event"] != "http_request_received" {
					e["native_llm_call_id"], e["native_llm_identity_status"] = "native-call", "exact"
				}
			}
			switch name {
			case "changed":
				events[7]["native_llm_call_id"] = "another-call"
			case "removed":
				delete(events[7], "native_llm_call_id")
				delete(events[7], "native_llm_identity_status")
			case "invalid_to_exact":
				delete(events[3], "native_llm_call_id")
				events[3]["native_llm_identity_status"] = "invalid"
			case "invalid_payload":
				events[3]["native_llm_call_id"] = "PRIVATE RAW BODY"
			case "initial_received":
				events[0]["native_llm_call_id"], events[0]["native_llm_identity_status"] = "native-call", "exact"
			case "wrong_route":
				events[3]["route"] = "models"
			}
			writeBoundaryFixture(t, root, events, index)
			s, err := BuildSnapshot(dir)
			if err == nil || s.IntegrityStatus != "incomplete" {
				t.Fatal("conflicting model HTTP identity accepted")
			}
			for _, i := range s.Intervals {
				if i.Name == "model.http_request" {
					t.Fatal("invalid HTTP identities retained as exact")
				}
			}
		})
	}
}
