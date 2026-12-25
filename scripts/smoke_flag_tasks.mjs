// node scripts/smoke_flag_tasks.mjs /path/to/chromium
// Real browser actions on synthetic messages. No mailbox, SMTP or AI access.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile,writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome=process.argv[2], screenshots=process.argv[3];
const api='/api/workspace';
const streams=new Set();
let state;
const key=id=>'archive-'+id;
const live='imap-'+'b'.repeat(64);
const labels=['Поставка мониторов','Согласование условий поставки','Подписанный договор','Доставка заказа'];
function task(n) {
  const folder=n===2?'Work':'INBOX';
  const uid=100+n;
  const received_at='2026-04-0'+(n+1)+'T10:00:00Z';
  return {key:n===3?live:key(700+n),archive_id:n===3?null:700+n,folder,folders:[folder],uid,uid_validity:41,
    live_keys:[{folder,uid,uid_validity:41}],sender:['Мария Волкова','Никита Орлов','Людмила Петрова','Сергей Денисов'][n],
    received_at,activity_at:received_at,subject:labels[n],unread:n>=2,has_attachments:n===2,is_favorite:n===1,
    preview:'Тестовое письмо '+n,follow_up:['todo','in_progress','done','todo'][n],
    thread_key:n<2?'shared':key(700+n),thread_ids:n===2?[702]:[]};
}
const server=createServer(async(req,res)=>{
  const {pathname:p,searchParams:q}=new URL(req.url,'http://fixture.invalid');
  function json(data,status=200) {
    res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  }
  if (p==='/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(p)) {
    const file=p==='/'?'/design/mail-workspace.html':p;
    const type={html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    const raw=await readFile(new URL('..'+file,import.meta.url));
    res.writeHead(200,{'Content-Type':type+'; charset=utf-8'});
    return res.end(p==='/' ? raw.toString().replace('</head>',
      '<meta name="mail-personal" content="enabled"><meta name="mail-draft-scope" content="'+'a'.repeat(64)+'"></head>') : raw);
  }
  if (p===api+'/events/revision') return json({revision:'initial'});
  if (p===api+'/events') {
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    streams.add(res);res.on('close',()=>streams.delete(res));
    return res.write(': stream\n\n');
  }
  if (p===api+'/agent-folders') return json([]);
  if (p===api+'/compose/lookup') return json({drafts:[]});
  if (p===api+'/folders') return json({enabled:true,reader_account_context:'d'.repeat(64),
    archive:{state:'ready',messages_archived:3},folders:[{path:'INBOX',kind:'inbox',selectable:true,archive_ready:true,delimiter:'/'}]});
  if (p===api+'/folders/threads') {
    const counts={};
    for (const t of state.tasks.slice(0,2)) if(t.follow_up) counts[t.follow_up]=(counts[t.follow_up]||0)+1;
    return json({archived:true,uid_validity:41,total:1,scanned:1,threads:[{...task(1),archive_ids:[700,701],
      archive_revision:'test',uids:[100,101],message_count:2,follow_up_counts:counts}]});
  }
  if (p===api+'/personal/resolve') {
    state.resolutions=(state.resolutions||0)+1;
    return json({ids:[null]});
  }
  if (p===api+'/personal' && state.outage) {state.errors++; return json({},503);}
  if (p===api+'/personal') return json({revision:'1',items:[
    {id:'private',kind:'note',scope:'message',ids:[700],version:1,created:Date.now(),updated:Date.now(),text:'Проверить тираж',subject:labels[0]},
    {id:'title',kind:'title',scope:'thread',ids:[700,701],version:1,created:Date.now(),updated:Date.now(),text:'Заказ N-74',subject:labels[1]}]});
  if (p===api+'/message-read' && req.method==='POST') {
    const chunks=[];
    for await(const part of req) chunks.push(part);
    const payload=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    state.reads.push(payload);
    const task=state.tasks.find(t=>t.archive_id===payload.archive_id || (!t.archive_id && payload.read_binding==='bound-test'));
    if (!task) return json({},409);
    task.unread=false;
    return json({is_read:true,imap:'synced'});
  }
  if (p===api+'/important/count') return json({important_count:state.tasks.filter(t=>t.is_important).length});
  if (req.method==='PATCH' && p==='/api/emails/701/important') {
    const chunks=[];
    for await(const part of req) chunks.push(part);
    const {is_important}=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    state.tasks[1].is_important=is_important;
    return json({id:701,is_important});
  }
  if (p===api+'/flag-tasks/count') return json({active:state.tasks.filter(t=>t.follow_up && t.follow_up!=='done').length});
  if (p===api+'/flag-tasks' && req.method==='GET') return json({items:state.tasks.filter(t=>t.follow_up),thread_members:{shared:[700,701]}});
  if (req.method==='PATCH' && (p===api+'/flag-tasks' || /^\/api\/emails\/\d+\/follow-up$/.test(p))) {
    const chunks=[];
    for await(const part of req) chunks.push(part);
    const data=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    state.writes.push({p,data});
    if (state.reject) {state.reject=false;return json({},409);}
    const t=state.tasks.find(row=>p===api+'/flag-tasks'?row.key===data.key:row.archive_id===Number(p.split('/')[3]));
    t.follow_up=data.follow_up;
    return json({id:t.archive_id,follow_up:t.follow_up});
  }
  if ([api+'/flag-tasks/thread',api+'/archive/thread',api+'/search/message',api+'/folders/messages'].includes(p)) {
    const id=Number(q.get('email_id'));
    state.details.push({p,id,uid:q.get('uid')});
    if (p===api+'/search/message' && (state.hold===id || state.hold==='live' && q.get('uid')==='103')) {
      await new Promise(resolve=>{state.release=resolve;});
      if (res.destroyed) return;
    }
    if (p===api+'/search/message' && state.fail===id) { state.fail=null; return json({},503); }
    const items=p.endsWith('/folders/messages') || q.get('uid')==='103'?[state.tasks[3]]:state.tasks.slice(0,id===702?3:2);
    return json({messages:items.filter(t=>!p.endsWith('/search/message')||t.archive_id===id||t.uid===Number(q.get('uid'))).map(t=>({
      ...t,id:t.archive_id||t.uid,read_binding:t.archive_id?null:'bound-test',observed_location:t.live_keys[0],mailbox_locations:t.live_keys,to:[],cc:[],attachments:[],
      body_text:'Содержимое '+t.uid,
      formatted:t.uid===102 ? {
        html:'<p>Содержимое 102</p>',
        html_with_media:'<p>Содержимое 102</p><table><tr><td>12 шт.</td></tr></table>'+
          '<img src="https://images.invalid/no-auto.png" alt="Внешнее фото">'+
          '<details class="mail-quote"><summary>Цитата</summary>Старое письмо</details>'
      } : null
    })),partial:false});
  }
  if (p.startsWith('/api/')) state.unexpected.push(req.method+' '+req.url);
  json({},404);
});

async function exercise(page,port,width) {
  state={tasks:[0,1,2,3].map(task),unexpected:[],writes:[],details:[],reads:[]};
  const mobile=width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set}=browserFormControls(page,mobile);
  const el=s=>'document.querySelector('+JSON.stringify(s)+')';
  const text=s=>page.inspect(el(s)+'?.textContent');
  const count=s=>page.inspect('document.querySelectorAll('+JSON.stringify(s)+').length');
  const td=k=>'#flagTasks [data-td="'+k+'"]';
  const card=k=>'.td-card[data-key="'+k+'"]';
  const flag=k=>card(k)+' select[data-td-status]';
  const first=card(key(700)), second=card(key(701));
  const shot=async label=>{
    if (screenshots && mobile) await new Promise(resolve=>setTimeout(resolve,300));
    if (screenshots) await writeFile(screenshots+'/tasks-'+width+'-'+label+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  };
  const fit=async()=>assert(await page.inspect(`[document.documentElement,document.querySelector('#flagTasks'),...document.querySelectorAll('.td-card,.td-head,.td-tools')]
    .every(e=>e.scrollWidth<=e.clientWidth+1)`),'horizontal overflow '+width);
  const go=async()=>{
    await page.navigate('http://127.0.0.1:'+port+'/');
    await until('Archive',()=>visible('[data-thread="archive-701"]'));
    if (!await visible('#flagTasksOpen')) await click('[data-pane-target="folders"]');
    await until('Count',async()=>await text('#flagTasksCount')==='3');
    await click('#flagTasksOpen');
    await until('Load all tasks',async()=>await count('.td-card')===4);
  };
  await go();
  await shot('list');
  await fit();
  assert.equal(await count('.td-title'),4);
  assert((await text(first)).includes('Заказ N-74'));
  assert((await text(first)).includes('Проверить тираж'));
  assert(!(await text(second)).includes('Проверить тираж'));
  await click(td('group'));
  assert.equal(await count('details[data-group="shared"] .td-card'),2);
  await click(td('group'));
  const search='#flagTasks input[type=search]';
  await set(search,'тираж');
  assert.equal(await count('.td-card'),1);
  await set(search,'');
  await click(td('filters'));
  await set('[data-td-filter=folder]','Work');
  assert.equal(await count('.td-card'),1);
  await set('[data-td-filter=folder]','');
  await click(td('filters'));
  await until('Filter button closes popup',async()=>!await visible('[data-td-filter=folder]'));
  await click(td('filters'));
  await click(td('closeFilters'));
  await set('#flagTasks [data-sort]','old');
  assert.equal(await page.inspect(el('.td-card')+'.dataset.key'),key(700));
  async function checkHover() {
    if (width!==1440) return;
    for (const selector of [second+' .td-title',second+' footer [data-td=notes]']) {
      const probe=()=>page.inspect(`(()=>{
        const e=${el(selector)}, r=e.getBoundingClientRect(), style=getComputedStyle(e);
        return {x:r.x+r.width/2,y:r.y+r.height/2,ink:style.color,bg:style.backgroundColor};
      })()`);
      await page.command('Input.dispatchMouseEvent',{type:'mouseMoved',x:10,y:15});
      const before=await probe();
      await page.command('Input.dispatchMouseEvent',{type:'mouseMoved',x:before.x,y:before.y});
      await until('Only text or icon changes colour '+selector,async()=>{
        const after=await probe();
        return after.ink!==before.ink && after.bg==='rgba(0, 0, 0, 0)';
      });
    }
  }
  await checkHover();
  assert.equal(await count('#flagTasks [data-td=thread]'),0);
  await click(first+' [data-td=notes]');
  await until('Target note visible',async()=>await visible('#note-panel') && (await text('#note-panel')).includes('Проверить тираж'));
  assert((await text('#reader details[open][data-active-mail] .letter')).includes('Содержимое 100'));
  await click('#note-panel [data-note-action=close]');
  if (width<=1000) await click('[data-return-tasks]');
  const expand='#reader [data-action=open-search-thread]';
  const phoneBack='#taskPhoneBack';
  const listBack='.pane-nav [data-pane-target=list]';
  const single=async(target,id,uid=null)=>{
    const tabs=await count('.mail-tab');
    const before=state.details.length;
    await click(target);
    await until('Single letter',async()=>await visible(expand) && await count('#reader [data-mail-index]')===1);
    assert.deepEqual(state.details.slice(before),[{p:api+'/search/message',id,uid}]);
    assert.equal(await count('.mail-tab'),tabs);
    assert.equal(await count(expand),1);
    assert.equal(await count('#reader [data-return-tasks]'),1);
    if (mobile) {
      assert(await visible(phoneBack));
      assert(!await visible(listBack) && !await visible('#reader [data-return-tasks]'));
    }
    assert(await page.inspect(`[...document.querySelectorAll('#reader,.reader-title-line')].every(e=>e.scrollWidth<=e.clientWidth+1)`),'reader width '+width);
  };
  await single(second+' [data-td=notes]',701);
  const inline='details.message[open] > .note-inline-editor';
  await until('New task note under the selected letter',()=>visible(inline+' textarea'));
  assert(!await visible('#note-panel'));
  await click(inline+' [data-note-action=cancel]');
  if(width<=1000) await click(mobile?phoneBack:'[data-return-tasks]');
  await single(second+' [data-td=letter]',701);
  await until('Second letter',async()=>(await text('#reader details[open][data-active-mail] .letter'))?.includes('Содержимое 101'));
  if (width===390) {
    for (const w of [768,width]) {
      await page.command('Emulation.setDeviceMetricsOverride',{width:w,height:844,mobile,deviceScaleFactor:1});
      await until('Return control after resize',async()=>await visible(phoneBack)===(w===width) && await visible(listBack)===(w!==width));
    }
  }
  await shot('letter');
  const priority='#reader [data-active-mail] [data-action=important]';
  for (const active of [true,false]) {
    if (!await visible(priority)) await click('#reader [data-active-mail] [data-compose-more]');
    await click(priority);
    await until('Importance persists independently',async()=>state.tasks[1].is_important===active &&
      (await page.inspect(el(priority)+'.getAttribute("aria-pressed")'))===String(active) &&
      (await count('[data-folder=important] .counter'))===Number(active));
    assert.equal(state.tasks[1].follow_up,'in_progress');
  }
  const prior=state.details.length;
  await click(expand);
  await until('Explicit full conversation',async()=>await count('#reader [data-mail-index]')===2 && !await visible(expand));
  assert(state.details.slice(prior).some(d=>d.p===api+'/flag-tasks/thread' && d.id===701));
  assert(!state.details.slice(prior).some(d=>d.p===api+'/search/message'),'Do not request the opened task twice');
  if (mobile) assert(await visible(listBack) && !await visible(phoneBack));
  assert((await text('#reader details[open][data-active-mail] .letter')).includes('Содержимое 101'));
  if (width<=1000) await click('[data-return-tasks]');
  state.reject=true;
  await set(flag(key(701)),'done');
  await until('Rollback on failure',()=>visible(td('retry')));
  assert.equal(await page.inspect(el(flag(key(701)))+'.value'),'in_progress');
  await click(td('retry'));
  await until('Retry',()=>state.tasks[1].follow_up==='done');
  assert.deepEqual(state.writes[1],{p:'/api/emails/701/follow-up',data:{follow_up:'done'}});
  await until('Reader updated',async()=>await count('#reader [data-active-mail] [data-mark=done]')>0);
  await until('Folder reflects completed task',async()=>await count('#rows [data-thread="archive-701"] [data-mark=done]')>0);
  if (width>1000) {
    // Change the real message selector with the task list still beside it.
    const action='#reader [data-active-mail] [data-mail-follow-up] select';
    await set(action,'todo');
    await until('Message changes list',async()=>await page.inspect(el(flag(key(701)))+'.value')==='todo');
    await set(action,'done');
    await until('Message changes list again',async()=>await page.inspect(el(flag(key(701)))+'.value')==='done');
  }
  await click(td('board'));
  await until('Three columns',async()=>await count('.td-col')===3);
  await shot('board');
  await checkHover();
  const readerState=()=>page.inspect(`JSON.stringify([document.body.dataset.pane,document.querySelector('#reader h1')?.textContent,
    document.querySelector('#reader [data-active-mail] .letter')?.textContent,
    [...document.querySelectorAll('.mail-tab')].map(t=>[t.textContent,t.getAttribute('aria-selected')])])`);
  async function reveal(row,uid,control='.td-title') {
    const before=await readerState(), start=state.details.length;
    await click(row+' '+control);
    await until('Full task text inside card '+uid,async()=>await visible(row+' .td-letter') &&
      (await text(row+' .td-letter')).includes('Содержимое '+uid));
    assert(await visible('#flagTasks[open]'));
    assert.equal(await page.inspect(el(row+' .td-title')+'.getAttribute("aria-expanded")'),'true');
    assert(await visible(row+' [data-td=thread]'));
    assert.equal(await readerState(),before,'Reader and tabs remain unchanged');
    assert.deepEqual(state.details.slice(start),[{p:api+'/search/message',id:uid===103?0:600+uid,uid:uid===103?'103':null}]);
    await fit();
  }
  async function collapse(row) {
    const before=await readerState();
    await click(row+' .td-title');
    await until('Letter collapsed',async()=>!await visible(row+' .td-letter'));
    assert.equal(await page.inspect(el(row+' .td-title')+'.getAttribute("aria-expanded")'),'false');
    assert.equal(await readerState(),before);
  }
  const third=card(key(702));
  // After status changes these two tasks share the done column.
  if(mobile) await click('#flagTasks [data-status=done]');
  state.hold=702;
  await click(third+' .td-title');
  await until('Pending unread task',()=>!!state.release);
  await collapse(third);
  await reveal(second,101);
  state.release();
  state.hold=null;
  await shot('board-review');
  assert(!await visible(third+' .td-letter'));
  assert(!(await text(second+' .td-letter')).includes('Содержимое 102'));
  assert.deepEqual(state.reads,[],'A collapsed task cannot be marked read by a late response');
  state.fail=702;
  await click(third+' .td-title');
  await until('Inline retry',()=>visible(third+' [data-td=retryLetter]'));
  assert.deepEqual(state.reads,[],'A failed preview must not mark the letter read');
  await reveal(third,102,'[data-td=retryLetter]');
  await until('Successful preview marks one letter read',()=>state.reads.length===1);
  assert.deepEqual(state.reads,[{archive_id:702,folder:'Work'}]);
  assert.equal(await text(third+' .td-letter td'),'12 шт.');
  assert(!await count(third+' .td-letter :is(iframe,img)'),'No external image loads');
  await click(third+' .td-letter .mail-quote summary');
  assert(await visible(third+' .td-letter .mail-quote[open]'),'Quote interaction does not close the task');
  await collapse(third);
  await collapse(second);
  if(mobile) await click('#flagTasks [data-status=todo]');
  await reveal(first,100,'p');
  await shot('board-letter');
  assert(!(await text(first)).includes('Invalid Date'));
  await collapse(first);
  await click(first+' .td-title');
  await until('Board task open',()=>visible(first+' .td-letter'));
  await click(first+' [data-td=thread]');
  await until('First task in its thread',async()=>await visible('#reader [data-return-tasks]') &&
    (await text('#reader details[open][data-active-mail] .letter'))?.includes('Содержимое 100'));
  await click('#reader [data-return-tasks]');
  assert(!await visible(first+' .td-letter'),'Returning to board clears the old preview');
  await until('Return to board',()=>visible('.td-col[data-col=todo] '+first));
  await fit();
  if (width>760) {
    const coords=async s=>page.inspect('(()=>{const r='+el(s)+'.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()');
    const [x,y]=await coords(first+' p');
    const [tx,ty]=await coords('.td-col[data-col=in_progress]');
    const mouse=(type,x,y,buttons)=>page.command('Input.dispatchMouseEvent',{type,x,y,buttons,button:buttons||type==='mouseReleased'?'left':'none',clickCount:1});
    await mouse('mouseMoved',x,y,0);
    await mouse('mousePressed',x,y,1);
    for(let i=1;i<=12;i++) await mouse('mouseMoved',x+(tx-x)*i/12,y+(ty-y)*i/12,1);
    await mouse('mouseReleased',tx,ty,0);
  } else {
    await click('#flagTasks [data-status=todo]');
    await set(flag(key(700)),'in_progress');
    await click('#flagTasks [data-status=in_progress]');
  }
  await until('Moved',()=>state.tasks[0].follow_up==='in_progress');
  await until('Target column',()=>visible('.td-col[data-col=in_progress] '+first));
  if (mobile) {
    await click('#flagTasks [data-status=todo]');
    state.hold='live';
    state.release=null;
    await click(card(live)+' .td-title');
    await until('Live preview in flight',()=>!!state.release);
    await click('#flagTasks [data-status=done]');
    state.release();
    state.hold=null;
    await until('Live preview ready in hidden column',async()=>(await text(card(live)+' .td-letter'))?.includes('Содержимое 103'));
    assert.equal(state.reads.length,1,'Hidden task stays unread');
    await click('#flagTasks [data-status=todo]');
    await until('Visible task read',()=>state.reads.length===2);
  } else await reveal(card(live),103);
  await until('Live preview uses its read binding',()=>state.reads.length===2);
  assert.deepEqual(state.reads[1],{read_binding:'bound-test'});
  assert(!state.resolutions,'Inline IMAP preview must not resolve personal data in the reader');
  await click(td('list'));
  assert.equal(await count('#flagTasks .td-letter, #flagTasks [data-td=thread]'),0);
  await click(td('board'));
  assert.equal(await count('#flagTasks .td-letter'),0,'Board previews are cleared when switching to list');
  await click(td('list'));
  await single(card(live)+' [data-td=letter]',0,'103');
  await until('Live-only target',async()=>(await text('#reader details[open][data-active-mail] .letter'))?.includes('Содержимое 103'));
  if (width<=1000) await click(mobile?phoneBack:'[data-return-tasks]');
  await set(flag(live),'');
  await until('Removed live flag',()=>state.tasks[3].follow_up===null);
  assert.deepEqual(state.writes.at(-1),{p:api+'/flag-tasks',data:{key:live,folder:'INBOX',uid_validity:41,uid:103,follow_up:null}});
  await until('Active count',async()=>await text('#flagTasksCount')==='1');
  await click(td('back'));
  if (!await visible('[data-thread=archive-701]')) await click('[data-pane-target=list]');
  await until('Leave task for mail',()=>visible('[data-thread=archive-701]'));
  assert.equal(state.resolutions,1);
  await click('#mailSettingsButton');
  if (mobile && !await visible('[data-settings-nav=flagTasks]')) await click('#mailSettingsBack');
  await click('[data-settings-nav=flagTasks]');
  const prefs='[data-settings-section=flagTasks] ';
  await set(prefs+'[name=mode]','board');
  await click(prefs+'[name=preview]');
  await click('#mailSettingsClose');
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('Task badge after reload',async()=>await text('#flagTasksCount')==='1');
  if (await visible('[data-return-tasks]')) await click('[data-return-tasks]');
  else {
    if (!await visible('#flagTasksOpen')) await click('[data-pane-target="folders"]');
    await click('#flagTasksOpen');
  }
  await until('Board restored',async()=>await count('.td-col')===3 && await count('.td-card')===3);
  assert.equal(await count('.td-preview'),0);
  assert.equal(await page.inspect(el('[data-sort]')+'.value'),'old');
  assert.equal(await page.inspect('JSON.stringify([localStorage,sessionStorage]).includes("Проверить тираж")'),false);
  if (width===1440) {
    assert.equal(state.resolutions,1,'The temporary IMAP card is never restored as a thread');
    state.outage=true;
    state.errors=0;
    await page.inspect('window.dispatchEvent(new Event("focus"))');
    await until('Personal service offline',()=>state.errors>0);
    await click(td('refresh'));
    await new Promise(resolve=>setTimeout(resolve,1300));
    assert(state.errors<=2,'Failure must not schedule an infinite refresh loop');
  }
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px separate list reader, inline board, hover, late response, thread, notes, filters, status, rollback, retry and IMAP');
}
let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for (const width of [1440,390,320,768]) {
    const page=await browser.page();
    try {await exercise(page,port,width);} finally {await page.close();}
  }
} finally {
  for (const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
