package app

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/hyscale-lab/aries/internal/modelreplay"
	"github.com/hyscale-lab/aries/pkg/config"
	"github.com/hyscale-lab/aries/pkg/core"
)

// This exercises the native model session with an injected deterministic harness
// and HTTP model, without a cloud Sandbox or real model credentials.
func customReplayFixture(t *testing.T) (config.CloudConfig, string, [][]byte) {
	t.Helper()
	const prompt = "  制作一页关于文件系统的报告。\n"
	const attachment = "<system-reminder>\nThe following context is automatically attached for this model call only.\nIt may or may not be relevant to your tasks. Do not respond to it unless it highly relevant to your task.\n\n<prompt-attachment type=\"runtime\">\nCurrent mode: agent\n</prompt-attachment>\n</system-reminder>"
	digest := fmt.Sprintf("%x", sha256.Sum256([]byte(prompt)))
	envelope, _ := json.Marshal(map[string]any{"source": "web", "timezone": "Asia/Shanghai", "timestamp": "2026-10-29 12:02:17", "preferred_response_language": "zh", "content": prompt, "files_updated_by_user": "{}", "type": "user input"})
	user := map[string]any{"role": "user", "content": "你收到一条消息：\n" + string(envelope)}
	system := map[string]any{"role": "system", "content": "# 时间说明\n\n当前日期：2026-10-29（周四）\n本周日期范围：2026-10-26 至 2026-11-01\nState: /run/aries-jiuwen-0123456789abcdef/home/data\n# 运行环境\n\n- 当前运行平台：`linux`\n- Shell：unknown\n- OS 版本：Linux 5.10.0-fixture"}
	tail := map[string]any{"role": "user", "content": attachment}
	assistant := map[string]any{"role": "assistant", "content": nil, "tool_calls": []any{map[string]any{"id": "call_a", "type": "function", "function": map[string]any{"name": "bash", "arguments": `{"command":"printf fixture"}`}}}}
	tool := map[string]any{"role": "tool", "tool_call_id": "call_a", "content": "fixture output"}
	var requests [][]byte
	for _, messages := range [][]any{{system, user, tail}, {system, user, assistant, tool, tail}} {
		body, err := json.Marshal(map[string]any{"model": "test-model", "stream": true, "messages": messages})
		if err != nil {
			t.Fatal(err)
		}
		requests = append(requests, body)
	}
	frames := []string{
		"data: {\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"tool_calls\":[{\"index\":0,\"id\":\"call_a\",\"type\":\"function\",\"function\":{\"name\":\"bash\",\"arguments\":\"{\\\"command\\\":\\\"printf fixture\\\"}\"}}]},\"finish_reason\":\"tool_calls\"}]}\n\ndata: [DONE]\n\n",
		"data: {\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"done\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n",
	}
	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		i := int(calls.Add(1)) - 1
		if i >= len(frames) {
			t.Error("unexpected upstream call")
			http.Error(w, "unexpected", 500)
			return
		}
		body, _ := io.ReadAll(r.Body)
		if !bytes.Equal(body, requests[i]) {
			t.Error("record request bytes changed")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, frames[i])
	}))
	defer upstream.Close()
	cfg := config.CloudConfig{Name: "custom-replay", VersionsFile: "versions.json", OutputDir: filepath.Join(t.TempDir(), "runs"),
		AgentType: "jiuwenswarm", Placement: "embedded", SandboxBackend: "e2b-cloud", Workload: "custom-prompt-v1",
		CustomPrompt: &config.CloudCustomPromptConfig{Instruction: prompt, SHA256: digest, Evaluation: "observation-only"},
		Harness:      config.CloudHarnessConfig{JiuwenSourceDir: "/opt/jiuwenswarm", JiuwenPythonPath: "/opt/jiuwenswarm/.venv/bin/python"},
		Sandbox:      config.CloudSandboxConfig{Template: "fixture-template"},
		Model:        config.CloudModelConfig{Mode: "record", ID: "test-model", BaseURL: upstream.URL, APIKeyEnv: "TEST_KEY", ProxyPublicURL: "https://proxy.example.test", MaxTurns: 4},
		Execution:    config.CloudExecutionConfig{Concurrency: 1, Attempts: 1, TaskTimeout: time.Second, TaskTimeoutText: "1s", VerifierTimeoutText: "1s"}}
	root := t.TempDir()
	occurrence := taskOccurrence{logicalID: "custom-prompt-v1-" + digest, executionID: "custom-prompt-v1-" + digest + "-001"}
	proxy := &cloudModelProxy{sessions: make(map[[32]byte]http.Handler)}
	cloud := CloudRun{NewAttempt: func(_ context.Context, attempt CloudAttempt) (CloudExperiment, error) {
		return CloudExperiment{Run: func(context.Context) (core.RunResult, error) {
			for _, body := range requests {
				customReplayRequest(t, proxy, attempt.AccessToken, body, http.StatusOK)
			}
			return core.RunResult{}, nil
		}}, nil
	}}
	result, err := runCloudAttempt(context.Background(), cfg, "source-run", root, occurrence, nil, proxy, cloud, func(name string) ([]byte, bool) {
		if name != "TEST_KEY" {
			t.Error("wrong credential lookup")
		}
		return []byte("fixture-model-key"), true
	})
	if err != nil || len(result.ModelSessions) != 1 || result.ModelSessions[0].Status != core.StatusSucceeded || calls.Load() != 2 {
		t.Fatalf("record failed: %v", err)
	}
	cfg.Model.Mode, cfg.Model.Timing, cfg.Model.ReplayPolicy = "replay", "zero", "strict"
	cfg.Model.BaseURL = "https://api.example.test"
	cfg.Model.TapeFile = filepath.Join(root, occurrence.executionID, "model", "tape.json")
	profilePath := writeCommandProfile(t, cfg.OutputDir)
	data, _ := json.Marshal(cfg)
	if err := os.WriteFile(profilePath, data, 0600); err != nil {
		t.Fatal(err)
	}
	return cfg, profilePath, requests
}

