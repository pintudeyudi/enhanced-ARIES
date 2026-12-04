package performance

import (
	"strconv"
	"strings"
)

const jiuwenProviderTransportCategory = "jiuwen_provider_transport"
const jiuwenProviderTransportCompletion = "callbacks_observed_until_provider_exit_later_callbacks_unknown"

type jiuwenProviderTransport struct {
	Schema          int     `json:"schema_version"`
	Completion      string  `json:"completion"`
	RecordingErrors *uint64 `json:"recording_errors"`
	Phases          []struct {
		Sequence uint64 `json:"sequence"`
		Name     string `json:"name"`
		Offset   *int64 `json:"offset_ns"`
		Failed   *bool  `json:"failed,omitempty"`
	} `json:"phases"`
}

func jiuwenProviderTransportPhase(name string) bool {
	switch name {
	case "request_start", "request_headers_sent", "request_chunk_sent", "request_end", "request_exception", "request_redirect",
		"connection_queued_start", "connection_queued_end", "connection_create_start", "connection_create_end", "connection_reuseconn",
		"dns_resolvehost_start", "dns_resolvehost_end", "dns_cache_hit", "dns_cache_miss":
		return true
	}
	return false
}

func (t *jiuwenProviderTransport) valid(p *JiuwenProviderObservation) bool {
	if t.Schema != 1 || t.Completion != jiuwenProviderTransportCompletion || t.RecordingErrors == nil || t.Phases == nil {
		return false
	}
	previous := p.Start
	for i, phase := range t.Phases {
		if phase.Sequence != uint64(i+1) || !jiuwenProviderTransportPhase(phase.Name) || phase.Offset == nil || *phase.Offset < previous || *phase.Offset > p.End {
			return false
		}
		if phase.Name == "request_exception" {
			if phase.Failed == nil || !*phase.Failed {
				return false
			}
		} else if phase.Failed != nil {
			return false
		}
		previous = *phase.Offset
	}
	return true
}

func otlpProviderTransportEvent(name string) bool {
	const prefix = "jiuwen.provider.transport."
	return strings.HasPrefix(name, prefix) && jiuwenProviderTransportPhase(strings.TrimPrefix(name, prefix))
}

