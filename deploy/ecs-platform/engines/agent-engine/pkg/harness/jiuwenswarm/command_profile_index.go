package jiuwenswarm

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/hyscale-lab/aries/pkg/harness/internal/privatefiles"
)

type profileCommandEvent struct {
	Schema        int               `json:"schema_version"`
	Source        string            `json:"source"`
	Sequence      uint64            `json:"sequence"`
	Clock         string            `json:"clock_domain"`
	MonotonicNS   int64             `json:"monotonic_ns"`
	Event         string            `json:"event"`
	ProcessID     string            `json:"process_id"`
	PID           *int              `json:"pid"`
	Identity      map[string]string `json:"identity"`
	SpawnKind     string            `json:"spawn_kind,omitempty"`
	Command       *string           `json:"command,omitempty"`
	Argv          []string          `json:"argv,omitempty"`
	CommandStatus string            `json:"command_status,omitempty"`
	CWD           *string           `json:"cwd,omitempty"`
	CWDSource     string            `json:"cwd_source,omitempty"`
	CWDStatus     string            `json:"cwd_status,omitempty"`
	StartTicks    *int64            `json:"pid_starttime_ticks,omitempty"`
	PPID          *int              `json:"ppid,omitempty"`
	BootID        string            `json:"boot_id,omitempty"`
	BirthStatus   string            `json:"pid_birth_identity_status,omitempty"`
	BirthCapture  json.RawMessage   `json:"pid_birth_capture,omitempty"`
	BirthCallback json.RawMessage   `json:"pid_birth_callback,omitempty"`
	ReturnCode    *int              `json:"returncode,omitempty"`
	ErrorType     *string           `json:"error_type,omitempty"`
}

type profileCommandEntry struct {
	Ordinal         int               `json:"ordinal"`
	ProcessID       string            `json:"process_id"`
	Identity        map[string]string `json:"identity"`
	CommandStatus   string            `json:"command_status"`
	LifecycleStatus string            `json:"lifecycle_status"`
	// Original records preserve command syntax, clock and observation boundaries.
	Spawn        profileCommandEvent  `json:"spawn"`
	Connected    *profileCommandEvent `json:"connected,omitempty"`
	Exit         *profileCommandEvent `json:"exit,omitempty"`
	SpawnFailure *profileCommandEvent `json:"spawn_failure,omitempty"`
	SourceLines  []uint64             `json:"source_lines"`
	Perf         profileProcessMatch  `json:"perf_selection"`
}

type profileCommandIndex struct {
	Schema         int                    `json:"schema_version"`
	Kind           string                 `json:"kind"`
	Status         string                 `json:"status"`
	Binding        map[string]string      `json:"binding"`
	TargetRole     string                 `json:"target_role"`
	Sources        []profileArtifact      `json:"sources"`
	ProfileFiles   []profileArtifact      `json:"profile_files"`
	Commands       []*profileCommandEntry `json:"commands"`
	Issues         []string               `json:"issues"`
	Coverage       map[string]uint64      `json:"coverage"`
	Clock          json.RawMessage        `json:"process_clock,omitempty"`
	PerfScript     string                 `json:"perf_script,omitempty"`
	PerfLossStatus string                 `json:"perf_loss_status,omitempty"`
}

type profileCommandCapture struct {
	Binding          map[string]string `json:"binding"`
	Role             string            `json:"target_role"`
	BootID           string            `json:"boot_id"`
	ClockHz          int64             `json:"clock_ticks_per_second"`
	MonotonicNS      int64             `json:"monotonic_ns"`
	BoottimeBeforeNS int64             `json:"boottime_before_ns"`
	BoottimeAfterNS  int64             `json:"boottime_after_ns"`
	Tools            []struct {
		Name         string `json:"name"`
		Mode         string `json:"mode"`
		ClockID      string `json:"clockid"`
		Directory    string `json:"directory"`
		DecodeStatus string `json:"decode_status"`
		LossStatus   string `json:"loss_status"`
	} `json:"tools"`
}

