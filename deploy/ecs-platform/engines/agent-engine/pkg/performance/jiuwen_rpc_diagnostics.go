package performance

import "strings"

const jiuwenRPCDiagnosticPrefix = "rpc_worker_window_"

// jiuwenRPCDiagnostics adds a duration-only diagnostic to the existing Provider
// interval. Protocol order encloses the Worker window; clocks are never aligned
// or subtracted. Neither the residual nor the Worker window is pure network/CPU.
func (s *AnalysisSnapshot) jiuwenRPCDiagnostics(a traceAttempt) {
	providers, bridges, workers := map[string][]int{}, map[string][]int{}, map[string][]int{}
	for i, row := range s.Intervals {
		if row.AttemptID != a.AttemptID {
			continue
		}
		inv, _ := row.Attributes["invocation_id"].(string)
		switch row.Name {
		case "jiuwen.provider.request":
			providers[inv] = append(providers[inv], i)
		case "jiuwen.bridge.forwarding":
			bridges[inv] = append(bridges[inv], i)
		case "jiuwen.worker.native_operation_request":
			workers[inv] = append(workers[inv], i)
		}
	}
	events := map[string][]AnalysisEvent{}
	byInvocation := map[string][]AnalysisEvent{}
	for _, row := range s.Events {
		if row.AttemptID == a.AttemptID {
			events[row.ID] = append(events[row.ID], row)
			inv, _ := row.Attributes["invocation_id"].(string)
			byInvocation[inv] = append(byInvocation[inv], row)
		}
	}
	for inv, indexes := range providers {
		for _, i := range indexes {
			provider := &s.Intervals[i]
			d := map[string]any{"schema_version": 1, "status": "not_applicable", "invocation_id": inv,
				"scope":            "provider_submit_to_decoded_terminal_minus_worker_start_to_end_frame_start_not_pure_network",
				"clock_comparison": "difference_of_local_durations_no_cross_clock_offsets", "clock_rate_error": "not_calibrated",
				"completion_scope":    "rpc_protocol_completion_not_process_exit_or_descendant_completion",
				"streaming_semantics": "worker_window_may_include_backpressure_residual_may_include_decode_consumer_and_scheduling"}
			if provider.Attributes == nil {
				provider.Attributes = map[string]any{}
			}
			for key := range provider.Attributes {
				if strings.HasPrefix(key, jiuwenRPCDiagnosticPrefix) {
					delete(provider.Attributes, key)
				}
			}
			if inv == "" || len(indexes) != 1 {
				d["reason"] = "missing_or_ambiguous_provider_invocation"
			} else if len(bridges[inv]) != 1 || len(workers[inv]) != 1 {
				d["reason"] = "missing_or_ambiguous_bridge_worker_invocation"
			} else {
				bridge, worker := s.Intervals[bridges[inv][0]], s.Intervals[workers[inv][0]]
				d["bridge_operation_id"], d["worker_operation_id"] = bridge.ID, worker.ID
				d["reason"] = jiuwenRPCResidual(*provider, bridge, worker, events, byInvocation[inv], s.Edges, d)
			}
			for key, value := range d {
				provider.Attributes[jiuwenRPCDiagnosticPrefix+key] = value
			}
		}
	}
}

