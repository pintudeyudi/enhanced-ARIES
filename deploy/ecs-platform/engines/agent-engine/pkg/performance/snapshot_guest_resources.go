package performance

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

type guestResourceIdentity struct {
	Schema     int    `json:"schema_version"`
	Collector  string `json:"collector_id"`
	Sandbox    string `json:"sandbox_handle"`
	Run        string `json:"run_id"`
	Task       string `json:"task_id"`
	Occurrence string `json:"occurrence_id"`
	Purpose    string `json:"purpose"`
}

type guestResourceReceipt struct {
	guestResourceIdentity
	File     string `json:"file"`
	SHA      string `json:"sha256"`
	Bytes    int    `json:"bytes"`
	Status   string `json:"status"`
	Exit     int    `json:"process_exit_code"`
	Interval int64  `json:"interval_ns"`
}

type guestResourceRow struct {
	guestResourceIdentity
	Kind     string `json:"kind"`
	Interval int64  `json:"interval_ns"`
	Clock    struct {
		Anchor int64     `json:"monotonic_anchor_ns"`
		Before int64     `json:"anchor_before_ns"`
		After  int64     `json:"anchor_after_ns"`
		Wall   time.Time `json:"wall_anchor_utc"`
	} `json:"clock"`
	Limitations []string `json:"limitations"`
	Seq         int      `json:"seq"`
	Started     int64    `json:"started_offset_ns"`
	Finished    int64    `json:"finished_offset_ns"`
	Actual      *int64   `json:"actual_interval_ns"`
	Missed      int64    `json:"missed_intervals"`
	CPU         int64    `json:"collector_cpu_ns"`
	RSS         int64    `json:"collector_lifetime_peak_rss_bytes"`
	Duration    int64    `json:"collection_duration_ns"`
	Final       bool     `json:"final_sample"`
	Count       int      `json:"sample_count"`
	BytesBefore int      `json:"bytes_before_terminal"`
	Status      string   `json:"status"`
	Reason      string   `json:"stop_reason"`
	Readings    []struct {
		Source      string                  `json:"source"`
		Scope       string                  `json:"scope"`
		Owner       string                  `json:"owner"`
		Status      string                  `json:"status"`
		Unavailable []string                `json:"unavailable"`
		Errors      []string                `json:"errors"`
		Values      []AnalysisResourceValue `json:"values"`
	} `json:"readings"`
}

// The kernel owner and clock stay separate from Runner and per-ToolCall clocks.
// A readable cgroup or procfs is not proof of a Sandbox-wide resource boundary.
func (s *AnalysisSnapshot) guestResourceSnapshot(root string, a AnalysisAttempt) {
	paths, _ := filepath.Glob(filepath.Join(root, a.OccurrenceID, "guest-resources", "*.receipt.json"))
	// The cloud observer's finalized file list is independent of the sampler
	// files. Losing both JSONL and receipt must not look like monitoring was off.
	indexName := filepath.Join(a.OccurrenceID, "cloud-observation.json")
	index, indexErr := os.ReadFile(filepath.Join(root, indexName))
	var observation struct {
		Sandbox struct {
			Paths  []string `json:"log_paths"`
			Status string   `json:"status"`
		} `json:"sandbox_sdk"`
	}
	if indexErr == nil && json.Unmarshal(index, &observation) == nil {
		bound := false
		if observation.Sandbox.Status == "failed" {
			s.source(indexName, index, "", "resource_collection_index", nil)
			s.problem("cloud resource observer reported failure: " + a.OccurrenceID)
			bound = true
		}
		available := map[string]bool{}
		for _, path := range paths {
			available[filepath.Base(path)] = true
		}
		for _, name := range observation.Sandbox.Paths {
			if !strings.Contains(filepath.ToSlash(name), "/guest-resources/") || !strings.HasSuffix(name, ".receipt.json") {
				continue
			}
			if !bound {
				s.source(indexName, index, "", "resource_collection_index", nil)
				bound = true
			}
			if !available[filepath.Base(name)] {
				s.problem("missing declared guest resource collection: " + filepath.Base(name))
			}
		}
	}
	rawPaths, _ := filepath.Glob(filepath.Join(root, a.OccurrenceID, "guest-resources", "*.jsonl"))
	for _, path := range rawPaths {
		if _, err := os.Stat(path + ".receipt.json"); err != nil {
			s.problem("guest resource file missing receipt: " + filepath.Base(path))
		}
	}
	for _, path := range paths {
		name, _ := filepath.Rel(root, path)
		raw, receiptRef, _ := s.resourceFile(root, name, "")
		var receipt guestResourceReceipt
		if json.Unmarshal(raw, &receipt) != nil || receipt.Schema != 1 || receipt.Run != s.RunID || receipt.Occurrence != a.OccurrenceID || receipt.Collector == "" || receipt.Sandbox == "" {
			s.problem("invalid guest resource receipt: " + name)
			continue
		}
		s.readGuestResources(root, name, receiptRef, receipt, a)
	}
}

