package performance

import "fmt"

var jiuwenChatBoundaries = []string{
	"operation_started",
	"jiuwen.chat.request_started",
	"jiuwen.chat.response_headers",
	"jiuwen.chat.first_sse",
	"jiuwen.chat.terminal_received",
	"jiuwen.chat.stream_drained",
	"operation_finished",
}

// jiuwenHarnessPhases projects only recorded boundaries inside an exact chat
// operation. It neither changes the original interval nor infers native work.
func (s *AnalysisSnapshot) jiuwenHarnessPhases() {
	parents := make(map[[2]string][]AnalysisInterval)
	points := make(map[string][]AnalysisEvent)
	observations := make(map[[2]string][]AnalysisEvent)
	var observationKeys [][2]string
	for _, interval := range s.Intervals {
		if raw, _ := interval.Attributes["operation_id"].(string); raw != "" {
			key := [2]string{interval.ClockDomain, raw}
			parents[key] = append(parents[key], interval)
		}
	}
	for _, event := range s.Events {
		points[event.ID] = append(points[event.ID], event)
		for _, name := range jiuwenChatBoundaries[1:6] {
			if event.Name == name {
				raw, _ := event.Attributes["parent_operation_id"].(string)
				key := [2]string{event.ClockDomain, raw}
				if _, found := observations[key]; !found {
					observationKeys = append(observationKeys, key)
				}
				observations[key] = append(observations[key], event)
				break
			}
		}
	}
	// Appending derived intervals must not turn them into new parent candidates.
	original := s.Intervals
	for _, chat := range original {
		if chat.Name != "jiuwen.chat" {
			continue
		}
		raw, _ := chat.Attributes["operation_id"].(string)
		key := [2]string{chat.ClockDomain, raw}
		coverage := SourceCoverage{Source: "jiuwen_harness_phases", AttemptID: chat.AttemptID,
			Integrity: "complete", Status: "unknown", ObservedEvents: uint64(len(observations[key])),
			Missing: []string{"independent_expected_chat_count"}}
		boundaries := make(map[string]AnalysisEvent)
		invalid := raw == "" || len(parents[key]) != 1 || chat.Category != "runner" || chat.Correlation != "exact_id"
		for _, endpoint := range []struct{ id, name string }{{chat.StartEventID, "operation_started"}, {chat.EndEventID, "operation_finished"}} {
			matches := points[endpoint.id]
			if endpoint.id == "" || len(matches) != 1 {
				continue
			}
			event := matches[0]
			operation, _ := event.Attributes["operation_id"].(string)
			expected := chat.StartNS
			if endpoint.name == "operation_finished" {
				expected = chat.EndNS
			}
			if event.Name != endpoint.name || operation != raw || event.ClockDomain != chat.ClockDomain || event.OffsetNS != expected || event.AnalysisIdentity != chat.AnalysisIdentity || event.EvidenceRef == "" {
				invalid = true
				continue
			}
			boundaries[endpoint.name] = event
		}
		var identity *AnalysisIdentity
		for _, event := range observations[key] {
			_, duplicate := boundaries[event.Name]
			if duplicate || event.ID == "" || len(points[event.ID]) != 1 || event.EvidenceRef == "" || event.Category != "observation" || event.Scope != "controller_http_sse_consumption" || event.Identity != chat.Identity || event.AttemptID != chat.AttemptID || event.OffsetNS < chat.StartNS || event.OffsetNS > chat.EndNS || !validAnalysisIdentity(event.RequestInstanceID) || !validAnalysisIdentity(event.AgentSessionID) {
				invalid = true
				continue
			}
			if identity != nil && *identity != event.AnalysisIdentity {
				invalid = true
				continue
			}
			copy := event.AnalysisIdentity
			identity = &copy
			boundaries[event.Name] = event
		}
		var previous *AnalysisEvent
		for _, name := range jiuwenChatBoundaries {
			if event, found := boundaries[name]; found {
				if previous != nil && event.OffsetNS < previous.OffsetNS {
					invalid = true
				}
				copy := event
				previous = &copy
			} else {
				coverage.Status = "incomplete"
				coverage.Missing = append(coverage.Missing, name)
			}
		}
		if invalid {
			coverage.Integrity, coverage.Status = "incomplete", "incomplete"
			coverage.Missing = append(coverage.Missing, "invalid_chat_parent_identity_order_or_boundary")
			s.problem("Jiuwen Harness phase identity or boundaries invalid for " + chat.ID)
			s.Coverage = append(s.Coverage, coverage)
			continue
		}
		for _, phase := range []struct{ name, scope, start, end string }{
			{"subscription_prepare", "controller_chat_begin_to_post_submission_including_push_subscription_setup", "operation_started", "jiuwen.chat.request_started"},
			{"response_headers", "controller_post_submission_to_response_headers_not_pure_network", "jiuwen.chat.request_started", "jiuwen.chat.response_headers"},
			{"read_stream_to_terminal", "controller_response_headers_to_valid_terminal_sse_consumption", "jiuwen.chat.response_headers", "jiuwen.chat.terminal_received"},
			{"terminal_drain", "controller_valid_terminal_to_chat_sse_eof", "jiuwen.chat.terminal_received", "jiuwen.chat.stream_drained"},
			{"cleanup", "controller_chat_sse_eof_to_run_return_including_body_close_and_push_reader_join", "jiuwen.chat.stream_drained", "operation_finished"},
		} {
			start, hasStart := boundaries[phase.start]
			end, hasEnd := boundaries[phase.end]
			if hasStart {
				coverage.Started++
			}
			if !hasStart || !hasEnd {
				continue
			}
			coverage.Paired++
			// The observation carries request/session identity; operation endpoints
			// carry the same task identity but do not repeat those optional fields.
			start.AnalysisIdentity = *identity
			name := "jiuwen.harness." + phase.name
			id := stableAnalysisID("operation", chat.ID, name)
			attributes := map[string]any{"parent_analysis_operation_id": chat.ID,
				"chat_operation_id": raw, "phase_start_boundary": phase.start, "phase_end_boundary": phase.end,
				"parent_outcome": chat.Outcome}
			s.interval(id, name, "jiuwen_harness", phase.scope, "observed", start, end, attributes)
			interval := &s.Intervals[len(s.Intervals)-1]
			if end.EvidenceRef != start.EvidenceRef {
				interval.EvidenceRefs = append(interval.EvidenceRefs, end.EvidenceRef)
			}
			s.Edges = append(s.Edges, AnalysisEdge{From: chat.ID, To: id, Kind: "parent", Correlation: "exact_id", EvidenceRefs: interval.EvidenceRefs})
		}
		s.Coverage = append(s.Coverage, coverage)
		delete(observations, key)
	}
	for _, key := range observationKeys {
		events := observations[key]
		// Keys with a chat parent already have a per-chat coverage record above.
		chatFound := false
		for _, parent := range parents[key] {
			chatFound = chatFound || parent.Name == "jiuwen.chat"
		}
		if chatFound || len(events) == 0 {
			continue
		}
		s.Coverage = append(s.Coverage, SourceCoverage{Source: "jiuwen_harness_phases", Integrity: "complete", Status: "incomplete",
			ObservedEvents: uint64(len(events)), Missing: []string{"exact_chat_parent_operation_id"}})
		s.Diagnostics = append(s.Diagnostics, fmt.Sprintf("%d Jiuwen chat boundary events have no exact parent in their clock domain", len(events)))
	}
}
