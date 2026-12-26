// node scripts/smoke_workspace_history.mjs [chromium-path] (Node 22+)
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {mkdtemp, readFile, rm} from 'node:fs/promises';
import {createServer} from 'node:http';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {cacheThreads, exerciseReaderCache} from './smoke_workspace_reader_cache_cases.mjs';
import {
  exerciseWarmActions, warmActionFixture, warmImagePattern, warmImageResponse, warmThreads,
} from './smoke_workspace_warm_actions.mjs';

const chrome = process.argv[2] ?? [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  process.env['ProgramFiles(x86)'] && join(process.env['ProgramFiles(x86)'], 'Microsoft/Edge/Application/msedge.exe'),
  '/usr/bin/chromium', '/usr/bin/google-chrome',
].find(path => path && existsSync(path));
assert(chrome, 'Pass a Chromium executable as the first argument');

const api = '/api/workspace';
const folders = `${api}/folders`;
const historyRoute = `${folders}/messages`;
const bodyRoute = `${folders}/message-body`;
const path = 'INBOX', epoch = 41, received_at = '2026-01-02T08:00:00Z';
const names = ['Early', 'Retry', 'Late A', 'Active B', 'Reduced motion', 'Image identity', 'SSE',
  'Source epoch change', 'SSE list failure', 'Unavailable selected body', 'Partial history',
  'Dismissal success A', 'Dismissal loading', 'Dismissal success B', 'Dismissal error',
  'Chronological selection', 'Singleton history', 'Short chronological selection', 'Offline SSE neighbor'];
const threads = names.map((name, index) => {
  const uid = 10 * (index + 1);
  return {
    name, uid, uids: [uid, uid + 1], body: `${name}: exact selected message text.`,
    otherSender: `${name}: opening sender`, title: `${name}: opening title`,
    binding: `fixture-representative-${uid}`, context: uid.toString(16).padStart(64, '0'),
  };
});
const [early, retry, late, active, reduced, image, sync, sourceConflict, failedSync, unavailable, partial,
  dismissSuccessA, dismissLoading, dismissSuccessB, dismissError, chronology, singleton, shortChronology, offlineNeighbor] = threads;
singleton.uids = [singleton.uid];
chronology.body += `\n\n${'Scrollable selected text.\n'.repeat(100)}`;
const archiveId = 1234;
const archiveKey = 'thread-image-archive';
const archiveSender = 'Sender from the alias-less archive copy';
const unrelatedFolder = 'New unrelated folder';
const imageUrl = 'https://images.fixture.invalid/hidden.png';
const imageBlockPrefix = 'workspace.mailImageBlocked.v1:';
const imageAlias = imageBlockPrefix + JSON.stringify(['imap', path, epoch, image.uid]);
const stableImageId = imageBlockPrefix + JSON.stringify(['email', archiveId]);
const formattedImage = {
  html: `<p>${image.body}</p>`,
  html_with_media: `<p>${image.body}</p><img src="${imageUrl}" alt="Hidden image fixture">`,
};
const assets = new Map();
for (const [route, file, type] of [
  ['/', 'design/mail-workspace.html', 'text/html; charset=utf-8'],
  ['/static/mail-reading-layout.js', 'static/mail-reading-layout.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-tabs.css', 'static/mail-tabs.css', 'text/css; charset=utf-8'],
  ['/static/mail-tabs-view.js', 'static/mail-tabs-view.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-tabs.js', 'static/mail-tabs.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-settings.css', 'static/mail-settings.css', 'text/css; charset=utf-8'],
  ['/static/mail-settings-navigation.js', 'static/mail-settings-navigation.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-settings.js', 'static/mail-settings.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-settings-compose.js', 'static/mail-settings-compose.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-settings-server.js', 'static/mail-settings-server.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-theme.js', 'static/mail-theme.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-theme.css', 'static/mail-theme.css', 'text/css; charset=utf-8'],
  ['/static/mail-redesign.css', 'static/mail-redesign.css', 'text/css; charset=utf-8'],
  ['/static/mail-bird.svg', 'static/mail-bird.svg', 'image/svg+xml; charset=utf-8'],
  ['/static/hermes-core.svg', 'static/hermes-core.svg', 'image/svg+xml; charset=utf-8'],
  ['/static/mail-reading.css', 'static/mail-reading.css', 'text/css; charset=utf-8'],
  ['/static/mail-assistant.js', 'static/mail-assistant.js', 'text/javascript; charset=utf-8'],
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
  ['/static/mail-chat-layout.js', 'static/mail-chat-layout.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-assistant.css', 'static/mail-assistant.css', 'text/css; charset=utf-8'],
  ['/static/ai-mark.svg', 'static/ai-mark.svg', 'image/svg+xml; charset=utf-8'],
  ['/static/ai-thinking.svg', 'static/ai-thinking.svg', 'image/svg+xml; charset=utf-8'],
  ['/static/mail-workspace.js', 'static/mail-workspace.js', 'text/javascript; charset=utf-8'],
  ['/static/mail-logo.svg', 'static/mail-logo.svg', 'image/svg+xml'],
  ['/static/mail-image.html', 'static/mail-image.html', 'text/html; charset=utf-8'],
  ['/static/mail-image.js', 'static/mail-image.js', 'text/javascript; charset=utf-8'],
]) {
  assets.set(route, {type, body: await readFile(new URL(`../${file}`, import.meta.url))});
}
const readerStyle = '/static/mail-reader-loading.css';
if (assets.get('/').body.includes(readerStyle)) {
  assets.set(readerStyle, {type: 'text/css; charset=utf-8',
    body: await readFile(new URL(`..${readerStyle}`, import.meta.url))});
}

function message(thread, opening = false, pending = false) {
  const location = {folder: opening ? 'Filed' : path, uid_validity: opening ? 73 : sourceEpoch,
    uid: opening ? thread.uid + 100 : thread.uid};
  return {...location, mailbox_locations: [location], received_at, sent_at: null, unread: false,
    sender: opening ? thread.otherSender : `${thread.name}: selected sender`,
    subject: opening ? thread.title : `${thread.name}: row subject`, to: [], cc: [],
    body_text: pending ? '' : opening ? `${thread.name}: opening text.` : variant(thread).body,
    formatted: thread === image && !opening && !pending ? formattedImage : null, attachments: [], truncated: false,
    body_context: opening ? location.uid.toString(16).padStart(64, '0') : variant(thread).context,
    body_binding: pending ? `fixture-history-card-${location.uid}` : null,
  };
}

function sourceSibling(thread) {
  const location = {folder: path, uid_validity: sourceEpoch, uid: thread.uids[1]};
  return {...message(thread, false, true), ...location, mailbox_locations: [location],
    sender: `${thread.name}: source sibling sender`, subject: `${thread.name}: source sibling subject`,
    body_context: location.uid.toString(16).padStart(64, '0'),
    body_binding: `fixture-history-card-${location.uid}`};
}

const requests = [], held = new Map(), eventClients = new Set();
let account = 'a', catalogContext = 'c', hasUnrelated = false, listRevision = 0, heldSseCatalog, heldAccountList;
let sourceEpoch = epoch;
let failServerList = false, heldListFailure;
let eventsOffline = false;
let cacheMode, holdCacheCatalog, heldCacheCatalog, holdCacheBody, holdCacheHistory, heldCacheHistory;
const fixtureThreads = () => cacheMode === 'warm-actions' ? warmThreads : cacheMode ? cacheThreads : threads;
const warmActions = warmActionFixture({message, sourceSibling, accountKey: () => account.repeat(64)});
const heldBodies = new Map();
function variant(thread) {
  if (account === 'a' && sourceEpoch === epoch) return thread;
  return {...thread, binding: `${thread.binding}-${account}-${sourceEpoch}`,
    context: `${account}${sourceEpoch.toString(16)}${thread.context.slice(-4)}`.padEnd(64, '0'),
    body: `${thread.name}: text from account ${account}, epoch ${sourceEpoch}.`};
}
const availableSibling = message(unavailable, true);
const siblingBinding = message(unavailable, true, true).body_binding;
const firstSibling = message(late, true);
const firstSiblingBinding = message(late, true, true).body_binding;
const unopenedSibling = {...sourceSibling(late),
  subject: 'Different sibling subject', sender: 'Unopened sibling sender', body_text: 'Only the unopened sibling body.',
  body_binding: null};
