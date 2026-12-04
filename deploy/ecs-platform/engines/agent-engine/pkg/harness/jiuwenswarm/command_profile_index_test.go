package jiuwenswarm

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/hyscale-lab/aries/pkg/harness"
	"github.com/hyscale-lab/aries/pkg/performance"
)

func TestCommandProfilingProcessLedgerDoesNotRequireOTelSpans(t *testing.T) {
	s := &testSandbox{stopCalls: 1}
	e := testEmbedded(t, s, &testNative{})
	e.isolated, e.processObservationSupported = true, true
	e.options.ObservationLevel = performance.ObservationL0
	e.options.CommandProfiling.Enabled = true
	e.sandbox, e.runtimeDir = s, "/run/aries-jiuwen-fixture"
	e.artifactDir, e.credentials = t.TempDir(), harness.NewCredentials("profiling fixture")
	paths, err := e.collectNativeSpans(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(paths) != 3 || s.inventoryCalls != 0 || s.downloadCalls != 2 {
		t.Fatalf("command ledger not independently exported: paths=%v inventory=%d downloads=%d", paths, s.inventoryCalls, s.downloadCalls)
	}
	raw, err := os.ReadFile(filepath.Join(e.artifactDir, "native-spans-index.json"))
	if err != nil {
		t.Fatal(err)
	}
	var index nativeSpanIndex
	if err = json.Unmarshal(raw, &index); err != nil {
		t.Fatal(err)
	}
	if index.Enabled || index.ProcessExpected == nil || !*index.ProcessExpected {
		t.Fatal("profiling implicitly enabled OTel or lost its command evidence")
	}
}

func profileIndexFixture(t *testing.T) *commandProfileCollection {
	t.Helper()
	root := t.TempDir()
	output := filepath.Join(root, "command-profile")
	if err := os.MkdirAll(filepath.Join(output, "00-perf"), 0700); err != nil {
		t.Fatal(err)
	}
	write := func(name string, value any) {
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		if err = os.WriteFile(filepath.Join(output, name), raw, 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("profile-index.json", map[string]any{
		"binding": map[string]string{"run_id": "run", "task_id": "task", "execution_domain": "sandbox"}, "target_role": "worker", "boot_id": "boot", "clock_ticks_per_second": 100,
		"monotonic_ns": int64(2000000000), "boottime_before_ns": int64(2000000000), "boottime_after_ns": int64(2000000000),
		"tools": []map[string]string{{"name": "perf", "mode": "record", "clockid": "monotonic", "directory": "/run/profile/00-perf", "decode_status": "completed", "loss_status": "native_decode_retained_not_quantified"}},
	})
	script := []byte("python 100/100 1.010000001: PERF_RECORD_FORK(200:200):(100:100)\nsh 200/200 1.030000000: PERF_RECORD_FORK(201:201):(200:200)\npython 201/201 1.080000000: PERF_RECORD_EXIT(201:201):(200:200)\nsh 200/200 1.090000000: PERF_RECORD_EXIT(200:200):(100:100)\n")
	if err := os.WriteFile(filepath.Join(output, "00-perf/perf.script"), script, 0600); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(script)
	write("export-manifest.json", map[string]any{"files": []profileArtifact{{Path: "00-perf/perf.script", Bytes: int64(len(script)), SHA256: hex.EncodeToString(sum[:]), Status: "exported"}}})
	cmd := "python build_ppt.py --title '大模型发展'\nprintf '```\\n'"
	cwd := "/workspace"
	pid, ppid, code := 200, 100, 0
	ticks := int64(101)
	identity := map[string]string{"run_id": "run", "task_id": "task", "request_id": "request", "tool_call_id": "tool", "identity_status": "known"}
	spawn := profileCommandEvent{Schema: 1, Source: "jiuwen_native_process", Sequence: 1, Clock: "clock", MonotonicNS: 1000000000, Event: "spawn_requested", ProcessID: "process", Identity: identity, SpawnKind: "shell", Command: &cmd, CommandStatus: "recorded", CWD: &cwd, CWDSource: "inherited"}
	connected := profileCommandEvent{Schema: 1, Source: spawn.Source, Sequence: 2, Clock: spawn.Clock, MonotonicNS: 1020000000, Event: "connection_made", ProcessID: spawn.ProcessID, Identity: identity, PID: &pid, PPID: &ppid, StartTicks: &ticks, BootID: "boot", BirthStatus: "known", CWD: &cwd, CWDSource: "proc_pid_cwd"}
	exit := profileCommandEvent{Schema: 1, Source: spawn.Source, Sequence: 3, Clock: spawn.Clock, MonotonicNS: 1100000000, Event: "child_exit", ProcessID: spawn.ProcessID, Identity: identity, PID: &pid, ReturnCode: &code}
	var rows []byte
	for _, event := range []profileCommandEvent{spawn, connected, exit} {
		raw, err := json.Marshal(event)
		if err != nil {
			t.Fatal(err)
		}
		rows = append(rows, append(raw, '\n')...)
	}
	if err := os.WriteFile(filepath.Join(root, "jiuwen-process-events.jsonl"), rows, 0600); err != nil {
		t.Fatal(err)
	}
	writeProfileTestLedger(t, root, rows, 1, 1, 1, 3)
	return &commandProfileCollection{outputDir: output}
}

func writeProfileTestLedger(t *testing.T, root string, rows []byte, attempted, started, exited, events uint64) {
	t.Helper()
	sum := sha256.Sum256(rows)
	counters := map[string]uint64{"spawn_attempted": attempted, "started": started, "exited": exited, "events_attempted": events, "events_written": events, "dropped": 0, "write_failed": 0, "index_write_failed": 0, "late_events": 0, "identity_failed": 0}
	raw, err := json.Marshal(map[string]any{"schema_version": 1, "source": "jiuwen_native_process", "binding": map[string]string{"run_id": "run", "task_id": "task"}, "clock": map[string]string{"clock_domain": "clock"}, "counters": counters, "ledger_sha256": hex.EncodeToString(sum[:]), "written_bytes": len(rows), "observer_closed": true, "pending_processes": 0})
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(root, "jiuwen-process-index.json"), raw, 0600); err != nil {
		t.Fatal(err)
	}
}

func TestCommandProfileIndexPreservesCommandsAndKernelSelectors(t *testing.T) {
	p := profileIndexFixture(t)
	paths, err := p.writeCommandIndex()
	if err != nil {
		t.Fatal(err)
	}
	if len(paths) != 2 {
		t.Fatal(paths)
	}
	raw, err := os.ReadFile(filepath.Join(p.outputDir, "command-index.json"))
	if err != nil {
		t.Fatal(err)
	}
	var index profileCommandIndex
	if err = json.Unmarshal(raw, &index); err != nil {
		t.Fatal(err)
	}
	if index.Status != "complete" || len(index.Commands) != 1 {
		t.Fatalf("%+v", index)
	}
	command := index.Commands[0]
	if command.Identity["tool_call_id"] != "tool" || command.Perf.Status != "matched" || len(command.Perf.Processes) != 2 || *command.Connected.PID != 200 || command.Spawn.Command == nil || !strings.Contains(*command.Spawn.Command, "大模型发展") {
		t.Fatalf("%+v", command)
	}
	md, err := os.ReadFile(filepath.Join(p.outputDir, "COMMANDS.md"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(md), *command.Spawn.Command) || !strings.Contains(string(md), "````text") {
		t.Fatal("full multiline command or safe Markdown fence missing")
	}
}

func TestCommandProfileIndexPreservesEarlyBirthAndUnavailableCallback(t *testing.T) {
	p := profileIndexFixture(t)
	ledgerPath := filepath.Join(p.outputDir, "../jiuwen-process-events.jsonl")
	rows, err := os.ReadFile(ledgerPath)
	if err != nil {
		t.Fatal(err)
	}
	lines := bytes.Split(bytes.TrimSpace(rows), []byte{'\n'})
	var connected map[string]json.RawMessage
	if err = json.Unmarshal(lines[1], &connected); err != nil {
		t.Fatal(err)
	}
	capture := json.RawMessage(`{"source":"post_popen","monotonic_ns":1011000000,"pid":200,"pid_starttime_ticks":101,"ppid":100,"status":"known","error_type":null,"errno":null}`)
	callback := json.RawMessage(`{"source":"connection_made","monotonic_ns":1095000000,"pid":200,"pid_starttime_ticks":null,"ppid":null,"status":"unavailable","error_type":"FileNotFoundError","errno":2}`)
	connected["monotonic_ns"] = json.RawMessage(`1095000000`)
	connected["pid_birth_capture"], connected["pid_birth_callback"] = capture, callback
	lines[1], err = json.Marshal(connected)
	if err != nil {
		t.Fatal(err)
	}
	rows = append(bytes.Join(lines, []byte{'\n'}), '\n')
	if err = os.WriteFile(ledgerPath, rows, 0600); err != nil {
		t.Fatal(err)
	}
	writeProfileTestLedger(t, filepath.Dir(p.outputDir), rows, 1, 1, 1, 3)
	if _, err = p.writeCommandIndex(); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(filepath.Join(p.outputDir, "command-index.json"))
	if err != nil {
		t.Fatal(err)
	}
	var index profileCommandIndex
	if err = json.Unmarshal(raw, &index); err != nil {
		t.Fatal(err)
	}
	if index.Status != "complete" || len(index.Commands) != 1 {
		t.Fatalf("%+v", index)
	}
	command := index.Commands[0]
	if command.Connected == nil || command.Connected.MonotonicNS != 1095000000 || command.Connected.StartTicks == nil || *command.Connected.StartTicks != 101 {
		t.Fatalf("early capture replaced the connection boundary or selected birth: %+v", command.Connected)
	}
	for name, evidence := range map[string][2]json.RawMessage{
		"capture":  {command.Connected.BirthCapture, capture},
		"callback": {command.Connected.BirthCallback, callback},
	} {
		var compact bytes.Buffer
		if err = json.Compact(&compact, evidence[0]); err != nil {
			t.Fatalf("%s evidence unavailable: %v", name, err)
		}
		if !bytes.Equal(compact.Bytes(), evidence[1]) {
			t.Fatalf("%s evidence changed: %s", name, evidence[0])
		}
	}
	if command.Perf.Status != "matched" || command.Perf.KernelForkNS == nil || *command.Perf.KernelForkNS != 1010000001 || len(command.Perf.Processes) != 2 {
		t.Fatalf("selected birth no longer anchors the original kernel lifetime: %+v", command.Perf)
	}
}

func TestCommandProfileIndexRejectsCorruptLedger(t *testing.T) {
	p := profileIndexFixture(t)
	name := filepath.Join(p.outputDir, "../jiuwen-process-events.jsonl")
	f, err := os.OpenFile(name, os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	_, err = f.WriteString(" ")
	if err != nil {
		t.Fatal(err)
	}
	if err = f.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err = p.writeCommandIndex(); err == nil || !strings.Contains(err.Error(), "SHA or size") {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(filepath.Join(p.outputDir, "command-index.json"))
	if err != nil {
		t.Fatal(err)
	}
	var index profileCommandIndex
	if err = json.Unmarshal(raw, &index); err != nil {
		t.Fatal(err)
	}
	if index.Status != "partial" {
		t.Fatal(index.Status)
	}
}

func TestProfileCommandsDoesNotInventMissingCommandOrBirth(t *testing.T) {
	rows := `{"schema_version":1,"source":"jiuwen_native_process","sequence":1,"clock_domain":"c","monotonic_ns":1,"event":"spawn_requested","process_id":"p","identity":{"run_id":"r","task_id":"t"}}
{"schema_version":1,"source":"jiuwen_native_process","sequence":2,"clock_domain":"c","monotonic_ns":2,"event":"spawn_failed","process_id":"p","identity":{"run_id":"r","task_id":"t"},"error_type":"FileNotFoundError"}`
	commands, err := readProfileCommands(json.NewDecoder(strings.NewReader(rows)), map[string]string{"run_id": "r", "task_id": "t"})
	if err != nil || len(commands) != 1 || commands[0].CommandStatus != "unavailable" || commands[0].LifecycleStatus != "spawn_failed" || commands[0].Connected != nil {
		t.Fatal(commands, err)
	}
	_, err = readProfileCommands(json.NewDecoder(strings.NewReader(strings.Replace(rows, `"task_id":"t"`, `"task_id":"other"`, 1))), map[string]string{"run_id": "r", "task_id": "t"})
	if err == nil {
		t.Fatal("cross-attempt command accepted")
	}
}

func TestCommandProfileIndexRetryUsesLatestExportAndKeepsOriginal(t *testing.T) {
	p := profileIndexFixture(t)
	if _, err := p.writeCommandIndex(); err != nil {
		t.Fatal(err)
	}
	before, err := os.ReadFile(filepath.Join(p.outputDir, "command-index.json"))
	if err != nil {
		t.Fatal(err)
	}
	retry := filepath.Join(p.outputDir, "stop-attempt-2")
	if err = os.MkdirAll(filepath.Join(retry, "00-perf"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"profile-index.json", "00-perf/perf.script"} {
		raw, readErr := os.ReadFile(filepath.Join(p.outputDir, name))
		if readErr != nil {
			t.Fatal(readErr)
		}
		if err = os.WriteFile(filepath.Join(retry, name), raw, 0600); err != nil {
			t.Fatal(err)
		}
	}
	raw, err := os.ReadFile(filepath.Join(p.outputDir, "export-manifest.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(p.outputDir, "export-manifest-2.json"), raw, 0600); err != nil {
		t.Fatal(err)
	}
	p.stopAttempts = 2
	if _, err = p.writeCommandIndex(); err != nil {
		t.Fatal(err)
	}
	after, err := os.ReadFile(filepath.Join(p.outputDir, "command-index.json"))
	if err != nil {
		t.Fatal(err)
	}
	if string(before) != string(after) {
		t.Fatal("original command index rewritten")
	}
	raw, err = os.ReadFile(filepath.Join(retry, "command-index.json"))
	if err != nil {
		t.Fatal(err)
	}
	var index profileCommandIndex
	if err = json.Unmarshal(raw, &index); err != nil {
		t.Fatal(err)
	}
	if len(index.Commands) != 1 || index.Commands[0].Perf.Status != "matched" {
		t.Fatal("retry lost command mapping")
	}
	raw, err = os.ReadFile(filepath.Join(p.outputDir, "command-navigation-2.json"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), "stop-attempt-2/command-index.json") {
		t.Fatal("latest index not discoverable")
	}
}
