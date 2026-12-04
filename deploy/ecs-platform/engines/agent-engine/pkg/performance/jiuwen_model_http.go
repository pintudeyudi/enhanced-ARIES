package performance

import (
	"strconv"
	"strings"
)

const jiuwenModelHTTPCategory = "jiuwen_model_http"
const jiuwenModelHTTPScope = "agent_http_client_lifecycle_including_consumer_gaps_not_network_latency"

// These values come from the actual HTTPX stream and httpcore callbacks. Body
// pull accumulators exclude caller pauses but include buffering and scheduling.
type JiuwenModelHTTP struct {
	Schema   int                      `json:"schema_version"`
	Requests []JiuwenModelHTTPRequest `json:"requests"`
	Errors   []string                 `json:"observation_errors"`
}

type JiuwenModelHTTPRequest struct {
	ID          string                 `json:"request_id"`
	Start       *int64                 `json:"start_offset_ns"`
	Headers     *int64                 `json:"response_headers_offset_ns,omitempty"`
	SendEnd     *int64                 `json:"send_end_offset_ns,omitempty"`
	SendOutcome string                 `json:"send_outcome,omitempty"`
	HTTPStatus  *int64                 `json:"http_status,omitempty"`
	End         *int64                 `json:"end_offset_ns,omitempty"`
	Terminal    *bool                  `json:"terminal_observed"`
	Outcome     string                 `json:"outcome,omitempty"`
	Events      []JiuwenModelHTTPEvent `json:"transport_events"`
	Body        *JiuwenModelHTTPBody   `json:"body"`
	Close       *JiuwenModelClose      `json:"close"`
	SSE         *JiuwenModelHTTPSSE    `json:"sse,omitempty"`
}

// Presence declares observation at the pinned SDK's decoded SSE iterator.
// DONE ends that protocol, independently of HTTP body EOF or Model completion.
type JiuwenModelHTTPSSE struct {
	Done *int64 `json:"done_offset_ns,omitempty"`
}

type JiuwenModelHTTPEvent struct {
	Name   string `json:"event"`
	Offset *int64 `json:"offset_ns"`
}

type JiuwenModelHTTPBody struct {
	Calls     *int64 `json:"calls"`
	Yielded   *int64 `json:"yielded"`
	Exhausted *int64 `json:"exhausted"`
	Failed    *int64 `json:"failed"`
	Cancelled *int64 `json:"cancelled"`
	Duration  *int64 `json:"duration_ns"`
	Bytes     *int64 `json:"bytes"`
}

func modelHTTPEvent(name string) (string, string, bool) {
	base, state, found := strings.Cut(name, ".")
	if !found {
		return "", "", false
	}
	operation, state, found := strings.Cut(state, ".")
	if !found || (state != "started" && state != "complete" && state != "failed") {
		return "", "", false
	}
	allowed := false
	switch base {
	case "connection":
		allowed = operation == "connect_tcp" || operation == "connect_unix_socket" || operation == "start_tls" || operation == "retry"
	case "proxy":
		allowed = operation == "start_tls"
	case "http11", "http2":
		allowed = operation == "send_request_headers" || operation == "send_request_body" || operation == "receive_response_headers" || operation == "receive_response_body" || operation == "response_closed"
		allowed = allowed || base == "http2" && (operation == "send_connection_init" || operation == "receive_remote_settings")
	}
	return base + "." + operation, state, allowed
}

func modelHTTPCounts(complete bool, total int64, values ...*int64) bool {
	for _, v := range values {
		if v == nil || *v < 0 || *v > total {
			return false
		}
		total -= *v
	}
	return !complete || total == 0
}

