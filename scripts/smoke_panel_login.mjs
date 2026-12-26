// node scripts/smoke_panel_login.mjs [chromium-path] (Node 22+, Python with panel dependencies)
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2] || [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  '/usr/bin/google-chrome', '/usr/bin/chromium',
].find(path => path && existsSync(path));
assert(chrome, 'Pass the Chromium executable path');

// Render the actual panel templates without loading the local owner's .env or starting any services.
// The Python API tests exercise authentication and session issuance. This fixture checks the browser UI.
const target = '/mail/thread/42';
const pages = JSON.parse(execFileSync(process.env.MAIL_TEST_PYTHON || 'python', ['-B', '-X', 'utf8', '-c', `
import base64, json, os, sys, tempfile
from pydantic import SecretStr
sys.path.insert(0, os.getcwd())
with tempfile.TemporaryDirectory() as directory:
    os.chdir(directory)
    from src.api import panel_login
    from src.api.security import CONTENT_SECURITY_POLICY
    from src.config import settings
    settings.app_totp_secret = SecretStr(base64.b32encode(b"12345678901234567890").decode())
    target = sys.argv[1]
    challenge = "x" * 43
    print(json.dumps(dict(
        csp=CONTENT_SECURITY_POLICY,
        password=panel_login.login_page(target).body.decode(),
        passwordError=panel_login.login_page(target, "Неверный логин или пароль. Попробуйте ещё раз.", 401).body.decode(),
        code=panel_login.challenge_page(challenge, target).body.decode(),
        codeError=panel_login.challenge_page(challenge, target, "Код не принят. Введите новый код из приложения.", 401).body.decode(),
    )))
    os.chdir(sys.path[0])
`, target], {
  cwd:fileURLToPath(new URL('../', import.meta.url)), encoding:'utf8',
  env:Object.fromEntries(['PATH','LD_LIBRARY_PATH','SystemRoot','TEMP','TMP','TMPDIR','HOME','USERPROFILE'].map(key => [key, process.env[key]])),
}));
const branding = new Map([
  ['/static/mail-logo.svg', await readFile(new URL('../static/mail-logo.svg', import.meta.url))],
  ['/static/mail-bird.svg', await readFile(new URL('../static/mail-bird.svg', import.meta.url))],
]);
const server = createServer(async (req, res) => {
  const url = new URL(req.url, 'http://fixture.invalid');
  function html(body, status = 200) {
    res.writeHead(status, {'Content-Type':'text/html; charset=utf-8', 'Cache-Control':'no-store',
      'Content-Security-Policy':pages.csp});
    res.end(body);
  }
  if (branding.has(url.pathname)) {
    res.writeHead(200, {'Content-Type':'image/svg+xml'});
    return res.end(branding.get(url.pathname));
  }
  if (url.pathname === target) return html('<p id="thread">42</p>');
  if (url.pathname !== '/login') return html('Unknown path', 404);
  if (req.method === 'GET' && url.searchParams.get('next') === target) return html(pages.password);
  if (req.method === 'POST') {
    let body = '';
    for await (const chunk of req) body += chunk;
    const data = new URLSearchParams(body);
    if (data.get('next') === target && data.get('username') === 'owner') {
      return data.get('password') === 'fixture-only' ? html(pages.code) : html(pages.passwordError, 401);
    }
    if (data.get('challenge') === 'x'.repeat(43) && url.searchParams.get('next') === target) {
      if (data.get('code') !== '287082') return html(pages.codeError, 401);
      res.writeHead(303, {Location:target});
      return res.end();
    }
  }
  html('Unexpected form fields or missing thread', 400);
});

async function exercise(page, port, width, height, theme) {
  const mobile = width <= 700;
  const {click, set, until, visible} = browserFormControls(page, mobile);
  const resize = h => page.command('Emulation.setDeviceMetricsOverride', {width, height:h, deviceScaleFactor:1, mobile});
  const submit = 'button[type=submit]';
  async function check(step, error = false) {
    const field = step === 1 ? '#password' : '#code';
    await until('Step ' + step + ' with expected alert state', async () => await visible(field) &&
      !!await visible('[role=alert]') === error && await page.inspect('document.readyState === "complete"'));
    const form = await page.inspect(`(() => {
      const form = document.querySelector('form.mail-login');
      const controls = [...form.querySelectorAll('input:not([type=hidden]), button, a')];
      return {
        theme:getComputedStyle(document.documentElement).colorScheme,
        step:form.querySelector('.step').textContent.trim(),
        logo:form.querySelector('img').naturalWidth > 0 &&
          form.querySelector('img').getAttribute('src') === '/static/mail-logo.svg?v=swallow-1' &&
          document.querySelector('link[rel=icon]')?.getAttribute('href') === '/static/mail-bird.svg?v=swallow-1',
        fits:document.documentElement.scrollWidth <= innerWidth && form.getBoundingClientRect().top >= -1 &&
          form.getBoundingClientRect().bottom <= innerHeight+1 && controls.every(el => el.scrollWidth <= el.clientWidth+1),
        touch:controls.every(el => el.getBoundingClientRect().height >= 44),
        fresh:controls.filter(el => el.type === 'password' || el.name === 'code').every(el => el.value === ''),
      };
    })()`);
    assert.equal(form.theme, theme);
    assert.equal(form.step, 'Шаг ' + step + ' из 2');
    assert(form.fits && form.logo && form.fresh, 'Form at ' + width + 'px: ' + JSON.stringify(form));
    if (mobile) assert(form.touch, 'Small tap target at ' + width);
    if (process.env.MAIL_LOGIN_SHOTS) {
      const label = (step === 1 ? 'password' : 'code') + (error ? '-error' : '');
      const {data} = await page.command('Page.captureScreenshot', {format:'png'});
      await writeFile(join(process.env.MAIL_LOGIN_SHOTS, 'login-' + width + '-' + label + '.png'), Buffer.from(data, 'base64'));
    }
  }
  async function credentials(password) {
    await set('#username', 'owner');
    await set('#password', password);
    await click(submit);
  }
  await resize(height);
  await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
  await page.command('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme', value:theme}]});
  await page.navigate('http://127.0.0.1:' + port + '/login?next=' + encodeURIComponent(target));
  await check(1);
  await credentials('incorrect');
  await check(1, true);
  await credentials('fixture-only');
  await check(2);
  await click('a.restart');
  await until('Restart keeps selected thread', () => visible('#username'));
  if (mobile) await resize(300);
  await credentials('fixture-only');
  await until('Code field', () => visible('#code'));
  await set('#code', '12345');
  assert(await page.inspect('!document.querySelector("#code").validity.valid'));
  await set('#code', '000000');
  await click(submit);
  await until('Code error', () => visible('[role=alert]'));
  await resize(height);
  await check(2, true);
  await set('#code', '287082');
  await click(submit);
  await until('Thread reached after retry', () => visible('#thread'));
  assert.deepEqual(page.counts, {runtimeExceptions:0, blockedHttpDestinations:0});
  console.log('PASS ' + width + 'px ' + theme + ': login, code, errors, restart and thread destination');
}

let browser;
try {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome, port, {width:1440, height:900}, 8000);
  for (const [width, height, theme] of [[1440,900,'light'], [768,1024,'dark'], [390,844,'dark'], [320,568,'light']]) {
    const page = await browser.page();
    try { await exercise(page, port, width, height, theme); }
    finally { await page.close(); }
  }
} finally {
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