// The command directory is a navigation artifact. It never replaces raw evidence
// or computes trace/metric totals, and unknown process ancestry remains unknown.
func (p *commandProfileCollection) writeCommandIndex() (paths []string, result error) {
	outputDir, ledgerDir, manifestPath := p.outputDir, "..", "export-manifest.json"
	if p.stopAttempts > 1 {
		outputDir = filepath.Join(p.outputDir, fmt.Sprintf("stop-attempt-%d", p.stopAttempts))
		ledgerDir = "../.."
		manifestPath = fmt.Sprintf("../export-manifest-%d.json", p.stopAttempts)
	}
	index := profileCommandIndex{Schema: 1, Kind: "jiuwen_command_profile_navigation", Status: "partial",
		Commands: []*profileCommandEntry{}, Coverage: map[string]uint64{}, Issues: []string{}}
	read := func(name string, value any) error {
		data, err := os.ReadFile(filepath.Join(outputDir, name))
		if err != nil {
			return err
		}
		digest := sha256.Sum256(data)
		index.Sources = append(index.Sources, profileArtifact{Path: filepath.ToSlash(name), Bytes: int64(len(data)), SHA256: hex.EncodeToString(digest[:]), Status: "read"})
		return json.Unmarshal(data, value)
	}
	var capture profileCommandCapture
	if err := read("profile-index.json", &capture); err != nil {
		return nil, fmt.Errorf("command navigation capture index: %w", err)
	}
	index.Binding, index.TargetRole = capture.Binding, capture.Role
	var manifest struct {
		Files []profileArtifact `json:"files"`
	}
	if err := read(manifestPath, &manifest); err != nil {
		return nil, err
	}
	index.ProfileFiles = manifest.Files
	var ledger struct {
		Schema   int               `json:"schema_version"`
		Source   string            `json:"source"`
		Binding  map[string]string `json:"binding"`
		Clock    json.RawMessage   `json:"clock"`
		SHA      string            `json:"ledger_sha256"`
		Bytes    uint64            `json:"written_bytes"`
		Closed   bool              `json:"observer_closed"`
		Pending  uint64            `json:"pending_processes"`
		Counters map[string]uint64 `json:"counters"`
	}
	indexErr := read(filepath.Join(ledgerDir, "jiuwen-process-index.json"), &ledger)
	ledgerValid := false
	if os.IsNotExist(indexErr) && capture.Binding["execution_domain"] == "ecs" && capture.Role == "harness" {
		index.Status = "runtime_context_only"
		index.Issues = append(index.Issues, "This ECS Harness capture has no local command ledger; A Tool commands belong to the Sandbox Worker capture.")
	} else if indexErr != nil {
		index.Issues = append(index.Issues, "Native command ledger index unavailable: no command count or mapping inferred.")
		result = errors.Join(result, indexErr)
	} else {
		index.Clock = ledger.Clock
		if ledger.Schema != 1 || ledger.Source != "jiuwen_native_process" || ledger.Binding["run_id"] != capture.Binding["run_id"] || ledger.Binding["task_id"] != capture.Binding["task_id"] {
			result = errors.New("command ledger belongs to another source or attempt")
		} else {
			file, err := os.Open(filepath.Join(outputDir, ledgerDir, "jiuwen-process-events.jsonl"))
			if err != nil {
				result = err
			} else {
				hash := sha256.New()
				count := &profileByteCounter{}
				decoder := json.NewDecoder(io.TeeReader(file, io.MultiWriter(hash, count)))
				index.Commands, err = readProfileCommands(decoder, ledger.Binding)
				closeErr := file.Close()
				result = errors.Join(err, closeErr)
				actualSHA := hex.EncodeToString(hash.Sum(nil))
				index.Sources = append(index.Sources, profileArtifact{Path: filepath.ToSlash(filepath.Join(ledgerDir, "jiuwen-process-events.jsonl")), Bytes: count.n, SHA256: actualSHA, Status: "read"})
				if ledger.SHA != actualSHA || ledger.Bytes != uint64(count.n) {
					result = errors.Join(result, errors.New("command ledger SHA or size differs from producer receipt"))
				}
			}
		}
		for _, key := range []string{"spawn_attempted", "started", "exited", "events_attempted", "events_written", "dropped", "write_failed", "index_write_failed", "late_events", "identity_failed"} {
			value, ok := ledger.Counters[key]
			if !ok {
				result = errors.Join(result, fmt.Errorf("command producer counter missing: %s", key))
			}
			index.Coverage[key] = value
		}
		if !ledger.Closed || ledger.Pending != 0 || ledger.Counters["dropped"] != 0 || ledger.Counters["write_failed"] != 0 || ledger.Counters["index_write_failed"] != 0 || ledger.Counters["late_events"] != 0 || ledger.Counters["events_attempted"] != ledger.Counters["events_written"] || uint64(len(index.Commands)) != ledger.Counters["spawn_attempted"] {
			result = errors.Join(result, errors.New("command producer did not seal a complete command ledger"))
		}
		var observedStarted, observedExited, observedEvents uint64
		for _, command := range index.Commands {
			observedEvents += uint64(len(command.SourceLines))
			if command.Connected != nil {
				observedStarted++
			}
			if command.Exit != nil {
				observedExited++
			}
		}
		if observedStarted != ledger.Counters["started"] || observedExited != ledger.Counters["exited"] || observedEvents != ledger.Counters["events_written"] {
			result = errors.Join(result, errors.New("command lifecycle counts differ from producer receipt"))
		}
		if result == nil {
			index.Status = "complete"
			ledgerValid = true
		}
		if result != nil {
			index.Issues = append(index.Issues, result.Error())
		}
	}

	// Read the native task-event stream once. Full raw files remain unchanged.
	var tasks profileTaskEvents
	perfAvailable := false
	for _, tool := range capture.Tools {
		if tool.Name != "perf" || tool.Mode != "record" {
			continue
		}
		index.PerfLossStatus = tool.LossStatus
		name := filepath.Join(filepath.Base(tool.Directory), "perf.script")
		for _, item := range manifest.Files {
			if item.Path != filepath.ToSlash(name) || item.Status != "exported" {
				continue
			}
			file, err := os.Open(filepath.Join(outputDir, name))
			if err != nil {
				result = errors.Join(result, err)
				continue
			}
			hash, count := sha256.New(), &profileByteCounter{}
			tasks, err = parseProfileTaskEvents(io.TeeReader(file, io.MultiWriter(hash, count)))
			if item.Bytes != count.n || item.SHA256 != hex.EncodeToString(hash.Sum(nil)) {
				err = errors.Join(err, errors.New("perf task stream differs from export receipt"))
			}
			result = errors.Join(result, err, file.Close())
			index.PerfScript = filepath.ToSlash(name)
			perfAvailable = err == nil && (tool.ClockID == "monotonic" || tool.ClockID == "mono")
			if tool.DecodeStatus != "completed" {
				tasks.Issues = append(tasks.Issues, "native perf decoding incomplete")
			}
		}
	}
	tasks.ExecutionDomain, tasks.BootID = capture.Binding["execution_domain"], capture.BootID
	tasks.ClockHz, tasks.MonotonicNS, tasks.BoottimeBeforeNS, tasks.BoottimeAfterNS = capture.ClockHz, capture.MonotonicNS, capture.BoottimeBeforeNS, capture.BoottimeAfterNS
	for _, command := range index.Commands {
		index.Coverage["commands_indexed"]++
		if command.CommandStatus == "recorded" {
			index.Coverage["commands_with_text"]++
		} else {
			index.Status = "partial"
		}
		if command.Identity["tool_call_id"] != "" && command.Identity["identity_status"] == "known" {
			index.Coverage["commands_with_tool_call"]++
		} else {
			index.Status = "partial"
		}
		if command.LifecycleStatus == "incomplete" {
			index.Status = "partial"
		}
		command.Perf = profileProcessMatch{Status: "unknown", Reason: "No exported monotonic perf record task stream was selected."}
		if !ledgerValid {
			command.Perf.Reason = "Command ledger integrity or producer completeness unconfirmed."
		}
		if ledgerValid && perfAvailable && command.Connected != nil {
			connected := command.Connected
			if connected.PID != nil && connected.PPID != nil && connected.StartTicks != nil && connected.BirthStatus == "known" {
				command.Perf = matchProfileProcess(tasks, profileProcessAnchor{ExecutionDomain: capture.Binding["execution_domain"], BootID: connected.BootID, PID: *connected.PID, PPID: *connected.PPID, StartTicks: *connected.StartTicks, SpawnRequestedNS: command.Spawn.MonotonicNS, ConnectionMadeNS: connected.MonotonicNS})
			} else {
				command.Perf.Reason = "Native child birth identity unavailable; PID alone cannot establish a kernel lifetime."
			}
		}
		index.Coverage["perf_"+command.Perf.Status]++
	}
	if result != nil {
		index.Status = "partial"
	}
	data, err := json.MarshalIndent(index, "", "  ")
	if err != nil {
		return nil, errors.Join(result, err)
	}
	for name, body := range map[string][]byte{"command-index.json": append(data, '\n'), "COMMANDS.md": []byte(profileCommandsMarkdown(index))} {
		path := filepath.Join(outputDir, name)
		if err := privatefiles.WriteArtifact(path, body); err != nil {
			result = errors.Join(result, err)
		} else {
			paths = append(paths, path)
		}
	}
	if result == nil {
		relative, err := filepath.Rel(p.outputDir, filepath.Join(outputDir, "command-index.json"))
		name := "command-navigation.json"
		if p.stopAttempts > 1 {
			name = fmt.Sprintf("command-navigation-%d.json", p.stopAttempts)
		}
		if err == nil {
			err = p.write(name, map[string]any{"schema_version": 1, "index": filepath.ToSlash(relative), "stop_attempt": p.stopAttempts, "status": index.Status})
		}
		result = errors.Join(result, err)
	}
	sort.Strings(paths)
	return paths, result
}

