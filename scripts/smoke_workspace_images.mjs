// Run: node scripts/smoke_workspace_images.mjs [python] [chromium]
// Requires Node 22+, Chromium/Chrome/Edge and the project's Python dependencies.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { cp, mkdtemp, readFile, rm } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';

const root = fileURLToPath(new URL('..', import.meta.url));
const python = process.argv[2] ?? join(root, '.venv',
  process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const chromium = process.argv[3] ?? [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  process.env['ProgramFiles(x86)'] && join(process.env['ProgramFiles(x86)'], 'Microsoft/Edge/Application/msedge.exe'),
  '/usr/bin/chromium', '/usr/bin/google-chrome',
].find(path => path && existsSync(path));
assert(chromium, 'Pass the path to a Chrome-family browser as the second argument');

const media = 'https://mail-images.invalid';
const image = `${media}/main.png`;
const siblingImage = `${media}/sibling.png`;
const otherImage = `${media}/other.png`;
const redirectDestination = 'https://other-images.invalid/redirected.png';
const png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/qp0AAAAASUVORK5CYII=';
const mailbox = {folder: 'Smoke IMAP', uid_validity: 314, uid: 57};
const headerProbe = 'smoke-header-probe';
const revisedSubject = `Re: Revised <${headerProbe}>${'LongSubject'.repeat(20)}</${headerProbe}>`;
const siblingRecipient = `<${headerProbe}>Recipient</${headerProbe}>`;
const geometryCardCount = 46;
const geometryTitle = 'Reader scroll fixture';
const geometryBody = 'Synthetic geometry message';
const seed = String.raw`
import socket, sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
sys.path.insert(0, sys.argv[1])

import uvicorn
from src.db import AsyncSessionLocal, Email, Thread
from src.db.archive_models import EmailMailbox
from src.main import app
from src.mail.events import mail_events

original_lifespan = app.router.lifespan_context

def original(subject, addressing):
    raw = (
        "From: fixture@example.test\r\nSubject: " + subject +
        "\r\n" + addressing + "\r\n\r\nSynthetic original"
    ).encode("ascii")
    digest = sha256(raw).hexdigest()
    path = Path("mail-storage").resolve() / digest[:2] / (digest + ".eml")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return str(path)

@asynccontextmanager
async def seeded(app):
    async with original_lifespan(app):
        async with AsyncSessionLocal() as db:
            now = datetime.now(UTC)
            thread = Thread(id=1, subject="Image consent smoke")
            db.add(thread)
            await db.flush()
            db.add_all([
                Email(id=1, thread_id=1, message_id="smoke-primary", sender="Primary fixture",
                      subject="Image consent smoke", body_text="Primary test body",
                      raw_archive_path=original("Image consent smoke",
                          'To: "Doe, Jane" <primary-to@example.test>\r\nCc: primary-cc@example.test'),
                      body_html='<p>Primary test body</p><img src="${image}" alt="Main fixture">'
                                '<video src="${media}/video.mp4" poster="${media}/poster.png">'
                                '<source src="${media}/source.mp4"></video>'
                                '<audio src="${media}/audio.mp3"></audio>',
                      received_at=now),
                Email(id=2, thread_id=1, message_id="smoke-sibling", sender="Sibling fixture",
                      imap_identifiers=["smoke-primary"],
                      subject='${revisedSubject}', body_text="Sibling test body",
                      raw_archive_path=original('${revisedSubject}',
                          'Cc: "${siblingRecipient}" <sibling-cc@example.test>\r\nBcc: blind@example.test'),
                      body_html='<p>Sibling test body</p><img src="${siblingImage}" alt="Sibling image">',
                      received_at=now - timedelta(minutes=1)),
                Email(id=3, message_id="smoke-other", sender="Other fixture",
                      subject="Other thread", body_text="Other test body",
                      body_html='<p>Other test body</p><img src="${otherImage}" alt="Other image">',
                      received_at=now - timedelta(minutes=2)),
            ])
            db.add(Thread(id=2, subject="${geometryTitle}"))
            await db.flush()
            db.add_all([
                Email(id=100 + i, thread_id=2, message_id=f"smoke-geometry-{i}",
                      sender="Geometry fixture",
                      subject=f"Changed topic {i}" if i else "${geometryTitle}",
                      body_text="\n".join(["${geometryBody}"] * 12),
                      received_at=now - timedelta(days=7, minutes=${geometryCardCount} - i))
                for i in range(${geometryCardCount})
            ])
            await db.commit()
        yield

@app.post("/__smoke/add-older-message/{sequence}", status_code=204)
async def add_older_message(sequence: int):
    async with AsyncSessionLocal() as db:
        subject = "fWd: Re: FW: IMAGE   consent smoke"
        db.add(Email(id=3 + sequence, thread_id=1, message_id=f"smoke-older-{sequence}",
                     sender=f"Older fixture {sequence}", subject=subject,
                     raw_archive_path=original(subject, f"To: older-{sequence}@example.test"),
                     body_text="An older message for quiet refresh",
                     received_at=datetime.now(UTC) - timedelta(days=sequence)))
        await db.commit()
    mail_events.changed()

@app.post("/__smoke/archive-locations", status_code=204)
async def archive_locations():
    async with AsyncSessionLocal() as db:
        # The same UID can identify a different message in a new mailbox generation.
        db.add_all([
            EmailMailbox(email_id=email_id, folder="${mailbox.folder}", uid=${mailbox.uid},
                         uid_validity=validity, last_seen_at=datetime.now(UTC))
            for email_id, validity in [(1, ${mailbox.uid_validity}), (3, ${mailbox.uid_validity + 1})]
        ])
        await db.commit()

@app.post("/__smoke/sync", status_code=204)
async def signal_sync():
    mail_events.changed()

@app.post("/__smoke/update-primary-headers", status_code=204)
async def update_primary_headers():
    async with AsyncSessionLocal() as db:
        primary = await db.get(Email, 1)
        primary.raw_archive_path = original("Re: Header-only update",
            "To: refreshed-to@example.test\r\nCc: refreshed-cc@example.test")
        await db.commit()
    mail_events.changed()

@app.post("/__smoke/replace-primary-content", status_code=204)
async def replace_primary_content():
    async with AsyncSessionLocal() as db:
        primary = await db.get(Email, 1)
        primary.raw_archive_path = original("Re: Replacement subject", "To: replacement-to@example.test")
        primary.body_text = "Replacement plain-text fallback"
        primary.body_html = '<p>Replacement formatted body</p><img src="${image}" alt="Main fixture">'
        await db.commit()
    mail_events.changed()

app.router.lifespan_context = seeded
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    print(listener.getsockname()[1], flush=True)
    uvicorn.Server(uvicorn.Config(app, proxy_headers=False, access_log=False)).run(sockets=[listener])
`;

async function waitFor(description, probe, ms = 7000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const result = await probe();
    if (result) return result;
    await delay(35);
  }
  throw new Error(`Timed out: ${description}`);
}

async function connect(url) {
  const ws = new WebSocket(url);
  const pending = new Map();
  const listeners = new Map();
  let id = 0;
  ws.addEventListener('message', ({data}) => {
    const message = JSON.parse(data);
    if (!message.id) return listeners.get(message.method)?.(message.params);
    const reply = pending.get(message.id);
    if (!reply) return;
    pending.delete(message.id);
    if (message.error) reply.reject(new Error(message.error.message));
    else reply.resolve(message.result);
  });
  ws.addEventListener('close', () => {
    for (const reply of pending.values()) reply.reject(new Error('DevTools connection closed'));
    pending.clear();
  });
  await once(ws, 'open', {signal: AbortSignal.timeout(7000)});
  return {
    ws,
    on: (method, listener) => listeners.set(method, listener),
    send(method, params = {}) {
      const request = ++id;
      return new Promise((resolve, reject) => {
        const timeout = setTimeout(() => {
          pending.delete(request);
          reject(new Error(`Timed out: ${method}`));
        }, 7000);
        const finish = callback => value => { clearTimeout(timeout); callback(value); };
        pending.set(request, {resolve: finish(resolve), reject: finish(reject)});
        ws.send(JSON.stringify({id: request, method, params}));
      });
    },
  };
}

