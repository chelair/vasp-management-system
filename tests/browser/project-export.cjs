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
  const reportZip = Buffer.from('UEsDBBQAAAgAAAKfhF0ZV2gvNQAAADUAAAA2AAAA57uT5p6c5paH5Lu2L+ekuuS+i+mhueebrl/pobnnm67miqXlkYpfMjAyNi0xMi0wMy5odG1sPCFkb2N0eXBlIGh0bWw+PGh0bWw+PGJvZHk+c2F2ZWQgcmVwb3J0PC9ib2R5PjwvaHRtbD5QSwECFAMUAAAIAAACn4RdGVdoLzUAAAA1AAAANgAAAAAAAAAAAAAAgAEAAAAA57uT5p6c5paH5Lu2L+ekuuS+i+mhueebrl/pobnnm67miqXlkYpfMjAyNi0xMi0wMy5odG1sUEsFBgAAAAABAAEAZAAAAIkAAAAAAA==', 'base64');
  const reportMetas = [meta];
  const emptyMeta = { ...meta, report_id: 'rpt_empty', project_id: 'empty', project_name: '空项目', generated_at: '2026-12-04T12:00:00' };
  let generateFail = true, generationRun, finishGeneration;
  let release, fail = false;
  let sourceRelease, sourceFail = false;
  const stagePosts = [];
  const sourceResult = (declared = false, exclusions = []) => {
    const evidence = ['opt/A', 'static/B'].map((directory, index) => ({ directory, stage: index && !declared ? 'static' : 'opt', value: index ? '600' : '500', file: directory + '/files/INCAR', sha256: 'a'.repeat(64) }));
    const item = (rule_id, family, level, title, message) => ({ rule_id, family, level, title, message, directories: ['opt/A', 'static/B'], evidence });
    const result = { version: 'source-check.3', checked_at: '2026-12-04T12:00:00', project_name: '示例项目', status: 'FAIL',
      summary: { PASS: 1, WARN: 2, FAIL: declared ? 1 : 2, directories: 2, readable_incar: 2 },
      stages: [{ value: 'opt', label: '结构优化' }, { value: 'static', label: '静态' }],
      directories: [{ directory: 'opt/A', stage: 'opt', stage_source: '目录命名' }, { directory: 'static/B', stage: declared ? 'opt' : 'static', stage_source: declared ? '本次声明' : '目录命名' }],
      findings: [item('consistency.ENCUT', '核心精度', 'FAIL', 'ENCUT 跨目录不一致', '可比性标签跨阶段一致。'),
        ...(!declared ? [item('stage.IBRION', '阶段匹配', 'FAIL', '静态阶段的 IBRION', '静态应为-1。')] : []),
        item('magmom.drift', '自旋与磁性', 'WARN', 'MAGMOM 按对应原子比较', '按元素与原子序号对齐。'),
        { ...item('inputs.available', '输入完整性', 'WARN', '本地输入不完整或不可读取', '同类检查已合并；具体原因见各目录证据。'),
          evidence: evidence.map((row, index) => ({ ...row, value: index ? 'POSCAR, POTCAR' : 'POTCAR', message: index ? 'POSCAR 与 POTCAR 缺失' : 'POTCAR 不可读取' })) },
        item('potcar.order', '跨文件', 'PASS', 'POSCAR / POTCAR 元素顺序', '顺序一致。')], warnings: [], rules: [],
    };
    const excluded = path => exclusions.some(parent => path === parent || path.startsWith(parent + '/'));
    result.exclude_directories = exclusions;
    result.directories.forEach(row => row.excluded = excluded(row.directory));
    result.summary.excluded_directories = result.directories.filter(row => row.excluded).length;
    result.summary.directories -= result.summary.excluded_directories;
    result.findings = result.findings.map(item => ({...item, directories:item.directories.filter(path => !excluded(path)), evidence:item.evidence.filter(row => !excluded(row.directory))})).filter(item => item.directories.length);
    if (exclusions.length) {
      result.warnings.push('本次已排除 1 个计算目录；结论仅适用于其余 1 个目录，不代表全项目通过。');
      result.findings.find(item => item.rule_id === 'consistency.ENCUT').title = 'ENCUT 显式值一致';
    }
    return result;
  };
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
    if (req.url === '/api/reports/project/list') return send({ reports: reportMetas });
    if (req.url === '/api/reports/project/rpt_empty') return send({ meta: emptyMeta, schema_version: '1.2.0', structured: {}, notes: {}, note_blocks: {}, edits: { hidden_sections: [], hidden_elements: [] }, markdown_sections: sections, sections, dialogs: [] });
    if (req.url === '/api/reports/project/rpt_p') return send({ meta, schema_version: '1.2.0', structured: {}, notes: {}, note_blocks: {}, edits: { hidden_sections: [], hidden_elements: [] }, markdown_sections: sections, sections, dialogs: [] });
    if (req.url.endsWith('/layout')) return send({ version: 1, revision: 0, objects: [] });
    if (req.url.endsWith('/review')) return send({ source: 'source', revision: 'revision', modules: [], comments: [], elements: [], stale: false });
    if (req.url === '/api/reports/assistant/empty') {
      if (req.method === 'POST') {
        let body = ''; req.on('data', chunk => body += chunk);
        req.on('end', () => {
          assert.equal(JSON.parse(body).action, 'generate');
          if (generateFail) return send({}, 500, '模拟生成失败');
          generationRun = { id:'generate-empty', conversation_id:'report-empty', message_id:'message-empty', status:'running', tool_events:[], report_job:{action:'generate'}, report_activity:[{label:'正在生成项目报告',state:'running',at:'2026-12-04T12:00:00'}], usage:{} };
          send(generationRun);
        });
        return;
      }
      return send({ conversation: generationRun ? {id:'report-empty', project_id:'empty', messages:[], runs:[generationRun]} : null, drafts:[] });
    }
    if (req.url === '/api/ai/chat/runs/generate-empty/events') {
      res.writeHead(200, {'Content-Type':'text/event-stream'});
      const message = {id:'message-empty',role:'assistant',content:'报告已生成',created_at:'2026-12-04T12:00:00'};
      res.write('data: '+JSON.stringify({run:generationRun,message})+'\n\n');
      finishGeneration = () => {
        generationRun = {...generationRun,status:'completed'};
        reportMetas.push(emptyMeta);
        res.end('data: '+JSON.stringify({run:generationRun,message})+'\n\n');
      };
      return;
    }
    if (req.url.includes('/reports/assistant/')) return send({ conversation: null, drafts: [] });
    if (req.url === '/api/projects/p/source-check') {
      if (req.method === 'POST') {
        let body = '';
        req.on('data', chunk => body += chunk);
        req.on('end', () => {
          const payload = JSON.parse(body);
          stagePosts.push(payload);
          assert.deepEqual(payload.stages, { 'static/B': 'opt' });
          if (sourceFail) return send({}, 500, '本地读取模拟失败');
          send(sourceResult(true, payload.exclude_directories));
        });
        return;
      }
      sourceRelease = () => send(sourceResult());
      return;
    }
    if (req.url.startsWith('/api/projects/p/files/preview')) {
      if (fail) return send({}, 403, '无权访问该项目');
      const params = new URL(req.url,'http://test').searchParams;
      const includeReport = params.has('report_id');
      const available = includeReport ? [...paths,'结果文件/示例项目_项目报告_2026-12-03.html'] : paths;
      const exclusions = params.getAll('exclude_paths');
      const selectedPaths = available.filter(path => !exclusions.some(parent => path === parent || path.startsWith(parent + '/')));
      release = () => send({ project_name: '示例项目', file_count: selectedPaths.length,
        calculation_count:selectedPaths.filter(path => path.startsWith('计算文件/')).length,
        result_count:selectedPaths.filter(path => path.startsWith('结果文件/')).length,
        structure_count:selectedPaths.filter(path => path.startsWith('结构文件/')).length,
        bytes:2048, paths:selectedPaths, available_paths:available, exclude_paths:exclusions, excluded_count:available.length-selectedPaths.length, warnings:[] });
      return;
    }
    if (req.url === '/api/projects/empty/files/preview?report_id=rpt_empty') return send({ file_count:1, calculation_count:0, result_count:1, structure_count:0, bytes:200, paths:['结果文件/空项目_项目报告_2026-12-04.html'], warnings:[] });
    if (req.url === '/api/projects/empty/files/preview') return send({ file_count: 0, calculation_count: 0, result_count: 0, structure_count: 0, bytes: 0, paths: [], warnings: ['1 个任务目录尚无本地数据，已跳过。'] });
    if (req.url.startsWith('/api/projects/p/files.zip')) {
      downloads.push(req.headers.cookie);
      assert.match(req.headers.cookie || '', /vasp_token=browser-fixture/);
      res.writeHead(200, { 'Content-Type': 'application/zip', 'Content-Disposition': 'attachment; filename="project.zip"' });
      return res.end(new URL(req.url,'http://test').searchParams.has('report_id') ? reportZip : zip);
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
    await page.getByRole('button', { name: '源文件检查', exact: true }).click();
    const checkDialog = page.getByRole('dialog', { name: /源文件检查/ });
    await checkDialog.locator('.ant-skeleton').waitFor();
    for (let i = 0; !sourceRelease && i < 100; i++) await page.waitForTimeout(20);
    assert.ok(sourceRelease); sourceRelease(); sourceRelease = null;
    const finding = title => checkDialog.locator('.source-check-findings .ant-collapse-header').filter({ hasText: title });
    const missing = finding('本地输入不完整或不可读取');
    await missing.waitFor();
    assert.equal(await missing.count(), 1);
    assert.match(await missing.innerText(), /2 个目录/);
    await missing.click();
    await checkDialog.getByText('POSCAR 与 POTCAR 缺失', { exact: true }).waitFor();
    await checkDialog.getByText('POTCAR 不可读取', { exact: true }).waitFor();
    await checkDialog.getByRole('textbox', { name: '搜索检查结果' }).fill('POSCAR 与 POTCAR 缺失');
    assert.equal(await missing.count(), 1);
    await checkDialog.getByRole('textbox', { name: '搜索检查结果' }).fill('');
    await finding('ENCUT 跨目录不一致').click();
    await checkDialog.getByText('600', { exact: true }).waitFor();
    assert.match(await checkDialog.innerText(), /static\/B\/files\/INCAR/);
    await checkDialog.getByRole('textbox', { name: '搜索检查结果' }).fill('MAGMOM');
    await finding('MAGMOM 按对应原子比较').waitFor();
    assert.equal(await finding('ENCUT 跨目录不一致').count(), 0);
    await checkDialog.getByRole('textbox', { name: '搜索检查结果' }).fill('');
    await checkDialog.getByRole('switch', { name: '只看需关注项' }).click();
    await finding('POSCAR / POTCAR 元素顺序').waitFor();
    await checkDialog.locator('.source-check-stages .ant-collapse-header').click();
    const phase = checkDialog.getByRole('combobox', { name: '阶段声明 static/B' });
    await phase.focus(); await phase.press('ArrowDown');
    await page.locator('.ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option').filter({ hasText: '结构优化' }).click();
    await checkDialog.getByText('检查范围或阶段声明已调整，重新检查后结果才会更新。').waitFor();
    await checkDialog.getByRole('button', { name: /重新检查/ }).click();
    await checkDialog.getByText('本次声明', { exact: true }).waitFor();
    await finding('ENCUT 跨目录不一致').waitFor();
    assert.equal(await finding('静态阶段的 IBRION').count(), 0, 'stage override only removes the stage conflict');
    assert.equal(stagePosts.length, 1);
    sourceFail = true;
    await checkDialog.getByRole('button', { name: /重新检查/ }).click();
    await checkDialog.getByText('本地读取模拟失败', { exact: true }).waitFor();
    sourceFail = false;
    await checkDialog.getByRole('button', { name: /重新检查/ }).click();
    await finding('ENCUT 跨目录不一致').waitFor();
    await checkDialog.locator('.path-exclusions .ant-collapse-header').click();
    const checkExclusions = checkDialog.getByRole('combobox', {name:'排除检查目录'});
    await checkExclusions.click();
    await checkExclusions.fill('static/B');
    await page.locator('.ant-select-tree-treenode').filter({has:page.getByTitle('static/B',{exact:true})}).locator('.ant-select-tree-checkbox').click();
    await page.locator('.ant-select-tree:visible').waitFor({state:'hidden'});
    assert.match(await checkDialog.locator('.path-exclusions .ant-select-selection-item').innerText(), /static\/B/);
    await checkDialog.locator('.source-check-intro').click();
    await checkDialog.getByRole('button',{name:/重新检查/}).click();
    await checkDialog.getByText(/不代表全项目通过/).waitFor();
    assert.deepEqual(stagePosts.at(-1).exclude_directories, ['static/B']);
    assert.equal(await finding('ENCUT 跨目录不一致').count(),0);
    assert.match(await checkDialog.locator('.source-check-summary').innerText(),/排除 1/);
    await checkDialog.getByRole('button',{name:'清空排除项'}).click();
    await checkDialog.getByRole('button',{name:/重新检查/}).click();
    await finding('ENCUT 跨目录不一致').waitFor();
    assert.equal(stagePosts.at(-1).exclude_directories,undefined);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForFunction(() => { const rect = document.querySelector('.source-check-dialog').getBoundingClientRect(); return rect.left >= 0 && rect.right <= innerWidth; });
    await page.screenshot({ path: '/tmp/vasp-source-check-mobile.png' });
    assert.equal(await checkDialog.evaluate(el => el.scrollWidth <= el.clientWidth), true);
    await checkDialog.getByRole('button', { name: /^关\s*闭$/ }).click();
    await checkDialog.waitFor({ state: 'hidden' });
    await page.setViewportSize({ width: 1280, height: 900 });
    assert.equal(await page.evaluate(() => document.querySelector('.report-content') === window.__deliveryReportNode), true);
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
    await dialog.locator('.path-exclusions .ant-collapse-header').click();
    const exportExclusions = dialog.getByRole('combobox',{name:'排除打包文件或目录'});
    const excludePath = async path => {
      await exportExclusions.click();
      await exportExclusions.fill(path);
      await page.locator('.ant-select-tree-treenode').filter({has:page.getByTitle(path,{exact:true})}).locator('.ant-select-tree-checkbox').click();
      await page.locator('.ant-select-tree:visible').waitFor({state:'hidden'});
      await dialog.locator('.project-export-note').click();
      await waitRelease();
    };
    await excludePath('计算文件/opt/M/INCAR');
    await dialog.getByText('已排除 1 个文件，预览与 ZIP 仅包含其余 8 个文件。').waitFor();
    assert.deepEqual(new URL(await downloadLink().getAttribute('href'),base).searchParams.getAll('exclude_paths'),['计算文件/opt/M/INCAR']);
    await dialog.getByRole('textbox',{name:'搜索交付文件'}).fill('opt/M');
    assert.equal(await tree.getByTitle('计算文件/opt/M/INCAR',{exact:true}).count(),0);
    await tree.getByTitle('计算文件/opt/M/OUTCAR',{exact:true}).waitFor();
    await dialog.getByRole('button',{name:'清空排除项'}).click();
    await waitRelease();
    await excludePath('结果文件');
    await dialog.getByText('已排除 2 个文件，预览与 ZIP 仅包含其余 7 个文件。').waitFor();
    const filteredDownload = page.waitForEvent('download');
    await downloadLink().click();
    await filteredDownload;
    assert.deepEqual(new URL(calls.filter(([,url]) => url.includes('/files.zip')).at(-1)[1],base).searchParams.getAll('exclude_paths'),['结果文件']);
    await excludePath('计算文件');
    await excludePath('结构文件');
    await dialog.getByText('排除后没有可打包的文件，请调整或清空排除项。').waitFor();
    assert.equal(await dialog.getByRole('button',{name:/下载 ZIP/}).isDisabled(),true);
    await page.screenshot({path:'/tmp/vasp-delivery-exclusions-desktop.png'});
    await dialog.getByRole('button',{name:'清空排除项'}).click();
    await waitRelease();
    await dialog.getByText('共 9 个文件 · 压缩前 2.0 KB').waitFor();
    await dialog.getByRole('checkbox', {name:'包含项目报告（离线 HTML）'}).check();
    await waitRelease();
    await dialog.getByRole('textbox', {name:'搜索交付文件'}).fill('.html');
    await tree.getByTitle('结果文件/示例项目_项目报告_2026-12-03.html', {exact:true}).click();
    assert.match(await downloadLink().getAttribute('href'), /report_id=rpt_p/);
    const reportDownload = page.waitForEvent('download');
    await downloadLink().click();
    const bundledReport = await reportDownload;
    const reportStream = await bundledReport.createReadStream(), reportChunks = [];
    for await (const chunk of reportStream) reportChunks.push(chunk);
    assert.deepEqual(Buffer.concat(reportChunks), reportZip);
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
    await dialog.getByRole('button', {name:'生成报告',exact:true}).click();
    await dialog.getByText('模拟生成失败',{exact:true}).waitFor();
    assert.equal(await dialog.getByRole('checkbox', {name:'包含项目报告（离线 HTML）'}).isChecked(),true);
    generateFail = false;
    await dialog.getByRole('button', {name:'生成报告',exact:true}).click();
    await dialog.getByText('正在生成项目报告',{exact:true}).waitFor();
    assert.equal(await dialog.getByRole('button', {name:/下载 ZIP/}).isDisabled(),true);
    for (let i=0; !finishGeneration && i<100; i++) await page.waitForTimeout(20);
    assert.ok(finishGeneration); finishGeneration(); finishGeneration = null;
    await tree.getByTitle('结果文件/空项目_项目报告_2026-12-04.html',{exact:true}).waitFor();
    assert.match(await downloadLink().getAttribute('href'),/report_id=rpt_empty/);
    assert.equal(await dialog.getByRole('button', {name:'重新生成报告',exact:true}).isEnabled(),true);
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
    await dialog.locator('.path-exclusions .ant-collapse-header').click();
    const mobileExclusions = dialog.getByRole('combobox',{name:'排除打包文件或目录'});
    await mobileExclusions.click();
    await mobileExclusions.fill('计算文件/free_energy/PATH/1/frac');
    await page.locator('.ant-select-tree-treenode').filter({has:page.getByTitle('计算文件/free_energy/PATH/1/frac',{exact:true})}).locator('.ant-select-tree-checkbox').click();
    await dialog.locator('.project-export-note').click();
    await waitRelease();
    await dialog.getByText('已排除 1 个文件，预览与 ZIP 仅包含其余 8 个文件。').waitFor();
    await page.locator('.ant-select-tree:visible').waitFor({state:'hidden'});
    assert.match(await dialog.locator('.path-exclusions .ant-select-selection-item').innerText(), /计算文件\/free_energy\/PATH\/1\/frac/);
    await page.screenshot({ path: '/tmp/vasp-delivery-files-mobile.png' });
    assert.equal(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth), true);
    await dialog.getByRole('button', { name: /^关\s*闭$/ }).click();
    await dialog.waitFor({ state: 'hidden' });
    await page.screenshot({ path: '/tmp/vasp-delivery-mobile.png' });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.deepEqual(errors, []);
    assert.ok(calls.every(([method, url]) => method === 'GET' || (method === 'POST' && ['/api/projects/p/source-check','/api/reports/assistant/empty'].includes(url))));
    console.log('PASS project delivery: report checkbox/ZIP, failed generation retry, background completion updates report-only preview, source/export exclusions, clear/all excluded, exact preview/download scope, source checks and original report/file/mobile flow; HTTP mocked.');
  } catch (error) {
    console.error((await page.locator('body').innerText()).slice(-5000));
    throw error;
  } finally {
    release?.();
    sourceRelease?.();
    finishGeneration?.();
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