type profileByteCounter struct{ n int64 }

func (c *profileByteCounter) Write(p []byte) (int, error) { c.n += int64(len(p)); return len(p), nil }

func readProfileCommands(decoder *json.Decoder, binding map[string]string) ([]*profileCommandEntry, error) {
	commands := []*profileCommandEntry{}
	byID := map[string]*profileCommandEntry{}
	var sequence uint64
	for {
		var event profileCommandEvent
		if err := decoder.Decode(&event); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			return commands, err
		}
		sequence++
		if event.Schema != 1 || event.Source != "jiuwen_native_process" || event.Sequence != sequence || event.ProcessID == "" || event.Identity["run_id"] != binding["run_id"] || event.Identity["task_id"] != binding["task_id"] {
			return commands, errors.New("command event source, sequence or identity mismatch")
		}
		command := byID[event.ProcessID]
		if event.Event == "spawn_requested" {
			if command != nil {
				return commands, errors.New("duplicate command process identity")
			}
			command = &profileCommandEntry{Ordinal: len(commands) + 1, ProcessID: event.ProcessID, Identity: event.Identity, Spawn: event, CommandStatus: "unavailable", LifecycleStatus: "incomplete"}
			if event.CommandStatus == "recorded" && (event.SpawnKind == "shell" && event.Command != nil || event.SpawnKind == "exec" && len(event.Argv) != 0) {
				command.CommandStatus = "recorded"
			}
			commands, byID[event.ProcessID] = append(commands, command), command
		}
		if command == nil {
			return commands, errors.New("command event without its spawn record")
		}
		if event.Clock != command.Spawn.Clock || event.MonotonicNS < command.Spawn.MonotonicNS {
			return commands, errors.New("command event clock changed or precedes creation")
		}
		for key, value := range command.Identity {
			if event.Identity[key] != value {
				return commands, errors.New("command identity changed across its lifecycle")
			}
		}
		command.SourceLines = append(command.SourceLines, sequence)
		switch event.Event {
		case "connection_made":
			if command.Connected != nil || event.PID == nil || *event.PID <= 0 {
				return commands, errors.New("invalid command connection identity")
			}
			command.Connected = &event
		case "child_exit":
			if command.Exit != nil || command.Connected == nil || event.PID == nil || *event.PID != *command.Connected.PID || event.ReturnCode == nil {
				return commands, errors.New("invalid command exit identity")
			}
			command.Exit, command.LifecycleStatus = &event, "completed"
		case "spawn_failed":
			if command.SpawnFailure != nil || event.ErrorType == nil {
				return commands, errors.New("invalid command spawn failure")
			}
			command.SpawnFailure, command.LifecycleStatus = &event, "spawn_failed"
		case "spawn_requested", "spawn_return", "stdout_first", "stderr_first", "stdout_closed", "stderr_closed":
		default:
			return commands, errors.New("unknown native command event")
		}
	}
	return commands, nil
}

