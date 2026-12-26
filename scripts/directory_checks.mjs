// Synthetic D8 routes and checks used by smoke_thread_files.mjs.
import assert from 'node:assert/strict';
import {writeFile} from 'node:fs/promises';
import {browserFormControls} from './browser_form_controls.mjs';

const person={name:'Майя Чен',email:'buyer@example.test'};
const letter={id:704,sender:'Майя Чен <buyer@example.test>',date:'2026-04-04T10:00:00Z',
  subject:'Образцы упаковки серии N-24',folder:'INBOX',status:'in_progress'};
const note={id:'a'.repeat(32),version:1,kind:'note',scope:'message',ids:[704],text:'Личный комментарий',subject:letter.subject};

export async function routeDirectory(req,path,json,state) {
  if(!state.directory) return false;
  const endpoint=path.slice('/api/workspace/'.length);
  if(!/^(contacts|projects)(\/|$)/.test(endpoint) && endpoint!=='personal') return false;
  const chunks=[];
  for await (const chunk of req) chunks.push(chunk);
  const data=chunks.length?JSON.parse(Buffer.concat(chunks)):{};
  const items=state.project?[state.project]:[];
  const card={...person,company:'',role:'',timezone:'',last_contact:letter.date,version:'old',messages:[letter],
    suggestion:{id:704,quote:'Packaging · Example / UTC+8',company:'Example',role:'Packaging',timezone:'UTC+8'}};
  switch(endpoint) {
    case 'personal':json({revision:'1',items:[note,{...note,id:'b'.repeat(32),ids:[801],text:'Не показывать'}]});break;
    case 'contacts/search':json({items:[person]});break;
    case 'contacts/detail':json({...card,...state.saved});break;
    case 'contacts/save':state.saved=data;json({...card,...data,version:'new'});break;
    case 'projects':case 'projects/related':json({items});break;
    case 'projects/save':
      if(data.name) state.project={id:'e'.repeat(32),version:1,name:data.name,count:0};
      if(data.add || data.remove) {
        assert.equal(data.version,state.project.version);
        state.project.count=data.add?1:0;state.project.version++;
      }
      json(state.project);break;
    case 'projects/search':json({items:[letter],more:false});break;
    case 'projects/detail':{
      const included=state.project.count;
      json({...state.project,revision:'view'+state.project.version,threads:included?[{...letter,ids:[704]}]:[],
        ids:included?[704]:[],tasks:included?[letter]:[],participants:included?[person]:[]});break;
    }
    case 'projects/ask':
      state.sent.push(data);
      json({items:[{text:'Предложение действительно до пятницы.',sources:[{...letter,quote:'До пятницы'}]}],count:1});
      break;
    default:throw Error(endpoint);
  }
  return true;
}

export async function exerciseDirectory(page,port,width,state,shots) {
  Object.assign(state,{directory:true,queries:[],sent:[],attached:[],unexpected:[],downloads:[]});
  const mobile=width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set}=browserFormControls(page,mobile);
  const get=s=>'document.querySelector('+JSON.stringify(s)+')';
  const text=(s='#mailDirectory')=>page.inspect(get(s)+'?.textContent');
  const section=name=>click('[data-section="'+name+'"]');
  async function shot(key) {
    assert(await page.inspect('[...document.querySelectorAll("#mailDirectory,.cd-body,.cd-content,.cd-tabs")].every(e=>e.scrollWidth<=e.clientWidth+1)'),key+' '+width);
    if(shots) await writeFile(shots+'/c4-'+width+'-'+key+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  }
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('Thread visible',()=>visible('[data-thread="archive-704"]'));
  if(width===390) await page.inspect('document.documentElement.dataset.theme="light"');
  if(mobile && !await visible('#mailContactsOpen')) await click('[data-pane-target="folders"]');
  await click('#mailContactsOpen');
  await click('.cd-person');
  await click('.cd-fill');
  assert(!state.saved);
  assert.equal(await page.inspect(get('[name=company]')+'.value'),'Example');
  await shot('contact');
  await set('.cd-profile input[name=role]','Менеджер');
  await click('.cd-profile .primary');
  await until('Contact confirmed',async()=>state.saved?.role==='Менеджер' && (await text('.cd-profile summary')).includes('Менеджер'));
  await section('Задачи');
  assert.match(await text('.cd-badge'),/В процессе/);
  await click('#mailDirectory .dialog-close');
  await click('#mailProjectsOpen');
  await set('.cd-inline [name=name]','Упаковка N-24');
  await click('.cd-inline .primary');
  await click('.cd-picker summary');
  await click('.cd-add');
  await until('Added',()=>visible('.cd-remove'));
  await shot('project');
  await section('Участники');await click('.cd-content .cd-person');
  await section('Проекты');await click('.cd-content .cd-person');
  await section('Файлы');
  await until('Restricted scope',()=>state.queries.length && visible('#mailLibrary'));
  assert.deepEqual(state.queries.at(-1).archive_ids,[704]);
  await click('#mailLibrary .dialog-close');
  await section('Заметки');
  await until('Note',()=>visible('.cd-send-note'));
  assert(!(await text()).includes('Не показывать'));
  await click('.cd-send-note');
  await click('.cd-share .primary');
  assert.equal(state.sent.length,0);
  await set('[name=question]','Когда подтвердить решение?');
  await click('.cd-ask .primary');
  await until('Answer',()=>visible('.cd-card .cd-source'));
  assert.deepEqual(state.sent[0].note,{id:note.id,version:1});
  assert(!JSON.stringify(state.sent).includes(note.text));
  await shot('hermes');
  await set('[name=question]','Уточни срок');
  await click('.cd-ask .primary');
  await until('Second answer',()=>state.sent.length===2);
  assert(!state.sent[1].note);
  assert.deepEqual(state.sent[1].previous,['Когда подтвердить решение?']);
  await click('.cd-card .cd-source');
  await until('Source',async()=>await visible('.lib-return') && (await text('#reader')).includes('Тест 4'));
  await click('.lib-return');
  await section('Ветки');await click('.cd-remove');await click('.cd-actions .cd-remove');
  await until('Unlinked',async()=>state.project.count===0 && (await text()).includes('Пока нет веток'));
  await section('Hermes');assert(!await visible('.cd-ask'));
  assert(!(await text()).includes('До пятницы'));
  await click('#mailDirectory .dialog-close');
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px contact, signature confirmation, project links, tasks, files, private notes and scoped chat');
}
