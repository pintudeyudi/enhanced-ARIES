'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const apiBase = new URL('./api/', location.href);
  if (apiBase.origin !== location.origin) throw new Error('API origin mismatch');
  const globalErrors = new Map(), terminalErrors = new Map();
  let ready=false, healthBusy=false, listBusy=false, listRefreshPending=false, nextCursor=null, sandboxes=[], selectionOrigin='manual';
  let inventoryWarnings=new Set();
  const reviewing=new Set(), reviewErrors=new Map();
  const creationKey='aries-volcengine-creation-v1:'+apiBase.pathname;
  const creationHistoryPrefix=creationKey+':request:',creationQueries=new Set();
  let creationHistorySignature='',creationHistoryRenderPending=false;
  let templates=[],templatesEnabled=false,templatesBusy=false,templateReason='',creation=null,creationBusy=false,creationCheckBusy=false,creationTimer=null,creationPolls=0,creationStorageBlocked=false,pendingCreatedSelection=null,pendingSyncedTemplate=null,templatesRefreshPending=false;
  const surfacedCreations=new Set();
  // These errors are returned before a Volcengine create request can be sent.
  const creationRejectedBeforeStart=new Set(['invalid_fields','invalid_identifier','invalid_number','invalid_request_id','volc_template_not_found','volc_template_not_ready','volc_template_identity_mismatch','creation_journal_limit','creation_limit','service_stopping']);
  let session=null, connecting=false, disconnecting=false, inputBusy=false, interruptBusy=false;
  let generation=0, pollTimer=null, pollAbort=null, resizeTimer=null, resizeBusy=false, toastTimer=null;
  let history=[], historyIndex=0, historyDraft='', bufferedLength=0;
  const MAX_OUTPUT=1000000;
  function message(error) {return String(error?.message || error || '未知错误').slice(0,900);}
  function errorFor(map,id,error) {
    if(error)map.set(id,message(error));else map.delete(id);
    const box=map===globalErrors?$('global-error'):$('terminal-error');
    box.textContent=[...map.values()].join('\n');box.hidden=!map.size;
  }
  function toast(text) {$('toast').textContent=text;$('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,4200);}
  async function api(path,method='GET',body,options={}) {
    const url=new URL(path,apiBase);if(url.origin!==location.origin || !url.pathname.startsWith(apiBase.pathname))throw new Error('接口地址不属于当前火山服务');
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),options.timeout || 18000);
    const cancel=()=>controller.abort();if(options.signal)options.signal.addEventListener('abort',cancel,{once:true});
    try {
      if(options.signal?.aborted)controller.abort();
      const response=await fetch(url.href,{method,credentials:'same-origin',cache:'no-store',redirect:'error',headers:{...(['POST','DELETE','PATCH','PUT'].includes(method)?{'X-Aries-Console':'1'}:{}),...(body===undefined?{}:{'Content-Type':'application/json'})},body:body===undefined?undefined:JSON.stringify(body),signal:controller.signal});
      let data={};if(response.status!==204){try{data=await response.json();}catch(_){throw new Error('服务器返回格式异常（HTTP '+response.status+'）');}}
      if(!response.ok){const code=typeof data.error==='string'?data.error:'HTTP '+response.status;const detail=typeof data.message==='string'?data.message:'';const e=new Error((detail?detail+' · ':'')+code);e.status=response.status;e.code=code;throw e;}
      return data;
    } catch(error) {
      if(error.name==='AbortError'){const e=new Error(options.signal?.aborted?'请求已取消':'请求超时，请重试；尚未自动重连');e.cancelled=!!options.signal?.aborted;throw e;}
      if(error instanceof TypeError)throw new Error('网络连接失败，请检查服务连接后重试');throw error;
    } finally {clearTimeout(timer);if(options.signal)options.signal.removeEventListener('abort',cancel);}
  }
  function selectedOutput() {
    const selection=window.getSelection();if(!selection || selection.isCollapsed || !selection.rangeCount)return false;
    for(let i=0;i<selection.rangeCount;i++){try{if(selection.getRangeAt(i).intersectsNode($('terminal-output')))return true;}catch(_){}}
    return false;
  }
  function active() {return session && !session.closed;}
  function validTerminalId(value) {return typeof value==='string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(value);}
  function restorableTerminal(box) {return box?.state==='running'&&box.terminal_state==='running'&&validTerminalId(box.terminal_id);}
  function listConnectionReason(box) {if(box?.state==='paused')return '已暂停，暂不能连接';if(box?.terminal_state==='unknown')return '终端状态未确认，列表连接已停用'+(typeof box.terminal_reason==='string'&&box.terminal_reason?'：'+box.terminal_reason.slice(0,500):'；请刷新或检查实例状态');if(box?.terminal_state==='opening')return '终端正在创建，请稍后刷新';if(box?.terminal_state==='running')return restorableTerminal(box)?'':'已有终端标识或沙箱状态未确认，请刷新后核对';if(box?.connectable===false)return '当前实例不可连接，列表连接已停用；请确认实例仍在运行';return '';}
  function updateControls() {
    const locked=connecting || disconnecting || !!session;
    const selectedBox=sandboxes.find(box=>box.id===$('sandbox-id').value.trim());
    const blockedListSelection=selectionOrigin==='list' && !!listConnectionReason(selectedBox);
    $('connect').disabled=!ready || locked || blockedListSelection || !$('sandbox-id').value.trim();$('connect').title=blockedListSelection?listConnectionReason(selectedBox):'';$('connect').textContent=connecting?'正在连接…':restorableTerminal(selectedBox)?'恢复已有终端':'连接终端';
    $('sandbox-id').disabled=locked;document.querySelectorAll('#sandboxes input').forEach(x=>x.disabled=locked || x.dataset.unavailable==='true');
    $('disconnect').disabled=!session || disconnecting;$('disconnect').textContent=disconnecting?'正在断开…':'断开';
    $('command').disabled=!active() || disconnecting;$('send').disabled=!active() || disconnecting || inputBusy;
    $('interrupt').disabled=!active() || disconnecting || interruptBusy;
    $('refresh-health').disabled=healthBusy;$('refresh-sandboxes').disabled=listBusy;$('load-more').disabled=listBusy;
    document.querySelector('.terminal-dot').classList.toggle('connected',!!active());
    document.querySelectorAll('[data-review-terminal]').forEach(button=>{const id=button.dataset.reviewTerminal;button.disabled=reviewing.has(id);button.textContent=reviewing.has(id)?'正在复核关闭…':'复核关闭终端';const status=button.parentElement.querySelector('.review-status');status.textContent=reviewErrors.get(id)||'';status.hidden=!reviewErrors.has(id);});
    updateCreationControls();
  }
  async function checkHealth() {
    if(healthBusy)return;healthBusy=true;updateControls();
    try {
      const data=await api('health');
      if(data.ok!==true || data.provider!=='volcengine')throw new Error('火山服务未就绪，或服务标识不匹配；连接入口已停用');
      ready=true;$('health-state').textContent='火山服务已就绪';$('endpoint').textContent=typeof data.endpoint==='string'?data.endpoint:'火山入口由服务端固定';
      $('health-indicator').className='health-dot ok';errorFor(globalErrors,'health',null);
    } catch(error){ready=false;$('health-state').textContent='火山服务连接异常';$('health-indicator').className='health-dot bad';errorFor(globalErrors,'health',error);}
    finally{healthBusy=false;updateControls();}
  }
  function dateText(value) {if(!value)return '—';const d=new Date(value);return Number.isNaN(d.valueOf())?'—':d.toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});}
  function span(text,cls='') {const el=document.createElement('span');el.textContent=text;if(cls)el.className=cls;return el;}
  function templateCreatable(template) {return template?.creatable===true;}
  function operationDone(operation) {return operation && ['running','failed','ended'].includes(operation.state);}
  function validCreation(operation) {return operation && typeof operation.request_id==='string' && /^[A-Za-z0-9_-]{8,128}$/.test(operation.request_id) && typeof operation.template_id==='string' && operation.template_id.length>0 && operation.template_id.length<=256 && Number.isInteger(operation.ttl_seconds) && operation.ttl_seconds>=300 && operation.ttl_seconds<=3600 && ['validating','creating','running','failed','unknown','ended'].includes(operation.state) && (operation.sandbox_id===null || typeof operation.sandbox_id==='string' && operation.sandbox_id.length>0 && operation.sandbox_id.length<=256);}
  function storedCreation() {const raw=localStorage.getItem(creationKey);if(!raw)return null;const saved=JSON.parse(raw);if(!validCreation(saved))throw new Error('本地创建记录无法识别，请由管理员核对；已停用新的创建操作');return saved;}
  function creationRecordKey(rid) {return creationHistoryPrefix+rid;}
  function readCreationRecord(rid) {
    const raw=localStorage.getItem(creationRecordKey(rid));if(!raw)return null;
    const record=JSON.parse(raw);if(!record||record.schema!==1||!validCreation(record.operation)||record.operation.request_id!==rid)throw new Error('本地创建历史无法识别，请先核对请求 '+rid);return record;
  }
  function writeCreationRecord(operation,archive=false) {
    if(!validCreation(operation))throw new Error('创建记录格式异常，未覆盖原请求');
    const previous=readCreationRecord(operation.request_id),now=new Date().toISOString();
    if(previous&&(previous.operation.template_id!==operation.template_id||previous.operation.ttl_seconds!==operation.ttl_seconds))throw new Error('同一请求的模板或 TTL 不一致，保留原记录');
    if(previous?.operation.sandbox_id&&operation.sandbox_id&&previous.operation.sandbox_id!==operation.sandbox_id)throw new Error('同一请求返回了不同沙箱 ID，保留原记录并请管理员核对');
    const merged={...previous?.operation,...operation};if(previous?.operation.state!==operation.state&&!Object.prototype.hasOwnProperty.call(operation,'reason'))merged.reason='';if(previous?.operation.sandbox_id&&!merged.sandbox_id)merged.sandbox_id=previous.operation.sandbox_id;
    const record={schema:1,...previous,operation:merged,updated_at:now};
    if(archive&&!record.archived_at){record.archived_at=now;record.original_operation={...operation};}
    localStorage.setItem(creationRecordKey(operation.request_id),JSON.stringify(record));return record;
  }
  function creationStorageError(error) {creationStorageBlocked=true;errorFor(globalErrors,'creation-storage',new Error('浏览器无法安全保存创建记录，已停用新创建。旧请求不会重发或清理。'+(error?' '+message(error):'')));updateCreationControls();}
  function archiveCreation(operation) {writeCreationRecord(operation,true);}
  function creationBlocksNew() {return !!creation&&creation.state!=='unknown';}
  function creationQueriesCurrent() {creationCheckBusy=!!creation&&creationQueries.has(creation.request_id);return creationCheckBusy;}
  function creationHistoryRecords() {
    const records=[];for(let i=0;i<localStorage.length;i++){const key=localStorage.key(i);if(key?.startsWith(creationHistoryPrefix)){const record=readCreationRecord(key.slice(creationHistoryPrefix.length));if(record)records.push(record);}}
    if(creation&&!records.some(record=>record.operation.request_id===creation.request_id))records.push({schema:1,operation:creation});
    return records.sort((a,b)=>String(b.archived_at||b.updated_at||b.operation.created_at||'').localeCompare(String(a.archived_at||a.updated_at||a.operation.created_at||'')));
  }
  function selectedCreationHistoryText() {const selection=window.getSelection();if(!selection||selection.isCollapsed||!selection.rangeCount)return false;for(let i=0;i<selection.rangeCount;i++){try{if(selection.getRangeAt(i).intersectsNode($('creation-history')))return true;}catch(_){}}return false;}
  function renderCreationHistory() {
    if(selectedCreationHistoryText()){creationHistoryRenderPending=true;return;}creationHistoryRenderPending=false;
    let records;try{records=creationHistoryRecords();}catch(error){creationStorageError(error);return;}
    const signature=JSON.stringify([records,creation?.request_id,[...creationQueries]]);if(signature===creationHistorySignature)return;creationHistorySignature=signature;
    const fragment=document.createDocumentFragment(),labels={validating:'正在校验',creating:'创建中',running:'已创建并运行',failed:'未成功',unknown:'结果待确认',ended:'实例已结束'};
    for(const record of records){const item=record.operation,tr=document.createElement('tr');tr.dataset.creationRequestId=item.request_id;
      const identity=document.createElement('td');identity.append(span(item.template_name||item.template_id),span('请求 ID：'+item.request_id,'sub'));if(item.build_id)identity.append(span('Build ID：'+item.build_id,'sub'));if(creation?.request_id===item.request_id)identity.append(span('当前请求','sub'));
      const status=document.createElement('td');status.append(span(labels[item.state]||item.state),span(item.reason||'','sub'));
      const sid=document.createElement('td'),code=document.createElement('code');code.textContent=item.sandbox_id||'尚未返回';sid.append(code);
      const time=document.createElement('td');time.append(span(dateText(item.created_at||record.archived_at||record.updated_at)),span(record.archived_at?'旧请求已保留':'本页当前记录','sub'));
      const action=document.createElement('td'),button=document.createElement('button');button.type='button';button.className='button small';button.textContent=creationQueries.has(item.request_id)?'正在查询…':'查询原请求';button.disabled=creationQueries.has(item.request_id)||item.rejected_before_creation===true;button.addEventListener('click',()=>checkCreationRecord(item));action.append(button);
      const details=document.createElement('details'),summary=document.createElement('summary'),pre=document.createElement('pre');summary.textContent='原始记录';pre.textContent=JSON.stringify(record,null,2);details.append(summary,pre);action.append(details);
      tr.append(identity,status,sid,time,action);fragment.append(tr);
    }
    $('creation-history-rows').replaceChildren(fragment);$('creation-history-empty').hidden=records.length>0;
  }
  function syncCreationFromStorage() {
    if(creationBusy)return;
    try{const latest=storedCreation();if(JSON.stringify(latest)!==JSON.stringify(creation)){clearTimeout(creationTimer);const changed=latest?.request_id!==creation?.request_id;creation=latest;if(changed&&creation)$('create-ttl').value=creation.ttl_seconds;renderTemplates();renderCreation();scheduleCreationCheck();}else renderCreationHistory();}catch(error){creationStorageError(error);}
  }
  function updateCreationControls() {
    creationQueriesCurrent();
    const template=templates.find(item=>item.id===$('template-select').value),locked=creationBlocksNew() || creationBusy || creationStorageBlocked;
    const ttl=Number($('create-ttl').value),validTTL=Number.isInteger(ttl)&&ttl>=300&&ttl<=3600;
    $('refresh-templates').disabled=templatesBusy;$('refresh-templates').textContent=templatesBusy?'正在读取…':'刷新模板';
    $('template-select').disabled=locked || templatesBusy || !templatesEnabled;$('create-ttl').disabled=locked;
    $('create-sandbox').disabled=!ready || locked || templatesBusy || !templatesEnabled || !templateCreatable(template) || !validTTL;
    $('create-sandbox').textContent=creationBusy?'正在提交…':creation?.state==='unknown'?'创建新沙箱':creation&&!operationDone(creation)?'等待创建结果':'创建沙箱';
    $('check-creation').disabled=!creation || creation.rejected_before_creation===true || creationBusy || creationCheckBusy;$('check-creation').textContent=creationCheckBusy?'正在查询…':'查询创建状态';
    $('new-creation').hidden=!operationDone(creation);$('new-creation').disabled=creationBusy || creationCheckBusy || creationStorageBlocked;
    $('copy-created-id').disabled=!creation?.sandbox_id;$('select-created-id').disabled=creation?.state!=='running' || !creation?.sandbox_id || !!session || connecting || disconnecting;
    const note=creation?.state==='ended'?'该请求的实例现已不存在，可新建另一个；不会重发原请求。':creation?.state==='running'?(creation.connectable?'终端入口已核验。':'终端连接能力待确认，可查询创建状态并刷新实例列表。')+(session?'当前终端保持连接；断开后可选择新实例。':'选择实例后，点击下方“连接终端”。'):creation?.sandbox_id?'实例 ID 已返回；运行状态确认前不自动连接。':'';
    if($('creation-terminal-note').textContent!==note)$('creation-terminal-note').textContent=note;
  }
  function renderTemplateDetails() {
    const template=templates.find(item=>item.id===$('template-select').value);$('template-details').hidden=!template;
    if(template){$('template-name').textContent=template.name || '未命名';$('template-id').textContent=template.id;$('template-build').textContent=template.build_id || '未提供';$('template-state').textContent=(template.status || '未知')+' / '+(template.kind || '未提供');$('template-resources').textContent='CPU：'+(template.cpu || '未提供')+' · 内存：'+(template.memory || '未提供');$('template-network').textContent=template.network || '未提供';$('template-terminal').textContent=template.terminal_support==='declared'?'模板已返回终端信息，创建后复核':template.terminal_support==='standard'?'标准模板终端入口':'终端能力待创建后确认';if(!templateCreatable(template))$('template-terminal').textContent+='；当前模板不可创建'+(template.reason?'：'+template.reason:'');}
    updateCreationControls();
  }
  function renderTemplates() {
    const select=$('template-select'),selected=(creation&&creation.state!=='unknown'?creation.template_id:null) || select.value || creation?.template_id || '',old=new Map([...select.options].map(option=>[option.value,option])),fragment=document.createDocumentFragment();
    const placeholder=old.get('') || document.createElement('option');placeholder.value='';placeholder.textContent='请选择模板';fragment.append(placeholder);
    for(const template of templates){const option=old.get(template.id)||document.createElement('option');option.value=template.id;option.textContent=(template.name||'未命名')+' · '+template.id+' · CPU '+(template.cpu||'未提供')+' / 内存 '+(template.memory||'未提供')+(templateCreatable(template)?'':' · '+template.status+'（不可创建）');option.disabled=!templateCreatable(template);fragment.append(option);}
    if(selected&&!templates.some(template=>template.id===selected)){const option=old.get(selected)||document.createElement('option');option.value=selected;option.textContent=selected+' · 当前模板列表未返回';option.disabled=true;fragment.append(option);}
    select.replaceChildren(fragment);select.value=selected;
    const count=templates.filter(templateCreatable).length;$('template-status').textContent=!templatesEnabled?(templateReason || '模板创建入口暂不可用'):count?'已加载 '+templates.length+' 个模板，'+count+' 个可创建。终端能力以创建后的实例核验为准。':'当前没有可用于创建的模板，请刷新模板或联系管理员检查模板状态。';renderTemplateDetails();
  }
  async function loadTemplates() {
    if(templatesBusy){templatesRefreshPending=true;return;}templatesBusy=true;updateCreationControls();
    try {const data=await api('templates');if(data.provider!=='volcengine' || typeof data.enabled!=='boolean' || !Array.isArray(data.templates) || data.templates.some(template=>!template||typeof template.id!=='string'||!template.id||typeof template.status!=='string'||typeof template.creatable!=='boolean'))throw new Error('模板列表格式异常');templates=data.templates;templatesEnabled=data.enabled;templateReason=typeof data.reason==='string'?data.reason:'';renderTemplates();errorFor(globalErrors,'templates',null);}
    catch(error){templatesEnabled=false;$('template-status').textContent='模板读取失败，已停用创建；保留当前选择，请刷新模板后重试。';errorFor(globalErrors,'templates',error);}
    finally{templatesBusy=false;updateCreationControls();if(templatesRefreshPending){templatesRefreshPending=false;loadTemplates();}else applySyncedTemplateSelection();}
  }
  function syncedTemplateResult(message){document.dispatchEvent(new CustomEvent('aries:volcengine-synced-template-selected',{detail:{message}}));}
  function applySyncedTemplateSelection(){
    if(!pendingSyncedTemplate||templatesBusy)return;const id=pendingSyncedTemplate;pendingSyncedTemplate=null;
    if(creationBlocksNew()||creationBusy||creationStorageBlocked){syncedTemplateResult('上方创建正在处理，或已完成的结果仍在显示；完成后可点击“新建另一个沙箱”。结果待确认的旧请求可以保留并选择新模板。');return;}
    const template=templates.find(value=>value.id===id);
    if(!templatesEnabled||!templateCreatable(template)){syncedTemplateResult('火山当前未返回可创建的此模板；可能仍在准备或已被删除，请刷新模板后重试。');return;}
    $('template-select').value=id;renderTemplateDetails();$('create-heading').scrollIntoView({behavior:'smooth',block:'start'});$('template-select').focus({preventScroll:true});syncedTemplateResult('已选中火山模板 '+id+'。请在上方确认存活时间后点击“创建沙箱”；本次只选择模板，未创建实例。');
  }
  document.addEventListener('aries:volcengine-select-synced-template',event=>{
    const id=event.detail?.template_id;if(typeof id!=='string'||!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$/.test(id))return;
    if(creationBlocksNew()||creationBusy||creationStorageBlocked){syncedTemplateResult('上方创建正在处理，或已完成的结果仍在显示；完成后可点击“新建另一个沙箱”。结果待确认的旧请求可以保留并选择新模板。');return;}
    pendingSyncedTemplate=id;loadTemplates();
  });

  function renderCreation() {
    $('creation-result').hidden=!creation;renderCreationHistory();if(!creation){updateCreationControls();return;}
    const labels={validating:'正在校验模板',creating:'正在创建沙箱',running:'沙箱已创建并运行',failed:'本次创建未成功',unknown:'旧请求结果待确认 · 可主动创建新沙箱',ended:'该请求的实例现已不存在'};
    $('creation-result').dataset.state=creation.state;$('creation-state').textContent=labels[creation.state];$('creation-reason').textContent=(creation.reason||'')+(creation.state==='unknown'?'\n此请求仍保留，不会重发或自动清理。可查询原请求，也可在上方选择模板后主动创建新沙箱；新创建会先保存此记录。':'');$('creation-request-id').textContent=creation.request_id;
    $('creation-build').hidden=!creation.build_id;$('creation-build').textContent=creation.build_id?'创建前模板 Build ID：'+creation.build_id:'';
    $('created-sandbox').hidden=!creation.sandbox_id;$('created-sandbox-id').value=creation.sandbox_id || '';
    updateCreationControls();
  }
  function scheduleCreationCheck() {clearTimeout(creationTimer);if(creation && ['validating','creating'].includes(creation.state) && !creationBusy && !creationCheckBusy)creationTimer=setTimeout(()=>checkCreation(false),2000);}
  function applyCreationLocked(data,expected) {
    if(!validCreation(data)||!expected||data.request_id!==expected.request_id||data.template_id!==expected.template_id||data.ttl_seconds!==expected.ttl_seconds)throw new Error('本次回执身份不一致；已保留原请求，可继续创建新沙箱');
    // Each response is stored under its own request ID. A late response may never replace another active request.
    const latest=storedCreation();data=writeCreationRecord(data).operation;
    if(latest?.request_id===data.request_id)localStorage.setItem(creationKey,JSON.stringify(data));
    if(creation?.request_id===data.request_id&&latest?.request_id===data.request_id){creation={...data};renderCreation();
      if(creation.state==='running'&&creation.sandbox_id&&!surfacedCreations.has(creation.sandbox_id)){surfacedCreations.add(creation.sandbox_id);if(!session&&!connecting&&!disconnecting)pendingCreatedSelection=creation.sandbox_id;if(listBusy)listRefreshPending=true;else loadList();}}
    else renderCreationHistory();
  }
  async function applyCreation(data,expected) {return withCreationStorageLock(()=>applyCreationLocked(data,expected));}
  async function markCreationUnknown(reason,expected=creation) {
    if(!expected)return;try{await withCreationStorageLock(()=>{const saved=readCreationRecord(expected.request_id)?.operation,current=storedCreation(),base=saved||(current?.request_id===expected.request_id?current:expected);if(operationDone(base))return;applyCreationLocked({...base,state:'unknown',reason},expected);});}catch(error){creationStorageError(error);}if(creation?.request_id===expected.request_id)clearTimeout(creationTimer);
  }
  async function checkCreationRecord(operation,manual=true) {
    if(!operation||operation.rejected_before_creation===true||creationQueries.has(operation.request_id)||creationBusy&&creation?.request_id===operation.request_id)return;
    const expected={...operation},rid=expected.request_id;if(manual&&creation?.request_id===rid)creationPolls=0;
    if(!manual&&creation?.request_id===rid&&++creationPolls>90){await markCreationUnknown('创建等待超过 3 分钟，已停止自动轮询。请求可能仍在处理，可查询原请求或主动创建新沙箱；不会自动重新提交。',expected);return;}
    creationQueries.add(rid);updateCreationControls();renderCreationHistory();
    try{const data=await api('sandbox-operations/'+encodeURIComponent(rid));await applyCreation(data,expected);errorFor(globalErrors,'creation-query:'+rid,null);}
    catch(error){errorFor(globalErrors,'creation-query:'+rid,new Error('请求 '+rid+' 查询暂未确认：'+message(error)));if(creation?.request_id===rid)await markCreationUnknown('查询暂未确认：'+message(error)+'。保留原请求 ID；可继续查询或主动创建新沙箱。',expected);}
    finally{creationQueries.delete(rid);updateCreationControls();renderCreationHistory();scheduleCreationCheck();}
  }
  async function checkCreation(manual=true) {return checkCreationRecord(creation,manual);}
  async function withCreationStorageLock(action) {
    if(navigator.locks?.request)return navigator.locks.request(creationKey+':new-request',{mode:'exclusive'},action);
    throw new Error('当前浏览器不支持跨标签页创建锁，请使用最新版 Chrome、Edge 或 Safari；旧记录保留且不会提交新请求。');
  }
  async function createSandbox(event) {
    event.preventDefault();if(creationBlocksNew()||creationBusy||creationStorageBlocked)return;
    const template=templates.find(item=>item.id===$('template-select').value),ttl=Number($('create-ttl').value);if(!ready||!templatesEnabled||templatesBusy||!templateCreatable(template)||!Number.isInteger(ttl)||ttl<300||ttl>3600)return;
    const visibleRequestId=creation?.request_id||null;let submitted=null;creationBusy=true;updateCreationControls();
    try{
      submitted=await withCreationStorageLock(()=>{
        const previous=storedCreation();
        if((previous?.request_id||null)!==visibleRequestId){creation=previous;renderTemplates();renderCreation();toast('另一页面已更新创建请求，请先核对当前记录后再操作。');return null;}
        if(previous&&previous.state!=='unknown'){creation=previous;renderCreation();return null;}
        // Persist the complete old operation before making a new request ID or touching the active pointer.
        if(previous)archiveCreation(previous);
        let rid;try{rid=crypto.randomUUID();}catch(_){throw new Error('浏览器无法生成安全请求 ID，未创建新沙箱。请使用 HTTPS 与支持的浏览器。');}
        const next={request_id:rid,template_id:template.id,template_name:template.name,ttl_seconds:ttl,state:'validating',sandbox_id:null,connectable:false,reason:'正在提交一次创建请求',created_at:new Date().toISOString()};
        writeCreationRecord(next);localStorage.setItem(creationKey,JSON.stringify(next));creation=next;return {...next};
      });
    }catch(error){creationStorageError(error);}
    if(!submitted){creationBusy=false;updateCreationControls();renderCreationHistory();syncCreationFromStorage();return;}
    creationPolls=0;pendingCreatedSelection=null;errorFor(globalErrors,'creation',null);renderCreation();
    try{await applyCreation(await api('sandboxes','POST',{template_id:submitted.template_id,ttl_seconds:submitted.ttl_seconds,request_id:submitted.request_id},{timeout:30000}),submitted);}
    catch(error){if(creationRejectedBeforeStart.has(error.code)){try{await applyCreation({...submitted,state:'failed',rejected_before_creation:true,reason:'服务已明确拒绝，尚未向火山提交创建：'+message(error)+'。修正或刷新模板后，可点击“新建另一个沙箱”。'},submitted);}catch(storageError){creationStorageError(storageError);}}else await markCreationUnknown('创建请求未得到明确回执：'+message(error)+'。原请求 ID 已保留；不会自动重发，可查询状态。',submitted);}
    finally{creationBusy=false;syncCreationFromStorage();updateCreationControls();scheduleCreationCheck();}
  }
  async function resetCompletedCreation() {
    if(!operationDone(creation)||creationBusy||creationCheckBusy||creationStorageBlocked)return;
    const expected=creation;creationBusy=true;updateCreationControls();
    try{await withCreationStorageLock(()=>{const latest=storedCreation();if(!latest||latest.request_id!==expected.request_id||!operationDone(latest)){creation=latest;return;}archiveCreation(latest);localStorage.removeItem(creationKey);clearTimeout(creationTimer);creation=null;pendingCreatedSelection=null;errorFor(globalErrors,'creation',null);});}
    catch(error){creationStorageError(error);}finally{creationBusy=false;renderCreation();renderTemplateDetails();syncCreationFromStorage();}
  }
  function selectCreatedSandbox() {
    if(creation?.state!=='running'||!creation.sandbox_id||session||connecting||disconnecting)return;pendingCreatedSelection=creation.sandbox_id;
    if(sandboxes.some(box=>box.id===pendingCreatedSelection)){applyCreatedSelection();renderList();}else {toast('正在刷新列表以核对新实例；不会自动连接。');if(listBusy)listRefreshPending=true;else loadList();}
  }
  function applyCreatedSelection() {if(pendingCreatedSelection&&!session&&!connecting&&!disconnecting&&sandboxes.some(box=>box.id===pendingCreatedSelection)){$('sandbox-id').value=pendingCreatedSelection;selectionOrigin='list';pendingCreatedSelection=null;}}
  function restoreCreation() {
    try{creation=storedCreation();renderCreationHistory();if(creation){$('create-ttl').value=creation.ttl_seconds;renderTemplates();renderCreation();checkCreation();}}catch(error){creationStorageBlocked=true;errorFor(globalErrors,'creation-storage',error);updateCreationControls();}
  }
  function renderList() {
    const frag=document.createDocumentFragment(),target=$('sandbox-id').value.trim();
    for(const box of sandboxes){
      const tr=document.createElement('tr');tr.classList.toggle('selected',target===box.id);tr.dataset.sandboxId=box.id;
      const pick=document.createElement('td'),radio=document.createElement('input');radio.type='radio';radio.name='sandbox-choice';radio.value=box.id;radio.checked=target===box.id;radio.setAttribute('aria-label','选择火山沙箱 '+box.id);const reason=listConnectionReason(box);radio.dataset.unavailable=reason?'true':'false';radio.title=reason;
      radio.addEventListener('change',()=>{selectionOrigin='list';$('sandbox-id').value=box.id;for(const row of $('sandboxes').children)row.classList.toggle('selected',row.dataset.sandboxId===box.id);updateControls();});pick.append(radio);
      const id=document.createElement('td'),idCode=document.createElement('code');idCode.textContent=box.id;id.append(idCode);
      const template=document.createElement('td');template.append(span(String(box.template_id || '—')));
      const info=document.createElement('td');const states={running:'运行中',paused:'已暂停',stopped:'已停止'};info.append(span(states[box.state] || String(box.state || '未知')));
      const cpu=Number(box.cpu_count),memory=Number(box.memory_mb);info.append(span((Number.isFinite(cpu)&&cpu>0?cpu+' vCPU':'CPU 未返回')+' · '+(Number.isFinite(memory)&&memory>0?memory+' MiB':'内存未返回'),'sub'));
      if(reason)info.append(span(reason,'sub unavailable-reason'));
      if(restorableTerminal(box))info.append(span('可恢复本控制台已有终端，不新建 Shell。','sub'));
      if(box.terminal_state==='unknown'){
        if(validTerminalId(box.terminal_id)){
          const actions=document.createElement('div');actions.className='review-actions';const button=document.createElement('button');button.type='button';button.className='button small';button.dataset.reviewTerminal=box.terminal_id;button.textContent='复核关闭终端';button.title='仅复核/关闭本控制台的终端会话，保留沙箱';button.addEventListener('click',()=>reviewTerminal(box));
          const status=span('','review-status');status.setAttribute('role','status');status.hidden=true;
          actions.append(button,span('仅复核/关闭本控制台会话；沙箱保留。','sub'),status);info.append(actions);
        }else info.append(span('未返回有效的本控制台会话 ID，需管理员复核。','sub unavailable-reason'));
      }
      const time=document.createElement('td');time.append(span(dateText(box.started_at)),span('到期 '+dateText(box.end_at),'sub'));tr.append(pick,id,template,info,time);frag.append(tr);
    }
    $('sandboxes').replaceChildren(frag);$('list-empty').hidden=sandboxes.length>0;$('list-empty').textContent='当前列表没有实例，可刷新或直接输入火山沙箱 ID。';
    $('sandbox-count').textContent='已加载 '+sandboxes.length+' 个实例';$('load-more').hidden=!nextCursor;updateControls();
  }
  async function loadList(more=false) {
    if(listBusy || (more&&!nextCursor))return;listBusy=true;updateControls();$('sandbox-count').textContent=more?'正在加载更多…':'正在刷新实例…';
    try {
      const data=await api('sandboxes'+(more?'?cursor='+encodeURIComponent(nextCursor):''),'GET',undefined,{timeout:35000});
      if(!Array.isArray(data.sandboxes))throw new Error('实例列表格式异常');
      const seen=new Map((more?sandboxes:[]).map(x=>[x.id,x]));
      for(const box of data.sandboxes){if(!box || typeof box.id!=='string' || !box.id)throw new Error('实例记录缺少 ID');seen.set(box.id,box);}
      const warnings=new Set(more?inventoryWarnings:[]);
      for(const code of Array.isArray(data.warnings)?data.warnings:[]){if(typeof code==='string'&&code)warnings.add(code==='known_sandbox_inventory_unavailable'?'unavailable':'partial');}
      inventoryWarnings=warnings;
      const notice=[];if(warnings.has('partial'))notice.push('部分新建沙箱尚未完成状态核对（可能达到本轮核对上限或查询超时），列表可能不完整。');if(warnings.has('unavailable'))notice.push('本控制台的创建记录暂时无法读取，当前保留已加载的云端实例。');
      if(notice.length)notice.push('可刷新列表重试，仍可按已知沙箱 ID 连接；连接前会继续核验实例状态。');
      $('inventory-warning').textContent=notice.join('');$('inventory-warning').hidden=!notice.length;
      sandboxes=[...seen.values()];nextCursor=typeof data.next_cursor==='string'&&data.next_cursor?data.next_cursor:null;applyCreatedSelection();renderList();errorFor(globalErrors,'list',null);
    } catch(error){errorFor(globalErrors,'list',error);$('sandbox-count').textContent='列表读取失败 · 保留已加载 '+sandboxes.length+' 个实例';if(!sandboxes.length)$('list-empty').textContent='暂时无法读取列表；检查服务后可重试。';}
    finally{listBusy=false;updateControls();if(listRefreshPending){listRefreshPending=false;loadList();}}
  }
  async function reviewTerminal(box) {
    const id=box.terminal_id;if(box.terminal_state!=='unknown' || !validTerminalId(id) || reviewing.has(id))return;
    const current=session,ownsCurrent=!!current&&current.id===id;reviewing.add(id);reviewErrors.delete(id);errorFor(globalErrors,'review:'+id,null);
    if(ownsCurrent){disconnecting=true;clearTimeout(pollTimer);pollAbort?.abort();}updateControls();
    try {
      await api('terminals/'+encodeURIComponent(id),'DELETE',{});
      if(ownsCurrent&&session===current){generation++;session=null;$('terminal-state').textContent='终端已复核关闭 · 沙箱保留';$('terminal-sandbox').textContent='未连接';terminalErrors.clear();errorFor(terminalErrors,'disconnect',null);}
      toast('终端已复核关闭，沙箱仍保留');if(listBusy)listRefreshPending=true;else await loadList();
    } catch(error){const text='复核关闭未确认：'+message(error)+'。未自动重试，请核对后再操作。';reviewErrors.set(id,text);errorFor(globalErrors,'review:'+id,new Error(text));}
    finally{reviewing.delete(id);if(ownsCurrent)disconnecting=false;updateControls();if(ownsCurrent)schedulePoll();}
  }
  function cleanOutput(value) {return value.replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g,'').replace(/\x1b\[[0-?]*[ -/]*[@-~]/g,'').replace(/\r\n/g,'\n').replace(/[\x00\x07]/g,'');}
  function appendOutput(value) {
    if(!value)return;const output=$('terminal-output'),selected=selectedOutput(),nearEnd=output.scrollHeight-output.scrollTop-output.clientHeight<45;
    const text=cleanOutput(value);if(!text)return;output.append(document.createTextNode(text));bufferedLength+=text.length;
    if(bufferedLength>MAX_OUTPUT && !selected){
      while(bufferedLength>MAX_OUTPUT && output.childNodes.length>1){const first=output.firstChild;bufferedLength-=first.textContent.length;first.remove();}
      if(bufferedLength>MAX_OUTPUT){const last=output.lastChild;last.textContent=last.textContent.slice(-MAX_OUTPUT);bufferedLength=MAX_OUTPUT;}
    }
    if(nearEnd && !selected)output.scrollTop=output.scrollHeight;
  }
  function dimensions() {
    const el=$('terminal-output'),style=getComputedStyle(el),canvas=document.createElement('canvas'),ctx=canvas.getContext('2d');ctx.font=style.font;
    const charWidth=ctx.measureText('M').width || 8,line=parseFloat(style.lineHeight)||21;
    return {cols:Math.max(20,Math.min(240,Math.floor((el.clientWidth-38)/charWidth))),rows:Math.max(10,Math.min(100,Math.floor((el.clientHeight-34)/line)))};
  }
  function schedulePoll(delay=700) {clearTimeout(pollTimer);if(active()&&!disconnecting)pollTimer=setTimeout(poll,delay);}
  async function poll() {
    if(!active() || disconnecting || pollAbort)return;
    if(selectedOutput() && bufferedLength>=MAX_OUTPUT){$('terminal-state').textContent='输出较多，选择文字期间暂停拉取；取消选择后继续';schedulePoll(1000);return;}
    const current=session,seq=generation,controller=new AbortController();pollAbort=controller;let delay=700;
    try {
      const data=await api('terminals/'+encodeURIComponent(current.id)+'?cursor='+encodeURIComponent(current.cursor ?? 0),'GET',undefined,{signal:controller.signal,timeout:15000});
      if(session!==current || seq!==generation)return;
      if(typeof data.output!=='string' || !['number','string'].includes(typeof data.cursor))throw new Error('终端输出格式异常');
      appendOutput(data.output);current.cursor=data.cursor;errorFor(terminalErrors,'poll',null);
      if(data.closed){current.closed=true;$('terminal-state').textContent='Shell 已结束'+(data.exit_code===undefined || data.exit_code===null?'':' · 退出码 '+String(data.exit_code))+'；可断开后重新连接';updateControls();}
      else $('terminal-state').textContent='已连接 · 输出自动同步';
    } catch(error){if(session===current && seq===generation && !error.cancelled){errorFor(terminalErrors,'poll',error);$('terminal-state').textContent='输出同步中断，正在重试';delay=3000;}}
    finally{if(pollAbort===controller)pollAbort=null;if(session===current && seq===generation)schedulePoll(delay);}
  }
  async function connect(event) {
    event.preventDefault();if(connecting || disconnecting || session)return;
    const id=$('sandbox-id').value.trim();if(!id)return;const selectedBox=sandboxes.find(box=>box.id===id);if(selectionOrigin==='list' && listConnectionReason(selectedBox)){errorFor(globalErrors,'connect',new Error(listConnectionReason(selectedBox)));return;}if(!ready){errorFor(globalErrors,'connect',new Error('先检查火山服务连接，再连接终端'));return;}
    connecting=true;errorFor(globalErrors,'connect',null);$('terminal-state').textContent='正在连接火山沙箱…';updateControls();
    try {
      const size=dimensions(),data=await api('terminals','POST',{sandbox_id:id,...size},{timeout:30000});
      if(typeof data.id!=='string' || !data.id || data.sandbox_id!==id)throw new Error('终端创建回执无效，请核对服务端会话状态');
      generation++;session={id:data.id,sandbox_id:id,cursor:data.cursor ?? 0,closed:false,size};history=[];historyIndex=0;historyDraft='';terminalErrors.clear();errorFor(terminalErrors,'connect',null);
      $('terminal-output').textContent='';bufferedLength=0;$('terminal-sandbox').textContent=id;$('terminal-state').textContent='已连接 · 输出自动同步';$('command').value='';updateControls();$('command').focus();schedulePoll(0);
    } catch(error){errorFor(globalErrors,'connect',error);$('terminal-state').textContent='连接失败 · 未自动重试';}
    finally{connecting=false;updateControls();}
  }
  async function disconnect() {
    if(!session || disconnecting)return;const current=session;disconnecting=true;clearTimeout(pollTimer);pollAbort?.abort();updateControls();
    try {
      await api('terminals/'+encodeURIComponent(current.id),'DELETE',{});if(session!==current)return;
      generation++;session=null;$('terminal-state').textContent='已断开 · 沙箱保留';$('terminal-sandbox').textContent='未连接';terminalErrors.clear();errorFor(terminalErrors,'disconnect',null);toast('终端已断开，沙箱仍保留');
      if(listBusy)listRefreshPending=true;else await loadList();
    } catch(error){errorFor(terminalErrors,'disconnect',error);$('terminal-state').textContent='断开未确认，可重试';}
    finally{disconnecting=false;updateControls();schedulePoll();}
  }
  async function send(data,kind='command') {
    if(!active() || disconnecting || (kind==='command'?inputBusy:interruptBusy))return false;
    const current=session;if(kind==='command')inputBusy=true;else interruptBusy=true;updateControls();
    try {await api('terminals/'+encodeURIComponent(current.id)+'/input','POST',{data});if(session===current)errorFor(terminalErrors,kind,null);return session===current && !current.closed;}
    catch(error){if(session===current)errorFor(terminalErrors,kind,new Error(message(error)+'；输入未自动重发，请核对输出后决定是否重试'));return false;}
    finally{if(kind==='command')inputBusy=false;else interruptBusy=false;updateControls();}
  }
  async function sendCommand(event) {
    event.preventDefault();const command=$('command').value;if(!command.trim())return;
    if(await send(command+'\n')){history.push(command);if(history.length>100)history.shift();historyIndex=history.length;historyDraft='';if($('command').value===command)$('command').value='';$('command').focus();}
  }
  async function resize() {
    if(!active() || disconnecting || resizeBusy)return;const size=dimensions(),current=session;if(size.cols===current.size.cols && size.rows===current.size.rows)return;
    resizeBusy=true;
    try{await api('terminals/'+encodeURIComponent(current.id)+'/resize','POST',size);if(session===current){current.size=size;errorFor(terminalErrors,'resize',null);}}
    catch(error){if(session===current)errorFor(terminalErrors,'resize',new Error('终端尺寸同步失败：'+message(error)));}
    finally{resizeBusy=false;}
  }
  $('refresh-health').addEventListener('click',checkHealth);$('refresh-sandboxes').addEventListener('click',()=>loadList());$('load-more').addEventListener('click',()=>loadList(true));
  $('refresh-templates').addEventListener('click',loadTemplates);$('template-select').addEventListener('change',renderTemplateDetails);$('create-ttl').addEventListener('input',updateCreationControls);$('create-form').addEventListener('submit',createSandbox);$('check-creation').addEventListener('click',()=>checkCreation());$('select-created-id').addEventListener('click',selectCreatedSandbox);
  $('new-creation').addEventListener('click',resetCompletedCreation);
  document.addEventListener('selectionchange',()=>{if(creationHistoryRenderPending&&!selectedCreationHistoryText())renderCreationHistory();});
  $('copy-created-id').addEventListener('click',async()=>{if(!creation?.sandbox_id)return;try{await navigator.clipboard.writeText(creation.sandbox_id);toast('沙箱 ID 已复制');}catch(_){$('created-sandbox-id').focus();$('created-sandbox-id').select();toast('浏览器未允许自动复制；已选中沙箱 ID，请手动复制。');}});
  window.addEventListener('storage',event=>{if(event.key===creationKey||event.key?.startsWith(creationHistoryPrefix)){syncCreationFromStorage();renderCreationHistory();updateCreationControls();}});
  $('sandbox-id').addEventListener('input',()=>{selectionOrigin='manual';const id=$('sandbox-id').value.trim();for(const row of $('sandboxes').children){row.classList.toggle('selected',row.dataset.sandboxId===id);row.querySelector('input').checked=row.dataset.sandboxId===id;}updateControls();});
  $('connect-form').addEventListener('submit',connect);$('disconnect').addEventListener('click',disconnect);$('command-form').addEventListener('submit',sendCommand);$('interrupt').addEventListener('click',()=>send('\u0003','interrupt'));
  $('command').addEventListener('keydown',event=>{
    if(event.ctrlKey && event.key.toLowerCase()==='c' && $('command').selectionStart===$('command').selectionEnd){event.preventDefault();send('\u0003','interrupt');return;}
    if(event.ctrlKey || event.metaKey || event.altKey || (event.key!=='ArrowUp' && event.key!=='ArrowDown') || !history.length)return;
    event.preventDefault();if(historyIndex===history.length)historyDraft=$('command').value;
    historyIndex=event.key==='ArrowUp'?Math.max(0,historyIndex-1):Math.min(history.length,historyIndex+1);$('command').value=historyIndex===history.length?historyDraft:history[historyIndex];$('command').setSelectionRange($('command').value.length,$('command').value.length);
  });
  $('clear').addEventListener('click',()=>{$('terminal-output').textContent='';bufferedLength=0;toast('已清空本地显示，Shell 状态保留');});
  $('copy').addEventListener('click',async()=>{const text=$('terminal-output').textContent;if(!text){toast('暂无输出可复制');return;}try{await navigator.clipboard.writeText(text);toast('终端输出已复制');}catch(_){$('copy-text').value=text;$('copy-fallback').hidden=false;$('copy-text').focus();$('copy-text').select();toast('请在下方文本框手动复制输出');}});
  $('close-copy').addEventListener('click',()=>{$('copy-fallback').hidden=true;$('copy-text').value='';});
  const resizeObserver=new ResizeObserver(()=>{clearTimeout(resizeTimer);resizeTimer=setTimeout(resize,350);});resizeObserver.observe($('terminal-output'));
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)schedulePoll(0);});
  updateControls();restoreCreation();checkHealth();loadList();loadTemplates();
})();