const unopenedBinding = 'fixture-unopened-sibling-fresh';
const oldUnopenedBinding = 'fixture-unopened-sibling-stale';
const offlineNeighborBody = message(offlineNeighbor, true);
const offlineOldBinding = 'fixture-offline-neighbor-stale', offlineNewBinding = 'fixture-offline-neighbor-fresh';
const folderItem = (path, kind) => ({
  path, kind, move_target: true, selectable: true, delimiter: '/', unread_count: 0,
});
function sendSync() {
  assert(eventClients.size, 'The workspace is connected to the fixture SSE stream');
  for (const client of eventClients) client.write('event: sync\ndata: {}\n\n');
}
const server = createServer((req, res) => {
  const {pathname, search, searchParams} = new URL(req.url, 'http://fixture.invalid');
  res.setHeader('Cache-Control', 'no-store');
  const asset = assets.get(pathname);
  if (asset && req.method === 'GET') {
    res.setHeader('Content-Type', asset.type);
    if (pathname === '/') res.setHeader('Content-Security-Policy',
      "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; " +
      "script-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'");
    if (pathname === '/static/mail-image.html') {
      requests.push({method: req.method, pathname});
      res.setHeader('Content-Security-Policy', "default-src 'none'; img-src https:; style-src 'unsafe-inline'; " +
        "script-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'");
    }
    return res.end(asset.body);
  }
  const entry = {method: req.method, pathname, search, binding: req.headers['x-mail-body-binding'], account};
  requests.push(entry);
  const json = (value, status = 200) => {
    res.writeHead(status, {'Content-Type': 'application/json'});
    res.end(JSON.stringify(value));
  };
  if (req.method !== 'GET') return json({detail: 'Fixture does not allow writes'}, 405);
  if (pathname === folders) {
    const catalog = {
      enabled: true, move_enabled: true, catalog_context: catalogContext.repeat(64),
      reader_account_context: (account === 'a' ? '0' : '1').repeat(64),
      unread_deferred: searchParams.get('unread') === 'deferred',
      folders: [folderItem(path, 'inbox'), folderItem('Filed', 'folder'),
        ...(hasUnrelated ? [folderItem(unrelatedFolder, 'other')] : [])],
    };
    if (holdCacheCatalog && catalog.unread_deferred) {
      holdCacheCatalog = false;
      heldCacheCatalog = () => json(catalog);
      return;
    }
    if (listRevision === 1 && catalog.unread_deferred && !heldSseCatalog) {
      heldSseCatalog = () => json(catalog);
      return;
    }
    return json(catalog);
  }
  if (pathname === `${folders}/threads` && searchParams.get('path') === path) {
    if (failServerList && searchParams.get('counts') === 'deferred') {
      const fail = () => json({detail: 'Synthetic list failure after SSE'}, 503);
      if (heldListFailure) return fail();
      heldListFailure = fail;
      return;
    }
    const bound = searchParams.get('representative') === 'body';
    const offset = Number(searchParams.get('offset') ?? 0);
    const rows = cacheMode === 'pagination'
      ? offset === 0 ? cacheThreads.slice(0, -1) : cacheThreads.slice(-1)
      : fixtureThreads();
    const page = {account_key: account.repeat(64), uid_validity: sourceEpoch, archived: false,
      total: fixtureThreads().length, scanned: rows.length, order_mode: 'received',
      has_more: offset + rows.length < fixtureThreads().length,
      counts_context: (account === 'a' ? 'd' : 'e').repeat(64), counts_deferred: searchParams.get('counts') === 'deferred',
      threads: rows.map(thread => ({
        uids: thread.uids, subject: `${thread.name}: row subject${thread === sync && listRevision ? ` (${listRevision})` : ''}`,
        sender: `${thread.name}: selected sender`,
        received_at, search_text: thread.name, message_count: thread.uids.length, unread: false,
        ...(bound && {representative_uid: thread.uid,
           body_binding: variant(thread).binding, body_context: variant(thread).context}),
      })),
    };
    if (account === 'b' && page.counts_deferred && !heldAccountList) {
      heldAccountList = () => json(page);
      return;
    }
    return json(page);
  }
  if (pathname === `${api}/favorites` && !searchParams.has('live_only')) {
    return json({has_more: false, threads: [{legacy_key: archiveKey, legacy_archived: true, subject: 'Archived copy of image fixture',
      sender: archiveSender, received_at, message_count: 1, unread: false}]});
  }
  if (pathname === `${api}/threads/${archiveKey}` && searchParams.get('archived') === 'true') {
    return json([{id: archiveId, sender: archiveSender, subject: 'Archived copy of image fixture',
      received_at, body_text: image.body, formatted: formattedImage, attachments: [], mailbox_locations: []}]);
  }
  if (pathname === bodyRoute) {
    const warmBody = cacheMode === 'warm-actions' && !search && warmActions.body(entry.binding);
    if (warmBody) return json(warmBody);
    const thread = fixtureThreads().find(item => variant(item).binding === entry.binding);
    const heldExpiryBody = !search && holdCacheBody && thread === cacheThreads[0];
    if (!search && (thread === early || thread === unavailable || (account === 'b' && thread === sync) ||
        (cacheMode === 'pagination' && heldCacheCatalog && thread === cacheThreads[0]) ||
        heldExpiryBody ||
        entry.binding === siblingBinding || entry.binding === firstSiblingBinding ||
        entry.binding === unopenedBinding || entry.binding === offlineNewBinding)) {
      if (heldExpiryBody) holdCacheBody = false;
      const attempts = heldBodies.get(entry.binding) ?? [];
      heldBodies.set(entry.binding, attempts);
      const body = thread ? message(thread) : entry.binding === siblingBinding ? availableSibling
        : entry.binding === firstSiblingBinding ? firstSibling
        : entry.binding === offlineNewBinding ? offlineNeighborBody : unopenedSibling;
      attempts.push((status = 200) => json(status === 200
        ? body
        : {detail: 'Synthetic body failure'}, status));
      return;
    }
    return thread && !search ? json(message(thread))
      : json({detail: 'Expected the representative binding in the header only'}, 404);
  }
  if (pathname === historyRoute && searchParams.get('layout') === 'history' &&
      searchParams.get('live_only') === 'true' && searchParams.get('path') === path &&
       searchParams.get('uid_validity') === String(sourceEpoch)) {
    const thread = fixtureThreads().find(item => searchParams.get('uids') === item.uids.join(','));
    if (thread && cacheMode === 'warm-actions') return warmActions.history(thread, json);
    if (thread && cacheMode) {
      const release = () => json({
        thread_subject: thread.title, partial: false,
        messages: [message(thread, false, true), {...message(thread, true, true),
          ...(cacheMode === 'pagination' && heldCacheCatalog && {sender: 'Fresh header after sync'})},
        sourceSibling(thread)],
      });
      if (holdCacheHistory && thread === cacheThreads[0]) {
        holdCacheHistory = false;
        heldCacheHistory = release;
        return;
      }
      return release();
    }
    if (thread) {
      const active = held.get(thread.uid) ?? [];
      const responseId = `${thread.uid}:${active.length + 1}`;
      held.set(thread.uid, active);
      res.setHeader('X-Fixture-History', responseId);
      const attempt = {responseId, release: (status = 200, marker, {partial = false} = {}) => {
        const title = marker ?? thread.title;
        const opening = message(thread, true, true);
        const selected = {...message(thread, false, true), ...(thread === image && {image_email_id: archiveId})};
        const older = {...opening, subject: title, sender: marker ?? thread.otherSender,
          ...(thread === late && responseId === `${late.uid}:2` && {
            move_anchor: {...opening.mailbox_locations[0], account_key: entry.account.repeat(64)},
          }),
          ...(thread === offlineNeighbor && {
            body_binding: responseId === `${offlineNeighbor.uid}:1` ? offlineOldBinding : offlineNewBinding,
            move_anchor: {...opening.mailbox_locations[0], account_key: entry.account.repeat(64)},
          }),
        };
        const tail = thread === singleton ? undefined :
          thread === late ? {...unopenedSibling, body_text: '',
            body_binding: active.length < 3 ? oldUnopenedBinding : unopenedBinding} : sourceSibling(thread);
        const messages = thread === singleton ? [selected] : [selected, older, tail];
        if (thread === chronology || thread === shortChronology) {
          // The API is newest-first, independently of physical UIDs. The selected
          // body must remain visible as the newer card is inserted above it.
          older.received_at = '2026-01-01T08:00:00Z';
          tail.received_at = '2026-01-03T08:00:00Z';
          messages.splice(0, 3, tail, selected, older);
        }
        json(status === 200 ? {
          thread_subject: title, partial,
          // Only history metadata: the selected body was fetched separately.
          messages,
        } : {detail: status === 409 ? {code: marker} : 'Synthetic history failure'}, status);
      }};
      active.push(attempt);
      res.once('close', () => { attempt.aborted = !res.writableEnded; });
      return;
    }
  }
  if (pathname === `${api}/events`) {
    if (eventsOffline) return json({detail: 'Synthetic SSE unavailable; HTTP reads still work'}, 503);
    res.writeHead(200, {'Content-Type': 'text/event-stream'});
    eventClients.add(res);
    res.on('close', () => eventClients.delete(res));
    return res.write(': fixture awaiting explicit sync events\n\n');
  }
  if ([`${api}/agent-folders`, '/api/tasks/'].includes(pathname)) return json([]);
  return json({detail: 'Unknown synthetic route'}, 404);
});

async function until(description, probe) {
  const deadline = Date.now() + 8000;
  do {
    const result = await probe();
    if (result) return result;
    await delay(35);
  } while (Date.now() < deadline);
  throw Error(`Timed out: ${description}\nRequests: ${JSON.stringify(requests)}`);
}

// Serialized into Chromium. Use the reader's accessible status rather than a
// particular CSS class or spinner shape; text by itself is not a visual mark.
function inspectReader(body) {
  const reader = document.querySelector('#reader');
  const visible = node => node?.checkVisibility({opacityProperty: true, visibilityProperty: true}) &&
    node.getBoundingClientRect().width > 0 && node.getBoundingClientRect().height > 0;
  const walker = document.createTreeWalker(reader, NodeFilter.SHOW_TEXT);
  let selectedText;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.textContent.trim() === body && visible(node.parentElement) && node.parentElement.closest('details[open]')) {
      selectedText = node;
      break;
    }
  }
  const range = document.createRange();
  if (selectedText) range.selectNodeContents(selectedText);
  const box = selectedText && range.getBoundingClientRect();
  const readable = box?.width > 0 && box.height > 0 && [.12, .5, .88].every(x =>
    [.25, .75].every(y => selectedText.parentElement.contains(
      document.elementFromPoint(box.left + box.width * x, box.top + box.height * y))));
  const states = [...reader.querySelectorAll('[role="status"], [role="alert"], [aria-live]')]
    .filter(node => visible(node) && /истори|history/i.test(node.textContent));
  const errorText = /ошиб|не удал|fail|error/i;
  const status = states.find(node => /загружа|загрузка|догружа|loading/i.test(node.textContent) &&
    !errorText.test(node.textContent));
  const loaded = states.find(node => /история загружена|history (?:loaded|complete)/i.test(node.textContent));
  const chosen = selectedText?.parentElement.closest('details[open]');
  const directlyBelow = node => {
    if (!node || !chosen) return false;
    const statusBox = node.getBoundingClientRect();
    const chosenBox = chosen.getBoundingClientRect();
    return chosen.nextElementSibling?.contains(node) === true && statusBox.top >= chosenBox.bottom - 1 &&
      node.contains(document.elementFromPoint(statusBox.left + statusBox.width / 2, statusBox.top + statusBox.height / 2));
  };
  const drawn = style => style.backgroundImage !== 'none' ||
    (style.borderTopStyle !== 'none' && parseFloat(style.borderTopWidth) > 0) ||
    !['rgba(0, 0, 0, 0)', 'transparent'].includes(style.backgroundColor);
  const pseudoDrawn = (node, pseudo) => {
    const style = getComputedStyle(node, pseudo);
    return !['none', 'normal'].includes(style.content) && (style.content !== '""' || drawn(style));
  };
  const candidates = status ?
    [status, ...status.querySelectorAll('svg, progress, [role="progressbar"], [aria-hidden="true"]')] : [];
  const mark = candidates.find(node => visible(node) && (
    node.matches('progress') || (node.matches('svg') && node.querySelector('path,line,circle,rect,use,polyline')) ||
    (node !== status && drawn(getComputedStyle(node))) || pseudoDrawn(node, '::before') || pseudoDrawn(node, '::after')
  ));
  const markBox = mark?.getBoundingClientRect();
  const markHit = markBox && status.contains(document.elementFromPoint(
    markBox.left + markBox.width / 2, markBox.top + markBox.height / 2));
  const separated = markBox && box &&
    (markBox.bottom <= box.top || markBox.top >= box.bottom || markBox.left >= box.right || markBox.right <= box.left);
  const retry = [...reader.querySelectorAll('button:not(:disabled):not([aria-disabled="true"])')].find(button =>
    visible(button) && /повторить|retry/i.test(button.getAttribute('aria-label') ?? button.textContent));
  return {readable, box: readable ? [box.left, box.top, box.width, box.height] : null, status: Boolean(status),
    statusBelow: directlyBelow(status), loaded: Boolean(loaded), loadedBelow: directlyBelow(loaded),
    mark: Boolean(markHit), separated: Boolean(separated), retry: Boolean(retry),
    error: states.some(node => errorText.test(node.textContent)),
    moving: Boolean(status?.getAnimations({subtree: true}).some(animation => animation.playState === 'running')),
    open: [...reader.querySelectorAll('details[open] summary')].map(node => node.textContent.trim()),
    readerText: reader.innerText, scroll: reader.scrollTop};
}

