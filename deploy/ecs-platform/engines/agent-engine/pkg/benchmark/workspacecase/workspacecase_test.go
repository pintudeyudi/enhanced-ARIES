package workspacecase

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/runner"
)

type taskBenchmark struct{ prepared, evaluated bool }

func (b *taskBenchmark) Tasks(context.Context) ([]core.Task, error) { return nil, nil }
func (b *taskBenchmark) PrepareSandbox(context.Context, core.Task, runner.Sandbox) error {
	b.prepared = true
	return nil
}
func (b *taskBenchmark) Evaluate(context.Context, core.Task, runner.Sandbox, runner.EvaluationSandboxes) (core.Evaluation, error) {
	b.evaluated = true
	return core.Evaluation{Status: core.StatusSucceeded, VerifierStatus: core.StatusSucceeded, Score: 1}, nil
}

type taskSandbox struct {
	uploaded     []string
	manifest     string
	content      []byte
	failDownload bool
}

func (*taskSandbox) Connectivity() core.HarnessConnectivity { return core.HarnessConnectivity{} }
func (s *taskSandbox) Exec(_ context.Context, command core.Command) (core.CommandResult, error) {
	if command.Path == "python3" {
		return core.CommandResult{Stdout: s.manifest}, nil
	}
	return core.CommandResult{}, nil
}
func (s *taskSandbox) Upload(_ context.Context, _, destination string) error {
	s.uploaded = append(s.uploaded, destination)
	return nil
}
func (*taskSandbox) Download(context.Context, string, string) error {
	return errors.New("unbounded download must not be used")
}
func (s *taskSandbox) DownloadLimit(_ context.Context, _, destination string, bound int64) error {
	if s.failDownload {
		return errors.New("download transport failed")
	}
	if int64(len(s.content)) > bound {
		return errors.New("download bound exceeded")
	}
	return os.WriteFile(destination, s.content, 0600)
}

func makeTask(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	for _, name := range []string{"environment/input/source.txt", "environment/public/OUTPUT_CONTRACT.md", "tests/expected.json", "tests/make_reference.py", "environment/Dockerfile"} {
		file := filepath.Join(root, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(file, []byte(name), 0600); err != nil {
			t.Fatal(err)
		}
	}
	return root
}

func TestPublicPreparationDoesNotExposePrivateGrader(t *testing.T) {
	inner, sandbox := &taskBenchmark{}, &taskSandbox{}
	b, err := Wrap(inner, makeTask(t), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err := b.PrepareSandbox(context.Background(), core.Task{ID: "case-001"}, sandbox); err != nil {
		t.Fatal(err)
	}
	if !inner.prepared || len(sandbox.uploaded) != 2 {
		t.Fatalf("preparation: %+v", sandbox.uploaded)
	}
	if strings.Join(sandbox.uploaded, "\n") != "/workspace/input/source.txt\n/workspace/reference/OUTPUT_CONTRACT.md" {
		t.Fatalf("private or unexpected files: %+v", sandbox.uploaded)
	}
}

func TestCapturePreservesArtifactsAndDoesNotReplacePrivateScore(t *testing.T) {
	for _, mode := range []string{"success", "download-failure", "hash-mismatch", "path-escape"} {
		t.Run(mode, func(t *testing.T) {
			inner := &taskBenchmark{}
			b, err := Wrap(inner, makeTask(t), t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			content := []byte("actual candidate bytes")
			digest := sha256.Sum256(content)
			file := artifactFile{Path: "report.docx", Size: int64(len(content)), SHA256: hex.EncodeToString(digest[:])}
			if mode == "hash-mismatch" {
				file.SHA256 = strings.Repeat("0", 64)
			}
			if mode == "path-escape" {
				file.Path = "../outside.docx"
			}
			data, _ := json.Marshal(artifactManifest{SchemaVersion: 1, Complete: true, Files: []artifactFile{file}})
			sandbox := &taskSandbox{manifest: string(data), content: content, failDownload: mode == "download-failure"}
			result, err := b.Evaluate(context.Background(), core.Task{ID: "case-001"}, sandbox, nil)
			if !inner.evaluated || result.Score != 1 || result.VerifierStatus != core.StatusSucceeded {
				t.Fatalf("private grading skipped or replaced: %+v", result)
			}
			if (err != nil) != (mode != "success") {
				t.Fatalf("mode %s error %v", mode, err)
			}
			if (result.Artifact != nil) != (mode == "success") {
				t.Fatalf("invalid artifact completeness: %+v", result.Artifact)
			}
			if len(result.LogPaths) != 1 {
				t.Fatalf("capture manifest missing: %+v", result.LogPaths)
			}
			manifestBytes, readErr := os.ReadFile(result.LogPaths[0])
			if readErr != nil {
				t.Fatal(readErr)
			}
			var manifest artifactManifest
			if err := json.Unmarshal(manifestBytes, &manifest); err != nil {
				t.Fatal(err)
			}
			if manifest.Complete != (mode == "success") {
				t.Fatalf("manifest falsely complete: %s", manifestBytes)
			}
		})
	}
}

func TestPublicSymlinkIsNotUploaded(t *testing.T) {
	root := makeTask(t)
	if err := os.Symlink("../../tests/expected.json", filepath.Join(root, "environment/input/leak")); err != nil {
		t.Fatal(err)
	}
	if _, err := Wrap(&taskBenchmark{}, root, t.TempDir()); err == nil {
		t.Fatal("public symlink accepted")
	}
}
