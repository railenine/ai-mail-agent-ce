// The reader owns the single message cache, read queue and live connection.
// Tabs only carry addresses, labels and reading positions.
window.createMailTabs = function (host) {
  const view = window.createMailTabsView({icon: host.icon, action, personalTitle:host.personalTitle});
  const settings = () => window.mailTabSettings?.() ?? {};
  const enabled = () => settings().tabsEnabled !== false;
  const owner = document.querySelector('meta[name="mail-draft-scope"]')?.content;
  let storageKey, pinKey, pins = [], tabs = [], closed = [], visits = [], position = -1;
  let active, attached, pending, serial = 0, restoring, lastClick = {};
  const current = () => tabs.find(t => t.key === active);
  const number = n => Number.isSafeInteger(n) && n > 0;
  const string = s => typeof s === 'string' && s.length < 4096;
  function valid(r) {
    return r && string(r.folder) && ['folder','agent','search','linked','favorite','flag'].includes(r.kind) &&
      (r.source === 'archive' ? number(r.id) : r.source === 'imap' && number(r.epoch) && number(r.id) &&
        r.epoch <= 4294967295 && r.id <= 4294967295) && (!r.agent || number(r.agent));
  }
  function address(row) {
    if (row.tabRoute) return row.tabRoute;
    const source = row.archived || row.agentSource ? 'archive' : 'imap';
    const kind = row.searchHit ? 'search' : row.globalFavorite ? 'favorite' : row.linked ? 'linked' :
      row.agentSource ? 'agent' : 'folder';
    const r = {source, kind, folder:row.source?.path ?? row.searchHit?.folder ?? '',
      agent:row.agentSource?.folderId, epoch:row.source?.uid_validity,
      inFolder:!!row.source && !!row.archived,
      id:source==='archive' ? row.archiveAnchor ?? row.agentSource?.anchorId : Number(row.source?.uids?.split(',').at(-1))};
    return valid(r) ? r : null;
  }
  const scope = r => JSON.stringify([r.kind,r.source,r.folder,r.agent,!!r.inFolder,r.source === 'imap' ? r.epoch : null]);
  function matches(r,row) {
    const candidate = address(row);
    if (!candidate || scope(r) !== scope(candidate)) return false;
    return candidate.id === r.id || (r.kind === 'folder' && (r.source === 'archive' ?
      row.localArchiveIds?.includes(r.id) : row.source.uids.split(',').includes(String(r.id))));
  }
  function save() {
    if (!storageKey) return;
    try {
      if (!enabled() || settings().tabsRestore === false) sessionStorage.removeItem(storageKey);
      else {
        const link = ({key,route,title,pin,preview,scroll,order,focus,opened}) =>
          ({key,route,title,pin,preview,scroll,order,focus,opened});
        sessionStorage.setItem(storageKey,JSON.stringify({tabs:tabs.map(link),active,
          closed:closed.map(link),visits:visits.map(link),position}));
      }
    } catch { /* Storage restrictions should never prevent navigation. */ }
  }
  // These references belong only to open tabs in this document. Never copy
  // a reader into visits, closed tabs or browser storage.
  const readers = new Map();
  function draw() {
    for (const tab of readers.keys()) if (!tabs.includes(tab)) readers.delete(tab);
    view.render({tabs,active,closed,visits,position,settings:settings()});
  }
  function update() { save(); draw(); }
  function account(id) {
    const key = owner && id ? 'mail.tabs.v1.'+JSON.stringify([owner,id]) : null;
    if (storageKey === key) return;
    reset();
    storageKey = key;
    pinKey = key && 'mail.folderPins.v1.'+id;
    if (!key) return;
    try {
      const data = JSON.parse(localStorage.getItem(pinKey) || '[]');
      if (Array.isArray(data)) pins = data.filter(valid);
      if (enabled() && settings().tabsRestore !== false) {
        const saved = JSON.parse(sessionStorage.getItem(key) || '{}');
        const read = list => Array.isArray(list) ? list.filter(t => valid(t?.route) && string(t.title) &&
          typeof t.key === 'string' && /^t\d+$/.test(t.key)).map(t => {
            serial = Math.max(serial,Number(t.key.slice(1)));
            return {key:t.key,route:t.route,title:t.title,folder:t.route.folder,source:t.route.source,
              pin:!!t.pin,preview:!!t.preview,order:t.order,scroll:Number(t.scroll)||0,
              focus:t.focus,opened:Array.isArray(t.opened) ? t.opened : []};
          }) : [];
        tabs = read(saved.tabs);
        closed = read(saved.closed);
        visits = read(saved.visits);
        position = visits[saved.position] ? saved.position : visits.length-1;
        if (!host.deepLink) restoring = tabs.find(t => t.key === saved.active);
      }
    } catch { /* Ignore obsolete or damaged browser state. */ }
    draw();
  }
  function reset() {
    clearTimeout(hold);
    held=false;
    press=null;
    lastClick = {};
    if (menu.matches(':popover-open')) menu.hidePopover();
    menu.replaceChildren();
    pinKey = storageKey = active = attached = pending = restoring = undefined;
    pins = []; tabs = []; closed = []; visits = []; position = -1;
    view.clearUnavailable();
    draw();
  }
  function capture() {
    const tab = current();
    if (!tab || attached !== host.current() || !attached) return;
    Object.assign(tab,host.capture(attached));
    if (visits[position]?.key === active) visits[position] = {...tab};
  }
  window.addEventListener('pagehide',()=>{capture(); save();});
  function browsing(row) {
    const tab = current();
    if (!tab || !row || !matches(tab.route,row)) return false;
    pending = restoring = undefined;
    attached = row;
    return true;
  }
  function detach() {
    if (!active && !pending) return;
    capture();
    active = attached = pending = undefined;
    view.clearUnavailable();
    update();
  }
  function failure(tab) {
    if (tab !== current()) return;
    view.unavailable('Переписка недоступна','Письмо могло переместиться или состав ветки изменился.',[
      {label:'Повторить',run:()=>activate(tab)},
      {label:'Найти в почте',run:()=>host.search(tab.title)},
      {label:'Закрыть вкладку',run:()=>action('close',tab.key)}
    ]);
  }
  async function activate(tab,row,index,automatic=false) {
    capture();
    restoring = attached = undefined;
    const token = pending = {};
    active = tab.key;
    tab.unread = false;
    if (tab.status === 'ready') tab.status = '';
    if (index != null) position = index;
    else if (visits[position]?.key !== active) {
      visits.splice(position+1);
      visits.push({...tab});
      if (visits.length>100) visits.shift();
      position = visits.length-1;
    }
    view.clearUnavailable();
    update();
    const validRequest = () => pending === token && tab === current();
    const ok = await host.open(tab,row,validRequest,automatic,readers.get(tab));
    if (!validRequest()) return;
    pending = undefined;
    if (!ok) failure(tab);
    else attached = host.current();
  }
  function open(row,{background=false,keep=false,click=false}={}) {
    const route = address(row);
    if (!enabled() || !route) return false;
    restoring = undefined;
    const now = performance.now();
    const twice = click && lastClick.row === row && now-lastClick.time < 500;
    if (click) lastClick = {row,time:now};
    let tab = tabs.find(t => matches(t.route,row));
    const prefs = settings(), fresh = prefs.tabsTarget === 'new';
    const passive = background || (!tab && fresh && prefs.tabsActivate === false && !!current() && !keep && !twice);
    if (!tab) {
      const replace = !passive && !keep && !fresh;
      const preview = replace && prefs.tabsPreview !== false;
      const old = replace && (preview ? tabs.find(t=>t.preview) : current());
      tab = {route,key:'t'+(++serial),folder:route.folder,source:route.source,title:row.subject || 'Без темы',
        preview,pin:false,unread:row.unread,status:row.hasDraft?'draft':'',count:row.messageCount};
      if (old && !old.pin && !old.status) {
        capture();
        tabs.splice(tabs.indexOf(old),1,tab);
      } else {
        if (old) old.preview = false;
        tabs.push(tab);
      }
    }
    if (keep || twice || passive) tab.preview = false;
    if (passive) update();
    else void activate(tab,row);
    return true;
  }
  function close(items) {
    capture();
    const old = current(), at = tabs.indexOf(old);
    tabs = tabs.filter(t=>!items.includes(t));
    closed = [...items.slice().reverse(),...closed].slice(0,30);
    if (items.includes(old)) {
      detach();
      const recent = visits.slice(0,position).reverse().find(v=>tabs.some(t=>t.key===v.key));
      const next = tabs.find(t=>t.key===recent?.key) ?? tabs[Math.min(at,tabs.length-1)];
      if (next) return activate(next,null,null,true);
      host.empty();
    }
    update();
  }
  function action(name,key,arg) {
    const tab = tabs.find(t=>t.key === key);
    const at = tabs.indexOf(tab);
    if (name === 'compose') return host.compose();
    if (['step','history','closed','restore'].includes(name)) {
      const history = name === 'step' || name === 'history';
      const index = name === 'step' ? position+arg : name === 'restore' ? 0 : arg;
      const target = (history ? visits : closed)[index];
      if (!target) return;
      capture();
      const same = t => t.key===target.key || (scope(t.route)===scope(target.route) && t.route.id===target.route.id);
      const item = tabs.find(same) || {...target,preview:false};
      if (history) {
        const {scroll,focus,opened,order} = target;
        Object.assign(item,{scroll,focus,opened,order});
        visits[index] = {...target,key:item.key};
      }
      if (!tabs.includes(item)) tabs.splice(item.pin?0:tabs.length,0,item);
      closed = closed.filter(t=>!same(t));
      return activate(item,null,history ? index : undefined);
    }
    if (name === 'all') return close(tabs.filter(t=>!t.pin));
    if (!tab) return;
    if (name === 'activate') return activate(tab);
    if (name === 'close') return close([tab]);
    if (name === 'others' || name === 'after') return close(tabs.filter((t,i)=>!t.pin && t!==tab && (name==='others' || i>at)));
    if (name === 'keep') tab.preview = false;
    if (name === 'pin') {
      tabs.splice(at,1);
      tab.preview = false;
      tab.pin = !tab.pin;
      tabs.splice(tabs.filter(t=>t.pin).length,0,tab);
    }
    if (['left','right','move'].includes(name)) {
      const dest = name==='move' ? tabs.findIndex(t=>t.key===arg) : at+(name==='left'?-1:1);
      if (tabs[dest]?.pin === tab.pin) tabs.splice(dest,0,...tabs.splice(at,1));
    }
    update();
  }
  function observe(rows,initial=false) {
    if (!enabled()) return;
    let changed = false;
    for (const t of tabs) {
      const row = rows.find(row=>matches(t.route,row));
      if (!row) continue;
      const status = t.status && t.status !== 'draft' ? t.status : row.hasDraft ? 'draft' : '';
      if (t.title !== row.subject || t.count !== row.messageCount || t.status !== status ||
          (t !== current() && t.unread !== row.unread)) {
        changed = true;
        Object.assign(t,{title:row.subject,count:row.messageCount,status,
          unread:t !== current() && row.unread});
      }
    }
    if (initial && restoring) {
      const tab = restoring;
      restoring = undefined;
      void activate(tab,null,null,true);
    } else if (changed) update();
  }
  function status(field,id,value) {
    if (!id) return;
    for (const t of tabs) {
      if (field==='sources' ? !t.sources?.includes(id) : t[field]!==id) continue;
      t.status = value;
      if (value) t.preview = false;
    }
    draw();
  }
  function rendered(row,assistant,sources) {
    const t = current();
    if (!t || !row || !matches(t.route,row)) return;
    if (row.archived && row.messages?.length && !row.loadingHistory && !row.partial && !row.groupPage?.cursor) {
      readers.delete(t);
      readers.set(t,row);
      if (readers.size > 15) readers.delete(readers.keys().next().value);
    }
    attached = row;
    t.assistant = assistant;
    t.sources = sources;
    if (row.hasDraft && !t.status) { t.status='draft'; t.preview=false; update(); }
  }
  function pinIndex(row) { return pins.findIndex(r=>matches(r,row)); }
  function sort(rows) {
    if (!pins.length) return rows;
    const top = [], rest = [];
    for (const row of rows) {
      const at = pinIndex(row);
      if (at < 0) rest.push(row);
      else top.push([at,row]);
    }
    return top.sort((a,b)=>a[0]-b[0]).map(pair=>pair[1]).concat(rest);
  }
  const menu = document.createElement('div');
  menu.className='thread-tab-menu';
  menu.popover='auto';
  document.body.append(menu);
  // A sync replaces row objects. Re-resolve the original message in the
  // same source, folder and UID epoch before opening a menu or using it.
  function refreshed(row,route) {
    const next = host.find(row.id);
    return next && route && matches(route,next) ? next : null;
  }
  function options(row,x,y) {
    const route = address(row);
    if (!route) return false;
    const index = pinIndex(row);
    menu.replaceChildren();
    function add(name,label,run) {
      const button = document.createElement('button');
      button.type='button';
      button.dataset.threadCommand=name;
      button.textContent=label;
      button.addEventListener('click',()=>{
        menu.hidePopover();
        const currentRow = refreshed(row,route);
        if (currentRow) run(currentRow);
      });
      menu.append(button);
    }
    if (enabled()) {
      add('keep','Открыть в постоянной вкладке',item=>open(item,{keep:true}));
      add('background','Открыть в фоновой вкладке',item=>open(item,{background:true}));
    }
    if (host.peek) add('peek','Быстрый просмотр',host.peek);
    if (host.move?.(row)) add('move','Переместить…',item=>host.move(item,true));
    if (route.kind==='folder' || route.kind==='agent') {
      function change(dest) {
        const at = pinIndex(row);
        if (at>=0) pins.splice(at,1);
        if (dest>=0) pins.splice(dest,0,route);
        try { if (pinKey) localStorage.setItem(pinKey,JSON.stringify(pins)); } catch {}
        host.list();
      }
      add('pin',index<0?'Закрепить в папке':'Открепить в папке',()=>change(index<0?0:-1));
      if (index>=0) {
        const same = pins.map((r,i)=>scope(r)===scope(route)?i:-1).filter(i=>i>=0);
        const pos = same.indexOf(index);
        if (pos>0) add('up','Поднять выше',()=>change(same[pos-1]));
        if (pos+1<same.length) add('down','Опустить ниже',()=>change(same[pos+1]));
      }
    }
    host.planner?.options(row,add);
    if (host.rename) add('rename','Личное название',host.rename);
    // Capture the exact letter before a new reply can replace the row's anchor.
    const unread = host.unread?.(row);
    if (unread) add('unread','Отметить непрочитанным',unread);
    const trash = host.trash?.(row);
    if (trash) add('delete','Удалить письмо',trash);
    if (!menu.childElementCount) return false;
    menu.showPopover();
    menu.style.left=Math.max(6,Math.min(x,innerWidth-menu.offsetWidth-6))+'px';
    menu.style.top=Math.max(6,Math.min(y,innerHeight-menu.offsetHeight-6))+'px';
    menu.firstChild.focus({preventScroll:true});
    return true;
  }
  const rows = document.getElementById('rows');
  const target = e => host.find(e.target.closest('[data-thread]')?.dataset.thread);
  let hold, press, held=false;
  function showHeldMenu() {
    clearTimeout(hold);
    if (!press || held) return;
    // Never let release turn a long press into a tap on a replacement row.
    held=true;
    if (document.querySelector('#moveDialog[open]')) return;
    const item=refreshed(press.row,press.route);
    if (item && !host.held?.(item,press.x,press.y)) options(item,press.x,press.y);
  }
  rows.addEventListener('contextmenu',e=>{
    if (e.defaultPrevented) return;
    if (press && (e.pointerType==='touch' || e.sourceCapabilities?.firesTouchEvents)) {
      e.preventDefault();
      showHeldMenu();
      return;
    }
    const row=target(e);
    if (!row) return;
    clearTimeout(hold);
    const rect=e.target.getBoundingClientRect();
    if (options(row,e.clientX||rect.left,e.clientY||rect.bottom)) e.preventDefault();
  });
  // A removed touch target can deliver subsequent events outside #rows.
  // A new physical press (including on the menu) always starts a new gesture.
  document.addEventListener('pointerdown',e=>{
    clearTimeout(hold);
    held=false;
    press=null;
    if (e.pointerType!=='touch' || !e.isPrimary || !rows.contains(e.target)) return;
    const row=target(e);
    const route=row && address(row);
    if (!route) return;
    press={row,route,id:e.pointerId,x:e.clientX,y:e.clientY};
    hold=setTimeout(showHeldMenu,480);
  },true);
  document.addEventListener('pointermove',e=>{
    if (press?.id===e.pointerId && Math.hypot(e.clientX-press.x,e.clientY-press.y)>10) {
      clearTimeout(hold);
      press=null;
    }
  },true);
  for (const name of ['pointerup','pointercancel','dragstart']) document.addEventListener(name,()=>{
    clearTimeout(hold);
  },true);
  document.addEventListener('touchend',e=>{
    if (held && e.cancelable) e.preventDefault();
  },{capture:true,passive:false});
  document.addEventListener('click',e=>{
    if (held && e.detail>0) { held=false; e.preventDefault(); e.stopImmediatePropagation(); }
  },true);
  rows.addEventListener('mousedown',e=>{if(enabled() && e.button===1 && target(e)) e.preventDefault();});
  rows.addEventListener('auxclick',e=>{
    const row=target(e);
    if(e.button===1 && row && open(row,{background:true})) e.preventDefault();
  });
  window.addEventListener('mail-tab-settings',()=>{
    if (!enabled()) { tabs=[]; visits=[]; closed=[]; position=-1; detach(); restoring=undefined; }
    update();
  });
  window.addEventListener('mail-assistant-state',({detail})=>status('assistant',detail.key,detail.state));
  window.addEventListener('mail-outgoing-state',({detail})=>status('sources',detail.source,detail.state));
  draw();
  return {open,options,sort,pinIndex,observe,account,reset,detach,browsing,rendered,capture,draw,
    matches,cachedRows:()=>readers.values(),forgetReaders:()=>readers.clear()};
};
