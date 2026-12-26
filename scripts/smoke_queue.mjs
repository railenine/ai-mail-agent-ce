import assert from 'node:assert/strict';
import {writeFile} from 'node:fs/promises';
import {join} from 'node:path';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const [chrome, port, fixtures] = process.argv.slice(2);
const url = 'http://127.0.0.1:' + port + '/';
const browser = await startBrowser(chrome, Number(port), {width:1440, height:900}, 12000);
try {
  for (const width of [1440, 390]) {
    const mobile = width === 390;
    const page = await browser.page();
    const {until, visible, click, set} = browserFormControls(page, mobile);
    const card = '#newMailContent .compose-card';
    const subject = card + ' .compose-subject input';
    const waiting = card + ' [data-wait-enabled]', person = card + ' [data-wait-person]', day = card + ' [data-wait-date]';
    const queue = () => page.inspect("fetch('/api/workspace/compose/queue').then(r=>r.json())");
    const action = name => '#deliveryDialog [data-delivery=' + name + ']';
    const undo = '.dl-delivery [data-delivery=undo]';
    const address = card + ' .compose-address-entry input';
    const delay = '#composeSendDelay';
    const saved = () => until('Draft saved', () =>
      page.inspect("document.querySelector('.compose-status')?.textContent.includes('Сохранено')"));
    const snap = async name => {
      if (!process.env.MAIL_QUEUE_SCREENSHOTS) return;
      await page.inspect("Promise.all(document.getAnimations().filter(a=>a instanceof CSSTransition).map(a=>a.finished.catch(()=>{}))).then(()=>true)");
      const image = await page.command('Page.captureScreenshot', {format:'png'});
      await writeFile(join(process.env.MAIL_QUEUE_SCREENSHOTS, width + '-' + name + '.png'), Buffer.from(image.data,'base64'));
    };
    const load = async () => {
      const previous = await page.inspect('performance.timeOrigin');
      await page.navigate(url);
      await until('Inbox ready', () => page.inspect(`performance.timeOrigin !== ${previous} &&
        document.readyState === 'complete' && document.querySelector('#modeBadge[data-state="ready"]') &&
        document.querySelector('#rows [role="status"]')?.textContent === 'Веток не найдено.'`));
    };
    const fits = async () => assert(await page.inspect(`(() => {
      const d = document.querySelector('#deliveryDialog');
      return d.open && d.scrollWidth <= d.clientWidth + 1 &&
        d.getBoundingClientRect().right <= innerWidth + 1 && d.getBoundingClientRect().left >= -1;
    })()`), 'Delivery dialog should fit ' + width);
    async function chooseDelay(current, next) {
      await click('#mailSettingsButton');
      await click('[data-settings-nav=compose]');
      await until('Send delay selector', () => visible(delay));
      assert.deepEqual(await page.inspect("Array.from(document.querySelector('#composeSendDelay').options,x=>Number(x.value))"),
        [0,5,10,15,30,60]);
      assert.equal(await page.inspect("document.querySelector('#composeSendDelay').value"),String(current));
      for (const seconds of next===60 ? [5,15,30,60] : [next]) {
        await set(delay, String(seconds));
        assert.equal(await page.inspect("localStorage.getItem('mail.composeSendDelay.v1')"),String(seconds));
      }
      await page.inspect("document.querySelector('#composeSendDelay').scrollIntoView({block:'center'})");
      assert(await page.inspect(`(() => {
        const el=document.querySelector('#composeSendDelay'), r=el.getBoundingClientRect();
        const panel = el.closest('[data-settings-section]');
        return r.left>=0 && r.right<=innerWidth+1 && panel.scrollWidth<=panel.clientWidth+1;
      })()`), 'Delay selector fits '+width);
      await snap('delay-'+next);
      await click('#mailSettingsClose');
    }
    async function compose(title) {
      await click(await visible('.compose-list-launch') ? '.compose-list-launch' : '.sidebar [data-new-mail]');
      await click(address);
      await set(address, 'char');
      await click(card+' [role="option"]');
      await set(subject, title);
      await click(card+' .compose-editor');
      await page.command('Input.insertText', {text:'Keep this body'});
    }
    async function confirmSend(seconds) {
      await click(card+' [data-compose-send]');
      await until('Confirm send available', () => visible(action('confirmReview')));
      assert.equal(await page.inspect("document.querySelector('[data-delivery=confirmReview]').textContent"),
        seconds ? 'Отправить через '+seconds+' секунд' : 'Отправить сейчас');
      await fits();
      await snap('confirm-'+seconds);
      await click(action('confirmReview'));
    }
    try {
      await page.command('Emulation.setDeviceMetricsOverride', {width, height:850, deviceScaleFactor:1, mobile});
      await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
      await page.command('Emulation.setTimezoneOverride', {timezoneId:'Europe/Moscow'});
      await load();
      // Both devices use the same mailbox. Wait for the previous browser's send.
      await until('No other outgoing draft', async () => !(await queue()).items.length);
      await chooseDelay(10,60);
      await load();
      await compose('Immediate '+width);
      await saved();
      await confirmSend(60);
      await until('Custom undo offered', () => visible(undo));
      const {server_now,items:[pending]} = await queue();
      const grace = Date.parse(pending.scheduled_at) - Date.parse(server_now);
      assert(pending.status==='grace' && grace>50000 && grace<=60000);
      await click(undo);
      await until('Custom delay cancelled', () => visible('#newMailMinimize'));
      await click('#newMailMinimize');
      await until('Minimized', () => visible('[data-restore-mail]'));
      await chooseDelay(60,0);
      await click('[data-restore-mail]');
      await confirmSend(0);
      await until('No-delay draft submitted', () => page.inspect("!document.querySelector('#newMailDialog').open"));
      assert(!await visible(undo), 'Immediate delivery cannot be cancelled');
      await until('Immediate delivery completed', () => page.inspect(`fetch('/api/workspace/compose/${pending.id}/status')
        .then(r=>r.json()).then(row=>row.status==='sent')`));
      await load();
      await chooseDelay(0,10);
      await compose('Queue ' + width);
      const {root} = await page.command('DOM.getDocument');
      const {nodeId} = await page.command('DOM.querySelector', {nodeId:root.nodeId, selector:card+' input[type=file]'});
      await page.command('DOM.setFileInputFiles', {nodeId, files:[join(fixtures, 'Заказ.bin')]});
      await until('File uploaded', () => visible(card+' [data-uploaded-file]'));
      await click(waiting);
      await set(person, 'charles@example.test');
      await set(day, '2040-03-02');
      await saved();

      await click(card+' [data-delivery=plan]');
      await until('Review offered', () => visible(action('confirmReview')));
      const review = await page.inspect("document.querySelector('#deliveryDialog').innerText");
      for (const token of ['Заказ.bin', 'charles@example.test', '2040-03-02']) assert(review.includes(token), token);
      await fits();
      await snap('review');
      await click(action('confirmReview'));
      // Nonexistent and ambiguous local wall times should both be rejected.
      await set('#dl-zone', 'Europe/Berlin');
      await set('#dl-time', '02:30');
      for (const date of ['2030-03-31', '2030-10-27']) {
        await set('#dl-date', date);
        assert(await visible(action('confirmTime') + ':disabled'), 'Invalid DST time ' + date);
      }
      await set('#dl-zone', 'Asia/Shanghai');
      await set('#dl-date', '2000-01-01');
      await set('#dl-time', '09:00');
      assert(await visible(action('confirmTime') + ':disabled'), 'A past date cannot be submitted');
      await set('#dl-date', '2040-03-04');
      assert(await visible(action('confirmTime') + ':disabled'), 'Delivery cannot be later than reply reminder');
      assert.deepEqual((await queue()).items, []);
      await set('#dl-date', '2040-02-29');
      await fits();
      await snap('schedule');
      await click(action('confirmTime'));
      await until('Scheduled item', () => page.inspect("!document.querySelector('#newMailDialog').open && document.querySelector('#mailDeliveryOpen .counter')?.textContent==='1'"));
      async function openQueuedMail() {
        if (mobile && !await visible('#mailDeliveryOpen')) await click('[data-pane-target="folders"]');
        await click('#mailDeliveryOpen');
        await click('#rows [data-queued-mail]');
        await until('Queue preview', () => page.inspect("document.querySelector('#reader .outgoing-body')?.innerText.includes('Keep this body')"));
        assert(await page.inspect("!document.querySelector('dialog[open]') && document.querySelector('#reader').scrollWidth <= document.querySelector('#reader').clientWidth+1"));
      }
      await openQueuedMail();
      await snap('queue');
      const {items:[scheduled]} = await queue();
      assert.equal(scheduled.subject, 'Queue ' + width);
      assert.equal(scheduled.status, 'scheduled');
      assert.equal(scheduled.timezone, 'Asia/Shanghai');
      assert.equal(Date.parse(scheduled.scheduled_at), Date.parse('2040-02-29T01:00:00Z'));

      const restored = async title => {
        await until('Restored attachment', () => visible(card+' [data-uploaded-file]'));
        assert.equal(await page.inspect(`document.querySelector('${subject}').value`), title);
        assert.equal(await page.inspect(`document.querySelector('${day}').value`), '2040-03-02');
        assert.equal(await page.inspect(`document.querySelector('${person}').value`), 'charles@example.test');
        assert(await page.inspect("document.querySelector('.compose-editor').innerText.includes('Keep this body')"));
        assert.deepEqual((await queue()).items, []);
      };
      await load();
      await openQueuedMail();
      await click('#reader [data-delivery=edit]');
      await restored('Queue ' + width);
      await set(subject, 'Edited ' + width);
      await saved();

      const send = async () => {
        await confirmSend(10);
        await until('Undo offered', () => visible(undo));
        const {server_now,items} = await queue();
        assert.equal(items.length, 1);
        assert.equal(items[0].id, scheduled.id);
        assert.equal(items[0].status, 'grace');
        const left = Date.parse(items[0].scheduled_at) - Date.parse(server_now);
        assert(left > 0 && left <= 10000, 'Grace deadline in the next 10 seconds');
      };
      await send();
      await load();
      await until('Undo after reload', () => visible(undo));
      await snap('undo');
      await click(undo);
      await restored('Edited ' + width);
      await send();
      assert.equal(page.counts.runtimeExceptions, 0);
      assert.equal(page.counts.blockedHttpDestinations, 0);
      console.log(width+'px: persisted delay, 60s undo, immediate send, schedule, edit, upload and 10s undo after reload.');
    } catch (error) {
      await snap('failed');
      throw error;
    } finally { await page.close(); }
  }
} finally { await browser.close(); }
