package performance

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func jiuwenWorkerObservationFixture(streaming, retry bool) map[string]any {
	stages := map[string]any{}
	for _, name := range jiuwenWorkerStageNames {
		stages[name] = map[string]any{"calls": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "exhausted": 0, "duration_ns": 0}
	}
	for name, duration := range map[string]int{"response_prepare": 10, "native_handler": 30, "result_encode": 5, "result_write": 10, "end_encode": 5, "end_write": 10} {
		stages[name] = map[string]any{"calls": 1, "succeeded": 1, "failed": 0, "cancelled": 0, "exhausted": 0, "duration_ns": duration}
	}
	phases := []map[string]any{}
	add := func(name string, stamp int, outcome string, attempt int) {
		phase := map[string]any{"sequence": len(phases) + 1, "name": name, "monotonic_ns": stamp}
		if outcome != "" {
			phase["outcome"] = outcome
		}
		if attempt > 0 {
			phase["attempt"] = attempt
		}
		phases = append(phases, phase)
	}
	add("response_prepare_started", 1110, "", 0)
	add("response_prepare_finished", 1120, "succeeded", 0)
	mode := "ordinary"
	if streaming {
		mode = "streaming"
		stages["native_handler"] = map[string]any{"calls": 3, "succeeded": 2, "failed": 0, "cancelled": 0, "exhausted": 1, "duration_ns": 40}
		stages["result_encode"] = map[string]any{"calls": 2, "succeeded": 2, "failed": 0, "cancelled": 0, "exhausted": 0, "duration_ns": 10}
		stages["result_write"] = map[string]any{"calls": 2, "succeeded": 2, "failed": 0, "cancelled": 0, "exhausted": 0, "duration_ns": 20}
		add("streaming_loop_started", 1125, "", 0)
		add("first_result_ready", 1140, "", 0)
		add("first_result_written", 1160, "", 0)
		add("streaming_loop_finished", 1190, "succeeded", 0)
	} else {
		add("native_call_started", 1125, "", 0)
		add("native_call_finished", 1155, "succeeded", 0)
		add("first_result_ready", 1160, "", 0)
		add("first_result_written", 1180, "", 0)
	}
	add("end_frame_started", 1210, "", 1)
	if retry {
		stages["end_encode"] = map[string]any{"calls": 2, "succeeded": 2, "failed": 0, "cancelled": 0, "exhausted": 0, "duration_ns": 6}
		stages["end_write"] = map[string]any{"calls": 2, "succeeded": 1, "failed": 1, "cancelled": 0, "exhausted": 0, "duration_ns": 10}
		stages["error_encode"] = map[string]any{"calls": 1, "succeeded": 1, "failed": 0, "cancelled": 0, "exhausted": 0, "duration_ns": 2}
		stages["error_write"] = map[string]any{"calls": 1, "succeeded": 1, "failed": 0, "cancelled": 0, "exhausted": 0, "duration_ns": 3}
		add("end_frame_finished", 1220, "failed", 1)
		add("end_frame_started", 1230, "", 2)
		add("end_frame_finished", 1240, "succeeded", 2)
	} else {
		add("end_frame_finished", 1240, "succeeded", 1)
	}
	return map[string]any{"schema_version": 1, "clock_domain": "jiuwen-worker/worker", "mode": mode, "finalized_monotonic_ns": 1290, "phases": phases, "stages": stages}
}

