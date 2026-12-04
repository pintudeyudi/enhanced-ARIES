package jiuwenswarm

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
	"strconv"
	"strings"
	"time"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/harness/internal/privatefiles"
	"github.com/hyscale-lab/aries/pkg/runner"
)

//go:embed command_profiler.py
var commandProfilerSource string

//go:embed profiling_tools.py
var profilingToolsSource string

type CommandProfilingOptions struct {
	Enabled         bool
	FrequencyHz     int
	CallGraph       string
	MaxFileBytes    int64
	ExternalHarness bool
	Tools           []CommandProfileTool
}

type CommandProfileTool struct {
	Name            string   `json:"name"`
	Enabled         *bool    `json:"enabled,omitempty"`
	Mode            string   `json:"mode,omitempty"`
	Scope           string   `json:"scope,omitempty"`
	Args            []string `json:"args,omitempty"`
	IntervalSeconds int      `json:"interval_seconds,omitempty"`
	Device          string   `json:"device,omitempty"`
	Script          string   `json:"script,omitempty"`
}

func (o CommandProfilingOptions) active() bool {
	if !o.Enabled {
		return false
	}
	if o.Tools == nil {
		return true
	}
	for _, tool := range o.Tools {
		if tool.Enabled == nil || *tool.Enabled {
			return true
		}
	}
	return false
}

func (o CommandProfilingOptions) pythonPerfRecord() bool {
	if !o.Enabled {
		return false
	}
	if o.Tools == nil {
		return true
	}
	for _, tool := range o.Tools {
		if tool.Name == "perf" && (tool.Enabled == nil || *tool.Enabled) && (tool.Mode == "" || tool.Mode == "record") {
			return true
		}
	}
	return false
}

func (o CommandProfilingOptions) externalCapabilities() []string {
	if !o.Enabled || !o.ExternalHarness {
		return nil
	}
	perf, ptrace := o.Tools == nil, o.Tools == nil
	for _, tool := range o.Tools {
		if tool.Enabled != nil && !*tool.Enabled {
			continue
		}
		switch tool.Name {
		case "perf":
			if tool.Mode == "" || tool.Mode == "record" || tool.Mode == "stat" {
				// Reading symbols from the dedicated runtime UID also needs ptrace access.
				perf, ptrace = true, true
			}
		case "strace":
			if (tool.Mode == "" || tool.Mode == "attach") && (tool.Scope == "" || tool.Scope == "runtime") {
				ptrace = true
			}
		case "numastat":
			if tool.Scope == "runtime" && (tool.Mode == "" || tool.Mode == "snapshot" || tool.Mode == "periodic") {
				ptrace = true
			}
		case "pidstat":
			// The native -d report reads protected /proc/PID/io, including with -p ALL.
			if tool.Mode == "" {
				ptrace = true
			}
		}
	}
	var capabilities []string
	if perf {
		capabilities = append(capabilities, "PERFMON")
	}
	if ptrace {
		capabilities = append(capabilities, "SYS_PTRACE")
	}
	return capabilities
}

type commandProfileCollection struct {
	sandbox              runner.Sandbox
	remoteDir, outputDir string
	staged, finished     bool
	stopAttempts         int
	paths                []string
	err                  error
	maxFileBytes         int64
	launchDir            string
	launchStaged         bool
	launchOptions        CommandProfilingOptions
	launchIdentity       [3]string
	launchPID            int
	launchStartTicks     string
}

type profileArtifact struct {
	Path   string `json:"path"`
	Bytes  int64  `json:"bytes"`
	SHA256 string `json:"sha256"`
	Status string `json:"status,omitempty"`
}

// Raw recordings can exceed the small tmpfs commonly mounted at /run. Keep
// profiling storage on the writable disk without moving the native runtime.
func commandProfileDirectory(runtimeDir string) string {
	return path.Join("/var/tmp", path.Base(runtimeDir)+"-profile")
}

// The profiler is root-owned outside the workload group. It observes native
// processes without becoming their parent or intercepting their output.
func startCommandProfile(ctx context.Context, sandbox runner.Sandbox, options CommandProfilingOptions, pid int, startTicks, remoteDir, outputDir, runID, taskID, placement string) *commandProfileCollection {
	return startCommandProfileAtLaunch(ctx, sandbox, options, pid, startTicks, remoteDir, outputDir, runID, taskID, placement, "")
}

