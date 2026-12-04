package jiuwenswarm

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/runner"
)

type profileTestSandbox struct {
	runner.Sandbox
	commands                             []core.Command
	startError, stopError, downloadError error
	startReceipt, stopReceipt            string
	removed                              bool
	stopCalls, downloads                 int
	contextError                         error
	files                                map[string][]byte
	chunk                                []byte
}

func (s *profileTestSandbox) artifactFiles() map[string][]byte {
	if s.files != nil {
		return s.files
	}
	return map[string][]byte{"profile-index.json": []byte(`{"binding":{"run_id":"run","task_id":"task","execution_domain":"sandbox"},"target_role":"worker","tools":[]}`), "perf.script": []byte("perf.script")}
}

func (s *profileTestSandbox) Exec(ctx context.Context, command core.Command) (core.CommandResult, error) {
	s.commands = append(s.commands, command)
	if ctx.Err() != nil {
		s.contextError = ctx.Err()
		return core.CommandResult{}, ctx.Err()
	}
	if command.User != "root" {
		return core.CommandResult{}, errors.New("profiler must not alter the workload UID")
	}
	if len(command.Args) > 2 && command.Args[2] == "start" {
		receipt := s.startReceipt
		if receipt == "" {
			receipt = `{"status":"collecting"}`
		}
		return core.CommandResult{Stdout: receipt}, s.startError
	}
	if len(command.Args) > 2 && command.Args[2] == "stop" {
		s.stopCalls++
		receipt := s.stopReceipt
		if receipt == "" {
			receipt = `{"status":"completed","collector_stopped":true,"perf_stopped":true}`
		}
		return core.CommandResult{Stdout: receipt}, s.stopError
	}
	if len(command.Args) > 2 && strings.Contains(command.Args[2], "shutil.rmtree(p)") {
		s.removed = true
		return core.CommandResult{}, nil
	}
	if len(command.Args) > 2 && strings.Contains(command.Args[2], "names=") {
		var items []profileArtifact
		for name, raw := range s.artifactFiles() {
			sum := sha256.Sum256(raw)
			items = append(items, profileArtifact{Path: name, Bytes: int64(len(raw)), SHA256: hex.EncodeToString(sum[:])})
		}
		raw, _ := json.Marshal(items)
		return core.CommandResult{Stdout: string(raw)}, nil
	}
	if len(command.Args) > 6 && strings.Contains(command.Args[2], ".export-part") {
		offset, _ := strconv.ParseInt(command.Args[5], 10, 64)
		length, _ := strconv.ParseInt(command.Args[6], 10, 64)
		s.chunk = s.artifactFiles()[command.Args[4]][offset : offset+length]
		return core.CommandResult{}, nil
	}
	return core.CommandResult{}, nil
}

func (s *profileTestSandbox) DownloadLimit(ctx context.Context, source, destination string, limit int64) error {
	s.downloads++
	if ctx.Err() != nil {
		s.contextError = ctx.Err()
		return ctx.Err()
	}
	if limit != 64<<20 {
		return errors.New("profile export exceeded transport chunk size")
	}
	if s.stopCalls == 0 {
		return errors.New("export preceded profiler stop")
	}
	if s.downloadError != nil {
		return s.downloadError
	}
	raw := s.artifactFiles()[filepath.ToSlash(strings.TrimPrefix(source, "/var/tmp/aries-jiuwen-fixture-profile/"))]
	if filepath.Base(source) == ".export-part" {
		raw = s.chunk
	}
	return os.WriteFile(destination, raw, 0600)
}

func TestProfilingGlobalAndPerToolSwitches(t *testing.T) {
	off, on := false, true
	for _, tc := range []struct {
		name    string
		options CommandProfilingOptions
		want    bool
	}{
		{"global-off", CommandProfilingOptions{Tools: []CommandProfileTool{{Name: "perf", Enabled: &on}}}, false},
		{"legacy-default-perf", CommandProfilingOptions{Enabled: true}, true},
		{"explicit-empty", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{}}, false},
		{"all-disabled", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{{Name: "perf", Enabled: &off}}}, false},
		{"one-selected", CommandProfilingOptions{Enabled: true, Tools: []CommandProfileTool{{Name: "perf", Enabled: &off}, {Name: "vmstat", Enabled: &on}}}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := tc.options.active(); got != tc.want {
				t.Fatalf("active=%v want %v", got, tc.want)
			}
			if !tc.want {
				s := &profileTestSandbox{}
				p := startCommandProfile(context.Background(), s, tc.options, 42, "101", "/var/tmp/aries-jiuwen-fixture-profile", t.TempDir(), "r", "t", "external")
				if len(s.commands) != 0 || !p.finished {
					t.Fatal("disabled profile touched sandbox")
				}
			}
		})
	}
}