const opencodeTemp = join(tmpdir(), 'opencode');
const work = await mkdtemp(join(existsSync(opencodeTemp) ? opencodeTemp : tmpdir(), 'workspace-image-smoke-'));
let app, chrome, cdp, appLog = '', chromeLog = '', phase = 'startup';
const external = [];
const failed = new Map();
const intercepted = new Map();
const interceptedUrls = [];
const requestErrors = [];
const securityLogs = [];
try {
  // Copy only browser assets. This cwd has no .env, mailbox, or project database.
  await cp(join(root, 'static'), join(work, 'static'), {recursive: true});
  await cp(join(root, 'design/mail-workspace.html'), join(work, 'design/mail-workspace.html'));
  const osVars = /^(PATH|SYSTEMROOT|WINDIR|SYSTEMDRIVE|TEMP|TMP|HOME)$/i;
  const env = {
    ...Object.fromEntries(Object.entries(process.env).filter(([name]) => osVars.test(name))),
    IMAP_ENABLED: 'false',
    MAIL_SYNC_ON_START: 'false',
    DATABASE_USE_POSTGRES: 'false',
    // Concurrent fixture writes and API reads must not share one SQLite transaction.
    DATABASE_URL: 'sqlite+aiosqlite:///smoke.sqlite3',
    APP_AUTH_ENABLED: 'false',
  };
  app = spawn(python, ['-c', seed, root], {cwd: work, env, stdio: ['ignore', 'pipe', 'pipe']});
  let appOutput = '';
  app.stdout.on('data', chunk => appOutput += chunk);
  app.stderr.on('data', chunk => appLog += chunk);
  app.on('error', error => appLog += error);
  const appPort = await waitFor('synthetic FastAPI port', () => appOutput.match(/^(\d+)\r?\n/)?.[1]);
  const origin = `http://127.0.0.1:${appPort}`;
  await waitFor('synthetic app startup', async () => {
    try { return (await fetch(`${origin}/health`, {signal: AbortSignal.timeout(500)})).ok; }
    catch { return false; }
  });
  chrome = spawn(chromium, [
    '--headless', '--no-first-run', '--no-default-browser-check',
    '--disable-background-networking', '--disable-component-update', '--disable-sync',
    // Keep the sandboxed frame in this CDP target; the iframe sandbox itself remains enforced.
    '--disable-site-isolation-trials', '--disable-features=IsolateSandboxedIframes',
    // Chromium bypasses the proxy for loopback; other traffic cannot leave this machine.
    '--proxy-server=http://127.0.0.1:1', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
    '--remote-debugging-port=0', `--user-data-dir=${join(work, 'browser')}`,
    '--window-size=1400,1000', 'about:blank',
  ], {stdio: ['ignore', 'ignore', 'pipe']});
  chrome.stderr.on('data', chunk => chromeLog += chunk);
  chrome.on('error', error => chromeLog += error);
  const portFile = join(work, 'browser/DevToolsActivePort');
  const debugPort = await waitFor('Chromium DevTools port', async () => {
    try { return (await readFile(portFile, 'utf8')).split('\n')[0]; }
    catch { return false; }
  });
  const tabs = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`)).json();
  cdp = await connect(tabs.find(tab => tab.type === 'page' && tab.url === 'about:blank').webSocketDebuggerUrl);
  const {send, on} = cdp;
  const response = requestId => send('Fetch.fulfillRequest', {
    requestId, responseCode: 200, body: png,
    responseHeaders: [
      {name: 'Content-Type', value: 'image/png'},
      {name: 'Cache-Control', value: 'no-store'},
    ],
  });
  const jsonResponse = (requestId, fixture, responseCode = 200) => send('Fetch.fulfillRequest', {
    requestId, responseCode,
    responseHeaders: [{name: 'Content-Type', value: 'application/json'}, {name: 'Cache-Control', value: 'no-store'}],
    body: Buffer.from(JSON.stringify(fixture)).toString('base64'),
  });
  let hold = false, redirect = false, servedRedirectId, syncConnected = false;
  let holdThreadList = true, threadListRequest, startupEventsRequest;
  let offerSmokeFolder = false, smokeFolderArchived = false, omitLocalAlias = false, localWithoutAlias = 0;
  let lazyReader = false, lazyRevision = 1, thirdRevision = 1, localLists = 0;
  const lazyDetails = [], bodyReads = [];
  const offFolder = {folder: 'Off-folder fixture', uid_validity: 928, uid: 88};
  const thirdLocation = {...offFolder, uid: 89};
  const lazyAttachmentScope = {attachment_context: 'f'.repeat(64), attachment_location: offFolder,
    attachment_expires_at: 1800000300, attachment_server_time: 1800000000};
  const lazyManifest = 'lazy-manifest';
  let lazyManifestReads = 0;
  const pendingCard = (location, revision, sender, subject) => ({
    ...location, sender, subject, to: [], cc: [], received_at: '2026-11-26T09:00:00Z', unread: false,
    mailbox_locations: [location], body_context: `context-${location.uid}-${revision}`,
    body_binding: `binding-${location.uid}-${revision}`, attachments: [], truncated: false,
    formatted: null, body_text: '',
  });
  const lazySibling = () => pendingCard(offFolder, lazyRevision, 'Off-folder sender', 'Off-folder subject');
  const lazyThird = () => pendingCard(thirdLocation, thirdRevision, 'Third sender', 'Third subject');
  const hydratedCard = (fixture, body, locations = fixture.mailbox_locations) => ({
    ...fixture, body_binding: null, body_text: body, mailbox_locations: locations,
  });
  on('Network.requestWillBeSent', event => {
    const url = new URL(event.request.url);
    if (/^https?:$/.test(url.protocol) && url.origin !== origin) {
      external.push({id: event.requestId, url: url.href, type: event.type});
    }
  });
  on('Network.responseReceived', ({response}) => {
    if (response.url.startsWith(origin+'/api/workspace/threads?') && response.status===200) localLists++;
    if (response.url === `${origin}/api/workspace/events` && response.status === 200) syncConnected = true;
  });
  on('Network.loadingFailed', event => failed.set(event.requestId, event));
  on('Log.entryAdded', ({entry}) => {
    if (entry.source === 'security') securityLogs.push(entry.text);
  });
  on('Fetch.requestPaused', event => {
    const url = new URL(event.request.url);
    if (url.origin === origin) {
      if (holdThreadList && url.pathname === '/api/workspace/events') {
        // The stream sends sync on connect. Defer that reconcile until the manual list scenarios finish.
        startupEventsRequest = event.requestId;
        return;
      }
      if (holdThreadList && url.pathname === '/api/workspace/threads') {
        threadListRequest = event.requestId;
        return;
      }
      // Use real local details, except while simulating the loss of a once-verified alias.
      if (omitLocalAlias && url.pathname === '/api/workspace/threads/thread-1') {
        void (async () => {
          const actual = await fetch(url, {signal: AbortSignal.timeout(3000)});
          assert.equal(actual.status, 200);
          const messages = await actual.json();
          const primary = messages.find(message => message.id === 1);
          assert.deepEqual(primary?.mailbox_locations, [mailbox]);
          primary.mailbox_locations = [];
          await jsonResponse(event.requestId, messages);
          localWithoutAlias += 1;
        })().catch(error => requestErrors.push(error));
        return;
      }
      let fixture;
      const meta = {sender: 'Primary fixture', received_at: '2026-11-26T10:00:00Z', unread: false};
      if (lazyReader && url.pathname === '/api/workspace/folders/message-body') {
        const binding = Object.entries(event.request.headers)
          .find(([key]) => key.toLowerCase() === 'x-mail-body-binding')?.[1];
        bodyReads.push({binding, event, search: url.search});
        return;
      } else if (lazyReader && url.pathname === `/api/workspace/folders/attachments/manifest/${lazyManifest}`) {
        lazyManifestReads += 1;
        fixture = {...lazyAttachmentScope, attachments: ['lazy-document.txt'], live_attachments: [{
          part_id: 0, display_index: 0, filename: 'lazy-document.txt', binding: 'lazy-document',
          original_sha256: 'e'.repeat(64),
        }]};
      } else if (offerSmokeFolder && url.pathname === '/api/workspace/folders') {
        fixture = {enabled: true, folders: [{path: mailbox.folder, delimiter: '/', selectable: true,
          kind: 'other', unread_count: 0}]};
      } else if (offerSmokeFolder && url.searchParams.get('path') === mailbox.folder) {
        if (url.pathname === '/api/workspace/folders/threads') {
          fixture = {uid_validity: mailbox.uid_validity, total: 1, scanned: 1, has_more: false,
            archived: smokeFolderArchived, threads: [{...meta, uids: [mailbox.uid], subject: 'Live IMAP fixture',
              message_count: 1, search_text: 'Live IMAP fixture'}]};
        } else if (url.pathname === '/api/workspace/folders/messages' &&
          url.searchParams.get('uid_validity') === String(mailbox.uid_validity) &&
          url.searchParams.get('uids') === String(mailbox.uid)) {
          const body = 'Primary test body';
          fixture = {partial: false, messages: [{...meta, folder: mailbox.folder, uid: mailbox.uid,
             archive_id: smokeFolderArchived ? 1 : null, mailbox_locations: smokeFolderArchived ? [mailbox] : [],
             subject: smokeFolderArchived ? 'Re: Archive detail subject' : 'FW: Live IMAP fixture',
             to: [smokeFolderArchived ? 'archive-to@example.test' : 'live-to@example.test'], cc: [],
              sent_at: null, attachments: ['synthetic.txt'], truncated: false, body_text: body,
             formatted: {html: `<p>${body}</p>`, html_with_media: `<p>${body}</p><img src="${image}" alt="Main fixture">`}}]};
          if (lazyReader) {
            lazyDetails.push(url.searchParams.get('layout'));
            fixture.messages.push(lazySibling(), lazyThird());
          }
        }
      }
      if (fixture) {
        void jsonResponse(event.requestId, fixture).catch(error => requestErrors.push(error));
        return;
      }
      void send('Fetch.continueRequest', {requestId: event.requestId}).catch(error => requestErrors.push(error));
      return;
    }
    interceptedUrls.push(url.href);
    if ([image, siblingImage, otherImage].includes(url.href) && event.resourceType === 'Image') {
      intercepted.set(event.networkId, event);
      if (redirect) {
        void send('Fetch.fulfillRequest', {
          requestId: event.requestId, responseCode: 302,
          responseHeaders: [
            {name: 'Location', value: redirectDestination},
            {name: 'Cache-Control', value: 'no-store'},
          ],
        }).then(() => { servedRedirectId = event.networkId; }).catch(error => requestErrors.push(error));
      } else if (!hold) void response(event.requestId).catch(error => requestErrors.push(error));
    } else {
      void send('Fetch.failRequest', {requestId: event.requestId, errorReason: 'BlockedByClient'})
        .catch(error => requestErrors.push(error));
    }
  });
  await send('Network.enable');
  await send('Page.enable');
  await send('Log.enable');
  await send('Network.setCacheDisabled', {cacheDisabled: true});
  await send('Fetch.enable', {patterns: [{urlPattern: 'http*', requestStage: 'Request'}]});
  await send('Page.addScriptToEvaluateOnNewDocument', {source: `
    if (window === window.top) {
      window.smokeImageMessages = [];
      window.addEventListener('message', event => {
        if (event.data?.type !== 'mail-image-settled') return;
        const frame = [...document.querySelectorAll('iframe')]
          .find(candidate => candidate.contentWindow === event.source);
        window.smokeImageMessages.push({origin: event.origin, ok: event.data.ok, title: frame?.title});
      });
    }
  `});
  await send('Page.navigate', {url: `${origin}/`});

  async function evaluate(expression, contextId) {
    const result = await send('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true, contextId});
    assert(!result.exceptionDetails, result.exceptionDetails?.exception?.description ?? expression);
    return result.result.value;
  }
  const q = selector => `document.querySelector(${JSON.stringify(selector)})`;
  const visible = selector => `(${q(selector)}?.getClientRects().length > 0)`;
  async function click(selector) {
    await waitFor(`visible ${selector}`, () => evaluate(visible(selector)));
    const {x, y} = await evaluate(`(() => {
      const element = ${q(selector)};
      element.scrollIntoView({block: 'center', behavior: 'instant'});
      const {x, y, width, height} = element.getBoundingClientRect();
      return {x: x + width / 2, y: y + height / 2};
    })()`);
    await send('Input.dispatchMouseEvent', {type: 'mousePressed', x, y, button: 'left', clickCount: 1});
    await send('Input.dispatchMouseEvent', {type: 'mouseReleased', x, y, button: 'left', clickCount: 1});
  }
  const main = '[data-mail-index="0"]';
  const sibling = '[data-mail-index="1"]';
  const summary = `${main} > summary`;
  const siblingSummary = `${sibling} > summary`;
  const content = `${main} [data-mail-content]`;
  const control = `${main} [data-mail-action="media"]`;
  const status = `${main} [data-mail-image-status]`;
  const dialog = '#mediaDialog';
  const always = '#alwaysLoadImages';
  const frame = `${content} iframe[title="Main fixture"]`;
  const thread = '[data-thread="thread-1"]';
  const otherThread = '[data-thread="email-3"]';
  const cardText = card => evaluate(`${q(card)}.innerText`);
  const subjectText = card => evaluate(`${q(`${card} > summary .msg-subject`)}?.textContent`);
  async function waitForLocalFixture(subject, recipient) {
    let observed;
    try {
      return await waitFor(`committed fixture headers for ${subject}`, async () => {
        const response = await fetch(`${origin}/api/workspace/threads/thread-1`, {signal: AbortSignal.timeout(3000)});
        if (!response.ok) throw new Error(`detail API returned ${response.status}: ${await response.text()}`);
        observed = (await response.json()).find(message => message.id === 1);
        return observed?.subject === subject && observed.to?.includes(recipient) && observed;
      });
    } catch (error) {
      throw new Error(`${error.message}; API last returned subject=${JSON.stringify(observed?.subject)}, ` +
        `to=${JSON.stringify(observed?.to)}`, {cause: error});
    }
  }
  async function checkPrimaryHeaders(refreshed = false) {
    const text = await cardText(main);
    if (refreshed) {
      assert.equal(await subjectText(main), 'Тема: Re: Header-only update');
      assert.match(text, /refreshed-to@example\.test/);
      assert.match(text, /refreshed-cc@example\.test/);
      assert.doesNotMatch(text, /primary-(?:to|cc)@example\.test|sibling-cc@example\.test/);
      return;
    }
    assert.match(text, /Doe, Jane/);
    const recipient = main+' [data-message-headers] [data-contact]';
    assert.doesNotMatch(text, /primary-to@example\.test/);
    await click(recipient);
    assert.match(await cardText(main), /primary-to@example\.test/);
    assert.equal(await evaluate(q(recipient)+'.getAttribute("aria-expanded")'),'true');
    await click(recipient);
    assert.doesNotMatch(await cardText(main), /primary-to@example\.test/);
    assert.match(text, /primary-cc@example\.test/);
    assert.equal(await subjectText(main), undefined);
    assert.doesNotMatch(text, /Image consent smoke|sibling-cc@example\.test/i);
  }
  const settled = [];
  const buttonState = (text, button = control) => waitFor(`image button: ${text}`, () => evaluate(
    `${visible(button)} && ${q(button)}.textContent.trim() === ${JSON.stringify(text)}`));
  async function expectRequests(expected) {
    const urls = typeof expected === 'number' ? Array(expected).fill(image) : expected;
    // Negative assertions have no server response to await: allow an event-loop/network turn.
    await delay(250);
    // DevTools can emit requestWillBeSent for a redirect that CSP blocks before Fetch interception.
    const observed = external.filter(({id, url}) => !(id === servedRedirectId && url === redirectDestination));
    assert.deepEqual(observed.map(({url, type}) => ({url, type})),
      urls.map(url => ({url, type: 'Image'})), phase);
    assert.deepEqual(interceptedUrls, urls,
      'only original image URLs may reach the browser network interception boundary');
    for (const {id} of observed) {
      const request = intercepted.get(id);
      assert(request, 'actual external image request was intercepted before reaching the network');
      assert(!Object.keys(request.request.headers).some(name => name.toLowerCase() === 'referer'),
        'browser must not send Referer on external images');
    }
    assert.deepEqual(requestErrors, []);
    return observed.at(-1);
  }
  async function blocked(count) {
    await buttonState('Показать изображения…');
    assert.equal(await evaluate(`Boolean(${q(`${content} :is(iframe, img)`)})`), false,
      'image/viewer not present without consent');
    await expectRequests(count);
  }
  async function promptConsent() {
    await buttonState('Показать изображения…');
    await click(control);
    await waitFor('consent dialog', () => evaluate(`${q(dialog)}.open`));
    assert.equal(await evaluate(`${q(always)}?.checked`), false, 'checkbox starts unchecked');
    const text = await evaluate(`${q(dialog)}.textContent`);
    assert.match(text, /IP/i);
    assert.match(text, /открыти[ея] письма/iu);
    assert.match(text, /изображен/iu);
    assert.match(text, /только на этот просмотр/iu);
    assert.match(text, /не отзывают уже отправленные запросы/iu);
  }
  const consent = () => click(`${dialog} button[value="load"]`);
  async function loaded(expected, card = main, title = 'Main fixture') {
    const area = `${card} [data-mail-content]`;
    const viewer = `${area} iframe[title="${title}"]`;
    await buttonState('Убрать изображения', `${card} [data-mail-action="media"]`);
    assert.equal(await evaluate(`${q(`${card} [data-mail-image-status]`)}.textContent`), 'Изображения показаны.');
    assert.equal(await evaluate(`${q(dialog)}.open`), false);
    assert.equal(await evaluate(visible(viewer)), true);
    assert.deepEqual(await evaluate(`[
      ${q(viewer)}.getAttribute('sandbox'), ${q(viewer)}.referrerPolicy, ${q(viewer)}.contentDocument === null
    ]`), ['allow-scripts', 'no-referrer', true]);
    assert.equal(await evaluate(`Boolean(${q(`${area} :is(img, video, audio, source, object, embed)`)})`), false);
    assert.equal(await evaluate(`document.querySelectorAll(${JSON.stringify(`${area} iframe`)}).length`), 1);
    settled.push({origin: 'null', ok: true, title});
    assert.deepEqual(await evaluate('window.smokeImageMessages'), settled);
    const {url} = await expectRequests(expected);
    // Bind to the currently displayed iframe, not a frame ID from a past network event.
    const {root: document} = await send('DOM.getDocument', {depth: 0});
    const {nodeId} = await send('DOM.querySelector', {nodeId: document.nodeId, selector: viewer});
    assert(nodeId, 'the approved viewer remains attached');
    const {node: {frameId}} = await send('DOM.describeNode', {nodeId});
    assert(frameId, 'the approved viewer has a current CDP frame');
    const {executionContextId} = await send('Page.createIsolatedWorld', {frameId, worldName: 'smoke'});
    assert.deepEqual(await evaluate(`(async () => {
      const image = document.querySelector('img');
      await image.decode();
      return [location.pathname, image.currentSrc, image.complete, image.naturalWidth, image.naturalHeight];
    })()`, executionContextId), ['/static/mail-image.html', url, true, 1, 1]);
  }
  async function pendingRequest(count) {
    await buttonState('Отменить загрузку');
    const requestAtPosition = () => external.filter(({url}) => url === image)[count - 1];
    await waitFor('pending image intercepted', () => intercepted.has(requestAtPosition()?.id));
    await expectRequests(count);
    return requestAtPosition().id;
  }
  async function pending(count) {
    hold = true;
    await promptConsent();
    await consent();
    return pendingRequest(count);
  }
  const canceled = id => waitFor('browser canceled pending image', () => failed.get(id)?.canceled);
  async function reloadWorkspace() {
    let pageLoaded = false;
    on('Page.loadEventFired', () => { pageLoaded = true; });
    syncConnected = false;
    await send('Page.reload');
    await waitFor('workspace navigation reloaded', () => pageLoaded);
    settled.length = 0;
  }
  async function siblingCollapsed() {
    assert.equal(await evaluate(`${q(sibling)}?.open`), false);
    assert.equal(await evaluate(`Boolean(${q(`${sibling} iframe`)})`), false);
  }
  async function quietRefresh(sequence) {
    await waitFor('workspace sync stream connected', () => syncConnected);
    assert(await evaluate(`window.smokePreviousCard = ${q(main)}; window.smokePreviousCard?.open`),
      'fixture starts with the primary card open');
    const response = await fetch(`${origin}/__smoke/add-older-message/${sequence}`, {
      method: 'POST', headers: {Origin: origin}, signal: AbortSignal.timeout(3000),
    });
    assert.equal(response.status, 204, await response.text());
    await waitFor('quiet refresh recreates the first card and adds the older sibling', () => evaluate(`(
      !window.smokePreviousCard.isConnected && ${q(main)}?.open &&
      ${q(`${main} > summary strong`)}?.textContent === "Primary fixture" &&
      ${q(`[data-mail-index="${sequence + 1}"] > summary strong`)}?.textContent === "Older fixture ${sequence}"
    )`));
  }
  async function reopenMain() {
    // Wait for the native toggle event before reopening; Chromium can coalesce rapid toggles.
    await evaluate(`window.smokeMainClosed = false;
      ${q(main)}.addEventListener('toggle', event => {
        window.smokeMainClosed = !event.currentTarget.open;
      }, {once: true})`);
    await click(summary);
    await waitFor('first message closed before reopening', () => evaluate(
      `window.smokeMainClosed && !${q(main)}.open && !${q(frame)}`));
    await click(summary);
    await waitFor('first message reopened', () => evaluate(`${q(main)}.open`));
  }

  phase = 'primary route handles loading, empty and error states';
  const listStatus = q('#rows [role="status"]');
  await waitFor('loading skeleton at the primary route', () => evaluate(
    `location.pathname === '/' && ${visible('#rows [aria-busy="true"]')}`));
  await waitFor('first thread list request', () => threadListRequest);
  await jsonResponse(threadListRequest, {threads: [], has_more: false});
  await waitFor('empty inbox', () => evaluate(`${listStatus}?.textContent === 'Веток не найдено.'`));
  threadListRequest = undefined;
  await click('.list-menu summary');
  await click('#menuRefresh');
  await waitFor('next thread list request', () => threadListRequest);
  await waitFor('refresh returns to the loading skeleton', () => evaluate(visible('#rows [aria-busy="true"]')));
  await jsonResponse(threadListRequest, {detail: 'Synthetic list failure'}, 503);
  await waitFor('inbox error', () => evaluate(`${listStatus}?.textContent === 'Не удалось загрузить переписку.'`));
  await waitFor('startup event stream intercepted', () => startupEventsRequest);
  holdThreadList = false;
  await click('.list-menu summary');
  await click('#menuRefresh');

  phase = 'primary route loads the live synthetic thread after refresh';
  await waitFor('seeded thread at the primary route', () => evaluate(`location.pathname === '/' && ${visible(thread)}`));
  await send('Fetch.continueRequest', {requestId: startupEventsRequest});

  phase = 'before consent and after declining with checkbox checked';
  await blocked(0);
  phase = 'message subjects stay compact when collapsed and wrap when open';
  assert.equal(await subjectText(sibling), `Тема: ${revisedSubject}`);
  assert(await evaluate(`${visible(`${siblingSummary} .msg-preview`)} && !${visible(`${siblingSummary} .msg-role`)}`));
  await send('Emulation.setDeviceMetricsOverride', {width: 375, height: 900, deviceScaleFactor: 1, mobile: false});
  await click('[data-pane-target="reader"]');
  const siblingSubject = q(`${siblingSummary} .msg-subject`);
  const collapsed = await evaluate(`({height: ${siblingSubject}.clientHeight,
    ellipsized: ${siblingSubject}.scrollWidth > ${siblingSubject}.clientWidth})`);
  assert(collapsed.height > 0 && collapsed.ellipsized, 'long collapsed subject is one clipped line');
  await click(`${siblingSummary} .msg-subject`);
  await waitFor('sibling message open', () => evaluate(`${q(sibling)}.open`));
  assert(await evaluate(`${siblingSubject}.clientHeight > ${collapsed.height} &&
    ${siblingSubject}.clientWidth >= ${siblingSubject}.scrollWidth &&
    ${q('#reader')}.clientWidth >= ${q('#reader')}.scrollWidth`), 'long open subject wraps within the narrow reader');
  assert(await evaluate(`${siblingSubject}.previousElementSibling.matches('strong') &&
    !${visible(`${siblingSummary} .msg-preview`)} && ${visible(`${siblingSummary} .msg-role`)}`));
  await send('Emulation.clearDeviceMetricsOverride');
  await evaluate(`${q('[data-pane-target="list"]')}.click()`);
  phase = 'reader displays each letter’s own recipients separately from its subject';
  assert.equal(await evaluate(`${q('#reader h1')}.textContent`), 'Image consent smoke');
  await checkPrimaryHeaders();
  const siblingText = await cardText(sibling);
  assert.doesNotMatch(await evaluate(`${q(`${sibling} [data-message-headers]`)}.textContent`), /Тема:|LongSubject/);
  assert(siblingText.includes(siblingRecipient), siblingText);
  assert.match(siblingText, /sibling-cc@example\.test/);
  assert.doesNotMatch(siblingText, /primary-(?:to|cc)@example\.test|blind@example\.test/);
  assert.equal(await evaluate(`Boolean(${q(headerProbe)})`), false, 'reader headers must not become markup');
  phase = 'declining image consent with checkbox checked';
  await promptConsent();
  await click(always);
  assert.equal(await evaluate(`${q(always)}.checked`), true);
  await expectRequests(0);
  await click(`${dialog} button[value="cancel"]`);
  await waitFor('decline closes dialog', () => evaluate(`!${q(dialog)}.open`));
  await blocked(0);
  await reloadWorkspace();
  await blocked(0);
  await click(`${sibling} > summary`);
  await waitFor('sibling message open again', () => evaluate(`${q(sibling)}.open`));

  phase = 'cancel in-flight image';
  const firstPending = await pending(1);
  await click(control);
  await canceled(firstPending);
  await blocked(1);

  phase = 'fresh consent, decoded image and removal';
  hold = false;
  await promptConsent();
  await consent();
  await loaded(2);
  await click(content+' .mail-photo-open');
  await waitFor('approved frame expanded', () => evaluate(visible(content+' [role="dialog"] iframe')));
  const photoScale = () => evaluate(q(content+' .mail-photo-tools output')+'.value');
  assert.equal(await photoScale(), '100%');
  await click(content+' .mail-photo-tools [aria-pressed]');
  assert.equal(await photoScale(), '150%');
  await click(content+' .mail-photo-tools [aria-label="Уменьшить"]');
  assert.equal(await photoScale(), '100%');
  await click(content+' .mail-photo-tools [aria-pressed]');
  await click(content+' .mail-photo-tools [aria-pressed]');
  await click(content+' .photo-nav [aria-label="Сдвинуть вниз"]');
  assert.equal(await photoScale(), '225%');
  assert(await evaluate(q(frame)+'.style.transform.includes("64px")'));
  await click(content+' .mail-photo-tools button:first-of-type');
  assert.equal(await photoScale(), '100%');
  await click(content+' .mail-photo-tools [aria-label="Закрыть просмотр"]');
  await expectRequests(2);
  assert.equal(await evaluate(visible(frame)), true);

  phase = 'quiet local refresh changes headers in place without reloading an open image';
  await waitFor('workspace sync stream connected', () => syncConnected);
  await evaluate(`window.smokeHeaderFrame = ${q(frame)};
    window.smokeHeaderCardCount = document.querySelectorAll('#reader [data-mail-index]').length`);
  const updateHeaders = await fetch(`${origin}/__smoke/update-primary-headers`, {
    method: 'POST', headers: {Origin: origin}, signal: AbortSignal.timeout(3000),
  });
  assert.equal(updateHeaders.status, 204, await updateHeaders.text());
  await waitForLocalFixture('Re: Header-only update', 'refreshed-to@example.test');
  await waitFor('same-count local thread updates the displayed subject and recipients',
    () => evaluate(`${q(main)}.innerText.includes('refreshed-to@example.test')`));
  await checkPrimaryHeaders(true);
  assert(await evaluate(`${q(frame)} === window.smokeHeaderFrame && window.smokeHeaderFrame.isConnected`),
    'refresh keeps the already loaded image iframe');
  assert(await evaluate(`document.querySelectorAll('#reader [data-mail-index]').length === window.smokeHeaderCardCount`),
    'header-only change does not add or remove messages');
  await expectRequests(2);
  await click(control);
  await blocked(2);

  phase = 'close while loading and reopen without consent';
  const nextPending = await pending(3);
  await click(summary);
  await waitFor('message closed', () => evaluate(`!${q(main)}.open`));
  await canceled(nextPending);
  await click(summary);
  await blocked(3);

  phase = 'close a loaded message and reopen without consent';
  hold = false;
  await promptConsent();
  await consent();
  await loaded(4);
  await click(summary);
  await waitFor('message closed', () => evaluate(`!${q(main)}.open`));
  await click(summary);
  await blocked(4);

  phase = 'switch threads and return without consent';
  await promptConsent();
  await consent();
  await loaded(5);
  await click(otherThread);
  await waitFor('other thread displayed', () => evaluate(`${q('#reader h1')}?.textContent === "Other thread"`));
  await blocked(5);
  await click(thread);
  await blocked(5);

  phase = 'cross-origin image redirect blocked before network interception';
  redirect = true;
  await promptConsent();
  await consent();
  await waitFor('browser receives fixture 302 and viewer reports failure', async () =>
    servedRedirectId && /^Не удалось загрузить 1 из 1/u.test(await evaluate(`${q(status)}.textContent`)));
  settled.push({origin: 'null', ok: false, title: 'Main fixture'});
  assert.deepEqual(await evaluate('window.smokeImageMessages'), settled);
  assert.equal(await evaluate(`Boolean(${q(frame)})`), false, 'redirect did not display an image');
  await waitFor('CSP reports blocking the redirect destination', () =>
    securityLogs.some(text => text.includes(new URL(redirectDestination).hostname) &&
      text.includes('Content Security Policy') && text.includes('img-src')));
  await expectRequests(6);
  await buttonState('Убрать изображения');
  await click(control);
  await blocked(6);
  redirect = false;

  phase = 'resize to narrow list cancels the image; restoring reader does not reload';
  assert(await evaluate(`!matchMedia('(max-width: 700px)').matches &&
    document.body.dataset.pane === 'list' && ${visible('#reader')}`),
    'start at desktop width with the list pane selected and the reader visible');
  const resizePending = await pending(7);
  await send('Emulation.setDeviceMetricsOverride', {width: 700, height: 900, deviceScaleFactor: 1, mobile: false});
  await waitFor('narrow list hides the reader', () => evaluate(`matchMedia('(max-width: 700px)').matches &&
    document.body.dataset.pane === 'list' && !${visible('#reader')}`));
  await canceled(resizePending);
  await click('[data-pane-target="reader"]');
  await waitFor('reader pane restored', () => evaluate(`document.body.dataset.pane === 'reader' && ${visible('#reader')}`));
  await blocked(7);

  phase = 'confirmed automatic loading skips collapsed messages';
  hold = false;
  await send('Emulation.clearDeviceMetricsOverride');
  await siblingCollapsed();
  await promptConsent();
  await click(always);
  assert.equal(await evaluate(`${q(always)}.checked`), true);
  await expectRequests(7);
  await consent();
  await loaded(8);
  await siblingCollapsed();
  await click(summary);
  await waitFor('autoloader message closed', () => evaluate(`!${q(main)}.open && !${q(frame)}`));
  await expectRequests(8);
  await click(summary);
  await loaded(9);
  await siblingCollapsed();

  phase = 'automatic loading survives page reload';
  await reloadWorkspace();
  await loaded(10);
  await siblingCollapsed();

  phase = 'quiet refresh preserves automatic load cancellation; reopening autoloads';
  hold = true;
  await reopenMain();
  const pendingAuto = await pendingRequest(11);
  await click(control);
  await canceled(pendingAuto);
  await blocked(11);
  hold = false;
  await quietRefresh(1);
  await checkPrimaryHeaders(true);
  const added = '[data-mail-index="2"]';
  await click(`${added} > summary`);
  await waitFor('quietly added message headers', () => evaluate(
    `${q(added)}.open && ${q(added)}.innerText.includes('older-1@example.test')`));
  assert.doesNotMatch(await cardText(added), /fwd:|image\s+consent\s+smoke|primary-to@example\.test/i);
  await blocked(11);
  await reopenMain();
  await loaded(12);

  phase = 'manual removal blocks the same message on close/reopen';
  await click(control);
  await blocked(12);
  await reopenMain();
  await blocked(12);

  phase = 'manual removal blocks the same message after page reload';
  await reloadWorkspace();
  await blocked(12);
  await siblingCollapsed();

  phase = 'the original global opt-in still applies to untouched messages';
  const includingSibling = [...Array(12).fill(image), siblingImage];
  await click(`${sibling} > summary`);
  await loaded(includingSibling, sibling, 'Sibling image');
  await blocked(includingSibling);
  await click(otherThread);
  await waitFor('other thread displayed', () => evaluate(`${q('#reader h1')}?.textContent === "Other thread"`));
  const includingOther = [...includingSibling, otherImage];
  await loaded(includingOther, main, 'Other image');
  await click(thread);
  await waitFor('original thread displayed', () => evaluate(`${q('#reader h1')}?.textContent === "Image consent smoke"`));
  await blocked(includingOther);

  phase = 'manual removal survives quiet refresh until explicit confirmation';
  await quietRefresh(2);
  await blocked(includingOther);
  await promptConsent();
  await expectRequests(includingOther);
  await consent();
  const afterExplicitShow = [...includingOther, image];
  await loaded(afterExplicitShow);

  phase = 'explicit confirmation clears the persistent per-message exception';
  await reloadWorkspace();
  const afterExplicitShowAndReload = [...afterExplicitShow, image];
  await loaded(afterExplicitShowAndReload);

  phase = 'hide images on the live IMAP card before an archive identity exists';
  offerSmokeFolder = true;
  await click('#refreshCatalog');
  const serverFolder = `[data-server-folder][title="${mailbox.folder}"]`;
  const serverThread = `[data-thread="imap-${mailbox.uid}"]`;
  await click(serverFolder);
  await click(serverThread);
  const withLiveImage = [...afterExplicitShowAndReload, image];
  await loaded(withLiveImage);
  const liveText = await cardText(main);
  assert.match(liveText, /live-to@example\.test/);
  assert.doesNotMatch(liveText, /FW: Live IMAP fixture/);
  await click(control);
  await blocked(withLiveImage);

  phase = 'archived mailbox_locations carry the live hide into the local view and through reload';
  const archive = await fetch(`${origin}/__smoke/archive-locations`, {
    method: 'POST', headers: {Origin: origin}, signal: AbortSignal.timeout(3000),
  });
  assert.equal(archive.status, 204, await archive.text());
  await click('[data-folder="inbox"]');
  // Navigation preserves the active IMAP tab until an archive row is opened.
  await click(thread);
  await waitFor('local copy selected', () => evaluate(visible(`${thread}[aria-pressed="true"]`)));
  await blocked(withLiveImage);
  await reloadWorkspace();
  await waitFor('local copy selected after reload', () => evaluate(visible(`${thread}[aria-pressed="true"]`)));
  await blocked(withLiveImage);

  phase = 'after matching the local copy, the hide survives alias loss and F5';
  omitLocalAlias = true;
  await reloadWorkspace();
  await blocked(withLiveImage);
  assert(localWithoutAlias > 0, 'reloaded the local conversation without its mailbox alias');
  omitLocalAlias = false;

  phase = 'same folder and UID under a different UIDVALIDITY still autoloads';
  await click(otherThread);
  const withNewGeneration = [...withLiveImage, otherImage];
  await loaded(withNewGeneration, main, 'Other image');
  await click(thread);
  await blocked(withNewGeneration);

  phase = 'explicit show in the local view clears the shared live IMAP hide';
  await promptConsent();
  await expectRequests(withNewGeneration);
  await consent();
  const withLocalShow = [...withNewGeneration, image];
  await loaded(withLocalShow);
  await click(serverFolder);
  await click(serverThread);
  const withLiveShow = [...withLocalShow, image];
  await loaded(withLiveShow);
  await reloadWorkspace();
  const withLocalAutoload = [...withLiveShow, image];
  await loaded(withLocalAutoload);

  phase = 'quiet archive transition with unchanged membership learns the local identity without loading';
  // Start with a fresh live-only hide, so the first transition cannot satisfy this assertion.
  await click(serverFolder);
  await click(serverThread);
  const withSecondLiveImage = [...withLocalAutoload, image];
  await loaded(withSecondLiveImage);
  await click(control);
  await blocked(withSecondLiveImage);
  await waitFor('workspace sync stream connected', () => syncConnected);
  smokeFolderArchived = true;
  const sync = await fetch(`${origin}/__smoke/sync`, {
    method: 'POST', headers: {Origin: origin}, signal: AbortSignal.timeout(3000),
  });
  assert.equal(sync.status, 204, await sync.text());
  await waitFor('archive-backed detail arrives without selecting a different thread', () => evaluate(
    `${visible(`${serverThread}[aria-pressed="true"]`)} &&
      ${visible(`${main} a[href="/api/workspace/archive/1/original"]`)}`));
  const archiveText = await cardText(main);
  assert.equal(await subjectText(main), 'Тема: Re: Archive detail subject');
  assert.match(archiveText, /archive-to@example\.test/);
  assert.doesNotMatch(archiveText, /live-to@example\.test/);
  await blocked(withSecondLiveImage);

  phase = 'quiet transition alone carries the hide to an alias-less local detail';
  const previousAliaslessReads = localWithoutAlias;
  omitLocalAlias = true;
  await click('[data-folder="inbox"]');
  // Navigation preserves the active IMAP tab until an archive row is opened.
  await click(thread);
  await waitFor('local copy selected', () => evaluate(visible(`${thread}[aria-pressed="true"]`)));
  await blocked(withSecondLiveImage);
  assert(localWithoutAlias > previousAliaslessReads, 'opened the local conversation without learning its mailbox alias');

  phase = 'explicit show on the archive-backed card clears the promoted local hide';
  await click(serverFolder);
  await click(serverThread);
  await blocked(withSecondLiveImage);
  await promptConsent();
  await expectRequests(withSecondLiveImage);
  await consent();
  const withArchiveShow = [...withSecondLiveImage, image];
  await loaded(withArchiveShow);
  await reloadWorkspace();
  const withAliaslessAutoload = [...withArchiveShow, image];
  await loaded(withAliaslessAutoload);

  phase = 'no header reset after opt-in; clearing the browser preference restores asking';
  assert.equal(await evaluate(`document.querySelector('#resetAutoImages') === null`), true);
  await evaluate(`localStorage.removeItem('workspace.autoLoadMailImages'); true`);
  await reloadWorkspace();
  await blocked(withAliaslessAutoload);
  await siblingCollapsed();
  await promptConsent();
  await expectRequests(withAliaslessAutoload);

  phase = 'quiet content replacement under the same local ID invalidates one-view consent';
  assert.equal(await evaluate(`${q('#reader h1')}.textContent`), 'Image consent smoke');
  await consent();
  const withOldBodyGrant = [...withAliaslessAutoload, image];
  await loaded(withOldBodyGrant);
  assert.match(await cardText(main), /Primary test body/);
  await checkPrimaryHeaders(true);
  await waitFor('workspace sync stream connected', () => syncConnected);
  await evaluate(`window.smokeReplacedFrame = ${q(frame)};
    window.smokeReplacementCardCount = document.querySelectorAll('#reader [data-mail-index]').length`);
  const replaceContent = await fetch(`${origin}/__smoke/replace-primary-content`, {
    method: 'POST', headers: {Origin: origin}, signal: AbortSignal.timeout(3000),
  });
  assert.equal(replaceContent.status, 204, await replaceContent.text());
  const replacementDetail = await waitForLocalFixture('Re: Replacement subject', 'replacement-to@example.test');
  assert.equal(replacementDetail.body_text, 'Replacement plain-text fallback');
  assert.match(replacementDetail.formatted.html, /Replacement formatted body/);
  await waitFor('new headers are displayed in the same selected thread',
    () => evaluate(`${q(`${main} [data-message-headers]`)}?.textContent.includes('replacement-to@example.test')`));
  const afterReplacement = localLists;
  const contentState = await evaluate(`({
    oldFrameDisconnected: !window.smokeReplacedFrame.isConnected,
    framePresent: Boolean(${q(frame)}),
    oldBodyPresent: ${q(main)}.textContent.includes('Primary test body'),
  })`);
  assert.deepEqual(contentState, {
    oldFrameDisconnected: true, framePresent: false, oldBodyPresent: false,
  });
  assert(await evaluate(`document.querySelectorAll('#reader [data-mail-index]').length === window.smokeReplacementCardCount &&
    ${q(`${thread}[aria-pressed="true"]`)} !== null`), 'replacement keeps the same thread selected');
  await expectRequests(withOldBodyGrant);
  // A replacement may start collapsed; opening it is not consent to load images.
  if (!await evaluate(`${q(main)}.open`)) await click(summary);
  await waitFor('opening the new card shows its replacement body',
    () => evaluate(`${q(content)}?.innerText.includes('Replacement formatted body')`));
  const replacementText = await cardText(main);
  assert.equal(await subjectText(main), 'Тема: Re: Replacement subject');
  assert.doesNotMatch(replacementText, /Primary test body|Header-only update|refreshed-to@example\.test/);
  await blocked(withOldBodyGrant);
  await promptConsent();
  await consent();
  const finalRequests = [...withOldBodyGrant, image];
  await loaded(finalRequests);

  phase = 'long thread renders in the full workspace';
  await click('[data-thread="thread-2"]');
  await waitFor('long thread and all changed subjects', () => evaluate(`
    ${q('#reader h1')}?.textContent === ${JSON.stringify(geometryTitle)} &&
    document.querySelectorAll('#reader .message').length === ${geometryCardCount} &&
    document.querySelectorAll('#reader .msg-subject-label').length === ${geometryCardCount - 1}`));
  if (await evaluate(`${q(main)}.open`)) await click(summary);
  await waitFor('all messages collapsed', () => evaluate(`!${q('#reader .message[open]')}`));

  const lastCard = `[data-mail-index="${geometryCardCount - 1}"]`;
  const lastSummary = `${lastCard} > summary`;
  async function checkReaderGeometry() {
    const geometry = await evaluate(`(() => {
      const page = document.scrollingElement;
      const reader = ${q('#reader')};
      const last = ${q(lastSummary)};
      reader.scrollTop = reader.scrollHeight;
      const readerBox = reader.getBoundingClientRect();
      const lastBox = last.getBoundingClientRect();
      return {
        rootOverflowY: page.scrollHeight - page.clientHeight,
        rootOverflowX: page.scrollWidth - page.clientWidth,
        rootScrollTop: page.scrollTop,
        readerOverflowX: reader.scrollWidth - reader.clientWidth,
        readerRange: reader.scrollHeight - reader.clientHeight,
        readerScrollTop: reader.scrollTop,
        lastSummaryVisible: lastBox.height > 0 && lastBox.top >= readerBox.top &&
          lastBox.bottom <= readerBox.bottom && lastBox.bottom <= window.innerHeight,
      };
    })()`);
    assert.equal(geometry.rootOverflowY, 0, 'only the reader, not the document, may overflow vertically');
    assert.equal(geometry.rootOverflowX, 0, 'the document fits the viewport width');
    assert.equal(geometry.rootScrollTop, 0, 'the document stays at the top');
    assert.equal(geometry.readerOverflowX, 0, 'the reader fits the column width');
    assert(geometry.readerRange > 0, 'the long thread still needs its inner scrollbar');
    assert(Math.abs(geometry.readerScrollTop - geometry.readerRange) <= 1, 'the reader scrolls to its end');
    assert(geometry.lastSummaryVisible, 'the final message is reachable in the reader viewport');
    return geometry.readerRange;
  }

  for (const layout of ['desktop', 'mobile']) {
    phase = `long thread geometry on ${layout}`;
    if (layout === 'mobile') {
      await send('Emulation.setDeviceMetricsOverride', {width: 375, height: 720, deviceScaleFactor: 1, mobile: false});
      await click('[data-pane-target="reader"]');
    }
    const collapsedRange = await checkReaderGeometry();
    await click(lastSummary);
    await waitFor('last message opens', () => evaluate(`${q(lastCard)}.open`));
    assert(await checkReaderGeometry() > collapsedRange, 'opening the last message extends the reader');
    await click(lastSummary);
    await waitFor('last message closes', () => evaluate(`!${q(lastCard)}.open`));
    assert.equal(await checkReaderGeometry(), collapsedRange, 'closing the last message restores the reader range');
  }

  phase = 'changed subject remains in the collapsed summary accessible name';
  const changedSummary = `[data-mail-index="${geometryCardCount - 2}"] > summary`;
  const {root: documentNode} = await send('DOM.getDocument', {depth: 0});
  const {nodeId: summaryNode} = await send('DOM.querySelector', {nodeId: documentNode.nodeId, selector: changedSummary});
  const {nodes: [accessibleSummary]} = await send('Accessibility.getPartialAXTree', {
    nodeId: summaryNode, fetchRelatives: false,
  });
  assert.match(accessibleSummary.name?.value ?? '', /Тема:\s*Changed topic 1/);
  await expectRequests(finalRequests);

  phase = 'lazy server-folder reader loads only open cards';
  // The replacement SSE triggers a second catalog refresh after the burst.
  // Finish that scenario before holding a body request for a different sync.
  await waitFor('post-replacement list returned', () => localLists > afterReplacement);
  await send('Emulation.clearDeviceMetricsOverride');
  await waitFor('desktop layout after geometry checks', () => evaluate('innerWidth > 700'));
  lazyReader = true;
  smokeFolderArchived = false;
  // Let held synthetic responses reach application code even after an abort. This
  // exercises the reader's stale-result checks in addition to cancellation.
  await evaluate(`(() => {
    const nativeFetch = window.fetch.bind(window);
    window.smokeDeliveredReaders = [];
    window.fetch = async (url, options) => {
      if (url !== '/api/workspace/folders/message-body') return nativeFetch(url, options);
      const response = await nativeFetch(url, {...options, signal: undefined});
      window.smokeDeliveredReaders.push(options.headers['X-Mail-Body-Binding']);
      return response;
    };
  })()`);
  await click(serverFolder);
  await click(serverThread);
  const third = '[data-mail-index="2"]';
  const folderLabel = `${sibling} .msg-role`;
  const retryBody = `${sibling} [data-mail-action="body-retry"]`;
  const bodyStatus = `${sibling} [data-mail-body-status]`;
  await waitFor('deferred cards have their header before their bodies', () => evaluate(
    `${q(folderLabel)}?.textContent === 'Папка: ${offFolder.folder}' &&
      ${q(`${sibling} .msg-subject`)}?.textContent.includes('Off-folder subject') &&
      ${q(`${sibling} .date`)}?.textContent.length && !${q(sibling)}.open &&
      ${q(`${sibling} .msg-heading strong`)}?.textContent === 'Off-folder sender' &&
      !${q(`${sibling} .msg-preview`)}?.textContent && !${q(third)}.open`));
  assert.deepEqual(lazyDetails, ['lazy']);
  assert.equal(bodyReads.length, 0);
  await evaluate(`window.smokeFolderLabel = ${q(folderLabel)}`);
  const assertFolderLabel = async () => assert.equal(await evaluate(
    `window.smokeFolderLabel === ${q(folderLabel)} && ${q(folderLabel)}.textContent === 'Папка: ${offFolder.folder}'`), true);
  const bodyRead = async (index, binding) => {
    const request = await waitFor(`body request ${index + 1}`, () => bodyReads[index]);
    assert.equal(request.binding, binding);
    assert.equal(request.search, '', 'the selector must not appear in the URL');
    return request.event.requestId;
  };
  const respondBody = async (index, fixture, body, locations) =>
    jsonResponse(await bodyRead(index, fixture.body_binding), hydratedCard(fixture, body, locations));

  await click(`${sibling} > summary`);
  const firstBody = await bodyRead(0, lazySibling().body_binding);
  await waitFor('expanded card announces its loading state', () => evaluate(
    `${q(bodyStatus)}?.textContent === 'Загрузка письма…' && ${q(`${sibling} .letter`)}.getAttribute('aria-busy') === 'true'`));
  await assertFolderLabel();
  await jsonResponse(firstBody, {}, 503);
  await waitFor('body failure exposes retry', () => evaluate(visible(retryBody)));
  await assertFolderLabel();
  await click(retryBody);
  await respondBody(1, lazySibling(), 'Wrong observed identity', [{...offFolder, uid_validity: offFolder.uid_validity + 1}]);
  await waitFor('wrong epoch is rejected', () => evaluate(`${visible(retryBody)} &&
    !${q(sibling)}.textContent.includes('Wrong observed identity')`));
  await assertFolderLabel();

  phase = 'late collapsed response cannot change body or collapsed snippet';
  await click(retryBody);
  await bodyRead(2, lazySibling().body_binding);
  await click(`${sibling} > summary`);
  await respondBody(2, lazySibling(), 'Stale collapsed payload');
  await waitFor('late collapsed response reached application transport', () => evaluate('window.smokeDeliveredReaders.length === 3'));
  assert(await evaluate(`!${q(sibling)}.open && !${q(sibling)}.textContent.includes('Stale collapsed payload')`));
  await assertFolderLabel();
  await click(`${sibling} > summary`);
  const loadedSibling = 'Verified off-folder body';
  await respondBody(3, {...lazySibling(), ...lazyAttachmentScope, truncated: true, manifest_binding: lazyManifest,
    formatted: {html: `<p>${loadedSibling}</p>`, html_with_media: `<p>${loadedSibling}</p><img src="${siblingImage}" alt="Sibling image">`},
  }, loadedSibling);
  await waitFor('only the selected card renders its body', () => evaluate(
    `${q(`${sibling} .letter`)}?.textContent.includes('Verified off-folder body') && !${q(third)}.open`));
  assert.equal(bodyReads.length, 4);
  await assertFolderLabel();
  const lazyManifestButton = `${sibling} [data-mail-action="attachment-manifest"]`;
  const lazyAttachment = `${sibling} a.attachment[href="/api/workspace/folders/attachments/lazy-document"]`;
  await click(lazyManifestButton);
  await waitFor('the explicit lazy manifest renders its original file link', () => evaluate(visible(lazyAttachment)));
  await expectRequests(finalRequests);
  await click(`${sibling} [data-mail-action="media"]`);
  await waitFor('image consent is requested after lazy hydration', () => evaluate(`${q('#mediaDialog')}.open`));
  await expectRequests(finalRequests);
  await consent();
  const withLazyImage = [...finalRequests, siblingImage];
  await loaded(withLazyImage, sibling, 'Sibling image');
  await evaluate(`window.smokeLazyFrame = ${q(`${sibling} iframe`)}`);

  phase = 'server sync invalidates an in-flight binding without fetching unchanged cards again';
  await click(`${third} > summary`);
  const thirdBeforeSync = lazyThird();
  await bodyRead(4, thirdBeforeSync.body_binding);
  thirdRevision += 1;
  const lazySync = await fetch(`${origin}/__smoke/sync`, {method: 'POST', headers: {Origin: origin}});
  assert.equal(lazySync.status, 204, await lazySync.text());
  await bodyRead(5, lazyThird().body_binding);
  await respondBody(4, thirdBeforeSync, 'Stale sync payload');
  await waitFor('old sync response reached application transport', () => evaluate('window.smokeDeliveredReaders.length === 5'));
  assert(await evaluate(`!${q(third)}.textContent.includes('Stale sync payload') &&
    ${q(`${sibling} .letter`)}.textContent.includes('Verified off-folder body')`));
  await respondBody(5, lazyThird(), 'Current body after sync');
  await waitFor('refreshed body renders in the open card', () => evaluate(
    `${q(`${third} .letter`)}?.textContent.includes('Current body after sync')`));
  assert.equal(bodyReads.length, 6);
  assert.equal(lazyManifestReads, 1);
  assert(await evaluate(`${visible(lazyAttachment)} && window.smokeLazyFrame === ${q(`${sibling} iframe`)}`));

  phase = 'expired body binding is renewed by retrying the reader snapshot';
  thirdRevision += 1;
  const beforeExpirySync = lazyDetails.length;
  const expirySync = await fetch(`${origin}/__smoke/sync`, {method: 'POST', headers: {Origin: origin}});
  assert.equal(expirySync.status, 204, await expirySync.text());
  await jsonResponse(await bodyRead(6, lazyThird().body_binding), {}, 404);
  const thirdRetry = `${third} [data-mail-action="body-retry"]`;
  await waitFor('expired body displays a retry without losing the folder label',
    () => evaluate(`${visible(thirdRetry)} && ${q(`${third} .msg-role`)}.textContent === 'Папка: ${offFolder.folder}'`));
  await waitFor('the delayed post-event refresh completes', () => lazyDetails.length >= beforeExpirySync + 2);
  await waitFor('expired binding remains retryable after the delayed refresh', () => evaluate(visible(thirdRetry)));
  thirdRevision += 1;
  await click(thirdRetry);
  await bodyRead(7, lazyThird().body_binding);

  phase = 'responsive navigation prevents a late body from entering the reader';
  await send('Emulation.setDeviceMetricsOverride', {width: 375, height: 720, deviceScaleFactor: 1, mobile: false});
  if (await evaluate("document.body.dataset.pane !== 'list'")) await click('[data-pane-target="list"]');
  assert(!await evaluate(visible('#reader')), 'The narrow list has already hidden the open letter');
  await respondBody(7, lazyThird(), 'Stale hidden payload');
  await waitFor('late hidden response reached application transport', () => evaluate('window.smokeDeliveredReaders.length === 8'));
  assert(await evaluate(`!${q(third)}.textContent.includes('Stale hidden payload')`));
  await click('[data-pane-target="reader"]');
  await respondBody(8, lazyThird(), 'Visible narrow reader body');
  await waitFor('current response renders after returning to the reader', () => evaluate(
    `${q(`${third} .letter`)}?.textContent.includes('Visible narrow reader body')`));
  assert.equal(bodyReads.length, 9);

  phase = 'unsupported body keeps the card header and does not retry';
  thirdRevision += 1;
  const beforeUnsupportedSync = lazyDetails.length;
  const unsupportedSync = await fetch(`${origin}/__smoke/sync`, {method: 'POST', headers: {Origin: origin}});
  assert.equal(unsupportedSync.status, 204, await unsupportedSync.text());
  await jsonResponse(await bodyRead(9, lazyThird().body_binding), {}, 422);
  const unavailableBody = () => evaluate(
    `${q(third)}.open && ${q(`${third} [data-mail-body-status]`)}?.textContent === 'Содержимое письма недоступно для просмотра.' &&
      ${q(`${third} .msg-role`)}.textContent === 'Папка: ${offFolder.folder}' &&
      ${q(`${third} .msg-subject`)}.textContent.includes('Third subject') && ${q(thirdRetry)}.hidden`);
  await waitFor('the unsupported body status keeps headers and has no retry button', unavailableBody);
  await click(`${third} > summary`);
  await waitFor('unsupported card collapses', () => evaluate(`!${q(third)}.open`));
  await click(`${third} > summary`);
  await waitFor('reopening retains the unsupported body status', unavailableBody);
  await waitFor('the delayed post-event refresh completes', () => lazyDetails.length >= beforeUnsupportedSync + 2);
  await waitFor('unsupported body stays unavailable after refresh', unavailableBody);
  assert.equal(bodyReads.length, 10);
  assert.equal(lazyDetails.length, beforeUnsupportedSync + 2, 'unsupported body did not trigger selector renewal');
  await click('[data-pane-target="list"]');
  await expectRequests(withLazyImage);
  console.log('Workspace image consent, reader headers, scroll geometry and lazy reader smoke passed.');
} catch (error) {
  console.error(`Workspace image consent smoke failed (${phase}): ${error.message}`);
  if (external.length) console.error('External request attempts:', external.map(request => ({
    ...request, failure: failed.get(request.id),
  })), '\nIntercepted external URLs:', interceptedUrls, '\nBrowser security logs:', securityLogs);
  if (phase === 'startup') console.error(appLog, chromeLog);
  process.exitCode = 1;
} finally {
  if (cdp) {
    // Browser.close may close the socket before returning its CDP reply.
    void cdp.send('Browser.close').catch(() => {});
  }
  if (chrome?.exitCode === null) {
    await Promise.race([once(chrome, 'exit'), delay(1200)]);
    if (chrome.exitCode === null) chrome.kill();
  }
  cdp?.ws.close();
  if (app?.exitCode === null) {
    app.kill();
    await Promise.race([once(app, 'exit'), delay(1200)]);
  }
  await rm(work, {recursive: true, force: true, maxRetries: 10, retryDelay: 100});
}
