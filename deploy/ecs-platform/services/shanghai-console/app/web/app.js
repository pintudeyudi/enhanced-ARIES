(() => {
  'use strict';
  const HOST='agentsandbox.cn-east-3.myhuaweicloud.com', ENV='huawei-shanghai-prod', $=id=>document.getElementById(id);
  let env=null, templates=[], selectedJob=null, jobs=[], busy=false, lastRows='';
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const when=v=>v?new Date(v).toLocaleString('zh-CN',{hour12:false}):'—';
  function error(e){$('error').textContent=e.message||String(e);$('error').hidden=false;}
  async function api(path,body){
    const opt={cache:'no-store',credentials:'same-origin',redirect:'error',headers:{}};
    if(body!==undefined){
      if(!$('confirm-production').checked)throw Error('请先确认本页操作发往上海一生产环境。');
      Object.assign(opt,{method:'POST',body:JSON.stringify(body)});
      Object.assign(opt.headers,{'Content-Type':'application/json','X-Aries-Environment':ENV,'X-Aries-Production-Confirm':HOST});
    }
    const response=await fetch('/shanghai/api'+path,opt),data=await response.json();
    if(!response.ok)throw Error(data.error||`HTTP ${response.status}`);
    if(data.environment!==ENV)throw Error('返回的环境身份不一致，已停止处理。');
    return data;
  }
  function view(){
    let key=location.hash.slice(1)||'sandboxes';if(key==='tasks')key='native';
    if(!['benchmarks','sandboxes','native','concurrent','history'].includes(key))key='sandboxes';
    for(const k of ['benchmarks','sandboxes','native','concurrent','history'])$('view-'+k).hidden=k!==key;
    // Environment confirmation is session-local only. Loading a URL, refreshing
    // or returning from another parent menu never submits an operation.
    $('confirm-production').checked=false;controls();
  }
  function controls(){
    const ok=$('confirm-production').checked&&!busy;
    $('create').disabled=!ok||!$('create-template').value;
    $('run-command').disabled=!ok||!env?.capabilities.commands||!$('command-sandbox').value;
    $('start-benchmark').disabled=!ok||!env?.capabilities.benchmarks||!$('benchmark-template').value||!document.querySelector('#cases input:checked');
    for(const button of document.querySelectorAll('[data-delete]'))button.disabled=!ok;
  }
  function templateInfo(which){
    const row=templates.find(t=>t.template_id+':'+t.build_id===$(which+'-template').value);
    $(which+'-template-info').textContent=row?`模板 ${row.template_id} · Build ${row.build_id} · 镜像 ${row.image||'未读取'}`:'';
    controls();
  }
  async function loadTemplates(){
    const data=await api('/templates');templates=data.templates;
    for(const which of ['create','benchmark']){
      const select=$(which+'-template'),old=select.value;
      select.replaceChildren(new Option('请明确选择上海一模板',''));
      for(const t of templates){
        const o=new Option(`${t.name} · ${t.cpu_count??'?'}U/${t.memory_mb? t.memory_mb/1024:'?'}GiB · ${t.image||t.status}`,t.template_id+':'+t.build_id);
        o.disabled=!t.ready;select.add(o);
      }
      if([...select.options].some(o=>o.value===old&&!o.disabled))select.value=old;
      templateInfo(which);
    }
  }
  async function loadSandboxes(){
    const data=await api('/sandboxes');
    $('sandboxes').innerHTML=data.sandboxes.map(s=>`<tr><td><code>${esc(s.id)}</code></td><td><code>${esc(s.template_id)}</code></td><td>${esc(s.state||'unknown')}<span class="muted">${s.owned?(s.connectable?'命令连接已验证':'命令连接未验证'):'其他入口创建 · 只读'}</span></td><td>${esc(s.cpu_count)}U / ${esc((s.memory_mb||0)/1024)}GiB</td><td>${esc(when(s.started_at))}<br>${esc(when(s.expires_at))}</td><td>${s.owned?`<button class="danger" data-delete="${esc(s.id)}" disabled>删除</button>`:'—'}</td></tr>`).join('')||'<tr><td colspan="6">当前没有实例。</td></tr>';
    const select=$('command-sandbox'),old=select.value;select.replaceChildren(new Option('请选择本服务已验证的沙箱',''));
    data.sandboxes.filter(s=>s.owned&&s.connectable).forEach(s=>select.add(new Option(s.id,s.id)));
    if([...select.options].some(o=>o.value===old))select.value=old;
    controls();
  }
  function showResult(id){
    selectedJob=id;const row=jobs.find(j=>j.id===id);if(!row)return;
    $('detail').hidden=false;$('download-result').href='/shanghai/api/jobs/'+encodeURIComponent(id)+'/download';
    const value=JSON.stringify(row,null,2);
    // Never replace selected text while the user copies an output.
    const selection=window.getSelection();
    if(!$('result').contains(selection?.anchorNode)&&$('result').textContent!==value)$('result').textContent=value;
  }
  async function loadJobs(){
    const data=await api('/jobs');jobs=data.jobs;
    const rendered=jobs.map(j=>`<tr><td>${esc(when(j.created_at))}</td><td>${esc(({create:'创建沙箱',delete:'删除沙箱',command:'执行命令',benchmark:'基础性能测试'})[j.kind]||j.kind)}</td><td>${esc(({queued:'等待',running:'执行中',completed:'完成',failed:'失败',needs_attention:'需要检查'})[j.state]||j.state)}<span class="muted">${esc(j.error||j.progress?.message||'')}</span></td><td><code>${esc(j.sandbox_id||'—')}</code></td><td>${j.duration_seconds!=null?Number(j.duration_seconds).toFixed(2)+' s':'—'}</td><td><button data-job="${esc(j.id)}">详情</button> <a href="/shanghai/api/jobs/${encodeURIComponent(j.id)}/download">JSON</a></td></tr>`).join('')||'<tr><td colspan="6">暂无上海一记录。</td></tr>';
    const selection=window.getSelection();
    if(rendered!==lastRows&&!$('jobs').contains(selection?.anchorNode)){$('jobs').innerHTML=rendered;lastRows=rendered;}
    if(selectedJob)showResult(selectedJob);
  }
  async function submit(path,payload){
    busy=true;controls();$('error').hidden=true;
    try{
      const row=await api(path,{request_id:crypto.randomUUID(),...payload});selectedJob=row.id;
      await loadJobs();$('activity').scrollIntoView({behavior:'smooth',block:'start'});
    }catch(e){error(e);}finally{busy=false;controls();}
  }
  function picked(which){const [template_id,build_id]=$(which+'-template').value.split(':');return {template_id,build_id};}
  function bind(id,fn){$(id).addEventListener('click',()=>Promise.resolve().then(fn).catch(error));}
  bind('refresh-create-templates',loadTemplates);bind('refresh-benchmark-templates',loadTemplates);
  bind('refresh-sandboxes',loadSandboxes);bind('refresh-history',loadJobs);bind('refresh-activity',loadJobs);
  bind('create',()=>submit('/sandboxes/create',{...picked('create'),ttl_seconds:Number($('create-ttl').value)}));
  bind('run-command',()=>submit('/commands',{sandbox_id:$('command-sandbox').value,command:$('command').value,timeout_seconds:Number($('command-timeout').value)}));
  bind('start-benchmark',()=>submit('/benchmarks',{...picked('benchmark'),ttl_seconds:3600,
    cases:[...document.querySelectorAll('#cases input:checked')].map(x=>x.value),parameters:{size_mib:Number($('size').value),qd:Number($('qd').value),stream_array_mib:Number($('memory').value),file_count:Number($('files').value),duration_seconds:10}}));
  bind('copy-result',async()=>{await navigator.clipboard.writeText($('result').textContent);$('copy-result').textContent='已复制';setTimeout(()=>$('copy-result').textContent='复制结果',1500);});
  $('confirm-production').addEventListener('change',controls);$('command-sandbox').addEventListener('change',controls);$('cases').addEventListener('change',controls);
  for(const which of ['create','benchmark'])$(which+'-template').addEventListener('change',()=>templateInfo(which));
  $('sandboxes').addEventListener('click',event=>{const id=event.target.closest('[data-delete]')?.dataset.delete;if(id&&confirm('删除上海一沙箱 '+id+'？'))submit('/sandboxes/delete',{sandbox_id:id});});
  $('jobs').addEventListener('click',event=>{const id=event.target.closest('[data-job]')?.dataset.job;if(id)showResult(id);});
  window.addEventListener('hashchange',view);view();
  async function init(){
    env=await api('/environment');$('connection').textContent=env.gateway_url?'独立控制端已连接 · '+env.gateway_url:'独立控制端已连接 · 数据面待配置';
    $('native-reason').textContent=env.reasons.harness;$('concurrent-reason').textContent=env.reasons.concurrent;
    $('benchmark-readiness').textContent=env.reasons.benchmarks||'基础用例已接入。勾选用例并确认生产环境后才执行。';
    $('cases').innerHTML=env.cases.map(c=>`<tr><td><input type="checkbox" value="${esc(c.id)}" ${env.capabilities.benchmarks?'':'disabled'}></td><td>${esc(c.name)}</td><td>${esc(c.description)}<span class="muted">${esc(c.tool)} · ${esc(c.method)}</span></td></tr>`).join('');
    controls();const results=await Promise.allSettled([loadTemplates(),loadSandboxes(),loadJobs()]);for(const r of results)if(r.status==='rejected')error(r.reason);
  }
  init().catch(error);
  window.addEventListener('message',event=>{
    if(event.origin!==location.origin||event.source!==parent||event.data?.type!=='aries-environment-refresh'||event.data.environment!==ENV)return;
    Promise.allSettled([loadTemplates(),loadSandboxes(),loadJobs()]).then(results=>{for(const r of results)if(r.status==='rejected')error(r.reason);});
  });
  // Poll only known outstanding jobs. Neither polling nor navigation performs
  // a mutation, repeats creation, or changes another environment's pending job.
  setInterval(()=>{if(document.visibilityState==='visible'&&jobs.some(j=>['running','queued'].includes(j.state)))loadJobs().catch(error);},3000);
})();
