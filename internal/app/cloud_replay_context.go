package app

import (
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"time"

	"github.com/hyscale-lab/aries/internal/modelreplay"
	"github.com/hyscale-lab/aries/pkg/config"
)

var replayRuntimePath = regexp.MustCompile(`/run/aries-jiuwen-[A-Za-z0-9_-]+`)
var replayRuntimeDir = regexp.MustCompile(`^/run/aries-jiuwen-[a-f0-9]{16}$`)

var replayPromptKernel = regexp.MustCompile(`(?m)^- (?:OS 版本：|OS Version: )Linux ([A-Za-z0-9][A-Za-z0-9._+~-]{0,255})$`)
var replayPromptLinux = regexp.MustCompile("(?m)^- (?:当前运行平台：|Current platform: )`linux`$")

var replayPromptDay = regexp.MustCompile(`(?m)^(?:当前日期：|Current date: )(\d{4}-\d{2}-\d{2})(?:（| \()`)

// jiuwenReplayPromptContext binds only native prompt-generation inputs. The
// recorded kernel release is prompt text, never the execution kernel or tool
// platform. The proxy still compares complete requests under its explicit policy.
func jiuwenReplayPromptContext(cfg config.CloudConfig, tape *modelreplay.Tape) (json.RawMessage, error) {
	if cfg.Workload != "custom-prompt-v1" || cfg.AgentType != "jiuwenswarm" || cfg.Model.Mode != "replay" {
		return nil, nil
	}
	if tape == nil || len(tape.Turns) == 0 || cfg.CustomPrompt == nil {
		return nil, errors.New("Jiuwen custom replay needs a complete Tape and exact prompt")
	}
	var inputTimestamp, systemDate, runtimeDir, kernelRelease string
	for _, turn := range tape.Turns {
		var request struct {
			Messages []struct {
				Role    string          `json:"role"`
				Content json.RawMessage `json:"content"`
			} `json:"messages"`
		}
		if json.Unmarshal(turn.Request, &request) != nil || len(request.Messages) < 2 || request.Messages[0].Role != "system" || request.Messages[1].Role != "user" {
			return nil, errors.New("unsupported Jiuwen replay initial prompt layout")
		}
		var system, user string
		if json.Unmarshal(request.Messages[0].Content, &system) != nil || json.Unmarshal(request.Messages[1].Content, &user) != nil {
			return nil, errors.New("unsupported Jiuwen replay prompt content")
		}
		paths := replayRuntimePath.FindAllString(system, -1)
		if len(paths) == 0 {
			return nil, errors.New("Jiuwen replay requires the recorded private runtime directory")
		}
		for _, path := range paths {
			if !replayRuntimeDir.MatchString(path) || runtimeDir != "" && runtimeDir != path {
				return nil, errors.New("Jiuwen replay private runtime directory is invalid or inconsistent")
			}
			runtimeDir = path
		}
		kernels := replayPromptKernel.FindAllStringSubmatch(system, -1)
		if len(kernels) != 1 || len(replayPromptLinux.FindAllString(system, -1)) != 1 {
			return nil, errors.New("Jiuwen replay requires one recorded Linux prompt environment")
		}
		if kernelRelease != "" && kernelRelease != kernels[0][1] {
			return nil, errors.New("Jiuwen replay requires a stable recorded prompt kernel release")
		}
		kernelRelease = kernels[0][1]
		days := replayPromptDay.FindAllStringSubmatch(system, -1)
		if len(days) != 1 {
			return nil, errors.New("Jiuwen replay requires one recorded system date")
		}
		// The pinned formatter preserves this language-specific message prefix.
		// Accept only its two ordinary web envelopes, never search for JSON in
		// arbitrary prompt text or rewrite the original request.
		payload, chinese := strings.CutPrefix(user, "你收到一条消息：\n")
		if !chinese {
			var english bool
			payload, english = strings.CutPrefix(user, "You receive a new message:\n")
			if !english {
				return nil, errors.New("unsupported Jiuwen replay user prompt prefix")
			}
		}
		var envelope struct {
			Content   string `json:"content"`
			Timestamp string `json:"timestamp"`
			Timezone  string `json:"timezone"`
			Source    string `json:"source"`
			Type      string `json:"type"`
			Files     string `json:"files_updated_by_user"`
		}
		if json.Unmarshal([]byte(payload), &envelope) != nil || envelope.Content != cfg.CustomPrompt.Instruction || envelope.Timezone != "Asia/Shanghai" || envelope.Source != "web" || envelope.Type != "user input" || envelope.Files != "{}" {
			return nil, errors.New("Jiuwen replay requires the original web prompt envelope without uploaded files")
		}
		if _, err := time.Parse("2006-01-02 15:04:05", envelope.Timestamp); err != nil {
			return nil, errors.New("Jiuwen replay input timestamp is invalid")
		}
		if _, err := time.Parse("2006-01-02", days[0][1]); err != nil {
			return nil, errors.New("Jiuwen replay system date is invalid")
		}
		if inputTimestamp != "" && (inputTimestamp != envelope.Timestamp || systemDate != days[0][1]) {
			return nil, errors.New("Jiuwen replay currently requires stable input timestamp and system date across the Tape")
		}
		inputTimestamp, systemDate = envelope.Timestamp, days[0][1]
	}
	return json.Marshal(map[string]any{"schema_version": 2, "kernel_release": kernelRelease, "input_timestamp": inputTimestamp, "system_date": systemDate, "timezone": "Asia/Shanghai", "runtime_dir": runtimeDir})
}
