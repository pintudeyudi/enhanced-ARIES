package performance

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func cgroupFixture(t *testing.T, root string) []map[string]any {
	t.Helper()
	if err := os.MkdirAll(filepath.Join(root, "occ", "harness"), 0700); err != nil {
		t.Fatal(err)
	}
	rows := []map[string]any{}
	for index, boundary := range []string{"start", "runtime_start", "runtime_end", "stopped"} {
		group := "/sys/fs/cgroup/aries-test"
		row := map[string]any{"schema_version": 1, "run_id": "run", "task_id": "occ", "enabled": true, "boundary": boundary, "measurement_scope": "agent_process_group_and_descendants", "cgroup_path": group, "status": "collected", "requested_at_utc": summaryAnchor, "client_rpc_duration_ns": 500,
			"reading": map[string]any{"cgroup_path": group, "cgroup_inode": "123", "guest_monotonic_started_ns": fmt.Sprint(1000000 + index*1000), "guest_monotonic_finished_ns": fmt.Sprint(1000100 + index*1000), "observed_at_utc": summaryAnchor.Add(1000), "files": map[string]any{
				"cpu.stat":       map[string]any{"status": "collected", "raw": "usage_usec 9007199254741\nuser_usec 2\nsystem_usec 3\n"},
				"memory.current": map[string]any{"status": "collected", "raw": "4096\n"}, "memory.peak": map[string]any{"status": "collected", "raw": "8192\n"},
				"io.stat": map[string]any{"status": "collected", "raw": "8:0 rbytes=1024 wbytes=512 rios=2 wios=1\n253:0 rbytes=1024 wbytes=512 rios=2 wios=1\n"}}}}
		writeSummaryJSON(t, root, filepath.Join("occ", "harness", "cgroup-resources."+boundary+".json"), row)
		rows = append(rows, row)
	}
	return rows
}

func TestCgroupResourcesKeepUnitsOwnersClockBoundaryAndMetrics(t *testing.T) {
	root, directory := resourceFixture(t)
	cgroupFixture(t, root)
	snapshot, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Resources.Streams) != 3 {
		t.Fatal("group and two distinct devices required")
	}
	group := snapshot.Resources.Streams[0]
	if len(group.Samples) != 4 || group.Samples[3].Boundary != "stopped" || *group.Samples[1].SamplingStartedOffsetNS != 1000 || len(group.Delta) != 0 {
		t.Fatal("boundaries or clock meaning changed")
	}
	found := map[string]string{}
	for _, v := range group.Samples[0].Values {
		found[v.Name] = string(v.Value)
	}
	if found["cpu_usage_ns"] != "9007199254741000" || found["group_lifetime_memory_peak_bytes"] != "8192" || found["memory_current_bytes"] != "4096" {
		t.Fatalf("unit precision: %+v", found)
	}
	for i, stream := range snapshot.Resources.Streams {
		if i > 0 && (stream.OwnerID == group.OwnerID || stream.ClockDomain != group.ClockDomain || len(stream.Samples[0].Values) != 4) {
			t.Fatal("device ownership changed")
		}
		projected, err := ProjectResourceMetrics(snapshot, stream.ID)
		if err != nil {
			t.Fatal(err)
		}
		if len(projected.Request.ResourceMetrics) == 0 {
			t.Fatal("existing metrics adapter did not export actual values")
		}
	}
	raw, _ := json.Marshal(snapshot)
	file := filepath.Join(root, "snapshot.json")
	if err := os.WriteFile(file, raw, 0600); err != nil {
		t.Fatal(err)
	}
	reloaded, err := LoadSnapshot(file)
	if err != nil || reloaded.SnapshotID != snapshot.SnapshotID {
		t.Fatalf("boundary roundtrip: %v", err)
	}
}

