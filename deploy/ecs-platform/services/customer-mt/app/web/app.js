(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const PRODUCTION='huawei-shanghai-prod';
  const PRODUCTION_HOST='agentsandbox.cn-east-3.myhuaweicloud.com';
  const FALLBACK_PROVIDERS = [
    {id:'huawei-x86',label:'华为云贵阳一灰度x86'}, {id:'huawei-arm',label:'华为云贵阳一灰度arm'},
    {id:PRODUCTION,label:'华为云上海一生产'}, {id:'tencent',label:'腾讯云沙箱'}, {id:'volc',label:'火山引擎沙箱'}
  ];
  const FIXED_DEPENDENCIES = ['express','lodash','typescript','commander','dayjs','axios','eslint','prettier','vite'];
  const FINISHED = new Set(['passed','completed','succeeded','success','ready','failed','blocked','cancelled','canceled','timeout','timed_out','needs_attention','unknown']);
  const STATUS_LABELS = {queued:'等待执行',starting:'启动中',preparing:'准备中',creating:'创建沙箱',validating:'验证环境',preflight:'环境预检',running:'执行中',installing:'安装中',passed:'通过',completed:'完成',succeeded:'通过',success:'通过',ready:'预检就绪',failed:'失败',blocked:'环境未就绪',cancelled:'已取消',canceled:'已取消',cancel_requested:'取消请求已提交',cancelling:'正在取消',canceling:'正在取消',timeout:'超时',timed_out:'超时',needs_attention:'需要检查',unknown:'状态待确认',incomplete:'结果不完整'};
  const PHASE_LABELS = {queued:'等待执行',preparing:'准备测试环境',create:'创建专用沙箱',creating:'创建专用沙箱',create_sandbox:'创建专用沙箱',sandbox_create:'创建专用沙箱',connect:'连接沙箱',connecting:'连接沙箱',preflight:'检查 Node / npm、磁盘与网络',validating:'检查环境',upload:'传入固定测试文件',uploading:'传入固定测试文件',install:'npm 安装中','install-start':'开始安装',cold:'冷安装',hot:'热安装','cache-preparation':'准备热安装缓存',cleanup:'清理测试目录',cleaning:'清理测试目录',finished:'执行结束',complete:'执行结束',completed:'执行结束',done:'执行结束',cancelling:'请求停止，等待确认',cancel_requested:'请求停止，等待确认'};
  Object.assign(PHASE_LABELS,{'runtime-preparation':'准备固定 Node.js 工具链','runtime-download':'下载固定 Node.js（不计入安装耗时）','runtime-prepared':'固定 Node.js 工具链已准备'});
  const BASELINE_X86='93557f85-f26b-4f85-bd59-2ca351224804';
  const BASELINE_BUILD='8e8d6b14-2907-4dcc-bb74-f1c99560c6ae';
  const state = {config:null,environment:null,environmentGeneration:0,environmentBusy:false,submitBusy:false,pendingRequest:null,runs:[],rows:new Map(),roundRows:new Map(),selectedId:null,selectedJob:null,logKeys:new Set(),pollBusy:false,detailGeneration:0,pollTimer:null,cancelPending:new Set(),configReady:false};
  try{const stored=JSON.parse(sessionStorage.getItem('aries-mt-npm-pending')||'null');if(stored&&typeof stored.request_id==='string'&&stored.provider)state.pendingRequest=stored;}catch{}
  function savePending(payload){state.pendingRequest=payload;try{if(payload)sessionStorage.setItem('aries-mt-npm-pending',JSON.stringify(payload));else sessionStorage.removeItem('aries-mt-npm-pending');}catch{}}

  function text(el,value){
    if(!el) return;
    const next=value===null||value===undefined?'—':String(value);
    if(el.textContent===next) return;
    const selection=window.getSelection();
    if(selection && !selection.isCollapsed && selection.rangeCount && selection.getRangeAt(0).intersectsNode(el)) return;
    el.textContent=next;
  }
  function make(tag,className,value){ const el=document.createElement(tag); if(className) el.className=className; if(value!==undefined) el.textContent=String(value); return el; }
  function friendly(value){ if(typeof value==='string') return value; if(value===undefined||value===null) return ''; try{return JSON.stringify(value);}catch{return String(value);} }
  function notice(el,message,kind='neutral'){text(el,message);el.className='notice '+kind;el.hidden=!message;}
  function labelStatus(value){return STATUS_LABELS[value]||value||'等待执行';}
  function statusClass(value){return ['passed','completed','succeeded','success','ready'].includes(value)?'good':['failed','timeout','timed_out'].includes(value)?'bad':['blocked','needs_attention','unknown','cancel_requested','cancelling','canceling','incomplete'].includes(value)?'warn':FINISHED.has(value)?'':'busy';}
  function renderStatus(el,status){text(el,labelStatus(status));el.className='status '+statusClass(status);}
  function phaseLabel(value){return PHASE_LABELS[value]||value||'等待阶段信息';}
  function providerLabel(id){return (state.config?.providers||FALLBACK_PROVIDERS).find(p=>p.id===id)?.label||FALLBACK_PROVIDERS.find(p=>p.id===id)?.label||id||'—';}
  function formatTime(value){if(!value) return '—';const d=new Date(value);return Number.isNaN(d.getTime())?String(value):d.toLocaleString('zh-CN',{hour12:false});}
  function num(value,digits=0){if(value===null||value===undefined||value==='')return '—';const n=Number(value);return Number.isFinite(n)?n.toLocaleString('zh-CN',{maximumFractionDigits:digits,minimumFractionDigits:digits}):'—';}
  function ms(value){return value===null||value===undefined?'—':num(value,2)+' ms';}
  function bytes(value){if(value===null||value===undefined)return '—';const n=Number(value);if(!Number.isFinite(n))return '—';return n>=1073741824?num(n/1073741824,2)+' GiB':n>=1048576?num(n/1048576,1)+' MiB':num(n)+' B';}
  function safeId(value){return encodeURIComponent(String(value));}
  function templateKey(template){return String(template.id||template.template_id)+(template.build_id?'::'+template.build_id:'');}
  function templateKind(template){const value=template.kind||template.type;return value?({custom:'自定义','code-interpreter':'代码解释器',official:'官方',browser:'浏览器'}[value]||String(value)):'类型未提供';}
  function templateSpecs(template){const parts=[];if(template.cpu_count)parts.push(num(template.cpu_count)+'U');if(template.memory_mb)parts.push(num(template.memory_mb/1024,Number(template.memory_mb)%1024?1:0)+'G');return parts.length?parts.join(''):'规格未提供';}
  function templateImageLabel(template){
    if(typeof template.image!=='string'||!template.image.trim())return '镜像未返回';
    let image=template.image.trim().replace(/^https?:\/\//i,'');
    const slash=image.indexOf('/');const first=slash<0?image:image.slice(0,slash);
    if(slash>=0&&(first.includes('.')||first.includes(':')||first==='localhost'))image=image.slice(slash+1);
    image=image.replace(/(^|@)(sha\d+):([a-f0-9]{24,})$/i,(_,prefix,algorithm,digest)=>prefix+algorithm+':'+digest.slice(0,12)+'…');
    return '镜像 '+image;
  }
  function templateDisabled(template){return template.available===false||template.ready===false||template.creatable===false||['failed','error','isolated','building','stopped'].includes(String(template.status||'').toLowerCase());}
  function templateAvailability(template){const status=String(template.status||'');if(status.toUpperCase()==='ACTIVE')return templateDisabled(template)?'不可创建（ACTIVE）':'可创建';return templateDisabled(template)?(status?'不可创建 · '+status:'暂不可创建'):(template.ready===true||template.creatable===true?'可创建':status||'创建状态未提供');}
  function templateOptionLabel(template){return [template.name||template.label||template.id||template.template_id,templateSpecs(template),templateImageLabel(template),(template.id||template.template_id)===BASELINE_X86&&(!template.build_id||template.build_id===BASELINE_BUILD)?'MT 原基线推荐':'',templateAvailability(template)].filter(Boolean).join(' · ');}
  function templateDescription(template){if(!template)return '';return ['模板默认镜像：'+(template.image||'平台未返回'), '模板：'+(template.name||template.label||template.id||template.template_id),'ID：'+(template.id||template.template_id),'规格：'+templateSpecs(template),'类型：'+templateKind(template),template.build_id?'Build：'+template.build_id:null,'创建状态：'+templateAvailability(template),template.terminal_support?'命令连接：'+({declared:'模板声明支持',standard:'标准模板支持',unconfirmed:'尚未确认'}[template.terminal_support]||template.terminal_support):null].filter(Boolean).join(' · ');}
  async function api(path,options={}){
    const controller=new AbortController();const timer=setTimeout(()=>controller.abort(),25000);
    try{
      const payload=options.body?JSON.parse(options.body):{};
      const productionHeaders=payload.provider===PRODUCTION?{'X-Aries-Environment':PRODUCTION,'X-Aries-Production-Confirm':payload.production_confirmation||''}:{};
      const response=await fetch(new URL('./api/'+path,document.baseURI),{credentials:'same-origin',cache:'no-store',...options,signal:controller.signal,headers:{Accept:'application/json',...(options.method&&options.method!=='GET'?{'Content-Type':'application/json','X-Aries-Console':'1'}:{}),...productionHeaders,...(options.headers||{})}});
      let body;try{body=await response.json();}catch{throw new Error(response.status===401?'登录已失效，请重新登录控制台。':'服务返回了非 JSON 响应（HTTP '+response.status+'）。');}
      if(!response.ok){const error=new Error(friendly(body.error||body.message||('HTTP '+response.status)));error.httpStatus=response.status;throw error;}
      return body;
    }catch(e){if(e.name==='AbortError')throw new Error('请求超过 25 秒。状态尚未确认，请刷新记录；请勿重复提交。');throw e;}finally{clearTimeout(timer);}
  }
  function fillOptions(select,entries,emptyLabel){
    const previous=select.value; const signature=JSON.stringify(entries);
    if(select.dataset.signature===signature) return;
    select.dataset.signature=signature;
    const fragment=document.createDocumentFragment();
    const empty=make('option','',emptyLabel);empty.value='';fragment.append(empty);
    for(const entry of entries){const option=make('option','',entry.label);option.value=String(entry.id);option.title=entry.title||entry.label;option.disabled=Boolean(entry.disabled);fragment.append(option);}
    select.replaceChildren(fragment);
    if(entries.some(e=>String(e.id)===previous&&!e.disabled))select.value=previous;
    else if(entries.length===1&&!entries[0].disabled)select.value=String(entries[0].id);
  }
  function showFixture(config){
    const fixture=config.fixture||{};
    const deps=fixture.dependencies||fixture.direct_dependencies||{};
    const versions=fixture.versions||fixture.resolved_versions||{};
    const fragment=document.createDocumentFragment();
    for(const name of FIXED_DEPENDENCIES){const version=Array.isArray(deps)?deps.find(d=>(typeof d==='string'?d:d.name)===name)?.version:deps[name];const exact=versions[name]||(typeof version==='string'&&version!=='*'?version:null);fragment.append(make('code','',name+(exact?' '+exact:'')));}
    $('dependencies').replaceChildren(fragment);
    text($('fixture-hash'),'package-lock.json SHA-256：'+(fixture.lock_sha256||fixture.package_lock_sha256||fixture.lock_hash||'由后端预检记录并核对'));
  }
  async function loadConfig(){
    try{
      const config=await api('config');state.config=config;state.configReady=true;
      const actual=Array.isArray(config.providers)?config.providers:FALLBACK_PROVIDERS;
      for(const option of $('provider').options){const provider=actual.find(p=>p.id===option.value);option.disabled=provider?.available===false;if(provider?.label)text(option,provider.label+(provider.available===false?'（未就绪）':''));}
      const current=actual.find(p=>p.id===$('provider').value);
      // An unavailable gray default never silently selects production.
      if(!current)$('provider').value='huawei-x86';
      showFixture(config);notice($('page-message'),'');await loadEnvironment();
    }catch(e){notice($('page-message'),'无法加载运行配置：'+e.message,'error');state.configReady=false;syncActions();}
  }
  async function loadEnvironment(){
    const generation=++state.environmentGeneration;const provider=$('provider').value;
    state.environment=null;state.environmentBusy=true;$('production-confirm').checked=false;syncActions();notice($('environment-message'),'正在读取模板与本页面专用沙箱…');
    try{
      const data=await api('environment?provider='+encodeURIComponent(provider));
      if(generation!==state.environmentGeneration)return;
      state.environment=data;
      const templates=(data.templates||[]).map(t=>({id:templateKey(t),label:templateOptionLabel(t),title:templateDescription(t),disabled:templateDisabled(t)}));
      const sandboxes=(data.sandboxes||[]).map(s=>({id:s.id||s.sandbox_id,label:[s.label||s.id||s.sandbox_id,s.architecture||'',s.status?'['+s.status+']':''].filter(Boolean).join(' · '),disabled:s.available===false||Boolean(s.locked_by)||['ended','deleted','expired','failed','busy','running-test','unknown','needs_attention','unverified'].includes(String(s.status||'').toLowerCase())}));
      fillOptions($('template-id'),templates,'请选择模板');fillOptions($('sandbox-id'),sandboxes,'请选择专用沙箱');
      if(provider==='huawei-x86'&&!$('template-id').value){const baseline=(data.templates||[]).find(t=>(t.id||t.template_id)===BASELINE_X86&&(!t.build_id||t.build_id===BASELINE_BUILD)&&(t.ready===true||['ready','available','success','succeeded'].includes(String(t.status||'').toLowerCase()))&&t.available!==false&&t.ready!==false);if(baseline)$('template-id').value=templateKey(baseline);}
      const providerInfo=state.config?.providers?.find(p=>p.id===provider);
      if(data.error||providerInfo?.available===false)notice($('environment-message'),friendly(data.error||providerInfo.reason||'平台未就绪'),'warning');
      else notice($('environment-message'),'找到 '+templates.length+' 个模板、'+sandboxes.length+' 个本页面专用沙箱。'+(provider==='tencent'?' 腾讯“可创建”仅表示平台允许创建，不代表已通过 npm 环境预检。本页新建按模板默认配置，不覆盖镜像；模板默认镜像不等于已有实例的实际镜像。':'')+(data.message?' '+friendly(data.message):''),'neutral');
    }catch(e){if(generation!==state.environmentGeneration)return;notice($('environment-message'),'环境列表读取失败：'+e.message,'error');}
    finally{if(generation===state.environmentGeneration){state.environmentBusy=false;syncActions();}}
  }
  function syncActions(){
    const source=$('sandbox-source').value;const isNew=source==='new';
    const production=$('provider').value===PRODUCTION;
    $('production-notice').hidden=!production;
    $('template-field').hidden=!isNew;$('sandbox-field').hidden=isNew;
    $('hot-runs').disabled=$('mode').value==='cold';
    const selected=isNew?$('template-id').value:$('sandbox-id').value;
    const template=state.environment?.templates?.find(t=>templateKey(t)===selected);const description=templateDescription(template);$('template-meta').hidden=!isNew||!template;text($('template-meta'),description);$('template-meta').title=description;
    const provider=state.config?.providers?.find(p=>p.id===$('provider').value);
    const reason=state.pendingRequest?'本次提交状态待确认，暂停新建':!state.configReady?'配置未就绪':state.environmentBusy?'正在读取环境':state.submitBusy?'正在提交任务':!$('case-selected').checked?'请勾选测试用例':provider?.available===false?'所选平台未就绪':provider?.execution_ready===false?'上海一命令网关尚未配置，暂不能执行测试':production&&!$('production-confirm').checked?'请明确确认本次在上海一生产执行':!state.environment||state.environment.error?'环境列表未就绪':!selected?(isNew?'请选择模板':'请选择专用沙箱'):'';
    $('check-button').disabled=Boolean(reason);$('run-button').disabled=Boolean(reason);$('refresh-environment').disabled=state.environmentBusy||state.submitBusy;
    text($('submit-note'),reason);text($('check-button'),state.submitBusy?'提交中…':'仅环境预检');text($('run-button'),state.submitBusy?'提交中…':'预检并运行 npm install');
    $('resolve-request').hidden=!state.pendingRequest;$('resolve-request').disabled=state.submitBusy;
  }
  function buildPayload(checkOnly){
    const payload={provider:$('provider').value,registry:$('registry').value,mode:$('mode').value,hot_runs:Number($('hot-runs').value),attempt_timeout_seconds:Number($('attempt-timeout').value),overall_timeout_seconds:Number($('overall-timeout').value),max_attempts:Number($('max-attempts').value),keep_sandbox:$('keep-sandbox').checked,prepare_node:$('prepare-node').checked,check_only:checkOnly,request_id:crypto.randomUUID()};
    if($('sandbox-source').value==='new'){const template=state.environment?.templates?.find(t=>templateKey(t)===$('template-id').value);if(!template)throw new Error('模板列表已变化，请刷新后重新选择。');payload.template_id=template.id||template.template_id;if(template.build_id)payload.build_id=template.build_id;}else payload.sandbox_id=$('sandbox-id').value;
    if(payload.provider===PRODUCTION){if(!$('production-confirm').checked)throw new Error('请确认上海一生产环境');payload.production_confirmation=PRODUCTION_HOST;}
    return payload;
  }
  async function submit(checkOnly){
    if(state.submitBusy||$('run-button').disabled||!$('run-form').reportValidity())return;
    const payload=buildPayload(checkOnly);savePending(payload);state.submitBusy=true;syncActions();notice($('page-message'),'');
    try{
      const data=await api('runs',{method:'POST',body:JSON.stringify(payload)});const job=data.run||data.job||data;const id=job.id||data.run_id;
      if(!id)throw new Error('任务已提交，但服务未返回任务 ID。请刷新记录确认，不要重复提交。');
      savePending(null);await refreshRuns();await selectRun(id);$('run-detail').scrollIntoView({behavior:'smooth',block:'start'});
    }catch(e){if(e.httpStatus>=400&&e.httpStatus<500&&e.httpStatus!==408){savePending(null);notice($('page-message'),'请求被拒绝：'+e.message,'error');}else{notice($('page-message'),'提交状态待确认：'+e.message+' 正在按同一请求 ID 核对；不会另建一份任务。','warning');await resolvePending(false);}await refreshRuns();}
    finally{state.submitBusy=false;syncActions();}
  }
  async function resolvePending(allowRetry=false){
    const payload=state.pendingRequest;if(!payload)return;
    try{const found=await api('runs?request_id='+safeId(payload.request_id));const rows=Array.isArray(found)?found:found.runs||[];let id=rows.find(r=>r.request_id===payload.request_id||r.parameters?.request_id===payload.request_id)?.id;
      if(!id&&rows.length===1)id=rows[0].id;
      if(!id&&allowRetry){const data=await api('runs',{method:'POST',body:JSON.stringify(payload)});const job=data.run||data.job||data;id=job.id||data.run_id;}
      if(id&&state.pendingRequest?.request_id===payload.request_id){savePending(null);notice($('page-message'),'已确认本次任务，继续查看同一任务的执行状态。','success');await refreshRuns();await selectRun(id);}
      else if(!id)notice($('page-message'),'尚未查到请求 '+payload.request_id+' 的确认结果，暂停新建。可点击“核对本次提交状态”，使用原请求 ID 幂等核对 / 重试，不会生成新的请求 ID。','warning');
    }catch(e){notice($('page-message'),'本次提交仍待确认：'+e.message+'；请求 ID '+payload.request_id+'。','warning');}finally{syncActions();}
  }
  function renderRuns(){
    const body=$('runs-body');const ids=new Set();
    for(const job of state.runs){if(!job.id)continue;const id=String(job.id);ids.add(id);let row=state.rows.get(id);
      if(!row){const tr=make('tr');const cells=Array.from({length:6},()=>make('td'));cells.forEach(c=>tr.append(c));const provider=make('strong');const rid=make('small','row-id');cells[1].append(provider,rid);const badge=make('span','status');cells[3].append(badge);const button=make('button','button subtle','查看');button.type='button';button.addEventListener('click',()=>selectRun(id));cells[5].append(button);row={tr,cells,provider,rid,badge,button};state.rows.set(id,row);body.append(tr);}
      row.tr.classList.toggle('selected',id===state.selectedId);text(row.cells[0],formatTime(job.created_at||job.started_at));text(row.provider,providerLabel(job.provider));text(row.rid,id);text(row.cells[2],job.parameters?.check_only||job.check_only?'仅预检':({both:'冷 + 热',cold:'冷安装',hot:'热安装'}[job.parameters?.mode||job.mode]||'—'));renderStatus(row.badge,job.status);text(row.cells[4],phaseLabel(job.phase));text(row.button,id===state.selectedId?'当前查看':'查看');
    }
    for(const [id,row] of state.rows){if(!ids.has(id)){row.tr.remove();state.rows.delete(id);}}
    // Only reorder if the server order changed. Unchanged polling never removes selected DOM.
    const ordered=state.runs.map(r=>String(r.id)).filter(id=>state.rows.has(id));const current=Array.from(body.children).map(el=>Array.from(state.rows).find(([,r])=>r.tr===el)?.[0]);
    if(JSON.stringify(ordered)!==JSON.stringify(current)){for(let i=0;i<ordered.length;i++){const row=state.rows.get(ordered[i]).tr;if(body.children[i]!==row)body.insertBefore(row,body.children[i]||null);}}
    $('runs-empty').hidden=state.runs.length>0;
  }
  async function refreshRuns(){
    try{const data=await api('runs');state.runs=Array.isArray(data)?data:data.runs||[];renderRuns();text($('poll-status'),'记录自动更新；上次同步 '+new Date().toLocaleTimeString('zh-CN',{hour12:false}));$('poll-status').classList.remove('connection-warning');}
    catch(e){text($('poll-status'),'读取记录失败，保留已有内容：'+e.message);$('poll-status').classList.add('connection-warning');}
  }
  function resetDetail(){state.logKeys.clear();state.roundRows.clear();$('rounds-body').replaceChildren();$('run-log').replaceChildren();$('environment-facts').replaceChildren();text($('raw-result'),'');notice($('detail-error'),'');notice($('cancel-message'),'');notice($('preflight-message'),'等待环境检查。');}
  async function selectRun(id){
    const changed=state.selectedId!==String(id);state.selectedId=String(id);if(changed){state.selectedJob=null;state.detailGeneration++;resetDetail();} $('run-detail').hidden=false;renderRuns();await refreshDetail();
  }
  async function refreshDetail(){
    if(!state.selectedId)return;const id=state.selectedId;const generation=state.detailGeneration;
    try{const data=await api('runs/'+safeId(id));if(id!==state.selectedId||generation!==state.detailGeneration)return;const job=data.run||data.job||data;state.selectedJob=job;renderDetail(job);}
    catch(e){if(id===state.selectedId)notice($('detail-error'),'详情读取失败，已有输出保留：'+e.message,'warning');}
  }
  function appendEvents(events){
    const log=$('run-log');const fragment=document.createDocumentFragment();let added=0;
    (Array.isArray(events)?events:[]).forEach((event,index)=>{
      const key=event.seq!==undefined?'seq:'+event.seq:'index:'+index+':'+JSON.stringify(event);
      if(state.logKeys.has(key))return;state.logKeys.add(key);
      const ts=event.ts||event.at||event.timestamp||event.created_at;
      const type=event.event||event.type||'状态';
      const payload=event.data&&typeof event.data==='object'?{...event,...event.data}:event;
      let content=payload.text||payload.message||payload.output;
      if(content===undefined){if(payload.phase==='install')content=(payload.label||'npm')+' · 已执行 '+num(Number(payload.elapsed_ms)/1000,1)+' 秒'+(payload.remaining_budget_seconds!==undefined?'，剩余预算 '+num(payload.remaining_budget_seconds,0)+' 秒':'');else if(payload.event==='round'||payload.round_result){const r=payload.round_result||{};content=(r.label||'安装轮次')+' · '+labelStatus(r.status)+' · '+ms(r.wall_ms);}else if(type==='preflight')content=payload.ready?'环境检查通过':('环境检查未就绪：'+friendly(payload.blocking_reasons));else if(type==='result')content='结果已生成：'+labelStatus(payload.result?.status);else content=payload.phase?phaseLabel(payload.phase):friendly(payload);}
      const prefix=[ts?formatTime(ts):'',payload.label||'',payload.stream||type].filter(Boolean).join(' · ');
      fragment.append(document.createTextNode((prefix?'['+prefix+'] ':'')+friendly(content)+'\n'));added++;
    });
    if(added){log.append(fragment);const selection=window.getSelection();if($('follow-log').checked&&(!selection||selection.isCollapsed))log.scrollTop=log.scrollHeight;}
  }
  function environmentFacts(environment){
    const env=environment||{};const values=[['架构',env.architecture||env.arch],['Node',env.node_version],['npm',env.npm_version],['可用磁盘',env.disk_free_bytes===undefined?undefined:bytes(env.disk_free_bytes)],['内核',env.kernel],['CPU 可见数量',env.cpu_count_visible],['Registry 连通性',env.registry_probe?env.registry_probe.ok?'已连通':'未连通':undefined],['Registry 请求耗时',env.registry_probe?.wall_ms===undefined?undefined:ms(env.registry_probe.wall_ms)]];
    for(const [label,value]of values){let div=Array.from($('environment-facts').children).find(e=>e.dataset.key===label);if(!div){div=make('div');div.dataset.key=label;div.append(make('dt','',label),make('dd'));$('environment-facts').append(div);}text(div.lastChild,value);}
  }
  function renderRoundRows(rounds){
    const body=$('rounds-body');
    for(let index=0;index<rounds.length;index++){const round=rounds[index];const temperature=round.temperature||round.type||round.kind||round.mode||'unknown';const key=round.label||temperature+':'+(round.round??index)+':'+(round.attempt??1);let item=state.roundRows.get(key);
      if(!item){const tr=make('tr');const cells=Array.from({length:8},()=>make('td'));cells.forEach(c=>tr.append(c));const status=make('span','status');const exit=make('small');cells[3].append(status,exit);const note=make('span');const details=make('details','round-details');const summary=make('summary','','命令 / 原始结果');const pre=make('pre');details.append(summary,pre);cells[7].append(note,details);item={tr,cells,status,exit,note,pre};state.roundRows.set(key,item);body.append(tr);}
      item.tr.classList.toggle('preparation',temperature==='cache-preparation');text(item.cells[0],({cold:'冷安装',hot:'热安装','cache-preparation':'缓存准备'}[temperature]||temperature)+' · 第 '+(round.round??index+1)+' 轮');text(item.cells[1],round.attempt??1);text(item.cells[2],round.wall_ms===undefined?'—':num(round.wall_ms,2));renderStatus(item.status,round.status);text(item.exit,'退出码 '+(round.exit_code??'—'));
      const nodes=round.node_modules||{};text(item.cells[4],num(nodes.files??round.files??round.file_count));text(item.cells[5],num(nodes.logical_bytes??nodes.bytes??round.bytes??round.total_bytes));
      const reference=temperature==='cache-preparation'?'不计入':round.reference_3s_met===true?'≤ 3 秒':round.reference_3s_met===false&&round.status==='passed'?'> 3 秒':round.status==='passed'&&round.wall_ms!==undefined?(round.wall_ms<=3000?'≤ 3 秒':'> 3 秒'):'—';text(item.cells[6],reference);
      const reasons=[];if(temperature==='cache-preparation')reasons.push('仅准备缓存，不算热安装');if(round.timed_out)reasons.push('安装超时');if(round.npm_error_codes?.length)reasons.push(round.npm_error_codes.join(', '));if(round.error)reasons.push(friendly(round.error));if(round.fixture_unchanged===false)reasons.push('固定文件校验不一致');if(round.versions_match===false)reasons.push('安装版本校验不一致');if(round.status==='passed'&&!reasons.length)reasons.push('退出码和依赖版本校验通过');if(['failed','timeout','cancelled','incomplete'].includes(round.status)&&!reasons.length)reasons.push(round.stderr_excerpt?String(round.stderr_excerpt).slice(-500):labelStatus(round.status));text(item.note,reasons.join('；')||'等待本轮完成');text(item.pre,JSON.stringify(round,null,2));
    }
    $('rounds-empty').hidden=rounds.length>0;
  }
  function renderDetail(job){
    const result=job.result||{};const parameters=job.parameters||result.parameters||{};const events=job.events||[];
    text($('detail-id'),job.id||state.selectedId);renderStatus($('detail-status'),job.status);text($('detail-phase'),phaseLabel(job.phase));text($('detail-sandbox'),'平台：'+providerLabel(job.provider)+'  ·  专用沙箱：'+(job.sandbox_id||'尚未创建 / 连接'));
    text($('detail-params'),[parameters.check_only?'仅预检':({both:'冷安装 + 热安装',cold:'仅冷安装',hot:'仅热安装'}[parameters.mode]||'npm 安装'),parameters.registry==='npmmirror'?'registry.npmmirror.com':parameters.registry==='official'?'registry.npmjs.org':parameters.registry,parameters.hot_runs?'热安装 '+parameters.hot_runs+' 轮':null,parameters.template_id?'模板 '+parameters.template_id:null,parameters.build_id?'Build '+parameters.build_id:null].filter(Boolean).join(' · '));
    const id=safeId(job.id||state.selectedId);$('download-json').href='./api/runs/'+id+'/download.json';$('download-csv').href='./api/runs/'+id+'/download.csv';
    const finished=FINISHED.has(job.status);const cancelPending=state.cancelPending.has(state.selectedId)||['cancel_requested','cancelling','canceling'].includes(job.status)||job.cancel_requested===true;
    $('reconcile-button').hidden=!['needs_attention','unknown'].includes(job.status);
    $('reuse-button').hidden=!(job.sandbox_id&&['ready','passed','completed','succeeded'].includes(job.status)&&parameters.keep_sandbox!==false);
    $('cancel-button').hidden=finished;$('cancel-button').disabled=cancelPending;text($('cancel-button'),cancelPending?'等待取消确认…':'取消运行');
    if(cancelPending&&!finished)notice($('cancel-message'),'取消请求已提交。正在等待后端确认进程退出及清理，当前还不能视为取消完成。','warning');else if(finished){state.cancelPending.delete(state.selectedId);notice($('cancel-message'),'');}
    const error=job.error||result.error;notice($('detail-error'),error?'运行说明：'+friendly(error):'',job.status==='blocked'?'warning':'error');
    let preflight=result.preflight||job.preflight;let environment=result.environment||job.environment;
    for(let index=events.length-1;index>=0&&(!preflight||!environment);index--){const raw=events[index];const e=raw.data&&typeof raw.data==='object'?{...raw,...raw.data}:raw;if(e.event==='preflight'){preflight=preflight||e;environment=environment||e.environment;}}
    if(preflight){const reasons=preflight.blocking_reasons||preflight.reasons||[];const warnings=preflight.warnings||[];const lines=[preflight.ready?'环境就绪，可执行安装。':'环境未就绪，未允许继续安装。',...reasons.map(r=>'阻塞：'+friendly(r)),...warnings.map(w=>'提示：'+friendly(w))];notice($('preflight-message'),lines.join('\n'),preflight.ready?'success':'warning');}else notice($('preflight-message'),finished?'尚未取得成功的环境预检结果。':'等待环境检查。');
    environmentFacts(environment);
    const runtime=result.node_preparation||events.slice().reverse().find(e=>e.runtime)?.runtime;
    $('runtime-preparation').hidden=!runtime;
    if(runtime)text($('runtime-preparation'),'固定 Node 工具链：'+labelStatus(runtime.status)+'；下载 '+bytes(runtime.download_bytes)+'，准备总耗时 '+ms(runtime.total_wall_ms)+'。此耗时不计入 npm install。'+(runtime.error?' '+friendly(runtime.error):''));
    let rounds=result.rounds||job.rounds||[];
    if(!rounds.length){const found=new Map();for(const raw of events){const e=raw.data&&typeof raw.data==='object'?{...raw,...raw.data}:raw;const r=e.round_result||(e.phase==='install-start'?e:null);if(r)found.set(r.label||[r.temperature,r.round,r.attempt].join(':'),r);}rounds=Array.from(found.values());}
    renderRoundRows(rounds);
    const stats=result.statistics||result.summary||{};const derive=temperature=>{const matching=rounds.filter(r=>(r.temperature||r.type)===temperature);const good=matching.filter(r=>r.status==='passed'&&typeof r.wall_ms==='number');return {successful:good.length,attempted:matching.length,mean_wall_ms:good.length?good.reduce((a,r)=>a+r.wall_ms,0)/good.length:null};};
    const cold=stats.cold||derive('cold'),hot=stats.hot||derive('hot'),prep=stats['cache-preparation']||derive('cache-preparation');text($('cold-mean'),ms(cold.mean_wall_ms));text($('hot-mean'),ms(hot.mean_wall_ms));text($('hot-count'),num(hot.successful??0)+' / '+num(hot.attempted??0));text($('preparation-mean'),ms(prep.mean_wall_ms));
    appendEvents(events);
    const cleanup=job.cleanup||result.cleanup;
    if(cleanup){const parts=[];if(typeof cleanup==='string')parts.push(cleanup);else{if(cleanup.sandbox_retained||cleanup.retained)parts.push('专用沙箱已保留');if(cleanup.sandbox_deleted||cleanup.deleted)parts.push('专用沙箱已删除');if(cleanup.cache_removed)parts.push('本轮测试缓存已移除');if(cleanup.work_removed)parts.push('测试目录已移除');if(cleanup.status)parts.push('清理状态：'+labelStatus(cleanup.status));if(cleanup.note)parts.push(cleanup.note);if(cleanup.error)parts.push(friendly(cleanup.error));if(!parts.length)parts.push(friendly(cleanup));}text($('cleanup-note'),parts.join('；'));}else text($('cleanup-note'),finished?'未返回清理回执，请查看原始结果。':'等待执行结束与清理回执。');
    text($('raw-result'),JSON.stringify({parameters,result,cleanup:job.cleanup,error:job.error},null,2));updateElapsed();
  }
  function updateElapsed(){const job=state.selectedJob;if(!job)return;const start=new Date(job.started_at||job.created_at).getTime();const end=job.finished_at?new Date(job.finished_at).getTime():Date.now();if(!Number.isFinite(start)||!Number.isFinite(end)){text($('detail-elapsed'),'');return;}const seconds=Math.max(0,Math.round((end-start)/1000));text($('detail-elapsed'),(job.finished_at?'任务总历时 ':'任务已历时 ')+(seconds>=60?Math.floor(seconds/60)+' 分 '+seconds%60+' 秒':seconds+' 秒')+'（含创建与预检）');}
  async function cancelSelected(){const id=state.selectedId;if(!id||state.cancelPending.has(id))return;state.cancelPending.add(id);$('cancel-button').disabled=true;text($('cancel-button'),'提交取消…');notice($('cancel-message'),'正在提交取消请求，尚未确认进程退出。','warning');try{await api('runs/'+safeId(id)+'/cancel',{method:'POST',body:'{}'});if(state.selectedId===id)notice($('cancel-message'),'取消请求已提交，等待后端确认进程退出与清理。','warning');await refreshDetail();await refreshRuns();}catch(e){state.cancelPending.delete(id);if(state.selectedId===id){$('cancel-button').disabled=false;text($('cancel-button'),'重试取消');notice($('cancel-message'),'取消状态尚未确认：'+e.message,'warning');}}}
  async function copyLog(){try{await navigator.clipboard.writeText($('run-log').textContent);text($('log-note'),'输出已复制。');}catch{const range=document.createRange();range.selectNodeContents($('run-log'));const selection=window.getSelection();selection.removeAllRanges();selection.addRange(range);text($('log-note'),'浏览器未允许自动复制，已选中输出，请按 Ctrl+C / ⌘C。');}}
  async function reconcileSelected(){const id=state.selectedId;if(!id)return;$('reconcile-button').disabled=true;try{await api('runs/'+safeId(id)+'/reconcile',{method:'POST',body:'{}'});await refreshDetail();await refreshRuns();}catch(e){notice($('detail-error'),'复核未完成：'+e.message,'warning');}finally{$('reconcile-button').disabled=false;}}
  async function reuseSelected(){const job=state.selectedJob;if(!job?.sandbox_id)return;$('provider').value=job.provider;$('sandbox-source').value='retained';await loadEnvironment();const exists=Array.from($('sandbox-id').options).some(o=>o.value===job.sandbox_id&&!o.disabled);if(exists){$('sandbox-id').value=job.sandbox_id;syncActions();$('run-form').scrollIntoView({behavior:'smooth',block:'start'});notice($('page-message'),'已选择此专用沙箱。确认配置后点击“预检并运行”，会再次验证环境。','success');}else notice($('page-message'),'该沙箱当前不在可复用列表中，可能已过期、被占用或需要复核，请先检查环境列表。','warning');}
  async function poll(){if(state.pollBusy)return;state.pollBusy=true;try{await refreshRuns();await refreshDetail();if(state.pendingRequest&&!state.submitBusy)await resolvePending(false);}finally{state.pollBusy=false;state.pollTimer=setTimeout(poll,4000);}}
  $('provider').addEventListener('change',loadEnvironment);$('refresh-environment').addEventListener('click',()=>state.configReady?loadEnvironment():loadConfig());
  for(const id of ['sandbox-source','template-id','sandbox-id','mode','case-selected','production-confirm'])$(id).addEventListener('change',syncActions);
  $('run-form').addEventListener('submit',e=>{e.preventDefault();submit(false);});$('check-button').addEventListener('click',()=>submit(true));$('refresh-runs').addEventListener('click',refreshRuns);$('cancel-button').addEventListener('click',cancelSelected);$('copy-log').addEventListener('click',copyLog);
  $('resolve-request').addEventListener('click',async()=>{if(state.submitBusy)return;state.submitBusy=true;syncActions();try{await resolvePending(true);}finally{state.submitBusy=false;syncActions();}});
  $('reconcile-button').addEventListener('click',reconcileSelected);$('reuse-button').addEventListener('click',reuseSelected);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){refreshRuns();refreshDetail();}});
  $('provider').value='huawei-x86';
  showFixture({});loadConfig();poll();setInterval(updateElapsed,1000);
})();