func TestJiuwenWorkerObservationProjectsOnlyRecordedBoundaries(t *testing.T) {
	for _, streaming := range []bool{false, true} {
		mode := "ordinary"
		if streaming {
			mode = "streaming"
		}
		t.Run(mode, func(t *testing.T) {
			root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
			observation := jiuwenWorkerObservationFixture(streaming, true)
			if streaming {
				bridges[0]["operation"].(map[string]any)["method"] = "execute_cmd_stream"
			}
			workers[2]["worker_observation"] = observation
			workers[2]["outcome"] = "error"
			writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
			s, err := BuildSnapshot(dir)
			if err != nil {
				t.Fatal(err, s.Diagnostics)
			}
			parentID, children, endAttempts := "", 0, map[uint64]string{}
			for _, interval := range s.Intervals {
				if interval.Name == "jiuwen.worker.native_operation_request" {
					if interval.DurationNS != 200 {
						t.Fatal("old Worker boundary changed")
					}
					if interval.Attributes["invocation_id"] == "inv-a" {
						parentID = interval.ID
						if interval.Attributes["worker_observation_status"] != "observed" || interval.Attributes["worker_observation_mode"] != mode {
							t.Fatal("Worker statistics missing")
						}
					} else if interval.Attributes["worker_observation_status"] != "not_collected" {
						t.Fatal("old archive became zero measurement")
					}
				}
				if interval.Category != jiuwenWorkerPhaseCategory {
					continue
				}
				children++
				if interval.ClockDomain != "jiuwen-worker/worker" || interval.StartNS < 100 || interval.EndNS > 300 {
					t.Fatal("Worker phases crossed clock or parent boundaries")
				}
				switch interval.Name {
				case "jiuwen.worker.response_prepare":
					if interval.DurationNS != 10 {
						t.Fatal("prepare boundary changed")
					}
				case "jiuwen.worker.native_call":
					if streaming || interval.DurationNS != 30 {
						t.Fatal("ordinary native wait confused with stream loop")
					}
				case "jiuwen.worker.streaming_loop":
					if !streaming || interval.DurationNS != 65 {
						t.Fatal("cumulative anext wait became a fabricated interval")
					}
				case "jiuwen.worker.end_frame":
					endAttempts[interval.Attributes["end_frame_attempt"].(uint64)] = interval.Outcome
				default:
					t.Fatal("cumulative encoding/write counters became timeline spans")
				}
			}
			if children != 4 || endAttempts[1] != "failed" || endAttempts[2] != "succeeded" {
				t.Fatal("exact end attempts lost", children, endAttempts)
			}
			parents := 0
			for _, edge := range s.Edges {
				if edge.From == parentID && edge.Kind == "parent" && edge.Correlation == "exact_id" {
					parents++
				}
			}
			if parents != children {
				t.Fatal("child identity parent missing")
			}
			trace, err := ProjectTraceDomain(s, "jiuwen-worker/worker")
			if err != nil {
				t.Fatal(err)
			}
			instants := 0
			for _, event := range trace.Events {
				if event.Phase == "i" && otlpWorkerPhaseEvent(event.Name) {
					instants++
				}
			}
			phases := observation["phases"].([]map[string]any)
			if instants != len(phases) {
				t.Fatal("Perfetto lost raw phases")
			}
			out, err := ProjectOTLP(s)
			if err != nil {
				t.Fatal(err)
			}
			exported := 0
			for _, span := range otlpSpans(out) {
				if span.Name == "jiuwen.worker.native_operation_request" && len(span.Events) > 0 {
					exported += len(span.Events)
					if span.ParentSpanID != "" {
						t.Fatal("Worker got a cross-clock Bridge parent")
					}
				}
			}
			if exported != len(phases) {
				t.Fatal("OTLP collapsed repeated end-frame markers")
			}
			metrics, err := ProjectMetrics(s)
			if err != nil {
				t.Fatal(err)
			}
			members, duration := 0, int64(0)
			for _, histogram := range metrics.Manifest.Histograms {
				if histogram.Metric == "aries.jiuwen.remote.duration" {
					members += len(histogram.Members)
					duration += histogram.SumNS
				}
			}
			if members != 6 || duration != 3600 {
				t.Fatal("nested phases inflated original request metrics")
			}
			writeSummaryJSON(t, root, "worker-snapshot.json", s)
			loaded, err := LoadSnapshot(filepath.Join(root, "worker-snapshot.json"))
			if err != nil {
				t.Fatal(err)
			}
			if err := os.Remove(filepath.Join(root, "occ/bridge/remote-worker-events.jsonl")); err != nil {
				t.Fatal(err)
			}
			reloaded, err := ProjectOTLP(loaded)
			if err != nil || !reflect.DeepEqual(out, reloaded) {
				t.Fatal("detached Worker projection changed", err)
			}
		})
	}
}

func TestJiuwenWorkerObservationRejectsInvalidIdentityBoundsAndStatistics(t *testing.T) {
	for _, mode := range []string{"clock", "mode", "after-terminal", "before-start", "nonmonotonic", "sequence", "missing-time", "duplicate-phase", "missing-outcome", "end-attempt", "stage-missing", "counter-missing", "counter-total", "counter-overflow", "negative-duration", "ordinary-exhaustion", "wrong-ledger-event"} {
		t.Run(mode, func(t *testing.T) {
			root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
			observation := jiuwenWorkerObservationFixture(false, false)
			phases := observation["phases"].([]map[string]any)
			stages := observation["stages"].(map[string]any)
			switch mode {
			case "clock":
				observation["clock_domain"] = "controller"
			case "mode":
				observation["mode"] = "streaming"
			case "after-terminal":
				observation["finalized_monotonic_ns"] = 1301
			case "before-start":
				phases[0]["monotonic_ns"] = 1099
			case "nonmonotonic":
				phases[1]["monotonic_ns"] = 1105
			case "sequence":
				phases[1]["sequence"] = 1
			case "missing-time":
				delete(phases[0], "monotonic_ns")
			case "duplicate-phase":
				phases[1]["name"] = "response_prepare_started"
				delete(phases[1], "outcome")
			case "missing-outcome":
				delete(phases[1], "outcome")
			case "end-attempt":
				delete(phases[6], "attempt")
			case "stage-missing":
				delete(stages, "native_handler")
			case "counter-missing":
				delete(stages["native_handler"].(map[string]any), "succeeded")
			case "counter-total":
				stages["native_handler"].(map[string]any)["calls"] = 2
			case "counter-overflow":
				stages["native_handler"].(map[string]any)["failed"] = ^uint64(0)
			case "negative-duration":
				stages["native_handler"].(map[string]any)["duration_ns"] = -1
			case "ordinary-exhaustion":
				stages["native_handler"].(map[string]any)["succeeded"] = 0
				stages["native_handler"].(map[string]any)["exhausted"] = 1
			}
			if mode == "wrong-ledger-event" {
				workers[0]["worker_observation"] = observation
			} else {
				workers[2]["worker_observation"] = observation
			}
			writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
			s, err := BuildSnapshot(dir)
			if err == nil || s.IntegrityStatus != "incomplete" {
				t.Fatal("invalid Worker observation accepted", s.Diagnostics)
			}
		})
	}
}

