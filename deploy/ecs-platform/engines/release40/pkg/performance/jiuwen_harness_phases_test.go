package performance

import (
	"encoding/json"
	"reflect"
	"slices"
	"testing"
)

func jiuwenHarnessFixture(t *testing.T) (AnalysisSnapshot, string) {
	t.Helper()
	pair := summaryPair("chat-operation", "task", "task", "succeeded", 90)
	for i := range pair {
		pair[i].Operation = "jiuwen.chat"
		pair[i].OccurrenceID = "occ"
	}
	events := []Event{pair[0]}
	for i, offset := range []int64{20, 30, 40, 80, 90} {
		events = append(events, Event{Identity: pair[0].Identity, EventType: "observation",
			Operation: jiuwenChatBoundaries[i+1], ParentOperationID: "chat-operation", ObservedOffsetNS: offset,
			RequestInstanceID: "request", AgentSessionID: "session", SourceComponent: "jiuwenswarm", MeasurementScope: "controller_http_sse_consumption"})
	}
	events = append(events, pair[1])
	directory := summaryRecording(t, events)
	a, err := analyze(directory)
	if err != nil {
		t.Fatal(err)
	}
	s := AnalysisSnapshot{RunID: "run", Summary: a.summary, IntegrityStatus: "complete", CoverageStatus: "unknown"}
	s.runnerSnapshot(a, nil)
	return s, directory
}

func harnessPhases(s AnalysisSnapshot) map[string]AnalysisInterval {
	result := make(map[string]AnalysisInterval)
	for _, interval := range s.Intervals {
		if interval.Category == "jiuwen_harness" {
			result[interval.Name] = interval
		}
	}
	return result
}

func TestJiuwenHarnessPhasesBuildSnapshotExactBoundariesAndProjection(t *testing.T) {
	_, directory := jiuwenHarnessFixture(t)
	s, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	chat := s.Intervals[0]
	if chat.Name != "jiuwen.chat" || chat.StartNS != 10 || chat.EndNS != 100 || chat.DurationNS != 90 || chat.Outcome != "succeeded" {
		t.Fatalf("original chat semantics changed: %+v", chat)
	}
	want := map[string][2]int64{"subscription_prepare": {10, 20}, "response_headers": {20, 30}, "read_stream_to_terminal": {30, 80}, "terminal_drain": {80, 90}, "cleanup": {90, 100}}
	phases := harnessPhases(s)
	if len(phases) != len(want) || len(s.Events) != 7 {
		t.Fatal("phase count wrong or original boundary events changed")
	}
	var total int64
	for name, endpoints := range want {
		phase := phases["jiuwen.harness."+name]
		if phase.StartNS != endpoints[0] || phase.EndNS != endpoints[1] || phase.DurationNS != endpoints[1]-endpoints[0] || phase.Correlation != "exact_id" || phase.ClockDomain != chat.ClockDomain || phase.RequestInstanceID != "request" || phase.AgentSessionID != "session" {
			t.Fatalf("wrong exact phase: %+v", phase)
		}
		if _, copied := phase.Attributes["operation_id"]; copied {
			t.Fatal("derived phase reused recorder ID and made event parent ambiguous")
		}
		if !slices.ContainsFunc(s.Edges, func(edge AnalysisEdge) bool {
			return edge.From == chat.ID && edge.To == phase.ID && edge.Kind == "parent" && edge.Correlation == "exact_id"
		}) {
			t.Fatal("phase missing exact parent edge")
		}
		total += phase.DurationNS
	}
	if total != chat.DurationNS {
		t.Fatal("complete phases do not partition original chat interval")
	}
	for _, coverage := range s.Coverage {
		if coverage.Source == "jiuwen_harness_phases" && (coverage.Paired != 5 || coverage.Started != 5 || coverage.Status != "unknown" || coverage.ExpectedOperations != nil) {
			t.Fatalf("invented global Harness coverage: %+v", coverage)
		}
	}
	out, err := ProjectOTLP(s)
	if err != nil {
		t.Fatal(err)
	}
	if out.Manifest.SpanEventCount != 5 || out.Manifest.UnassociatedInstantEventCount != 0 {
		t.Fatal("derived phases broke existing exact chat lifecycle event projection")
	}
	second, err := BuildSnapshot(directory)
	if err != nil || !reflect.DeepEqual(s, second) {
		t.Fatal("Harness phases made frozen snapshot nondeterministic")
	}
}

