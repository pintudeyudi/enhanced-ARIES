package jiuwenswarm

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/hyscale-lab/aries/pkg/core"
)

func TestProfileDiskStagingAndCleanup(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Skip("staging preserves root ownership and the dedicated workload UID")
	}
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 is required for native staging")
	}
	unique, err := os.MkdirTemp("/var/tmp", "aries-jiuwen-profile-test-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(unique) })
	remote := commandProfileDirectory("/run/" + filepath.Base(unique))
	t.Cleanup(func() { os.RemoveAll(remote); os.RemoveAll(remote + "-launch") })
	s := &launchTestSandbox{}
	p, _ := prepareCommandProfileLaunch(context.Background(), s, CommandProfilingOptions{Enabled: true}, remote, t.TempDir(), "r", "t", "embedded", core.Command{Path: "python3"})
	startCommandProfile(context.Background(), s, CommandProfilingOptions{Enabled: true}, 42, "101", remote, t.TempDir(), "r", "t", "embedded")
	for _, command := range s.commands {
		if len(command.Args) < 3 || command.Args[1] != "-c" {
			continue
		}
		cmd := exec.Command(python, command.Args...)
		cmd.Stdin = bytes.NewReader(command.Stdin)
		if output, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("disk staging failed: %v: %s", err, output)
		}
	}
	for name, mode := range map[string]os.FileMode{remote: 0700, remote + "-launch": 0755} {
		info, err := os.Stat(name)
		if err != nil || info.Mode().Perm() != mode {
			t.Fatalf("private staging permissions: %s: %v", name, err)
		}
	}
	s.commands = nil
	_, cleanupErr := p.finishLaunch(context.Background())
	if cleanupErr != nil {
		t.Fatal(cleanupErr)
	}
	for _, command := range s.commands {
		if output, err := exec.Command(python, command.Args...).CombinedOutput(); err != nil {
			t.Fatalf("disk launch cleanup failed: %v: %s", err, output)
		}
	}
	if _, err := os.Stat(remote + "-launch"); !os.IsNotExist(err) {
		t.Fatal("launch staging directory survived cleanup", err)
	}
}

type launchTestSandbox struct {
	profileTestSandbox
	afterStart context.CancelFunc
	stageFails bool
}

func (s *launchTestSandbox) Exec(ctx context.Context, command core.Command) (core.CommandResult, error) {
	if len(command.Args) > 2 && strings.Contains(command.Args[2], "out={}") {
		s.commands = append(s.commands, command)
		return core.CommandResult{Stdout: `{}`}, nil
	}
	if len(command.Args) > 2 && strings.Contains(command.Args[2], "profiling launch target did not enter gate") {
		s.commands = append(s.commands, command)
		return core.CommandResult{Stdout: `{"pid":42,"start_ticks":101,"phase":"waiting"}`}, nil
	}
	if len(command.Args) > 2 && command.Args[2] == "release" {
		s.commands = append(s.commands, command)
		return core.CommandResult{Stdout: `{"status":"released"}`}, ctx.Err()
	}
	if len(command.Args) > 2 && strings.Contains(command.Args[2], "fchown") && s.stageFails {
		s.commands = append(s.commands, command)
		return core.CommandResult{ExitCode: 1}, nil
	}
	result, err := s.profileTestSandbox.Exec(ctx, command)
	if len(command.Args) > 2 && command.Args[2] == "start" && s.afterStart != nil {
		s.afterStart()
	}
	return result, err
}

func TestProfileLaunchOffLeavesOriginalCommandAndSandboxUntouched(t *testing.T) {
	off := false
	for _, options := range []CommandProfilingOptions{
		{}, {Enabled: true, Tools: []CommandProfileTool{}},
		{Enabled: true, Tools: []CommandProfileTool{{Name: "perf", Enabled: &off}}},
	} {
		s := &launchTestSandbox{}
		original := core.Command{Path: "/usr/bin/python3", Args: []string{"-I", "app.py"}, User: "60000:60000", Dir: "/app", Env: map[string]string{"A": "B"}, Stdin: []byte("input"), OutputLimitBytes: 123}
		p, command := prepareCommandProfileLaunch(context.Background(), s, options, "/var/tmp/aries-jiuwen-fixture-profile", t.TempDir(), "r", "t", "embedded", original)
		if p != nil || !reflect.DeepEqual(command, original) || len(s.commands) != 0 {
			t.Fatal("disabled profiling changed native command or touched sandbox")
		}
	}
}

