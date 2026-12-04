package performance

import (
	"encoding/json"
	"testing"
)

func TestTraceGuestResourcesKeepObservedValuesOwnersAndMissingSchedule(t *testing.T) {
	_, directory := resourceFixture(t)
	snapshot, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	clock := "guest-resources/sampler"
	snapshot.clock(AnalysisClock{ID: clock, EmitterID: "sampler", OriginUTC: &summaryAnchor, Alignment: "unaligned_guest_resource_monotonic"})
	sample := func(start, end int64, missed string) AnalysisResourceSample {
		return AnalysisResourceSample{ID: "sample-" + missed, TimeStatus: "verified", Status: "collected",
			SamplingStartedOffsetNS: &start, SamplingFinishedOffsetNS: &end,
			Values: []AnalysisResourceValue{
				{Name: "collector_cpu_ns", Value: json.Number("9007199254740993"), Unit: "ns", Kind: "cumulative_counter", ExportEligible: true},
				{Name: "missed_intervals", Value: json.Number(missed), Unit: "count", Kind: "gauge", ExportEligible: true},
				{Name: "unavailable", Value: json.Number("0"), Unit: "bytes", Kind: "gauge", ExportEligible: false, Reason: "not_collected"},
			}}
	}
	stream := resourceStream("run", "guest_collector", "sandbox/sampler", "run/occ", "sampler_process_self", "guest_monotonic_sampling_bracket")
	stream.ClockDomain = clock
	stream.Samples = []AnalysisResourceSample{sample(1000, 2000, "0"), sample(1200000000, 1200000500, "11"), {ID: "unknown", TimeStatus: "not_collected"}}
	snapshot.addResource(stream)
	other := stream
	other.ID, other.OwnerID, other.Source = "second", "other-cgroup", "guest_cgroup"
	snapshot.addResource(other)
	snapshot = sealOTLPFixture(t, snapshot)
	primary, err := ProjectTrace(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	for _, event := range primary.Events {
		if event.Phase == "C" {
			t.Fatal("resource clock aligned to Runner")
		}
	}
	trace, err := ProjectTraceDomain(snapshot, clock)
	if err != nil {
		t.Fatal(err)
	}
	if len(trace.Metadata.ResourceStreams) != 2 {
		t.Fatal("owners merged")
	}
	for _, meta := range trace.Metadata.ResourceStreams {
		if meta.EmittedSamples != 2 || meta.SkippedSamples != 1 || meta.Metrics["collector_cpu_ns"].Kind != "cumulative_counter" {
			t.Fatalf("lost counter receipt: %+v", meta)
		}
	}
	counts, gaps := 0, 0
	names := map[string]bool{}
	for _, event := range trace.Events {
		if event.Phase == "C" {
			counts++
			names[event.Name] = true
			if event.Timestamp != 2 && event.Timestamp != 1200000.5 {
				t.Fatal("not sampling end / microseconds")
			}
			if len(event.Args) != 2 || event.Args["collector_cpu_ns [ns]"] != json.Number("9007199254740993") {
				t.Fatal("values changed or unknown filled with zero")
			}
		}
		if event.Name == "missed resource sampling schedule" {
			gaps++
			if event.Timestamp != 2 || event.Duration == nil || *event.Duration != 1199998 || event.Args["missed_planned_samples"] != json.Number("11") {
				t.Fatal("incorrect observed gap")
			}
		}
	}
	if counts != 4 || len(names) != 2 || gaps != 1 {
		t.Fatal("counter count, owner or missed schedule changed")
	}
	if _, err := json.Marshal(trace); err != nil {
		t.Fatal(err)
	}
}
