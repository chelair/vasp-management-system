// Real project management UI; HTTP fixtures and a tiny ZIP, no production/HPC requests.
const { build } = require('esbuild');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright-core');
const http = require('node:http');
const assert = require('node:assert/strict');

(async () => {
  const bundle = await build({
    stdin: {
      contents: `import React from 'react';import{createRoot}from'react-dom/client';import{App}from'antd';import ProjectManagePanel from'./src/components/projects/ProjectManagePanel';createRoot(document.getElementById('root')).render(<App><ProjectManagePanel/></App>);`,
      loader: 'tsx', resolveDir: process.cwd(),
    }, bundle: true, write: false, format: 'iife', jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"development"' },
  });
  const project = (id, name) => ({ id, name, tasks: [], deadline: '2026-12-20', owner: 'alice' });
  const zip = Buffer.from('UEsDBBQAAAgAAMOug10cvBpOCgAAAAoAAAAZAAAA6K6h566X5paH5Lu2L29wdC9NL09VVENBUnJhdyBvdXRwdXRQSwECFAMUAAAIAADDroNdHLwaTgoAAAAKAAAAGQAAAAAAAAAAAAAAgAEAAAAA6K6h566X5paH5Lu2L29wdC9NL09VVENBUlBLBQYAAAAAAQABAEcAAABBAAAAAAA=', 'base64');
  const calls = [], downloads = [];
  let release, fail = false;
  const server = http.createServer((req, res) => {
    if (!req.url.startsWith('/api/')) {
      res.setHeader('Content-Type', req.url === '/app.js' ? 'text/javascript' : 'text/html; charset=utf-8');
      return res.end(req.url === '/app.js' ? bundle.outputFiles[0].text : '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><div id="root"></div><script src="/app.js"></script>');
    }
    calls.push([req.method, req.url]);
    const send = (data, status = 200, message = '') => {
      res.writeHead(status, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ success: status === 200, data, message }));
    };
    if (req.url === '/api/projects') return send({ projects: [project('p', '示例项目'), project('empty', '空项目')] });
    if (req.url === '/api/projects/p/files/preview') {
      if (fail) return send({}, 403, '无权访问该项目');
      release = () => send({ project_name: '示例项目', file_count: 3, calculation_count: 2, result_count: 1, bytes: 2048,
        paths: ['计算文件/opt/M/OUTCAR', '计算文件/neb/PATH/neb/01/CONTCAR', '结果文件/ele/model2/bader/ACF.dat'], warnings: [] });
      return;
    }
    if (req.url === '/api/projects/empty/files/preview') return send({ file_count: 0, calculation_count: 0, result_count: 0, bytes: 0, paths: [], warnings: ['1 个任务目录尚无本地数据，已跳过。'] });
    if (req.url === '/api/projects/p/files.zip') {
      downloads.push(req.headers.cookie);
      assert.match(req.headers.cookie || '', /vasp_token=browser-fixture/);
      res.writeHead(200, { 'Content-Type': 'application/zip', 'Content-Disposition': 'attachment; filename="project.zip"' });
      return res.end(zip);
    }
    send({}, 404, 'Unexpected request');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_PATH || '/opt/microsoft/msedge/msedge', headless: true, args: ['--no-sandbox'] });
  const context = await browser.newContext({ acceptDownloads: true });
  await context.addCookies([{ name: 'vasp_token', value: 'browser-fixture', url: base, httpOnly: true, sameSite: 'Lax' }]);
  const page = await context.newPage(), errors = [];
  page.setDefaultTimeout(10000);
  page.on('pageerror', error => errors.push(error.message));
  const open = name => page.getByRole('row').filter({ hasText: name }).getByRole('button', { name: '提取文件' }).click();
  const dialog = page.getByRole('dialog');
  const downloadLink = () => dialog.getByRole('link', { name: /下载 ZIP/ });
  const waitRelease = async () => { for (let i = 0; !release && i < 100; i++) await page.waitForTimeout(20); assert.ok(release); release(); release = null; };
  try {
    await page.goto(base);
    await open('示例项目');
    await dialog.getByText('正在整理文件清单…').waitFor();
    assert.equal(await dialog.getByRole('button', { name: /下载 ZIP/ }).isDisabled(), true);
    await waitRelease();
    await dialog.getByText('计算文件 2 个 · 结果文件 1 个 · 压缩前 0.0 MB').waitFor();
    assert.match(await dialog.getByLabel('提取文件清单').innerText(), /结果文件\/ele\/model2\/bader\/ACF.dat/);
    const finished = page.waitForEvent('download');
    await downloadLink().click();
    const download = await finished;
    assert.equal(download.suggestedFilename(), 'project.zip');
    const stream = await download.createReadStream(), chunks = [];
    for await (const chunk of stream) chunks.push(chunk);
    assert.deepEqual(Buffer.concat(chunks), zip);
    assert.equal(downloads.length, 1);
    await dialog.getByRole('button', { name: /^关\s*闭$/ }).click();

    await open('空项目');
    await dialog.getByText('此项目还没有可提取的本地计算或结果文件。').waitFor();
    assert.equal(await dialog.getByRole('button', { name: /下载 ZIP/ }).isDisabled(), true);
    await dialog.getByRole('button', { name: /^关\s*闭$/ }).click();

    fail = true;
    await open('示例项目');
    await dialog.getByText('无权访问该项目').waitFor();
    fail = false;
    await dialog.getByRole('button', { name: '刷新预览' }).click();
    await waitRelease();
    await downloadLink().waitFor();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForFunction(() => {
      const rect = document.querySelector('.ant-modal').getBoundingClientRect();
      return rect.left >= 0 && rect.right <= innerWidth;
    });
    await page.screenshot({ path: '/tmp/vasp-project-export-mobile.png' });
    assert.ok(await dialog.evaluate(el => {
      const rect = el.getBoundingClientRect();
      return rect.left >= 0 && rect.right <= innerWidth;
    }));
    assert.deepEqual(errors, []);
    assert.ok(calls.every(([method]) => method === 'GET'));
    console.log('PASS real project UI: pending/empty/error/retry states, native cookie-authenticated ZIP download, exact bytes and mobile layout; all HTTP mocked.');
  } finally {
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
