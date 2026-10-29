package jiuwenswarm

import (
	"bytes"
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/hyscale-lab/aries/pkg/performance"
)

const replayContextFixture = `{"schema_version":1,"input_timestamp":"2026-10-29 12:01:45","system_date":"2026-10-29","timezone":"Asia/Shanghai","runtime_dir":"/run/aries-jiuwen-0123456789abcdef"}`

func TestReplayPromptContextValidatesBoundedNativeInputs(t *testing.T) {
	if got, err := parseReplayPromptContext(nil); err != nil || got != nil {
		t.Fatalf("record mode changed: %v %v", got, err)
	}
	got, err := parseReplayPromptContext(json.RawMessage(replayContextFixture))
	if err != nil || got.RuntimeDir != "/run/aries-jiuwen-0123456789abcdef" {
		t.Fatalf("valid replay context rejected: %v %v", got, err)
	}
	for _, invalid := range []string{
		`null`, `{}`, replayContextFixture + `{}`,
		strings.Replace(replayContextFixture, `"schema_version":1`, `"schema_version":2`, 1),
		strings.Replace(replayContextFixture, `"timezone":"Asia/Shanghai"`, `"timezone":"UTC"`, 1),
		strings.Replace(replayContextFixture, `12:01:45`, `25:01:45`, 1),
		strings.Replace(replayContextFixture, `2026-10-29 12:01:45`, `2026-10-29`, 1),
		strings.ReplaceAll(replayContextFixture, `2026-10-29`, `2026-02-30`),
		strings.Replace(replayContextFixture, `/run/aries-jiuwen-0123456789abcdef`, `/run/../etc`, 1),
		strings.Replace(replayContextFixture, `/run/aries-jiuwen-0123456789abcdef`, `/run/aries-jiuwen-0123456789ABCDEF`, 1),
		strings.Replace(replayContextFixture, `/run/aries-jiuwen-0123456789abcdef`, `/run/aries-jiuwen-0123456789abcdef/child`, 1),
		strings.Replace(replayContextFixture, `"schema_version":1`, `"execution_time":0,"schema_version":1`, 1),
	} {
		if _, err := parseReplayPromptContext(json.RawMessage(invalid)); err == nil {
			t.Fatalf("invalid context accepted: %s", invalid)
		}
	}
}

func TestReplayPromptContextIsCopiedAndRecordStageUnchanged(t *testing.T) {
	options := EmbeddedOptions{OutputDir: t.TempDir(), Workdir: "/workspace", SourceDir: "/opt/jiuwenswarm", PythonPath: "/opt/jiuwenswarm/.venv/bin/python", ModelProxyURL: "https://model.test/v1", ProxyAccessToken: []byte("private-token")}
	record, err := newNativeRuntime(options)
	if err != nil {
		t.Fatal(err)
	}
	stage := map[string]any{"original": true}
	record.stageReplayPromptContext(stage)
	if len(stage) != 1 || record.runtimeDirectory("fresh") != "/run/aries-jiuwen-fresh" {
		t.Fatal("record inputs changed")
	}
	options.ReplayPromptContext = json.RawMessage(replayContextFixture)
	replay, err := newNativeRuntime(options)
	if err != nil {
		t.Fatal(err)
	}
	options.ReplayPromptContext[0] = '!'
	stage = map[string]any{}
	replay.stageReplayPromptContext(stage)
	if !bytes.Equal(stage["replay_prompt_context"].(json.RawMessage), []byte(replayContextFixture)) || stage["replay_prompt_context_source"] != replayPromptContextSource {
		t.Fatal("caller mutated the owned prompt context or staging lost its pinned source")
	}
	if _, err := newNativeRuntime(options); err == nil {
		t.Fatal("invalid prompt context admitted by constructor")
	}
}

func TestExternalReplayUsesFreshOwnerAndOriginalPromptDirectory(t *testing.T) {
	d := &externalTestDeployment{}
	e, _, request := externalFixture(t, d, &testNative{})
	e.options.ReplayPromptContext = json.RawMessage(replayContextFixture)
	e.replayContext, _ = parseReplayPromptContext(e.options.ReplayPromptContext)
	if err := e.Start(context.Background(), request); err != nil {
		t.Fatal(err)
	}
	if e.runtimeDir != "/run/aries-jiuwen-0123456789abcdef" || e.requestPrefix == "aries-0123456789abcdef" || e.occurrence.AttemptID == "0123456789abcdef" {
		t.Fatal("replay either lost the prompt path or reused an old runtime identity")
	}
	if d.request.Labels["aries.run"] != request.RunID || d.request.Labels["aries.attempt"] != e.occurrence.AttemptID || e.occurrence.ID != "owned-agent-container" {
		t.Fatal("replay did not own its newly allocated runtime")
	}
	var stage map[string]json.RawMessage
	if err := json.Unmarshal(d.staged, &stage); err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(stage["replay_prompt_context"], []byte(replayContextFixture)) || len(stage["replay_prompt_context_source"]) == 0 {
		t.Fatal("private staging lost original prompt inputs")
	}
}

func TestEmbeddedReplayDoesNotReuseExecutionOrEvidenceIdentity(t *testing.T) {
	s := &testSandbox{}
	e := testEmbedded(t, s, &testNative{})
	e.options.ObservationLevel = performance.ObservationL0
	e.options.ReplayPromptContext = json.RawMessage(replayContextFixture)
	e.replayContext, _ = parseReplayPromptContext(e.options.ReplayPromptContext)
	if err := startEmbedded(t, e, s); err != nil {
		t.Fatal(err)
	}
	if e.runtimeDir != "/run/aries-jiuwen-0123456789abcdef" || e.requestPrefix == "aries-0123456789abcdef" || e.runID != "run" || e.taskID != "task" {
		t.Fatal("replay prompt context changed ownership identity")
	}
	if !strings.HasSuffix(e.artifactDir, "/task/harness") {
		t.Fatal("replay artifacts are not scoped to the new task")
	}
	var stage map[string]json.RawMessage
	if err := json.Unmarshal(s.staged, &stage); err != nil || !bytes.Equal(stage["replay_prompt_context"], []byte(replayContextFixture)) {
		t.Fatal("embedded private staging lost context")
	}
}

func TestReplayPromptContextV2RequiresBoundedKernelAndKeepsV1Meaning(t *testing.T) {
	v2 := strings.Replace(replayContextFixture, `"schema_version":1`, `"schema_version":2,"kernel_release":"5.10.0-182.hce2.x86_64"`, 1)
	parsed, err := parseReplayPromptContext(json.RawMessage(v2))
	if err != nil || parsed.SchemaVersion != 2 || parsed.KernelRelease != "5.10.0-182.hce2.x86_64" {
		t.Fatalf("V2 kernel context rejected: %v", err)
	}
	for _, invalid := range []string{
		strings.Replace(v2, `"schema_version":2`, `"schema_version":1`, 1),
		strings.Replace(v2, `"schema_version":2`, `"schema_version":3`, 1),
		strings.Replace(v2, "5.10.0-182.hce2.x86_64", "", 1),
		strings.Replace(v2, "5.10.0-182.hce2.x86_64", "Linux extra", 1),
		strings.Replace(v2, "5.10.0-182.hce2.x86_64", strings.Repeat("a", 257), 1),
		strings.Replace(v2, "5.10.0-182.hce2.x86_64", `5.10\n`, 1),
	} {
		if _, err := parseReplayPromptContext(json.RawMessage(invalid)); err == nil {
			t.Fatal("unbounded or ambiguous platform context accepted")
		}
	}
}
