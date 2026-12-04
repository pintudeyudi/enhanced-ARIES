package jiuwenswarm

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/deployment"
	"github.com/hyscale-lab/aries/pkg/performance"
	"github.com/hyscale-lab/aries/pkg/runner"
)

type startupDeployment struct {
	deployment.Deployment
	fail string
}

func TestExternalHealthProbeObservationPreservesRetryAndFailure(t *testing.T) {
	for _, outcome := range []string{"retry_success", "timeout", "canceled"} {
		t.Run(outcome, func(t *testing.T) {
			d := &externalTestDeployment{quiesceFails: true}
			e, _, request := externalFixture(t, d, &testNative{})
			e.options.ObservationLevel = performance.ObservationL1
			e.options.StartTimeout = time.Second
			calls := 0
			e.newClient = func(string, http.Header) (nativeClient, error) {
				return startupClient{nativeClient: &testNative{}, health: func(ctx context.Context) error {
					calls++
					if outcome == "retry_success" {
						if calls == 1 {
							return errors.New("private failed readiness payload")
						}
						return nil
					}
					if outcome == "canceled" {
						return context.Canceled
					}
					<-ctx.Done()
					return ctx.Err()
				}}, nil
			}
			if outcome != "retry_success" {
				e.options.StartTimeout = 20 * time.Millisecond
			}
			root := t.TempDir()
			recorder, err := performance.Open(root, "run")
			if err != nil {
				t.Fatal(err)
			}
			ctx := performance.WithIdentity(performance.WithRecorder(context.Background(), recorder), performance.Identity{LogicalTaskID: "task", OccurrenceID: "occ", Purpose: "task"})
			err = e.Start(ctx, request)
			if (err == nil) != (outcome == "retry_success") {
				t.Fatalf("Start result changed: %v", err)
			}
			if err := recorder.Close(); err != nil {
				t.Fatal(err)
			}
			raw, err := os.ReadFile(filepath.Join(root, "performance/runner-events.jsonl"))
			if err != nil {
				t.Fatal(err)
			}
			var observed *performance.Event
			var end performance.Event
			for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
				var event performance.Event
				if json.Unmarshal([]byte(line), &event) != nil {
					t.Fatal("invalid recording")
				}
				if event.HealthProbe != nil {
					if observed != nil {
						t.Fatal("per-probe event flood")
					}
					copy := event
					observed = &copy
				}
				if event.Operation == "jiuwen.start.health" && event.EventType == "operation_finished" {
					end = event
				}
			}
			if observed == nil || observed.ParentOperationID != end.OperationID || observed.ClockDomain != end.ClockDomain || observed.HealthProbe.Attempts != int64(calls) {
				t.Fatal("summary lost exact health parent/count")
			}
			o := observed.HealthProbe
			if o.RequestDurationNS <= 0 || o.RequestDurationNS+o.RetryWaitDurationNS > *end.DurationNS ||
				outcome == "retry_success" && (o.Attempts != 2 || o.Succeeded != 1 || o.Failed != 1 || o.RetryWaitDurationNS <= 0) ||
				outcome == "timeout" && o.Timeout != 1 || outcome == "canceled" && o.Canceled != 1 {
				t.Fatal("health cumulative boundaries or outcome changed")
			}
			if strings.Contains(string(raw), "private failed readiness payload") {
				t.Fatal("private error serialized")
			}
			if err := e.Stop(context.Background()); err != nil || !d.removed {
				t.Fatal("observer changed cleanup", err)
			}
			index, err := os.ReadFile(filepath.Join(e.artifactDir, "startup-observation-index.json"))
			if err != nil || !strings.Contains(string(index), `"unavailable"`) {
				t.Fatal("failed collection receipt missing", err)
			}
		})
	}
}

type startupDownload struct {
	runner.Sandbox
	raw   []byte
	calls int
}

func (d *startupDownload) DownloadLimit(_ context.Context, source, destination string, limit int64) error {
	d.calls++
	if source != "/run/fixture/home/startup-observation.json" || limit != startupByteLimit {
		return errors.New("wrong bounded source")
	}
	return os.WriteFile(destination, d.raw, 0600)
}

