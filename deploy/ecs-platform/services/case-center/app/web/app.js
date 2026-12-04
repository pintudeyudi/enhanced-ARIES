(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const DEFAULT_ENV = 'huawei-gray-x86';
  const ENV_NAMES = {'huawei-gray-x86':'华为云贵阳一灰度 x86','huawei-gray-arm':'华为云贵阳一灰度 ARM','huawei-shanghai':'华为云上海一生产',tencent:'腾讯云',volc:'火山引擎'};
  const PREFERRED_TEMPLATES = {
    'huawei-gray-x86':{'28cd8ab3-cee6-4474-8159-195c5a8dbd41':{reason:'默认 Harness 模板配置',build_id:'acd3d5e1-ac7f-4ba8-bc60-cfc36bb97235'},'33180b65-cf9b-4b68-b2d9-9f4fa8f57df5':{reason:'历史回放基线配置',build_id:'d67db6da-e6bd-422b-a961-a5a247d5d4f5'}},
    'huawei-gray-arm':{'0de07dc8-04db-4228-bd1d-7f295de4da79':{reason:'贵阳 ARM 历史回放配置',build_id:'1da8b24e-0937-4e7f-90d9-99d07ffa5d00'}},
    tencent:{'sdt-796b8q8z':{reason:'腾讯历史回放配置'}}
  };
  const MODE_NAMES = {record:'录制',replay:'Tape 回放',script:'剧本执行'};
  const STATUS_NAMES = {queued:'排队中',preparing:'准备环境',creating:'创建沙箱',validating:'校验环境',running:'运行中',recording:'录制中',replaying:'回放中',grading:'评分中',cleaning:'清理中',completed:'已完成',finished:'已结束',succeeded:'已完成',success:'已完成',passed:'通过',failed:'失败',error:'失败',partial:'部分通过',needs_attention:'需要检查',cancelled:'已取消',pending:'等待中',incomplete:'计时不完整',unknown:'状态未知',spawn_failed:'启动失败'};
  const ACTIVE = new Set(['queued','preparing','creating','validating','running','recording','replaying','grading','cleaning','pending']);
  const state = {catalog:null,cases:[],selected:null,templates:[],runs:new Map(),run:null,commandNodes:new Map(),toolNodes:new Map(),logRows:[],preflightKey:null,busy:false,templateLoading:false,templateSeq:0,templateEnvironment:null,templateRequests:new Map(),templatePromise:null,templateError:'',caseSeq:0,runSeq:0,polling:false};
  function el(tag, cls, content) { const node=document.createElement(tag); if(cls)node.className=cls; if(content!=null)node.textContent=String(content); return node; }
  function txt(node,value) { const next=String(value??''); if(node.textContent!==next)node.textContent=next; }
  function setText(id,value) { txt($(id),value); }
  function visible(id,show) { $(id).hidden=!show; }
  function string(value) { return typeof value==='string'?value:value==null?'':JSON.stringify(value); }
  function idOf(value) { return String(value?.id||value?.job_id||value?.run_id||''); }
  function statusText(value) { return STATUS_NAMES[value]||value||'状态待更新'; }
  function statusClass(value) { if(ACTIVE.has(value))return 'running'; if(['success','succeeded','completed','passed'].includes(value))return 'success'; if(['failed','error'].includes(value))return 'error'; return 'warning'; }
  function number(value) { const n=Number(value);return value!=null&&value!==''&&Number.isFinite(n)?n:null; }
  function seconds(value) { const n=number(value);return n===null?'—':`${n.toLocaleString('zh-CN',{maximumFractionDigits:3})} s`; }
  function duration(row) {return row.duration_seconds??row.elapsed_seconds??(row.duration_ms!=null?row.duration_ms/1000:row.duration_ns!=null?row.duration_ns/1e9:null);}
  function commandOutput(value) {return typeof value==='string'?value:typeof value?.text==='string'?value.text+(value.truncated?'\n[当前输出已截断，完整内容见运行产物]':''):'';}
  function date(value) { if(!value)return '';const d=new Date(value);return Number.isNaN(+d)?String(value):d.toLocaleString('zh-CN',{hour12:false}); }
  function safeURL(value) { if(typeof value!=='string'||!value.trim()||/[\u0000-\u001f]/.test(value))return null;try{const u=new URL(value,location.href);return ['http:','https:'].includes(u.protocol)?u.href:null;}catch{return null;} }
  function addLink(container,label,url) { const href=safeURL(url);if(!href)return false;const a=el('a','',label);a.href=href;a.target='_blank';a.rel='noopener noreferrer';container.append(a);return true; }
  function clear(node) { node.replaceChildren(); }
  function errorMessage(e) { return e.message||'请求失败'; }
  async function api(path,body) {
    const controller=new AbortController();const timeout=setTimeout(()=>controller.abort(),45000);
    try {
      const response=await fetch(`api/${path}`,{method:body===undefined?'GET':'POST',credentials:'same-origin',headers:{'X-Aries-Console':'1',Accept:'application/json',...(body===undefined?{}:{'Content-Type':'application/json'})},body:body===undefined?undefined:JSON.stringify(body),signal:controller.signal});
      const raw=await response.text();let data;try{data=raw?JSON.parse(raw):{};}catch{throw new Error(`服务返回非 JSON 响应（HTTP ${response.status}）`);}
      if(!response.ok) {const detail=data.reason||data.message||data.error||response.statusText;throw new Error(`HTTP ${response.status} · ${string(detail)}`);}return data;
    } catch(e) { if(e.name==='AbortError')throw new Error(path.startsWith('templates?')?'模板列表读取超时，请稍后刷新模板。':'本次请求超时，可查询运行记录或重新发起一次新运行。');throw e; } finally {clearTimeout(timeout);}
  }
  function normalizedCase(c) { return {...c,id:c.id||c.case_id,name:c.name||c.title||c.id,provider_id:c.provider_id||(c.provider==='同事提供'?'colleague':'ours'),recordings:Array.isArray(c.recordings)?c.recordings:[],tags:c.resource_tags||c.tags||c.resource_design?.tags||[]}; }
  function recorded(c) { return c.recordings.some(r=>Boolean(r.job_id||r.tape_path||r.tape_url||r.links?.tape_url)); }
  function recordingState(c) { return recorded(c)?'recorded':c.recordings.length||/待补|待核/.test(c.record_status||'')?'unresolved':'none'; }
  function recordingName(r,i) { return r.label||[r.id||r.job_id||r.alias||r.recording_id||`版本 ${i+1}`,r.created_at?date(r.created_at):'',r.business_summary||''].filter(Boolean).join(' · '); }
  function selectedRecording() { return state.selected?.recordings.find(r=>idOf(r)===$('recording').value)||null; }
  function mode() { return document.querySelector('input[name=mode]:checked')?.value||'replay'; }
  function template() { return state.templates.find(t=>String(t.id||t.template_id)===$('template').value)||null; }
  function params() {const t=template();return {case_id:state.selected?.id,mode:mode(),environment:$('environment').value,template_id:t?.id||t?.template_id||'',build_id:t?.build_id||'',recording_id:mode()!=='record'?$('recording').value:'',profiling:$('profiling').checked,...(mode()==='record'?{acknowledge_real_model:true}:{})};}
  function fingerprint() {return JSON.stringify(params());}
  function capability() {
    if(!state.selected)return {enabled:false,reason:'请先选择用例'};
    const key=mode(),c=state.selected;
    const envCaps=state.catalog?.capabilities?.[$('environment').value]||state.catalog?.capabilities?.environments?.[$('environment').value];
    const envCap=envCaps?.[key];
    if(envCap===false||envCap?.enabled===false||envCap?.available===false)return {enabled:false,reason:envCap?.reason||'所选环境暂不支持此执行方式'};
    const own=c.modes?.[key]||c.capabilities?.[key==='replay'?'tape_replay':key];
    if(own===false||own?.enabled===false||own?.available===false)return {enabled:false,reason:own?.reason||c.script?.reason||'此用例暂未提供该执行方式'};
    if(key==='script'&&!(own?.enabled||own?.available||c.script?.available))return {enabled:false,reason:c.script?.reason||'此用例尚未封存独立的固定工具剧本'};
    if(key==='record'&&own?.recipe_present===false)return {enabled:false,reason:own.reason||'录制前置配方待补齐'};
    if(key==='replay'&&!selectedRecording())return {enabled:false,reason:'请选择已有录制版本；尚未核实的录制地址补齐后可回放'};
    if(key==='replay' && envCap?.engine==='external_native_zero') {
      const source=selectedRecording(), t=template(), smoke=envCap.verified_smoke;
      const tested=Boolean(smoke?.file_sha256 && smoke.file_sha256===source.file_sha256 && smoke.template_id===t?.id && (smoke.build_id||'')===(t?.build_id||''));
      const offline=envCap.offline_source_sha256?.includes(source.file_sha256);
      const note=tested?'此 Tape 已在所选环境和模板完成一次实机回放。':offline?'此 Tape 已通过所选环境的原生离线校验。当前组合尚无实机验收回执。':'预检将核验此 Tape 的来源、完整性及所选环境。';
      return {enabled:true,reason:note+' 开始后会新建沙箱并执行工具，全程零模型调用。'};
    }
    return {enabled:true,reason:own?.reason||envCap?.reason||''};
  }
  function formReady() {return Boolean(state.selected&&template()&&$('environment').value&&capability().enabled&&!state.templateLoading);}
  function updateButtons() {const cap=capability();$('preflight').disabled=state.busy||!formReady();$('start').disabled=state.busy||!formReady()||state.preflightKey!==fingerprint();$('start').textContent=state.busy?'正在提交…':`开始${mode()==='record'?'录制':mode()==='replay'?'回放':'执行'}`;setText('mode-reason',cap.reason||(mode()==='record'?'使用真实模型完成任务，并保存新的工具调用记录。':mode()==='replay'?'使用所选 Tape 重放工具调用，不调用模型。':'按封存的固定工具序列执行。'));}
  function invalidate() {state.preflightKey=null;visible('preflight-result',false);visible('submit-error',false);setText('form-state','请先检查环境');updateButtons();}
  function renderList() {
    const q=$('search').value.trim().toLocaleLowerCase(),direction=$('direction-filter').value,source=$('source-filter').value,status=$('record-filter').value;
    const rows=state.cases.filter(c=>(!q||[c.id,c.name,c.description,c.direction,...c.tags,...(c.runtime_assets||[]).flatMap(a=>[a.label,a.template_name,a.image_digest,a.bindings?.['huawei-gray-x86']?.template_id])].join(' ').toLocaleLowerCase().includes(q))&&(!direction||c.direction===direction)&&(!source||c.provider_id===source)&&(!status||recordingState(c)===status));
    const body=$('case-rows');clear(body);
    for(const c of rows){const tr=el('tr',c.id===state.selected?.id?'selected':'');tr.dataset.caseId=c.id;const a=el('td'),b=el('td'),d=el('td');const button=el('button','case-button');button.type='button';button.setAttribute('aria-pressed',String(c.id===state.selected?.id));button.append(el('span','case-id',c.id),el('strong','',c.name));button.addEventListener('click',()=>selectCase(c.id));a.append(button);b.append(el('span','',c.direction),el('span','source-small',c.provider|| (c.provider_id==='ours'?'我们提供':'同事提供')));const rs=recordingState(c);d.append(el('span',`badge ${rs==='recorded'?'success':rs==='unresolved'?'warning':''}`,rs==='recorded'?'已有 Tape':rs==='unresolved'?'地址待补':'未录制'));const assets=c.runtime_assets||[];if(assets.length)d.append(el('span','asset-list-badge',`已构建镜像 ${assets.length} · 灰度 x86`));tr.append(a,b,d);body.append(tr);}
    setText('filter-count',`显示 ${rows.length} / ${state.cases.length} 个用例`);visible('case-empty',!rows.length);
  }
  function renderRuntimeAssets(reset=false) {
    const assets=state.selected?.runtime_assets||[],main=assets.filter(a=>a.role==='main'),selector=$('runtime-variant');
    visible('runtime-assets-section',Boolean(assets.length));clear($('runtime-asset-cards'));setText('runtime-copy-status','');
    if(reset){clear(selector);for(const a of main){const option=el('option','',a.variant==='local'?'SciFact 本地版':a.variant==='network'?'SciFact 联网版':a.label);option.value=a.id;selector.append(option);}if(main.length)selector.value=main[0].id;}
    visible('runtime-variant-field',main.length>1);
    for(const a of assets.filter(a=>a.role==='dependency'||main.length<=1||a.id===selector.value)){
      const g=a.bindings?.['huawei-gray-x86']||{},card=el('article','runtime-asset');card.append(el('h4','',a.label+(a.role==='dependency'?' · 配套依赖':'')));
      const status=el('div','asset-status');status.append(el('span',`badge ${g.status==='ready'?'success':'warning'}`,g.status==='ready'?'华为灰度 x86 · Ready 已核验':'华为灰度 x86 · 待核验'),el('span','badge warning','腾讯 · 待同步 / 未绑定'),el('span','badge','命令入口待补'));card.append(status);
      const meta=el('dl','metadata');for(const [label,value] of [['模板名',a.template_name],['模板 ID',g.template_id],['Build',g.build_id],['规格',`${g.cpu_count??'?'} CPU / ${g.memory_mb!=null?Number(g.memory_mb)/1024:'?'} GiB · ${a.architecture||''}`],['Image digest',a.image_digest],['来源',`${a.source_label||''} · ${a.source_document||''}`],['核验时间',date(g.verified_at)]]){meta.append(el('dt','',label),el('dd','',value||'—'));}card.append(meta);
      const imageDetails=el('details','asset-image'),imageSummary=el('summary','','完整镜像地址'),imageCode=el('code','',a.image);imageDetails.append(imageSummary,imageCode);card.append(imageDetails);
      const actions=el('div','asset-actions'),copy=el('button','button secondary','复制模板 ID');copy.type='button';copy.addEventListener('click',async()=>{try{await navigator.clipboard.writeText(g.template_id);setText('runtime-copy-status','已复制模板 ID');}catch{setText('runtime-copy-status','请选中上方模板 ID 复制');}});actions.append(copy);const copyImage=el('button','button secondary','复制镜像地址');copyImage.type='button';copyImage.addEventListener('click',async()=>{try{await navigator.clipboard.writeText(a.image);setText('runtime-copy-status','已复制完整镜像地址');}catch{setText('runtime-copy-status','请展开完整镜像地址并选中复制');}});actions.append(copyImage);
      const link=el('a','','打开沙箱管理');link.href='/#sandboxes';link.target='_top';actions.append(link);card.append(actions);$('runtime-asset-cards').append(card);
    }
    setText('runtime-asset-related',(state.selected?.related_cases||[]).map(r=>`${r.id} · ${r.label}`).join('；'));
  }
  function renderRecordings() {
    const select=$('recording');clear(select);state.selected.recordings.forEach((r,i)=>{const option=el('option','',recordingName(r,i));option.value=idOf(r);option.disabled=!idOf(r)||!(r.job_id||r.tape_path||r.tape_url||r.links?.tape_url);select.append(option);});
    const valid=[...select.options].find(o=>!o.disabled);if(valid)select.value=valid.value;else{const option=el('option','','暂无可用录制版本');option.value='';select.prepend(option);select.value='';}renderRecorded();
  }
  function renderRecorded() {
    const r=selectedRecording();const links=$('recorded-links');clear(links);clear($('evidence-links'));clear($('recorded-metadata'));setText('recorded-label',r?'当前所选版本':'');
    if(!r){setText('recorded-summary',state.selected.recordings.length?'已有录制别名，准确 Tape 地址待补充。':'此用例暂无录制资料。');visible('recorded-evidence',false);return;}
    const l=r.links||{};const urls=[['下载 Tape',r.tape_url||l.tape_url||l.tape],['下载剧本',r.script_url||l.script_url||l.script],['详细报告',r.report_url||l.report_url||l.report],['Profiling',r.profiling_url||l.profiling_url||l.profiling]];let count=0;urls.forEach(([label,url])=>{if(addLink(links,label,url))count++;});if(!count)links.append(el('span','unavailable','下载入口待服务端提供'));
    setText('recorded-summary',r.business_summary||r.summary||'已保存录制版本');
    for(const evidence of r.evidence||[])addLink($('evidence-links'),evidence.label||evidence.relative_path||'查看证据',evidence.url);
    for(const [label,value] of [['录制 ID',idOf(r)],['Native Run',r.native_run_id],['文件 SHA256',r.file_sha256],['Tape 内容 SHA',r.tape_sha256]])if(value)$('recorded-metadata').append(el('dt','',label),el('dd','',value));visible('recorded-evidence',true);
  }
  async function selectCase(id) {
    const c=state.cases.find(c=>c.id===id);if(!c)return;state.selected=c;state.caseSeq++;const sequence=state.caseSeq;visible('detail-placeholder',false);visible('detail-content',true);setText('detail-id',`${c.id} · ${c.direction}`);setText('detail-title',c.name);setText('detail-source',c.provider);setText('detail-description',c.description);clear($('detail-tags'));c.tags.forEach(tag=>$('detail-tags').append(el('span',`tag ${/重/.test(tag)?'heavy':''}`,tag)));clear($('requirements'));[...new Set([...(c.requirements||[]),...(c.readiness?.requirements||[])])].forEach(r=>$('requirements').append(el('li','',typeof r==='string'?r:r.name||r.label||string(r))));setText('recipe-note',c.resource_design?.conditions||'');renderRuntimeAssets(true);renderRecordings();
    const preferred=selectedRecording()?'replay':'record';document.querySelector(`input[name=mode][value=${preferred}]`).checked=true;modeChanged();renderList();state.run=null;state.runs.clear();resetRun();setText('runs-subtitle',`${c.id} · ${c.name}`);await loadRuns(sequence);
  }
  function modeChanged() {$('recording-field').hidden=mode()==='record'||(mode()==='script'&&!state.selected?.recordings.length);invalidate();}
  function renderEnvironments() {
    const options=state.catalog.environments;const rows=Array.isArray(options)?options:Object.entries(options||ENV_NAMES).map(([key,value])=>typeof value==='object'?{key,...value}:{key,label:value});clear($('environment'));
    for(const item of rows){const key=typeof item==='string'?item:item.key||item.id||item.value;const option=el('option','',typeof item==='string'?(ENV_NAMES[key]||key):item.label||item.name||ENV_NAMES[key]||key);option.value=key;$('environment').append(option);}
    // Every fresh view starts on Guiyang gray x86, including when a prior page used production.
    if([...$('environment').options].some(o=>o.value===DEFAULT_ENV))$('environment').value=DEFAULT_ENV;else $('environment').value=state.catalog.default_environment||'';
  }
  function preferredTemplate(t,environment=$('environment').value) {
    if(!t||t.available===false)return '';
    const choice=PREFERRED_TEMPLATES[environment]?.[String(t.id||t.template_id)];
    return choice&&(!choice.build_id||choice.build_id===t.build_id)?choice.reason:'';
  }
  function templateRank(t,environment) {
    const ids=Object.keys(PREFERRED_TEMPLATES[environment]||{});
    return preferredTemplate(t,environment)?ids.indexOf(String(t.id||t.template_id)):ids.length;
  }
  async function loadTemplates() {
    const environment=$('environment').value;
    if(state.templateLoading&&state.templateEnvironment===environment)return state.templatePromise;
    const changed=state.templateEnvironment!==environment,sequence=++state.templateSeq;
    state.templateEnvironment=environment;state.templateLoading=true;state.templateError='';
    if(changed){state.templates=[];clear($('template'));const option=el('option','','正在读取模板…');option.value='';$('template').append(option);}
    $('refresh-templates').disabled=true;setText('refresh-templates','正在刷新…');$('template').setAttribute('aria-busy','true');templateChanged();
    // Reuse an in-flight request even when the user switches away and back.
    let pending=state.templateRequests.get(environment);
    if(!pending){pending=api(`templates?environment=${encodeURIComponent(environment)}`).finally(()=>{if(state.templateRequests.get(environment)===pending)state.templateRequests.delete(environment);});state.templateRequests.set(environment,pending);}
    const current=()=>sequence===state.templateSeq&&$('environment').value===environment;
    const task=(async()=>{
      try{
        const data=await pending;if(!current())return;
        if(!Array.isArray(data.templates))throw new Error('模板列表响应格式异常');
        const previous=$('template').value;state.templates=[...data.templates].sort((a,b)=>templateRank(a,environment)-templateRank(b,environment));clear($('template'));
        const placeholder=el('option','',state.templates.length?'选择沙箱模板':'该环境暂无模板');placeholder.value='';$('template').append(placeholder);
        for(const t of state.templates){const cpu=t.cpu_count??t.cpu??'?',mem=t.memory_mb??t.memory_mib;const spec=mem!=null?`${Number(mem)/1024}G`:(t.memory||'?');const preferred=preferredTemplate(t,environment);const label=[preferred?'★ 优选':'',t.name||t.id||t.template_id,`${cpu}U / ${spec}`,t.image||t.image_ref||'',t.available===false?'不可用':''].filter(Boolean).join(' · ');const option=el('option','',label);option.value=String(t.id||t.template_id);option.disabled=t.available===false;option.title=[preferred,t.reason||label].filter(Boolean).join(' · ');if(preferred){option.style.backgroundColor='#e6f4ea';option.style.color='#166534';option.style.fontWeight='600';}$('template').append(option);}
        if(state.templates.some(t=>String(t.id||t.template_id)===previous&&t.available!==false))$('template').value=previous;
      }catch(e){
        if(current()){
          if(!state.templates.length){clear($('template'));const option=el('option','','模板读取失败，请刷新');option.value='';$('template').append(option);}
          state.templateError=`模板列表加载失败：${errorMessage(e)}${state.templates.length?'；已保留当前环境的模板列表和选择，可稍后刷新。':''}`;
        }
      }finally{
        if(current()){state.templateLoading=false;state.templatePromise=null;$('refresh-templates').disabled=false;setText('refresh-templates','刷新模板');$('template').setAttribute('aria-busy','false');templateChanged();}
      }
    })();
    state.templatePromise=task;return task;
  }
  function templateNotice(t) {
    const row=t||state.templates[0];if(!row)return '';
    const notice=typeof row.catalog_notice==='string'?row.catalog_notice:(row.catalog_loading?'模板目录正在后台刷新。':row.catalog_stale?'当前显示已缓存的模板目录。':'');
    const check=row.catalog_verified===false?'模板目录信息尚待核实，运行前以环境检查结果为准。':row.catalog_loading||row.catalog_stale?'目录缓存不表示环境检查已通过，运行前仍需检查环境。':'';
    return [notice,check].filter(Boolean).join(' ');
  }
  function templateChanged() {
    const t=template(),preferred=preferredTemplate(t),description=[t?[`模板 ${t.id||t.template_id}`,t.build_id?`Build ${t.build_id}`:'',t.architecture||'',t.image||t.image_ref||''].filter(Boolean).join(' · '):'',templateNotice(t),state.templateError].filter(Boolean).join(' — ');
    const target=$('template-description');clear(target);
    if(preferred){const badge=el('span','badge','★ 优选模板');badge.title=preferred;badge.style.cssText='display:inline-block;background:#e6f4ea;color:#166534;border:1px solid #a8d5b5;border-radius:6px;padding:1px 7px;margin-right:6px;font-weight:600';target.append(badge);}
    target.append(document.createTextNode(description));invalidate();
  }
  async function checkEnvironment() {
    if(!formReady()||state.busy)return;const key=fingerprint(),body=params();state.busy=true;updateButtons();setText('form-state','正在检查当前配置…');visible('submit-error',false);
    try{const result=await api('preflight',body);if(key!==fingerprint())return;clear($('preflight-checks'));const checkLabels={environment:'运行环境',template:'模板与 Build',frozen_inputs:'封存输入',mode_binding:'执行方式与来源',selected_template:'目标环境模板与 Build',native_full_tape_validation:'完整 Tape 的零模型原生校验'};for(const check of result.checks||[]){const passed=typeof check==='string'?result.ready:(check.passed??check.ready??check.ok??(check.status==='passed'));const label=typeof check==='string'?(checkLabels[check]||check):check.label||check.name||check.id||'检查项';$('preflight-checks').append(el('li',passed?'check-pass':'check-fail',`${passed?'✓':'·'} ${label}${check.reason||check.message?` · ${check.reason||check.message}`:''}`));}setText('preflight-title',result.ready?'环境检查通过':'环境准备未完成');setText('preflight-reason',[result.reason,result.scope].filter(Boolean).join(' · '));visible('preflight-result',true);state.preflightKey=result.ready?key:null;setText('form-state',result.ready?'检查通过，可以开始':'按检查结果补齐环境后，可重新检查');}
    catch(e){setText('submit-error',errorMessage(e));visible('submit-error',true);setText('form-state','检查未完成，可以重试');}finally{state.busy=false;updateButtons();}
  }
  async function startRun(event) {
    event.preventDefault();if(state.busy||!formReady()||state.preflightKey!==fingerprint())return;const requestId=crypto.randomUUID(),body={...params(),request_id:requestId},caseId=state.selected.id;state.busy=true;visible('submit-error',false);updateButtons();setText('form-state','正在创建运行记录…');
    try{const response=await api('runs',body),run=response.run;if(!run||!idOf(run))throw new Error('服务未返回运行 ID，请刷新运行记录确认。');state.preflightKey=null;if(state.selected?.id===caseId){state.runs.set(idOf(run),run);updateRunOptions(idOf(run));selectRun(idOf(run));setText('form-state',`已提交 ${idOf(run)}。可检查环境后发起下一次运行。`);}}
    catch(e){if(state.selected?.id===caseId){setText('submit-error',`${errorMessage(e)} · 本次请求 ${requestId}`);visible('submit-error',true);setText('form-state','本次请求结束，可再次提交一个新的运行。');}}
    finally{state.busy=false;updateButtons();}
  }
  function updateRunOptions(preferred) {
    const select=$('run-select'),selected=preferred||select.value;const entries=[...state.runs.values()].sort((a,b)=>String(b.created_at||'').localeCompare(String(a.created_at||'')));const nodes=new Map([...select.options].map(o=>[o.value,o]));
    if(!entries.length){if(select.options.length!==1||select.options[0].value!==''){clear(select);const o=el('option','','暂无运行记录');o.value='';select.append(o);}return;}
    for(const [i,run] of entries.entries()){const id=idOf(run);let node=nodes.get(id);if(!node){node=el('option');node.value=id;}txt(node,[date(run.created_at),MODE_NAMES[run.mode]||run.mode,statusText(run.status),id].filter(Boolean).join(' · '));if(select.options[i]!==node)select.insertBefore(node,select.options[i]||null);nodes.delete(id);}for(const node of nodes.values())node.remove();select.value=state.runs.has(selected)?selected:entries[0]&&idOf(entries[0]);
  }
  async function loadRuns(sequence=state.caseSeq) {
    if(!state.selected)return;const id=state.selected.id;try{const data=await api(`runs?case_id=${encodeURIComponent(id)}`);if(sequence!==state.caseSeq)return;for(const run of data.runs||[])state.runs.set(idOf(run),run);updateRunOptions();if(!state.run&&$('run-select').value)await selectRun($('run-select').value);else if(state.run&&state.runs.has(idOf(state.run)))renderRun({...state.run,...state.runs.get(idOf(state.run))});setText('run-poll-state',`更新于 ${new Date().toLocaleTimeString('zh-CN',{hour12:false})}`);}catch(e){if(sequence===state.caseSeq)setText('run-poll-state',errorMessage(e));}
  }
  function resetRun() {state.commandNodes.clear();state.toolNodes.clear();state.logRows=[];clear($('command-rows'));clear($('tool-rows'));clear($('run-log'));clear($('run-links'));visible('run-content',false);visible('run-empty',true);clear($('run-select'));const option=el('option','','暂无运行记录');option.value='';$('run-select').append(option);}
  async function selectRun(id) {const run=state.runs.get(id);if(!run)return;const sequence=++state.runSeq;state.run=run;state.commandNodes.clear();state.toolNodes.clear();state.logRows=[];clear($('command-rows'));clear($('tool-rows'));clear($('run-log'));clear($('run-links'));renderRun(run);try{const response=await api(`runs/${encodeURIComponent(id)}`);if(sequence===state.runSeq&&idOf(state.run)===id){state.runs.set(id,response.run);renderRun(response.run);}}catch(e){if(sequence===state.runSeq)setText('run-poll-state',errorMessage(e));}}
  function renderTools(tools) {
    const activeKeys=new Set();
    for(const [i,t] of tools.entries()){const key=String(t.id||t.native_span_id||t.tool_call_id||i);activeKeys.add(key);let row=state.toolNodes.get(key);if(!row){row=el('tr');const toolCell=el('td');toolCell.append(el('div','tool-name'),el('code'));row.append(el('td'),toolCell,el('td'),el('td'));state.toolNodes.set(key,row);$('tool-rows').append(row);}txt(row.children[0],i+1);txt(row.children[1].children[0],t.tool_name||t.tool||t.name||'工具名称未采集');txt(row.children[1].children[1],t.tool_call_id||t.native_span_id||t.id||'');txt(row.children[2],statusText(t.status));txt(row.children[3],seconds(duration(t)));}for(const [key,row] of state.toolNodes)if(!activeKeys.has(key)){row.remove();state.toolNodes.delete(key);}visible('tool-empty',!tools.length);
  }
  function renderCommands(commands) {
    const activeKeys=new Set();
    for(const [i,c] of commands.entries()){const key=String(c.id??c.process_id??c.index??c.step??i);activeKeys.add(key);let row=state.commandNodes.get(key);if(!row){row=el('tr');const toolCell=el('td'),output=el('details','command-output');output.append(el('summary','','命令输出'),el('pre'));toolCell.append(el('div','tool-name'),el('code'),el('div','command-id'),output);row.append(el('td'),toolCell,el('td'),el('td'),el('td'));state.commandNodes.set(key,row);$('command-rows').append(row);}const cells=row.children;txt(cells[0],c.index??c.step??i+1);txt(cells[1].children[0],c.tool||c.tool_name||c.name||'exec');txt(cells[1].children[1],c.command||c.argv||'命令原文未采集');txt(cells[1].children[2],[c.tool_call_id?`调用 ${c.tool_call_id}`:'',c.process_id?`进程 ${c.process_id}`:'',c.path?`文件 ${c.path}`:''].filter(Boolean).join(' · '));const output=[commandOutput(c.stdout),commandOutput(c.stderr)].filter(Boolean).join('\n');cells[1].children[3].hidden=!output;txt(cells[1].children[3].children[1],output);txt(cells[2],statusText(c.status||(c.exit_code!=null?'finished':null)));txt(cells[3],seconds(duration(c)));txt(cells[4],c.exit_code??'—');}for(const [key,row] of state.commandNodes)if(!activeKeys.has(key)){row.remove();state.commandNodes.delete(key);}visible('command-empty',!commands.length);
  }
  function renderLogs(logs) {
    const eventNames={step_finished:'剧本步骤已结束',guest_created:'沙箱已创建',workspace_ready:'运行环境已准备'};
    const rows=typeof logs==='string'?logs.split('\n'):Array.isArray(logs)?logs.map(l=>typeof l==='string'?l:[l.timestamp?date(l.timestamp):'',l.message??l.text??l.output??[eventNames[l.event]||l.event||l.phase||'',l.step!=null?`#${l.step}`:'',l.duration_seconds!=null?seconds(l.duration_seconds):'',l.exit_code!=null?`退出码 ${l.exit_code}`:''].filter(Boolean).join(' · ')].filter(Boolean).join('  ')):[];
    const pre=$('run-log'),atBottom=pre.scrollHeight-pre.scrollTop-pre.clientHeight<35;let common=0;while(common<rows.length&&common<state.logRows.length&&rows[common]===state.logRows[common])common++;
    if(common<state.logRows.length){/* Preserve unchanged text nodes; only changed log lines are updated. */for(let i=common;i<rows.length;i++){if(pre.childNodes[i]){if(pre.childNodes[i].nodeValue!==rows[i]+'\n')pre.childNodes[i].nodeValue=rows[i]+'\n';}else pre.append(document.createTextNode(rows[i]+'\n'));}while(pre.childNodes.length>rows.length)pre.lastChild.remove();}else for(let i=common;i<rows.length;i++)pre.append(document.createTextNode(rows[i]+'\n'));state.logRows=rows;if(atBottom&&!window.getSelection()?.toString())pre.scrollTop=pre.scrollHeight;
  }
  function renderRun(run) {
    if(!run)return;state.run=run;visible('run-empty',false);visible('run-content',true);setText('run-id',idOf(run));setText('run-status',statusText(run.status));$('run-status').className=`badge ${statusClass(run.status)}`;setText('run-mode',MODE_NAMES[run.mode]||run.mode||'');setText('run-environment',ENV_NAMES[run.environment]||run.environment||'');setText('run-duration',`耗时 ${seconds(run.elapsed_seconds??run.duration_seconds)}`);const message=run.reason||run.message||run.error||'';setText('run-message',string(message));visible('run-message',Boolean(message));renderTools(run.tools||[]);renderCommands(run.commands||run.steps||[]);renderLogs(run.logs||run.log||run.output||[]);
    const l=run.links||{};const artifacts=run.artifacts||[];const urls=[['下载 Tape',l.tape_url||l.tape||run.tape_url||run.recording?.tape_url],['下载剧本',l.script_url||l.script||run.script_url||run.recording?.script_url],['详细报告',l.report_url||l.report||run.report_url||run.recording?.report_url],['Profiling',l.profiling_url||l.profiling||run.profiling_url||run.recording?.profiling_url],['下载结果',l.result_url||l.result||run.result_url],...artifacts.map(a=>[a.name||'结果文件',a.url])];const key=JSON.stringify(urls);if($('run-links').dataset.key!==key){clear($('run-links'));for(const [label,url] of urls)addLink($('run-links'),label,url);$('run-links').dataset.key=key;}
  }
  async function poll() {if(state.polling||document.hidden||!state.selected)return;state.polling=true;try{if(state.run&&ACTIVE.has(state.run.status)){const id=idOf(state.run),sequence=state.runSeq;const data=await api(`runs/${encodeURIComponent(id)}`);if(sequence===state.runSeq&&idOf(state.run)===id){state.runs.set(id,data.run);renderRun(data.run);updateRunOptions(id);}}else await loadRuns();}catch(e){setText('run-poll-state',errorMessage(e));}finally{state.polling=false;}}
  async function loadCatalog() {
    $('reload').disabled=true;visible('page-error',false);try{const data=await api('catalog');state.catalog=data;state.cases=(data.cases||[]).map(normalizedCase);setText('count-all',state.cases.length);setText('count-ours',state.cases.filter(c=>c.provider_id==='ours').length);setText('count-colleague',state.cases.filter(c=>c.provider_id==='colleague').length);setText('count-tape',state.cases.filter(recorded).length);const runtimeAssets=state.cases.flatMap(c=>c.runtime_assets||[]);setText('runtime-assets-overview',`同事封装：${runtimeAssets.length} 个已构建模板，关联 ${state.cases.filter(c=>c.runtime_assets?.length).length} 个用例。点击用例查看镜像、Build 与规格。`);visible('runtime-assets-overview',Boolean(runtimeAssets.length));const previous=$('direction-filter').value;clear($('direction-filter'));const all=el('option','','全部方向');all.value='';$('direction-filter').append(all);[...new Set(state.cases.map(c=>c.direction).filter(Boolean))].forEach(d=>{const o=el('option','',d);o.value=d;$('direction-filter').append(o);});$('direction-filter').value=previous;renderEnvironments();await loadTemplates();setText('connection','目录已连接');$('connection').className='connection online';renderList();if(state.cases.length)await selectCase(state.selected?.id||state.cases[0].id);}catch(e){setText('page-error',errorMessage(e));visible('page-error',true);setText('connection','连接异常');$('connection').className='connection offline';}finally{$('reload').disabled=false;}
  }
  $('runtime-variant').addEventListener('change',()=>renderRuntimeAssets());
  ['search','direction-filter','source-filter','record-filter'].forEach(id=>$(id).addEventListener(id==='search'?'input':'change',renderList));$('clear-filters').addEventListener('click',()=>{['search','direction-filter','source-filter','record-filter'].forEach(id=>$(id).value='');renderList();});$('reload').addEventListener('click',loadCatalog);$('environment').addEventListener('change',loadTemplates);$('refresh-templates').addEventListener('click',loadTemplates);$('template').addEventListener('change',templateChanged);$('recording').addEventListener('change',()=>{renderRecorded();invalidate();});$('profiling').addEventListener('change',invalidate);document.querySelectorAll('input[name=mode]').forEach(r=>r.addEventListener('change',modeChanged));$('preflight').addEventListener('click',checkEnvironment);$('run-form').addEventListener('submit',startRun);$('run-select').addEventListener('change',()=>selectRun($('run-select').value));$('refresh-runs').addEventListener('click',()=>{if(state.run)selectRun(idOf(state.run));else loadRuns();});setInterval(poll,5000);loadCatalog();
})();
