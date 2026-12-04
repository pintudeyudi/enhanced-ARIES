package jiuwenswarm

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"reflect"
	"slices"
	"testing"
	"time"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/runner"
)

func TestPythonPerfRecordSelectionAndHarnessDomains(t *testing.T) {
	off := false
	for _, tc := range []struct {
		name    string
		options CommandProfilingOptions
		want    bool
	}{
		{"global-off", CommandProfilingOptions{Tools: []CommandProfileTool{{Name: "perf", Mode: "record"}}}, false},
		{"legacy-perf", CommandProfilingOptions{Enabled: true}, true},
		{"empty", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{}}, false},
		{"perf-disabled", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{{Name: "perf", Enabled: &off}}}, false},
		{"other-tool", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{{Name: "vmstat"}}}, false},
		{"stat", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{{Name: "perf", Mode: "stat"}}}, false},
		{"default-record", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{{Name: "perf"}}}, true},
		{"record", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{{Name: "perf", Mode: "record"}}}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if tc.options.pythonPerfRecord() != tc.want {
				t.Fatal("Python symbol support differs from perf record selection")
			}
			t.Run("embedded", func(t *testing.T) {
				s := &testSandbox{stageFails: true}
				e := testEmbedded(t, s, &testNative{})
				e.options.CommandProfiling = tc.options
				if startEmbedded(t, e, s) == nil {
					t.Fatal("fixture must stop after capturing the staged spec")
				}
				assertPythonPerfSpec(t, s.staged, tc.want)
			})
			for _, external := range []bool{false, true} {
				t.Run(map[bool]string{false: "external-unselected", true: "external-selected"}[external], func(t *testing.T) {
					d := &externalTestDeployment{stageFails: true}
					e, _, request := externalFixture(t, d, &testNative{})
					e.options.CommandProfiling = tc.options
					e.options.CommandProfiling.ExternalHarness = external
					if e.Start(context.Background(), request) == nil {
						t.Fatal("fixture must stop after capturing the staged spec")
					}
					assertPythonPerfSpec(t, d.staged, external && tc.want)
					if len(d.request.Env) != 0 {
						t.Fatal("Python profiling changed the native tool environment")
					}
				})
			}
		})
	}
}

func assertPythonPerfSpec(t *testing.T, raw []byte, want bool) {
	t.Helper()
	var spec map[string]any
	if err := json.Unmarshal(raw, &spec); err != nil || spec["python_perf_record"] != want {
		t.Fatalf("wrong Python perf startup selection: %v", err)
	}
}

func TestRemotePythonPerfPreservesIsolationAndToolEnvironment(t *testing.T) {
	for _, mode := range []string{"off", "stat", "record"} {
		t.Run(mode, func(t *testing.T) {
			s := &remoteTestSandbox{startedCommand: make(chan core.Command, 1)}
			b := newRemoteTestBridge(t, s, nil)
			b.options.CommandProfiling = CommandProfilingOptions{Enabled: mode != "off", Tools: []CommandProfileTool{{Name: "perf", Mode: mode}}}
			b.options.CommandEnv = map[string]string{"ORIGINAL": "native-task-value"}
			stop := errors.New("fixture ends after native worker launch")
			b.options.GuestEndpoint = func(context.Context, runner.Sandbox, int) (string, http.Header, error) { return "", nil, stop }
			if _, err := b.Start(context.Background(), s); err == nil {
				t.Fatal("fixture must end before collection or task execution")
			}
			var command core.Command
			select {
			case command = <-s.startedCommand:
			case <-time.After(time.Second):
				t.Fatal("worker was not launched")
			}
			var launch struct {
				Path string            `json:"path"`
				Args []string          `json:"args"`
				Env  map[string]string `json:"env"`
			}
			if err := json.Unmarshal([]byte(command.Args[len(command.Args)-1]), &launch); err != nil {
				t.Fatal(err)
			}
			nativePath, nativeArgs := launch.Path, launch.Args
			separator := slices.Index(launch.Args, "--")
			if mode == "off" {
				if separator != -1 {
					t.Fatal("disabled profiling added a launch gate")
				}
			} else {
				if separator < 0 || separator+1 >= len(launch.Args) {
					t.Fatalf("profiling launcher omitted the native command: %v", launch.Args)
				}
				nativePath, nativeArgs = launch.Args[separator+1], launch.Args[separator+2:]
			}
			prefix := []string{"-I"}
			if mode == "record" {
				prefix = append(prefix, "-X", "perf")
			}
			if nativePath != b.options.PythonPath || len(nativeArgs) != len(prefix)+5 || !reflect.DeepEqual(nativeArgs[:len(prefix)], prefix) {
				t.Fatalf("worker flags changed isolation or arguments: %s %v", nativePath, nativeArgs)
			}
			if !reflect.DeepEqual(launch.Env, map[string]string{"HOME": b.runtimeDir + "/home", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}) {
				t.Fatal("profiling changed the native Worker environment")
			}
			if !reflect.DeepEqual(s.spec["command_env"], map[string]any{"ORIGINAL": "native-task-value"}) {
				t.Fatal("native Tool command environment changed")
			}
		})
	}
}
