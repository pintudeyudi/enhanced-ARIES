package performance

import "math"

// JiuwenNativeObservation preserves allowlisted SDK measurements. Callback
// durations have no epoch anchor and must never be placed on the wall timeline.
type JiuwenNativeObservation struct {
	Schema                int      `json:"schema_version"`
	Role                  string   `json:"semantic_role"`
	LLMCallID             string   `json:"llm_call_id,omitempty"`
	Streaming             *bool    `json:"streaming,omitempty"`
	FirstChunkElapsedMS   *float64 `json:"first_chunk_elapsed_ms,omitempty"`
	FinalizationElapsedMS *float64 `json:"finalization_elapsed_ms,omitempty"`
	RetainedEventCount    *int64   `json:"retained_event_count"`
	DroppedEventCount     *int64   `json:"dropped_event_count,omitempty"`
}

func (o *JiuwenNativeObservation) Valid() bool {
	if o == nil || o.Schema != 1 || o.RetainedEventCount == nil || *o.RetainedEventCount < 0 || o.DroppedEventCount != nil && (*o.DroppedEventCount < 0 || *o.DroppedEventCount > math.MaxUint32) {
		return false
	}
	switch o.Role {
	case "root", "tool", "provider", "model_stream", "model_invoke", "llm_call", "llm_reasoning", "react_step", "task_iteration", "agent_invoke", "other":
	default:
		return false
	}
	if o.LLMCallID != "" && !validAnalysisIdentity(o.LLMCallID) {
		return false
	}
	if o.Role != "llm_call" && (o.LLMCallID != "" || o.Streaming != nil || o.FirstChunkElapsedMS != nil || o.FinalizationElapsedMS != nil) {
		return false
	}
	for _, value := range []*float64{o.FirstChunkElapsedMS, o.FinalizationElapsedMS} {
		if value != nil && (math.IsNaN(*value) || math.IsInf(*value, 0) || *value < 0) {
			return false
		}
	}
	return (o.FirstChunkElapsedMS == nil || o.Streaming == nil || *o.Streaming) &&
		(o.FirstChunkElapsedMS == nil || o.FinalizationElapsedMS == nil || *o.FinalizationElapsedMS >= *o.FirstChunkElapsedMS)
}

// Both exporters use the same validated fields, without inspecting raw OTLP.
func (o *JiuwenNativeObservation) attributes(attrs map[string]any) {
	if o == nil {
		return
	}
	attrs["native_semantic_role"] = o.Role
	attrs["native_retained_event_count"] = *o.RetainedEventCount
	attrs["native_span_event_scope"] = "all_source_span_events_not_only_chunks_not_reexported"
	if o.DroppedEventCount != nil {
		attrs["native_dropped_event_count"] = *o.DroppedEventCount
	}
	if o.LLMCallID != "" {
		attrs["native_llm_call_id"] = o.LLMCallID
		attrs["native_llm_call_id_scope"] = "native_call_scope_not_model_service_request_identity"
	}
	if o.Streaming != nil {
		attrs["native_llm_streaming"] = *o.Streaming
	}
	if o.FirstChunkElapsedMS != nil || o.FinalizationElapsedMS != nil {
		attrs["native_llm_timing_scope"] = "callback_state_monotonic_elapsed_no_epoch_anchor"
	}
	if o.FirstChunkElapsedMS != nil {
		attrs["native_llm_first_chunk_elapsed_ms"] = *o.FirstChunkElapsedMS
		attrs["native_llm_first_chunk_scope"] = "first_any_chunk_not_first_visible_token"
	}
	if o.FinalizationElapsedMS != nil {
		attrs["native_llm_finalization_elapsed_ms"] = *o.FinalizationElapsedMS
	}
}

func (s *AnalysisSnapshot) jiuwenNativeEventCoverage(attempt string, spans []AnalysisNativeSpan) {
	c := SourceCoverage{Source: "jiuwen_native_span_events", AttemptID: attempt, Integrity: "complete", Status: "unknown",
		Missing: []string{"counts_cover_retained_spans_only", "source_span_events_not_reexported"}}
	var declared, dropped uint64
	allDropCounts, positiveDrops := true, false
	for _, span := range spans {
		if span.Observation == nil {
			allDropCounts = false
			continue
		}
		declared++
		c.ObservedEvents += uint64(*span.Observation.RetainedEventCount)
		if span.Observation.DroppedEventCount == nil {
			allDropCounts = false
		} else {
			dropped += uint64(*span.Observation.DroppedEventCount)
			positiveDrops = positiveDrops || *span.Observation.DroppedEventCount > 0
		}
	}
	if declared == 0 {
		return // Historical indexes did not capture this separate denominator.
	}
	if allDropCounts {
		c.DroppedEvents = &dropped
	} else {
		c.Missing = append(c.Missing, "source_drop_count_not_reported_for_every_span")
	}
	if positiveDrops {
		c.Status = "incomplete"
		c.Missing = append(c.Missing, "source_span_events_dropped")
	}
	s.Coverage = append(s.Coverage, c)
}
