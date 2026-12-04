package performance

import (
	"errors"
	"math"
)

// Counter args must stay numeric. Their units, owner and evidence belong in
// metadata rather than becoming bogus extra counter series in Perfetto.
type TraceResourceStream struct {
	ID             string                         `json:"stream_id"`
	Name           string                         `json:"counter_name"`
	Source         string                         `json:"source"`
	Owner          string                         `json:"owner_id"`
	Scope          string                         `json:"measurement_scope"`
	Purpose        string                         `json:"purpose,omitempty"`
	TimeBasis      string                         `json:"time_basis"`
	Integrity      string                         `json:"integrity_status"`
	EvidenceRefs   []string                       `json:"evidence_refs"`
	Metrics        map[string]TraceResourceMetric `json:"metrics"`
	Samples        int                            `json:"samples"`
	EmittedSamples int                            `json:"emitted_samples"`
	SkippedSamples int                            `json:"skipped_samples"`
}

type TraceResourceMetric struct {
	Unit string `json:"unit"`
	Kind string `json:"kind"`
}

func (t *Trace) resourceCounters(snapshot AnalysisSnapshot, domain string, pid int) error {
	if snapshot.Resources == nil {
		return nil
	}
	for _, stream := range snapshot.Resources.Streams {
		if stream.ClockDomain != domain || stream.TimeBasis != "guest_monotonic_sampling_bracket" {
			continue
		}
		meta := TraceResourceStream{ID: stream.ID, Name: stream.Source + " | " + stream.OwnerID,
			Source: stream.Source, Owner: stream.OwnerID, Scope: stream.Scope, Purpose: stream.Purpose,
			TimeBasis: stream.TimeBasis, Integrity: stream.IntegrityStatus, EvidenceRefs: stream.EvidenceRefs,
			Metrics: map[string]TraceResourceMetric{}, Samples: len(stream.Samples)}
		var previousEnd *int64
		for _, sample := range stream.Samples {
			start, end := sample.SamplingStartedOffsetNS, sample.SamplingFinishedOffsetNS
			if sample.TimeStatus != "verified" || start == nil || end == nil {
				meta.SkippedSamples++
				continue
			}
			if *start < 0 || *end < *start || previousEnd != nil && *end < *previousEnd {
				return errors.New("invalid guest resource sampling bracket in trace")
			}
			args := map[string]any{}
			for _, v := range sample.Values {
				if !v.ExportEligible {
					continue
				}
				amount, err := v.Value.Float64()
				if err != nil || math.IsInf(amount, 0) || math.IsNaN(amount) || amount < 0 {
					return errors.New("invalid guest resource counter value")
				}
				metric := TraceResourceMetric{Unit: v.Unit, Kind: v.Kind}
				if prior, ok := meta.Metrics[v.Name]; ok && prior != metric {
					return errors.New("guest resource counter unit or kind changed")
				}
				meta.Metrics[v.Name] = metric
				args[v.Name+" ["+v.Unit+"]"] = v.Value
				if stream.Source == "guest_collector" && v.Name == "missed_intervals" && amount > 0 && previousEnd != nil && *start > *previousEnd {
					duration := t.micros(*start - *previousEnd)
					t.Events = append(t.Events, TraceEvent{Name: "missed resource sampling schedule", Category: "resource_observation", Phase: "X", PID: pid,
						Timestamp: t.micros(*previousEnd), Duration: &duration, Args: map[string]any{
							"missed_planned_samples": v.Value, "sample_id": sample.ID, "evidence_ref": sample.EvidenceRef,
							"scope": "gap_between_kernel_reads_not_a_workload_pause", "source_line": sample.SourceLine}})
				}
			}
			if len(args) == 0 {
				meta.SkippedSamples++
			} else {
				t.Events = append(t.Events, TraceEvent{Name: meta.Name, Category: "guest_resource", Phase: "C", PID: pid,
					Timestamp: t.micros(*end), Args: args})
				meta.EmittedSamples++
			}
			previousEnd = end
		}
		t.Metadata.ResourceStreams = append(t.Metadata.ResourceStreams, meta)
	}
	if len(t.Metadata.ResourceStreams) > 0 {
		t.Metadata.Limitations = append(t.Metadata.Limitations,
			"Guest counters use the end of each kernel-read bracket on their own monotonic clock, not Runner or ToolCall time.",
			"Counter tracks contain observed values only; lines between points do not establish intermediate values or capture shorter peaks. Explicit missed schedules are marked separately.",
			"Each counter name identifies one resource owner; cumulative CPU/IO/network readings are not rates, per-tool costs, or sums across owners. Numeric precision in Perfetto may be lower than the original snapshot.")
	}
	return nil
}
