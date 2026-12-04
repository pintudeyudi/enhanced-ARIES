package jiuwenswarm

import (
	"encoding/json"
	"math"
	"reflect"
	"strings"
	"testing"
)

const profileTaskFixture = `python 10/10 1.001000000: PERF_RECORD_FORK(20:20):(10:10)
sh 20/20 1.002000000: PERF_RECORD_COMM exec: sh:20/20
sh 20/20 1.003000000: PERF_RECORD_FORK(20:21):(20:20)
sh 20/21 1.004000000: PERF_RECORD_FORK(30:30):(20:21)
worker 30/30 1.005000000: PERF_RECORD_COMM exec: worker:with:colon:30/30
worker 30/30 1.010000000: PERF_RECORD_EXIT(30:30):(20:21)
sh 20/21 1.011000000: PERF_RECORD_EXIT(20:21):(20:20)
sh 20/20 1.012000000: PERF_RECORD_EXIT(20:20):(10:10)
python 10/10 1.020000000: PERF_RECORD_FORK(40:40):(10:10)
other 40/40 1.030000000: PERF_RECORD_EXIT(40:40):(10:10)
`

func parsedProfileTasks(t *testing.T, text string) profileTaskEvents {
	t.Helper()
	result, err := parseProfileTaskEvents(strings.NewReader(text))
	if err != nil {
		t.Fatal(err)
	}
	result.ExecutionDomain, result.BootID = "sandbox", "test-boot"
	result.ClockHz, result.MonotonicNS = 100, 500_000_000
	result.BoottimeBeforeNS, result.BoottimeAfterNS = 500_000_000, 500_000_000
	return result
}

func profileAnchor() profileProcessAnchor {
	return profileProcessAnchor{ExecutionDomain: "sandbox", BootID: "test-boot", PID: 20, PPID: 10, StartTicks: 100, SpawnRequestedNS: 1_000_000_000, ConnectionMadeNS: 1_002_000_000}
}

func TestProfileTaskEventsKeepNativeParentsThreadsAndLines(t *testing.T) {
	events := parsedProfileTasks(t, profileTaskFixture)
	if len(events.Events) != 10 || len(events.Issues) != 0 || events.Events[4].Comm != "worker:with:colon" || !events.Events[4].Exec {
		t.Fatalf("unexpected native event parsing: %+v", events)
	}
	result := matchProfileProcess(events, profileAnchor())
	if result.Status != "matched" || len(result.Processes) != 2 || len(result.Threads) != 1 || *result.KernelForkNS != 1_001_000_000 || *result.KernelExitNS != 1_012_000_000 {
		t.Fatalf("wrong observed subtree: %+v", result)
	}
	child := result.Processes[1]
	if child.PID != 30 || child.ParentPID != 20 || child.ParentTID != 21 || !reflect.DeepEqual(child.SourceLines, []int{4, 5, 6}) || !reflect.DeepEqual(result.SourceLines, []int{1, 2, 3, 4, 5, 6, 7, 8}) {
		t.Fatalf("wrong native causality or source lines: %+v", result)
	}
	if _, err := json.Marshal(result); err != nil {
		t.Fatal(err)
	}
}

func TestProfileProcessRequiresBirthDomainAndCreationWindow(t *testing.T) {
	for _, name := range []string{"boot", "domain", "parent_missing", "wrong_parent", "birth_missing", "wrong_birth", "birth_overflow", "window_missing", "window_before_fork", "window_after_fork", "clock_missing", "clock_reversed"} {
		t.Run(name, func(t *testing.T) {
			events, anchor := parsedProfileTasks(t, profileTaskFixture), profileAnchor()
			switch name {
			case "boot":
				anchor.BootID = "different"
			case "domain":
				anchor.ExecutionDomain = "ecs"
			case "parent_missing":
				anchor.PPID = 0
			case "wrong_parent":
				anchor.PPID = 11
			case "birth_missing":
				anchor.StartTicks = 0
			case "wrong_birth":
				anchor.StartTicks = 99
			case "birth_overflow":
				anchor.StartTicks = math.MaxInt64
			case "window_missing":
				anchor.SpawnRequestedNS = 0
			case "window_before_fork":
				anchor.SpawnRequestedNS, anchor.ConnectionMadeNS = 900_000_000, 999_000_000
			case "window_after_fork":
				anchor.SpawnRequestedNS = 1_001_000_001
			case "clock_missing":
				events.ClockHz = 0
			case "clock_reversed":
				events.BoottimeAfterNS = events.BoottimeBeforeNS - 1
			}
			result := matchProfileProcess(events, anchor)
			if result.Status != "unknown" || result.KernelForkNS != nil || len(result.Processes) != 0 {
				t.Fatalf("guessed a process without strict identity: %+v", result)
			}
		})
	}
}

