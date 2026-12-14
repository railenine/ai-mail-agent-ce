import {setTimeout as delay} from 'node:timers/promises';

// Exercise actual mouse/touch targets, including dialogs with scrolling content.
export function browserFormControls(page, mobile) {
  const el=s=>'document.querySelector('+JSON.stringify(s)+')';
  const visible=s=>page.inspect(el(s)+'?.checkVisibility()');
  async function until(label,check) {
    for(let i=0;i<200;i++) {
      try { if(await check()) return; }
      catch(error) { if(error.message !== 'DevTools command failed') throw error; }
      await delay(65);
    }
    throw Error(label+' '+await page.inspect('document.body.innerText.slice(-1100)'));
  }
  async function click(s) {
    await until(s,()=>visible(s));
    let point;
    await until('Reachable control '+s, async () => {
      // Refreshes can replace a visible row between scrolling and hit testing.
      point = await page.inspect(`(async()=>{
        const element = ${el(s)};
        if (!element) return null;
        element.scrollIntoView({block:'center',behavior:'instant'});
        await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
        if (!element.isConnected) return null;
        const box = element.getBoundingClientRect(), x = box.x + box.width/2, y = box.y + box.height/2;
        return element.contains(document.elementFromPoint(x,y)) ? {x,y} : null;
      })()`);
      return point;
    });
    const {x,y} = point;
    if(mobile) {
      await page.command('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x,y}]});
      await page.command('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
    } else for(const type of ['mousePressed','mouseReleased']) await page.command('Input.dispatchMouseEvent',{type,x,y,button:'left',clickCount:1});
  }
  async function set(s,v) {
    await until(s,()=>visible(s));
    await page.inspect(`(()=>{const e=${el(s)};e.value=${JSON.stringify(v)};for(const t of ['input','change'])e.dispatchEvent(new Event(t,{bubbles:true}));})()`);
  }
  return {until, click, set, visible};
}
