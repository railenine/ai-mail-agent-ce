// Opt in with node scripts/smoke_workspace_tabs.mjs /path/to/chrome --large.
// Fixed synthetic workload. Keep timing diagnostics out of CI assertions.
import assert from 'node:assert/strict';

export const large = 'Product ABC-123 | Dock 1 | Shipment received\n'.repeat(12000) +
  '> Original quoted fixture\n> Contact warehouse\n';

export async function mockJob(req,path,json,state) {
  if (path === '/mail-chat/history') { json({items:[],before:null}); return true; }
  const post = path === '/mail-chat/jobs';
  if (!post && path !== '/mail-chat/jobs/perf' && !path.startsWith('/compose/')) return false;
  let input='';
  for await (const chunk of req) input+=chunk;
  if (path === '/compose/open') {
    state.draft = {...JSON.parse(input),id:'draft',status:'draft',version:1,subject:'Case',
      body:'',to:['author@example.test'],cc:[],bcc:[],attachments:[],attachment_ids:[]};
    json(state.draft);
  } else if (path==='/compose/draft') {
    if (input) Object.assign(state.draft,JSON.parse(input),{version:state.draft.version+1});
    json(state.draft);
  } else if (path.startsWith('/compose/')) return false;
  else {
    if (post) state.job={id:'perf',context:JSON.parse(input),status:'running',progress:'Working'};
    if (req.method==='DELETE') state.job.status='cancelled';
    json(state.job);
  }
  return true;
}

export async function benchmark({page,width,state,streams,until,visible,click,set,current,list,gesture,size}) {
  const mobile = width<=700;
  await page.command('Performance.enable',{timeDomain:'threadTicks'});
  const metrics = async()=>Object.fromEntries((await page.command('Performance.getMetrics')).metrics.map(m=>[m.name,m.value]));
  const letter = "#reader details.message[open][data-active-mail] .letter";
  const verifyText = async id=>{
    const expected = 'Synthetic body '+id+'\n'+large.split('\n>')[0];
    const actual = await page.inspect(`document.querySelector('${letter} > .letter-body').textContent`);
    assert(actual === expected,'Large letter body changed');
    assert(await page.inspect(`document.querySelector('${letter} details.quote:not([open])').textContent.includes('Contact warehouse')`));
  };
  const select = id => page.inspect(`(async()=>{
    const button=[...document.querySelectorAll('.mail-tab [role=tab]')].find(t=>t.textContent.includes('Case ${id}'));
    const start=performance.now();
    button.click();
    await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
    return performance.now()-start;
  })()`);
  const median = v=>{
    const sorted = v.slice().sort((a,b)=>a-b);
    const mid = Math.floor(v.length/2);
    return v.length%2 ? sorted[mid] : (sorted[mid-1]+sorted[mid])/2;
  };
  const measure = async tabs=>{
    await select(700);
    await current(700);
    await select(701);
    await current(701);
    const start=await metrics();
    const samples=[];
    for (let i=0;i<16;i++) {
      const id=700+i%2;
      samples.push(await select(id));
      assert(await page.inspect(`document.querySelector('#reader details.message[open][data-active-mail] .letter')?.textContent.includes('Synthetic body ${id}')`));
    }
    const end=await metrics();
    console.log(JSON.stringify({width,tabs,bytes:large.length,medianMs:median(samples),worstMs:Math.max(...samples),
      mainCpuMs:(end.TaskDuration-start.TaskDuration)*1000/samples.length,
      jsCpuMs:(end.ScriptDuration-start.ScriptDuration)*1000/samples.length,
      fetches:state.fetches,streams:state.connections}));
  };
  await size(1);
  await verifyText(700);
  assert.equal(state.connections,1);
  await list();
  for(let id=701;id<=714;id++){
    if(mobile) await click('.bulk-entry:has([data-thread="archive-'+id+'"]) [data-bulk=menu]');
    else await gesture(id,'middle');
    if(mobile) await click('[data-thread-command=background]');
    if(id===701 || id===714){
      await size(id-699);
      await measure(id-699);
      await list();
    }
  }
  assert.deepEqual(state.fetches,[700,701]);
  assert.equal(state.connections,1);
  await select(701);
  await current(701);
  await verifyText(701);
  await page.inspect("document.querySelector('#reader').scrollTop=16000");
  await until('scroll',()=>page.inspect("document.querySelector('#reader').scrollTop>15800"));
  await select(700);
  await current(700);
  await select(701);
  await current(701);
  await until('restored',()=>page.inspect("Math.abs(document.querySelector('#reader').scrollTop-16000)<10"));
  await click('#reader .reader-title-line [data-action=hermes]');
  await set('#assistantInstruction','Check shipment');
  await click('#assistantRun');
  await until('running',()=>visible('#assistantStop'));
  state.holdList=true;
  state.arrived=true;
  try {
    for(const stream of streams) stream.write('event: sync\ndata: {"revision":"updated"}\n\n');
    await until('held sync',()=>!!state.releaseList);
    await click('#assistantStop');
    await until('cancelled',()=>state.job?.status==='cancelled');
    await click('#assistantClose');
    await click('#reader details.message[open] [data-compose-mode=reply]');
    await click('.compose-editor');
    await page.command('Input.insertText',{text:'Hello'});
    await until('input',()=>page.inspect("document.querySelector('.compose-editor').innerText.includes('Hello')"));
  }finally{
    state.holdList=false;
    state.releaseList?.();
  }
  await until('background reply',()=>page.inspect("document.querySelector('.mail-tab .thread-arrival')!==null"));
  assert(await page.inspect("document.querySelector('.compose-editor').innerText.includes('Hello')"));
  assert.equal(state.connections,1);
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px single stream, editor input and Hermes cancellation while sync waits');
}