func TestProfileProcessBirthCanPrecedePerfForkAcrossTick(t *testing.T) {
	// The real A2 child was born in tick 5533; perf_event_fork ran in tick 5534.
	events := parsedProfileTasks(t, "python 177/177 55.340019251: PERF_RECORD_FORK(218:218):(177:177)\n"+
		"sh 218/218 55.350000000: PERF_RECORD_EXIT(218:218):(177:177)\n")
	events.MonotonicNS = 55_000_000_000
	events.BoottimeBeforeNS, events.BoottimeAfterNS = events.MonotonicNS-4_700, events.MonotonicNS+560
	anchor := profileProcessAnchor{ExecutionDomain: "sandbox", BootID: "test-boot", PID: 218, PPID: 177,
		StartTicks: 5533, SpawnRequestedNS: 55_339_727_691, ConnectionMadeNS: 55_340_362_171}
	result := matchProfileProcess(events, anchor)
	if result.Status != "matched" || result.KernelForkNS == nil || *result.KernelForkNS != 55_340_019_251 {
		t.Fatalf("valid birth before the later perf fork was rejected: %+v", result)
	}
}

func TestProfileProcessCausalBirthIntervalBoundaries(t *testing.T) {
	for _, test := range []struct {
		name                  string
		spawn, fork           int64
		offsetLow, offsetHigh int64
		matched               bool
	}{
		{"birth_end_equals_spawn", 1_010_000_000, 1_011_000_000, 0, 0, false},
		{"birth_overlaps_spawn_one_ns", 1_009_999_999, 1_011_000_000, 0, 0, true},
		{"birth_after_fork", 999_000_000, 999_999_999, 0, 0, false},
		{"birth_start_equals_fork", 999_000_000, 1_000_000_000, 0, 0, true},
		{"offset_low_reaches_birth", 1_010_000_000, 1_011_000_000, -1, 0, true},
		{"offset_high_reaches_birth", 999_000_000, 999_999_999, 0, 1, true},
		{"offset_overflows", math.MaxInt64 - 1, math.MaxInt64, 1, 2, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			events := parsedProfileTasks(t, "")
			events.BoottimeBeforeNS += test.offsetLow
			events.BoottimeAfterNS += test.offsetHigh
			events.Events = []profileTaskEvent{
				{Kind: "FORK", PID: 20, TID: 20, ParentPID: 10, ParentTID: 10, MonotonicNS: test.fork, SourceLine: 1},
				{Kind: "EXIT", PID: 20, TID: 20, ParentPID: 10, ParentTID: 10, MonotonicNS: test.fork, SourceLine: 2},
			}
			anchor := profileAnchor()
			anchor.SpawnRequestedNS, anchor.ConnectionMadeNS = test.spawn, test.fork
			result := matchProfileProcess(events, anchor)
			if test.matched && result.Status != "matched" || !test.matched && (result.Status != "unknown" || result.KernelForkNS != nil) {
				t.Fatalf("causal interval boundary incorrectly matched: %+v", result)
			}
		})
	}
}

func TestProfileProcessUsesBoundedBoottimeCalibration(t *testing.T) {
	events := parsedProfileTasks(t, profileTaskFixture)
	events.BoottimeBeforeNS, events.BoottimeAfterNS = 2_499_999_999, 2_500_000_001
	anchor := profileAnchor()
	anchor.StartTicks = 300
	if result := matchProfileProcess(events, anchor); result.Status != "matched" {
		t.Fatalf("monotonic/boottime offset was not applied: %+v", result)
	}
	anchor.StartTicks = 301
	if result := matchProfileProcess(events, anchor); result.Status != "unknown" {
		t.Fatalf("nearest birth tick was accepted: %+v", result)
	}
}

func TestProfileProcessPIDReuseSelectsOnlyMatchingBirth(t *testing.T) {
	text := "old 10/10 0.901000000: PERF_RECORD_FORK(20:20):(10:10)\nold 20/20 0.950000000: PERF_RECORD_EXIT(20:20):(10:10)\n" + profileTaskFixture
	result := matchProfileProcess(parsedProfileTasks(t, text), profileAnchor())
	if result.Status != "matched" || *result.KernelForkNS != 1_001_000_000 || len(result.Processes) != 2 {
		t.Fatalf("PID reuse confused observed lifetimes: %+v", result)
	}
}

