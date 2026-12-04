'use strict';
(() => {
const $=id=>document.getElementById(id),key='aries-volcengine-template-sync-v1:'+new URL('./api/',location.href).pathname;
let rows=[],plan=null,job=null,busy=false,timer=null,storageOK=true,storageError='',previewBusy=false,submitting=false;
let historyRows=[],historyBusy=false,historyLoaded=false,historyError=false,historyRenderPending=false,resultRenderPending=false;
const states={queued:'等待执行',validating:'复核源模板',copying:'正在复制镜像',importing:'正在导入镜像',verifying:'正在核验火山模板与镜像',creating:'正在创建火山模板',ready:'镜像及火山模板已就绪',failed:'同步未完成',unknown:'旧请求结果未确认，可发起新的同步'};
const reasons={template_sync_not_configured:'同步服务尚未配置',template_sync_unreachable:'暂时无法连接同步服务',registry_credentials_unavailable:'缺少源镜像或火山镜像仓库凭据',gray_credentials_unavailable:'缺少华为灰度认证信息',volcengine_credentials_unavailable:'缺少火山原生 API 凭据',arm_or_unknown_architecture_unsupported:'当前仅支持 x86 / amd64，ARM 或未知架构未开放',source_steps_manual_review_required:'源接口未返回完整构建步骤；同步基础镜像和规格',source_ready_command_manual_review_required:'源就绪命令不迁移，使用目标平台就绪流程',source_start_command_unsupported:'源模板启动命令暂不支持同步',source_build_not_ready:'源 Build 尚未就绪',source_resources_unsupported:'源资源规格不支持',source_digest_required:'源镜像缺少固定摘要',source_image_not_approved:'源镜像不在已批准仓库范围内',source_changed_since_preview:'源模板或镜像在预览后变化，已阻止按旧计划继续',template_quota_exhausted:'火山模板配额已满，请联系管理员处理',template_quota_unconfirmed:'无法确认火山模板配额',target_repository_private_unconfirmed:'目标仓库未确认是私有仓库，已阻止上传',target_role_unconfigured:'火山模板镜像拉取角色尚未配置',gray_read_failed:'读取灰度模板失败',gray_build_not_listed:'所选 Build 不再属于源模板',sync_plan_not_found:'预览已失效，请重新预览',sync_plan_blocked:'预览条件未满足，请核对后重新预览',sync_worker_busy:'同步服务正在处理其他请求，请稍后重新预览',sync_job_limit:'同步记录已达上限，请联系管理员',sync_plan_already_submitted:'该预览已有提交记录，请核对原任务，不要另建请求',request_id_conflict:'请求编号与已有任务不一致，请核对原任务'};
Object.assign(reasons,{registry_authentication_failed:'镜像仓库认证失败，请管理员检查私有凭据',registry_tls_failed:'镜像仓库 TLS 校验失败，未跳过证书校验',registry_network_failed:'镜像仓库网络连接失败，请查询原同步请求确认结果',registry_storage_unavailable:'镜像仓库存储暂不可用，请管理员检查仓库状态',target_role_invalid:'火山模板镜像拉取角色格式无效',source_registry_credentials_unavailable:'缺少有效的华为源镜像仓库读取凭据',target_registry_credentials_unavailable:'缺少有效的火山目标镜像仓库推送凭据',registry_operation_failed:'镜像仓库读取或复制失败，请检查认证与网络；未自动重试'});
Object.assign(reasons,{
 target_registry_stopped_balance:'火山目标镜像仓库已停用（余额）；请恢复仓库后重新预览，当前不会推送镜像或创建模板',
 target_registry_not_running:'火山目标镜像仓库未运行；请恢复仓库后重新预览',
 target_tag_already_exists:'目标镜像标签已存在；已阻止覆盖，请核对原同步记录',
 target_template_name_already_exists:'目标模板名称已存在；已阻止重复创建，请核对原同步记录',
 target_registry_inventory_unconfirmed:'无法完整核对火山镜像仓库，请稍后重新预览',
 target_template_inventory_unconfirmed:'无法完整核对火山模板列表，请稍后重新预览',
 target_registry_domain_unconfirmed:'火山目标仓库域名尚未确认，已阻止上传',
 native_sdk_version_unverified:'服务端火山 SDK 版本未经核验，请管理员检查配置',
 volc_credentials_unavailable:'缺少火山原生 API 凭据，请管理员配置',
 volc_e2b_credentials_unavailable:'缺少火山模板构建 API 凭据，请管理员配置',
 target_precache_failed:'火山镜像预热失败，已停止后续模板创建',
 target_precache_timeout:'火山镜像预热结果尚未确认，请查询原请求',
 target_template_build_failed:'火山模板构建失败，请查看原记录',
 target_template_build_timeout:'火山模板构建结果尚未确认，请查询原请求',
 target_digest_unconfirmed:'目标镜像摘要尚未确认，请查询原请求',
 target_digest_mismatch:'目标镜像摘要与预览不一致，已停止后续步骤',
 sync_reconciliation_required:'已保留完成的阶段；请管理员核对原请求，系统不会自动续发写入',
 target_native_creation_not_configured:'火山镜像导入与模板创建入口尚未配置；请管理员完成目标接入后重新预览',
 sync_submission_disabled:'火山同步提交尚未启用；可查看源版本和预览，当前不会导入镜像或创建模板',
 target_not_ready:'火山目标暂未就绪',target_preflight_blocked:'提交前复核未通过，已停止后续写入',
 target_preview_invalid:'火山目标预览格式异常，已阻止执行',target_verification_incomplete:'火山模板或镜像导入证据不完整，请复核原请求',
 target_readback_unconfirmed:'火山结果尚未确认，请查询原请求',sync_interrupted:'同步服务曾中断；保留原请求，仅查询结果，不自动重发',
 template_sync_result_unconfirmed:'同步提交结果未确认，请查询原请求',configuration_changed_since_preview:'服务配置在预览后发生变化，请重新预览',
 source_digest_mismatch:'源镜像内容与固定摘要不一致',source_config_digest_mismatch:'源镜像配置与摘要不一致',
 source_amd64_manifest_unconfirmed:'未能唯一确认 linux/amd64 镜像清单',source_image_architecture_mismatch:'镜像实际平台并非 linux/amd64',
 source_image_config_invalid:'源镜像配置无法验证',source_image_manifest_invalid:'源镜像清单无法验证',
 source_image_secret_environment:'源镜像配置含敏感环境项，已阻止同步，请管理员处理',
 registry_operation_timeout:'镜像仓库操作超时，未自动重试',preview_evidence_incomplete:'预览缺少完整的源版本、镜像摘要、架构或资源证据，已阻止提交',
 gray_build_identity_mismatch:'灰度 Build 身份不一致',gray_template_identity_mismatch:'灰度模板身份不一致',sync_plan_limit:'同步预览记录已达上限，请联系管理员'
});
// Only explicit pre-submission rejections unlock a fresh preview. Timeouts,
// 5xx and an already-submitted plan stay unknown and never trigger another POST.
const rejectedBeforeSubmit=new Set(['invalid_identifier','invalid_request_id','invalid_plan_id','invalid_fields','invalid_json_request','sync_plan_not_found','sync_plan_blocked','sync_worker_busy','sync_job_limit','template_sync_not_configured','sync_submission_disabled']);
function explain(v){return reasons[v]||String(v||'');}
function recipeStatus(v){return {explicit_empty:'已确认无附加构建步骤',verified_recipe_empty:'源配方已审核：无附加构建步骤',reviewed_source_recipe:'已识别源就绪命令',invalid_not_migrated:'源构建步骤格式无法读取，按基础镜像同步',missing_not_migrated:'源接口未返回构建步骤，按基础镜像同步',nonempty_not_migrated:'附加构建步骤不迁移，按基础镜像同步',target_default:'采用目标平台默认就绪流程',empty:'源就绪命令为空',none:'源就绪命令为空'}[v]||v||'尚未确认';}
function setText(id,v){const el=$(id),text=String(v??'—');if(el.textContent!==text)el.textContent=text;}
function done(){return job&&['ready','failed','unknown'].includes(job.state);}
function activeJob(){return !!job&&!done();}
let checking=false;
function jobIssue(entry){return entry?.reason||explain(entry?.error_code||entry?.error)||'';}
function startHint(){
 if(activeJob())return '当前同步正在执行；结束或返回错误后可继续。';
 if(busy)return previewBusy?'正在检查源镜像与目标条件…':'正在提交请求…';
 if(!selected())return '选择源模板与 Build，然后检查并预览。';
 if(!plan)return '请检查并预览所选源模板；旧请求不会阻塞新的同步。';
 if(!plan.supported)return '暂不能同步：'+((plan.reasons||[]).map(explain).join('；')||'目标接口条件未满足。');
 return '可以发起新的独立同步请求。旧请求保留在历史记录，不需要人工审核。';
}
function controls(){
 const locked=busy||activeJob();
 $('sync-refresh').disabled=busy;$('sync-source').disabled=locked;
 $('sync-preview').disabled=locked||!$('sync-source').value;
 $('sync-start').disabled=locked||!plan?.supported;
 $('sync-check').disabled=checking||!job||job.rejected_before_submit===true;
 $('sync-new').hidden=!done();$('sync-new').disabled=busy;
 $('sync-history-refresh').disabled=historyBusy;
 $('sync-use-template').hidden=job?.state!=='ready'||typeof job.template_id!=='string';$('sync-use-template').disabled=busy;
 const hint=startHint();setText('sync-start-hint',hint);$('sync-start').title=hint;
 for(const button of $('sync-history-rows').querySelectorAll('button'))button.disabled=busy||historyBusy||activeJob()&&button.dataset.requestId!==job.request_id;
}
function error(v){const message=[storageError,v?explain(v):''].filter(Boolean).join('\n');setText('sync-error',message);$('sync-error').hidden=!message;}
function selected(){const value=$('sync-source').value;return /^[0-9]+$/.test(value)?rows[Number(value)]:null;}
function sameSource(a,b){return a&&b&&a.template_id===b.template_id&&a.build_id===b.build_id;}
function validJob(data,expectedId=null,expectedPlan=null){
 if(!data||typeof data!=='object'||Array.isArray(data))throw Error('同步回执格式错误');
 const id=data.request_id||data.id;
 if(typeof id!=='string'||!/^[A-Za-z0-9_-]{8,128}$/.test(id)||!Object.hasOwn(states,data.state))throw Error('同步回执格式错误');
 if(expectedId&&id!==expectedId)throw Error('同步回执身份不一致');
 if(data.id&&data.request_id&&data.id!==data.request_id)throw Error('同步回执身份不一致');
 if(data.target_provider&&data.target_provider!=='volcengine')throw Error('同步回执目标不是火山');
 if(data.state==='ready'&&(typeof data.template_id!=='string'||!data.template_id||data.image_imported!==true||data.target_identity_verified!==true))throw Error('同步就绪回执缺少模板或镜像导入证据');
 if(expectedPlan&&data.plan_id&&data.plan_id!==expectedPlan)throw Error('同步回执预览身份不一致');
 if(data.rejected_before_submit===true&&data.state!=='failed')throw Error('同步回执格式错误');
 return {...data,request_id:id,plan_id:data.plan_id||expectedPlan||undefined};
}
async function api(path,body){
 // Source inventory fans out to template/build reads behind a 90-second proxy.
 // Allow its response to arrive before the browser's deadline, like preview.
 const timeoutMs=body||path==='source-templates'?100000:15000;
 const c=new AbortController(),t=setTimeout(()=>c.abort(),timeoutMs);
 try{
  const r=await fetch('./api/template-sync/'+path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json','X-Aries-Console':'1'}:{},body:body?JSON.stringify(body):undefined,signal:c.signal,cache:'no-store',credentials:'same-origin',redirect:'error'});
  const d=await r.json();
  if(!r.ok){const e=Error(d.error_code||d.error||'请求失败');e.code=d.error_code||d.error;e.status=r.status;throw e;}
  return d;
 }catch(e){
  if(c.signal.aborted){
   const message=path==='source-templates'?'读取华为灰度源模板超时，请稍后点击“刷新源模板”重试。':
    path==='preview'?'检查并预览超时，请稍后重新预览。':
    body?'同步提交响应超时，请查询原请求确认结果。':'读取同步记录超时，请稍后重试。';
   const timeout=Error(message);timeout.code='template_sync_request_timeout';throw timeout;
  }
  throw e;
 }finally{clearTimeout(t);}
}
function save(){
 try{if(job)localStorage.setItem(key,JSON.stringify(job));else localStorage.removeItem(key);return true;}
 catch(_){storageOK=false;storageError='浏览器无法保存记录；服务端仍保留请求，新提交不受影响。';error('');return false;}
}
function showJob(){
 if(syncTextSelected($('sync-result'))){resultRenderPending=true;controls();return;}resultRenderPending=false;
 $('sync-result').hidden=!job;if(!job)return;
 setText('sync-job-state',states[job.state]||job.state);setText('sync-job-id',job.request_id||job.id);
 setText('sync-job-target',job.template_id||job.target_template_id||'待创建');
 setText('sync-job-error',jobIssue(job));
 setText('sync-job-verification','镜像导入：'+(job.image_imported===true?'已确认':'待确认')+' · 目标镜像摘要：'+(job.image_digest_verified===true?'已核验':'未核验')+' · 模板身份：'+(job.target_identity_verified===true?'已核验':'待确认'));
 setText('sync-job-details',JSON.stringify(job,null,2));setText('sync-job-runtime',job.state==='ready'?(job.runtime_verified===true?'该记录包含沙箱运行验证；创建实例时仍以实际状态为准。':'镜像与模板定义已就绪；沙箱启动和运行能力尚未验证。选用模板只填入上方创建表单，不会自动创建沙箱。'):'');controls();
}

function syncTextSelected(element){const selection=window.getSelection();if(!selection||selection.isCollapsed)return false;for(let i=0;i<selection.rangeCount;i++){try{if(selection.getRangeAt(i).intersectsNode(element))return true;}catch(_){}}return false;}
function rememberJob(){if(!job||job.rejected_before_submit)return;const index=historyRows.findIndex(row=>row.request_id===job.request_id);if(index>=0)historyRows[index]=job;else historyRows.unshift(job);renderHistory();if(historyLoaded&&!historyBusy)historyStatus();}
function historyStatus(){const active=historyRows.some(value=>!['ready','failed'].includes(value.state));setText('sync-history-status','服务器已保存 '+historyRows.length+' 条同步记录；换浏览器后也可查看。'+(active?'有进行中或待确认的请求，请查看原记录。':''));}
function renderHistory(){
 if(syncTextSelected($('sync-history-rows'))){historyRenderPending=true;return;}historyRenderPending=false;
 const container=$('sync-history-rows');
 if(container.children.length===historyRows.length&&historyRows.every((entry,i)=>container.children[i].dataset.requestId===entry.request_id&&container.children[i].dataset.signature===JSON.stringify(entry))){$('sync-history-empty').hidden=historyRows.length>0;controls();return;}
 const old=new Map([...container.children].map(row=>[row.dataset.requestId,row])),fragment=document.createDocumentFragment();
 for(const entry of historyRows){
  let row=old.get(entry.request_id);const signature=JSON.stringify(entry);
  if(!row||row.dataset.signature!==signature){
   row=document.createElement('tr');row.dataset.requestId=entry.request_id;row.dataset.signature=signature;
   for(const value of [entry.created_at?new Date(entry.created_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'—',entry.source?.name||entry.source?.template_id||'—',states[entry.state],entry.template_id||'待创建']){const cell=document.createElement('td');cell.textContent=String(value);row.append(cell);}
   const action=document.createElement('td'),button=document.createElement('button');button.type='button';button.className='button small';button.textContent='查看记录';button.dataset.requestId=entry.request_id;
   button.onclick=()=>{if(busy||submitting||historyBusy||job&&!done()&&job.request_id!==entry.request_id)return;const selected=historyRows.find(value=>value.request_id===entry.request_id);if(!selected)return;clearTimeout(timer);job=validJob(selected);plan=null;$('sync-plan').hidden=true;save();showJob();check();};action.append(button);row.append(action);
  }fragment.append(row);
 }
 container.replaceChildren(fragment);$('sync-history-empty').hidden=historyRows.length>0;controls();
}
async function loadHistory(){
 if(historyBusy)return false;historyBusy=true;controls();setText('sync-history-status','正在读取服务器保存的同步记录…');
 try{
  const result=await api('sync-jobs');if(!Array.isArray(result.jobs)||result.jobs.length>1000)throw Error('同步历史格式错误');
  const next=result.jobs.map(value=>validJob(value));if(new Set(next.map(value=>value.request_id)).size!==next.length)throw Error('同步历史请求编号重复');
  historyRows=next;historyLoaded=true;historyError=false;
  renderHistory();historyStatus();return true;
 }catch(e){historyLoaded=false;historyError=true;setText('sync-history-status','历史读取失败：'+explain(e.message)+'。可以继续提交新的同步，稍后刷新历史。');return false;}
 finally{historyBusy=false;controls();}
}

function schedule(){clearTimeout(timer);if(job&&!['ready','failed','unknown'].includes(job.state))timer=setTimeout(check,5000);}
async function load(){
 if(busy||submitting)return;
 const previous=selected();busy=true;plan=null;$('sync-plan').hidden=true;controls();error('');
 setText('sync-status','正在读取华为灰度模板与 Build，可能需要几十秒…');
 try{
  const d=await api('source-templates');
  if(!Array.isArray(d.templates)||d.templates.length>2048||d.templates.some(r=>!r||typeof r!=='object'))throw Error('源模板列表格式错误');
  rows=d.templates;const select=$('sync-source'),fragment=document.createDocumentFragment();
  const prompt=document.createElement('option');prompt.value='';prompt.textContent='选择华为灰度模板和 Build';fragment.append(prompt);
  for(const [i,r]of rows.entries()){
   const o=document.createElement('option');o.value=String(i);
   const usable=typeof r.template_id==='string'&&typeof r.build_id==='string'&&r.build_id.length>0;
   o.disabled=!usable;
   o.textContent=usable?(r.name||r.template_id)+' · '+r.architecture+' · '+r.cpu_count+'U / '+r.memory_mb+'MiB · Build '+r.build_id.slice(0,8)+(r.supported?'':' · 有待核对项'):(r.name||r.template_id||'源模板')+' · 不可选择：'+(r.reasons||['gray_read_failed']).map(explain).join('；');
   fragment.append(o);
  }
  select.replaceChildren(fragment);const index=rows.findIndex(row=>sameSource(previous,row)&&typeof row.build_id==='string');select.value=index<0?'':String(index);
  setText('sync-status','读取到 '+rows.length+' 个源版本。刷新后需要重新预览；ARM 当前不开放跨云创建。');
 }catch(e){error(e.message);setText('sync-status','源模板暂时读取失败，请重试。');}
 finally{busy=false;controls();schedule();}
}
async function preview(){
 if(busy||activeJob())return;const r=selected();if(!r||typeof r.build_id!=='string')return;
 busy=true;previewBusy=true;plan=null;$('sync-plan').hidden=true;controls();error('');
 setText('sync-status','正在核验源模板与镜像，可能需要几十秒…');
 try{
  const result=await api('preview',{template_id:r.template_id,build_id:r.build_id});
  if(activeJob())return;
  if(!result||typeof result.supported!=='boolean'||result.supported&&(typeof result.plan_id!=='string'||!/^[A-Za-z0-9_-]{8,128}$/.test(result.plan_id)))throw Error('同步预览格式错误');
  if(result.source&&!sameSource(result.source,r))throw Error('同步预览源版本不一致，请重新读取模板');
  if(result.target_provider&&result.target_provider!=='volcengine')throw Error('同步预览目标不是火山');
  if(result.reasons&&!Array.isArray(result.reasons)||result.warnings&&!Array.isArray(result.warnings))throw Error('同步预览格式错误');
  const evidence=result.source,digest=/^sha256:[a-f0-9]{64}$/;
  if(result.supported&&(!sameSource(evidence,r)||typeof evidence.image!=='string'||!evidence.image||!digest.test(result.platform_digest||'')||!digest.test(result.config_digest||'')||result.platform!=='linux/amd64'||evidence.architecture!=='x86_64'||!Number.isInteger(evidence.cpu_count)||evidence.cpu_count<1||!Number.isInteger(evidence.memory_mb)||evidence.memory_mb<1)){result.supported=false;result.reasons=[...(result.reasons||[]),'preview_evidence_incomplete'];}
  plan=result;$('sync-plan').hidden=false;const s=plan.source||{};
  setText('sync-plan-source',(s.name||r.name||r.template_id)+'\nTemplate: '+(s.template_id||r.template_id)+'\nBuild: '+(s.build_id||r.build_id));
  setText('sync-plan-image',s.image||r.image);setText('sync-plan-digest',plan.platform_digest||'尚未核验');setText('sync-plan-target',plan.target_image);
  setText('sync-plan-architecture',(plan.platform||'镜像平台尚未核验')+' / '+(s.architecture||'源架构未提供'));
  setText('sync-plan-mode',plan.target_mode==='unconfigured'?'尚未配置，已阻止同步':plan.target_mode==='cr_copy_precache_e2b_build'?'私有仓库复制 → 镜像预热 → 火山模板构建':plan.target_mode||'未提供');
  setText('sync-plan-resources',(s.cpu_count??r.cpu_count)+'U / '+(s.memory_mb??r.memory_mb)+'MiB');setText('sync-plan-steps',recipeStatus(plan.steps_status||s.steps_status)+'\n'+recipeStatus(plan.ready_cmd_status||s.ready_cmd_status)+'\n采用目标平台的启动及就绪流程，运行效果以实际测试为准。');
  const notes=(plan.reasons||[]).map(explain),quota=plan.quota;
  if(quota&&Number.isInteger(quota.usage)&&Number.isInteger(quota.limit))notes.push('火山模板配额：已使用 '+quota.usage+' / '+quota.limit+'，剩余 '+Math.max(0,quota.limit-quota.usage)+' 个');
  setText('sync-plan-reasons',notes.join('\n')||'源版本检查通过');setText('sync-plan-warnings',(plan.warnings||[]).map(explain).join('\n'));
  setText('sync-status',plan.supported?'检查通过，可以同步到火山。':'存在未满足的条件，已阻止执行；具体原因见下方。');
 }catch(e){plan=null;error(e.message);}
 finally{busy=false;previewBusy=false;controls();}
}
async function check(){
 if(checking||!job||job.rejected_before_submit===true)return;
 const original={...job},rid=original.request_id||original.id;checking=true;controls();
 try{
  const d=validJob(await api('sync-jobs/'+encodeURIComponent(rid)),rid,original.plan_id);
  const i=historyRows.findIndex(row=>row.request_id===rid);if(i<0)historyRows.unshift(d);else historyRows[i]=d;
  if(job?.request_id===rid){job=d;save();error('');showJob();}
  renderHistory();
 }catch(e){
  if(job?.request_id===rid){job={...original,state:'unknown',reason:'查询暂未确认：'+explain(e.message)+'。旧请求已保留，可继续新的同步。'};save();showJob();rememberJob();}
 }finally{checking=false;controls();schedule();}
}
async function start(){
 if(busy||activeJob()||!plan?.supported)return;
 let rid;try{rid='sync-'+crypto.randomUUID();}catch(_){error('浏览器无法生成请求 ID，请使用 HTTPS 页面。');return;}
 if(job)rememberJob();
 const submittedPlan=plan.plan_id;
 job={request_id:rid,plan_id:submittedPlan,state:'queued'};
 // A click is a new operation. Persist if possible; never retry an old POST automatically.
 save();busy=true;controls();showJob();error('');
 try{
  const d=await api('sync-jobs',{request_id:rid,plan_id:submittedPlan});
  job=validJob(d,rid,submittedPlan);save();showJob();rememberJob();
 }catch(e){
  const rejected=rejectedBeforeSubmit.has(e.code)&&(e.status>=400&&e.status<500||e.code==='template_sync_not_configured'&&e.status===503);
  job={...job,state:rejected?'failed':'unknown',rejected_before_submit:rejected,error_code:e.code||null,
   reason:rejected?'提交未执行：'+explain(e.message):'本次结果未确认：'+explain(e.message)+'。记录已保留，可以发起新的独立请求。'};
  save();showJob();rememberJob();
 }finally{busy=false;plan=null;$('sync-plan').hidden=true;controls();schedule();}
}
$('sync-history-refresh').onclick=loadHistory;
$('sync-use-template').onclick=()=>{if(busy||job?.state!=='ready'||typeof job.template_id!=='string')return;setText('sync-use-status','正在刷新火山模板并核对可用状态…');document.dispatchEvent(new CustomEvent('aries:volcengine-select-synced-template',{detail:{template_id:job.template_id}}));};
document.addEventListener('aries:volcengine-synced-template-selected',event=>{setText('sync-use-status',event.detail?.message||'');});
document.addEventListener('selectionchange',()=>{if(resultRenderPending&&!syncTextSelected($('sync-result')))showJob();if(historyRenderPending&&!syncTextSelected($('sync-history-rows')))renderHistory();});
$('sync-refresh').onclick=load;$('sync-preview').onclick=preview;$('sync-start').onclick=start;$('sync-check').onclick=check;
$('sync-new').onclick=()=>{if(!done()||busy||submitting)return;job=null;plan=null;save();$('sync-result').hidden=true;$('sync-plan').hidden=true;controls();};
$('sync-source').onchange=()=>{plan=null;$('sync-plan').hidden=true;controls();};
try{
 const saved=localStorage.getItem(key);
 if(saved){job=validJob(JSON.parse(saved));showJob();check();}
}catch(_){storageOK=false;storageError='浏览器中的旧同步记录无法读取；可继续新建，历史可从服务器查看。';error('');}
$('sync-open').onclick=()=>{const el=$('sync-body');el.hidden=!el.hidden;$('sync-open').setAttribute('aria-expanded',String(!el.hidden));$('sync-open').textContent=el.hidden?'展开同步':'收起同步';if(!el.hidden){loadHistory();if(!rows.length&&!busy)load();}};
controls();
})();