func (h *JiuwenModelHTTP) valid(o *JiuwenModelObservation) bool {
	if h.Schema != 1 || h.Requests == nil || h.Errors == nil {
		return false
	}
	seen := map[string]bool{}
	for _, e := range h.Errors {
		if seen[e] {
			return false
		}
		seen[e] = true
		switch e {
		case "client_install_failed", "request_hook_failed", "response_hook_failed", "transport_hook_failed", "unsupported_transport_event", "request_identity_conflict", "send_without_request", "sdk_stream_hook_failed":
		default:
			return false
		}
	}
	seen = map[string]bool{}
	for _, r := range h.Requests {
		if !nativeSpanID(r.ID, 32) || seen[r.ID] || r.Start == nil || *r.Start < *o.Start || r.Terminal == nil || r.Events == nil || r.Body == nil || r.Close == nil {
			return false
		}
		seen[r.ID] = true
		for _, point := range []*int64{r.Start, r.Headers, r.SendEnd, r.End} {
			if point != nil && (*point < *r.Start || o.End != nil && *point > *o.End) {
				return false
			}
		}
		if *r.Terminal != (r.End != nil) {
			return false
		}
		if !*r.Terminal && r.Outcome != "" {
			return false
		}
		if *r.Terminal {
			switch r.Outcome {
			case "exhausted", "error", "cancelled", "consumer_closed":
			default:
				return false
			}
		}
		if r.SendEnd == nil && r.SendOutcome != "" || r.SendEnd != nil && r.SendOutcome != "succeeded" && r.SendOutcome != "failed" && r.SendOutcome != "cancelled" {
			return false
		}
		if r.Headers != nil && (r.HTTPStatus == nil || *r.HTTPStatus < 100 || *r.HTTPStatus > 599) || r.Headers == nil && r.HTTPStatus != nil {
			return false
		}
		if r.SSE != nil && r.SSE.Done != nil && (r.Headers == nil || *r.SSE.Done < *r.Headers ||
			r.End != nil && *r.SSE.Done > *r.End || o.End != nil && *r.SSE.Done > *o.End) {
			return false
		}
		b, c := r.Body, r.Close
		if !modelNonnegative(b.Calls, b.Yielded, b.Exhausted, b.Failed, b.Cancelled, b.Duration, b.Bytes, c.Calls, c.Returned, c.Failed, c.Cancelled, c.Duration) ||
			!modelHTTPCounts(*o.Terminal && *r.Terminal, *b.Calls, b.Yielded, b.Exhausted, b.Failed, b.Cancelled) || !modelHTTPCounts(*o.Terminal && *r.Terminal, *c.Calls, c.Returned, c.Failed, c.Cancelled) {
			return false
		}
		if *b.Calls == 0 && (*b.Duration != 0 || *b.Bytes != 0) || *c.Calls == 0 && *c.Duration != 0 {
			return false
		}
		if r.End != nil && (*b.Duration > *r.End-*r.Start || *c.Duration > *r.End-*r.Start || r.SendEnd != nil && *r.SendEnd > *r.End || r.Headers != nil && *r.Headers > *r.End) {
			return false
		}
		last := *r.Start
		for _, event := range r.Events {
			_, _, allowed := modelHTTPEvent(event.Name)
			if !allowed || event.Offset == nil || *event.Offset < last || r.End != nil && *event.Offset > *r.End || o.End != nil && *event.Offset > *o.End {
				return false
			}
			last = *event.Offset
		}
	}
	return true
}

func (r JiuwenModelHTTPRequest) attributes() map[string]any {
	b, c := r.Body, r.Close
	a := map[string]any{"native_http_request_id": r.ID, "http_terminal_observed": *r.Terminal,
		"http_lifecycle_outcome": r.Outcome, "http_send_outcome": r.SendOutcome, "http_status": r.HTTPStatus,
		"http_body_pull_calls": *b.Calls, "http_body_pull_yielded": *b.Yielded, "http_body_pull_exhausted": *b.Exhausted,
		"http_body_pull_failed": *b.Failed, "http_body_pull_cancelled": *b.Cancelled, "http_body_pull_duration_ns": *b.Duration, "http_body_bytes": *b.Bytes,
		"http_body_eof_observed": *b.Exhausted > 0,
		"http_close_calls":       *c.Calls, "http_close_returned": *c.Returned, "http_close_failed": *c.Failed, "http_close_cancelled": *c.Cancelled, "http_close_duration_ns": *c.Duration,
		"http_body_measurement_scope":      "await_underlying_httpx_stream_next_including_io_buffering_and_scheduling_excluding_consumer_gaps",
		"http_transport_measurement_scope": "httpcore_callbacks_not_pure_network_receive_body_window_includes_consumer_pauses"}
	if r.SSE != nil {
		a["http_sse_done_observed"] = r.SSE.Done != nil
	}
	return a
}

