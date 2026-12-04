package performance

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

func jiuwenProviderTransportFixture() map[string]any {
	phases := []map[string]any{}
	for _, point := range []struct {
		name   string
		offset int
	}{
		{"request_start", 21}, {"connection_queued_start", 21}, {"connection_queued_end", 22},
		{"connection_create_start", 22}, {"dns_cache_miss", 22}, {"dns_resolvehost_start", 23},
		{"dns_resolvehost_end", 24}, {"connection_create_end", 25}, {"request_headers_sent", 26},
		{"request_chunk_sent", 27}, {"request_end", 29},
	} {
		phases = append(phases, map[string]any{"sequence": len(phases) + 1, "name": point.name, "offset_ns": point.offset})
	}
	return map[string]any{"schema_version": 1, "completion": jiuwenProviderTransportCompletion, "recording_errors": 0, "phases": phases}
}

func jiuwenProviderTransportIndex(t *testing.T) (string, string, map[string]any, map[string]any, map[string]any) {
	t.Helper()
	root, dir, index := jiuwenProviderFixture(t)
	provider := index["spans"].([]any)[2].(map[string]any)["provider_observation"].(map[string]any)
	transport := jiuwenProviderTransportFixture()
	provider["transport_observation"] = transport
	return root, dir, index, provider, transport
}

func TestJiuwenProviderTransportExactBoundariesAndDetachedExports(t *testing.T) {
	root, dir, index, _, transport := jiuwenProviderTransportIndex(t)
	writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err, s.Diagnostics)
	}
	want := map[string]int64{"before_submit": 10, "submission_to_headers": 10, "response_to_first_frame": 10, "frame_consumption": 50, "protocol_cleanup": 10, "http_request": 8, "connection_queue": 1, "connection_create": 3, "dns_resolve": 1, "headers_callback_to_response_headers": 3}
	parentID := ""
	for _, interval := range s.Intervals {
		if interval.Name == "jiuwen.provider.request" && interval.Attributes["invocation_id"] == "inv-a" {
			parentID = interval.ID
			if interval.StartNS != 10 || interval.EndNS != 100 || interval.DurationNS != 90 {
				t.Fatal("old Provider timing changed", interval)
			}
		}
		if interval.Category == jiuwenProviderTransportCategory {
			name := strings.TrimPrefix(interval.Name, "jiuwen.provider.")
			duration, exists := want[name]
			if !exists || duration != interval.DurationNS || interval.ClockDomain != "jiuwen-provider/provider" || interval.Attributes["aggregation"] != "nested_interval_not_additional_latency" {
				t.Fatal("wrong phase", interval)
			}
			delete(want, name)
		}
	}
	if len(want) != 0 || parentID == "" {
		t.Fatal("missing measured stages", want)
	}
	points := []AnalysisEvent{}
	for _, event := range s.Events {
		if event.Category == jiuwenProviderTransportCategory {
			points = append(points, event)
		}
	}
	if len(points) != len(transport["phases"].([]map[string]any)) {
		t.Fatal("callback evidence lost")
	}
	for i, event := range points {
		if event.Sequence != uint64(i+1) || event.Attributes["parent_analysis_operation_id"] != parentID {
			t.Fatal("callback identity changed", event)
		}
	}
	trace, err := ProjectTraceDomain(s, "jiuwen-provider/provider")
	if err != nil {
		t.Fatal(err)
	}
	instants := 0
	for _, event := range trace.Events {
		if event.Category == jiuwenProviderTransportCategory && event.Phase == "i" {
			instants++
		}
	}
	if instants != len(points) {
		t.Fatal("Perfetto callback count", instants)
	}
	out, err := ProjectOTLP(s)
	if err != nil {
		t.Fatal(err)
	}
	matched := 0
	for _, span := range otlpSpans(out) {
		id, ok := otlpAttribute(span.Attributes, "aries.operation_id")
		if !ok || id.StringValue == nil || *id.StringValue != parentID {
			continue
		}
		if len(span.Events) != len(points)+4 {
			t.Fatal("OTLP changed old four phases or lost callbacks", len(span.Events))
		}
		for _, event := range span.Events {
			if !otlpProviderTransportEvent(event.Name) {
				continue
			}
			point := points[matched]
			id, ok := otlpAttribute(event.Attributes, "aries.event_id")
			if !ok || id.StringValue == nil || *id.StringValue != point.ID || event.Name != point.Name || event.TimeUnixNano != strconv.FormatInt(summaryAnchor.UnixNano()+point.OffsetNS, 10) {
				t.Fatal("OTLP callback time or identity changed", event)
			}
			matched++
		}
	}
	if matched != len(points) {
		t.Fatal("OTLP callback count", matched)
	}
	writeSummaryJSON(t, root, "provider-transport-snapshot.json", s)
	loaded, err := LoadSnapshot(filepath.Join(root, "provider-transport-snapshot.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err = os.Remove(filepath.Join(root, "occ/harness/native-spans-index.json")); err != nil {
		t.Fatal(err)
	}
	again, err := ProjectOTLP(loaded)
	if err != nil || !reflect.DeepEqual(out, again) {
		t.Fatal("export changed after detached snapshot load", err)
	}
}

