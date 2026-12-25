// node scripts/smoke_workspace_folds.mjs /path/to/chromium [python]
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const raw = `<p>Поставку подтверждаю.</p>
<pre>Code\n\n\n    indented</pre>
<table><tr><th>Товар</th><th>Количество</th></tr><tr><td>Model N-24</td><td>72</td></tr></table>
<p>С уважением,</p><table><tr><td>Ирина Петрова</td><td>Руководитель отдела</td></tr>
<tr><td>Телефон</td><td>+7 (000) 555-01-23</td></tr>
<tr><td>E-mail</td><td><a href="mailto:contact@example.test">contact@example.test</a></td></tr>
<tr><td>Сайт</td><td><a href="https://office.example.test">office.example.test</a></td></tr></table>
<div class="gmail_quote"><div class="gmail_attr">On Monday, Sender wrote:</div>
<blockquote>Предыдущий срок доставки.<blockquote>Первое предложение.</blockquote></blockquote></div>`;
function formatMail(html) {
  return JSON.parse(execFileSync(process.argv[3] || 'python', [
    '-X', 'utf8', '-c', 'import sys; from src.mail.html_preview import format_mail_html; print(format_mail_html(sys.stdin.read()).model_dump_json())',
  ], {cwd:new URL('../', import.meta.url), input:html, encoding:'utf8'}));
}
const formatted = formatMail(raw);
const emptyHtml = '\n    <div><p><span>&nbsp;</span></p><p><br></p></div>\n';
const spacedHtml = formatMail(emptyHtml.repeat(3)+'<p>Visible start\n       soft wrap<br>Second line</p>'+emptyHtml.repeat(3)+
  '<div>New paragraph</div>'+emptyHtml.repeat(3)+'<blockquote>Old text</blockquote>'+emptyHtml.repeat(3));
const spacedPlain = '\n'.repeat(7)+'Visible start\nSecond line'+'\n'.repeat(9)+'New paragraph'+'\n'.repeat(7)+'> Old text'+'\n'.repeat(7);
const plain = ['From: Sender <sender@example.test>', 'Sent: Monday, 5 January 2026', 'To: Me <test@example.test>',
  '> Согласован ли срок?', 'Отвечаю по сроку — в пятницу.', '>> Какой вариант нужен?', 'Берём вариант Б.'].join('\n');
const outlook = ['Перенос подтверждён.', '', 'От: Отправитель <sender@example.test>', 'Дата: 05.01.2026',
  'Кому: test@example.test', 'Тема: Старый вопрос', 'Какой срок был раньше?'].join('\n');
const chinese = formatMail(`
  <div>New shipping date</div>
  <div><div><br></div><div>-------- 原始邮件 --------</div>
    <div>发件人：Sender &lt;sender@example.test&gt;<br>收件人：owner@example.test<br>
    日　期：2026-03-16<br>主　题：Previous shipment</div>
    <div>Previous delivery date</div>
  </div>
  <blockquote>First quoted question</blockquote>
  <p>Inline answer about delivery</p>
  <table><tr><th>SKU</th><th>Qty</th></tr><tr><td>Model N-25</td><td>42</td></tr></table>
  <blockquote>Second quoted question</blockquote>`);
const nestedText = [
  'Current reply', 'a@example.test писал(а) 09.12.2026 10:12:',
  '> Reply one', '> On 8 Dec 2026 B wrote:', '>> Reply two',
  '>>> Reply three', '> End of reply one', 'My inline reply',
].join('\n');
const nestedHtml = formatMail(`
  <p>Current reply</p>
  <blockquote style="border-left: 5px solid lime; margin-left: 40px">Reply one
    <blockquote style="border-left: 4px solid magenta">Reply two
      <blockquote>Reply three</blockquote>
    </blockquote>End of reply one
  </blockquote><p>My inline reply</p>`);
