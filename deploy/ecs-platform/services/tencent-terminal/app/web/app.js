'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const apiBase = new URL('./api/', location.href);
  if (apiBase.origin !== location.origin) throw new Error('API origin mismatch');
  const globalErrors = new Map(), terminalErrors = new Map();
  let ready=false, healthBusy=false, listBusy=false, listRefreshPending=false, nextCursor=null, sandboxes=[], selectionOrigin='manual';
  const reviewing=new Set(), reviewErrors=new Map();
  const creationKey='aries-tencent-creation-v1:'+apiBase.pathname;
  const creationHistoryPrefix=creationKey+':request:',creationQueries=new Set();
  let creationHistorySignature='',creationHistoryRenderPending=false;
  let templates=[],templatesEnabled=false,templatesBusy=false,templateReason='',creation=null,creationBusy=false,creationCheckBusy=false,creationTimer=null,creationPolls=0,creationStorageBlocked=false,pendingCreatedSelection=null;
  const surfacedCreations=new Set();
  let pendingSyncedTemplate=null;
  const templateDeletionKey='aries-tencent-template-deletion-v1:'+apiBase.pathname,deletedTemplates=new Set();
  let templateDeletion=null,templateDeletionTarget=null,templateDeletionBusy=false,templateDeletionCheckBusy=false,templateDeletionTimer=null,templateDeletionPolls=0,templateDeletionStorageBlocked=false,templateTableRenderPending=false,templatesRefreshPending=false,templateDeletionEnabled=false;
  const templateDeletionRejectedBeforeDelete=new Set(['invalid_fields','invalid_identifier','invalid_request_id','template_confirmation_mismatch','tencent_template_deletion_credentials_unavailable','service_stopping','template_deletion_journal_limit','template_deletion_limit','template_creation_in_progress']);
  const deletionKey='aries-tencent-deletion-v1:'+apiBase.pathname,stoppedSandboxes=new Set();
  let deletion=null,deletionTarget=null,deletionBusy=false,deletionCheckBusy=false,deletionTimer=null,deletionPolls=0,deletionStorageBlocked=false,listRenderPending=false;
  const deletionRejectedBeforeStop=new Set(['invalid_fields','invalid_identifier','invalid_request_id','sandbox_confirmation_mismatch','tencent_deletion_credentials_unavailable','service_stopping','deletion_journal_limit','deletion_limit','terminal_opening']);
  // These errors are returned before a Tencent Start request can be sent.
  const creationRejectedBeforeStart=new Set(['invalid_fields','invalid_identifier','invalid_number','invalid_request_id','tencent_template_credentials_unavailable','tencent_template_not_found','tencent_template_not_active','tencent_template_identity_mismatch','creation_journal_limit','creation_limit','service_stopping']);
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
    const url=new URL(path,apiBase);if(url.origin!==location.origin || !url.pathname.startsWith(apiBase.pathname))throw new Error('接口地址不属于当前腾讯服务');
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
  function active() {return session && !session.closed && !deletionBlocks(session.sandbox_id);}
  function validTerminalId(value) {return typeof value==='string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(value);}
  function restorableTerminal(box) {return box?.state==='running'&&box.terminal_state==='running'&&validTerminalId(box.terminal_id);}
  function listConnectionReason(box) {if(box?.id&&stoppedSandboxes.has(box.id))return '已删除（停止并释放），不可连接';if(box?.id&&deletionBlocks(box.id))return '正在删除或删除结果未确认，暂不可连接';if(box?.state==='paused')return '已暂停，暂不能连接';if(box?.terminal_state==='unknown')return '终端状态未确认，列表连接已停用'+(typeof box.terminal_reason==='string'&&box.terminal_reason?'：'+box.terminal_reason.slice(0,500):'；请刷新或检查实例状态');if(box?.terminal_state==='opening')return '终端正在创建，请稍后刷新';if(box?.terminal_state==='running')return restorableTerminal(box)?'':'已有终端标识或沙箱状态未确认，请刷新后核对';if(box?.connectable===false)return '当前实例不可连接，列表连接已停用；请确认实例仍在运行';return '';}
  function updateControls() {
    const locked=connecting || disconnecting || !!session;
    const selectedBox=sandboxes.find(box=>box.id===$('sandbox-id').value.trim());
    const blockedListSelection=selectionOrigin==='list' && !!listConnectionReason(selectedBox) || deletionBlocks($('sandbox-id').value.trim()) || stoppedSandboxes.has($('sandbox-id').value.trim());
    $('connect').disabled=!ready || locked || blockedListSelection || !$('sandbox-id').value.trim();$('connect').title=blockedListSelection?listConnectionReason(selectedBox):'';$('connect').textContent=connecting?'正在连接…':restorableTerminal(selectedBox)?'恢复已有终端':'连接终端';
    $('sandbox-id').disabled=locked;document.querySelectorAll('#sandboxes input').forEach(x=>x.disabled=locked || x.dataset.unavailable==='true');
    $('disconnect').disabled=!session || disconnecting || deletionBlocks(session.sandbox_id);$('disconnect').textContent=disconnecting?'正在断开…':'断开';
    $('command').disabled=!active() || disconnecting;$('send').disabled=!active() || disconnecting || inputBusy;
    $('interrupt').disabled=!active() || disconnecting || interruptBusy;
    $('refresh-health').disabled=healthBusy;$('refresh-sandboxes').disabled=listBusy;$('load-more').disabled=listBusy;
    document.querySelector('.terminal-dot').classList.toggle('connected',!!active());
    document.querySelectorAll('[data-review-terminal]').forEach(button=>{const id=button.dataset.reviewTerminal;button.disabled=reviewing.has(id)||deletionBlocks(button.closest('tr')?.dataset.sandboxId);button.textContent=reviewing.has(id)?'正在复核关闭…':'复核关闭终端';const status=button.parentElement.querySelector('.review-status');status.textContent=reviewErrors.get(id)||'';status.hidden=!reviewErrors.has(id);});
    updateCreationControls();
    updateDeletionControls();
    updateTemplateDeletionControls();
  }
  async function checkHealth() {
    if(healthBusy)return;healthBusy=true;updateControls();
    try {
      const data=await api('health');
      if(data.ok!==true || data.provider!=='tencent')throw new Error('腾讯服务未就绪，或服务标识不匹配；连接入口已停用');
      ready=true;$('health-state').textContent='腾讯服务已就绪';$('endpoint').textContent=typeof data.endpoint==='string'?data.endpoint:'腾讯入口由服务端固定';
      $('health-indicator').className='health-dot ok';errorFor(globalErrors,'health',null);
    } catch(error){ready=false;$('health-state').textContent='腾讯服务连接异常';$('health-indicator').className='health-dot bad';errorFor(globalErrors,'health',error);}
    finally{healthBusy=false;updateControls();}
  }
  function dateText(value) {if(!value)return '—';const d=new Date(value);return Number.isNaN(d.valueOf())?'—':d.toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});}
  function span(text,cls='') {const el=document.createElement('span');el.textContent=text;if(cls)el.className=cls;return el;}
  function templateCreatable(template) {return template?.status==='ACTIVE' && template.creatable===true && !templateDeletionBlocks(template.id) && !deletedTemplates.has(template.id);}
  function operationDone(operation) {return operation && ['running','failed'].includes(operation.state);}
  function validCreation(operation) {return operation && typeof operation.request_id==='string' && /^[A-Za-z0-9_-]{8,128}$/.test(operation.request_id) && typeof operation.template_id==='string' && operation.template_id.length>0 && operation.template_id.length<=256 && Number.isInteger(operation.ttl_seconds) && operation.ttl_seconds>=300 && operation.ttl_seconds<=3600 && ['validating','creating','running','failed','unknown'].includes(operation.state) && (operation.sandbox_id===null || typeof operation.sandbox_id==='string' && operation.sandbox_id.length>0 && operation.sandbox_id.length<=256);}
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
  function creationBlocksNew() {return !!creation&&['validating','creating'].includes(creation.state);}
  function creationQueriesCurrent() {creationCheckBusy=!!creation&&creationQueries.has(creation.request_id);return creationCheckBusy;}
  function creationHistoryRecords() {
    const records=[];for(let i=0;i<localStorage.length;i++){const key=localStorage.key(i);if(key?.startsWith(creationHistoryPrefix)){const record=readCreationRecord(key.slice(creationHistoryPrefix.length));if(record)records.push(record);}}
    if(creation&&!records.some(record=>record.operation.request_id===creation.request_id))records.push({schema:1,operation:creation});
    return records.sort((a,b)=>String(b.archived_at||b.updated_at||b.operation.created_at||'').localeCompare(String(a.archived_at||a.updated_at||a.operation.created_at||'')));
  }
  function unresolvedCreationForTemplate(id) {
    if(creation?.template_id===id&&!operationDone(creation))return true;
    try{return creationHistoryRecords().some(record=>record.operation.template_id===id&&!operationDone(record.operation));}catch(_){return true;}
  }
  function selectedCreationHistoryText() {const selection=window.getSelection();if(!selection||selection.isCollapsed||!selection.rangeCount)return false;for(let i=0;i<selection.rangeCount;i++){try{if(selection.getRangeAt(i).intersectsNode($('creation-history')))return true;}catch(_){}}return false;}
  function renderCreationHistory() {
    if(selectedCreationHistoryText()){creationHistoryRenderPending=true;return;}creationHistoryRenderPending=false;
    let records;try{records=creationHistoryRecords();}catch(error){creationStorageError(error);return;}
    const signature=JSON.stringify([records,creation?.request_id,[...creationQueries]]);if(signature===creationHistorySignature)return;creationHistorySignature=signature;
    const fragment=document.createDocumentFragment(),labels={validating:'正在校验',creating:'创建中',running:'已创建并运行',failed:'未成功',unknown:'结果待确认'};
    for(const record of records){const item=record.operation,tr=document.createElement('tr');tr.dataset.creationRequestId=item.request_id;
      const identity=document.createElement('td');identity.append(span(item.template_name||item.template_id),span('请求 ID：'+item.request_id,'sub'));if(creation?.request_id===item.request_id)identity.append(span('当前请求','sub'));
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
    $('create-sandbox').textContent=creationBusy?'正在提交…':creation&&!creationBlocksNew()?'创建新沙箱':creationBlocksNew()?'等待创建结果':'创建沙箱';
    $('check-creation').disabled=!creation || creation.rejected_before_creation===true || creationBusy || creationCheckBusy;$('check-creation').textContent=creationCheckBusy?'正在查询…':'查询创建状态';
    $('new-creation').hidden=!operationDone(creation);$('new-creation').disabled=creationBusy || creationCheckBusy || creationStorageBlocked;
    $('copy-created-id').disabled=!creation?.sandbox_id;$('select-created-id').disabled=creation?.state!=='running' || !creation?.sandbox_id || stoppedSandboxes.has(creation?.sandbox_id) || deletionBlocks(creation?.sandbox_id) || !!session || connecting || disconnecting;
    const note=stoppedSandboxes.has(creation?.sandbox_id)?'该沙箱已删除（停止并释放），模板仍保留。':creation?.state==='running'?(creation.connectable?'终端入口已核验。':'终端连接能力待确认，可查询创建状态并刷新实例列表。')+(session?'当前终端保持连接；断开后可选择新实例。':'选择实例后，点击下方“连接终端”。'):creation?.sandbox_id?'实例 ID 已返回；运行状态确认前不自动连接。':'';
    if($('creation-terminal-note').textContent!==note)$('creation-terminal-note').textContent=note;
  }
  function renderTemplateDetails() {
    const template=templates.find(item=>item.id===$('template-select').value);$('template-details').hidden=!template;
    if(template){$('template-name').textContent=template.name || '未命名';$('template-id').textContent=template.id;$('template-state').textContent=(template.status || '未知')+' / '+(template.kind || '未提供');$('template-resources').textContent='CPU：'+(template.cpu || '未提供')+' · 内存：'+(template.memory || '未提供');$('template-network').textContent=template.network || '未提供';$('template-terminal').textContent=template.terminal_support==='declared'?'模板已声明终端入口':template.terminal_support==='standard'?'标准模板终端入口':'终端能力待创建后确认';if(!templateCreatable(template))$('template-terminal').textContent+='；当前模板不可创建'+(template.reason?'：'+template.reason:'');}
    updateCreationControls();
  }
  function renderTemplates() {
    const select=$('template-select'),selected=(creationBlocksNew()?creation.template_id:null) || select.value || creation?.template_id || '',old=new Map([...select.options].map(option=>[option.value,option])),fragment=document.createDocumentFragment();
    const placeholder=old.get('') || document.createElement('option');placeholder.value='';placeholder.textContent='请选择模板';fragment.append(placeholder);
    for(const template of templates){const option=old.get(template.id)||document.createElement('option');option.value=template.id;option.textContent=(template.name||'未命名')+' · '+template.id+' · CPU '+(template.cpu||'未提供')+' / 内存 '+(template.memory||'未提供')+(templateCreatable(template)?'':' · '+template.status+'（不可创建）');option.disabled=!templateCreatable(template);fragment.append(option);}
    if(selected&&!templates.some(template=>template.id===selected)){const option=old.get(selected)||document.createElement('option');option.value=selected;option.textContent=selected+' · 当前模板列表未返回';option.disabled=true;fragment.append(option);}
    select.replaceChildren(fragment);select.value=selected;
    const count=templates.filter(templateCreatable).length;$('template-status').textContent=!templatesEnabled?(templateReason || '模板创建入口暂不可用'):count?'已加载 '+templates.length+' 个模板，'+count+' 个可创建。终端能力以创建后的实例核验为准。':'当前没有 ACTIVE 可用模板，请刷新模板或联系管理员检查模板状态。';renderTemplateDetails();renderTemplateManagement();
  }
  async function loadTemplates() {
    if(templatesBusy){templatesRefreshPending=true;return;}templatesBusy=true;updateCreationControls();updateTemplateDeletionControls();
    try {const data=await api('templates');if(data.provider!=='tencent' || typeof data.enabled!=='boolean' || !Array.isArray(data.templates) || data.templates.some(template=>!template||typeof template.id!=='string'||!template.id||typeof template.status!=='string'||typeof template.creatable!=='boolean'))throw new Error('模板列表格式异常');templates=data.templates.filter(template=>!deletedTemplates.has(template.id));templatesEnabled=data.enabled;templateDeletionEnabled=data.deletion_enabled===true;templateReason=typeof data.reason==='string'?data.reason:'';adoptTemplateDeletionFromInventory();renderTemplates();errorFor(globalErrors,'templates',null);}
    catch(error){templatesEnabled=false;templateDeletionEnabled=false;$('template-status').textContent='模板读取失败，已停用创建；保留当前选择，请刷新模板后重试。';templateText('template-management-status','模板读取失败，已停用新的模板删除；原请求仍可查询。');errorFor(globalErrors,'templates',error);}
    finally{templatesBusy=false;updateCreationControls();updateTemplateDeletionControls();if(templatesRefreshPending){templatesRefreshPending=false;loadTemplates();}else applySyncedTemplateSelection();}
  }

  function syncedTemplateResult(message){document.dispatchEvent(new CustomEvent('aries:tencent-synced-template-selected',{detail:{message}}));}
  function applySyncedTemplateSelection(){
    if(!pendingSyncedTemplate||templatesBusy)return;const id=pendingSyncedTemplate;pendingSyncedTemplate=null;
    if(creationBlocksNew()||creationBusy||creationStorageBlocked){syncedTemplateResult('上方创建请求正在提交，提交结束后即可继续选择模板并创建。');return;}
    const template=templates.find(value=>value.id===id);
    if(!templatesEnabled||!templateCreatable(template)){syncedTemplateResult('腾讯当前未返回可创建的此模板；可能仍在准备或已被删除，请刷新模板后重试。');return;}
    $('template-select').value=id;renderTemplateDetails();$('create-heading').scrollIntoView({behavior:'smooth',block:'start'});$('template-select').focus({preventScroll:true});syncedTemplateResult('已选中腾讯模板 '+id+'。请在上方确认存活时间后点击“创建沙箱”；本次只选择模板，未创建实例。');
  }
  document.addEventListener('aries:tencent-select-synced-template',event=>{
    const id=event.detail?.template_id;if(typeof id!=='string'||!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(id))return;
    if(creationBlocksNew()||creationBusy||creationStorageBlocked){syncedTemplateResult('上方创建请求正在提交，提交结束后即可继续选择模板并创建。');return;}
    pendingSyncedTemplate=id;loadTemplates();
  });

  function renderCreation() {
    $('creation-result').hidden=!creation;renderCreationHistory();if(!creation){updateCreationControls();return;}
    const labels={validating:'正在校验模板',creating:'正在创建沙箱',running:'沙箱已创建并运行',failed:'本次创建未成功',unknown:'旧请求结果待确认 · 可主动创建新沙箱'};
    $('creation-result').dataset.state=creation.state;$('creation-state').textContent=stoppedSandboxes.has(creation.sandbox_id)?'此沙箱已删除（停止并释放）':labels[creation.state];$('creation-reason').textContent=(creation.reason||'')+(creation.state==='unknown'?'\n此请求仍保留，不会重发或自动清理。可查询原请求，也可在上方选择模板后主动创建新沙箱；新创建会先保存此记录。':'');$('creation-request-id').textContent=creation.request_id;
    $('created-sandbox').hidden=!creation.sandbox_id;$('created-sandbox-id').value=creation.sandbox_id || '';
    updateCreationControls();
  }
  function scheduleCreationCheck() {clearTimeout(creationTimer);if(creation && ['validating','creating'].includes(creation.state) && !creationBusy && !creationCheckBusy)creationTimer=setTimeout(()=>checkCreation(false),2000);}
  function applyCreationLocked(data,expected) {
    if(!validCreation(data)||!expected||data.request_id!==expected.request_id||data.template_id!==expected.template_id||data.ttl_seconds!==expected.ttl_seconds)throw new Error('创建回执与查询请求不一致，请人工核对；不会自动重新创建');
    // Each response is stored under its own request ID. A late response may never replace another active request.
    const latest=storedCreation();data=writeCreationRecord(data).operation;
    if(latest?.request_id===data.request_id)localStorage.setItem(creationKey,JSON.stringify(data));
    if(creation?.request_id===data.request_id&&latest?.request_id===data.request_id){creation={...data};renderCreation();
      if(creation.state==='running'&&creation.sandbox_id&&!surfacedCreations.has(creation.sandbox_id)){surfacedCreations.add(creation.sandbox_id);if(!session&&!connecting&&!disconnecting)pendingCreatedSelection=creation.sandbox_id;if(listBusy)listRefreshPending=true;else loadList();}}
    else renderCreationHistory();
    renderTemplateManagement();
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
        if(previous&&['validating','creating'].includes(previous.state)){creation=previous;renderCreation();return null;}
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
    catch(error){if(creationRejectedBeforeStart.has(error.code)){try{await applyCreation({...submitted,state:'failed',rejected_before_creation:true,reason:'服务已明确拒绝，尚未向腾讯提交创建：'+message(error)+'。修正或刷新模板后，可点击“新建另一个沙箱”。'},submitted);}catch(storageError){creationStorageError(storageError);}}else await markCreationUnknown('创建请求未得到明确回执：'+message(error)+'。原请求 ID 已保留；不会自动重发，可查询状态。',submitted);}
    finally{creationBusy=false;syncCreationFromStorage();updateCreationControls();scheduleCreationCheck();}
  }
  async function resetCompletedCreation() {
    if(!operationDone(creation)||creationBusy||creationCheckBusy||creationStorageBlocked)return;
    const expected=creation;creationBusy=true;updateCreationControls();
    try{await withCreationStorageLock(()=>{const latest=storedCreation();if(!latest||latest.request_id!==expected.request_id||!operationDone(latest)){creation=latest;return;}archiveCreation(latest);localStorage.removeItem(creationKey);clearTimeout(creationTimer);creation=null;pendingCreatedSelection=null;errorFor(globalErrors,'creation',null);});}
    catch(error){creationStorageError(error);}finally{creationBusy=false;renderCreation();renderTemplateDetails();syncCreationFromStorage();}
  }
  function selectCreatedSandbox() {
    if(creation?.state!=='running'||!creation.sandbox_id||session||connecting||disconnecting||stoppedSandboxes.has(creation.sandbox_id)||deletionBlocks(creation.sandbox_id))return;pendingCreatedSelection=creation.sandbox_id;
    if(sandboxes.some(box=>box.id===pendingCreatedSelection)){applyCreatedSelection();renderList();}else {toast('正在刷新列表以核对新实例；不会自动连接。');if(listBusy)listRefreshPending=true;else loadList();}
  }
  function applyCreatedSelection() {if(pendingCreatedSelection&&!stoppedSandboxes.has(pendingCreatedSelection)&&!deletionBlocks(pendingCreatedSelection)&&!session&&!connecting&&!disconnecting&&sandboxes.some(box=>box.id===pendingCreatedSelection)){$('sandbox-id').value=pendingCreatedSelection;selectionOrigin='list';pendingCreatedSelection=null;}}
  function restoreCreation() {
    try{creation=storedCreation();renderCreationHistory();if(creation){$('create-ttl').value=creation.ttl_seconds;renderTemplates();renderCreation();checkCreation();}}catch(error){creationStorageBlocked=true;errorFor(globalErrors,'creation-storage',error);updateCreationControls();}
  }
  function templateDeletionDone(operation) {return operation && ['deleted','failed'].includes(operation.state);}
  function templateDeletionBlocks(id) {const item=templates.find(row=>row.id===id);return !!(templateDeletion?.template_id===id&&!templateDeletionDone(templateDeletion))||['validating','deleting','unknown'].includes(item?.deletion_state);}
  function templateCanDelete(item) {return !!item&&item.deletable===true&&!deletedTemplates.has(item.id)&&!unresolvedCreationForTemplate(item.id);}
  function validTemplateDeletion(operation) {return operation&&typeof operation.request_id==='string'&&/^[A-Za-z0-9_-]{8,128}$/.test(operation.request_id)&&typeof operation.template_id==='string'&&/^[A-Za-z0-9_-]{1,128}$/.test(operation.template_id)&&['validating','deleting','deleted','failed','unknown'].includes(operation.state)&&!(operation.rejected_before_template_deletion===true&&operation.state!=='failed');}
  function adoptTemplateDeletionFromInventory() {
    if(!templateDeletion?.inventory_recheck||templateDeletion.state!=='unknown'||templateDeletionBusy||templateDeletionCheckBusy)return;
    const item=templates.find(row=>row.id===templateDeletion.template_id),saved={request_id:item?.deletion_id,template_id:item?.id,template_name:item?.name,state:item?.deletion_state};
    if(!validTemplateDeletion(saved)||saved.request_id===templateDeletion.request_id)return;
    templateDeletion=saved;templateDeletionTarget={id:saved.template_id,name:saved.template_name};saveTemplateDeletion();renderTemplateDeletion();checkTemplateDeletion();
  }
  function storedTemplateDeletion() {const raw=localStorage.getItem(templateDeletionKey);if(!raw)return null;let saved;try{saved=JSON.parse(raw);}catch(_){throw new Error('本地模板删除记录无法识别，请管理员核对；已停用新的模板删除操作');}if(!validTemplateDeletion(saved))throw new Error('本地模板删除记录无法识别，请管理员核对；已停用新的模板删除操作');return saved;}
  function saveTemplateDeletion() {try{localStorage.setItem(templateDeletionKey,JSON.stringify(templateDeletion));templateDeletionStorageBlocked=false;errorFor(globalErrors,'template-deletion-storage',null);return true;}catch(_){templateDeletionStorageBlocked=true;errorFor(globalErrors,'template-deletion-storage',new Error('无法保存模板删除请求记录，已阻止新提交；已有请求仍可查询，请保留请求 ID。'));return false;}}
  function templateText(id,value) {const text=String(value??'');if($(id).textContent!==text)$(id).textContent=text;}
  function selectedTemplateText() {const selection=window.getSelection();if(!selection||selection.isCollapsed||!selection.rangeCount)return false;for(let i=0;i<selection.rangeCount;i++){try{if(selection.getRangeAt(i).intersectsNode($('template-management-rows')))return true;}catch(_){}}return false;}
  function updateTemplateDeletionControls() {
    const locked=templateDeletionBusy||templateDeletionCheckBusy,pending=templateDeletion&&!templateDeletionDone(templateDeletion);
    $('refresh-template-management').disabled=templatesBusy;
    document.querySelectorAll('[data-delete-template]').forEach(button=>{const id=button.dataset.deleteTemplate,item=templates.find(row=>row.id===id),existing=templateDeletionBlocks(id);button.disabled=!ready||templatesBusy||locked||templateDeletionStorageBlocked||!!(pending&&templateDeletion.template_id!==id)||!(existing||templateDeletionEnabled&&templateCanDelete(item));const label=existing?'查看删除状态':'删除模板';if(button.textContent!==label)button.textContent=label;});
    $('confirm-template-id').disabled=!!templateDeletion||locked||templateDeletionStorageBlocked;
    const item=templates.find(row=>row.id===templateDeletionTarget?.id);
    $('confirm-template-deletion').disabled=!ready||!templateDeletionEnabled||templatesBusy||!item||!templateCanDelete(item)||templateDeletionBlocks(item?.id)||!!templateDeletion||locked||templateDeletionStorageBlocked||$('confirm-template-id').value!==templateDeletionTarget?.id;
    templateText('confirm-template-deletion',templateDeletionBusy?'正在提交…':'确认删除模板');
    $('cancel-template-deletion').disabled=!!pending||locked;templateText('cancel-template-deletion',templateDeletion?'收起':'取消');
    $('check-template-deletion').disabled=!templateDeletion||locked||templateDeletion.rejected_before_template_deletion===true;templateText('check-template-deletion',templateDeletionCheckBusy?'正在查询…':'查询模板删除状态');
  }
  function renderTemplateManagement() {
    const rows=templates.filter(item=>!deletedTemplates.has(item.id)).slice().sort((a,b)=>a.id.localeCompare(b.id));
    templateText('template-management-status',!templateDeletionEnabled?'模板删除入口暂不可用，请管理员检查认证或服务配置；已有删除请求仍可查询。':'共 '+rows.length+' 个腾讯模板，'+rows.filter(item=>templateCanDelete(item)).length+' 个可申请删除。已隔离模板可删除；提交时会核对关联实例，删除完成后刷新列表和同步配额。');
    $('template-management-empty').hidden=rows.length>0;templateText('template-management-empty','当前没有可展示的腾讯模板。');
    if(selectedTemplateText()){templateTableRenderPending=true;updateTemplateDeletionControls();return;}templateTableRenderPending=false;
    const tbody=$('template-management-rows'),existing=new Map([...tbody.children].map(row=>[row.dataset.templateId,row])),ids=new Set(rows.map(item=>item.id));
    for(const row of [...tbody.children])if(!ids.has(row.dataset.templateId))row.remove();
    rows.forEach((item,index)=>{
      const signature=JSON.stringify([item.name,item.cpu,item.memory,item.status,item.kind,item.deletable,item.deletion_state,item.deletion_id,item.deletion_reason]),old=existing.get(item.id);let row=old;
      if(!row||row.dataset.signature!==signature){const focused=old?.contains(document.activeElement);row=document.createElement('tr');row.dataset.templateId=item.id;row.dataset.signature=signature;
        const title=document.createElement('td'),code=document.createElement('code');code.className='template-id';code.textContent=item.id;title.append(span(item.name||'未命名'),code);
        const resources=document.createElement('td');resources.textContent=(item.cpu||'未提供')+' CPU / '+(item.memory||'未提供');
        const state=document.createElement('td');state.append(span(item.status==='ISOLATED'?'已隔离（ISOLATED）':item.status||'未知'),span(item.kind||'类型未提供','sub'));
        const action=document.createElement('td'),button=document.createElement('button');button.type='button';button.className='button small danger';button.dataset.deleteTemplate=item.id;button.setAttribute('aria-label','删除腾讯模板 '+item.id);button.textContent='删除模板';button.addEventListener('click',()=>openTemplateDeletion(templates.find(value=>value.id===item.id)));action.append(button);
        if(item.deletable!==true&&!['validating','deleting','unknown'].includes(item.deletion_state))action.append(span(item.deletion_reason||'当前模板不支持删除','sub'));
        row.append(title,resources,state,action);if(old){old.replaceWith(row);if(focused)button.focus({preventScroll:true});}
      }
      if(tbody.children[index]!==row)tbody.insertBefore(row,tbody.children[index]||null);
    });updateTemplateDeletionControls();
  }
  function renderTemplateDeletion() {
    $('template-deletion-panel').hidden=!templateDeletionTarget&&!templateDeletion;if($('template-deletion-panel').hidden){updateTemplateDeletionControls();return;}
    templateText('template-deletion-id',templateDeletion?.template_id||templateDeletionTarget?.id);templateText('template-deletion-name',templateDeletion?.template_name||templateDeletionTarget?.name||'未提供名称');$('template-deletion-result').hidden=!templateDeletion;
    if(templateDeletion){const labels={validating:'正在核对目标模板',deleting:'正在删除腾讯模板',deleted:'腾讯模板已删除',failed:'模板删除未完成',unknown:'模板删除结果待确认 · 不会重复提交'};$('template-deletion-result').dataset.state=templateDeletion.state;templateText('template-deletion-state',labels[templateDeletion.state]);templateText('template-deletion-reason',templateDeletion.reason||(templateDeletion.state==='deleted'?'已确认模板不存在。现有沙箱、终端和仓库镜像未执行删除。模板列表及同步配额预览会重新核对。':templateDeletion.state==='unknown'?'请保留请求 ID 并查询同一操作；不会自动再次发送删除。':''));templateText('template-deletion-request-id',templateDeletion.request_id);const blockers=Array.isArray(templateDeletion.blocking_instances)?templateDeletion.blocking_instances.filter(item=>item&&typeof item.sandbox_id==='string').slice(0,100):[];if(blockers.length)templateText('template-deletion-reason',$('template-deletion-reason').textContent+'\n关联实例（未执行停止）：\n'+blockers.map(item=>item.sandbox_id.slice(0,128)+' · '+String(item.state||'状态未明').slice(0,64)).join('\n'));}
    updateTemplateDeletionControls();
  }
  function applyTemplateDeletion(data) {
    if(!validTemplateDeletion(data)||!templateDeletion||data.request_id!==templateDeletion.request_id||data.template_id!==templateDeletion.template_id)throw new Error('模板删除回执与请求或目标不一致，请人工核对；不会重复提交');
    templateDeletion={...data};templateDeletionTarget={id:data.template_id,name:data.template_name||templateDeletionTarget?.name};saveTemplateDeletion();
    const firstDelete=data.state==='deleted'&&!deletedTemplates.has(data.template_id);if(data.state==='deleted'){deletedTemplates.add(data.template_id);templates=templates.filter(item=>item.id!==data.template_id);}else templates=templates.map(item=>item.id===data.template_id?{...item,deletion_id:data.request_id,deletion_state:data.state}:item);
    renderTemplateDeletion();renderTemplates();
    if(firstDelete){loadTemplates();document.dispatchEvent(new CustomEvent('aries:tencent-templates-changed',{detail:{template_id:data.template_id}}));}
  }
  function markTemplateDeletionUnknown(reason) {if(!templateDeletion)return;templateDeletion={...templateDeletion,state:'unknown',reason};saveTemplateDeletion();renderTemplateDeletion();renderTemplates();clearTimeout(templateDeletionTimer);}
  function scheduleTemplateDeletionCheck() {clearTimeout(templateDeletionTimer);if(templateDeletion&&['validating','deleting'].includes(templateDeletion.state)&&!templateDeletionBusy&&!templateDeletionCheckBusy)templateDeletionTimer=setTimeout(()=>checkTemplateDeletion(false),2000);}
  async function checkTemplateDeletion(manual=true) {
    if(!templateDeletion||templateDeletionBusy||templateDeletionCheckBusy||templateDeletion.rejected_before_template_deletion===true)return;if(manual)templateDeletionPolls=0;
    if(!manual&&++templateDeletionPolls>90){markTemplateDeletionUnknown('模板删除等待超过 3 分钟，已停止自动查询。请查询原请求或联系管理员核对，不要重复删除。');return;}
    const rid=templateDeletion.request_id;templateDeletionCheckBusy=true;updateTemplateDeletionControls();
    try{const data=await api('template-deletions/'+encodeURIComponent(rid));if(templateDeletion?.request_id===rid){applyTemplateDeletion(data);errorFor(globalErrors,'template-deletion',null);}}
    catch(error){if(templateDeletion?.request_id===rid)markTemplateDeletionUnknown('模板删除状态未确认：'+message(error)+'。请查询原请求，不要重新提交。');}
    finally{templateDeletionCheckBusy=false;updateControls();scheduleTemplateDeletionCheck();}
  }
  function openTemplateDeletion(item) {
    if(!item||templateDeletionBusy||templateDeletionCheckBusy||templateDeletionStorageBlocked)return;
    if(templateDeletion&&!templateDeletionDone(templateDeletion)){if(templateDeletion.template_id!==item.id){toast('请先核对当前模板删除请求');return;}renderTemplateDeletion();$('template-deletion-panel').scrollIntoView({block:'center'});return;}
    if(['validating','deleting','unknown'].includes(item.deletion_state)){
      const saved={request_id:item.deletion_id,template_id:item.id,template_name:item.name,state:item.deletion_state};if(!validTemplateDeletion(saved)){toast('模板删除请求 ID 未核实，请刷新或联系管理员');return;}templateDeletion=saved;templateDeletionTarget={id:item.id,name:item.name};saveTemplateDeletion();renderTemplateDeletion();checkTemplateDeletion();return;
    }
    if(!templateDeletionEnabled||!templateCanDelete(item))return;clearTimeout(templateDeletionTimer);templateDeletion=null;templateDeletionTarget={id:item.id,name:item.name};$('confirm-template-id').value='';errorFor(globalErrors,'template-deletion',null);renderTemplateDeletion();$('template-deletion-panel').scrollIntoView({block:'center'});$('confirm-template-id').focus();
  }
  async function deleteTemplate(event) {
    event.preventDefault();const target=templateDeletionTarget,item=templates.find(row=>row.id===target?.id);
    if(!ready||!templateDeletionEnabled||templatesBusy||!item||!templateCanDelete(item)||templateDeletionBlocks(item.id)||templateDeletion||templateDeletionBusy||templateDeletionCheckBusy||templateDeletionStorageBlocked||$('confirm-template-id').value!==target.id)return;
    try{const saved=storedTemplateDeletion();if(saved&&!templateDeletionDone(saved)){templateDeletion=saved;templateDeletionTarget={id:saved.template_id,name:saved.template_name};renderTemplateDeletion();renderTemplates();checkTemplateDeletion();return;}}catch(error){templateDeletionStorageBlocked=true;errorFor(globalErrors,'template-deletion-storage',error);updateTemplateDeletionControls();return;}
    let rid;try{rid=crypto.randomUUID();}catch(_){errorFor(globalErrors,'template-deletion',new Error('无法生成安全请求 ID，模板删除未提交'));return;}
    templateDeletion={request_id:rid,template_id:target.id,template_name:target.name,state:'validating',reason:'正在提交一次模板删除请求'};if(!saveTemplateDeletion()){templateDeletion=null;renderTemplateDeletion();return;}
    templateDeletionBusy=true;templateDeletionPolls=0;errorFor(globalErrors,'template-deletion',null);renderTemplateDeletion();renderTemplates();
    try{applyTemplateDeletion(await api('template-deletions','POST',{template_id:target.id,confirm_template_id:$('confirm-template-id').value,request_id:rid},{timeout:30000}));}
    catch(error){if(templateDeletionRejectedBeforeDelete.has(error.code)){templateDeletion={...templateDeletion,state:'failed',rejected_before_template_deletion:true,reason:'服务已明确拒绝，未向腾讯提交本次模板删除：'+message(error)+'。可收起后重新核对。'};saveTemplateDeletion();renderTemplateDeletion();renderTemplates();}else{if(['template_deletion_in_progress','template_already_deleted'].includes(error.code))templateDeletion.inventory_recheck=true;markTemplateDeletionUnknown('模板删除请求没有明确回执：'+message(error)+'。正在保留并核对原操作；不会重新提交。');}}
    finally{templateDeletionBusy=false;updateControls();scheduleTemplateDeletionCheck();if(templateDeletion?.inventory_recheck)loadTemplates();}
  }
  function restoreTemplateDeletion() {try{templateDeletion=storedTemplateDeletion();if(templateDeletion){templateDeletionTarget={id:templateDeletion.template_id,name:templateDeletion.template_name};if(templateDeletion.state==='deleted')deletedTemplates.add(templateDeletion.template_id);renderTemplateDeletion();checkTemplateDeletion();}}catch(error){templateDeletionStorageBlocked=true;errorFor(globalErrors,'template-deletion-storage',error);updateTemplateDeletionControls();}}
  function deletionDone(operation) {return operation && ['stopped','failed'].includes(operation.state);}
  function deletionBlocks(sid) {if(!sid)return false;const box=sandboxes.find(item=>item.id===sid);return !!(deletion?.sandbox_id===sid&&!deletionDone(deletion)) || ['validating','stopping','unknown'].includes(box?.deletion_state);}
  function validDeletion(operation) {return operation && typeof operation.request_id==='string' && /^[A-Za-z0-9_-]{8,128}$/.test(operation.request_id) && typeof operation.sandbox_id==='string' && /^[A-Za-z0-9_-]{1,128}$/.test(operation.sandbox_id) && ['validating','stopping','stopped','failed','unknown'].includes(operation.state);}
  function storedDeletion() {const raw=localStorage.getItem(deletionKey);if(!raw)return null;const saved=JSON.parse(raw);if(!validDeletion(saved))throw new Error('本地删除记录无法识别；请管理员核对，暂不可发起新的删除');return saved;}
  function saveDeletion() {try{localStorage.setItem(deletionKey,JSON.stringify(deletion));deletionStorageBlocked=false;errorFor(globalErrors,'deletion-storage',null);return true;}catch(_){deletionStorageBlocked=true;errorFor(globalErrors,'deletion-storage',new Error('浏览器无法保存删除请求记录，已阻止新提交；已有请求仍可查询，请保留请求 ID。'));return false;}}
  function deletionText(id,text) {if($(id).textContent!==text)$(id).textContent=text;}
  function updateDeletionControls() {
    const pending=!!deletion&&!deletionDone(deletion),locked=deletionBusy||deletionCheckBusy;
    document.querySelectorAll('[data-delete-sandbox]').forEach(button=>{const sid=button.dataset.deleteSandbox,box=sandboxes.find(item=>item.id===sid),existing=['validating','stopping','unknown'].includes(box?.deletion_state);button.disabled=deletionStorageBlocked||locked||connecting||disconnecting||(pending&&deletion.sandbox_id!==sid)||(existing&&!box.deletion_id&&!deletion)||stoppedSandboxes.has(sid);const label=existing||pending&&deletion.sandbox_id===sid?'查看删除状态':'删除';if(button.textContent!==label)button.textContent=label;});
    $('confirm-sandbox-id').disabled=!!deletion||locked||deletionStorageBlocked;
    $('confirm-deletion').disabled=!ready||!deletionTarget||!!deletion||locked||deletionStorageBlocked||connecting||disconnecting||$('confirm-sandbox-id').value!==deletionTarget;
    deletionText('confirm-deletion',deletionBusy?'正在提交…':'确认删除并释放');
    $('cancel-deletion').disabled=pending||locked;deletionText('cancel-deletion',deletion?'收起':'取消');
    $('check-deletion').disabled=!deletion||locked||deletion.rejected_before_deletion===true;deletionText('check-deletion',deletionCheckBusy?'正在查询…':'查询删除状态');
  }
  function renderDeletion() {
    $('deletion-panel').hidden=!deletionTarget&&!deletion;if($('deletion-panel').hidden){updateDeletionControls();return;}
    deletionText('deletion-sandbox-id',deletion?.sandbox_id||deletionTarget);$('deletion-result').hidden=!deletion;
    if(deletion){const labels={validating:'正在核对删除目标',stopping:'正在停止并释放沙箱',stopped:'沙箱已停止并释放，无法恢复',failed:'删除未完成',unknown:'删除结果待确认 · 不会重复提交'};$('deletion-result').dataset.state=deletion.state;deletionText('deletion-state',labels[deletion.state]);deletionText('deletion-reason',deletion.reason || (deletion.state==='unknown'?'保留此请求 ID 并查询原操作；确认结果前已停用目标沙箱的连接与输入。':deletion.state==='stopped'?'目标沙箱的文件和进程已不可用，模板保留；平台历史记录可能仍可查询。':''));deletionText('deletion-request-id',deletion.request_id);}
    updateDeletionControls();
  }
  function pauseDeletedTarget() {if(session&&deletionBlocks(session.sandbox_id)){clearTimeout(pollTimer);pollAbort?.abort();deletionText('terminal-state','目标沙箱删除状态核对中，已暂停输入和输出同步');}updateControls();}
  function closeDeletedTarget(operation) {
    if(!session||session.sandbox_id!==operation.sandbox_id||!(operation.terminal_closed===true||operation.state==='stopped'))return;
    clearTimeout(pollTimer);pollAbort?.abort();generation++;session=null;terminalErrors.clear();errorFor(terminalErrors,'deletion',null);$('terminal-sandbox').textContent='未连接';$('terminal-state').textContent=operation.state==='stopped'?'沙箱已停止并释放，终端已关闭':'目标终端已关闭；沙箱删除结果请查看上方记录';
  }
  function applyDeletion(data) {
    if(!validDeletion(data)||!deletion||data.request_id!==deletion.request_id||data.sandbox_id!==deletion.sandbox_id)throw new Error('删除回执与当前目标不一致，请人工核对；不会重复提交');
    deletion={...data};deletionTarget=deletion.sandbox_id;saveDeletion();
    sandboxes=sandboxes.map(box=>box.id===deletion.sandbox_id?{...box,deletion_id:deletion.request_id,deletion_state:deletion.state,...(deletion.state==='stopped'?{state:'stopped',connectable:false,terminal_state:'closed'}:{})}:box);
    const firstStop=deletion.state==='stopped'&&!stoppedSandboxes.has(deletion.sandbox_id);if(deletion.state==='stopped')stoppedSandboxes.add(deletion.sandbox_id);
    closeDeletedTarget(deletion);renderDeletion();pauseDeletedTarget();
    if(firstStop){if(pendingCreatedSelection===deletion.sandbox_id)pendingCreatedSelection=null;renderCreation();renderList();if(listBusy)listRefreshPending=true;else loadList();}
    if(deletion.state==='failed'){schedulePoll(0);updateControls();}
  }
  function markDeletionUnknown(reason) {if(!deletion)return;deletion={...deletion,state:'unknown',reason};saveDeletion();renderDeletion();pauseDeletedTarget();clearTimeout(deletionTimer);}
  function scheduleDeletionCheck() {clearTimeout(deletionTimer);if(deletion&&['validating','stopping'].includes(deletion.state)&&!deletionBusy&&!deletionCheckBusy)deletionTimer=setTimeout(()=>checkDeletion(false),2000);}
  async function checkDeletion(manual=true) {
    if(!deletion||deletionBusy||deletionCheckBusy||deletion.rejected_before_deletion===true)return;if(manual)deletionPolls=0;
    if(!manual&&++deletionPolls>90){markDeletionUnknown('等待超过 3 分钟，已停止自动查询。请查询同一请求或联系管理员核对，不要重复删除。');return;}
    const rid=deletion.request_id;deletionCheckBusy=true;updateDeletionControls();
    try{const data=await api('sandbox-deletions/'+encodeURIComponent(rid));if(deletion?.request_id===rid){applyDeletion(data);errorFor(globalErrors,'deletion',null);}}
    catch(error){if(deletion?.request_id===rid)markDeletionUnknown('删除状态暂未确认：'+message(error)+'。保留原请求 ID，请稍后查询；不会重新发送停止请求。');}
    finally{deletionCheckBusy=false;updateControls();scheduleDeletionCheck();}
  }
  function openDeletion(box) {
    if(deletionBusy||deletionCheckBusy||connecting||disconnecting||deletionStorageBlocked||stoppedSandboxes.has(box.id))return;
    if(deletion&&!deletionDone(deletion)){if(deletion.sandbox_id!==box.id){toast('请先核对当前删除请求的结果');return;}renderDeletion();$('deletion-panel').scrollIntoView({block:'center'});return;}
    if(['validating','stopping','unknown'].includes(box.deletion_state)){
      const saved={request_id:box.deletion_id,sandbox_id:box.id,state:box.deletion_state};if(!validDeletion(saved)){toast('删除请求 ID 尚未核实，请刷新列表或联系管理员');return;}deletion=saved;deletionTarget=box.id;saveDeletion();renderDeletion();pauseDeletedTarget();checkDeletion();return;
    }
    if(!['running','paused'].includes(box.state))return;clearTimeout(deletionTimer);deletion=null;deletionTarget=box.id;$('confirm-sandbox-id').value='';errorFor(globalErrors,'deletion',null);renderDeletion();$('deletion-panel').scrollIntoView({block:'center'});$('confirm-sandbox-id').focus();
  }
  async function deleteSandbox(event) {
    event.preventDefault();if(!ready||!deletionTarget||deletion||deletionBusy||deletionCheckBusy||deletionStorageBlocked||connecting||disconnecting||$('confirm-sandbox-id').value!==deletionTarget)return;
    const box=sandboxes.find(item=>item.id===deletionTarget);if(!box||!['running','paused'].includes(box.state)||deletionBlocks(box.id)||stoppedSandboxes.has(box.id)){errorFor(globalErrors,'deletion',new Error('目标当前状态不允许发起新的删除，请刷新列表核对'));return;}
    try{const saved=storedDeletion();if(saved&&!deletionDone(saved)){deletion=saved;deletionTarget=saved.sandbox_id;renderDeletion();pauseDeletedTarget();checkDeletion();return;}}catch(error){deletionStorageBlocked=true;errorFor(globalErrors,'deletion-storage',error);updateControls();return;}
    let rid;try{rid=crypto.randomUUID();}catch(_){errorFor(globalErrors,'deletion',new Error('无法生成安全请求 ID，删除未提交'));return;}
    deletion={request_id:rid,sandbox_id:deletionTarget,state:'validating',terminal_closed:false,reason:'正在提交一次删除请求'};if(!saveDeletion()){deletion=null;renderDeletion();return;}
    deletionBusy=true;deletionPolls=0;errorFor(globalErrors,'deletion',null);renderDeletion();pauseDeletedTarget();
    try{applyDeletion(await api('sandbox-deletions','POST',{sandbox_id:deletion.sandbox_id,confirm_sandbox_id:$('confirm-sandbox-id').value,request_id:rid},{timeout:30000}));}
    catch(error){if(deletionRejectedBeforeStop.has(error.code)){deletion={...deletion,state:'failed',rejected_before_deletion:true,reason:'服务已明确拒绝，尚未向腾讯提交停止：'+message(error)+'。可收起后重新选择目标核对。'};saveDeletion();renderDeletion();schedulePoll(0);}else markDeletionUnknown('删除请求未得到明确回执：'+message(error)+'。请查询原请求，不要重新提交。');}
    finally{deletionBusy=false;updateControls();scheduleDeletionCheck();}
  }
  function restoreDeletion() {try{deletion=storedDeletion();if(deletion){deletionTarget=deletion.sandbox_id;if(deletion.state==='stopped')stoppedSandboxes.add(deletion.sandbox_id);renderDeletion();pauseDeletedTarget();checkDeletion();}}catch(error){deletionStorageBlocked=true;errorFor(globalErrors,'deletion-storage',error);updateControls();}}
  function selectedSandboxText() {const selection=window.getSelection();if(!selection||selection.isCollapsed||!selection.rangeCount)return false;for(let i=0;i<selection.rangeCount;i++){try{if(selection.getRangeAt(i).intersectsNode($('sandboxes')))return true;}catch(_){}}return false;}
  function renderList() {
    if(selectedSandboxText()){listRenderPending=true;updateControls();return;}listRenderPending=false;
    const frag=document.createDocumentFragment(),target=$('sandbox-id').value.trim();
    for(const box of sandboxes){
      const tr=document.createElement('tr');tr.classList.toggle('selected',target===box.id);tr.dataset.sandboxId=box.id;
      const pick=document.createElement('td'),radio=document.createElement('input');radio.type='radio';radio.name='sandbox-choice';radio.value=box.id;radio.checked=target===box.id;radio.setAttribute('aria-label','选择腾讯沙箱 '+box.id);const reason=listConnectionReason(box);radio.dataset.unavailable=reason?'true':'false';radio.title=reason;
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
      const time=document.createElement('td');time.append(span(dateText(box.started_at)),span('到期 '+dateText(box.end_at),'sub'));
      const management=document.createElement('td');if(['running','paused'].includes(box.state)||['validating','stopping','unknown'].includes(box.deletion_state)){const button=document.createElement('button');button.type='button';button.className='button small danger';button.dataset.deleteSandbox=box.id;button.textContent='删除';button.setAttribute('aria-label','删除腾讯沙箱 '+box.id);button.addEventListener('click',()=>openDeletion(sandboxes.find(item=>item.id===box.id)||box));management.append(button);}else management.append(span(stoppedSandboxes.has(box.id)?'已停止并释放':'—','sub'));tr.append(pick,id,template,info,time,management);frag.append(tr);
    }
    $('sandboxes').replaceChildren(frag);$('list-empty').hidden=sandboxes.length>0;$('list-empty').textContent='当前列表没有实例，可刷新或直接输入腾讯沙箱 ID。';
    $('sandbox-count').textContent='已加载 '+sandboxes.length+' 个实例';$('load-more').hidden=!nextCursor;updateControls();
  }
  async function loadList(more=false) {
    if(listBusy || (more&&!nextCursor))return;listBusy=true;updateControls();$('sandbox-count').textContent=more?'正在加载更多…':'正在刷新实例…';
    try {
      const data=await api('sandboxes'+(more?'?cursor='+encodeURIComponent(nextCursor):''));
      if(!Array.isArray(data.sandboxes))throw new Error('实例列表格式异常');
      const seen=new Map((more?sandboxes:[]).map(x=>[x.id,x]));
      for(const box of data.sandboxes){if(!box || typeof box.id!=='string' || !box.id)throw new Error('实例记录缺少 ID');if(box.deletion_state==='stopped')stoppedSandboxes.add(box.id);seen.set(box.id,stoppedSandboxes.has(box.id)?{...box,state:'stopped',connectable:false,terminal_state:'closed'}:box);}
      sandboxes=[...seen.values()];nextCursor=typeof data.next_cursor==='string'&&data.next_cursor?data.next_cursor:null;if(session&&stoppedSandboxes.has(session.sandbox_id))closeDeletedTarget({sandbox_id:session.sandbox_id,state:'stopped'});applyCreatedSelection();renderList();pauseDeletedTarget();errorFor(globalErrors,'list',null);
    } catch(error){errorFor(globalErrors,'list',error);$('sandbox-count').textContent='列表读取失败 · 保留已加载 '+sandboxes.length+' 个实例';if(!sandboxes.length)$('list-empty').textContent='暂时无法读取列表；检查服务后可重试。';}
    finally{listBusy=false;updateControls();if(listRefreshPending){listRefreshPending=false;loadList();}}
  }
  async function reviewTerminal(box) {
    const id=box.terminal_id;if(box.terminal_state!=='unknown' || !validTerminalId(id) || reviewing.has(id) || deletionBlocks(box.id))return;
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
    const id=$('sandbox-id').value.trim();if(!id)return;if(deletionBlocks(id)||stoppedSandboxes.has(id)){errorFor(globalErrors,'connect',new Error('该沙箱正在删除、删除结果待确认或已停止释放，不能连接'));return;}const selectedBox=sandboxes.find(box=>box.id===id);if(selectionOrigin==='list' && listConnectionReason(selectedBox)){errorFor(globalErrors,'connect',new Error(listConnectionReason(selectedBox)));return;}if(!ready){errorFor(globalErrors,'connect',new Error('先检查腾讯服务连接，再连接终端'));return;}
    connecting=true;errorFor(globalErrors,'connect',null);$('terminal-state').textContent='正在连接腾讯沙箱…';updateControls();
    try {
      const size=dimensions(),data=await api('terminals','POST',{sandbox_id:id,...size},{timeout:30000});
      if(typeof data.id!=='string' || !data.id || data.sandbox_id!==id)throw new Error('终端创建回执无效，请核对服务端会话状态');
      generation++;session={id:data.id,sandbox_id:id,cursor:data.cursor ?? 0,closed:false,size};history=[];historyIndex=0;historyDraft='';terminalErrors.clear();errorFor(terminalErrors,'connect',null);
      $('terminal-output').textContent='';bufferedLength=0;$('terminal-sandbox').textContent=id;$('terminal-state').textContent='已连接 · 输出自动同步';$('command').value='';updateControls();$('command').focus();schedulePoll(0);
    } catch(error){errorFor(globalErrors,'connect',error);$('terminal-state').textContent='连接失败 · 未自动重试';}
    finally{connecting=false;updateControls();}
  }
  async function disconnect() {
    if(!session || disconnecting || deletionBlocks(session.sandbox_id))return;const current=session;disconnecting=true;clearTimeout(pollTimer);pollAbort?.abort();updateControls();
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
  $('refresh-template-management').addEventListener('click',loadTemplates);$('confirm-template-id').addEventListener('input',updateTemplateDeletionControls);$('template-delete-form').addEventListener('submit',deleteTemplate);$('check-template-deletion').addEventListener('click',()=>checkTemplateDeletion());
  $('cancel-template-deletion').addEventListener('click',()=>{if(templateDeletionBusy||templateDeletionCheckBusy||templateDeletion&&!templateDeletionDone(templateDeletion))return;clearTimeout(templateDeletionTimer);templateDeletion=null;templateDeletionTarget=null;$('confirm-template-id').value='';renderTemplateDeletion();updateControls();});
  document.addEventListener('selectionchange',()=>{if(templateTableRenderPending&&!selectedTemplateText())renderTemplateManagement();});
  window.addEventListener('storage',event=>{if(event.key!==templateDeletionKey||templateDeletionBusy||templateDeletionCheckBusy)return;try{const saved=storedTemplateDeletion();if(saved&&(!templateDeletion||saved.request_id!==templateDeletion.request_id)){templateDeletion=saved;templateDeletionTarget={id:saved.template_id,name:saved.template_name};if(saved.state==='deleted')deletedTemplates.add(saved.template_id);renderTemplateDeletion();renderTemplates();checkTemplateDeletion();}}catch(error){templateDeletionStorageBlocked=true;errorFor(globalErrors,'template-deletion-storage',error);updateTemplateDeletionControls();}});
  $('confirm-sandbox-id').addEventListener('input',updateDeletionControls);$('delete-form').addEventListener('submit',deleteSandbox);$('check-deletion').addEventListener('click',()=>checkDeletion());
  $('cancel-deletion').addEventListener('click',()=>{if(deletionBusy||deletionCheckBusy||deletion&&!deletionDone(deletion))return;clearTimeout(deletionTimer);deletion=null;deletionTarget=null;$('confirm-sandbox-id').value='';renderDeletion();updateControls();});
  document.addEventListener('selectionchange',()=>{if(listRenderPending&&!selectedSandboxText())renderList();});
  window.addEventListener('storage',event=>{if(event.key!==deletionKey||deletionBusy||deletionCheckBusy)return;try{const saved=storedDeletion();if(saved&&(!deletion||saved.request_id!==deletion.request_id)){deletion=saved;deletionTarget=saved.sandbox_id;if(saved.state==='stopped')stoppedSandboxes.add(saved.sandbox_id);renderDeletion();pauseDeletedTarget();checkDeletion();}}catch(error){deletionStorageBlocked=true;errorFor(globalErrors,'deletion-storage',error);updateControls();}});
  $('refresh-templates').addEventListener('click',loadTemplates);$('template-select').addEventListener('change',renderTemplateDetails);$('create-ttl').addEventListener('input',updateCreationControls);$('create-form').addEventListener('submit',createSandbox);$('check-creation').addEventListener('click',()=>checkCreation());$('select-created-id').addEventListener('click',selectCreatedSandbox);
  $('new-creation').addEventListener('click',resetCompletedCreation);
  document.addEventListener('selectionchange',()=>{if(creationHistoryRenderPending&&!selectedCreationHistoryText())renderCreationHistory();});
  $('copy-created-id').addEventListener('click',async()=>{if(!creation?.sandbox_id)return;try{await navigator.clipboard.writeText(creation.sandbox_id);toast('沙箱 ID 已复制');}catch(_){$('created-sandbox-id').focus();$('created-sandbox-id').select();toast('浏览器未允许自动复制；已选中沙箱 ID，请手动复制。');}});
  window.addEventListener('storage',event=>{if(event.key===creationKey||event.key?.startsWith(creationHistoryPrefix)){syncCreationFromStorage();renderCreationHistory();updateCreationControls();renderTemplateManagement();}});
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
  updateControls();restoreTemplateDeletion();restoreDeletion();restoreCreation();checkHealth();loadList();loadTemplates();
})();
