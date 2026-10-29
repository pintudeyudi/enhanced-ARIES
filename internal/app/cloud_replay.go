package app

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/hyscale-lab/aries/internal/modelreplay"
	"github.com/hyscale-lab/aries/pkg/config"
)

// loadCloudReplay is shared by admission and the offline console preflight.
// It must remain before output creation, listeners and cloud preparation.
func loadCloudReplay(cfg config.CloudConfig) (*modelreplay.Tape, error) {
	if cfg.Model.Mode != "replay" {
		return nil, errors.New("replay validation requires model.mode=replay")
	}
	tape, err := modelreplay.Load(cfg.Model.TapeFile)
	if err != nil {
		return nil, err
	}
	if tape.Identity.Placement != cfg.Placement || tape.Identity.HarnessVersion != cfg.HarnessVersion() || tape.Model != cfg.Model.ID || tape.ToolCallIDDialect != cfg.Model.ToolCallIDDialect || tape.HistoryDialect != cloudHistoryDialect(cfg) {
		return nil, errors.New("replay tape must match placement, native harness version, configured model and declared dialects")
	}
	if cfg.Workload == "custom-prompt-v1" {
		if err := cfg.ValidateCustomPrompt(); err != nil {
			return nil, err
		}
		// Record admission embeds the exact instruction hash in the logical task
		// identity, which is covered by the Tape checksum. This also admits old
		// complete recordings without rewriting their bytes or metadata.
		prefix := tape.Identity.RunID + "/custom-prompt-v1-" + cfg.CustomPrompt.SHA256 + "-"
		index := strings.TrimPrefix(tape.Identity.AttemptID, prefix)
		n, parseErr := strconv.ParseUint(index, 10, 64)
		if index == tape.Identity.AttemptID || parseErr != nil || n == 0 || index != fmt.Sprintf("%03d", n) {
			return nil, errors.New("custom replay tape must come from the same exact prompt SHA-256 and workload")
		}
		if cfg.Model.MaxTurns < len(tape.Turns) {
			return nil, errors.New("custom replay model.max_turns is less than the recorded Tape turn count")
		}
	}
	if _, err := jiuwenReplayPromptContext(cfg, tape); err != nil {
		return nil, err
	}
	return tape, nil
}

// ValidateCloudReplay reads only the resolved profile, version catalog and Tape.
// It does not resolve environment variables, query upstream, open listeners,
// write run artifacts or construct a Runner. Successful validation is not proof
// that live native requests and tool outputs will match the Tape during replay.
func ValidateCloudReplay(profilePath, tapeOverride string, stdout io.Writer) error {
	cfg, err := config.LoadCloud(profilePath)
	if err != nil {
		return err
	}
	if tapeOverride != "" {
		cfg.Model.TapeFile, err = filepath.Abs(tapeOverride)
		if err != nil {
			return err
		}
	}
	tape, err := loadCloudReplay(cfg)
	if err != nil {
		return err
	}
	calls := 0
	for _, turn := range tape.Turns {
		calls += len(turn.Calls)
		if turn.Call != nil {
			calls++
		}
	}
	report := map[string]any{
		"schema_version": 1, "ok": true, "mode": "replay",
		"replay_policy": cfg.Model.ReplayPolicy, "timing": cfg.Model.Timing,
		"turns": len(tape.Turns), "tool_calls": calls,
		// This is the native Tape payload checksum, not the on-disk file hash.
		"tape_sha256":   tape.SHA256,
		"source_run_id": tape.Identity.RunID, "source_attempt_id": tape.Identity.AttemptID,
		"source_session_id": tape.Identity.SessionID,
	}
	if cfg.CustomPrompt != nil {
		report["prompt_sha256"] = cfg.CustomPrompt.SHA256
	}
	if cfg.Workload == "custom-prompt-v1" && cfg.AgentType == "jiuwenswarm" {
		report["prompt_context_protocol"] = "jiuwen-prompt-context-v2"
	}
	return json.NewEncoder(stdout).Encode(report)
}