// Serialized into Chromium. Require actual painted, unobscured skeleton bars in
// the message-body region, not an empty placeholder or the thread-list skeleton.
function inspectBodyPlaceholder(sender) {
  const reader = document.querySelector('#reader');
  const card = [...reader.querySelectorAll('details')].find(node =>
    node.querySelector(':scope > summary')?.textContent.includes(sender));
  const region = card?.querySelector('.letter') ?? (!card && reader.querySelector('.letter'));
  const visible = node => node?.checkVisibility({opacityProperty: true, visibilityProperty: true}) &&
    node.getBoundingClientRect().width > 0 && node.getBoundingClientRect().height > 0;
  const skeleton = region?.querySelector('[data-mail-body-skeleton]');
  const glyphs = [...(skeleton?.children ?? [])];
  const painted = glyphs.filter(node => {
    if (!visible(node)) return false;
    const box = node.getBoundingClientRect(), style = getComputedStyle(node);
    return node.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)) &&
      (style.backgroundImage !== 'none' || !['transparent', 'rgba(0, 0, 0, 0)'].includes(style.backgroundColor));
  });
  const busy = region?.closest('[aria-busy="true"]') ?? region?.querySelector('[aria-busy="true"]');
  const status = [...(card ?? reader).querySelectorAll('[role="status"], [aria-live]')].find(node =>
    !node.closest('[hidden], [aria-hidden="true"]') && /загруз|loading/i.test(node.textContent) &&
    /письм|message/i.test(node.textContent));
  return {present: Boolean(skeleton), visible: painted.length > 0, busy: Boolean(busy),
    accessible: Boolean(status || (busy && !busy.closest('[aria-hidden="true"]') &&
      /загруз|loading/i.test(busy.getAttribute('aria-label') ?? ''))),
    decorative: painted.length > 0 && painted.every(node => node.closest('[aria-hidden="true"]')),
    moving: Boolean(region?.getAnimations({subtree: true}).some(animation => animation.playState === 'running'))};
}

