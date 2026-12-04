package performance

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func startupFixture(t *testing.T, count int) (string, string, JiuwenStartupObservation) {
	t.Helper()
	root, directory, _ := jiuwenSnapshotFixture(t)
	o := JiuwenStartupObservation{SchemaVersion: 1, RunID: "run", TaskID: "occ", PID: 42, ClockDomain: "jiuwen-startup-" + strings.Repeat("a", 32),
		OriginNS: 101, BeforeNS: 100, AfterNS: 102, UnixNS: 1793000000000000000, Completion: jiuwenStartupCompletion}
	for i, name := range jiuwenStartupMilestones[:count] {
		o.Events = append(o.Events, JiuwenStartupEvent{Sequence: uint64(i + 1), Name: name, OffsetNS: int64(i * 100)})
	}
	raw, _ := json.Marshal(o)
	base := filepath.Join(root, "occ/harness")
	if err := os.WriteFile(filepath.Join(base, "startup-observation.json"), raw, 0600); err != nil {
		t.Fatal(err)
	}
	writeSummaryJSON(t, base, "startup-observation-index.json", map[string]any{"schema_version": 1, "run_id": "run", "task_id": "occ", "expected": true, "collection_status": "collected",
		"raw_file": "startup-observation.json", "raw_sha256": fmt.Sprintf("%x", sha256.Sum256(raw)), "milestones_complete": o.Complete()})
	return root, directory, o
}

func TestJiuwenStartupSnapshotPreservesExactMilestonesAndDualExport(t *testing.T) {
	_, directory, o := startupFixture(t, 15)
	s, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	var intervals []AnalysisInterval
	seen := map[string]bool{}
	for _, e := range s.Events {
		if seen[e.ID] {
			t.Fatal("event ID reused")
		}
		seen[e.ID] = true
	}
	for _, i := range s.Intervals {
		if i.Category == jiuwenStartupCategory {
			intervals = append(intervals, i)
		}
	}
	if len(intervals) != 8 || intervals[0].DurationNS != 1400 || intervals[0].ClockDomain != o.ClockDomain {
		t.Fatal("startup actual windows differ")
	}
	trace, err := ProjectTraceDomain(s, o.ClockDomain)
	if err != nil {
		t.Fatal(err)
	}
	points, spans := 0, 0
	for _, e := range trace.Events {
		if e.Category == jiuwenStartupCategory {
			if e.Phase == "i" {
				points++
			}
			if e.Phase == "X" {
				spans++
			}
		}
	}
	if points != 15 || spans != 8 {
		t.Fatalf("trace lost measured points/windows: %d/%d", points, spans)
	}
	out, err := ProjectOTLP(s)
	if err != nil {
		t.Fatal(err)
	}
	if out.Manifest.SpanEventCount != 15 {
		t.Fatal("OTLP lost startup points", out.Manifest)
	}
	found := 0
	for _, r := range out.Request.ResourceSpans {
		for _, scope := range r.ScopeSpans {
			for _, span := range scope.Spans {
				if strings.HasPrefix(span.Name, "jiuwen.startup.") {
					found++
				}
			}
		}
	}
	if found != 8 {
		t.Fatal("OTLP lost startup windows")
	}
	again, err := BuildSnapshot(directory)
	if err != nil || !reflect.DeepEqual(s, again) {
		t.Fatal("nondeterministic snapshot", err)
	}
}

func TestJiuwenStartupPartialAndHistoricalSourcesNeverFillMissingBoundaries(t *testing.T) {
	root, directory, _ := startupFixture(t, 4)
	s, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	for _, i := range s.Intervals {
		if i.Name == "jiuwen.startup.workspace_prepare" || i.Name == "jiuwen.startup.interpreter_module_prepare" {
			t.Fatal("missing end invented")
		}
	}
	for _, c := range s.Coverage {
		if c.Source == "jiuwen_startup" && (c.Status != "incomplete" || c.Integrity != "complete" || c.DroppedEvents != nil) {
			t.Fatal("partial was reported complete or zero-loss")
		}
	}
	for _, name := range []string{"startup-observation-index.json", "startup-observation.json"} {
		if err := os.Remove(filepath.Join(root, "occ/harness", name)); err != nil {
			t.Fatal(err)
		}
	}
	s, err = BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range s.Coverage {
		if c.Source == "jiuwen_startup" {
			t.Fatal("old archive treated as newly failed measurement")
		}
	}
}

func TestJiuwenStartupRejectsInvalidIdentityClockAndOptionalZeros(t *testing.T) {
	_, _, o := startupFixture(t, 15)
	raw, _ := json.Marshal(o)
	for _, test := range []struct{ old, new string }{
		{`"task_id":"occ"`, `"task_id":"other"`}, {`"origin_monotonic_ns":101`, `"origin_monotonic_ns":102`},
		{`"offset_ns":0`, `"offset_ns":null`}, {`"offset_ns":0`, `"offset_ns":-1`},
		{`"recording_errors":0`, `"recording_errors":false`}, {`"recording_errors":0,`, ``},
		{`"sequence":2`, `"sequence":1`}, {`"name":"native_utils_import_started"`, `"name":"private unknown payload"`},
		{`"schema_version":1`, `"schema_version":1,"schema_version":1`},
	} {
		bad := []byte(strings.Replace(string(raw), test.old, test.new, 1))
		if _, err := ParseJiuwenStartupObservation(bad, "run", "occ"); err == nil {
			t.Fatal("invalid source accepted", test.old)
		}
	}
	if _, err := ParseJiuwenStartupObservation(raw, "run", "occ"); err != nil {
		t.Fatal("explicit zero rejected", err)
	}
}
