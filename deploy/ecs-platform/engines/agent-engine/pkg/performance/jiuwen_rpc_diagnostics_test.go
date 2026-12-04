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

func jiuwenRPCSnapshotFixture(t *testing.T, streaming bool) AnalysisSnapshot {
	t.Helper()
	root, dir, index := jiuwenProviderFixture(t)
	method := "execute_cmd"
	if streaming {
		method += "_stream"
	}
	for _, value := range index["spans"].([]any) {
		row := value.(map[string]any)
		observation, ok := row["provider_observation"].(map[string]any)
		if !ok || observation["invocation_id"] != "inv-a" {
			continue
		}
		observation["operation"].(map[string]any)["method"] = method
		observation["end_offset_ns"] = 1000
		for i, stamp := range []int{20, 60, 120, 900} {
			observation["phases"].([]map[string]any)[i]["offset_ns"] = stamp
		}
	}
	writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
	for _, file := range []string{"remote-bridge-events.jsonl", "remote-worker-events.jsonl"} {
		path := filepath.Join(root, "occ/bridge", file)
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		rows := []map[string]any{}
		for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
			var row map[string]any
			if err := json.Unmarshal([]byte(line), &row); err != nil {
				t.Fatal(err)
			}
			if row["invocation_id"] == "inv-a" {
				row["operation"].(map[string]any)["method"] = method
				if row["event"] == "invocation_terminal" {
					row["worker_observation"] = jiuwenWorkerObservationFixture(streaming, false)
				}
			}
			rows = append(rows, row)
		}
		writeTraceEvents(t, path, rows)
	}
	snapshot, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err, snapshot.Diagnostics)
	}
	return snapshot
}

func rpcProvider(t *testing.T, s *AnalysisSnapshot) *AnalysisInterval {
	t.Helper()
	for i := range s.Intervals {
		row := &s.Intervals[i]
		if row.Name == "jiuwen.provider.request" && row.Attributes["invocation_id"] == "inv-a" {
			return row
		}
	}
	t.Fatal("provider missing")
	return nil
}

func TestJiuwenRPCResidualUsesCausalWindowsAndTypedExports(t *testing.T) {
	for _, streaming := range []bool{false, true} {
		mode := "ordinary"
		if streaming {
			mode = "streaming"
		}
		t.Run(mode, func(t *testing.T) {
			s := jiuwenRPCSnapshotFixture(t, streaming)
			intervals, events, edges := len(s.Intervals), len(s.Events), len(s.Edges)
			s.jiuwenRPCDiagnostics(traceAttempt{AttemptID: "run/occ"})
			p := rpcProvider(t, &s)
			for field, expected := range map[string]any{"status": "estimated", "mode": mode,
				"provider_window_ns": int64(880), "worker_main_window_ns": int64(110), "residual_ns": int64(770)} {
				if p.Attributes[jiuwenRPCDiagnosticPrefix+field] != expected {
					t.Fatal(field, p.Attributes)
				}
			}
			if intervals != len(s.Intervals) || events != len(s.Events) || edges != len(s.Edges) || p.DurationNS != 990 {
				t.Fatal("diagnostic changed an existing window or invented timeline records")
			}
			for _, row := range s.Intervals {
				if row.Name == p.Name && row.ID != p.ID && row.Attributes[jiuwenRPCDiagnosticPrefix+"reason"] != "worker_phase_not_collected" {
					t.Fatal("historical missing phases became a measurement", row)
				}
			}
			// A distant Worker clock origin and much later terminal do not alter
			// the duration subtraction: the end-frame *start* is the causal bound.
			trace, err := ProjectTraceDomain(s, p.ClockDomain)
			if err != nil {
				t.Fatal(err)
			}
			found := false
			for _, event := range trace.Events {
				if event.Phase == "s" {
					t.Fatal("diagnostic invented cross-domain flow")
				}
				if event.Phase == "X" && event.Args["operation_id"] == p.ID {
					found = true
					for key, value := range p.Attributes {
						if strings.HasPrefix(key, jiuwenRPCDiagnosticPrefix) && !reflect.DeepEqual(event.Args[key], value) {
							t.Fatal("Perfetto diagnostic changed", key, event.Args[key], value)
						}
					}
				}
			}
			if !found {
				t.Fatal("Provider Trace missing")
			}
			otlp, err := ProjectOTLP(s)
			if err != nil {
				t.Fatal(err)
			}
			found = false
			for _, span := range otlpSpans(otlp) {
				id, exists := otlpAttribute(span.Attributes, "aries.operation_id")
				if !exists || id.StringValue == nil || *id.StringValue != p.ID {
					continue
				}
				found = true
				for key, want := range p.Attributes {
					if !strings.HasPrefix(key, jiuwenRPCDiagnosticPrefix) {
						continue
					}
					value, exists := otlpAttribute(span.Attributes, "aries."+key)
					if !exists {
						t.Fatal("OTLP diagnostic missing", key)
					}
					switch v := want.(type) {
					case string:
						if value.StringValue == nil || *value.StringValue != v {
							t.Fatal(key, value)
						}
					case int64:
						if value.IntValue == nil || *value.IntValue != strconv.FormatInt(v, 10) {
							t.Fatal("nanoseconds became JSON/string or float", key, value)
						}
					case int:
						if value.IntValue == nil || *value.IntValue != strconv.Itoa(v) {
							t.Fatal(key, value)
						}
					case bool:
						if value.BoolValue == nil || *value.BoolValue != v {
							t.Fatal(key, value)
						}
					default:
						t.Fatal("diagnostic is not scalar", key)
					}
				}
			}
			if !found {
				t.Fatal("Provider OTLP missing")
			}
		})
	}
}