// Check actual text line boxes (a wrapper can fit while its text overflows).
// Work in viewport coordinates after scrolling the notice into view.
function inspectNarrowHistoryError() {
  const reader = document.querySelector('#reader');
  const progress = reader.querySelector('[data-history-progress]');
  const label = progress.querySelector('[data-history-label]');
  const retry = progress.querySelector('[data-action="history-retry"]');
  const cards = [...reader.querySelectorAll('details[data-mail-index]')];
  progress.scrollIntoView({block: 'center', inline: 'nearest'});
  const asBox = ({left, top, right, bottom}) => ({left, top, right, bottom});
  const box = node => asBox(node.getBoundingClientRect());
  const textBoxes = node => {
    const range = document.createRange();
    range.selectNodeContents(node);
    return [...range.getClientRects()].filter(rect => rect.width > 0 && rect.height > 0).map(asBox);
  };
  const notice = box(progress);
  const readerBox = box(reader);
  const viewport = {left: readerBox.left + reader.clientLeft, top: readerBox.top + reader.clientTop,
    right: Math.min(innerWidth, readerBox.left + reader.clientLeft + reader.clientWidth),
    bottom: Math.min(innerHeight, readerBox.top + reader.clientTop + reader.clientHeight)};
  const lines = textBoxes(label), button = box(retry), buttonLines = textBoxes(retry);
  const contains = (outer, inner) => inner.left >= outer.left - 1 && inner.right <= outer.right + 1 &&
    inner.top >= outer.top - 1 && inner.bottom <= outer.bottom + 1;
  const overlaps = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1 &&
    Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
  const hit = (node, rect) => node.contains(document.elementFromPoint(
    (rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2));
  const cardBoxes = cards.map(box);
  const parts = [button, ...lines, ...buttonLines];
  return {width: innerWidth, font: parseFloat(getComputedStyle(label).fontSize),
    retryFont: parseFloat(getComputedStyle(retry).fontSize), cards: cards.length,
    notice, viewport, lines, button, buttonLines, cardBoxes,
    noOverflow: lines.length > 0 && buttonLines.length > 0 && contains(viewport, notice) &&
      parts.every(rect => contains(notice, rect)) && buttonLines.every(rect => contains(button, rect)),
    noOverlap: lines.every(rect => !overlaps(rect, button)) &&
      cardBoxes.every(card => [notice, ...parts].every(rect => !overlaps(rect, card))),
    reachable: lines.length > 0 && lines.every(rect => hit(label, rect)) && hit(retry, button)};
}

const tmp = join(tmpdir(), 'opencode');
const profile = await mkdtemp(join(existsSync(tmp) ? tmp : tmpdir(), 'workspace-history-'));
let browser, ws;
try {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const origin = `http://127.0.0.1:${server.address().port}`;
  browser = spawn(chrome, [
    '--headless', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--disable-sync', '--disable-component-update', '--disable-extensions', '--remote-debugging-port=0',
    // Keep the sandboxed viewer in the intercepted CDP target; its HTML sandbox remains enforced.
    '--disable-site-isolation-trials', '--disable-features=IsolateSandboxedIframes',
    '--proxy-server=http://127.0.0.1:1', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
    `--proxy-bypass-list=<-loopback>;127.0.0.1:${server.address().port}`,
    '--window-size=1600,1000', `--user-data-dir=${profile}`, 'about:blank',
  ], {stdio: ['ignore', 'ignore', 'pipe']});
  let log = '';
  browser.stderr.on('data', chunk => log = (log + chunk).slice(-4096));
  browser.on('error', error => log += error);
  const port = await until('DevTools port', () => log.match(/DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/)?.[1]);
  const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  ws = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
  await once(ws, 'open', {signal: AbortSignal.timeout(8000)});
  let id = 0, documentLoads = 0;
  const pending = new Map(), runtimeErrors = [], outsideFixture = [], imageRequests = [], imageInterceptionErrors = [];
  ws.onmessage = ({data}) => {
    const reply = JSON.parse(data);
    pending.get(reply.id)?.(reply);
    if (reply.method === 'Page.loadEventFired') documentLoads++;
    if (reply.method === 'Runtime.exceptionThrown') {
      const details = reply.params.exceptionDetails;
      runtimeErrors.push(details.exception?.description ?? details.text);
    }
    if (reply.method === 'Network.requestWillBeSent' &&
        /^https?:/.test(reply.params.request.url) && new URL(reply.params.request.url).origin !== origin) {
      outsideFixture.push(reply.params.request.url);
    }
    if (reply.method === 'Fetch.requestPaused') {
      void (async () => {
        const response = warmImageResponse(reply.params);
        await send('Fetch.fulfillRequest', response);
        imageRequests.push(reply.params.request.url);
      })().catch(error => imageInterceptionErrors.push(error.message));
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
  async function evaluate(expression) {
    const reply = await send('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true});
    if (reply.exceptionDetails) throw Error(reply.exceptionDetails.exception?.description ?? expression);
    return reply.result.value;
  }
  await send('Runtime.enable');
  await send('Accessibility.enable');
  await send('Network.enable');
  await send('Page.enable');
  await send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'no-preference'}]});
  await send('Page.addScriptToEvaluateOnNewDocument', {source: `(() => {
    if (window !== window.top || location.origin !== ${JSON.stringify(origin)}) return;
    const realNow = performance.now.bind(performance);
    Object.defineProperty(performance, 'now', {value: () => window.fixtureReaderClock ?? realNow()});
    if (localStorage.getItem('workspace.autoLoadMailImages') === null) localStorage.setItem('workspace.autoLoadMailImages', '1');
    // Model an explicit prior hide on the live message, before its archive ID was known.
    localStorage.setItem(${JSON.stringify(imageAlias)}, '1');
    const fetchOriginal = window.fetch.bind(window);
    const settled = window.fixtureSettledHistory = {};
    const readerReads = window.fixtureReaderReads = [];
    window.fetch = async (input, options) => {
      const url = new URL(input?.url ?? input, location.href);
      if ([${JSON.stringify(historyRoute)}, ${JSON.stringify(bodyRoute)}].includes(url.pathname)) {
        readerReads.push(url.pathname);
      }
      const forceLateDelivery = url.pathname === ${JSON.stringify(historyRoute)} &&
        [${JSON.stringify(late.uids.join(','))}, ${JSON.stringify(sync.uids.join(','))}].includes(url.searchParams.get('uids'));
      // Deliver intentionally stale history despite an abort, testing the
      // app's guards as well as its cancellation.
      const response = await fetchOriginal(input, forceLateDelivery ? {...options, signal: undefined} : options);
      const id = response.headers.get('X-Fixture-History');
      if (id) {
        const observe = () => requestAnimationFrame(() => { settled[id] = response.status; });
        if (!response.ok) observe();
        const json = response.json.bind(response);
        response.json = (...args) => json(...args).finally(observe);
      }
      return response;
    };
  })()`});

  const snapshot = thread => evaluate(`(${inspectReader})(${JSON.stringify(thread.body)})`);
  const reviewFailures = [];
  // DOM hierarchy and Chromium AX exposure can catch blocked live regions,
  // not prove when (or whether) NVDA/JAWS/VoiceOver would speak an update.
  async function verifyLive(label, pattern) {
    const candidates = await evaluate(`(() => {
      const matches = ${pattern};
      window.fixtureLiveNodes = [...document.querySelectorAll('[role="status"], [role="alert"], [aria-live]')]
        .filter(node => matches.test(node.textContent.trim()));
      return window.fixtureLiveNodes.map(node => ({
        text: node.textContent.trim(), busy: Boolean(node.closest('[aria-busy="true"]')),
        mountedBeforeInteraction: window.fixtureInitialLiveNodes.has(node),
      }));
    })()`);
    for (const [index, candidate] of candidates.entries()) {
      const {result} = await send('Runtime.evaluate', {expression: `window.fixtureLiveNodes[${index}]`});
      try {
        const {nodes: [ax]} = await send('Accessibility.getPartialAXTree', {
          objectId: result.objectId, fetchRelatives: false,
        });
        const live = ax?.properties?.find(property => property.name === 'live')?.value?.value;
        candidate.live = live ?? null;
        candidate.ignored = ax?.ignored ?? true;
        if (['polite', 'assertive'].includes(live) && !candidate.ignored && !candidate.busy &&
            candidate.mountedBeforeInteraction) return;
      } finally {
        await send('Runtime.releaseObject', {objectId: result.objectId});
      }
    }
    reviewFailures.push(`${label}: no pre-mounted unblocked live region in Chromium AX (${JSON.stringify(candidates)})`);
  }
  const bodyState = sender => evaluate(`(${inspectBodyPlaceholder})(${JSON.stringify(sender)})`);
  const toggleCard = sender => evaluate(`(() => {
    const summary = [...document.querySelectorAll('#reader details summary')].find(node =>
      node.textContent.includes(${JSON.stringify(sender)}));
    summary.click();
    return summary.parentElement.open;
  })()`);
  const bodyReadable = body => evaluate(`(${inspectReader})(${JSON.stringify(body)}).readable`);
  const openCardText = (sender, body) => evaluate(`(() => {
    const card = [...document.querySelectorAll('#reader details[open]')].find(node =>
      node.querySelector(':scope > summary')?.innerText.includes(${JSON.stringify(sender)}));
    const letter = card?.querySelector('.letter');
    return Boolean(letter?.checkVisibility() && letter.innerText.trim() === ${JSON.stringify(body)});
  })()`);
  const cardDraggable = sender => evaluate(`[...document.querySelectorAll('#reader details > summary')]
    .find(summary => summary.innerText.includes(${JSON.stringify(sender)}))?.draggable === true`);
  const bodyRequest = (binding, attempt = 1) => until(`Body #${attempt} for ${binding} is in flight`,
    () => heldBodies.get(binding)?.[attempt - 1]);
  const bodyLoading = async (sender, {reducedMotion = false} = {}) => {
    let state;
    try {
      await until(`${sender}: visible and accessible skeleton while body is held`, async () => {
        state = await bodyState(sender);
        return state.visible && state.busy && state.accessible && state.decorative;
      });
    } catch (error) {
      error.message += `\nBody state: ${JSON.stringify(state)}`;
      throw error;
    }
    if (reducedMotion) assert.equal(state.moving, false, 'Reduced motion keeps the visible skeleton static');
  };
  const noBodyPlaceholder = async sender => {
    const {present, busy} = await bodyState(sender);
    assert(!present && !busy, `${sender}: response clears skeleton and busy state`);
  };
  const history = (thread, attempt = 1) => until(`${thread.name} history #${attempt} is in flight`,
    () => held.get(thread.uid)?.[attempt - 1]);
  const loading = async thread => {
    await history(thread);
    let state;
    try {
      return await until(`${thread.name}: selected text and visible history graphic before history resolves`, async () => {
        state = await snapshot(thread);
        return state.readable && state.status && state.mark && state.separated && state;
      });
    } catch (error) {
      error.message += `\nReader: ${JSON.stringify(state)}\nRuntime errors: ${runtimeErrors.join('\n')}`;
      throw error;
    }
  };
  const bodyBindings = () => requests.filter(request => request.pathname === bodyRoute).map(request => request.binding);
  const clickRow = async (thread, {warm = false} = {}) => {
    const count = bodyBindings().length;
    assert(await evaluate(`(() => {
      const row = [...document.querySelectorAll('#rows [data-thread]')].find(
        node => node.textContent.includes(${JSON.stringify(`${thread.name}: row subject`)}));
      if (!row) return false;
      row.click();
      return true;
    })()`), `${thread.name} appears in the live list`);
    if (!warm) {
      await until(`${thread.name} reads the representative (not the largest UID)`, () =>
        bodyBindings().length > count);
      assert.equal(bodyBindings()[count], thread.binding);
    }
  };
  const checkWarm = async (label, action) => {
    const count = bodyBindings().length;
    await evaluate(`(() => {
      const selector = '[data-mail-body-skeleton]';
      const reader = document.querySelector('#reader');
      window.fixtureSkeletons = [];
      window.fixtureObserveSkeletons = records => {
        for (const {addedNodes} of records) for (const node of addedNodes) {
          if (node.nodeType === Node.ELEMENT_NODE && (node.matches(selector) || node.querySelector(selector))) {
            window.fixtureSkeletons.push(true);
          }
        }
      };
      window.fixtureSkeletonObserver = new MutationObserver(window.fixtureObserveSkeletons);
      window.fixtureSkeletonObserver.observe(reader, {childList: true, subtree: true});
    })()`);
    try {
      await action();
      assert.equal(bodyBindings().length, count, `${label}: did not make another body GET`);
      assert.deepEqual(await evaluate(`window.fixtureObserveSkeletons(window.fixtureSkeletonObserver.takeRecords());
        window.fixtureSkeletons`), [], `${label}: did not insert a body skeleton, even transiently`);
    } finally {
      await evaluate('window.fixtureSkeletonObserver.disconnect()');
    }
  };
  const readerReadCount = () => evaluate('window.fixtureReaderReads.length');
  const watchHistoryLoader = () =>
    evaluate(`(() => {
      const selector = '[data-history-progress][aria-busy="true"]';
      let busy = false;
      const inspect = records => {
        busy ||= records.some(record =>
          (record.type === 'attributes' && record.target.matches('[data-history-progress]') &&
            (record.oldValue === 'true' || record.target.matches(selector))) ||
          [...record.addedNodes].some(node => node.nodeType === Node.ELEMENT_NODE &&
            (node.matches(selector) || node.querySelector(selector))));
      };
      const observer = new MutationObserver(inspect);
      observer.observe(document.querySelector('#reader'), {
        childList: true, subtree: true, attributes: true, attributeFilter: ['aria-busy'], attributeOldValue: true,
      });
      window.fixtureStopWarmHistory = () => {
        inspect(observer.takeRecords());
        observer.disconnect();
        return busy;
      };
    })()`);
  const checkWarmHistory = async (label, action) => {
    const count = await readerReadCount();
    await watchHistoryLoader();
    try {
      await checkWarm(label, action);
      await evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))');
      assert.deepEqual(await evaluate(`window.fixtureReaderReads.slice(${count})`), [],
        `${label}: complete verified history requires neither a history GET nor a body GET`);
      assert(!await evaluate('window.fixtureStopWarmHistory()'), `${label}: no transient history loader`);
    } finally {
      await evaluate('window.fixtureStopWarmHistory()');
    }
  };
  const historyView = () => evaluate(`(() => {
    const reader = document.querySelector('#reader');
    const notice = reader.querySelector('[data-history-progress]');
    const pending = /загружа|загрузка|догружа|loading/i.test(notice?.textContent ?? '') &&
      notice.checkVisibility({opacityProperty: true, visibilityProperty: true});
    const spinner = notice?.querySelector('.history-spinner:not([hidden])');
    const spinnerVisible = Boolean(spinner?.checkVisibility({opacityProperty: true, visibilityProperty: true}) &&
      spinner.getBoundingClientRect().width > 0 && spinner.getBoundingClientRect().height > 0);
    const belowSelected = notice?.previousElementSibling?.matches('details[open]') === true;
    const summaries = [...reader.querySelectorAll('details > summary')].map(node => ({
      text: node.innerText, open: node.parentElement.open,
    }));
    return {pending, spinnerVisible, belowSelected, summaries};
  })()`);
  function sameReading(before, after) {
    assert(after.readable, 'Selected message remains readable');
    assert.equal(after.open.length, 1, 'Only the chosen message stays open');
    assert.equal(after.scroll, before.scroll, 'History must not scroll the reader');
    assert(after.box.every((value, i) => Math.abs(value - before.box[i]) <= 1),
      `Selected text moved: ${before.box} -> ${after.box}`);
  }
  const complete = (thread, before, {warm = false} = {}) => until(`${thread.name}: history appended without taking over the reader`, async () => {
    const state = await snapshot(thread);
    if (state.status || state.error || state.retry || !state.readerText.includes(thread.otherSender)) return false;
    if (warm) {
      assert(state.readable && state.open.length === 1, 'The warm selected letter stays readable and open');
      if (state.scroll !== before.scroll || state.box.some((value, i) => Math.abs(value - before.box[i]) > 1)) {
        reviewFailures.push(`${thread.name}: warm history moved reading position (${before.box} -> ${state.box})`);
      }
    } else sameReading(before, state);
    return state;
  });
  const successExit = thread => evaluate(`new Promise(resolve => {
    const reader = document.querySelector('#reader');
    const progress = reader.querySelector('[data-history-progress]');
    const label = progress.querySelector('[data-history-label]');
    const selected = progress.previousElementSibling;
    const nextCard = [...reader.querySelectorAll('details[data-mail-index]')].find(card =>
      card.querySelector(':scope > summary')?.textContent.includes(${JSON.stringify(thread.otherSender)}));
    if (!selected.matches('details[open]') || !nextCard || nextCard.open ||
        !(progress.compareDocumentPosition(nextCard) & Node.DOCUMENT_POSITION_FOLLOWING)) {
      throw Error('Expected the selected letter and a collapsed history card below the success notice');
    }
    const initial = label.getBoundingClientRect().top;
    const deadline = performance.now() + 7000;
    const samples = [];
    let goneFrames = 0;
    function frame() {
      const visible = label.checkVisibility({opacityProperty: true, visibilityProperty: true}) &&
        label.getBoundingClientRect().height > 0 && /история загружена|history (loaded|complete)/i.test(label.textContent);
      const gone = !visible && (!progress.isConnected || !progress.getClientRects().length);
      const {left, top, width, height} = selected.getBoundingClientRect();
      samples.push({
        visible, gone, labelOffset: visible ? label.getBoundingClientRect().top - initial : null,
        moving: visible && progress.getAnimations({subtree: true}).some(animation =>
          animation.playState === 'running' &&
          animation.effect?.getKeyframes().some(frame => frame.transform && frame.transform !== 'none')),
        cardTop: nextCard.getBoundingClientRect().top,
        selected: [left, top, width, height], scroll: reader.scrollTop,
        cardsIntact: selected.isConnected && selected.open && nextCard.isConnected && !nextCard.open,
      });
      goneFrames = gone ? goneFrames + 1 : 0;
      // Opacity can reach zero before layout space is removed. Keep sampling
      // through removal and the next frames, not just while the text is visible.
      if (goneFrames === 3 || performance.now() >= deadline) return resolve(samples);
      requestAnimationFrame(frame);
    }
    frame();
  })`);
  function exitGeometry(samples) {
    assert(samples[0].visible && !samples[0].gone && samples.at(-1).gone,
      'The visible success notice disappears and gives up its layout space');
    const [initial] = samples;
    assert(samples.every(frame => frame.cardsIntact && frame.scroll === initial.scroll &&
      frame.selected.every((value, i) => Math.abs(value - initial.selected[i]) <= 1)),
    'The selected open letter and reader scroll stay fixed throughout dismissal');
    const before = samples.filter(frame => !frame.gone);
    const after = samples.filter(frame => frame.gone);
    assert(after.every(frame => Math.abs(frame.cardTop - after[0].cardTop) <= 1),
      'The lower history card is stable after dismissal');
    return {before, start: initial.cardTop, end: after[0].cardTop};
  }
  const settle = ({responseId}, status) => until(`${responseId} delivered and handled by the browser`, () =>
    evaluate(`window.fixtureSettledHistory[${JSON.stringify(responseId)}] === ${status}`));
  const rowText = text => evaluate(`[...document.querySelectorAll('#rows [data-thread]')].some(
    node => node.textContent.includes(${JSON.stringify(text)}))`);
  const historyFailure = (thread, label) => until(label, async () => {
    const state = await snapshot(thread);
    return state.error && state.retry && !state.status && !state.mark && state;
  });
  const clickHistoryRetry = () => evaluate(`Array.from(document.querySelectorAll('#reader button:not(:disabled):not([aria-disabled="true"])')).find(button =>
    button.checkVisibility({opacityProperty:true,visibilityProperty:true}) &&
    /повторить|retry/i.test(button.getAttribute('aria-label') ?? button.textContent)).click()`);

  await send('Page.navigate', {url: origin});
  await until('live list requests representative=body', () => requests.some(request =>
    request.pathname === `${folders}/threads` && new URLSearchParams(request.search).get('representative') === 'body'));
  await until('all live rows are rendered', () =>
    evaluate(`document.querySelectorAll('#rows [data-thread]').length === ${threads.length}`));
  assert.equal(requests.filter(request => request.pathname === bodyRoute).length, 0, 'No prefetch before a click');
  await evaluate(`window.fixtureInitialLiveNodes = new Set(
    document.querySelectorAll('[role="status"], [role="alert"], [aria-live]')); true`);

  await clickRow(early);
  const releaseEarlyBody = await bodyRequest(early.binding);
  await bodyLoading(`${early.name}: selected sender`);
  const readingFrames = async selector => {
    const frames = [];
    // Keep the reader visible when CSS first crosses the phone breakpoint.
    // A real navigation away from the letter intentionally clears its live announcements.
    await evaluate(`document.querySelector('[data-pane-target="reader"]').click()`);
    for (const width of [1920, 390, 320]) {
      await send('Emulation.setDeviceMetricsOverride', {width, height: 900, deviceScaleFactor: 1, mobile: false});
      frames.push(await evaluate(`new Promise(resolve => {
        // CDP acknowledges the viewport before the column observer has updated the grid.
        const observer = new ResizeObserver(() => {
          if (innerWidth !== ${width}) return;
          observer.disconnect();
          requestAnimationFrame(() => {
            const box = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
            resolve([Math.round(box.left), Math.round(box.right)]);
          });
        });
        observer.observe(document.querySelector('.shell'));
      })`));
    }
    await send('Emulation.clearDeviceMetricsOverride');
    return frames;
  };
  const bodyStarting = /^(?:загруз(?:ка|жаем) (?:выбранн(?:ого|ое) )?письм[ао]|loading (?:selected )?message)/iu;
  const bodyComplete = /письмо загружено|message (?:loaded|ready)/iu;
  await verifyLive('Selected body starts', bodyStarting);
  const pendingFrames = await readingFrames('.mail-body-placeholder');
  assert(!(await snapshot(early)).readable, 'Selected text has not arrived yet');
  releaseEarlyBody();
  const earlyBefore = await loading(early);
  await noBodyPlaceholder(`${early.name}: selected sender`);
  assert(earlyBefore.statusBelow, 'History loading status is directly below the selected letter');
  await verifyLive('Selected body success', bodyComplete);
  await verifyLive('History start', /загружаем историю|загрузка истории|loading history/iu);
  assert.deepEqual(await readingFrames('#reader details[open]'), pendingFrames,
    'Held and ready letters share desktop and phone reading-column edges');
  (await history(early)).release();
  const earlyAfter = await complete(early, earlyBefore);
  assert(earlyAfter.loaded && earlyAfter.loadedBelow && !earlyAfter.mark,
    'Successful history status stays directly below the same letter, with no spinner');
  await verifyLive('History success', /история загружена|history (?:loaded|complete)/iu);

  const mailRequests = () => requests.filter(request => request.pathname.startsWith(api)).length;
  const themeState = () => evaluate(`[document.documentElement.dataset.theme, localStorage.getItem('mail.theme'),
    String(document.getElementById('settingsTheme').value === 'light')]`);
  const toggleTheme = async () => {
    assert(await evaluate(`(() => {
      document.querySelector('#mailSettingsButton').click();
      document.querySelector('[data-settings-nav="appearance"]').click();
      const button = document.querySelector('#mailSettingsDialog[open] #settingsTheme');
      button.scrollIntoView({block: 'center', behavior: 'instant'});
      const box = button.getBoundingClientRect();
      if (!button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2))) return false;
      button.value = button.value === 'light' ? 'dark' : 'light';
      button.dispatchEvent(new Event('change', {bubbles:true}));
      document.querySelector('#mailSettingsClose').click();
      return true;
    })()`), 'Theme toggle must be reachable in appearance settings');
  };
  const themePaint = () => evaluate(`getComputedStyle(document.querySelector('#reader details[open]')).backgroundColor`);
  const darkPaint = await themePaint();
  const readsBeforeTheme = mailRequests();
  assert.deepEqual(await themeState(), ['dark', null, 'false']);
  await evaluate(`window.fixtureThemeLetter = document.querySelector('#reader details[open]')`);
  await toggleTheme();
  assert.deepEqual(await themeState(), ['light', 'light', 'true']);
  assert.notEqual(await themePaint(), darkPaint, 'The open letter itself switches palette');
  await send('Emulation.setDeviceMetricsOverride', {width: 390, height: 844, deviceScaleFactor: 1, mobile: false});
  await evaluate(`document.querySelector('[data-pane-target="reader"]').click()`);
  await toggleTheme();
  assert.deepEqual(await themeState(), ['dark', 'dark', 'false']);
  assert.equal(await themePaint(), darkPaint);
  await toggleTheme();
  assert.deepEqual(await themeState(), ['light', 'light', 'true']);
  assert(await evaluate(`window.fixtureThemeLetter === document.querySelector('#reader details[open]')`));
  assert((await snapshot(early)).readable, 'The open letter is still readable after switching themes');
  const hasAccountMenu = () => evaluate(`Boolean(document.querySelector('.mast details, .mast [data-icon="more"]'))`);
  assert.equal(await hasAccountMenu(), false, 'Phone omits the account menu');
  await send('Emulation.clearDeviceMetricsOverride');
  await until('Desktop columns restored before measuring the selected message', () =>
    evaluate('innerWidth > 700 && document.querySelector("#reader").getBoundingClientRect().left > 0'));
  assert.equal(await hasAccountMenu(), false, 'Desktop omits the account menu');
  assert.equal(mailRequests(), readsBeforeTheme, 'Switching themes does not request mail');

  await clickRow(retry);
  const retryBefore = await loading(retry);
  let retryRequest = await history(retry);
  for (const [i, [status, code]] of [[503], [404], [409, 'history_epoch_changed']].entries()) {
    const beforeFailure = requests.length;
    retryRequest.release(status, code);
    const failed = await historyFailure(retry, `history ${status}${code ? ` (${code})` : ''} shows retry while keeping the message`);
    sameReading(retryBefore, failed);
    assert.equal(held.get(retry.uid).length, i + 1, 'Failed history has not retried on its own');
    await clickHistoryRetry();
    retryRequest = await history(retry, i + 2);
    sameReading(retryBefore, await loading(retry));
    assert.deepEqual(requests.slice(beforeFailure).filter(request => request.pathname.startsWith(api))
      .map(request => request.pathname), [historyRoute], 'History failure and explicit retry do not refetch body or list');
  }
  retryRequest.release();
  await complete(retry, retryBefore);

  await clickRow(sourceConflict);
  await loading(sourceConflict);
  (await history(sourceConflict)).release(409, 'source_epoch_changed');
  const invalidated = await until('source epoch conflict asks for a list refresh', async () => {
    const state = await snapshot(sourceConflict);
    return /обнови(?:ть)? список/i.test(state.readerText) && state;
  });
  assert(!invalidated.readerText.includes(sourceConflict.body) && !invalidated.readable &&
    !invalidated.status && !invalidated.retry, 'A confirmed source epoch change invalidates the selected body and history');
  assert.equal(held.get(sourceConflict.uid).length, 1);

  await clickRow(late);
  await loading(late);
  await clickRow(active);
  const activeBefore = await loading(active);
  (await history(active)).release();
  const activeComplete = await complete(active, activeBefore);
  const lateRequest = await history(late);
  lateRequest.release();
  await settle(lateRequest, 200);
  assert.deepEqual(await snapshot(active), activeComplete, 'Late history for A must not change B in any way');

  await checkWarm('A → B → A with superseded history', async () => {
    await clickRow(late, {warm: true});
    const reopened = await history(late, 2);
    const cached = await loading(late);
    assert(cached.readable, 'A is already readable while its replacement history is held');
    assert(!cached.readerText.includes(late.otherSender), 'The late response never became a complete snapshot of A');
    reopened.release();
    await complete(late, cached, {warm: true});
  });
  assert.equal(await toggleCard(late.otherSender), true);
  const releaseFirstSibling = await bodyRequest(firstSiblingBinding);
  await bodyLoading(late.otherSender);
  releaseFirstSibling();
  await until('history card is hydrated before leaving the thread', () => bodyReadable(firstSibling.body_text));
  assert(await cardDraggable(late.otherSender), 'The verified fresh neighbor had a valid action binding');

  await checkWarmHistory('Complete B is also reusable', async () => {
    await clickRow(active, {warm: true});
    assert((await snapshot(active)).readable);
  });
  await checkWarmHistory('Complete A → B → A', async () => {
    await clickRow(late, {warm: true});
    const {pending, summaries} = await historyView();
    const state = await snapshot(late);
    assert(state.readable && state.open.length === 1 && !pending && !state.status && !state.mark,
      'The selected text is immediately readable with no history loader');
    for (const sender of [late.otherSender, unopenedSibling.sender]) {
      assert(summaries.some(card => !card.open && card.text.includes(sender)),
        `The complete snapshot immediately shows a collapsed header for ${sender}`);
    }
    assert(!await cardDraggable(late.otherSender), 'Restored headers do not authorize the prior MOVE');
    assert.equal(await toggleCard(late.otherSender), true);
    await until('the reopened sibling displays the exact cached text', () =>
      openCardText(late.otherSender, firstSibling.body_text));
    await noBodyPlaceholder(late.otherSender);
    assert.equal(await toggleCard(late.otherSender), false);
  });
  assert(!bodyBindings().some(binding => [unopenedBinding, oldUnopenedBinding].includes(binding)),
    'The unread sibling is not prefetched');
  const beforeUnopened = bodyBindings().length;
  assert.equal(await toggleCard(unopenedSibling.sender), true);
  const refreshBindings = await history(late, 3);
  const whileRefreshing = await snapshot(late);
  assert(whileRefreshing.readable && whileRefreshing.readerText.includes(unopenedSibling.sender) &&
    !whileRefreshing.status && !whileRefreshing.mark, 'Refreshing a binding does not hide or reload the visible history');
  assert.equal(bodyBindings().length, beforeUnopened, 'A cached binding is not used while freshness is still unknown');
  refreshBindings.release();
  const releaseUnopened = await bodyRequest(unopenedBinding);
  assert.deepEqual(bodyBindings().slice(beforeUnopened), [unopenedBinding],
    'Only the fresh binding is used on expansion');
  assert(!await openCardText(unopenedSibling.sender, unopenedSibling.body_text), 'The unopened sibling has no cached body');
  releaseUnopened();
  await until('the exact unread sibling body is displayed', () =>
    openCardText(unopenedSibling.sender, unopenedSibling.body_text));
  assert(!await cardDraggable(late.otherSender), 'The refreshed history omitted the previous MOVE authorization');

  await send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'reduce'}]});
  assert(await evaluate(`matchMedia('(prefers-reduced-motion: reduce)').matches`));
  await clickRow(reduced);
  const reducedBefore = await loading(reduced);
  assert.equal(reducedBefore.moving, false, 'Reduced motion keeps a visible loading graphic without animation');
  const reducedStart = Date.now();
  (await history(reduced)).release();
  const reducedComplete = await complete(reduced, reducedBefore);
  assert(reducedComplete.loaded && reducedComplete.loadedBelow, 'Reduced motion still shows the success notice');
  const reducedExit = exitGeometry(await successExit(reduced));
  assert(reducedExit.before.every(frame => Math.abs(frame.cardTop - reducedExit.start) <= 1 &&
    (!frame.visible || (Math.abs(frame.labelOffset) <= 1 && !frame.moving))),
  'Reduced motion keeps the notice and lower history card still until the instant dismissal');
  assert(reducedExit.start - reducedExit.end > 10, 'Instant dismissal still frees the history notice space');
  const afterSuccessDeadline = Date.now() - reducedStart + 250;
  const reducedDismissed = await snapshot(reduced);
  sameReading(reducedBefore, reducedDismissed);
  assert(!reducedDismissed.loaded && reducedDismissed.readerText.includes(reduced.otherSender),
    'Dismissal keeps the selected letter and history cards');

  // Use independent cold views: a complete unchanged thread no longer starts a
  // new history load just to re-create the dismissal race.
  for (const [previous, next, keepError] of [[dismissSuccessA, dismissLoading, false],
    [dismissSuccessB, dismissError, true]]) {
    await clickRow(previous);
    const before = await loading(previous);
    (await history(previous)).release();
    assert((await complete(previous, before)).loaded, 'Start from a newly visible success notice');

    await clickRow(next);
    const current = await history(next);
    const pending = await loading(next);
    if (keepError) {
      current.release(503);
      sameReading(pending, await historyFailure(next, 'New history failure is visible'));
    }
    // Keep this newer state past the deadline measured from the previous success.
    await delay(afterSuccessDeadline);
    const surviving = await snapshot(next);
    sameReading(pending, surviving);
    assert(keepError ? surviving.error && surviving.retry && !surviving.mark
      : surviving.status && surviving.mark && !surviving.error,
    'An older success dismissal must not hide a newer error or loading spinner');
    if (!keepError) {
      current.release();
      await complete(next, pending);
    }
  }

  // A partial result may display useful headers in the current viewing. It
  // must not later masquerade as a verified complete history.
  await clickRow(partial);
  await loading(partial);
  const partialHeader = 'Only present in partial history';
  const partialResult = await history(partial);
  partialResult.release(200, partialHeader, {partial: true});
  await settle(partialResult, 200);
  await until('partial history shows its known card', async () =>
    (await snapshot(partial)).readerText.includes(partialHeader));
  await checkWarm('Failed history is not a reusable full snapshot', async () => {
    await clickRow(dismissError, {warm: true});
    const result = await history(dismissError, 2);
    const before = await loading(dismissError);
    assert(!before.error && !before.retry, 'Reopening starts fresh history instead of restoring the error');
    result.release();
    await complete(dismissError, before, {warm: true});
  });
  await checkWarm('Partial history is not a reusable full snapshot', async () => {
    await clickRow(partial, {warm: true});
    const result = await history(partial, 2);
    const before = await loading(partial);
    assert(!before.readerText.includes(partialHeader), 'The incomplete snapshot is not shown as current on return');
    result.release();
    await complete(partial, before, {warm: true});
  });

  await clickRow(image);
  const imageBefore = await loading(image);
  const imageBlockNotice = 'Изображения скрыты для этого письма.';
  assert.match(imageBefore.readerText, new RegExp(imageBlockNotice, 'u'));
  assert.equal(await evaluate(`localStorage.getItem(${JSON.stringify(stableImageId)})`), null,
    'No stable hide was seeded');
  (await history(image)).release();
  await complete(image, imageBefore);
  assert(await evaluate(`localStorage.getItem(${JSON.stringify(stableImageId)})`),
    'The selected live card must promote the explicit hide when history returns image_email_id');
  await checkWarmHistory('Leave the rich message for a cached plain thread', async () => {
    await clickRow(partial, {warm: true});
    assert((await snapshot(partial)).readable);
  });
  await clickRow(image);
  const reopenedImage = await until('the rich body is read again without bypassing the explicit hide', async () => {
    const state = await snapshot(image);
    return state.readable && state.readerText.includes(imageBlockNotice) && state;
  });
  assert(reopenedImage.readerText.includes(image.otherSender), 'Reopening keeps verified history when the rich body is refreshed');
  assert.equal(await evaluate(`document.querySelectorAll('#reader .mail-image-frame').length`), 0);
  await evaluate(`document.querySelector('[data-folder="favorites"]').click()`);
  await until('favorites list is ready', () => rowText('Archived copy of image fixture'));
  // A phone hides the reader while browsing the list. Its original card
  // must still exist, with the explicit image block intact.
  const retained = await evaluate(`document.querySelector('#reader details[open][data-reader-selected]')?.textContent`);
  assert(retained?.includes(image.body) && retained.includes(imageBlockNotice) && !retained.includes(archiveSender),
    'Browsing Favorites keeps the selected live letter and its image protection');
  // Drop the live alias only when leaving the live card, before rendering the archive copy.
  await evaluate(`localStorage.removeItem(${JSON.stringify(imageAlias)}); document.querySelector('#rows [data-thread]').click()`);
  const archiveState = await until('the archive copy without a live alias opens with images still hidden', async () => {
    const state = await snapshot(image);
    return state.readable && state.readerText.includes(archiveSender) && state;
  });
  assert(archiveState.readerText.includes(imageBlockNotice), 'The archive ID alone keeps the explicit hide');
  assert.equal(await evaluate(`document.querySelectorAll('#reader .mail-image-frame').length`), 0);
  assert.equal(await evaluate(`localStorage.getItem('workspace.autoLoadMailImages')`), '1',
    'Protection must come from the per-message hide, not a global reset');
  await evaluate(`document.querySelector('#serverFolderList [data-server-folder]').click()`);
  await until('back in the live INBOX', () => rowText(`${sync.name}: row subject`));

  await clickRow(failedSync);
  const beforeFailedSync = await loading(failedSync);
  const cancelledHistory = await history(failedSync);
  await until('workspace SSE connection', () => eventClients.size);
  failServerList = true;
  sendSync();
  await until('SSE aborts the old history transport', () => cancelledHistory.aborted);
  await until('SSE reread of the list is in flight', () => heldListFailure);
  heldListFailure();
  await until('the list 503 is reported', () =>
    evaluate(`document.querySelector('#catalogNote').textContent === 'Не удалось обновить список веток.'`));
  sameReading(beforeFailedSync, await historyFailure(failedSync, 'SSE and list 503 leave no orphan spinner; retry is visible'));
  assert.equal(held.get(failedSync.uid).length, 1, 'There is no automatic history replacement after the list fails');
  await clickHistoryRetry();
  const retryAfterSync = await history(failedSync, 2);
  sameReading(beforeFailedSync, await loading(failedSync));
  retryAfterSync.release();
  await complete(failedSync, beforeFailedSync);
  failServerList = false;

  await clickRow(unavailable);
  const bodyErrorResponse = await bodyRequest(unavailable.binding);
  await bodyLoading(`${unavailable.name}: selected sender`, {reducedMotion: true});
  const availableHistory = await history(unavailable);
  availableHistory.release();
  await settle(availableHistory, 200);
  bodyErrorResponse(422);
  const recoveredHistory = await until('history card is displayed even with a 422 selected body', async () => {
    const state = await snapshot(unavailable);
    return state.readerText.includes(unavailable.otherSender) && state;
  });
  assert(!recoveredHistory.readable && !recoveredHistory.status && !recoveredHistory.mark && !recoveredHistory.retry,
    'Unavailable body does not reappear, spin or offer a repeated PEEK');
  await noBodyPlaceholder(`${unavailable.name}: selected sender`);
  assert.match(recoveredHistory.readerText, /недоступно для просмотра/i);
  assert(!requests.some(request => request.pathname === bodyRoute && request.binding === siblingBinding),
    'The collapsed sibling does not PEEK until expanded');
  assert(await evaluate(`(() => {
    const summary = [...document.querySelectorAll('#reader details summary')].find(node =>
      node.textContent.includes(${JSON.stringify(unavailable.otherSender)}));
    if (!summary) return false;
    if (!summary.parentElement.open) summary.click();
    return true;
  })()`), 'Sibling card remains expandable after the selected body fails');
  const siblingBody = await bodyRequest(siblingBinding);
  await bodyLoading(unavailable.otherSender, {reducedMotion: true});
  await verifyLive('Expanded body starts', bodyStarting);
  assert(!(await evaluate(`(${inspectReader})(${JSON.stringify(availableSibling.body_text)}).readable`)),
    'Expanded sibling does not have body text while its PEEK is held');
  siblingBody(503);
  const siblingCard = `[...document.querySelectorAll('#reader details[open]')].find(node =>
    node.querySelector('summary').textContent.includes(${JSON.stringify(unavailable.otherSender)}))`;
  const siblingRetry = `(${siblingCard})?.querySelector('[data-mail-action="body-retry"]:not([hidden])')`;
  await until('the sibling failure is shown and can be retried', () => evaluate(`(() => {
    const card = ${siblingCard}, retry = ${siblingRetry};
    return Boolean(retry?.checkVisibility() && /не удалось загрузить письмо/i.test(card.innerText));
  })()`));
  await noBodyPlaceholder(unavailable.otherSender);
  assert.equal(heldBodies.get(siblingBinding).length, 1, 'The sibling failure does not retry on its own');
  await evaluate(`(${siblingRetry}).click()`);
  const retrySiblingBody = await bodyRequest(siblingBinding, 2);
  await bodyLoading(unavailable.otherSender, {reducedMotion: true});
  await verifyLive('Expanded body starts on retry', bodyStarting);
  retrySiblingBody();
  await until('the sibling body remains readable on demand', () =>
    evaluate(`(${inspectReader})(${JSON.stringify(availableSibling.body_text)}).readable`));
  await noBodyPlaceholder(unavailable.otherSender);
  await verifyLive('Expanded body success', bodyComplete);
  const bodyReads = requests.filter(request => request.pathname === bodyRoute);
  assert.equal(bodyReads.filter(request => request.binding === unavailable.binding).length, 1, 'No repeat of the 422 PEEK');
  assert.equal(bodyReads.filter(request => request.binding === siblingBinding).length, 2,
    'Exactly one sibling read per explicit expansion or retry');
  assert.equal(await toggleCard(unavailable.otherSender), false, 'The hydrated sibling can be collapsed');
  await checkWarm('Reopened history card', async () => {
    assert.equal(await toggleCard(unavailable.otherSender), true);
    await until('the reopened sibling is readable', () => bodyReadable(availableSibling.body_text));
    await noBodyPlaceholder(unavailable.otherSender);
  });

  await clickRow(sync);
  const syncBefore = await loading(sync);
  const stale = await history(sync);
  await until('workspace SSE connection', () => eventClients.size);
  // Catch transient removal of readable text, not just the final post-SSE DOM.
  await evaluate(`(() => {
    const check = () => (${inspectReader})(${JSON.stringify(sync.body)}).readable;
    window.fixtureReaderDrops = [];
    window.fixtureReaderObserver = new MutationObserver(() => {
      if (!check()) window.fixtureReaderDrops.push(document.querySelector('#reader').innerText);
    });
    window.fixtureReaderObserver.observe(document.querySelector('#reader'),
      {subtree: true, childList: true, attributes: true, characterData: true});
  })()`);
  hasUnrelated = true;
  catalogContext = 'f';
  listRevision = 1;
  sendSync();
  await until('post-SSE refresh requested a catalog but has not received it', () => heldSseCatalog);
  const staleMarker = 'Pre-SSE history must not be applied';
  stale.release(200, staleMarker);
  await settle(stale, 200);
  const waiting = await snapshot(sync);
  sameReading(syncBefore, waiting);
  assert(!waiting.readerText.includes(staleMarker), 'Pre-SSE history cannot apply while the catalog refresh is pending');
  heldSseCatalog();
  await until('post-SSE folder catalog rendered with the unrelated folder', () =>
    evaluate(`document.querySelector('#serverFolderList').innerText.includes(${JSON.stringify(unrelatedFolder)})`));
  sameReading(syncBefore, await snapshot(sync));
  await until('authoritative post-SSE row rendered', () => rowText(`${sync.name}: row subject (1)`));
  const fresh = await history(sync, 2);
  const refreshing = await snapshot(sync);
  sameReading(syncBefore, refreshing);
  assert(refreshing.status && !refreshing.readerText.includes(staleMarker), 'Only replacement history may update this card');
  fresh.release();
  await complete(sync, syncBefore);
  assert.deepEqual(await evaluate(`window.fixtureReaderObserver.disconnect(); window.fixtureReaderDrops`), [],
    'An unrelated catalog change must not hide readable mail, even transiently');

  // Reconciliation can fail after history has already appended cards. Test
  // with those cards present, rather than making the overlap check vacuous.
  const historyFonts = () => evaluate(`['[data-history-label]', '[data-action="history-retry"]']
    .map(selector => parseFloat(getComputedStyle(document.querySelector(selector)).fontSize))`);
  const normalFonts = await historyFonts();
  await send('Emulation.setDeviceMetricsOverride', {width: 320, height: 900, deviceScaleFactor: 1, mobile: false});
  // Model text resizing at the same CSS viewport, not browser page zoom or an OS accessibility setting.
  await evaluate(`document.documentElement.style.fontSize = '200%';
    document.querySelector('[data-pane-target="reader"]').click()`);
  sendSync();
  const narrowHistory = await history(sync, 3);
  narrowHistory.release(503);
  await settle(narrowHistory, 503);
  await until('narrow reader renders the history error with retry', () => evaluate(`(() => {
    const progress = document.querySelector('[data-history-progress]');
    return /не удалось загрузить историю/i.test(progress?.querySelector('[data-history-label]')?.textContent) &&
      progress.querySelector('[data-action="history-retry"]').getAttribute('aria-disabled') === 'false';
  })()`));
  const narrow = await evaluate(`(${inspectNarrowHistoryError})()`);
  assert.equal(narrow.width, 320, 'The CSS viewport is 320 px wide');
  assert.deepEqual([narrow.font, narrow.retryFont], normalFonts.map(size => size * 2),
    'Text and retry button use 200% of their original font sizes');
  assert(narrow.cards >= 2, 'Check the history error between the selected letter and an existing history card');
  if (!narrow.noOverflow || !narrow.noOverlap || !narrow.reachable) {
    reviewFailures.push(`Narrow 320 px / 200% history error clips or overlaps content: ${JSON.stringify(narrow)}`);
  }
  await evaluate(`document.documentElement.style.removeProperty('font-size')`);
  await send('Emulation.clearDeviceMetricsOverride');

  // Keep folder path/epoch and row UIDs identical so account identity is essential.
  account = 'b';
  catalogContext = '0';
  listRevision = 2;
  sendSync();
  await until('account B list is requested but its response is still held', () => heldAccountList);
  const changedAccount = await snapshot(sync);
  assert(!changedAccount.readable && !changedAccount.readerText.includes(sync.body) &&
    !changedAccount.readerText.includes(sync.otherSender), 'Account change clears the old body and history');
  heldAccountList();
  await until('same physical-looking row is now from a different account', () => rowText(`${sync.name}: row subject (2)`));
  assert(!(await snapshot(sync)).readerText.includes(sync.body), 'The refreshed list must not revive the old body');

  const newAccount = variant(sync);
  const openFresh = async (thread, oldBody, attempt = 1, oldHeader = thread.otherSender) => {
    await clickRow(thread);
    const release = await bodyRequest(thread.binding, attempt);
    await bodyLoading(`${thread.name}: selected sender`, {reducedMotion: true});
    const pending = await snapshot(thread);
    assert(!pending.readerText.includes(oldBody) && !pending.readerText.includes(oldHeader),
      'Held fresh requests must not expose a cached body or history from a previous identity/view');
    release();
    const rendered = await until('fresh body is the only readable copy', async () => {
      const state = await snapshot(thread);
      return state.readable && state;
    });
    if (oldBody !== thread.body) assert(!rendered.readerText.includes(oldBody));
  };
  const accountHistoryBefore = held.get(sync.uid).length;
  await openFresh(newAccount, sync.body);
  const accountHistory = await history(sync, accountHistoryBefore + 1);
  const oldEpochHeader = 'Account B header before epoch change';
  accountHistory.release(200, oldEpochHeader);
  await settle(accountHistory, 200);
  await until('account B has a complete verified history before epoch change', async () =>
    (await snapshot(newAccount)).readerText.includes(oldEpochHeader));

  // Same account, path and UID group, but the server has reused the UIDs in a new epoch.
  sourceEpoch++;
  listRevision = 3;
  sendSync();
  await until('same account/UID row is now in a different epoch', () => rowText(`${sync.name}: row subject (3)`));
  const changedEpoch = await snapshot(newAccount);
  assert(!changedEpoch.readerText.includes(newAccount.body) && !changedEpoch.readerText.includes(oldEpochHeader),
    'Epoch change clears the old body and verified history');
  const newEpoch = variant(sync);
  await openFresh(newEpoch, newAccount.body, 1, oldEpochHeader);

  // No identity change and no HTTP response cache: only the page reload distinguishes this from a warm hit.
  const beforeReload = bodyBindings();
  const loadsBeforeReload = documentLoads;
  await send('Page.reload');
  await until('reloaded document has rendered the same list', () => documentLoads > loadsBeforeReload && evaluate(`
    document.querySelectorAll('#rows [data-thread]').length === ${threads.length}`));
  assert.deepEqual(bodyBindings(), beforeReload, 'Reload does not prefetch a body');
  assert.deepEqual(await themeState(), ['light', 'light', 'true'], 'Chosen theme survives a reload');
  await toggleTheme();
  assert.deepEqual(await themeState(), ['dark', 'dark', 'false']);
  const historyBeforeReloadedClick = held.get(sync.uid).length;
  await openFresh(newEpoch, newEpoch.body, 2);
  await send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'no-preference'}]});
  const normalBefore = await loading(newEpoch);
  (await history(sync, historyBeforeReloadedClick + 1)).release();
  assert((await complete(newEpoch, normalBefore)).loaded, 'Success is visible before its normal-motion exit');
  const {before: exitFrames, start, end} = exitGeometry(await successExit(newEpoch));
  assert(exitFrames.some(frame => frame.visible && frame.labelOffset < -1),
    'With normal motion the success notice moves upward before disappearing');
  const positions = [...new Set(exitFrames.map(frame => Math.round(frame.cardTop)))];
  const intermediate = positions.filter(top => top < start - 2 && top > end + 2);
  const finalJump = Math.abs(exitFrames.at(-1).cardTop - end);
  assert(start - end > 10 && intermediate.length >= 3 && finalJump <= Math.max(4, (start - end) * 0.2),
    `The lower history card must rise smoothly, not jump at removal (CSS px: ${positions.join(' → ')} → ` +
    `${end.toFixed(1)}; ${intermediate.length} intermediate positions; final jump ${finalJump.toFixed(1)})`);
  sameReading(normalBefore, await snapshot(newEpoch));

  assert.deepEqual(bodyBindings(),
    [early, retry, sourceConflict, late, active, {binding: firstSiblingBinding}, {binding: unopenedBinding}, reduced,
      dismissSuccessA, dismissLoading, dismissSuccessB, dismissError, partial,
      image, image, failedSync, unavailable,
      {binding: siblingBinding}, {binding: siblingBinding}, sync, newAccount, newEpoch, newEpoch]
      .map(thread => thread.binding),
    'Warm bodies skip GETs; cold selections and explicit body retry fetch only their bound bodies');
  await exerciseReaderCache({
    evaluate, until, clickRow, bodyBindings, rowText, expectWarmHistory: checkWarmHistory, expectWarmBody: checkWarm, historyView,
    historyCount: thread => requests.filter(({pathname, search}) =>
      pathname === historyRoute && new URLSearchParams(search).get('uids') === thread.uids.join(',')).length,
    holdExpiredReads: thread => {
      holdCacheBody = holdCacheHistory = true;
      heldCacheHistory = undefined;
      const bodyAttempt = (heldBodies.get(thread.binding)?.length ?? 0) + 1;
      return () => Promise.all([
        bodyRequest(thread.binding, bodyAttempt),
        until('fresh history is held after the cached result expired', () => heldCacheHistory),
      ]);
    },
    staleBody: thread => bodyRequest(thread.binding),
    reset: async mode => {
      cacheMode = mode;
      account = 'a';
      sourceEpoch = epoch;
      listRevision = 0;
      heldCacheCatalog = undefined;
      const loads = documentLoads;
      const rows = cacheThreads.length - Number(mode === 'pagination');
      await send('Page.reload');
      await until(`fresh cache fixture page with ${rows} rows`, () => documentLoads > loads && evaluate(`
        document.querySelectorAll('#rows [data-thread]').length === ${rows}`));
    },
    waitForSyncCatalog: async () => {
      await until('workspace SSE connection for cache fixture', () => eventClients.size);
      holdCacheCatalog = true;
      sendSync();
      return until('SSE was processed but its catalog response is held', () => heldCacheCatalog);
    },
  });
  assert(requests.filter(request => request.pathname === historyRoute)
    .every(request => new URLSearchParams(request.search).get('layout') === 'history'), 'Progressive reads request history only');
  assert(!requests.some(request => request.pathname === '/static/mail-image.html'),
    'Even a blocked viewer navigation would signal an unwanted attempt to load images');
  await send('Fetch.enable', {patterns: [{urlPattern: warmImagePattern, requestStage: 'Request'}]});
  await exerciseWarmActions({
    evaluate, until, clickRow, expectWarmHistory: checkWarmHistory, openCardText, fixture: warmActions,
    requests, historyRoute, bodyRoute, imageRequests,
    reset: async optedIn => {
      cacheMode = 'warm-actions';
      warmActions.reset();
      const loads = documentLoads;
      await evaluate(`localStorage.setItem('workspace.autoLoadMailImages', ${JSON.stringify(optedIn ? '1' : '0')})`);
      await send('Page.reload');
      await until('warm actions fixture loaded', () => documentLoads > loads && rowText(`${warmThreads[0].name}: row subject`));
    },
  });

  // Isolate each SSE reconciliation (the app deliberately schedules another
  // read after a burst) in its own document without dropping old security cases.
  for (const thread of [chronology, shortChronology, singleton]) {
    cacheMode = undefined;
    const loads = documentLoads;
    await send('Page.reload');
    await until(`${thread.name}: new document and live row`, () =>
      documentLoads > loads && rowText(`${thread.name}: row subject`));
    await clickRow(thread);
    const cold = await history(thread);
    const selectedSender = `${thread.name}: selected sender`;
    const cardNames = () => evaluate(`[...document.querySelectorAll('#reader details[data-mail-index]')].map(card => [
      ${JSON.stringify([`${thread.name}: source sibling sender`, selectedSender, thread.otherSender])}
        .find(sender => card.querySelector(':scope > summary').textContent.includes(sender)),
      card.open,
    ])`);
    const selectedOnly = [[selectedSender, true]];
    const ordered = thread === singleton ? selectedOnly :
      [[`${thread.name}: source sibling sender`, false], ...selectedOnly, [thread.otherSender, false]];
    const readPosition = scroll => evaluate(`(() => {
      const reader = document.querySelector('#reader');
      const body = [...reader.querySelectorAll('details[data-mail-index][open] > .letter > .letter-body')]
        .find(node => node.textContent.includes('Scrollable selected text.'));
      if (!body) return null;
      const range = document.createRange();
      const text = body.firstChild;
      const offset = text.textContent.indexOf('Scrollable selected text.', 600);
      if (offset < 0) return null;
      range.setStart(text, offset);
      range.setEnd(text, offset + 10);
      if (${scroll}) reader.scrollTop += range.getBoundingClientRect().top - reader.getBoundingClientRect().top - 120;
      const {x, y, width, height} = range.getBoundingClientRect();
      return {x, y, scroll: reader.scrollTop, readable:
        body.contains(document.elementFromPoint(x + width / 2, y + height / 2))};
    })()`);
    let before;
    if (thread === chronology) {
      before = await until('selected body is readable at a scrolled position before history', async () => {
        const position = await readPosition(true);
        return position?.readable && position.scroll > 0 && position;
      });
    } else {
      await loading(thread);
    }
    assert.deepEqual(await cardNames(), selectedOnly, `${thread.name}: cold history does not block the selected card`);
    cold.release();
    await settle(cold, 200);
    assert.deepEqual(await cardNames(), ordered, `${thread.name}: newest first, only the selected card open`);
    if (before) {
      const after = await readPosition(false);
      assert(after?.readable && Math.abs(after.x - before.x) <= 1 && Math.abs(after.y - before.y) <= 1,
        `Inserting newer cards must preserve viewport reading position: ${JSON.stringify({before, after})}`);
    } else {
      assert((await snapshot(thread)).readable, `${thread.name}: the exact selected body stays visible`);
    }
    if (thread === shortChronology) {
      assert(await evaluate(`(() => {
        const reader = document.querySelector('#reader');
        const bounds = reader.getBoundingClientRect();
        return [...reader.querySelectorAll('details[data-mail-index]')].every(card => {
          const box = card.getBoundingClientRect();
          return box.height > 0 && box.top >= bounds.top - 1 && box.bottom <= bounds.bottom + 1;
        });
      })()`), 'Every card in the short conversation is visible without requiring a scroll offset');
      const readerRequests = () => requests.filter(row => row.pathname === historyRoute || row.pathname === bodyRoute).length;
      const beforeSort = readerRequests();
      await evaluate("window.fixtureOpenCard = document.querySelector('#reader details[open]')");
      for (const [value, expected] of [['oldest', [...ordered].reverse()], ['newest', ordered]]) {
        await evaluate(`(() => {
          const select = document.querySelector('#reader .reader-order');
          select.value = ${JSON.stringify(value)};
          select.dispatchEvent(new Event('change', {bubbles:true}));
        })()`);
        assert.deepEqual(await cardNames(), expected, 'Live history respects both orders');
        assert(await evaluate("window.fixtureOpenCard === document.querySelector('#reader details[open]')"),
          'Both orders retain the selected card and hydrated live body');
      }
      assert.equal(readerRequests(), beforeSort, 'Changing order makes no history or body request');
      continue;
    }
    // Let the first visible success notice finish; the following check monitors
    // even a transient reappearance of the loading state while the wire is held.
    await until(`${thread.name}: initial history notice has finished`, async () => {
      const state = await snapshot(thread);
      return !state.status && !state.loaded && !state.retry;
    });
    const beforeQuietReads = bodyBindings().length;
    await watchHistoryLoader();
    try {
      await until(`${thread.name}: SSE stream connected`, () => eventClients.size);
      sendSync();
      const quiet = await history(thread, 2);
      assert.deepEqual(await cardNames(), ordered, `${thread.name}: quiet revalidation keeps cards while held`);
      quiet.release();
      await settle(quiet, 200);
      assert.deepEqual(await cardNames(), ordered, `${thread.name}: unchanged response keeps card order and open state`);
      assert.equal(bodyBindings().length, beforeQuietReads, 'Quiet history does not reread message bodies');
      assert(!await evaluate('window.fixtureStopWarmHistory()'), `${thread.name}: quiet history never shows another loader`);
    } finally {
      await evaluate('window.fixtureStopWarmHistory()');
    }
  }

  const offlineLoads = documentLoads;
  await send('Page.reload');
  await until('offline SSE fixture loaded', () =>
    documentLoads > offlineLoads && rowText(`${offlineNeighbor.name}: row subject`));
  await clickRow(offlineNeighbor);
  const beforeOffline = await loading(offlineNeighbor);
  (await history(offlineNeighbor)).release();
  await complete(offlineNeighbor, beforeOffline);
  await until('unread neighbor has a verified action before disconnect', () => cardDraggable(offlineNeighbor.otherSender));
  assert(!bodyBindings().includes(offlineOldBinding));
  await until('real SSE stream is connected before disconnect', () => eventClients.size);
  eventsOffline = true;
  for (const client of eventClients) client.end();
  await until('EventSource disconnect revokes the old neighbor action', async () => !await cardDraggable(offlineNeighbor.otherSender));

  const offlineRequests = requests.length;
  const readerTraffic = () => requests.slice(offlineRequests).filter(row =>
    row.pathname === historyRoute || row.pathname === bodyRoute);
  assert.equal(await toggleCard(offlineNeighbor.otherSender), true);
  const offlineRetry = `[...document.querySelectorAll('#reader details[open]')].find(card =>
    card.querySelector('summary').textContent.includes(${JSON.stringify(offlineNeighbor.otherSender)}))?.querySelector(
      '[data-mail-action="body-retry"]:not([hidden]):not(:disabled)')`;
  await until('opening the stale unread card offers explicit retry', () =>
    evaluate(`Boolean((${offlineRetry})?.checkVisibility())`));
  assert.deepEqual(readerTraffic(), [], 'No fresh or stale body request before explicit retry while SSE is offline');
  await evaluate(`(${offlineRetry}).click()`);
  const offlineHistory = await history(offlineNeighbor, 2);
  assert.deepEqual(readerTraffic().map(row => row.pathname), [historyRoute],
    'Explicit retry starts a fresh HTTP history read before any body read');
  offlineHistory.release();
  const releaseOfflineBody = await bodyRequest(offlineNewBinding);
  assert.deepEqual(readerTraffic().map(({method, pathname, binding}) => [method, pathname, binding]),
    [['GET', historyRoute, undefined], ['GET', bodyRoute, offlineNewBinding]],
    'Only the fresh history binding is used for the HTTP body request');
  releaseOfflineBody();
  await until('exact previously unread neighbor body is displayed without SSE', () =>
    openCardText(offlineNeighbor.otherSender, offlineNeighborBody.body_text));
  assert((await snapshot(offlineNeighbor)).open.some(sender => sender.includes(`${offlineNeighbor.name}: selected sender`)),
    'Recovering the neighbor does not close the selected message');
  assert.equal(eventClients.size, 0, 'SSE never reconnected during explicit history and body retry');
  await noBodyPlaceholder(offlineNeighbor.otherSender);

  assert(requests.every(request => request.method === 'GET'), 'The smoke must never send a mail write');
  assert.deepEqual(imageInterceptionErrors, []);
  assert.deepEqual(outsideFixture, imageRequests, 'All external requests were fulfilled by the image fixture');
  assert.deepEqual(runtimeErrors, []);
  assert.deepEqual(reviewFailures, []);
  console.log('Workspace progressive history Chromium smoke passed');
} finally {
  ws?.close();
  server.close();
  server.closeAllConnections();
  if (browser?.pid && browser.exitCode === null && browser.signalCode === null) {
    const exited = once(browser, 'exit');
    browser.kill();
    await Promise.race([exited, delay(3000)]);
  }
  await rm(profile, {recursive: true, force: true, maxRetries: 10, retryDelay: 100});
}
