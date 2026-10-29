package codingcase

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/hyscale-lab/aries/pkg/core"
)

func customTask(t *testing.T) (*Benchmark, core.Task) {
	t.Helper()
	instruction := "  请制作7页文件系统主题PPT，并保存项目文件。\n"
	digest := sha256.Sum256([]byte(instruction))
	prompt := &CustomPrompt{Instruction: instruction, SHA256: hex.EncodeToString(digest[:]), Evaluation: "observation-only"}
	b, err := New(Options{Workload: WorkloadCustomPrompt, CustomPrompt: prompt, Template: "template", OutputDir: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	prompt.Instruction = "mutated after construction"
	tasks, err := b.Tasks(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if tasks[0].Instruction != instruction {
		t.Fatal("custom prompt was changed or aliased")
	}
	return b, tasks[0]
}

func TestCustomPromptPreservesInstructionAndNoCodingFixture(t *testing.T) {
	b, task := customTask(t)
	sandbox := newFakeSandbox()
	if err := b.PrepareSandbox(context.Background(), task, sandbox); err != nil {
		t.Fatal(err)
	}
	if len(sandbox.uploaded) != 1 || string(sandbox.uploaded[Workdir+"/README.md"]) != task.Instruction || sandbox.finalizeCalls != 0 {
		t.Fatal("custom task contains coding fixture or changed prompt")
	}
	occurrence, err := b.ForTask(task.ID, "custom-occurrence")
	if err != nil {
		t.Fatal(err)
	}
	tasks, err := occurrence.Tasks(context.Background())
	if err != nil || tasks[0].Instruction != task.Instruction {
		t.Fatal("occurrence changed instruction")
	}
}

func TestCustomPromptCaptureDoesNotClaimQualityOrStartVerifier(t *testing.T) {
	for _, empty := range []bool{false, true} {
		b, task := customTask(t)
		sandbox := newFakeSandbox()
		manifest := customManifest{SchemaVersion: 1, Complete: true, Files: []pptxFile{}}
		if !empty {
			for _, name := range []string{"deck.pptx", "output/result.json", "zero.txt"} {
				data := []byte("synthetic bytes, not a valid presentation")
				if name == "zero.txt" {
					data = []byte{}
				}
				digest := sha256.Sum256(data)
				manifest.Files = append(manifest.Files, pptxFile{Path: name, SizeBytes: int64(len(data)), SHA256: hex.EncodeToString(digest[:])})
				sandbox.files[Workdir+"/"+name] = data
			}
		}
		capture, err := json.Marshal(manifest)
		if err != nil {
			t.Fatal(err)
		}
		sandbox.files[verifierDir+"/custom-capture.json"] = capture
		fresh := &freshFactory{sandbox: newFakeSandbox()}
		evaluation, err := b.Evaluate(context.Background(), task, sandbox, fresh)
		if err != nil {
			t.Fatal(err)
		}
		if fresh.calls != 0 || evaluation.Status != core.StatusNotEnabled || evaluation.VerifierStatus != core.StatusNotNeeded || evaluation.Score != 0 || evaluation.Reward != 0 || evaluation.Artifact == nil {
			t.Fatalf("observation falsely graded or unbounded: %+v", evaluation)
		}
		data, err := os.ReadFile(evaluation.Artifact.Path)
		if err != nil {
			t.Fatal(err)
		}
		digest := sha256.Sum256(data)
		if hex.EncodeToString(digest[:]) != evaluation.Artifact.SHA256 {
			t.Fatal("manifest digest differs")
		}
		var actual customManifest
		if err := json.Unmarshal(data, &actual); err != nil {
			t.Fatal(err)
		}
		if actual.Files == nil || len(actual.Files) != len(manifest.Files) || actual.Evaluation != "observation-only" || actual.PromptSHA256 != b.options.CustomPrompt.SHA256 {
			t.Fatal("controller manifest missing identity or capture evidence")
		}
		prompt, err := os.ReadFile(filepath.Join(filepath.Dir(evaluation.Artifact.Path), "prompt.txt"))
		if err != nil || string(prompt) != task.Instruction {
			t.Fatal("immutable prompt evidence differs")
		}
		for _, file := range actual.Files {
			if !strings.HasPrefix(file.LocalPath, filepath.Join(filepath.Dir(evaluation.Artifact.Path), "files")+string(os.PathSeparator)) {
				t.Fatal("output escaped artifact subtree")
			}
		}
	}
}

func TestCustomPromptRejectsIncompleteUnsafeOrChangedArtifacts(t *testing.T) {
	for _, failure := range []string{"incomplete", "traversal", "duplicate", "oversize", "changed", "missing"} {
		t.Run(failure, func(t *testing.T) {
			b, task := customTask(t)
			sandbox := newFakeSandbox()
			data := []byte("content")
			digest := sha256.Sum256(data)
			file := pptxFile{Path: "result.txt", SizeBytes: int64(len(data)), SHA256: hex.EncodeToString(digest[:])}
			manifest := customManifest{SchemaVersion: 1, Complete: true, Files: []pptxFile{file}}
			sandbox.files[Workdir+"/result.txt"] = data
			switch failure {
			case "incomplete":
				manifest.Complete = false
			case "traversal":
				manifest.Files[0].Path = "../outside.txt"
			case "duplicate":
				manifest.Files = append(manifest.Files, file)
			case "oversize":
				manifest.Files[0].SizeBytes = customFileLimit + 1
			case "changed":
				sandbox.files[Workdir+"/result.txt"] = []byte("mutated")
			case "missing":
				delete(sandbox.files, Workdir+"/result.txt")
			}
			capture, _ := json.Marshal(manifest)
			sandbox.files[verifierDir+"/custom-capture.json"] = capture
			evaluation, err := b.Evaluate(context.Background(), task, sandbox, nil)
			if err == nil || evaluation.Status != core.StatusFailed || evaluation.Artifact != nil {
				t.Fatalf("invalid capture accepted: %+v %v", evaluation, err)
			}
		})
	}
}