func customReplayRequest(t *testing.T, proxy *cloudModelProxy, token, body []byte, want int) {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+string(token))
	w := httptest.NewRecorder()
	proxy.ServeHTTP(w, r)
	if w.Code != want {
		t.Fatalf("status=%d want=%d: %s", w.Code, want, w.Body.String())
	}
}

func TestCustomPromptNativeReplayUsesOriginalTapeAndRejectsDivergence(t *testing.T) {
	cfg, _, requests := customReplayFixture(t)
	tape, err := loadCloudReplay(cfg)
	if err != nil {
		t.Fatal(err)
	}
	for _, policy := range []string{"strict", "workload"} {
		cfg.Model.ReplayPolicy = policy
		for _, change := range []string{"exact", "tool output", "runtime attachment", "input timestamp", "prompt kernel", "tool arguments"} {
			t.Run(policy+"/"+change, func(t *testing.T) {
				proxy := &cloudModelProxy{sessions: make(map[[32]byte]http.Handler)}
				closed := false
				expectSuccess := change == "exact" || policy == "workload" && change == "tool output"
				cloud := CloudRun{NewAttempt: func(_ context.Context, attempt CloudAttempt) (CloudExperiment, error) {
					var contextBinding map[string]any
					if json.Unmarshal(attempt.ReplayPromptContext, &contextBinding) != nil || contextBinding["input_timestamp"] != "2026-10-29 12:02:17" || contextBinding["runtime_dir"] != "/run/aries-jiuwen-0123456789abcdef" || contextBinding["schema_version"] != float64(2) || contextBinding["kernel_release"] != "5.10.0-fixture" {
						t.Fatal("recorded prompt context was not handed to the fresh harness")
					}
					return CloudExperiment{Run: func(context.Context) (core.RunResult, error) {
						for i, original := range requests {
							body, changed := original, false
							switch {
							case change == "tool output" && i == 1:
								body = bytes.ReplaceAll(body, []byte("fixture output"), []byte("real command failed; exit 127"))
								changed = true
							case change == "runtime attachment" && i == 0:
								body = bytes.ReplaceAll(body, []byte("Current mode: agent"), []byte("Current mode: 智能体模式"))
								changed = true
							case change == "input timestamp" && i == 0:
								body = bytes.ReplaceAll(body, []byte("2026-10-29 12:02:17"), []byte("2026-10-29 13:00:00"))
								changed = true
							case change == "prompt kernel" && i == 0:
								body = bytes.ReplaceAll(body, []byte("5.10.0-fixture"), []byte("6.1.0-real-other-kernel"))
								changed = true
							case change == "tool arguments" && i == 1:
								body = bytes.ReplaceAll(body, []byte("printf fixture"), []byte("printf changed"))
								changed = true
							}
							want := http.StatusOK
							if changed && !expectSuccess {
								want = http.StatusConflict
							}
							customReplayRequest(t, proxy, attempt.AccessToken, body, want)
							if want != http.StatusOK {
								break
							}
						}
						return core.RunResult{Tasks: []core.TaskResult{{TaskID: "replay-001", Evaluation: core.Evaluation{Status: core.StatusNotEnabled, VerifierStatus: core.StatusNotNeeded}}}}, nil
					}, Close: func() error { closed = true; return nil }}, nil
				}}
				result, runErr := runCloudAttempt(context.Background(), cfg, "replay-run", t.TempDir(), taskOccurrence{logicalID: "custom-prompt-v1-" + cfg.CustomPrompt.SHA256, executionID: "replay-001"}, tape, proxy, cloud, func(string) ([]byte, bool) {
					t.Error("replay accessed upstream credentials")
					return nil, false
				})
				if (runErr == nil) != expectSuccess || !closed || len(proxy.sessions) != 0 || len(result.ModelSessions) != 1 {
					t.Fatalf("replay outcome/cleanup: %v", runErr)
				}
				want := core.StatusSucceeded
				if !expectSuccess {
					want = core.StatusFailed
				}
				if result.ModelSessions[0].Status != want || result.ModelSessions[0].ReplayPolicy != policy || result.Tasks[0].Evaluation.Status != core.StatusNotEnabled {
					t.Fatal("replay changed policy or claimed quality verification")
				}
			})
		}
	}
}

