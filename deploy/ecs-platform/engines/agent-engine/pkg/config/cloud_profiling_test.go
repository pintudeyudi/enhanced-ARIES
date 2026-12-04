package config

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

func TestCloudProfilingExplicitSelectionAndMonitoringIndependence(t *testing.T) {
	for _, tc := range []struct {
		name, selection string
		enabled, valid  bool
	}{
		{"omitted", "", false, true},
		{"disabled", `{"enabled":false}`, false, true},
		{"enabled", `{"enabled":true}`, true, true},
		{"explicit-options", `{"enabled":true,"frequency_hz":99,"call_graph":"dwarf"}`, true, true},
		{"global-disable-with-selected-tool", `{"enabled":false,"tools":[{"name":"perf","enabled":true}]}`, false, true},
		{"all-tools-disabled", `{"enabled":true,"tools":[{"name":"perf","enabled":false},{"name":"vmstat","enabled":false}]}`, true, true},
		{"invalid-frequency", `{"enabled":true,"frequency_hz":-1}`, true, false},
		{"invalid-unwinder", `{"enabled":true,"call_graph":"guess"}`, true, false},
		{"default-file-limit", `{"enabled":true,"max_file_bytes":0}`, true, true},
		{"explicit-file-limit", `{"enabled":true,"max_file_bytes":1048576}`, true, true},
		{"two-gib-file-limit", `{"enabled":true,"max_file_bytes":2147483648}`, true, true},
		{"maximum-int64-file-limit", `{"enabled":true,"max_file_bytes":9223372036854775807}`, true, true},
		{"negative-file-limit", `{"enabled":true,"max_file_bytes":-1}`, true, false},
		{"larger-than-single-download", `{"enabled":true,"max_file_bytes":536870913}`, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := strings.Replace(jiuwenCloudProfile, `"model":`, `"monitoring":{"enabled":false},"model":`, 1)
			if tc.selection != "" {
				input = strings.Replace(input, `"model":`, `"profiling":`+tc.selection+`,"model":`, 1)
			}
			cfg, err := DecodeCloud(strings.NewReader(input))
			if (err == nil) != tc.valid {
				t.Fatalf("profiling validation: %v", err)
			}
			if !tc.valid {
				return
			}
			if cfg.ResourcesEnabled(true) {
				t.Fatal("profiling enabled resource monitoring")
			}
			if tc.selection == "" {
				if cfg.Profiling != nil {
					t.Fatal("omitted profiling created enabled configuration")
				}
			} else if cfg.Profiling == nil || cfg.Profiling.Enabled != tc.enabled {
				t.Fatal("explicit profiling selection lost")
			}
			raw, err := json.Marshal(cfg)
			if err != nil {
				t.Fatal(err)
			}
			again, err := DecodeCloud(strings.NewReader(string(raw)))
			if err != nil || (again.Profiling == nil) != (cfg.Profiling == nil) {
				t.Fatal("profiling selection did not survive effective-profile serialization", err)
			}
		})
	}
}

func TestCloudProfilingToolSelectionSurvivesEffectiveProfile(t *testing.T) {
	for _, tc := range []struct {
		name, selection string
		nilTools        bool
		count           int
	}{
		{"legacy-perf", `{"enabled":true}`, true, 0},
		{"explicit-none", `{"enabled":true,"tools":[]}`, false, 0},
		{"selected-tools", `{"enabled":true,"max_file_bytes":1048576,"external_harness":true,"tools":[{"name":"perf","enabled":false},{"name":"vmstat","enabled":true,"scope":"guest","interval_seconds":2,"args":["-w"]},{"name":"bpftrace","script":"tracepoint:sched:sched_switch { @switches = count(); }"},{"name":"blktrace","device":"/dev/test-device"}]}`, false, 4},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := strings.Replace(jiuwenCloudProfile, `"model":`, `"profiling":`+tc.selection+`,"model":`, 1)
			cfg, err := DecodeCloud(strings.NewReader(input))
			if err != nil {
				t.Fatal(err)
			}
			if (cfg.Profiling.Tools == nil) != tc.nilTools || len(cfg.Profiling.Tools) != tc.count {
				t.Fatalf("tool selection changed: %+v", cfg.Profiling.Tools)
			}
			raw, err := json.Marshal(cfg)
			if err != nil {
				t.Fatal(err)
			}
			again, err := DecodeCloud(strings.NewReader(string(raw)))
			if err != nil || !reflect.DeepEqual(cfg.Profiling, again.Profiling) {
				t.Fatalf("effective profile changed collector selection: %s; %v", raw, err)
			}
			if tc.name == "selected-tools" {
				tools := again.Profiling.Tools
				if tools[0].Enabled == nil || *tools[0].Enabled || tools[1].Enabled == nil || !*tools[1].Enabled || tools[2].Enabled != nil {
					t.Fatal("explicit or omitted per-tool enabled value changed")
				}
			}
		})
	}
}