func (r JiuwenModelHTTPRequest) protocolCompleteClose(o *JiuwenModelObservation) bool {
	return r.SSE != nil && r.SSE.Done != nil && *r.Terminal && r.Outcome == "consumer_closed" &&
		r.SendOutcome == "succeeded" && r.HTTPStatus != nil && *r.HTTPStatus >= 200 && *r.HTTPStatus < 300 &&
		*r.Body.Failed == 0 && *r.Body.Cancelled == 0 && *r.Close.Returned > 0 && *r.Close.Failed == 0 && *r.Close.Cancelled == 0 &&
		!o.IsInvoke() && *o.Terminal && o.Outcome == "exhausted" && o.Completeness == "complete"
}

func (r JiuwenModelHTTPRequest) transportOutcome() string {
	if *r.Body.Failed > 0 || *r.Close.Failed > 0 || r.SendOutcome == "failed" {
		return "failed"
	}
	if *r.Body.Cancelled > 0 || *r.Close.Cancelled > 0 || r.SendOutcome == "cancelled" {
		return "canceled"
	}
	if r.Outcome == "exhausted" {
		return "succeeded"
	}
	return r.Outcome
}

func (s *AnalysisSnapshot) jiuwenModelHTTPSnapshot(a traceAttempt) {
	c := SourceCoverage{Source: "jiuwen_model_http", AttemptID: a.AttemptID, Integrity: "complete", Status: "complete", Missing: []string{}}
	seen := map[string]int{}
	observations := []AnalysisNativeSpan{}
	for _, span := range s.NativeSpans {
		if span.AttemptID == a.AttemptID && span.Model != nil && span.Model.HTTP != nil && span.Model.Valid() {
			observations = append(observations, span)
			for _, r := range span.Model.HTTP.Requests {
				seen[r.ID]++
			}
		}
	}
	if len(observations) == 0 {
		return
	}
	mark := func(reason string) { c.Status = "incomplete"; c.Missing = append(c.Missing, reason) }
	servers := map[string][]AnalysisInterval{}
	for _, i := range s.Intervals {
		if i.AttemptID == a.AttemptID && i.Name == "model.http_request" && i.Attributes["native_http_identity_status"] == "exact" {
			key, _ := i.Attributes["native_http_request_id"].(string)
			servers[key] = append(servers[key], i)
		}
	}
	for _, span := range observations {
		o := span.Model
		if len(o.HTTP.Errors) > 0 {
			mark("http_observation_errors")
		}
		for _, r := range o.HTTP.Requests {
			c.Started++
			attrs := r.attributes()
			attrs["http_transport_outcome"] = r.transportOutcome()
			attrs["http_observation_errors"] = o.HTTP.Errors
			attrs["native_observer_operation_id"] = span.ID
			attrs["http_clock_domain"] = o.Clock.Domain
			attrs["http_protocol_complete_consumer_close"] = r.protocolCompleteClose(o)
			id := stableAnalysisID("jiuwen-model-http", a.AttemptID, span.ID, r.ID)
			point := func(name string, offset int64, sequence uint64) AnalysisEvent {
				e := analysisEvent(span.EvidenceRef, sequence, name, jiuwenModelHTTPCategory, o.Clock.Domain, jiuwenModelHTTPScope, offset, span.AnalysisIdentity, attrs)
				e.ID = stableAnalysisID("jiuwen-model-http-event", id, name, strconv.FormatUint(sequence, 10))
				return e
			}
			start := point("jiuwen.model.http.started", *r.Start, 0)
			s.Events = append(s.Events, start)
			if *r.Terminal {
				end := point("jiuwen.model.http.finished", *r.End, 0)
				s.Events = append(s.Events, end)
				s.interval(id, "jiuwen.model.http.lifecycle", jiuwenModelHTTPCategory, jiuwenModelHTTPScope, r.transportOutcome(), start, end, attrs)
				s.Edges = append(s.Edges, AnalysisEdge{From: span.ID, To: id, Kind: "model_http_measurement_identity", Correlation: "exact_id", EvidenceRefs: []string{span.EvidenceRef}})
				c.Paired++
			} else {
				mark("http_terminal_not_observed")
			}
			if r.Headers != nil {
				s.Events = append(s.Events, point("jiuwen.model.http.response_headers", *r.Headers, 0))
			}
			if r.SSE != nil {
				if r.SSE.Done != nil {
					s.Events = append(s.Events, point("jiuwen.model.http.sse_done", *r.SSE.Done, 0))
				} else {
					mark("sse_protocol_terminal_not_observed")
				}
			}
			if r.SendEnd != nil {
				end := point("jiuwen.model.http.send_finished", *r.SendEnd, 0)
				s.Events = append(s.Events, end)
				child := stableAnalysisID("jiuwen-model-http-send", id)
				s.interval(child, "jiuwen.model.http.send", jiuwenModelHTTPCategory, "httpx_request_hook_until_sdk_send_return_or_exception_not_body_completion", r.SendOutcome, start, end, attrs)
				if *r.Terminal {
					s.Edges = append(s.Edges, AnalysisEdge{From: id, To: child, Kind: "parent", Correlation: "exact_id", EvidenceRefs: []string{span.EvidenceRef}})
				}
			}
			pending := map[string]AnalysisEvent{}
			ambiguous := map[string]bool{}
			closed := map[string]bool{}
			for n, event := range r.Events {
				phase, state, _ := modelHTTPEvent(event.Name)
				p := point("jiuwen.model.http."+event.Name, *event.Offset, uint64(n+1))
				s.Events = append(s.Events, p)
				c.ObservedEvents++
				if state == "started" {
					if _, exists := pending[phase]; exists {
						mark("duplicate_transport_phase_start")
						ambiguous[phase] = true
						delete(pending, phase)
					}
					if !ambiguous[phase] {
						pending[phase] = p
					}
				} else if ambiguous[phase] {
					// A repeated start has no unique matching end. Keep its raw points.
					continue
				} else if begin, found := pending[phase]; found {
					child := stableAnalysisID("jiuwen-model-http-phase", id, begin.ID)
					s.interval(child, "jiuwen.model.http."+phase, jiuwenModelHTTPCategory, "httpcore_callback_window", state, begin, p, attrs)
					if *r.Terminal {
						s.Edges = append(s.Edges, AnalysisEdge{From: id, To: child, Kind: "parent", Correlation: "exact_id", EvidenceRefs: []string{span.EvidenceRef}})
					}
					delete(pending, phase)
					if state == "complete" && strings.HasSuffix(phase, ".response_closed") {
						closed[strings.TrimSuffix(phase, ".response_closed")] = true
					}
				} else {
					mark("transport_phase_start_missing")
				}
			}
			for phase := range pending {
				// SDK DONE followed by a successful native Model terminal and real
				// close explains this open callback; it is not a body EOF endpoint.
				if strings.HasSuffix(phase, ".receive_response_body") &&
					closed[strings.TrimSuffix(phase, ".receive_response_body")] && r.protocolCompleteClose(o) {
					continue
				}
				mark("transport_phase_terminal_missing")
			}
			matches := servers[r.ID]
			association := "server_not_observed"
			if len(matches) > 1 || seen[r.ID] != 1 {
				association = "ambiguous_request_identity"
			} else if len(matches) == 1 {
				if o.IdentityStatus == "exact" && matches[0].Attributes["native_llm_call_id"] == o.Identity.Call {
					association = "exact_id"
					if *r.Terminal {
						s.Edges = append(s.Edges, AnalysisEdge{From: id, To: matches[0].ID, Kind: "model_http_request_identity", Correlation: "exact_id", EvidenceRefs: append([]string{span.EvidenceRef}, matches[0].EvidenceRefs...)})
					}
				} else {
					association = "conflicting_native_call_identity"
				}
			}
			attrs["http_server_association"] = association
			if association != "exact_id" {
				mark(association)
			}
		}
	}
	expected := c.Started
	c.ExpectedOperations = &expected
	s.Coverage = append(s.Coverage, c)
}
