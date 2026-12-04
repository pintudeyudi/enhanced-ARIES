package performance

import (
	"fmt"
	"maps"
)

const jiuwenTransportCategory = "jiuwen_bridge_transport"
const jiuwenTransportScope = "controller_forwarding_start_to_transport_observer_finalize_not_network_latency"
const jiuwenHTTPTraceCompletion = "callbacks_observed_until_handler_finalize_later_callbacks_unknown"

type jiuwenTransportPhase struct {
	Sequence     uint64 `json:"sequence"`
	Name         string `json:"name"`
	Offset       *int64 `json:"offset_ns"`
	Failed       bool   `json:"failed"`
	Reused       *bool  `json:"reused"`
	WasIdle      *bool  `json:"was_idle"`
	IdleDuration *int64 `json:"idle_duration_ns"`
}

type jiuwenTransportIO struct {
	Calls         *uint64 `json:"calls"`
	Bytes         *int64  `json:"bytes"`
	Duration      *int64  `json:"duration_ns"`
	Errors        *uint64 `json:"error_count"`
	EOF           *bool   `json:"eof_observed"`
	FlushCalls    *uint64 `json:"flush_calls"`
	FlushDuration *int64  `json:"flush_duration_ns"`
}

type jiuwenBridgeTransport struct {
	Schema          int                      `json:"schema_version"`
	Domain          string                   `json:"clock_domain"`
	Finalized       *int64                   `json:"finalized_offset_ns"`
	Completion      string                   `json:"httptrace_completion"`
	Phases          []jiuwenTransportPhase   `json:"phases"`
	BodyRead        *jiuwenTransportIO       `json:"body_read"`
	DownstreamWrite *jiuwenTransportIO       `json:"downstream_write"`
	CopyFinished    *bool                    `json:"copy_finished"`
	CopyError       *bool                    `json:"copy_error"`
	Terminal        *jiuwenTransportTerminal `json:"terminal_diagnostics"`
}

func jiuwenTransportPhaseName(name string) bool {
	switch name {
	case "request_started", "get_conn", "got_conn", "dns_start", "dns_done", "connect_start", "connect_done", "tls_handshake_start", "tls_handshake_done", "wrote_headers", "wrote_request", "first_response_byte", "response_headers", "request_failed", "first_body_read", "body_eof", "copy_started", "copy_finished":
		return true
	}
	return false
}

func jiuwenTransportResultPhase(name string) bool {
	switch name {
	case "dns_done", "connect_done", "tls_handshake_done", "wrote_request", "request_failed", "copy_finished":
		return true
	}
	return false
}

func (io *jiuwenTransportIO) valid() bool {
	if io == nil || io.Calls == nil || io.Bytes == nil || io.Duration == nil || io.Errors == nil || io.EOF == nil || io.FlushCalls == nil || io.FlushDuration == nil {
		return false
	}
	if *io.Bytes < 0 || *io.Duration < 0 || *io.FlushDuration < 0 || *io.Errors > *io.Calls || *io.FlushCalls > *io.Calls || *io.FlushDuration > *io.Duration || *io.FlushCalls == 0 && *io.FlushDuration != 0 {
		return false
	}
	return *io.Calls != 0 || *io.Bytes == 0 && *io.Duration == 0 && *io.Errors == 0 && !*io.EOF && *io.FlushCalls == 0 && *io.FlushDuration == 0
}

func (io *jiuwenTransportIO) attributes() map[string]any {
	return map[string]any{"calls": *io.Calls, "bytes": *io.Bytes, "duration_ns": *io.Duration, "error_count": *io.Errors, "eof_observed": *io.EOF, "flush_calls": *io.FlushCalls, "flush_duration_ns": *io.FlushDuration}
}

