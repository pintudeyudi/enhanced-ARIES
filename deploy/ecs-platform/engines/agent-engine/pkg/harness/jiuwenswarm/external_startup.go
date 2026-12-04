package jiuwenswarm

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"

	"github.com/hyscale-lab/aries/pkg/harness/internal/privatefiles"
	"github.com/hyscale-lab/aries/pkg/performance"
	"github.com/hyscale-lab/aries/pkg/runner"
)

func (e *External) waitReadyObserved(ctx context.Context) (err error) {
	if !nativeSpansEnabled(e.options.ObservationLevel) {
		return e.waitReady(ctx)
	}
	observation := &performance.JiuwenHealthProbeObservation{SchemaVersion: 1}
	defer func() {
		status := "succeeded"
		switch {
		case errors.Is(err, context.DeadlineExceeded):
			status = "timeout"
		case errors.Is(err, context.Canceled):
			status = "canceled"
		case err != nil:
			status = "failed"
		}
		performance.Record(ctx, performance.Event{EventType: "observation", Operation: "jiuwen.start.health.observation",
			SourceComponent: "jiuwenswarm", MeasurementScope: "health_probe_and_retry_wait_cumulative",
			Status: status, HealthProbe: observation})
	}()
	return e.waitReadyWithObservation(ctx, observation)
}

const startupByteLimit = 16 << 10

// Called once after the existing quiescence barrier, including failed Start.
// Collection errors change observation completeness, never process ownership.
func (e *External) collectStartupObservation(ctx context.Context, quiescent bool) (paths []string, err error) {
	if !nativeSpansEnabled(e.options.ObservationLevel) {
		return nil, nil
	}
	index := map[string]any{"schema_version": 1, "run_id": e.runID, "task_id": e.taskID,
		"expected": true, "collection_status": "unavailable", "raw_file": "startup-observation.json"}
	defer func() {
		raw, marshalErr := json.MarshalIndent(index, "", "  ")
		file := filepath.Join(e.artifactDir, "startup-observation-index.json")
		if marshalErr == nil {
			marshalErr = privatefiles.WriteArtifact(file, append(raw, '\n'))
		}
		if marshalErr == nil {
			paths = append(paths, file)
		}
		err = errors.Join(err, marshalErr)
	}()
	if !quiescent {
		return nil, errors.New("Jiuwen startup observation quiescence unconfirmed")
	}
	downloader, ok := e.sandbox.(runner.LimitedDownloader)
	if !ok {
		return nil, errors.New("Jiuwen startup observation requires bounded download")
	}
	temporary, err := os.CreateTemp(e.artifactDir, ".startup-download-")
	if err != nil {
		return nil, err
	}
	defer os.Remove(temporary.Name())
	if err := temporary.Close(); err != nil {
		return nil, err
	}
	if err := downloader.DownloadLimit(ctx, path.Join(e.runtimeDir, "home/startup-observation.json"), temporary.Name(), startupByteLimit); err != nil {
		return nil, errors.New("Jiuwen startup observation unavailable")
	}
	raw, err := privatefiles.Read(temporary.Name(), 0o600)
	if err != nil {
		return nil, err
	}
	defer clear(raw)
	observation, err := performance.ParseJiuwenStartupObservation(raw, e.runID, e.taskID)
	if err != nil {
		index["collection_status"] = "invalid"
		return nil, err
	}
	file := filepath.Join(e.artifactDir, "startup-observation.json")
	if err := privatefiles.WriteArtifact(file, raw); err != nil {
		return nil, err
	}
	paths = append(paths, file)
	complete := observation.Complete()
	index["collection_status"], index["raw_sha256"], index["milestones_complete"] = "collected", fmt.Sprintf("%x", sha256.Sum256(raw)), complete
	if !complete {
		err = errors.New("Jiuwen startup observation milestones incomplete")
	}
	return paths, err
}
