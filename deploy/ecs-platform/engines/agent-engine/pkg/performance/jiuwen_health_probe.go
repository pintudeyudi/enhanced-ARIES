package performance

import (
	"encoding/json"
	"errors"
)

// JiuwenHealthProbeObservation counts one waitReady loop. Request time includes
// the complete Health call; retry wait includes the ticker/process/context select.
// These cumulative values are not independent timeline intervals.
type JiuwenHealthProbeObservation struct {
	SchemaVersion       int   `json:"schema_version"`
	Attempts            int64 `json:"attempts"`
	Succeeded           int64 `json:"succeeded"`
	Failed              int64 `json:"failed"`
	Timeout             int64 `json:"timeout"`
	Canceled            int64 `json:"canceled"`
	RequestDurationNS   int64 `json:"request_duration_ns"`
	RetryWaitDurationNS int64 `json:"retry_wait_duration_ns"`
}

func (o *JiuwenHealthProbeObservation) UnmarshalJSON(raw []byte) error {
	type plain JiuwenHealthProbeObservation
	var value plain
	if identityJSON(raw, &value, true) != nil || requireFields(raw, "schema_version", "attempts", "succeeded", "failed", "timeout", "canceled", "request_duration_ns", "retry_wait_duration_ns") != nil {
		return errors.New("invalid Jiuwen health probe observation fields")
	}
	*o = JiuwenHealthProbeObservation(value)
	if !o.valid() {
		return errors.New("invalid Jiuwen health probe observation counters")
	}
	return nil
}

func (o JiuwenHealthProbeObservation) valid() bool {
	if o.SchemaVersion != 1 || o.Attempts < 1 || o.Succeeded < 0 || o.Succeeded > 1 || o.Failed < 0 || o.Timeout < 0 || o.Canceled < 0 || o.RequestDurationNS < 0 || o.RetryWaitDurationNS < 0 {
		return false
	}
	remaining := o.Attempts
	for _, n := range []int64{o.Succeeded, o.Failed, o.Timeout, o.Canceled} {
		if n > remaining {
			return false
		}
		remaining -= n
	}
	return remaining == 0
}

func (o JiuwenHealthProbeObservation) attributes() map[string]any {
	return map[string]any{"health_probe_schema_version": o.SchemaVersion, "health_probe_attempts": o.Attempts,
		"health_probe_succeeded": o.Succeeded, "health_probe_failed": o.Failed,
		"health_probe_timeout": o.Timeout, "health_probe_canceled": o.Canceled,
		"health_probe_request_duration_ns": o.RequestDurationNS, "health_probe_retry_wait_duration_ns": o.RetryWaitDurationNS,
		"health_probe_measurement_scope": "cumulative_full_health_calls_and_retry_select_wait_not_network_or_child_intervals"}
}

// Called after runnerSnapshot. The counters remain attributes of their exact
// existing health operation; cumulative time never becomes an invented span.
func (s *AnalysisSnapshot) jiuwenHealthProbeSnapshot(a analysis) {
	seen := map[[2]string]int{}
	for _, event := range a.events {
		if event.HealthProbe != nil {
			seen[[2]string{event.ClockDomain, event.ParentOperationID}]++
		}
	}
	for _, event := range a.events {
		if event.HealthProbe == nil {
			continue
		}
		key := [2]string{event.ClockDomain, event.ParentOperationID}
		coverage := SourceCoverage{Source: "jiuwen_health_probes", AttemptID: event.RunID + "/" + event.OccurrenceID,
			Integrity: "incomplete", Status: "incomplete", ObservedEvents: 1,
			Missing: []string{"per_probe_timeline_not_collected"}}
		parent := -1
		for i, interval := range s.Intervals {
			if interval.ClockDomain == event.ClockDomain && interval.Attributes["operation_id"] == event.ParentOperationID {
				if parent >= 0 {
					parent = -2
					break
				}
				parent = i
			}
		}
		valid := parent >= 0 && seen[key] == 1 && event.Operation == "jiuwen.start.health.observation" && event.EventType == "observation" &&
			event.MeasurementScope == "health_probe_and_retry_wait_cumulative" && event.HealthProbe.valid()
		if valid {
			p, o := s.Intervals[parent], event.HealthProbe
			valid = p.Name == "jiuwen.start.health" && p.Category == "runner" && p.Correlation == "exact_id" && p.Identity == event.Identity &&
				event.ObservedOffsetNS >= p.StartNS && event.ObservedOffsetNS <= p.EndNS && p.Outcome == event.Status &&
				o.RequestDurationNS <= p.DurationNS && o.RetryWaitDurationNS <= p.DurationNS-o.RequestDurationNS &&
				(event.Status == "succeeded") == (o.Succeeded == 1)
		}
		if !valid {
			s.problem("Jiuwen health probe observation parent, counters, or bounds invalid")
			s.Coverage = append(s.Coverage, coverage)
			continue
		}
		attrs := event.HealthProbe.attributes()
		for key, value := range attrs {
			s.Intervals[parent].Attributes[key] = value
		}
		for i := range s.Events {
			if s.Events[i].ClockDomain == event.ClockDomain && s.Events[i].Sequence == event.Sequence {
				for key, value := range attrs {
					s.Events[i].Attributes[key] = value
				}
			}
		}
		coverage.Integrity, coverage.Status = "complete", "complete"
		s.Coverage = append(s.Coverage, coverage)
	}
}

// Keep the explicit field type serializable without custom encoder behavior.
var _ json.Unmarshaler = (*JiuwenHealthProbeObservation)(nil)
