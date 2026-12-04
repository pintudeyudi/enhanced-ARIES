package sandboxprocess

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"strings"
	"testing"

	"github.com/hyscale-lab/aries/pkg/core"
)

func TestDedicatedUIDSelectionPreservesStopAndNoResourceClaims(t *testing.T) {
	s := &sandboxStub{stopResult: core.CommandResult{Stdout: "ARIES_GROUP_EMPTY\n"}}
	g, err := NewUID(context.Background(), s, "/workspace")
	if err != nil {
		t.Fatal(err)
	}
	if g.CgroupPath() != "" || g.ContainmentMode() != "dedicated_uid" || s.calls[0].Args[2] != UIDControlScript {
		t.Fatal("UID mode was not explicit")
	}
	c, err := g.Command(core.Command{Path: "python3", Args: []string{"literal ; $argument"}})
	if err != nil || c.Args[2] != UIDControlScript || c.Args[4] != g.ControlDir() {
		t.Fatalf("wrong admission boundary: %v", err)
	}
	if raw, err := g.ReadResources(context.Background()); raw != nil || !errors.Is(err, ErrUnsupported) {
		t.Fatal("UID mode fabricated cgroup measurements")
	}
	if len(s.calls) != 1 {
		t.Fatal("unsupported counters caused a guest call")
	}
	s.stopResult.Stdout = ""
	if err := g.Stop(context.Background()); err == nil {
		t.Fatal("missing positive stop receipt accepted")
	}
	s.stopResult.Stdout = "ARIES_GROUP_EMPTY\n"
	if err := g.Stop(context.Background()); err != nil {
		t.Fatal(err)
	}
	if s.calls[2].Args[2] != UIDControlScript {
		t.Fatal("stop switched containment implementation")
	}
	if err := g.Stop(context.Background()); err != nil || len(s.calls) != 3 {
		t.Fatal("confirmed stop repeated")
	}
	s2 := &sandboxStub{prepareCode: 1}
	if partial, err := NewUID(context.Background(), s2, "/workspace"); partial == nil || !errors.Is(err, ErrUnsupported) {
		t.Fatal("partial UID ownership lost")
	}
}

func TestUIDControllerAdmissionAndTerminalEvidence(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Skip("root-owned admission fixture requires root")
	}
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 unavailable")
	}
	// Unit fixture intercepts privilege/signal effects; real kernel behavior is
	// separately validated on the fixed three-cloud templates.
	probe := `import contextlib,fcntl,io,os,pathlib,sys,tempfile,types
ns={'__name__':'uid_fixture'}
exec(sys.stdin.read(),ns)
scan=ns['members']
with tempfile.TemporaryDirectory() as root:
 control=pathlib.Path(root)/'control';control.mkdir();(control/'lock').touch()
 owner=pathlib.Path(root)/'owner';ns['OWNER']=owner
 ns['trusted']=lambda p:None
 fake=types.SimpleNamespace(geteuid=lambda:0,path=os.path,chdir=lambda d:None)
 ns['os']=fake
 run=ns['group_control'];path=str(control)
 (control/'claim-attempted').touch()
 try:run('stop',path,'')
 except RuntimeError as error:assert 'disappeared' in str(error)
 else:raise AssertionError('lost owner accepted')
 owner.write_text('another-controller');owner.chmod(0o600)
 # Ownership validation itself is root-only; the ECS test runs as root.
 try:run('stop',path,'')
 except RuntimeError as error:assert 'another controller' in str(error)
 else:raise AssertionError('foreign owner accepted')
 owner.write_text(path)
 seen=[]
 def locked():
  with (control/'lock').open('r+') as lock:
   try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
   except BlockingIOError:return
   raise AssertionError('privilege drop outside admission lock')
 def drop():locked();seen.append('dropped')
 ns['drop_identity']=drop
 class Executed(Exception):pass
 def execute(path,args,env):
  with (control/'lock').open('r+') as lock:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  assert seen==['dropped'] and args==['program','literal ; $arg'];raise Executed()
 fake.execvpe=execute
 spec=lambda:{'dir':'/workspace','path':'program','args':['literal ; $arg']}
 try:run('exec',path,'',spec)
 except Executed:pass
 else:raise AssertionError('command did not execute')
 (control/'revoked').write_text('closed');seen.clear()
 try:run('exec',path,'',spec)
 except RuntimeError as error:assert 'revoked' in str(error)
 else:raise AssertionError('revoked admission accepted')
 assert not seen
 (control/'revoked').unlink()
 def failed_drop():locked();raise OSError('drop failed')
 ns['drop_identity']=failed_drop
 try:run('exec',path,'',spec)
 except OSError:pass
 else:raise AssertionError('failed privilege drop accepted')
 # A present process, including a zombie leader, must prevent confirmation.
 ns['members']=lambda:[123]
 ticks=iter([0,11]);ns['time']=types.SimpleNamespace(monotonic=lambda:next(ticks),sleep=lambda _:None)
 output=io.StringIO()
 try:
  with contextlib.redirect_stdout(output):run('stop',path,'')
 except TimeoutError:pass
 else:raise AssertionError('remaining process accepted')
 assert output.getvalue()=='' and not (control/'termination.json').exists()
 ns['members']=lambda:[];ns['time']=types.SimpleNamespace(monotonic=lambda:0)
 with contextlib.redirect_stdout(output):run('stop',path,'')
 assert output.getvalue()=='ARIES_GROUP_EMPTY\n'
 import json
 assert json.loads((control/'termination.json').read_text())['remaining_processes']==0
 # Scan every UID column, retain zombies, ignore only genuine disappearance.
 original_pathlib=ns['pathlib'];original_status=ns['process_status']
 ns['pathlib']=types.SimpleNamespace(Path=lambda p:types.SimpleNamespace(iterdir=lambda:[types.SimpleNamespace(name='123')]))
 ns['process_status']=lambda p:({'State':'Z'},[0,0,60000,0])
 assert scan()==[123]
 def unavailable(p):raise PermissionError('unreadable process identity')
 ns['process_status']=unavailable
 try:scan()
 except PermissionError:pass
 else:raise AssertionError('unreadable process hidden')
 def disappeared(p):raise FileNotFoundError()
 ns['process_status']=disappeared
 assert scan()==[]
 ns['pathlib']=original_pathlib;ns['process_status']=original_status
`
	command := exec.Command(python, "-I", "-c", probe)
	command.Stdin = strings.NewReader(UIDControlScript)
	if output, err := command.CombinedOutput(); err != nil {
		t.Fatalf("UID admission/stop contract: %s %v", output, err)
	}
}