func TestExternalStartupCollectorRetainsPartialAndRejectsWrongIdentity(t *testing.T) {
	for _, wrong := range []bool{false, true} {
		d := &startupDownload{raw: []byte(`{"schema_version":1,"run_id":"run","task_id":"task","pid":42,"clock_domain":"jiuwen-startup-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","origin_monotonic_ns":101,"origin_unix_ns":1793000000000000000,"anchor_before_monotonic_ns":100,"anchor_after_monotonic_ns":102,"events":[{"sequence":1,"name":"bootstrap_entered","offset_ns":0}],"recording_errors":0,"completion":"startup_milestones_only_readiness_observed_by_controller"}`)}
		if wrong {
			d.raw = []byte(strings.Replace(string(d.raw), `"task_id":"task"`, `"task_id":"wrong"`, 1))
		}
		e := &External{nativeRuntime: &nativeRuntime{options: EmbeddedOptions{ObservationLevel: performance.ObservationL1},
			runID: "run", taskID: "task", runtimeDir: "/run/fixture", artifactDir: t.TempDir(), sandbox: d}}
		paths, err := e.collectStartupObservation(context.Background(), true)
		if err == nil || d.calls != 1 {
			t.Fatal("partial or invalid source silently complete")
		}
		if wrong && len(paths) != 1 || !wrong && len(paths) != 2 {
			t.Fatal("source/index retention differs", paths)
		}
		index, _ := os.ReadFile(filepath.Join(e.artifactDir, "startup-observation-index.json"))
		if wrong && !strings.Contains(string(index), `"invalid"`) || !wrong && !strings.Contains(string(index), `"milestones_complete": false`) {
			t.Fatal("wrong collection status")
		}
	}
}

func (d startupDeployment) Address(ctx context.Context, id string, port int) (string, error) {
	if d.fail == "address" {
		return "", errors.New("private-proxy-token address failure")
	}
	return d.Deployment.Address(ctx, id, port)
}

func (d startupDeployment) Exec(ctx context.Context, id string, command core.Command) (core.CommandResult, error) {
	if d.fail == "proof" && len(command.Args) > 2 && command.Args[2] == externalPreparedScript {
		return core.CommandResult{ExitCode: 1}, nil
	}
	return d.Deployment.Exec(ctx, id, command)
}

type startupClient struct {
	nativeClient
	health func(context.Context) error
}

func (c startupClient) Health(ctx context.Context, _ string) error { return c.health(ctx) }

