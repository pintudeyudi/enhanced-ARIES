"""Authenticated case library and durable request queue, isolated from the console."""
from __future__ import annotations
import argparse,copy,datetime as dt,hashlib,hmac,json,mimetypes,os,queue,re,threading,time,uuid
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit,parse_qs,unquote

ENVIRONMENTS=[{'id':'huawei-gray-x86','name':'华为云贵阳一灰度 x86'},
 {'id':'huawei-gray-arm','name':'华为云贵阳一灰度 ARM'},
 {'id':'huawei-shanghai','name':'华为云上海一生产'}, {'id':'tencent','name':'腾讯云'}, {'id':'volc','name':'火山引擎'}]
ENV_IDS={x['id'] for x in ENVIRONMENTS}
FINAL={'completed','passed','failed','cancelled','interrupted','partial','needs_attention'}
RUN_ID=re.compile(r'[A-Za-z0-9_-]{8,128}\Z')
SECRET=re.compile(r'(?i)(password|api.?key|secret|access.?token|authorization|credential)')

def now():return dt.datetime.now(dt.timezone.utc).isoformat()
def save(path,value):
 path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
 p=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
 fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
 with os.fdopen(fd,'w') as f:json.dump(value,f,ensure_ascii=False,allow_nan=False);f.flush();os.fsync(f.fileno())
 os.replace(p,path)
def clean(value):
 if isinstance(value,dict):return {k:clean(v) for k,v in value.items() if not SECRET.search(k) and k not in ('private','config','profile','profile_path','versions_path','runtime_source','connection')}
 if isinstance(value,list):return [clean(v) for v in value]
 return value
class Error(Exception):
 def __init__(self,code,status=400):super().__init__(code);self.code=code;self.status=status

def public_runtime_assets(case):
 """Display-only image versions; no private config or executable input crosses this projection."""
 rows=[]
 for asset in case.get('runtime_assets',[]):
  if not isinstance(asset,dict):continue
  gray=(asset.get('bindings') or {}).get('huawei-gray-x86') or {}
  digest=asset.get('image_digest','');image=asset.get('image','')
  if (not isinstance(digest,str) or not re.fullmatch(r'sha256:[0-9a-f]{64}',digest)
      or not isinstance(image,str) or not image.endswith('@'+digest)
      or asset.get('architecture')!='x86_64' or asset.get('role') not in ('main','dependency')
      or any(not isinstance(gray.get(k),str) or not re.fullmatch(r'[a-f0-9-]{36}',gray[k]) for k in ('template_id','build_id'))):continue
  allowed=('id','label','variant','role','source_type','source_label','source_document','source_sha256',
           'template_name','image','image_digest','architecture')
  public={k:asset[k] for k in allowed if isinstance(asset.get(k),str)}
  public['bindings']={'huawei-gray-x86':{k:gray.get(k) for k in ('template_id','build_id','cpu_count','memory_mb','verified_at')},
                      'tencent':{'status':'not_synced','template_id':None,'build_id':None}}
  public['bindings']['huawei-gray-x86']['status']='ready' if gray.get('status')=='ready' else 'unverified'
  public.update(command_readiness={'status':'manifest_pending'},source_tape_sha256=None,auto_select_for_existing_tape=False)
  rows.append(public)
 return rows