func TestJiuwenProviderTransportRepeatsRemainPointsNotGuessedConnections(t *testing.T) {
	root, dir, index, _, transport := jiuwenProviderTransportIndex(t)
	transport["phases"] = []map[string]any{
		{"sequence": 1, "name": "request_start", "offset_ns": 21},
		{"sequence": 2, "name": "connection_create_start", "offset_ns": 22},
		{"sequence": 3, "name": "connection_create_end", "offset_ns": 23},
		{"sequence": 4, "name": "request_headers_sent", "offset_ns": 24},
		{"sequence": 5, "name": "request_chunk_sent", "offset_ns": 24},
		{"sequence": 6, "name": "request_redirect", "offset_ns": 25},
		{"sequence": 7, "name": "connection_create_start", "offset_ns": 26},
		{"sequence": 8, "name": "connection_create_end", "offset_ns": 27},
		{"sequence": 9, "name": "request_headers_sent", "offset_ns": 28},
		{"sequence": 10, "name": "request_chunk_sent", "offset_ns": 28},
		{"sequence": 11, "name": "request_end", "offset_ns": 29},
	}
	writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err, s.Diagnostics)
	}
	for _, interval := range s.Intervals {
		if interval.Name == "jiuwen.provider.connection_create" || interval.Name == "jiuwen.provider.headers_callback_to_response_headers" {
			t.Fatal("ambiguous connection was paired", interval)
		}
		if interval.Name == "jiuwen.provider.request" && interval.Attributes["invocation_id"] == "inv-a" {
			status := interval.Attributes["transport_phase_measurement_status"].(map[string]string)
			if status["connection_create"] != "ambiguous" || status["headers_callback_to_response_headers"] != "ambiguous" || status["http_request"] != "measured" {
				t.Fatal(status)
			}
		}
	}
	out, err := ProjectOTLP(s)
	if err != nil {
		t.Fatal(err)
	}
	repeats := 0
	for _, span := range otlpSpans(out) {
		for _, event := range span.Events {
			if event.Name == "jiuwen.provider.transport.request_chunk_sent" {
				repeats++
			}
		}
	}
	if repeats != 2 {
		t.Fatal("repeated callback deduplicated", repeats)
	}
}

func TestJiuwenProviderTransportMissingFailureAndLegacy(t *testing.T) {
	for _, mode := range []string{"legacy", "missing_end", "cancelled", "body_cancelled", "observation_error"} {
		t.Run(mode, func(t *testing.T) {
			root, dir, index, provider, transport := jiuwenProviderTransportIndex(t)
			switch mode {
			case "legacy":
				delete(provider, "transport_observation")
			case "missing_end":
				transport["phases"] = transport["phases"].([]map[string]any)[:10]
			case "observation_error":
				transport["recording_errors"] = 1
			case "body_cancelled":
				provider["outcome"] = "cancelled"
				provider["phases"] = provider["phases"].([]map[string]any)[:3]
				index["spans"].([]any)[2].(map[string]any)["native_status_code"] = 2
			case "cancelled":
				provider["outcome"] = "cancelled"
				provider["phases"] = provider["phases"].([]map[string]any)[:1]
				index["spans"].([]any)[2].(map[string]any)["native_status_code"] = 2
				transport["phases"] = []map[string]any{{"sequence": 1, "name": "request_start", "offset_ns": 21}, {"sequence": 2, "name": "connection_create_start", "offset_ns": 22}, {"sequence": 3, "name": "request_exception", "offset_ns": 29, "failed": true}}
			}
			writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
			s, err := BuildSnapshot(dir)
			if err != nil {
				t.Fatal(err, s.Diagnostics)
			}
			found := false
			for _, interval := range s.Intervals {
				if interval.Name == "jiuwen.provider.http_request" {
					found = true
					if mode == "legacy" || mode == "missing_end" {
						t.Fatal("unrecorded request duration inferred")
					}
					if mode == "cancelled" && (interval.Outcome != "failed" || interval.DurationNS != 8) {
						t.Fatal(interval)
					}
					if mode == "body_cancelled" && interval.Outcome != "observed" {
						t.Fatal("later body cancellation rewrote header request outcome", interval)
					}
				}
				if mode == "cancelled" && (interval.Name == "jiuwen.provider.protocol_cleanup" || interval.Name == "jiuwen.provider.connection_create") {
					t.Fatal("cancel invented completion", interval)
				}
			}
			if (mode == "cancelled" || mode == "body_cancelled" || mode == "observation_error") && !found {
				t.Fatal("recorded request missing")
			}
			coverageFound := false
			for _, c := range s.Coverage {
				if c.Source == "jiuwen_provider_transport" {
					coverageFound = true
					if c.ExpectedOperations == nil || *c.ExpectedOperations != 1 {
						t.Fatal("legacy providers entered new denominator", c)
					}
					if (mode == "cancelled" || mode == "body_cancelled") && c.Status == "incomplete" {
						t.Fatal("business cancellation became observation failure", c)
					}
					if (mode == "missing_end" || mode == "observation_error") && c.Status != "incomplete" {
						t.Fatal("partial instrumentation looked complete", c)
					}
				}
			}
			if coverageFound == (mode == "legacy") {
				t.Fatal("optional declaration compatibility", mode)
			}
		})
	}
}