func TestJiuwenWorkerObservationDoesNotFillMissingBoundaryFromStatistic(t *testing.T) {
	root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
	observation := jiuwenWorkerObservationFixture(false, false)
	phases := observation["phases"].([]map[string]any)
	phases = append(phases[:3], phases[4:]...)
	for i := range phases {
		phases[i]["sequence"] = i + 1
	}
	observation["phases"] = phases
	workers[2]["worker_observation"] = observation
	writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err, s.Diagnostics)
	}
	for _, interval := range s.Intervals {
		if interval.Name == "jiuwen.worker.native_call" {
			t.Fatal("handler duration statistic invented an end boundary")
		}
		if interval.Name == "jiuwen.worker.native_operation_request" && interval.Attributes["invocation_id"] == "inv-a" {
			if interval.Attributes["worker_phase_measurement_status"].(map[string]any)["native_call"] != "incomplete" {
				t.Fatal("missing boundary was hidden")
			}
		}
	}
}

func TestJiuwenWorkerObservationPreservesCancelledAwait(t *testing.T) {
	root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
	observation := jiuwenWorkerObservationFixture(false, false)
	phases := observation["phases"].([]map[string]any)[:4]
	phases[3]["outcome"] = "cancelled"
	observation["phases"] = phases
	stages := observation["stages"].(map[string]any)
	for _, name := range jiuwenWorkerStageNames {
		if name != "response_prepare" {
			stages[name] = map[string]any{"calls": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "exhausted": 0, "duration_ns": 0}
		}
	}
	stages["native_handler"] = map[string]any{"calls": 1, "succeeded": 0, "failed": 0, "cancelled": 1, "exhausted": 0, "duration_ns": 30}
	workers[1]["event"], workers[2]["outcome"] = "invocation_cancelled", "canceled"
	workers[2]["worker_observation"] = observation
	writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err, s.Diagnostics)
	}
	found := false
	for _, interval := range s.Intervals {
		if interval.Name == "jiuwen.worker.native_call" {
			found = true
			if interval.Outcome != "canceled" || interval.DurationNS != 30 {
				t.Fatal("cancelled await disappeared or became success")
			}
		}
		if interval.Name == "jiuwen.worker.end_frame" {
			t.Fatal("cancelled request acquired an invented terminal write")
		}
	}
	if !found {
		t.Fatal("cancelled native await was dropped")
	}
}

func TestProjectOTLPWorkerPhasesRequireExactWorkerParent(t *testing.T) {
	for _, test := range []struct {
		name, reason string
		change       func(*AnalysisSnapshot)
	}{
		{"wrong parent", "parent_not_exact_worker_request", func(s *AnalysisSnapshot) { s.Intervals[0].Name = "jiuwen.bridge.forwarding" }},
		{"wrong identity", "worker_phase_identity_mismatch", func(s *AnalysisSnapshot) { s.Events[0].ToolCallID = "foreign" }},
		{"wrong clock", "parent_interval_not_found_in_clock_domain", func(s *AnalysisSnapshot) { s.Events[0].ClockDomain = "other" }},
		{"duplicate event", "duplicate_worker_phase_event_id", func(s *AnalysisSnapshot) { s.Events = append(s.Events, s.Events[0]) }},
	} {
		t.Run(test.name, func(t *testing.T) {
			s := otlpFixture(t)
			s.Intervals[0].Name, s.Intervals[0].Category = "jiuwen.worker.native_operation_request", "jiuwen_remote_worker"
			s.Events = []AnalysisEvent{{AnalysisIdentity: s.Intervals[0].AnalysisIdentity, ID: "worker-phase-event", Name: "jiuwen.worker.phase.end_frame_started", Category: jiuwenWorkerPhaseCategory,
				ClockDomain: s.Intervals[0].ClockDomain, OffsetNS: s.Intervals[0].StartNS, Sequence: 1, EvidenceRef: "events", SourceLine: 1, Scope: jiuwenWorkerPhaseScope,
				Attributes: map[string]any{"parent_analysis_operation_id": s.Intervals[0].ID, "phase_sequence": 1, "phase_attempt": 1}}}
			test.change(&s)
			out, err := ProjectOTLP(sealOTLPFixture(t, s))
			if err != nil {
				t.Fatal(err)
			}
			if out.Manifest.ExcludedInstantEventCounts[test.reason] != 1 || out.Manifest.UnassociatedInstantEventCount != 1 {
				t.Fatal("invalid Worker phase association accepted", out.Manifest)
			}
		})
	}
}