// Optional transport declarations do not change historical Provider coverage.
// Each duration uses unique recorded endpoints in this invocation and clock.
func (s *AnalysisSnapshot) jiuwenProviderTransports(a traceAttempt) {
	coverage := SourceCoverage{Source: "jiuwen_provider_transport", AttemptID: a.AttemptID, Integrity: "complete", Status: "unknown",
		Missing: []string{"provider_requests_without_transport_declaration_not_in_denominator", "callbacks_after_provider_exit_unknown", "independent_expected_callback_count"}}
	declared := uint64(0)
	parents := map[string]int{}
	points := map[string]AnalysisEvent{}
	for i, interval := range s.Intervals {
		if interval.AttemptID == a.AttemptID && interval.Name == "jiuwen.provider.request" {
			parents[interval.ID] = i
		}
	}
	for _, event := range s.Events {
		if event.AttemptID == a.AttemptID && event.Category == "jiuwen_remote_provider" {
			points[event.ID] = event
		}
	}
	for _, span := range s.NativeSpans {
		p := span.Provider
		if span.AttemptID != a.AttemptID || p == nil || p.Transport == nil {
			continue
		}
		parentID := stableAnalysisID("jiuwen-provider", a.AttemptID, p.Invocation)
		position, exists := parents[parentID]
		if !exists {
			s.problem("Jiuwen Provider transport lacks exact Provider parent")
			return
		}
		parent := s.Intervals[position]
		t := p.Transport
		declared++
		coverage.Started++
		coverage.ObservedEvents += uint64(len(t.Phases))
		if *t.RecordingErrors != 0 {
			coverage.Status = "incomplete"
		}
		attributes := parent.Attributes
		attributes["transport_observation_status"] = "observed"
		attributes["transport_completion"] = t.Completion
		attributes["transport_recording_errors"] = *t.RecordingErrors
		measurements := map[string]string{}
		attributes["transport_phase_measurement_status"] = measurements
		callbacks := map[string][]AnalysisEvent{}
		for _, phase := range t.Phases {
			attrs := map[string]any{"parent_analysis_operation_id": parentID, "invocation_id": p.Invocation,
				"phase_sequence": phase.Sequence, "raw_phase_name": phase.Name, "transport_completion": t.Completion}
			if phase.Failed != nil {
				attrs["failed"] = *phase.Failed
			}
			event := analysisEvent(span.EvidenceRef, uint64(span.SourceLine), "jiuwen.provider.transport."+phase.Name,
				jiuwenProviderTransportCategory, p.Clock.Domain, "provider_aiohttp_callback_not_socket_write_or_guest_execution", *phase.Offset, span.AnalysisIdentity, attrs)
			event.Sequence = phase.Sequence
			event.ID = stableAnalysisID("jiuwen-provider-transport-event", parentID, strconv.FormatUint(phase.Sequence, 10))
			s.Events = append(s.Events, event)
			callbacks[phase.Name] = append(callbacks[phase.Name], event)
		}
		legacy := map[string][]AnalysisEvent{}
		for _, name := range []string{"operation_started", "operation_finished", "http_submit", "response_headers", "first_frame", "terminal_frame"} {
			fullName := name
			if name != "operation_started" && name != "operation_finished" {
				fullName = "jiuwen.provider." + name
			}
			if event, found := points[stableAnalysisID("jiuwen-provider-event", span.ID, fullName)]; found {
				legacy[name] = []AnalysisEvent{event}
			}
		}
		add := func(name, scope string, starts, ends []AnalysisEvent, failed bool) string {
			status := "measured"
			switch {
			case len(starts) > 1 || len(ends) > 1:
				status = "ambiguous"
			case len(starts) == 0 && len(ends) == 0:
				status = "not_observed"
			case len(starts) == 0 || len(ends) == 0:
				status = "incomplete"
			case ends[0].OffsetNS < starts[0].OffsetNS:
				status = "invalid_order"
			}
			measurements[name] = status
			if status != "measured" {
				return status
			}
			childID := stableAnalysisID("jiuwen-provider-transport-phase", parentID, name)
			attrs := map[string]any{"parent_analysis_operation_id": parentID, "invocation_id": p.Invocation,
				"aggregation": "nested_interval_not_additional_latency", "parent_outcome": p.Outcome,
				"phase_start_boundary": starts[0].Name, "phase_end_boundary": ends[0].Name}
			outcome := "observed"
			if failed {
				outcome = "failed"
			}
			s.interval(childID, "jiuwen.provider."+name, jiuwenProviderTransportCategory, scope, outcome, starts[0], ends[0], attrs)
			s.Edges = append(s.Edges, AnalysisEdge{From: parentID, To: childID, Kind: "parent", Correlation: "exact_id", EvidenceRefs: []string{span.EvidenceRef}})
			return status
		}
		for _, phase := range []struct{ name, start, end, scope string }{
			{"before_submit", "operation_started", "http_submit", "provider_setup_before_http_submission"},
			{"submission_to_headers", "http_submit", "response_headers", "provider_submission_until_response_headers_including_remote_wait_not_pure_network"},
			{"response_to_first_frame", "response_headers", "first_frame", "provider_response_headers_until_first_decoded_protocol_frame"},
			{"frame_consumption", "first_frame", "terminal_frame", "provider_protocol_consumption_including_result_conversion_and_consumer_yields_not_pure_read"},
			{"protocol_cleanup", "terminal_frame", "operation_finished", "provider_protocol_terminal_until_exit_including_response_session_cleanup"},
		} {
			add(phase.name, phase.scope, legacy[phase.start], legacy[phase.end], false)
		}
		endpoints := append(append([]AnalysisEvent{}, callbacks["request_end"]...), callbacks["request_exception"]...)
		status := add("http_request", "provider_aiohttp_request_start_until_response_headers_or_exception_not_body_completion", callbacks["request_start"], endpoints, len(callbacks["request_exception"]) != 0)
		if status == "measured" {
			coverage.Paired++
		} else {
			coverage.Status = "incomplete"
		}
		for _, phase := range []struct{ name, start, end, scope string }{
			{"connection_queue", "connection_queued_start", "connection_queued_end", "provider_aiohttp_connection_pool_queue_wait"},
			{"connection_create", "connection_create_start", "connection_create_end", "provider_aiohttp_connection_creation_including_dns_tcp_tls_not_pure_tcp"},
			{"dns_resolve", "dns_resolvehost_start", "dns_resolvehost_end", "provider_aiohttp_dns_resolution_callback_window"},
		} {
			add(phase.name, phase.scope, callbacks[phase.start], callbacks[phase.end], false)
		}
		// Headers-sent is an aiohttp callback, not proof bytes reached the peer.
		if len(callbacks["request_redirect"]) != 0 || len(callbacks["request_start"]) != 1 || len(endpoints) != 1 {
			measurements["headers_callback_to_response_headers"] = "ambiguous"
		} else {
			add("headers_callback_to_response_headers", "provider_headers_sent_callback_until_response_headers_including_server_wait_not_pure_network", callbacks["request_headers_sent"], callbacks["request_end"], false)
		}
	}
	if declared != 0 {
		coverage.ExpectedOperations = &declared
		s.Coverage = append(s.Coverage, coverage)
	}
}