func TestCgroupResourcesCapabilitiesAndFailuresNeverBecomeZero(t *testing.T) {
	for _, test := range []struct {
		name, status string
		incomplete   bool
	}{{"unsupported", "unsupported", false}, {"empty_io", "empty", false}, {"permission", "failed", true}} {
		t.Run(test.name, func(t *testing.T) {
			root, directory := resourceFixture(t)
			rows := cgroupFixture(t, root)
			for _, row := range rows {
				files := row["reading"].(map[string]any)["files"].(map[string]any)
				files["memory.peak"] = map[string]string{"status": "unsupported", "error": "missing_file"}
				files["io.stat"] = map[string]string{"status": test.status, "raw": "", "error": "example"}
				writeSummaryJSON(t, root, filepath.Join("occ", "harness", "cgroup-resources."+row["boundary"].(string)+".json"), row)
			}
			snapshot, err := BuildSnapshot(directory)
			if (err != nil) != test.incomplete {
				t.Fatalf("wrong completeness: %v", err)
			}
			group := snapshot.Resources.Streams[0]
			if len(snapshot.Resources.Streams) != 1 || len(group.Samples[0].Unavailable) != 2 {
				t.Fatal("missing data filled")
			}
			for _, v := range group.Samples[0].Values {
				if strings.Contains(v.Name, "peak") || strings.Contains(v.Name, "io_") {
					t.Fatal("missing value became zero")
				}
			}
		})
	}
}

func unsupportedCgroupFixture(t *testing.T, root string) []map[string]any {
	t.Helper()
	rows := cgroupFixture(t, root)
	for _, row := range rows {
		row["cgroup_path"], row["status"] = "", "unsupported"
		delete(row, "reading")
		writeSummaryJSON(t, root, "occ/harness/cgroup-resources."+row["boundary"].(string)+".json", row)
	}
	return rows
}

func TestCgroupResourcesUnsupportedKeepsCapabilitiesWithoutValuesOrGuestClock(t *testing.T) {
	root, directory := resourceFixture(t)
	before, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	unsupportedCgroupFixture(t, root)
	snapshot, err := BuildSnapshot(directory)
	if err != nil || snapshot.IntegrityStatus != "complete" {
		t.Fatalf("explicit unsupported capability corrupted evidence: %v", err)
	}
	if snapshot.Resources == nil || len(snapshot.Resources.Streams) != 1 {
		t.Fatal("capability receipts lost")
	}
	stream := snapshot.Resources.Streams[0]
	if stream.OwnerID != "" || stream.TimeBasis != "resource_capability_only_no_guest_clock" || stream.IntegrityStatus != "complete" || len(stream.Samples) != 4 || len(stream.EvidenceRefs) != 4 || len(stream.Delta) != 0 {
		t.Fatalf("unsupported collection fabricated ownership or lost boundaries: %+v", stream)
	}
	for index, sample := range stream.Samples {
		if sample.Boundary != []string{"start", "runtime_start", "runtime_end", "stopped"}[index] || sample.Status != "unsupported" || len(sample.Values) != 0 || !reflect.DeepEqual(sample.Unavailable, []string{"cgroup_read:unsupported"}) {
			t.Fatalf("unsupported boundary became a value: %+v", sample)
		}
		if sample.TimeStatus != "not_collected" || sample.ObservedAtUTC != nil || sample.SamplingStartedOffsetNS != nil || sample.SamplingFinishedOffsetNS != nil || sample.RequestedAtUTC == nil || !sample.RequestedAtUTC.Equal(summaryAnchor) || sample.ClientRPCDurationNS == nil || *sample.ClientRPCDurationNS != 500 {
			t.Fatalf("controller receipt became guest sampling time: %+v", sample)
		}
	}
	for _, pair := range [][2]any{{before.Events, snapshot.Events}, {before.Intervals, snapshot.Intervals}, {before.Edges, snapshot.Edges}, {before.Summary, snapshot.Summary}, {before.Attempts, snapshot.Attempts}, {before.Clocks, snapshot.Clocks}, {before.NativeSpans, snapshot.NativeSpans}} {
		if !reflect.DeepEqual(pair[0], pair[1]) {
			t.Fatal("resource capability parsing changed runtime evidence")
		}
	}
	path := filepath.Join(root, "snapshot.json")
	writeSummaryJSON(t, root, "snapshot.json", snapshot)
	loaded, err := LoadSnapshot(path)
	if err != nil || loaded.SnapshotID != snapshot.SnapshotID || !reflect.DeepEqual(loaded.Resources, snapshot.Resources) {
		t.Fatalf("capability snapshot roundtrip: %v", err)
	}
	if _, err := ProjectTrace(loaded); err != nil {
		t.Fatalf("unsupported resource blocked Trace: %v", err)
	}
	if _, err := ProjectOTLP(loaded); err != nil {
		t.Fatalf("unsupported resource blocked OTLP: %v", err)
	}
	if _, err := ProjectMetrics(loaded); err != nil {
		t.Fatalf("unsupported resource blocked task metrics: %v", err)
	}
	metrics, err := ProjectResourceMetrics(loaded, stream.ID)
	if err != nil || metrics.Manifest.Status != "NOT_COLLECTED" || metrics.Manifest.DataPointCount != 0 || len(metrics.Request.ResourceMetrics) != 0 {
		t.Fatalf("unsupported resource fabricated metrics: %+v, %v", metrics.Manifest, err)
	}
}

