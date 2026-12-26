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
    const editor = card + ' .compose-editor';
    const tools = '#editorToolsDialog[open]';
    const review = '#deliveryDialog[open]';
    const tool = key => card+' [data-editor-tool='+key+']';
    const action = key => tools+' [data-editor-action='+key+']';
    const el = selector => 'document.querySelector('+JSON.stringify(selector)+')';
    const body = () => page.inspect(el(editor)+'.innerText');
    const saved = () => until('Draft saved', () =>
      page.inspect(el(card+' .compose-status')+'.textContent.includes("Сохранено")'));
    const snap = async name => {
      if (!process.env.MAIL_EDITOR_SCREENSHOTS) return;
      await page.inspect("Promise.all(document.getAnimations().filter(a=>a instanceof CSSTransition).map(a=>a.finished.catch(()=>{}))).then(()=>true)");
      const image = await page.command('Page.captureScreenshot', {format:'png'});
      await writeFile(join(process.env.MAIL_EDITOR_SCREENSHOTS, width + '-' + name + '.png'), Buffer.from(image.data,'base64'));
    };
    const fits = async (selector, name) => {
      assert(await page.inspect(`(() => {
        const d = ${el(selector)};
        return d.scrollWidth <= d.clientWidth + 1 && d.getBoundingClientRect().right <= innerWidth + 1 &&
          d.getBoundingClientRect().left >= -1;
      })()`), name+' fits '+width);
      await snap(name);
    };
    try {
      await page.command('Emulation.setDeviceMetricsOverride', {width, height:850, deviceScaleFactor:1, mobile});
      await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
      await page.navigate(url);
      await until('Inbox ready', () => page.inspect(`document.readyState === 'complete' &&
        document.querySelector('#modeBadge[data-state="ready"]') &&
        document.querySelector('#rows [role="status"]')?.textContent === 'Веток не найдено.'`));
      await click(await visible('.compose-list-launch') ? '.compose-list-launch' : '.sidebar [data-new-mail]');
      const address = card+' .compose-address-entry input';
      await click(address);
      await set(address, 'char');
      await click(card+' [role="option"]');
      await set(card+' .compose-subject input', 'Editor '+width);
      assert((await body()).includes('Main signature'));
      await page.inspect(`(() => {const e=${el(editor)}; e.focus(); getSelection().collapse(e,0)})()`);
      await click(card+' [data-command="bold"]');
      await page.command('Input.insertText', {text:'Спасибо'});
      await click(card+' [data-command="bold"]');
      await page.command('Input.insertText', {text:'. Файл во вложении.'});
      await saved();
      await fits(card, 'editor');
      if (!mobile) {
        assert(await page.inspect("!document.querySelector('#newMailDialog').matches(':modal')"));
        await click('#mailDeliveryOpen');
        assert(await page.inspect(`(() => {
          window.dispatchEvent(new CustomEvent('mail-outgoing-notice',{detail:{message:'Test',type:'success'}}));
          const notice = document.querySelector('#toast article').getBoundingClientRect();
          return notice.right < document.querySelector('#newMailDialog').getBoundingClientRect().left;
        })()`));
        assert(await visible(editor));
      }
      await click('#newMailMinimize');
      await until('Draft chip',()=>visible('#draftDock [data-restore-mail]'));
      if (mobile) await click('[data-pane-target="folders"]');
      await click('#folders [data-new-mail-drafts]');
      await until('Saved draft row',()=>visible('#rows [data-resume-draft]'));
      await snap('minimized');
      await click('#draftDock [data-restore-mail]');
      await until('Restored',()=>visible(editor));
      assert((await body()).includes('Спасибо'));
      assert(!await visible('#draftDock'));
      const cc = card+' .compose-address-row:nth-of-type(2) .compose-address-entry input';
      await click(cc);
      await set(cc,'bad-address');
      await click(card+' [data-compose-send]');
      await until('Cannot send to invalid address', () => visible(review+' [data-delivery=confirmReview]:disabled'));
      assert((await page.inspect(el(review)+'.innerText')).includes('Проверьте адрес'));
      await click(review+' [data-delivery=back]');
      await click(card+' .compose-address-row:nth-of-type(2) .compose-chip button');
      await saved();

      await click(tool('template'));
      await click(action('create'));
      await set('#et-name', 'Order '+width);
      await set('#et-text', 'Hello {{Name}}. Thank you, {{Name}}.');
      await click(action('store'));
      await until('Custom template', () => page.inspect(el('#et-template')+'?.selectedOptions[0]?.textContent === "Order '+width+'"'));
      assert.equal(await page.inspect("document.querySelectorAll('#editorToolsDialog [data-variable]').length"),1);
      await set(tools+' [data-variable]','Supplier');
      assert(await page.inspect(el(tools)+'.innerText.includes("Hello Supplier. Thank you, Supplier.")'));
      await click(action('remove'));
      await click(action('store'));
      await until('Selected default template', () => page.inspect(el('#et-template')+'?.value === "0"'));
      await until('Template variables', () => visible(tools+' [data-variable]'));
      assert(await visible(action('insert')+':disabled'));
      const fields = await page.inspect(`[...${el(tools)}.querySelectorAll('[data-variable]')].map((e,i)=>e.dataset.fixtureVariable='field'+i)`);
      assert.equal(fields.length, 2);
      await set('[data-fixture-variable='+fields[0]+']', 'N-24');
      assert(await visible(action('insert')+':disabled'));
      await set('[data-fixture-variable='+fields[1]+']', '22 декабря');
      await fits(tools, 'template');
      await click(action('insert'));
      await until('Template inserted', async () => (await body()).includes('N-24'));
      assert((await body()).includes('22 декабря'));
      await saved();

      await click(tool('signature'));
      await click(action('create'));
      await set('#et-name', 'Test '+width);
      await set('#et-text', 'Short signature '+width);
      await click(action('store'));
      await until('Saved variant selected', () => page.inspect(`${el('#et-signature')}?.selectedOptions[0]?.textContent.includes('Test ${width}')`));
      await fits(tools, 'signature');
      const variant = await page.inspect(el('#et-signature')+'.value');
      const applySignature = async (value, expected) => {
        await set('#et-signature', value);
        await click(action('applySignature'));
        await until('Signature updated', async () => !await visible(tools) && (expected ?
          (await body()).includes(expected) : !(await body()).includes('signature')));
        assert.equal((await body()).split('signature').length, expected ? 2 : 1);
        await saved();
      };
      await applySignature(variant, 'Short signature '+width);
      await click(tool('signature'));
      await applySignature('', '');
      await click(tool('signature'));
      await applySignature('default', 'Main signature');

      await click(card+' [data-compose-send]');
      await until('Missing attachment warning', () => page.inspect(el(review)+'?.innerText.includes("вложени")'));
      await fits(review, 'warning');
      await click(review+' [data-delivery=back]');
      const {root} = await page.command('DOM.getDocument');
      const {nodeId} = await page.command('DOM.querySelector', {nodeId:root.nodeId, selector:card+' input[type=file]'});
      await page.command('DOM.setFileInputFiles', {nodeId, files:[join(fixtures, 'Заказ.bin')]});
      await until('File uploaded', () => visible(card+' [data-uploaded-file]'));
      await saved();
      const original = await body();
      const html = await page.inspect(el(editor)+'.innerHTML');
      assert(html.includes('<b>Спасибо</b>'));
      const translate = async () => {
        await click(tool('translate'));
        await set('#et-action', 'translate');
        await set('#et-language', 'en');
        await click(action('generate'));
      };
      await translate();
      await until('Variant available', () => page.inspect(el('#et-variant')+'?.value.includes("Thank you")'));
      const before = await page.inspect(`${el('#et-original')}.value || ${el('#et-original')}.textContent`);
      assert(before.includes('Спасибо') && !before.includes('signature'));
      assert.equal(await body(), original);
      await fits(tools, 'translate');
      await click(action('apply'));
      await until('Applied only on request', async () => (await body()).includes('Thank you'));
      assert((await body()).includes('Main signature'));
      await saved();
      await click(tool('undo'));
      await until('Restored', async () => await body() === original);
      assert.equal(await page.inspect(el(editor)+'.innerHTML'), html);
      await saved();

      await translate();
      await until('Hermes request started', () => page.inspect("fetch('/fixture/waiting').then(r=>r.json())"));
      // Simulate an editor mutation while the assistant's modal owns focus.
      await page.inspect(`(() => {
        const e=${el(editor)};
        e.prepend(document.createTextNode('Ручная правка. '));
        e.dispatchEvent(new Event('input',{bubbles:true}));
      })()`);
      await page.inspect("fetch('/fixture/release',{method:'POST'}).then(r=>r.json())");
      await until('Late variant blocked', async () => await visible(action('apply')+':disabled') &&
        await page.inspect(el(tools+' .et-error')+'?.textContent.trim().length > 0'));
      await until('Error in view', () => page.inspect(el(tools+' .et-error')+'.getBoundingClientRect().bottom <= innerHeight'));
      await snap('late');
      await page.inspect(el(tools)+'.close()');
      await saved();
      assert((await body()).includes('Ручная правка'));
      assert(!(await body()).includes('Thank you'));
      await click(card+' [data-compose-send]');
      await until('Review offered', () => visible(review+' [data-delivery=confirmReview]'));
      const summary = await page.inspect(el(review)+'.innerText');
      for (const token of ['Заказ.bin', 'charles@example.test', 'Editor '+width]) assert(summary.includes(token), token);
      await fits(review, 'review');
      await page.inspect(el(review)+'.close()');
      await click('#newMailClose');
      const check = '#mailDraftReview[open]';
      const apply = check+' [data-review=apply]';
      await click('#rows [data-resume-draft=answer-'+width+']');
      await until('Draft previously visible',()=>visible('#reader .outgoing-body'));
      await click('#reader [data-edit-draft=answer-'+width+']');
      await click(tool('review'));
      await until('Suggested correction',()=>visible(check+' input[type=checkbox]'));
      assert(await visible(apply+':disabled'));
      assert((await body()).includes('12 EUR'));
      await click(check+' summary');
      assert(await page.inspect(el(check)+'.innerText.includes("Confirmed X-15")'));
      await fits(check,'draft-review');
      await click(check+' input[type=checkbox]');
      await page.inspect(`${el(editor)}.dispatchEvent(new Event('input',{bubbles:true}))`);
      await click(apply);
      await until('Stale correction blocked',()=>page.inspect(el(check)+'?.innerText.includes("изменился")'));
      assert((await body()).includes('12 EUR'));
      await click(check+' [data-review=close]');
      await saved();
      await click(tool('review'));
      await click(check+' input[type=checkbox]');
      await click(apply);
      await until('Correction applied',async()=>!await visible(check) && (await body()).includes('11 EUR'));
      assert(await page.inspect(el(editor)+'.innerHTML.includes("<b>11 EUR</b>")'));
      await saved();
      await click('#newMailClose');
      await until('Preview restored',()=>visible('#reader .outgoing-body'));
      await page.inspect("window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))");
      assert(await page.inspect("!document.querySelector('#reader .outgoing-body,#rows [data-resume-draft],#draftDock button')"));
      assert.equal(page.counts.runtimeExceptions, 0);
      assert.equal(page.counts.blockedHttpDestinations, 0);
      console.log(width+'px: template, signatures, review, rewrite, undo and stale variant protection');
    } catch (error) {
      await snap('failed');
      throw error;
    } finally { await page.close(); }
  }
} finally { await browser.close(); }