func startCommandProfileAtLaunch(ctx context.Context, sandbox runner.Sandbox, options CommandProfilingOptions, pid int, startTicks, remoteDir, outputDir, runID, taskID, placement, launchDir string) *commandProfileCollection {
	p := &commandProfileCollection{sandbox: sandbox, remoteDir: remoteDir, outputDir: filepath.Join(outputDir, "command-profile")}
	if !options.active() {
		p.finished = true
		return p
	}
	ctx, cancel := context.WithTimeout(ctx, 180*time.Second)
	defer cancel()
	if options.FrequencyHz == 0 {
		options.FrequencyHz = 99
	}
	if options.CallGraph == "" {
		options.CallGraph = "fp"
	}
	if options.MaxFileBytes == 0 {
		options.MaxFileBytes = 2 << 30
	}
	p.maxFileBytes = options.MaxFileBytes
	if pid <= 1 || startTicks == "" || options.FrequencyHz < 1 || (options.CallGraph != "fp" && options.CallGraph != "dwarf") {
		p.err = errors.New("command profiling target identity or configuration is unavailable")
		p.write("controller-start.json", map[string]any{"status": "unavailable", "reason": p.err.Error()})
		return p
	}
	domain := "sandbox"
	if _, ok := sandbox.(*agentContainer); ok {
		domain = "ecs"
	}
	identity := map[string]string{"run_id": runID, "task_id": taskID, "attempt_id": runID + "/" + taskID, "placement": placement, "execution_domain": domain}
	if identified, ok := sandbox.(interface{ ID() string }); ok {
		identity["sandbox_id"] = identified.ID()
	}
	config := map[string]any{"max_file_bytes": options.MaxFileBytes, "identity": identity}
	if options.Tools != nil {
		config["tools"] = options.Tools
	}
	payload, err := json.Marshal(map[string]any{"files": map[string]string{"collector.py": commandProfilerSource, "profiling_tools.py": profilingToolsSource}, "config": config})
	if err != nil {
		p.err = err
		return p
	}
	stage, err := sandbox.Exec(ctx, core.Command{Path: "python3", Args: []string{"-I", "-c", `import json,os,pathlib,sys
p=pathlib.Path(sys.argv[1]); assert p.parent==pathlib.Path('/var/tmp') and p.name.startswith('aries-jiuwen-') and p.name.endswith('-profile')
p.mkdir(mode=0o700); data=json.load(sys.stdin)
for name,body in data['files'].items():
 assert name in ('collector.py','profiling_tools.py'); (p/name).write_text(body); os.chmod(p/name,0o600)
(p/'config.json').write_text(json.dumps(data['config'])); os.chmod(p/'config.json',0o600)`, remoteDir},
		User: "root", Dir: "/", Stdin: payload, OutputLimitBytes: 4096})
	if err != nil || stage.ExitCode != 0 {
		p.err = errors.New("command profiling staging failed")
		p.write("controller-start.json", map[string]any{"status": "unavailable", "reason": p.err.Error()})
		return p
	}
	p.staged = true
	args := []string{"-I", path.Join(remoteDir, "collector.py"), "start", "--pid", strconv.Itoa(pid), "--expected-start-ticks", startTicks,
		"--output", remoteDir, "--run-id", runID, "--task-id", taskID, "--placement", placement,
		"--frequency-hz", strconv.Itoa(options.FrequencyHz), "--call-graph", options.CallGraph, "--config", path.Join(remoteDir, "config.json"), "--compact-receipt"}
	if launchDir != "" {
		args = append(args, "--launch-directory", launchDir, "--startup-ready-timeout-seconds", "30")
	}
	began := time.Now()
	result, execErr := sandbox.Exec(ctx, core.Command{Path: "python3", Args: args, User: "root", Dir: "/", OutputLimitBytes: 64 << 10})
	var receipt map[string]any
	decodeErr := json.Unmarshal([]byte(result.Stdout), &receipt)
	p.write("controller-start.json", map[string]any{"identity": identity, "rpc_duration_ns": time.Since(began).Nanoseconds(), "exit_code": result.ExitCode, "receipt": receipt})
	if execErr != nil || decodeErr != nil || result.ExitCode != 0 || (receipt["session_state"] != "collecting" && receipt["status"] != "collecting") {
		p.err = errors.Join(p.err, errors.New("command profiling session startup is unconfirmed; inspect collector evidence"))
	} else if receipt["status"] == "partial" {
		p.err = errors.Join(p.err, errors.New("command profiling session started with incomplete tool coverage; inspect collector evidence"))
	}
	return p
}