func TestProfilingExportsNestedAndMultiChunkArtifacts(t *testing.T) {
	raw := bytes.Repeat([]byte{37}, 65<<20)
	s := &profileTestSandbox{files: map[string][]byte{"perf/perf.data": raw, "vmstat/stdout.log": []byte("sample\n")}}
	p := startTestProfile(t, s, "external")
	_, observationErr, cleanupErr := p.finish(context.Background())
	if observationErr != nil || cleanupErr != nil {
		t.Fatal(observationErr, cleanupErr)
	}
	if s.downloads != 4 {
		t.Fatalf("expected two data chunks, one log and the capture index, got %d", s.downloads)
	}
	got, err := os.ReadFile(filepath.Join(p.outputDir, "perf", "perf.data"))
	if err != nil || !bytes.Equal(got, raw) {
		t.Fatal("chunk export changed raw data", err)
	}
}

func TestProfilingRejectsAlteredExport(t *testing.T) {
	file := filepath.Join(t.TempDir(), "perf.data")
	if err := os.WriteFile(file, []byte("wrong"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := checkProfileArtifact(file, profileArtifact{Path: "perf.data", Bytes: 5, SHA256: strings.Repeat("0", 64)}); err == nil {
		t.Fatal("corrupt export accepted")
	}
}

func startTestProfile(t *testing.T, sandbox *profileTestSandbox, placement string) *commandProfileCollection {
	t.Helper()
	if sandbox.files != nil {
		sandbox.files["profile-index.json"] = (&profileTestSandbox{}).artifactFiles()["profile-index.json"]
	}
	output := t.TempDir()
	if err := os.WriteFile(filepath.Join(output, "jiuwen-process-events.jsonl"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	writeProfileTestLedger(t, output, nil, 0, 0, 0, 0)
	return startCommandProfile(context.Background(), sandbox, CommandProfilingOptions{Enabled: true},
		42, "101", "/var/tmp/aries-jiuwen-fixture-profile", output, "run", "task", placement)
}

func TestCommandProfileCollectsAndStopsOutsideCanceledTask(t *testing.T) {
	for _, placement := range []string{"external", "embedded"} {
		t.Run(placement, func(t *testing.T) {
			s := &profileTestSandbox{}
			p := startTestProfile(t, s, placement)
			if p.err != nil {
				t.Fatal(p.err)
			}
			launch := strings.Join(s.commands[len(s.commands)-1].Args, " ")
			for _, option := range []string{"--frequency-hz 99", "--call-graph fp", "--expected-start-ticks 101", "--placement " + placement} {
				if !strings.Contains(launch, option) {
					t.Fatalf("missing collector option %q: %s", option, launch)
				}
			}
			ctx, cancel := context.WithCancel(context.Background())
			cancel()
			paths, observationErr, cleanupErr := p.finish(ctx)
			if observationErr != nil || cleanupErr != nil || !p.finished || !s.removed || s.contextError != nil {
				t.Fatalf("profiling cleanup followed canceled task or failed: %v / %v, %+v", observationErr, cleanupErr, s)
			}
			if len(paths) < 2 || s.downloads != 2 {
				t.Fatalf("raw profile artifacts not exported: %v", paths)
			}
			calls := len(s.commands)
			if _, _, err := p.finish(context.Background()); err != nil || len(s.commands) != calls {
				t.Fatal("completed profile cleanup was not idempotent", err)
			}
		})
	}
}

func TestCommandProfileStartupFailureRemainsObservationFailure(t *testing.T) {
	s := &profileTestSandbox{startReceipt: `{"status":"unavailable","startup_error":"perf permission denied"}`,
		stopReceipt: `{"status":"unavailable","collector_stopped":true,"perf_stopped":true}`}
	p := startTestProfile(t, s, "embedded")
	if p.err == nil {
		t.Fatal("failed profiling start was presented as ready")
	}
	e := &Embedded{nativeRuntime: &nativeRuntime{isolated: true, commandProfile: p}}
	if err := e.Stop(context.Background()); err != nil {
		t.Fatal("non-leaking observation failure changed native Stop", err)
	}
	if !e.isolated || e.observationErr == nil || e.observation.Status != core.StatusFailed || !p.finished || !s.removed {
		t.Fatal("capture failure was lost or successful workload isolation was changed")
	}
}

func TestCommandProfileLostStartupReplyStillOwnsCollector(t *testing.T) {
	s := &profileTestSandbox{startError: context.DeadlineExceeded}
	p := startTestProfile(t, s, "external")
	if p.err == nil || !p.staged {
		t.Fatal("ambiguous startup lost collector ownership")
	}
	_, observationErr, cleanupErr := p.finish(context.Background())
	if observationErr == nil || cleanupErr != nil || s.stopCalls != 1 || !s.removed {
		t.Fatal("ambiguous-start cleanup failed", observationErr, cleanupErr)
	}
}

func TestCommandProfileUnconfirmedStopFailsIsolationAndCanRetry(t *testing.T) {
	s := &profileTestSandbox{stopReceipt: `{"status":"partial","collector_stopped":false,"perf_stopped":false}`}
	p := startTestProfile(t, s, "external")
	b := &RemoteBridge{isolated: true, commandProfile: p, client: &http.Client{}}
	if err := b.Stop(context.Background()); err == nil || b.isolated || s.removed || p.finished {
		t.Fatal("live collector was called isolated")
	}
	s.stopReceipt = ""
	_, observationErr, cleanupErr := p.finish(context.Background())
	if cleanupErr != nil || !p.finished || !s.removed || s.stopCalls != 2 {
		t.Fatal("collector stop could not recover", cleanupErr)
	}
	if observationErr != nil && strings.Contains(observationErr.Error(), "already exists") {
		t.Fatal("Stop retry overwrote immutable attempt evidence", observationErr)
	}
	for _, name := range []string{"controller-stop.json", "controller-stop-2.json"} {
		if _, err := os.Stat(filepath.Join(p.outputDir, name)); err != nil {
			t.Fatal("stop attempt receipt missing", err)
		}
	}
}

func TestCommandProfileExportFailureDoesNotBlockConfirmedIsolation(t *testing.T) {
	s := &profileTestSandbox{downloadError: errors.New("fixture transfer failure")}
	p := startTestProfile(t, s, "external")
	b := &RemoteBridge{isolated: true, commandProfile: p, client: &http.Client{}}
	if err := b.Stop(context.Background()); err != nil {
		t.Fatal("artifact failure changed confirmed native isolation", err)
	}
	if !b.isolated || b.observationErr == nil || !s.removed || !p.finished {
		t.Fatal("capture loss not retained separately from cleanup")
	}
}

func TestCommandProfilingDisabledLeavesNativeRuntimesUnchanged(t *testing.T) {
	t.Run("external", func(t *testing.T) {
		s := &remoteTestSandbox{}
		b := newRemoteTestBridge(t, s, func(http.ResponseWriter, *http.Request) {})
		startRemoteTest(t, b, s)
		if b.commandProfile != nil {
			t.Fatal("omitted profiling started an external collector")
		}
	})
	t.Run("embedded", func(t *testing.T) {
		s := &testSandbox{}
		e := testEmbedded(t, s, &testNative{})
		if err := startEmbedded(t, e, s); err != nil {
			t.Fatal(err)
		}
		if e.commandProfile != nil {
			t.Fatal("omitted profiling started an embedded collector")
		}
	})
}

func TestCommandProfileStopsEvenWhenWorkloadStopFails(t *testing.T) {
	t.Run("external", func(t *testing.T) {
		s := &remoteTestSandbox{}
		b := newRemoteTestBridge(t, s, func(http.ResponseWriter, *http.Request) {})
		startRemoteTest(t, b, s)
		collector := &profileTestSandbox{}
		b.commandProfile = startTestProfile(t, collector, "external")
		s.mu.Lock()
		s.stopFails = true
		s.mu.Unlock()
		if err := b.Stop(context.Background()); err == nil {
			t.Fatal("workload Stop unexpectedly succeeded")
		}
		if collector.stopCalls != 1 || !collector.removed {
			t.Fatal("workload stop failure leaked independent collector")
		}
	})
	t.Run("embedded", func(t *testing.T) {
		s := &testSandbox{}
		e := testEmbedded(t, s, &testNative{})
		if err := startEmbedded(t, e, s); err != nil {
			t.Fatal(err)
		}
		collector := &profileTestSandbox{}
		e.commandProfile = startTestProfile(t, collector, "embedded")
		s.mu.Lock()
		s.stopFails = true
		s.mu.Unlock()
		if err := e.Stop(context.Background()); err == nil {
			t.Fatal("workload Stop unexpectedly succeeded")
		}
		if collector.stopCalls != 1 || !collector.removed {
			t.Fatal("workload stop failure leaked independent collector")
		}
	})
}

func TestCommandProfileUnavailableTargetExportsControllerEvidence(t *testing.T) {
	s := &profileTestSandbox{}
	p := startCommandProfile(context.Background(), s, CommandProfilingOptions{Enabled: true}, 0, "",
		"/var/tmp/aries-jiuwen-fixture-profile", t.TempDir(), "run", "task", "external")
	paths, observationErr, cleanupErr := p.finish(context.Background())
	if observationErr == nil || cleanupErr != nil || len(s.commands) != 0 || len(paths) != 1 || filepath.Base(paths[0]) != "controller-start.json" {
		t.Fatal("unavailable target lost evidence or started a collector", paths, observationErr, cleanupErr)
	}
}

func TestProfilingLargeArtifactStopRetryRetainsBothVersions(t *testing.T) {
	raw := bytes.Repeat([]byte{37}, 65<<20)
	s := &profileTestSandbox{files: map[string][]byte{"perf/perf.data": raw}, stopReceipt: `{"status":"partial","collector_stopped":false,"tools_stopped":false}`}
	p := startTestProfile(t, s, "external")
	if _, _, err := p.finish(context.Background()); err == nil {
		t.Fatal("unconfirmed stop accepted")
	}
	s.files["perf/perf.data"] = bytes.Repeat([]byte{38}, 65<<20)
	s.stopReceipt = ""
	_, _, err := p.finish(context.Background())
	if err != nil || !p.finished {
		t.Fatal("retry did not finish", err)
	}
	for _, tc := range []struct {
		path string
		raw  []byte
	}{
		{"perf/perf.data", raw}, {"stop-attempt-2/perf/perf.data", s.files["perf/perf.data"]},
	} {
		got, err := os.ReadFile(filepath.Join(p.outputDir, tc.path))
		if err != nil || !bytes.Equal(got, tc.raw) {
			t.Fatal("retry lost original capture", tc.path, err)
		}
	}
}

func TestProfilingTransferFailureLeavesNoFinalLargeFile(t *testing.T) {
	s := &profileTestSandbox{files: map[string][]byte{"perf/perf.data": bytes.Repeat([]byte{7}, 65<<20)}, downloadError: errors.New("interrupted")}
	p := startTestProfile(t, s, "external")
	_, err, cleanupErr := p.finish(context.Background())
	if err == nil || cleanupErr != nil {
		t.Fatal(err, cleanupErr)
	}
	if _, err := os.Stat(filepath.Join(p.outputDir, "perf/perf.data")); !os.IsNotExist(err) {
		t.Fatal("partial file published", err)
	}
}

func TestProfilingPartialSessionIsOwnedAndIdentified(t *testing.T) {
	s := &profileTestSandbox{startReceipt: `{"status":"partial","session_state":"collecting"}`}
	p := startTestProfile(t, s, "external")
	if p.err == nil || !strings.Contains(p.err.Error(), "started with incomplete tool coverage") {
		t.Fatal(p.err)
	}
	var payload struct {
		Config struct {
			Identity map[string]string `json:"identity"`
		} `json:"config"`
	}
	if err := json.Unmarshal(s.commands[0].Stdin, &payload); err != nil {
		t.Fatal(err)
	}
	if payload.Config.Identity["attempt_id"] != "run/task" {
		t.Fatal(payload.Config.Identity)
	}
	if !strings.Contains(strings.Join(s.commands[1].Args, " "), "--compact-receipt") {
		t.Fatal("unbounded CLI receipt")
	}
	if _, _, err := p.finish(context.Background()); err != nil {
		t.Fatal(err)
	}
}
