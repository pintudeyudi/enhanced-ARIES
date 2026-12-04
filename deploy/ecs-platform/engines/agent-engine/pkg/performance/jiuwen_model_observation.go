package performance

import "time"

const jiuwenModelScope = "native_model_iterator_lifecycle_not_model_compute_or_network"
const jiuwenModelInvokeScope = "native_model_invoke_await_including_callbacks_http_and_parsing_not_model_compute_or_network"

// JiuwenModelObservation retains stream-v1 and invoke-v2 native lifecycles.
// Stream accumulators have no individual endpoints and never become child spans.
type JiuwenModelObservation struct {
	Schema         int                  `json:"schema_version"`
	Method         string               `json:"method,omitempty"`
	Clock          jiuwenWorkerClock    `json:"clock"`
	Start          *int64               `json:"start_offset_ns"`
	End            *int64               `json:"end_offset_ns,omitempty"`
	Terminal       *bool                `json:"terminal_observed"`
	Completeness   string               `json:"completeness"`
	IdentityStatus string               `json:"identity_status"`
	Identity       *JiuwenModelIdentity `json:"identity,omitempty"`
	Outcome        string               `json:"outcome,omitempty"`
	Errors         []string             `json:"observation_errors"`
	Pull           *JiuwenModelPull     `json:"pull,omitempty"`
	Gap            *JiuwenModelGap      `json:"consumer_pull_gap,omitempty"`
	Close          *JiuwenModelClose    `json:"close,omitempty"`
	PendingYield   *bool                `json:"pending_consumer_yield,omitempty"`
	HTTP           *JiuwenModelHTTP     `json:"http,omitempty"`
}

type JiuwenModelIdentity struct {
	Trace string `json:"native_trace_id"`
	Span  string `json:"native_span_id"`
	Call  string `json:"llm_call_id"`
}

type JiuwenModelPull struct {
	Calls     *int64 `json:"calls"`
	Yielded   *int64 `json:"yielded"`
	Exhausted *int64 `json:"exhausted"`
	Failed    *int64 `json:"failed"`
	Cancelled *int64 `json:"cancelled"`
	Closed    *int64 `json:"closed"`
	Duration  *int64 `json:"duration_ns"`
}

type JiuwenModelGap struct {
	Count    *int64 `json:"count"`
	Duration *int64 `json:"duration_ns"`
}

type JiuwenModelClose struct {
	Calls     *int64 `json:"calls"`
	Returned  *int64 `json:"returned"`
	Failed    *int64 `json:"failed"`
	Cancelled *int64 `json:"cancelled"`
	Duration  *int64 `json:"duration_ns"`
}

func modelNonnegative(values ...*int64) bool {
	for _, value := range values {
		if value == nil || *value < 0 {
			return false
		}
	}
	return true
}

func modelSumIs(total int64, values ...*int64) bool {
	for _, value := range values {
		if value == nil || *value < 0 || *value > total {
			return false
		}
		total -= *value
	}
	return total == 0
}

func validNativeModelCallID(value string) bool {
	if value == "" || len(value) > 256 {
		return false
	}
	for _, c := range value {
		if c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '_' || c == '.' || c == ':' || c == '-' {
			continue
		}
		return false
	}
	return true
}

func (o *JiuwenModelObservation) IsInvoke() bool {
	return o != nil && o.Schema == 2 && o.Method == "invoke"
}

