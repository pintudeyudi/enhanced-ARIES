#!/usr/bin/env python3
"""Independent, authenticated MT npm bench. No model calls or automatic submissions."""
from __future__ import annotations
import argparse, copy, csv, datetime as dt, fcntl, hashlib, hmac, io, json, mimetypes, os
from pathlib import Path
import re, secrets, shlex, signal, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

ROOT=Path(__file__).resolve().parent
PRODUCTION='huawei-shanghai-prod'
PRODUCTION_HOST='agentsandbox.cn-east-3.myhuaweicloud.com'
PROVIDERS={'huawei-x86':'华为云贵阳一灰度x86','huawei-arm':'华为云贵阳一灰度arm',PRODUCTION:'华为云上海一生产','tencent':'腾讯云','volc':'火山引擎'}
ACTIVE={'queued','preparing','creating','preflight','running','cancelling','collecting'}
IDENT=re.compile(r'[A-Za-z0-9_-]{8,128}\Z')
DEFAULTS={'registry':'npmmirror','mode':'both','hot_runs':5,'attempt_timeout_seconds':900,
          'overall_timeout_seconds':1800,'max_attempts':1,'keep_sandbox':True,'check_only':False,'prepare_node':True}

class Error(Exception):
    def __init__(self,code,status=400):self.code,self.status=code,status;super().__init__(code)

def utc():return dt.datetime.now(dt.timezone.utc).isoformat()
def ident(value):
    if not isinstance(value,str) or not IDENT.fullmatch(value):raise Error('invalid_identifier')
    return value
def atomic(path,value):
    path=Path(path);tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    fd=os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,'w') as f:json.dump(value,f,ensure_ascii=False,allow_nan=False);f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)
