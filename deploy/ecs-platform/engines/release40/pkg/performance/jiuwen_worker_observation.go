package performance

import (
	"fmt"
	"strings"
)

const jiuwenWorkerPhaseCategory = "jiuwen_worker_phase"
const jiuwenWorkerPhaseScope = "worker_local_request_phases_not_process_or_network_latency"

var jiuwenWorkerStageNames = []string{"response_prepare", "native_handler", "result_encode", "result_write", "error_encode", "error_write", "end_encode", "end_write"}

type jiuwenWorkerStage struct {
	Calls     *uint64 `json:"calls"`
	Succeeded *uint64 `json:"succeeded"`
	Failed    *uint64 `json:"failed"`
	Cancelled *uint64 `json:"cancelled"`
	Exhausted *uint64 `json:"exhausted"`
	Duration  *int64  `json:"duration_ns"`
}

type jiuwenWorkerPhase struct {
	Sequence  uint64  `json:"sequence"`
	Name      string  `json:"name"`
	Monotonic *int64  `json:"monotonic_ns"`
	Outcome   string  `json:"outcome"`
	Attempt   *uint64 `json:"attempt"`
}

type jiuwenWorkerObservation struct {
	Schema    int                           `json:"schema_version"`
	Domain    string                        `json:"clock_domain"`
	Mode      string                        `json:"mode"`
	Finalized *int64                        `json:"finalized_monotonic_ns"`
	Phases    []jiuwenWorkerPhase           `json:"phases"`
	Stages    map[string]*jiuwenWorkerStage `json:"stages"`
}

func jiuwenWorkerPhaseName(name string) bool {
	switch name {
	case "response_prepare_started", "response_prepare_finished", "native_call_started", "native_call_finished", "streaming_loop_started", "streaming_loop_finished", "first_result_ready", "first_result_written", "end_frame_started", "end_frame_finished":
		return true
	}
	return false
}

func (stage *jiuwenWorkerStage) valid(duration int64, mayExhaust bool) bool {
	if stage == nil || stage.Calls == nil || stage.Succeeded == nil || stage.Failed == nil || stage.Cancelled == nil || stage.Exhausted == nil || stage.Duration == nil || *stage.Duration < 0 || *stage.Duration > duration || *stage.Calls == 0 && *stage.Duration != 0 || !mayExhaust && *stage.Exhausted != 0 {
		return false
	}
	remaining := *stage.Calls
	for _, count := range []uint64{*stage.Succeeded, *stage.Failed, *stage.Cancelled, *stage.Exhausted} {
		if count > remaining {
			return false
		}
		remaining -= count
	}
	return remaining == 0
}

func (stage *jiuwenWorkerStage) attributes() map[string]any {
	return map[string]any{"calls": *stage.Calls, "succeeded": *stage.Succeeded, "failed": *stage.Failed, "cancelled": *stage.Cancelled, "exhausted": *stage.Exhausted, "duration_ns": *stage.Duration}
}

func (p *jiuwenWorkerObservation) valid(row jiuwenWorkerRow, started int64) bool {
	if p.Schema != 1 || p.Domain != row.Domain || p.Finalized == nil || *p.Finalized < started || *p.Finalized > row.Monotonic || p.Mode != "ordinary" && p.Mode != "streaming" || (p.Mode == "streaming") != strings.HasSuffix(row.Operation.Method, "_stream") || len(p.Stages) != len(jiuwenWorkerStageNames) {
		return false
	}
	for _, name := range jiuwenWorkerStageNames {
		if !p.Stages[name].valid(*p.Finalized-started, p.Mode == "streaming" && name == "native_handler") {
			return false
		}
	}
	last := started
	seen := map[string]bool{}
	for i, phase := range p.Phases {
		if phase.Sequence != uint64(i+1) || !jiuwenWorkerPhaseName(phase.Name) || phase.Monotonic == nil || *phase.Monotonic < last || *phase.Monotonic > *p.Finalized {
			return false
		}
		last = *phase.Monotonic
		if strings.HasSuffix(phase.Name, "_finished") {
			if phase.Outcome != "succeeded" && phase.Outcome != "failed" && phase.Outcome != "cancelled" {
				return false
			}
		} else if phase.Outcome != "" {
			return false
		}
		key := phase.Name
		if strings.HasPrefix(phase.Name, "end_frame_") {
			if phase.Attempt == nil || *phase.Attempt == 0 {
				return false
			}
			key += "/" + fmt.Sprint(*phase.Attempt)
		} else if phase.Attempt != nil {
			return false
		}
		if seen[key] || strings.HasPrefix(phase.Name, "native_call_") && p.Mode != "ordinary" || strings.HasPrefix(phase.Name, "streaming_loop_") && p.Mode != "streaming" {
			return false
		}
		if strings.HasSuffix(phase.Name, "_started") && seen[strings.Replace(key, "_started", "_finished", 1)] {
			return false
		}
		seen[key] = true
	}
	return true
}

