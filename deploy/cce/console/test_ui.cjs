#!/usr/bin/env node
'use strict';
// Run only on the approved Linux environment. All APIs below are isolated fixtures.
// Usage: ARIES_CHROMIUM_PATH=/path/to/chromium node test_ui.cjs
// Optional: ARIES_PLAYWRIGHT_MODULE=/absolute/playwright; ARIES_UI_ARTIFACT_DIR=/tmp/ui-proof
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require(process.env.ARIES_PLAYWRIGHT_MODULE || 'playwright');

const NOW = new Date().toISOString();
const injection = '<img src=x onerror="window.__unsafeEvidence=1">';
const active = {
  id: 'running-ui-run', task_name: 'UI fixture · 正在制作 PPT', status: 'running',
  provider: 'huawei-agentsphere', mode: 'record', verification_type: 'observation_only',
  started_at: NOW, can_cancel: true, checks: { model: 'pending', harness: 'pending', cleanup: 'pending', evaluation: 'not_enabled' },
  progress: { phase: 'Harness 正在执行', elapsed_seconds: 241, last_activity_at: NOW, idle_seconds: 95,
    evidence_complete: false, notes: ['正在读取日志'],
    model: { requests_started: 8, requests_completed: 7, active_turn: 8, status: 'streaming' } },
};
const completed = {
  id: 'completed-ui-run', task_name: 'UI fixture · 工具性能证据', status: 'completed',
  provider: 'huawei-agentsphere', mode: 'record', verification_type: 'observation_only',
  workload: 'custom-prompt-v1', replay: { available: true },
  started_at: NOW, duration_seconds: 62, can_cancel: false,
  checks: { model: 'passed', harness: 'passed', cleanup: 'passed', evaluation: 'not_enabled' },
  progress: { phase: '执行完成', elapsed_seconds: 62, last_activity_at: NOW, idle_seconds: 1,
    evidence_complete: false, notes: ['已保留失败工具'],
    model: { requests_started: 3, requests_completed: 3, active_turn: null, status: 'finished' } },
};
const artifactBytes = Buffer.from([0x50, 0x4b, 0x03, 0x04, 0x00, 0xff, 0x01, 0x02]);
completed.artifacts = [
  { id: 'smoke-file', name: 'projects/example/_smoke.pptx', size_bytes: 5489, url: 'api/runs/completed-ui-run/artifacts/smoke-file' },
  { id: 'pptx-file', name: 'output/final.pptx', size_bytes: artifactBytes.length, url: 'api/runs/completed-ui-run/artifacts/pptx-file?evidence=fixture' },
  { id: 'pdf-file', name: 'output/final.pdf', size_bytes: 2048, url: '/console/api/runs/completed-ui-run/artifacts/pdf-file' },
  { id: 'xlsx-file', name: 'output/data.xlsx', size_bytes: 4096, url: 'api/runs/completed-ui-run/artifacts/xlsx-file' },
  { id: 'docx-file', name: 'output/report.docx', size_bytes: 8192, url: 'api/runs/completed-ui-run/artifacts/docx-file' },
  { id: 'code-file', name: 'output/build.py', size_bytes: 100, url: 'api/runs/completed-ui-run/artifacts/code-file' },
  { id: 'evidence-file', name: 'run-result.json', size_bytes: 500, url: 'api/runs/completed-ui-run/artifacts/evidence-file' },
  { id: 'untrusted-link', name: 'external.pptx', size_bytes: 10, url: 'https://outside.invalid/should-not-open' },
  { id: 'unsafe-link', name: 'unsafe.pptx', size_bytes: 10, url: 'javascript:alert(1)' },
];
const ns = seconds => seconds * 1e9;
const report = {
  schema_version: 1, run_id: completed.id, status: 'partial',
  summary: { runtime_ns: ns(62),
    model: { count: 3, measured_count: 3, sum_ns: ns(20), maximum_ns: ns(9), failed_count: 0 },
    tools: { count: 3, measured_count: 2, sum_ns: ns(10), maximum_ns: ns(9), failed_count: 1 },
    workers: { count: 2, measured_count: 2, sum_ns: ns(5), maximum_ns: ns(4), failed_count: 0 },
    commands: { count: 1, measured_count: 1, sum_ns: ns(3), maximum_ns: ns(3), failed_count: 1 } },
  phases: [{ name: 'runtime_execution', status: 'observed', duration_ns: ns(50), clock_domain: 'controller_task_timing' },
    { name: 'verifier', status: 'observed', duration_ns: ns(2), clock_domain: 'controller_task_timing' }],
  model_requests: [{ request_id: 'request-1', status: 'succeeded', duration_ns: ns(9) }],
  tools: [
    { tool_call_id: 'slow-native', tool_name: 'native-slow', request_id: 'request-1', status: 'failed', native_duration_ns: ns(9), worker_duration_ns: ns(1), command_duration_ns: null, exit_codes: [], association_status: 'exact_id' },
    { tool_call_id: 'slow-worker', tool_name: 'worker-slow', request_id: 'request-2', status: 'succeeded', native_duration_ns: ns(1), worker_duration_ns: ns(4), command_duration_ns: ns(3), exit_codes: [2], association_status: 'exact_id' },
    { tool_call_id: 'missing-tool', tool_name: injection, request_id: 'request-3', status: 'unknown', native_duration_ns: null, worker_duration_ns: null, command_duration_ns: null, exit_codes: [], association_status: 'ambiguous_or_missing_identity' },
  ],
  worker_calls: [{ tool_call_id: 'slow-worker', invocation_id: 'worker-invocation', kind: 'command', method: 'exec', duration_ns: ns(4), outcome: 'returned', status: 'succeeded', exit_code: 2, clock_domain: 'sandbox_worker_monotonic' }],
  commands: [{ tool_call_id: 'slow-worker', invocation_id: 'worker-invocation', process_id: 'process-1', duration_ns: ns(3), exit_code: 2, status: 'failed', clock_domain: 'sandbox_process_monotonic' }],
  coverage: [{ source: 'native_tool_spans', expected_count: 3, observed_count: 3, complete_count: 2, exact_match_count: 2, status: 'partial' },
    { source: 'sandbox_worker', expected_count: null, observed_count: 2, complete_count: 2, exact_match_count: 2, status: 'partial' }],
  sources: [{ path: 'fixture/evidence.json', bytes: 129, sha256: 'ab'.repeat(32) }],
  warnings: [`测试用不可信日志：${injection}`], measurement_notes: ['跨时钟不相减，失败记录不排除。'],
};
const emptyReport = { schema_version: 1, status: 'unavailable', summary: {}, phases: [], model_requests: [], tools: [], worker_calls: [], commands: [], coverage: [], sources: [], warnings: [], measurement_notes: [] };
const customTape = { id: 'custom-tape-fixture', name: '自定义任务 Tape', workload: 'custom-prompt-v1', run_id: completed.id, provider: 'huawei-agentsphere', turns: 3, ready: false, blocked_reason: '管理员固定配置' };
let fixtureBusy = true;
let replayBlocked = false;
let replayOfflineFailure = false;
let replaySubmitFailures = 0;
const replayPosts = [];
let createdReplay = null;
const replayEvidence = { ready: true, source_run_id: completed.id, timing: 'zero', allowed_timings: ['zero', 'recorded'], policy: 'workload', allowed_policies: ['workload', 'strict'], prompt_sha256: 'aa'.repeat(32), tape_sha256: 'bb'.repeat(32), turns: 30, tool_calls: 35, provider: 'huawei-agentsphere', harness: 'jiuwen', prompt_summary: injection, resources: { cpu: 2, memory_mb: 4096 }, sandbox_template: 'pinned-template', harness_image: 'image@sha256:' + 'cc'.repeat(32), task_timeout_seconds: 900 };
const requests = [];
const securityPolicy = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'";
const webRoot = path.join(__dirname, 'web');
const json = (res, status, data, download) => {
  res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...(download ? { 'Content-Disposition': 'attachment; filename="fixture-report.json"' } : {}) });
  res.end(JSON.stringify(data));
};
const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://fixture.invalid');
  requests.push({ method: req.method, path: url.pathname, search: url.search });
  if (req.method === 'POST' && url.pathname === '/console/api/runs/completed-ui-run/replay') {
    let body = ''; req.on('data', chunk => body += chunk); req.on('end', () => {
      const payload = JSON.parse(body); replayPosts.push(payload);
      if (replaySubmitFailures-- > 0) return json(res, 503, { error: '模拟提交响应丢失' });
      createdReplay = { ...completed, id: `fixture-replay-${replayPosts.length}`, mode: 'replay', replay_source_run_id: completed.id, replay_tape_sha256: replayEvidence.tape_sha256, replay_policy: payload.policy, replay_timing: payload.timing };
      return json(res, 202, { run: createdReplay });
    }); return;
  }
  if (req.method !== 'GET') return json(res, 405, { error: 'Fixture disallows other mutations' });
  if (url.pathname === '/console/api/runs/completed-ui-run/replay') {
    if (replayOfflineFailure) return json(res, 503, { error: '核验暂不可用 <fixture>' });
    return json(res, 200, { replay: { ...replayEvidence, policy: url.searchParams.get('policy') || 'workload', ready: !replayBlocked, blocked_reason: replayBlocked ? 'Tape 内容不完整 <fixture>' : '' } });
  }
  if (url.pathname === '/console/api/state') return json(res, 200, { environment: { name: '隔离 UI 测试', max_concurrent_runs: 1 }, profiles: [], prompt_templates: [], runs: [active, completed, ...(createdReplay ? [createdReplay] : [])], tapes: [customTape], active_run_id: fixtureBusy ? active.id : null });
  if (url.pathname === '/console/api/runs/completed-ui-run/artifacts/pptx-file') {
    res.writeHead(200, { 'Content-Type': 'application/vnd.openxmlformats-officedocument.presentationml.presentation', 'Content-Disposition': 'attachment; filename="final.pptx"', 'Content-Length': artifactBytes.length });
    res.end(artifactBytes); return;
  }
  const match = url.pathname.match(/^\/console\/api\/runs\/([^/]+)(?:\/(report|log))?$/);
  if (match) {
    const [, id, resource] = match;
    if (resource === 'report') {
      if (id === 'broken-ui-run') return json(res, 503, { error: '证据读取失败 <fixture-error>' });
      const data = id === 'empty-ui-run' ? emptyReport : report;
      return json(res, 200, { report: data }, url.searchParams.get('download') === '1');
    }
    if (resource === 'log') return json(res, 200, { text: '', next_offset: 0 });
    return json(res, 200, { run: id === active.id ? active : id === createdReplay?.id ? createdReplay : { ...completed, id } });
  }
  const files = { '/console/': ['index.html', 'text/html; charset=utf-8'], '/console/index.html': ['index.html', 'text/html; charset=utf-8'], '/console/app.js': ['app.js', 'application/javascript; charset=utf-8'], '/console/style.css': ['style.css', 'text/css; charset=utf-8'] };
  if (!files[url.pathname]) { res.writeHead(404); res.end(); return; }
  const [file, contentType] = files[url.pathname];
  res.writeHead(200, { 'Content-Type': contentType, 'Content-Security-Policy': securityPolicy, 'Cache-Control': 'no-store' });
  res.end(fs.readFileSync(path.join(webRoot, file)));
});
const results = [];
let browser;
const evidenceDir = process.env.ARIES_UI_ARTIFACT_DIR;
const countReports = id => requests.filter(r => r.path === `/console/api/runs/${id}/report` && !r.search).length;
async function check(name, operation) { await operation(); results.push({ name, passed: true }); process.stdout.write(`PASS ${name}\n`); }
async function screenshot(page, name) { if (evidenceDir) await page.screenshot({ path: path.join(evidenceDir, name), fullPage: true }); }
async function main() {
  if (process.platform !== 'linux') throw new Error('UI tests must run on the approved remote Linux host.');
  if (evidenceDir) fs.mkdirSync(evidenceDir, { recursive: true });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = `http://127.0.0.1:${server.address().port}/console/`;
  browser = await chromium.launch({ headless: true, ...(process.env.ARIES_CHROMIUM_PATH ? { executablePath: process.env.ARIES_CHROMIUM_PATH } : {}) });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, acceptDownloads: true });
  const scriptErrors = [];
  const policyErrors = [];
  page.on('pageerror', error => scriptErrors.push(error.message));
  page.on('console', msg => { if (msg.type() === 'error' && /Content Security Policy|violates|Refused to/.test(msg.text())) policyErrors.push(msg.text()); });

  await check('initial #report deep link opens report, preserves failure and missing timings', async () => {
    await page.goto(`${origin}#report=${completed.id}`);
    await page.locator('#report-tools-table tbody tr').first().waitFor();
    assert.equal(await page.locator('#report-dialog').evaluate(el => el.open), true);
    assert.equal(await page.locator('#view-runs').isVisible(), true);
    assert.equal(await page.locator('#run-dialog').evaluate(el => el.open), false);
    assert.match(await page.locator('#report-tools-table tbody tr').first().innerText(), /native-slow.*失败/s);
    assert.match(await page.locator('#report-tools-table tbody tr').nth(2).innerText(), /—/);
    assert.match(await page.locator('#report-content').innerText(), /整次运行耗时/);
    assert.match(await page.locator('#report-content').innerText(), /累计值不能相加/);
    assert.match(await page.locator('#report-content').innerText(), /任务运行阶段/);
  });
  await check('evidence strings are escaped and no inline style violates CSP', async () => {
    assert.ok((await page.locator('#report-content').innerText()).includes(injection));
    assert.equal(await page.locator('#report-content img').count(), 0);
    assert.equal(await page.evaluate(() => window.__unsafeEvidence), undefined);
    assert.equal(await page.locator('#report-tools-table [style]').count(), 0);
    const barWidth = await page.locator('#report-tools-table .report-bar > span').first().evaluate(el => el.getBoundingClientRect().width);
    assert.ok(barWidth > 0, 'CSP-compatible timing bar must render');
  });
  await check('tool sorting changes the slowest row without another report request', async () => {
    const before = countReports(completed.id);
    await page.selectOption('#report-tool-sort', 'worker_duration_ns');
    assert.match(await page.locator('#report-tools-table tbody tr').first().innerText(), /worker-slow/);
    await page.selectOption('#report-tool-sort', 'command_duration_ns');
    assert.match(await page.locator('#report-tools-table tbody tr').first().innerText(), /worker-slow/);
    assert.equal(countReports(completed.id), before);
  });
  await check('background state polling does not reload the full report', async () => {
    const beforeReports = countReports(completed.id);
    const beforeState = requests.filter(r => r.path.endsWith('/api/state')).length;
    await page.waitForFunction(() => document.querySelector('#connection-state').textContent.includes('已连接'));
    await page.waitForTimeout(5500);
    assert.ok(requests.filter(r => r.path.endsWith('/api/state')).length > beforeState);
    assert.equal(countReports(completed.id), beforeReports);
  });
  await check('model, worker and process evidence remain separate and failures stay visible', async () => {
    const details = page.locator('#report-content .report-records details');
    assert.equal(await details.count(), 4);
    await details.nth(2).locator('summary').click();
    assert.match(await details.nth(2).innerText(), /process-1/);
    assert.match(await details.nth(2).innerText(), /失败/);
    assert.match(await details.nth(2).innerText(), /仅凭该时间无法判断/);
    await screenshot(page, 'report-fixture.png');
  });
  await check('download is a report attachment and preserves failed evidence', async () => {
    const downloadEvent = page.waitForEvent('download');
    await page.locator('#download-report').click();
    const download = await downloadEvent;
    assert.equal(download.suggestedFilename(), 'fixture-report.json');
    const decoded = JSON.parse(fs.readFileSync(await download.path(), 'utf8'));
    assert.equal(decoded.report.tools[0].status, 'failed');
    assert.equal(decoded.report.tools[2].native_duration_ns, null);
  });
  await check('report returns to run details and browser back preserves deep-link navigation', async () => {
    await page.locator('#report-run-detail').click();
    await page.locator('#detail-content .run-progress').waitFor();
    assert.equal(new URL(page.url()).hash, `#run=${completed.id}`);
    assert.equal(await page.locator('#run-dialog').evaluate(el => el.open), true);
    assert.equal(await page.locator('#report-dialog').evaluate(el => el.open), false);
    await page.locator('#detail-content [data-report-id]').click();
    await page.locator('#report-tools-table').waitFor();
    assert.equal(new URL(page.url()).hash, `#report=${completed.id}`);
    await page.goBack();
    await page.locator('#detail-content .run-progress').waitFor();
    assert.equal(new URL(page.url()).hash, `#run=${completed.id}`);
    assert.equal(await page.locator('#run-dialog').evaluate(el => el.open), true);
  });
  await check('run details foreground downloadable office products and separate source evidence', async () => {
    await page.goto(`${origin}#run=${completed.id}`);
    await page.locator('#run-products .product-download').first().waitFor();
    assert.equal(await page.locator('#run-products .product-download').count(), 5);
    assert.equal(await page.locator('#run-products .product-download').first().getAttribute('download'), 'final.pptx');
    assert.equal(await page.locator('#run-products a[download="_smoke.pptx"]').count(), 1);
    assert.equal(await page.locator('#run-artifacts-other .supporting-download').count(), 2);
    const productText = await page.locator('#run-products').innerText();
    assert.match(productText, /产物下载/);
    assert.match(productText, /PPTX/);
    assert.match(productText, /final\.pptx/);
    assert.match(productText, /8 B/);
    assert.doesNotMatch(productText, /external\.pptx|unsafe\.pptx|build\.py/);
    const product = page.locator('#run-products a[download="final.pptx"]');
    assert.equal(await product.getAttribute('target'), null);
    assert.equal(await product.getAttribute('href'), `${origin}api/runs/completed-ui-run/artifacts/pptx-file?evidence=fixture`);
    assert.ok(await page.locator('#run-products').evaluate(el => Boolean(el.compareDocumentPosition(document.querySelector('#detail-content .detail-metrics')) & Node.DOCUMENT_POSITION_FOLLOWING)));
    assert.match(await page.locator('#run-artifacts-other').innerText(), /其他输出与运行证据/);
    await screenshot(page, 'artifacts-fixture.png');
  });
  await check('product download preserves API-provided URL, exact bytes and current page', async () => {
    const beforeUrl = page.url();
    const downloadEvent = page.waitForEvent('download');
    await page.locator('#run-products a[download="final.pptx"]').click();
    const download = await downloadEvent;
    assert.equal(download.suggestedFilename(), 'final.pptx');
    assert.deepEqual(fs.readFileSync(await download.path()), artifactBytes);
    assert.equal(page.url(), beforeUrl);
    assert.ok(requests.some(r => r.path.endsWith('/artifacts/pptx-file') && r.search === '?evidence=fixture'));
  });
  await check('run list and performance report both lead directly to artifact downloads', async () => {
    await page.locator('#close-detail').click();
    const shortcut = page.locator(`#all-runs [data-artifacts-run="${completed.id}"]`);
    await shortcut.waitFor();
    assert.equal(await shortcut.innerText(), '下载产物 (5)');
    await shortcut.click();
    await page.waitForFunction(() => document.activeElement?.id === 'run-products');
    await page.locator('#detail-content [data-report-id]').click();
    await page.locator('#report-tools-table').waitFor();
    await page.locator('#report-run-artifacts').click();
    await page.waitForFunction(() => document.activeElement?.id === 'run-products');
    assert.equal(new URL(page.url()).hash, `#run=${completed.id}`);
  });
  await check('custom Tape and completed run expose preflight entries without starting a task', async () => {
    await page.goto(`${origin}#tapes`);
    await page.locator('#tape-list [data-replay-run]').waitFor();
    assert.match(await page.locator('#tape-list').innerText(), /绑定原始任务输入和配置/);
    assert.equal(replayPosts.length, 0);
    await page.locator('#tape-list [data-replay-run]').click();
    await page.waitForFunction(() => document.querySelector('#replay-evidence').textContent.includes('离线核验通过'));
    assert.equal(await page.inputValue('#replay-timing'), 'zero');
    assert.equal(await page.inputValue('#replay-policy'), 'workload');
    assert.match(await page.locator('#replay-policy-note').innerText(), /仅允许对应工具消息的文本内容不同/);
    assert.equal(await page.locator('#replay-launch-button').isEnabled(), false);
    assert.match(await page.locator('#replay-evidence').innerText(), /30 轮 \/ 35 次/);
    assert.match(await page.locator('#replay-evidence').innerText(), /pinned-template/);
    assert.match(await page.locator('#replay-evidence').innerText(), /4096/);
    await page.locator('.replay-prompt summary').click();
    assert.ok((await page.locator('#replay-evidence').innerText()).includes(injection));
    assert.equal(await page.locator('#replay-evidence img').count(), 0);
    assert.match(await page.locator('#replay-dialog').innerText(), /不调用真实大模型/);
    assert.match(await page.locator('#replay-dialog').innerText(), /失败不会自动降级/);
    await page.locator('#replay-cost-ack').check();
    assert.equal(await page.locator('#replay-launch-button').isEnabled(), false);
    assert.match(await page.locator('#replay-hint').innerText(), /已有运行或清理/);
    assert.equal(replayPosts.length, 0);
    await screenshot(page, 'replay-fixture.png');
    await page.locator('#close-replay').click();
  });
  await check('policy changes recheck preflight, reset acknowledgement and explain strict matching', async () => {
    await page.locator('#tape-list [data-replay-run]').click();
    await page.waitForFunction(() => document.querySelector('#replay-evidence').textContent.includes('离线核验通过'));
    await page.locator('#replay-cost-ack').check();
    const before = requests.filter(r => r.path.endsWith('/replay')).length;
    await page.selectOption('#replay-policy', 'strict');
    await page.waitForFunction(() => !document.querySelector('#replay-policy').disabled);
    assert.equal(await page.locator('#replay-cost-ack').isChecked(), false);
    assert.equal(requests.filter(r => r.path.endsWith('/replay')).length, before + 1);
    assert.equal(requests.filter(r => r.path.endsWith('/replay')).at(-1).search, '?policy=strict');
    assert.match(await page.locator('#replay-policy-note').innerText(), /文件修改时间等变化也会中止回放/);
    assert.equal(replayPosts.length, 0);
    await page.locator('#close-replay').click();
  });
  await check('offline replay block and request failure preserve explicit retry and no launch', async () => {
    replayBlocked = true;
    await page.locator('#tape-list [data-replay-run]').click();
    await page.waitForFunction(() => document.querySelector('#replay-evidence').textContent.includes('Tape 内容不完整'));
    assert.match(await page.locator('#replay-evidence').innerText(), /<fixture>/);
    assert.equal(await page.locator('#replay-launch-button').isEnabled(), false);
    replayBlocked = false; replayOfflineFailure = true;
    await page.locator('#refresh-replay').click();
    await page.locator('#replay-evidence .detail-error').waitFor();
    assert.match(await page.locator('#replay-evidence').innerText(), /尚未启动回放/);
    assert.equal(await page.locator('#replay-launch-button').isEnabled(), false);
    replayOfflineFailure = false;
    await page.locator('#close-replay').click();
    assert.equal(replayPosts.length, 0);
  });
  await check('initial #run deep link shows active progress separately from final checks', async () => {
    await page.goto(`${origin}#run=${active.id}`);
    await page.locator('#detail-content .run-progress').waitFor();
    const text = await page.locator('#detail-content').innerText();
    assert.match(text, /Harness 正在执行/);
    assert.match(text, /7 \/ 8/);
    assert.match(text, /第 8 轮 · 正在接收响应/);
    assert.match(text, /尚未验收/);
    assert.doesNotMatch(text, /待启动/);
    assert.match(text, /当前计数可能不完整/);
    assert.match(text, /这不表示任务卡死/);
    assert.equal(await page.locator('#cancel-run-button').isVisible(), true);
    await screenshot(page, 'progress-fixture.png');
  });
  await check('progress updates on the normal polling loop without opening a report', async () => {
    const before = countReports(active.id);
    active.progress.model.requests_completed = 8;
    active.progress.model.active_turn = null;
    active.progress.model.status = 'between_requests';
    active.progress.idle_seconds = 2;
    await page.waitForFunction(() => document.querySelector('#detail-content .run-progress')?.textContent.includes('8 / 8'), null, { timeout: 12000 });
    assert.match(await page.locator('#detail-content .run-progress').innerText(), /本轮响应已完成/);
    assert.equal(countReports(active.id), before);
  });
  await check('empty evidence remains unknown rather than zero timing or successful coverage', async () => {
    await page.goto(`${origin}#report=empty-ui-run`);
    await page.locator('#report-tools-table').waitFor();
    const text = await page.locator('#report-content').innerText();
    assert.match(text, /暂无证据/);
    assert.match(text, /有计时 — \/ 记录 —/);
    assert.match(text, /没有原生工具计时记录/);
    assert.match(text, /尚无覆盖率统计/);
    assert.doesNotMatch(text, /0\.00 秒/);
  });
  await check('report API failure remains retryable and does not become run failure', async () => {
    await page.goto(`${origin}#report=broken-ui-run`);
    await page.locator('#report-content .detail-error').waitFor();
    assert.match(await page.locator('#report-content').innerText(), /不代表运行失败/);
    assert.match(await page.locator('#report-content').innerText(), /<fixture-error>/);
    assert.equal(await page.locator('#download-report').isVisible(), false);
    assert.equal(await page.locator('#refresh-report').isEnabled(), true);
    const before = countReports('broken-ui-run');
    await page.locator('#refresh-report').click();
    await page.waitForFunction(() => !document.querySelector('#refresh-report').disabled);
    assert.equal(countReports('broken-ui-run'), before + 1);
  });
  await check('narrow viewport and close button leave usable navigation', async () => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${origin}#report=${completed.id}`);
    await page.locator('#report-tools-table').waitFor();
    const box = await page.locator('#report-dialog').boundingBox();
    assert.ok(box.width <= 390 && box.x >= 0, 'Report dialog must fit viewport');
    await screenshot(page, 'report-mobile-fixture.png');
    await page.locator('#close-report').click();
    await page.waitForFunction(() => location.hash === '#runs');
    assert.equal(await page.locator('#report-dialog').evaluate(el => el.open), false);
  });
  await check('run list starts zero replay only after explicit confirmation and links new run to source', async () => {
    fixtureBusy = false;
    await page.goto(`${origin}#runs`);
    await page.locator('#refresh-button').click();
    await page.waitForFunction(() => document.querySelector('#metric-active').textContent === '0');
    await page.locator(`#all-runs [data-replay-run="${completed.id}"]`).click();
    await page.waitForFunction(() => document.querySelector('#replay-evidence').textContent.includes('离线核验通过'));
    assert.equal(await page.locator('#replay-launch-button').isEnabled(), false);
    await page.locator('#replay-cost-ack').check();
    assert.equal(await page.locator('#replay-launch-button').isEnabled(), true);
    await page.locator('#replay-launch-button').click();
    await page.locator('#detail-content .replay-provenance').waitFor();
    assert.equal(replayPosts.length, 1);
    assert.deepEqual(Object.keys(replayPosts[0]).sort(), ['acknowledge_cost', 'policy', 'request_id', 'timing']);
    assert.equal(replayPosts[0].timing, 'zero');
    assert.equal(replayPosts[0].policy, 'workload');
    assert.equal(replayPosts[0].acknowledge_cost, true);
    assert.match(replayPosts[0].request_id, /^[a-f0-9-]{36}$/);
    assert.match(page.url(), /#run=fixture-replay-/);
    assert.match(await page.locator('.replay-provenance').innerText(), /Workload.*zero/s);
    assert.equal(await page.locator('#detail-content [data-replay-run]').count(), 0);
    await page.locator('.replay-provenance [data-run-id]').click();
    await page.locator('#detail-content [data-replay-run]').waitFor();
    assert.equal(new URL(page.url()).hash, `#run=${completed.id}`);
  });
  await check('recorded timing preserves same request token on ambiguous submit retry', async () => {
    await page.locator('#detail-content [data-replay-run]').click();
    await page.waitForFunction(() => document.querySelector('#replay-evidence').textContent.includes('离线核验通过'));
    await page.selectOption('#replay-policy', 'strict');
    await page.waitForFunction(() => !document.querySelector('#replay-policy').disabled);
    await page.selectOption('#replay-timing', 'recorded');
    await page.locator('#replay-cost-ack').check();
    replaySubmitFailures = 1;
    await page.locator('#replay-launch-button').click();
    await page.locator('#replay-error').waitFor();
    assert.match(await page.locator('#replay-error').innerText(), /同一请求标识/);
    assert.equal(await page.locator('#replay-timing').isDisabled(), true);
    assert.equal(await page.locator('#replay-policy').isDisabled(), true);
    await page.locator('#replay-launch-button').click();
    await page.locator('#detail-content .replay-provenance').waitFor();
    assert.equal(replayPosts.length, 3);
    assert.equal(replayPosts[1].request_id, replayPosts[2].request_id);
    assert.equal(replayPosts[2].timing, 'recorded');
    assert.equal(replayPosts[2].policy, 'strict');
    assert.notEqual(replayPosts[0].request_id, replayPosts[2].request_id);
    assert.match(await page.locator('.replay-provenance').innerText(), /Strict.*recorded/s);
  });
  await check('only isolated fixture replay submissions occurred, without script or CSP errors', async () => {
    assert.equal(requests.filter(r => r.method !== 'GET').length, 3);
    assert.ok(requests.filter(r => r.method !== 'GET').every(r => r.path === '/console/api/runs/completed-ui-run/replay'));
    assert.deepEqual(scriptErrors, []);
    assert.deepEqual(policyErrors, []);
  });
  if (evidenceDir) fs.writeFileSync(path.join(evidenceDir, 'ui-checks.json'), JSON.stringify({ fixture_only: true, passed: results.length, results }, null, 2));
  process.stdout.write(`UI checks passed: ${results.length}; isolated fixture API requests only, no cloud or model access.\n`);
}
main().catch(error => { console.error(error); process.exitCode = 1; }).finally(async () => {
  if (browser) await browser.close();
  await new Promise(resolve => server.close(resolve));
});
