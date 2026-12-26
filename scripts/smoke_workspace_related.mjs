// node scripts/smoke_workspace_related.mjs [chromium-path] (Node 22+)
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2] || [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  '/usr/bin/google-chrome', '/usr/bin/chromium',
].find(path => path && existsSync(path));
assert(chrome, 'Pass the Chromium executable path');

const messages = [
  {archive_id:42, subject:'Квота по поставке ZX-4217', sender:'sender@example.test', folder:'INBOX', received_at:'2026-03-15T12:15:00Z'},
  {archive_id:305, subject:'Бронь склада ZX-4217', sender:'warehouse@example.test', folder:'Склад', received_at:'2024-01-02T09:00:00Z'},
  {archive_id:88, subject:'Квота по другой поставке ZX-4227', sender:'sender@example.test', folder:'INBOX', received_at:'2026-03-14T10:00:00Z'},
];
const [anchor, related, other] = messages;
const rule = {name:'Поставка ZX-4217', match:'all', filters:[{field:'subject', operator:'contains', value:'ZX-4217'}]};
const reason = 'Письма ссылаются на одну поставку ZX-4217.';
const none = 'Для этой поставки связанных писем не найдено.';
const streams = new Set();
const dormantRule = {name:'Прежняя группа', match:'all', filters:[{field:'subject',operator:'equals',value:'Старый проект'}]};
let requests, applied, grouping, groupPreviews;

function proposal(token) {
  return {reason, proposal:{token, path:'INBOX', rule, messages:[related, anchor],
    current_ids:[anchor.archive_id], evidence_ids:[related.archive_id]}};
}

function mail(item) {
  return {...item, id:item.archive_id, uid:item.archive_id, unread:false, attachments:[],
    mailbox_locations:[{folder:item.folder, uid:item.archive_id, uid_validity:7}], body_text:'Текст · ' + item.subject};
}

const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  res.setHeader('Cache-Control', 'no-store');
  const json = (body, status = 200) => {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(body));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html', css:'text/css', js:'text/javascript', svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200, {'Content-Type':type+'; charset=utf-8'});
    return res.end(await readFile(new URL('..'+file,import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type':'text/event-stream'}); res.write(': fixture\n\n');
    streams.add(res); res.on('close', () => streams.delete(res)); return;
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled:true, reader_account_context:'fixture-related',
    archive:{state:'ready',messages_archived:messages.length}, folders:['INBOX','Склад'].map(path => ({
      path,kind:path==='INBOX'?'inbox':'folder',selectable:true,delimiter:'/',archive_ready:true,unread_count:0,imap_unread_count:0,
    }))});
  if (pathname.endsWith('/folders/threads')) {
    const rows = messages.filter(item => item.folder === searchParams.get('path')).map(item => ({
      ...item, uids:[item.archive_id], archive_ids:[item.archive_id], archive_revision:applied?'v2':'v1', unread:false,
      message_count:applied && item === anchor ? 2 : 1,
    }));
    return json({archived:true, uid_validity:7, scanned:rows.length, total:rows.length, has_more:false, threads:rows});
  }
  if (pathname.endsWith('/archive/thread')) {
    const item = messages.find(item => item.archive_id === Number(searchParams.get('email_id')));
    const group = applied && item === anchor ? [related, anchor] : [item];
    return json({messages:group.map(mail), archive_revision:applied?'v2':'v1', thread_subject:item.subject, partial:false});
  }
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  if (pathname.endsWith('/folder-threading') || pathname.endsWith('/folder-threading/preview')) {
    if (req.method === 'GET') return json(grouping);
    const body = [];
    for await (const chunk of req) body.push(chunk);
    const data = JSON.parse(Buffer.concat(body));
    if (req.method === 'PUT') {
      grouping = {...data,revision:data.revision+1};
      return json(grouping);
    }
    if (req.method === 'POST' && pathname.endsWith('/preview')) {
      groupPreviews.push(data);
      return json({total_messages:3,thread_count:2,groups:[],samples:[]});
    }
    return json({},405);
  }
  const match = /^\/api\/workspace\/archive\/(\d+)\/related(\/confirm)?$/.exec(pathname);
  if (req.method === 'POST' && match) {
    const parts = [];
    for await (const chunk of req) parts.push(chunk);
    requests.push({id:Number(match[1]), type:match[2]?'confirm':'search',
      data:JSON.parse(Buffer.concat(parts).toString('utf8')), respond:json});
    return;
  }
  if (req.method === 'POST' && pathname.endsWith('/mail-chat/history')) return json({items:[],before:null});
  if (req.method !== 'GET') requests.push({type:'unexpected', path:pathname});
  return json({},404);
});

