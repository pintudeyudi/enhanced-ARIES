/* ARIES Console — no task starts until the user submits the launch form. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const basePath = window.location.pathname.replace(/\/index\.html$/, '/').replace(/\/?$/, '/');
  const apiBase = `${basePath}api`;
  const state = { data: null, online: false, selectedId: '', filtersInitialized: false, loading: false, launching: false, detailId: null, detailRun: null, detailLoading: false, logOffset: 0, logText: '', search: '', cancelling: false, customProfileId: '', customTemplateId: '', customTemplateEdited: false, templateCategory: 'all', previousDraft: null, reportId: null, report: null, reportLoading: false, toolSort: 'native_duration_ns' };
  const terminalStatuses = new Set(['succeeded', 'success', 'completed', 'passed', 'failed', 'error', 'cancelled', 'canceled', 'interrupted', 'aborted', 'timed_out', 'timeout']);
  const replay = { sourceId: null, evidence: null, loading: false, submitting: false, requestId: null, attempted: false, revision: 0 };
  const statusMap = {
    queued: ['排队中', 'neutral'], pending: ['待启动', 'neutral'], preparing: ['准备中', 'running'], starting: ['启动中', 'running'], running: ['运行中', 'running'], scoring: ['评分中', 'running'], cleaning: ['清理中', 'running'], cleanup: ['清理中', 'running'], cancelling: ['正在取消', 'warning'], canceling: ['正在取消', 'warning'], needs_attention: ['需要处理', 'warning'], 'assumed-unverified': ['未验证（按假设运行）', 'warning'], 'assumed-huawei-verifier-egress-unverified': ['未验证（按假设运行）', 'warning'],
    succeeded: ['成功', 'success'], success: ['成功', 'success'], completed: ['执行完成', 'neutral'], passed: ['通过', 'success'], failed: ['失败', 'error'], error: ['错误', 'error'], cancelled: ['已取消', 'neutral'], canceled: ['已取消', 'neutral'], interrupted: ['已中断', 'warning'], aborted: ['已终止', 'warning'], timed_out: ['超时', 'error'], timeout: ['超时', 'error'], skipped: ['已跳过', 'neutral'], unknown: ['未知', 'neutral'], ready: ['就绪', 'success'], not_started: ['未开始', 'neutral'], deleted: ['已删除', 'success'], verified: ['已验证', 'success'], unverified: ['未验证', 'warning'], unavailable: ['不可用', 'warning'], healthy: ['正常', 'success'], observation_only: ['仅记录执行', 'neutral'], not_scored: ['未自动评分', 'neutral'], not_enabled: ['未启用评分', 'neutral'], not_needed: ['无需执行', 'neutral'], not_run: ['未执行', 'neutral']
  };
  const icons = {
    play: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m9 5 11 7-11 7z"/></svg>',
    replay: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 10a8 8 0 1 1 2 8M4 4v6h6"/><path d="m11 8 5 4-5 4z"/></svg>',
    clock: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 7v5l3 2"/></svg>',
    tape: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="3"/><circle cx="8" cy="11" r="2"/><circle cx="16" cy="11" r="2"/><path d="M8 13h8m-9 6 1-3h8l1 3"/></svg>',
    box: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 9 5-9 5-9-5zM3 8v9l9 5 9-5V8m-9 5v9"/></svg>'
  };

  function esc(value) { return String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }
  function valueText(value, fallback = '未提供') {
    if (value === null || value === undefined || value === '') return fallback;
    if (typeof value === 'object') return JSON.stringify(value);
    return String(value);
  }
  function statusInfo(status) { const raw = String(status || 'unknown').toLowerCase(); return statusMap[raw] || [String(status || '未知'), 'neutral']; }
  function badge(status) { const [label, cls] = statusInfo(status); return `<span class="badge ${cls}" title="${esc(status || 'unknown')}">${esc(label)}</span>`; }
  function checkBadge(status) { return status === 'pending' ? '<span class="badge neutral" title="pending">尚未验收</span>' : badge(status); }
  function isTerminal(run) { return Boolean(run && terminalStatuses.has(String(run.status || '').toLowerCase())); }
  function isReplay(profile) { return /replay|回放|strict|workload/.test(String(profile?.mode || '').toLowerCase()) && !/record/.test(String(profile?.mode || '').toLowerCase()); }
  function usesModel(profile) { if (typeof profile?.calls_real_model === 'boolean') return profile.calls_real_model; if (typeof profile?.uses_real_model === 'boolean') return profile.uses_real_model; return !isReplay(profile); }
  function providerLabel(v) { const raw = String(v || ''); if (/agentsphere|huawei|华为/i.test(raw)) return '华为云 AgentSphere'; if (/e2b/i.test(raw)) return 'E2B'; return raw || '未提供'; }
  function modeLabel(v) { return ({ record: '真实模型 · 录制', recording: '真实模型 · 录制', live: '真实模型运行', replay: 'Tape 回放', strict: 'Strict 回放', workload: 'Workload 回放', 'replay-strict': 'Strict 回放', 'replay-workload': 'Workload 回放', 'replay_zero': 'Zero 回放', 'replay-recorded': 'Recorded 回放' })[v] || valueText(v); }
  function workloadLabel(v) { return ({ 'merge-ranges-portable-v1': '区间合并 · 短任务', 'llm-development-pptx-v1': 'PPT 制作 · 长任务', 'pptx': 'PPT 制作', 'merge-ranges': '区间合并' })[v] || valueText(v); }
  function harnessLabel(v) { return /jiuwen/i.test(String(v)) ? 'Jiuwen' : valueText(v); }
  function formatDate(v, short = false) { if (!v) return '—'; const d = new Date(v); if (Number.isNaN(d.getTime())) return String(v); return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', ...(short ? { month: '2-digit', day: '2-digit' } : { year: 'numeric', month: '2-digit', day: '2-digit' }), hour: '2-digit', minute: '2-digit', hour12: false }).format(d); }
  function duration(seconds) { const n = Number(seconds); if (seconds == null || !Number.isFinite(n)) return '—'; if (n < 1 && n > 0) return `${Math.round(n * 1000)} ms`; if (n < 60) return `${n.toFixed(n < 10 ? 2 : 1)} 秒`; const m = Math.floor(n / 60); return `${m} 分 ${Math.floor(n % 60)} 秒`; }
  function runDuration(run) { return run?.progress?.elapsed_seconds ?? run?.elapsed_seconds ?? run?.duration_seconds ?? (run?.duration_ns != null ? run.duration_ns / 1e9 : null); }
  function profileById(id) { return (state.data?.profiles || []).find(p => String(p.id) === String(id)); }
  function customProfiles() { return (state.data?.profiles || []).filter(p => p.custom_prompt === true && !isReplay(p)); }
  function benchmarkProfiles() { return (state.data?.profiles || []).filter(p => !p.custom_prompt || isReplay(p)); }
  function customProfile() { return customProfiles().find(p => String(p.id) === state.customProfileId); }
  function promptTemplates() { return Array.isArray(state.data?.prompt_templates) ? state.data.prompt_templates : []; }
  function byteLength(text) { return new TextEncoder().encode(text).length; }
  function promptLimit() { const configured = Number(customProfile()?.prompt_max_bytes); return Number.isInteger(configured) && configured > 0 ? configured : 8192; }
  function selectedProfile() { return profileById(state.selectedId); }
  function runName(run) { return run.task_name || run.name || run.profile_name || profileById(run.profile_id)?.name || run.id; }
  function activeRun() { const data = state.data; if (!data) return null; if (data.active_run && typeof data.active_run === 'object') return data.active_run; return data.runs.find(r => String(r.id) === String(data.active_run_id)) || null; }
  function busy() { return Boolean(state.data?.active_run_id || activeRun()); }
  function safeLink(value) {
    if (typeof value !== 'string' || !value) return null;
    try { const url = new URL(value, new URL(basePath, window.location.origin)); return ['http:', 'https:'].includes(url.protocol) ? url.href : null; } catch (_) { return null; }
  }
  function artifactLinks(run) {
    return (Array.isArray(run.artifacts) ? run.artifacts : []).map(artifact => {
      const safe = safeLink(artifact.url);
      if (!safe || new URL(safe).origin !== window.location.origin) return null;
      const fileName = String(artifact.name || artifact.label || '运行文件').split(/[\\/]/).pop() || '运行文件';
      const extension = fileName.match(/\.([a-zA-Z0-9]+)$/)?.[1].toLowerCase() || '';
      return { ...artifact, safe, fileName, extension, product: ['ppt', 'pptx', 'pdf', 'xls', 'xlsx', 'doc', 'docx'].includes(extension) };
    }).filter(Boolean);
  }
  function fileSize(value) {
    const bytes = Number(value);
    if (value == null || !Number.isFinite(bytes) || bytes < 0) return '大小未记录';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
    return `${(bytes / 1024 / 1024).toFixed(1)} MiB`;
  }
  function renderArtifactDownloads(links, primary = true) {
    if (!links.length) return '';
    const priority = a => (/^final[._-]/i.test(a.fileName) ? 2 : 0) + (/(^|[\\/])output[\\/]/i.test(a.name || '') ? 1 : 0);
    const ordered = primary ? [...links].sort((a, b) => priority(b) - priority(a)) : links;
    return `<section id="${primary ? 'run-products' : 'run-artifacts-other'}" class="${primary ? 'product-downloads' : 'detail-section'}" tabindex="-1"><div class="artifact-section-heading"><h3>${primary ? '产物下载' : '其他输出与运行证据'}</h3><span>${links.length} 个文件</span></div>${primary ? '<p class="artifact-section-note">点击文件直接下载到本机；产物内容质量请自行核验。</p>' : ''}<div class="${primary ? 'product-download-grid' : 'supporting-downloads'}">${ordered.map(a => `<a class="${primary ? 'product-download' : 'supporting-download'}" href="${esc(a.safe)}" download="${esc(a.fileName)}" aria-label="下载 ${esc(a.fileName)}"><span class="artifact-filetype">${esc(a.extension.toUpperCase() || 'FILE')}</span><span class="artifact-file-info"><strong title="${esc(a.name || a.fileName)}">${esc(a.fileName)}</strong><span>${esc(fileSize(a.size_bytes))}</span></span><span class="artifact-download-label">下载 ↓</span></a>`).join('')}</div></section>`;
  }
  function showNotice(message) { $('notice').textContent = message; $('notice').hidden = !message; }
  function showLaunchError(message) { $('launch-error').textContent = message; $('launch-error').hidden = !message; }

  function replayCandidate(run) {
    return isTerminal(run) && !run.replay_source_run_id && (run.replay?.available === true || ((run.workload === 'custom-prompt-v1' || run.custom_prompt === true) && ['record', 'recording'].includes(run.mode)));
  }
  function replayPolicyLabel(policy) { return ({ workload: 'Workload · 固定工具轨迹', strict: 'Strict · 严格一致' })[policy] || valueText(policy, '策略未记录'); }
  function replayEntry(run, compact = false) {
    if (run.replay_source_run_id) return compact ? '' : `<section class="replay-provenance"><strong>本次为 Tape 回放</strong><p>${esc(replayPolicyLabel(run.replay_policy))} · ${esc(run.replay_timing || '未记录节奏')} · <button class="text-button" type="button" data-run-id="${esc(run.replay_source_run_id)}">查看原始录制 ↗</button></p><p class="run-id">来源 ${esc(run.replay_source_run_id)}</p><p class="run-id">Tape SHA-256 · ${esc(run.replay_tape_sha256 || '未提供')}</p></section>`;
    if (!replayCandidate(run)) return '';
    const button = `<button class="${compact ? 'run-artifact-button' : 'button secondary'}" type="button" data-replay-run="${esc(run.id)}">回放本次任务</button>`;
    return compact ? button : `<div class="report-entry replay-entry"><div><strong>用同一份 Tape 重复测试</strong><p>复用原始提示词与配置，真实执行工具，不调用模型。点击后先核验，不会立即启动。</p></div>${button}</div>`;
  }

  function updateReplayButton() {
    if (!$('replay-launch-button')) return;
    let reason = '核对原始输入后，启动一次独立的回放运行。';
    if (replay.loading) reason = '正在离线核验原始输入、配置与 Tape；尚未创建 sandbox。';
    else if (!state.online) reason = '后端连接不可用，恢复连接后可继续。';
    else if (replay.evidence?.ready !== true) reason = replay.evidence?.blocked_reason || '核验尚未通过，无法开始回放。';
    else if (busy()) reason = '已有运行或清理尚未结束，请等待完成后启动回放。';
    else if (!$('replay-cost-ack').checked) reason = '请确认本次真实工具执行与云资源消耗。';
    else if (replay.submitting) reason = '正在提交回放，请勿重复操作。';
    $('replay-hint').textContent = reason;
    $('replay-launch-button').disabled = replay.loading || replay.submitting || !state.online || replay.evidence?.ready !== true || busy() || !$('replay-cost-ack').checked;
    $('replay-launch-button').textContent = replay.submitting ? '正在提交…' : replay.attempted ? '重试同一回放请求' : '开始回放';
    $('replay-policy').disabled = replay.loading || replay.submitting || replay.attempted;
    $('replay-policy-note').textContent = $('replay-policy').value === 'strict' ? '严格核对完整模型请求。工具输出中的时间戳、文件修改时间等变化也会中止回放；适合检查结果复现。' : '仅允许对应工具消息的文本内容不同，例如真实 stdout 中的时间戳、文件修改时间；工具调用、参数、身份和其他请求字段仍须一致。实际结果与性能报告保留，不会用录制的工具输出替代。';
    $('replay-timing').disabled = replay.loading || replay.submitting || replay.attempted || replay.evidence?.ready !== true;
    $('replay-cost-ack').disabled = replay.submitting;
    $('refresh-replay').disabled = replay.loading || replay.submitting;
    $('close-replay').disabled = replay.submitting;
  }

  async function openReplay(id) {
    if (replay.submitting || state.launching) return;
    const changed = replay.sourceId !== String(id);
    replay.sourceId = String(id); replay.evidence = null;
    if (changed || !replay.attempted) { replay.attempted = false; replay.requestId = null; $('replay-timing').value = 'zero'; $('replay-policy').value = 'workload'; }
    $('replay-cost-ack').checked = false; $('replay-error').hidden = true;
    if (!$('replay-dialog').open) $('replay-dialog').showModal();
    await refreshReplay();
  }

  async function refreshReplay() {
    if (!replay.sourceId || replay.submitting) return;
    const id = replay.sourceId, policy = $('replay-policy').value, revision = ++replay.revision;
    replay.loading = true; replay.evidence = null;
    $('replay-evidence').innerHTML = '<div class="empty-state compact"><span class="loading-spinner"></span><p>正在检查 Tape 完整性和原始配置…</p></div>';
    updateReplayButton();
    try {
      const result = await api(`/runs/${encodeURIComponent(id)}/replay?policy=${encodeURIComponent(policy)}`);
      if (revision !== replay.revision || !$('replay-dialog').open) return;
      const data = result.replay;
      if (!data || typeof data !== 'object' || data.source_run_id !== id || data.policy !== policy) throw new Error('回放核验结果缺少正确的来源运行或所选策略。');
      replay.evidence = data;
      const source = state.data?.runs.find(run => run.id === id) || {};
      const rows = [
        ['来源任务', data.source_run_name || runName(source)], ['原始运行', id], ['平台 / Harness', `${providerLabel(data.provider || source.provider)} / ${harnessLabel(data.harness || source.harness)}`],
        ['模型 / 工具', `${valueText(data.turns, '未知')} 轮 / ${valueText(data.tool_calls, '未知')} 次`],
        ['Sandbox 资源', data.resources || '来源未单独记录；沿用原模板'], ['Sandbox 模板', data.sandbox_template], ['Harness 镜像', data.harness_image],
        ['任务超时', data.task_timeout_seconds == null ? data.task_timeout : duration(data.task_timeout_seconds)], ['提示词 SHA-256', data.prompt_sha256], ['Tape SHA-256', data.tape_sha256],
      ];
      $('replay-evidence').innerHTML = `<div class="replay-check"><span class="badge ${data.ready === true ? 'success' : 'warning'}">${data.ready === true ? '离线核验通过' : '暂不可回放'}</span><span class="subtle">核验通过不代表真实回放已验收</span></div>${data.blocked_reason ? `<p class="profile-blocked">${esc(data.blocked_reason)}</p>` : ''}<dl class="replay-evidence-grid">${rows.filter(([, v]) => v != null).map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(valueText(v))}</dd></div>`).join('')}</dl>${data.prompt_summary || source.prompt_summary ? `<details class="replay-prompt"><summary>原始提示词摘要（不可编辑）</summary><pre>${esc(data.prompt_summary || source.prompt_summary)}</pre></details>` : ''}`;
      const policies = Array.isArray(data.allowed_policies) ? data.allowed_policies : [];
      if (data.ready === true && !policies.includes(policy)) { replay.evidence.ready = false; replay.evidence.blocked_reason = '服务端未允许所选回放策略，请核对配置。'; }
      const timings = Array.isArray(data.allowed_timings) ? data.allowed_timings : [];
      for (const option of $('replay-timing').options) option.disabled = !timings.includes(option.value);
      if (data.ready === true && !timings.includes($('replay-timing').value)) { replay.evidence.ready = false; replay.evidence.blocked_reason = '服务端未允许所选响应节奏，请核对配置后重新打开。'; }
    } catch (err) {
      if (revision !== replay.revision || !$('replay-dialog').open) return;
      $('replay-evidence').innerHTML = `<div class="detail-error">回放核验失败：${esc(err.message)}</div><p class="timing-footnote">尚未启动回放。可重新核验，或返回原始运行查看日志。</p>`;
    } finally { if (revision === replay.revision) { replay.loading = false; updateReplayButton(); } }
  }

  async function launchReplay(event) {
    event.preventDefault();
    if ($('replay-launch-button').disabled || replay.submitting) return;
    const id = replay.sourceId, policy = $('replay-policy').value, timing = $('replay-timing').value;
    const key = `aries.replay.request:${id}:${policy}:${timing}`;
    try {
      if (!replay.requestId) replay.requestId = sessionStorage.getItem(key) || crypto.randomUUID();
      sessionStorage.setItem(key, replay.requestId);
    } catch (_) { replay.requestId ||= crypto.randomUUID(); }
    replay.submitting = true; replay.attempted = true; state.launching = true;
    $('replay-error').hidden = true; updateReplayButton(); updateLaunchButton(); updateCustomButton();
    try {
      const result = await api(`/runs/${encodeURIComponent(id)}/replay`, { method: 'POST', body: JSON.stringify({ policy, timing, acknowledge_cost: true, request_id: replay.requestId }) });
      if (!result.run?.id) throw new Error('提交响应缺少运行 ID，请核对运行历史后重试同一请求。');
      try { sessionStorage.removeItem(key); } catch (_) { /* The confirmed run ID still prevents automatic resubmission. */ }
      replay.attempted = false; replay.requestId = null; replay.submitting = false;
      $('replay-dialog').close();
      showNotice(`回放已提交：${result.run.id}。来源 ${id}；${replayPolicyLabel(policy)} / ${timing}，不调用真实模型。`);
      await refreshState(); await openRun(result.run.id);
    } catch (err) {
      $('replay-error').textContent = `${err.message} 如提交状态不明，请先核对运行历史；此窗口重试会沿用同一请求标识，避免重复创建。`;
      $('replay-error').hidden = false;
      await refreshState();
    } finally { replay.submitting = false; state.launching = false; updateReplayButton(); updateLaunchButton(); updateCustomButton(); }
  }

  async function api(path, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(`${apiBase}${path}`, { credentials: 'same-origin', cache: 'no-store', ...options, signal: controller.signal, headers: { Accept: 'application/json', 'X-Aries-Console': '1', ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...(options.headers || {}) } });
      const contentType = response.headers.get('content-type') || '';
      let body = {};
      if (contentType.includes('application/json')) body = await response.json();
      else if (response.status !== 204) {
        if (response.status === 401 || response.status === 403) throw new Error('当前连接未通过身份验证。请刷新页面并使用控制台账号登录。');
        throw new Error(`接口返回了非 JSON 响应（HTTP ${response.status}），请检查控制台后端。`);
      }
      if (!response.ok) throw new Error(valueText(body.error?.message || body.error || body.message, `请求失败（HTTP ${response.status}）`));
      return body;
    } catch (err) {
      if (err.name === 'AbortError') throw new Error('请求超时，暂时无法确认后端状态。请刷新核对运行记录。');
      if (err instanceof TypeError) throw new Error('无法连接控制台后端，请检查网络或服务状态。');
      throw err;
    } finally { clearTimeout(timeout); }
  }

  function selectView() {
    const route = location.hash.slice(1);
    const deepLink = route.match(/^(run|report)=(.+)$/);
    const view = deepLink ? 'runs' : ['custom', 'runs', 'tapes'].includes(route) ? route : 'overview';
    ['overview', 'custom', 'runs', 'tapes'].forEach(name => {
      $(`view-${name}`).hidden = name !== view;
      const link = document.querySelector(`[data-view="${name}"]`);
      link.classList.toggle('active', name === view);
      if (name === view) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    });
    $('breadcrumb-current').textContent = { overview: '运行工作台', custom: '自定义任务', runs: '运行记录', tapes: 'Tape 资产' }[view];
    document.title = `${$('breadcrumb-current').textContent} · ARIES Console`;
    if (deepLink) {
      let id;
      try { id = decodeURIComponent(deepLink[2]); } catch (_) { showNotice('运行链接格式无效。'); return; }
      if (deepLink[1] === 'report' && (state.reportId !== id || !$('report-dialog').open)) openReport(id, false);
      else if (deepLink[1] === 'run' && (state.detailId !== id || !$('run-dialog').open)) openRun(id, false);
    } else {
      if ($('report-dialog').open) $('report-dialog').close();
      if ($('run-dialog').open) $('run-dialog').close();
    }
  }

  function renderConnection() {
    $('connection-state').innerHTML = state.online ? '<span class="dot teal"></span>已连接 CCE' : '<span class="dot error"></span>连接中断';
    $('sidebar-health').className = `dot ${state.online ? 'teal' : 'error'}`;
    $('refresh-button').classList.toggle('is-refreshing', state.loading);
    $('refresh-button').disabled = state.loading;
  }

  function renderEnvironment() {
    const env = state.data.environment || {};
    const name = typeof env === 'string' ? env : env.name || 'CCE 环境';
    $('sidebar-environment').textContent = name;
    $('sidebar-version').textContent = env.version || 'ARIES / CCE';
    $('footer-environment').textContent = [env.cluster, env.namespace].filter(Boolean).join(' / ') || 'CCE / Cloud Sandbox';
    const limit = env.serial_limit ?? env.max_concurrent_runs ?? 1;
    $('execution-policy').textContent = Number(limit) === 1 ? '串行执行 · 每次 1 个运行' : `同时运行上限 ${limit}`;
    const runs = state.data.runs;
    $('metric-active').textContent = busy() ? '1' : '0';
    $('metric-active-description').textContent = activeRun()?.status === 'needs_attention' ? '上次运行需要核实，暂停新任务' : busy() ? '当前运行完成后可启动下一次' : '空闲 · 可以配置下一次运行';
    $('metric-profiles').textContent = state.data.profiles.filter(p => p.ready).length;
    $('metric-completed').textContent = runs.filter(isTerminal).length;
    $('metric-completed-description').textContent = `当前可见 ${runs.length} 条运行记录`;
    $('metric-tapes').textContent = state.data.tapes.filter(t => t.ready !== false).length;
    $('nav-run-count').textContent = runs.length;
    $('nav-tape-count').textContent = state.data.tapes.length;
    $('profile-count').textContent = `${benchmarkProfiles().length} 个配置`;
    $('history-count').textContent = `${runs.length} 条记录`;
  }

  function renderProfiles() {
    const profiles = benchmarkProfiles();
    if (!profiles.length) { $('profile-catalog').innerHTML = '<div class="empty-state compact"><h3>还没有可用的运行配置</h3><p>配置目录由后端管理。配置就绪后会在这里显示。</p></div>'; return; }
    $('profile-catalog').innerHTML = profiles.map(p => `<button class="profile-card${state.selectedId === String(p.id) ? ' selected' : ''}" type="button" data-select-profile="${esc(p.id)}" aria-pressed="${state.selectedId === String(p.id)}"><div class="profile-card-top"><span class="profile-symbol">${isReplay(p) ? icons.replay : icons.box}</span><span class="badge ${p.ready ? 'success' : 'warning'}">${p.ready ? '已就绪' : '待准备'}</span></div><h3>${esc(p.name || p.id)}</h3><p>${esc(p.description || p.blocked_reason || workloadLabel(p.workload))}</p><div class="profile-card-meta"><span>${esc(providerLabel(p.provider))}</span><span>${usesModel(p) ? '真实模型' : 'Tape 回放'}</span></div>${state.selectedId === String(p.id) ? '<span class="profile-check" aria-hidden="true">✓</span>' : ''}</button>`).join('');
  }

  const filterDefs = [['workload', workloadLabel], ['provider', providerLabel], ['harness', harnessLabel], ['mode', modeLabel]];
  function initFilters() {
    const profiles = benchmarkProfiles();
    for (const [key, label] of filterDefs) {
      const select = $(`${key}-select`);
      const old = select.value;
      const values = [...new Set(profiles.map(p => String(p[key] || '')))];
      select.innerHTML = values.length ? values.map(v => `<option value="${esc(v)}">${esc(label(v))}</option>`).join('') : '<option value="">暂无配置</option>';
      if (values.includes(old)) select.value = old;
      select.disabled = !profiles.length;
    }
    if (!state.filtersInitialized) {
      state.filtersInitialized = true;
      const preferred = profiles.find(p => p.ready && isReplay(p)) || profiles.find(p => p.ready) || profiles[0];
      if (preferred) selectProfile(preferred.id, false);
    } else {
      // Polling preserves an intentional combination even when it has no match.
      updateProfileSelect();
    }
  }

  function updateProfileSelect() {
    const matching = benchmarkProfiles().filter(p => filterDefs.every(([key]) => String(p[key] || '') === $(`${key}-select`).value));
    const el = $('profile-select');
    el.innerHTML = matching.length ? matching.map(p => `<option value="${esc(p.id)}">${esc(p.name || p.id)}${p.ready ? '' : ' · 待准备'}</option>`).join('') : '<option value="">当前组合没有可用配置</option>';
    el.disabled = !matching.length;
    const next = matching.find(p => String(p.id) === state.selectedId) || matching[0];
    if (state.selectedId !== String(next?.id || '')) resetAcknowledgements();
    state.selectedId = String(next?.id || '');
    el.value = state.selectedId;
    renderSelectedProfile();
    renderProfiles();
  }

  function selectProfile(id, navigate = true) {
    const p = profileById(id); if (!p) return;
    if (p.custom_prompt && !isReplay(p)) { state.customProfileId = String(p.id); renderCustomProfiles(); if (navigate) location.hash = 'custom'; return; }
    if (state.selectedId !== String(id)) resetAcknowledgements();
    state.selectedId = String(id);
    for (const [key] of filterDefs) $(`${key}-select`).value = String(p[key] || '');
    updateProfileSelect();
    if (navigate) { location.hash = 'overview'; $('launch-title').scrollIntoView({ behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth', block: 'center' }); }
  }

  function resetAcknowledgements() { $('cost-ack').checked = false; $('isolation-ack').checked = false; showLaunchError(''); }
  function renderSelectedProfile() {
    const p = selectedProfile();
    $('run-confirmations').hidden = !p;
    if (!p) { $('selected-profile-info').innerHTML = '<p class="subtle">当前选择没有匹配的配置，请调整工作负载、平台或运行方式。</p>'; updateLaunchButton(); return; }
    const realModel = usesModel(p);
    const resource = p.resources || {};
    const cpu = resource.cpu ?? resource.vcpu ?? resource.cpu_cores;
    const memory = resource.memory ?? resource.memory_gib ?? resource.memory_mb;
    const memoryLabel = resource.memory_gib != null ? `${resource.memory_gib} GiB` : resource.memory_mb != null ? `${resource.memory_mb} MiB` : valueText(memory, '配置未提供');
    const timeoutValue = p.task_timeout_seconds ?? p.task_timeout ?? p.timeout_seconds;
    const timeoutLabel = typeof timeoutValue === 'number' ? duration(timeoutValue) : valueText(timeoutValue, '配置未提供');
    const resourceLabel = typeof resource === 'string' ? resource : `${cpu == null ? 'CPU 未提供' : `${cpu} vCPU`} / ${memoryLabel}`;
    const tape = state.data.tapes.find(t => String(t.id) === String(p.tape_id));
    $('selected-profile-info').innerHTML = `<div class="model-note${realModel ? ' live' : ''}">${realModel ? icons.play : icons.replay}<div><strong>${realModel ? '本次将调用真实大模型' : '本次使用 Tape，不调用真实大模型'}</strong><p>${esc(p.cost_hint || (realModel ? '模型调用和云 sandbox 将产生相应费用。' : '工具仍在云 sandbox 内执行，会消耗云资源。'))}</p></div></div><dl class="resource-grid"><div class="resource-item"><dt>Sandbox 资源</dt><dd>${esc(resourceLabel)}</dd></div><div class="resource-item"><dt>任务超时</dt><dd>${esc(timeoutLabel)}</dd></div><div class="resource-item"><dt>${isReplay(p) ? '回放 Tape' : '录制方式'}</dt><dd>${esc(isReplay(p) ? tape?.name || p.tape_id || '配置未提供' : '使用服务端配置')}</dd></div></dl>${p.budget ? `<p class="subtle">预算：${esc(valueText(p.budget))}</p>` : ''}${!p.ready ? `<p class="profile-blocked">待准备：${esc(p.blocked_reason || '该配置尚未就绪。')}</p>` : ''}`;
    $('cost-ack-text').textContent = realModel ? '我确认调用真实大模型并创建云 sandbox，接受本次模型与云资源消耗。' : '我确认启动真实 sandbox 工具执行，接受本次云资源消耗。';
    $('isolation-ack-row').hidden = !p.requires_isolation_assumption;
    updateLaunchButton();
  }

  function updateLaunchButton() {
    const p = selectedProfile();
    let reason = '按所选配置执行 1 次；提交后可查看实时状态。';
    if (!state.online) reason = '后端连接不可用，恢复连接后才能启动。';
    else if (!p) reason = '请选择一个匹配的运行配置。';
    else if (!p.ready) reason = p.blocked_reason || '当前配置尚未就绪。';
    else if (busy()) reason = activeRun()?.status === 'needs_attention' ? '上次运行状态需要管理员核实，当前无法启动。' : '已有任务正在运行，请等待完成后启动。';
    else if (!$('cost-ack').checked) reason = '请确认本次运行的资源与模型使用。';
    else if (p.requires_isolation_assumption && !$('isolation-ack').checked) reason = '请确认评分网络隔离的已知限制。';
    else if (state.launching) reason = '正在提交任务，请勿重复操作。';
    $('launch-button').disabled = state.launching || !state.online || !p?.ready || busy() || !$('cost-ack').checked || (p.requires_isolation_assumption && !$('isolation-ack').checked);
    $('launch-button').querySelector('span').textContent = state.launching ? '正在提交…' : '启动 benchmark';
    $('launch-hint').textContent = reason;
    for (const [key] of filterDefs) $(`${key}-select`).disabled = state.launching || !benchmarkProfiles().length;
    $('profile-select').disabled = state.launching || !$('profile-select').value;
  }

  function resetCustomAcknowledgements() {
    $('custom-cost-ack').checked = false;
    $('custom-isolation-ack').checked = false;
    $('custom-launch-error').hidden = true;
  }

  function renderCustomProfiles() {
    const profiles = customProfiles();
    const previous = state.customProfileId;
    if (!profiles.some(p => String(p.id) === previous)) state.customProfileId = String((profiles.find(p => p.ready) || profiles[0])?.id || '');
    if (previous !== state.customProfileId) resetCustomAcknowledgements();
    const renderKey = JSON.stringify([profiles, state.customProfileId]);
    if (state.customProfilesRenderKey === renderKey) { updateCustomButton(); return; }
    state.customProfilesRenderKey = renderKey;
    $('custom-profile-select').innerHTML = profiles.length ? profiles.map(p => `<option value="${esc(p.id)}">${esc(p.name || p.id)}${p.ready ? '' : ' · 待准备'}</option>`).join('') : '<option value="">后端尚未提供自定义任务配置</option>';
    $('custom-profile-select').value = state.customProfileId;
    const p = customProfile();
    $('custom-capability-status').className = `badge ${p?.ready ? 'success' : 'neutral'}`;
    $('custom-capability-status').textContent = p?.ready ? '配置可启动' : p ? '待准备' : '尚未开放';
    $('custom-isolation-row').hidden = !p?.requires_isolation_assumption;
    if (!p) {
      $('custom-profile-info').innerHTML = '<p class="subtle">后端尚未开放自定义任务执行。可以先编辑任务；可用状态以服务端配置为准。</p>';
    } else {
      const timeout = typeof p.task_timeout === 'number' ? duration(p.task_timeout) : valueText(p.task_timeout, '服务端配置');
      $('custom-profile-info').innerHTML = `<div class="model-note live">${icons.play}<div><strong>真实模型执行 · 自动录制 Tape</strong><p>${esc(p.cost_hint || '将产生模型调用及云 sandbox 资源消耗。')}</p></div></div><dl class="resource-grid"><div class="resource-item"><dt>平台 / Harness</dt><dd>${esc(providerLabel(p.provider))}<br>${esc(harnessLabel(p.harness))}</dd></div><div class="resource-item"><dt>固定资源</dt><dd>${esc(valueText(p.resources, '服务端配置'))}</dd></div><div class="resource-item"><dt>任务超时</dt><dd>${esc(timeout)}</dd></div></dl>${p.ready ? '' : `<p class="profile-blocked">${esc(p.blocked_reason || '自定义任务配置尚未就绪。')}</p>`}`;
    }
    updateCustomButton();
  }

  function renderPromptTemplates() {
    const templates = promptTemplates();
    const categories = [...new Set(templates.map(t => String(t.category || '其他')))];
    if (state.templateCategory !== 'all' && !categories.includes(state.templateCategory)) state.templateCategory = 'all';
    const renderKey = JSON.stringify([templates, state.templateCategory, state.customTemplateId]);
    if (state.templatesRenderKey === renderKey) return;
    state.templatesRenderKey = renderKey;
    $('template-count').textContent = `${templates.length} 个模板`;
    const filters = [['all', '全部'], ...categories.map(c => [c, c])];
    $('template-filters').innerHTML = templates.length ? filters.map(([id, label]) => `<button class="template-filter${state.templateCategory === id ? ' active' : ''}" type="button" data-template-category="${esc(id)}" aria-pressed="${state.templateCategory === id}">${esc(label)}</button>`).join('') : '';
    const visible = templates.filter(t => state.templateCategory === 'all' || String(t.category || '其他') === state.templateCategory);
    $('prompt-templates').innerHTML = visible.length ? visible.map(t => {
      const focus = Array.isArray(t.focus) ? t.focus.join(' · ') : valueText(t.focus, t.category || '任务模板');
      const artifacts = Array.isArray(t.expected_artifacts) ? t.expected_artifacts.join('、') : valueText(t.expected_artifacts, '按任务要求输出');
      return `<button class="prompt-template${state.customTemplateId === String(t.id) ? ' selected' : ''}" type="button" data-prompt-template="${esc(t.id)}" aria-label="填入 ${esc(t.name)} 模板"><div class="template-card-top"><span class="template-category">${esc(t.category || '任务模板')}</span><span class="template-fill">填入 ↗</span></div><h3>${esc(t.name || t.id)}</h3><p>${esc(t.description || '填入提示词后可继续编辑。')}</p><div class="template-focus">${esc(focus)}</div><div class="template-outputs">预期产物 · ${esc(artifacts)}</div></button>`;
    }).join('') : '<div class="empty-state compact"><h3>暂无提示词模板</h3><p>可以直接编写任务。模板目录由服务端提供。</p></div>';
  }

  function fillTemplate(id) {
    if (state.launching) return;
    const template = promptTemplates().find(t => String(t.id) === String(id));
    if (!template || typeof template.prompt !== 'string') return;
    state.previousDraft = { prompt: $('custom-prompt').value, name: $('custom-name').value, templateId: state.customTemplateId, edited: state.customTemplateEdited, profileId: state.customProfileId };
    $('custom-prompt').value = template.prompt;
    $('custom-name').value = template.task_name || template.name || '';
    state.customTemplateId = String(template.id);
    state.customTemplateEdited = false;
    if (customProfiles().some(p => String(p.id) === String(template.profile_id))) state.customProfileId = String(template.profile_id);
    $('undo-template').hidden = false;
    resetCustomAcknowledgements();
    renderCustomProfiles(); renderPromptTemplates();
    $('custom-prompt').focus();
  }

  function undoTemplate() {
    if (!state.previousDraft || state.launching) return;
    const draft = state.previousDraft;
    $('custom-prompt').value = draft.prompt;
    $('custom-name').value = draft.name;
    state.customTemplateId = draft.templateId;
    state.customTemplateEdited = draft.edited;
    state.customProfileId = draft.profileId;
    state.previousDraft = null;
    $('undo-template').hidden = true;
    resetCustomAcknowledgements(); renderCustomProfiles(); renderPromptTemplates();
    $('custom-prompt').focus();
  }

  function validateCustomPrompt() {
    const prompt = $('custom-prompt').value;
    const name = $('custom-name').value;
    if (!prompt.trim()) return '请填写希望 Agent 完成的任务。';
    if (prompt.includes('\u0000')) return '任务提示词不能包含 NUL 控制字符。';
    if (byteLength(prompt) > promptLimit()) return `提示词超过 ${promptLimit().toLocaleString('zh-CN')} 字节，请缩短任务内容。`;
    if ([...name].length > 120 || byteLength(name) > 480 || /[\u0000-\u001f\u007f]/.test(name)) return '任务名称最多 120 个字符／480 字节，不能包含控制字符。';
    return '';
  }

  function updateCustomButton() {
    const p = customProfile();
    const prompt = $('custom-prompt').value;
    const bytes = byteLength(prompt);
    const error = validateCustomPrompt();
    $('prompt-limit').textContent = `${bytes.toLocaleString('zh-CN')} / ${promptLimit().toLocaleString('zh-CN')} 字节`;
    $('prompt-limit').classList.toggle('over-limit', bytes > promptLimit());
    $('prompt-error').textContent = error;
    $('prompt-error').hidden = !error || !prompt;
    $('custom-prompt').setAttribute('aria-invalid', String(Boolean(error && prompt)));
    const template = promptTemplates().find(t => String(t.id) === state.customTemplateId);
    $('custom-template-label').textContent = template ? `基于「${template.name || template.id}」${state.customTemplateEdited ? ' · 已编辑' : ''}` : '自由编写任务';
    let reason = '提示词原样交给 Harness；提交后可查看日志和产物。';
    if (!state.online) reason = '后端连接不可用，恢复连接后才能启动。';
    else if (!p) reason = '后端尚未开放自定义任务执行。';
    else if (!p.ready) reason = p.blocked_reason || '该执行配置尚未就绪。';
    else if (busy()) reason = activeRun()?.status === 'needs_attention' ? '上次运行需要管理员核实，当前无法启动。' : '已有运行正在执行，请等待清理完成。';
    else if (error) reason = error;
    else if (!$('custom-cost-ack').checked) reason = '请确认真实模型与云资源消耗。';
    else if (p.requires_isolation_assumption && !$('custom-isolation-ack').checked) reason = '请确认该配置的评分隔离限制。';
    else if (state.launching) reason = '正在提交任务，请勿重复操作。';
    $('custom-launch-hint').textContent = reason;
    $('custom-launch-button').disabled = state.launching || !state.online || !p?.ready || busy() || Boolean(error) || !$('custom-cost-ack').checked || (p.requires_isolation_assumption && !$('custom-isolation-ack').checked);
    $('custom-launch-button').querySelector('span').textContent = state.launching ? '正在提交…' : '启动自定义任务';
    $('custom-profile-select').disabled = state.launching || !customProfiles().length;
    $('custom-prompt').disabled = state.launching;
    $('custom-name').disabled = state.launching;
    $('undo-template').disabled = state.launching;
  }

  async function launchCustom(event) {
    event.preventDefault();
    if ($('custom-launch-button').disabled || state.launching) return;
    const p = customProfile(); if (!p) return;
    const payload = { profile_id: p.id, prompt: $('custom-prompt').value, acknowledge_cost: true, assume_network_isolation: p.requires_isolation_assumption ? $('custom-isolation-ack').checked : false };
    if ($('custom-name').value.trim()) payload.task_name = $('custom-name').value;
    if (promptTemplates().some(t => String(t.id) === state.customTemplateId)) payload.template_id = state.customTemplateId;
    state.launching = true; $('custom-launch-error').hidden = true; showNotice(''); updateLaunchButton(); updateCustomButton();
    try {
      const result = await api('/runs', { method: 'POST', body: JSON.stringify(payload) });
      const run = result.run || result;
      resetCustomAcknowledgements();
      showNotice(run.id ? `自定义任务已提交：${run.id}。执行完成后请检查实际产物质量。` : '自定义任务请求已提交，正在核对运行记录。');
      await refreshState();
      if (run.id) await openRun(run.id);
    } catch (err) {
      $('custom-launch-error').textContent = `${err.message} 如提交超时，请先核对运行记录，避免重复提交。`;
      $('custom-launch-error').hidden = false;
      await refreshState();
    } finally { state.launching = false; updateLaunchButton(); updateCustomButton(); }
  }

  function renderProgress(run, compact = false) {
    const progress = run.progress || {};
    const model = progress.model || {};
    const phases = { queued: '等待执行', preparing: '准备运行', prepare: '准备运行', provisioning: '创建 sandbox', sandbox_create: '创建 sandbox', sandbox_prepare: '准备 sandbox', starting: '启动 Harness', harness_start: '启动 Harness', running: 'Harness 正在执行', runtime: 'Harness 正在执行', execution: 'Harness 正在执行', model: '模型调用', model_request: '等待模型响应', model_wait: '等待模型响应', tools: '工具执行', tool_execution: '工具执行', capturing: '收集产物', capture: '收集产物', evaluation: '评分 / 产物采集', scoring: '独立评分', stopping: '停止与撤权', stop_revoke: '停止与撤权', cleaning: '清理资源', cleanup: '清理资源', completed: '执行完成', finished: '执行结束', succeeded: '执行成功', failed: '运行失败', canceled: '已取消', cancelled: '已取消', cancelling: '正在取消', needs_attention: '需要核实', unknown: '等待阶段证据' };
    const modelStates = { unknown: '暂无轮次证据', waiting: '等待模型响应', requesting: '请求已发出', streaming: '正在接收响应', between_requests: '本轮响应已完成', finished: '模型调用已结束', failed: '模型调用失败', incomplete: '模型记录不完整' };
    const phase = progress.phase_label || phases[progress.phase] || progress.phase || (isTerminal(run) ? statusInfo(run.status)[0] : '正在读取执行证据');
    const count = value => value == null ? '—' : valueText(value);
    const activeTurn = model.active_turn == null ? '' : `第 ${model.active_turn} 轮 · `;
    const notes = Array.isArray(progress.notes) ? progress.notes : [];
    const idle = progress.idle_seconds;
    const idleLabel = idle == null ? '暂无时间证据' : `${duration(idle)}前`;
    const idleNote = !isTerminal(run) && Number.isFinite(idle) && idle >= 90 ? '<p class="progress-note">暂未观测到新事件。长时间模型请求或工具命令可能仍在执行；这不表示任务卡死。</p>' : '';
    return `<section class="run-progress${compact ? ' compact-progress' : ''}" aria-label="任务进展"><div class="progress-heading"><span class="dot ${isTerminal(run) ? 'teal' : 'progress-dot'}"></span><h3>${esc(phase)}</h3><span class="subtle">${isTerminal(run) ? '已结束' : '每 5 秒同步'}</span></div><dl class="progress-grid"><div><dt>${isTerminal(run) ? '总运行时长' : '已运行时长'}</dt><dd>${esc(duration(runDuration(run)))}</dd></div><div><dt>最后观测到活动</dt><dd title="${esc(formatDate(progress.last_activity_at))}">${esc(idleLabel)}</dd></div><div><dt>模型轮次 · 已完成 / 已发起</dt><dd>${esc(count(model.requests_completed))} / ${esc(count(model.requests_started))}</dd></div><div><dt>模型当前状态</dt><dd class="progress-model-state">${esc(activeTurn)}${esc(modelStates[model.status] || model.status || '暂无轮次证据')}</dd></div></dl>${progress.evidence_complete === false ? `<p class="progress-note">${isTerminal(run) ? '本次只有部分观测证据，详细缺口见性能报告。' : '正在读取日志或部分证据尚未到达，当前计数可能不完整。'}</p>` : ''}${idleNote}${!compact && notes.length ? `<ul class="progress-notes">${notes.map(note => `<li>${esc(valueText(note))}</li>`).join('')}</ul>` : ''}</section>`;
  }

  function renderCurrent() {
    const run = activeRun();
    const container = $('current-run-content');
    if (!run) {
      $('current-status').className = `badge ${state.data?.active_run_id ? 'running' : 'neutral'}`;
      $('current-status').textContent = state.data?.active_run_id ? '运行中' : '空闲';
      container.innerHTML = state.data?.active_run_id ? `<div class="empty-state">${icons.clock}<h3>已有运行正在执行</h3><p class="mono">${esc(state.data.active_run_id)}</p><button class="button secondary" type="button" data-run-id="${esc(state.data.active_run_id)}">查看运行详情</button></div>` : `<div class="empty-state"><div class="empty-symbol">${icons.play}</div><h3>准备开始下一次实验</h3><p>在左侧选择 benchmark 配置并启动。执行进度、评分与清理结果将在这里更新。</p></div>`;
      return;
    }
    const [label, cls] = statusInfo(run.status);
    $('current-status').className = `badge ${cls}`; $('current-status').textContent = label;
    container.innerHTML = `<div class="current-run-heading"><div><h3>${esc(runName(run))}</h3><p class="run-id">${esc(run.id)}</p></div></div>${renderProgress(run, true)}${run.error ? `<div class="detail-error">${esc(valueText(run.error))}</div>` : ''}<div class="current-actions"><button class="button secondary" type="button" data-run-id="${esc(run.id)}">查看日志与详情 ↗</button><button class="button secondary" type="button" data-report-id="${esc(run.id)}" ${isTerminal(run) ? '' : 'disabled title="运行结束后可查看完整性能报告"'}>性能报告</button></div>`;
  }

  function renderTable(runs) {
    if (!runs.length) return '<div class="empty-state table-empty"><div class="empty-symbol">' + icons.clock + '</div><h3>暂无运行记录</h3><p>启动 benchmark 后，结果会显示在这里。</p></div>';
    return `<div class="table-scroll"><table class="run-table"><thead><tr><th scope="col">运行 / 工作负载</th><th scope="col">平台与模式</th><th scope="col">状态</th><th scope="col">耗时</th><th scope="col">开始时间 · 北京</th><th scope="col"><span class="subtle">文件与详情</span></th></tr></thead><tbody>${runs.map(run => { const p = profileById(run.profile_id) || {}; const files = artifactLinks(run); const products = files.filter(a => a.product); const fileCount = products.length || files.length; return `<tr><td><button class="run-name-button" type="button" data-run-id="${esc(run.id)}" title="${esc(runName(run))}">${esc(runName(run))}</button><div class="cell-subtitle mono" title="${esc(run.id)}">${esc(run.id)}</div></td><td>${esc(providerLabel(run.provider || p.provider))}<div class="cell-subtitle">${esc(modeLabel(run.mode || p.mode))}</div></td><td>${badge(run.status)}</td><td class="mono">${esc(duration(runDuration(run)))}</td><td>${esc(formatDate(run.started_at || run.created_at, true))}</td><td class="cell-arrow"><div class="run-row-actions">${replayEntry(run, true)}${fileCount ? `<button class="run-artifact-button" type="button" data-artifacts-run="${esc(run.id)}">${products.length ? '下载产物' : '查看文件'} (${fileCount})</button>` : ''}<button class="row-detail-button" type="button" data-run-id="${esc(run.id)}" aria-label="查看 ${esc(runName(run))} 的详情">↗</button></div></td></tr>`; }).join('')}</tbody></table></div>`;
  }
  function renderRuns() {
    const runs = [...state.data.runs].sort((a, b) => String(b.started_at || b.created_at || '').localeCompare(String(a.started_at || a.created_at || '')));
    $('recent-runs').innerHTML = renderTable(runs.slice(0, 5));
    const query = state.search.toLowerCase().trim();
    const filtered = runs.filter(r => !query || [r.id, runName(r), r.provider, r.workload].some(x => String(x || '').toLowerCase().includes(query)));
    $('all-runs').innerHTML = query && !filtered.length ? '<div class="empty-state"><h3>没有匹配的运行</h3><p>试试其他名称或运行 ID。</p></div>' : renderTable(filtered);
  }

  function renderTapes() {
    const tapes = state.data.tapes;
    if (!tapes.length) { $('tape-list').innerHTML = `<div class="empty-state compact"><div class="empty-symbol">${icons.tape}</div><h3>还没有 Tape 资产</h3><p>完成一次录制并导入配置后，即可在这里查看回放资产。</p></div>`; return; }
    $('tape-list').innerHTML = tapes.map(t => {
      const p = state.data.profiles.find(p => String(p.tape_id) === String(t.id) && p.ready && isReplay(p));
      const customSource = t.workload === 'custom-prompt-v1' && t.run_id;
      const blockedReason = customSource ? '回放会绑定原始任务输入和配置；启动前检查 Tape 完整性与兼容性。' : t.blocked_reason;
      return `<article class="tape-card"><div class="tape-header"><span class="tape-icon">${icons.tape}</span><span class="badge ${customSource ? 'neutral' : t.ready === false ? 'warning' : 'neutral'}">${customSource ? '待核验' : t.ready === false ? '待准备' : '已登记'}</span></div><h3>${esc(t.name || t.id)}</h3><p class="run-id">${esc(t.id)}</p><dl class="tape-meta"><div><dt>工作负载</dt><dd>${esc(workloadLabel(t.workload))}</dd></div><div><dt>来源平台</dt><dd>${esc(providerLabel(t.provider))}</dd></div><div><dt>模型轮次</dt><dd>${esc(t.turns ?? t.model_turns ?? '未提供')}</dd></div><div><dt>工具调用</dt><dd>${esc(t.tool_calls ?? t.tool_call_count ?? '未提供')}</dd></div></dl>${blockedReason ? `<p class="profile-blocked">${esc(blockedReason)}</p>` : ''}<div class="tape-footer"><span>${esc(formatDate(t.created_at, true))}</span>${customSource ? `<button class="button secondary" type="button" data-replay-run="${esc(t.run_id)}">回放原始任务 ↗</button>` : p ? `<button class="button secondary" type="button" data-select-profile="${esc(p.id)}">配置回放 ↗</button>` : '<span>暂无就绪的回放配置</span>'}</div></article>`;
    }).join('');
  }

  function normalizedStages(stages) {
    if (Array.isArray(stages)) return stages;
    if (stages && typeof stages === 'object') return Object.entries(stages).map(([name, stage]) => typeof stage === 'number' ? { name, duration_seconds: stage } : { name, ...stage });
    return [];
  }
  function renderStages(stages, max) {
    const entries = normalizedStages(stages).slice(0, max || undefined);
    if (!entries.length) return '<p class="subtle stages-empty">后端尚未提供阶段计时。</p>';
    const names = { prepare: '准备任务', preparation: '准备任务', provision: '创建 sandbox', provisioning: '创建 sandbox', harness: 'Harness 执行', execution: '任务执行', runtime: '任务执行', score: '独立评分', scoring: '独立评分', cleanup: '资源清理', startup: '启动 Harness', complete: '运行完成' };
    return `<div class="stages stage-list">${entries.map(stage => `<div class="stage"><span class="stage-marker ${statusInfo(stage.status)[1]}"></span><span class="stage-name">${esc(stage.label || names[stage.name] || stage.name || stage.id || '阶段')}${stage.status ? badge(stage.status) : ''}</span><span class="stage-duration">${esc(duration(stage.duration_seconds ?? stage.elapsed_seconds ?? (stage.duration_ns != null ? stage.duration_ns / 1e9 : null)))}</span></div>`).join('')}</div>`;
  }

  function renderFact(value, kind) {
    if (value == null) return '<p class="subtle">后端尚未提供</p>';
    if (typeof value === 'boolean') return `<p>${value ? '已确认' : '未确认'}</p>`;
    if (typeof value !== 'object') return `<p>${esc(value)}</p>`;
    const label = value.status ? statusInfo(value.status)[0] : kind === 'score' && value.score != null ? `得分 ${value.score}` : '';
    return `${label ? `<p>${esc(label)}</p>` : ''}<pre>${esc(JSON.stringify(value, null, 2))}</pre>`;
  }

  function renderChecks(checks, observation = false) {
    if (!checks || typeof checks !== 'object') return '';
    const labels = { model: '模型链路', harness: 'Harness 执行', evaluation: observation ? '产物质量' : '独立评分', ...(observation ? { artifacts: '产物收集' } : {}), cleanup: '资源清理', task_isolation: '停止与撤权', network_policy: '评分网络隔离' };
    return `<div class="check-grid">${Object.entries(labels).filter(([key]) => checks[key] != null).map(([key, label]) => `<div class="check-item"><span>${label}</span>${observation && key === 'network_policy' ? `<span class="badge neutral" title="${esc(checks[key])}">不适用（未启用独立评分）</span>` : checkBadge(checks[key])}</div>`).join('')}</div>`;
  }

  function renderTaskTimings(run) {
    if (run.stages) return renderStages(run.stages);
    const tasks = Array.isArray(run.tasks) ? run.tasks : [];
    if (!tasks.length) return '<p class="subtle">任务完成后显示后端记录的阶段耗时。</p>';
    const names = { sandbox_create_duration: '创建 sandbox', sandbox_prepare_duration: '准备工作目录', bridge_prepare_duration: '准备工具 Bridge', harness_start_duration: '启动 Harness', runtime_execution_duration: '任务运行阶段', stop_revoke_duration: '停止与撤销授权', verifier_duration: '独立评分', cleanup_duration: '资源清理' };
    if (run.verification_type === 'observation_only') names.verifier_duration = '产物采集耗时';
    return tasks.map(task => {
      const timing = task.timing || {};
      const stages = Object.entries(names).filter(([key]) => timing[key] != null && typeof timing[key] === 'number').map(([key, label]) => ({ label, duration_ns: timing[key] }));
      return `<div class="task-timing"><p class="subtle mono">${esc(task.task_id || '任务')}</p>${renderStages(stages)}<p class="timing-footnote">任务总耗时 ${esc(duration(task.duration_seconds))} · 运行阶段 ${esc(duration(task.runtime_seconds))}</p></div>`;
    }).join('') + '<p class="timing-footnote">阶段由后端单独计时，可能重叠，不应直接相加。</p>';
  }

  function renderDetail(run) {
    const p = profileById(run.profile_id) || {};
    const oldLog = $('detail-log');
    const nearBottom = !oldLog || oldLog.scrollHeight - oldLog.scrollTop - oldLog.clientHeight < 50;
    const oldScroll = oldLog?.scrollTop || 0;
    const links = artifactLinks(run);
    const products = links.filter(a => a.product);
    const supporting = links.filter(a => !a.product);
    const isolation = run.assume_network_isolation || run.network_isolation_unverified || run.isolation_status === 'unverified' || ['assumed-unverified', 'assumed-huawei-verifier-egress-unverified'].includes(run.checks?.network_policy);
    const observation = run.verification_type === 'observation_only';
    const scoreHtml = observation ? '<p>未自动评分</p><p class="timing-footnote">这里确认执行与产物收集，不代表任务内容正确或产物质量合格。</p>' : renderFact(run.score ?? run.checks?.score ?? run.scoring ?? run.result?.score, 'score');
    const promptHtml = run.prompt_summary ? `<section class="custom-prompt-evidence"><h3>本次任务提示词摘要</h3><pre>${esc(valueText(run.prompt_summary))}</pre>${run.prompt_sha256 ? `<p class="run-id">SHA-256 · ${esc(run.prompt_sha256)}</p>` : ''}</section>` : '';
    $('detail-title').textContent = '运行详情';
    $('detail-content').innerHTML = `
      <div class="detail-summary"><div><h3>${esc(runName(run))}</h3><p class="run-id">${esc(run.id)}</p></div>${badge(run.status)}</div>
      ${renderArtifactDownloads(products)}
      ${replayEntry(run)}
      <dl class="detail-metrics"><div><dt>平台</dt><dd>${esc(providerLabel(run.provider || p.provider))}</dd></div><div><dt>运行模式</dt><dd>${esc(modeLabel(run.mode || p.mode))}</dd></div><div><dt>已记录耗时</dt><dd>${esc(duration(runDuration(run)))}</dd></div><div><dt>开始时间 · 北京</dt><dd>${esc(formatDate(run.started_at || run.created_at))}</dd></div></dl>
      ${renderProgress(run)}
      <div class="report-entry"><div><strong>工具调用花了多长时间？</strong><p>${isTerminal(run) ? '查看模型耗时、工具调用、沙箱服务与命令进程计时，以及证据覆盖情况。' : '完整性能报告在运行结束后生成。当前进展请看上方实时状态和下方运行日志。'}</p></div><button class="button primary" type="button" data-report-id="${esc(run.id)}" ${isTerminal(run) ? '' : 'disabled'}>性能报告 · 工具耗时 ↗</button></div>
      ${run.error ? `<div class="detail-error">${esc(valueText(run.error))}</div>` : ''}
      ${isolation ? '<div class="info-strip"><p>本次评分网络隔离未验证，结果保留此限制。</p></div>' : ''}
      ${observation ? '<div class="info-strip"><p>自定义任务采用执行观测：执行结束不等于质量验收通过，请检查输出产物。</p></div>' : ''}
      <section class="detail-section"><h3>最终验收状态</h3><p class="subtle">这些检查确认最终结果，运行中的实时进展见上方。</p>${renderChecks(run.checks, observation)}</section>${promptHtml}
      <section class="detail-section"><h3>执行阶段</h3>${renderTaskTimings(run)}</section>
      <section class="detail-section detail-fact-grid"><div class="detail-fact"><h4>${observation ? '产物质量' : '独立评分'}</h4>${scoreHtml}</div><div class="detail-fact"><h4>资源清理</h4>${run.checks?.cleanup ? checkBadge(run.checks.cleanup) : renderFact(run.cleanup ?? run.result?.cleanup, 'cleanup')}${run.adapter_restored != null ? `<p class="timing-footnote">Adapter 配置：${run.adapter_restored ? '已恢复' : '尚未确认恢复'}</p>` : ''}</div></section>
      ${renderArtifactDownloads(supporting, false)}
      <section class="detail-section"><div class="detail-log-toolbar"><h3>运行日志</h3><span class="subtle" id="log-state">按后端偏移量增量读取</span></div><pre id="detail-log" class="detail-log" tabindex="0" aria-label="运行日志"></pre></section>`;
    $('detail-log').textContent = state.logText || '暂无日志，等待后端输出…';
    $('detail-log').scrollTop = nearBottom ? $('detail-log').scrollHeight : oldScroll;
    $('cancel-run-button').hidden = run.can_cancel === false || isTerminal(run) || ['needs_attention', 'cleaning'].includes(run.status) || /cancell?ing/.test(String(run.status));
    $('cancel-run-button').disabled = !state.online || state.cancelling;
    $('detail-sync').textContent = `最近同步 ${new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(new Date())}`;
  }

  async function openRun(id, updateHash = true, focusArtifacts = false) {
    if ($('report-dialog').open) $('report-dialog').close();
    state.detailId = String(id); state.detailRun = null; state.logOffset = 0; state.logText = '';
    $('detail-content').innerHTML = '<div class="empty-state"><span class="loading-spinner"></span><p>正在读取运行详情…</p></div>';
    $('cancel-run-button').hidden = true;
    if (!$('run-dialog').open) $('run-dialog').showModal();
    if (updateHash) { history.pushState(null, '', `#run=${encodeURIComponent(id)}`); selectView(); }
    await refreshDetail();
    if (focusArtifacts && state.detailId === String(id)) {
      const section = $('run-products') || $('run-artifacts-other');
      if (section) { section.scrollIntoView({ block: 'start' }); section.focus({ preventScroll: true }); }
    }
  }

  async function refreshDetail() {
    if (!state.detailId || state.detailLoading === state.detailId || !$('run-dialog').open) return;
    const id = state.detailId; state.detailLoading = id;
    try {
      const result = await api(`/runs/${encodeURIComponent(id)}`);
      if (state.detailId !== id) return;
      state.detailRun = result.run || result;
      renderDetail(state.detailRun);
      try {
        const log = await api(`/runs/${encodeURIComponent(id)}/log?offset=${encodeURIComponent(state.logOffset)}`);
        if (state.detailId !== id) return;
        const box = $('detail-log');
        const atBottom = !box || box.scrollHeight - box.scrollTop - box.clientHeight < 50;
        if (typeof log.text === 'string') state.logText += log.text;
        if (log.next_offset != null) state.logOffset = log.next_offset;
        if (state.logText.length > 600000) state.logText = '[控制台仅保留最近的日志片段，完整日志以运行产物为准]\n' + state.logText.slice(-500000);
        if (box) { box.textContent = state.logText || '暂无日志，等待后端输出…'; if (atBottom) box.scrollTop = box.scrollHeight; }
        if ($('log-state')) $('log-state').textContent = isTerminal(state.detailRun) ? '运行已结束' : '每 5 秒同步';
      } catch (err) { if (state.detailId === id && $('log-state')) $('log-state').textContent = `日志暂不可用：${err.message}`; }
    } catch (err) {
      if (state.detailId !== id) return;
      if (!state.detailRun && state.detailId === id) $('detail-content').innerHTML = `<div class="detail-error">读取失败：${esc(err.message)}</div>`;
      $('detail-sync').textContent = '详情更新失败，稍后自动重试';
    } finally { if (state.detailLoading === id) state.detailLoading = false; }
  }

  function nanoseconds(value) { return duration(value == null ? null : Number(value) / 1e9); }
  function reportCount(value) { return value == null ? '—' : esc(value); }
  function reportStatus(value) {
    const labels = { available: ['可读取', 'success'], partial: ['部分证据', 'warning'], unavailable: ['暂无证据', 'neutral'], complete: ['完整', 'success'], incomplete: ['不完整', 'warning'], missing: ['缺失', 'warning'], unknown: ['未知', 'neutral'], exact: ['精确匹配', 'success'], exact_id: ['身份精确匹配', 'success'], matched: ['已匹配', 'success'], unmatched: ['未匹配', 'warning'], ambiguous: ['关联不唯一', 'warning'], ambiguous_or_missing_identity: ['身份缺失或不唯一', 'warning'], missing_or_conflicting_invocation: ['Invocation 缺失或冲突', 'warning'], identity_only: ['仅身份关联', 'neutral'], observed: ['已测量', 'neutral'], ok: ['正常', 'success'], success: ['成功', 'success'], succeeded: ['成功', 'success'], completed: ['已完成', 'success'], returned: ['已返回', 'neutral'], error: ['错误', 'error'], failed: ['失败', 'error'], canceled: ['已取消', 'warning'], disconnected: ['连接中断', 'warning'], spawn_failed: ['进程启动失败', 'error'], running: ['运行中', 'running'], skipped: ['跳过', 'neutral'], not_enabled: ['未启用', 'neutral'] };
    const [label, cls] = labels[value] || [valueText(value, '未知'), 'neutral'];
    return `<span class="badge ${cls}" title="${esc(value || 'unknown')}">${esc(label)}</span>`;
  }
  function reportTable(headers, rows, emptyText) {
    return rows.length ? `<div class="table-scroll"><table class="report-table"><thead><tr>${headers.map(h => `<th scope="col">${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>` : `<p class="report-empty">${esc(emptyText || '当前没有可用记录；缺失不能视为零耗时。')}</p>`;
  }
  function shortIdentity(value) { return value == null ? '—' : `<code class="report-identity" title="${esc(value)}">${esc(value)}</code>`; }
  function renderToolReport(report) {
    const tools = Array.isArray(report.tools) ? [...report.tools] : [];
    const field = state.toolSort;
    tools.sort((a, b) => {
      const av = a[field] == null ? -1 : Number(a[field]);
      const bv = b[field] == null ? -1 : Number(b[field]);
      return bv - av;
    });
    const maximum = Math.max(0, ...tools.map(t => Number(t.native_duration_ns) || 0));
    return reportTable(['工具 / 调用标识', '原生工具 span', '沙箱 Worker 服务', '命令进程墙钟', '退出码 / 关联'], tools.map(tool => {
      const ratio = maximum > 0 && tool.native_duration_ns != null ? Math.min(100, Math.max(0, Number(tool.native_duration_ns) / maximum * 100)) : 0;
      const exits = Array.isArray(tool.exit_codes) ? tool.exit_codes.map(value => value == null ? '未知' : String(value)).join('、') : valueText(tool.exit_codes, '—');
      return [`<strong>${esc(tool.tool_name || '未命名工具')}</strong> ${reportStatus(tool.status)}${shortIdentity(tool.tool_call_id)}${tool.request_id ? `<span class="report-cell-note">模型请求 ${esc(tool.request_id)}</span>` : ''}`, `<span class="report-time">${esc(nanoseconds(tool.native_duration_ns))}</span><span class="report-bar level-${Math.round(ratio / 10)}" aria-hidden="true"><span></span></span>`, `<span class="report-time">${esc(nanoseconds(tool.worker_duration_ns))}</span>`, `<span class="report-time">${esc(nanoseconds(tool.command_duration_ns))}</span>`, `<span class="report-cell-note">退出码 ${esc(exits)}</span>${reportStatus(tool.association_status)}`];
    }), '没有原生工具计时记录。下方仍会保留已收到的 Worker 或命令证据。');
  }

  function renderReport(report) {
    const summary = report.summary || {};
    const run = state.data?.runs.find(r => String(r.id) === state.reportId);
    const warnings = Array.isArray(report.warnings) ? report.warnings : [];
    const notes = Array.isArray(report.measurement_notes) ? report.measurement_notes : [];
    const phases = Array.isArray(report.phases) ? report.phases : [];
    const requests = Array.isArray(report.model_requests) ? report.model_requests : [];
    const workers = Array.isArray(report.worker_calls) ? report.worker_calls : [];
    const commands = Array.isArray(report.commands) ? report.commands : [];
    const coverage = Array.isArray(report.coverage) ? report.coverage : [];
    const sources = Array.isArray(report.sources) ? report.sources : [];
    const stageNames = { sandbox_create_duration: '创建 sandbox', sandbox_prepare_duration: '准备工作目录', bridge_prepare_duration: '准备工具 Bridge', harness_start_duration: '启动 Harness', runtime_execution_duration: '任务运行阶段', stop_revoke_duration: '停止与撤销授权', verifier_duration: run?.verification_type === 'observation_only' ? '产物采集' : '独立评分 / 产物采集', cleanup_duration: '资源清理' };
    Object.entries(stageNames).forEach(([name, label]) => { stageNames[name.replace(/_duration$/, '')] = label; });
    const coverageNames = { native_tool_to_worker: '原生工具到 Worker 的关联', native_bash_to_process: 'Bash 工具到命令进程的关联', native_tool_spans: '原生工具 span', sandbox_worker: '沙箱 Worker 服务', sandbox_process: '命令进程', model_requests: '模型请求', model_events: '模型事件' };
    const layers = [['model', '模型请求', '模型请求自身记录的耗时'], ['tools', '原生工具 span', '包含 Harness、Bridge 和通信等开销'], ['workers', '沙箱 Worker 服务', 'Worker 接收并处理工具请求的耗时'], ['commands', '命令进程墙钟', '命令从开始到结束，包含等待与 I/O']];
    const cards = layers.map(([key, label, explanation]) => {
      const stat = summary[key] || {};
      return `<div class="report-stat"><h3>${esc(label)} · 累计</h3><strong>${esc(nanoseconds(stat.sum_ns))}</strong><p>有计时 ${reportCount(stat.measured_count)} / 记录 ${reportCount(stat.count)}</p><p>最长 ${esc(nanoseconds(stat.maximum_ns))} · 失败 ${reportCount(stat.failed_count)}</p><span>${esc(explanation)}</span></div>`;
    }).join('');
    $('report-content').innerHTML = `<div class="detail-summary"><div><h3>${esc(run ? runName(run) : report.task_name || '运行性能报告')}</h3><p class="run-id">${esc(state.reportId)}</p></div>${reportStatus(report.status)}</div>
      <div class="report-intro"><p><strong>整次运行耗时：${esc(nanoseconds(summary.runtime_ns))}</strong></p><p>先看工具耗时列表定位慢调用，再查看 Worker 和命令证据。各层计时范围不同且可能重叠，累计值不能相加，也不能直接相减当作网络开销；命令墙钟时间不等于 CPU 时间。</p></div>
      ${warnings.length ? `<div class="report-warning"><h3>证据与测量限制</h3><ul>${warnings.map(w => `<li>${esc(valueText(w))}</li>`).join('')}</ul></div>` : ''}
      <div class="report-stats">${cards}</div>
      <section class="detail-section"><h3>运行阶段</h3>${reportTable(['阶段', '耗时', '状态', '时钟来源'], phases.map(p => [esc(stageNames[p.name] || p.name || '未命名阶段'), esc(nanoseconds(p.duration_ns)), reportStatus(p.status), esc(valueText(p.clock_domain, '未记录'))]))}</section>
      <section class="detail-section"><div class="report-section-heading"><div><h3>工具耗时 · 从慢调用开始</h3><p>“—”表示没有测量。未匹配的记录仍保留在后面的原始分层列表中。</p></div><label class="report-sort">排序<select id="report-tool-sort"><option value="native_duration_ns">原生工具耗时 ↓</option><option value="worker_duration_ns">Worker 服务耗时 ↓</option><option value="command_duration_ns">命令进程耗时 ↓</option></select></label></div><div id="report-tools-table">${renderToolReport(report)}</div></section>
      <section class="detail-section"><h3>观测覆盖情况</h3><p class="timing-footnote">未知分母不能视为全量覆盖；完整记录、精确身份关联和实际计时是不同证据。</p>${reportTable(['证据来源', '预期记录', '已观测', '完整记录', '精确匹配', '状态'], coverage.map(c => [esc(coverageNames[c.source] || valueText(c.source)), reportCount(c.expected_count), reportCount(c.observed_count), reportCount(c.complete_count), reportCount(c.exact_match_count), reportStatus(c.status)]), '尚无覆盖率统计，不能据此声称全链路观测完整。')}</section>
      <section class="detail-section report-records"><details><summary>模型请求明细 <span>${requests.length} 条</span></summary><p class="timing-footnote">逐次请求耗时。这里不显示模型提示词或返回内容。</p>${reportTable(['模型请求', '耗时', '状态'], requests.map(r => [shortIdentity(r.request_id), esc(nanoseconds(r.duration_ns)), reportStatus(r.status)]))}</details>
      <details><summary>沙箱 Worker 服务明细 <span>${workers.length} 条</span></summary><p class="timing-footnote">包含服务端处理，不等于命令进程耗时。未关联记录同样保留。</p>${reportTable(['工具调用 / Invocation', '类型 / 方法', '服务耗时', '结果', '退出码', '时钟来源'], workers.map(w => [`${shortIdentity(w.tool_call_id)}${shortIdentity(w.invocation_id)}`, `${esc(valueText(w.kind))}<span class="report-cell-note">${esc(valueText(w.method))}</span>`, esc(nanoseconds(w.duration_ns)), reportStatus(w.outcome), reportCount(w.exit_code), esc(valueText(w.clock_domain, '未记录'))]))}</details>
      <details><summary>命令进程明细 <span>${commands.length} 条</span></summary><p class="timing-footnote">命令墙钟时间包含 CPU、I/O 和等待。仅凭该时间无法判断内核、文件系统或网络瓶颈。</p>${reportTable(['工具调用 / Invocation', '进程标识', '墙钟耗时', '退出码', '状态', '时钟来源'], commands.map(c => [`${shortIdentity(c.tool_call_id)}${shortIdentity(c.invocation_id)}`, shortIdentity(c.process_id), esc(nanoseconds(c.duration_ns)), reportCount(c.exit_code), reportStatus(c.status), esc(valueText(c.clock_domain, '未记录'))]))}</details>
      <details><summary>测量口径与证据文件 <span>${sources.length} 个来源</span></summary>${notes.length ? `<ul class="measurement-notes">${notes.map(n => `<li>${esc(valueText(n))}</li>`).join('')}</ul>` : '<p class="timing-footnote">各计时源使用自己的时钟，不跨时钟直接计算差值。</p>'}${reportTable(['相对路径', '文件大小', 'SHA-256'], sources.map(s => [shortIdentity(s.path), s.bytes == null ? '—' : `${esc(s.bytes)} 字节`, shortIdentity(s.sha256)]), '没有可用的证据文件清单。')}</details></section>`;
    $('report-tool-sort').value = state.toolSort;
    $('report-tool-sort').addEventListener('change', event => { state.toolSort = event.target.value; $('report-tools-table').innerHTML = renderToolReport(report); });
    $('download-report').href = `${apiBase}/runs/${encodeURIComponent(state.reportId)}/report?download=1`;
    $('download-report').hidden = false;
    $('report-sync').textContent = `读取于 ${new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(new Date())} · 按需刷新`;
  }

  async function openReport(id, updateHash = true) {
    if ($('run-dialog').open) $('run-dialog').close();
    state.reportId = String(id); state.report = null;
    $('report-content').innerHTML = '<div class="empty-state"><span class="loading-spinner"></span><p>正在读取工具执行证据与计时…</p></div>';
    $('download-report').hidden = true;
    $('report-sync').textContent = '正在读取报告';
    if (!$('report-dialog').open) $('report-dialog').showModal();
    if (updateHash) { history.pushState(null, '', `#report=${encodeURIComponent(id)}`); selectView(); }
    await refreshReport();
  }

  async function refreshReport() {
    const id = state.reportId;
    if (!id || state.reportLoading === id || !$('report-dialog').open) return;
    state.reportLoading = id; $('refresh-report').disabled = true;
    try {
      const result = await api(`/runs/${encodeURIComponent(id)}/report`);
      if (state.reportId !== id) return;
      if (!result.report || typeof result.report !== 'object') throw new Error('报告接口未提供可读报告。');
      state.report = result.report;
      renderReport(result.report);
    } catch (err) {
      if (state.reportId !== id) return;
      if (!state.report) $('report-content').innerHTML = `<div class="detail-error">性能报告读取失败：${esc(err.message)}</div><p class="timing-footnote">这表示报告暂不可用，不代表运行失败。可返回运行详情查看状态与日志。</p>`;
      $('report-sync').textContent = `更新失败：${err.message}`;
    } finally { if (state.reportLoading === id) { state.reportLoading = false; $('refresh-report').disabled = false; } }
  }

  async function refreshState() {
    if (state.loading) return;
    state.loading = true; $('refresh-button').disabled = true; $('refresh-button').classList.add('is-refreshing');
    try {
      const data = await api('/state');
      if (!Array.isArray(data.profiles) || !Array.isArray(data.runs) || !Array.isArray(data.tapes)) throw new Error('状态接口缺少配置、运行或 Tape 列表，请检查后端响应。');
      state.data = data; state.online = true;
      $('global-error').hidden = true;
      renderEnvironment(); initFilters(); renderProfiles(); renderCustomProfiles(); renderPromptTemplates(); renderCurrent(); renderRuns(); renderTapes();
      $('updated-at').textContent = `更新于 ${new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(new Date())}`;
    } catch (err) {
      state.online = false;
      $('global-error').textContent = `${err.message}${state.data ? ' 页面显示上次同步的数据，启动操作已禁用。' : ' 尚未取得真实数据，未启动任何任务。'}`;
      $('global-error').hidden = false;
      if (!state.data) {
        $('profile-catalog').innerHTML = '<div class="empty-state compact"><h3>配置目录暂不可用</h3><p>请恢复后端连接后刷新页面。</p></div>';
        $('current-run-content').innerHTML = '<div class="empty-state"><div class="empty-symbol">' + icons.box + '</div><h3>无法获取运行状态</h3><p>连接恢复后将自动更新。</p></div>';
        $('current-status').textContent = '未连接';
        $('all-runs').innerHTML = $('recent-runs').innerHTML = '<div class="empty-state compact"><p>尚未取得运行记录。</p></div>';
        $('tape-list').innerHTML = '<div class="empty-state compact"><p>尚未取得 Tape 列表。</p></div>';
        $('profile-count').textContent = '未连接';
        $('prompt-templates').innerHTML = '<div class="empty-state compact"><p>尚未取得真实模板目录；仍可编写自己的任务。</p></div>';
        $('template-count').textContent = '未连接';
      }
    } finally { state.loading = false; renderConnection(); updateLaunchButton(); updateCustomButton(); updateReplayButton(); }
  }

  async function launch(event) {
    event.preventDefault();
    if ($('launch-button').disabled || state.launching) return;
    const p = selectedProfile(); if (!p) return;
    state.launching = true; showLaunchError(''); showNotice(''); updateLaunchButton(); updateCustomButton();
    try {
      const result = await api('/runs', { method: 'POST', body: JSON.stringify({ profile_id: p.id, acknowledge_cost: true, assume_network_isolation: p.requires_isolation_assumption ? $('isolation-ack').checked : false }) });
      const run = result.run || result;
      resetAcknowledgements();
      showNotice(run.id ? `运行请求已提交：${run.id}。正在同步后端执行状态。` : '运行请求已提交，正在核对后端运行记录。');
      await refreshState();
      if (run.id) await openRun(run.id);
    } catch (err) {
      showLaunchError(`${err.message} 如请求超时，请先核对运行记录，避免重复提交。`);
      await refreshState();
    } finally { state.launching = false; updateLaunchButton(); updateCustomButton(); }
  }

  async function cancelRun() {
    if (!state.detailId || state.cancelling) return;
    const id = state.detailId;
    state.cancelling = true; $('confirm-cancel-button').disabled = true; $('cancel-error').hidden = true;
    try {
      await api(`/runs/${encodeURIComponent(id)}/cancel`, { method: 'POST', body: '{}' });
      $('cancel-dialog').close();
      showNotice(`已提交取消请求：${id}。请继续查看清理结果。`);
      await refreshState(); await refreshDetail();
    } catch (err) { $('cancel-error').textContent = err.message; $('cancel-error').hidden = false; }
    finally { state.cancelling = false; $('confirm-cancel-button').disabled = false; }
  }

  function init() {
    selectView();
    window.addEventListener('hashchange', selectView);
    $('refresh-button').addEventListener('click', async () => { await refreshState(); await refreshDetail(); });
    for (const [key] of filterDefs) $(`${key}-select`).addEventListener('change', updateProfileSelect);
    $('profile-select').addEventListener('change', e => selectProfile(e.target.value, false));
    $('cost-ack').addEventListener('change', updateLaunchButton); $('isolation-ack').addEventListener('change', updateLaunchButton);
    $('launch-form').addEventListener('submit', launch);
    $('custom-form').addEventListener('submit', launchCustom);
    $('custom-profile-select').addEventListener('change', e => { state.customProfileId = e.target.value; resetCustomAcknowledgements(); renderCustomProfiles(); });
    for (const id of ['custom-prompt', 'custom-name']) $(id).addEventListener('input', () => { state.customTemplateEdited = Boolean(state.customTemplateId); resetCustomAcknowledgements(); updateCustomButton(); });
    $('custom-cost-ack').addEventListener('change', updateCustomButton);
    $('custom-isolation-ack').addEventListener('change', updateCustomButton);
    $('undo-template').addEventListener('click', undoTemplate);
    $('run-search').addEventListener('input', e => { state.search = e.target.value; if (state.data) renderRuns(); });
    document.addEventListener('click', e => {
      const profile = e.target.closest('[data-select-profile]');
      if (profile && !state.launching) selectProfile(profile.dataset.selectProfile);
      const run = e.target.closest('[data-run-id]');
      if (run) openRun(run.dataset.runId);
      const artifacts = e.target.closest('[data-artifacts-run]');
      if (artifacts) openRun(artifacts.dataset.artifactsRun, true, true);
      const replayButton = e.target.closest('[data-replay-run]');
      if (replayButton) openReplay(replayButton.dataset.replayRun);
      const report = e.target.closest('[data-report-id]');
      if (report) openReport(report.dataset.reportId);
      const template = e.target.closest('[data-prompt-template]');
      if (template) fillTemplate(template.dataset.promptTemplate);
      const category = e.target.closest('[data-template-category]');
      if (category) { state.templateCategory = category.dataset.templateCategory; renderPromptTemplates(); }
    });
    $('replay-form').addEventListener('submit', launchReplay);
    $('replay-cost-ack').addEventListener('change', updateReplayButton);
    $('replay-policy').addEventListener('change', () => { if (replay.attempted) return; replay.requestId = null; $('replay-cost-ack').checked = false; $('replay-error').hidden = true; refreshReplay(); });
    $('replay-timing').addEventListener('change', () => { if (!replay.attempted) replay.requestId = null; updateReplayButton(); });
    $('refresh-replay').addEventListener('click', refreshReplay);
    $('close-replay').addEventListener('click', () => { if (!replay.submitting) $('replay-dialog').close(); });
    $('replay-dialog').addEventListener('cancel', event => { if (replay.submitting) event.preventDefault(); });
    $('replay-dialog').addEventListener('close', () => { if (!$('replay-dialog').open) { replay.revision++; replay.loading = false; } });
    $('close-detail').addEventListener('click', () => $('run-dialog').close());
    $('run-dialog').addEventListener('close', () => { if ($('run-dialog').open) return; state.detailId = null; state.detailRun = null; if (location.hash.startsWith('#run=')) { history.replaceState(null, '', '#runs'); selectView(); } });
    $('close-report').addEventListener('click', () => $('report-dialog').close());
    $('report-dialog').addEventListener('close', () => { if ($('report-dialog').open) return; state.reportId = null; state.report = null; if (location.hash.startsWith('#report=')) { history.replaceState(null, '', '#runs'); selectView(); } });
    $('refresh-report').addEventListener('click', refreshReport);
    $('report-run-detail').addEventListener('click', () => { if (state.reportId) openRun(state.reportId); });
    $('report-run-artifacts').addEventListener('click', () => { if (state.reportId) openRun(state.reportId, true, true); });
    $('cancel-run-button').addEventListener('click', () => { $('cancel-error').hidden = true; $('cancel-dialog').showModal(); });
    $('keep-run-button').addEventListener('click', () => $('cancel-dialog').close());
    $('confirm-cancel-button').addEventListener('click', cancelRun);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) { refreshState(); refreshDetail(); } });
    refreshState();
    setInterval(() => { if (!document.hidden) { refreshState(); refreshDetail(); } }, 5000);
  }
  document.addEventListener('DOMContentLoaded', init, { once: true });
})();
