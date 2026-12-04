package performance

import (
	"github.com/hyscale-lab/aries/pkg/core"
	"testing"
	"time"
)

func TestSnapshotSeparatesStartBarrierWaitFromRuntime(t *testing.T) {
	wait, run := 3*time.Second, 7*time.Second
	s := AnalysisSnapshot{}
	s.attempt(traceAttempt{AttemptID: "run/a", Timing: &core.TaskTiming{StartBarrierWaitDuration: &wait, RuntimeExecutionDuration: &run}}, "run-result")
	found := map[string]int64{}
	for _, stage := range s.Attempts[0].Stages {
		if stage.DurationNS != nil {
			found[stage.Name] = *stage.DurationNS
		}
	}
	if found["start_barrier_wait"] != int64(wait) || found["runtime_execution"] != int64(run) {
		t.Fatalf("wait mixed into runtime: %+v", found)
	}
}