func (p *commandProfileCollection) write(name string, value any) error {
	raw, err := json.MarshalIndent(value, "", "  ")
	if err == nil {
		err = privatefiles.WriteArtifact(filepath.Join(p.outputDir, name), raw)
	}
	if err == nil {
		p.paths = append(p.paths, filepath.Join(p.outputDir, name))
	}
	p.err = errors.Join(p.err, err)
	return err
}

// Profiling flush/export has its own budget; it cannot consume the short native
// trace download allowance or silently turn a collector leak into successful Stop.
func (p *commandProfileCollection) finish(ctx context.Context) (paths []string, observationErr, cleanupErr error) {
	if p.finished {
		if p.launchStaged {
			observationErr, cleanupErr = p.finishLaunch(ctx)
			paths, p.paths = p.paths, nil
			return paths, observationErr, cleanupErr
		}
		return nil, nil, nil
	}
	defer func() { paths = append(paths, p.paths...); p.paths = nil }()
	defer func() {
		if p.finished && p.launchStaged {
			observation, cleanup := p.finishLaunch(ctx)
			observationErr = errors.Join(observationErr, observation)
			cleanupErr = errors.Join(cleanupErr, cleanup)
		}
	}()
	if !p.staged {
		p.finished = true
		return nil, p.err, nil
	}
	p.stopAttempts++
	stop, cancel := context.WithTimeout(context.WithoutCancel(ctx), 300*time.Second)
	result, err := p.sandbox.Exec(stop, core.Command{Path: "python3", Args: []string{"-I", path.Join(p.remoteDir, "collector.py"), "stop", "--output", p.remoteDir, "--compact-receipt"}, User: "root", Dir: "/", OutputLimitBytes: 64 << 10})
	cancel()
	var receipt struct {
		Status           string `json:"status"`
		CollectorStopped bool   `json:"collector_stopped"`
		PerfStopped      bool   `json:"perf_stopped"`
		ToolsStopped     *bool  `json:"tools_stopped"`
	}
	decodeErr := json.Unmarshal([]byte(result.Stdout), &receipt)
	stopFile := "controller-stop.json"
	if p.stopAttempts > 1 {
		stopFile = fmt.Sprintf("controller-stop-%d.json", p.stopAttempts)
	}
	p.write(stopFile, map[string]any{"exit_code": result.ExitCode, "receipt": json.RawMessage(validJSON(result.Stdout))})
	toolsStopped := receipt.PerfStopped
	if receipt.ToolsStopped != nil {
		toolsStopped = *receipt.ToolsStopped
	}
	stopped := err == nil && decodeErr == nil && receipt.CollectorStopped && toolsStopped
	if !stopped {
		cleanupErr = errors.New("command profiler termination is unconfirmed")
	}
	if err != nil || decodeErr != nil || result.ExitCode != 0 || receipt.Status != "completed" {
		p.err = errors.Join(p.err, errors.New("command profile capture or decode incomplete; inspect collector evidence"))
	}
	export, done := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Minute)
	defer done()
	listing, listErr := p.sandbox.Exec(export, core.Command{Path: "python3", Args: []string{"-I", "-c", `import hashlib,json,pathlib,sys
p=pathlib.Path(sys.argv[1]); names=[]
for f in sorted(p.rglob('*')):
 if not f.is_file() or f.is_symlink() or '__pycache__' in f.parts: continue
 n=f.relative_to(p).as_posix()
 if n in ('collector.py','profiling_tools.py','config.json') or f.name.startswith('.') or f.name.endswith('.tmp'): continue
 h=hashlib.sha256()
 with f.open('rb') as src:
  for chunk in iter(lambda:src.read(1024*1024),b''): h.update(chunk)
 names.append({'path':n,'bytes':f.stat().st_size,'sha256':h.hexdigest()})
print(json.dumps(names))`, p.remoteDir}, User: "root", Dir: "/", OutputLimitBytes: 4 << 20})
	var files []profileArtifact
	if listErr != nil || listing.ExitCode != 0 || json.Unmarshal([]byte(listing.Stdout), &files) != nil {
		p.err = errors.Join(p.err, errors.New("command profiling artifact listing failed"))
	} else if downloader, ok := p.sandbox.(runner.LimitedDownloader); ok {
		for i := range files {
			file := &files[i]
			name := file.Path
			file.Status = "failed"
			if name == "." || path.IsAbs(name) || path.Clean(name) != name || strings.HasPrefix(name, "../") || strings.Contains(name, "\\") {
				p.err = errors.Join(p.err, errors.New("invalid profiling artifact name"))
				continue
			}
			if file.Bytes < 0 || file.Bytes > p.maxFileBytes {
				p.err = errors.Join(p.err, fmt.Errorf("profiling artifact %s exceeds configured transfer limit", name))
				continue
			}
			localRoot := p.outputDir
			if p.stopAttempts > 1 {
				localRoot = filepath.Join(localRoot, fmt.Sprintf("stop-attempt-%d", p.stopAttempts))
			}
			local := filepath.Join(localRoot, filepath.FromSlash(name))
			if mkdirErr := privatefiles.EnsureDirectory(filepath.Dir(local)); mkdirErr != nil {
				p.err = errors.Join(p.err, mkdirErr)
				continue
			}
			if downloadErr := p.downloadArtifact(export, downloader, *file, local); downloadErr != nil {
				p.err = errors.Join(p.err, fmt.Errorf("command profiling export %s failed: %w", name, downloadErr))
			} else if checkErr := checkProfileArtifact(local, *file); checkErr != nil {
				p.err = errors.Join(p.err, checkErr)
			} else {
				file.Status = "exported"
				paths = append(paths, local)
			}
		}
	} else {
		p.err = errors.Join(p.err, errors.New("bounded command profiling download unsupported"))
	}
	manifestName := "export-manifest.json"
	if p.stopAttempts > 1 {
		manifestName = fmt.Sprintf("export-manifest-%d.json", p.stopAttempts)
	}
	p.write(manifestName, map[string]any{"schema_version": 1, "collector_stopped": stopped, "artifact_root": func() string {
		if p.stopAttempts > 1 {
			return fmt.Sprintf("stop-attempt-%d", p.stopAttempts)
		}
		return "."
	}(), "files": files})
	if p.stopAttempts == 1 {
		readme := []byte("# ARIES profiling raw artifacts\n\nStart with COMMANDS.md for complete observed commands and command-index.json for ToolCall/process identities, original timing boundaries and perf task-event selectors. For stop retries, use the highest numbered command-navigation-N.json; earlier indexes remain unchanged.\nprofile-index.json records the capture identity, scope, tool configuration, clocks and outcomes.\nexport-manifest.json records file sizes, SHA-256 and transfer status.\nTool subdirectories contain native output and stderr. Related ToolCall/process lifecycle evidence remains in this attempt's existing native evidence files.\nA domain is ECS or Sandbox; their PIDs and monotonic clocks are independent.\nNo performance analysis or flame graphs are generated. Missing, unsupported, partial and zero-event captures are distinct.\nUse the recorded tool version to read binary artifacts. perf.script, when present, was decoded against the Guest environment before deletion; it does not guarantee complete re-symbolization of perf.data.\n")
		if writeErr := privatefiles.WriteArtifact(filepath.Join(p.outputDir, "README.md"), readme); writeErr != nil {
			p.err = errors.Join(p.err, writeErr)
		} else {
			paths = append(paths, filepath.Join(p.outputDir, "README.md"))
		}
	}
	indexPaths, indexErr := p.writeCommandIndex()
	paths = append(paths, indexPaths...)
	p.err = errors.Join(p.err, indexErr)
	if stopped {
		removed, removeErr := p.sandbox.Exec(export, core.Command{Path: "python3", Args: []string{"-I", "-c", `import pathlib,shutil,sys
p=pathlib.Path(sys.argv[1]); assert p.parent==pathlib.Path('/var/tmp') and p.name.startswith('aries-jiuwen-') and p.name.endswith('-profile'); shutil.rmtree(p)`, p.remoteDir}, User: "root", Dir: "/", OutputLimitBytes: 4096})
		if removeErr != nil || removed.ExitCode != 0 {
			cleanupErr = errors.New("command profiling private runtime cleanup is unconfirmed")
		} else {
			p.finished = true
		}
	}
	return paths, p.err, cleanupErr
}

