// Real Jobs page with isolated HTTP; navigation must preserve selection without job writes.
const { build } = require('esbuild');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright-core');
const http = require('node:http');
const assert = require('node:assert/strict');

(async () => {
  const bundle = await build({
    stdin: { contents: `
      import {createRoot} from 'react-dom/client';import {BrowserRouter,Routes,Route,Link} from 'react-router-dom';import {App} from 'antd';
      import Jobs from './src/pages/Jobs';import {restoreJobsSelection,selectionForTask,saveJobsSelection} from './src/utils/jobsSelection';
      window.selection={restoreJobsSelection,selectionForTask,saveJobsSelection};
      createRoot(document.getElementById('root')).render(<BrowserRouter><App><nav><Link to="/away">离开页面</Link><Link to="/jobs">返回作业</Link><Link to="/jobs?task=Ag%40Al2O3&tab=incar">指定任务</Link></nav><Routes><Route path="/jobs" element={<Jobs/>}/><Route path="/away" element={<div>其他页面</div>}/></Routes></App></BrowserRouter>);
    `, loader: 'tsx', resolveDir: process.cwd() },
    bundle: true, write: false, format: 'iife', jsx: 'automatic', define: { 'process.env.NODE_ENV': '"production"' },
  });
  const task = (id, extra = {}) => ({ task_id: id, model_name: id, task_type: 'opt', status: 'pending', job_id: null,
    notes: '', local_dir: '/test/' + id, remote_dir: '/test/' + id, ...extra });
  const projects = [
    { id: 'old', name: '旧项目', closed: true, tasks: [task('Ag@Al2O3', { status: 'archived' })] },
    { id: 'current', name: '当前项目', tasks: [task('B'), task('C'),
      task('FE-opt', { group: { group_type: 'free_energy', group_id: 'fe', group_role: 'main_structure', structure_label: 'M1' } }),
      ...['initial_opt', 'final_opt', 'neb_images'].map((role, i) => task('NEB-' + i, { task_type: i === 2 ? 'neb' : 'opt',
        group: { group_type: 'neb', group_id: 'path1', name: 'path1', group_role: role, structure_label: '' } })),
      task('ELE', { task_type: 'ele' }), task('block', { task_type: 'ele', subtype: 'diff_charge', parent_task_id: 'ELE', ele_block: 1 })] },
  ];
  const calls = [];
  const server = http.createServer((req, res) => {
    if (!req.url.startsWith('/api/')) {
      res.setHeader('Content-Type', req.url === '/app.js' ? 'text/javascript' : 'text/html; charset=utf-8');
      return res.end(req.url === '/app.js' ? bundle.outputFiles[0].text : '<meta charset="utf-8"><div id="root"></div><script src="/app.js"></script>');
    }
    calls.push([req.method, req.url]);
    const send = data => { res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify({ success: true, data })); };
    if (req.url === '/api/projects') return send({ projects });
    if (req.url === '/api/task-types') return send({ task_types: [] });
    if (req.url.endsWith('/files')) return send({ files: [] });
    if (req.url.endsWith('/input')) return send({ files: {}, draft: {}, changes: [], pending: false, applied_history: [] });
    if (req.url.startsWith('/api/jobs/nodes')) return send({ nodes: [], queues: [] });
    send({});
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_PATH || '/opt/microsoft/msedge/msedge', headless: true, args: ['--no-sandbox'] });
  try {
    const page = await browser.newPage(), errors = [];
    page.setDefaultTimeout(10000); page.on('pageerror', err => errors.push(err.message));
    const base = 'http://127.0.0.1:' + server.address().port;
    const selected = text => page.locator('.ant-tree-node-selected').filter({ hasText: text }).waitFor();
    const select = text => page.locator('.job-tree__task-name').getByText(text, { exact: true }).click();
    const leave = () => page.getByRole('link', { name: '离开页面' }).click();
    const back = () => page.getByRole('link', { name: '返回作业' }).click();
    const firstInput = page.waitForResponse(r => r.url().endsWith('/B/input'));
    await page.goto(base + '/jobs'); await selected('B'); await firstInput;
    await page.waitForLoadState('networkidle');
    assert.deepEqual(calls.filter(([,url]) => url.endsWith('/files')), [['GET','/api/jobs/tasks/B/files']]);
    assert(!calls.some(([,url]) => url.startsWith('/api/jobs/nodes')), 'overview does not request the cluster');
    await Promise.all([
      page.waitForResponse(r => r.url().includes('/api/jobs/nodes')),
      page.getByRole('tab', {name:'提交脚本',exact:true}).click(),
    ]);
    assert(!calls.some(([,url]) => url === '/api/task-types'));
    await Promise.all([
      page.waitForResponse(r => r.url().endsWith('/api/task-types')),
      page.getByRole('button', {name:/新建子项/}).click(),
    ]);
    await page.getByRole('dialog').getByRole('button', {name:'创建子项'}).waitFor();
    await page.getByRole('dialog').locator('.ant-modal-close').click();
    await page.getByRole('dialog').waitFor({state:'hidden'});
    await select('C'); await selected('C');
    await page.getByRole('tab', { name: 'INCAR', exact: true }).click();
    await leave(); await back(); await selected('C');
    assert.equal(await page.getByRole('tab', { name: 'INCAR', exact: true }).getAttribute('aria-selected'), 'true');
    await page.reload(); await selected('C');
    await page.getByRole('link', { name: '指定任务' }).click(); await selected('Ag@Al2O3');
    await select('C'); await leave(); await back(); await selected('C');
    await page.goto(base + '/jobs?task=NEB-1'); await selected('path1');
    assert.equal(await page.getByRole('tab', { name: /末态优化 FS/ }).getAttribute('aria-selected'), 'true');
    await leave(); await back(); await selected('path1');
    assert.equal(await page.getByRole('tab', { name: /末态优化 FS/ }).getAttribute('aria-selected'), 'true');
    await page.goto(base + '/jobs?task=FE-opt'); await selected('M1');
    await leave(); await back(); await selected('M1');
    await page.goto(base + '/jobs?task=block'); await selected('ELE');
    await page.waitForFunction(() => JSON.parse(sessionStorage.getItem('vasp.jobs.selection')).eleActiveTab === 'block:block');
    await leave(); await back(); await selected('ELE');
    assert.equal(await page.evaluate(() => JSON.parse(sessionStorage.getItem('vasp.jobs.selection')).eleActiveTab), 'block:block');
    await leave();
    projects[1].tasks = projects[1].tasks.filter(t => !['ELE', 'block'].includes(t.task_id));
    await back(); await selected('B');
    await leave();
    await page.evaluate(() => sessionStorage.setItem('vasp.jobs.selection', '{invalid'));
    await back(); await selected('B');
    assert(calls.every(([method]) => method === 'GET'), 'selection never submits or changes jobs');
    assert.deepEqual(errors, []);
    console.log('PASS Jobs return/reload preserves project, task and tab; explicit links override memory; NEB/free-energy/charge-block restore; missing task/corrupt memory fall back to active project; GET only');
  } finally { await browser.close(); await new Promise(resolve => server.close(resolve)); }
})().catch(err => { console.error(err); process.exitCode = 1; });
