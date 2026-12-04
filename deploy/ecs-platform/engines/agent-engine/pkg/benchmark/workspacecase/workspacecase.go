// Package workspacecase adapts imported office tasks to the existing benchmark
// lifecycle. The wrapped TerminalBench-format task retains its own private grader.
package workspacecase

import (
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"strings"
	"time"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/performance"
	"github.com/hyscale-lab/aries/pkg/runner"
)

const workdir = "/workspace"
const fileLimit int64 = 64 << 20
const totalLimit int64 = 512 << 20
const countLimit = 512

//go:embed inventory.py
var inventoryScript string

type publicFile struct{ source, destination string }

type Benchmark struct {
	runner.Benchmark
	files      []publicFile
	outputRoot string
}

// Wrap stages only the two public directories used by the imported task format.
// Dockerfiles, reference generators and tests are never supplied to the Agent.
func Wrap(inner runner.Benchmark, taskDir, outputRoot string) (*Benchmark, error) {
	if inner == nil || taskDir == "" || outputRoot == "" {
		return nil, errors.New("workspacecase requires a task benchmark, task directory and output root")
	}
	b := &Benchmark{Benchmark: inner, outputRoot: outputRoot}
	for _, mapping := range [][2]string{{"input", "input"}, {"public", "reference"}} {
		sourceRoot := filepath.Join(taskDir, "environment", mapping[0])
		info, err := os.Lstat(sourceRoot)
		if err != nil || !info.IsDir() {
			return nil, fmt.Errorf("workspacecase public directory %s missing or not a directory", mapping[0])
		}
		err = filepath.WalkDir(sourceRoot, func(source string, entry os.DirEntry, walkErr error) error {
			if walkErr != nil {
				return walkErr
			}
			if entry.IsDir() {
				return nil
			}
			info, err := entry.Info()
			if err != nil {
				return err
			}
			if !info.Mode().IsRegular() {
				return errors.New("workspacecase public inputs must be regular files")
			}
			relative, err := filepath.Rel(sourceRoot, source)
			if err != nil {
				return err
			}
			b.files = append(b.files, publicFile{source, path.Join(workdir, mapping[1], filepath.ToSlash(relative))})
			return nil
		})
		if err != nil {
			return nil, err
		}
	}
	return b, nil
}

func (b *Benchmark) PrepareSandbox(ctx context.Context, task core.Task, sandbox runner.Sandbox) error {
	if err := b.Benchmark.PrepareSandbox(ctx, task, sandbox); err != nil {
		return err
	}
	if err := execOK(ctx, sandbox, core.Command{Path: "/bin/rm", Args: []string{"-rf", "--", workdir + "/input", workdir + "/reference", workdir + "/output"}}); err != nil {
		return err
	}
	directories := []string{workdir + "/input", workdir + "/reference", workdir + "/output"}
	seen := map[string]bool{}
	for _, file := range b.files {
		dir := path.Dir(file.destination)
		if !seen[dir] {
			directories = append(directories, dir)
			seen[dir] = true
		}
	}
	if err := execOK(ctx, sandbox, core.Command{Path: "/bin/mkdir", Args: append([]string{"-p", "--"}, directories...)}); err != nil {
		return err
	}
	for _, file := range b.files {
		if err := sandbox.Upload(ctx, file.source, file.destination); err != nil {
			return fmt.Errorf("stage public task input: %w", err)
		}
	}
	return nil
}

type artifactFile struct {
	Path      string `json:"path"`
	Size      int64  `json:"size_bytes"`
	SHA256    string `json:"sha256"`
	LocalPath string `json:"local_path,omitempty"`
}
type artifactManifest struct {
	SchemaVersion int            `json:"schema_version"`
	Complete      bool           `json:"complete"`
	Files         []artifactFile `json:"files"`
	Error         string         `json:"error,omitempty"`
}

// Evaluate is called only after Runner's stop/revoke gate. Capture candidate
// originals before injecting tests; a capture error never skips the private grader.
func (b *Benchmark) Evaluate(ctx context.Context, task core.Task, sandbox runner.Sandbox, evaluators runner.EvaluationSandboxes) (core.Evaluation, error) {
	started := time.Now()
	captureCtx, span := performance.Begin(ctx, "candidate.capture")
	artifact, manifestPath, captureErr := b.capture(captureCtx, task, sandbox)
	span.End(captureErr)
	evaluation, err := b.Benchmark.Evaluate(ctx, task, sandbox, evaluators)
	evaluation.Duration = time.Since(started)
	evaluation.Artifact = artifact
	if manifestPath != "" {
		evaluation.LogPaths = append(evaluation.LogPaths, manifestPath)
	}
	combined := errors.Join(err, captureErr)
	if combined != nil {
		evaluation.Error = combined.Error()
	}
	return evaluation, combined
}