// Adapter responses remain bounded while the captured file keeps its original
// size. Neither controller nor adapter needs the whole file in memory.
func (p *commandProfileCollection) downloadArtifact(ctx context.Context, downloader runner.LimitedDownloader, file profileArtifact, destination string) error {
	const chunkBytes int64 = 64 << 20
	if file.Bytes <= chunkBytes {
		return downloader.DownloadLimit(ctx, path.Join(p.remoteDir, file.Path), destination, chunkBytes)
	}
	out, err := os.CreateTemp(filepath.Dir(destination), ".profile-download-")
	if err != nil {
		return err
	}
	defer out.Close()
	defer os.Remove(out.Name())
	part, err := os.CreateTemp(filepath.Dir(destination), ".profile-part-")
	if err != nil {
		return err
	}
	partName := part.Name()
	if err := part.Close(); err != nil {
		os.Remove(partName)
		return err
	}
	defer os.Remove(partName)
	for offset := int64(0); offset < file.Bytes; {
		length := min(chunkBytes, file.Bytes-offset)
		result, err := p.sandbox.Exec(ctx, core.Command{Path: "python3", User: "root", Dir: "/", OutputLimitBytes: 4096,
			Args: []string{"-I", "-c", `import pathlib,sys
root=pathlib.Path(sys.argv[1]); source=root/sys.argv[2]; offset=int(sys.argv[3]); size=int(sys.argv[4])
with source.open('rb') as src, (root/'.export-part').open('wb') as dst:
 src.seek(offset); remaining=size
 while remaining:
  data=src.read(min(1024*1024,remaining))
  if not data: raise IOError('captured file ended before declared size')
  dst.write(data); remaining-=len(data)
`, p.remoteDir, file.Path, strconv.FormatInt(offset, 10), strconv.FormatInt(length, 10)}})
		if err != nil {
			return err
		}
		if result.ExitCode != 0 {
			return errors.New("profiling artifact range preparation failed")
		}
		if err := downloader.DownloadLimit(ctx, path.Join(p.remoteDir, ".export-part"), partName, chunkBytes); err != nil {
			return err
		}
		part, err := os.Open(partName)
		if err != nil {
			return err
		}
		n, copyErr := io.Copy(out, io.LimitReader(part, length+1))
		closeErr := part.Close()
		if copyErr != nil || closeErr != nil {
			return errors.Join(copyErr, closeErr)
		}
		if n != length {
			return errors.New("profiling artifact range size differs from capture")
		}
		offset += length
	}
	if err := out.Sync(); err != nil {
		return err
	}
	if err := out.Close(); err != nil {
		return err
	}
	if err := checkProfileArtifact(out.Name(), file); err != nil {
		return err
	}
	return os.Rename(out.Name(), destination)
}

func checkProfileArtifact(local string, expected profileArtifact) error {
	f, err := os.Open(local)
	if err != nil {
		return err
	}
	defer f.Close()
	h := sha256.New()
	n, err := io.Copy(h, f)
	if err != nil {
		return err
	}
	if n != expected.Bytes || hex.EncodeToString(h.Sum(nil)) != expected.SHA256 {
		return fmt.Errorf("profiling export %s differs from captured bytes", expected.Path)
	}
	return nil
}

func validJSON(raw string) []byte {
	if json.Valid([]byte(raw)) {
		return []byte(raw)
	}
	return []byte("null")
}
