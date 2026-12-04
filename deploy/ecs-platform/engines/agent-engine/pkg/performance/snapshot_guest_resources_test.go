package performance

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestGuestResourcesBindIdentityClockAndTerminal(t *testing.T) {
	for _, failure := range []string{"", "missing_terminal", "sequence", "identity", "hash", "eof", "unexpected_eof"} {
		t.Run(failure, func(t *testing.T) {
			root, directory := resourceFixture(t)
			id := guestResourceIdentity{Schema: 1, Collector: "collector", Sandbox: "sandbox", Run: "run", Task: "task", Occurrence: "occ", Purpose: "task"}
			header := guestResourceRow{guestResourceIdentity: id, Kind: "header", Interval: 100000000}
			header.Clock.Anchor = 100
			header.Clock.Before = 99
			header.Clock.After = 101
			header.Clock.Wall = summaryAnchor
			raw, _ := json.Marshal(header)
			raw = append(raw, '\n')
			for i := 0; i < 2; i++ {
				stamp := int64(i)*100000000 + 10
				row := guestResourceRow{guestResourceIdentity: id, Kind: "sample", Seq: i, Started: stamp, Finished: stamp + 5, Duration: 5, CPU: int64(10 + i), RSS: 100, Final: i == 1}
				if i == 1 {
					v := int64(100000000)
					row.Actual = &v
				}
				if i == 1 && failure == "sequence" {
					row.Seq = 3
				}
				if i == 1 && failure == "identity" {
					row.Run = "other"
				}
				data, _ := json.Marshal(row)
				raw = append(raw, append(data, '\n')...)
			}
			terminal := guestResourceRow{guestResourceIdentity: id, Kind: "terminal", Count: 2, BytesBefore: len(raw), Status: "succeeded", Finished: 100000020}
			if failure == "eof" || failure == "unexpected_eof" {
				terminal.Reason = failure
			}
			if failure != "missing_terminal" {
				data, _ := json.Marshal(terminal)
				raw = append(raw, append(data, '\n')...)
			}
			dir := filepath.Join(root, "occ", "guest-resources")
			if err := os.MkdirAll(dir, 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(dir, "sandbox.jsonl"), raw, 0600); err != nil {
				t.Fatal(err)
			}
			hash := sha256.Sum256(raw)
			receipt := guestResourceReceipt{guestResourceIdentity: id, File: "sandbox.jsonl", SHA: hex.EncodeToString(hash[:]), Bytes: len(raw), Status: "collected", Interval: header.Interval}
			if failure == "hash" {
				receipt.SHA = "wrong"
			}
			writeSummaryJSON(t, dir, "sandbox.jsonl.receipt.json", receipt)
			snapshot, err := BuildSnapshot(directory)
			if snapshot.Resources == nil || len(snapshot.Resources.Streams) != 1 {
				t.Fatal("guest resource evidence missing")
			}
			stream := snapshot.Resources.Streams[0]
			if failure != "" {
				if err == nil || stream.IntegrityStatus != "incomplete" {
					t.Fatal("invalid resource evidence accepted")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if len(stream.Samples) != 2 || stream.Scope != "sampler_process_self" || *stream.NominalIntervalNS != 100000000 {
				t.Fatalf("incorrect stream: %+v", stream)
			}
			if stream.Samples[1].ObservedAtUTC.Sub(summaryAnchor).Nanoseconds() != 100000015 {
				t.Fatal("wrong monotonic to epoch conversion")
			}
			trace, err := ProjectTraceDomain(snapshot, stream.ClockDomain)
			if err != nil || len(trace.Metadata.ResourceStreams) != 1 || trace.Metadata.ResourceStreams[0].EmittedSamples != 2 {
				t.Fatalf("guest sampling clock or counter projection missing: %v", err)
			}
		})
	}
}

func TestGuestResourcesDetectEntireCollectionMissing(t *testing.T) {
	root, directory := resourceFixture(t)
	if err := os.MkdirAll(filepath.Join(root, "occ"), 0700); err != nil {
		t.Fatal(err)
	}
	writeSummaryJSON(t, filepath.Join(root, "occ"), "cloud-observation.json", map[string]any{
		"schema_version": 1, "sandbox_sdk": map[string]any{"status": "succeeded", "log_paths": []string{"/original/run/occ/guest-resources/sandbox.jsonl", "/original/run/occ/guest-resources/sandbox.jsonl.receipt.json"}},
	})
	snapshot, err := BuildSnapshot(directory)
	if err == nil || snapshot.IntegrityStatus != "incomplete" {
		t.Fatal("lost collection was treated as monitoring off")
	}
}

func TestGuestResourcesPreserveStartupFailureWithoutAnySamples(t *testing.T) {
	root, directory := resourceFixture(t)
	if err := os.MkdirAll(filepath.Join(root, "occ"), 0700); err != nil {
		t.Fatal(err)
	}
	writeSummaryJSON(t, filepath.Join(root, "occ"), "cloud-observation.json", map[string]any{
		"schema_version": 1, "sandbox_sdk": map[string]any{"status": "failed", "sample_count": 0},
		"sandbox_provider_metrics": map[string]any{"status": "unsupported", "sample_count": 0},
	})
	snapshot, err := BuildSnapshot(directory)
	if err == nil || snapshot.IntegrityStatus != "incomplete" || snapshot.Resources != nil {
		t.Fatal("failed startup became monitoring disabled or fabricated zero samples")
	}
}
