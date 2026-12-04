package e2b

import (
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"time"

	"github.com/hyscale-lab/aries/pkg/core"
)

//go:embed guest_resource_collector.py
var guestResourceCollectorSource string

type GuestResourceOptions struct {
	RunID, TaskID, OccurrenceID, Purpose string
	Interval                             time.Duration
}

type GuestResourceResult struct {
	SchemaVersion int             `json:"schema_version"`
	CollectorID   string          `json:"collector_id"`
	SandboxHandle string          `json:"sandbox_handle"`
	RunID         string          `json:"run_id"`
	TaskID        string          `json:"task_id"`
	OccurrenceID  string          `json:"occurrence_id"`
	Purpose       string          `json:"purpose"`
	IntervalNS    int64           `json:"interval_ns"`
	Status        string          `json:"status"`
	File          string          `json:"file,omitempty"`
	SHA256        string          `json:"sha256,omitempty"`
	Bytes         int             `json:"bytes"`
	ExitCode      int             `json:"process_exit_code"`
	ExitReceipt   json.RawMessage `json:"process_exit_receipt,omitempty"`
	Error         string          `json:"error,omitempty"`
}

type GuestResourceCollector struct {
	sandbox   *Sandbox
	directory string
	result    GuestResourceResult
	once      sync.Once
	err       error
}

// StartGuestResources owns only a read-only sampler, never the measured workload.
// A partial start returns its handle so the caller can still collect and stop it.
func (s *Sandbox) StartGuestResources(ctx context.Context, options GuestResourceOptions) (*GuestResourceCollector, error) {
	if options.Interval <= 0 {
		return nil, errors.New("guest resource interval must be positive")
	}
	id, err := identity()
	if err != nil {
		return nil, err
	}
	c := &GuestResourceCollector{sandbox: s, directory: "/run/aries-resources-" + id,
		result: GuestResourceResult{SchemaVersion: 1, CollectorID: id, SandboxHandle: s.ID(), RunID: options.RunID,
			TaskID: options.TaskID, OccurrenceID: options.OccurrenceID, Purpose: options.Purpose, IntervalNS: int64(options.Interval), Status: "incomplete", ExitCode: -1}}
	// Only startup uses the SDK command stream. A private guest reaper records
	// the sampler's real exit status independently of transport lifetime.
	ready, err := s.Exec(ctx, c.command("launch"))
	if err == nil && ready.ExitCode != 0 {
		err = errors.New("guest resource sampler did not become ready")
	}
	c.err = err
	return c, err
}

func (c *GuestResourceCollector) command(action string) core.Command {
	spec, _ := json.Marshal(map[string]any{"action": action, "directory": c.directory,
		"collector_id": c.result.CollectorID, "sandbox_handle": c.result.SandboxHandle,
		"run_id": c.result.RunID, "task_id": c.result.TaskID, "occurrence_id": c.result.OccurrenceID, "purpose": c.result.Purpose,
		"interval_ns": c.result.IntervalNS, "max_bytes": maxDownloadBytes,
		"max_duration_ns": int64(time.Duration(c.sandbox.manager.options.TimeoutSeconds) * time.Second)})
	return core.Command{Path: "python3", Args: []string{"-I", "-u", "-c", guestResourceCollectorSource, string(spec)},
		Dir: "/", User: "root", Timeout: 25 * time.Second, OutputLimitBytes: 4096}
}

// Stop drains the sampler before downloading. Observer errors never decide
// whether the caller is allowed to destroy the owned Sandbox.
func (c *GuestResourceCollector) Stop(ctx context.Context, destination string) (GuestResourceResult, error) {
	c.once.Do(func() {
		defer func() {
			if c.err == nil {
				c.result.Status = "collected"
			} else {
				c.result.Status = "failed"
				c.result.Error = "guest_resource_collection_failed"
			}
		}()
		result, stopErr := c.sandbox.Exec(ctx, c.command("stop"))
		c.err = errors.Join(c.err, stopErr)
		if stopErr == nil {
			var receipt struct {
				CollectorID   string `json:"collector_id"`
				SandboxHandle string `json:"sandbox_handle"`
				ExitCode      *int   `json:"exit_code"`
				TimedOut      bool   `json:"timed_out"`
			}
			if result.ExitCode != 0 || json.Unmarshal([]byte(result.Stdout), &receipt) != nil ||
				receipt.CollectorID != c.result.CollectorID || receipt.SandboxHandle != c.result.SandboxHandle || receipt.ExitCode == nil {
				c.err = errors.Join(c.err, errors.New("guest resource sampler exit was not confirmed"))
			} else {
				c.result.ExitCode = *receipt.ExitCode
				c.result.ExitReceipt = json.RawMessage(result.Stdout)
				if receipt.TimedOut {
					c.err = errors.Join(c.err, errors.New("guest resource sampler exceeded its time limit"))
				} else if c.result.ExitCode != 0 {
					c.err = errors.Join(c.err, errors.New("guest resource sampler exited unsuccessfully"))
				}
			}
		}
		if err := os.MkdirAll(filepath.Dir(destination), 0700); err != nil {
			c.err = errors.Join(c.err, err)
			return
		}
		err := c.sandbox.DownloadLimit(ctx, c.directory+"/samples.jsonl", destination, maxDownloadBytes)
		c.err = errors.Join(c.err, err)
		if err == nil {
			data, readErr := os.ReadFile(destination)
			c.err = errors.Join(c.err, readErr)
			if readErr == nil {
				sum := sha256.Sum256(data)
				c.result.File = filepath.Base(destination)
				c.result.Bytes = len(data)
				c.result.SHA256 = hex.EncodeToString(sum[:])
			}
		}
	})
	return c.result, c.err
}
