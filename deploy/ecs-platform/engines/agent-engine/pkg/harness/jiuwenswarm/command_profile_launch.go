package jiuwenswarm

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"path"
	"path/filepath"
	"strconv"
	"time"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/runner"
)

//go:embed profiling_launch.py
var profilingLaunchSource string

// The gate runs inside the original workload owner, after UID containment, and
// execs the original command in the same process once collectors have attached.
func prepareCommandProfileLaunch(ctx context.Context, sandbox runner.Sandbox, options CommandProfilingOptions, remoteDir, outputDir, runID, taskID, placement string, command core.Command) (*commandProfileCollection, core.Command) {
	if !options.active() {
		return nil, command
	}
	p := &commandProfileCollection{sandbox: sandbox, remoteDir: remoteDir, outputDir: filepath.Join(outputDir, "command-profile"),
		launchDir: remoteDir + "-launch", launchOptions: options, launchIdentity: [3]string{runID, taskID, placement}}
	payload, _ := json.Marshal(map[string]string{"launcher": profilingLaunchSource})
	result, err := sandbox.Exec(ctx, core.Command{Path: "python3", Args: []string{"-I", "-c", `import json,os,pathlib,sys
p=pathlib.Path(sys.argv[1]); assert p.parent==pathlib.Path('/var/tmp') and p.name.startswith('aries-jiuwen-') and p.name.endswith('-profile-launch')
p.mkdir(mode=0o755); os.chmod(p,0o755)
(p/'launcher.py').write_text(json.load(sys.stdin)['launcher']); os.chmod(p/'launcher.py',0o444)
fd=os.open(p/'target.json',os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600); os.fchown(fd,60000,60000); os.close(fd)`, p.launchDir},
		User: "root", Dir: "/", Stdin: payload, OutputLimitBytes: 4096})
	// A failed staging attempt may still own a partially created directory.
	p.launchStaged = true
	if err != nil || result.ExitCode != 0 {
		p.err = errors.New("profiling launch staging failed; native command runs without startup capture")
		p.write("controller-launch.json", map[string]any{"status": "unavailable", "reason": p.err.Error()})
		return p, command
	}
	command.Args = append([]string{"-I", path.Join(p.launchDir, "launcher.py"), "--directory", p.launchDir, "--timeout-seconds", "180", "--", command.Path}, command.Args...)
	command.Path = "python3"
	return p, command
}

