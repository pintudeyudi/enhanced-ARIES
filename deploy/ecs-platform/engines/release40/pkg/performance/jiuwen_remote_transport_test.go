package performance

import (
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"testing"
)

func jiuwenTransportFixture() map[string]any {
	ioStats := func(calls, bytes, duration, flushCalls, flushDuration int, eof bool) map[string]any {
		return map[string]any{"calls": calls, "bytes": bytes, "duration_ns": duration, "error_count": 0, "eof_observed": eof, "flush_calls": flushCalls, "flush_duration_ns": flushDuration}
	}
	phases := []map[string]any{}
	for _, phase := range []struct {
		name   string
		offset int
	}{
		{"request_started", 110}, {"get_conn", 115}, {"connect_start", 160}, {"connect_start", 150},
		{"connect_done", 180}, {"connect_done", 170}, {"got_conn", 190}, {"wrote_headers", 200},
		{"wrote_request", 250}, {"first_response_byte", 450}, {"response_headers", 500},
		{"copy_started", 600}, {"first_body_read", 650}, {"body_eof", 950}, {"copy_finished", 1000},
		{"connect_done", 1150}, // A callback after Bridge end is still inside the observer cutoff.
	} {
		row := map[string]any{"sequence": len(phases) + 1, "name": phase.name, "offset_ns": phase.offset}
		if phase.name == "got_conn" {
			row["reused"], row["was_idle"], row["idle_duration_ns"] = false, false, 0
		}
		phases = append(phases, row)
	}
	return map[string]any{"schema_version": 1, "clock_domain": "clock", "finalized_offset_ns": 1200,
		"httptrace_completion": jiuwenHTTPTraceCompletion, "phases": phases,
		"body_read": ioStats(3, 128, 200, 0, 0, true), "downstream_write": ioStats(1, 128, 100, 1, 20, false),
		"copy_finished": true, "copy_error": false}
}

func TestJiuwenBridgeTransportSnapshotPreservesCallbackEvidenceAndExports(t *testing.T) {
	root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
	transport := jiuwenTransportFixture()
	bridges[0]["transport_observation"] = transport
	writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err, s.Diagnostics)
	}
	byName := map[string]AnalysisInterval{}
	bridgeID := ""
	for _, interval := range s.Intervals {
		if interval.Category == jiuwenTransportCategory {
			byName[interval.Name] = interval
		}
		if interval.Category == "jiuwen_remote_bridge" {
			if interval.DurationNS != 1000 {
				t.Fatal("transport observation changed Bridge boundaries")
			}
			if interval.Attributes["invocation_id"] == "inv-a" {
				bridgeID = interval.ID
			} else if interval.Attributes["transport_observation_status"] != "not_collected" {
				t.Fatal("historical observation became zero")
			}
		}
	}
	window := byName["jiuwen.bridge.transport_observation"]
	if window.Attributes["terminal_diagnostics_status"] != "not_collected" {
		t.Fatal("historical terminal diagnostics were invented")
	}
	if len(byName) != 3 || window.StartNS != 100 || window.EndNS != 1200 || byName["jiuwen.bridge.http_do"].DurationNS != 390 || byName["jiuwen.bridge.response_copy"].DurationNS != 400 {
		t.Fatal("missing or fabricated transport intervals", byName)
	}
	if window.Attributes["http_do_measurement_status"] != "measured" || window.Attributes["response_copy_measurement_status"] != "measured" || window.Attributes["aggregation"] != "non_additive_observation_window" {
		t.Fatal("measurement boundaries or aggregation semantics lost")
	}
	parents, links := 0, 0
	for _, edge := range s.Edges {
		if edge.From != bridgeID {
			continue
		}
		if edge.Kind == "parent" {
			parents++
			if edge.To == window.ID {
				t.Fatal("late-callback observation became a synchronous Bridge child")
			}
		}
		if edge.Kind == "transport_observation_identity" {
			links++
		}
	}
	if parents != 2 || links != 1 {
		t.Fatal("precise transport relationships missing", parents, links)
	}
	phases := transport["phases"].([]map[string]any)
	points := []AnalysisEvent{}
	ids := map[string]bool{}
	for _, event := range s.Events {
		if !otlpTransportEvent(event.Name) {
			continue
		}
		if ids[event.ID] || event.SourceLine != 1 || event.ClockDomain != "clock" || event.Attributes["parent_analysis_operation_id"] != window.ID {
			t.Fatal("raw event identity or source changed", event)
		}
		ids[event.ID] = true
		points = append(points, event)
	}
	if len(points) != len(phases) {
		t.Fatal("repeated callbacks were collapsed")
	}
	for i, point := range points {
		if point.Sequence != uint64(i+1) || point.OffsetNS != int64(phases[i]["offset_ns"].(int)) {
			t.Fatal("concurrent callback order was rewritten")
		}
	}
	trace, err := ProjectTrace(s)
	if err != nil {
		t.Fatal(err)
	}
	instants := 0
	for _, event := range trace.Events {
		if event.Phase == "i" && otlpTransportEvent(event.Name) {
			instants++
		}
		if event.Phase == "s" && event.Name == "transport_observation_identity" {
			t.Fatal("observation identity invented a timeline flow")
		}
	}
	if instants != len(phases) {
		t.Fatal("Perfetto lost raw callbacks")
	}
	out, err := ProjectOTLP(s)
	if err != nil {
		t.Fatal(err)
	}
	if out.Manifest.SpanEventPolicy != "jiuwen-chat-provider-process-transport-worker-v4" {
		t.Fatal("transport event policy missing from export receipt")
	}
	for _, span := range otlpSpans(out) {
		switch span.Name {
		case "jiuwen.bridge.transport_observation":
			if span.ParentSpanID != "" || len(span.Links) != 1 || len(span.Events) != len(phases) {
				t.Fatal("OTLP lost observation link or repeated callbacks", span)
			}
			for i, event := range span.Events {
				if event.Name != points[i].Name || event.TimeUnixNano != strconv.FormatInt(summaryAnchor.UnixNano()+points[i].OffsetNS, 10) {
					t.Fatal("OTLP changed raw callback order or local timestamp")
				}
			}
		case "jiuwen.bridge.http_do", "jiuwen.bridge.response_copy":
			if span.ParentSpanID == "" {
				t.Fatal("OTLP lost exact Bridge parent")
			}
		}
	}
	writeSummaryJSON(t, root, "transport-snapshot.json", s)
	loaded, err := LoadSnapshot(filepath.Join(root, "transport-snapshot.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(root, "occ/bridge/remote-bridge-events.jsonl")); err != nil {
		t.Fatal(err)
	}
	reloaded, err := ProjectOTLP(loaded)
	if err != nil || !reflect.DeepEqual(out, reloaded) {
		t.Fatal("transport exporter reread source or changed detached evidence", err)
	}
}