function chineseOriginal(from, to, day, paragraph) {
  return `<div><div>-------- 原始邮件 --------</div>
    <div>发件人: ${from}@example.test<br>日期: 2026-03-${day} 10:00<br>
      收件人: ${to}@example.test<br>主题: Re: Shipment</div><div>${paragraph}</div></div>`;
}
const flatChinese = formatMail('<p>Current reply</p><p>My inline reply</p>' +
  chineseOriginal('alice', 'bob', 16, 'Reply one') +
  chineseOriginal('bob', 'alice', 15, 'Reply two') +
  chineseOriginal('alice', 'bob', 14, 'Reply three'));
const interleaved = formatMail('<p>Latest message</p>' +
  chineseOriginal('alice', 'bob', 16, 'Reply one') + '<p>Inline between replies</p>' +
  chineseOriginal('bob', 'alice', 15, 'Reply two') + '<table><tr><td>Updated quote table</td></tr></table>' +
  chineseOriginal('alice', 'bob', 14, 'Reply three'));
const messages = [
  {archive_id:31, subject:'Поставка', formatted, body_text:'Поставку подтверждаю.'},
  {archive_id:32, subject:'Ответы по пунктам', body_text:plain},
  {archive_id:33, subject:'Перенос', body_text:outlook},
  {archive_id:34, subject:'HTML spacing', formatted:spacedHtml, attachments:['report.png']},
  {archive_id:35, subject:'Plain spacing', body_text:spacedPlain, attachments:['report.png']},
  {archive_id:36, subject:'Chinese quoted history', formatted:chinese},
  {archive_id:37, subject:'Nested text', body_text:nestedText},
  {archive_id:38, subject:'Nested HTML', formatted:nestedHtml},
  {archive_id:39, subject:'Sibling Chinese originals', formatted:flatChinese},
  {archive_id:40, subject:'Interleaved originals', formatted:interleaved},
  {archive_id:41, subject:'Plain Outlook history', body_text:[
    'Current reply', 'My inline reply', '=== Пересылаемое сообщение ===',
    'Отправитель: A', '發件時間：Monday', 'To: B', 'Reply one',
    'From: B', 'Date: Sunday', 'To: C', 'Reply two',
    'From: C', 'Date: Saturday', 'To: A', 'Reply three',
  ].join('\n')},
  {archive_id:42, subject:'Sender quote decoration', formatted:formatMail(
    '<p>Current reply</p><div class="gmail_quote" style="border-left:5px solid lime;margin-left:40px">' +
    '<div>On 8 Dec 2026 B wrote:</div><p>Previous reply</p></div>')},
  {archive_id:43, subject:'Mixed-language plain original', body_text:[
    'Latest answer', '-------- 原始邮件 --------', 'From: A <a@example.test>', 'Дата: 2026-03-16',
    '收件人：b@example.test', '主　题：Older shipment', 'Previous answer in full',
    '2026年3月15日', 'B <b@example.test> 写道：', 'Older answer in full',
    '> Earliest detail', 'Continuation of older answer',
  ].join('\n')},
  {archive_id:44, subject:'Large plain report', body_text:Array.from({length:1800},
    (_, i) => 'Shipment '+i+' with numbered items <sample> and totals').join('\n')},
].map(item => ({...item, id:item.archive_id, uid:item.archive_id, folder:'INBOX',
  received_at:'2026-01-10T09:00:00Z', sender:'sender@example.test', to:['test@example.test'], cc:[],
  unread:false, attachments:item.attachments || []}));

// Text bounds expose blank lines inside one text node as well as gaps between HTML blocks.
function measureSpacing() {
  const card = document.querySelector('#reader details.message[open]');
  const letter = card.querySelector('.letter');
  function boundsOf(text) {
    const walker = document.createTreeWalker(letter, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const start = walker.currentNode.data.indexOf(text);
      if (start < 0) continue;
      const range = document.createRange();
      range.setStart(walker.currentNode, start);
      range.setEnd(walker.currentNode, start + text.length);
      return range.getBoundingClientRect();
    }
    throw Error('Missing fixture text: '+text);
  }
  const headers = card.querySelector('.message-headers').getBoundingClientRect();
  const first = boundsOf('Visible start'), second = boundsOf('Second line'), last = boundsOf('New paragraph');
  const quote = letter.querySelector('details > summary').getBoundingClientRect();
  const attachment = letter.querySelector('.attachment').getBoundingClientRect();
  const softWrap = letter.querySelector('.mail-content') ? Math.round(boundsOf('soft wrap').top - first.top) : null;
  return {
    softWrap,
    beforeFirst:Math.round(first.top - headers.bottom),
    singleBreak:Math.round(second.top - first.top),
    betweenParagraphs:Math.round(last.top - second.bottom),
    beforeQuote:Math.round(quote.top - last.bottom),
    beforeAttachment:Math.round(attachment.top - quote.bottom),
  };
}

