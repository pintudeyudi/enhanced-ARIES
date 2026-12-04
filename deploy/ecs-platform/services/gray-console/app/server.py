#!/usr/bin/env python3
"""Independent authenticated gray console. Bind only loopback behind TLS proxy."""
from __future__ import annotations
import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import signal
import threading
import time
from urllib.parse import urlsplit, parse_qs
import uuid
from benchmarks import CATALOG, validate_parameters, run_suite
from gray_provider import GrayProvider, GrayError, GRAY_API, atomic_json, utc, checked_id
from sandbox_operations import SandboxOperations
from resident_sandboxes import ResidentSandboxes
from native_profiling import selection as profiling_selection
from sandbox_fingerprint import capture_guest_fingerprint, check_harness_dependencies

ROOT=Path(__file__).resolve().parent
ACTIVE={'queued','creating','running','cancelling','cleaning'}
KINDS={'resources','ppt_replay','custom','custom_replay'}
RECONCILABLE={'needs_attention','failed','cancelled','interrupted','cleanup_required'}
CLEANUP_RETRY_SECONDS=30

def clean_keys(obj,allowed):
    if not isinstance(obj,dict) or set(obj)-set(allowed):
        raise GrayError('unknown_or_forbidden_request_field',400)

def public_sandbox(row):
    return {**row,'status':row.get('state','unknown'),'expires_at':row.get('end_at'),'can_connect':bool(row.get('connectable') and not row.get('locked'))}

def sandbox_identity(row):
    """Allowlisted control-plane receipt, independent of result metrics."""
    return {k:deepcopy(row[k]) for k in ('id','sandbox_id','environment','architecture','template_id','build_id','template_name','image','cpu_count','memory_mb','sandbox_profile','harness_compatibility') if k in row}