func TestProfileProcessShortLivedChildMayExitBeforeConnectionCallback(t *testing.T) {
	// A zombie can still supply independent /proc birth identity when the
	// asyncio connection callback runs after its kernel exit event.
	text := "python 10/10 1.001000000: PERF_RECORD_FORK(20:20):(10:10)\n" +
		"true 20/20 1.001100000: PERF_RECORD_COMM exec: true:20/20\n" +
		"true 20/20 1.001200000: PERF_RECORD_EXIT(20:20):(10:10)\n"
	result := matchProfileProcess(parsedProfileTasks(t, text), profileAnchor())
	if result.Status != "matched" || len(result.Processes) != 1 || result.KernelExitNS == nil || *result.KernelExitNS != 1_001_200_000 || *result.KernelExitNS >= profileAnchor().ConnectionMadeNS {
		t.Fatalf("valid independent birth was rejected for delayed callback: %+v", result)
	}
}

func TestProfileProcessAmbiguousBirthDoesNotChooseNearest(t *testing.T) {
	text := "python 10/10 1.000500000: PERF_RECORD_FORK(20:20):(10:10)\n" + profileTaskFixture
	result := matchProfileProcess(parsedProfileTasks(t, text), profileAnchor())
	if result.Status != "unknown" || !strings.Contains(result.Reason, "2 observed") || result.KernelForkNS != nil {
		t.Fatalf("ambiguous fork was guessed: %+v", result)
	}
}

func TestProfileProcessRequiresUniqueForkBeforeBirthCheck(t *testing.T) {
	text := "python 10/10 0.999000000: PERF_RECORD_FORK(20:20):(10:10)\n" + profileTaskFixture
	anchor := profileAnchor()
	anchor.SpawnRequestedNS = 990_000_000
	result := matchProfileProcess(parsedProfileTasks(t, text), anchor)
	if result.Status != "unknown" || !strings.Contains(result.Reason, "2 observed") || result.KernelForkNS != nil {
		t.Fatalf("birth tick hid a duplicate PID/parent fork in one creation window: %+v", result)
	}
}

func TestProfileTaskMissingLostAndMalformedRemainPartial(t *testing.T) {
	for _, name := range []string{"missing_exit", "lost", "malformed", "missing_parent_thread"} {
		t.Run(name, func(t *testing.T) {
			text := profileTaskFixture
			switch name {
			case "missing_exit":
				text = strings.ReplaceAll(text, "sh 20/21 1.011000000: PERF_RECORD_EXIT(20:21):(20:20)\n", "")
			case "lost":
				text += "python 10/10 1.050000000: PERF_RECORD_LOST lost 7\n"
			case "malformed":
				text += "python 10/10 1.050000000: PERF_RECORD_FORK unknown-format\n"
			case "missing_parent_thread":
				text = strings.ReplaceAll(text, "sh 20/20 1.003000000: PERF_RECORD_FORK(20:21):(20:20)\n", "")
			}
			result := matchProfileProcess(parsedProfileTasks(t, text), profileAnchor())
			if result.Status != "partial" || len(result.Issues) == 0 {
				t.Fatalf("missing/lost/malformed evidence was hidden: %+v", result)
			}
			if name == "missing_parent_thread" && len(result.Processes) != 1 {
				t.Fatalf("parent PID fallback invented a descendant: %+v", result)
			}
		})
	}
}

func TestProfileTaskInitialCommDoesNotInventFork(t *testing.T) {
	events := parsedProfileTasks(t, "python3 0/0 0.000000000: PERF_RECORD_COMM: python3:20/20\npython 20/20 1.002000000: PERF_RECORD_COMM exec: python:20/20\n")
	result := matchProfileProcess(events, profileAnchor())
	if len(events.Events) != 2 || result.Status != "unknown" || result.KernelForkNS != nil {
		t.Fatalf("COMM was treated as a fork: %+v", result)
	}
}

func TestProfileTaskInvalidNumbersAndFormatStayExplicit(t *testing.T) {
	text := "python 1/1 9999999999999999999999.1: PERF_RECORD_FORK(2:2):(1:1)\n" +
		"python 1/1 1.0000000000: PERF_RECORD_FORK(2:2):(1:1)\n" +
		"python 1/1 1.000000000: PERF_RECORD_FORK(2:2):(0:0)\n"
	events := parsedProfileTasks(t, text)
	if len(events.Events) != 0 || len(events.Issues) != 3 {
		t.Fatalf("invalid task records were accepted: %+v", events)
	}
}