func (p *jiuwenBridgeTransport) valid(row jiuwenBridgeRow) bool {
	if p.Schema != 1 || p.Domain != row.Domain || p.Finalized == nil || *p.Finalized < *row.End || p.Completion != jiuwenHTTPTraceCompletion || p.CopyFinished == nil || p.CopyError == nil || !p.BodyRead.valid() || !p.DownstreamWrite.valid() {
		return false
	}
	if *p.BodyRead.FlushCalls != 0 || *p.BodyRead.FlushDuration != 0 || *p.DownstreamWrite.EOF || *p.DownstreamWrite.Bytes > *p.BodyRead.Bytes || *p.BodyRead.Duration > *row.Duration || *p.DownstreamWrite.Duration > *row.Duration {
		return false
	}
	unique := map[string]jiuwenTransportPhase{}
	eof := false
	for i, phase := range p.Phases {
		if phase.Sequence != uint64(i+1) || !jiuwenTransportPhaseName(phase.Name) || phase.Offset == nil || *phase.Offset < *row.Start || *phase.Offset > *p.Finalized || phase.Failed && !jiuwenTransportResultPhase(phase.Name) {
			return false
		}
		if phase.Name == "got_conn" {
			if phase.Reused == nil || phase.WasIdle == nil || phase.IdleDuration == nil || *phase.IdleDuration < 0 {
				return false
			}
		} else if phase.Reused != nil || phase.WasIdle != nil || phase.IdleDuration != nil {
			return false
		}
		switch phase.Name {
		case "request_started", "response_headers", "request_failed", "copy_started", "copy_finished", "first_body_read":
			if _, duplicate := unique[phase.Name]; duplicate || *phase.Offset > *row.End {
				return false
			}
			unique[phase.Name] = phase
		case "body_eof":
			if *phase.Offset > *row.End {
				return false
			}
			eof = true
		}
	}
	_, headers := unique["response_headers"]
	failed, requestFailed := unique["request_failed"]
	finished, copyFinished := unique["copy_finished"]
	_, firstBody := unique["first_body_read"]
	_, copyStarted := unique["copy_started"]
	if requestFailed && (copyStarted || copyFinished || *p.BodyRead.Calls != 0 || *p.DownstreamWrite.Calls != 0) {
		return false
	}
	if headers && requestFailed || requestFailed && !failed.Failed || copyFinished != *p.CopyFinished || *p.CopyError && !copyFinished || copyFinished && finished.Failed != *p.CopyError || eof != *p.BodyRead.EOF || firstBody != (*p.BodyRead.Bytes > 0) {
		return false
	}
	for _, pair := range [][2]string{{"request_started", "response_headers"}, {"request_started", "request_failed"}, {"response_headers", "copy_started"}, {"copy_started", "copy_finished"}, {"copy_started", "first_body_read"}, {"first_body_read", "copy_finished"}} {
		start, hasStart := unique[pair[0]]
		end, hasEnd := unique[pair[1]]
		if hasStart && hasEnd && *end.Offset < *start.Offset {
			return false
		}
	}
	// Concurrent and retried httptrace callbacks have no connection identity here.
	// Preserve their sequence and offsets; never pair them by name or sort order.
	return p.Terminal == nil || p.Terminal.valid(row, p)
}

