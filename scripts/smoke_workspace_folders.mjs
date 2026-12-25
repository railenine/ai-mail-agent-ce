// Run against the disposable loopback TLS IMAP fixture with the three seed letters.
import assert from 'node:assert/strict';
import {existsSync} from 'node:fs';
import {join} from 'node:path';
import {browserFormControls} from './browser_form_controls.mjs';
import {startBrowser} from './bench_navigation_browser.mjs';

const port=Number(process.env.MAIL_TEST_PORT), password=process.env.MAIL_TEST_PASSWORD;
assert(Number.isInteger(port) && port > 0 && port < 65536 && password);
const chrome = process.argv[2] || [process.env.ProgramFiles && join(process.env.ProgramFiles,'Google/Chrome/Application/chrome.exe'),'/usr/bin/chromium','/usr/bin/google-chrome'].find(p => p && existsSync(p));
assert(chrome);
async function exercise(browser,width) {
  const page=await browser.page(), mobile=width<600;
  const {until, click, set, visible} = browserFormControls(page, mobile);
  async function folders() {
    if(mobile && !await visible('#newFolder')) {
      if(!await visible('[data-pane-target=folders]') && await visible('[data-pane-target=list]')) await click('[data-pane-target=list]');
      await click('[data-pane-target=folders]');
    }
  }
  async function make(source,name,parent) {
    await folders();
    if(parent){await click('[data-tree-path="'+parent+'"]');await click('#treeCreateChild');}
    else await click('#newFolder');
    await set('#physicalFolderSource',source);
    await until('Parents ready',()=>page.inspect('!document.querySelector("#physicalFolderParent").disabled'));
    if(parent) assert.equal(await page.inspect('document.querySelector("#physicalFolderParent").value'),parent);
    await set('#physicalFolderName',name); await click('#physicalFolderSubmit');
    await until('Created '+name,async()=>!await visible('#physicalFolderDialog'));
    await folders();
    const finder=`[...document.querySelectorAll('[data-tree-path]')].find(e=>e.dataset.treePath.endsWith(${JSON.stringify(name)}))?.dataset.treePath`;
    await until('Tree entry '+name,()=>page.inspect(finder));
    return await page.inspect(finder);
  }
  async function settings() {
    await folders(); await click('[data-tree-path="INBOX"]');await click('#treeEditThreading');
    await until('Settings loaded',()=>page.inspect('!document.querySelector("#threadingMode").disabled'));
  }
  try {
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:mobile?844:900,deviceScaleFactor:1,mobile});
    await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
    await page.navigate('http://127.0.0.1:'+port+'/');
    await until('Login or workspace',async()=>await visible('input[name=password]') || await visible('#rows'));
    if(await visible('input[name=password]')) {
      await set('input[name=username]','browser-fixture');await set('input[name=password]',password);
      await click('button[type=submit]');
    }
    await until('Fixture letters',()=>page.inspect('document.querySelector("#rows")?.textContent.includes("Freight 47")'));
    for(const source of ['imap','archive']) {
      const parent=await make(source,source+' '+width);
      await make(source,'Child '+source+' '+width,parent);
    }
    await settings(); await set('#threadingMode','rules');
    for(const [i,name,term] of [[1,'Freight','Freight 47'],[2,'ETA','ETA']]) {
      if(i===2) await click('#threadingAdd');
      const card='.thread-rule:nth-child('+i+') ';
      await set(card+'[data-rule-name]',name); await set(card+'[data-condition-value]',term);
    }
    await click('#threadingPreview');
    await until('Preview',()=>page.inspect('document.querySelector("#threadingPreviewResult").textContent.includes("Freight")'));
    assert(await page.inspect('document.documentElement.scrollWidth <= innerWidth+1'));
    await click('#threadingSave'); await until('Saved',async()=>!await visible('#threadingDialog'));
    await folders();await click('li:has([data-tree-path="INBOX"]) > [data-server-folder]');
    await until('Two conversation rows',()=>page.inspect('document.querySelectorAll("#rows [data-thread]").length===2'));
    const id=await page.inspect('[...document.querySelectorAll("#rows [data-thread]")].find(e=>e.textContent.includes("Freight"))?.dataset.thread');
    assert(id);await click('[data-thread="'+id+'"]');
    await until('Both letters',()=>page.inspect('document.querySelectorAll("#reader details.message").length===2'));
    if(mobile) await click('[data-pane-target=list]');
    if(!await visible('#search')) await click('#toggleFolderSearch');
    await set('#searchScope','folder');
    await set('#search','Freight 47 ETA');
    await click('#rows [data-search-hit]');
    await until('Exact folder search result in configured conversation',()=>page.inspect(
      'document.querySelectorAll("#reader details.message").length===2 && [...document.querySelectorAll("#reader details.message[open] .letter")].some(e=>e.textContent.includes("Fixture 1"))'
    ));
    await settings();
    assert.equal(await page.inspect('document.querySelectorAll("[data-rule-name]").length'),2);
    while(await page.inspect('document.querySelectorAll("#threadingRules .thread-rule").length')) {
      await click('#threadingRules .thread-rule [data-rule-toggle]');
      await click('#threadingRules .thread-rule [data-rule-action=remove]');
    }
    await set('#threadingMode','normal');await click('#threadingSave');
    await until('Reset',async()=>!await visible('#threadingDialog'));
    assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
    console.log('PASS '+width+'px: real IMAP and archive root/child, preview, priority, saved rules and reader');
  } finally {await page.close();}
}
let browser;
try {
  browser=await startBrowser(chrome,port,{width:1440,height:900},15000);
  for(const width of [1440,390]) await exercise(browser,width);
} finally {await browser?.close();}