func TestJiuwenBridgeTransportRejectsInvalidClockBoundariesAndCounters(t *testing.T) {
	for _, mode := range []string{"wrong-clock", "before-bridge", "after-finalize", "duplicate-sequence", "missing-offset", "duplicate-do-start", "reversed-do", "do-after-bridge", "missing-counter", "negative-counter", "nested-flush-too-long", "copy-error-mismatch", "eof-mismatch", "missing-reuse-status"} {
		t.Run(mode, func(t *testing.T) {
			root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
			transport := jiuwenTransportFixture()
			phases := transport["phases"].([]map[string]any)
			switch mode {
			case "wrong-clock":
				transport["clock_domain"] = "guest"
			case "before-bridge":
				phases[0]["offset_ns"] = 99
			case "after-finalize":
				phases[15]["offset_ns"] = 1201
			case "duplicate-sequence":
				phases[1]["sequence"] = 1
			case "missing-offset":
				delete(phases[0], "offset_ns")
			case "duplicate-do-start":
				phases[1]["name"] = "request_started"
			case "reversed-do":
				phases[0]["offset_ns"] = 550
			case "do-after-bridge":
				phases[10]["offset_ns"] = 1150
			case "missing-counter":
				delete(transport["body_read"].(map[string]any), "calls")
			case "negative-counter":
				transport["body_read"].(map[string]any)["duration_ns"] = -1
			case "nested-flush-too-long":
				transport["downstream_write"].(map[string]any)["flush_duration_ns"] = 101
			case "copy-error-mismatch":
				transport["copy_error"] = true
			case "eof-mismatch":
				transport["body_read"].(map[string]any)["eof_observed"] = false
			case "missing-reuse-status":
				delete(phases[6], "reused")
			}
			bridges[0]["transport_observation"] = transport
			writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
			s, err := BuildSnapshot(dir)
			if err == nil || s.IntegrityStatus != "incomplete" {
				t.Fatal("invalid transport evidence accepted", s.Diagnostics)
			}
		})
	}
}