func (s *AnalysisSnapshot) jiuwenWorkerObservationSnapshot(row jiuwenWorkerRow, clock jiuwenWorkerClock, start, end AnalysisEvent, workerID string, attrs map[string]any) bool {
	p := row.Observation
	attrs["worker_observation_status"] = "invalid"
	if !p.valid(row, start.OffsetNS+clock.Origin) {
		return false
	}
	attrs["worker_observation_status"] = "observed"
	attrs["worker_observation_mode"] = p.Mode
	attrs["worker_observation_finalized_offset_ns"] = *p.Finalized - clock.Origin
	attrs["worker_stage_statistics_semantics"] = "cumulative_call_durations_including_failed_and_cancelled_waits_without_per_call_timeline_boundaries"
	attrs["native_handler_statistics_semantics"] = "ordinary_handler_await_or_stream_anext_await_including_final_exhaustion_not_process_runtime"
	statistics := map[string]any{}
	for _, name := range jiuwenWorkerStageNames {
		statistics[name] = p.Stages[name].attributes()
	}
	attrs["worker_stage_statistics"] = statistics
	type phasePair struct {
		name       string
		attempt    uint64
		start, end *AnalysisEvent
		outcome    string
	}
	pairs := map[string]*phasePair{}
	keys := []string{}
	for _, phase := range p.Phases {
		eventAttrs := map[string]any{"invocation_id": row.Invocation, "parent_analysis_operation_id": workerID, "phase_sequence": phase.Sequence, "raw_phase_name": phase.Name, "mode": p.Mode}
		if phase.Outcome != "" {
			eventAttrs["phase_outcome"] = phase.Outcome
		}
		if phase.Attempt != nil {
			eventAttrs["phase_attempt"] = *phase.Attempt
		}
		point := analysisEvent(end.EvidenceRef, end.SourceLine, "jiuwen.worker.phase."+phase.Name, jiuwenWorkerPhaseCategory, row.Domain, jiuwenWorkerPhaseScope, *phase.Monotonic-clock.Origin, end.AnalysisIdentity, eventAttrs)
		point.ID = stableAnalysisID("jiuwen-worker-phase-event", end.EvidenceRef, fmt.Sprint(end.SourceLine), fmt.Sprint(phase.Sequence))
		point.Sequence = phase.Sequence
		s.Events = append(s.Events, point)
		if !strings.HasSuffix(phase.Name, "_started") && !strings.HasSuffix(phase.Name, "_finished") {
			continue
		}
		name := strings.TrimSuffix(strings.TrimSuffix(phase.Name, "_started"), "_finished")
		key := name
		attempt := uint64(0)
		if phase.Attempt != nil {
			attempt = *phase.Attempt
			key += "/" + fmt.Sprint(attempt)
		}
		pair := pairs[key]
		if pair == nil {
			pair = &phasePair{name: name, attempt: attempt}
			pairs[key] = pair
			keys = append(keys, key)
		}
		if strings.HasSuffix(phase.Name, "_started") {
			pair.start = &point
		} else {
			pair.end, pair.outcome = &point, phase.Outcome
		}
	}
	measurements := map[string]any{"response_prepare": "not_observed", "native_call": "not_applicable", "streaming_loop": "not_applicable", "end_frame": "not_observed"}
	if p.Mode == "ordinary" {
		measurements["native_call"] = "not_observed"
	} else {
		measurements["streaming_loop"] = "not_observed"
	}
	for _, key := range keys {
		pair := pairs[key]
		if pair.name == "end_frame" {
			delete(measurements, "end_frame")
		}
		if pair.start == nil || pair.end == nil {
			measurements[key] = "incomplete"
			continue
		}
		if pair.end.OffsetNS < pair.start.OffsetNS || pair.end.Sequence <= pair.start.Sequence {
			return false
		}
		measurements[key] = "measured"
		scope := "worker_response_prepare_await"
		switch pair.name {
		case "native_call":
			scope = "worker_ordinary_native_handler_await_not_process_runtime"
		case "streaming_loop":
			scope = "worker_stream_iteration_including_result_encoding_and_delivery_not_pure_native_wait"
		case "end_frame":
			scope = "worker_end_frame_encoding_and_write_attempt"
		}
		childAttrs := map[string]any{"invocation_id": row.Invocation, "mode": p.Mode, "parent_analysis_operation_id": workerID, "aggregation": "nested_interval_not_additional_latency", "process_completion": "unknown"}
		if pair.attempt != 0 {
			childAttrs["end_frame_attempt"] = pair.attempt
		}
		outcome := pair.outcome
		if outcome == "cancelled" {
			outcome = "canceled"
		}
		id := stableAnalysisID("jiuwen-worker-phase", workerID, key)
		s.interval(id, "jiuwen.worker."+pair.name, jiuwenWorkerPhaseCategory, scope, outcome, *pair.start, *pair.end, childAttrs)
		s.Edges = append(s.Edges, AnalysisEdge{From: workerID, To: id, Kind: "parent", Correlation: "exact_id", EvidenceRefs: []string{start.EvidenceRef, end.EvidenceRef}})
	}
	attrs["worker_phase_measurement_status"] = measurements
	return true
}