func jiuwenRPCResidual(provider, bridge, worker AnalysisInterval, byID map[string][]AnalysisEvent, points []AnalysisEvent, edges []AnalysisEdge, d map[string]any) string {
	if provider.AnalysisIdentity != bridge.AnalysisIdentity || provider.AnalysisIdentity != worker.AnalysisIdentity ||
		provider.Attributes["operation_kind"] != bridge.Attributes["operation_kind"] || provider.Attributes["operation_kind"] != worker.Attributes["operation_kind"] ||
		provider.Attributes["operation_method"] != bridge.Attributes["operation_method"] || provider.Attributes["operation_method"] != worker.Attributes["operation_method"] {
		return "conflicting_rpc_identity_or_operation"
	}
	for _, required := range []struct{ from, to, kind string }{
		{provider.ID, bridge.ID, "provider_invocation_identity"}, {bridge.ID, worker.ID, "invocation_identity"},
	} {
		count, exact := 0, false
		for _, edge := range edges {
			if edge.From == required.from && edge.Kind == required.kind {
				count++
				exact = edge.To == required.to && edge.Correlation == "exact_id"
			}
		}
		if count != 1 || !exact {
			return "missing_or_ambiguous_exact_identity_edge"
		}
	}
	if provider.Outcome != "succeeded" || worker.Outcome != "succeeded" {
		return "provider_or_worker_not_returned"
	}
	if status, ok := bridge.Attributes["http_status"].(int); !ok || status < 200 || status >= 300 {
		return "bridge_http_success_not_observed"
	}
	// A successful decoded terminal is independent of the Bridge subsequently
	// reaching HTTP EOF. Its original cancellation/error status is preserved.
	if complete, ok := bridge.Attributes["transport_complete"].(bool); ok {
		d["bridge_transport_complete"] = complete
	}
	if worker.Attributes["worker_observation_status"] != "observed" {
		return "worker_phase_not_collected"
	}
	method, _ := provider.Attributes["operation_method"].(string)
	mode := "ordinary"
	if strings.HasSuffix(method, "_stream") {
		mode = "streaming"
	}
	if method == "" || worker.Attributes["worker_observation_mode"] != mode {
		return "conflicting_worker_mode"
	}
	d["mode"] = mode
	selected := map[string][]AnalysisEvent{}
	for _, point := range points {
		parent, _ := point.Attributes["parent_analysis_operation_id"].(string)
		if parent == provider.ID && point.Category == "jiuwen_remote_provider" &&
			(point.Name == "jiuwen.provider.http_submit" || point.Name == "jiuwen.provider.terminal_frame") {
			selected[point.Name] = append(selected[point.Name], point)
		}
		if parent == worker.ID && point.Category == jiuwenWorkerPhaseCategory &&
			(point.Name == "jiuwen.worker.phase.end_frame_started" || point.Name == "jiuwen.worker.phase.end_frame_finished") {
			selected[point.Name] = append(selected[point.Name], point)
		}
		if point.Category == "jiuwen_remote_worker" && point.Name == "jiuwen.worker.invocation_returned" {
			selected[point.Name] = append(selected[point.Name], point)
		}
	}
	for _, name := range []string{"jiuwen.provider.http_submit", "jiuwen.provider.terminal_frame", "jiuwen.worker.invocation_returned", "jiuwen.worker.phase.end_frame_started", "jiuwen.worker.phase.end_frame_finished"} {
		if len(selected[name]) != 1 {
			return "missing_or_ambiguous_protocol_checkpoint"
		}
	}
	if len(byID[worker.StartEventID]) != 1 || len(byID[worker.EndEventID]) != 1 {
		return "missing_or_ambiguous_worker_endpoint"
	}
	pStart, pEnd := selected["jiuwen.provider.http_submit"][0], selected["jiuwen.provider.terminal_frame"][0]
	wStart, wEnd := byID[worker.StartEventID][0], selected["jiuwen.worker.phase.end_frame_started"][0]
	wReturned, wFinished := selected["jiuwen.worker.invocation_returned"][0], selected["jiuwen.worker.phase.end_frame_finished"][0]
	wTerminal := byID[worker.EndEventID][0]
	for _, pair := range []struct {
		parent AnalysisInterval
		points []AnalysisEvent
	}{{provider, []AnalysisEvent{pStart, pEnd}}, {worker, []AnalysisEvent{wStart, wReturned, wEnd, wFinished, wTerminal}}} {
		previous := pair.parent.StartNS
		for _, point := range pair.points {
			if len(byID[point.ID]) != 1 || point.AnalysisIdentity != pair.parent.AnalysisIdentity ||
				point.ClockDomain != pair.parent.ClockDomain || point.OffsetNS < previous || point.OffsetNS > pair.parent.EndNS {
				return "conflicting_checkpoint_identity_clock_or_order"
			}
			previous = point.OffsetNS
		}
	}
	if wStart.Name != "jiuwen.worker.invocation_start" || wTerminal.Name != "jiuwen.worker.invocation_terminal" ||
		wStart.OffsetNS != worker.StartNS || wTerminal.OffsetNS != worker.EndNS {
		return "worker_endpoint_not_exact"
	}
	if wEnd.Attributes["phase_attempt"] != uint64(1) || wFinished.Attributes["phase_attempt"] != uint64(1) ||
		wFinished.Attributes["phase_outcome"] != "succeeded" {
		return "end_frame_attempt_not_unique_success"
	}
	outer, inner := pEnd.OffsetNS-pStart.OffsetNS, wEnd.OffsetNS-wStart.OffsetNS
	d["provider_window_ns"], d["worker_main_window_ns"], d["residual_ns"] = outer, inner, outer-inner
	d["provider_start_event_id"], d["provider_end_event_id"] = pStart.ID, pEnd.ID
	d["worker_start_event_id"], d["worker_end_event_id"] = wStart.ID, wEnd.ID
	d["provider_clock_domain"], d["worker_clock_domain"] = provider.ClockDomain, worker.ClockDomain
	if outer < inner {
		d["status"] = "invalid"
		return "negative_residual_clock_or_boundary_incompatibility"
	}
	d["status"] = "estimated"
	return "unique_completed_protocol_causally_encloses_worker_main_window"
}