func TestJiuwenProviderTransportRejectsInvalidPhaseContract(t *testing.T) {
	for _, mode := range []string{"before_start", "after_exit", "backwards", "sequence", "missing_offset", "missing_errors", "missing_completion", "unknown_callback", "false_exception", "unexpected_failure"} {
		t.Run(mode, func(t *testing.T) {
			root, dir, index, _, transport := jiuwenProviderTransportIndex(t)
			phases := transport["phases"].([]map[string]any)
			switch mode {
			case "before_start":
				phases[0]["offset_ns"] = 9
			case "after_exit":
				phases[len(phases)-1]["offset_ns"] = 101
			case "backwards":
				phases[1]["offset_ns"] = 20
			case "sequence":
				phases[1]["sequence"] = 1
			case "missing_offset":
				delete(phases[1], "offset_ns")
			case "missing_errors":
				delete(transport, "recording_errors")
			case "missing_completion":
				delete(transport, "completion")
			case "unknown_callback":
				phases[1]["name"] = "PRIVATE_URL_OR_HEADER"
			case "false_exception":
				phases[len(phases)-1]["name"] = "request_exception"
				phases[len(phases)-1]["failed"] = false
			case "unexpected_failure":
				phases[1]["failed"] = false
			}
			writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
			s, err := BuildSnapshot(dir)
			if err == nil || s.IntegrityStatus != "incomplete" {
				t.Fatal("invalid transport accepted", mode, s.Diagnostics)
			}
			raw, _ := json.Marshal(s)
			if strings.Contains(string(raw), "PRIVATE_URL_OR_HEADER") {
				t.Fatal("unknown raw callback leaked")
			}
		})
	}
}

