package startbarrier

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

func fixture(t *testing.T) Config {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err = os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	return Config{Directory: dir, BatchID: "batch-1", JobID: "job-1", Token: strings.Repeat("a", 64), Timeout: "2s"}
}

func readyReceipt(t *testing.T, c Config) Ready {
	t.Helper()
	end := time.Now().Add(time.Second)
	for time.Now().Before(end) {
		raw, err := os.ReadFile(filepath.Join(c.Directory, c.JobID+".ready.json"))
		if err == nil {
			var r Ready
			if err = json.Unmarshal(raw, &r); err != nil {
				t.Fatal(err)
			}
			if r.Schema != 1 || r.BatchID != c.BatchID || r.Token != c.Token || r.RunID != "run" || r.TaskID != "task" || r.PID != os.Getpid() {
				t.Fatalf("invalid ready: %+v", r)
			}
			return r
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatal("readiness not published")
	return Ready{}
}

func publishDecision(t *testing.T, c Config, d Decision) {
	t.Helper()
	raw, err := json.Marshal(d)
	if err != nil {
		t.Fatal(err)
	}
	tmp := filepath.Join(c.Directory, "decision.tmp")
	if err = os.WriteFile(tmp, raw, 0600); err != nil {
		t.Fatal(err)
	}
	if err = os.Rename(tmp, filepath.Join(c.Directory, "decision.json")); err != nil {
		t.Fatal(err)
	}
}

func TestWaitPublishesReadyAndHonorsCommonReleaseTime(t *testing.T) {
	c := fixture(t)
	done := make(chan error, 1)
	go func() { done <- c.Wait(context.Background(), "run", "task") }()
	readyReceipt(t, c)
	now := time.Now().UTC()
	release := now.Add(150 * time.Millisecond)
	publishDecision(t, c, Decision{Schema: 1, BatchID: c.BatchID, Action: "release", DecidedAt: now, ReleaseAt: &release, Members: map[string]string{c.JobID: c.Token, "peer": strings.Repeat("b", 64)}})
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
		if time.Now().Before(release) {
			t.Fatal("released before common timestamp")
		}
	case <-time.After(time.Second):
		t.Fatal("release not observed")
	}
}

func TestWaitRejectsAbortMismatchesAndMalformedDecision(t *testing.T) {
	for _, kind := range []string{"abort", "batch", "token", "action", "time", "missing-release", "future-release", "malformed", "symlink", "public"} {
		t.Run(kind, func(t *testing.T) {
			c := fixture(t)
			done := make(chan error, 1)
			go func() { done <- c.Wait(context.Background(), "run", "task") }()
			r := readyReceipt(t, c)
			now := time.Now().UTC()
			at := now.Add(time.Millisecond)
			d := Decision{Schema: 1, BatchID: c.BatchID, Action: "release", DecidedAt: now, ReleaseAt: &at, Members: map[string]string{c.JobID: c.Token}}
			switch kind {
			case "abort":
				d.Action = "abort"
			case "batch":
				d.BatchID = "other"
			case "token":
				d.Members[c.JobID] = "wrong"
			case "action":
				d.Action = "go"
			case "time":
				d.DecidedAt = r.ReadyAt.Add(-time.Second)
			case "missing-release":
				d.ReleaseAt = nil
			case "future-release":
				at = now.Add(time.Minute)
			}
			path := filepath.Join(c.Directory, "decision.json")
			switch kind {
			case "malformed":
				if err := os.WriteFile(path, []byte("{"), 0600); err != nil {
					t.Fatal(err)
				}
			case "symlink":
				if err := os.Symlink("missing", path); err != nil {
					t.Fatal(err)
				}
			default:
				publishDecision(t, c, d)
				if kind == "public" {
					if err := os.Chmod(path, 0644); err != nil {
						t.Fatal(err)
					}
				}
			}
			select {
			case err := <-done:
				if err == nil {
					t.Fatal("unsafe decision released worker")
				}
			case <-time.After(time.Second):
				t.Fatal("unsafe decision did not terminate")
			}
		})
	}
}

func TestWaitCancellationTimeoutAndStaleReceipt(t *testing.T) {
	t.Run("canceled", func(t *testing.T) {
		c := fixture(t)
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() { done <- c.Wait(ctx, "run", "task") }()
		readyReceipt(t, c)
		cancel()
		if err := <-done; !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
	})
	t.Run("timeout", func(t *testing.T) {
		c := fixture(t)
		c.Timeout = "20ms"
		if err := c.Wait(context.Background(), "run", "task"); !errors.Is(err, context.DeadlineExceeded) {
			t.Fatal(err)
		}
	})
	t.Run("stale-ready", func(t *testing.T) {
		c := fixture(t)
		path := filepath.Join(c.Directory, c.JobID+".ready.json")
		original := []byte("old evidence")
		if err := os.WriteFile(path, original, 0600); err != nil {
			t.Fatal(err)
		}
		if err := c.Wait(context.Background(), "run", "task"); err == nil {
			t.Fatal("stale receipt reused")
		}
		got, _ := os.ReadFile(path)
		if string(got) != string(original) {
			t.Fatal("stale evidence overwritten")
		}
	})
	t.Run("preexisting-decision", func(t *testing.T) {
		c := fixture(t)
		publishDecision(t, c, Decision{})
		if err := c.Wait(context.Background(), "run", "task"); err == nil {
			t.Fatal("preexisting decision admitted")
		}
		if _, err := os.Stat(filepath.Join(c.Directory, c.JobID+".ready.json")); !errors.Is(err, os.ErrNotExist) {
			t.Fatal("unexpected ready publication")
		}
	})
	t.Run("cancel-scheduled-release", func(t *testing.T) {
		c := fixture(t)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		done := make(chan error, 1)
		go func() { done <- c.Wait(ctx, "run", "task") }()
		readyReceipt(t, c)
		now := time.Now().UTC()
		at := now.Add(time.Second)
		publishDecision(t, c, Decision{Schema: 1, BatchID: c.BatchID, Action: "release", DecidedAt: now, ReleaseAt: &at, Members: map[string]string{c.JobID: c.Token}})
		time.Sleep(80 * time.Millisecond)
		cancel()
		if err := <-done; !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
	})
}

func TestConfigRejectsUnsafeIdentityAndPaths(t *testing.T) {
	c := fixture(t)
	c.Token = strings.Repeat("b", 32)
	if err := c.Validate(); err != nil {
		t.Fatal("backend execution nonce rejected", err)
	}
	for _, change := range []func(*Config){func(c *Config) { c.Directory = "relative" }, func(c *Config) { c.Directory = "/tmp/../other" }, func(c *Config) { c.JobID = "../other" }, func(c *Config) { c.Token = "short" }, func(c *Config) { c.Timeout = "31m" }, func(c *Config) { c.Timeout = "0s" }} {
		c := fixture(t)
		change(&c)
		if err := c.Validate(); err == nil {
			t.Fatal("invalid config admitted")
		}
	}
}

func TestDecisionNamedPipeCannotBlockCancellation(t *testing.T) {
	c := fixture(t)
	if err := syscall.Mkfifo(filepath.Join(c.Directory, "decision.json"), 0600); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- c.Wait(context.Background(), "run", "task") }()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("named pipe accepted")
		}
	case <-time.After(time.Second):
		t.Fatal("named pipe blocked bounded wait")
	}
}
