package runner

import (
	"context"
	"errors"
	"reflect"
	"testing"
	"time"
)

func TestStartBarrierRunsOnlyAfterReadinessAndSeparatesTiming(t *testing.T) {
	rig := newRig(t, 1)
	rig.runner.beforeRun = func(ctx context.Context, run, task string) error {
		if run != "test-run" || task != "a" {
			t.Fatal("barrier identity changed")
		}
		want := []string{"benchmark.tasks", "sandbox.start", "benchmark.prepare", "bridge.start", "harness.start"}
		if !reflect.DeepEqual(rig.log.snapshot(), want) {
			t.Fatal("barrier precedes readiness or follows Run")
		}
		rig.log.add("barrier.wait", ctx)
		time.Sleep(time.Millisecond)
		return nil
	}
	r, err := rig.runner.Run(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"benchmark.tasks", "sandbox.start", "benchmark.prepare", "bridge.start", "harness.start", "barrier.wait", "harness.run", "harness.stop", "bridge.stop", "benchmark.evaluate", "sandbox.stop"}
	if !reflect.DeepEqual(rig.log.snapshot(), want) {
		t.Fatal(rig.log.snapshot())
	}
	x := r.Tasks[0].Timing
	if x.StartBarrierWaitStartedAt == nil || x.StartBarrierReleasedAt == nil || x.StartBarrierWaitDuration == nil || *x.StartBarrierWaitDuration <= 0 || x.HarnessReadyAt.After(*x.StartBarrierWaitStartedAt) || x.HarnessRunInvokedAt.Before(*x.StartBarrierReleasedAt) {
		t.Fatalf("invalid wait timing: %+v", x)
	}
}

func TestStartBarrierFailuresCleanWithoutRunOrEvaluation(t *testing.T) {
	for _, failure := range []error{errors.New("coordinator abort"), context.Canceled, context.DeadlineExceeded} {
		t.Run(failure.Error(), func(t *testing.T) {
			rig := newRig(t, 1)
			rig.runner.beforeRun = func(ctx context.Context, _, _ string) error { rig.log.add("barrier.wait", ctx); return failure }
			r, err := rig.runner.Run(context.Background())
			if !errors.Is(err, failure) {
				t.Fatal(err)
			}
			want := []string{"benchmark.tasks", "sandbox.start", "benchmark.prepare", "bridge.start", "harness.start", "barrier.wait", "harness.stop", "bridge.stop", "sandbox.stop"}
			if !reflect.DeepEqual(rig.log.snapshot(), want) {
				t.Fatal(rig.log.snapshot())
			}
			x := r.Tasks[0]
			if x.Timing.StartBarrierWaitDuration == nil || x.Timing.StartBarrierReleasedAt != nil || x.Timing.HarnessRunInvokedAt != nil || x.Error == "" || x.Cleanup.Status != "succeeded" || !x.Isolation.HarnessStopped || !x.Isolation.BridgeRevoked || x.Isolation.Status != "confirmed" {
				t.Fatalf("lost failure/cleanup evidence: %+v", x)
			}
		})
	}
}

func TestStartBarrierAbortDoesNotClaimFailedCleanupIsConfirmed(t *testing.T) {
	for _, which := range []string{"harness", "bridge"} {
		t.Run(which, func(t *testing.T) {
			rig := newRig(t, 1)
			rig.runner.beforeRun = func(context.Context, string, string) error { return errors.New("abort") }
			if which == "harness" {
				rig.harness.stopErrors = []error{errInjected}
			} else {
				rig.bridge.stopErrors = []error{errInjected}
			}
			result, err := rig.runner.Run(context.Background())
			if !errors.Is(err, errInjected) {
				t.Fatal(err)
			}
			task := result.Tasks[0]
			if task.Cleanup.Status != "failed" || task.Isolation.Status == "confirmed" || (which == "harness" && task.Isolation.HarnessStopped) || (which == "bridge" && task.Isolation.BridgeRevoked) {
				t.Fatalf("failed teardown falsely confirmed: %+v", task)
			}
			for _, call := range rig.log.snapshot() {
				if call == "harness.run" || call == "benchmark.evaluate" {
					t.Fatal("aborted barrier invoked runtime/evaluator")
				}
			}
		})
	}
}

func TestStartBarrierDoesNotWaitWhenLocalPreparationFails(t *testing.T) {
	rig := newRig(t, 1)
	rig.log.setHook("harness.start", func() {})
	called := false
	rig.runner.beforeRun = func(context.Context, string, string) error { called = true; return nil }
	ctx, cancel := context.WithCancel(context.Background())
	rig.log.setHook("benchmark.prepare", cancel)
	_, _ = rig.runner.Run(ctx)
	if called {
		t.Fatal("barrier reached after failed local preparation")
	}
}