func TestCgroupResourcesUnsupportedRejectsMalformedOrMissingBoundaries(t *testing.T) {
	for _, field := range []string{"run_id", "task_id", "measurement_scope", "boundary", "schema_version", "missing_group", "null_group", "nonempty_group", "reading", "negative_rpc", "missing_rpc", "requested_at_utc", "enabled", "missing_enabled", "collected", "missing_stopped"} {
		t.Run(field, func(t *testing.T) {
			root, directory := resourceFixture(t)
			rows := unsupportedCgroupFixture(t, root)
			row := rows[2]
			switch field {
			case "schema_version":
				row[field] = 2
			case "missing_group":
				delete(row, "cgroup_path")
			case "null_group":
				row["cgroup_path"] = nil
			case "nonempty_group":
				row["cgroup_path"] = "/sys/fs/cgroup/aries-other"
			case "reading":
				row[field] = map[string]any{}
			case "negative_rpc":
				row["client_rpc_duration_ns"] = -1
			case "missing_rpc":
				delete(row, "client_rpc_duration_ns")
			case "requested_at_utc":
				delete(row, field)
			case "enabled":
				row[field] = false
			case "missing_enabled":
				delete(row, "enabled")
			case "collected":
				row["status"] = field
			case "missing_stopped":
				if err := os.Remove(filepath.Join(root, "occ/harness/cgroup-resources.stopped.json")); err != nil {
					t.Fatal(err)
				}
			default:
				row[field] = "other"
			}
			writeSummaryJSON(t, root, "occ/harness/cgroup-resources.runtime_end.json", row)
			snapshot, err := BuildSnapshot(directory)
			if err == nil || snapshot.IntegrityStatus != "incomplete" {
				t.Fatal("malformed capability receipt accepted")
			}
			for _, sample := range snapshot.Resources.Streams[0].Samples {
				if len(sample.Values) != 0 || sample.ObservedAtUTC != nil {
					t.Fatal("invalid capability fabricated a sample")
				}
			}
		})
	}
}

func TestCgroupResourcesNotEnabledAcceptsNoGroupButRejectsLaterReads(t *testing.T) {
	for _, group := range []string{"", "/sys/fs/cgroup/aries-test"} {
		t.Run(group, func(t *testing.T) {
			root, directory := resourceFixture(t)
			rows := unsupportedCgroupFixture(t, root)
			start := rows[0]
			start["enabled"], start["status"], start["cgroup_path"] = false, "not_enabled", group
			delete(start, "requested_at_utc")
			start["client_rpc_duration_ns"] = 0
			writeSummaryJSON(t, root, "occ/harness/cgroup-resources.start.json", start)
			for _, row := range rows[1:] {
				if err := os.Remove(filepath.Join(root, "occ/harness/cgroup-resources."+row["boundary"].(string)+".json")); err != nil {
					t.Fatal(err)
				}
			}
			snapshot, err := BuildSnapshot(directory)
			if err != nil || len(snapshot.Resources.Streams) != 1 || len(snapshot.Resources.Streams[0].Samples) != 0 || !strings.Contains(strings.Join(snapshot.Resources.Streams[0].Diagnostics, " "), "not_enabled") {
				t.Fatalf("disabled collection lost compatibility: %v", err)
			}
			rows[1]["cgroup_path"] = group
			writeSummaryJSON(t, root, "occ/harness/cgroup-resources.runtime_start.json", rows[1])
			if _, err := BuildSnapshot(directory); err == nil {
				t.Fatal("enabled reading after disabled start accepted")
			}
		})
	}
}

