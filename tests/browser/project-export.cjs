// Real app and report page; isolated HTTP and a tiny ZIP, no production/HPC requests.
const { build } = require('esbuild');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright-core');
const http = require('node:http');
const assert = require('node:assert/strict');

(async () => {
  const bundle = await build({
    stdin: { contents: "import './src/main';", loader: 'tsx', resolveDir: process.cwd() },
    bundle: true, write: false, outfile: 'app.js', format: 'iife', jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"production"' },
  });
  const assets = Object.fromEntries(bundle.outputFiles.map(file => [file.path.endsWith('.css') ? '/app.css' : '/app.js', file.text]));
  const project = (id, name) => ({ id, name, tasks: [], deadline: '2026-12-20', owner: 'alice' });
  const meta = { report_id: 'rpt_p', project_id: 'p', project_name: '示例项目', generated_at: '2026-12-03T20:00:00', project_status: 'normal', summary: '既有科研报告', risk_summary: {}, chart_count: 0 };
  const sections = [{ key: 'science', title: '科学结果', markdown: '### 结果分析\n\n原有报告正文。' }];
  const paths = ['计算文件/opt/M/INCAR', '计算文件/opt/M/OUTCAR', '计算文件/neb/PATH/neb/01/CONTCAR',
    '计算文件/free_energy/PATH/1/frac/OUTCAR', '计算文件/ele/model2/diffcharge_files/1/OUTCAR',
    '结果文件/ele/model2/bader/ACF.dat', '结果文件/ele/model2/images/contcar_a.png',
    '结构文件/opt/M/CONTCAR.cif', '结构文件/neb/PATH/neb/01.cif'];
  const zip = Buffer.from('UEsDBBQAAAgAAMOug10cvBpOCgAAAAoAAAAZAAAA6K6h566X5paH5Lu2L29wdC9NL09VVENBUnJhdyBvdXRwdXRQSwECFAMUAAAIAADDroNdHLwaTgoAAAAKAAAAGQAAAAAAAAAAAAAAgAEAAAAA6K6h566X5paH5Lu2L29wdC9NL09VVENBUlBLBQYAAAAAAQABAEcAAABBAAAAAAA=', 'base64');
  const calls = [], downloads = [];
  let release, fail = false;
  const server = http.createServer((req, res) => {
    if (!req.url.startsWith('/api/')) {
      res.setHeader('Content-Type', req.url === '/app.js' ? 'text/javascript' : req.url === '/app.css' ? 'text/css' : 'text/html; charset=utf-8');
      return res.end(assets[req.url] || '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/app.css"><div id="root"></div><script>localStorage.setItem("vasp.auth.token","browser-fixture")</script><script src="/app.js"></script>');
    }
    calls.push([req.method, req.url]);
    const send = (data, status = 200, message = '') => {
      res.writeHead(status, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ success: status === 200, data, message }));
    };
    if (req.url === '/api/auth/me') return send({ user: { user_id: 'alice', username: 'alice', role: 'user', enabled: true }, session: {} });
    if (req.url === '/api/ssh/config') return send({ servers: [] });
    if (req.url === '/api/ssh/status') return send({ connected: false });
    if (req.url === '/api/deps') return send({ dependencies: [] });
    if (req.url === '/api/projects') return send({ projects: [project('p', '示例项目'), project('empty', '空项目'), { ...project('closed', '已关闭示例'), closed: true }] });
    if (req.url === '/api/reports/project/list') return send({ reports: [meta] });
    if (req.url === '/api/reports/project/rpt_p') return send({ meta, schema_version: '1.2.0', structured: {}, notes: {}, note_blocks: {}, edits: { hidden_sections: [], hidden_elements: [] }, markdown_sections: sections, sections, dialogs: [] });
    if (req.url.endsWith('/layout')) return send({ version: 1, revision: 0, objects: [] });
    if (req.url.endsWith('/review')) return send({ source: 'source', revision: 'revision', modules: [], comments: [], elements: [], stale: false });
    if (req.url.includes('/reports/assistant/')) return send({ conversation: null, drafts: [] });
    if (req.url === '/api/projects/p/files/preview') {
      if (fail) return send({}, 403, '无权访问该项目');
      release = () => send({ project_name: '示例项目', file_count: paths.length, calculation_count: 5, result_count: 2, structure_count: 2, bytes: 2048, paths, warnings: [] });
      return;
    }
    if (req.url === '/api/projects/empty/files/preview') return send({ file_count: 0, calculation_count: 0, result_count: 0, structure_count: 0, bytes: 0, paths: [], warnings: ['1 个任务目录尚无本地数据，已跳过。'] });
    if (req.url === '/api/projects/p/files.zip') {
      downloads.push(req.headers.cookie);
      assert.match(req.headers.cookie || '', /vasp_token=browser-fixture/);
      res.writeHead(200, { 'Content-Type': 'application/zip', 'Content-Disposition': 'attachment; filename="project.zip"' });
      return res.end(zip);
    }
    return send({ items: [] });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_PATH || '/opt/microsoft/msedge/msedge', headless: true, args: ['--no-sandbox'] });
  const context = await browser.newContext({ acceptDownloads: true });
  await context.addCookies([{ name: 'vasp_token', value: 'browser-fixture', url: base, httpOnly: true, sameSite: 'Lax' }]);
  const page = await context.newPage(), errors = [];
  page.setDefaultTimeout(10000);
  page.on('pageerror', error => errors.push(error.message));
  const open = () => page.getByRole('button', { name: '预览与下载' }).click();
  const dialog = page.getByRole('dialog', { name: /^文件交付/ });
  const downloadLink = () => dialog.getByRole('link', { name: /下载 ZIP/ });
  const waitRelease = async () => { for (let i = 0; !release && i < 100; i++) await page.waitForTimeout(20); assert.ok(release); release(); release = null; };
  const chooseProject = async name => {
    const input = page.getByRole('combobox', { name: '交付项目' });
    await input.focus();
    await input.press('ArrowDown');
    await page.locator('.ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option').filter({ hasText: name }).click();
  };
  try {
    await page.goto(base + '/report');
    await page.getByRole('heading', { name: '项目交付', exact: true }).waitFor();
    assert.equal(await page.locator('.sidebar').getByRole('link', { name: '项目交付', exact: true }).count(), 1);
    assert.match(await page.locator('.topbar').innerText(), /项目交付/);
    await page.locator('.report-content').getByText('原有报告正文。', { exact: true }).waitFor();
    const reportBefore = await page.locator('.report-content').innerText();
    await page.evaluate(() => { window.__deliveryReportNode = document.querySelector('.report-content'); });
    const detailRequests = () => calls.filter(([, url]) => url === '/api/reports/project/rpt_p').length;
    const originalRequests = detailRequests();
    assert.equal(calls.filter(([, url]) => url.endsWith('/files/preview')).length, 0);
    for (const name of ['科学性质', '专题报告']) assert.equal(await page.getByRole('button', { name, exact: true }).isEnabled(), true);
    await page.screenshot({ path: '/tmp/vasp-delivery-desktop.png' });
    await open();
    await dialog.getByText('正在整理文件清单…').waitFor();
    assert.equal(await dialog.getByRole('button', { name: /下载 ZIP/ }).isDisabled(), true);
    await waitRelease();
    await dialog.getByText('共 9 个文件 · 压缩前 2.0 KB').waitFor();
    const tree = dialog.getByLabel('提取文件清单');
    assert.equal(await tree.getByTitle('计算文件/opt/M/OUTCAR', { exact: true }).count(), 0, 'deep files start folded');
    await tree.getByTitle('计算文件/opt', { exact: true }).click();
    await tree.getByTitle('计算文件/opt/M', { exact: true }).click();
    await tree.getByTitle('计算文件/opt/M/OUTCAR', { exact: true }).click();
    await dialog.locator('.project-export-selection code').getByText('计算文件/opt/M/OUTCAR', { exact: true }).waitFor();
    await dialog.getByRole('button', { name: '全部收起' }).click();
    await tree.getByTitle('计算文件/opt', { exact: true }).waitFor({ state: 'hidden' });
    await dialog.getByRole('button', { name: '全部展开' }).click();
    await tree.getByTitle('计算文件/opt/M/OUTCAR', { exact: true }).waitFor();
    await dialog.getByRole('textbox', { name: '搜索交付文件' }).fill('.cif');
    await tree.getByTitle('结构文件/opt/M/CONTCAR.cif', { exact: true }).click();
    await dialog.locator('.project-export-selection code').getByText('结构文件/opt/M/CONTCAR.cif', { exact: true }).waitFor();
    assert.equal(await tree.getByTitle('结果文件', { exact: true }).count(), 0);
    await dialog.getByRole('textbox', { name: '搜索交付文件' }).fill('ACF.dat');
    await tree.getByTitle('结果文件/ele/model2/bader/ACF.dat', { exact: true }).click();
    assert.equal(await tree.getByTitle('计算文件', { exact: true }).count(), 0);
    await dialog.getByRole('textbox', { name: '搜索交付文件' }).fill('does-not-exist');
    await dialog.getByText('没有匹配的文件或目录').waitFor();
    await dialog.getByRole('textbox', { name: '搜索交付文件' }).fill('');
    await page.screenshot({ path: '/tmp/vasp-delivery-files-desktop.png' });
    const finished = page.waitForEvent('download');
    await downloadLink().click();
    const download = await finished;
    assert.equal(download.suggestedFilename(), 'project.zip');
    const stream = await download.createReadStream(), chunks = [];
    for await (const chunk of stream) chunks.push(chunk);
    assert.deepEqual(Buffer.concat(chunks), zip);
    assert.equal(downloads.length, 1);
    await dialog.getByRole('button', { name: /^关\s*闭$/ }).click();
    await dialog.waitFor({ state: 'hidden' });
    assert.equal(await page.locator('.report-content').innerText(), reportBefore);
    assert.equal(await page.evaluate(() => document.querySelector('.report-content') === window.__deliveryReportNode), true);
    assert.equal(detailRequests(), originalRequests, 'file browsing preserves the mounted report and its data');
    await page.locator('.report-detail-card').getByRole('button', { name: /导\s*出$/ }).click();
    for (const name of ['下载 HTML', '预览 HTML', '导出 PDF']) await page.getByRole('button', { name: new RegExp(name) }).waitFor();
    await page.getByRole('heading', { name: '项目交付', exact: true }).click();
    await chooseProject('空项目');
    await open();
    await dialog.getByText('此项目还没有可提取的本地计算、结果或 CIF 结构文件。').waitFor();
    assert.equal(await dialog.getByRole('button', { name: /下载 ZIP/ }).isDisabled(), true);
    await dialog.getByRole('button', { name: /^关\s*闭$/ }).click();
    await chooseProject('示例项目');
    fail = true;
    await open();
    await dialog.getByText('无权访问该项目', { exact: true }).waitFor();
    fail = false;
    await dialog.getByRole('button', { name: '刷新预览' }).click();
    await waitRelease();
    await downloadLink().waitFor();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForFunction(() => {
      const rect = document.querySelector('.project-export-dialog').getBoundingClientRect();
      return rect.left >= 0 && rect.right <= innerWidth;
    });
    await dialog.getByRole('textbox', { name: '搜索交付文件' }).fill('frac/OUTCAR');
    await tree.getByTitle('计算文件/free_energy/PATH/1/frac/OUTCAR', { exact: true }).waitFor();
    await page.screenshot({ path: '/tmp/vasp-delivery-files-mobile.png' });
    assert.equal(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth), true);
    await dialog.getByRole('button', { name: /^关\s*闭$/ }).click();
    await dialog.waitFor({ state: 'hidden' });
    await page.screenshot({ path: '/tmp/vasp-delivery-mobile.png' });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.deepEqual(errors, []);
    assert.ok(calls.every(([method]) => method === 'GET'));
    console.log('PASS project delivery: real app navigation, shared project selection, folded tree/search/path preview, native ZIP bytes, pending/empty/error/retry/mobile, mounted report preservation and existing HTML/PDF export controls; all HTTP mocked.');
  } catch (error) {
    console.error((await page.locator('body').innerText()).slice(-5000));
    throw error;
  } finally {
    release?.();
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