def safe_error(exc):
    code=getattr(exc,'code',None)
    return code if isinstance(code,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',code) else type(exc).__name__
def validate(data):
    allowed=set(DEFAULTS)|{'request_id','provider','template_id','build_id','sandbox_id','production_confirmation'}
    if not isinstance(data,dict) or set(data)-allowed:raise Error('unknown_request_field')
    d={**DEFAULTS,**data};ident(d.get('request_id'))
    if d.get('provider') not in PROVIDERS:raise Error('invalid_provider')
    if d.get('provider')==PRODUCTION and d.get('production_confirmation')!=PRODUCTION_HOST:raise Error('production_confirmation_required',403)
    if d.get('provider')!=PRODUCTION and d.get('production_confirmation'):raise Error('production_confirmation_environment_mismatch',400)
    if bool(d.get('template_id'))==bool(d.get('sandbox_id')):raise Error('choose_template_or_owned_sandbox')
    for k in ('template_id','build_id','sandbox_id'):
        if d.get(k):ident(d[k])
    if d['registry'] not in ('official','npmmirror') or d['mode'] not in ('cold','hot','both'):raise Error('invalid_npm_mode')
    for k,lo,hi in [('hot_runs',1,10),('attempt_timeout_seconds',30,1800),('overall_timeout_seconds',60,2700),('max_attempts',1,3)]:
        if type(d[k]) is not int or not lo<=d[k]<=hi:raise Error('invalid_'+k)
    for k in ('keep_sandbox','check_only','prepare_node'):
        if type(d[k]) is not bool:raise Error('invalid_'+k)
    if d['check_only']:d['keep_sandbox']=True
    return d

class Manager:
    def __init__(self,cloud,state,guest_dir=None,start_threads=True,poll_seconds=3):
        self.cloud=cloud;self.root=Path(state);self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.guest=Path(guest_dir or ROOT/'guest');self.lock=threading.RLock();self.jobs={};self.boxes={}
        self.threads={};self.cancel_flags={};self.poll_seconds=poll_seconds;self.start_threads=start_threads
        self.claim=(self.root/'manager.lock').open('a');fcntl.flock(self.claim,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.box_file=self.root/'sandboxes.json'
        if self.box_file.exists():self.boxes=json.loads(self.box_file.read_text())
        for p in sorted(self.root.glob('*/job.json')):
            try:
                j=json.loads(p.read_text());ident(j['id']);self.jobs[j['id']]=j
            except Exception:continue
        for j in self.jobs.values():
            if j['status'] in ACTIVE:
                if j['status']=='creating' and not j.get('sandbox_id'):j['creation_unconfirmed']=True
                j.update(status='needs_attention',phase='服务重启，保留沙箱与原始输出；检查原任务后再复用',error='service_restarted_execution_unconfirmed',finished_at=utc())
                self._quarantine(j);self.save(j)

    def save(self,j):
        folder=self.root/j['id'];folder.mkdir(exist_ok=True,mode=0o700);j['updated_at']=utc();atomic(folder/'job.json',j)
    def save_boxes(self):atomic(self.box_file,self.boxes)
    def event(self,j,kind,message='',**fields):
        with self.lock:
            e={'seq':j.get('event_seq',0)+1,'at':utc(),'event':kind,'message':message,**fields}
            j['event_seq']=e['seq'];j.setdefault('events',[]).append(e);j['events']=j['events'][-1200:]
            if message and kind not in ('progress','round','preflight','result'):j['phase']=message
            self.save(j)
    def update(self,j,**fields):
        with self.lock:j.update(fields);self.save(j)
    def _quarantine(self,j):
        sid=j.get('sandbox_id')
        if sid and sid in self.boxes:self.boxes[sid].update(status='needs_attention',locked_by=j['id']);self.save_boxes()
    def public(self,j,detail=True):
        v=copy.deepcopy(j)
        if not detail:v.pop('events',None);v.pop('result',None)
        return v
    def list(self,request_id=None):
        with self.lock:
            return {'runs':[self.public(j,False) for j in sorted(self.jobs.values(),key=lambda x:x['created_at'],reverse=True) if request_id is None or j['request_id']==request_id][:100]}
    def get(self,jid):
        with self.lock:
            if ident(jid) not in self.jobs:raise Error('run_not_found',404)
            return self.public(self.jobs[jid])
    def config(self):
        package=json.loads((self.guest/'fixture/package.json').read_text())
        return {'providers':[{**row,'label':PROVIDERS[row['id']]} for row in self.cloud.availability()],'case':{'id':'CASE-NPM-001','name':'npm install 依赖安装性能','reference_ms':3000},
                'fixture':{'dependencies':package['dependencies'],'lock_sha256':hashlib.sha256((self.guest/'fixture/package-lock.json').read_bytes()).hexdigest(),
                           'baseline_template_id':'93557f85-f26b-4f85-bd59-2ca351224804','baseline_build_id':'8e8d6b14-2907-4dcc-bb74-f1c99560c6ae'},
                'defaults':{**DEFAULTS,'provider':'huawei-x86'},'limits':{'active_runs':1,'sandbox_ttl_seconds':3600}}
    def environment(self,provider):
        if provider not in PROVIDERS:raise Error('invalid_provider')
        try:templates=self.cloud.templates(provider);err=None
        except Exception as exc:templates=[];err=safe_error(exc)
        with self.lock:
            rows=[]
            for b in self.boxes.values():
                if b['provider']!=provider or b.get('status')=='deleted':continue
                v=copy.deepcopy(b);v['label']=v['id']+' · '+v.get('template_name',v.get('template_id',''))
                if v.get('expires_at') and dt.datetime.fromisoformat(v['expires_at'])<=dt.datetime.now(dt.timezone.utc):v['status']='expired'
                rows.append(v)
        return {'provider':provider,'templates':templates,'sandboxes':rows,'error':err,'checked_at':utc()}
    def submit(self,data):
        d=validate(data);finger=hashlib.sha256(json.dumps(d,sort_keys=True).encode()).hexdigest()
        with self.lock:
            for j in self.jobs.values():
                if j['request_id']==d['request_id']:
                    if j['fingerprint']!=finger:raise Error('request_id_conflict',409)
                    return self.public(j)
            if any(j['status'] in ACTIVE for j in self.jobs.values()):raise Error('npm_test_already_running',409)
            if not d.get('sandbox_id') and any(j['provider']==d['provider'] and j.get('creation_unconfirmed') for j in self.jobs.values()):raise Error('previous_creation_unconfirmed',409)
            if len(self.jobs)>=2000:raise Error('run_limit_reached',409)
            sid=d.get('sandbox_id')
            if sid:
                b=self.boxes.get(sid)
                if not b or b['provider']!=d['provider']:raise Error('only_owned_customer_sandbox_allowed',403)
                if b.get('locked_by') or b.get('status')!='ready':raise Error('sandbox_busy_or_unconfirmed',409)
            jid='npm-'+dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+secrets.token_hex(5)
            j={'id':jid,'request_id':d['request_id'],'fingerprint':finger,'provider':d['provider'],'parameters':d,'status':'queued',
               'phase':'等待环境准备','created_at':utc(),'events':[],'event_seq':0,'result':{'rounds':[]},'sandbox_id':sid,
               'guest_root':'/tmp/aries-mt-npm-'+jid,'execution_confirmed_stopped':False}
            self.jobs[jid]=j;self.cancel_flags[jid]=threading.Event()
            if sid:self.boxes[sid]['locked_by']=jid;self.save_boxes()
            self.save(j)
            if self.start_threads:
                t=threading.Thread(target=self.execute,args=(jid,),daemon=True,name=jid);self.threads[jid]=t;t.start()
            return self.public(j)
    def cancel(self,jid):
        with self.lock:
            if ident(jid) not in self.jobs:raise Error('run_not_found',404)
            j=self.jobs[jid]
            if j['status'] not in ACTIVE:return self.public(j)
            self.cancel_flags[jid].set();self.update(j,status='cancelling',phase='正在请求取消，等待沙箱内进程退出确认')
            return self.public(j)
    def owned(self,j,row):
        sid=ident(row.get('id') or row.get('sandbox_id'))
        with self.lock:
            b={k:row[k] for k in ('id','template_id','build_id','template_name','architecture','cpu_count','memory_mb','image') if k in row}
            b.update(id=sid,provider=j['provider'],status='preparing',locked_by=j['id'],created_at=utc(),
                     expires_at=(dt.datetime.now(dt.timezone.utc)+dt.timedelta(seconds=3600)).isoformat())
            self.boxes[sid]=b;self.save_boxes();self.update(j,sandbox_id=sid,sandbox=copy.deepcopy(b))
    def execute(self,jid):
        j=self.jobs[jid];d=j['parameters'];p=j['provider'];stop=self.cancel_flags[jid];launched=False
        try:
            self.update(j,status='preparing',started_at=utc(),phase='核对模板和专用沙箱')
            if stop.is_set():raise Error('cancelled_before_creation')
            if not j.get('sandbox_id'):
                self.update(j,status='creating',phase='创建本用例专用沙箱')
                row=self.cloud.create(p,d['template_id'],jid,ttl=3600,build_id=d.get('build_id'),on_created=lambda row:self.owned(j,row))
                self.owned(j,row)
            sid=j['sandbox_id']
            if stop.is_set():raise Error('cancelled_before_execution')
            detail=self.cloud.inspect(p,sid);self.update(j,sandbox_observation=detail,connection_verified=True)
            self.cloud.renew(p,sid,3600)
            with self.lock:
                self.boxes[sid]['expires_at']=(dt.datetime.now(dt.timezone.utc)+dt.timedelta(seconds=3600)).isoformat();self.save_boxes()
            self.event(j,'preparation','准备固定依赖、运行脚本和独立工作目录')
            root=j['guest_root']
            # No shell or paths are accepted from the browser. All paths derive from our run ID.
            command='umask 077; mkdir -m 700 '+shlex.quote(root)+' && mkdir -m 700 '+shlex.quote(root+'/fixture')
            result=self.cloud.run(p,sid,command,timeout=20)
            if result.get('exit_code')!=0:raise Error('guest_workspace_create_failed',502)
            self.cloud.upload(p,sid,root+'/.console-owner',jid)
            for name in ('guest_runner.py','fixture/package.json','fixture/package-lock.json'):
                self.cloud.upload(p,sid,root+'/'+name,(self.guest/name).read_text())
            argv=['python3','-u',root+'/guest_runner.py','--run-id',jid,'--workspace-root',root,'--registry',d['registry'],'--mode',d['mode'],
                  '--expected-arch','aarch64' if p=='huawei-arm' else 'x86_64',
                  '--hot-runs',str(d['hot_runs']),'--attempt-timeout-seconds',str(d['attempt_timeout_seconds']),
                  '--overall-timeout-seconds',str(d['overall_timeout_seconds']),'--max-attempts',str(d['max_attempts'])]
            if d['check_only']:argv+=['--preflight-only']
            if d['prepare_node']:argv+=['--prepare-node']
            wrapper="import os,subprocess,json\nfrom pathlib import Path\nr=Path("+repr(root)+")\nassert (r/'.console-owner').read_text()=="+repr(jid)+"\nfd=os.open(str(r/'launch.claim'),os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)\nos.close(fd)\np=subprocess.run("+repr(argv)+")\nt=r/'exit.json.tmp'\nt.write_text(json.dumps({'exit_code':p.returncode}))\nos.replace(t,r/'exit.json')\n"
            self.cloud.upload(p,sid,root+'/launch.py',wrapper)
            if stop.is_set():raise Error('cancelled_before_execution')
            self.update(j,status='preflight',phase='沙箱环境预检',launch_attempted_at=utc(),command=shlex.join(argv))
            launch='nohup python3 '+shlex.quote(root+'/launch.py')+' >'+shlex.quote(root+'/events.ndjson')+' 2>'+shlex.quote(root+'/runner.stderr')+' </dev/null &'
            # One launch only. If acknowledgement is lost, poll the same execution; never re-dispatch.
            launched=True
            try:
                r=self.cloud.run(p,sid,launch,timeout=20)
                if r.get('exit_code')!=0:self.event(j,'warning','启动回执异常，核对原任务，不重复提交')
            except Exception as exc:self.event(j,'warning','启动回执待确认，核对原任务，不重复提交',code=safe_error(exc))
            self.monitor(j,stop)
        except Exception as exc:
            if getattr(exc,'sandbox_id',None) and not j.get('sandbox_id'):
                self.owned(j,getattr(exc,'row',None) or {'id':exc.sandbox_id,'template_id':d.get('template_id')})
            cancelled=stop.is_set() and not launched
            status='cancelled' if cancelled else ('needs_attention' if launched or getattr(exc,'ambiguous',False) else 'blocked')
            self.update(j,status=status,error=safe_error(exc),phase='已取消' if cancelled else '未完成，请查看错误与环境信息',finished_at=utc(),execution_confirmed_stopped=not launched,
                        creation_unconfirmed=bool(getattr(exc,'ambiguous',False) and not j.get('sandbox_id')))
            if status=='needs_attention':self._quarantine(j)
            self.finish(j)

    def monitor(self,j,stop):
        p=j['provider'];sid=j['sandbox_id'];root=j['guest_root'];d=j['parameters']
        deadline=time.monotonic()+d['overall_timeout_seconds']+150;seen=j.get('guest_event_cursor',0);cancel_written=False;last_contact=time.monotonic();last_progress=time.monotonic();last_note=0;cancel_deadline=None
        while time.monotonic()<deadline:
            if stop.is_set() and cancel_deadline is None:cancel_deadline=time.monotonic()+120
            if cancel_deadline is not None and time.monotonic()>cancel_deadline:raise Error('cancellation_exit_unconfirmed',502)
            if stop.is_set() and not cancel_written:
                try:self.cloud.upload(p,sid,root+'/cancel.request',j['id']);cancel_written=True;self.event(j,'cancellation','已发送取消标记，等待进程退出')
                except Exception:pass
            try:
                raw=self.cloud.read(p,sid,root+'/events.ndjson')
                if len(raw)>2<<20:raise Error('guest_event_output_limit',502)
                lines=raw.splitlines();complete=len(lines) if raw.endswith('\n') else max(0,len(lines)-1)
                if complete>seen:last_progress=time.monotonic()
                if time.monotonic()-last_progress>120:raise Error('guest_progress_stale',502)
                for cursor,line in enumerate(lines[seen:complete],start=seen+1):
                    e=json.loads(line)
                    if not isinstance(e,dict) or e.get('run_id')!=j['id']:raise Error('guest_event_identity_mismatch',502)
                    kind=e.get('event')
                    with self.lock:
                        if kind=='round':
                            record=e.get('round_result') or e.get('record')
                            if isinstance(record,dict):
                                previous=j['result'].setdefault('rounds',[])
                                if not any(x.get('label')==record.get('label') for x in previous):previous.append(record)
                        if kind=='preflight':j['result']['preflight']=e;j['result']['environment']=e.get('environment',{})
                        phase=e.get('phase')
                        labels={'runtime-preparation':'准备固定 Node.js','runtime-download':'下载固定 Node.js（不计入安装耗时）','runtime-prepared':'Node.js 已准备','install-start':'开始安装','install':'安装执行中'}
                        if phase in labels and not stop.is_set():j['phase']=labels[phase]
                        if kind=='progress' and phase in ('install-start','install') and not stop.is_set():j['status']='running'
                        j['guest_event_cursor']=cursor
                    self.event(j,kind or 'guest',**{k:v for k,v in e.items() if k not in ('seq','at','event','message')},message=e.get('message') or e.get('text',''))
                seen=complete;j['guest_event_cursor']=seen;last_contact=time.monotonic()
                try:exit_data=json.loads(self.cloud.read(p,sid,root+'/exit.json'))
                except Exception:exit_data=None
                if exit_data is not None:
                    try:result=json.loads(self.cloud.read(p,sid,root+'/result.json'))
                    except Exception:result=None
                    if not self.valid_result(j,result,exit_data):
                        self.update(j,status='failed',error='guest_result_missing_or_invalid',phase='执行已结束，但未取得完整结果',runner_exit_code=exit_data.get('exit_code'),execution_confirmed_stopped=True,finished_at=utc())
                    else:
                        status=result.get('status');status=status if status in ('passed','failed','blocked','cancelled','ready','partial','timeout','needs_attention') else 'failed'
                        self.update(j,status=status,result=result,phase='环境预检完成' if status=='ready' else '安装测试已结束',runner_exit_code=exit_data.get('exit_code'),execution_confirmed_stopped=True,finished_at=utc())
                    self.finish(j);return
            except Error:raise
            except Exception as exc:
                if time.monotonic()-last_note>20:
                    self.event(j,'warning','读取进度暂时失败，继续检查同一任务',code=safe_error(exc));last_note=time.monotonic()
                if time.monotonic()-last_contact>90:raise Error('guest_progress_unreachable',502)
            time.sleep(self.poll_seconds)
        raise Error('guest_exit_unconfirmed_after_deadline',502)

    @staticmethod
    def valid_result(j,result,exit_data):
        if not isinstance(exit_data,dict) or type(exit_data.get('exit_code')) is not int:return False
        if not isinstance(result,dict) or result.get('run_id')!=j['id'] or result.get('schema')!='mt-npm-console-v1' or result.get('case_id')!='CASE-NPM-001':return False
        status=result.get('status');rounds=result.get('rounds')
        if status not in ('passed','ready','failed','blocked','cancelled','timeout','needs_attention') or not isinstance(rounds,list) or any(not isinstance(r,dict) for r in rounds):return False
        if (status in ('passed','ready'))!=(exit_data['exit_code']==0):return False
        if j['parameters']['check_only']:
            if status=='passed' or rounds:return False
        elif status=='ready':return False
        if status=='passed':
            d=j['parameters'];ok=[r for r in rounds if r.get('status')=='passed']
            if d['mode'] in ('cold','both') and not any(r.get('temperature')=='cold' for r in ok):return False
            hot=[r.get('round') for r in ok if r.get('temperature')=='hot']
            if d['mode'] in ('hot','both') and (len(hot)!=d['hot_runs'] or any(type(n) is not int for n in hot) or sorted(hot)!=list(range(1,d['hot_runs']+1))):return False
            if d['mode']=='hot' and not any(r.get('temperature')=='cache-preparation' for r in ok):return False
        return True

    def finish(self,j):
        sid=j.get('sandbox_id')
        if not sid:return
        if not j.get('execution_confirmed_stopped') or j['status']=='needs_attention':
            self._quarantine(j);self.update(j,cleanup={'retained':True,'reason':'execution_unconfirmed'});return
        # Keep failure evidence. Destruction only for explicitly requested disposable successful/confirmed runs.
        if j['parameters']['keep_sandbox'] or j['status'] in ('blocked','needs_attention','failed'):
            with self.lock:
                if sid in self.boxes:self.boxes[sid].update(status='ready' if j.get('connection_verified') else 'unverified',locked_by=None);self.save_boxes()
            self.update(j,cleanup={'retained':True,'expires_at':self.boxes.get(sid,{}).get('expires_at')});return
        try:
            outcome=self.cloud.delete(j['provider'],sid)
            confirmed=outcome.get('absence_confirmed') or outcome.get('deleted') or outcome.get('state')=='STOPPED'
            with self.lock:
                if confirmed:self.boxes[sid].update(status='deleted',locked_by=None)
                else:self.boxes[sid].update(status='needs_attention',locked_by=j['id'])
                self.save_boxes()
            self.update(j,cleanup=outcome)
            if not confirmed:self.update(j,status='needs_attention',error='cleanup_unconfirmed')
        except Exception as exc:
            self._quarantine(j);self.update(j,status='needs_attention',cleanup={'retained':True,'error':safe_error(exc)})

    def reconcile(self,jid):
        with self.lock:
            j=self.jobs.get(ident(jid))
            if not j:raise Error('run_not_found',404)
            if j['status']!='needs_attention' or not j.get('sandbox_id'):raise Error('reconcile_not_applicable',409)
            if any(x['status'] in ACTIVE for x in self.jobs.values()):raise Error('npm_test_already_running',409)
            # Only attach to the original result/exit receipt. Never re-run installation or creation.
            j.update(status='collecting',phase='复核原任务退出与结果');self.save(j);flag=threading.Event();self.cancel_flags[jid]=flag
            t=threading.Thread(target=self._reconcile_worker,args=(j,flag),daemon=True);self.threads[jid]=t;t.start();return self.public(j)
    def _reconcile_worker(self,j,flag):
        try:self.monitor(j,flag)
        except Exception as exc:self.update(j,status='needs_attention',error=safe_error(exc),finished_at=utc());self._quarantine(j)

    def csv(self,j):
        out=io.StringIO();w=csv.writer(out);w.writerow(['run_id','provider','sandbox_id','registry','phase','round','attempt','status','wall_ms','exit_code','files','logical_bytes','command'])
        for r in j.get('result',{}).get('rounds',[]):
            def cell(x):
                v=str(x) if x is not None else ''
                return "'"+v if v.startswith(('=','+','-','@','\t','\r')) else v
            w.writerow([cell(x) for x in (j['id'],j['provider'],j.get('sandbox_id'),j['parameters']['registry'],r.get('temperature'),r.get('round'),r.get('attempt'),r.get('status'),r.get('wall_ms'),r.get('exit_code'),r.get('node_modules',{}).get('files'),r.get('node_modules',{}).get('logical_bytes'),r.get('command'))])
        return ('\ufeff'+out.getvalue()).encode()

class Handler(BaseHTTPRequestHandler):
    server_version='AriesCustomer/1'
    def log_message(self,*args):pass
    def reply(self,data,status=200,kind='application/json; charset=utf-8',download=None):
        raw=json.dumps(data,ensure_ascii=False,allow_nan=False).encode() if not isinstance(data,bytes) else data
        self.send_response(status);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(raw)));self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'")
        if download:self.send_header('Content-Disposition','attachment; filename="'+download+'"')
        self.end_headers();self.wfile.write(raw)
    def dispatch(self):
        try:
            if not hmac.compare_digest(self.headers.get('X-Aries-Proxy-Token',''),self.server.token):raise Error('authentication_required',401)
            u=urlsplit(self.path);path=u.path;m=self.server.manager
            if self.command=='GET':
                if path=='/api/health':return self.reply({'ok':True,'service':'mt-npm','version':1})
                if path=='/api/config':return self.reply(m.config())
                if path=='/api/environment':return self.reply(m.environment(parse_qs(u.query).get('provider',[''])[0]))
                if path=='/api/runs':return self.reply(m.list(parse_qs(u.query).get('request_id',[None])[0]))
                match=re.fullmatch(r'/api/runs/([A-Za-z0-9_-]{8,128})(/(download\.(json|csv)))?',path)
                if match:
                    j=m.get(match[1])
                    if match[4]=='csv':return self.reply(m.csv(j),kind='text/csv; charset=utf-8',download=j['id']+'.csv')
                    return self.reply(j,download=j['id']+'.json' if match[4]=='json' else None)
                if path in ('/','/index.html','/app.js','/style.css'):
                    p=ROOT/'web'/('index.html' if path=='/' else path[1:]);return self.reply(p.read_bytes(),kind=mimetypes.guess_type(p.name)[0]+'; charset=utf-8')
                raise Error('not_found',404)
            if self.headers.get('Origin')!=self.server.origin or self.headers.get('X-Aries-Console')!='1' or self.headers.get('Sec-Fetch-Site')=='cross-site':raise Error('same_origin_required',403)
            if self.headers.get('Content-Type','').split(';')[0]!='application/json':raise Error('json_required',415)
            n=int(self.headers.get('Content-Length','0'))
            if n<2 or n>16384:raise Error('invalid_body_size',413)
            data=json.loads(self.rfile.read(n))
            if path=='/api/runs':
                if data.get('provider')==PRODUCTION and (self.headers.get('X-Aries-Environment')!=PRODUCTION or self.headers.get('X-Aries-Production-Confirm')!=PRODUCTION_HOST):raise Error('production_confirmation_required',403)
                return self.reply(m.submit(data),202)
            match=re.fullmatch(r'/api/runs/([A-Za-z0-9_-]{8,128})/(cancel|reconcile)',path)
            if match:
                if data!={}:raise Error('unknown_request_field')
                return self.reply(m.cancel(match[1]) if match[2]=='cancel' else m.reconcile(match[1]),202)
            raise Error('not_found',404)
        except Error as exc:self.reply({'error':exc.code},exc.status)
        except (ValueError,TypeError):self.reply({'error':'invalid_request'},400)
        except Exception as exc:self.reply({'error':safe_error(exc)},502)
    def do_GET(self):self.dispatch()
    def do_POST(self):self.dispatch()

def main():
    os.umask(0o077);ap=argparse.ArgumentParser();ap.add_argument('--state',required=True);ap.add_argument('--token-file',required=True);ap.add_argument('--cloud-config',required=True);ap.add_argument('--port',type=int,default=19533);ap.add_argument('--origin',default='https://8.222.193.197');args=ap.parse_args()
    from cloud import Cloud
    token_path=Path(args.token_file)
    if token_path.is_symlink() or token_path.stat().st_mode&0o077:raise RuntimeError('private token permissions required')
    token=token_path.read_text().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,512}',token):raise RuntimeError('invalid proxy token')
    cfg=json.loads(Path(args.cloud_config).read_text());manager=Manager(Cloud(Path(args.state)/'providers',**cfg),args.state)
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler);server.manager=manager;server.token=token;server.origin=args.origin
    server.serve_forever(poll_interval=.5)
if __name__=='__main__':main()
