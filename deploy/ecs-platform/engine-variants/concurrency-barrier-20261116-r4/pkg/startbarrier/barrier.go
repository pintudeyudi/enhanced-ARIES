// Package startbarrier waits for an operator-owned batch decision after local
// readiness. It never decides whether peer workers are ready or releases peers.
package startbarrier

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const maxDecisionBytes = 64 << 10

var safeID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`)
var tokenPattern = regexp.MustCompile(`^([a-f0-9]{32}|[a-f0-9]{64})$`)

type Config struct {
	Directory string `json:"directory"`
	BatchID   string `json:"batch_id"`
	JobID     string `json:"job_id"`
	Token     string `json:"token"`
	Timeout   string `json:"timeout"`
}

func (c Config) Validate() error {
	if !filepath.IsAbs(c.Directory) || filepath.Clean(c.Directory) != c.Directory || c.Directory == "/" {
		return errors.New("start_barrier.directory must be a clean absolute private directory")
	}
	if !safeID.MatchString(c.BatchID) || !safeID.MatchString(c.JobID) || !tokenPattern.MatchString(c.Token) {
		return errors.New("start_barrier requires valid batch/job identities and a 16- or 32-byte hex token")
	}
	d, err := time.ParseDuration(c.Timeout)
	if err != nil || d <= 0 || d > 30*time.Minute {
		return errors.New("start_barrier.timeout must be positive and at most 30m")
	}
	return nil
}

type Ready struct {
	Schema            int       `json:"schema"`
	BatchID           string    `json:"batch_id"`
	JobID             string    `json:"job_id"`
	Token             string    `json:"token"`
	RunID             string    `json:"run_id"`
	TaskID            string    `json:"task_id"`
	ReadyAt           time.Time `json:"ready_at"`
	PID               int       `json:"pid"`
	ProcessStartTicks string    `json:"process_start_ticks,omitempty"`
}

type Decision struct {
	Schema    int               `json:"schema"`
	BatchID   string            `json:"batch_id"`
	Action    string            `json:"action"`
	DecidedAt time.Time         `json:"decided_at"`
	ReleaseAt *time.Time        `json:"release_at,omitempty"`
	Reason    string            `json:"reason,omitempty"`
	Members   map[string]string `json:"members"`
}

// Wait publishes exactly one readiness receipt and waits for a common release
// time. Errors never authorize Harness.Run; the caller retains cleanup ownership.
func (c Config) Wait(ctx context.Context, runID, taskID string) error {
	if err := c.Validate(); err != nil {
		return err
	}
	if runID == "" || taskID == "" {
		return errors.New("start barrier requires run/task identity")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	info, err := os.Lstat(c.Directory)
	if err != nil {
		return fmt.Errorf("open start barrier: %w", err)
	}
	if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 || info.Mode().Perm()&0077 != 0 {
		return errors.New("start barrier directory must be private and not a symlink")
	}
	resolved, err := filepath.EvalSymlinks(c.Directory)
	if err != nil || resolved != c.Directory {
		return errors.New("start barrier directory cannot traverse symlinks")
	}
	duration, _ := time.ParseDuration(c.Timeout)
	ctx, cancel := context.WithTimeout(ctx, duration)
	defer cancel()
	if _, err := readDecision(c.Directory); err == nil {
		return errors.New("start barrier decision already exists before readiness")
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	ticks, err := processStartTicks()
	if err != nil {
		return err
	}
	ready := Ready{Schema: 1, BatchID: c.BatchID, JobID: c.JobID, Token: c.Token, RunID: runID, TaskID: taskID,
		ReadyAt: time.Now().UTC(), PID: os.Getpid(), ProcessStartTicks: ticks}
	if err := publishReady(c.Directory, c.JobID+".ready.json", ready); err != nil {
		return err
	}
	ticker := time.NewTicker(50 * time.Millisecond)
	defer ticker.Stop()
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		d, err := readDecision(c.Directory)
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
		if err == nil {
			if d.Schema != 1 || d.BatchID != c.BatchID || len(d.Members) == 0 || len(d.Members) > 100 || d.Members[c.JobID] != c.Token || d.DecidedAt.IsZero() || d.DecidedAt.Before(ready.ReadyAt) {
				return errors.New("start barrier decision identity or readiness timestamp mismatch")
			}
			if d.Action == "abort" {
				return errors.New("start barrier aborted by coordinator")
			}
			if d.Action != "release" || d.ReleaseAt == nil || d.ReleaseAt.Before(d.DecidedAt) || d.ReleaseAt.Sub(d.DecidedAt) > 30*time.Second {
				return errors.New("start barrier release decision is invalid")
			}
			delay := time.Until(*d.ReleaseAt)
			if delay > 0 {
				timer := time.NewTimer(delay)
				select {
				case <-ctx.Done():
					timer.Stop()
					return ctx.Err()
				case <-timer.C:
				}
			}
			return ctx.Err()
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
		}
	}
}

func readDecision(directory string) (Decision, error) {
	var decision Decision
	f, err := os.OpenFile(filepath.Join(directory, "decision.json"), os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return decision, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return decision, err
	}
	if !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > maxDecisionBytes {
		return decision, errors.New("start barrier decision must be a bounded private regular file")
	}
	decoder := json.NewDecoder(io.LimitReader(f, maxDecisionBytes+1))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&decision); err != nil {
		return decision, errors.New("start barrier decision JSON is invalid")
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return decision, errors.New("start barrier decision contains trailing data")
	}
	return decision, nil
}

func publishReady(directory, name string, value Ready) error {
	nonce := make([]byte, 12)
	if _, err := rand.Read(nonce); err != nil {
		return err
	}
	tmp := filepath.Join(directory, ".ready-"+hex.EncodeToString(nonce))
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return err
	}
	defer os.Remove(tmp)
	err = json.NewEncoder(f).Encode(value)
	if err == nil {
		err = f.Sync()
	}
	err = errors.Join(err, f.Close())
	if err != nil {
		return err
	}
	// Link publishes the complete file atomically and refuses an existing receipt.
	if err = os.Link(tmp, filepath.Join(directory, name)); err != nil {
		return fmt.Errorf("publish start barrier readiness: %w", err)
	}
	dir, err := os.Open(directory)
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func processStartTicks() (string, error) {
	if runtime.GOOS != "linux" {
		return "", nil
	}
	raw, err := os.ReadFile("/proc/self/stat")
	if err != nil {
		return "", err
	}
	end := strings.LastIndexByte(string(raw), ')')
	if end < 0 {
		return "", errors.New("invalid controller process identity")
	}
	fields := strings.Fields(string(raw[end+1:]))
	if len(fields) < 20 {
		return "", errors.New("incomplete controller process identity")
	}
	if n, err := strconv.ParseUint(fields[19], 10, 64); err != nil || n == 0 {
		return "", errors.New("invalid controller start ticks")
	}
	return fields[19], nil
}
