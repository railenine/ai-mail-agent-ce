import assert from 'node:assert/strict';
import {join} from 'node:path';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

// The glyph consists of two rotated strokes. A centered button can still draw
// them off-axis when the editor changes the button's text on opening a draft.
async function checkClose(page, selector, discard = false) {
  const {root} = await page.command('DOM.getDocument');
  const {nodeId} = await page.command('DOM.querySelector', {nodeId:root.nodeId, selector});
  const {node} = await page.command('DOM.describeNode', {nodeId});
  const {model:box} = await page.command('DOM.getBoxModel', {nodeId});
  const center = model => [(model.border[0]+model.border[4])/2, (model.border[1]+model.border[5])/2];
  const [x,y] = center(box);
  for (const type of ['before','after']) {
    const stroke = node.pseudoElements?.find(el => el.pseudoType === type);
    assert(stroke, selector + ' missing ' + type);
    const {model} = await page.command('DOM.getBoxModel', {backendNodeId:stroke.backendNodeId});
    const [sx,sy] = center(model);
    const slope = (model.border[3]-model.border[1])/(model.border[2]-model.border[0]);
    assert(Math.abs(slope - (type === 'before' ? 1 : -1)) < .05, selector + ' invalid cross');
    assert(Math.abs(sx-x) <= 1 && Math.abs(sy-y) <= 1, selector + ' offset ' + [sx-x,sy-y]);
  }
  if (discard) {
    const {nodeId:trash} = await page.command('DOM.querySelector', {nodeId:root.nodeId, selector:'#newMailDiscard svg'});
    const {model} = await page.command('DOM.getBoxModel', {nodeId:trash});
    assert(Math.abs(center(model)[1]-y) <= 1, 'Trash and close icons must share a baseline');
  }
}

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
    try {
      await page.command('Emulation.setDeviceMetricsOverride', {width, height:850, deviceScaleFactor:1, mobile});
      await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
      await page.navigate(url);
      // Compose controls appear before the workspace finishes positioning
      // the settings button. Wait for the actual empty Inbox, including reloads.
      const ready=()=>page.inspect(`document.readyState === 'complete' &&
        document.body.dataset.pane === 'list' && document.querySelector('#modeBadge[data-state="ready"]') &&
        document.querySelector('#rows [role="status"]')?.textContent === 'Веток не найдено.'`);
      await until('New-mail launcher in a loaded Inbox', async () => await ready() &&
        (await visible('.compose-list-launch') || await visible('.sidebar [data-new-mail]')));
      const writingSettings = async () => {
        await click('#mailSettingsButton');
        await click('[data-settings-nav="compose"]');
        await until('Writing settings', () => visible('#composePlainText'));
      };
      await writingSettings();
      await checkClose(page, '#mailSettingsClose');
      assert(await page.inspect('document.querySelector("#composeIncludeQuote").checked && document.querySelector("#composePlainText").value === "rich"'));
      await until('Inline signature loaded', () => visible('#signatureText:enabled'));
      await set('#signatureText', 'Fixture contact ' + width);
      assert.equal(await page.inspect('document.querySelector("#signaturePreview").textContent'), 'Fixture contact ' + width);
      await click('#signatureSave');
      await until('Signature saved', () => page.inspect('document.querySelector("#signatureStatus").textContent.includes("сохранена")'));
      assert(await visible('#mailSettingsDialog[open] #settingsCompose'));
      await click('#mailSettingsClose');
      await click(await visible('.compose-list-launch') ? '.compose-list-launch' : '.sidebar [data-new-mail]');
      await until('Empty standalone editor', () => visible(subject));
      assert.equal(await page.inspect(`document.querySelector('${subject}').value`), '');
      const address = card + ' .compose-address-entry input';
      await click(address);
      await set(address, 'ch');
      await until('Two distinct archive contacts', () => page.inspect("document.querySelectorAll('#newMailContent [role=option]').length===2"));
      await click(card+' [role="option"]');
      const cc = await page.inspect("document.querySelectorAll('#newMailContent .compose-address-entry input')[1].id");
      await click('#'+cc);
      await set('#'+cc, 'chr');
      await click(card+' [role="option"]');
      await set(subject, 'Shipment ' + width);
      const editor = card + ' .compose-editor';
      await page.inspect(`(() => {const e=document.querySelector('${editor}'); e.focus(); const s=getSelection(); s.collapse(e,0);})()`);
      await click(card+' [data-command="bold"]');
      await page.command('Input.insertText', {text:'Bold order'});
      await click(card+' [data-command="bold"]');
      await click(card+' [data-command="italic"]');
      await page.command('Input.insertText', {text:' italic'});
      await click(card+' [data-command="italic"]');
      await page.command('Input.insertText', {text:' plain'});
      const enter = async shift => {
        for (const type of ['keyDown','keyUp']) {
          await page.command('Input.dispatchKeyEvent', {type, key:'Enter', code:'Enter', windowsVirtualKeyCode:13,
            modifiers:shift ? 8 : 0, text:type==='keyDown' ? '\r' : ''});
        }
      };
      await enter(false);
      await page.command('Input.insertText', {text:'Line two'});
      await enter(true);
      await enter(true);
      await page.command('Input.insertText', {text:'After blank'});
      const doc = await page.command('DOM.getDocument');
      const {nodeId} = await page.command('DOM.querySelector', {nodeId:doc.root.nodeId, selector:card+' input[type=file]'});
      await page.command('DOM.setFileInputFiles', {nodeId, files:['Заказ.bin','omit.txt'].map(f=>join(fixtures, f))});
      const remove = card+' [aria-label="Убрать вложение omit.txt"]';
      await until('Both files uploaded', () => page.inspect("document.querySelectorAll('[data-uploaded-file]').length===2"));
      await click(remove);
      await until('Omitted file removed', async () => !await visible(remove));
      const waiting = card+' [data-wait-enabled]', person = card+' [data-wait-person]', day = card+' [data-wait-date]';
      assert(!await visible(person));
      const saved = () => until('Wait settings saved with draft', () => page.inspect("document.querySelector('.compose-status').textContent.includes('Сохранено')"));
      await click(waiting);
      await saved();
      const choices = () => page.inspect("Array.from(document.querySelector('[data-wait-person]').options,o=>o.value)");
      assert.deepEqual(await choices(), ['', 'charles@example.test', 'chris@example.test']);
      await click('[data-compose-send]');
      await until('Send blocked without selected person', () => page.inspect("document.querySelector('.compose-status').textContent.includes('от кого')"));
      await set(person, 'chris@example.test');
      await set(day, '2000-01-01');
      await saved();
      await click('[data-compose-send]');
      await until('Past reminder blocked', () => page.inspect("document.querySelector('.compose-status').textContent.includes('сегодняшнего дня')"));
      await set(day, '2040-02-29');
      await saved();
      const zone = await page.inspect('Intl.DateTimeFormat().resolvedOptions().timeZone');
      for (const w of (mobile ? [320,390] : [768,1440])) {
        await page.command('Emulation.setDeviceMetricsOverride', {width:w, height:850, deviceScaleFactor:1, mobile});
        await page.inspect("document.documentElement.dataset.theme=" + JSON.stringify([390,768].includes(w) ? 'light' : 'dark'));
        await until('Editor fits ' + w, () => page.inspect("['#newMailDialog','#newMailContent','.compose-card','.compose-wait','.compose-format','.compose-card footer'].every(sel=>{const el=document.querySelector(sel); return el.scrollWidth <= el.clientWidth + 1})"));
        await checkClose(page, '#newMailClose', true);
        if (process.env.MAIL_COMPOSE_SCREENSHOTS) {
          const {writeFile} = await import('node:fs/promises');
          await page.inspect("Promise.all(document.getAnimations().filter(a=>a instanceof CSSTransition).map(a=>a.finished.catch(()=>{}))).then(()=>true)");
          const snap = await page.command('Page.captureScreenshot',{format:'png'});
          await writeFile(join(process.env.MAIL_COMPOSE_SCREENSHOTS, 'composer-'+w+'.png'), Buffer.from(snap.data,'base64'));
        }
      }
      await click('#newMailClose');
      await until('Closed after saving', () => page.inspect("!document.querySelector('#newMailDialog').open"));
      await writingSettings();
      await click('#composeIncludeQuote');
      await set('#composePlainText', 'plain');
      await click('#mailSettingsClose');
      // Page.navigate resolves before the new document and its mobile toolbar
      // are ready. The static menu summary is also visible before scripts run.
      if (mobile) await page.command('Emulation.setTimezoneOverride', {timezoneId:zone === 'Asia/Tokyo' ? 'UTC' : 'Asia/Tokyo'});
      const previousLoad = await page.inspect('performance.timeOrigin');
      await page.navigate(url);
      await until('Draft navigation', async () =>
        await page.inspect(`performance.timeOrigin !== ${previousLoad} && document.readyState === 'complete' &&
          document.body.dataset.pane === 'list' && document.querySelector('.list-menu [data-new-mail-drafts]')?.hidden === false`) &&
        await ready() && await visible(mobile ? '.compose-list-launch' : '.sidebar [data-new-mail-drafts]'));
      await writingSettings();
      assert(await page.inspect('!document.querySelector("#composeIncludeQuote").checked && document.querySelector("#composePlainText").value === "plain"'));
      await click('#mailSettingsClose');
      if (await visible('.sidebar [data-new-mail-drafts]')) await click('.sidebar [data-new-mail-drafts]');
      else {
        await click('.list-menu summary');
        await click('.list-menu [data-new-mail-drafts]');
      }
      await click('[data-resume-draft]');
      await until('Preview saved text', () => page.inspect("document.querySelector('#reader .outgoing-body')?.textContent.includes('Bold order')"));
      assert(!await visible('#newMailDialog'));
      await click('#reader [data-edit-draft]');
      await until('Stored file restored', () => visible(card+' [data-uploaded-file]'));
      assert.equal(await page.inspect("document.querySelector('[data-wait-enabled]').checked"), true);
      assert.equal(await page.inspect("document.querySelector('[data-wait-person]').value"), 'chris@example.test');
      assert.equal(await page.inspect("document.querySelector('[data-wait-date]').value"), '2040-02-29');
      assert.equal(await page.inspect("document.querySelector('.compose-wait small').textContent"), zone);
      assert.equal(await visible(card+' .compose-wait small'), mobile);
      assert.equal(await page.inspect(`document.querySelector('${editor} b, ${editor} strong')?.textContent`), 'Bold order');
      assert.equal(await page.inspect(`document.querySelector('${editor} i, ${editor} em')?.textContent`), ' italic');
      assert(await page.inspect(`document.querySelector('${editor}').innerText.includes(' plain\\nLine two\\n\\nAfter blank')`));
      assert.equal(await page.inspect(`document.querySelector('${subject}').value`), 'Shipment '+width);
      assert.equal(await page.inspect("document.querySelectorAll('[data-uploaded-file]').length"), 1);
      assert(await page.inspect("document.querySelector('#newMailDialog').scrollWidth <= document.querySelector('#newMailDialog').clientWidth + 1"));
      await click('[data-compose-send]');
      const sentId = await page.inspect("document.querySelector('#newMailContent .compose-card').dataset.draftId");
      await until('Sent receipt', () => page.inspect("document.querySelector('#newMailContent').innerText.includes('Письмо отправлено')"));
      await click('#newMailClose');
      if (mobile) await until('Return to drafts after sending',()=>visible('.compose-list-launch'));
      await click(await visible('.compose-list-launch') ? '.compose-list-launch' : '.sidebar [data-new-mail]');
      await until('New draft in plain text', () => visible(editor + '[contenteditable="plaintext-only"]'));
      assert(await page.inspect("document.querySelector('#newMailContent .compose-plain').getAttribute('aria-pressed')==='true' && document.querySelector('#newMailContent [data-command=bold]').disabled"));
      await click(card+' .compose-plain');
      await until('Switch to formatted text', () => visible(editor + '[contenteditable="true"]'));
      await click(card+' [aria-label="Ссылка"]');
      await set(card+' .compose-link input', 'https://example.test/order');
      await click(card+' .compose-link button');
      await until('HTTP link inserted', () => visible(editor + ' a[href="https://example.test/order"]'));
      await click(card+' .compose-plain');
      await click('.compose-quick-dialog button:first-child');
      assert(await visible(editor + ' a[href="https://example.test/order"]'));
      await click(card+' .compose-bcc');
      await until('Expanded Bcc', () => visible(card+' input[id$="-bcc"]'));
      await set(card+' input[id$="-bcc"]', 'private@example.test');
      await click(card+' .compose-subject input');
      await until('Saved preferences per draft', () => page.inspect("document.querySelector('#newMailContent .compose-status').textContent.includes('Сохранено')"));
      await click(waiting);
      assert.deepEqual(await choices(), ['', 'private@example.test']);
      await set(person, 'private@example.test');
      await click(card+' [aria-label="Убрать private@example.test"]');
      assert.equal(await page.inspect("document.querySelector('[data-wait-person]').value"), '');
      await click(waiting);
      assert(!await visible(person));
      const sentMessageId = await page.inspect("fetch('/api/workspace/compose/"+sentId+"').then(r=>r.json()).then(r=>r.message_id)");
      const remind = async () => {
        const {result,exceptionDetails} = await page.command('Runtime.evaluate', {
          expression:"mailCompose.remind("+JSON.stringify(sentMessageId)+")",
          awaitPromise:true, returnByValue:true,
        });
        assert(!exceptionDetails);
        return result.value;
      };
      assert.equal(await remind(), false);
      await click('#newMailDiscard');
      await until('Discard confirmation visible', () => visible('.compose-quick-dialog .dialog-close'));
      await checkClose(page, '.compose-quick-dialog .dialog-close');
      await click('.compose-quick-dialog .dialog-close');
      assert(await visible(editor));
      await click('#newMailClose');
      await writingSettings();
      await click('#composeIncludeQuote');
      await set('#composePlainText', 'rich');
      await click('#mailSettingsClose');
      // Same entry point as the overdue reminder on the board. The mocked
      // SMTP sink must still see only the two explicit sends across both runs.
      await page.inspect("document.body.appendChild(document.createElement('dialog')).showModal()");
      assert.equal(await remind(), true);
      await page.inspect("document.querySelector('body > dialog:last-child').close()");
      assert(await page.inspect("document.activeElement.closest('dialog')?.id === 'newMailDialog'"));
      await until('Reminder ready', () => visible(editor));
      assert.equal(await page.inspect("document.querySelector('.compose-subject input').value"), 'Re: Shipment '+width);
      assert.equal(await page.inspect("document.querySelector('.compose-chip').firstChild.textContent"), 'chris@example.test');
      assert.equal(await page.inspect("document.querySelectorAll('.compose-chip').length"), 1);
      assert(await page.inspect("document.querySelector('.compose-editor').innerText.includes('Shipment "+width+"')"));
      assert(await page.inspect("document.querySelector('.compose-editor').innerText.includes('Fixture contact')"));
      await click('#newMailClose');
      await until('Reminder saved, never sent', () => page.inspect("!document.querySelector('#newMailDialog').open"));
      assert.equal(page.counts.runtimeExceptions, 0);
      assert.equal(page.counts.blockedHttpDestinations, 0);
      console.log(width+'px: signature, formatting, preferences, uploads, wait validation, resume, send and unsent reminder.');
    } finally { await page.close(); }
  }
} finally { await browser.close(); }