func TestJiuwenBridgeTransportMissingBoundaryRemainsUnknown(t *testing.T) {
	root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
	transport := jiuwenTransportFixture()
	phases := transport["phases"].([]map[string]any)
	phases = append(phases[:10], phases[11:]...) // Do end was not recorded; never substitute first response byte.
	for i := range phases {
		phases[i]["sequence"] = i + 1
	}
	transport["phases"] = phases
	bridges[0]["transport_observation"] = transport
	writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err, s.Diagnostics)
	}
	for _, interval := range s.Intervals {
		if interval.Name == "jiuwen.bridge.http_do" {
			t.Fatal("missing Do boundary was inferred")
		}
		if interval.Name == "jiuwen.bridge.transport_observation" && interval.Attributes["http_do_measurement_status"] != "incomplete" {
			t.Fatal("missing boundary became measured zero")
		}
	}
}

func TestJiuwenBridgeTransportFailedDoDoesNotInventCopy(t *testing.T) {
	root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
	transport := jiuwenTransportFixture()
	transport["phases"] = []map[string]any{{"sequence": 1, "name": "request_started", "offset_ns": 110}, {"sequence": 2, "name": "request_failed", "offset_ns": 900, "failed": true}}
	for _, field := range []string{"body_read", "downstream_write"} {
		transport[field] = map[string]any{"calls": 0, "bytes": 0, "duration_ns": 0, "error_count": 0, "eof_observed": false, "flush_calls": 0, "flush_duration_ns": 0}
	}
	transport["copy_finished"] = false
	bridges[0]["transport_observation"] = transport
	bridges[0]["http_status"], bridges[0]["transport_complete"] = 0, false
	writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err, s.Diagnostics)
	}
	found := false
	for _, interval := range s.Intervals {
		if interval.Name == "jiuwen.bridge.response_copy" {
			t.Fatal("failed Do acquired a fabricated Copy interval")
		}
		if interval.Name == "jiuwen.bridge.http_do" {
			found = true
			if interval.Outcome != "failed" || interval.DurationNS != 790 {
				t.Fatal("failed request measurement lost")
			}
		}
	}
	if !found {
		t.Fatal("failed Do disappeared")
	}
}

func TestProjectOTLPTransportEventsRequireExactObservationParent(t *testing.T) {
	for _, test := range []struct {
		name, reason string
		change       func(*AnalysisSnapshot)
	}{
		{"wrong parent", "parent_not_exact_transport_observation", func(s *AnalysisSnapshot) { s.Intervals[0].Name = "jiuwen.bridge.forwarding" }},
		{"wrong identity", "transport_identity_mismatch", func(s *AnalysisSnapshot) { s.Events[0].ToolCallID = "foreign" }},
		{"wrong clock", "parent_interval_not_found_in_clock_domain", func(s *AnalysisSnapshot) { s.Events[0].ClockDomain = "guest" }},
		{"after cutoff", "event_outside_parent_interval", func(s *AnalysisSnapshot) { s.Events[0].OffsetNS = s.Intervals[0].EndNS + 1 }},
		{"duplicate event", "duplicate_transport_event_id", func(s *AnalysisSnapshot) { s.Events = append(s.Events, s.Events[0]) }},
	} {
		t.Run(test.name, func(t *testing.T) {
			s := otlpFixture(t)
			s.Intervals[0].Name, s.Intervals[0].Category = "jiuwen.bridge.transport_observation", jiuwenTransportCategory
			s.Events = []AnalysisEvent{{AnalysisIdentity: s.Intervals[0].AnalysisIdentity, ID: "transport-event", Name: "jiuwen.bridge.transport.connect_done", Category: jiuwenTransportCategory,
				ClockDomain: s.Intervals[0].ClockDomain, OffsetNS: s.Intervals[0].StartNS, Sequence: 1, EvidenceRef: "events", SourceLine: 1, Scope: jiuwenTransportScope,
				Attributes: map[string]any{"parent_analysis_operation_id": s.Intervals[0].ID, "phase_sequence": 1}}}
			test.change(&s)
			out, err := ProjectOTLP(sealOTLPFixture(t, s))
			if err != nil {
				t.Fatal(err)
			}
			if out.Manifest.ExcludedInstantEventCounts[test.reason] != 1 || out.Manifest.UnassociatedInstantEventCount != 1 {
				t.Fatal("invalid transport association silently accepted", out.Manifest)
			}
		})
	}
}