func TestCgroupResourcesRejectIdentityClockAndCounterCorruption(t *testing.T) {
	for _, field := range []string{"cgroup_inode", "guest_monotonic_finished_ns", "cpu.stat", "missing_stopped", "empty_group", "unclean_group"} {
		t.Run(field, func(t *testing.T) {
			root, directory := resourceFixture(t)
			rows := cgroupFixture(t, root)
			row := rows[2]
			reading := row["reading"].(map[string]any)
			switch field {
			case "empty_group":
				row["cgroup_path"] = ""
			case "unclean_group":
				row["cgroup_path"] = "/sys/fs/cgroup/aries-test/../aries-test"
			case "cgroup_inode":
				reading[field] = "999"
			case "guest_monotonic_finished_ns":
				reading[field] = "1"
			case "cpu.stat":
				reading["files"].(map[string]any)[field] = map[string]string{"status": "collected", "raw": "usage_usec -1\n"}
			case "missing_stopped":
				if err := os.Remove(filepath.Join(root, "occ/harness/cgroup-resources.stopped.json")); err != nil {
					t.Fatal(err)
				}
			}
			writeSummaryJSON(t, root, "occ/harness/cgroup-resources.runtime_end.json", row)
			if _, err := BuildSnapshot(directory); err == nil {
				t.Fatal("invalid resource evidence accepted")
			}
		})
	}
}

func TestCgroupCumulativeRegressionRemainsIncompletePerOwner(t *testing.T) {
	for _, test := range []struct{ name, file, raw string }{
		{"cpu", "cpu.stat", "usage_usec 9\nuser_usec 1\nsystem_usec 2\n"},
		{"io_bytes", "io.stat", "8:0 rbytes=1 wbytes=512 rios=2 wios=1\n253:0 rbytes=1024 wbytes=512 rios=2 wios=1\n"},
		{"io_operations", "io.stat", "8:0 rbytes=1024 wbytes=512 rios=1 wios=1\n253:0 rbytes=1024 wbytes=512 rios=2 wios=1\n"},
	} {
		t.Run(test.name, func(t *testing.T) {
			root, directory := resourceFixture(t)
			rows := cgroupFixture(t, root)
			rows[2]["reading"].(map[string]any)["files"].(map[string]any)[test.file] = map[string]string{"status": "collected", "raw": test.raw}
			writeSummaryJSON(t, root, "occ/harness/cgroup-resources.runtime_end.json", rows[2])
			snapshot, err := BuildSnapshot(directory)
			if err == nil || snapshot.IntegrityStatus != "incomplete" {
				t.Fatal("counter rollback remained complete")
			}
			found := false
			for _, stream := range snapshot.Resources.Streams {
				if len(stream.Delta) != 0 {
					t.Fatal("regression created a delta")
				}
				if strings.Contains(strings.Join(stream.Diagnostics, " "), "cumulative counter decreased") {
					found = true
					if stream.IntegrityStatus != "incomplete" {
						t.Fatal("regressed owner remained complete")
					}
					if _, err := ProjectResourceMetrics(snapshot, stream.ID); err == nil {
						t.Fatal("regressed owner exported successfully")
					}
				}
			}
			if !found {
				t.Fatal("no exact owner regression diagnostic")
			}
		})
	}
	// Device identities and memory gauges must not be compared with one another.
	root, directory := resourceFixture(t)
	rows := cgroupFixture(t, root)
	for i, row := range rows {
		files := row["reading"].(map[string]any)["files"].(map[string]any)
		files["memory.current"] = map[string]string{"status": "collected", "raw": fmt.Sprint(4096 - i*10)}
		files["io.stat"] = map[string]string{"status": "collected", "raw": fmt.Sprintf("8:0 rbytes=%d rios=%d\n253:0 rbytes=%d rios=%d\n", 1000+i, 100+i, 1+i, 1+i)}
		writeSummaryJSON(t, root, "occ/harness/cgroup-resources."+row["boundary"].(string)+".json", row)
	}
	if _, err := BuildSnapshot(directory); err != nil {
		t.Fatalf("distinct device or gauge miscompared: %v", err)
	}
}
