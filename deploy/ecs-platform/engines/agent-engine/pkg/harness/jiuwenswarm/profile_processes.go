package jiuwenswarm

import (
	"bufio"
	"fmt"
	"io"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

type profileTaskEvent struct {
	Kind        string `json:"kind"`
	PID         int    `json:"pid"`
	TID         int    `json:"tid"`
	ParentPID   int    `json:"parent_pid,omitempty"`
	ParentTID   int    `json:"parent_tid,omitempty"`
	MonotonicNS int64  `json:"monotonic_ns"`
	SourceLine  int    `json:"source_line"`
	Comm        string `json:"comm,omitempty"`
	Exec        bool   `json:"exec,omitempty"`
}

type profileTaskEvents struct {
	ExecutionDomain  string             `json:"execution_domain"`
	BootID           string             `json:"boot_id"`
	ClockHz          int64              `json:"clock_hz"`
	MonotonicNS      int64              `json:"monotonic_ns"`
	BoottimeBeforeNS int64              `json:"boottime_before_ns"`
	BoottimeAfterNS  int64              `json:"boottime_after_ns"`
	Events           []profileTaskEvent `json:"events"`
	Issues           []string           `json:"issues,omitempty"`
	Lost             bool               `json:"lost"`
}

type profileProcessAnchor struct {
	ExecutionDomain  string
	BootID           string
	PID              int
	PPID             int
	StartTicks       int64
	SpawnRequestedNS int64
	ConnectionMadeNS int64
}

type profileTaskLifetime struct {
	PID          int                `json:"pid"`
	TID          int                `json:"tid"`
	ParentPID    int                `json:"parent_pid"`
	ParentTID    int                `json:"parent_tid"`
	KernelForkNS int64              `json:"kernel_fork_ns"`
	KernelExitNS *int64             `json:"kernel_exit_ns,omitempty"`
	SourceLines  []int              `json:"source_lines"`
	CommEvents   []profileTaskEvent `json:"comm_events,omitempty"`
}

type profileProcessMatch struct {
	Status       string                `json:"status"`
	Reason       string                `json:"reason"`
	KernelForkNS *int64                `json:"kernel_fork_ns,omitempty"`
	KernelExitNS *int64                `json:"kernel_exit_ns,omitempty"`
	Processes    []profileTaskLifetime `json:"processes"`
	Threads      []profileTaskLifetime `json:"threads"`
	SourceLines  []int                 `json:"source_lines"`
	Issues       []string              `json:"issues,omitempty"`
}

var (
	profileTaskPrefix = regexp.MustCompile(`(\d+)\.(\d{1,9}):\s+PERF_RECORD_(FORK|EXIT|COMM|LOST(?:_SAMPLES)?)(.*)$`)
	profileTaskPair   = regexp.MustCompile(`^\((\d+):(\d+)\):\((\d+):(\d+)\)\s*$`)
	profileTaskComm   = regexp.MustCompile(`^( exec)?: (.*):(\d+)/(\d+)\s*$`)
)

// The parser accepts the retained perf script --ns --show-task-events format.
// COMM is a kernel comm, never an executable path or a complete command line.
func parseProfileTaskEvents(reader io.Reader) (profileTaskEvents, error) {
	var result profileTaskEvents
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	line := 0
	for scanner.Scan() {
		line++
		text := scanner.Text()
		if !strings.Contains(text, "PERF_RECORD_") {
			continue
		}
		if !strings.Contains(text, "PERF_RECORD_FORK") && !strings.Contains(text, "PERF_RECORD_EXIT") &&
			!strings.Contains(text, "PERF_RECORD_COMM") && !strings.Contains(text, "PERF_RECORD_LOST") {
			continue
		}
		parts := profileTaskPrefix.FindStringSubmatch(text)
		if parts == nil {
			result.Issues = append(result.Issues, fmt.Sprintf("unrecognized task event at line %d", line))
			continue
		}
		seconds, err := strconv.ParseInt(parts[1], 10, 64)
		fraction, fractionErr := strconv.ParseInt(parts[2]+strings.Repeat("0", 9-len(parts[2])), 10, 64)
		if err != nil || fractionErr != nil || seconds > (math.MaxInt64-fraction)/1_000_000_000 {
			result.Issues = append(result.Issues, fmt.Sprintf("invalid task timestamp at line %d", line))
			continue
		}
		event := profileTaskEvent{Kind: parts[3], MonotonicNS: seconds*1_000_000_000 + fraction, SourceLine: line}
		if strings.HasPrefix(event.Kind, "LOST") {
			result.Lost = true
			result.Events = append(result.Events, event)
			continue
		}
		var values []string
		if event.Kind == "COMM" {
			comm := profileTaskComm.FindStringSubmatch(parts[4])
			if comm != nil {
				event.Exec, event.Comm = comm[1] != "", comm[2]
				values = comm[3:5]
			}
		} else if pair := profileTaskPair.FindStringSubmatch(parts[4]); pair != nil {
			values = pair[1:5]
		}
		valid := len(values) >= 2
		ids := []*int{&event.PID, &event.TID, &event.ParentPID, &event.ParentTID}
		for index, value := range values {
			parsed, parseErr := strconv.Atoi(value)
			if parseErr != nil {
				valid = false
				break
			}
			*ids[index] = parsed
		}
		if !valid || event.PID <= 0 || event.TID <= 0 || (event.Kind != "COMM" && event.MonotonicNS == 0) ||
			(event.Kind == "FORK" && (event.ParentPID <= 0 || event.ParentTID <= 0)) {
			result.Issues = append(result.Issues, fmt.Sprintf("invalid task payload at line %d", line))
			continue
		}
		result.Events = append(result.Events, event)
	}
	if err := scanner.Err(); err != nil {
		return result, fmt.Errorf("read perf task events: %w", err)
	}
	return result, nil
}

// Match only an independent native PID birth plus its creation window. A
// timestamp-nearest process, a COMM string, or a PID alone cannot anchor a cmd.
func matchProfileProcess(events profileTaskEvents, anchor profileProcessAnchor) profileProcessMatch {
	result := profileProcessMatch{Status: "unknown", Processes: []profileTaskLifetime{}, Threads: []profileTaskLifetime{}}
	if anchor.ExecutionDomain == "" || anchor.ExecutionDomain != events.ExecutionDomain || anchor.BootID == "" || anchor.BootID != events.BootID {
		result.Reason = "execution domain or boot identity is absent or differs"
		return result
	}
	if anchor.PID <= 0 || anchor.PPID <= 0 || anchor.StartTicks <= 0 || anchor.SpawnRequestedNS <= 0 || anchor.ConnectionMadeNS < anchor.SpawnRequestedNS {
		result.Reason = "native PID/parent birth or creation window is unavailable"
		return result
	}
	if events.ClockHz <= 0 || events.ClockHz > 1_000_000_000 || events.MonotonicNS <= 0 || events.BoottimeBeforeNS <= 0 || events.BoottimeAfterNS < events.BoottimeBeforeNS {
		result.Reason = "clock tick rate or boottime/monotonic calibration is unavailable"
		return result
	}
	birthLow, ok := profileTickBoundary(anchor.StartTicks, events.ClockHz)
	birthHigh, highOK := profileTickBoundary(anchor.StartTicks+1, events.ClockHz)
	if !ok || !highOK {
		result.Reason = "native birth tick interval overflows"
		return result
	}
	offsetLow := events.BoottimeBeforeNS - events.MonotonicNS
	offsetHigh := events.BoottimeAfterNS - events.MonotonicNS
	lifetimes, unmatchedExits, lifecycleIssues := profileTaskLifetimes(events.Events)
	candidates := []int{}
	for index, lifetime := range lifetimes {
		if lifetime.PID != anchor.PID || lifetime.TID != anchor.PID || lifetime.ParentPID != anchor.PPID || lifetime.PID == lifetime.ParentPID ||
			lifetime.KernelForkNS < anchor.SpawnRequestedNS || lifetime.KernelForkNS > anchor.ConnectionMadeNS {
			continue
		}
		candidates = append(candidates, index)
	}
	if len(candidates) != 1 {
		result.Reason = fmt.Sprintf("native PID/parent/window matches %d observed process forks", len(candidates))
		result.Issues = append(result.Issues, events.Issues...)
		if events.Lost {
			result.Issues = append(result.Issues, "perf reports lost events")
		}
		return result
	}
	root := candidates[0]
	// Linux records start_boottime before perf_event_fork. Its quantized birth
	// must intersect the causal spawn-to-FORK interval, not the later FORK point.
	low, lowOK := profileAddNS(anchor.SpawnRequestedNS, offsetLow)
	high, highOK := profileAddNS(lifetimes[root].KernelForkNS, offsetHigh)
	if !lowOK || !highOK || high < birthLow || low >= birthHigh {
		result.Reason = "native birth tick does not intersect the calibrated spawn-to-fork interval"
		result.Issues = append(result.Issues, events.Issues...)
		if events.Lost {
			result.Issues = append(result.Issues, "perf reports lost events")
		}
		return result
	}
	result.KernelForkNS = &lifetimes[root].KernelForkNS
	result.KernelExitNS = lifetimes[root].KernelExitNS
	result.Status, result.Reason = "matched", "unique native PID/parent/window anchor with causal birth interval; descendants follow observed fork parents only"
	result.Issues = append(result.Issues, events.Issues...)
	result.Issues = append(result.Issues, lifecycleIssues...)
	if events.Lost {
		result.Issues = append(result.Issues, "perf reports lost events")
	}
	parents := make([][]int, len(lifetimes))
	byTask := map[[2]int][]int{}
	for index, lifetime := range lifetimes {
		key := [2]int{lifetime.PID, lifetime.TID}
		byTask[key] = append(byTask[key], index)
	}
	for childIndex, child := range lifetimes {
		for _, parentIndex := range byTask[[2]int{child.ParentPID, child.ParentTID}] {
			if parentIndex != childIndex && profileLifetimeContains(lifetimes[parentIndex], child.KernelForkNS) {
				parents[childIndex] = append(parents[childIndex], parentIndex)
			}
		}
	}
	selected := map[int]bool{root: true}
	for changed := true; changed; {
		changed = false
		for child, choices := range parents {
			if !selected[child] && len(choices) == 1 && selected[choices[0]] {
				selected[child] = true
				changed = true
			}
		}
	}
	pids := map[int]bool{}
	for index := range selected {
		pids[lifetimes[index].PID] = true
	}
	for index, lifetime := range lifetimes {
		if !selected[index] {
			if pids[lifetime.ParentPID] && len(parents[index]) != 1 {
				result.Issues = append(result.Issues, fmt.Sprintf("missing or ambiguous parent lifetime at line %d", lifetime.SourceLines[0]))
			}
			continue
		}
		if lifetime.KernelExitNS == nil {
			result.Issues = append(result.Issues, fmt.Sprintf("exit is unobserved for pid/tid %d/%d at line %d", lifetime.PID, lifetime.TID, lifetime.SourceLines[0]))
		}
		if lifetime.PID == lifetime.TID {
			result.Processes = append(result.Processes, lifetime)
		} else {
			result.Threads = append(result.Threads, lifetime)
		}
		result.SourceLines = append(result.SourceLines, lifetime.SourceLines...)
	}
	for _, event := range unmatchedExits {
		if pids[event.PID] {
			result.Issues = append(result.Issues, fmt.Sprintf("exit has no unique observed fork at line %d", event.SourceLine))
		}
	}
	sort.Ints(result.SourceLines)
	if len(result.Issues) != 0 {
		result.Status = "partial"
	}
	return result
}

func profileLifetimeContains(lifetime profileTaskLifetime, timestamp int64) bool {
	return lifetime.KernelForkNS <= timestamp && (lifetime.KernelExitNS == nil || timestamp <= *lifetime.KernelExitNS)
}

func profileTaskLifetimes(input []profileTaskEvent) ([]profileTaskLifetime, []profileTaskEvent, []string) {
	events := append([]profileTaskEvent(nil), input...)
	sort.SliceStable(events, func(i, j int) bool { return events[i].MonotonicNS < events[j].MonotonicNS })
	var lifetimes []profileTaskLifetime
	var unmatchedExits []profileTaskEvent
	var issues []string
	active := map[[2]int][]int{}
	for _, event := range events {
		key := [2]int{event.PID, event.TID}
		switch event.Kind {
		case "FORK":
			if len(active[key]) != 0 {
				issues = append(issues, fmt.Sprintf("overlapping observed pid/tid lifetimes at line %d", event.SourceLine))
			}
			active[key] = append(active[key], len(lifetimes))
			lifetimes = append(lifetimes, profileTaskLifetime{PID: event.PID, TID: event.TID, ParentPID: event.ParentPID, ParentTID: event.ParentTID, KernelForkNS: event.MonotonicNS, SourceLines: []int{event.SourceLine}})
		case "EXIT":
			if len(active[key]) != 1 {
				unmatchedExits = append(unmatchedExits, event)
				continue
			}
			lifetime := &lifetimes[active[key][0]]
			timestamp := event.MonotonicNS
			lifetime.KernelExitNS = &timestamp
			lifetime.SourceLines = append(lifetime.SourceLines, event.SourceLine)
			delete(active, key)
		case "COMM":
			if len(active[key]) == 1 {
				lifetime := &lifetimes[active[key][0]]
				lifetime.CommEvents = append(lifetime.CommEvents, event)
				lifetime.SourceLines = append(lifetime.SourceLines, event.SourceLine)
			}
		}
	}
	return lifetimes, unmatchedExits, issues
}

// ceil(ticks * 1e9 / hz), without multiplying the full uptime by 1e9.
func profileTickBoundary(ticks, hz int64) (int64, bool) {
	if ticks < 0 || hz <= 0 || ticks/hz > math.MaxInt64/1_000_000_000 {
		return 0, false
	}
	seconds, remainder := ticks/hz, ticks%hz
	fraction := (remainder*1_000_000_000 + hz - 1) / hz
	return profileAddNS(seconds*1_000_000_000, fraction)
}

func profileAddNS(value, offset int64) (int64, bool) {
	if (offset > 0 && value > math.MaxInt64-offset) || (offset < 0 && value < math.MinInt64-offset) {
		return 0, false
	}
	return value + offset, true
}