func (o *JiuwenModelObservation) Valid() bool {
	if o == nil || !(o.Schema == 1 && o.Method == "" || o.IsInvoke()) || o.Start == nil || *o.Start < 0 || o.Terminal == nil || o.Errors == nil {
		return false
	}
	c := o.Clock
	if !validAnalysisIdentity(c.Emitter) || c.Domain != "jiuwen-model/"+c.Emitter || c.Before <= 0 || c.After < c.Before || c.Origin != c.Before+(c.After-c.Before)/2 || c.Unix <= 0 {
		return false
	}
	if o.Identity != nil && (!nativeSpanID(o.Identity.Trace, 32) || !nativeSpanID(o.Identity.Span, 16) || !validNativeModelCallID(o.Identity.Call)) {
		return false
	}
	if o.HTTP != nil && !o.HTTP.valid(o) {
		return false
	}
	switch o.IdentityStatus {
	case "exact":
		if o.Identity == nil {
			return false
		}
	case "unavailable":
		if o.Identity != nil {
			return false
		}
	case "conflict":
	default:
		return false
	}
	seen := map[string]bool{}
	for _, name := range o.Errors {
		if seen[name] {
			return false
		}
		seen[name] = true
		switch name {
		case "observation_start_failed", "attribute_write_failed", "native_identity_conflict", "native_identity_invalid", "concurrent_iterator_operation", "header_identity_conflict", "header_hook_failed":
		default:
			return false
		}
	}
	if !*o.Terminal {
		return o.Completeness == "incomplete" && o.End == nil && o.Outcome == "" && o.Pull == nil && o.Gap == nil && o.Close == nil && o.PendingYield == nil
	}
	if o.IsInvoke() {
		expected := "complete"
		if len(o.Errors) > 0 || o.IdentityStatus != "exact" {
			expected = "partial"
		}
		return o.End != nil && *o.End >= *o.Start && o.Pull == nil && o.Gap == nil && o.Close == nil && o.PendingYield == nil &&
			(o.Outcome == "returned" || o.Outcome == "error" || o.Outcome == "cancelled") && o.Completeness == expected
	}
	if o.End == nil || *o.End < *o.Start || o.Pull == nil || o.Gap == nil || o.Close == nil || o.PendingYield == nil {
		return false
	}
	switch o.Outcome {
	case "exhausted", "error", "cancelled", "consumer_closed":
	default:
		return false
	}
	p, g, close := o.Pull, o.Gap, o.Close
	if !modelNonnegative(p.Calls, p.Yielded, p.Exhausted, p.Failed, p.Cancelled, p.Closed, p.Duration, g.Count, g.Duration, close.Calls, close.Returned, close.Failed, close.Cancelled, close.Duration) ||
		!modelSumIs(*p.Calls, p.Yielded, p.Exhausted, p.Failed, p.Cancelled, p.Closed) || !modelSumIs(*close.Calls, close.Returned, close.Failed, close.Cancelled) || *g.Count > *p.Yielded {
		return false
	}
	remaining := *o.End - *o.Start
	for _, duration := range []*int64{p.Duration, g.Duration, close.Duration} {
		if *duration > remaining {
			return false
		}
		remaining -= *duration
	}
	if (*g.Count == 0 && *g.Duration != 0) || (*close.Calls == 0 && *close.Duration != 0) || (*p.Calls == 0 && *p.Duration != 0) {
		return false
	}
	expected := "complete"
	if *o.PendingYield || len(o.Errors) > 0 || o.IdentityStatus != "exact" {
		expected = "partial"
	}
	return o.Completeness == expected
}

func (o *JiuwenModelObservation) attributes(attrs map[string]any) {
	if o == nil {
		return
	}
	attrs["model_observation_schema_version"] = o.Schema
	attrs["model_observation_completeness"] = o.Completeness
	attrs["model_terminal_observed"] = *o.Terminal
	attrs["model_identity_status"] = o.IdentityStatus
	attrs["model_clock_domain"] = o.Clock.Domain
	attrs["model_start_offset_ns"] = *o.Start
	attrs["model_measurement_scope"] = jiuwenModelScope
	if o.IsInvoke() {
		attrs["model_method"], attrs["model_measurement_scope"] = "invoke", jiuwenModelInvokeScope
	} else {
		attrs["model_accumulator_scope"] = "iterator_pull_consumer_gap_and_explicit_close_not_disjoint_child_spans"
	}
	attrs["model_observation_errors"] = o.Errors
	if o.Identity != nil {
		attrs["model_native_trace_id"], attrs["model_native_span_id"], attrs["native_llm_call_id"] = o.Identity.Trace, o.Identity.Span, o.Identity.Call
	}
	if o.End != nil {
		attrs["model_end_offset_ns"] = *o.End
	}
	if o.Outcome != "" {
		if o.IsInvoke() {
			attrs["model_invoke_outcome"] = o.Outcome
		} else {
			attrs["model_iterator_outcome"] = o.Outcome
		}
	}
	if o.PendingYield != nil {
		attrs["model_pending_consumer_yield"] = *o.PendingYield
	}
	if p := o.Pull; p != nil {
		attrs["model_pull_calls"], attrs["model_pull_yielded"], attrs["model_pull_exhausted"] = *p.Calls, *p.Yielded, *p.Exhausted
		attrs["model_pull_failed"], attrs["model_pull_cancelled"], attrs["model_pull_closed"], attrs["model_pull_duration_ns"] = *p.Failed, *p.Cancelled, *p.Closed, *p.Duration
	}
	if g := o.Gap; g != nil {
		attrs["model_consumer_pull_gap_count"], attrs["model_consumer_pull_gap_duration_ns"] = *g.Count, *g.Duration
	}
	if c := o.Close; c != nil {
		attrs["model_close_calls"], attrs["model_close_returned"], attrs["model_close_failed"], attrs["model_close_cancelled"], attrs["model_close_duration_ns"] = *c.Calls, *c.Returned, *c.Failed, *c.Cancelled, *c.Duration
	}
}