func TestJiuwenRPCResidualRejectsUnprovenEnclosure(t *testing.T) {
	for _, test := range []struct {
		name, reason string
		mutate       func(*AnalysisSnapshot)
	}{
		{"missing_terminal", "missing_or_ambiguous_protocol_checkpoint", func(s *AnalysisSnapshot) {
			for i := range s.Events {
				if s.Events[i].Name == "jiuwen.provider.terminal_frame" && s.Events[i].Attributes["invocation_id"] == "inv-a" {
					s.Events = append(s.Events[:i], s.Events[i+1:]...)
					return
				}
			}
		}},
		{"duplicate_end_attempt", "missing_or_ambiguous_protocol_checkpoint", func(s *AnalysisSnapshot) {
			for _, e := range s.Events {
				if e.Name == "jiuwen.worker.phase.end_frame_started" {
					e.ID += "-retry"
					s.Events = append(s.Events, e)
					return
				}
			}
		}},
		{"conflicting_identity", "conflicting_rpc_identity_or_operation", func(s *AnalysisSnapshot) {
			for i := range s.Intervals {
				if s.Intervals[i].Name == "jiuwen.worker.native_operation_request" && s.Intervals[i].Attributes["invocation_id"] == "inv-a" {
					s.Intervals[i].ToolCallID = "different-call"
				}
			}
		}},
		{"different_attempt", "missing_or_ambiguous_bridge_worker_invocation", func(s *AnalysisSnapshot) {
			for i := range s.Intervals {
				if s.Intervals[i].Name == "jiuwen.worker.native_operation_request" && s.Intervals[i].Attributes["invocation_id"] == "inv-a" {
					s.Intervals[i].AttemptID = "run/other"
				}
			}
		}},
		{"identity_edge_missing", "missing_or_ambiguous_exact_identity_edge", func(s *AnalysisSnapshot) {
			id := rpcProvider(t, s).ID
			for i := range s.Edges {
				if s.Edges[i].From == id && s.Edges[i].Kind == "provider_invocation_identity" {
					s.Edges[i].Correlation = "unknown"
				}
			}
		}},
		{"consumer_cancelled", "provider_or_worker_not_returned", func(s *AnalysisSnapshot) { rpcProvider(t, s).Outcome = "canceled" }},
		{"end_write_failed", "end_frame_attempt_not_unique_success", func(s *AnalysisSnapshot) {
			for i := range s.Events {
				if s.Events[i].Name == "jiuwen.worker.phase.end_frame_finished" {
					s.Events[i].Attributes["phase_outcome"] = "failed"
				}
			}
		}},
		{"wrong_clock", "conflicting_checkpoint_identity_clock_or_order", func(s *AnalysisSnapshot) {
			for i := range s.Events {
				if s.Events[i].Name == "jiuwen.worker.phase.end_frame_started" {
					s.Events[i].ClockDomain = "another-worker"
				}
			}
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			s := jiuwenRPCSnapshotFixture(t, false)
			test.mutate(&s)
			s.jiuwenRPCDiagnostics(traceAttempt{AttemptID: "run/occ"})
			attrs := rpcProvider(t, &s).Attributes
			if attrs[jiuwenRPCDiagnosticPrefix+"status"] != "not_applicable" || attrs[jiuwenRPCDiagnosticPrefix+"reason"] != test.reason {
				t.Fatal(attrs)
			}
			if _, exists := attrs[jiuwenRPCDiagnosticPrefix+"residual_ns"]; exists {
				t.Fatal("unproven window received a numeric estimate")
			}
		})
	}
}

func TestJiuwenRPCResidualRetainsNegativeAndBridgeCancellation(t *testing.T) {
	s := jiuwenRPCSnapshotFixture(t, false)
	for i := range s.Intervals {
		row := &s.Intervals[i]
		if row.Name == "jiuwen.bridge.forwarding" && row.Attributes["invocation_id"] == "inv-a" {
			row.Outcome = "failed"
			row.Attributes["transport_complete"] = false
		}
	}
	s.jiuwenRPCDiagnostics(traceAttempt{AttemptID: "run/occ"})
	p := rpcProvider(t, &s)
	if p.Attributes[jiuwenRPCDiagnosticPrefix+"status"] != "estimated" || p.Attributes[jiuwenRPCDiagnosticPrefix+"bridge_transport_complete"] != false {
		t.Fatal("Bridge drain race was hidden or confused with protocol completion", p.Attributes)
	}
	for i := range s.Events {
		row := &s.Events[i]
		if row.Category == "jiuwen_remote_provider" && row.Attributes["parent_analysis_operation_id"] == p.ID {
			row.OffsetNS /= 10
		}
	}
	p.StartNS, p.EndNS, p.DurationNS = 1, 100, 99
	s.jiuwenRPCDiagnostics(traceAttempt{AttemptID: "run/occ"})
	if p.Attributes[jiuwenRPCDiagnosticPrefix+"status"] != "invalid" || p.Attributes[jiuwenRPCDiagnosticPrefix+"residual_ns"] != int64(-22) {
		t.Fatal("negative residual was dropped or clamped", p.Attributes)
	}
}
