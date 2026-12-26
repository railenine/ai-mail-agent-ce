// node scripts/smoke_thread_files.mjs /path/to/chromium [screenshots directory]
// Synthetic mailbox only. No account, external requests or mail sends.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile,writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

import {exerciseDirectory,routeDirectory} from './directory_checks.mjs';
import {workbook} from './smoke_compare.mjs';
const columns=['SKU','Цена USD','MOQ','Lead time','Комментарий'];
const books=[10,12].map(value=>workbook([columns,['N-24',value,20,'14 дней','Секрет'],['N-'+value,8,1]],'Опт',
  [columns,['N-24',15,20,'14 дней']]));
const versions=books.map((book,i)=>({filename:i?'Прайс.xlsx':'Прайс 2026.xlsx',size:book.length,digest:String(i+1).repeat(64)}));
const chrome=process.argv[2], screenshots=process.argv[3], api='/api/workspace';
const streams=new Set();
let state;
const file=(filename,hash,signature=false)=>({filename,digest:hash.repeat(64),size:5,signature});
const data=[
  [file('Прайс.csv','a'),file('Сравнение.txt','b')],
  [file('Сравнение.txt','b')],
  [file('Прайс.csv','c'),file('logo.png','d',true)],
  [file('Договор.docx','e')],
  [file('Фото.jpg','f'),file('Чертёж.pdf','1')],
];
const messages=data.map((files,i)=>({
  id:700+i,archive_id:700+i,folder:'INBOX',uid:100+i,sender:'Отправитель '+i,subject:'Тестовая переписка',
  received_at:'2026-04-0'+(i+1)+'T10:00:00Z',unread:false,follow_up:i===4?'done':null,has_attachments:true,
  mailbox_locations:[{folder:'INBOX',uid_validity:41,uid:100+i}],to:[],cc:[],body_text:'Тест '+i,
  attachments:files.map(f=>f.filename),attachment_downloads:files.map((f,part_id)=>({filename:f.filename,part_id,original_sha256:String(i).repeat(64)}))
}));
const markedThread={subject:'Поставка новой партии товаров на центральный склад и согласование графика разгрузки с перевозчиком до конца рабочей недели для освобождения места под следующую партию и проведения инвентаризации',
  important_count:1,favorite_count:1,follow_up_counts:{todo:1,in_progress:1,done:1}};