func TestProfileLaunchPreservesCommandAndAttachesBeforeRelease(t *testing.T) {
	for _, incomplete := range []bool{false, true} {
		t.Run(map[bool]string{false: "ready", true: "collector-failed"}[incomplete], func(t *testing.T) {
			s := &launchTestSandbox{}
			if incomplete {
				s.startError = errors.New("collector unavailable")
			}
			original := core.Command{Path: "/venv/bin/python", Args: []string{"-I", "app.py"}, User: "60000:60000", Dir: "/app", Env: map[string]string{"A": "B"}, Stdin: []byte("input"), OutputLimitBytes: 123}
			p, command := prepareCommandProfileLaunch(context.Background(), s, CommandProfilingOptions{Enabled: true}, "/var/tmp/aries-jiuwen-fixture-profile", t.TempDir(), "r", "t", "embedded", original)
			if command.User != original.User || command.Dir != original.Dir || !reflect.DeepEqual(command.Env, original.Env) || !reflect.DeepEqual(command.Stdin, original.Stdin) || command.OutputLimitBytes != original.OutputLimitBytes {
				t.Fatal("launcher changed workload execution semantics")
			}
			if !reflect.DeepEqual(command.Args[len(command.Args)-3:], append([]string{original.Path}, original.Args...)) {
				t.Fatal("launcher changed original argv")
			}
			if err := p.attachBeforeExec(context.Background()); err != nil {
				t.Fatal("observation failure blocked native startup", err)
			}
			if (p.err != nil) != incomplete {
				t.Fatal("collector failure lost from observation status")
			}
			start, release := -1, -1
			for i, cmd := range s.commands {
				if len(cmd.Args) > 2 && cmd.Args[2] == "start" {
					start = i
				}
				if len(cmd.Args) > 2 && cmd.Args[2] == "release" {
					release = i
				}
			}
			if start < 0 || release <= start || !strings.Contains(strings.Join(s.commands[start].Args, " "), "--launch-directory") {
				t.Fatal("target released before collector startup attempt")
			}
			if p.checkRuntimeIdentity(42, "101") != nil || p.checkRuntimeIdentity(43, "101") == nil || p.checkRuntimeIdentity(42, "102") == nil {
				t.Fatal("native ready proof did not preserve launch birth identity")
			}
		})
	}
}

func TestProfileLaunchCancellationAbortsInsteadOfReleasingWorkload(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	s := &launchTestSandbox{afterStart: cancel}
	p, _ := prepareCommandProfileLaunch(ctx, s, CommandProfilingOptions{Enabled: true}, "/var/tmp/aries-jiuwen-fixture-profile", t.TempDir(), "r", "t", "external", core.Command{Path: "python3"})
	if err := p.attachBeforeExec(ctx); !errors.Is(err, context.Canceled) {
		t.Fatal("canceled launch was admitted", err)
	}
	last := s.commands[len(s.commands)-1]
	if last.Args[2] != "release" || last.Args[len(last.Args)-1] != "--abort" {
		t.Fatal("cancel did not request explicit gate abort")
	}
}

func TestProfileLaunchStagingFailureLeavesNativeCommandUsable(t *testing.T) {
	s := &launchTestSandbox{stageFails: true}
	original := core.Command{Path: "python3", Args: []string{"app.py"}}
	p, command := prepareCommandProfileLaunch(context.Background(), s, CommandProfilingOptions{Enabled: true}, "/var/tmp/aries-jiuwen-fixture-profile", t.TempDir(), "r", "t", "embedded", original)
	if p.err == nil || !reflect.DeepEqual(command, original) || p.attachBeforeExec(context.Background()) != nil {
		t.Fatal("collector staging failure changed native startup")
	}
}