const streams = new Set();
const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  const json = (body, status=200) => {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(body));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html', css:'text/css', js:'text/javascript', svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200, {'Content-Type':type+'; charset=utf-8'});
    return res.end(await readFile(new URL('..'+file, import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type':'text/event-stream'});
    res.write(': fixture\n\n');
    streams.add(res);
    res.on('close', () => streams.delete(res));
    return;
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled:true, reader_account_context:'fold-fixture',
    archive:{state:'ready', messages_archived:messages.length}, folders:[{path:'INBOX', kind:'inbox', selectable:true,
    delimiter:'/', archive_ready:true, unread_count:0, imap_unread_count:0}]});
  if (pathname.endsWith('/folders/threads')) return json({archived:true, uid_validity:7, scanned:messages.length, total:messages.length,
    has_more:false, threads:messages.map(({archive_id, subject, received_at, sender, uid}) =>
      ({archive_id, subject, received_at, sender, folder:'INBOX', uids:[uid], archive_ids:[archive_id], message_count:1}))});
  if (pathname.endsWith('/archive/thread')) {
    const message = messages.find(item => item.archive_id === Number(searchParams.get('email_id')));
    return json({messages:[message], partial:false});
  }
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  return json({}, 404);
});

let browser;
try {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome, port, {width:1440, height:900}, 12000);
  for (const width of [1440, 390]) {
    const page = await browser.page();
    const mobile = width === 390;
    const {until, click, visible} = browserFormControls(page, mobile);
    const letter = '#reader details.message[open] .letter';
    const contact = letter+' details.mail-signature';
    const quote = letter+' details.mail-quote';
    const body = () => page.inspect('document.querySelector('+JSON.stringify(letter)+')?.innerText || ""');
    try {
      await page.command('Emulation.setDeviceMetricsOverride', {width, height:900, deviceScaleFactor:1, mobile});
      await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
      await page.navigate('http://127.0.0.1:'+port+'/');
      await click('[data-thread="archive-31"]');
      await until('Signature and previous mail independently collapsed',
        async () => await visible(contact+':not([open]) > summary') && await visible(quote+':not([open]) > summary'));
      assert.match(await body(), /Поставку подтверждаю/);
      assert.match(await body(), /Model N-24/);
      assert(await visible(letter+' table th'), 'Business table header remains visible');
      assert.equal(await page.inspect('document.querySelector('+JSON.stringify(letter+' pre')+').textContent'), 'Code\n\n\n    indented');
      assert.match(await page.inspect('getComputedStyle(document.querySelector('+JSON.stringify(letter+' pre')+')).whiteSpace'), /^pre/);
      assert.doesNotMatch(await body(), /contact@example\.test|Предыдущий срок доставки/);
      await click(contact+' > summary');
      assert.match(await body(), /contact@example\.test/);
      await click(contact+' > summary');
      await click(quote+' > summary');
      // Some senders put a blockquote inside a separate quoted-history container.
      const nested = quote+'[open] details.mail-quote:not([open]) > summary';
      for (let level = 0; level < 2 && await visible(nested); level++) await click(nested);
      assert.match(await body(), /Предыдущий срок доставки/);
      assert.match(await body(), /Первое предложение/);
      assert.doesNotMatch(await body(), /contact@example\.test/);
      if (mobile) await click('[data-pane-target=list]');
      await click('[data-thread="archive-32"]');
      await until('Inline answers are visible', async () => (await body()).includes('Берём вариант Б.'));
      assert.match(await body(), /Отвечаю по сроку/);
      assert.doesNotMatch(await body(), /Согласован ли срок|Какой вариант нужен/);
      assert.equal(await page.inspect('document.querySelectorAll('+JSON.stringify(letter+' details:not([open])')+').length'), 2);
      await click(letter+' details:not([open]) > summary');
      assert.match(await body(), /Согласован ли срок/);
      if (mobile) await click('[data-pane-target=list]');
      await click('[data-thread="archive-33"]');
      await until('Russian Outlook message loaded', async () => (await body()).includes('Перенос подтверждён.'));
      assert.doesNotMatch(await body(), /Какой срок был раньше/);
      await click(letter+' details:not([open]) > summary');
      assert.match(await body(), /Какой срок был раньше/);
      for (const [id, format] of [[34, 'HTML'], [35, 'plain']]) {
        if (mobile) await click('[data-pane-target=list]');
        await click('[data-thread="archive-'+id+'"]');
        await until(format+' body with attachment', async () => await visible(letter+' .attachment') && (await body()).includes('New paragraph'));
        const gaps = await page.inspect('('+measureSpacing.toString()+')()');
        console.log(width+'px '+format+' spacing (CSS px)', gaps);
        if (format === 'HTML') assert.equal(gaps.softWrap, 0, 'HTML source indentation must not introduce a visible break');
        assert(gaps.singleBreak >= 14 && gaps.singleBreak <= 36, 'Keep a single deliberate line break');
        for (const key of ['beforeFirst', 'betweenParagraphs', 'beforeQuote', 'beforeAttachment']) {
          assert(gaps[key] >= 0 && gaps[key] <= 52, format+' '+key+' gap was '+gaps[key]+'px');
        }
        await click(letter+' details > summary');
        assert.match(await body(), /Old text/);
      }
      if (mobile) await click('[data-pane-target=list]');
      await click('[data-thread="archive-36"]');
      await until('Chinese reply loaded', async () => (await body()).includes('New shipping date'));
      const collapsed = await body();
      assert.match(collapsed, /Inline answer about delivery/);
      assert.match(collapsed, /Model N-25/);
      assert(await visible(letter+' table th'));
      assert.doesNotMatch(collapsed, /原始邮件|Previous shipment|Previous delivery date|First quoted question|Second quoted question/);
      await click(quote+' > summary');
      assert.match(await body(), /原始邮件/);
      assert.match(await body(), /Previous delivery date/);
      await click(quote+'[open] > summary');
      assert.doesNotMatch(await body(), /原始邮件/);
      assert.match(await body(), /Inline answer about delivery/);
      assert(await visible(letter+' table th'));
      for (const [id, fold] of [[37, 'details.quote'], [38, 'details.mail-quote'], [39, 'details.mail-quote'], [41, 'details.quote']]) {
        if (mobile) await click('[data-pane-target=list]');
        await click('[data-thread="archive-'+id+'"]');
        await until('Current answer remains visible', async () => (await body()).includes('My inline reply'));
        assert.doesNotMatch(await body(), /Reply one|Reply two|Reply three/);
        if (id === 37) {
          assert.match(await body(), /09\.12\.2026 10:12/);
          assert.doesNotMatch(await body(), /8 Dec 2026 B wrote/);
        }
        const colors = new Set();
        let current = letter;
        let lastX;
        for (const [shown, hidden] of [['Reply one', 'Reply two'], ['Reply two', 'Reply three'], ['Reply three', null]]) {
          current += ' '+fold;
          await click(current+' > summary');
          assert((await body()).includes(shown));
          if (hidden) assert(!(await body()).includes(hidden));
          if (id === 37 && shown === 'Reply one') assert.match(await body(), /8 Dec 2026 B wrote/);
          const rail = await page.inspect(`(() => {
            const el = document.querySelector(${JSON.stringify(current)});
            const style = getComputedStyle(el);
            return {x:el.getBoundingClientRect().x, color:style.borderInlineStartColor,
              width:parseFloat(style.borderInlineStartWidth)};
          })()`);
          assert(rail.width > 0 && rail.color !== 'rgba(0, 0, 0, 0)');
          if (lastX !== undefined) assert(rail.x > lastX, 'Nested quote is indented');
          lastX = rail.x;
          colors.add(rail.color);
        }
        assert.equal(colors.size, 3, 'Each depth uses a different shade of blue');
        if (id === 38) {
          assert.equal(await page.inspect(`getComputedStyle(document.querySelector(${JSON.stringify(letter+' blockquote')})).borderLeftWidth`), '0px');
        }
        await click(letter+' '+fold+' > summary');
        assert.doesNotMatch(await body(), /Reply one|Reply two|Reply three/);
        assert.match(await body(), /My inline reply/);
      }
      if (mobile) await click('[data-pane-target=list]');
      await click('[data-thread="archive-40"]');
      await until('Interleaved answer is visible', async () => (await body()).includes('Inline between replies'));
      const firstQuote = letter+' details[data-mail-quote-id]:not([data-mail-quote-parent])';
      for (const [level, selector] of [
        ['one', firstQuote],
        ['two', letter+' details[data-mail-quote-depth="2"]'],
        ['three', letter+' details[data-mail-quote-depth="3"]'],
      ]) {
        assert(!(await body()).includes('Reply '+level));
        await click(selector+' > summary');
        assert((await body()).includes('Reply '+level));
        assert.match(await body(), /Inline between replies/);
        assert.match(await body(), /Updated quote table/);
      }
      await click(firstQuote+' > summary');
      await until('Linked replies are closed with their parent', async () => !(await body()).includes('Reply three'));
      assert.doesNotMatch(await body(), /Reply one|Reply two|Reply three/);
      assert.match(await body(), /Updated quote table/);
      if (mobile) await click('[data-pane-target=list]');
      await click('[data-thread="archive-42"]');
      await click(quote+' > summary');
      assert.match(await body(), /Previous reply/);
      assert.equal(await page.inspect(`getComputedStyle(document.querySelector(${JSON.stringify(quote+' > summary + div')})).borderLeftWidth`), '0px');
      if (mobile) await click('[data-pane-target=list]');
      await click('[data-thread="archive-43"]');
      await until('Mixed-language original loaded', async () => (await body()).includes('Latest answer'));
      const plainQuote = letter+' details.quote';
      assert.doesNotMatch(await body(), /原始邮件|Previous answer|Older answer|Earliest detail|Continuation/);
      await click(plainQuote+' > summary');
      assert.match(await body(), /Previous answer in full/);
      assert.doesNotMatch(await body(), /Older answer|Earliest detail|Continuation/);
      await click(plainQuote+' details.quote > summary');
      assert.match(await body(), /Older answer in full/);
      assert.match(await body(), /Continuation of older answer/);
      assert.doesNotMatch(await body(), /Earliest detail/);
      await click(plainQuote+' details.quote details.quote > summary');
      assert.match(await body(), /Earliest detail/);
      await click(plainQuote+' > summary');
      assert.doesNotMatch(await body(), /Previous answer|Older answer|Earliest detail|Continuation/);
      if (mobile) await click('[data-pane-target=list]');
      await click('[data-thread="archive-44"]');
      const report = 'document.querySelector('+JSON.stringify(letter+' .letter-body')+')';
      await until('Large plain report rendered in blocks', async () =>
        await page.inspect(report+'?.querySelectorAll("[data-text-lines]").length > 1'));
      assert.equal(await page.inspect(report+'.textContent === '+JSON.stringify(messages.at(-1).body_text)), true);
      assert.equal(await page.inspect('getComputedStyle('+report+'.firstElementChild).contentVisibility'), 'auto');
      assert.equal(await page.inspect('document.documentElement.scrollWidth <= innerWidth'), true);
      assert.deepEqual(page.counts, {runtimeExceptions:0, blockedHttpDestinations:0});
      console.log('PASS '+width+'px: signature, business tables, inline answers, Chinese history and message spacing');
    } finally { await page.close(); }
  }
} finally {
  await browser?.close();
  for (const stream of streams) stream.end();
  server.closeAllConnections();
  server.close();
}