func (s *AnalysisSnapshot) jiuwenBridgeTransportSnapshot(row jiuwenBridgeRow, bridgeID, ref string, line uint64, identity AnalysisIdentity, bridgeAttrs map[string]any) bool {
	p := row.Transport
	bridgeAttrs["transport_observation_status"] = "invalid"
	if !p.valid(row) {
		return false
	}
	bridgeAttrs["transport_observation_status"] = "observed"
	id := stableAnalysisID("jiuwen-bridge-transport", bridgeID)
	attrs := map[string]any{"invocation_id": row.Invocation, "operation_kind": row.Operation.Kind, "operation_method": row.Operation.Method,
		"bridge_operation_id": bridgeID, "httptrace_completion": p.Completion, "finalized_offset_ns": *p.Finalized,
		"aggregation": "non_additive_observation_window", "process_completion": "unknown",
		"body_read": p.BodyRead.attributes(), "downstream_write": p.DownstreamWrite.attributes(),
		"copy_finished": *p.CopyFinished, "copy_error": *p.CopyError,
		"terminal_diagnostics_status": "not_collected",
		"io_duration_semantics":       "read_and_write_call_sums_within_copy_flush_nested_in_write_not_additional_latency"}
	point := func(name string, offset int64, sequence uint64, attributes map[string]any) AnalysisEvent {
		e := analysisEvent(ref, line, name, jiuwenTransportCategory, row.Domain, jiuwenTransportScope, offset, identity, attributes)
		e.ID = stableAnalysisID("jiuwen-bridge-transport-event", ref, fmt.Sprint(line), name, fmt.Sprint(sequence))
		e.Sequence = sequence
		return e
	}
	start := point("operation_started", *row.Start, 0, attrs)
	end := point("operation_finished", *p.Finalized, 0, attrs)
	s.Events = append(s.Events, start, end)
	s.interval(id, "jiuwen.bridge.transport_observation", jiuwenTransportCategory, jiuwenTransportScope, "unknown", start, end, attrs)
	s.Edges = append(s.Edges, AnalysisEdge{From: bridgeID, To: id, Kind: "transport_observation_identity", Correlation: "exact_id", EvidenceRefs: []string{ref}})
	points := map[string]AnalysisEvent{}
	for _, phase := range p.Phases {
		eventAttrs := map[string]any{"invocation_id": row.Invocation, "parent_analysis_operation_id": id, "phase_sequence": phase.Sequence, "raw_phase_name": phase.Name}
		if jiuwenTransportResultPhase(phase.Name) {
			eventAttrs["failed"] = phase.Failed
		}
		if phase.Reused != nil {
			eventAttrs["reused"], eventAttrs["was_idle"], eventAttrs["idle_duration_ns"] = *phase.Reused, *phase.WasIdle, *phase.IdleDuration
		}
		e := point("jiuwen.bridge.transport."+phase.Name, *phase.Offset, phase.Sequence, eventAttrs)
		s.Events = append(s.Events, e)
		switch phase.Name {
		case "request_started", "response_headers", "request_failed", "copy_started", "copy_finished":
			points[phase.Name] = e
		}
	}
	if p.Terminal != nil {
		attrs["terminal_diagnostics_status"] = "observed"
		attrs["request_context_source"] = p.Terminal.ContextSource
		attrs["context_sampling"] = p.Terminal.ContextSampling
		attrs["bridge_revoked_at_finalize"] = *p.Terminal.BridgeRevoked
		for _, checkpoint := range p.Terminal.Checkpoints {
			eventAttrs := map[string]any{"invocation_id": row.Invocation, "parent_analysis_operation_id": id,
				"checkpoint_sequence": checkpoint.Sequence, "error_class": checkpoint.ErrorClass,
				"request_context_error": checkpoint.ContextError, "context_sampling": p.Terminal.ContextSampling}
			s.Events = append(s.Events, point("jiuwen.bridge.transport.terminal."+checkpoint.Name, *checkpoint.Offset, checkpoint.Sequence, eventAttrs))
		}
	}
	// Only synchronous Do and Copy have unique recorded start/end boundaries.
	// Their nested I/O counters and raw connection callbacks are not a partition.
	add := func(name, scope, first, last string, failed bool) string {
		from, hasStart := points[first]
		to, hasEnd := points[last]
		if !hasStart || !hasEnd {
			if hasStart || hasEnd {
				return "incomplete"
			}
			return "not_observed"
		}
		childID := stableAnalysisID("jiuwen-bridge-transport-phase", bridgeID, name)
		childAttrs := maps.Clone(bridgeAttrs)
		childAttrs["transport_observation_operation_id"] = id
		childAttrs["aggregation"] = "nested_interval_not_additional_latency"
		outcome := "succeeded"
		if failed {
			outcome = "failed"
		}
		s.interval(childID, name, jiuwenTransportCategory, scope, outcome, from, to, childAttrs)
		s.Edges = append(s.Edges, AnalysisEdge{From: bridgeID, To: childID, Kind: "parent", Correlation: "exact_id", EvidenceRefs: []string{ref}})
		return "measured"
	}
	doEnd := "response_headers"
	if _, failed := points["request_failed"]; failed {
		doEnd = "request_failed"
	}
	attrs["http_do_measurement_status"] = add("jiuwen.bridge.http_do", "controller_http_do_until_response_headers_or_error_including_worker_wait_not_network_latency", "request_started", doEnd, doEnd == "request_failed")
	attrs["response_copy_measurement_status"] = add("jiuwen.bridge.response_copy", "controller_response_body_read_and_downstream_write_including_flush_not_process_execution", "copy_started", "copy_finished", *p.CopyError)
	return true
}