class Store:
 def __init__(self,config,executor,start_workers=True):
  self.config=config;self.executor=executor;self.root=Path(config['state_dir']);self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
  self.catalog=json.loads(Path(config['catalog']).read_text());self.cases={x['id']:x for x in self.catalog['cases']}
  self.lock=threading.RLock();self.jobs={};self.events={};self.queue=queue.Queue();self.closed=False
  for p in (self.root/'runs').glob('*/run.json'):
   row=json.loads(p.read_text());self.jobs[row['id']]=row
   if row['status'] not in FINAL:
    row.update(status='interrupted',finished_at=now(),error='worker_restarted',message='工作进程曾中断；原记录保留，可提交新运行。');save(p,row)
  self.records={r['id']:(case,r) for case in self.cases.values() for r in case.get('recordings',[]) if r.get('file_sha256')}
  for row in self.jobs.values():self._register_recording(row)
  self.worker=None
  if start_workers:self.worker=threading.Thread(target=self._work,daemon=True);self.worker.start()
 def _path(self,id):return self.root/'runs'/id/'run.json'
 def _register_recording(self,row):
  rec=row.get('recording')
  if isinstance(rec,dict) and rec.get('id') and rec.get('file_sha256') and row.get('case_id') in self.cases:self.records[rec['id']]=(self.cases[row['case_id']],rec)
 def public_record(self,r):
  id=r['id'];offline=r.get('offline_validation',{}).get('passed',r.get('offline_eligible'))
  return dict(id=id,job_id=r.get('job_id',id),label=r.get('label',id),state=r.get('state'),business_summary=r.get('business_summary'),
   created_at=r.get('created_at'),file_sha256=r.get('file_sha256'),tape_sha256=r.get('tape_sha256'),offline_eligible=offline,
   index_eligible=r.get('original_index_eligible',r.get('index_eligible')),tape_url=f'/case-center/api/records/{id}/tape',
   script_url=f'/case-center/api/records/{id}/scenario',report_url=r.get('report_url',f'/case-center/reports/{self.records[id][0]["id"]}.html'),
   profiling_url=r.get('profiling_url',f'/case-center/reports/{self.records[id][0]["id"]}.html'),result_url=f'/case-center/api/records/{id}')
 def catalog_public(self):
  rows=[]
  with self.lock:
   for c in self.cases.values():
    recs=[self.public_record(r) for case,r in self.records.values() if case['id']==c['id']]
    caps=c.get('capabilities',{})
    rows.append({**{k:c.get(k) for k in ('id','name','provider','direction','description','tags','requirements','readiness')},
      'runtime_assets':public_runtime_assets(c),
      'related_cases':[{k:r[k] for k in ('id','relation','label') if isinstance(r.get(k),str)} for r in c.get('related_cases',[]) if isinstance(r,dict)],
      'recordings':recs,'record_status':('已录制' if recs else '待补 Tape' if c.get('provider_id')=='colleague' else '未录制'),
      'modes':{'record':{'enabled':bool(caps.get('record',{}).get('recipe_present')),'reason':'' if caps.get('record',{}).get('recipe_present') else '需先具备冻结输入和运行依赖'},
               'replay':{'enabled':bool(recs),'reason':'' if recs else '尚未登记可回放 Tape'},
               'script':{'enabled':bool(caps.get('script',{}).get('available') or recs),'reason':'' if caps.get('script',{}).get('available') or recs else '尚无剧本；请先录制或补充固定脚本'}}})
  return dict(cases=rows,environments=ENVIRONMENTS,default_environment='huawei-gray-x86',
   capabilities=self.executor.capabilities(self.config),catalog_revision=self.catalog.get('catalog_revision'),counts=self.catalog.get('counts'))
 def validate(self,b,need_request=False):
  allowed={'request_id','case_id','environment','mode','recording_id','template_id','build_id','profiling','acknowledge_real_model'}
  if set(b)-allowed:raise Error('unexpected_fields')
  if b.get('case_id') not in self.cases:raise Error('case_not_found',404)
  b=copy.deepcopy(b);b.setdefault('environment','huawei-gray-x86');b.setdefault('profiling',False)
  if b['environment'] not in ENV_IDS:raise Error('invalid_environment')
  if b.get('mode') not in ('record','replay','script'):raise Error('invalid_mode')
  for k in ('template_id','build_id','recording_id'):
   if b.get(k) is not None and (not isinstance(b[k],str) or len(b[k])>256 or '\x00' in b[k]):raise Error('invalid_'+k)
  if not isinstance(b['profiling'],(bool,dict)):raise Error('invalid_profiling')
  if b['mode']=='replay' and not b.get('recording_id'):raise Error('recording_required')
  if b.get('recording_id'):
   pair=self.records.get(b['recording_id'])
   if not pair or pair[0]['id']!=b['case_id']:raise Error('recording_case_mismatch')
  if need_request:
   if not isinstance(b.get('request_id'),str) or not RUN_ID.fullmatch(b['request_id']):raise Error('invalid_request_id')
   if b['mode']=='record' and b.get('acknowledge_real_model') is not True:raise Error('real_model_scope_required')
  return b
 def prepare_case(self,b):
  case=copy.deepcopy(self.cases[b['case_id']])
  if b.get('recording_id') and b['recording_id'] in self.records:
   pair=self.records[b['recording_id']]
   if not any(r.get('id')==b['recording_id'] for r in case.get('recordings',[])):case.setdefault('recordings',[]).append(copy.deepcopy(pair[1]))
  return case
 def preflight(self,b):
  b=self.validate(b);return self.executor.preflight(b,self.prepare_case(b),self.config)
 def submit(self,b):
  b=self.validate(b,True);rid=b['request_id'];fingerprint=hashlib.sha256(json.dumps(b,sort_keys=True).encode()).hexdigest()
  with self.lock:
   previous=next((v for v in self.jobs.values() if v['request_id']==rid),None)
   if previous:
    if previous['payload_sha256']!=fingerprint:raise Error('request_id_conflict',409)
    return self.public_run(previous)
   if self.closed:raise Error('worker_stopping',503)
   if sum(r['status'] not in FINAL for r in self.jobs.values())>=100:raise Error('queue_full',429)
   id='case-'+uuid.uuid4().hex
   row={**b,'id':id,'status':'queued','created_at':now(),'payload_sha256':fingerprint,'logs':[],'commands':[]}
   save(self._path(id),row);self.jobs[id]=row;self.events[id]=threading.Event();self.queue.put(id)
   return self.public_run(row)
 def public_run(self,row):
  r={k:v for k,v in row.items() if k not in ('payload_sha256','recording','raw_result','private')};r=clean(r)
  if row.get('recording'):r['recording']=self.public_record(row['recording'])
  if row.get('started_at'):
   try:r['elapsed_seconds']=(dt.datetime.fromisoformat(row.get('finished_at') or now())-dt.datetime.fromisoformat(row['started_at'])).total_seconds()
   except ValueError:pass
  r['artifacts']=[{'name':a.get('name',str(i)),'bytes':a.get('bytes'),'sha256':a.get('sha256'),'url':f'/case-center/api/runs/{row["id"]}/artifacts/{i}'} for i,a in enumerate(row.get('artifacts',[])) if isinstance(a,dict)]
  return r
 def artifact(self,id,index):
  with self.lock:
   if id not in self.jobs:raise Error('run_not_found',404)
   rows=self.jobs[id].get('artifacts',[])
   if not 0<=index<len(rows):raise Error('artifact_not_found',404)
   item=rows[index]
  p=Path(item['path']);p=p if p.is_absolute() else self.root/'execution'/id/p;root=(self.root/'execution'/id/'artifacts').resolve(strict=True)
  if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(root):raise Error('artifact_path_rejected',403)
  if p.stat().st_size>256<<20:raise Error('artifact_too_large',413)
  data=p.read_bytes()
  if hashlib.sha256(data).hexdigest()!=item.get('sha256'):raise Error('artifact_hash_changed',409)
  return data,mimetypes.guess_type(p.name)[0] or 'application/octet-stream',re.sub(r'[^A-Za-z0-9_.-]','_',p.name)
 def get(self,id):
  with self.lock:
   if id not in self.jobs:raise Error('run_not_found',404)
   return self.public_run(copy.deepcopy(self.jobs[id]))
 def runs(self,case_id=None):
  with self.lock:return [self.public_run(r) for r in sorted(self.jobs.values(),key=lambda r:r['created_at'],reverse=True) if case_id is None or r['case_id']==case_id][:250]
 def emit(self,id,event):
  with self.lock:
   row=self.jobs[id];item=clean(event)
   if not isinstance(item,dict):item={'message':str(item)}
   item.setdefault('timestamp',now());item.setdefault('id',uuid.uuid4().hex)
   row['logs']=(row['logs']+[item])[-600:]
   for k in ('phase','message','sandbox_id','commands','tools','checks'):
    if k in item:row[k]=item[k]
   if item.get('event')=='step_finished' and type(item.get('step')) is int and item['step']>0:
    # Executor progress contains real completed-step timing; full command/output
    # is attached to the same step when execution returns its final result.
    commands=row.setdefault('commands',[])
    command=next((c for c in commands if c.get('step')==item['step']),None)
    if command is None:command={'step':item['step'],'tool':'剧本步骤','command':None};commands.append(command)
    command.update(status='finished',duration_seconds=item.get('duration_seconds'),exit_code=item.get('exit_code'))
   save(self._path(id),row)
 def cancel(self,id):
  with self.lock:
   if id not in self.jobs:raise Error('run_not_found',404)
   row=self.jobs[id]
   if row['status'] in FINAL:return self.public_run(row)
   self.events[id].set();row['cancel_requested']=True
   if row['status']=='queued':row.update(status='cancelled',finished_at=now())
   save(self._path(id),row);return self.public_run(row)
 def _work(self):
  while not self.closed:
   try:id=self.queue.get(timeout=1)
   except queue.Empty:continue
   with self.lock:
    row=self.jobs[id]
    if row['status']!='queued':self.queue.task_done();continue
    row.update(status='running',started_at=now());save(self._path(id),row)
   try:
    result=self.executor.execute(copy.deepcopy(row),self.prepare_case(row),lambda e:self.emit(id,e),self.events[id],self.config)
    if not isinstance(result,dict):raise Error('executor_result_invalid',500)
    with self.lock:
     save(self.root/'runs'/id/'result.private.json',result)
     safe=clean(result)
     for k in ('status','sandbox_id','commands','tools','artifacts','summary','message','cleanup','performance','checks','report_url','profiling_url','tape_url','script_url','business_result','error','profiling','execution_completed'):
      if k in safe:row[k]=safe[k]
     if result.get('recording'):row['recording']=result['recording'];self._register_recording(row)
     if row['status'] not in FINAL:row['status']='completed'
   except Exception as exc:
    with self.lock:row.update(status='cancelled' if self.events[id].is_set() else 'failed',error=getattr(exc,'code','execution_failed'),message=str(exc)[:1000] if type(exc).__name__=='Unavailable' else str(getattr(exc,'code',type(exc).__name__)))
   finally:
    with self.lock:row['finished_at']=now();save(self._path(id),row)
    self.queue.task_done()
 def record_file(self,id,kind):
  if id not in self.records:raise Error('recording_not_found',404)
  case,r=self.records[id]
  if kind=='tape':
   path=Path(r['tape_path']);roots=[Path(x) for x in self.config.get('tape_roots',['/opt/aries-gray-console/state/native/native-private',str(self.root)])]
   real=path.resolve(strict=True)
   approved=False
   for root in roots:
    try:canonical=root.resolve(strict=True)
    except FileNotFoundError:continue
    # An administrator-approved root may itself traverse the data-disk alias.
    # Below that root, every path component must remain an ordinary file/directory.
    for prefix in (root,canonical):
     try:parts=path.relative_to(prefix).parts
     except ValueError:continue
     if not parts or '..' in parts or not real.is_relative_to(canonical):continue
     if any(prefix.joinpath(*parts[:i]).is_symlink() for i in range(1,len(parts)+1)):continue
     approved=real.is_file()
     if approved:break
    if approved:break
   if not approved:raise Error('recording_path_rejected',403)
   if real.stat().st_size>256<<20:raise Error('recording_too_large',413)
   data=real.read_bytes()
   if hashlib.sha256(data).hexdigest()!=r['file_sha256']:raise Error('recording_hash_changed',409)
   return data,'application/json',f'{case["id"]}-{id}-tape.json'
  if kind=='scenario':
   fn=getattr(self.executor,'scenario',None) or getattr(self.executor,'scenario_for_recording',None)
   if fn:payload=fn(case,r,self.config)
   else:payload={'case_id':case['id'],'recording_id':id,'script':case.get('script'),'description':'用例固定脚本；完整工具剧本待解析','complete':False}
   return json.dumps(clean(payload),ensure_ascii=False,indent=2).encode(),'application/json',f'{case["id"]}-{id}-scenario.json'
  raise Error('not_found',404)

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*_):pass
 def reply(self,body,status=200,ctype='application/json; charset=utf-8',filename=None):
  data=body if isinstance(body,bytes) else json.dumps(body,ensure_ascii=False,allow_nan=False).encode()
  self.send_response(status)
  for k,v in {'Content-Type':ctype,'Content-Length':str(len(data)),'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"}.items():self.send_header(k,v)
  if filename:self.send_header('Content-Disposition','attachment; filename="'+filename+'"')
  self.end_headers()
  if self.command!='HEAD':self.wfile.write(data)
 def body(self):
  if self.headers.get('Origin')!=self.server.origin or self.headers.get('X-Aries-Console')!='1' or self.headers.get('Sec-Fetch-Site')=='cross-site':raise Error('same_origin_required',403)
  if self.headers.get_content_type()!='application/json' or self.headers.get('Transfer-Encoding'):raise Error('json_required',415)
  try:n=int(self.headers.get('Content-Length','0'))
  except ValueError:raise Error('invalid_length')
  if not 1<=n<=128<<10:raise Error('request_too_large',413)
  try:b=json.loads(self.rfile.read(n),parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
  except Exception:raise Error('invalid_json')
  if not isinstance(b,dict):raise Error('object_required')
  return b
 def do_GET(self):self.dispatch()
 def do_HEAD(self):self.dispatch()
 def do_POST(self):self.dispatch()
 def dispatch(self):
  try:
   if not hmac.compare_digest(self.headers.get('X-Aries-Case-Token',''),self.server.token):raise Error('unauthorized',401)
   u=urlsplit(self.path);path=unquote(u.path);query=parse_qs(u.query);store=self.server.store
   if self.command in ('GET','HEAD'):
    if path=='/api/health':return self.reply({'ok':True,'service':'case-center'})
    if path=='/api/catalog':return self.reply(store.catalog_public())
    if path=='/api/templates':
     env=query.get('environment',['huawei-gray-x86'])[0]
     if env not in ENV_IDS:raise Error('invalid_environment')
     return self.reply({'templates':store.executor.templates(env,store.config),'environment':env})
    if path=='/api/runs':return self.reply({'runs':store.runs(query.get('case_id',[None])[0])})
    m=re.fullmatch(r'/api/runs/([A-Za-z0-9_-]+)/artifacts/([0-9]+)',path)
    if m:
     data,ctype,name=store.artifact(m[1],int(m[2]));return self.reply(data,ctype=ctype,filename=name)
    if re.fullmatch(r'/reports/(CASE-[0-9]{3}\.(html|json)|CASE-001-(x86|arm)-flame\.svg|report\.css)',path):
     p=Path(self.server.web).parent/path.lstrip('/')
     if not p.is_file() or p.is_symlink():raise Error('report_not_found',404)
     return self.reply(p.read_bytes(),ctype=mimetypes.guess_type(p.name)[0] or 'text/plain')
    m=re.fullmatch(r'/api/runs/([A-Za-z0-9_-]+)',path)
    if m:return self.reply({'run':store.get(m[1])})
    m=re.fullmatch(r'/api/records/([A-Za-z0-9_-]+)(?:/(tape|scenario))?',path)
    if m:
     if m[2]:data,ctype,name=store.record_file(m[1],m[2]);return self.reply(data,ctype=ctype,filename=name)
     if m[1] not in store.records:raise Error('recording_not_found',404)
     return self.reply({'recording':store.public_record(store.records[m[1]][1])})
    if path in ('/','/index.html','/app.js','/style.css'):
     p=Path(self.server.web)/('index.html' if path=='/' else path.lstrip('/'))
     return self.reply(p.read_bytes(),ctype=mimetypes.guess_type(p.name)[0] or 'application/octet-stream')
    raise Error('not_found',404)
   b=self.body()
   if path=='/api/preflight':return self.reply(clean(store.preflight(b)))
   if path=='/api/runs':return self.reply({'run':store.submit(b)},202)
   m=re.fullmatch(r'/api/runs/([A-Za-z0-9_-]+)/cancel',path)
   if m:
    if b:raise Error('unexpected_fields')
    return self.reply({'run':store.cancel(m[1])})
   raise Error('not_found',404)
  except Error as e:self.reply({'error':e.code},e.status)
  except Exception as e:self.reply({'error':getattr(e,'code','request_failed'),'error_type':type(e).__name__,'reason':str(e)[:1000] if type(e).__name__=='Unavailable' else '请求未完成，请查看本次记录'},getattr(e,'status',500))
class Server(ThreadingHTTPServer):
 daemon_threads=True
 def __init__(self,address,store,token,origin,web):
  self.store,self.token,self.origin,self.web=store,token,origin,web;super().__init__(address,Handler)
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--config',required=True);ap.add_argument('--token-file',required=True);ap.add_argument('--port',type=int,default=19535);a=ap.parse_args()
 os.umask(0o077)
 import executor
 cfg=json.loads(Path(a.config).read_text());store=Store(cfg,executor)
 server=Server(('127.0.0.1',a.port),store,Path(a.token_file).read_text().strip(),cfg.get('origin','https://8.222.193.197'),Path(__file__).parent/'web')
 server.serve_forever()
if __name__=='__main__':main()
