package codingcase

import (
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/performance"
	"github.com/hyscale-lab/aries/pkg/runner"
)

const WorkloadCustomPrompt = "custom-prompt-v1"
const customFileLimit = 64 << 20
const customTotalLimit = 128 << 20
const customCountLimit = 128

// CustomPrompt deliberately has no implicit coding or presentation verifier.
type CustomPrompt struct {
	Instruction string
	SHA256      string
	Evaluation  string
}

//go:embed custom_capture.py
var customCaptureScript string

type customManifest struct {
	SchemaVersion int        `json:"schema_version"`
	Complete      bool       `json:"complete"`
	Evaluation    string     `json:"evaluation,omitempty"`
	PromptSHA256  string     `json:"prompt_sha256,omitempty"`
	Files         []pptxFile `json:"files"`
	Error         string     `json:"error"`
}

func validateCustomPrompt(options Options) error {
	if options.Workload != WorkloadCustomPrompt {
		if options.CustomPrompt != nil {
			return errors.New("custom prompt cannot replace an existing scored workload instruction")
		}
		return nil
	}
	p := options.CustomPrompt
	if p == nil || p.Evaluation != "observation-only" || len(p.Instruction) > 8192 || strings.TrimSpace(p.Instruction) == "" || strings.ContainsRune(p.Instruction, 0) || !utf8.ValidString(p.Instruction) {
		return errors.New("custom prompt requires observation-only evaluation and 1..8192 non-NUL UTF-8 instruction bytes")
	}
	digest := sha256.Sum256([]byte(p.Instruction))
	if p.SHA256 != hex.EncodeToString(digest[:]) {
		return errors.New("custom prompt digest differs from exact instruction bytes")
	}
	return nil
}

func validateCustomManifest(manifest customManifest) error {
	if manifest.SchemaVersion != 1 || !manifest.Complete || manifest.Error != "" || manifest.Files == nil || len(manifest.Files) > customCountLimit {
		return errors.New("custom output inventory is incomplete, invalid or over its file count limit")
	}
	seen := make(map[string]bool)
	var total int64
	for _, file := range manifest.Files {
		digest, err := hex.DecodeString(file.SHA256)
		if file.Path == "" || file.Path == "." || path.IsAbs(file.Path) || path.Clean(file.Path) != file.Path || strings.HasPrefix(file.Path, "../") || strings.ContainsAny(file.Path, "\\\x00\r\n") || len(file.Path) > 1024 || seen[file.Path] || file.SizeBytes < 0 || file.SizeBytes > customFileLimit || err != nil || len(digest) != sha256.Size || file.SHA256 != strings.ToLower(file.SHA256) {
			return errors.New("custom output inventory has an unsafe path, duplicate, invalid digest or oversized file")
		}
		seen[file.Path] = true
		total += file.SizeBytes
	}
	if total > customTotalLimit {
		return errors.New("custom output exceeds 128 MiB capture limit")
	}
	return nil
}

// captureCustomPrompt runs only behind the Runner's confirmed stop/revoke gate.
// It inventories outputs but never interprets a completed harness as proof of
// task correctness, and does not allocate a verifier sandbox.
func (b *Benchmark) captureCustomPrompt(ctx context.Context, task core.Task, sandbox runner.Sandbox) (evaluation core.Evaluation, err error) {
	started := time.Now()
	evaluation.Status, evaluation.VerifierStatus = core.StatusNotEnabled, core.StatusNotNeeded
	defer func() {
		evaluation.Duration = time.Since(started)
		if err != nil {
			evaluation.Status, evaluation.Error = core.StatusFailed, err.Error()
		}
	}()
	if err = b.validateTask(task); err != nil {
		return
	}
	downloader, ok := sandbox.(runner.LimitedDownloader)
	if !ok || sandbox == nil {
		err = errors.New("custom prompt requires bounded output downloads")
		return
	}
	dir, dirErr := b.artifactDirectory(task.ID)
	if dirErr != nil {
		err = dirErr
		return
	}
	promptPath := filepath.Join(dir, "prompt.txt")
	if err = writeExclusive(promptPath, []byte(b.options.CustomPrompt.Instruction), 0o400); err != nil {
		return
	}
	evaluation.LogPaths = append(evaluation.LogPaths, promptPath)
	phaseCtx, phase := performance.Begin(ctx, "candidate.capture")
	defer func() { phase.End(err) }()
	result, captureErr := sandbox.Exec(phaseCtx, core.Command{Path: "python3", Args: []string{"-I", "-c", customCaptureScript, Workdir, verifierDir + "/custom-capture.json"}, Dir: "/", User: "root", OutputLimitBytes: 4096})
	if captureErr != nil {
		err = fmt.Errorf("capture custom output: %w", captureErr)
		return
	}
	capturePath := filepath.Join(dir, "capture.json")
	if err = downloader.DownloadLimit(phaseCtx, verifierDir+"/custom-capture.json", capturePath, reportLimit); err != nil {
		return
	}
	evaluation.LogPaths = append(evaluation.LogPaths, capturePath)
	data, readErr := readBoundedRegular(capturePath, reportLimit)
	if readErr != nil {
		err = readErr
		return
	}
	var manifest customManifest
	if err = json.Unmarshal(data, &manifest); err != nil {
		return
	}
	if err = validateCustomManifest(manifest); err != nil {
		return
	}
	if result.ExitCode != 0 {
		err = fmt.Errorf("custom inventory exited %d despite a complete manifest", result.ExitCode)
		return
	}
	for index := range manifest.Files {
		file := &manifest.Files[index]
		file.LocalPath = filepath.Join(dir, "files", filepath.FromSlash(file.Path))
		if err = os.MkdirAll(filepath.Dir(file.LocalPath), 0o700); err != nil {
			return
		}
		if err = downloader.DownloadLimit(phaseCtx, Workdir+"/"+file.Path, file.LocalPath, max(file.SizeBytes, 1)); err != nil {
			return
		}
		info, statErr := os.Lstat(file.LocalPath)
		if statErr != nil || !info.Mode().IsRegular() || info.Size() != file.SizeBytes {
			err = errors.Join(errors.New("custom output type or size changed after inventory"), statErr)
			return
		}
		fileData, fileErr := os.ReadFile(file.LocalPath)
		if fileErr != nil {
			err = fileErr
			return
		}
		digest := sha256.Sum256(fileData)
		if hex.EncodeToString(digest[:]) != file.SHA256 {
			err = errors.New("custom output SHA-256 changed after inventory")
			return
		}
		if err = os.Chmod(file.LocalPath, 0o400); err != nil {
			return
		}
		evaluation.LogPaths = append(evaluation.LogPaths, file.LocalPath)
	}
	// Overwrite all manifest authority fields from controller-owned configuration.
	manifest.Evaluation, manifest.PromptSHA256 = "observation-only", b.options.CustomPrompt.SHA256
	manifestData, marshalErr := json.MarshalIndent(manifest, "", "  ")
	if marshalErr != nil {
		err = marshalErr
		return
	}
	manifestPath := filepath.Join(dir, "manifest.json")
	if err = writeExclusive(manifestPath, manifestData, 0o400); err != nil {
		return
	}
	digest := sha256.Sum256(manifestData)
	evaluation.Artifact = &core.ArtifactEvidence{ObservedAt: time.Now(), Path: manifestPath, SHA256: hex.EncodeToString(digest[:])}
	evaluation.LogPaths = append(evaluation.LogPaths, manifestPath)
	return
}