func TestCloudProfilingCollectorSemantics(t *testing.T) {
	for _, name := range []string{"perf", "vmstat", "iostat", "mpstat", "sar", "pidstat", "numastat", "dmesg", "strace", "bpftrace", "blktrace"} {
		t.Run(name, func(t *testing.T) {
			cfg := CloudConfig{AgentType: "jiuwenswarm", Profiling: &CloudProfilingConfig{Enabled: true, Tools: []CloudProfileTool{{Name: name, Device: "/dev/test-device", Script: "BEGIN { printf(\"ready\\n\"); }"}}}}
			if err := cfg.ValidateProfiling(); err != nil {
				t.Fatal(err)
			}
		})
	}
	for _, tc := range []struct {
		name, tools, wantError string
	}{
		{"perf-record", `[{"name":"perf","mode":"record","scope":"runtime"}]`, ""},
		{"perf-stat", `[{"name":"perf","mode":"stat","scope":"guest"}]`, ""},
		{"dmesg-snapshot", `[{"name":"dmesg","mode":"snapshot"}]`, ""},
		{"dmesg-follow", `[{"name":"dmesg","mode":"follow"}]`, ""},
		{"numastat-snapshot", `[{"name":"numastat","mode":"snapshot"}]`, ""},
		{"numastat-periodic", `[{"name":"numastat","mode":"periodic","interval_seconds":3}]`, ""},
		{"strace-attach", `[{"name":"strace","mode":"attach"}]`, ""},
		{"negative-interval", `[{"name":"vmstat","interval_seconds":-1}]`, "interval_seconds"},
		{"unknown-scope", `[{"name":"perf","scope":"cgroup"}]`, "scope"},
		{"guest-tool-runtime-scope", `[{"name":"vmstat","scope":"runtime"}]`, "only supports guest scope"},
		{"strace-guest-scope", `[{"name":"strace","scope":"guest"}]`, "only supports runtime scope"},
		{"bpftrace-script-required", `[{"name":"bpftrace"}]`, "requires an explicit script"},
		{"blktrace-device-required", `[{"name":"blktrace"}]`, "requires an absolute device path"},
		{"blktrace-relative-device", `[{"name":"blktrace","device":"sda"}]`, "requires an absolute device path"},
		{"disabled-tools-need-no-target", `[{"name":"blktrace","enabled":false},{"name":"bpftrace","enabled":false}]`, ""},
		{"duplicate-tool", `[{"name":"perf","mode":"record"},{"name":"perf","mode":"stat"}]`, "duplicate tool"},
		{"duplicate-disabled-tool", `[{"name":"perf","enabled":false},{"name":"perf"}]`, "duplicate tool"},
		{"empty-tool", `[{}]`, "unsupported collector"},
		{"unknown-tool", `[{"name":"custom"}]`, "unsupported collector"},
		{"fio-is-a-workload", `[{"name":"fio"}]`, "collector workload CLI"},
		{"disabled-fio-is-still-a-workload", `[{"name":"fio","enabled":false}]`, "collector workload CLI"},
		{"unsupported-perf-mode", `[{"name":"perf","mode":"trace"}]`, "unsupported perf mode"},
		{"unsupported-dmesg-mode", `[{"name":"dmesg","mode":"clear"}]`, "unsupported dmesg mode"},
		{"unsupported-numastat-mode", `[{"name":"numastat","mode":"follow"}]`, "unsupported numastat mode"},
		{"pre-exec-unavailable", `[{"name":"strace","mode":"pre-exec"}]`, "unsupported strace mode"},
		{"mode-not-used", `[{"name":"vmstat","mode":"periodic"}]`, "unsupported vmstat mode"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := strings.Replace(jiuwenCloudProfile, `"model":`, `"profiling":{"enabled":true,"tools":`+tc.tools+`},"model":`, 1)
			_, err := DecodeCloud(strings.NewReader(input))
			if tc.wantError == "" {
				if err != nil {
					t.Fatal(err)
				}
			} else if err == nil || !strings.Contains(err.Error(), tc.wantError) {
				t.Fatalf("want error containing %q, got %v", tc.wantError, err)
			}
		})
	}
}

func TestCloudProfilingRejectsUnsupportedHarnessWithoutChangingDisabledProfiles(t *testing.T) {
	for _, enabled := range []string{"false", "true"} {
		input := strings.Replace(cloudProfile, `"model":`, `"profiling":{"enabled":`+enabled+`},"model":`, 1)
		_, err := DecodeCloud(strings.NewReader(input))
		if (err == nil) != (enabled == "false") {
			t.Fatalf("OpenClaw profiling %s: %v", enabled, err)
		}
	}
}

func TestCloudProfilingArchiveConfiguration(t *testing.T) {
	for _, tc := range []struct {
		name, value string
		valid       bool
	}{
		{"private-endpoint", `"archive_url":"http://127.0.0.1:8090/v1/archives"`, true},
		{"public-origin", `"archive_url":"https://archives.example.test"`, true},
		{"pathless-public-origin", `"archive_public_url":"https://archives.example.test"`, true},
		{"credentials", `"archive_url":"https://user:pass@archives.example.test"`, false},
		{"query", `"archive_url":"https://archives.example.test?token=x"`, false},
		{"path", `"archive_url":"https://archives.example.test/upload"`, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := strings.Replace(jiuwenCloudProfile, `"model":`, `"profiling":{"enabled":true,`+tc.value+`},"model":`, 1)
			_, err := DecodeCloud(strings.NewReader(input))
			if (err == nil) != tc.valid {
				t.Fatalf("valid=%v, error=%v", tc.valid, err)
			}
		})
	}
}