// Each sampled llm.call of this method requires one exact observation when
// its collector declares it enabled. Historical indexes remain optional.
func (s *AnalysisSnapshot) jiuwenModelSnapshot(a traceAttempt, expected *bool, invoke bool) {
	method, scope := "stream", jiuwenModelScope
	if invoke {
		method, scope = "invoke", jiuwenModelInvokeScope
	}
	category := "jiuwen_model_" + method
	llms := map[string][]AnalysisNativeSpan{}
	byCall := map[string][]AnalysisNativeSpan{}
	observations := []AnalysisNativeSpan{}
	denominator := uint64(0)
	unknownStreaming := false
	for _, span := range s.NativeSpans {
		if span.AttemptID != a.AttemptID {
			continue
		}
		if span.Model != nil && span.Model.IsInvoke() == invoke {
			observations = append(observations, span)
		}
		n := span.Observation
		if n == nil || n.Role != "llm_call" {
			continue
		}
		llms[span.TraceID+"/"+span.SpanID] = append(llms[span.TraceID+"/"+span.SpanID], span)
		if n.LLMCallID != "" {
			byCall[n.LLMCallID] = append(byCall[n.LLMCallID], span)
		}
		if n.Streaming == nil {
			unknownStreaming = true
		} else if *n.Streaming != invoke {
			denominator++
		}
	}
	if !invoke {
		s.jiuwenModelRequestLinks(a, byCall)
	}
	if expected == nil && len(observations) == 0 {
		return
	}
	coverage := SourceCoverage{Source: category + "_observation", AttemptID: a.AttemptID, Integrity: "complete", Status: "complete", ExpectedOperations: &denominator, ObservedEvents: uint64(len(observations)), Missing: []string{}}
	if expected != nil && !*expected {
		coverage.Status = "not_enabled"
		if len(observations) > 0 {
			s.problem("Jiuwen disabled model observation has observed objects")
			coverage.Integrity, coverage.Status = "incomplete", "incomplete"
		}
		s.Coverage = append(s.Coverage, coverage)
		return
	}
	mark := func(reason string) {
		coverage.Status = "incomplete"
		coverage.Missing = append(coverage.Missing, reason)
	}
	if expected == nil || unknownStreaming {
		coverage.Status = "unknown"
		coverage.Missing = append(coverage.Missing, method+"_observation_declaration_or_denominator_unknown")
	}
	if unknownStreaming {
		coverage.ExpectedOperations = nil
	}
	counts := map[string]int{}
	for _, span := range observations {
		o := span.Model
		if o == nil || !o.Valid() || o.IdentityStatus != "exact" {
			continue
		}
		matches := llms[o.Identity.Trace+"/"+o.Identity.Span]
		if len(matches) == 1 && matches[0].Observation.LLMCallID == o.Identity.Call {
			counts[matches[0].ID]++
		}
	}
	clocks := map[string]jiuwenWorkerClock{}
	for _, span := range observations {
		o := span.Model
		if !o.Valid() {
			s.problem("Jiuwen model observation metadata invalid")
			mark("invalid_observation")
			continue
		}
		coverage.Started++
		if previous, ok := clocks[o.Clock.Domain]; ok && previous != o.Clock {
			s.problem("Jiuwen model monotonic clock changed its anchor")
			mark("conflicting_clock")
			continue
		}
		clocks[o.Clock.Domain] = o.Clock
		origin := time.Unix(0, o.Clock.Unix).UTC()
		if !s.clock(AnalysisClock{ID: o.Clock.Domain, EmitterID: o.Clock.Emitter, OriginUTC: &origin, Alignment: "local_monotonic_anchor", EvidenceRef: span.EvidenceRef}) {
			mark("conflicting_clock")
			continue
		}
		attrs := map[string]any{"native_observer_operation_id": span.ID, "anchor_uncertainty_ns": (o.Clock.After-o.Clock.Before)/2 + (o.Clock.After-o.Clock.Before)%2, "cross_host_alignment": "unverified"}
		o.attributes(attrs)
		var target *AnalysisNativeSpan
		association := "identity_" + o.IdentityStatus
		if o.IdentityStatus == "exact" {
			matches := llms[o.Identity.Trace+"/"+o.Identity.Span]
			association = "native_llm_not_found"
			if len(matches) == 1 && matches[0].Observation.LLMCallID == o.Identity.Call && matches[0].Observation.Streaming != nil && *matches[0].Observation.Streaming != invoke && counts[matches[0].ID] == 1 {
				match := matches[0]
				target = &match
				association = "exact_id"
			} else {
				mark("missing_or_conflicting_native_llm_identity")
			}
		} else {
			mark("model_observation_identity_not_exact")
		}
		attrs["native_llm_association"] = association
		if target != nil {
			attrs["native_llm_operation_id"] = target.ID
		}
		id := stableAnalysisID("jiuwen-model", a.AttemptID, span.ID)
		point := func(name string, offset int64) AnalysisEvent {
			e := analysisEvent(span.EvidenceRef, uint64(span.SourceLine), name, category, o.Clock.Domain, scope, offset, span.AnalysisIdentity, attrs)
			e.ID = stableAnalysisID("jiuwen-model-event", span.ID, name)
			return e
		}
		if !*o.Terminal {
			start := point("jiuwen.model."+method+".started", *o.Start)
			s.Events = append(s.Events, start)
			if invoke {
				attrs["model_invoke_outcome"] = "unknown"
			} else {
				attrs["model_iterator_outcome"] = "unknown"
			}
			mark("model_" + method + "_terminal_not_observed")
			continue
		}
		start, end := point("operation_started", *o.Start), point("operation_finished", *o.End)
		s.Events = append(s.Events, start, end)
		outcome := "failed"
		if o.Outcome == "exhausted" || o.Outcome == "returned" {
			outcome = "succeeded"
		} else if o.Outcome == "cancelled" || o.Outcome == "consumer_closed" {
			outcome = "canceled"
		}
		s.interval(id, "jiuwen.model."+method+".lifecycle", category, scope, outcome, start, end, attrs)
		s.Edges = append(s.Edges, AnalysisEdge{From: span.ID, To: id, Kind: "model_measurement_identity", Correlation: "exact_id", EvidenceRefs: []string{span.EvidenceRef}})
		if target != nil {
			s.Edges = append(s.Edges, AnalysisEdge{From: target.ID, To: id, Kind: "model_call_identity", Correlation: "exact_id", EvidenceRefs: []string{target.EvidenceRef, span.EvidenceRef}})
			coverage.Paired++
		}
		if o.Completeness != "complete" {
			mark("partial_model_observation")
		}
	}
	for _, group := range llms {
		for _, span := range group {
			if span.Observation.Streaming == nil || *span.Observation.Streaming == invoke {
				continue
			}
			if counts[span.ID] != 1 {
				mark(method + "_llm_observation_missing_or_duplicate")
			}
		}
	}
	s.Coverage = append(s.Coverage, coverage)
}

