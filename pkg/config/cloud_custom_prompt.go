package config

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strings"
	"unicode/utf8"
)

// CloudCustomPromptConfig is an explicit observation experiment, not a scored
// coding benchmark. Instruction bytes are preserved in the native task and tape.
type CloudCustomPromptConfig struct {
	Instruction string `json:"instruction"`
	SHA256      string `json:"sha256"`
	Evaluation  string `json:"evaluation"`
}

func (c CloudConfig) ValidateCustomPrompt() error {
	if c.Workload != "custom-prompt-v1" {
		if c.CustomPrompt != nil {
			return errors.New("custom_prompt requires workload=custom-prompt-v1")
		}
		return nil
	}
	p := c.CustomPrompt
	if p == nil || c.Benchmark != nil {
		return errors.New("custom-prompt-v1 requires custom_prompt and cannot select another benchmark")
	}
	if len(p.Instruction) > 8192 || strings.TrimSpace(p.Instruction) == "" || strings.ContainsRune(p.Instruction, 0) || !utf8.ValidString(p.Instruction) {
		return errors.New("custom_prompt.instruction must be nonempty valid UTF-8 without NUL, at most 8192 bytes")
	}
	digest := sha256.Sum256([]byte(p.Instruction))
	if p.SHA256 != hex.EncodeToString(digest[:]) {
		return errors.New("custom_prompt.sha256 must match the exact instruction UTF-8 bytes")
	}
	if p.Evaluation != "observation-only" {
		return errors.New("custom_prompt.evaluation must be observation-only; task quality is not scored")
	}
	if c.Model.Mode != "record" && c.Model.Mode != "replay" {
		return errors.New("custom-prompt-v1 requires model.mode=record or replay")
	}
	if c.Model.Mode == "replay" && c.Model.ReplayPolicy != "" && c.Model.ReplayPolicy != "strict" && c.Model.ReplayPolicy != "workload" {
		return errors.New("custom-prompt-v1 replay_policy must be strict or explicit workload")
	}
	return nil
}
