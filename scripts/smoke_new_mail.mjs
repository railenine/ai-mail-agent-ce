import assert from 'node:assert/strict';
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
    try {
      await page.command('Emulation.setDeviceMetricsOverride', {width, height:850, deviceScaleFactor:1, mobile});
      await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
      await page.navigate(url);
      await until('New-mail launcher', async () => await visible('.compose-list-launch') || await visible('.sidebar [data-new-mail]'));
      const writingSettings = async () => {
        await click('#mailSettingsButton');
        await click('[data-settings-nav="compose"]');
        await until('Writing settings', () => visible('#composePlainText'));
      };
      await writingSettings();
      assert(await page.inspect('document.querySelector("#composeIncludeQuote").checked && !document.querySelector("#composePlainText").checked'));
      await click('#signatureSettings');
      await until('Signature loaded', () => page.inspect("!document.querySelector('#signatureText').disabled"));
      await set('#signatureText', 'Fixture contact ' + width);
      await click('#signatureSave');
      await until('Signature saved', () => page.inspect("!document.querySelector('#signatureDialog').open"));
      await until('Back to writing settings', () => page.inspect('document.querySelector("#mailSettingsDialog").open && document.activeElement.id === "signatureSettings"'));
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
      await click('#newMailClose');
      await until('Closed after saving', () => page.inspect("!document.querySelector('#newMailDialog').open"));
      await writingSettings();
      await click('#composeIncludeQuote');
      await click('#composePlainText');
      await click('#mailSettingsClose');
      // Page.navigate resolves before the new document and its mobile toolbar
      // are ready. The static menu summary is also visible before scripts run.
      const previousLoad = await page.inspect('performance.timeOrigin');
      await page.navigate(url);
      await until('Draft navigation', async () =>
        await page.inspect(`performance.timeOrigin !== ${previousLoad} && document.readyState === 'complete' &&
          document.body.dataset.pane === 'list' && document.querySelector('.list-menu [data-new-mail-drafts]')?.hidden === false`) &&
        await visible(mobile ? '.compose-list-launch' : '.sidebar [data-new-mail-drafts]'));
      await writingSettings();
      assert(await page.inspect('!document.querySelector("#composeIncludeQuote").checked && document.querySelector("#composePlainText").checked'));
      await click('#mailSettingsClose');
      if (await visible('.sidebar [data-new-mail-drafts]')) await click('.sidebar [data-new-mail-drafts]');
      else {
        await click('.list-menu summary');
        await click('.list-menu [data-new-mail-drafts]');
      }
      await click('[data-resume-draft]');
      await until('Stored file restored', () => visible(card+' [data-uploaded-file]'));
      assert.equal(await page.inspect(`document.querySelector('${editor} b, ${editor} strong')?.textContent`), 'Bold order');
      assert.equal(await page.inspect(`document.querySelector('${editor} i, ${editor} em')?.textContent`), ' italic');
      assert(await page.inspect(`document.querySelector('${editor}').innerText.includes(' plain\\nLine two\\n\\nAfter blank')`));
      assert.equal(await page.inspect(`document.querySelector('${subject}').value`), 'Shipment '+width);
      assert.equal(await page.inspect("document.querySelectorAll('[data-uploaded-file]').length"), 1);
      assert(await page.inspect("document.querySelector('#newMailDialog').scrollWidth <= document.querySelector('#newMailDialog').clientWidth + 1"));
      await click('[data-compose-send]');
      await until('Sent receipt', () => page.inspect("document.querySelector('#newMailContent').innerText.includes('Письмо отправлено')"));
      await click('#newMailClose');
      await click(await visible('.compose-list-launch') ? '.compose-list-launch' : '.sidebar [data-new-mail]');
      await until('New draft in plain text', () => visible(editor + '[contenteditable="plaintext-only"]'));
      assert(!await visible(card + ' .compose-format'));
      await click('#newMailClose');
      await writingSettings();
      await click('#composeIncludeQuote');
      await click('#composePlainText');
      await click('#mailSettingsClose');
      assert.equal(page.counts.runtimeExceptions, 0);
      assert.equal(page.counts.blockedHttpDestinations, 0);
      console.log(width+'px: signature, formatting, preferences, uploads, resume after reload and send.');
    } finally { await page.close(); }
  }
} finally { await browser.close(); }