func TestExternalStartupPhasesPreserveBoundariesAndFailures(t *testing.T) {
	names := []string{"runtime", "private_bootstrap", "agent_ready", "address", "client", "health", "proof", "create_session"}
	for _, test := range []struct {
		name, failedPhase, status string
		count                     int
	}{
		{"success", "", "succeeded", 8},
		{"runtime", "runtime", "failed", 1},
		{"bootstrap", "private_bootstrap", "failed", 2},
		{"address", "address", "failed", 4},
		{"client", "client", "failed", 5},
		{"health_timeout", "health", "timeout", 6},
		{"health_cancel", "health", "canceled", 6},
		{"proof", "proof", "failed", 7},
		{"session", "create_session", "failed", 8},
	} {
		t.Run(test.name, func(t *testing.T) {
			d := &externalTestDeployment{}
			n := &testNative{wrongProject: test.name == "session"}
			e, _, request := externalFixture(t, d, n)
			e.runtime.Options.Deployment = startupDeployment{Deployment: d, fail: test.name}
			if test.name == "runtime" {
				d.createErr = errors.New("private-proxy-token create failure")
			}
			d.stageFails = test.name == "bootstrap"
			root := t.TempDir()
			recorder, err := performance.Open(root, "run")
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = recorder.Close() })
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			ctx = performance.WithIdentity(performance.WithRecorder(ctx, recorder), performance.Identity{LogicalTaskID: "task", OccurrenceID: "occ", Purpose: "task"})
			ctx, parent := performance.Begin(ctx, "harness.start")
			if strings.HasPrefix(test.name, "health_") {
				e.options.StartTimeout = 20 * time.Millisecond
				e.newClient = func(string, http.Header) (nativeClient, error) {
					return startupClient{nativeClient: n, health: func(probe context.Context) error {
						if test.name == "health_cancel" {
							cancel()
						}
						<-probe.Done()
						return probe.Err()
					}}, nil
				}
			} else if test.name == "client" {
				e.newClient = func(string, http.Header) (nativeClient, error) {
					return nil, errors.New("client initialization failed")
				}
			}
			err = e.Start(ctx, request)
			parent.End(err)
			if (err == nil) != (test.failedPhase == "") {
				t.Fatalf("unexpected Start outcome: %v", err)
			}
			if test.name == "health_timeout" && !errors.Is(err, context.DeadlineExceeded) || test.name == "health_cancel" && !errors.Is(err, context.Canceled) {
				t.Fatalf("startup lost context classification: %v", err)
			}
			if test.name == "success" {
				select {
				case <-e.processDone:
					t.Fatal("startup timing waited for or terminated the AgentServer process")
				default:
				}
				if !e.ready || e.sessionID != "s" {
					t.Fatal("startup observation changed session readiness")
				}
			}
			if err := recorder.Close(); err != nil {
				t.Fatal(err)
			}
			raw, err := os.ReadFile(filepath.Join(root, "performance", "runner-events.jsonl"))
			if err != nil {
				t.Fatal(err)
			}
			for _, secret := range []string{"private-proxy-token", string(e.credentials.Get("bridge")), "launch.py", request.Model.Model} {
				if secret != "" && strings.Contains(string(raw), secret) {
					t.Fatal("startup timing copied a credential, command, or model payload")
				}
			}
			starts, ends := map[string]performance.Event{}, map[string]performance.Event{}
			for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
				var event performance.Event
				if err := json.Unmarshal([]byte(line), &event); err != nil {
					t.Fatal(err)
				}
				if event.EventType == "operation_started" {
					if starts[event.Operation].OperationID != "" {
						t.Fatal("duplicate startup span")
					}
					starts[event.Operation] = event
				} else if event.EventType == "operation_finished" {
					if ends[event.Operation].OperationID != "" {
						t.Fatal("startup span ended more than once")
					}
					ends[event.Operation] = event
				}
			}
			if len(starts) != test.count+1 || len(ends) != len(starts) {
				t.Fatalf("unattempted phase invented or terminal missing: starts=%d ends=%d", len(starts), len(ends))
			}
			for i, name := range names {
				start, end := starts["jiuwen.start."+name], ends["jiuwen.start."+name]
				if i >= test.count {
					if start.OperationID != "" {
						t.Fatalf("unattempted phase %s was recorded", name)
					}
					continue
				}
				parentName := "harness.start"
				if name == "address" || name == "client" || name == "health" {
					parentName = "jiuwen.start.agent_ready"
				}
				p, pe := starts[parentName], ends[parentName]
				if start.OperationID == "" || start.OperationID != end.OperationID || start.ParentOperationID != p.OperationID || start.ParentOperationID != end.ParentOperationID || start.ClockDomain != p.ClockDomain || start.Identity != p.Identity {
					t.Fatalf("phase %s lost exact parent, identity, or clock", name)
				}
				if end.DurationNS == nil || *end.DurationNS != end.ObservedOffsetNS-start.ObservedOffsetNS || start.ObservedOffsetNS < p.ObservedOffsetNS || end.ObservedOffsetNS > pe.ObservedOffsetNS {
					t.Fatalf("phase %s has invalid actual bounds", name)
				}
				want := "succeeded"
				if name == test.failedPhase || name == "agent_ready" && test.count >= 4 && test.count <= 6 {
					want = test.status
				}
				if end.Status != want {
					t.Fatalf("phase %s outcome=%s, want %s", name, end.Status, want)
				}
			}
			if err := e.Stop(context.Background()); err != nil {
				t.Fatal(err)
			}
			if !d.removed || !e.isolated {
				t.Fatal("startup observation changed failed-start cleanup ownership")
			}
		})
	}
}
