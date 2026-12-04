package performance

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestJiuwenHealthProbeSnapshotCountsStayOnExistingParent(t *testing.T) {
	pair := summaryPair("health", "task", "task", "succeeded", 90)
	for i := range pair {
		pair[i].Operation = "jiuwen.start.health"
		pair[i].OccurrenceID = "occ"
	}
	observation := Event{Identity: pair[0].Identity, EventType: "observation", Operation: "jiuwen.start.health.observation",
		ParentOperationID: "health", ObservedOffsetNS: 95, Status: "succeeded", MeasurementScope: "health_probe_and_retry_wait_cumulative",
		HealthProbe: &JiuwenHealthProbeObservation{SchemaVersion: 1, Attempts: 2, Succeeded: 1, Failed: 1, RequestDurationNS: 20, RetryWaitDurationNS: 60}}
	directory := summaryRecording(t, []Event{pair[0], observation, pair[1]})
	s, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	if len(s.Intervals) != 1 || s.Intervals[0].DurationNS != 90 || s.Intervals[0].Attributes["health_probe_attempts"] != int64(2) {
		t.Fatal("cumulative times became invented intervals or changed parent")
	}
	out, err := ProjectOTLP(s)
	if err != nil {
		t.Fatal(err)
	}
	if out.Manifest.SpanEventCount != 1 || out.Manifest.SpanCount != 1 {
		t.Fatal("health summary lost exact OTLP parent")
	}
	for _, test := range []string{"sum_exceeds_parent", "duplicate", "wrong_parent"} {
		t.Run(test, func(t *testing.T) {
			copy := *observation.HealthProbe
			bad := observation
			bad.HealthProbe = &copy
			events := []Event{pair[0], bad, pair[1]}
			switch test {
			case "sum_exceeds_parent":
				copy.RequestDurationNS = 100
			case "duplicate":
				events = []Event{pair[0], bad, bad, pair[1]}
			case "wrong_parent":
				events[1].ParentOperationID = "other"
			}
			s, _ := BuildSnapshot(summaryRecording(t, events))
			if s.IntegrityStatus != "incomplete" || s.Intervals[0].Attributes["health_probe_attempts"] != nil {
				t.Fatal("invalid summary attached")
			}
		})
	}
}

func TestJiuwenHealthProbeMissingNullAndBadTypesNeverBecomeZero(t *testing.T) {
	valid := `{"schema_version":1,"attempts":1,"succeeded":1,"failed":0,"timeout":0,"canceled":0,"request_duration_ns":0,"retry_wait_duration_ns":0}`
	var observation JiuwenHealthProbeObservation
	if json.Unmarshal([]byte(valid), &observation) != nil {
		t.Fatal("explicit zero rejected")
	}
	for _, bad := range []string{
		strings.Replace(valid, `"failed":0,`, "", 1), strings.Replace(valid, `"failed":0`, `"failed":null`, 1),
		strings.Replace(valid, `"failed":0`, `"failed":false`, 1), strings.Replace(valid, `"failed":0`, `"failed":-1`, 1),
		strings.Replace(valid, `"failed":0`, `"failed":1`, 1), strings.Replace(valid, `"failed":0`, `"failed":0,"failed":0`, 1),
	} {
		if json.Unmarshal([]byte(bad), &observation) == nil {
			t.Fatal("invalid counters accepted")
		}
	}
}
