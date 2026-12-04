/* ARIES gray console. Loading or refreshing never starts a cloud resource. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const GRAY_HOST = 'agentsandbox-gray.cn-southwest-2.myhuaweicloud.com';
  const state = { data:null, online:false, locked:false, loading:false, submitting:false, selected:new Set(), compare:new Set(), jobs:[], sandboxes:[], templates:[], sandboxLoading:false, arch:'x86', detailId:null, detail:null, detailLoading:false, view:'benchmarks', requestKey:null, catalogKey:null, templateKey:null, sandboxMode:'temporary', benchmarkSandboxId:'', sandboxOptionsKey:null, harnessSandboxMode:'temporary', harnessSandboxId:'', harnessOptionsKey:null, residencyHours:new Map(), residencyPending:new Set(), cleanupPending:new Set(), cleanupResults:new Map(), cleanupErrors:new Map() };
  const sandboxCreation = { pending:false, submitting:false, polling:false, operation:null, requestId:null, architecture:null, ttlSeconds:null, keepaliveHours:0, profile:'resources', templateId:null, buildId:null, templateName:null, startedAt:null, finishedAt:null, stage:'', phase:'', message:'', uncertain:false, retryAllowed:false, lastPolledAt:0, lastServerAt:0, async:false };
  const sandboxTemplates={rows:[],selected:'',loading:false,refreshing:false,loaded:false,error:'',checkedAt:null,optionsKey:null,pendingRender:false};
  const benchmarkTemplates={selected:'',optionsKey:null,pendingRender:false};
  const resourcePendingKeys=new Map(),resourcePendingStorageKey='aries.gray.resource.pending.v1';
  let resourcePendingLoaded=false,resourcePendingPersistent=true;
  const creationStorageKey='aries.gray.sandbox.creation.v1';
  const terminal = { id:null, sandbox:null, cursor:0, polling:false, closing:false, connecting:false, closed:true, output:'', history:[], historyIndex:0, generation:0, failed:0 };
  const finished = new Set(['succeeded','success','completed','passed','failed','error','cancelled','canceled','aborted','interrupted','partial','timeout','timed_out','cleanup_required','needs_attention']);
  const statuses = {queued:['排队中','neutral'],pending:['待启动','neutral'],preparing:['准备中','running'],creating:['创建沙箱','running'],starting:['启动中','running'],running:['运行中','running'],scoring:['评分中','running'],cleaning:['清理中','running'],cleanup:['清理中','running'],cancelling:['取消中','warning'],canceling:['取消中','warning'],succeeded:['成功','success'],success:['成功','success'],passed:['通过','success'],completed:['完成','success'],ready:['就绪','success'],active:['运行中','success'],failed:['失败','error'],error:['失败','error'],partial:['部分完成','warning'],cancelled:['已取消','neutral'],canceled:['已取消','neutral'],interrupted:['已中断','warning'],unavailable:['不可用','warning'],expired:['已到期','neutral'],stopped:['已停止','neutral'],paused:['暂停','neutral'],timeout:['超时','warning'],timed_out:['超时','warning'],deleted:['已删除','neutral'],needs_attention:['需要检查','warning'],cleanup_required:['待清理','warning'],unknown:['未知','neutral']};
  const titles = {benchmarks:'基础性能测试',sandboxes:'沙箱 Dashboard',tasks:'Harness 任务',history:'运行记录',optimization:'优化记录',volc:'火山沙箱',tencent:'腾讯沙箱'};
  function esc(value) { return String(value ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
  function string(value, fallback='—') { return value == null || value === '' ? fallback : typeof value === 'object' ? JSON.stringify(value) : String(value); }
  function num(value, digits=2) { return value == null || value === '' || !Number.isFinite(Number(value)) ? '—' : Number(value).toLocaleString('zh-CN',{maximumFractionDigits:digits}); }
  function date(value, withYear=false) { if(!value)return '—';const d=new Date(value);return Number.isNaN(d.getTime())?string(value):new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',...(withYear?{year:'numeric'}:{}),month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}).format(d); }
  function seconds(value) { return value==null?'—':`${num(value,3)} 秒`; }
  function arch(value) { return /aarch64|arm64|^arm$/i.test(String(value))?'ARM64':/x86|amd64/i.test(String(value))?'x86_64':string(value); }
  function badge(value) { const [label,kind]=statuses[value]||[string(value,'未知'),'neutral'];return `<span class="badge ${kind}">${esc(label)}</span>`; }
  function done(job) { return finished.has(job?.status); }
  function jobName(job) { return job?.task_name || job?.name || ({resources:'基础性能测试',ppt_replay:'5 页 PPT · Zero 回放',custom:'自定义任务',custom_replay:'自定义任务回放'})[job?.kind] || job?.id || '任务'; }
  function capability(name) { const c=state.data?.capabilities?.[name];return c===true?{available:true}:c&&typeof c==='object'?{...c,available:c.available===true || c.enabled===true}:{available:false,reason:'当前后端尚未启用此能力。'}; }
  function notify(message) { $('notice').textContent=message;$('notice').hidden=!message; }
  function error(message) { $('error').textContent=message;$('error').hidden=!message; }
  function toast(message) { $('toast').textContent=message;$('toast').hidden=false;clearTimeout(toast.timer);toast.timer=setTimeout(()=>$('toast').hidden=true,4500); }
  function safeLink(value) { try { const u=new URL(value,location.origin);return u.origin===location.origin && ['http:','https:'].includes(u.protocol)?u.href:null; }catch(_){return null;} }
  function uuid() { if(crypto.randomUUID)return crypto.randomUUID();const b=crypto.getRandomValues(new Uint8Array(16));b[6]=(b[6]&15)|64;b[8]=(b[8]&63)|128;return [...b].map((v,i)=>([4,6,8,10].includes(i)?'-':'')+v.toString(16).padStart(2,'0')).join(''); }
  async function api(path, {method='GET',data,timeout=30000}={}) {
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),timeout);
    try {
      const res=await fetch(`/api${path}`,{method,credentials:'same-origin',cache:'no-store',signal:controller.signal,headers:{Accept:'application/json',...(method==='GET'?{}:{'X-Aries-Console':'1','Content-Type':'application/json'})},...(data===undefined?{}:{body:JSON.stringify(data)})});
      let payload={};const kind=res.headers.get('content-type')||'';
      if(kind.includes('application/json'))payload=await res.json();
      else if(res.status!==204)throw new Error(res.status===401?'需要重新登录控制台，请刷新页面输入账号。':`接口响应异常（HTTP ${res.status}）。`);
      if(!res.ok){const code=payload.error?.code||(typeof payload.error==='string'?payload.error:null);const message=code==='console_refresh_required'?'控制台已升级，当前创建请求尚未提交。请刷新页面后重试。':string(payload.error?.message || payload.error || payload.message,`请求失败（HTTP ${res.status}）`);const failure=new Error(message);failure.status=res.status;failure.code=code;throw failure;}
      return payload;
    }catch(e){if(e.name==='AbortError')throw new Error('请求超时。请先刷新核对状态；提交结果可能已在后台保存。');if(e instanceof TypeError)throw new Error('无法连接控制台，请检查网络或服务。');throw e;}finally{clearTimeout(timer);}
  }
  // Keep selectable results stable while polling. Latest snapshots replace pending ones.
  const resultRegions=new Map(), draggingRegions=new Set();
  const selectableRegions=['job-detail','current-job','jobs-list','sandbox-list','catalog','replay-note','custom-note','sandbox-template-detail','benchmark-template-detail'];
  function selectionTouches(el){
    const selection=window.getSelection();if(!selection||selection.isCollapsed)return false;
    for(let i=0;i<selection.rangeCount;i++)try{if(selection.getRangeAt(i).intersectsNode(el))return true;}catch(_){}
    return false;
  }
  function regionKey(el){const owner=el.closest('.result-case,.catalog-row');return `${owner?.dataset.caseId||owner?.querySelector('h3')?.textContent||''}|${el.matches('details')?el.querySelector('summary')?.textContent:el.closest('details')?.querySelector('summary')?.textContent||'progress-log'}`;}
  function patchSandboxRows(el,html){
    const current=el.querySelector('table.sandbox-table'),fragment=document.createElement('template');fragment.innerHTML=html;
    const next=fragment.content.querySelector('table.sandbox-table');
    if(!current||!next||current.tHead?.innerHTML!==next.tHead?.innerHTML)return false;
    const body=current.tBodies[0],rows=new Map([...body.rows].map(row=>[row.dataset.sandboxId,row]));
    const focused=el.contains(document.activeElement)?document.activeElement:null,focusedId=focused?.closest('tr')?.dataset.sandboxId;
    const focusAttrs=focused?[...focused.attributes].filter(a=>a.name.startsWith('data-')).map(a=>[a.name,a.value]):[];
    const desired=[...next.tBodies[0].rows],ids=new Set(desired.map(row=>row.dataset.sandboxId));
    for(const row of [...body.rows])if(!ids.has(row.dataset.sandboxId))row.remove();
    desired.forEach((incoming,index)=>{
      const row=rows.get(incoming.dataset.sandboxId)||incoming;
      if(row!==incoming&&row.innerHTML!==incoming.innerHTML)row.replaceChildren(...incoming.childNodes);
      if(body.rows[index]!==row)body.insertBefore(row,body.rows[index]||null);
    });
    if(focused&&!focused.isConnected&&focusedId&&focusAttrs.length){
      const row=[...body.rows].find(row=>row.dataset.sandboxId===focusedId),replacement=row&&[...row.querySelectorAll('button,select,input')].find(node=>node.tagName===focused.tagName&&focusAttrs.every(([name,value])=>node.getAttribute(name)===value));
      if(replacement&&!replacement.disabled)replacement.focus({preventScroll:true});
    }
    return true;
  }
  function applyRegion(id,html,scope){
    const el=$(id),record=resultRegions.get(id)||{};
    if(id==='job-detail'&&(scope!==state.detailId||!$('job-dialog').open)){record.pending=null;resultRegions.set(id,record);return 'stale';}
    if(record.html===html&&record.scope===scope){record.pending=null;return 'unchanged';}
    if(draggingRegions.has(id)||selectionTouches(el)||(id==='sandbox-list'&&el.contains(document.activeElement)&&document.activeElement.matches('select'))){record.pending={html,scope};resultRegions.set(id,record);return 'deferred';}
    const sameScope=record.scope===scope,opened=new Map(),positions=new Map(),scrollTop=el.scrollTop,dialogTop=$('job-dialog').scrollTop;
    if(sameScope){for(const node of el.querySelectorAll('details'))opened.set(regionKey(node),node.open);for(const node of el.querySelectorAll('.job-log'))positions.set(regionKey(node),{top:node.scrollTop,bottom:node.scrollHeight-node.scrollTop-node.clientHeight<30});}
    if(id!=='sandbox-list'||!patchSandboxRows(el,html))el.innerHTML=html;
    for(const node of el.querySelectorAll('details'))if(opened.has(regionKey(node)))node.open=opened.get(regionKey(node));
    for(const node of el.querySelectorAll('.job-log')){const previous=positions.get(regionKey(node));node.scrollTop=!previous||previous.bottom?node.scrollHeight:previous.top;}
    if(sameScope){el.scrollTop=scrollTop;if(id==='job-detail')$('job-dialog').scrollTop=dialogTop;}
    resultRegions.set(id,{html,scope,pending:null});return 'updated';
  }
  function detailSync(message){$('detail-sync').textContent=message||`${done(state.detail)?'已归档':'每 3 秒同步'} · ${date(new Date().toISOString())}`;}
  function flushResultRegions(){for(const [id,record] of resultRegions){if(!record.pending)continue;const {html,scope}=record.pending,result=applyRegion(id,html,scope);if(id==='job-detail'&&result==='updated')detailSync();}}
  document.addEventListener('pointerdown',event=>{for(const id of selectableRegions)if($(id).contains(event.target))draggingRegions.add(id);},{capture:true});
  const releaseSelectionDrag=()=>{draggingRegions.clear();setTimeout(flushResultRegions,0);};
  document.addEventListener('pointerup',releaseSelectionDrag,{capture:true});
  document.addEventListener('pointercancel',releaseSelectionDrag,{capture:true});
  window.addEventListener('blur',releaseSelectionDrag);
  document.addEventListener('selectionchange',()=>setTimeout(flushResultRegions,0));
  document.addEventListener('focusout',()=>setTimeout(flushResultRegions,0));
  async function copyDisplayedResult(){
    if(!state.detailId||!$('job-dialog').open)return;
    const id=state.detailId,text=`${$('job-title').textContent}\n\n${$('job-detail').innerText}`;
    try{if(!navigator.clipboard?.writeText)throw new Error('clipboard unavailable');await navigator.clipboard.writeText(text);toast('当前显示的结果已复制。');}
    catch(_){const url=URL.createObjectURL(new Blob([text],{type:'text/plain;charset=utf-8'})),link=document.createElement('a');link.href=url;link.download=`${id}-results.txt`;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);toast('浏览器未允许复制，已改为下载结果 TXT。');}
  }
  function currentJob(){return state.jobs.find(j=>j.id===state.data?.active_job_id)||state.jobs.find(j=>!done(j));}
  function activeJobs(){return state.jobs.filter(j=>!done(j));}
  function capacity(kind='resources'){const active=activeJobs(),limit=Math.max(1,Number(state.data?.limits?.parallel_resource_jobs)||1);return active.length<limit&&(kind==='resources'||!active.some(j=>j.kind!=='resources'));}
  function allowed(){return state.online&&state.locked&&!state.submitting;}
  function updateButtons(){
    const benchmarkReason=benchmarkTemplateReason();
    $('start-benchmark').disabled=!allowed()||!state.selected.size||!capacity('resources')||(state.sandboxMode==='existing'&&!selectedSandboxEligible())||Boolean(benchmarkReason);
    $('start-benchmark').title=benchmarkReason;
    $('benchmark-template').disabled=state.submitting||state.sandboxMode==='existing'||(!resourceTemplateSelectionEnabled()&&!benchmarkTemplates.selected);
    $('refresh-benchmark-templates').disabled=state.submitting||state.sandboxMode==='existing'||sandboxTemplates.loading||sandboxTemplates.refreshing;
    $('refresh-benchmark-templates').textContent=sandboxTemplates.loading||sandboxTemplates.refreshing?'刷新中…':'刷新模板';
    const templateReason=sandboxCreation.retryAllowed?'':sandboxTemplateReason();
    $('create-sandbox').disabled=!state.online||!state.locked||sandboxCreation.pending||sandboxCreation.submitting||sandboxCreation.uncertain||Boolean(templateReason);
    $('create-sandbox').title=templateReason;
    $('create-sandbox').textContent=sandboxCreation.submitting?'提交中…':sandboxCreation.uncertain?'创建结果待核对':sandboxCreation.pending?'正在创建…':sandboxCreation.retryAllowed?'重试同一创建请求':'＋ 创建沙箱';
    const creationBusy=sandboxCreation.pending||sandboxCreation.submitting||sandboxCreation.uncertain||sandboxCreation.retryAllowed;
    $('sandbox-ttl').disabled=creationBusy||Number($('sandbox-keepalive').value)>0;
    $('sandbox-profile').disabled=creationBusy;
    $('sandbox-template').disabled=creationBusy;
    $('refresh-sandbox-templates').disabled=sandboxTemplates.loading||sandboxTemplates.refreshing;
    $('refresh-sandbox-templates').textContent=sandboxTemplates.loading||sandboxTemplates.refreshing?'刷新中…':'刷新模板';
    $('sandbox-keepalive').disabled=creationBusy||!state.data?.features?.resident_sandboxes;
    for(const option of $('sandbox-keepalive').options)if(option.value!=='0')option.disabled=!state.data?.features?.resident_sandboxes;
    $('sandbox-mode').querySelector('[value=existing]').disabled=!state.data?.features?.reusable_sandboxes;
    $('sandbox-mode').disabled=state.submitting;
    $('benchmark-sandbox').disabled=state.submitting;
    $('harness-sandbox-mode').querySelector('[value=existing]').disabled=!state.data?.features?.reusable_sandboxes;
    $('harness-sandbox-mode').disabled=state.submitting;$('harness-sandbox').disabled=state.submitting;
    $('start-replay').disabled=Boolean(harnessStartReason('ppt_replay'));
    $('start-replay').title=harnessStartReason('ppt_replay');
    $('start-custom').disabled=Boolean(harnessStartReason('custom'))||!$('task-prompt').value.trim()||!$('custom-ack')?.checked;
    $('start-custom').title=harnessStartReason('custom')||(!$('task-prompt').value.trim()?'请先输入提示词。':!$('custom-ack')?.checked?'请先确认本次真实模型调用。':'');
    $('architecture').disabled=state.submitting;
    $('selection-count').textContent=`已选 ${state.selected.size} 项`;
    $('benchmark-hint').textContent=!state.online?'后端尚未连接。':!state.locked?'环境核验未通过，启动已禁用。':benchmarkReason?`模板不可用：${benchmarkReason}。`:state.sandboxMode==='existing'&&!selectedSandboxEligible()?'请选择可用的同架构交互沙箱；占用、已到期或待核查的实例不能启动测试。':!capacity('resources')?`并行运行已达上限 ${state.data?.limits?.parallel_resource_jobs||1}；释放一个执行名额后即可启动。`:state.submitting?'正在提交，请勿重复操作。':`${arch(state.arch)} · ${state.selected.size} 项测试 · 当前 ${activeJobs().length}/${state.data?.limits?.parallel_resource_jobs||1} 个并行名额。${state.sandboxMode==='existing'?'复用所选沙箱，测试结束后保留。':`${benchmarkTemplates.selected?'使用本页选定模板':'使用当前架构默认模板'}创建临时沙箱，测试结束后自动删除。`}`;
    $('compare-jobs').disabled=state.compare.size<2||state.compare.size>6;
    $('compare-jobs').textContent=`比较已选运行${state.compare.size?` (${state.compare.size})`:''}`;
    renderCapabilities();renderProfilingControls();
  }
  let optimizationStarted=false;
  function openOptimization(){
    if(optimizationStarted)return;
    const frame=$('optimization-frame'),status=$('optimization-status'),link=$('optimization-open');
    let url;
    try{url=new URL(frame.dataset.src,location.origin);if(url.origin!==location.origin||!['https:','http:'].includes(url.protocol)||url.pathname!=='/optimization/'||url.username||url.password||url.search||!new URLSearchParams(url.hash.slice(1)).get('token'))throw new Error('invalid optimization URL');}
    catch(_){status.textContent='共享表格入口尚未配置，请联系管理员。';status.classList.add('error');return;}
    optimizationStarted=true;
    link.href=url.href;link.hidden=false;status.textContent='正在加载共享表格…';
    const timer=setTimeout(()=>{status.textContent='共享表格仍在加载；也可以点击“独立打开”查看。';},15000);
    frame.addEventListener('load',()=>{
      try{if(frame.contentWindow.location.href==='about:blank')return;}catch(_){}
      clearTimeout(timer);status.textContent='共享表格已打开 · 保存与同步状态请查看表格内提示';status.classList.remove('error');
    });
    frame.addEventListener('error',()=>{clearTimeout(timer);status.textContent='共享表格加载失败，请使用“独立打开”重试。';status.classList.add('error');});
    frame.src=url.href;
  }
  // The menu identifies its provider; service health is verified inside each terminal page.
  const terminalViews={
    volc:{badge:'● VOLCENGINE',name:'火山引擎沙箱',shortName:'火山',path:'/volc/'},
    tencent:{badge:'● TENCENT CLOUD',name:'腾讯云沙箱',shortName:'腾讯',path:'/tencent/'}
  };
  const sidebarContext={badge:document.querySelector('.sidebar-bottom .badge'),paragraph:document.querySelector('.sidebar-bottom p'),detail:document.querySelector('.sidebar-bottom small')};
  const originalSidebar={badgeText:sidebarContext.badge.textContent,badgeClass:sidebarContext.badge.className,paragraph:sidebarContext.paragraph.innerHTML,detail:sidebarContext.detail.textContent};
  function renderNavigationContext(){
    const provider=Object.hasOwn(terminalViews,state.view)?terminalViews[state.view]:null;
    sidebarContext.badge.textContent=provider?provider.badge:originalSidebar.badgeText;
    sidebarContext.badge.className=provider?'badge warning':originalSidebar.badgeClass;
    if(provider){sidebarContext.paragraph.replaceChildren(document.createTextNode(provider.name),document.createElement('br'),document.createTextNode('独立连接入口 · 跳板机 1'));sidebarContext.detail.textContent='实际连接状态请看'+provider.shortName+'页面';}
    else{sidebarContext.paragraph.innerHTML=originalSidebar.paragraph;sidebarContext.detail.textContent=originalSidebar.detail;}
    $('connection').textContent=provider?provider.shortName+'终端 · 独立连接':state.online?(state.locked?'灰度后端已连接':'环境核验失败'):'后端未连接';
    $('connection').className=provider?'connection':'connection '+(state.online&&state.locked?'online':'offline');
  }
  function selectView(){
    const hash=location.hash.slice(1),match=hash.match(/^job=(.+)$/);
    state.view=match?'history':Object.hasOwn(titles,hash)?hash:'benchmarks';
    for(const name of Object.keys(titles)){
      $(`view-${name}`).hidden=name!==state.view;
      const link=document.querySelector(`[data-view="${name}"]`);link.classList.toggle('active',name===state.view);
      if(name===state.view)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');
    }
    const provider=Object.hasOwn(terminalViews,state.view)?terminalViews[state.view]:null;
    $('page-name').textContent=titles[state.view];document.title=`${titles[state.view]} · ARIES ${provider?'控制台':'灰度实验台'}`;
    $('environment-bar').hidden=state.view==='optimization'||!!provider;renderNavigationContext();
    if(provider){const frame=$(`${state.view}-frame`);if(!frame.getAttribute('src'))frame.src=provider.path;}
    if(state.view==='optimization')openOptimization();
    if(match){try{const id=decodeURIComponent(match[1]);if(state.detailId!==id||!$('job-dialog').open)openJob(id);}catch(_){error('运行链接格式无效。');}}
    else if($('job-dialog').open){$('job-dialog').close();state.detailId=null;}
    if(state.view==='sandboxes')refreshSandboxes();
  }
  function benchmarkParameters(){return {size_mib:Number($('size-mib').value),qd:Number($('queue-depth').value),duration_seconds:Number($('duration-seconds').value),stream_array_mib:Number($('stream-array-mib').value),file_count:Number($('file-count').value)};}
  function casePlan(c,p){
    const id=c.id||'',threads=Number(c.default_parameters?.threads)||(/-4$/.test(id)?4:1);
    if(id.startsWith('cpu-'))return {category:'CPU',tool:'sysbench CPU',data:'素数上限 20,000；不读写测试文件',parameters:`${threads} 线程 · 最多 ${p.duration_seconds} 秒`,method:'计算素数，统计 events/s 与耗时。缺少 sysbench 时明确标记 native-prime-v1；不同工具分数不能混排。'};
    if(id.startsWith('memory-'))return {category:'内存',tool:'STREAM 5.10',data:`3 × ${p.stream_array_mib} MiB 数组，共 ${num(3*p.stream_array_mib)} MiB`,parameters:`${threads} 线程 · 10 轮，统计后 9 轮`,method:`每轮 Copy/Scale 各读 ${p.stream_array_mib} MiB、写 ${p.stream_array_mib} MiB；Add/Triad 各读 ${2*p.stream_array_mib} MiB、写 ${p.stream_array_mib} MiB。MB/s 为十进制，最佳带宽对应最短单轮耗时；同时保留平均、最短、最长 ms。工作量固定，不使用“每项时长上限”；正式 STREAM 运行规则合规性未确认。`};
    if(id.startsWith('io-')){const read=id.endsWith('read'),random=id.includes('-rand-');return {category:'磁盘 IO',tool:'fio · 本地版本或离线 3.39',data:`文件 ${p.size_mib} MiB；预写 ${p.size_mib} MiB + fsync；计时${read?'读':'写'}最多 1,024 MiB`,parameters:`${random?'随机 4 KiB':'顺序 1 MiB'} · QD ${p.qd} · 最多 ${p.duration_seconds} 秒`,method:`每个用例先完整预写独立文件，再执行${read?'读取':'覆盖写入'}。计时阶段按累计 1 GiB 或 ${p.duration_seconds} 秒先到结束；实际读写量见结果。direct=1、numjobs=1、randseed=20261031；${p.qd===1?'psync 同步引擎。':'探测 libaio / io_uring 异步引擎，不支持则报告不可用，不降级伪造 QD。'}计时阶段不 fsync；direct 不保证后端绕过缓存或数据持久化。`};}
    if(id==='fs-smallfiles')return {category:'文件系统',tool:'Python 3 标准库',data:`${num(p.file_count)} × 4 KiB；累计写 ${num(p.file_count/256,5)} MiB、读 ${num(p.file_count/256,5)} MiB`,parameters:'串行创建 → stat → 校验读 → 重命名 → 删除',method:'各阶段操作次数等于文件数；无 fsync。包含 Python 封装与内容校验开销，不能当作纯系统调用耗时。读取紧接写入可能命中缓存；按固定工作量运行。'};
    return {category:c.category||'其他',tool:c.tool||'以执行结果为准',data:'数据量以运行参数和结果为准',parameters:JSON.stringify(c.default_parameters||{}),method:c.method||c.description||''};
  }
  function renderCatalog(){
    const catalog=Array.isArray(state.data?.catalog)?state.data.catalog:[],p=benchmarkParameters(),key=JSON.stringify([catalog,p]);if(key===state.catalogKey)return;
    state.catalogKey=key;const ids=new Set(catalog.map(c=>c.id));state.selected=new Set([...state.selected].filter(id=>ids.has(id)));
    const html=catalog.length?`<table class="case-table"><caption>基础性能用例 · 下表数据量随参数选择更新，均为每个用例的工作量</caption><thead><tr><th scope="col">选择</th><th scope="col">类别</th><th scope="col">测试用例</th><th scope="col">工具</th><th scope="col">数据量 / 工作集</th><th scope="col">生效参数与测试方法</th></tr></thead><tbody>${catalog.map((c,i)=>{const m=casePlan(c,p);return `<tr class="catalog-row" data-case-id="${esc(c.id)}"><td><input id="case-choice-${i}" type="checkbox" data-case="${esc(c.id)}" ${state.selected.has(c.id)?'checked':''} aria-label="选择 ${esc(c.name||c.id)}"></td><td><span class="case-category-label">${esc(m.category)}</span></td><th scope="row"><label for="case-choice-${i}">${esc(c.name||c.label||c.id)}</label></th><td>${esc(m.tool)}</td><td>${esc(m.data)}</td><td><strong class="case-parameters">${esc(m.parameters)}</strong><details class="case-method"><summary>方法与统计口径</summary><p>${esc(m.method)}</p></details></td></tr>`;}).join('')}</tbody></table>`:'<div class="empty">后端尚未提供可执行的基础性能测试。</div>';
    applyRegion('catalog',html,'catalog');$('stat-cases').textContent=catalog.length;
  }
  function renderTemplates(){const list=state.data?.prompt_templates||[],key=JSON.stringify(list);if(key===state.templateKey)return;state.templateKey=key;$('template-count').textContent=`${list.length} 个模板`;$('prompt-templates').innerHTML=list.length?`<table class="prompt-table"><caption>提示词模板；填入后可编辑，尚未启动任务</caption><thead><tr><th scope="col">类别</th><th scope="col">用例 / 提示词</th><th scope="col">操作</th></tr></thead><tbody>${list.map((t,i)=>`<tr><td>${esc(t.category||'提示词')}</td><td><strong>${esc(t.name||t.title||t.task_name||'任务模板')}</strong><details class="case-method"><summary>查看提示词</summary><p>${esc(t.prompt||t.description||'')}</p></details></td><td><button class="button small secondary" type="button" data-template-index="${i}">填入</button></td></tr>`).join('')}</tbody></table>`:'<div class="empty">暂无可用提示词模板，可直接输入任务。</div>';}
  function templateKey(t){return JSON.stringify([t.template_id,t.build_id]);}
  function chosenSandboxTemplate(){return sandboxTemplates.rows.find(t=>templateKey(t)===sandboxTemplates.selected);}
  function templateUnavailableReason(t,profile=$('sandbox-profile').value){
    if(!t)return '所选模板版本已不在列表中，请刷新并重新选择';
    if(arch(t.architecture)!==arch(state.arch))return '与上方目标架构不匹配';
    if(t.ready!==true)return `模板尚未就绪（${string(t.status,'状态未确认')}）`;
    if(!t.template_id||!t.build_id)return '模板或 Build 标识缺失';
    if(!Array.isArray(t.supported_profiles)||!t.supported_profiles.includes(profile))return profile==='harness'?'此模板不支持 Harness / Office 用途，请选择支持的规格与模板':'此模板尚未确认支持基础测试';
    return '';
  }
  function sandboxTemplateReason(){return sandboxTemplates.selected?templateUnavailableReason(chosenSandboxTemplate()):'';}
  function resourceTemplateSelectionEnabled(){return state.data?.features?.resource_template_selection===true;}
  function chosenBenchmarkTemplate(){return sandboxTemplates.rows.find(t=>templateKey(t)===benchmarkTemplates.selected);}
  function benchmarkTemplateReason(){
    if(state.sandboxMode==='existing'||!benchmarkTemplates.selected)return '';
    if(!resourceTemplateSelectionEnabled())return '当前后端尚未启用基础测试模板选择；请刷新控制台或显式改选默认模板';
    return templateUnavailableReason(chosenBenchmarkTemplate(),'resources');
  }
  function benchmarkTargetPayload(){
    if(state.sandboxMode==='existing')return {sandbox_id:state.benchmarkSandboxId};
    const selected=chosenBenchmarkTemplate();
    return benchmarkTemplates.selected&&selected?{template_id:selected.template_id,build_id:selected.build_id}:{};
  }
  function persistResourcePending(){
    try{if(resourcePendingKeys.size)sessionStorage.setItem(resourcePendingStorageKey,JSON.stringify([...resourcePendingKeys]));else sessionStorage.removeItem(resourcePendingStorageKey);resourcePendingPersistent=true;}
    catch(_){resourcePendingPersistent=false;/* Keep all unresolved IDs in memory, even when storage is full. */}
  }
  function resourceRequestId(fingerprint){
    if(!resourcePendingLoaded){
      resourcePendingLoaded=true;
      try{const saved=JSON.parse(sessionStorage.getItem(resourcePendingStorageKey)||'[]');if(Array.isArray(saved))for(const entry of saved)if(Array.isArray(entry)&&entry.length===2&&typeof entry[0]==='string'&&/^[-A-Za-z0-9_]{8,100}$/.test(entry[1]))resourcePendingKeys.set(entry[0],entry[1]);}
      catch(_){resourcePendingPersistent=false;}
    }
    if(resourcePendingKeys.has(fingerprint))return resourcePendingKeys.get(fingerprint);
    let previous;
    try{const legacy=JSON.parse(sessionStorage.getItem('aries.gray.pending')||'null');if(legacy?.fingerprint===fingerprint&&/^[-A-Za-z0-9_]{8,100}$/.test(legacy.requestId))previous=legacy.requestId;}catch(_){resourcePendingPersistent=false;}
    const id=previous||uuid();resourcePendingKeys.set(fingerprint,id);persistResourcePending();return id;
  }
  function renderBenchmarkTemplates(){
    const existing=state.sandboxMode==='existing',select=$('benchmark-template');
    $('benchmark-template-field').hidden=existing;$('benchmark-template-context').hidden=existing;
    const matching=sandboxTemplates.rows.filter(t=>arch(t.architecture)===arch(state.arch));
    const options=matching.map(t=>({key:templateKey(t),label:`${t.name||t.template_id} · Build ${t.build_id||'未记录'}${templateUnavailableReason(t,'resources')?' · '+templateUnavailableReason(t,'resources'):''}`,disabled:!resourceTemplateSelectionEnabled()||Boolean(templateUnavailableReason(t,'resources'))}));
    if(benchmarkTemplates.selected&&!options.some(o=>o.key===benchmarkTemplates.selected))options.push({key:benchmarkTemplates.selected,label:`已选版本 · ${templateUnavailableReason(chosenBenchmarkTemplate(),'resources')||'当前不可用'}`,disabled:true});
    const key=JSON.stringify([options,benchmarkTemplates.selected]);
    if(key!==benchmarkTemplates.optionsKey){
      if(document.activeElement===select){benchmarkTemplates.pendingRender=true;}
      else{benchmarkTemplates.optionsKey=key;benchmarkTemplates.pendingRender=false;select.innerHTML='<option value="">使用当前架构的基础性能默认模板</option>'+options.map(o=>`<option value="${esc(o.key)}" ${o.disabled?'disabled':''}>${esc(o.label)}</option>`).join('');select.value=benchmarkTemplates.selected;}
    }
    const selected=chosenBenchmarkTemplate(),effective=selected||(!benchmarkTemplates.selected?matching.find(t=>t.default_profiles?.includes('resources')):null),reason=benchmarkTemplateReason(),available=matching.filter(t=>!templateUnavailableReason(t,'resources')).length;
    const unavailable=state.data&&!resourceTemplateSelectionEnabled();
    $('benchmark-template-note').textContent=unavailable?'当前后端未启用此能力；默认模板与已有实例测试仍可使用。':sandboxTemplates.error?`模板同步失败：${sandboxTemplates.error}${sandboxTemplates.loaded?'；保留上次列表，运行前由服务端再次核验。':''}`:sandboxTemplates.loading||sandboxTemplates.refreshing?`${sandboxTemplates.loaded?'正在刷新灰度模板；本页选择保留。':'正在读取灰度模板…'}`:`${arch(state.arch)} · ${available} 个可用版本${sandboxTemplates.checkedAt?' · 最近核验 '+date(sandboxTemplates.checkedAt):''}${available?'':'；可稍后刷新，或显式使用默认模板。'}`;
    $('benchmark-template-note').className=unavailable||sandboxTemplates.error?'case-warning':'muted';
    const html=`${reason?`<p class="case-warning">${esc(reason)}；启动已禁用，不会自动切换到默认模板。</p>`:''}${effective?`<dl><div><dt>${benchmarkTemplates.selected?'本轮选定模板':'当前默认模板'}</dt><dd>${esc(effective.name||effective.template_id)}</dd></div><div><dt>模板 ID</dt><dd><code>${esc(effective.template_id)}</code></dd></div><div><dt>Build ID</dt><dd><code>${esc(effective.build_id||'未记录')}</code></dd></div><div><dt>规格</dt><dd>${esc(arch(effective.architecture))} · ${esc(string(effective.cpu_count))} vCPU · ${esc(string(effective.memory_mb))} MiB</dd></div>${effective.image?`<div class="template-image"><dt>镜像</dt><dd><code>${esc(effective.image)}</code></dd></div>`:''}</dl>`:!benchmarkTemplates.selected?'<p>使用当前架构的基础性能默认模板；服务端会在运行前核验并记录实际版本。</p>':''}<p class="template-evidence-note">本页选择独立于沙箱管理页，仅影响本轮新建的临时沙箱。对比时保持规格、用例与参数一致，并核对结果中的内核参数读回。</p>`;
    applyRegion('benchmark-template-detail',html,'benchmark-template-selection');
  }
  function sandboxIdentity(subject){
    const report=resultOf(subject),nested=subject?.sandbox||report.sandbox_identity||subject?.sandbox_identity||{};
    return {...subject,...nested,template_name:nested.template_name||subject?.template_name||subject?.template_selection?.name,template_id:nested.template_id||subject?.template_id||subject?.template_selection?.template_id,build_id:nested.build_id||subject?.build_id||subject?.template_selection?.build_id};
  }
  function jobTemplateEvidence(job){
    const report=resultOf(job),actual=[job.sandbox,report.sandbox_identity,job.sandbox_identity].find(item=>item&&typeof item==='object'&&(item.template_id||item.build_id));
    if(actual)return {...actual,evidence:'actual'};
    const requested={template_id:job.template_id||job.template_selection?.template_id,build_id:job.build_id||job.template_selection?.build_id,template_name:job.template_selection?.name};
    return {...requested,evidence:requested.template_id||requested.build_id?'requested':'unknown'};
  }
  function jobTemplateIdentityHTML(job){const identity=jobTemplateEvidence(job);return `<span class="badge ${identity.evidence==='requested'?'warning':'neutral'}">${identity.evidence==='actual'?'实际实例记录':identity.evidence==='requested'?'请求版本 · 尚未核验':'版本未记录'}</span><br>${templateIdentityHTML(identity)}`;}
  function environmentSnapshot(job){const candidate=resultOf(job).environment||job.environment_snapshot||job.environment;return candidate&&typeof candidate==='object'?candidate:null;}
  function templatePreflightHTML(job){
    const preflight=job.template_preflight||resultOf(job).template_preflight;if(!preflight||typeof preflight!=='object')return '';
    const missing=Array.isArray(preflight.missing_required)?preflight.missing_required:[],status=preflight.status||(preflight.ok===true?'passed':missing.length?'failed':'unknown');
    return `<section class="result-case"><div class="result-head"><h3>模板依赖预检</h3>${badge(status)}</div><div class="result-body">${missing.length?`<p class="case-warning">缺少必需依赖：${esc(missing.map(item=>string(item)).join('、'))}。请使用满足当前用例依赖的模板后重试。</p>`:''}<details class="result-raw" ${missing.length?'open':''}><summary>查看预检结果与检查项</summary><pre>${esc(JSON.stringify(preflight,null,2))}</pre></details></div></section>`;
  }
  function templateSummary(subject){const t=sandboxIdentity(subject);return [t.template_name||t.template_id,t.build_id?`Build ${t.build_id}`:t.template_id?'Build 未记录':''].filter(Boolean).join(' · ');}
  function templateIdentityHTML(subject){const t=sandboxIdentity(subject);return `${t.template_name?`<strong>${esc(t.template_name)}</strong><br>`:''}模板 <code>${esc(t.template_id||'未记录')}</code><br>Build <code>${esc(t.build_id||'未记录')}</code>`;}
  function renderSandboxTemplates(){
    const select=$('sandbox-template'),profile=$('sandbox-profile').value;
    const matching=sandboxTemplates.rows.filter(t=>arch(t.architecture)===arch(state.arch));
    const options=matching.map(t=>({key:templateKey(t),label:`${t.name||t.template_id} · Build ${t.build_id||'未记录'}${templateUnavailableReason(t)?' · '+templateUnavailableReason(t):t.harness_compatibility==='precheck_required'&&profile==='harness'?' · 运行前检查依赖':''}`,disabled:Boolean(templateUnavailableReason(t))}));
    if(sandboxTemplates.selected&&!options.some(o=>o.key===sandboxTemplates.selected))options.push({key:sandboxTemplates.selected,label:`已选版本 · ${sandboxTemplateReason()||'当前不可用'}`,disabled:true});
    const key=JSON.stringify([options,sandboxTemplates.selected]);
    if(key!==sandboxTemplates.optionsKey){
      if(document.activeElement===select){sandboxTemplates.pendingRender=true;}
      else{sandboxTemplates.optionsKey=key;sandboxTemplates.pendingRender=false;select.innerHTML='<option value="">使用当前架构与用途的默认模板</option>'+options.map(o=>`<option value="${esc(o.key)}" ${o.disabled?'disabled':''}>${esc(o.label)}</option>`).join('');select.value=sandboxTemplates.selected;}
    }
    const selected=chosenSandboxTemplate(),effective=selected||(!sandboxTemplates.selected?matching.find(t=>Array.isArray(t.default_profiles)&&t.default_profiles.includes(profile)):null),reason=sandboxTemplateReason();
    const available=matching.filter(t=>!templateUnavailableReason(t)).length;
    $('sandbox-template-note').textContent=sandboxTemplates.error?`模板同步失败：${sandboxTemplates.error}${sandboxTemplates.loaded?'；保留上次列表，创建时服务端会再次核验。':''}`:sandboxTemplates.loading||sandboxTemplates.refreshing?`${sandboxTemplates.loaded?'正在刷新灰度模板；当前选择保留。':'正在读取灰度模板…'}`:`${arch(state.arch)} · ${available} 个可用版本${sandboxTemplates.checkedAt?' · 最近核验 '+date(sandboxTemplates.checkedAt):''}${available?'':'；可稍后刷新，或使用默认模板由服务端核验。'}`;
    $('sandbox-template-note').className=sandboxTemplates.error?'case-warning':'muted';
    const html=`${reason?`<p class="case-warning">${esc(reason)}；创建已禁用，不会自动切换到默认模板。</p>`:''}${effective?`<dl><div><dt>${sandboxTemplates.selected?'选定模板':'当前默认模板'}</dt><dd>${esc(effective.name||effective.template_id)}</dd></div><div><dt>模板 ID</dt><dd><code>${esc(effective.template_id)}</code></dd></div><div><dt>Build ID</dt><dd><code>${esc(effective.build_id||'未记录')}</code></dd></div><div><dt>规格</dt><dd>${esc(arch(effective.architecture))} · ${esc(string(effective.cpu_count))} vCPU · ${esc(string(effective.memory_mb))} MiB</dd></div>${effective.image?`<div class="template-image"><dt>镜像</dt><dd><code>${esc(effective.image)}</code></dd></div>`:''}</dl>${profile==='harness'&&effective.harness_compatibility==='precheck_required'?'<p class="case-warning">规格满足 Harness 要求；依赖兼容性尚未验证，启动任务前会检查，缺少依赖时阻止执行。</p>':''}`:!sandboxTemplates.selected?'<p>使用当前架构与用途的默认模板；模板与 Build 由服务端核验后记录。</p>':''}<p class="template-evidence-note">模板名不能证明内核配置已生效。测试结果中的实际内核与参数读回用于核对；比较时请保持架构、规格、用例和测试参数一致。</p>`;
    applyRegion('sandbox-template-detail',html,'template-selection');
    renderBenchmarkTemplates();
  }
  async function refreshSandboxTemplates(force=false){
    if(sandboxTemplates.loading)return;
    sandboxTemplates.loading=true;renderSandboxTemplates();updateButtons();
    try{const data=await api(`/templates${force?'?refresh=1':''}`,{timeout:20000});if(!Array.isArray(data.templates))throw new Error('模板列表响应格式不正确');sandboxTemplates.rows=data.templates;sandboxTemplates.checkedAt=data.checked_at||null;sandboxTemplates.refreshing=data.refreshing===true;sandboxTemplates.loaded=true;sandboxTemplates.error=data.error?string(data.error.message||data.error):'';}
    catch(e){sandboxTemplates.error=e.message;sandboxTemplates.refreshing=false;}
    finally{sandboxTemplates.loading=false;renderSandboxTemplates();updateButtons();}
  }
  function sandboxEligibility(s,kind='resources'){
    if(!s)return '请先选择沙箱';
    if(!s.owned)return '不是本控制台创建的交互沙箱';
    if(arch(s.architecture)!==arch(state.arch))return '与当前目标架构不一致';
    if(s.locked)return '正在执行测试，等待当前运行结束';
    if(s.terminal_active)return '终端仍在连接，请先断开终端';
    if(s.quarantined||s.unsafe)return s.unsafe_reason||'上轮执行状态待核查';
    if(['deleted','expired','stopped','paused','missing'].includes(s.status))return '实例已不可用';
    if(s.expires_at&&Date.parse(s.expires_at)<=Date.now())return '平台有效期已到';
    if(kind==='harness'&&s.can_harness!==true)return s.sandbox_profile!=='harness'?'请使用 Harness / Office 通用实例':s.benchmark_unavailable_reason||'后端尚未确认可用于 Harness';
    if(kind==='resources'&&s.can_benchmark!==true)return s.benchmark_unavailable_reason||'后端尚未确认可复用';
    return '';
  }
  function selectedSandboxEligible(){return Boolean(state.data?.features?.reusable_sandboxes)&&!sandboxEligibility(state.sandboxes.find(s=>s.id===state.benchmarkSandboxId));}
  function harnessTargetEligible(){return state.harnessSandboxMode!=='existing'||Boolean(state.data?.features?.reusable_sandboxes)&&!sandboxEligibility(state.sandboxes.find(s=>s.id===state.harnessSandboxId),'harness');}
  function harnessTargetPayload(){return state.harnessSandboxMode==='existing'?{sandbox_id:state.harnessSandboxId}:{};}
  function renderHarnessTarget(){
    const existing=state.harnessSandboxMode==='existing';$('harness-sandbox-mode').value=state.harnessSandboxMode;$('harness-sandbox-field').hidden=!existing;
    const candidates=state.sandboxes.filter(s=>s.owned&&arch(s.architecture)===arch(state.arch));
    const options=candidates.map(s=>({id:s.id,label:`${s.id} · ${s.residency?.enabled?'常驻':'普通'}${templateSummary(s)?' · '+templateSummary(s):''}${sandboxEligibility(s,'harness')?' · '+sandboxEligibility(s,'harness'):''}`,disabled:Boolean(sandboxEligibility(s,'harness'))}));
    if(state.harnessSandboxId&&!options.some(s=>s.id===state.harnessSandboxId))options.push({id:state.harnessSandboxId,label:`${state.harnessSandboxId} · 当前不可用或架构不匹配`,disabled:true});
    const key=JSON.stringify([options,state.harnessSandboxId]);if(key!==state.harnessOptionsKey){state.harnessOptionsKey=key;$('harness-sandbox').innerHTML='<option value="">请选择 Harness / Office 通用沙箱</option>'+options.map(o=>`<option value="${esc(o.id)}" ${o.disabled?'disabled':''}>${esc(o.label)}</option>`).join('');$('harness-sandbox').value=state.harnessSandboxId;}
    const chosen=state.sandboxes.find(s=>s.id===state.harnessSandboxId),reason=sandboxEligibility(chosen,'harness');
    $('harness-target-note').textContent=existing?`${reason?reason+'。':''}${chosen?`当前目标：${templateSummary(chosen)||'模板版本未记录'}。`:''}复用任务沙箱，结束后保留；评分沙箱仍独立创建和删除。同一实例串行执行，终端需先断开；每轮会按原用例重建 /workspace/aries-case；请先下载其中需要保留的文件。其他目录与系统缓存沿用，会影响复测。${chosen?.expires_at?'平台当前到期：'+date(chosen.expires_at)+'。':''}`:'临时任务使用默认模板，任务与评分沙箱由 Harness 独立创建并清理。对比自选模板：先在沙箱管理中创建，再在这里选择已有实例；评分沙箱仍独立创建。';
  }
  function renderSandboxTarget(){
    renderHarnessTarget();renderBenchmarkTemplates();
    const existing=state.sandboxMode==='existing';$('sandbox-mode').value=state.sandboxMode;$('benchmark-sandbox-field').hidden=!existing;
    const candidates=state.sandboxes.filter(s=>s.owned&&arch(s.architecture)===arch(state.arch));
    const options=candidates.map(s=>({id:s.id,label:`${s.id} · ${s.residency?.enabled?'常驻':'普通'}${templateSummary(s)?' · '+templateSummary(s):''}${sandboxEligibility(s)?' · '+sandboxEligibility(s):''}`,disabled:Boolean(sandboxEligibility(s))}));
    if(state.benchmarkSandboxId&&!options.some(s=>s.id===state.benchmarkSandboxId))options.push({id:state.benchmarkSandboxId,label:`${state.benchmarkSandboxId} · 当前不可用或架构不匹配`,disabled:true});
    const key=JSON.stringify([options,state.benchmarkSandboxId]);
    if(key!==state.sandboxOptionsKey){state.sandboxOptionsKey=key;$('benchmark-sandbox').innerHTML='<option value="">请选择已有交互沙箱</option>'+options.map(o=>`<option value="${esc(o.id)}" ${o.disabled?'disabled':''}>${esc(o.label)}</option>`).join('');$('benchmark-sandbox').value=state.benchmarkSandboxId;}
    const chosen=state.sandboxes.find(s=>s.id===state.benchmarkSandboxId),reason=sandboxEligibility(chosen);
    $('benchmark-target-note').textContent=existing?`${reason?reason+'。':''}${chosen?`当前目标：${templateSummary(chosen)||'模板版本未记录'}。`:''}使用该实例的实际模板；本页临时模板选择不参与此次运行。同一沙箱每次只运行一组测试，测试期间禁止终端并发操作；测试后保留实例。不会清空系统缓存，每个用例仍按既定方法准备独立文件。取消会等待当前命令结束。${chosen?.expires_at?'平台当前到期：'+date(chosen.expires_at)+'。':''}`:`点击启动后，用${benchmarkTemplates.selected?'本页选定模板 / Build':'当前架构的基础性能默认模板'}创建临时沙箱、执行所选用例，结束后自动删除。无需先到沙箱管理创建实例；新建也不等于已验证冷缓存。`;
  }
  function jobLog(job){const logs=job?.logs||job?.log||job?.progress?.logs||[];return typeof logs==='string'?logs:Array.isArray(logs)?logs.map(l=>typeof l==='string'?l:`${l.at?`[${date(l.at)}] `:''}${string(l.message||l.event||l,'')}`).join('\n'):string(logs,'');}
  function progressHTML(job){const p=job.progress||{},total=Number(p.total),completed=Number(p.completed),has=Number.isFinite(Number(p.percent))&&p.percent!=null,derived=total>0&&Number.isFinite(completed),percent=has?Number(p.percent):derived?completed/total*100:done(job)?100:null;const caption=typeof p==='string'?p:p.message||job.phase||statuses[job.status]?.[0]||job.status;return `<div class="progress-head"><div><strong>${esc(jobName(job))}</strong><br><code>${esc(job.id)}</code></div><button type="button" class="button small secondary" data-job="${esc(job.id)}">查看详情 ↗</button></div><progress class="progress-track" max="100" ${percent==null?'':`value="${Math.max(0,Math.min(100,percent))}"`} aria-label="任务执行进度"></progress><div class="progress-caption"><span>${esc(caption)}${derived?` · ${completed}/${total}`:''}</span><span>${esc(arch(job.architecture))} · ${date(job.started_at||job.created_at)}</span></div>${jobLog(job)?`<pre class="job-log">${esc(jobLog(job).split('\n').slice(-12).join('\n'))}</pre>`:''}`;}
  function renderCurrent(){const job=currentJob();$('stat-active').textContent=activeJobs().length;$('stat-active-sub').textContent=job?statuses[job.status]?.[0]||job.status:'可开始新的实验';const label=job?statuses[job.status]?.[0]||job.status:'待命';if($('current-badge').textContent!==label)$('current-badge').textContent=label;$('current-badge').className=`badge ${job?(statuses[job.status]?.[1]||'running'):'neutral'}`;$('current-job').className=job?'':'empty';applyRegion('current-job',job?progressHTML(job):'尚无正在执行的任务。选择测试后即可开始。',job?.id||'idle');$('stat-completed').textContent=state.jobs.filter(done).length;}
  function renderJobs(){const query=$('job-search').value.trim().toLowerCase(),jobs=state.jobs.filter(j=>`${jobName(j)} ${j.id} ${arch(j.architecture)}`.toLowerCase().includes(query));$('job-count').textContent=state.jobs.length;$('history-count').textContent=`${jobs.length} 条记录`;const html=jobs.length?`<table><thead><tr><th>选择 / 运行</th><th>架构</th><th>状态</th><th>开始时间</th><th>耗时</th><th>结果</th></tr></thead><tbody>${jobs.map(j=>`<tr><td><input type="checkbox" class="compare-check" data-compare="${esc(j.id)}" ${state.compare.has(j.id)?'checked':''} aria-label="选择比较 ${esc(jobName(j))}"><button class="table-button" type="button" data-job="${esc(j.id)}">${esc(jobName(j))}</button><span class="subline"><code>${esc(j.id)}</code></span></td><td>${esc(arch(j.architecture))}</td><td>${badge(j.status)}</td><td>${date(j.started_at||j.created_at)}</td><td>${seconds(j.duration_seconds??j.elapsed_seconds)}</td><td><button class="button small ghost" type="button" data-job="${esc(j.id)}">查看 →</button></td></tr>`).join('')}</tbody></table>`:'<div class="empty">暂无匹配的运行记录。首次运行完成后，结果会保存在这里。</div>';applyRegion('jobs-list',html,'history');}
  function blockedJobs(name){const rows=capability(name).blocked_jobs;return Array.isArray(rows)?[...new Set(rows.map(row=>typeof row==='string'?row:row?.id||row?.job_id).filter(Boolean))]:[];}
  function harnessStartReason(name){
    if(!state.online)return '后端尚未连接。';
    if(!state.locked)return '环境核验未通过。';
    if(state.submitting)return '正在提交任务，请勿重复操作。';
    if(state.cleanupPending.size)return '正在复核清理，请等待复核完成。';
    const c=capability(name),blocked=blockedJobs(name);
    if(blocked.length)return `任务 ${blocked.join('、')} 尚未释放 Harness；请打开阻塞任务详情检查运行或复核清理。`;
    if(!c.available)return c.reason||'后端尚未启用此能力。';
    if(state.harnessSandboxMode==='existing'){
      if(!state.data?.features?.reusable_sandboxes)return '后端尚未启用已有沙箱复用。';
      if(c.reusable===false)return '当前任务尚不支持复用已有沙箱。';
      const reason=sandboxEligibility(state.sandboxes.find(s=>s.id===state.harnessSandboxId),'harness');
      if(reason)return reason;
    }
    if(!capacity(name))return '已有 Harness 任务运行中或并行名额已满，请等待当前任务结束。';
    return '';
  }
  function renderCapabilities(){
    for(const [name,id]of[['ppt_replay','replay-note'],['custom','custom-note']]){
      const c=capability(name),reason=harnessStartReason(name),blocked=blockedJobs(name);
      const targetReason=state.harnessSandboxMode==='existing'?sandboxEligibility(state.sandboxes.find(s=>s.id===state.harnessSandboxId),'harness'):'';
      const description=c.description||c.reason||(name==='ppt_replay'?'固定 Tape、Zero 节奏；沙箱内工具仍真实执行。':'已启用。真实模型响应将随任务录制，供后续回放使用。');
      const html=`${esc(reason?`暂不可启动：${reason}`:description)}${targetReason&&reason!==targetReason?`<br>所选沙箱：${esc(targetReason)}。`:''}${blocked.length?`<br>${blocked.map(jobId=>`<button class="button small secondary" type="button" data-job="${esc(jobId)}">查看阻塞任务 ${esc(jobId)} ↗</button>`).join(' ')}`:''}`;
      applyRegion(id,html,name);
    }
  }
  async function refreshState(){if(state.loading)return;state.loading=true;try{const data=await api('/state');state.data=data;state.jobs=Array.isArray(data.jobs)?data.jobs:[];state.online=true;try{const endpoint=data.environment?.endpoint||'';const u=new URL(endpoint.includes('://')?endpoint:`https://${endpoint}`);state.locked=u.protocol==='https:'&&u.hostname===GRAY_HOST&&(!u.port||u.port==='443');}catch(_){state.locked=false;}$('endpoint').textContent=data.environment?.endpoint||GRAY_HOST;if(!state.locked){error('服务端返回的环境不符合灰度入口要求，所有启动操作已禁用。');$('error').dataset.environment='1';}else if($('error').dataset.connection==='1'||$('error').dataset.environment==='1'){error('');delete $('error').dataset.connection;delete $('error').dataset.environment;}$('environment-badge').textContent=state.locked?'灰度环境已核验':'环境核验失败';$('environment-badge').className=`badge ${state.locked?'gray':'error'}`;$('connection').textContent=state.locked?'灰度后端已连接':'环境核验失败';$('connection').className=`connection ${state.locked?'online':'offline'}`;renderCatalog();renderTemplates();renderCurrent();renderJobs();renderCapabilities();renderSandboxTarget();reconcileSandboxOperations(data);}catch(e){state.online=false;$('connection').textContent='后端未连接';$('connection').className='connection offline';error(e.message);$('error').dataset.connection='1';}finally{state.loading=false;updateButtons();renderNavigationContext();}}
  function orderedSandboxes(rows){
    return [...rows].sort((a,b)=>(Date.parse(b.created_at||b.started_at)||0)-(Date.parse(a.created_at||a.started_at)||0)||String(a.id).localeCompare(String(b.id)));
  }
  async function refreshSandboxes({manual=false}={}){
    if(state.sandboxLoading)return;
    state.sandboxLoading=true;
    if(!state.sandboxInventoryLoaded||manual)$('sandbox-list-status').textContent=state.sandboxInventoryLoaded?'正在同步实例列表…':'正在读取灰度实例…';
    try{
      const data=await api('/sandboxes');
      state.sandboxes=orderedSandboxes(Array.isArray(data.sandboxes)?data.sandboxes:[]);
      state.sandboxInventoryLoaded=true;
      const key=JSON.stringify(state.sandboxes);
      if(key!==state.sandboxListKey){state.sandboxListKey=key;renderSandboxes();}
      renderSandboxTarget();updateButtons();
      const status=`${state.sandboxes.length} 个灰度实例 · 后台自动同步`;
      if($('sandbox-list-status').textContent!==status)$('sandbox-list-status').textContent=status;
      $('sandbox-list-status').title=`最近同步 ${date(new Date().toISOString())}`;
    }catch(e){
      $('sandbox-list-status').textContent=`列表同步失败：${e.message}${state.sandboxInventoryLoaded?'；当前保留上次结果。':''}`;
      if(!state.sandboxInventoryLoaded)applyRegion('sandbox-list','<div class="empty">暂时无法读取实例列表。可点击「刷新实例」重试。</div>','sandboxes');
    }finally{state.sandboxLoading=false;}
  }
  function persistSandboxCreation(){
    try{
      if(sandboxCreation.async&&(sandboxCreation.pending||sandboxCreation.uncertain||sandboxCreation.retryAllowed)){
        sessionStorage.setItem(creationStorageKey,JSON.stringify({request_id:sandboxCreation.requestId,architecture:sandboxCreation.architecture,ttl_seconds:sandboxCreation.ttlSeconds,keepalive_hours:sandboxCreation.keepaliveHours,sandbox_profile:sandboxCreation.profile,template_id:sandboxCreation.templateId,build_id:sandboxCreation.buildId,template_name:sandboxCreation.templateName,started_at:sandboxCreation.startedAt}));
      }else sessionStorage.removeItem(creationStorageKey);
    }catch(_){/* Server keeps the operation even when browser storage is unavailable. */}
  }
  function restoreSandboxCreation(){
    try{
      const saved=JSON.parse(sessionStorage.getItem(creationStorageKey)||'null');
      if(!saved||!/^[-A-Za-z0-9_]{8,100}$/.test(saved.request_id)||!['x86','arm'].includes(saved.architecture)||![600,1800,3600].includes(saved.ttl_seconds))return;
      Object.assign(sandboxCreation,{async:true,pending:true,requestId:saved.request_id,architecture:saved.architecture,ttlSeconds:saved.ttl_seconds,keepaliveHours:[0,1,4,8].includes(saved.keepalive_hours)?saved.keepalive_hours:0,profile:saved.sandbox_profile==='harness'?'harness':'resources',templateId:typeof saved.template_id==='string'?saved.template_id:null,buildId:typeof saved.build_id==='string'?saved.build_id:null,templateName:typeof saved.template_name==='string'?saved.template_name:null,startedAt:Number(saved.started_at)||Date.now(),stage:'recovering',phase:'恢复创建进度',message:'正在查询上次提交的创建请求；页面刷新不会再次创建。'});
      if(sandboxCreation.templateId&&sandboxCreation.buildId)sandboxTemplates.selected=templateKey({template_id:sandboxCreation.templateId,build_id:sandboxCreation.buildId});
      renderSandboxCreation();
    }catch(_){/* Ignore malformed local state. */}
  }
  function renderSandboxCreation(){
    const box=$('sandbox-create-status');
    if(!sandboxCreation.startedAt){box.hidden=true;return;}
    box.hidden=false;
    box.className=`sandbox-create-progress ${sandboxCreation.stage==='ready'||sandboxCreation.stage==='completed'?'success':sandboxCreation.uncertain||sandboxCreation.stage==='failed'||sandboxCreation.retryAllowed?'warning':''}`;
    const elapsed=Math.max(0,Math.floor(((sandboxCreation.finishedAt||Date.now())-sandboxCreation.startedAt)/1000));
    box.innerHTML=`<div><strong>${esc(sandboxCreation.phase||'创建沙箱')}</strong><span class="creation-elapsed">${esc(arch(sandboxCreation.architecture))} · ${sandboxCreation.finishedAt?'历时':'已等待'} ${elapsed} 秒</span></div><p>${esc(sandboxCreation.message||'正在等待灰度控制台返回进度…')}</p>${sandboxCreation.templateId?`<p>模板 <code>${esc(sandboxCreation.templateId)}</code> · Build <code>${esc(sandboxCreation.buildId||'待核验')}</code></p>`:''}${sandboxCreation.requestId?`<code>请求 ${esc(sandboxCreation.requestId)}</code>`:''}${sandboxCreation.async&&(sandboxCreation.pending||sandboxCreation.uncertain||sandboxCreation.retryAllowed)?`<button type="button" class="button small secondary" data-operation-refresh="1" ${sandboxCreation.polling?'disabled':''}>${sandboxCreation.polling?'查询中…':'重新查询创建状态'}</button>`:''}`;
  }
  function applySandboxOperation(op){
    if(!op||typeof op!=='object'||!op.id||op.id!==sandboxCreation.requestId)return;
    const serverAt=Date.parse(op.updated_at)||0;
    if(serverAt&&serverAt<sandboxCreation.lastServerAt)return;
    if(serverAt&&serverAt===sandboxCreation.lastServerAt&&op.status===sandboxCreation.stage&&['ready','failed'].includes(op.status))return;
    sandboxCreation.lastServerAt=serverAt;
    sandboxCreation.operation=op;
    sandboxCreation.async=true;
    sandboxCreation.architecture=op.architecture||sandboxCreation.architecture;
    sandboxCreation.ttlSeconds=op.ttl_seconds||sandboxCreation.ttlSeconds;
    sandboxCreation.keepaliveHours=op.keepalive_hours??sandboxCreation.keepaliveHours;
    sandboxCreation.profile=op.sandbox_profile||sandboxCreation.profile;
    sandboxCreation.templateId=op.template_id||sandboxCreation.templateId;
    sandboxCreation.buildId=op.build_id||sandboxCreation.buildId;
    sandboxCreation.templateName=op.template_name||op.template_selection?.name||sandboxCreation.templateName;
    sandboxCreation.startedAt=Date.parse(op.created_at)||sandboxCreation.startedAt||Date.now();
    sandboxCreation.stage=op.status;
    sandboxCreation.phase=op.phase||({queued:'等待创建',running:'创建中',ready:'创建完成',failed:'创建失败',uncertain:'创建结果待核对'})[op.status]||'核对创建状态';
    sandboxCreation.pending=['queued','running'].includes(op.status);
    sandboxCreation.uncertain=op.status==='uncertain'||!['queued','running','ready','failed'].includes(op.status);
    sandboxCreation.retryAllowed=false;
    sandboxCreation.finishedAt=['ready','failed'].includes(op.status)?(Date.parse(op.updated_at)||Date.now()):null;
    sandboxCreation.message=op.status==='ready'?`灰度沙箱已就绪：${op.sandbox_id||op.sandbox?.id||'请查看实例列表'}`:op.status==='failed'?string(op.error,'创建失败；可以重新选择参数后创建。'):sandboxCreation.uncertain?`创建是否成功尚未确认，已暂停新建。${op.error?` ${string(op.error)}`:''} 请查询此请求的后续状态。`:string(op.message||op.error,op.status==='queued'?'请求已保存，等待后台执行。':'后台正在执行；可继续查看其他页面，进度会持续更新。');
    persistSandboxCreation();updateButtons();renderSandboxCreation();
    if(op.status==='ready'){
      // Operation snapshots describe creation, never the current inventory.
      // Replaying one can undo renewals/locks or resurrect a deleted sandbox.
      if(sandboxCreation.completedNotified!==op.id){sandboxCreation.completedNotified=op.id;toast(sandboxCreation.message);refreshSandboxes();}
    }
  }
  function reconcileSandboxOperations(data){
    if(!state.locked||!data.features?.sandbox_operations)return;
    const operations=Array.isArray(data.sandbox_operations)?data.sandbox_operations:[];
    if(!sandboxCreation.pending&&!sandboxCreation.uncertain&&!sandboxCreation.retryAllowed&&!sandboxCreation.submitting){
      const active=operations.find(op=>['queued','running','uncertain'].includes(op.status)&&!(op.id===sandboxCreation.requestId&&['ready','failed'].includes(sandboxCreation.stage)&&(Date.parse(op.updated_at)||0)<=sandboxCreation.lastServerAt));
      if(active)Object.assign(sandboxCreation,{async:true,pending:true,requestId:active.id,architecture:active.architecture,ttlSeconds:active.ttl_seconds,keepaliveHours:active.keepalive_hours||0,profile:active.sandbox_profile||'resources',templateId:active.template_id||null,buildId:active.build_id||null,templateName:active.template_name||null,startedAt:Date.parse(active.created_at)||Date.now(),finishedAt:null,lastServerAt:0});
    }
    if(!sandboxCreation.async||!sandboxCreation.requestId)return;
    const matching=operations.find(op=>op.id===sandboxCreation.requestId);
    if(matching)applySandboxOperation(matching);
    else if((sandboxCreation.pending||sandboxCreation.uncertain)&&!sandboxCreation.submitting&&Date.now()-sandboxCreation.lastPolledAt>2000)pollSandboxOperation();
  }
  async function pollSandboxOperation(){
    if(!sandboxCreation.async||!sandboxCreation.requestId||sandboxCreation.polling||sandboxCreation.submitting||!state.online||!state.locked||!state.data?.features?.sandbox_operations)return;
    const id=sandboxCreation.requestId;sandboxCreation.polling=true;sandboxCreation.lastPolledAt=Date.now();renderSandboxCreation();
    try{
      const response=await api(`/sandbox-operations/${encodeURIComponent(id)}`,{timeout:15000});
      if(id!==sandboxCreation.requestId)return;
      const op=response.operation||response;if(op.id!==id)throw new Error('创建状态返回了不匹配的请求 ID。');applySandboxOperation(op);
    }catch(e){
      if(id!==sandboxCreation.requestId)return;
      if(e.status===404){sandboxCreation.pending=false;sandboxCreation.uncertain=false;sandboxCreation.retryAllowed=true;sandboxCreation.stage='missing';sandboxCreation.phase='尚未查到此创建请求';sandboxCreation.message='可点击「重试同一创建请求」，继续使用原请求 ID、架构和有效期；不会自动重发。';}
      else{sandboxCreation.pending=false;sandboxCreation.uncertain=true;sandboxCreation.retryAllowed=false;sandboxCreation.stage='uncertain';sandboxCreation.phase='创建状态暂时无法确认';sandboxCreation.message=`${e.message} 将继续查询同一请求，暂不创建新的沙箱。`;}
      persistSandboxCreation();
    }finally{sandboxCreation.polling=false;updateButtons();renderSandboxCreation();}
  }
  async function createSandbox(){
    if(!state.online||!state.locked||sandboxCreation.pending||sandboxCreation.submitting||sandboxCreation.uncertain)return;
    const retry=sandboxCreation.retryAllowed;
    if(!retry&&sandboxTemplateReason()){error(sandboxTemplateReason());return;}
    const selectedTemplate=chosenSandboxTemplate();
    if(!retry)Object.assign(sandboxCreation,{templateId:selectedTemplate?.template_id||null,buildId:selectedTemplate?.build_id||null,templateName:selectedTemplate?.name||null,requestId:uuid(),architecture:state.arch,ttlSeconds:Number($('sandbox-keepalive').value)>0?3600:Number($('sandbox-ttl').value),keepaliveHours:Number($('sandbox-keepalive').value),profile:$('sandbox-profile').value,startedAt:Date.now(),finishedAt:null,operation:null,lastServerAt:0,async:state.data?.features?.sandbox_operations===true});
    Object.assign(sandboxCreation,{pending:true,submitting:true,stage:'submitting',phase:retry?'重试原创建请求':'提交创建请求',message:'正在向灰度控制台提交，参数与请求 ID 已固定。',uncertain:false,retryAllowed:false});
    persistSandboxCreation();updateButtons();renderSandboxCreation();
    try{
      if(sandboxCreation.async){
        const response=await api('/sandbox-operations',{method:'POST',data:{request_id:sandboxCreation.requestId,architecture:sandboxCreation.architecture,ttl_seconds:sandboxCreation.ttlSeconds,keepalive_hours:sandboxCreation.keepaliveHours,sandbox_profile:sandboxCreation.profile,...(sandboxCreation.templateId?{template_id:sandboxCreation.templateId,build_id:sandboxCreation.buildId}:{})},timeout:15000});
        const op=response.operation||response;if(op.id!==sandboxCreation.requestId)throw new Error('创建响应缺少匹配的请求 ID。');applySandboxOperation(op);
      }else{
        const response=await api('/sandboxes',{method:'POST',data:{architecture:sandboxCreation.architecture,ttl_seconds:sandboxCreation.ttlSeconds,keepalive_hours:sandboxCreation.keepaliveHours,sandbox_profile:sandboxCreation.profile,...(sandboxCreation.templateId?{template_id:sandboxCreation.templateId,build_id:sandboxCreation.buildId}:{})},timeout:60000});
        Object.assign(sandboxCreation,{pending:false,stage:'ready',phase:'创建完成',finishedAt:Date.now(),message:`灰度沙箱已创建：${response.sandbox?.id||response.id||'请查看实例列表'}`});toast(sandboxCreation.message);refreshSandboxes();
      }
    }catch(e){
      if(sandboxCreation.async){
        if([400,422].includes(e.status)){Object.assign(sandboxCreation,{pending:false,stage:'failed',phase:'请求未通过校验',finishedAt:Date.now(),message:e.message,uncertain:false});persistSandboxCreation();}
        else Object.assign(sandboxCreation,{pending:true,stage:'recovering',phase:'正在核对提交结果',message:`${e.message} 正在按原请求 ID 查询，避免重复创建。`});
      }else if(e.status===409&&e.code==='console_refresh_required'){Object.assign(sandboxCreation,{pending:false,stage:'failed',phase:'请刷新控制台',finishedAt:Date.now(),message:e.message,uncertain:false});await refreshState();}else Object.assign(sandboxCreation,{pending:false,stage:'uncertain',phase:'创建结果待核对',message:`${e.message} 请刷新实例列表核对，避免重复创建。`,uncertain:true});
    }finally{
      sandboxCreation.submitting=false;persistSandboxCreation();updateButtons();renderSandboxCreation();
      if(sandboxCreation.async&&(sandboxCreation.pending||sandboxCreation.uncertain))pollSandboxOperation();
    }
  }
  function renderSandboxes(){
    const list=state.sandboxes;$('sandbox-count').textContent=list.length;$('stat-sandboxes').textContent=list.length;
    const html=list.length?`<table class="sandbox-table"><thead><tr><th scope="col">沙箱 / 用途</th><th scope="col">架构 / 状态</th><th scope="col">启动时间<br><span class="subline">北京时间 · UTC+8</span></th><th scope="col">平台实际到期 / 常驻计划</th><th scope="col">操作</th></tr></thead><tbody>${list.map(s=>{
      const r=s.residency||{},busy=state.residencyPending.has(s.id),unavailable=['deleted','expired','stopped','paused','missing'].includes(s.status),reason=sandboxEligibility(s);
      const renewable=state.data?.features?.resident_sandboxes&&s.can_manage_residency===true;
      return `<tr data-sandbox-id="${esc(s.id)}"><td><code>${esc(s.id)}</code><span class="subline">${s.sandbox_profile==='harness'?'Harness / Office 通用':esc(s.purpose||s.name||'基础性能实例')} · ${s.owned?'本控制台创建':'共享环境实例'}</span><span class="subline sandbox-identity">${templateIdentityHTML(s)}</span>${s.unsafe_reason?`<span class="case-warning">${esc(s.unsafe_reason)}</span>`:''}</td><td>${esc(arch(s.architecture))}<br>${badge(s.status)}${s.locked?'<span class="subline">测试占用中</span>':''}${s.terminal_active?'<span class="subline">终端连接中</span>':''}</td><td>${s.started_at&&Number.isFinite(Date.parse(s.started_at))?`<time datetime="${esc(s.started_at)}" title="平台返回的沙箱启动时间">${esc(date(s.started_at,true))}</time>`:'<span class="muted">未提供</span>'}</td><td><strong>${date(s.expires_at||r.end_at)}</strong><span class="subline">平台实际到期</span>${r.enabled?`<span class="residency-active">续期至 ${date(r.deadline_at)}</span><span class="subline">下次续期 ${date(r.next_renew_at)}</span>`:'<span class="subline">未启用持续续期</span>'}${r.error?`<span class="case-warning">续期异常：${esc(r.error)}</span>`:''}</td><td><div class="row-actions"><button class="button small primary" type="button" data-use-sandbox="${esc(s.id)}" title="${esc(reason||'选择此实例，前往基础性能测试') }" ${!state.data?.features?.reusable_sandboxes||reason?'disabled':''}>基础测试</button>${s.sandbox_profile==='harness'?`<button class="button small secondary" type="button" data-use-harness="${esc(s.id)}" title="${esc(sandboxEligibility(s,'harness')||'选定此实例作为任务执行沙箱')}" ${sandboxEligibility(s,'harness')?'disabled':''}>Harness 任务</button>`:''}<button class="button small secondary" type="button" data-connect="${esc(s.id)}" ${s.can_connect===false||s.connectable===false||s.locked===true||unavailable?'disabled':''}>连接终端</button>${s.owned?`<button class="button small danger" type="button" data-delete-sandbox="${esc(s.id)}" ${s.locked?'disabled title="请先结束当前测试"':''}>删除</button>`:''}</div>${renewable||s.owned&&r.enabled?`<div class="row-actions resident-actions"><select data-residency-hours="${esc(s.id)}" aria-label="沙箱 ${esc(s.id)} 保留时长" ${busy||!renewable?'disabled':''}>${[1,4,8].map(hours=>`<option value="${hours}" ${(state.residencyHours.get(s.id)||1)===hours?'selected':''}>${hours} 小时</option>`).join('')}</select><button class="button small secondary" data-residency-enable="${esc(s.id)}" type="button" ${busy||!renewable?'disabled':''}>${busy?'处理中…':r.enabled?'延长保留':'保留 / 续期'}</button>${r.enabled?`<button class="button small ghost" data-residency-stop="${esc(s.id)}" type="button" ${busy?'disabled':''}>停止续期</button>`:''}</div>`:''}</td></tr>`;
    }).join('')}</tbody></table>`:'<div class="empty">当前没有可见的灰度沙箱。可新建一个交互实例，或启动性能测试。</div>';
    applyRegion('sandbox-list',html,'sandboxes');renderSandboxTarget();
  }
  async function setResidency(id,stop=false){
    if(!allowed()||state.residencyPending.has(id)||!state.data?.features?.resident_sandboxes)return;
    state.residencyPending.add(id);renderSandboxes();
    try{await api(`/sandboxes/${encodeURIComponent(id)}/residency`,{method:stop?'DELETE':'POST',data:stop?{}:{hours:state.residencyHours.get(id)||1},timeout:45000});toast(stop?'已停止持续续期；沙箱保留到平台当前到期时间。':'常驻计划已更新；请核对列表中的平台到期时间与保留截止时间。');await refreshSandboxes();}
    catch(e){error(`更新常驻计划失败：${e.message}`);}
    finally{state.residencyPending.delete(id);renderSandboxes();}
  }
  function profilingSelection(){return $('profiling-enabled').checked?{enabled:true,tools:[...$('profiling-tools').querySelectorAll('input:checked')].map(input=>input.value)}:{enabled:false};}
  function renderProfilingControls(){const enabled=$('profiling-enabled').checked;$('profiling-tools').disabled=!enabled||state.submitting;$('profiling-enabled').disabled=state.submitting;$('profiling-note').textContent=enabled?'采集会增加运行开销；各工具能否成功取决于镜像与平台权限，实际结果会在任务详情中显示。':'默认关闭。开启后会增加采样开销；任务详情会显示实际采集状态和下载入口。';}
  async function submitJob(payload){if(payload.kind==='ppt_replay'){payload={...payload,profiling:profilingSelection()};if(payload.profiling.enabled&&!payload.profiling.tools.length){error('开启 Profiling 时，请至少选择一个采集工具。');return;}}if(!allowed()||!capacity(payload.kind)||(payload.kind==='resources'&&((state.sandboxMode==='existing'&&!selectedSandboxEligible())||Boolean(benchmarkTemplateReason())))||(payload.kind!=='resources'&&harnessStartReason(payload.kind)))return;const fingerprint=JSON.stringify(payload);let requestId;if(payload.kind==='resources')requestId=resourceRequestId(fingerprint);else{try{const old=JSON.parse(sessionStorage.getItem('aries.gray.pending')||'null');requestId=old?.fingerprint===fingerprint?old.requestId:uuid();sessionStorage.setItem('aries.gray.pending',JSON.stringify({fingerprint,requestId}));}catch(_){requestId=uuid();}}state.submitting=true;updateButtons();error('');try{const response=await api('/jobs',{method:'POST',data:{...payload,request_id:requestId},timeout:45000});const job=response.job||response;if(!job.id)throw new Error('响应缺少运行 ID。请核对运行记录后重试同一配置。');if(payload.kind==='resources'){resourcePendingKeys.delete(fingerprint);persistResourcePending();}try{sessionStorage.removeItem('aries.gray.pending');}catch(_){}notify(`任务已提交：${job.id}。全部云沙箱请求固定到灰度环境。`);await refreshState();location.hash=`job=${encodeURIComponent(job.id)}`;}catch(e){error(`${e.message} 如提交状态不明，请先查看运行记录；相同配置重试会复用请求标识。${payload.kind==='resources'&&!resourcePendingPersistent?' 浏览器未能持久保存待确认请求；当前页面仍保留原标识，刷新或关闭页面后请先核对运行记录，避免重复启动。':''}`);await refreshState();}finally{state.submitting=false;updateButtons();}}
  function resultOf(job){const r=job?.result||job?.report||{};return r.report&&typeof r.report==='object'?r.report:r;}
  function caseHTML(c){const metrics=Array.isArray(c.metrics)?c.metrics:[];return `<article class="result-case" data-case-id="${esc(c.id||c.name)}"><div class="result-head"><h3>${esc(c.name||c.id)}</h3><span>${badge(c.status)} <span class="muted">${seconds(c.duration_seconds)}</span></span></div><div class="result-body">${metrics.length?`<div class="metric-grid">${metrics.map(m=>`<div class="metric"><span>${esc(m.label||m.name||m.id)}</span><strong>${typeof m.value==='number'?num(m.value,3):esc(string(m.value))}</strong><small>${esc(m.unit||'')}</small></div>`).join('')}</div>`:'<p class="muted">本项没有可用计时数据；不以 0 代替。</p>'}<div class="result-method"><strong>工具：</strong>${esc(string(c.tool))}<br><strong>测试方法：</strong>${esc(string(c.method))}</div><pre class="result-params">${esc(JSON.stringify(c.parameters||{},null,2))}</pre>${(c.warnings||[]).map(w=>`<p class="case-warning">${esc(string(w))}</p>`).join('')}${c.error?`<p class="case-warning">${esc(string(c.error))}</p>`:''}${c.kernels?.length?`<details class="result-raw"><summary>STREAM 各算子的读写量与耗时</summary><pre>${esc(JSON.stringify(c.kernels,null,2))}</pre></details>`:''}<details class="result-raw"><summary>查看原始命令、标准输出与证据</summary><pre>${esc(JSON.stringify(c.raw||c,null,2))}</pre></details></div></article>`;}
  function performanceHTML(report){const p=report.performance;if(!p||typeof p!=='object')return '';const tables=[['沙箱命令执行耗时','命令进程启动至退出的墙钟时间；包含进程内的 CPU、IO 和等待，不能直接视为纯 IO 时间。',p.commands,'duration_ns'],['Harness 工具 span 耗时','工具调用外围的时间，可能包含调度和通信。与沙箱命令计时有重叠，不能相加当作总耗时。',p.tools,'native_duration_ns']];return tables.map(([title,note,items,field])=>{if(!Array.isArray(items)||!items.length)return '';const time=row=>row[field]??row.duration_ns,rows=[...items].sort((a,b)=>(Number(time(b))||0)-(Number(time(a))||0));return `<article class="result-case"><div class="result-head"><h3>${esc(title)}</h3><span class="muted">${items.length} 条 · 耗时从长到短</span></div><div class="result-body"><p class="result-method">${esc(note)}</p><div class="table-wrap"><table><thead><tr><th>工具 / 调用 ID</th><th>耗时（秒）</th><th>退出码 / 状态</th><th>关联信息</th></tr></thead><tbody>${rows.map(row=>`<tr><td>${esc(row.tool_name||row.name||'沙箱命令')}<span class="subline"><code>${esc(row.tool_call_id||row.id||row.process_id||'—')}</code></span></td><td>${time(row)==null?'—':num(Number(time(row))/1e9,6)}</td><td>${row.exit_code!=null?esc(row.exit_code):row.exit_codes?.length?esc(row.exit_codes.join(', ')):esc(string(row.status))}</td><td>${esc(string(row.association_status||row.invocation_id||row.clock_domain))}</td></tr>`).join('')}</tbody></table></div></div></article>`;}).join('');}
  function profilingHTML(job){
    if(job.kind!=='ppt_replay')return '';
    const report=resultOf(job),p=report.profiling||job.result?.profiling||job.profiling||job.parameters?.profiling;
    if(!p||typeof p!=='object')return '<section class="result-case"><div class="result-head"><h3>Profiling 采集</h3><span class="badge neutral">未记录</span></div><div class="result-body"><p class="muted">本次任务未提供 Profiling 配置或采集结果，无法据此判断是否启用。</p></div></section>';
    const labels={disabled:'未开启',pending:'等待采集',running:'采集中',collecting:'采集中',archiving:'正在归档',archived:'已归档',partial:'部分采集',no_artifacts:'未生成产物',archive_failed:'归档失败',not_observed:'未观测到',failed:'采集失败',error:'采集失败',completed:'采集完成',collected:'已采集',blocked:'受平台能力限制',unsupported:'不支持',unavailable:'不可用',skipped:'未采集',enabled:'已开启',unknown:'未报告'},status=p.enabled===false?'disabled':p.status||(done(job)?'unknown':'pending'),label=labels[status]||status,style=status==='archived'||status==='completed'||status==='collected'?'success':['partial','no_artifacts','archive_failed','failed','error','blocked','unsupported','unavailable'].includes(status)?'warning':'neutral';
    const tools=Array.isArray(p.tools)?p.tools.filter(name=>typeof name==='string').map(name=>{const result=p.tool_statuses?.[name];return typeof result==='string'?{name,status:result}:{...result,name};}):[];
    let html=`<section class="result-case" data-case-id="profiling"><div class="result-head"><h3>Profiling 采集</h3><span class="badge ${style}">${esc(label)}</span></div><div class="result-body">`;
    if(p.enabled===false)return html+'<p class="muted">本次任务未开启 Profiling；普通 Trace 与资源监控按各自配置执行。</p></div></section>';
    if(tools.length)html+=`<div class="table-wrap"><table><thead><tr><th>采集工具</th><th>状态</th><th>说明</th></tr></thead><tbody>${tools.map(tool=>{const toolStatus=tool.enabled===false?'disabled':tool.status||'unknown';return `<tr><td>${esc(tool.name||tool.tool||'未知工具')}</td><td>${esc(labels[toolStatus]||toolStatus)}</td><td>${esc(tool.error||tool.reason||tool.message||'—')}</td></tr>`;}).join('')}</tbody></table></div>`;
    const link=typeof p.download_url==='string'&&p.download_url.trim()?safeLink(p.download_url):null;
    if(link)html+=`<div class="artifacts"><a class="button primary" href="${esc(link)}" download>下载 Profiling 产物 ↓</a>${Number.isFinite(Number(p.bytes))&&Number(p.bytes)>=0&&p.bytes!=null?`<span class="muted">${num(Number(p.bytes)/1048576,2)} MiB</span>`:''}</div>`;
    else if(p.download_url)html+='<p class="case-warning">下载地址不属于当前控制台，未显示链接。</p>';
    else html+=`<p class="muted">${done(job)?'当前没有可下载的 Profiling 产物；请查看上方实际状态。':'任务结束并完成归档后，会在此显示下载入口。'}</p>`;
    if(p.sha256)html+=`<details class="result-raw"><summary>文件校验值 SHA-256</summary><pre>${esc(p.sha256)}</pre></details>`;
    if(p.error)html+=`<p class="case-warning">${esc(string(p.error))}</p>`;
    return html+'</div></section>';
  }
  function cleanupLabel(cleanup){if(cleanup==null)return '等待服务端记录';if(typeof cleanup!=='object')return string(cleanup);if(cleanup.retained)return cleanup.quarantined?'沙箱已保留；执行状态待核查，暂停复用':`沙箱已保留${cleanup.execution_stopped===true?'；当前命令已结束':''}`;return cleanup.confirmed===true||cleanup.absence_confirmed===true?'已确认删除临时沙箱':string(cleanup.status||cleanup);}
  function reconciliationOf(job){return job.reconciliation||job.cleanup_reconciliation||state.cleanupResults.get(job.id)||resultOf(job).cleanup_reconciliation;}
  function cleanupReconciliationHTML(job){
    if(!['ppt_replay','custom','custom_replay'].includes(job.kind))return '';
    const rec=reconciliationOf(job),pending=state.cleanupPending.has(job.id),failure=state.cleanupErrors.get(job.id),needsReview=['needs_attention','cleanup_required'].includes(job.status);
    if(!needsReview&&!rec&&!pending&&!failure)return '';
    const resolved=rec?.status==='resolved';
    let html=`<section class="result-case"><div class="result-head"><h3>清理复核</h3><span class="badge ${resolved?'success':'warning'}">${pending?'复核中':resolved?'后续已复核通过':rec?.status==='blocked'?'仍需处理':'等待复核'}</span></div><div class="result-body"><p>核查旧任务的执行进程、租约和临时资源；确认资源已释放后才解除 Harness 阻塞。不会删除常驻沙箱，也不会启动新任务。仍有资源或状态无法确认时，保持阻断。</p>`;
    if(rec)html+=`<p role="status">${esc(rec.message||rec.reason||(resolved?'已确认可解除该任务造成的阻塞。':'未能确认资源已全部释放，仍保持保护。'))}${rec.checked_at?` · ${date(rec.checked_at)}`:''}</p>`;
    if(resolved)html+='<p class="result-method">原始运行结果和清理失败记录保留；本次复核通过不代表原任务重新执行或改变性能结果。</p>';
    if(failure&&!resolved)html+=`<p class="case-warning" role="alert">${esc(failure)}</p>`;
    if(pending)html+='<p role="status">正在核查，请勿重复点击。最多等待 120 秒；浏览器超时不会取消后台复核。</p>';
    if(!resolved&&state.data?.features?.cleanup_reconciliation)html+=`<button class="button secondary" type="button" data-reconcile-cleanup="${esc(job.id)}" ${pending||!state.online||!state.locked?'disabled':''}>${pending?'正在复核…':'复核清理 / 解除阻塞'}</button>`;
    else if(!resolved)html+='<p class="case-warning">当前后端尚未提供页面复核入口。</p>';
    if(rec?.checks)html+=`<details><summary>复核检查依据</summary><pre class="result-params">${esc(JSON.stringify(rec.checks,null,2))}</pre></details>`;
    return html+'</div></section>';
  }
  async function reconcileCleanup(id,button){
    if(!id||state.cleanupPending.has(id)||!state.online||!state.locked||!state.data?.features?.cleanup_reconciliation)return;
    state.cleanupPending.add(id);state.cleanupErrors.delete(id);if(button)button.disabled=true;
    updateButtons();if(state.detail?.id===id)renderDetail(state.detail);
    try{
      const response=await api(`/jobs/${encodeURIComponent(id)}/reconcile-cleanup`,{method:'POST',data:{},timeout:120000});
      const rec=response.reconciliation||response.job?.reconciliation;
      if(!rec||!['resolved','blocked'].includes(rec.status))throw new Error('复核响应缺少明确的结果；请刷新任务详情核对后重试。');
      state.cleanupResults.set(id,rec);
      if(response.job){state.jobs=state.jobs.map(job=>job.id===id?response.job:job);if(state.detailId===id)state.detail=response.job;}
      toast(rec.status==='resolved'?'清理复核通过；正在刷新可执行状态。':`仍未解除阻塞：${rec.message||rec.reason||'请查看复核检查依据。'}`);
    }catch(e){
      const text=e.status?`复核未通过：${e.message} 请核对任务状态后重试。`:`复核结果尚未确认：${e.message} 后台可能仍在核查；请刷新详情，再重试“复核清理”。重复复核不会启动任务或重复删除资源。`;
      state.cleanupErrors.set(id,text);
    }finally{
      state.cleanupPending.delete(id);
      if(state.detail?.id===id)renderDetail(state.detail);
      await refreshState();await refreshSandboxes({manual:true});await refreshDetail();updateButtons();
    }
  }
  function renderDetail(job){if(job.id!==state.detailId||!$('job-dialog').open)return;const r=resultOf(job),templateEvidence=jobTemplateEvidence(job),p=job.progress||{},cases=Array.isArray(r.cases)?r.cases:[];if($('job-title').textContent!==jobName(job))$('job-title').textContent=jobName(job);$('download-report').href=`/api/jobs/${encodeURIComponent(job.id)}/report`;$('download-report').hidden=false;$('cancel-job').hidden=done(job);$('cancel-job').disabled=state.submitting;const cleanup=job.cleanup||r.cleanup;let html=`<dl class="detail-summary">${[['运行 ID',job.id],['架构',arch(job.architecture)],['状态',statuses[job.status]?.[0]||job.status],['开始时间',date(job.started_at||job.created_at)],['任务总耗时',seconds(job.duration_seconds??job.elapsed_seconds)],['沙箱 ID',job.sandbox_id||r.sandbox_id],['模板版本依据',templateEvidence.evidence==='actual'?'实际实例记录':templateEvidence.evidence==='requested'?'请求版本，尚未核验':'尚无模板版本记录'],['模板名称',templateEvidence.template_name],[templateEvidence.evidence==='requested'?'请求模板 ID（尚未核验）':'模板 ID',templateEvidence.template_id],[templateEvidence.evidence==='requested'?'请求 Build ID（尚未核验）':'Build ID',templateEvidence.build_id],['环境',typeof job.environment==='string'?job.environment:'灰度'],['清理状态',cleanupLabel(cleanup)],['沙箱方式',job.sandbox_mode==='reused'||r.sandbox_mode==='reused'?'复用已有实例 · 结束后保留':'临时实例'],['缓存状态',job.cache_state==='reused_uncontrolled'||r.cache_state==='reused_uncontrolled'?'复用状态；未清空系统缓存':'未验证冷缓存'],['进度',p.message||job.phase]].map(([k,v])=>`<div><dt>${esc(k)}</dt><dd>${esc(string(v))}</dd></div>`).join('')}</dl>`;html+=cleanupReconciliationHTML(job);html+=profilingHTML(job);html+=templatePreflightHTML(job);const observedEnvironment=environmentSnapshot(job);if(observedEnvironment&&typeof observedEnvironment==='object')html+=`<details class="result-raw"><summary>沙箱实际环境 / 内核参数读回</summary><p class="result-method">这是本轮采集的环境证据；未采集到的参数不能视为已确认生效。</p><pre>${esc(JSON.stringify(observedEnvironment,null,2))}</pre></details>`;if(job.duration_scope)html+=`<p class="result-method"><strong>总耗时口径：</strong>${esc(job.duration_scope)}。单项测试与命令耗时单独统计。</p>`;if(r.reason)html+=`<div class="alert warning">${esc(string(r.reason))}</div>`;for(const note of [...(Array.isArray(r.notes)?r.notes:[]),...(Array.isArray(r.warnings)?r.warnings:[])])html+=`<p class="case-warning">${esc(string(note))}</p>`;if(job.error)html+=`<div class="alert error">${esc(string(job.error))}</div>`;if(!done(job))html+=progressHTML(job);html+=`<details ${cases.length?'':'open'}><summary class="muted">运行参数</summary><pre class="result-params">${esc(JSON.stringify(job.parameters||r.parameters||{},null,2))}</pre></details>`;const artifacts=job.artifacts||r.artifacts||[];if(artifacts.length)html+=`<div class="artifacts">${artifacts.map(a=>{const link=safeLink(a.url||a.href);return link?`<a class="button secondary small" href="${esc(link)}" download>${esc(a.name||a.filename||'产物下载')} ↓</a>`:'';}).join('')}</div>`;if((job.replay_available===true||job.replay?.available===true||r.replay_available===true)&&capability('custom_replay').available)html+=`<button class="button secondary" type="button" data-replay-job="${esc(job.id)}" ${!harnessTargetEligible()?'disabled title="请先在 Harness 任务页选择可用实例"':''}>用当前 ${esc(arch(state.arch))} 架构${state.harnessSandboxMode==='existing'?'与所选沙箱':''}回放本任务</button>`;html+=cases.map(caseHTML).join('');html+=performanceHTML(r);if(!cases.length&&Object.keys(r).length)html+=`<details open class="result-raw"><summary>任务性能结果</summary><pre>${esc(JSON.stringify(r,null,2))}</pre></details>`;if(jobLog(job))html+=`<details ${done(job)?'':'open'}><summary class="muted">执行日志</summary><pre class="job-log">${esc(jobLog(job))}</pre></details>`;if(!cases.length&&done(job)&&!Object.keys(r).length)html+='<div class="empty">当前运行未生成测试结果。请查看日志了解原因。</div>';const rendered=applyRegion('job-detail',html,job.id);if($('copy-result'))$('copy-result').hidden=false;detailSync(rendered==='deferred'?'正在选择文本，显示更新已暂缓；取消选择后自动同步。':null);}
  async function openJob(id){state.detailId=id;state.detail=null;resultRegions.delete('job-detail');draggingRegions.delete('job-detail');if($('copy-result'))$('copy-result').hidden=true;$('job-title').textContent='正在读取运行…';$('job-detail').innerHTML='<div class="empty">正在加载结果和证据…</div>';if(!$('job-dialog').open)$('job-dialog').showModal();await refreshDetail();}
  async function refreshDetail(){if(!state.detailId||state.detailLoading||state.cleanupPending.has(state.detailId)||!$('job-dialog').open)return;const id=state.detailId;state.detailLoading=true;try{const response=await api(`/jobs/${encodeURIComponent(id)}`);if(state.detailId!==id||state.cleanupPending.has(id))return;state.detail=response.job||response;renderDetail(state.detail);}catch(e){if(state.detailId===id)$('detail-sync').textContent=`同步失败：${e.message}`;}finally{state.detailLoading=false;}}
  async function compareJobs(){const ids=[...state.compare];if(ids.length<2||ids.length>6)return;$('comparison-panel').hidden=false;$('comparison-content').innerHTML='<div class="empty">正在读取各轮结果…</div>';try{const jobs=await Promise.all(ids.map(async id=>{const r=await api(`/jobs/${encodeURIComponent(id)}`);return r.job||r;})),rows=new Map();for(const j of jobs)for(const c of resultOf(j).cases||[])for(const m of c.metrics||[]){const key=`${c.id}\u0000${m.label||m.name}\u0000${m.unit||''}`;if(!rows.has(key))rows.set(key,{name:c.name||c.id,label:m.label||m.name,unit:m.unit,values:{}});rows.get(key).values[j.id]=m.value;}$('comparison-content').innerHTML=`<table class="comparison-table"><thead><tr><th>测试 / 指标</th>${jobs.map(j=>`<th>${esc(arch(j.architecture))} · ${esc(jobName(j))}<code>${esc(j.id)}</code>${badge(j.status)}</th>`).join('')}</tr></thead><tbody><tr><td>沙箱模板 / Build</td>${jobs.map(j=>`<td>${jobTemplateIdentityHTML(j)}</td>`).join('')}</tr><tr><td>实际环境 / 内核参数<small>以本轮读回为准；缺失表示未采集</small></td>${jobs.map(j=>`<td><details><summary>查看环境证据</summary><pre class="comparison-environment">${esc(JSON.stringify(environmentSnapshot(j)||'未采集',null,2))}</pre></details></td>`).join('')}</tr><tr><td>运行参数</td>${jobs.map(j=>`<td><code>${esc(JSON.stringify(j.parameters||resultOf(j).parameters||{}))}</code></td>`).join('')}</tr><tr><td>总耗时<small>秒；包含的阶段以任务类型为准</small></td>${jobs.map(j=>`<td>${num(j.duration_seconds??j.elapsed_seconds,3)}</td>`).join('')}</tr>${[...rows.values()].map(r=>`<tr><td>${esc(r.name)}<small>${esc(r.label)} · ${esc(r.unit||'')}</small></td>${jobs.map(j=>`<td>${typeof r.values[j.id]==='number'?num(r.values[j.id],3):esc(string(r.values[j.id]))}</td>`).join('')}</tr>`).join('')}</tbody></table>${rows.size?'':'<p class="muted">所选任务没有基础性能指标。请打开详情查看原始任务报告。</p>'}`;$('comparison-panel').scrollIntoView({behavior:'smooth',block:'start'});}catch(e){$('comparison-content').innerHTML=`<div class="empty">比较失败：${esc(e.message)}</div>`;}}
  function updateTerminal(){const live=Boolean(terminal.id)&&!terminal.closed;for(const id of ['terminal-command','terminal-send','terminal-interrupt','terminal-close'])$(id).disabled=!live||terminal.connecting;$('terminal-sandbox').textContent=terminal.sandbox||'未连接';document.querySelector('.terminal-dot').classList.toggle('connected',live);$('terminal-state').textContent=terminal.connecting?'正在连接…':live?'持久 Shell 已连接':terminal.id?'Shell 已结束':'未连接';}
  function cleanOutput(chunk){return String(chunk||'').replace(/\x1b\][^\x07]*(?:\x07|\x1b\\)/g,'').replace(/\x1b\[[0-?]*[ -/]*[@-~]/g,'').replace(/\x1b[=>]/g,'').replace(/\r\n/g,'\n').replace(/\r/g,'\n').replace(/[^\x09\x0a\x20-\x7e\u0080-\uffff]/g,'');}
  function appendTerminal(text){const el=$('terminal-output'),bottom=el.scrollHeight-el.scrollTop-el.clientHeight<60;terminal.output=(terminal.output+cleanOutput(text)).slice(-500000);el.textContent=terminal.output;if(bottom)el.scrollTop=el.scrollHeight;}
  async function closeTerminal(){if(!terminal.id||terminal.closing)return;terminal.closing=true;const id=terminal.id;try{await api(`/terminals/${encodeURIComponent(id)}`,{method:'DELETE',data:{}});terminal.generation++;terminal.closed=true;terminal.id=null;appendTerminal('\n[终端连接已关闭；沙箱本身继续运行]\n');updateTerminal();}catch(e){error(`断开终端失败：${e.message}`);}finally{terminal.closing=false;}}
  async function connectTerminal(sandboxId){if(terminal.connecting||!allowed())return;if(terminal.id&&!terminal.closed){if(terminal.sandbox===sandboxId){$('terminal-command').focus();return;}await closeTerminal();if(terminal.id)return;}terminal.connecting=true;updateTerminal();try{const response=await api('/terminals',{method:'POST',data:{sandbox_id:sandboxId},timeout:45000}),t=response.terminal||response;if(!t.id)throw new Error('服务端未返回终端会话 ID。');terminal.generation++;terminal.id=t.id;terminal.sandbox=sandboxId;terminal.cursor=0;terminal.closed=false;terminal.failed=0;terminal.output='';$('terminal-output').textContent='';appendTerminal(`[连接灰度沙箱 ${sandboxId}]\n`);await pollTerminal();$('terminal-command').focus();$('terminal-output').scrollIntoView({behavior:'smooth',block:'nearest'});}catch(e){error(`连接终端失败：${e.message}`);}finally{terminal.connecting=false;updateTerminal();}}
  async function pollTerminal(){if(!terminal.id||terminal.closed||terminal.polling)return;const id=terminal.id,generation=terminal.generation;terminal.polling=true;try{const data=await api(`/terminals/${encodeURIComponent(id)}?cursor=${encodeURIComponent(terminal.cursor)}`,{timeout:20000});if(id!==terminal.id||generation!==terminal.generation)return;appendTerminal(data.output||'');if(data.cursor!=null)terminal.cursor=data.cursor;terminal.failed=0;if(data.closed){terminal.closed=true;appendTerminal(`\n[Shell 已结束${data.exit_code==null?'':`，退出码 ${data.exit_code}`}；沙箱是否仍运行请查看实例列表]\n`);updateTerminal();}}catch(e){if(generation===terminal.generation){terminal.failed++;$('terminal-state').textContent=`输出同步暂时失败：${e.message}`;if(terminal.failed===1)appendTerminal(`\n[输出连接暂时中断，自动尝试恢复；不会重发命令]\n`);}}finally{terminal.polling=false;}}
  async function sendInput(data){if(!terminal.id||terminal.closed||!state.online||!state.locked)return;try{await api(`/terminals/${encodeURIComponent(terminal.id)}/input`,{method:'POST',data:{data}});await pollTerminal();}catch(e){error(`命令发送状态不明：${e.message} 请查看终端输出，避免重复执行。`);}}
  async function onDocumentClick(e){const target=e.target.closest('button');if(!target)return;if(target.dataset.reconcileCleanup){await reconcileCleanup(target.dataset.reconcileCleanup,target);return;}if(target.dataset.useHarness){const box=state.sandboxes.find(s=>s.id===target.dataset.useHarness),reason=sandboxEligibility(box,'harness');if(reason){error(reason);return;}state.harnessSandboxMode='existing';state.harnessSandboxId=box.id;renderHarnessTarget();updateButtons();location.hash='tasks';toast('已选定任务沙箱；选择任务后启动。');return;}if(target.dataset.useSandbox){const box=state.sandboxes.find(s=>s.id===target.dataset.useSandbox);if(sandboxEligibility(box)){error(sandboxEligibility(box));return;}state.sandboxMode='existing';state.benchmarkSandboxId=box.id;renderSandboxTarget();updateButtons();location.hash='benchmarks';$('benchmark-sandbox').focus();toast('已选定此沙箱；选择用例后点击启动。');return;}if(target.dataset.residencyEnable){await setResidency(target.dataset.residencyEnable);return;}if(target.dataset.residencyStop){await setResidency(target.dataset.residencyStop,true);return;}if(target.dataset.operationRefresh){await pollSandboxOperation();return;}if(target.dataset.job){location.hash=`job=${encodeURIComponent(target.dataset.job)}`;if(state.detailId===target.dataset.job&&!$('job-dialog').open)openJob(target.dataset.job);}if(target.dataset.connect)await connectTerminal(target.dataset.connect);if(target.dataset.deleteSandbox){if(!allowed())return;const id=target.dataset.deleteSandbox;if(!confirm(`删除灰度沙箱 ${id}？沙箱内未下载的文件将丢失。`))return;target.disabled=true;try{await api(`/sandboxes/${encodeURIComponent(id)}`,{method:'DELETE',data:{}});toast('已请求删除沙箱。');await refreshSandboxes();}catch(err){error(err.message);}finally{target.disabled=false;}}if(target.dataset.templateIndex!==undefined){const t=state.data?.prompt_templates?.[Number(target.dataset.templateIndex)];if(t){$('task-name').value=t.task_name||t.name||'';$('task-prompt').value=t.prompt||'';$('task-prompt').dispatchEvent(new Event('input'));toast('提示词已填入，可继续编辑；尚未启动任务。');}}if(target.dataset.replayJob)await submitJob({kind:'custom_replay',source_job_id:target.dataset.replayJob,architecture:state.arch,...harnessTargetPayload()});}
  document.addEventListener('click',onDocumentClick);
  document.addEventListener('change',e=>{if(e.target.dataset.residencyHours){state.residencyHours.set(e.target.dataset.residencyHours,Number(e.target.value));}if(e.target.dataset.case){e.target.checked?state.selected.add(e.target.dataset.case):state.selected.delete(e.target.dataset.case);updateButtons();}if(e.target.dataset.compare){e.target.checked?state.compare.add(e.target.dataset.compare):state.compare.delete(e.target.dataset.compare);updateButtons();}});
  $('architecture').addEventListener('change',()=>{state.arch=$('architecture').value;renderSandboxTemplates();renderSandboxTarget();renderSandboxes();updateButtons();if(state.detail)renderDetail(state.detail);});
  $('refresh').addEventListener('click',async()=>{await refreshState();await refreshSandboxes({manual:true});await refreshDetail();});
  $('refresh-sandboxes').addEventListener('click',()=>refreshSandboxes({manual:true}));
  $('refresh-sandbox-templates').addEventListener('click',()=>refreshSandboxTemplates(true));
  $('refresh-benchmark-templates').addEventListener('click',()=>refreshSandboxTemplates(true));
  $('benchmark-template').addEventListener('change',()=>{benchmarkTemplates.selected=$('benchmark-template').value;renderSandboxTarget();updateButtons();});
  $('benchmark-template').addEventListener('blur',()=>{if(benchmarkTemplates.pendingRender)renderBenchmarkTemplates();});
  $('sandbox-template').addEventListener('change',()=>{sandboxTemplates.selected=$('sandbox-template').value;renderSandboxTemplates();updateButtons();});
  $('sandbox-template').addEventListener('blur',()=>{if(sandboxTemplates.pendingRender)renderSandboxTemplates();});
  $('sandbox-profile').addEventListener('change',()=>{renderSandboxTemplates();updateButtons();});
  $('select-all').addEventListener('click',()=>{for(const c of state.data?.catalog||[])state.selected.add(c.id);for(const input of document.querySelectorAll('[data-case]'))input.checked=true;updateButtons();});
  $('select-none').addEventListener('click',()=>{state.selected.clear();for(const input of document.querySelectorAll('[data-case]'))input.checked=false;updateButtons();});
  $('benchmark-form').addEventListener('submit',e=>{e.preventDefault();if($('start-benchmark').disabled)return;submitJob({kind:'resources',architecture:state.arch,cases:[...state.selected],parameters:benchmarkParameters(),...benchmarkTargetPayload()});});
  $('harness-sandbox-mode').addEventListener('change',()=>{state.harnessSandboxMode=$('harness-sandbox-mode').value;renderHarnessTarget();updateButtons();if(state.harnessSandboxMode==='existing')refreshSandboxes();});
  $('harness-sandbox').addEventListener('change',()=>{state.harnessSandboxId=$('harness-sandbox').value;renderHarnessTarget();updateButtons();});
  $('sandbox-mode').addEventListener('change',()=>{state.sandboxMode=$('sandbox-mode').value;renderSandboxTarget();updateButtons();if(state.sandboxMode==='existing')refreshSandboxes();});
  $('benchmark-sandbox').addEventListener('change',()=>{state.benchmarkSandboxId=$('benchmark-sandbox').value;renderSandboxTarget();updateButtons();});
  for(const id of ['size-mib','queue-depth','duration-seconds','stream-array-mib','file-count'])$(id).addEventListener('change',renderCatalog);
  $('sandbox-keepalive').addEventListener('change',()=>{if(Number($('sandbox-keepalive').value)>0)$('sandbox-ttl').value='3600';updateButtons();});
  $('sandbox-form').addEventListener('submit',e=>{e.preventDefault();createSandbox();});
  $('terminal-form').addEventListener('submit',async e=>{e.preventDefault();const command=$('terminal-command').value;if(!command.trim()||!terminal.id||terminal.closed)return;terminal.history.push(command);terminal.historyIndex=terminal.history.length;$('terminal-command').value='';await sendInput(command+'\n');});
  $('terminal-command').addEventListener('keydown',e=>{if(e.ctrlKey&&e.key.toLowerCase()==='c'){e.preventDefault();sendInput('\u0003');}else if(e.key==='ArrowUp'){e.preventDefault();terminal.historyIndex=Math.max(0,terminal.historyIndex-1);e.target.value=terminal.history[terminal.historyIndex]||'';}else if(e.key==='ArrowDown'){e.preventDefault();terminal.historyIndex=Math.min(terminal.history.length,terminal.historyIndex+1);e.target.value=terminal.history[terminal.historyIndex]||'';}});
  $('terminal-interrupt').addEventListener('click',()=>sendInput('\u0003'));
  $('terminal-clear').addEventListener('click',()=>{terminal.output='';$('terminal-output').textContent='';});
  $('terminal-close').addEventListener('click',closeTerminal);
  $('profiling-enabled').addEventListener('change',renderProfilingControls);
  $('start-replay').addEventListener('click',()=>submitJob({kind:'ppt_replay',architecture:state.arch,...harnessTargetPayload()}));
  // A real-model run needs an explicit user acknowledgement, unlike Tape replay.
  const ack=document.createElement('label');ack.className='custom-ack';ack.innerHTML='<input type="checkbox" id="custom-ack"> <span>确认调用真实模型并创建灰度沙箱，接受本次模型与云资源消耗。</span>';$('custom-note').after(ack);$('custom-ack').addEventListener('change',updateButtons);
  $('task-prompt').addEventListener('input',()=>{$('prompt-count').textContent=`${$('task-prompt').value.length.toLocaleString()} 字`;updateButtons();});
  $('custom-form').addEventListener('submit',e=>{e.preventDefault();if($('start-custom').disabled)return;submitJob({kind:'custom',architecture:state.arch,prompt:$('task-prompt').value.trim(),task_name:$('task-name').value.trim(),acknowledge_real_model:true,...harnessTargetPayload()});});
  $('job-search').addEventListener('input',renderJobs);
  $('compare-jobs').addEventListener('click',compareJobs);
  $('close-comparison').addEventListener('click',()=>$('comparison-panel').hidden=true);
  $('close-job').addEventListener('click',()=>{$('job-dialog').close();state.detailId=null;location.hash='history';});
  $('job-dialog').addEventListener('cancel',()=>{state.detailId=null;location.hash='history';});
  $('copy-result')?.addEventListener('click',copyDisplayedResult);
  $('cancel-job').addEventListener('click',async()=>{if(!state.detailId||!confirm(state.detail?.sandbox_mode==='reused'?'取消当前运行？后台会等当前命令结束，再清理本轮临时文件；不会删除复用沙箱。执行状态不明时将禁止再次使用。':'取消当前运行？后台将停止测试并清理本次临时沙箱。'))return;const id=state.detailId;$('cancel-job').disabled=true;try{await api(`/jobs/${encodeURIComponent(id)}/cancel`,{method:'POST',data:{}});toast('已请求取消，请关注清理状态。');await refreshState();await refreshDetail();}catch(e){error(e.message);}finally{$('cancel-job').disabled=false;}});
  window.addEventListener('hashchange',selectView);
  restoreSandboxCreation();selectView();refreshState();refreshSandboxes();refreshSandboxTemplates();
  setInterval(()=>{refreshState();refreshDetail();if(sandboxTemplates.refreshing)refreshSandboxTemplates();},3000);
  setInterval(()=>{if(state.view==='sandboxes'||state.sandboxMode==='existing'||state.harnessSandboxMode==='existing')refreshSandboxes();},10000);
  setInterval(()=>{if(sandboxCreation.pending||sandboxCreation.uncertain||sandboxCreation.retryAllowed)renderSandboxCreation();},1000);
  setInterval(()=>{if(sandboxCreation.pending||sandboxCreation.uncertain)pollSandboxOperation();},2500);
  setInterval(pollTerminal,700);
})();