func profileCommandsMarkdown(index profileCommandIndex) string {
	var out bytes.Buffer
	fmt.Fprintf(&out, "# 命令与 Profiling 原件目录\n\n执行域：%s；角色：%s；命令账本状态：%s。\n\n", index.Binding["execution_domain"], index.TargetRole, index.Status)
	out.WriteString("从下表找到命令，再查看完整命令和 JSON 中的 `perf_selection`。该字段只提供同域内已证实的内核进程生命期与原件位置，不计算热点、CPU 用量或火焰图。系统级资源文件属于整体背景，不能直接归给某条命令。短命令可能没有 CPU 采样点。\n\n")
	fmt.Fprintf(&out, "采样丢失状态：`%s`。进程关联成功不表示全树、全部采样或零丢失。\n\n", index.PerfLossStatus)
	for _, issue := range index.Issues {
		fmt.Fprintf(&out, "- %s\n", issue)
	}
	if len(index.Issues) > 0 {
		out.WriteString("\n")
	}
	out.WriteString("| 序号 | ToolCall | PID | 命令记录 | 进程终态 | perf 进程关联 |\n|---|---|---:|---|---|---|\n")
	for _, command := range index.Commands {
		pid := "未知"
		if command.Connected != nil && command.Connected.PID != nil {
			pid = fmt.Sprint(*command.Connected.PID)
		}
		fmt.Fprintf(&out, "| [%d](#cmd-%04d) | `%s` | %s | %s | %s | %s |\n", command.Ordinal, command.Ordinal, command.Identity["tool_call_id"], pid, command.CommandStatus, command.LifecycleStatus, command.Perf.Status)
	}
	for _, command := range index.Commands {
		fmt.Fprintf(&out, "\n<a id=\"cmd-%04d\"></a>\n\n## 命令 %d\n\nToolCall：`%s`；进程记录：`%s`。\n\n", command.Ordinal, command.Ordinal, command.Identity["tool_call_id"], command.ProcessID)
		text := "完整命令未采集，不能用进程名还原。"
		if command.Spawn.Command != nil {
			text = *command.Spawn.Command
		} else if len(command.Spawn.Argv) > 0 {
			raw, _ := json.MarshalIndent(command.Spawn.Argv, "", "  ")
			text = string(raw)
		}
		fence := "```"
		for strings.Contains(text, fence) {
			fence += "`"
		}
		fmt.Fprintf(&out, "%stext\n%s\n%s\n\n", fence, text, fence)
		cwd := command.Spawn.CWD
		if command.Connected != nil && command.Connected.CWD != nil {
			cwd = command.Connected.CWD
		}
		if cwd != nil {
			fmt.Fprintf(&out, "工作目录：`%s`。\n\n", *cwd)
		}
		fmt.Fprintf(&out, "请求创建单调时钟：`%d ns`。", command.Spawn.MonotonicNS)
		if command.Connected != nil {
			fmt.Fprintf(&out, "进程连接回调：`%d ns`。", command.Connected.MonotonicNS)
		}
		if command.Exit != nil {
			fmt.Fprintf(&out, "退出回调：`%d ns`；返回码：`%d`。", command.Exit.MonotonicNS, *command.Exit.ReturnCode)
		}
		fmt.Fprintf(&out, "\n\nperf 关联：**%s**；%s\n\n", command.Perf.Status, command.Perf.Reason)
		if index.PerfScript != "" {
			fmt.Fprintf(&out, "[原始 perf.script](%s)，筛选进程与内核时间边界见 [command-index.json](command-index.json) 的第 %d 条命令。\n", index.PerfScript, command.Ordinal)
		}
	}
	return out.String()
}
