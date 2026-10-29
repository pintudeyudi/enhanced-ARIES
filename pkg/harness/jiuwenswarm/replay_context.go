package jiuwenswarm

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"regexp"
	"time"
)

// replayPromptContext contains only inputs that the pinned native harness adds
// to its prompt. It never controls execution clocks, IDs, tokens or evidence.
type replayPromptContext struct {
	SchemaVersion  int    `json:"schema_version"`
	InputTimestamp string `json:"input_timestamp"`
	SystemDate     string `json:"system_date"`
	Timezone       string `json:"timezone"`
	RuntimeDir     string `json:"runtime_dir"`
	KernelRelease  string `json:"kernel_release,omitempty"`
}

var replayKernelRelease = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._+~-]{0,255}$`)

var replayRuntimeDirectory = regexp.MustCompile(`^/run/aries-jiuwen-[0-9a-f]{16}$`)

func parseReplayPromptContext(raw json.RawMessage) (*replayPromptContext, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	invalid := errors.New("Jiuwen replay prompt context requires the pinned schema, valid native dates, Asia/Shanghai timezone, isolated runtime directory and bounded Linux prompt release")
	if len(raw) > 4096 {
		return nil, invalid
	}
	var result replayPromptContext
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&result); err != nil || (result.SchemaVersion != 1 && result.SchemaVersion != 2) || result.Timezone != "Asia/Shanghai" || !replayRuntimeDirectory.MatchString(result.RuntimeDir) {
		return nil, invalid
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil, invalid
	}
	_, hasKernelRelease := fields["kernel_release"]
	if result.SchemaVersion == 1 && hasKernelRelease || result.SchemaVersion == 2 && !replayKernelRelease.MatchString(result.KernelRelease) {
		return nil, invalid
	}
	if decoder.Decode(new(any)) != io.EOF {
		return nil, invalid
	}
	for _, item := range [][2]string{{result.InputTimestamp, "2006-01-02 15:04:05"}, {result.SystemDate, "2006-01-02"}} {
		parsed, err := time.Parse(item[1], item[0])
		if err != nil || parsed.Format(item[1]) != item[0] {
			return nil, invalid
		}
	}
	return &result, nil
}

func (e *nativeRuntime) runtimeDirectory(freshID string) string {
	if e.replayContext != nil {
		return e.replayContext.RuntimeDir
	}
	return "/run/aries-jiuwen-" + freshID
}

func (e *nativeRuntime) stageReplayPromptContext(stage map[string]any) {
	if e.replayContext != nil {
		stage["replay_prompt_context"] = e.options.ReplayPromptContext
		stage["replay_prompt_context_source"] = replayPromptContextSource
	}
}