func (b *Benchmark) capture(ctx context.Context, task core.Task, sandbox runner.Sandbox) (artifact *core.ArtifactEvidence, manifestPath string, err error) {
	dir := filepath.Join(b.outputRoot, task.ID, "evaluation", "candidate")
	if err = os.MkdirAll(dir, 0700); err != nil {
		return
	}
	manifestPath = filepath.Join(dir, "manifest.json")
	manifest := artifactManifest{SchemaVersion: 1, Files: []artifactFile{}}
	defer func() {
		if err != nil {
			manifest.Complete = false
			manifest.Error = err.Error()
		}
		data, writeErr := json.MarshalIndent(manifest, "", "  ")
		if writeErr == nil {
			writeErr = os.WriteFile(manifestPath, append(data, '\n'), 0600)
		}
		if writeErr != nil {
			err = errors.Join(err, writeErr)
			artifact = nil
			return
		}
		if err == nil {
			digest := sha256.Sum256(append(data, '\n'))
			artifact = &core.ArtifactEvidence{ObservedAt: time.Now(), Path: manifestPath, SHA256: hex.EncodeToString(digest[:])}
		}
	}()
	downloader, ok := sandbox.(runner.LimitedDownloader)
	if !ok {
		err = errors.New("workspacecase requires bounded artifact downloads")
		return
	}
	result, execErr := sandbox.Exec(ctx, core.Command{Path: "python3", Args: []string{"-I", "-c", inventoryScript, workdir + "/output"}, Dir: "/", User: "root", OutputLimitBytes: 1 << 20})
	if execErr != nil {
		err = execErr
		return
	}
	if err = json.Unmarshal([]byte(result.Stdout), &manifest); err != nil {
		return
	}
	if result.ExitCode != 0 || !manifest.Complete || manifest.SchemaVersion != 1 || manifest.Error != "" || manifest.Files == nil || len(manifest.Files) > countLimit {
		err = errors.New("workspacecase output inventory incomplete: " + manifest.Error)
		return
	}
	seen := map[string]bool{}
	var total int64
	for index := range manifest.Files {
		file := &manifest.Files[index]
		digest, decodeErr := hex.DecodeString(file.SHA256)
		if file.Path == "." || path.IsAbs(file.Path) || path.Clean(file.Path) != file.Path || strings.HasPrefix(file.Path, "../") || strings.ContainsAny(file.Path, "\\\x00") || seen[file.Path] || file.Size < 0 || file.Size > fileLimit || decodeErr != nil || len(digest) != sha256.Size {
			err = errors.New("workspacecase invalid artifact entry")
			return
		}
		seen[file.Path] = true
		total += file.Size
		if total > totalLimit {
			err = errors.New("workspacecase output exceeds total download bound")
			return
		}
		file.LocalPath = filepath.Join(dir, "files", filepath.FromSlash(file.Path))
		if err = os.MkdirAll(filepath.Dir(file.LocalPath), 0700); err != nil {
			return
		}
		if err = downloader.DownloadLimit(ctx, workdir+"/output/"+file.Path, file.LocalPath, max(file.Size, 1)); err != nil {
			return
		}
		var stream *os.File
		stream, err = os.Open(file.LocalPath)
		if err != nil {
			return
		}
		hash := sha256.New()
		var count int64
		count, err = io.Copy(hash, stream)
		closeErr := stream.Close()
		err = errors.Join(err, closeErr)
		if err != nil {
			return
		}
		if count != file.Size || hex.EncodeToString(hash.Sum(nil)) != file.SHA256 {
			err = errors.New("workspacecase downloaded output differs from captured inventory")
			return
		}
	}
	return
}

func execOK(ctx context.Context, sandbox runner.Sandbox, command core.Command) error {
	result, err := sandbox.Exec(ctx, command)
	if err != nil {
		return err
	}
	if result.ExitCode != 0 {
		return fmt.Errorf("workspacecase preparation %s exited %d", command.Path, result.ExitCode)
	}
	return nil
}