class Engine:
    def __init__(self,provider,state_dir,native=None,max_jobs=2):
        self.provider,self.native=provider,native
        self.root=Path(state_dir);self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.lock=threading.RLock();self.jobs={};self.cancel_flags={};self.max_jobs=max_jobs;self.stopping=False;self.reconciling=False
        self.cleanup_recovery_ready=False;self.cleanup_recovery_running=False;self.cleanup_retry_at=0
        self.cleanup_recovery_stop=threading.Event();self.cleanup_recovery_thread=None
        self.residents=ResidentSandboxes(provider,self.root/'resident-sandboxes')
        self.sandbox_operations=SandboxOperations(provider,self.root/'sandbox-operations',public_sandbox,residents=self.residents)
        self.template_lock=threading.Lock();self.template_cache=[];self.template_checked_at=None
        self.template_last_refresh=0;self.template_refreshing=False
        self.template_error=None
        for f in sorted(self.root.glob('*/job.json')):
            try:
                job=json.loads(f.read_text());checked_id(job['id']);self.jobs[job['id']]=job
            except Exception:continue
        for job in self.jobs.values():
            if job['status'] in ACTIVE:
                job.update(status='interrupted',finished_at=utc(),error='控制台重启；任务不会自动重跑。清理正在核对。')
                if job.get('sandbox_mode')=='reused':
                    # Never recover a borrowed instance by deleting it. An old
                    # remote command could still be running after process loss.
                    sid=job.get('sandbox_id') or job.get('source_sandbox_id')
                    job.update(error='控制台重启；复用沙箱已保留并隔离，无法确认先前命令是否结束。',
                               cleanup={'sandbox_id':sid,'retained':True,'quarantined':True,'execution_stopped':False})
                    if sid:self.provider.quarantine_benchmark(sid,job['id'],'console_restarted_with_borrowed_job')
                job.setdefault('logs',[]).append({'at':utc(),'message':job['error']})
                self.save(job)
                # All interrupted records are reconciled after provider ownership is loaded.
        recovery=self.provider.recover_benchmark_sandboxes() if hasattr(self.provider,'recover_benchmark_sandboxes') else []
        threading.Thread(target=self.recover_owned,args=(recovery,),daemon=True).start()
    def recover_owned(self,records):
        for record in records:
            jid=record.get('job_id');sid=record['sandbox_id']
            if jid in self.jobs and self.jobs[jid].get('sandbox_mode')=='reused':continue
            try:
                cleanup=self.provider.delete(sid,owner=jid)
            except Exception as exc:cleanup={'absence_confirmed':False,'error':self.error(exc)}
            if jid in self.jobs:self.update(self.jobs[jid],sandbox_id=sid,cleanup=cleanup)
        with self.lock:self.cleanup_recovery_ready=True
        self.schedule_cleanup_reconciliation()
    def recover(self,job):
        if job.get('kind')!='resources':return
        if job.get('sandbox_mode')=='reused':return
        sid=job.get('sandbox_id')
        if not sid:return
        try:
            outcome=self.provider.delete(sid,owner=job['id'])
            self.update(job,cleanup=outcome)
        except Exception as exc:self.update(job,cleanup={'absence_confirmed':False,'error':self.error(exc)})
    def error(self,exc):
        return exc.code if isinstance(exc,GrayError) else self.provider.redact(str(exc))[:500]
    def save(self,job):
        folder=self.root/job['id'];folder.mkdir(exist_ok=True,mode=0o700)
        atomic_json(folder/'job.json',job)
    def update(self,job,**fields):
        with self.lock:
            job.update(fields);job['updated_at']=utc();self.save(job)
    def progress(self,job,event):
        with self.lock:
            event=dict(event);event.setdefault('at',utc())
            snapshot=event.get('progress')
            if isinstance(snapshot,dict) and isinstance(snapshot.get('model'),dict):
                model=snapshot['model'];completed_turns=model.get('requests_completed',0)
                suffix=' / 64' if job.get('kind')=='ppt_replay' else ''
                mode='回放' if job.get('kind') in ('ppt_replay','custom_replay') else '模型请求'
                event['message']=(event.get('message') or snapshot.get('phase') or '执行中')+' · '+mode+'完成 '+str(completed_turns)+suffix+' 轮'
            event['message']=self.provider.redact(event.get('message') or ((event.get('name','')+'：'+event.get('event','')).strip('：')) or 'working')
            if event.get('event')=='case_end' and event.get('result'):
                job.setdefault('result',{'cases':[],'status':'running'})['cases'].append(event['result'])
            job['logs'].append(event);job['logs']=job['logs'][-1000:]
            previous=job.get('progress',{}) if job.get('kind') in KINDS-{'resources'} else {}
            completed=event.get('completed',previous.get('completed',sum(x.get('event')=='case_end' for x in job['logs'])))
            total=event.get('total',previous.get('total',len(job.get('cases',[]))))
            job['progress']={'message':event['message'],'completed':completed,'total':total,'percent':round(100*completed/total) if total else 0}
            self.save(job)
    def capabilities(self):
        caps={k:{'available':False,'reason':'正在准备原生 Harness 运行配置'} for k in KINDS}
        caps['resources']={'available':True,'reason':''}
        if self.native:
            native=self.native.capabilities()
            for kind in ('ppt_replay','custom','custom_replay'):
                value=native.get(kind,False)
                caps[kind]=value if isinstance(value,dict) else {'available':bool(value),'reason':native.get('custom_reason' if kind=='custom' else 'reason','')}
                if native.get('blocked_jobs'):
                    caps[kind]={'available':False,'reason':'原生任务清理尚未确认，需要核对后再运行'}
        return caps
    def public(self,job,detail=True):
        value=deepcopy(job)
        if job.get('finished_at') and job.get('status') in ('needs_attention','cleanup_required'):
            # Presentation only: retain original progress/result evidence on disk.
            tasks=(job.get('result',{}).get('native_summary') or {}).get('tasks',[])
            grading_failed=any(t.get('evaluation_status')=='failed' for t in tasks if isinstance(t,dict))
            message='本次执行已结束；'+('评分失败，资源待核查' if grading_failed else '清理待核查')
            if (job.get('reconciliation') or {}).get('status')=='resolved':message+='；后续任务已解阻'
            value['progress']={**value.get('progress',{}),'terminal':True,'percent':None,'message':message}
        if job.get('started_at'):
            start=datetime.fromisoformat(job['started_at'])
            end=datetime.fromisoformat(job['finished_at']) if job.get('finished_at') else datetime.now(timezone.utc)
            value['elapsed_seconds']=max(0,(end-start).total_seconds())
            value['duration_scope']=('控制台端到端耗时，包含复用沙箱校验、工具准备、测试和本次目录清理' if job.get('sandbox_mode')=='reused' else '控制台端到端耗时，包含沙箱创建、工具准备、测试和清理')
            if job.get('finished_at'):value['duration_seconds']=value['elapsed_seconds']
        artifacts=[]
        for item in value.get('result',{}).get('artifacts',[]):
            path=item.get('path','');digest=item.get('sha256','')
            if re.fullmatch(r'[a-f0-9]{64}',digest) and path.startswith('artifacts/') and '..' not in path and '\\' not in path:
                artifacts.append({k:item[k] for k in ('name','bytes','sha256') if k in item}|{'id':digest,'url':'/api/jobs/'+job['id']+'/artifacts/'+digest})
        value['artifacts']=artifacts
        if 'result' in value:value['result']['artifacts']=artifacts
        if not detail:value.pop('logs',None);value.pop('result',None)
        return value
    def state(self):
        self.schedule_cleanup_reconciliation()
        with self.lock:
            jobs=sorted(self.jobs.values(),key=lambda j:j['created_at'],reverse=True)
            active=[j['id'] for j in jobs if j['status'] in ACTIVE]
            templates=[]
            p=ROOT/'prompt_templates.json'
            if p.exists():templates=json.loads(p.read_text())
            return {'environment':{'name':'gray','endpoint':GRAY_API,'architectures':['x86','arm'],'locked':True},
              'catalog':CATALOG,'capabilities':self.capabilities(),'jobs':[self.public(j,False) for j in jobs[:200]],
              'active_job_id':active[0] if active else None,'active_job_ids':active,'prompt_templates':templates,
              'features':{'sandbox_operations':True,'reusable_sandboxes':True,'reusable_harness':True,'resident_sandboxes':True,'cleanup_reconciliation':True,'template_selection':True,'resource_template_selection':True,'retained_creation_diagnostics':True},'sandbox_operations':self.sandbox_operations.list(),
              'limits':{'parallel_resource_jobs':self.max_jobs,'sandbox_ttl_seconds':3600}}
    def sandbox_inventory(self):
        # This cache is display-only. Actual creation and connection keep fresh
        # template/build checks in GrayProvider, independently of these rows.
        catalog=self.template_inventory()
        snapshot={'templates':catalog['templates'],'templates_checked_at':catalog['checked_at'],
                  'templates_refreshing':catalog['refreshing'],'templates_error':catalog.get('error')}
        residency=self.residents.snapshot()
        return {**snapshot,'sandboxes':[{**public_sandbox(x),'residency':residency.get(x['id'])} for x in self.provider.list_sandboxes()]}
    def template_inventory(self,refresh=False):
        with self.template_lock:
            age=time.monotonic()-self.template_last_refresh
            if not self.template_refreshing and (self.template_last_refresh==0 or age>300 or refresh and age>5):
                self.template_refreshing=True
                self.template_last_refresh=time.monotonic()
                threading.Thread(target=self.refresh_template_display,args=(refresh,),daemon=True).start()
            return {'templates':deepcopy(self.template_cache),'checked_at':self.template_checked_at,
                    'refreshing':self.template_refreshing,'error':self.template_error,'environment':'gray','endpoint':GRAY_API}
    def refresh_template_display(self,refresh=False):
        try:
            rows=self.provider.template_inventory(refresh=True) if refresh else self.provider.template_inventory()
            with self.template_lock:self.template_cache=rows;self.template_checked_at=utc();self.template_error=None
        except Exception as exc:
            with self.template_lock:self.template_error=self.error(exc)
        finally:
            with self.template_lock:self.template_last_refresh=time.monotonic();self.template_refreshing=False
    def get(self,jid):
        checked_id(jid)
        with self.lock:
            if jid not in self.jobs:raise GrayError('job_not_found',404)
            return self.public(self.jobs[jid])
    def reconcile_cleanup(self,jid):
        checked_id(jid)
        with self.lock:
            if jid not in self.jobs:raise GrayError('job_not_found',404)
            job=self.jobs[jid]
            if self.stopping:raise GrayError('console_restarting',503)
            if self.reconciling:raise GrayError('cleanup_reconciliation_in_progress',409)
            if not self.native or not hasattr(self.native,'reconcile_cleanup'):raise GrayError('cleanup_reconciliation_unavailable',409)
            if job.get('kind')=='resources' or job.get('kind') not in KINDS:raise GrayError('cleanup_reconciliation_not_harness',409)
            if job.get('status') not in RECONCILABLE or not job.get('finished_at'):raise GrayError('cleanup_reconciliation_not_eligible',409)
            if any(row.get('status') in ACTIVE for row in self.jobs.values()):raise GrayError('cleanup_reconciliation_active_jobs',409)
            if (job.get('reconciliation') or {}).get('status')=='resolved':
                return {'job':self.public(job),'reconciliation':deepcopy(job['reconciliation'])}
            self.reconciling=True
            snapshot=deepcopy(job)
        try:
            try:
                outcome=self.native.reconcile_cleanup(snapshot)
            except Exception:
                outcome={'status':'blocked','code':'reconciliation_failed','message':'本次复核未完成，保留阻断；可稍后重试。','checked_at':utc(),'checks':[]}
            with self.lock:
                # This is a new observation, never a rewrite of the historical
                # run result or a claim that its original cleanup succeeded.
                previous=job.get('reconciliation')
                if previous!=outcome:
                    logs=job.get('logs',[]) + [{'at':utc(),'event':'cleanup_reconciliation','message':outcome['message']}]
                    self.update(job,reconciliation=outcome,logs=logs[-1000:])
                return {'job':self.public(job),'reconciliation':deepcopy(outcome)}
        finally:
            with self.lock:self.reconciling=False

    def schedule_cleanup_reconciliation(self):
        with self.lock:
            if (not self.cleanup_recovery_ready or self.cleanup_recovery_running or self.stopping or self.reconciling
                    or not self.native or not hasattr(self.native,'reconcile_cleanup')
                    or time.monotonic()<self.cleanup_retry_at
                    or any(job.get('status') in ACTIVE for job in self.jobs.values())):return
            pending=self._cleanup_candidates()
            if not pending:return
            self.cleanup_recovery_running=True
            self.cleanup_recovery_thread=threading.Thread(target=self._reconcile_finished,args=(pending,),daemon=True)
            try:self.cleanup_recovery_thread.start()
            except Exception:
                self.cleanup_recovery_running=False
                self.cleanup_recovery_thread=None
                self.cleanup_retry_at=time.monotonic()+CLEANUP_RETRY_SECONDS

    def _cleanup_candidates(self):
        blocked=self.native.capabilities().get('ppt_replay',{}).get('blocked_jobs',[])
        return [job['id'] for job in self.jobs.values() if job['id'] in blocked and job.get('kind') in KINDS-{'resources'}
                and job.get('status') in RECONCILABLE and job.get('finished_at')
                and (job.get('reconciliation') or {}).get('status')!='resolved']

    def _reconcile_finished(self,pending):
        try:
            while pending:
                for jid in pending:
                    try:self.reconcile_cleanup(jid)
                    except GrayError:break  # Recheck admission before retrying; never interrupt active work.
                with self.lock:
                    if self.stopping:return
                    pending=self._cleanup_candidates()
                    if not pending:return
                    self.cleanup_retry_at=time.monotonic()+CLEANUP_RETRY_SECONDS
                if self.cleanup_recovery_stop.wait(CLEANUP_RETRY_SECONDS):return
        finally:
            with self.lock:
                self.cleanup_recovery_running=False
                self.cleanup_retry_at=0

    def start(self,body):
        self.schedule_cleanup_reconciliation()
        clean_keys(body,{'kind','architecture','cases','parameters','request_id','prompt','task_name','source_job_id','acknowledge_real_model','sandbox_id','profiling','template_id','build_id'})
        kind=body.get('kind','resources');arch=body.get('architecture')
        if kind not in KINDS or arch not in ('x86','arm'):raise GrayError('invalid_job_kind_or_architecture',400)
        template_fields=set(body)&{'template_id','build_id'}
        if template_fields:
            if kind!='resources' or 'sandbox_id' in body:
                raise GrayError('template_selection_requires_temporary_resources',400)
            if template_fields!={'template_id','build_id'}:
                raise GrayError('template_build_pair_required',400)
            checked_id(body['template_id']);checked_id(body['build_id'])
        try:selected_profiling=profiling_selection(body.get('profiling'))
        except ValueError as exc:raise GrayError(str(exc),400) from None
        if kind!='ppt_replay' and selected_profiling['enabled']:raise GrayError('profiling_only_supported_for_ppt_replay',400)
        request_id=body.get('request_id');checked_id(request_id)
        borrowed_sid=checked_id(body['sandbox_id']) if 'sandbox_id' in body else None
        digest=hashlib.sha256(json.dumps(body,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        with self.lock:
            if self.stopping:raise GrayError('console_restarting',503)
            if self.reconciling:raise GrayError('cleanup_reconciliation_in_progress',409)
            for old in self.jobs.values():
                if old['request_id']==request_id:
                    if old['request_digest']!=digest:raise GrayError('request_id_reused_with_different_payload',409)
                    return self.public(old)
        if not self.capabilities()[kind]['available']:raise GrayError('native_capability_not_ready',409)
        if selected_profiling['enabled']:
            try:self.native.profiling_binary({'kind':kind},verify=False)
            except (ValueError,OSError) as exc:raise GrayError(str(exc),409) from None
        if borrowed_sid and kind!='resources' and not self.capabilities()[kind].get('reusable'):
            raise GrayError('native_reuse_protocol_not_ready',409)
        params={}
        if kind=='resources':
            if set(body)&{'prompt','task_name','source_job_id','acknowledge_real_model'}:raise GrayError('incompatible_request_fields',400)
            try:params=validate_parameters(body.get('cases'),body.get('parameters'))
            except ValueError as exc:raise GrayError(str(exc),400) from None
        else:
            if set(body)&{'cases','parameters'}:raise GrayError('incompatible_request_fields',400)
            if kind=='custom':
                if body.get('acknowledge_real_model') is not True:raise GrayError('real_model_acknowledgement_required',400)
                prompt=body.get('prompt','')
                if not isinstance(prompt,str) or not prompt.strip() or len(prompt.encode())>8192:raise GrayError('prompt_required_max_8192_bytes',400)
                name=body.get('task_name','自定义任务')
                if not isinstance(name,str) or len(name)>120:raise GrayError('task_name_too_long',400)
            if kind=='custom_replay':
                source=self.get(body.get('source_job_id'))
                if not source.get('replay_available'):raise GrayError('source_tape_not_ready',409)
        digest=hashlib.sha256(json.dumps(body,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        with self.lock:
            if self.stopping:raise GrayError('console_restarting',503)
            if self.reconciling:raise GrayError('cleanup_reconciliation_in_progress',409)
            for old in self.jobs.values():
                if old['request_id']==request_id:
                    if old['request_digest']!=digest:raise GrayError('request_id_reused_with_different_payload',409)
                    return self.public(old)
            if sum(j['status'] in ACTIVE for j in self.jobs.values())>=self.max_jobs:raise GrayError('parallel_job_limit',409)
            if kind!='resources' and any(j['status'] in ACTIVE and j['kind']!='resources' for j in self.jobs.values()):raise GrayError('native_harness_proxy_busy',409)
            jid='gray-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+uuid.uuid4().hex[:10]
            # Reserve before publishing/starting the job. Provider shares this
            # durable exclusive reservation with terminal-open and deletion.
            box=self.provider.reserve_job(borrowed_sid,arch,jid,kind=kind) if borrowed_sid else None
            job={**body,'id':jid,'kind':kind,'architecture':arch,'environment':'gray','endpoint':GRAY_API,
                 'profiling':selected_profiling,
                 'created_at':utc(),'updated_at':utc(),'status':'queued','request_digest':digest,'logs':[],
                 'replay_available':False,'parameters':params,'progress':{'message':'等待工作线程','percent':0},
                 'sandbox_mode':'reused' if borrowed_sid else 'temporary','retained':bool(borrowed_sid),
                 'source_sandbox_id':borrowed_sid,'cache_state':'reused_uncontrolled' if borrowed_sid else 'new_sandbox_not_cold_verified'}
            if box:job.update(sandbox_id=borrowed_sid,sandbox=public_sandbox(box),comparison_caveat='复用原沙箱会延续缓存和后台状态；本次不会清空缓存，不能直接视为冷启动对照。')
            if box:job['sandbox_identity']=sandbox_identity(box)
            try:
                self.jobs[jid]=job;self.cancel_flags[jid]=threading.Event();self.save(job)
                threading.Thread(target=self.execute,args=(job,),daemon=True).start()
            except Exception:
                self.jobs.pop(jid,None);self.cancel_flags.pop(jid,None)
                if borrowed_sid:self.provider.release(borrowed_sid,jid)
                raise
            return self.public(job)
    def execute(self,job):
        flag=self.cancel_flags[job['id']];borrowed=job.get('sandbox_mode')=='reused'
        sid=job.get('sandbox_id') if borrowed else None;result=None;failure=None;suite_entered=False
        preflight_stopped=True
        try:
            if flag.is_set():raise InterruptedError('cancelled before start')
            self.update(job,status='creating',started_at=utc())
            if borrowed:
                self.progress(job,{'message':'已独占预留原沙箱；正在重新核对灰度模板、build 和实际架构','event':'reuse_verification'})
                prepare=self.provider.prepare_benchmark if job['kind']=='resources' else self.provider.prepare_harness
                box=prepare(sid,job['architecture'],job['id'])
                self.update(job,sandbox=public_sandbox(box),sandbox_identity=sandbox_identity(box))
                if flag.is_set():raise InterruptedError('cancelled after reuse verification')
                if job['kind']!='resources' and box.get('template_id'):
                    self.progress(job,{'event':'template_preflight','message':'检查所选模板的Harness与评分依赖；尚未调用模型或运行回放'})
                    precheck=check_harness_dependencies(self.provider,sid,job['kind'])
                    preflight_stopped=precheck.get('execution_stopped') is True
                    self.update(job,template_preflight=precheck,benchmark_prep_policy='harness_prerequisite_presence_and_guest_snapshot_v1')
                    if precheck.get('status')!='passed':
                        self.progress(job,{'event':'template_preflight_blocked','message':'模板依赖检查未通过：'+(', '.join(precheck.get('missing_required',[])) or precheck.get('reason','依赖状态未确认'))})
                        raise GrayError('harness_template_dependencies_unavailable',409)
                    fingerprint=capture_guest_fingerprint(self.provider,sid)
                    preflight_stopped=fingerprint.get('execution_stopped') is True
                    self.update(job,environment={'kernel':fingerprint.get('kernel_release'),'kernel_snapshot':fingerprint})
                    if not preflight_stopped:raise GrayError('template_fingerprint_execution_unconfirmed',409)
                    if flag.is_set():raise InterruptedError('cancelled after template preflight')
            if job['kind']=='resources':
                if borrowed:
                    self.progress(job,{'message':'使用已独占锁定并核验的灰度沙箱；缓存状态沿用，不自动删除沙箱','event':'reusing'})
                else:
                    self.progress(job,{'message':'核对灰度模板和 build，创建独立测试沙箱','event':'creating'})
                    # Selection belongs to this immutable job request. Passing the
                    # exact build must fail closed, never retry a default template.
                    selected_template={k:job[k] for k in ('template_id','build_id')} if 'template_id' in job else {}
                    box=self.provider.create(job['architecture'],purpose='benchmark',ttl_seconds=3600,job_id=job['id'],**selected_template);sid=box['id']
                    self.update(job,sandbox_id=sid,sandbox=public_sandbox(box),sandbox_identity=sandbox_identity(box))
                    self.provider.acquire(sid,job['id'])
                if flag.is_set():raise InterruptedError('cancelled after creation')
                self.update(job,status='running')
                self.progress(job,{'message':'沙箱架构核对通过，执行所选测试','event':'running'})
                suite_entered=True
                kwargs={'borrowed':True} if borrowed else {}
                result=run_suite(self.provider,sid,self.root/job['id'],job['cases'],job['parameters'],lambda e:self.progress(job,e),flag,**kwargs)
            else:
                self.update(job,status='running')
                suite_entered=True
                result=self.native.run(job,self.root/job['id'],lambda e:self.progress(job,e),flag)
            if isinstance(result,dict):
                if job.get('sandbox_identity'):
                    result['sandbox_identity']=deepcopy(job['sandbox_identity'])
                    result['control_endpoint']=GRAY_API
                if job.get('environment'):result.setdefault('environment',deepcopy(job['environment']))
                if job.get('template_preflight'):result['template_preflight']=deepcopy(job['template_preflight'])
                if job.get('benchmark_prep_policy'):result['benchmark_prep_policy']=job['benchmark_prep_policy']
                if job.get('sandbox_identity') or job.get('environment'):
                    atomic_json(self.root/job['id']/'report.json',result)
            self.update(job,result=result)
        except BaseException as exc:
            failure=self.error(exc);self.progress(job,{'event':'error','message':failure})
            if job.get('template_preflight') and not suite_entered:
                result={'schema':1,'suite':'aries-gray-harness-preflight-v1','status':'failed',
                        'benchmark_started':False,'cases':[],'reason':failure,
                        'template_preflight':deepcopy(job['template_preflight']),
                        'sandbox_identity':deepcopy(job.get('sandbox_identity',{})),
                        'environment':deepcopy(job.get('environment',{})),
                        'control_endpoint':GRAY_API,'execution_stopped':preflight_stopped}
                atomic_json(self.root/job['id']/'report.json',result)
                self.update(job,result=result)
        finally:
            cleanup=None
            if sid:
                self.update(job,status='cleaning')
                if borrowed:
                    safe=bool(preflight_stopped and (not suite_entered or (result and result.get('safe_to_reuse') is True)))
                    cleanup={'sandbox_id':sid,'retained':True,'execution_stopped':preflight_stopped and (not suite_entered or bool(result and result.get('execution_stopped'))),
                             'scratch_cleanup':result.get('scratch_cleanup') if result else {'status':'not_started'},
                             'native_lease':result.get('borrowed_lease') if result else None,'quarantined':not safe}
                    self.progress(job,{'event':'cleanup','message':('保留任务沙箱，任务租约已释放；独立评分沙箱按原流程删除' if job['kind']!='resources' else '保留沙箱；本次专属目录已清理，可再次选择测试') if safe else '保留并隔离沙箱；命令结束或清理未确认，禁止继续测试和连接'})
                    try:
                        if safe:self.provider.release(sid,job['id'])
                        else:self.provider.quarantine_benchmark(sid,job['id'],'benchmark_execution_or_cleanup_unconfirmed')
                    except Exception as exc:
                        cleanup.update(quarantined=True,error=self.error(exc))
                else:
                    self.progress(job,{'event':'cleanup','message':'删除本次创建的灰度沙箱并验证不存在'})
                    try:cleanup=self.provider.delete(sid,owner=job['id'])
                    except Exception as exc:cleanup={'absence_confirmed':False,'error':self.error(exc)}
                    self.provider.release(sid,job['id'])
            if cleanup:self.update(job,cleanup=cleanup)
            if flag.is_set():status='cancelled'
            elif failure:status='failed'
            elif result and result.get('status') not in ('completed','success','passed','succeeded'):status=result.get('status','failed')
            else:status='completed'
            if cleanup and ((cleanup.get('quarantined') if borrowed else not cleanup.get('absence_confirmed'))) and status=='completed':status='cleanup_required'
            self.update(job,status=status,finished_at=utc(),error=failure,
                        replay_available=bool(result and result.get('replay_available')),
                        progress={'message':{'completed':'测试完成，报告已保存','cancelled':'已取消','failed':'测试失败，请查看日志','needs_attention':'本次执行已结束；评分或清理待核查','cleanup_required':'本次执行已结束；清理待核查'}.get(status,status),'terminal':True,'percent':100 if status=='completed' else None})
            self.schedule_cleanup_reconciliation()
    def cancel(self,jid):
        self.get(jid)
        with self.lock:
            job=self.jobs[jid]
            if job['status'] not in ACTIVE:return self.public(job)
            self.cancel_flags[jid].set();self.update(job,status='cancelling')
            if job.get('sandbox_mode')=='reused':
                self.progress(job,{'event':'cancelling','message':'已请求取消；等待当前命令结束后清理本次目录，沙箱将保留'})
            sid=job.get('sandbox_id')
        if sid and job.get('sandbox_mode')!='reused':
            def cleanup():
                try:self.update(job,cleanup=self.provider.delete(sid,owner=jid))
                except Exception as exc:self.progress(job,{'event':'cancel_cleanup','message':self.error(exc)})
            threading.Thread(target=cleanup,daemon=True).start()
        if self.native and job['kind']!='resources':self.native.cancel(jid)
        return self.get(jid)
    def stop(self):
        with self.lock:
            self.stopping=True
            self.cleanup_recovery_stop.set()
            recovery=self.cleanup_recovery_thread
        self.sandbox_operations.stopping=True
        self.residents.close()
        for jid in list(self.jobs):
            if self.jobs[jid]['status'] in ACTIVE:self.cancel(jid)
        if recovery and recovery is not threading.current_thread():recovery.join(timeout=5)
    def quarantine_unfinished_borrowed(self):
        # Shutdown may exceed its grace period while a remote command is active.
        # Persist the barrier before the process exits; do not destroy the box.
        for job in list(self.jobs.values()):
            if job['status'] in ACTIVE and job.get('sandbox_mode')=='reused':
                self.provider.quarantine_benchmark(job['sandbox_id'],job['id'],'console_shutdown_command_unconfirmed')

class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,engine,proxy_token,origin,concurrent_replays=None,script_batches=None):
        self.engine=engine;self.proxy_token=proxy_token;self.origin=origin
        self.concurrent_replays=concurrent_replays
        self.script_batches=script_batches
        super().__init__(address,Handler)

class Handler(BaseHTTPRequestHandler):
    server_version='AriesGrayConsole/1'
    def log_message(self,fmt,*args):pass
    def respond(self,obj,status=200,filename=None):
        raw=json.dumps(obj,ensure_ascii=False,allow_nan=False).encode()
        return self.bytes(raw,'application/json; charset=utf-8',status,filename)
    def bytes(self,raw,ctype,status=200,filename=None):
        self.send_response(status);self.send_header('Content-Type',ctype);self.send_header('Content-Length',str(len(raw)))
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        if filename:self.send_header('Content-Disposition','attachment; filename="'+filename+'"')
        self.end_headers()
        if self.command!='HEAD':self.wfile.write(raw)
    def body(self):
        if self.headers.get_content_type()!='application/json':raise GrayError('json_required',415)
        if self.headers.get('X-Aries-Console')!='1':raise GrayError('console_header_required',403)
        origin=self.headers.get('Origin')
        if origin and origin!=self.server.origin:raise GrayError('cross_origin_forbidden',403)
        if self.headers.get('Sec-Fetch-Site')=='cross-site':raise GrayError('cross_site_forbidden',403)
        if self.headers.get('Transfer-Encoding'):raise GrayError('chunked_body_not_supported',400)
        try:n=int(self.headers.get('Content-Length','0'))
        except ValueError:raise GrayError('invalid_content_length',400)
        if n<0 or n>131072:raise GrayError('request_too_large',413)
        try:return json.loads(self.rfile.read(n) or b'{}')
        except Exception:raise GrayError('invalid_json',400)
    def do_GET(self):self.dispatch()
    def do_HEAD(self):self.dispatch()
    def do_POST(self):self.dispatch()
    def do_DELETE(self):self.dispatch()
    def dispatch(self):
        try:
            if not hmac.compare_digest(self.headers.get('X-Aries-Proxy-Token',''),self.server.proxy_token):raise GrayError('authentication_required',401)
            parsed=urlsplit(self.path);path=parsed.path
            if path.startswith('/console/'):path=path[8:]
            if path=='/console':path='/'
            e=self.server.engine;p=e.provider
            body=self.body() if self.command in ('POST','DELETE') else None
            if path=='/api/script-batches' or path.startswith('/api/script-batches/'):
                if parsed.query:raise GrayError('unknown_or_forbidden_request_field',400)
                batches=self.server.script_batches
                if batches is None:raise GrayError('script_batches_unavailable',503)
                if self.command in ('GET','HEAD'):
                    if path=='/api/script-batches':return self.respond(batches.inventory())
                    m=re.fullmatch(r'/api/script-batches/([a-f0-9-]{36})',path)
                    if m:return self.respond(batches.get(m[1]))
                    m=re.fullmatch(r'/api/script-batches/([a-f0-9-]{36})/artifacts/(json|csv)',path)
                    if m:
                        f,name,ctype=batches.artifact(m[1],m[2])
                        return self.bytes(Path(f).read_bytes(),ctype,filename=name)
                elif self.command=='POST':
                    if path=='/api/script-batches':return self.respond(batches.submit(body),202)
                    m=re.fullmatch(r'/api/script-batches/([a-f0-9-]{36})/(cancel|reconcile)',path)
                    if m:
                        clean_keys(body,set())
                        return self.respond(batches.cancel(m[1]) if m[2]=='cancel' else batches.reconcile(m[1]))
                raise GrayError('not_found',404)
            if path=='/api/concurrent-replays' or path.startswith('/api/concurrent-replays/'):
                if parsed.query:raise GrayError('unknown_or_forbidden_request_field',400)
                parallel=self.server.concurrent_replays
                if parallel is None:raise GrayError('concurrent_backend_unavailable',503)
                if self.command in ('GET','HEAD'):
                    if path=='/api/concurrent-replays':return self.respond(parallel.inventory())
                    m=re.fullmatch(r'/api/concurrent-replays/batches/([a-f0-9-]{36})',path)
                    if m:return self.respond(parallel.get_batch(m[1]))
                    m=re.fullmatch(r'/api/concurrent-replays/jobs/([A-Za-z0-9_-]+)/artifacts/([a-f0-9]{64})',path)
                    if m:
                        f,name=parallel.artifact(m[1],m[2])
                        raw=Path(f).read_bytes()
                        if hashlib.sha256(raw).hexdigest()!=m[2]:raise GrayError('artifact_hash_mismatch',409)
                        extension=Path(name).suffix
                        if not re.fullmatch(r'\.[a-zA-Z0-9]{1,8}',extension):extension='.bin'
                        return self.bytes(raw,mimetypes.guess_type(name)[0] or 'application/octet-stream',filename=m[2][:12]+extension)
                    m=re.fullmatch(r'/api/concurrent-replays/jobs/([A-Za-z0-9_-]+)',path)
                    if m:return self.respond({'job':parallel.get_job(m[1])})
                elif self.command=='POST':
                    if path=='/api/concurrent-replays':return self.respond(parallel.submit(body),202)
                    m=re.fullmatch(r'/api/concurrent-replays/jobs/([A-Za-z0-9_-]+)/(cancel|reconcile)',path)
                    if m:
                        clean_keys(body,set())
                        if m[2]=='cancel':return self.respond({'job':parallel.cancel(m[1])})
                        return self.respond(parallel.reconcile(m[1]))
                raise GrayError('not_found',404)
            if self.command in ('GET','HEAD'):
                if path=='/api/state':return self.respond(e.state())
                if path=='/api/health':return self.respond({'ok':True,'environment':'gray','endpoint':GRAY_API})
                if path=='/api/sandboxes':return self.respond(e.sandbox_inventory())
                if path=='/api/templates':
                    query=parse_qs(parsed.query,keep_blank_values=True)
                    if set(query)-{'refresh'} or query.get('refresh',['0']) not in (['0'],['1']):raise GrayError('invalid_template_query',400)
                    return self.respond(e.template_inventory(refresh=query.get('refresh')==['1']))
                m=re.fullmatch(r'/api/sandbox-operations/([A-Za-z0-9_-]+)',path)
                if m:return self.respond({'operation':e.sandbox_operations.get(m[1])})
                m=re.fullmatch(r'/api/jobs/([A-Za-z0-9_-]+)/artifacts/([a-f0-9]{64})',path)
                if m:
                    e.get(m[1])
                    with e.lock:records=deepcopy(e.jobs[m[1]].get('result',{}).get('artifacts',[]))
                    item=next((a for a in records if a.get('sha256')==m[2]),None)
                    if not item:raise GrayError('artifact_not_found',404)
                    folder=(e.root/m[1]/'artifacts').resolve();f=(e.root/m[1]/item['path'])
                    if f.is_symlink() or folder not in f.resolve().parents or not f.is_file() or f.stat().st_size>32<<20:raise GrayError('artifact_path_forbidden',403)
                    raw=f.read_bytes()
                    if hashlib.sha256(raw).hexdigest()!=m[2]:raise GrayError('artifact_hash_mismatch',409)
                    extension=f.suffix if re.fullmatch(r'\.[a-zA-Z0-9]{1,8}',f.suffix) else '.bin'
                    return self.bytes(raw,mimetypes.guess_type(f.name)[0] or 'application/octet-stream',filename=m[2][:12]+extension)
                m=re.fullmatch(r'/api/jobs/([A-Za-z0-9_-]+)(/report)?',path)
                if m:
                    job=e.get(m[1]);return self.respond(job.get('result',job) if m[2] else job,filename=m[1]+'.json' if m[2] else None)
                m=re.fullmatch(r'/api/terminals/([A-Za-z0-9_-]+)',path)
                if m:
                    try:cursor=int(parse_qs(parsed.query).get('cursor',['0'])[0])
                    except ValueError:raise GrayError('invalid_cursor',400)
                    row=p.terminal_read(m[1],cursor);return self.respond({**row,'output':row.get('data',''),'closed':row['state'] not in ('running','opening')})
                if path in ('/','/index.html','/app.js','/script-batches.js','/style.css'):
                    f=ROOT/'web'/('index.html' if path=='/' else path[1:])
                    if not f.is_file():raise GrayError('frontend_not_installed',503)
                    return self.bytes(f.read_bytes(),mimetypes.guess_type(f.name)[0] or 'application/octet-stream')
            elif self.command=='POST':
                if path=='/api/jobs':return self.respond({'job':e.start(body)},202)
                if path=='/api/sandbox-operations':return self.respond({'operation':e.sandbox_operations.start(body)},202)
                m=re.fullmatch(r'/api/sandbox-operations/([A-Za-z0-9_-]+)/release-unknown',path)
                if m:
                    clean_keys(body,{'attempt_id','acknowledge_unknown'})
                    if parsed.query:raise GrayError('unknown_or_forbidden_request_field',400)
                    if body.get('acknowledge_unknown') is not True:raise GrayError('unknown_creation_acknowledgement_required',400)
                    return self.respond({'operation':e.sandbox_operations.release_unknown(m[1],body.get('attempt_id'))})
                m=re.fullmatch(r'/api/sandbox-operations/([A-Za-z0-9_-]+)/recheck',path)
                if m:
                    clean_keys(body,set())
                    if parsed.query:raise GrayError('unknown_or_forbidden_request_field',400)
                    return self.respond({'operation':e.sandbox_operations.recheck_connection(m[1])},202)
                if path=='/api/sandboxes':
                    clean_keys(body,{'architecture','ttl_seconds'})
                    # Old tabs must refresh rather than retry an untracked POST.
                    raise GrayError('console_refresh_required',409)
                if path=='/api/terminals':
                    clean_keys(body,{'sandbox_id','cols','rows'})
                    row=p.terminal_open(body.get('sandbox_id'),body.get('cols',100),body.get('rows',30))
                    return self.respond({**row,'id':row['session_id']},201)
                m=re.fullmatch(r'/api/jobs/([A-Za-z0-9_-]+)/reconcile-cleanup',path)
                if m:clean_keys(body,set());return self.respond(e.reconcile_cleanup(m[1]))
                m=re.fullmatch(r'/api/jobs/([A-Za-z0-9_-]+)/cancel',path)
                if m:clean_keys(body,set());return self.respond({'job':e.cancel(m[1])})
                m=re.fullmatch(r'/api/sandboxes/([A-Za-z0-9_-]+)/residency',path)
                if m:
                    clean_keys(body,{'hours'})
                    return self.respond({'residency':e.residents.set(m[1],body.get('hours'))})
                m=re.fullmatch(r'/api/terminals/([A-Za-z0-9_-]+)/(input|resize)',path)
                if m:
                    if m[2]=='input':clean_keys(body,{'data'});return self.respond(p.terminal_write(m[1],body.get('data')))
                    clean_keys(body,{'cols','rows'});return self.respond(p.terminal_resize(m[1],body.get('cols'),body.get('rows')))
            elif self.command=='DELETE':
                clean_keys(body,set())
                m=re.fullmatch(r'/api/sandboxes/([A-Za-z0-9_-]+)/residency',path)
                if m:return self.respond({'residency':e.residents.stop(m[1])})
                m=re.fullmatch(r'/api/sandboxes/([A-Za-z0-9_-]+)',path)
                if m:
                    outcome=p.delete(m[1])
                    e.residents.stop(m[1])
                    return self.respond(outcome)
                m=re.fullmatch(r'/api/terminals/([A-Za-z0-9_-]+)',path)
                if m:return self.respond(p.terminal_close(m[1]))
            raise GrayError('not_found',404)
        except GrayError as exc:self.respond({'error':exc.code},exc.status)
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception:self.respond({'error':'internal_error'},500)

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--config',required=True);ap.add_argument('--state',required=True);ap.add_argument('--proxy-token-file',required=True);ap.add_argument('--port',type=int,default=19527);ap.add_argument('--origin',default='https://8.222.193.197');ap.add_argument('--native-config');args=ap.parse_args()
    os.umask(0o077)
    provider=GrayProvider(args.config,Path(args.state)/'provider')
    native=None
    if args.native_config:
        from native_jobs import NativeRunner
        native=NativeRunner(provider,Path(args.state)/'native',args.native_config)
    engine=Engine(provider,Path(args.state)/'jobs',native)
    token=Path(args.proxy_token_file).read_text().strip()
    if len(token)<32:raise RuntimeError('proxy token too short')
    from concurrent_replays import ConcurrentReplays
    parallel=ConcurrentReplays(Path(args.state)/'concurrent-replays')
    from script_batches import ScriptBatches
    scripts=ScriptBatches(Path(args.state)/'script-batches',args.config,provider=provider)
    srv=Server(('127.0.0.1',args.port),engine,token,args.origin,parallel,scripts)
    def stop(signum,frame):
        engine.stop()
        threading.Thread(target=srv.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    srv.serve_forever(poll_interval=.5)
    deadline=time.monotonic()+180
    while (any(j['status'] in ACTIVE for j in engine.jobs.values()) or engine.sandbox_operations.busy()) and time.monotonic()<deadline:
        time.sleep(.2)
    engine.quarantine_unfinished_borrowed()
    srv.server_close()
if __name__=='__main__':main()
