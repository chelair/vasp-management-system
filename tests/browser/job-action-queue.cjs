// Real Jobs UI with held HTTP responses; never contacts HPC or production APIs.
const { build } = require('esbuild');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright-core');
const http = require('node:http');
const assert = require('node:assert/strict');

(async () => {
  const bundle = await build({
    stdin: {
      contents: `import React from 'react';import{createRoot}from'react-dom/client';import{MemoryRouter}from'react-router-dom';import{App}from'antd';import Jobs from'./src/pages/Jobs';createRoot(document.getElementById('root')).render(<MemoryRouter initialEntries={['/?task=A']}><App><Jobs/></App></MemoryRouter>);`,
      loader: 'tsx', resolveDir: process.cwd(),
    },
    bundle: true, write: false, format: 'iife', jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"development"' },
  });
  const tasks = ['A', 'B', 'C', 'D', 'E'].map(id => ({
    task_id: id, model_name: id, task_type: 'opt',
    status: ['C', 'D'].includes(id) ? 'running' : 'pending',
    job_id: ['C', 'D'].includes(id) ? `job-${id}` : null,
    notes: '', local_dir: `/P/${id}`, remote_dir: `/P/${id}`, dir_path: `P/${id}`,
  }));
  const project = { id: 'p', name: 'P', progress: 0, tasks };
  const writes = [], releases = new Map();
  let inFlight = 0, maxInFlight = 0;
  const server = http.createServer((req, res) => {
    if (!req.url.startsWith('/api/')) {
      res.setHeader('Content-Type', req.url === '/app.js' ? 'text/javascript' : 'text/html');
      return res.end(req.url === '/app.js' ? bundle.outputFiles[0].text : '<div id="root"></div><script src="/app.js"></script>');
    }
    const send = (data, status = 200, message = '') => {
      res.writeHead(status, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ success: status === 200, data, message }));
    };
    const match = req.url.match(/^\/api\/jobs\/tasks\/([^/]+)\/(submit|stop)$/);
    if (match) {
      assert.equal(req.method, 'POST');
      const [, id, kind] = match;
      writes.push(`${id}:${kind}`);
      maxInFlight = Math.max(maxInFlight, ++inFlight);
      releases.set(id, (fail = false) => {
        releases.delete(id);
        inFlight--;
        if (fail) return send({}, 500, `${kind}模拟失败`);
        const task = tasks.find(t => t.task_id === id);
        const jobId = `job-${id}`;
        task.job_id = kind === 'submit' ? jobId : null;
        task.status = kind === 'submit' ? 'queued' : 'pending';
        send({ job_id: jobId, new_status: task.status });
      });
      return;
    }
    if (req.url === '/api/projects') return send({ projects: [project] });
    if (req.url === '/api/task-types') return send({ task_types: [{ type: 'opt', description: 'OPT', workload_weight: 1, subtypes: [] }] });
    if (req.url.endsWith('/files')) return send({ files: [] });
    if (req.url.endsWith('/input')) return send({ files: {}, draft: {}, changes: [], pending: false, applied_history: [] });
    if (req.url.startsWith('/api/jobs/nodes')) return send({ nodes: [], queues: [] });
    send({});
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_PATH || '/opt/microsoft/msedge/msedge', headless: true, args: ['--no-sandbox'] });
  const page = await browser.newPage(), errors = [];
  page.on('pageerror', err => errors.push(err.message));
  page.setDefaultTimeout(10000);
  const select = id => page.locator('.job-tree__task-name').getByText(id, { exact: true }).click();
  const assertQueueHidden = async () => {
    assert.equal(await page.locator('.job-action-queue').count(), 0);
    assert.equal(await page.getByText(/作业操作队列/).count(), 0);
  };
  const waitFinished = () => page.waitForFunction(() =>
    [...document.querySelectorAll('button')].some(button =>
      button.textContent.includes('停止作业') && !button.classList.contains('ant-btn-loading')));
  const waitWrite = async count => {
    for (let i = 0; writes.length < count && i < 100; i++) await page.waitForTimeout(20);
    assert.equal(writes.length, count);
  };
  const submitTwice = () => page.getByRole('button', { name: /提交作业/ }).evaluate(button => { button.click(); button.click(); });
  const stop = async () => {
    await page.getByRole('button', { name: /停止作业/ }).click();
    await page.getByRole('button', { name: '停 止', exact: true }).click();
    await page.locator('.ant-popover:not(.ant-popover-hidden)').waitFor({ state: 'hidden' });
  };
  try {
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await submitTwice(); await waitWrite(1);
    await select('B'); await submitTwice();
    await page.getByRole('button', { name: /提交作业（等待中）/ }).waitFor();
    await select('C'); await stop();
    await page.getByRole('button', { name: /停止作业（等待中）/ }).waitFor();
    await select('D'); await stop();
    await select('E'); await submitTwice();
    assert.deepEqual(writes, ['A:submit'], 'other tasks queue without sending concurrent requests');
    await assertQueueHidden();

    releases.get('A')(); await waitWrite(2);
    releases.get('B')(true); await waitWrite(3);
    await page.getByText('B：submit模拟失败', { exact: true }).waitFor();
    releases.get('C')(); await waitWrite(4);
    releases.get('D')(true); await waitWrite(5);
    await page.getByText('D：stop模拟失败', { exact: true }).waitFor();
    releases.get('E')(); await waitFinished();
    await assertQueueHidden();
    assert.deepEqual(writes, ['A:submit', 'B:submit', 'C:stop', 'D:stop', 'E:submit']);
    assert.equal(maxInFlight, 1);
    assert.match(await page.locator('.job-overview').innerText(), /job-E/, 'completions must not switch the selected task');

    await select('B'); await submitTwice(); await waitWrite(6);
    releases.get('B')(); await waitFinished();
    await page.getByRole('button', { name: /停止作业/ }).waitFor();
    assert.equal(writes.filter(item => item === 'B:submit').length, 2, 'failed task can be retried once');
    assert.deepEqual(errors, []);
    console.log('PASS hidden queue, mixed submit/stop FIFO, button waiting states, nonblocking selection/confirmation, duplicate clicks, both failure paths, retry and task isolation; all HTTP mocked.');
  } finally {
    for (const release of releases.values()) release(true);
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