let browser;
try {
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:900},8000);
  for (const width of [1440,390]) {
    requests = []; applied = false; groupPreviews = [];
    grouping = {mode:'normal',rules:[dormantRule],revision:0};
    const mobile = width === 390, page = await browser.page();
    const {until, click, set, visible} = browserFormControls(page,mobile);
    const turn = '#assistantMessages .assistant-turn:last-child';
    const text = s => page.inspect('document.querySelector('+JSON.stringify(s)+')?.innerText || ""');
    const search = '[data-assistant-action=related]';
    const confirm = turn+' [data-assistant-confirm-related]';
    const retry = turn+' [data-assistant-retry]';
    const launcher = '#reader .reader-title-line [data-action=hermes]';
    async function openChat(item) {
      await click('[data-thread="archive-'+item.archive_id+'"]');
      await until('Body in reader', async () => (await text('#reader')).includes('Текст · '+item.subject));
      await click(launcher);
    }
    async function requestFrom(button, type, id) {
      const count = requests.length;
      if (button === search) await click('#assistantPresetLabel');
      await click(button);
      await until('One '+type+' request', () => requests.length > count);
      assert.equal(requests.length,count+1);
      const call = requests[count];
      assert.equal(call.type,type);
      assert.equal(call.id,id);
      return call;
    }
    async function inspectPreview() {
      await until('Confirm is visible', () => visible(confirm));
      const preview = turn+' [data-related-preview]';
      const body = await text(preview);
      for (const expected of [rule.name, rule.filters[0].value, related.subject, related.folder, anchor.subject]) {
        assert(body.includes(expected),'Missing preview detail: '+expected);
      }
      assert((await text(turn)).includes(reason));
      assert(!body.includes(other.subject));
      const ids = await page.inspect('[...document.querySelectorAll('+JSON.stringify(preview+' [data-related-message]')+
        ')].map(e=>Number(e.dataset.relatedMessage)).sort((a,b)=>a-b)');
      assert.deepEqual(ids,[42,305]);
    }
    try {
      await page.command('Emulation.setDeviceMetricsOverride',{width,height:mobile?844:900,deviceScaleFactor:1,mobile});
      await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
      await page.navigate('http://127.0.0.1:'+port+'/');
      await openChat(anchor);
      const first = await requestFrom(search,'search',42);
      assert(!first.data.path || first.data.path==='INBOX');
      first.respond(proposal('preview-one'));
      await inspectPreview();
      assert.deepEqual(requests.map(call=>call.type), ['search']);
      const stale = await requestFrom(confirm,'confirm',42);
      assert.deepEqual(stale.data, {path:'INBOX', rule, token:'preview-one'});
      stale.respond({detail:{code:'related_preview_changed'}},409);
      await until('Stale preview can be refreshed', () => visible(retry));
      const refreshed = await requestFrom(retry,'search',42);
      refreshed.respond(proposal('preview-two'));
      await inspectPreview();
      const saved = await requestFrom(confirm,'confirm',42);
      assert.deepEqual(saved.data, {path:'INBOX', rule, token:'preview-two'});
      applied = true;
      grouping = {mode:'normal',rules:[dormantRule,{...rule,whole_thread:true}],revision:1};
      saved.respond({path:'INBOX',anchor_id:42,revision:1});
      await click(turn+' [data-assistant-open-related]');
      await until('Applied branch shows both originals', async () => {
        const body = await text('#reader');
        return body.includes(anchor.subject) && body.includes(related.subject);
      });
      if (mobile) await click('[data-pane-target=list]');
      await openChat(other);
      const empty = await requestFrom(search,'search',88);
      empty.respond({proposal:null,reason:none});
      await until('No-match result for the new conversation', async () => (await text(turn)).includes(none));
      assert(!(await visible(confirm)));
      assert(!(await text('#assistantMessages')).includes(reason),'Previous thread leaked into the new chat');
      assert.deepEqual(requests.map(call=>call.type), ['search','confirm','search','confirm','search']);
      await click('#assistantClose');
      if (mobile) {await click('[data-pane-target=list]'); await click('[data-pane-target=folders]');}
      async function openSettings() {
        await click('[data-tree-path="INBOX"]'); await click('#treeEditThreading');
        await until('Grouping settings ready', () => page.inspect('!document.querySelector("#threadingMode").disabled'));
      }
      await openSettings();
      const card = '#threadingRules .thread-rule:not([hidden])';
      const visibleNames = () => page.inspect(`[...document.querySelectorAll('${card} [data-rule-name]')].map(e=>e.value)`);
      assert.deepEqual(await visibleNames(),[rule.name]);
      assert(!await visible('#threadingAdd'));
      await set('#threadingMode','rules');
      assert.deepEqual(await visibleNames(),[dormantRule.name,rule.name]);
      await set('#threadingMode','separate');
      assert.deepEqual(await visibleNames(),[rule.name]);
      const edited = {...rule,whole_thread:true,name:'Исправленная поставка'};
      await click(card+' [data-rule-toggle]');
      await set(card+' [data-rule-name]',edited.name);
      await click('#threadingPreview');
      await until('Grouping preview', () => groupPreviews.length===1);
      assert.deepEqual(groupPreviews[0],{mode:'separate',rules:[dormantRule,edited],revision:1});
      await click('#threadingSave');
      await until('Saved in separate mode', () => grouping.revision===2);
      assert.deepEqual(grouping,{mode:'separate',rules:[dormantRule,edited],revision:2});
      await until('Dialog closed', async () => !await visible('#threadingDialog'));
      await openSettings();
      assert.deepEqual(await visibleNames(),[edited.name]);
      await click(card+' [data-rule-toggle]');
      await click(card+' [data-rule-action=remove]');
      await set('#threadingMode','normal');
      await click('#threadingSave');
      await until('Removed only the confirmed rule', () => grouping.revision===3);
      assert.deepEqual(grouping,{mode:'normal',rules:[dormantRule],revision:3});
      assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
      console.log('PASS '+width+'px: cross-folder preview, explicit confirmation, stale retry, empty result and rule management across grouping modes');
    } finally { await page.close(); }
  }
} finally {
  await browser?.close();
  for (const stream of streams) stream.end();
  server.closeAllConnections(); server.close();
}