func (s *AnalysisSnapshot) readGuestResources(root, name, receiptRef string, receipt guestResourceReceipt, a AnalysisAttempt) {
	streams := map[string]*AnalysisResourceStream{}
	problems := []string{}
	header := guestResourceRow{}
	streamFor := func(source, scope, owner string) *AnalysisResourceStream {
		key := source + "/" + owner
		if streams[key] == nil {
			stream := resourceStream(s.RunID, "guest_"+source, receipt.Sandbox+"/"+owner, a.AttemptID, scope, "guest_monotonic_sampling_bracket")
			stream.Purpose = receipt.Purpose
			stream.Component = "sandbox_kernel"
			stream.ClockDomain = "guest-resources/" + receipt.Collector
			stream.NominalIntervalNS = &receipt.Interval
			stream.EvidenceRefs = []string{receiptRef}
			stream.Diagnostics = append(stream.Diagnostics, header.Limitations...)
			if !header.Clock.Wall.IsZero() {
				anchor := header.Clock.Wall
				stream.AnchorUTC = &anchor
			}
			streams[key] = &stream
		}
		return streams[key]
	}
	observer := streamFor("collector", "sampler_process_self", receipt.Collector)
	observer.Component = "resource_observer"
	if receipt.Status != "collected" || receipt.Exit != 0 {
		problems = append(problems, "collector did not finish successfully")
	}
	if receipt.File == "" || filepath.Base(receipt.File) != receipt.File || receipt.Interval <= 0 {
		problems = append(problems, "missing guest resource file or interval")
	} else {
		file := filepath.Join(filepath.Dir(name), receipt.File)
		data, ref, exists := s.resourceFile(root, file, observer.ClockDomain)
		observer.EvidenceRefs = append(observer.EvidenceRefs, ref)
		sum := sha256.Sum256(data)
		if !exists || len(data) != receipt.Bytes || hex.EncodeToString(sum[:]) != receipt.SHA {
			problems = append(problems, "guest resource file hash/size mismatch")
		} else {
			count, offset := 0, 0
			previous := int64(-1)
			missed := int64(0)
			terminal := false
			finalSample := false
			rows := bytes.SplitAfter(data, []byte{'\n'})
			for index, line := range rows {
				if len(line) == 0 {
					continue
				}
				var row guestResourceRow
				if line[len(line)-1] != '\n' || json.Unmarshal(line, &row) != nil || row.guestResourceIdentity != receipt.guestResourceIdentity || terminal {
					problems = append(problems, fmt.Sprintf("invalid guest resource row %d", index+1))
					break
				}
				if index == 0 {
					header = row
					if row.Kind != "header" || row.Interval != receipt.Interval || row.Clock.Wall.IsZero() || row.Clock.Before > row.Clock.Anchor || row.Clock.After < row.Clock.Anchor || row.Clock.Anchor <= 0 {
						problems = append(problems, "invalid guest clock/header")
						break
					}
					observer.AnchorUTC = &header.Clock.Wall
					s.clock(AnalysisClock{ID: observer.ClockDomain, EmitterID: receipt.Collector,
						OriginUTC: observer.AnchorUTC, Alignment: "unaligned_guest_resource_monotonic", EvidenceRef: ref})
				} else if row.Kind == "sample" {
					if row.Seq != count || row.Started < 0 || row.Started <= previous || row.Finished < row.Started || row.Duration != row.Finished-row.Started || row.Missed < 0 || finalSample || (previous < 0 && row.Actual != nil) || (previous >= 0 && (row.Actual == nil || *row.Actual != row.Started-previous)) {
						problems = append(problems, "guest sequence or sampling bracket mismatch")
						break
					}
					makeSample := func(i int) AnalysisResourceSample {
						sample := resourceSample(ref, uint64(index+1), i)
						start, finish := row.Started, row.Finished
						sample.SamplingStartedOffsetNS = &start
						sample.SamplingFinishedOffsetNS = &finish
						stamp := header.Clock.Wall.Add(time.Duration(finish))
						sample.ObservedAtUTC = &stamp
						sample.TimeStatus = "verified"
						return sample
					}
					self := makeSample(-1)
					for _, v := range []struct {
						name, unit, kind string
						value            int64
					}{
						{"collector_cpu_ns", "ns", "cumulative_counter", row.CPU}, {"collector_lifetime_peak_rss_bytes", "bytes", "gauge", row.RSS},
						{"collection_duration_ns", "ns", "gauge", row.Duration}, {"missed_intervals", "count", "gauge", row.Missed},
					} {
						value, err := resourceValue(v.name, json.Number(strconv.FormatInt(v.value, 10)), v.unit, v.kind, true, "")
						if err != nil {
							problems = append(problems, err.Error())
						} else {
							self.Values = append(self.Values, value)
						}
					}
					if row.Actual != nil {
						value, _ := resourceValue("actual_interval_ns", json.Number(strconv.FormatInt(*row.Actual, 10)), "ns", "gauge", true, "")
						self.Values = append(self.Values, value)
					}
					observer.Samples = append(observer.Samples, self)
					seen := map[string]bool{}
					for i, reading := range row.Readings {
						key := reading.Source + "/" + reading.Owner
						if seen[key] || reading.Source == "" || reading.Owner == "" || reading.Scope == "" {
							problems = append(problems, "invalid/duplicate guest kernel owner")
							continue
						}
						seen[key] = true
						stream := streamFor(reading.Source, reading.Scope, reading.Owner)
						if stream.Scope != reading.Scope {
							problems = append(problems, "guest owner scope changed")
							continue
						}
						if len(stream.EvidenceRefs) == 1 {
							stream.EvidenceRefs = append(stream.EvidenceRefs, ref)
						}
						sample := makeSample(i)
						sample.Status = reading.Status
						sample.Unavailable = append(reading.Unavailable, reading.Errors...)
						if len(reading.Errors) > 0 {
							problems = append(problems, "guest kernel read failed: "+key)
						}
						for _, raw := range reading.Values {
							v, err := resourceValue(raw.Name, raw.Value, raw.Unit, raw.Kind, true, "")
							if err != nil {
								problems = append(problems, err.Error())
								continue
							}
							sample.Values = append(sample.Values, v)
						}
						stream.Samples = append(stream.Samples, sample)
					}
					previous = row.Started
					count++
					missed += row.Missed
					finalSample = row.Final
				} else if row.Kind == "terminal" {
					terminal = true
					if row.Reason == "eof" || row.Reason == "unexpected_eof" {
						problems = append(problems, "guest resource control stream closed before explicit stop")
					}
					if row.Count != count || row.BytesBefore != offset || row.Missed != missed || row.Status != "succeeded" || !finalSample || row.Finished < previous {
						problems = append(problems, "guest terminal/count mismatch")
					}
				} else {
					problems = append(problems, "unexpected guest record kind")
					break
				}
				offset += len(line)
			}
			if !terminal || count == 0 {
				problems = append(problems, "missing guest terminal or samples")
			}
		}
	}
	keys := make([]string, 0, len(streams))
	for key := range streams {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		stream := streams[key]
		if len(problems) > 0 {
			s.resourceProblem(stream, strings.Join(problems, "; "))
		}
		s.addResource(*stream)
	}
}