const server=createServer(async(req,res)=>{
  const {pathname:p,searchParams:q}=new URL(req.url,'http://fixture.invalid');
  function json(data,status=200) {
    res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  }
  if(p==='/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(p)) {
    const file=p==='/'?'/design/mail-workspace.html':p;
    const type={html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    const raw=await readFile(new URL('..'+file,import.meta.url));
    res.writeHead(200,{'Content-Type':type+'; charset=utf-8'});
    return res.end(p==='/' ? raw.toString().replace('</head>',
      '<meta name="mail-personal" content="enabled"><meta name="mail-draft-scope" content="'+'a'.repeat(64)+'"></head>') : raw);
  }
  if(p===api+'/events/revision') return json({revision:'initial'});
  if(p===api+'/events') {
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    streams.add(res);res.on('close',()=>streams.delete(res));
    return res.write(': stream\n\n');
  }
  if(await routeDirectory(req,p,json,state)) return;
  if(p===api+'/agent-folders') return json([]);
  if(p===api+'/personal') return json({revision:'1',items:[]});
  if(p===api+'/personal/resolve') return json({ids:[]});
  if(p===api+'/important/count') return json({important_count:0});
  if(p===api+'/flag-tasks/count') return json({active:0});
  if(p===api+'/compose/lookup') return json({drafts:[]});
  if(p===api+'/folders') return json({enabled:true,reader_account_context:'d'.repeat(64),
    archive:{state:'ready',messages_archived:5},folders:[{path:'INBOX',kind:'inbox',selectable:true,archive_ready:true,delimiter:'/'}]});
  if(p===api+'/folders/threads' && q.has('live_only')) return json({
    archived:false,uid_validity:41,total:1,scanned:1,threads:[{...messages[4],archive_id:null,
      representative_uid:104,body_binding:'selected',body_context:'selected',uids:[104],message_count:1,...state.heading}]});
  if(p===api+'/folders/message-body') return json({...messages[4],archive_id:null,
    has_attachments:false,body_context:'selected',attachments:[],attachment_downloads:[]});
  if(p===api+'/folders/messages' && q.get('layout')==='history') {
    if(state.history) await state.history;
    state.checks++;
    if(state.checks===1) return json({},503);
    return json({messages:[4,3].map(i=>({...messages[i],archive_id:null,
      body_binding:'history-'+i,body_context:i===4?'selected':'other',body_text:'',has_attachments:i===3,
      attachments:[],attachment_downloads:[]})),partial:false});
  }
  if(p===api+'/folders/threads') return json({archived:true,uid_validity:41,total:1,scanned:1,threads:[
    {...messages[4],attachment_messages:messages,follow_up_counts:{done:1},...state.heading,archive_ids:messages.map(m=>m.id),archive_revision:'test',uids:messages.map(m=>m.uid),message_count:5}]});
  if(state.history && [api+'/archive/thread',api+'/folders/messages'].includes(p)) await state.history;
  if([api+'/archive/linked-thread',api+'/archive/thread',api+'/search/message',api+'/folders/messages'].includes(p))
    return json({messages:p.endsWith('message')?messages.filter(m=>m.id===+q.get('email_id')):messages.map(m=>
      state.live && m.id===703 ? {...m,archive_id:null,attachment_location:m.mailbox_locations[0],attachment_context:'imap'}:m),partial:false});
  if(p===api+'/folders/attachments/refresh' && state.live) {
    if(state.outage) return json({},503);
    return json({attachment_context:'imap',attachment_location:messages[3].mailbox_locations[0],
      attachments:['Договор.docx'],live_attachments:[{filename:'Договор.docx',display_index:0,part_id:0,
        original_sha256:'e'.repeat(64),binding:'synthetic'}]});
  }
  if(p===api+'/file-library' || p===api+'/file-library/explain') {
    const chunks=[];
    for await(const part of req) chunks.push(part);
    const query=JSON.parse(Buffer.concat(chunks));
    if(p.endsWith('/explain')) {
      state.explained.push(query);
      return json({text:'В позиции N-24 изменилась цена.'});
    }
    state.queries.push(query);
    return json({items:versions.map((f,i)=>({...f,id:700+i,source_ref:String(i+2).repeat(64),part_id:0,subject:'Тема '+i,kind:'spreadsheet',
      date:messages[i].received_at,sender:messages[i].sender,folder:'INBOX'}))
      .filter(f=>!query.q || f.filename.includes(query.q)),more:false});
  }
  if(state.library && p===api+'/thread-files') return json({originals:Object.fromEntries(versions.map((f,i)=>[700+i,
    {original_sha256:String(i).repeat(64),source_ref:state.replaced?'f'.repeat(64):String(i+2).repeat(64),
      files:[{...f,part_id:0,filename:state.stale?'другой.xlsx':f.filename}]}]))});
  if(state.library && /^\/api\/workspace\/archive\/70[01]\/attachments\/0$/.test(p)) {
    const i=+p.split('/')[4]-700;
    assert.equal(q.get('original_sha256'),String(i).repeat(64));
    state.downloads.push(p);
    res.writeHead(200,{'Content-Type':'application/octet-stream'});
    return res.end(books[i]);
  }
  if(p===api+'/thread-files') {
    state.lookups++;
    if(!state.live && state.outage) return json({},503);
    return json({originals:Object.fromEntries(data.map((files,i)=>[700+i,{original_sha256:String(i).repeat(64),files:files.map((f,part_id)=>({...f,part_id}))}]))});
  }
  if(/^\/api\/workspace\/archive\/\d+\/attachments\/\d+$/.test(p)) {
    state.downloads.push(p);
    if(state.failRead) {
      state.failRead=false;
      await new Promise(resolve=>{const timer=setTimeout(resolve,3500);state.resume=()=>{clearTimeout(timer);resolve();};});
      return json({},503);
    }
    res.writeHead(200,{'Content-Type':'application/octet-stream'});
    return res.end(p.includes('702')?'newer':'older');
  }
  if(p===api+'/compose/new' && req.method==='POST') return json({id:'draft',mode:'new',status:'draft',version:1,
    body_text:'',to:[],cc:[],bcc:[],subject:'',uploaded_files:[]});
  if(p===api+'/compose/draft/files' && req.method==='POST') {
    const chunks=[];
    for await(const part of req) chunks.push(part);
    state.attached.push({id:'upload'+state.attached.length,name:decodeURIComponent(req.headers['x-file-name']),size:Buffer.concat(chunks).length});
    return json({version:1+state.attached.length,uploaded_files:state.attached});
  }
  if(req.method==='POST' && p===api+'/mail-chat/history') return json({items:[],before:null});
  if(p.startsWith('/api/')) state.unexpected.push(req.method+' '+p);
  json({},404);
});
async function exercise(page,port,width) {
  state={checks:0,lookups:0,downloads:[],attached:[],unexpected:[],live:width===768};
  const mobile=width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set}=browserFormControls(page,mobile);
  const el=s=>'document.querySelector('+JSON.stringify(s)+')';
  const text=s=>page.inspect(el(s)+'?.textContent');
  const count=s=>page.inspect('document.querySelectorAll('+JSON.stringify(s)+').length');
  const n=()=>count('#thread-files article');
  const shot=async label=>{
    if(screenshots) await writeFile(screenshots+'/files-'+width+'-'+label+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  };
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('Thread visible',()=>visible('[data-thread="archive-704"]'));
  if(width===390||width===768) await page.inspect('document.documentElement.dataset.theme="light"');
  assert.equal(await count('.list-header #refresh'),0);
  if(width===1440) {
    for(const selector of ['.bulk-entry [data-bulk=expand]','.bulk-entry [data-bulk=menu]','.bulk-entry button.mail-clip']) {
      const probe = () => page.inspect(`(()=>{
        const button=${el(selector)}, thread=button.closest('.bulk-entry').querySelector('.thread');
        const rect=button.getBoundingClientRect(), style=getComputedStyle(button);
        return {x:rect.x+rect.width/2,y:rect.y+rect.height/2,ink:style.color,bg:style.backgroundColor,row:getComputedStyle(thread).backgroundColor};
      })()`);
      await page.command('Input.dispatchMouseEvent',{type:'mouseMoved',x:10,y:12});
      const before=await probe();
      await page.command('Input.dispatchMouseEvent',{type:'mouseMoved',x:before.x,y:before.y});
      await until('Only icon tint changes '+selector,async()=>{
        const after=await probe();
        return after.ink!==before.ink && after.bg==='rgba(0, 0, 0, 0)' && after.row!=='rgba(0, 0, 0, 0)';
      });
    }
  }
  await click('[data-thread="archive-704"]');
  await until('Attachment count',async()=>await text('#files-counter')==='8');
  assert.equal(state.lookups,0);
  const opened=await count('details.message[open]');
  if(width===1440 || state.live) {
    state.outage=true;
    await click('#files-counter');
    await until('Partial state',()=>visible('.tf-notice button'));
    if(state.live) assert.match(await text('.tf-notice'),/IMAP/);
    state.outage=false;
    await click('.tf-notice button');
  } else await click('#files-counter');
  await until('Six distinct non-signature files',async()=>await n()===6);
  assert.equal(await count('details.message[open]'),opened);
  assert.equal(state.downloads.length,0);
  assert.equal(await page.inspect('document.body.hasAttribute("data-files-side")'),width===1440);
  assert(await page.inspect('[document.documentElement,document.querySelector(".tf-scroll")].every(e=>e.scrollWidth<=e.clientWidth+1)'));
  if(width===1440) {
    const header=()=>page.inspect(`(()=>{
      const line=document.querySelector('.reader-title-line');
      const center=s=>{const b=line.querySelector(s).getBoundingClientRect();return b.y+b.height/2};
      return ['h1','.mark-set','.reader-sort','#files-counter','.personal-tools','.assistant-launcher'].map(center);
    })()`);
    const narrow=await header();
    assert(Math.max(...narrow.slice(1))-Math.min(...narrow.slice(1))<2,'Narrow header keeps controls together');
    await page.command('Emulation.setDeviceMetricsOverride',{width:2160,height:940,mobile:false,deviceScaleFactor:1});
    await until('Single line on a wide screen',async()=>{
      const wide=await header();
      return Math.max(...wide)-Math.min(...wide)<2;
    });
    const buttons=await page.inspect(`(()=>{
      const bar=document.querySelector('details.message[open] [data-message-actions]');
      return ['[data-action=important]','[data-action=favorite]','[data-mail-follow-up]'].map(s=>bar.querySelector(s).getBoundingClientRect().x)
        .concat(bar.getBoundingClientRect().right);
    })()`);
    assert(buttons[0]<buttons[1] && buttons[1]<buttons[2] && buttons[3]-buttons[0]<225,'Important, favorite and flag share the right end '+buttons);
    await shot('wide');
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile:false,deviceScaleFactor:1});
  }
  await shot('list');
  await click('.tf-filters input[type=checkbox]');
  await until('Show logo',async()=>await n()===7);
  await set('.tf-filters select','copy');
  assert.equal(await n(),1);
  assert.equal(await count('.tf-origin'),2);
  await set('.tf-filters select','versions');
  assert.equal(await n(),2);
  assert.match(await text('.tf-results'),/Версия 2.*Версия 1/);
  await click('.tf-file button');
  await until('Preview latest',async()=>await text('.tf-content pre')==='newer');
  await click('.tf-results > button');
  await click('.tf-file input');
  await click('article:last-of-type .tf-file input');
  await until('Two selected',async()=>/2/.test(await text('#thread-files footer b')));
  await shot('selected');
  assert.deepEqual(state.unexpected,[]);
  if(width===1440) {
    // Capture the generated download in the fixture, without writing Downloads.
    const main=async expression=>(await page.command('Runtime.evaluate',{expression,returnByValue:true})).result.value;
    await main(`(()=>{
      const real=URL.createObjectURL;
      URL.createObjectURL=blob=>{blob.arrayBuffer().then(d=>window.testZip=Array.from(new Uint8Array(d)));return real(blob);};
      const click=HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click=function(){if(this.download!=='Вложения.zip')click.call(this);};
      Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{window.testLinks=text;}}});
    })()`);
    await click('#thread-files footer button:first-of-type');
    await until('Download ZIP',()=>main('!!window.testZip'));
    const zip=Buffer.from(await main('window.testZip'));
    assert.equal(zip.readUInt32LE(0),0x04034b50);
    assert.equal(zip.readUInt16LE(zip.length-12),2);
    assert(zip.includes('newer') && zip.includes('older'));
    await click('#thread-files footer button:nth-of-type(2)');
    await until('Two private links',()=>main('window.testLinks?.split("\\n").length===2'));
  }
  state.failRead=width===1440;
  await click('#thread-files footer button:nth-of-type(3)');
  if(width===1440) {
    await until('Fetch in progress',()=>!!state.resume);
    assert.equal(await count('.tf-filters :is(input,select):disabled'),3);
    state.resume();
    await until('Retry source download',()=>visible('.tf-status button'));
    assert.equal(state.attached.length,0);
    await click('.tf-status button');
  }
  await until('New draft',async()=>await count('#newMailDialog [data-uploaded-file]')===2);
  assert.deepEqual(state.attached.map(f=>f.name),['Прайс.csv','Прайс.csv']);
  await click('#newMailClose');
  await click('#files-counter');
  await until('Files again',async()=>await n()===6);
  await set('.tf-filters input[type=search]','прайс');
  await click('article:last-of-type .tf-origin');
  await until('Source',async()=>/Тест 0/.test(await text('details.message[data-active-mail]')));
  if(width===1440) {
    state.live=true;
    await click('[data-read-source="server"]');
    await click('[data-thread="imap-104"]');
    await until('Representative failed',async()=>state.checks===1 && await visible('#files-counter'));
    await click('#files-counter');
    await until('Retry history',()=>visible('.tf-notice button'));
    await click('.tf-notice button');
    await until('Verified live attachment',async()=>state.checks===2 && await n()===1 && /Договор/.test(await text('.tf-results')));
  }
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px file list, filter, copies, revisions, preview, attach to draft, exact source');
}
async function mobileHeading(page,port,width) {
  state={checks:1,lookups:0,unexpected:[],heading:markedThread};
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile:true,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:true});
  const {until,visible,click,set}=browserFormControls(page,true);
  const line='.reader-title-line';
  const actions=['[data-mark=todo]','[data-mark=in_progress]','[data-mark=done]','[data-mark=important]',
    '[data-mark=favorite]','.reader-order','#files-counter'];
  const archive=[...actions,'[data-personal-title]','[data-personal-notes]','[data-action=hermes]'];
  const fit=async (phase,selectors=archive)=>{
    const result=await page.inspect(`(()=>{
      const line=document.querySelector('.reader-title-line'), title=line.querySelector('h1');
      const box=title.getBoundingClientRect(), style=getComputedStyle(line);
      const usable=line.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight);
      const errors=[];
      if(document.querySelectorAll('.reader-title-line h1').length!==1) errors.push('duplicate heading');
      if(Math.abs(box.width-usable)>1) errors.push('title width '+box.width+'/'+usable);
      for(const el of [document.documentElement,document.querySelector('#reader'),line,title])
        if(el.scrollWidth>el.clientWidth+1) errors.push('overflow '+el.tagName+' '+el.className);
      for(const selector of ${JSON.stringify(selectors)}) {
        const items=line.querySelectorAll(selector), b=items[0]?.getBoundingClientRect();
        if(items.length!==1 || !items[0].checkVisibility() || b.top<box.bottom-0.5 || b.left<0 || b.right>innerWidth+1)
          errors.push(selector+' '+items.length+' at '+b?.top+' subject bottom '+box.bottom);
      }
      return errors;
    })()`);
    assert.deepEqual(result,[],width+'px '+phase+': '+result.join(', '));
  };
  const panels=async()=>{
    for(const [button,panel,close] of [
      ['[data-personal-notes]','#note-panel','.dialog-close'],
      ['#files-counter','#thread-files','.dialog-close'],
      ['[data-action=hermes]','#mailAssistant','#assistantClose'],
    ]) {
      await click(line+' '+button);
      await until(panel+' open',()=>visible(panel));
      assert(await page.inspect('document.querySelector('+JSON.stringify(line+' '+button)+').ariaExpanded==="true"'));
      await click(panel+' '+close);
      await until(panel+' closed',async()=>!await visible(panel));
    }
  };
  const hold=()=>{let release;state.history=new Promise(resolve=>{release=resolve;});return release;};
  await page.navigate('http://127.0.0.1:'+port+'/');
  const resume=hold();
  await click('[data-thread="archive-704"]');
  await until('Archive priority message',async()=>await visible('[data-priority-history]') && await visible('[data-personal-notes]'));
  await fit('priority');
  await panels();
  resume();
  await until('Full archive',()=>page.inspect('document.querySelectorAll("#reader details.message").length===5 && document.querySelector("#files-counter")?.textContent==="8"'));
  await fit('archive');
  await panels();
  const first=()=>page.inspect('document.querySelector("#reader details.message summary").textContent');
  const previous=await first();
  const order=await page.inspect('document.querySelector(".reader-order").value');
  await set('.reader-order',order==='oldest'?'newest':'oldest');
  await until('Reordered cards',async()=>await first()!==previous);
  await fit('reordered');
  await panels();
  // Fit the samples to the actual system font on Windows and Linux.
  for(const sample of [1,2,3,'clamped','unbroken']) {
    const [lines,clipped,clamp]=await page.inspect(`(()=>{
      const title=document.querySelector('.reader-title-line h1'), style=getComputedStyle(title);
      const sample=${JSON.stringify(sample)}, lineHeight=parseFloat(style.lineHeight);
      const words=${JSON.stringify(markedThread.subject)}.split(' ');
      title.textContent=sample==='unbroken'?'SKU'.repeat(50):words.shift();
      while(words.length && sample!=='unbroken' && title.scrollHeight<(Number(sample)||4)*lineHeight-1)
        title.textContent+=' '+words.shift();
      return [Math.round(title.getBoundingClientRect().height/lineHeight),title.scrollHeight>title.clientHeight+1,style.webkitLineClamp];
    })()`);
    assert.deepEqual([lines,clipped,clamp],[Number(sample)||3,typeof sample==='string','3'],width+'px '+sample);
    await fit('subject '+sample);
    if(screenshots) await writeFile(screenshots+'/heading-'+width+'-'+sample+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  }
  const finish=hold();
  await click('[data-pane-target="list"]');
  await set('#sourcePicker','server');
  await click('[data-thread="imap-104"]');
  await until('IMAP representative',async()=>await visible('[data-history-progress]') && await visible('#files-counter'));
  await fit('IMAP loading',actions);
  finish();
  await until('Full IMAP history',()=>page.inspect('document.querySelectorAll("#reader details.message").length===2'));
  await fit('IMAP',actions);
  assert.equal(await page.inspect('document.querySelectorAll(".reader-title-line [data-action=hermes]").length'),0);
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px mobile heading, 1–3 lines, clamping, long token, archive and IMAP history, sorting and panels');
}
async function libraryTest(page,port,width) {
  state={library:true,queries:[],explained:[],downloads:[],unexpected:[]};
  const mobile=width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set}=browserFormControls(page,mobile);
  const text=s=>page.inspect('document.querySelector('+JSON.stringify(s)+')?.textContent');
  const shot=async label=>{
    assert(await page.inspect('[...document.querySelectorAll("#mailLibrary,.lib-content,.lib-diff")].every(e=>e.scrollWidth<=e.clientWidth+1)'),label+' fits '+width);
    if(screenshots) await writeFile(screenshots+'/library-'+width+'-'+label+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  };
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('Thread visible',()=>visible('[data-thread="archive-704"]'));
  if(width===390) await page.inspect('document.documentElement.dataset.theme="light"');
  if(mobile) {
    await click('[data-thread="archive-704"]');
    await click('#files-counter');
    await click('.tf-library');
    await until('Thread scope',()=>state.queries[0]?.archive_ids?.includes(704));
    await click('#mailLibrary section > .lib-link');
  } else await click('#mailLibraryOpen');
  await until('Global scope',()=>state.queries.some(q=>!q.archive_ids));
  await set('.lib-tools [name=q]','2026');
  await until('Single result',()=>page.inspect('document.querySelectorAll(".lib-list article").length===1'));
  await click('.lib-list input');
  await set('.lib-tools [name=q]','');
  await until('Two results',()=>page.inspect('document.querySelectorAll(".lib-list article").length===2'));
  assert(await page.inspect('document.querySelector(".lib-list input").checked'));
  await click('.lib-list article:nth-child(2) input');
  assert.equal(state.downloads.length,0);
  await shot('list');
  state.stale=true;
  await click('.lib-compare');
  await until('Stale rejected',async()=>/недоступен/.test(await text('.lib-content')));
  assert.equal(state.downloads.length,0);
  await click('.lib-summary button');
  state.stale=false;
  state.replaced=true;
  await click('.lib-compare');
  await until('Same name and size but replaced original rejected',async()=>/недоступен/.test(await text('.lib-content')));
  assert.equal(state.downloads.length,0);
  await click('.lib-summary button');
  state.replaced=false;
  await click('.lib-compare');
  await until('Saved prices',async()=>/USD/.test(await text('.lib-diff')));
  assert.equal(state.downloads.length,2);
  assert.equal(state.explained.length,0);
  await shot('diff');
  await click('.lib-diff .lib-cell');
  await until('Source',async()=>await text('.lib-active')==='10');
  assert.match(await text('.lib-context'),/Опт · B2/);
  await shot('cell');
  await click('.lib-context button');
  await click('.lib-help button');
  await until('Explained',async()=>/изменилась/.test(await text('.lib-help')));
  assert.equal(state.explained.length,1);
  assert(!JSON.stringify(state.explained).includes('Секрет'));
  await set('.lib-versions select','1');
  await until('Second sheet',async()=>await text('.lib-diff .lib-cell')==='15B2 ↗');
  await click('.lib-summary button:last-child');
  await until('Swap keeps sheet',async()=>await text('.lib-diff tr td:nth-child(3) button')==='15B2 ↗');
  assert.equal(state.downloads.length,2);
  await click('.lib-version .lib-source');
  await until('Open source',async()=>await visible('.lib-return') && (await text('#reader')).includes('Тест 1'));
  await click('.lib-return');
  await until('Preserved comparison',()=>visible('.lib-cell'));
  await click('#mailLibrary .dialog-close');
  assert(!await visible('#mailLibrary'));
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px library, scoped filters, verified sources, comparison, sheet swap, cell, Hermes and return');
}
let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for(const width of [1440,390,320]) {
    const page=await browser.page();
    state={};
    try {await exerciseDirectory(page,port,width,state,screenshots);} finally {await page.close();}
  }
  for(const width of [1440,390,320]) {
    const page=await browser.page();
    try {await libraryTest(page,port,width);} finally {await page.close();}
  }
  for(const width of [320,390,430]) {
    const page=await browser.page();
    try {await mobileHeading(page,port,width);} finally {await page.close();}
  }
  for(const width of [1440,390,320,768]) {
    const page=await browser.page();
    try {await exercise(page,port,width);} finally {await page.close();}
  }
} finally {
  for(const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
