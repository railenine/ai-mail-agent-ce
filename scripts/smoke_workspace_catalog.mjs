// node scripts/smoke_workspace_catalog.mjs [chromium-path]  (Node 22+)
// Like the MOVE smoke, serve real workspace assets backed only by a loopback fixture.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {mkdtemp, readFile, rm} from 'node:fs/promises';
import {createServer} from 'node:http';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';

const chrome = process.argv[2] ?? [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  process.env['ProgramFiles(x86)'] && join(process.env['ProgramFiles(x86)'], 'Microsoft/Edge/Application/msedge.exe'),
  '/usr/bin/chromium', '/usr/bin/google-chrome',
].find(path => path && existsSync(path));
assert(chrome, 'Pass a Chromium executable as the first argument');

const assets = new Map();
for (const [route, file, type] of [
  ['/', 'design/mail-workspace.html', 'text/html'],
  ['/static/mail-settings-navigation.js', 'static/mail-settings-navigation.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-reading-layout.js', 'static/mail-reading-layout.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-tabs.css', 'static/mail-tabs.css', 'text/css; charset=utf-8'],
  ['/static/mail-tabs-view.js', 'static/mail-tabs-view.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-tabs.js', 'static/mail-tabs.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-settings.css', 'static/mail-settings.css', 'text/css; charset=utf-8'],
  ['/static/mail-settings.js', 'static/mail-settings.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-settings-compose.js', 'static/mail-settings-compose.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-settings-server.js', 'static/mail-settings-server.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-theme.js', 'static/mail-theme.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-theme.css', 'static/mail-theme.css', 'text/css; charset=utf-8'],
  ['/static/mail-redesign.css', 'static/mail-redesign.css', 'text/css; charset=utf-8'],
  ['/static/mail-bird.svg', 'static/mail-bird.svg', 'image/svg+xml'],
  ['/static/hermes-core.svg', 'static/hermes-core.svg', 'image/svg+xml'],
  ['/static/mail-reading.css', 'static/mail-reading.css', 'text/css; charset=utf-8'],
  ['/static/mail-assistant.js', 'static/mail-assistant.js', 'text/javascript'],
  ['/static/mail-outgoing.js', 'static/mail-outgoing.js', 'text/javascript'],
  ['/static/mail-outgoing.css', 'static/mail-outgoing.css', 'text/css'],
  ['/static/mail-panel-alignment.js', 'static/mail-panel-alignment.js', 'text/javascript'],
  ['/static/mail-panel-alignment.css', 'static/mail-panel-alignment.css', 'text/css'],
  ['/static/mail-draft-review.js', 'static/mail-draft-review.js', 'text/javascript'],
  ['/static/mail-today.js', 'static/mail-today.js', 'text/javascript'],
  ['/static/mail-context.js', 'static/mail-context.js', 'text/javascript'],
  ['/static/mail-draft-review.css', 'static/mail-draft-review.css', 'text/css'],
  ['/static/mail-today.css', 'static/mail-today.css', 'text/css'],
  ['/static/mail-context.css', 'static/mail-context.css', 'text/css'],
  ['/static/mail-fragment.css', 'static/mail-fragment.css', 'text/css'],
  ['/static/mail-commands.js', 'static/mail-commands.js', 'text/javascript'],
  ['/static/mail-commands.css', 'static/mail-commands.css', 'text/css'],
  ['/static/mail-saved-search.js', 'static/mail-saved-search.js', 'text/javascript'],
  ['/static/mail-saved-search.css', 'static/mail-saved-search.css', 'text/css'],
  ['/static/mail-compose.js', 'static/mail-compose.js', 'text/javascript'],
  ['/static/mail-folder-settings.js', 'static/mail-folder-settings.js', 'text/javascript'],
  ['/static/mail-filing-filters.js', 'static/mail-filing-filters.js', 'text/javascript'],
  ['/static/mail-chat-layout.js', 'static/mail-chat-layout.js', 'text/javascript'],
  ['/static/mail-assistant.css', 'static/mail-assistant.css', 'text/css'],
  ['/static/ai-mark.svg', 'static/ai-mark.svg', 'image/svg+xml'],
  ['/static/ai-thinking.svg', 'static/ai-thinking.svg', 'image/svg+xml'],
  ['/static/mail-workspace.js', 'static/mail-workspace.js', 'text/javascript'],
  ['/static/mail-logo.svg', 'static/mail-logo.svg', 'image/svg+xml'],
  ['/static/mail-reader-loading.css', 'static/mail-reader-loading.css', 'text/css; charset=utf-8'],
]) {
  assets.set(route, {type, body: await readFile(new URL(`../${file}`, import.meta.url))});
}