func (p *commandProfileCollection) attachBeforeExec(ctx context.Context) error {
	if p == nil || p.err != nil {
		return ctx.Err()
	}
	wait, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	result, err := p.sandbox.Exec(wait, core.Command{Path: "python3", Args: []string{"-I", "-c", `import json,pathlib,sys,time
p=pathlib.Path(sys.argv[1])/'target.json'; end=time.monotonic()+25
while time.monotonic()<end:
 try:
  d=json.loads(p.read_text())
  if d.get('phase')=='waiting': print(json.dumps(d)); break
 except (FileNotFoundError,json.JSONDecodeError): pass
 time.sleep(.02)
else: raise TimeoutError('profiling launch target did not enter gate')`, p.launchDir}, User: "root", Dir: "/", OutputLimitBytes: 64 << 10})
	var target struct {
		PID        int         `json:"pid"`
		StartTicks json.Number `json:"start_ticks"`
		Phase      string      `json:"phase"`
	}
	if err != nil || result.ExitCode != 0 || json.Unmarshal([]byte(result.Stdout), &target) != nil || target.PID <= 1 || target.StartTicks == "" || target.Phase != "waiting" {
		p.err = errors.Join(p.err, errors.New("profiling launch gate identity unavailable"))
		return errors.Join(p.err, ctx.Err())
	}
	p.write("controller-launch-target.json", json.RawMessage(result.Stdout))
	launchDir, launchIdentity, options := p.launchDir, p.launchIdentity, p.launchOptions
	previousPaths := p.paths
	previousErr := p.err
	started := startCommandProfileAtLaunch(ctx, p.sandbox, options, target.PID, target.StartTicks.String(), p.remoteDir,
		filepath.Dir(p.outputDir), launchIdentity[0], launchIdentity[1], launchIdentity[2], launchDir)
	*p = *started
	p.err = errors.Join(previousErr, p.err)
	p.launchDir, p.launchStaged, p.launchOptions, p.launchIdentity = launchDir, true, options, launchIdentity
	p.paths = append(previousPaths, p.paths...)
	p.launchPID, p.launchStartTicks = target.PID, target.StartTicks.String()
	aborted := ctx.Err() != nil
	control, done := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
	defer done()
	args := []string{"-I", path.Join(p.launchDir, "launcher.py"), "release", "--directory", p.launchDir,
		"--pid", strconv.Itoa(target.PID), "--expected-start-ticks", target.StartTicks.String()}
	if aborted {
		args = append(args, "--abort")
	}
	release, releaseErr := p.sandbox.Exec(control, core.Command{Path: "python3", Args: args, User: "root", Dir: "/", OutputLimitBytes: 64 << 10})
	p.write("controller-launch-release.json", map[string]any{"exit_code": release.ExitCode, "aborted": aborted, "receipt": json.RawMessage(validJSON(release.Stdout))})
	if aborted {
		return ctx.Err()
	}
	if releaseErr != nil || release.ExitCode != 0 {
		return errors.New("profiling launch release unconfirmed")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	// Tool failures remain observation errors; they do not prevent native startup.
	return nil
}

func (p *commandProfileCollection) checkRuntimeIdentity(pid int, ticks string) error {
	if p != nil && p.launchPID != 0 && (p.launchPID != pid || p.launchStartTicks != ticks) {
		return errors.New("native runtime identity differs from profiling launch target")
	}
	if p != nil && p.launchPID != 0 {
		p.write("controller-runtime-ready.json", map[string]any{"schema_version": 1, "pid": pid, "start_ticks": ticks,
			"identity_matches_launch": true, "evidence": "runtime owner checked native health or prepared proof after readiness"})
	}
	return nil
}

func (p *commandProfileCollection) finishLaunch(ctx context.Context) (observationErr, cleanupErr error) {
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 15*time.Second)
	defer cancel()
	result, err := p.sandbox.Exec(cleanup, core.Command{Path: "python3", Args: []string{"-I", "-c", `import json,pathlib,sys
p=pathlib.Path(sys.argv[1]); assert p.parent==pathlib.Path('/var/tmp') and p.name.startswith('aries-jiuwen-') and p.name.endswith('-profile-launch')
out={}
for name in ('target.json','release.json'):
 f=p/name
 if f.exists():
  try: out[name]=json.loads(f.read_text())
  except json.JSONDecodeError: out[name]={'status':'incomplete'}
print(json.dumps(out))`, p.launchDir}, User: "root", Dir: "/", OutputLimitBytes: 64 << 10})
	if err != nil || result.ExitCode != 0 {
		return nil, errors.New("profiling launch evidence cleanup unconfirmed")
	}
	var receipt map[string]json.RawMessage
	if json.Unmarshal([]byte(result.Stdout), &receipt) != nil {
		observationErr = errors.New("profiling launch evidence unavailable")
	} else {
		for name, raw := range receipt {
			if name == "target.json" || name == "release.json" {
				observationErr = errors.Join(observationErr, p.write("launch-"+name, raw))
			}
		}
	}
	if observationErr != nil {
		return observationErr, errors.New("profiling launch evidence retained after export failure")
	}
	removed, removeErr := p.sandbox.Exec(cleanup, core.Command{Path: "python3", Args: []string{"-I", "-c", `import pathlib,shutil,sys
p=pathlib.Path(sys.argv[1]); assert p.parent==pathlib.Path('/var/tmp') and p.name.startswith('aries-jiuwen-') and p.name.endswith('-profile-launch')
if p.exists(): shutil.rmtree(p)`, p.launchDir}, User: "root", Dir: "/", OutputLimitBytes: 4096})
	if removeErr != nil || removed.ExitCode != 0 {
		return nil, errors.New("profiling launch private directory cleanup unconfirmed")
	}
	p.launchStaged = false
	return observationErr, nil
}