func TestJiuwenHarnessPhasesMissingBoundariesPreserveKnownPhases(t *testing.T) {
	for _, test := range []struct {
		boundary string
		missing  []string
	}{
		{"jiuwen.chat.request_started", []string{"subscription_prepare", "response_headers"}},
		{"jiuwen.chat.response_headers", []string{"response_headers", "read_stream_to_terminal"}},
		{"jiuwen.chat.first_sse", nil},
		{"jiuwen.chat.terminal_received", []string{"read_stream_to_terminal", "terminal_drain"}},
		{"jiuwen.chat.stream_drained", []string{"terminal_drain", "cleanup"}},
	} {
		t.Run(test.boundary, func(t *testing.T) {
			s, _ := jiuwenHarnessFixture(t)
			s.Intervals[0].Outcome = "failed"
			s.Events = slices.DeleteFunc(s.Events, func(event AnalysisEvent) bool { return event.Name == test.boundary })
			s.jiuwenHarnessPhases()
			phases := harnessPhases(s)
			if len(phases) != 5-len(test.missing) || s.Intervals[0].Outcome != "failed" || s.IntegrityStatus != "complete" {
				t.Fatal("missing point erased known intervals or changed original failure")
			}
			for _, name := range test.missing {
				if _, exists := phases["jiuwen.harness."+name]; exists {
					t.Fatal("missing phase boundary filled with zero or another event")
				}
			}
			coverage := s.Coverage[len(s.Coverage)-1]
			if coverage.Status != "incomplete" || !slices.Contains(coverage.Missing, test.boundary) {
				t.Fatal("missing original boundary hidden")
			}
		})
	}
}

func TestJiuwenHarnessPhasesRejectConflictingIdentityAndBoundaries(t *testing.T) {
	for _, test := range []struct {
		name   string
		mutate func(*AnalysisSnapshot)
	}{
		{"missing raw parent identity", func(s *AnalysisSnapshot) { delete(s.Intervals[0].Attributes, "operation_id") }},
		{"unverified parent", func(s *AnalysisSnapshot) { s.Intervals[0].Correlation = "time_nearest" }},
		{"ambiguous raw parent", func(s *AnalysisSnapshot) {
			other := s.Intervals[0]
			other.ID, other.Name = "nearby", "unrelated"
			s.Intervals = append(s.Intervals, other)
		}},
		{"foreign attempt", func(s *AnalysisSnapshot) { s.Events[1].AttemptID = "foreign" }},
		{"foreign request", func(s *AnalysisSnapshot) { s.Events[1].RequestInstanceID = "foreign" }},
		{"missing session", func(s *AnalysisSnapshot) { s.Events[1].AgentSessionID = "" }},
		{"outside parent", func(s *AnalysisSnapshot) { s.Events[1].OffsetNS = 101 }},
		{"reversed order", func(s *AnalysisSnapshot) { s.Events[2].OffsetNS = 19 }},
		{"duplicate boundary", func(s *AnalysisSnapshot) {
			event := s.Events[1]
			event.ID = "duplicate"
			s.Events = append(s.Events, event)
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			s, _ := jiuwenHarnessFixture(t)
			test.mutate(&s)
			before, _ := json.Marshal(s.Events)
			s.jiuwenHarnessPhases()
			after, _ := json.Marshal(s.Events)
			if len(harnessPhases(s)) != 0 || s.IntegrityStatus != "incomplete" || string(before) != string(after) {
				t.Fatal("invalid identity/order accepted or original events changed")
			}
		})
	}
}

func TestJiuwenHarnessPhasesNeverJoinUnknownParentOrOtherClock(t *testing.T) {
	s, _ := jiuwenHarnessFixture(t)
	delete(s.Events[1].Attributes, "parent_operation_id")
	s.Events[5].ClockDomain = "other-clock"
	first, second := s, s
	first.jiuwenHarnessPhases()
	second.jiuwenHarnessPhases()
	if len(harnessPhases(first)) != 1 || !reflect.DeepEqual(first, second) {
		t.Fatal("unknown parents joined by time, or orphan accounting nondeterministic")
	}
	phase := harnessPhases(first)["jiuwen.harness.read_stream_to_terminal"]
	if phase.StartNS != 30 || phase.EndNS != 80 {
		t.Fatal("known same-parent segment lost")
	}
}

func TestJiuwenHarnessPhasesRetainObservedZero(t *testing.T) {
	s, _ := jiuwenHarnessFixture(t)
	s.Events[2].OffsetNS = s.Events[1].OffsetNS
	s.jiuwenHarnessPhases()
	phase, found := harnessPhases(s)["jiuwen.harness.response_headers"]
	if !found || phase.DurationNS != 0 || phase.StartEventID == phase.EndEventID {
		t.Fatal("two genuine equal-time boundaries are not a missing measurement")
	}
}