func TestCustomReplayOfflinePreflightAndAdmissionSharePromptBinding(t *testing.T) {
	cfg, profilePath, _ := customReplayFixture(t)
	original, err := os.ReadFile(cfg.Model.TapeFile)
	if err != nil {
		t.Fatal(err)
	}
	var report bytes.Buffer
	if err := ValidateCloudReplay(profilePath, "", &report); err != nil {
		t.Fatal(err)
	}
	var checked map[string]any
	if err := json.Unmarshal(report.Bytes(), &checked); err != nil {
		t.Fatal(err)
	}
	if checked["ok"] != true || checked["turns"] != float64(2) || checked["tool_calls"] != float64(1) || checked["prompt_sha256"] != cfg.CustomPrompt.SHA256 || checked["source_run_id"] != "source-run" {
		t.Fatal("missing preflight identity/count evidence")
	}
	if _, err := os.Stat(cfg.OutputDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("offline check created output")
	}
	for _, change := range []string{"prompt", "workload tape", "turn budget", "model", "corrupt tape", "incomplete tape", "record mode"} {
		t.Run(change, func(t *testing.T) {
			candidate := cfg
			prompt := *cfg.CustomPrompt
			candidate.CustomPrompt = &prompt
			tapeBytes := bytes.Clone(original)
			switch change {
			case "prompt":
				prompt.Instruction += "changed"
				prompt.SHA256 = fmt.Sprintf("%x", sha256.Sum256([]byte(prompt.Instruction)))
			case "turn budget":
				candidate.Model.MaxTurns = 1
			case "model":
				candidate.Model.ID = "other-model"
			case "record mode":
				candidate.Model.Mode = "record"
			case "corrupt tape":
				tapeBytes = append(tapeBytes, 'x')
			case "workload tape", "incomplete tape":
				var tape modelreplay.Tape
				if err := json.Unmarshal(original, &tape); err != nil {
					t.Fatal(err)
				}
				if change == "workload tape" {
					tape.Identity.AttemptID = "source-run/merge-ranges-001"
				} else {
					tape.Complete = false
				}
				tape.SHA256 = ""
				unsigned, _ := json.Marshal(tape)
				tape.SHA256 = fmt.Sprintf("%x", sha256.Sum256(unsigned))
				tapeBytes, _ = json.Marshal(tape)
			}
			candidate.Model.TapeFile = filepath.Join(t.TempDir(), "input.json")
			if err := os.WriteFile(candidate.Model.TapeFile, tapeBytes, 0600); err != nil {
				t.Fatal(err)
			}
			data, _ := json.Marshal(candidate)
			if err := os.WriteFile(profilePath, data, 0600); err != nil {
				t.Fatal(err)
			}
			var output bytes.Buffer
			if err := ValidateCloudReplay(profilePath, "", &output); err == nil || output.Len() != 0 {
				t.Fatal("invalid replay accepted offline")
			}
			if change != "record mode" {
				if err := RunCloud(context.Background(), profilePath, io.Discard, Dependencies{}, forbidCloudPrepare(t), cloudRecordLookup, ""); err == nil {
					t.Fatal("invalid replay reached execution")
				}
			}
			if _, err := os.Stat(cfg.OutputDir); !errors.Is(err, os.ErrNotExist) {
				t.Fatal("rejection created run artifacts")
			}
		})
	}
	unchanged, _ := os.ReadFile(cfg.Model.TapeFile)
	if !bytes.Equal(original, unchanged) {
		t.Fatal("preflight or replay rewrote source tape")
	}
	if strings.Contains(report.String(), cfg.CustomPrompt.Instruction) {
		t.Fatal("preflight emitted private prompt")
	}
}