const catalogRoute = '/api/workspace/folders';
const account = 'a'.repeat(64), catalogContext = 'c'.repeat(64);
const inbox = 'INBOX', parent = 'Projects', child = 'Projects/Active', protectedFolder = 'Trash';
const folder = (path, kind = 'folder', move_target = true) => ({path, kind, move_target, selectable: true, delimiter: '/'});
const entries = [folder(inbox, 'inbox'), folder(parent), folder(child), folder(protectedFolder, 'trash', false)];
const journal = [];
const events = new Set();
let currentCase;

function beginCase(name) {
  const {promise: gate, resolve: release} = Promise.withResolvers();
  return currentCase = {name, gate, release, attempts: 0};
}

function catalog(full, name) {
  const counts = ({
    good: [0, 2, 7, 0], eligibility: [0, 2, 7, 0],
    busy: [1, 3, 5, 0], replacement: [0, 4, 6, 0], quiet: [2, 5, 8, 0],
  })[name.startsWith('restore-') ? 'replacement' : name] ?? [71, 72, 73, 74];
  const folders = entries.map((entry, i) => ({
    ...entry,
    unread_count: full ? counts[i] : null,
    ...(full && name === 'eligibility' && entry.path === parent ? {move_target: false} : {}),
    ...(full && name === 'eligibility' && entry.path === protectedFolder ? {move_target: true} : {}),
  }));
  if (full && name === 'structure') {
    // Same claimed context, but one folder no longer has the same parent/delimiter.
    folders[2].delimiter = '.';
  }
  if (full && name === 'good') folders.reverse();
  return {
    enabled: true,
    move_enabled: !(full && name === 'eligibility'),
    // The context binds both account and structure. An invalid eligibility
    // response deliberately reuses it to catch copying non-count fields.
    catalog_context: full && name === 'account' ? 'd'.repeat(64) : catalogContext,
    reader_account_context: (full && name === 'reader-account' ? 'e' : 'f').repeat(64),
    unread_deferred: !full,
    folders,
  };
}

const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  res.setHeader('Cache-Control', 'no-store');
  const asset = assets.get(pathname);
  if (asset) {
    res.setHeader('Content-Type', asset.type);
    return res.end(asset.body);
  }
  const path = searchParams.get('path');
  const unread = searchParams.get('unread');
  const request = {method: req.method, pathname, path, unread, scenario: currentCase.name};
  journal.push(request);
  let data;
  if (pathname === catalogRoute && req.method === 'GET') {
    const scenario = currentCase;
    let busy = false;
    if (unread === 'full') {
      request.attempt = ++scenario.attempts;
      res.setHeader('X-Fixture-Catalog', `${scenario.name}:${request.attempt}`);
      await scenario.gate;
      busy = request.attempt === 1 && ['busy', 'stale'].includes(scenario.name);
      if (busy || scenario.name === 'failure') res.statusCode = 503;
    } else if (unread !== 'deferred') {
      res.statusCode = 400;
    }
    data = res.statusCode === 200 ? catalog(unread === 'full', scenario.name)
      : busy ? {detail: {code: 'unread_busy'}} : {detail: 'Fixture response error'};
  } else if (pathname === `${catalogRoute}/threads`) {
    const subject = `Mail in ${path}`;
    data = {account_key: account, uid_validity: 41, archived: false, total: 1, scanned: 1, has_more: false,
      threads: [{uids: [11], subject, search_text: subject, sender: 'Fixture sender',
        received_at: '2026-01-02T08:00:00Z', message_count: 1, unread: false}]};
  } else if (pathname === '/api/workspace/events') {
    res.writeHead(200, {'Content-Type': 'text/event-stream'});
    res.write(': fixture\n\n');
    events.add(res);
    res.on('close', () => events.delete(res));
    return;
  } else if (pathname === '/api/workspace/agent-folders' || pathname === '/api/tasks/') {
    data = [];
  } else {
    res.statusCode = 404;
    data = {};
  }
  res.setHeader('Content-Type', 'application/json');
  res.end(JSON.stringify(data));
});