func (s *AnalysisSnapshot) jiuwenModelRequestLinks(a traceAttempt, calls map[string][]AnalysisNativeSpan) {
	c := SourceCoverage{Source: "jiuwen_model_request_identity", AttemptID: a.AttemptID, Integrity: "complete", Status: "complete", Missing: []string{}}
	for i := range s.Intervals {
		request := &s.Intervals[i]
		if request.AttemptID != a.AttemptID || request.Name != "model.http_request" {
			continue
		}
		status, _ := request.Attributes["native_llm_identity_status"].(string)
		if status == "" {
			continue
		}
		c.Started++
		call, _ := request.Attributes["native_llm_call_id"].(string)
		matches := calls[call]
		association := "invalid_identity"
		if status == "exact" {
			association = "native_llm_not_found"
			if len(matches) > 1 {
				association = "ambiguous_native_llm"
			} else if len(matches) == 1 {
				span := matches[0]
				association = "exact_id"
				c.Paired++
				s.Edges = append(s.Edges, AnalysisEdge{From: span.ID, To: request.ID, Kind: "model_request_identity", Correlation: "exact_id", EvidenceRefs: append([]string{span.EvidenceRef}, request.EvidenceRefs...)})
				request.Attributes["native_llm_operation_id"] = span.ID
			}
		}
		request.Attributes["native_llm_association"] = association
		if association != "exact_id" {
			c.Status = "incomplete"
			c.Missing = append(c.Missing, association)
		}
	}
	if c.Started > 0 {
		expected := c.Started
		c.ExpectedOperations = &expected
		s.Coverage = append(s.Coverage, c)
	}
}
