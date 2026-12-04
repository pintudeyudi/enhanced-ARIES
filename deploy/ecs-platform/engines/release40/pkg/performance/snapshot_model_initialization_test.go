package performance

import (
	"strconv"
	"testing"
)

func TestSnapshotModelInitializationPreservesMeasuredBoundary(t *testing.T) {
	for _, mutation := range []string{"measured", "legacy_absent", "negative", "after_request", "after_admission_close"} {
		t.Run(mutation, func(t *testing.T) {
			root, directory := traceFixture(t)
			events, index := boundaryFixture(t, root)
			index["initialization_finished_offset_ns"] = 6
			switch mutation {
			case "legacy_absent":
				delete(index, "initialization_finished_offset_ns")
			case "negative":
				index["initialization_finished_offset_ns"] = -1
			case "after_request":
				index["initialization_finished_offset_ns"] = 11
			case "after_admission_close":
				index["admission_closed_offset_ns"] = 5
			}
			writeBoundaryFixture(t, root, events, index)
			snapshot, err := BuildSnapshot(directory)
			if mutation != "measured" && mutation != "legacy_absent" {
				if err == nil || snapshot.IntegrityStatus != "incomplete" {
					t.Fatal("inconsistent initialization accepted")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			initializations, requests := 0, 0
			for _, interval := range snapshot.Intervals {
				switch interval.Name {
				case "model.session_initialization":
					initializations++
					if interval.StartNS != 0 || interval.EndNS != 6 || interval.DurationNS != 6 || interval.ClockDomain != "clock" || interval.ModelSessionID != "model" || interval.ModelRequestInstanceID != "" {
						t.Fatal("initialization was assigned a fake clock, duration, or HTTP request")
					}
				case "model.http_request":
					requests++
				}
			}
			want := 1
			if mutation == "legacy_absent" {
				want = 0
			}
			if initializations != want || requests != 2 {
				t.Fatal("legacy evidence or request counts changed")
			}
			if _, err := ProjectTrace(snapshot); err != nil {
				t.Fatal(err)
			}
			if _, err := ProjectOTLP(snapshot); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestSnapshotModelInitializationAndAdmissionHaveDistinctReferencedEvents(t *testing.T) {
	for _, initialized := range []bool{true, false} {
		t.Run(strconv.FormatBool(initialized), func(t *testing.T) {
			root, directory := traceFixture(t)
			events, index := boundaryFixture(t, root)
			index["admission_closed_offset_ns"] = 35
			if initialized {
				index["initialization_finished_offset_ns"] = 6
			}
			writeBoundaryFixture(t, root, events, index)
			snapshot, err := BuildSnapshot(directory)
			if err != nil {
				t.Fatal(err)
			}
			byID, byName := map[string]AnalysisEvent{}, map[string]AnalysisEvent{}
			for _, event := range snapshot.Events {
				if previous, duplicate := byID[event.ID]; duplicate {
					t.Fatalf("events %s and %s share one ID", previous.Name, event.Name)
				}
				byID[event.ID], byName[event.Name] = event, event
			}
			closed, found := byName["model.admission_closed"]
			if !found || closed.ID != stableAnalysisID("event", closed.EvidenceRef, "0") || closed.SourceLine != 0 || closed.OffsetNS != 35 {
				t.Fatal("existing admission identity or index field origin changed")
			}
			start, hasStart := byName["model.session_initialization.started"]
			end, hasEnd := byName["model.session_initialization.finished"]
			if hasStart != initialized || hasEnd != initialized {
				t.Fatal("initialization field presence changed")
			}
			if initialized {
				for _, event := range []AnalysisEvent{start, end} {
					if event.ID != stableAnalysisID("model-index-event", closed.EvidenceRef, event.Name) || event.SourceLine != 0 || event.EvidenceRef != closed.EvidenceRef || event.ClockDomain != closed.ClockDomain || event.AnalysisIdentity != closed.AnalysisIdentity {
						t.Fatal("index point identity, source or clock changed")
					}
				}
			}
			var initialization *AnalysisInterval
			for i := range snapshot.Intervals {
				interval := &snapshot.Intervals[i]
				if interval.Name == "model.session_initialization" {
					if initialization != nil || !initialized || interval.StartEventID != start.ID || interval.EndEventID != end.ID || byID[interval.StartEventID].OffsetNS != interval.StartNS || byID[interval.EndEventID].OffsetNS != interval.EndNS || interval.DurationNS != 6 {
						t.Fatal("initialization lost its unique real endpoints")
					}
					initialization = interval
				}
			}
			if (initialization != nil) != initialized {
				t.Fatal("initialization interval count changed")
			}
			trace, err := ProjectTraceDomain(snapshot, "clock")
			if err != nil {
				t.Fatal(err)
			}
			instants, intervals := 0, 0
			for _, event := range trace.Events {
				if event.Phase == "i" && (event.Name == closed.Name || initialized && (event.Name == start.Name || event.Name == end.Name)) {
					point := byName[event.Name]
					if event.Args["event_id"] != point.ID || event.Args["source_line"] != uint64(0) || event.Timestamp != float64(point.OffsetNS)/1000 {
						t.Fatal("Trace index point identity or microsecond time changed")
					}
					instants++
				}
				if event.Phase == "X" && event.Name == "model.session_initialization" {
					if !initialized || event.Args["start_event_id"] != start.ID || event.Args["end_event_id"] != end.ID || event.Duration == nil || *event.Duration != 0.006 {
						t.Fatal("Trace lost initialization endpoint references")
					}
					intervals++
				}
			}
			wantIntervals, wantInstants := 0, 1
			if initialized {
				wantIntervals, wantInstants = 1, 3
			}
			if intervals != wantIntervals || instants != wantInstants {
				t.Fatal("Trace lost or fabricated initialization/admission evidence")
			}
			otlp, err := ProjectOTLP(snapshot)
			if err != nil {
				t.Fatal(err)
			}
			spans := 0
			for _, span := range otlpSpans(otlp) {
				if span.Name != "model.session_initialization" {
					continue
				}
				begin, _ := otlpAttribute(span.Attributes, "aries.start_event_id")
				finish, _ := otlpAttribute(span.Attributes, "aries.end_event_id")
				spanStart, startErr := strconv.ParseInt(span.StartTimeUnixNano, 10, 64)
				spanEnd, endErr := strconv.ParseInt(span.EndTimeUnixNano, 10, 64)
				if !initialized || begin.StringValue == nil || finish.StringValue == nil || *begin.StringValue != start.ID || *finish.StringValue != end.ID || startErr != nil || endErr != nil || spanEnd-spanStart != 6 {
					t.Fatal("OTLP lost initialization endpoint references or original duration")
				}
				spans++
			}
			if spans != wantIntervals {
				t.Fatal("OTLP initialization count changed")
			}
		})
	}
}