async function until(description, probe, timeout = 8000) {
  const deadline = Date.now() + timeout;
  do {
    const result = await probe();
    if (result) return result;
    await delay(35);
  } while (Date.now() < deadline);
  throw Error(`Timed out: ${description}\n${JSON.stringify(journal)}`);
}

const base = join(tmpdir(), 'opencode');
const profile = await mkdtemp(join(existsSync(base) ? base : tmpdir(), 'workspace-catalog-'));
let browser, ws;
try {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const origin = `http://127.0.0.1:${server.address().port}`;
  browser = spawn(chrome, [
    '--headless', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--disable-sync', '--disable-component-update', '--remote-debugging-port=0',
    '--proxy-server=http://127.0.0.1:1', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
    '--window-size=1600,1000', `--user-data-dir=${profile}`, 'about:blank',
  ], {stdio: ['ignore', 'ignore', 'pipe']});
  let log = '';
  browser.stderr.on('data', chunk => log += chunk);
  const port = await until('DevTools port', () => log.match(/DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/)?.[1]);
  const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  ws = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
  await once(ws, 'open', {signal: AbortSignal.timeout(7000)});
  let id = 0;
  const pending = new Map(), runtimeErrors = [];
  ws.onmessage = ({data}) => {
    const reply = JSON.parse(data);
    pending.get(reply.id)?.(reply);
    if (reply.method === 'Runtime.exceptionThrown') {
      const details = reply.params.exceptionDetails;
      runtimeErrors.push(details.exception?.description ?? details.text);
    }
  };
  async function send(method, params = {}) {
    const key = ++id;
    let timer;
    try {
      const reply = await new Promise((resolve, reject) => {
        pending.set(key, resolve);
        timer = setTimeout(() => reject(Error(`Timed out: ${method}`)), 8000);
        ws.send(JSON.stringify({id: key, method, params}));
      });
      if (reply.error) throw Error(reply.error.message);
      return reply.result;
    } finally { clearTimeout(timer); pending.delete(key); }
  }
  const evaluate = async expression => {
    const reply = await send('Runtime.evaluate', {expression, returnByValue: true});
    if (reply.exceptionDetails) throw Error(reply.exceptionDetails.exception?.description ?? expression);
    return reply.result.value;
  };
  await send('Runtime.enable');
  await send('Page.enable');
  await send('Page.addScriptToEvaluateOnNewDocument', {source: `(() => {
    // Observe response consumption, not just transmission: negative assertions must
    // run after the app has had its chance to apply a mismatched or failed response.
    const fetchOriginal = window.fetch.bind(window);
    window.fixtureCatalogSettled = {};
    window.fixtureAbortedFullFetches = 0;
    window.fetch = async (...args) => {
      if (args[1]?.signal?.aborted) {
        const url = new URL(args[0]?.url ?? args[0], location.href);
        if (url.pathname === ${JSON.stringify(catalogRoute)} && url.searchParams.get('unread') === 'full') {
          window.fixtureAbortedFullFetches++;
        }
      }
      const response = await fetchOriginal(...args);
      const name = response.headers.get('X-Fixture-Catalog');
      if (name) {
        const settled = () => requestAnimationFrame(() => {
          window.fixtureCatalogSettled[name] = response.status;
        });
        // Busy cases require observing consumption of the error detail, because
        // the app schedules the retry only after recognizing its explicit code.
        if (!response.ok && !['busy:1', 'stale:1'].includes(name)) settled();
        const readJson = response.json.bind(response);
        response.json = (...args) => readJson(...args).finally(settled);
      }
      return response;
    };
  })()`});

  const element = selector => `document.querySelector(${JSON.stringify(selector)})`;
  const folderSelector = path => `[data-server-folder][title="${path}"]`;
  const click = selector => evaluate(`${element(selector)}.click()`);
  const refresh = '#refreshCatalog:enabled';
  const snapshot = () => evaluate(`[...document.querySelectorAll('#serverFolderList [data-server-folder]')].map(row => {
    const badge = row.querySelector('.counter');
    return {path: row.title, label: row.querySelector('bdi').textContent, disabled: row.disabled,
      badge: badge?.textContent.trim() ?? null, badgeLabel: badge?.getAttribute('aria-label') ?? null,
      selected: row.getAttribute('aria-pressed') === 'true'};
  })`);
  const activeBadge = () => evaluate(`document.querySelector('#listTitle .counter')?.textContent.trim() ?? null`);
  const waitRequest = (name, unread, attempt) => until(`${name} catalog ${unread} request ${attempt ?? ''}`, () =>
    journal.some(row => row.pathname === catalogRoute && row.scenario === name && row.unread === unread &&
      (attempt === undefined || row.attempt === attempt)));
  const settle = ({name}, status = 200, attempt = 1) => until(`${name} catalog response ${attempt} consumed`, () =>
    evaluate(`window.fixtureCatalogSettled[${JSON.stringify(`${name}:${attempt}`)}] === ${status}`));
  async function refreshCatalog(name) {
    await until('catalog can be refreshed again', () => evaluate(`!!${element(refresh)}`));
    const testCase = beginCase(name);
    await click(refresh);
    await waitRequest(name, 'deferred');
    await waitRequest(name, 'full', 1);
    return testCase;
  }
  const navigate = async path => {
    const selector = folderSelector(path);
    assert(await evaluate(`${element(`${selector}:enabled`)} !== null`), `${path} is navigable`);
    await click(selector);
    await until(`mail list for ${path}`, () => evaluate(
      `${element('#rows')}?.textContent.includes(${JSON.stringify(`Mail in ${path}`)}) &&
       ${element(selector)}?.getAttribute('aria-pressed') === 'true'`));
  };
  async function verifyMoveTargets() {
    const row = '#rows [data-thread][draggable=true]';
    await until('live row is a MOVE source', () => evaluate(`!!${element(row)}`));
    await evaluate(`(() => {
      const row = ${element(row)};
      row.focus();
      row.dispatchEvent(new KeyboardEvent('keydown', {key: 'M', code: 'KeyM', shiftKey: true, bubbles: true}));
    })()`);
    await until('keyboard MOVE destination picker', () => evaluate(`!!${element('#moveDialog[open]')}`));
    const choices = await evaluate(`[...${element('#moveDestination')}.options].map(option => option.value).filter(Boolean)`);
    assert(choices.includes(parent), 'Full response must not revoke a selectable MOVE destination');
    assert(!choices.includes(protectedFolder), 'Full response must not grant MOVE to a protected destination');
    await click('#cancelMove');
  }

  const good = beginCase('good');
  await send('Page.navigate', {url: origin});
  await waitRequest(good.name, 'deferred').catch(error => {
    error.message += `\nRuntime errors: ${runtimeErrors.join('\n')}`;
    throw error;
  });
  await waitRequest(good.name, 'full');
  assert.equal(journal.find(row => row.pathname === catalogRoute).unread, 'deferred');
  const before = await until('folder names are usable while full catalog is held', async () => {
    const rows = await snapshot();
    return rows.length === entries.length && rows.every(row => !row.disabled) && rows;
  });
  assert.deepEqual(before.map(row => row.label), ['Входящие', parent, 'Active', protectedFolder]);
  for (const {badge, badgeLabel} of before) {
    assert(!/\d/u.test(badge ?? ''), 'Unknown unread counts must not render as a number (including zero)');
    assert(!/\d/u.test(badgeLabel ?? ''), 'Unknown unread counts must not announce a number');
  }
  await navigate(child);
  await verifyMoveTargets();
  assert.equal(await evaluate(`window.fixtureCatalogSettled['good:1']`), undefined);
  good.release();
  await settle(good);
  const after = await snapshot();
  assert.deepEqual(after.map(({path, badge}) => [path, badge]),
    [[inbox, null], [parent, '9'], [child, '7'], [protectedFolder, null]],
    'Reversed full order must map badges by folder path without reordering sidebar; parent includes child');
  assert.equal(after.find(row => row.path === child).selected, true, 'Hydration keeps the selected folder');
  await verifyMoveTargets();

  for (const name of ['structure', 'eligibility', 'failure']) {
    const testCase = await refreshCatalog(name);
    const deferred = await snapshot();
    testCase.release();
    await settle(testCase, name === 'failure' ? 503 : 200);
    if (name === 'eligibility') await verifyMoveTargets();
    else assert.deepEqual(await snapshot(), deferred, `${name} response must not update the sidebar`);
    if (name === 'failure') {
      await navigate(protectedFolder);
      await navigate(child);
      await verifyMoveTargets();
      // Stay on this generation for longer than a bounded busy retry delay.
      await delay(1500);
      assert.equal(testCase.attempts, 1, 'A generic 503 never retries');
    }
  }

  const busy = await refreshCatalog('busy');
  busy.release();
  await settle(busy, 503);
  await waitRequest(busy.name, 'full', 2);
  await settle(busy, 200, 2);
  assert.deepEqual((await snapshot()).map(row => row.badge), ['1', '8', '5', null],
    'One retry after unread_busy publishes the counts');

  const stale = await refreshCatalog('stale');
  stale.release();
  await settle(stale, 503);
  assert.equal(stale.attempts, 1, 'Supersede the catalog while its retry is pending');
  const replacement = await refreshCatalog('replacement');
  replacement.release();
  await settle(replacement);
  // A late retry would hit the active case too. Track all full requests after
  // superseding the stale one, not only those labeled by the fixture as stale.
  await delay(1500);
  assert.equal(busy.attempts, 2, 'Explicit busy triggers exactly one successful retry');
  assert.equal(stale.attempts + replacement.attempts, 2, 'Replacing a busy catalog abandons its scheduled retry');
  assert.equal(await evaluate('window.fixtureAbortedFullFetches'), 0,
    'The app must not even try fetching with the superseded catalog signal');
  assert.deepEqual((await snapshot()).map(row => row.badge), [null, '10', '6', null]);

  for (const name of ['account', 'reader-account']) {
    // Both replies describe the same folder structure and deferred context.
    // Only the full response reports a different catalog or reader identity.
    const mismatch = await refreshCatalog(name);
    assert.deepEqual((await snapshot()).map(row => row.badge), [null, '10', '6', null],
      `${name}: retained counts are still visible while the full response is held`);
    assert.equal(await activeBadge(), null, 'Unread badges belong only in the folder tree');
    mismatch.release();
    await settle(mismatch);
    assert((await snapshot()).every(row => row.badge === null && row.badgeLabel === null),
      `${name}: context mismatch clears retained badges and does not apply counts from the mismatched response`);
    assert.equal(await activeBadge(), null, 'Unread badges belong only in the folder tree');
    const verifiedAgain = await refreshCatalog(`restore-${name}`);
    assert((await snapshot()).every(row => row.badge === null),
      `${name}: a later deferred response cannot revive discarded counts`);
    verifiedAgain.release();
    await settle(verifiedAgain);
    assert.deepEqual((await snapshot()).map(row => row.badge), [null, '10', '6', null]);
  }

  await until('SSE stream is connected', () => events.size);
  const beforeQuiet = await snapshot();
  assert.equal(await activeBadge(), null, 'Unread badges belong only in the folder tree');
  const quiet = beginCase('quiet');
  for (const stream of events) stream.write('event: sync\ndata: {}\n\n');
  await waitRequest(quiet.name, 'deferred');
  await waitRequest(quiet.name, 'full', 1);
  await until('quiet refresh rechecks the active folder', () => journal.some(row =>
    row.pathname === `${catalogRoute}/threads` && row.path === child && row.scenario === quiet.name));
  assert.equal(await evaluate(`window.fixtureCatalogSettled['quiet:1']`), undefined);
  assert.deepEqual(await snapshot(), beforeQuiet, 'The same quiet catalog keeps hydrated sidebar counts while full is held');
  assert.equal(await activeBadge(), null, 'Unread badges belong only in the folder tree');
  quiet.release();
  await settle(quiet);
  assert.deepEqual((await snapshot()).map(row => row.badge), ['2', '13', '8', null]);
  assert.equal(await activeBadge(), null, 'Unread badges belong only in the folder tree');
  await verifyMoveTargets();

  assert(journal.every(row => row.method === 'GET'), 'The smoke must never send a mail write');
  assert.deepEqual(runtimeErrors, []);
  console.log('Workspace catalog Chromium smoke passed');
} finally {
  currentCase?.release();
  ws?.close();
  for (const response of events) response.end();
  server.close();
  server.closeAllConnections();
  if (browser?.exitCode === null && browser?.signalCode === null) {
    const exited = once(browser, 'exit');
    browser.kill();
    await Promise.race([exited, delay(3000)]);
  }
  await rm(profile, {recursive: true, force: true, maxRetries: 10, retryDelay: 100});
}