func TestJiuwenReplayPromptContextRejectsUnreproducibleInputs(t *testing.T) {
	cfg, _, _ := customReplayFixture(t)
	original, err := modelreplay.Load(cfg.Model.TapeFile)
	if err != nil {
		t.Fatal(err)
	}
	for _, change := range []string{"missing system", "bad input date", "changed system date", "unsafe runtime", "changed runtime", "missing runtime", "uploaded files", "changed prompt", "missing kernel", "changed kernel", "invalid kernel", "duplicate kernel", "nonlinux platform"} {
		t.Run(change, func(t *testing.T) {
			tape := *original
			tape.Turns = append([]modelreplay.Turn(nil), original.Turns...)
			var request map[string]any
			if err := json.Unmarshal(tape.Turns[1].Request, &request); err != nil {
				t.Fatal(err)
			}
			messages := request["messages"].([]any)
			system := messages[0].(map[string]any)
			user := messages[1].(map[string]any)
			var envelope map[string]any
			if err := json.Unmarshal([]byte(strings.TrimPrefix(user["content"].(string), "你收到一条消息：\n")), &envelope); err != nil {
				t.Fatal(err)
			}
			switch change {
			case "missing system":
				system["role"] = "user"
			case "bad input date":
				envelope["timestamp"] = "2026-13-35 12:02:17"
			case "changed system date":
				system["content"] = strings.ReplaceAll(system["content"].(string), "2026-10-29", "2026-10-30")
			case "unsafe runtime":
				system["content"] = strings.ReplaceAll(system["content"].(string), "0123456789abcdef", "0123456789abcdef-extra")
			case "changed runtime":
				system["content"] = strings.ReplaceAll(system["content"].(string), "0123456789abcdef", "fedcba9876543210")
			case "missing runtime":
				system["content"] = "Current date: 2026-10-29 (Thursday)"
			case "missing kernel":
				system["content"] = strings.ReplaceAll(system["content"].(string), "- OS 版本：Linux 5.10.0-fixture", "")
			case "changed kernel":
				system["content"] = strings.ReplaceAll(system["content"].(string), "5.10.0-fixture", "6.1.0-changed")
			case "invalid kernel":
				system["content"] = strings.ReplaceAll(system["content"].(string), "5.10.0-fixture", "Linux other platform")
			case "duplicate kernel":
				system["content"] = system["content"].(string) + "\n- OS 版本：Linux 5.10.0-fixture"
			case "nonlinux platform":
				system["content"] = strings.ReplaceAll(system["content"].(string), "`linux`", "`darwin`")
			case "uploaded files":
				envelope["files_updated_by_user"] = `{"file":"original.xlsx"}`
			case "changed prompt":
				envelope["content"] = "different prompt"
			}
			raw, _ := json.Marshal(envelope)
			user["content"] = "你收到一条消息：\n" + string(raw)
			tape.Turns[1].Request, _ = json.Marshal(request)
			if _, err := jiuwenReplayPromptContext(cfg, &tape); err == nil {
				t.Fatal("unreproducible prompt context accepted")
			}
		})
	}
}