func TestJiuwenProviderTransportRecordedSDKDelayAttribution(t *testing.T) {
	var cases []struct {
		Case        string                     `json:"case"`
		Observation *JiuwenProviderObservation `json:"observation"`
	}
	if err := json.Unmarshal([]byte(jiuwenProviderRecordedObservations), &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) != 4 {
		t.Fatal("recorded fixture cases missing")
	}
	for _, fixture := range cases {
		t.Run(fixture.Case, func(t *testing.T) {
			p := fixture.Observation
			if !p.Valid() {
				t.Fatal("real producer contract rejected")
			}
			a := traceAttempt{AttemptID: "run/occ"}
			identity := AnalysisIdentity{AttemptID: a.AttemptID}
			span := AnalysisNativeSpan{ID: "recorded-provider", AnalysisIdentity: identity, Provider: p, EvidenceRef: "recorded-safe-fixture", SourceLine: 1}
			parentID := stableAnalysisID("jiuwen-provider", a.AttemptID, p.Invocation)
			s := AnalysisSnapshot{NativeSpans: []AnalysisNativeSpan{span}, Intervals: []AnalysisInterval{{ID: parentID, Name: "jiuwen.provider.request", Category: "jiuwen_remote_provider", ClockDomain: p.Clock.Domain, StartNS: p.Start, EndNS: p.End, DurationNS: p.End - p.Start, AnalysisIdentity: identity, Attributes: map[string]any{}}}}
			point := func(name string, offset int64) {
				event := analysisEvent(span.EvidenceRef, 1, name, "jiuwen_remote_provider", p.Clock.Domain, jiuwenProviderScope, offset, identity, nil)
				event.ID = stableAnalysisID("jiuwen-provider-event", span.ID, name)
				s.Events = append(s.Events, event)
			}
			point("operation_started", p.Start)
			point("operation_finished", p.End)
			for _, phase := range p.Phases {
				point("jiuwen.provider."+phase.Name, phase.Offset)
			}
			s.jiuwenProviderTransports(a)
			if len(s.Diagnostics) != 0 {
				t.Fatal(s.Diagnostics)
			}
			intervals := map[string]AnalysisInterval{}
			for _, interval := range s.Intervals {
				intervals[strings.TrimPrefix(interval.Name, "jiuwen.provider.")] = interval
			}
			http := intervals["http_request"]
			if http.ID == "" {
				t.Fatal("real HTTP boundary pair lost")
			}
			if fixture.Case == "cancelled" {
				if http.Outcome != "failed" || intervals["protocol_cleanup"].ID != "" {
					t.Fatal("cancelled request became successful protocol completion")
				}
			} else {
				total := int64(0)
				for _, name := range []string{"before_submit", "submission_to_headers", "response_to_first_frame", "frame_consumption", "protocol_cleanup"} {
					interval := intervals[name]
					if interval.ID == "" {
						t.Fatal("recorded lifecycle boundary missing", name)
					}
					total += interval.DurationNS
				}
				if total != p.End-p.Start {
					t.Fatal("non-overlapping lifecycle boundaries did not reconcile", total, p.End-p.Start)
				}
				phase := map[string]string{"service": "submission_to_headers", "body": "response_to_first_frame", "consumer": "frame_consumption"}[fixture.Case]
				if intervals[phase].DurationNS < 50_000_000 {
					t.Fatal("recorded controlled delay moved to wrong phase", fixture.Case, intervals[phase])
				}
				if fixture.Case != "service" && http.DurationNS >= 50_000_000 {
					t.Fatal("body or consumer time was labeled response-header wait", http)
				}
			}
			callbacks := 0
			for _, event := range s.Events {
				if event.Category != jiuwenProviderTransportCategory {
					continue
				}
				raw := p.Transport.Phases[callbacks]
				if event.Sequence != raw.Sequence || event.OffsetNS != *raw.Offset || event.Name != "jiuwen.provider.transport."+raw.Name || event.Attributes["parent_analysis_operation_id"] != parentID {
					t.Fatal("real callback identity/time changed", event)
				}
				callbacks++
			}
			if callbacks != len(p.Transport.Phases) {
				t.Fatal("real callback lost")
			}
		})
	}
}