func TestUIDStopENOSPCPreservesCleanupAndIsolationBoundary(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Skip("root-owned admission fixture requires root")
	}
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Fatal(err)
	}
	probe := `import builtins,contextlib,errno,fcntl,io,json,os,pathlib,sys,tempfile,types
from unittest.mock import patch
ns={'__name__':'uid_enospc_fixture'}
exec(sys.stdin.read(),ns)
with tempfile.TemporaryDirectory() as root:
 control=pathlib.Path(root)/'control';control.mkdir();(control/'lock').touch()
 owner=pathlib.Path(root)/'owner';owner.write_text(str(control));owner.chmod(0o600)
 ns['OWNER']=owner;ns['trusted']=lambda p:None
 calls=[]
 def locked():
  with (control/'lock').open('r+') as lock:
   try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
   except BlockingIOError:return
   raise AssertionError('stop action outside admission lock')
 def fork():locked();calls.append('kill_helper');return 987
 def waitpid(pid,flags):locked();calls.append('joined_helper');return (pid,0)
 ns['os']=types.SimpleNamespace(geteuid=lambda:0,path=os.path,fork=fork,waitpid=waitpid)
 ns['time']=types.SimpleNamespace(monotonic=lambda:0,sleep=lambda _:None)
 ns['members']=lambda:[]
 run=ns['group_control'];marker=control/'revoked'
 # A full filesystem can still open an empty marker. Payload writes must not
 # be needed to close admission, and the existing exec path must reject it.
 class NoPayload:
  def __init__(self,stream):self.stream=stream
  def __enter__(self):return self
  def __exit__(self,*args):self.stream.close()
  def write(self,*args):raise OSError(errno.ENOSPC,'injected full data blocks')
 def empty_marker(name,mode,*args,**kwargs):
  stream=builtins.open(name,mode,*args,**kwargs)
  return NoPayload(stream) if str(name)==str(marker) else stream
 ns['open']=empty_marker
 output=io.StringIO()
 with contextlib.redirect_stdout(output):run('stop',str(control),'')
 assert output.getvalue()=='ARIES_GROUP_EMPTY\n' and marker.stat().st_size==0
 try:run('exec',str(control),'',lambda:None)
 except RuntimeError as error:assert 'admission revoked' in str(error)
 else:raise AssertionError('empty marker did not close admission')
 # Failure to save diagnostic JSON must retain a verified empty result.
 evidence=control/'termination.json';evidence.unlink()
 original_write=pathlib.Path.write_text
 def fail_evidence(path,*args,**kwargs):
  if path==evidence:raise OSError(errno.ENOSPC,'injected diagnostic ENOSPC')
  return original_write(path,*args,**kwargs)
 output=io.StringIO();diagnostic=io.StringIO()
 with patch.object(pathlib.Path,'write_text',fail_evidence),contextlib.redirect_stdout(output),contextlib.redirect_stderr(diagnostic):
  run('stop',str(control),'')
 assert output.getvalue()=='ARIES_GROUP_EMPTY\n' and not evidence.exists()
 assert 'write_termination_evidence' in diagnostic.getvalue() and '28' in diagnostic.getvalue()
 # If the marker itself cannot be created, still try terminating the owned
 # UID under the lock, but never claim isolation even after its scan is empty.
 marker.unlink();states=iter([[123],[]]);ns['members']=lambda:next(states)
 def no_marker(name,mode,*args,**kwargs):
  if str(name)==str(marker):raise OSError(errno.ENOSPC,'injected marker ENOSPC')
  return builtins.open(name,mode,*args,**kwargs)
 ns['open']=no_marker;output=io.StringIO();diagnostic=io.StringIO()
 try:
  with contextlib.redirect_stdout(output),contextlib.redirect_stderr(diagnostic):run('stop',str(control),'')
 except RuntimeError as error:assert 'admission closure is unconfirmed' in str(error)
 else:raise AssertionError('unclosed admission accepted')
 assert calls==['kill_helper','joined_helper'] and output.getvalue()==''
 assert not marker.exists() and not evidence.exists() and 'close_admission' in diagnostic.getvalue()
`
	command := exec.Command(python, "-I", "-c", probe)
	command.Stdin = strings.NewReader(UIDControlScript)
	if output, err := command.CombinedOutput(); err != nil {
		t.Fatalf("UID stop ENOSPC contract: %s %v", output, err)
	}
}
