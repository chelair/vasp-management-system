// Frozen comparison evidence: real 3D runtime, offline export, mobile scrolling and print fallback.
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright-core');
const {build}=require('esbuild');const {execFileSync}=require('node:child_process');
const fs=require('node:fs/promises'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
(async()=>{const dir=await fs.mkdtemp(path.join(os.tmpdir(),'vasp-risk-ui-'));let browser;
try{
 let target=process.env.RISK_REPORT_HTML;
 if(!target){
  const runtime=path.join(dir,'runtime.js');await build({entryPoints:['src/interactive/reportRuntime.ts'],bundle:true,minify:true,format:'iife',jsx:'automatic',outfile:runtime});
  target=path.join(dir,'risk.html');
  execFileSync('.venv/bin/python',['-c',`import sys,pathlib
sys.path[:0]=['tests','backend']
from test_risk_topic import RiskComparisonTests
import report_interactive
report_interactive.RUNTIME_PATH=pathlib.Path(sys.argv[1])
f=RiskComparisonTests();f.setUp()
try:pathlib.Path(sys.argv[2]).write_text(f.topics.render_html(f.create()))
finally:f.doCleanups()
`,runtime,target]);
 }
 browser=await chromium.launch({executablePath:process.env.BROWSER_PATH||'/opt/microsoft/msedge/msedge',headless:true,args:['--no-sandbox','--disable-dev-shm-usage','--use-angle=swiftshader','--enable-unsafe-swiftshader']});
 const page=await browser.newPage({viewport:{width:1500,height:1000},acceptDownloads:true});const errors=[],network=[];
 page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(/^https?:/.test(r.url()))network.push(r.url())});
 await page.goto('file://'+path.resolve(target));const expected=await page.locator('[data-report-widget="structure-3d"]').count();assert.ok(expected>=4);
 await page.waitForFunction(n=>document.querySelectorAll('[data-report-widget="structure-3d"][data-mounted="1"]').length===n,expected,{timeout:30000});
 const layout=await page.evaluate(()=>({headers:[...document.querySelectorAll('.risk-table thead th')].map(x=>x.textContent),
  canvas:[...document.querySelectorAll('.r3d__canvas')].map(x=>({width:x.clientWidth,height:x.clientHeight})),
  rows:[...document.querySelectorAll('.risk-table tbody tr')].slice(0,2).map(tr=>[...tr.querySelectorAll('td')].map(td=>td.getBoundingClientRect().x))}));
 assert.ok(layout.canvas.every(x=>x.width>200&&x.height===250),JSON.stringify(layout));assert.deepEqual(layout.rows[0],layout.rows[1]);
 const [download]=await Promise.all([page.waitForEvent('download'),page.getByRole('button',{name:'导出 CIF',exact:true}).first().click()]);
 const cif=await fs.readFile(await download.path(),'utf8');const original=await page.evaluate(()=>Object.values(window.__VASP_REPORT_DATA__.structure)[0].contcar_cif);assert.equal(cif,original);
 await page.getByRole('button',{name:'球棍模型',exact:true}).first().click();
 if(process.env.RISK_SCREENSHOT_DIR){await fs.mkdir(process.env.RISK_SCREENSHOT_DIR,{recursive:true});await page.evaluate(()=>scrollTo(0,0));await page.screenshot({path:path.join(process.env.RISK_SCREENSHOT_DIR,'comparison-desktop.png'),fullPage:true});}
 await page.emulateMedia({media:'print'});assert.equal(await page.locator('.risk-static').first().isVisible(),true);assert.equal(await page.locator('[data-report-widget]').first().isVisible(),false);
 if(process.env.RISK_SCREENSHOT_DIR)await page.pdf({path:path.join(process.env.RISK_SCREENSHOT_DIR,'comparison-print-check.pdf'),preferCSSPageSize:true,printBackground:true});
 await page.emulateMedia({media:'screen'});await page.setViewportSize({width:390,height:844});await page.waitForTimeout(100);
 const mobile=await page.evaluate(()=>({width:innerWidth,body:document.documentElement.scrollWidth,scroller:document.querySelector('.comparison-scroll').clientWidth,table:document.querySelector('.risk-table').scrollWidth}));
 assert.equal(mobile.body,mobile.width);assert.ok(mobile.table>mobile.scroller);
 await page.locator('.comparison-scroll').evaluate(x=>x.scrollLeft=x.scrollWidth);assert.ok(await page.locator('.comparison-scroll').evaluate(x=>x.scrollLeft)>0);
 if(process.env.RISK_SCREENSHOT_DIR)await page.screenshot({path:path.join(process.env.RISK_SCREENSHOT_DIR,'comparison-mobile.png'),fullPage:true});
 assert.deepEqual(errors,[]);assert.deepEqual(network,[]);
 const result={structures:expected,layout,mobile,errors,networkRequests:network.length};
 if(process.env.RISK_SCREENSHOT_DIR)await fs.writeFile(path.join(process.env.RISK_SCREENSHOT_DIR,'comparison-browser-check.json'),JSON.stringify(result,null,2));
 console.log('PASS',JSON.stringify(result));
}finally{await browser?.close();await fs.rm(dir,{recursive:true,force:true})}})().catch(e=>{console.error(e);process.exitCode=1});