// Observations from the pinned aiohttp 3.14.3 real SDK controlled-service tests.
// Sources: provider-fixtures.json SHA-256 3f434f4a761163220503b3d986788e5a2ad640c95832a0765e0b7b9531c998fc;
// provider-cancel-fixture.json SHA-256 a3c5914228ead4919026a0491f15f4a6c2b5dd7874efd4d931d89b41d62f99cb.
// Only safe observation objects are retained; the surrounding snapshot fixture is synthetic.
const jiuwenProviderRecordedObservations = `[{"case":"service","observation":{"schema_version":1,"invocation_id":"8528987aa3954ab4967a7d6b3d18ac5c","operation":{"kind":"fs","method":"read_file"},"clock":{"emitter_id":"7e65dce4203f40f38e9ed4373c571f96","clock_domain":"jiuwen-provider/7e65dce4203f40f38e9ed4373c571f96","origin_monotonic_ns":259627070295531,"origin_unix_ns":1793245631644760817,"anchor_before_monotonic_ns":259627070295028,"anchor_after_monotonic_ns":259627070296035},"start_offset_ns":232458280,"phases":[{"name":"http_submit","offset_ns":232932075},{"name":"response_headers","offset_ns":298442337},{"name":"first_frame","offset_ns":298494160},{"name":"terminal_frame","offset_ns":298648455}],"transport_observation":{"schema_version":1,"phases":[{"sequence":1,"name":"request_start","offset_ns":233061356},{"sequence":2,"name":"connection_create_start","offset_ns":233450081},{"sequence":3,"name":"connection_create_end","offset_ns":235580381},{"sequence":4,"name":"request_headers_sent","offset_ns":235825747},{"sequence":5,"name":"request_chunk_sent","offset_ns":236033804},{"sequence":6,"name":"request_end","offset_ns":298419287}],"recording_errors":0,"completion":"callbacks_observed_until_provider_exit_later_callbacks_unknown"},"end_offset_ns":299805045,"outcome":"returned"}},{"case":"body","observation":{"schema_version":1,"invocation_id":"9d3dc3d04c2c42138fefd9d261a86443","operation":{"kind":"fs","method":"read_file"},"clock":{"emitter_id":"7e65dce4203f40f38e9ed4373c571f96","clock_domain":"jiuwen-provider/7e65dce4203f40f38e9ed4373c571f96","origin_monotonic_ns":259627070295531,"origin_unix_ns":1793245631644760817,"anchor_before_monotonic_ns":259627070295028,"anchor_after_monotonic_ns":259627070296035},"start_offset_ns":300386037,"phases":[{"name":"http_submit","offset_ns":300877471},{"name":"response_headers","offset_ns":305162498},{"name":"first_frame","offset_ns":366444956},{"name":"terminal_frame","offset_ns":366599035}],"transport_observation":{"schema_version":1,"phases":[{"sequence":1,"name":"request_start","offset_ns":300979440},{"sequence":2,"name":"connection_create_start","offset_ns":301222806},{"sequence":3,"name":"connection_create_end","offset_ns":303438098},{"sequence":4,"name":"request_headers_sent","offset_ns":303648424},{"sequence":5,"name":"request_chunk_sent","offset_ns":303896538},{"sequence":6,"name":"request_end","offset_ns":305145826}],"recording_errors":0,"completion":"callbacks_observed_until_provider_exit_later_callbacks_unknown"},"end_offset_ns":367722430,"outcome":"returned"}},{"case":"consumer","observation":{"schema_version":1,"invocation_id":"e2f9850ab1724dd6b37267e4a2b745ea","operation":{"kind":"fs","method":"read_file"},"clock":{"emitter_id":"7e65dce4203f40f38e9ed4373c571f96","clock_domain":"jiuwen-provider/7e65dce4203f40f38e9ed4373c571f96","origin_monotonic_ns":259627070295531,"origin_unix_ns":1793245631644760817,"anchor_before_monotonic_ns":259627070295028,"anchor_after_monotonic_ns":259627070296035},"start_offset_ns":368337417,"phases":[{"name":"http_submit","offset_ns":368808842},{"name":"response_headers","offset_ns":373617831},{"name":"first_frame","offset_ns":373658438},{"name":"terminal_frame","offset_ns":434308299}],"transport_observation":{"schema_version":1,"phases":[{"sequence":1,"name":"request_start","offset_ns":368933845},{"sequence":2,"name":"connection_create_start","offset_ns":369181909},{"sequence":3,"name":"connection_create_end","offset_ns":371405536},{"sequence":4,"name":"request_headers_sent","offset_ns":371613294},{"sequence":5,"name":"request_chunk_sent","offset_ns":371843835},{"sequence":6,"name":"request_end","offset_ns":373602678}],"recording_errors":0,"completion":"callbacks_observed_until_provider_exit_later_callbacks_unknown"},"end_offset_ns":435548460,"outcome":"returned"}},{"case":"cancelled","observation":{"schema_version":1,"invocation_id":"96b48d96518f401c908b027bd7614573","operation":{"kind":"fs","method":"read_file"},"clock":{"emitter_id":"7e65dce4203f40f38e9ed4373c571f96","clock_domain":"jiuwen-provider/7e65dce4203f40f38e9ed4373c571f96","origin_monotonic_ns":259627070295531,"origin_unix_ns":1793245631644760817,"anchor_before_monotonic_ns":259627070295028,"anchor_after_monotonic_ns":259627070296035},"start_offset_ns":13608,"phases":[{"name":"http_submit","offset_ns":1215338}],"transport_observation":{"schema_version":1,"phases":[{"sequence":1,"name":"request_start","offset_ns":1412043},{"sequence":2,"name":"connection_create_start","offset_ns":1972663},{"sequence":3,"name":"connection_create_end","offset_ns":5060469},{"sequence":4,"name":"request_headers_sent","offset_ns":5299323},{"sequence":5,"name":"request_chunk_sent","offset_ns":5791739},{"sequence":6,"name":"request_exception","offset_ns":8041413,"failed":true}],"recording_errors":0,"completion":"callbacks_observed_until_provider_exit_later_callbacks_unknown"},"end_offset_ns":17380950,"outcome":"cancelled"}}]`
