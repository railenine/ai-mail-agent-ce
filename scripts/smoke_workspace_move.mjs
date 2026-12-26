// node scripts/smoke_workspace_move.mjs [chromium-path]  (Node 22+)
// Serves only workspace assets and a synthetic API; no application or IMAP process.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {mkdir, mkdtemp, readdir, readFile, rm} from 'node:fs/promises';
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
// Keep a consented frame pending without making an external image request.
assets.set('/static/mail-image.html', {type: 'text/html', body: '<!doctype html><title>Pending synthetic image</title>'});

const inbox = 'INBOX', destination = 'Filed', reviewed = 'Reviewed', sent = 'Sent', trash = 'Trash';
const accountKey = 'ab'.repeat(32);
const previewRoute = '/api/workspace/folders/move/preview';
const confirmRoute = '/api/workspace/folders/move/confirm';
const attachmentRoute = '/api/workspace/folders/attachments';
const fixtures = [
  ['receive-a', inbox, 11, 'Move this receipt', 'eligible'],
  ['receive-b', inbox, 12, 'Keep this receipt', 'eligible'],
  ['receive-c', reviewed, 12, 'Move filed receipt', 'eligible'], // Reused UID in a different folder/epoch.
  ['sent-a', sent, 31, 'Move sent reply', 'sent_opt_in'],
  ['sent-b', sent, 32, 'Keep sent reply', 'sent_opt_in'],
  ['filed-a', destination, 81, 'Already filed receipt', 'already_at_destination'],
  ['trash-a', trash, 91, 'Protected receipt', 'protected'],
];
const wireId = key => key.padEnd(32, '_');
const rows = fixtures.map(([key, folder, , subject, state]) => ({
  row_id: wireId(key), folder, subject, state, sender: 'Fixture sender', date: '2026-01-02T08:00:00Z',
}));
const selectedRows = ['receive-a', 'receive-c', 'sent-a'];
const journal = [];
let moved = new Set(), failRead, staleResponse, complete, uncertain, previewNumber = 0;
let cardPreviewCase, holdCardPreview;
let moveEnabled = true;
let archiveReady = false;
let archiveSyncedAt = '2026-01-02T18:35:00Z';
let archiveRevision = 'unchanged-archive';
let confirmationCase;
let holdConfirmation, holdMoveReads;
let moveOwnershipCase, holdSidebarUnread;
let detailTitle, attachmentBinding, manifestBinding, manifestFailure, holdManifest;
let refreshCase, holdAttachmentRefresh;
let fixtureClockOffset = 0;
let fastBrowserClock = false;
let canceledAttachmentRefreshes = 0;
let inboxCount, reviewedEmpty, holdReviewedList;
let reviewedOrder, reviewedRevision, moveReadOrder;
let countScenario, holdFullCount, canceledFullCounts = 0;
const openingTitle = 'Original subject from Reviewed';
const titleFromList = 'Fwd: Keep this receipt';
const originalVersion = 'a'.repeat(64);
const sectionVersion = 'b'.repeat(64);
const directContext = 'c'.repeat(64), manifestContext = 'd'.repeat(64);
const contextForManifest = binding => binding === 'empty-manifest' ? 'e'.repeat(64)
  : binding === 'old-manifest' ? 'f'.repeat(64) : manifestContext;
const serverTime = () => Math.floor(Date.now() / 1000) + fixtureClockOffset;
const freshMetadata = () => {
  const now = serverTime();
  return {attachment_server_time: now, attachment_expires_at: now + 300};
};
const nativeBytes = Buffer.from([0x44, 0x4f, 0x43, 0, 0xff]);
const literalFilename = 'literal<svg onload="window.fixtureAttachmentInjection=true">.txt';
const events = new Set();
const epoch = path => ({[inbox]: 310, [reviewed]: 421, [sent]: 532, [destination]: 971, [trash]: 643})[path];
const anchor = (folder, uid) => ({folder, uid_validity: epoch(folder), uid, account_key: accountKey});
const movedUid = id => 100 + fixtures.findIndex(([key]) => key === id);
function folderPage(path, live) {
  const fresh = live && moved.size > 0;
  const uids = path === reviewed && reviewedEmpty ? [] :
    fixtures.filter(([id, folder]) => folder === path && !(fresh && moved.has(id))).map(row => row[2]);
  if (path === destination && fresh) uids.push(...[...moved].map(movedUid));
  const subject = path === destination ? (fresh ? 'Moved fixture' : 'Previously filed fixture')
    : path === inbox ? (fresh && (moved.has('receive-a') || moved.has('receive-b'))
      ? 'Remaining fixture' : detailTitle ? titleFromList : 'Original fixture thread') : `${path} fixture`;
  return {
    account_key: live ? accountKey : null,
    uid_validity: epoch(path), archived: !live, total: uids.length,
    scanned: uids.length, has_more: false, threads: uids.length ? [{
      uids: archiveReady && !live && path === inbox ? [12] : uids,
      ...(archiveReady && !live ? {
        archive_revision: archiveRevision,
        archive_ids: fixtures.flatMap((row, i) => row[1] === path ? [i + 1] : []),
      } : {}),
      subject, search_text: subject, sender: 'Fixture sender', unread: false,
      received_at: '2026-01-02T08:00:00Z', message_count: uids.length,
      ...(path === inbox ? inboxCount : path === reviewed ? {message_count: null} : {}),
    }] : [],
  };
}

function folderDetail(path, requestedUids, live) {
  const inFolder = ([id, from, uid]) => {
    const didMove = live && moved.has(id);
    return (didMove ? destination : from) === path && requestedUids.includes(didMove ? movedUid(id) : uid);
  };
  // An INBOX conversation includes real cards from other folders, independently
  // of which UID is the anchor of its thread row.
  return {partial: false, ...(detailTitle && path === inbox ? {thread_subject: detailTitle} : {}),
    messages: fixtures.filter(row => path === inbox || inFolder(row)).map(
    ([id, originalFolder, originalUid, subject, state]) => {
      const didMove = live && moved.has(id), folder = didMove ? destination : originalFolder;
      const uid = didMove ? movedUid(id) : originalUid;
      const activeLocation = anchor(folder, uid);
      const {account_key: _, ...mailLocation} = activeLocation;
      const part = (display_index, filename, extra = {}) => ({
        display_index, filename, binding: `${attachmentBinding}-${display_index}`,
        part_id: display_index, original_sha256: originalVersion, ...extra,
      });
      return {
        uid, folder, sender: subject, body_text: `Body for ${id}`, attachments: [],
        ...(live && {unread: unreadLive.has(id), read_binding: 'read-' + id}),
        ...(detailTitle ? {subject: id === 'receive-a' ? `Re: ${openingTitle}` :
          id === 'receive-b' ? titleFromList : subject} : {}),
        ...(attachmentBinding && id === 'receive-a' ? {
          attachment_location: mailLocation, attachment_context: directContext, ...freshMetadata(),
          attachments: ['same.pdf', 'same.pdf', 'letter.docx', 'sheet.xlsx', 'wrong.pdf', 'bad-binding.pdf',
             'bad-hash.pdf', 'bad-part.pdf', 'unavailable.pdf', 'ambiguous.pdf', 'too-long.pdf', literalFilename,
             'section.docx', 'bad-section.docx'],
          live_attachments: [
            part(0, 'same.pdf'), part(1, 'same.pdf'), part(2, 'letter.docx'), part(3, 'sheet.xlsx'),
            part(4, 'wrong-name.pdf'), part(5, 'bad-binding.pdf', {binding: 'not.base64url'}),
            part(6, 'bad-hash.pdf', {original_sha256: `${originalVersion}\n`}), part(7, 'bad-part.pdf', {part_id: -1}),
             part(9, 'ambiguous.pdf'), part(9, 'ambiguous.pdf', {binding: 'ambiguous-binding'}),
             part(10, 'too-long.pdf', {binding: 'b'.repeat(6145)}), part(11, literalFilename),
             part(12, 'section.docx', {original_sha256: null, section_version: sectionVersion}),
             part(13, 'bad-section.docx', {original_sha256: null, section_version: sectionVersion.toUpperCase()}),
          ],
          // The image alias below is not authority to expose an archive attachment.
          attachment_downloads: [{part_id: 8, filename: 'unavailable.pdf', original_sha256: originalVersion}],
        } : attachmentBinding && id === 'receive-b' ? {
           archive_id: 45, attachments: ['report.PDF', 'report.txt', 'archive-section.txt'],
           attachment_downloads: [
             ...['report.PDF', 'report.txt'].map((filename, part_id) => ({
               filename, part_id, original_sha256: originalVersion,
             })),
             {filename: 'archive-section.txt', part_id: 2, section_version: sectionVersion},
           ],
        } : manifestBinding && id === 'receive-c' ? {
          truncated: true, manifest_binding: manifestBinding,
          attachment_location: mailLocation,
          attachment_context: contextForManifest(manifestBinding),
          ...freshMetadata(),
        } : {}),
        // Image aliases are intentionally wrong for MOVE and include the thread's other exact locations.
        mailbox_locations: [{folder: inbox, uid_validity: 309, uid: 12}, mailLocation],
        image_email_id: 123,
        ...(live && state !== 'protected' ? {move_anchor: id === 'receive-b'
          ? {...activeLocation, uid_validity: epoch(inbox) - 1} : activeLocation} : {}),
        ...(id === 'receive-a' ? {formatted: {html: '<p>Fixture body</p>',
          html_with_media: '<img src="https://image.invalid/never-loaded">'}} : {}),
      };
    })};
}

const previewRows = new Map();
const archiveActionRequests = [];
const unreadArchive = new Set([1, 2]);
const unreadLive = new Set(['receive-c']);
let waitForArchiveSync = true, failLiveRead = true;
const readWrites = [];
const busyReadAttempts = [];
const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  res.setHeader('Cache-Control', 'no-store');
  const asset = assets.get(pathname);
  if (asset) {
    res.setHeader('Content-Type', `${asset.type}; charset=utf-8`);
    if (fastBrowserClock && pathname === '/static/mail-workspace.js') {
      // Set the clock before the app observes its first response on every reload.
      res.write('(() => { const now = Date.now; Date.now = () => now() + 1200000; })();\n');
    }
    return res.end(asset.body);
  }
  const path = searchParams.get('path');
  const live = searchParams.get('live_only') === 'true';
  const entry = {method: req.method, pathname, path, live};
  if (req.method === 'POST' && pathname === '/api/workspace/message-read') {
    let body = '';
    for await (const chunk of req) body += chunk;
    const selection = JSON.parse(body);
    if (selection.archive_id === 2 && !readWrites.length && busyReadAttempts.length < 2) {
      busyReadAttempts.push({selection, at: Date.now()});
      res.writeHead(503, {'Content-Type': 'application/json', 'Retry-After': '2'});
      return res.end(JSON.stringify({detail: {code: 'read_sync_busy'}}));
    }
    readWrites.push(selection);
    unreadArchive.delete(selection.archive_id);
    if (selection.read_binding && failLiveRead) {
      failLiveRead = false;
      res.writeHead(503, {'Content-Type': 'application/json'});
      return res.end(JSON.stringify({detail: 'Temporary read error'}));
    }
    if (selection.read_binding) unreadLive.delete(selection.read_binding.slice(5));
    const pending = selection.archive_id === 2 && waitForArchiveSync;
    if (pending) waitForArchiveSync = false;
    res.writeHead(200, {'Content-Type': 'application/json'});
    return res.end(JSON.stringify({is_read: true, imap: pending ? 'pending' : 'synced'}));
  }
  if (req.method === 'POST' && pathname === '/api/workspace/message-trash/preview') {
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const items = JSON.parse(raw).messages.map(({archive_id}) => ({token: 'letter-' + archive_id, archive: true, imap: true}));
    res.writeHead(200, {'Content-Type': 'application/json'});
    return res.end(JSON.stringify({items, archive_count: items.length, imap_count: items.length}));
  }
  if (req.method === 'POST' && (pathname === '/api/workspace/message-trash/apply' || /^\/api\/workspace\/archive\/\d+\/move$/.test(pathname))) {
    let body = '';
    for await (const chunk of req) body += chunk;
    archiveActionRequests.push({pathname, body: JSON.parse(body)});
    res.writeHead(409, {'Content-Type': 'application/json'});
    return res.end(JSON.stringify({detail: {code: 'outcome_unknown'}}));
  }
  if (searchParams.get('archive_first') === 'true') entry.archiveFirst = true;
  journal.push(entry);
  let data;
  if (pathname === `${attachmentRoute}/refresh`) {
    entry.uid = searchParams.get('uid');
    entry.validity = searchParams.get('uid_validity');
    const variant = refreshCase;
    if (holdAttachmentRefresh) {
      res.on('close', () => { if (!res.writableEnded) canceledAttachmentRefreshes++; });
      await holdAttachmentRefresh;
    }
    const isDirect = path === inbox && entry.uid === '11' && entry.validity === '310';
    const isManifest = path === reviewed && entry.uid === '12' && entry.validity === '421';
    if (req.method !== 'GET' || !(isDirect || isManifest) || [...searchParams].length !== 3) {
      res.statusCode = 404;
      data = {};
    } else {
      const attachment_location = {folder: path, uid_validity: Number(entry.validity), uid: Number(entry.uid)};
      data = isDirect ? {
        attachment_location, attachment_context: variant === 'context' ? 'e'.repeat(64) : directContext,
        ...freshMetadata(), manifest_binding: null,
        attachments: ['same.pdf', 'same.pdf'],
        // Matching filename and display index alone are not enough.
        live_attachments: [{
          display_index: 0, filename: 'same.pdf', binding: 'renewed-pdf',
          part_id: variant === 'ordinal' ? 1 : 0,
          original_sha256: variant === 'version' ? 'f'.repeat(64) : originalVersion,
        }],
      } : {
        attachment_location, attachment_context: manifestContext, ...freshMetadata(),
        manifest_binding: 'renewed-manifest', live_attachments: [],
      };
    }
  } else if (pathname.startsWith(`${attachmentRoute}/manifest/`)) {
    const binding = pathname.split('/').at(-1);
    if (manifestFailure) {
      res.statusCode = 503;
      data = {detail: 'Synthetic manifest failure'};
    } else {
      if (holdManifest) await holdManifest;
      const mixed = ['refreshed-manifest', 'renewed-manifest'].includes(binding);
      const filename = mixed ? 'refreshed-manifest.docx' : `${binding}.docx`;
      data = mixed ? {
        attachments: [filename, filename, 'empty.txt', 'unsupported.docx'],
        live_attachments: [{
          filename, display_index: 0, part_id: 0, binding: `${binding}-part`,
          section_version: binding === 'renewed-manifest' && refreshCase === 'section-version' ? originalVersion : sectionVersion,
        }],
        unavailable_attachments: [
          {display_index: 3, reason: 'unsupported-encoding'},
          {display_index: 1, reason: 'too-large'},
          {display_index: 2, reason: 'empty'},
        ],
      } : binding === 'empty-manifest' ? {attachments: [], live_attachments: []} : {
        attachments: [filename],
        live_attachments: [{
          filename, display_index: 0, part_id: 0, binding: `${binding}-part`, original_sha256: originalVersion,
        }],
      };
      data.attachment_context = contextForManifest(binding);
      data.attachment_location = {folder: reviewed, uid_validity: epoch(reviewed), uid: 12};
      Object.assign(data, freshMetadata());
      if (binding === 'empty-manifest') data.attachment_expires_at = null;
    }
  } else if (pathname.startsWith(`${attachmentRoute}/`)) {
    const manifestPart = /\/(?:refreshed|renewed)-manifest-part$/.test(pathname);
    const section = manifestPart || pathname.endsWith('-12');
    const filename = manifestPart ? 'refreshed-manifest.docx' : section ? 'section.docx' : 'same.pdf';
    res.writeHead(200, {'Content-Type': section ? 'application/octet-stream' : 'application/pdf',
      'Content-Disposition': `attachment; filename="${filename}"`});
    return res.end(manifestPart || pathname.endsWith('-0') || pathname.endsWith('/renewed-pdf')
      ? nativeBytes : pathname.split('/').at(-1));
  } else if (pathname === '/api/workspace/events') {
    res.writeHead(200, {'Content-Type': 'text/event-stream'});
    res.write(': fixture\n\n');
    events.add(res);
    res.on('close', () => events.delete(res));
    return;
  } else if (pathname === '/api/workspace/folders') {
    entry.unread = searchParams.get('unread');
    data = {enabled: true, move_enabled: moveEnabled, archive: {state: 'ready', messages_archived: 7}, folders: [inbox, destination, reviewed, sent, trash].map(path => ({
      path, selectable: true, move_target: path !== sent && path !== trash, delimiter: '/', archive_ready: archiveReady,
      ...(archiveReady ? {archive_synced_at: archiveSyncedAt} : {}),
      kind: path === inbox ? 'inbox' : path === sent ? 'sent' : path === trash ? 'trash' : 'folder',
    }))};
    if (holdSidebarUnread) {
      const deferred = entry.unread === 'deferred';
      Object.assign(data, {unread_deferred: deferred, catalog_context: 'move-sidebar-fixture', account_key: accountKey});
      for (const item of data.folders) item.unread_count = deferred ? null : item.path === destination ? 4 : 0;
      if (!deferred) await holdSidebarUnread;
    }
  } else if (pathname === '/api/workspace/folders/threads') {
    entry.offset = Number(searchParams.get('offset'));
    entry.order = searchParams.get('order_mode');
    entry.counts = searchParams.get('counts');
    const ownership = path === inbox && live ? moveOwnershipCase : undefined;
    if (ownership && moved.size) {
      if (entry.order !== 'server') {
        entry.moveOwner = 'detached';
      } else if (!ownership.active) {
        entry.moveOwner = 'original';
        ownership.active = true;
        await ownership.promise;
      } else {
        entry.moveOwner = 'reconcile';
        res.writeHead(503, {'Content-Type': 'application/json'});
        return res.end(JSON.stringify({detail: 'Synthetic SSE owner read failure'}));
      }
    }
    if (live && holdMoveReads?.paths.has(path) && journal.some(r => r.pathname === confirmRoute && r.body)) {
      entry.heldMoveRead = true;
      await holdMoveReads.promise;
      entry.releasedMoveRead = true;
    }
    if (path === reviewed && holdReviewedList) await holdReviewedList;
    if (moved.size && live && path === inbox && failRead) {
      failRead = false;
      res.statusCode = 503;
      data = {detail: 'Synthetic refresh failure'};
    } else {
      data = folderPage(path, live && !staleResponse);
      if (path === reviewed && reviewedOrder) {
        const serverOrder = entry.order === 'server' || reviewedOrder === 'server' ||
          (reviewedOrder === 'switch' && entry.offset > 0);
        const subject = `${serverOrder ? 'Server' : 'Received'} page ${entry.offset + 1} ${reviewedRevision}`;
        Object.assign(data, {total: 2, scanned: 1, has_more: entry.offset === 0,
          threads: [{...data.threads[0], uids: [entry.offset + 12], subject, search_text: subject}]});
        if (serverOrder) data.order_mode = 'server';
      }
      if (ownership || (moveReadOrder && moved.size)) data.order_mode = 'server';
      if (countScenario && path === (countScenario.path ?? inbox) && !data.archived) {
        const full = entry.counts === 'full';
        const {total, partial, failure} = countScenario;
        data.order_mode ??= 'received';
        data.counts_context = `synthetic-account-${path}`;
        data.counts_deferred = !full;
        const thread = data.threads[0];
        thread.message_count = full ? total : thread.uids.length;
        thread.message_count_partial = !full || partial === true;
        if (full) {
          // A count-only response must not replace the rest of the row.
          thread.subject = 'Do not copy hydration metadata';
          if (holdFullCount) {
            res.on('close', () => { if (!res.writableEnded) canceledFullCounts++; });
            await holdFullCount;
          }
          if (failure) {
            res.statusCode = 503;
            data = {detail: 'Synthetic enrichment failure'};
          }
        }
      }
    }
  } else if (pathname === '/api/workspace/folders/messages') {
    data = folderDetail(path, searchParams.get('uids').split(',').map(Number), live);
    if (archiveReady && !live) {
      data.archive_revision = archiveRevision;
      data.messages.forEach((card, index) => Object.assign(card, {archive_id: index + 1, follow_up: null,
        unread: unreadArchive.has(index + 1), original_available: index === 1}));
      Object.assign(data.messages.at(-1), {folder: null, uid: null, mailbox_locations: []});
      if (archiveRevision === 'changed-archive') data.messages[1].body_text = 'Updated archived body';
    }
  } else if ((pathname === previewRoute || pathname === confirmRoute) && req.method === 'POST') {
    let body = '';
    for await (const chunk of req) body += chunk;
    entry.body = JSON.parse(body);
    if (pathname === previewRoute) {
      entry.previewId = wireId(`fixture-preview-${++previewNumber}`);
      const isCard = entry.body.scope === 'message';
      const matchingRows = isCard
        ? rows.filter((_, index) => {
          const [id, originalFolder, originalUid] = fixtures[index];
          const folder = moved.has(id) ? destination : originalFolder;
          const uid = moved.has(id) ? movedUid(id) : originalUid;
          const a = entry.body.anchor;
          return a?.folder === folder && a.uid === uid && a.uid_validity === epoch(folder) && a.account_key === accountKey;
        })
        : rows;
      const scenario = isCard ? cardPreviewCase : undefined;
      if (isCard && holdCardPreview) await holdCardPreview;
      const responseRows = scenario === 'protected' ? matchingRows.map(row => ({...row, state: 'protected'}))
        : scenario === 'multirow' ? [...matchingRows, rows.find(row => row.row_id === wireId('receive-b'))]
        : scenario === 'wrong source' ? matchingRows.map(row => ({...row, folder: sent}))
        : scenario === 'unexpected Sent' ? matchingRows.map(row => ({...row, state: 'sent_opt_in'}))
        : matchingRows;
      previewRows.set(entry.previewId, {rows: responseRows, isCard});
      data = {
        preview_id: entry.previewId, expires_at: new Date(Date.now() + (scenario === 'expired' ? -60_000 : 120_000)).toISOString(),
        destination_folder: destination, complete: isCard || complete, rows: responseRows,
      };
      if (scenario === 'error' || scenario === 'stale') {
        res.statusCode = scenario === 'error' ? 503 : 409;
        data = {detail: {code: scenario === 'error' ? 'imap_unavailable' : 'stale_source'}};
      }
    } else {
      if (holdConfirmation) await holdConfirmation;
      const ids = entry.body.selected_row_ids ?? [];
      const plan = previewRows.get(entry.body.preview_id);
      const allowed = plan?.rows.filter(row =>
        row.state === 'eligible' || (row.state === 'sent_opt_in' && entry.body.include_sent)
      ).map(row => row.row_id) ?? [];
      if (!ids.length || ids.some(id => !allowed.includes(id))) {
        res.statusCode = 422;
        data = {detail: {code: 'invalid_selection'}};
      } else if (uncertain) {
        // Exercise both possibilities: thread MOVE took effect; reader-card MOVE did not.
        // The browser cannot know which happened from this response.
        res.statusCode = 502;
        data = {detail: 'Synthetic confirmation response failure'};
      } else if (confirmationCase === 'rejected') {
        res.statusCode = 409;
        data = {detail: {code: 'stale_destination'}};
      } else {
        data = {results: ids.map((row_id, index) => ({
          row_id, status: confirmationCase === 'partial' && index ? 'not_moved' : 'moved',
        }))};
      }
      const movedIds = data.results?.filter(row => row.status === 'moved').map(row => row.row_id)
        ?? (uncertain && !plan?.isCard && res.statusCode === 502 ? ids : []);
      for (const [key] of fixtures) {
        if (movedIds.includes(wireId(key))) moved.add(key);
      }
    }
  } else if (pathname === '/api/workspace/agent-folders') {
    data = [{id: 7, name: 'Virtual fixture', parent_id: null, unread: 0}];
  } else if (pathname === '/api/tasks/') {
    data = [];
  } else {
    res.statusCode = 404;
    data = {};
  }
  res.setHeader('Content-Type', 'application/json');
  if (entry.moveOwner) entry.responseStatus = res.statusCode;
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

async function connect(url) {
  const ws = new WebSocket(url);
  await once(ws, 'open', {signal: AbortSignal.timeout(7000)});
  let id = 0;
  const pending = new Map();
  const runtimeErrors = [];
  const networkResponses = [];
  ws.onmessage = ({data}) => {
    const reply = JSON.parse(data);
    if (pending.has(reply.id)) {
      pending.get(reply.id)(reply);
      pending.delete(reply.id);
    }
    if (reply.method === 'Runtime.exceptionThrown') {
      const details = reply.params.exceptionDetails;
      runtimeErrors.push(details.exception?.description ?? details.text);
    }
    if (reply.method === 'Network.responseReceived') networkResponses.push(reply.params.response);
  };
  return {
    runtimeErrors,
    networkResponses,
    close: () => ws.close(),
    async send(method, params = {}) {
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
    },
  };
}

const base = join(tmpdir(), 'opencode');
const profile = await mkdtemp(join(existsSync(base) ? base : tmpdir(), 'workspace-move-'));
let browser, client;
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
  client = await connect(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
  await client.send('Runtime.enable');
  const evaluate = async (expression, awaitPromise = false) => {
    const reply = await client.send('Runtime.evaluate', {expression, returnByValue: true, awaitPromise});
    if (reply.exceptionDetails) throw Error(reply.exceptionDetails.exception?.description ?? expression);
    return reply.result.value;
  };
  const element = selector => `document.querySelector(${JSON.stringify(selector)})`;
  const click = selector => evaluate(`${element(selector)}.click()`);
  const present = selector => until(selector, () => evaluate(`!!${element(selector)}`));
  async function drag(source, target) {
    await evaluate('getSelection().removeAllRanges()');
    const point = selector => evaluate(`(() => {
      const el = ${element(selector)}; el.scrollIntoView({block:'center', behavior:'instant'});
      const r = el.getBoundingClientRect(), x = r.x + r.width/2, y = r.y + r.height/2;
      const hit = document.elementFromPoint(x,y);
      if (!el.contains(hit)) throw Error('Covered: ' + selector + ' by ' + hit?.outerHTML.slice(0, 240));
      return {x,y};
    })()`);
    const start = await point(source), end = await point(target);
    const mouse = (type, x, y, options = {}) => client.send('Input.dispatchMouseEvent', {type, x, y, ...options});
    await mouse('mouseMoved', start.x, start.y);
    await mouse('mousePressed', start.x, start.y, {button: 'left', buttons: 1, clickCount: 1});
    for (let i = 1; i <= 12; i++) {
      const fraction = i / 12;
      await mouse('mouseMoved', start.x + (end.x - start.x) * fraction, start.y + (end.y - start.y) * fraction,
        {button: 'left', buttons: 1});
    }
    // At some column widths the final interpolated step is the first
    // dragenter on the destination. Deliver a dragover inside it before drop.
    await mouse('mouseMoved', end.x + 1, end.y, {button: 'left', buttons: 1});
    await mouse('mouseReleased', end.x, end.y, {button: 'left', clickCount: 1});
  }
  const target = '[data-server-folder][title="Filed"]';
  const draggable = '[data-thread][draggable=true]';
  const dialog = '#moveDialog[open]';
  const includeSent = `${dialog} #includeSentMove`;
  const bulkToggle = `${dialog} #moveWholeThread`;
  const confirm = `${dialog} #confirmMove`;
  const cancel = `${dialog} #cancelMove`;
  const rowLabel = id => {
    const subject = fixtures.find(([key]) => key === id)[3];
    return `[...document.querySelectorAll(${JSON.stringify(`${dialog} #moveRows label`)})]
      .find(label => label.querySelector('strong')?.textContent === ${JSON.stringify(subject)})`;
  };
  const checkbox = id => `${rowLabel(id)}?.querySelector('input:is([type=checkbox],[type=radio])')`;
  const clickCheckbox = id => evaluate(`${checkbox(id)}.click()`);
  const checkboxChecked = id => evaluate(`${checkbox(id)}?.checked`);
  const checkboxDisabled = id => evaluate(`${checkbox(id)}?.matches(':disabled')`);
  const lists = () => journal.filter(r => r.pathname.endsWith('/folders/threads'));
  const posts = () => journal.filter(r => r.method === 'POST');
  const confirms = () => posts().filter(r => r.pathname === confirmRoute);
  const rowText = text => until(text, () => evaluate(`${element('#rows')}?.textContent.includes(${JSON.stringify(text)})`));
  const visible = selector => evaluate(`!!${element(selector)}?.getClientRects().length`);
  const layout = () => evaluate(`['.mast', '.brand', '.pane-nav', '.shell', '.list-top'].map(selector => {
    const {x, y, width, height} = document.querySelector(selector).getBoundingClientRect();
    return [x, y, width, height];
  })`);
  const movePanel = '#moveNotice';
  const noticeText = () => evaluate(`${element('#moveNoticeText')}?.textContent ?? ''`);
  const moveDismiss = '#moveNotice:not([hidden]) #dismissMoveNotice:enabled';
  const toastStackCard = '#toast .notification-card';
  const orderWarning = 'Письма в этой папке показаны в порядке сервера, а не по времени получения.';
  const watchOrderWarnings = () => evaluate(`(() => {
    window.orderWarningCount = 0;
    new MutationObserver(records => {
      for (const record of records) for (const node of record.addedNodes) {
        if (node.textContent.includes(${JSON.stringify(orderWarning)})) window.orderWarningCount++;
      }
    }).observe(document.querySelector('#notificationLive'), {childList: true});
  })()`);
  const orderWarnings = () => evaluate('window.orderWarningCount');
  const watchToastMotion = () => evaluate(`(() => {
    window.fixtureToastMotion = [];
    document.querySelector('.notifications').addEventListener('animationstart', event => {
      if (event.target.matches('.notification-card')) window.fixtureToastMotion.push(event.animationName);
    });
  })()`);
  async function snapshotNotice(selector, name) {
    if (!process.env.MAIL_NOTICE_SHOTS) return;
    const {writeFile}=await import('node:fs/promises');
    const before=await evaluate('document.documentElement.dataset.theme');
    try {
      for (const theme of ['light','dark']) {
        await evaluate(`document.documentElement.dataset.theme="${theme}"`);
        await delay(190);
        const box=await toastBox(selector);
        const x=Math.floor(Math.max(0,box.left-14)),y=Math.floor(Math.max(0,box.top-14));
        const clip={x,y,width:Math.floor(box.vw-x),height:Math.ceil(Math.min(box.vh,box.bottom+16)-y),scale:1};
        const shot=await client.send('Page.captureScreenshot',{format:'png',clip});
        await writeFile(join(process.env.MAIL_NOTICE_SHOTS,name+'-'+theme+'.png'),Buffer.from(shot.data,'base64'));
      }
    } finally { await evaluate('document.documentElement.dataset.theme='+JSON.stringify(before)); }
  }
  const toastMotion = () => evaluate('window.fixtureToastMotion.slice()');
  async function toastStyle(selector, severity) {
    const style = await until(`${severity} notification with icon and text`, () => evaluate(`(() => {
      const card = ${element(selector)};
      if (!card?.getClientRects().length || card.dataset.type !== ${JSON.stringify(severity)}) return null;
      const title = card.querySelector('.notification-title');
      const icon = card.querySelector('.notification-icon svg use');
      return {title: title?.getClientRects().length ? title.textContent.trim() : '',
        icon: icon?.getAttribute('href'),
        colors: {title: getComputedStyle(title).color, glyph: getComputedStyle(icon).stroke,
          accent: getComputedStyle(card.querySelector('.notification-icon')).color}};
    })()`));
    assert(style.title && style.icon, `${severity} has visible text and an icon, not just a color`);
    return style;
  }
  async function toastBox(selector) {
    return until(`fixed overlay at rest: ${selector}`, () => evaluate(`(() => {
      const card = ${element(selector)};
      const animating = node => node.getAnimations().some(animation => animation.pending || animation.playState === 'running');
      if (!card?.getClientRects().length || getComputedStyle(card).visibility !== 'visible' || animating(card)) return null;
      const overlay = card.closest('.notifications');
      if (!overlay || getComputedStyle(overlay).position !== 'fixed' || animating(overlay)) return null;
      const {left, right, top, bottom, width, height} = card.getBoundingClientRect();
      const css = getComputedStyle(card);
      return {left, right, top, bottom, width, height, vw: innerWidth, vh: innerHeight,
        shape: [css.borderRadius, css.borderTopWidth, css.padding, css.boxShadow, css.backgroundColor]};
    })()`), 4000);
  }
  function assertBottomRight(box) {
    assert(box.width > 0 && box.height > 0 && box.left >= 0 && box.top >= 0, 'Toast is visible within the viewport');
    assert(box.vw - box.right >= 0 && box.vw - box.right < 48, 'Toast is near the right edge');
    assert(box.vh - box.bottom >= 0 && box.vh - box.bottom < 72, 'Toast is near the bottom edge');
  }
  async function assertDialogControls(...selectors) {
    for (const selector of selectors) {
      assert(await evaluate(`(() => {
        const button = ${element(selector)};
        button.scrollIntoView({block: 'nearest', inline: 'nearest', behavior: 'instant'});
        const {x, y, width, height} = button.getBoundingClientRect();
        return width > 0 && height > 0 && button.contains(document.elementFromPoint(x + width/2, y + height/2));
      })()`), `Notice must not block modal control ${selector}`);
    }
  }
  async function expectToastGone(selector, box, baseline) {
    await until(`${selector} auto-hides`, async () => !await visible(selector), 15000);
    assert.deepEqual(await layout(), baseline, 'Toast removal must not shift the workspace');
    assert(await evaluate(`!document.elementFromPoint(${box.right - 8}, ${box.bottom - 8})?.closest('.notifications')`),
      'The hidden notification area cannot intercept pointer input');
  }
  const checked = selector => evaluate(`${element(selector)}?.checked`);
  const disabled = selector => evaluate(`${element(selector)}?.matches(':disabled')`);
  const bulkAvailable = async () => await visible(bulkToggle) && !await disabled(bulkToggle);
  const checkedRows = async () => {
    const states = await Promise.all(fixtures.map(async ([id]) => [id, await checkboxChecked(id)]));
    return states.filter(([, value]) => value).map(([id]) => id);
  };
  async function loadWorkspace() {
    await client.send('Page.navigate', {url: origin});
    await rowText('Original fixture thread');
    await present(draggable);
    assert.equal(await evaluate("document.querySelectorAll('[data-move-thread]').length"), 0,
      'A draggable thread has no separate move button');
  }
  async function unloadWorkspace() {
    await evaluate('sessionStorage.clear(); localStorage.clear()');
    await client.send('Page.navigate', {url: 'about:blank'});
    await until('fixture unloaded', () => evaluate("location.href === 'about:blank'"));
  }
  async function openChecklist() {
    const before = posts().length;
    await drag(draggable, target);
    await until('preview checklist is ready', async () => await checkboxDisabled('receive-a') === false);
    assert.equal(posts().length, before + 1, 'Drop must only request a preview');
    const preview = posts().at(-1);
    assert.equal(preview.pathname, previewRoute);
    assert.deepEqual(preview.body, {
      anchor: {folder: inbox, uid_validity: 310, uid: 12, account_key: accountKey},
      destination_folder: destination,
    });
    assert.equal(await checked(includeSent), false, 'Sent opt-in starts unchecked on every drop');
    assert.deepEqual(await checkedRows(), [], 'Checkboxes start empty on every drop');
    assert.equal(await disabled(confirm), true, 'Cannot confirm an empty selection');
    assert.equal(await checkboxDisabled('sent-a'), true);
    for (const id of ['filed-a', 'trash-a']) {
      assert.equal(await checkboxDisabled(id), true, `${id} cannot be selected`);
    }
    assert.match(await evaluate(`${rowLabel('receive-c')}.textContent`), /Папка: Reviewed/);
    return preview;
  }
  const sendSync = () => { for (const res of events) res.write('event: sync\ndata: {}\n\n'); };
  // MOVE is available, but a newly opened tab can read the entire synced thread without live-only requests.
  archiveReady = true;
  const openArchived = async () => {
    const start = journal.length;
    await client.send('Page.navigate', {url: origin});
    await rowText('Original fixture thread');
    await click('#rows [data-thread]');
    await present('#reader [data-mail-index]');
    const reads = journal.slice(start).filter(r => r.pathname.startsWith('/api/workspace/folders'));
    for (const route of ['/folders', '/folders/threads', '/folders/messages']) {
      assert(reads.some(r => r.pathname.endsWith(route)), `Missing archive read: ${route}`);
    }
    assert(reads.every(r => r.archiveFirst && !r.live));
    assert(!await visible(draggable) && await visible('#folderSource'));
    assert(await evaluate("document.querySelector('#folderWindow').textContent.includes('Архив обновлён')"));
    assert(await evaluate("document.querySelector('#reader').textContent.includes('Move filed receipt')"));
    assert(await evaluate("document.querySelector('#reader details[open] > summary').textContent.includes('Keep this receipt')"),
      'The selected folder UID opens even with earlier and later messages in the same chronological history');
    await present('#reader details[open] a[href="/api/workspace/archive/2/original"]');
    assert(!await evaluate("!!document.querySelector('#reader a[href=\"/api/workspace/archive/1/original\"]')"));
  };
  await openArchived();
  const activeSender = () => evaluate(`(() => {
    const active = document.querySelectorAll('#reader .message[data-active-mail] > summary[aria-current="true"]');
    return active.length === 1 ? active[0].textContent : '';
  })()`);
  assert.match(await activeSender(), /Keep this receipt/, 'Initial highlight follows the selected archive message');
  const selectedStyle = () => evaluate("getComputedStyle(document.querySelector('.thread[aria-pressed=true]')).boxShadow");
  const switchDesign = value => evaluate(`(() => {
    const choice = document.querySelector('#settingsDesign');
    choice.value = ${JSON.stringify(value)};
    choice.dispatchEvent(new Event('change', {bubbles:true}));
  })()`);
  assert.match(await selectedStyle(), / 3px 0px 0px 0px inset$/, 'New layout marks the selected row');
  await switchDesign('classic');
  assert.equal(await selectedStyle(), 'none');
  await switchDesign('next');
  assert.match(await activeSender(), /Keep this receipt/, 'Changing layout preserves the open message');
  await until('non-blocking read progress while scan holds the lock', async () =>
    await visible('#reader details[open]:not(.unread)') &&
    await visible('#rows .thread[aria-pressed="true"][data-read-state="pending"] .dot'));
  assert(!await evaluate("document.querySelector('#reader').innerText.includes('Сохраняем отметку прочтения')"));
  assert(unreadArchive.has(2) && !readWrites.length, 'Showing the optimistic state precedes confirmation');
  await until('read target', () => readWrites.length === 1);
  assert.deepEqual(busyReadAttempts.map(attempt => attempt.selection), [readWrites[0], readWrites[0]]);
  assert(busyReadAttempts[1].at - busyReadAttempts[0].at >= 1900, 'Read retry respects Retry-After');
  await until('archive read completes even while IMAP needs a retry', async () =>
    !await visible('#rows .thread[data-read-state="pending"] .dot'));
  const silentRetry = async () => assert(await evaluate(`!document.querySelector('[data-read-status], [data-action="read-retry"]') &&
    !document.body.innerText.includes('Синхронизация с IMAP ожидает повтора')`), 'No pending sync notice or retry prompt');
  await silentRetry();
  assert(!await visible('#rows .thread[data-read-state="pending"] .dot'));
  assert.deepEqual(readWrites, [{archive_id: 2, folder: inbox}]);
  assert(unreadArchive.has(1), 'Opening a row does not mark its other letters');
  await click('#reader details.unread > summary');
  await until('explicitly opened sibling', () => readWrites.length === 2);
  assert.deepEqual(readWrites[1], {archive_id: 1, folder: inbox});
  assert.match(await activeSender(), /Move this receipt/);
  const cardColors = () => evaluate(`(() => {
    const active = document.querySelector('#reader .message[data-active-mail][open]');
    const other = document.querySelector('#reader .message[open]:not([data-active-mail])');
    return [active,other].map(card => getComputedStyle(card).borderTopColor);
  })()`);
  assert.deepEqual(await cardColors(), ['rgb(100, 128, 170)', 'rgb(51, 60, 73)'],
    'Only the current card has the reference accent when two letters are open');
  await switchDesign('classic');
  assert.deepEqual(await cardColors(), ['rgb(53, 77, 118)', 'rgb(48, 48, 48)']);
  await switchDesign('next');
  await evaluate("[...document.querySelectorAll('#reader details[open] > summary')].find(s=>s.textContent.includes('Move this receipt')).click()");
  await silentRetry();
  const reopenPending = () => evaluate("[...document.querySelectorAll('#reader .message > summary')].find(s=>s.textContent.includes('Keep this receipt')).click()");
  await reopenPending();
  await until('closed pending message',async()=>!await visiblePending());
  function visiblePending() {
    return evaluate("[...document.querySelectorAll('#reader .message[open] > summary')].some(s=>s.textContent.includes('Keep this receipt'))");
  }
  await reopenPending();
  await until('archive synchronization retried', () => readWrites.length === 3);
  assert.deepEqual(readWrites[2], readWrites[0]);
  await until('archive synchronized', async () => !await visible('#rows .thread[data-read-state="pending"] .dot'));
  await silentRetry();
  const detailReads = () => journal.filter(r => r.pathname.endsWith('/folders/messages')).length;
  const archiveOrder = () => evaluate(`[...document.querySelectorAll('#reader details > summary')]
    .map(summary => ${JSON.stringify(fixtures.map(row => row[3]))}.find(sender => summary.textContent.includes(sender)))`);
  const changeOrder = value => evaluate(`(() => {
    const select = document.querySelector('#reader .reader-order');
    select.value = ${JSON.stringify(value)};
    select.dispatchEvent(new Event('change', {bubbles: true}));
  })()`);
  const oldest = fixtures.map(row => row[3]);
  assert.deepEqual(await archiveOrder(), [...oldest].reverse(), 'A fresh device opens the archive newest first');
  const pressKey = async (key, virtualKey) => {
    for (const type of ['keyDown', 'keyUp']) {
      await client.send('Input.dispatchKeyEvent', {type, key, code: key, windowsVirtualKeyCode: virtualKey});
    }
  };
  const shortcutStart = journal.length;
  assert(!await evaluate("!!document.querySelector('#archiveFolderSelect')"));
  await evaluate(`${element('#reader details[open] > summary')}.focus()`);
  await pressKey('Delete', 46);
  await present('#messageTrashDialog[open]');
  assert.match(await evaluate("document.querySelector('#messageTrashDialog [name=trash-message]:checked').closest('label').textContent"), /Keep this receipt/);
  assert(await disabled('#messageTrashApply'));
  await pressKey('Escape', 27);
  for (const editable of ['#rows [data-thread]', '#search', '#reader .reader-order', '#reader details:not([open]) > summary']) {
    await evaluate(`${element(editable)}.focus()`);
    await pressKey('Delete', 46);
    assert(!await visible('#messageTrashDialog'), 'Delete is scoped to an expanded message');
  }
  assert(journal.slice(shortcutStart).every(request => request.method === 'GET'), 'Opening and closing selection never mutates mail');
  await client.send('Emulation.setDeviceMetricsOverride', {width: 320, height: 900, deviceScaleFactor: 1, mobile: false});
  await click('[data-pane-target="reader"]');
  const actionLayout = await evaluate(`(() => {
    const select = document.querySelector('#reader .reader-title-line .reader-order');
    const tools = document.querySelector('#reader details[open] [data-message-actions]');
    const boxes = [...tools.querySelectorAll('.message-tool')].filter(tool => tool.checkVisibility()).map(tool => tool.getBoundingClientRect());
    const sort = select.getBoundingClientRect();
    return {value:select.value, sort:sort.toJSON(), boxes:boxes.map(box=>box.toJSON()), width:innerWidth};
  })()`);
  assert(await visible('#reader details[open] [data-action="important"]'));
  assert(await visible('#reader details[open] [data-mail-commands]'));
  assert(actionLayout.value === 'newest' && actionLayout.boxes.length === 6 &&
    actionLayout.boxes.every(box => box.height >= 44 && box.width >= 44 && box.top >= actionLayout.sort.bottom) &&
    [actionLayout.sort, ...actionLayout.boxes].every(box => box.left >= 0 && box.right <= actionLayout.width),
    `At 320px every action fits in the reader with a full touch target: ${JSON.stringify(actionLayout)}`);
  assert(await visible('#reader details[open] [data-action="archive-move"]'));
  await click('#reader details[open] [data-action="archive-move"]');
  await present('#archiveMoveDialog[open]');
  assert(await disabled('#archiveMoveApply'));
  assert(!await evaluate(`Array.from(document.querySelector('#archiveMoveTarget').options).some(o=>o.value===${JSON.stringify(inbox)})`));
  assert.equal(archiveActionRequests.length, 0, 'Selecting an action never files or deletes a letter automatically');
  await evaluate(`(() => { const target = document.querySelector('#archiveMoveTarget'); target.value = ${JSON.stringify(reviewed)};
    target.dispatchEvent(new Event('change', {bubbles:true})); })()`);
  await click('#archiveMoveApply');
  await until('unknown outcome can only be checked after synchronization',
    () => evaluate("document.querySelector('#archiveMoveStatus').textContent.includes('не подтверждён')"));
  assert(await disabled('#archiveMoveApply'));
  assert.deepEqual(archiveActionRequests[0], {pathname:'/api/workspace/archive/2/move',
    body:{source_folder:inbox, destination_folder:reviewed, include_sent:false}});
  await pressKey('Escape', 27);
  const peer = '#reader [data-mail-index="4"]';
  await click(peer + ' > summary');
  await click(peer + ' [data-action="archive-trash"]');
  await present('#messageTrashDialog[open]');
  assert.match(await evaluate("document.querySelector('#messageTrashDialog [name=trash-message]:checked').closest('label').textContent"), /Move filed receipt/);
  await until('archive deletion preview ready',()=>visible('#messageTrashScopes [value=archive]:enabled'));
  await click('#messageTrashDialog [name=trash-scope][value=archive]');
  await click('#messageTrashApply');
  await until('confirmed delete from another open card', () => archiveActionRequests.length === 2);
  assert.equal(archiveActionRequests[1].pathname, '/api/workspace/message-trash/apply');
  assert.equal(archiveActionRequests[1].body.scope, 'archive');
  assert.deepEqual(archiveActionRequests[1].body.items.map(item => item.token), ['letter-3']);
  await pressKey('Escape', 27);
  // The dialog refreshes the mailbox after submitting an operation with an
  // unknown outcome. Reopen the synthetic thread before the reorder checks.
  await client.send('Emulation.clearDeviceMetricsOverride');
  await openArchived();
  await evaluate("window.fixtureOpenCard = document.querySelector('#reader details[open]')");
  const wireBeforeSort = journal.length;
  await changeOrder('oldest');
  assert.deepEqual(await archiveOrder(), oldest);
  assert(await evaluate("window.fixtureOpenCard === document.querySelector('#reader details[open]')"),
    'Reordering retains the exact open archive card and its body');
  assert.deepEqual(journal.slice(wireBeforeSort).filter(r => /\/folders\/(messages|message-body)$/.test(r.pathname)), []);
  await client.send('Emulation.clearDeviceMetricsOverride');
  await openArchived();
  assert.equal(await evaluate("document.querySelector('#reader .reader-order').value"), 'oldest');
  assert.deepEqual(await archiveOrder(), oldest, 'The same browser remembers the order after navigation');
  await changeOrder('newest');
  const archivedReads = detailReads();
  await evaluate(`window.nextFolderRender = new Promise(resolve => {
    const observer = new MutationObserver(() => { observer.disconnect(); requestAnimationFrame(() => resolve(true)); });
    observer.observe(document.querySelector('#folderWindow'), {childList:true});
  })`);
  archiveSyncedAt = '2026-01-02T18:36:00Z';
  sendSync();
  await evaluate('window.nextFolderRender', true);
  assert.equal(detailReads(), archivedReads, 'Fresh scan with unchanged archive revision reuses the already displayed detail');
  archiveRevision = 'changed-archive';
  sendSync();
  await until('changed archive detail rendered', () => evaluate("document.querySelector('#reader details[open]').textContent.includes('Updated archived body')"));
  assert.equal(detailReads(), archivedReads + 1);
  await click('#folderSource');
  await present(draggable);
  await present('#reader [data-mail-index]');
  assert(lists().at(-1).live && await evaluate("document.querySelector('[data-read-source=server]').getAttribute('aria-pressed') === 'true'"));
  const liveCard = "#reader details:has(summary .msg-heading strong)";
  const liveTarget = await evaluate(`[...document.querySelectorAll(${JSON.stringify(liveCard)})].find(m => m.querySelector('summary').textContent.includes('Move filed receipt')).dataset.mailIndex`);
  const liveSummary = `#reader [data-mail-index="${liveTarget}"] > summary`;
  await click(liveSummary);
  await until('failed live read restored original badge', async () => readWrites.length === 4 &&
    await evaluate(`${element(liveSummary)}.parentElement.classList.contains('unread')`));
  assert.deepEqual(readWrites[3], {read_binding:'read-receive-c'});
  await click(liveSummary);
  await click(liveSummary);
  await until('explicit live retry', () => !unreadLive.has('receive-c'));
  assert.deepEqual(readWrites[4], readWrites[3], 'Identical UIDs in another folder cannot select the read target');
  const firstTab = client;
  const secondTab = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, {method: 'PUT'})).json();
  try {
    client = await connect(secondTab.webSocketDebuggerUrl);
    await client.send('Runtime.enable');
    await openArchived();
    assert.deepEqual(client.runtimeErrors, []);
  } finally {
    client.close();
    client = firstTab;
    await fetch(`http://127.0.0.1:${port}/json/close/${secondTab.id}`);
    await client.send('Page.bringToFront');
  }
  await click('#folderSource');
  await until('archive source restored', async () => !await visible(draggable) && lists().at(-1).archiveFirst);
  archiveReady = false;
  sendSync();
  await until('invalidated archive verified live', async () => lists().at(-1)?.live && await visible(draggable));
  archiveReady = true;
  sendSync();
  await until('newly synchronized archive restored', async () => lists().at(-1)?.archiveFirst && !await visible(draggable));
  // An old session's post-MOVE marker is a guard until a distinct completed scan, not a permanent live preference.
  await evaluate("sessionStorage.setItem('workspace.liveFoldersAfterMove', JSON.stringify(['INBOX']))");
  await loadWorkspace();
  assert(lists().at(-1).live);
  archiveSyncedAt = '2026-01-02T18:37:00Z';
  sendSync();
  await until('post-MOVE guard released by new snapshot', async () => lists().at(-1)?.archiveFirst &&
    await evaluate("!JSON.parse(sessionStorage.getItem('workspace.liveFoldersAfterMove')).includes('INBOX')"));
  assert.equal(posts().length, 0);
  await unloadWorkspace();
  archiveReady = false;
  journal.length = 0;
  // The archive deliberately answers the live list request. No cached row can authorize a move.
  staleResponse = true;
  await client.send('Page.navigate', {url: origin});
  await rowText('Не удалось загрузить переписку');
  assert(await visible('#rows [data-more]'), 'Failed list can be retried explicitly');
  assert(lists().some(r => r.path === inbox && r.live), 'Move-enabled browsing must request a live list');
  assert(!await evaluate(`!!${element(draggable)}`));
  assert.equal(posts().length, 0);
  staleResponse = false;

  // The legacy folder page only knows a single local UID, not whether the whole
  // thread has one message. Narrow layout and list loading/empty states agree.
  const countChip = (row = '#rows [data-thread]') => `${row} .msg-count`;
  const readCount = row => evaluate(`(() => {
    const badge = ${element(countChip(row))};
    return badge && [badge.querySelector('[data-count-number]').textContent.trim(), badge.getAttribute('aria-label')];
  })()`);
  const selectReviewed = () => click('[data-server-folder][title="Reviewed"]');
  const selectInbox = () => click('[data-server-folder][title="INBOX"]');
  await loadWorkspace();
  await client.send('Emulation.setDeviceMetricsOverride', {width: 700, height: 900, deviceScaleFactor: 1, mobile: false});
  await click('[data-pane-target="folders"]');
  reviewedEmpty = true;
  let releaseReviewedList;
  holdReviewedList = new Promise(resolve => { releaseReviewedList = resolve; });
  await click('[data-server-folder][title="Reviewed"]');
  await until('folder list skeletons', () => visible('#rows [aria-busy=true] .skeleton-thread'));
  assert.equal(await readCount(), null);
  releaseReviewedList();
  holdReviewedList = undefined;
  await rowText('Веток не найдено.');
  assert.equal(await readCount(), null);
  reviewedEmpty = false;
  await click('.list-menu summary');
  assert(await visible('#menuRefresh'));
  await click('#menuRefresh');
  await rowText('Reviewed fixture');
  assert(await visible(countChip()));
  assert.deepEqual(await readCount(), ['≥1', 'Как минимум 1 письмо']);
  const {nodes} = await client.send('Accessibility.getFullAXTree');
  assert(nodes.some(node => node.role?.value === 'button' &&
    node.name?.value.includes('Reviewed fixture') && node.name.value.includes('Как минимум 1 письмо')),
    'Chromium exposes the Russian lower-bound label in the row name');
  await client.send('Emulation.clearDeviceMetricsOverride');
  await unloadWorkspace();

  // Hold the full page request while rows and the selected reader are usable.
  const inboxReads = () => lists().filter(r => r.path === inbox);
  let releaseFullCount;
  const gateFullCount = () => {
    holdFullCount = new Promise(resolve => { releaseFullCount = resolve; });
  };
  const countIs = (text, row) => until(`count badge ${text}`, async () => (await readCount(row))?.[0] === text);
  countScenario = {total: fixtures.length};
  gateFullCount();
  let beforeCounts = inboxReads().length;
  await loadWorkspace();
  await until('initial count enrichment request', () => inboxReads().at(-1)?.counts === 'full');
  assert.deepEqual(inboxReads().slice(beforeCounts).map(r => [r.counts, r.live, r.offset]),
    [['deferred', true, 0], ['full', true, 0]]);
  assert.deepEqual(await readCount(), ['≥2', 'Как минимум 2 письма']);
  await click(draggable);
  await present('#reader [data-mail-index]');
  await evaluate(`window.countRow = ${element(draggable)}; countRow.focus();
    window.countReaderCard = ${element('#reader [data-mail-index]')};`);
  releaseFullCount();
  await countIs(String(fixtures.length));
  assert(await evaluate(`countRow === ${element(draggable)} && countRow === document.activeElement &&
    countRow.getAttribute('aria-pressed') === 'true' && countReaderCard === ${element('#reader [data-mail-index]')}`));
  await rowText('Original fixture thread');
  assert.equal(posts().length, 0);

  // Local UIDs never change here, but cross-folder members can disappear. Each
  // read must drop the prior claim of exactness even before its full response.
  async function refreshInboxCounts(scenario) {
    countScenario = scenario;
    gateFullCount();
    const before = inboxReads().length;
    await click('.list-menu summary');
    await click('#menuRefresh');
    await until('refresh requests full counts', () => inboxReads().slice(before).some(r => r.counts === 'full'));
    assert.deepEqual(await readCount(), ['≥2', 'Как минимум 2 письма']);
    releaseFullCount();
  }
  await refreshInboxCounts({total: 3});
  await countIs('3');
  await refreshInboxCounts({total: 3, partial: true});
  await countIs('≥3');
  assert.deepEqual(await readCount(), ['≥3', 'Как минимум 3 письма']);
  await refreshInboxCounts({total: 4});
  await countIs('4');
  await client.send('Network.enable');
  await refreshInboxCounts({failure: true});
  await until('browser received the optional 503', () => client.networkResponses.some(response =>
    response.status === 503 && new URL(response.url).searchParams.get('counts') === 'full'));
  await client.send('Network.disable');
  assert.deepEqual(await readCount(), ['≥2', 'Как минимум 2 письма']);
  await rowText('Original fixture thread');
  assert(!await evaluate(`${element('#rows')}?.textContent.includes('Не удалось')`));
  await refreshInboxCounts({total: 4});
  await countIs('4');

  // A quiet refresh also starts from the fresh seed; navigation aborts its full request.
  await until('connected sync event stream', () => events.size);
  countScenario = {total: fixtures.length + 1};
  gateFullCount();
  beforeCounts = inboxReads().length;
  sendSync();
  await until('quiet refresh requests replacement counts', () =>
    inboxReads().slice(beforeCounts).some(r => r.counts === 'full'));
  assert.deepEqual(await readCount(), ['≥2', 'Как минимум 2 письма']);
  const canceledBefore = canceledFullCounts;
  await selectReviewed(); // Reuses the representative UID, but not the folder or epoch.
  await rowText('Reviewed fixture');
  await until('navigation aborts the previous full page', () => canceledFullCounts > canceledBefore);
  releaseFullCount();
  holdFullCount = undefined;
  countScenario = undefined;
  assert.deepEqual(await readCount(), ['≥1', 'Как минимум 1 письмо']);
  assert.equal(posts().length, 0);
  await unloadWorkspace();

  // Restore both pages as usual, but hydrate only one—prefer the still-visible
  // pending page over the newly fetched one during append and quiet rebuild.
  // Give the one-row fixture a real scroll range. A page that fits in the
  // viewport would trigger an immediate append before we can hold its counts.
  const giveFirstPageScroll = () => evaluate(`(() => {
    const style = document.createElement('style');
    style.textContent = '#rows [data-thread="imap-12"] { min-height: calc(100% + 500px); }';
    document.head.append(style);
  })()`);
  const scrollToMore = async () => {
    assert(!await evaluate("!!document.querySelector('#rows [data-more]')"));
    assert(await evaluate(`(() => {
      const rows = document.querySelector('#rows');
      const remaining = rows.scrollHeight - rows.scrollTop - rows.clientHeight;
      rows.scrollTop = rows.scrollHeight;
      return remaining > 160 && rows.scrollTop > 0;
    })()`), 'The list has more than one viewport of content before reaching the next page');
  };
  const reviewedCountReads = () => lists().filter(r => r.path === reviewed).map(r => [r.counts, r.offset]);
  await loadWorkspace();
  await until('connected sync event stream', () => events.size);
  reviewedOrder = 'received';
  reviewedRevision = 'counts';
  await giveFirstPageScroll();
  countScenario = {path: reviewed, total: 5};
  gateFullCount();
  let beforeReviewedCounts = reviewedCountReads().length;
  await selectReviewed();
  await until('first page requests full counts', () => reviewedCountReads().length >= beforeReviewedCounts + 2);
  assert.deepEqual(reviewedCountReads().slice(beforeReviewedCounts), [['deferred', 0], ['full', 0]]);
  const appendCanceledBefore = canceledFullCounts;
  beforeReviewedCounts = reviewedCountReads().length;
  await scrollToMore();
  await rowText('Received page 2 counts');
  await until('append resumes the visible pending page', () => reviewedCountReads().length >= beforeReviewedCounts + 2);
  await until('append aborts the superseded full page', () => canceledFullCounts > appendCanceledBefore);
  assert.deepEqual(reviewedCountReads().slice(beforeReviewedCounts), [['deferred', 1], ['full', 0]]);
  releaseFullCount();
  await countIs('5', '[data-thread="imap-12"]');
  assert.equal((await readCount('[data-thread="imap-13"]'))[0], '≥1');
  assert.deepEqual(reviewedCountReads().slice(beforeReviewedCounts), [['deferred', 1], ['full', 0]]);
  reviewedRevision = 'counts refresh';
  countScenario.total = 2;
  gateFullCount();
  beforeReviewedCounts = reviewedCountReads().length;
  sendSync();
  await rowText('Received page 2 counts refresh');
  await until('quiet rebuild enriches one visible page', () => reviewedCountReads().length >= beforeReviewedCounts + 3);
  assert.deepEqual(reviewedCountReads().slice(beforeReviewedCounts), [['deferred', 0], ['deferred', 1], ['full', 0]]);
  assert.equal((await readCount('[data-thread="imap-12"]'))[0], '≥1');
  releaseFullCount();
  await countIs('2', '[data-thread="imap-12"]');
  assert.equal((await readCount('[data-thread="imap-13"]'))[0], '≥1');
  await unloadWorkspace();
  holdFullCount = undefined;
  countScenario = undefined;
  reviewedOrder = undefined;

  // The server-order warning is transient and belongs to an explicit folder
  // opening; neither pagination nor quiet rebuilding may mix order modes.
  await loadWorkspace();
  await watchOrderWarnings();
  await until('connected sync event stream', () => events.size);
  const reviewedReads = () => lists().filter(r => r.path === reviewed).map(r => [r.offset, r.order]);
  reviewedOrder = 'server';
  reviewedRevision = 'open';
  await giveFirstPageScroll();
  await selectReviewed();
  await rowText('Server page 1 open');
  await toastStyle(toastStackCard, 'warning');
  assert.equal(await evaluate(`${element(`${toastStackCard} .notification-text`)}.textContent`), orderWarning);
  const warningBox = await toastBox(toastStackCard);
  const warningBaseline = await layout();
  assertBottomRight(warningBox);
  let beforeOrder = reviewedReads().length;
  await scrollToMore();
  await rowText('Server page 2 open');
  assert.deepEqual(reviewedReads().slice(beforeOrder), [[1, 'server']]);
  reviewedRevision = 'quiet';
  beforeOrder = reviewedReads().length;
  sendSync();
  await rowText('Server page 2 quiet');
  assert.deepEqual(reviewedReads().slice(beforeOrder), [[0, 'server'], [1, 'server']]);
  await expectToastGone(toastStackCard, warningBox, warningBaseline);
  await click('.list-menu summary');
  await click('#menuRefresh');
  await rowText('Server page 1 quiet');
  assert.equal(await orderWarnings(), 1, 'Append, SSE and manual refresh did not repeat the opening warning');
  await selectInbox();
  await rowText('Original fixture thread');
  assert.equal(await orderWarnings(), 1, 'A response without order_mode is normal');
  await selectReviewed();
  await rowText('Server page 1 quiet');
  await toastStyle(toastStackCard, 'warning');
  assert.equal(await orderWarnings(), 2, 'Reopening the fallback folder shows the warning again');

  await selectInbox();
  await rowText('Original fixture thread');
  beforeOrder = reviewedReads().length;
  holdReviewedList = new Promise(resolve => { releaseReviewedList = resolve; });
  await selectReviewed();
  await until('waiting fallback folder request', () => reviewedReads().length > beforeOrder);
  await selectInbox();
  await rowText('Original fixture thread');
  releaseReviewedList();
  holdReviewedList = undefined;

  for (const quiet of [false, true]) {
    reviewedOrder = 'received';
    reviewedRevision = quiet ? 'rebuild' : 'append';
    await selectReviewed();
    await rowText(`Received page 1 ${reviewedRevision}`);
    if (quiet) {
      await scrollToMore();
      await rowText(`Received page 2 ${reviewedRevision}`);
      // Rebuild while viewing the first row. Staying at the bottom would
      // immediately append the new order's second page after the reset.
      await evaluate("document.querySelector('#rows').scrollTop = 0");
    }
    reviewedOrder = 'switch';
    beforeOrder = reviewedReads().length;
    if (quiet) sendSync();
    else await scrollToMore();
    await rowText(`Server page 1 ${reviewedRevision}`);
    assert.deepEqual(reviewedReads().slice(beforeOrder), quiet ? [[0, null], [1, null], [0, 'server']]
      : [[1, null], [0, 'server']], 'A changed continuation restarts at zero in server order exactly once');
    assert.deepEqual(await evaluate("[...document.querySelectorAll('#rows .subject')].map(row => row.textContent)"),
      [`Server page 1 ${reviewedRevision}`], 'Rows from the old ordering are discarded');
    await scrollToMore();
    await rowText(`Server page 2 ${reviewedRevision}`);
    assert.deepEqual(reviewedReads().at(-1), [1, 'server']);
    await selectInbox();
    await rowText('Original fixture thread');
  }
  assert.equal(await orderWarnings(), 4, 'Only the first displayed fallback page in each visit adds a warning');
  reviewedOrder = undefined;
  await unloadWorkspace();

  // The reader can discover an earlier subject in another folder without
  // replacing the row's actual forwarded subject, even on a quiet refresh.
  inboxCount = {message_count: fixtures.length, message_count_partial: false};
  detailTitle = openingTitle;
  attachmentBinding = 'initial-binding';
  manifestBinding = 'old-manifest';
  // A fast laptop clock must not shorten the lifetime announced by the server.
  fastBrowserClock = true;
  await client.send('Page.navigate', {url: origin});
  const titleRow = '[data-thread="imap-12"]';
  await rowText(titleFromList);
  assert.deepEqual(await readCount(titleRow), ['7', '7 писем'], 'Exact count includes messages outside INBOX');
  await click(titleRow);
  const readerTitleIs = title => evaluate(`${element('#reader h1')}?.textContent === ${JSON.stringify(title)}`);
  const selectedRowTitle = () => evaluate(`${element(`${titleRow}[aria-pressed="true"] .subject`)}?.textContent`);
  await until('reader shows the cross-folder opening subject', () => readerTitleIs(detailTitle));
  assert((await evaluate('Date.now()')) - Date.now() > 19 * 60_000, 'Browser wall clock is ahead of server time');
  assert.equal(await selectedRowTitle(), titleFromList);
  const titleCard = '[data-mail-index="0"]';
  const subjectText = index => evaluate(`${element(`[data-mail-index="${index}"] > summary .msg-subject`)}?.textContent`);
  await evaluate(`window.titleFixtureCard = ${element(titleCard)}`);
  assert.equal(await subjectText(0), undefined,
    'A reply to the chosen subject does not repeat its own topic');
  assert.equal(await subjectText(1), `Тема: ${titleFromList}`, 'The representative forward keeps its topic on its own card');
  const attachmentChips = index => evaluate(`[...document.querySelectorAll('[data-mail-index="${index}"] .attachment')]
    .map(chip => [chip.textContent.trim(), chip.getAttribute('href'), chip.getAttribute('target'),
      chip.hasAttribute('download')])`);
  const chip = (name, href = null) => [name, href, null, false];
  const liveChips = binding => [
    ...['same.pdf', 'same.pdf', 'letter.docx', 'sheet.xlsx']
      .map((name, i) => chip(name, `${attachmentRoute}/${binding}-${i}`)),
    ...['wrong.pdf', 'bad-binding.pdf', 'bad-hash.pdf', 'bad-part.pdf', 'unavailable.pdf', 'ambiguous.pdf', 'too-long.pdf']
      .map(name => chip(name)),
    chip(literalFilename, `${attachmentRoute}/${binding}-11`),
    chip('section.docx', `${attachmentRoute}/${binding}-12`),
    chip('bad-section.docx'),
  ];
  assert.deepEqual(await attachmentChips(0), liveChips(attachmentBinding));
  assert.equal(await evaluate(`!!${element(`${titleCard} .attachment [onload]`)}`), false);
  await click('[data-mail-index="1"] summary');
  await present('[data-mail-index="1"][open] .attachment');
  assert.deepEqual(await attachmentChips(1), [
    ...['report.PDF', 'report.txt'].map((name, i) =>
      chip(name, `/api/workspace/archive/45/attachments/${i}?original_sha256=${originalVersion}`)),
    chip('archive-section.txt'),
  ]);
  const manifestCard = '[data-mail-index="2"]';
  const manifestButton = `${manifestCard} [data-mail-action="attachment-manifest"]`;
  const manifestStatus = `${manifestCard} [data-attachment-status]`;
  const attachmentReads = () => journal.filter(r => /\/mail-pdf\.html$|\/attachments\//.test(r.pathname)).map(r => r.pathname);
  await click(`${manifestCard} summary`);
  await present(manifestButton);
  assert.deepEqual(await attachmentChips(2), [], 'Truncated card cannot guess filenames');
  assert.deepEqual(attachmentReads(), [], 'Opening cards neither fetches files nor inspects truncated MIME');
  await click(`${titleCard} [data-mail-action="media"]`);
  await present('#mediaDialog[open]');
  await click('#mediaDialog button[value="load"]');
  const titleImageFrame = `${titleCard} [data-mail-content] iframe`;
  await present(titleImageFrame);
  await evaluate(`window.titleFixtureFrame = ${element(titleImageFrame)}`);
  await until('connected sync event stream', () => events.size);
  detailTitle = 'Earlier available subject from Reviewed';
  attachmentBinding = 'refreshed-binding';
  inboxCount.message_count_partial = true;
  sendSync();
  await until('quiet title update in the reader', () => readerTitleIs(detailTitle));
  assert.equal(await selectedRowTitle(), titleFromList);
  assert.deepEqual(await readCount(titleRow), ['≥7', 'Как минимум 7 писем']);
  assert(await evaluate(`${element(titleCard)} === window.titleFixtureCard && window.titleFixtureCard.open`),
    'Unchanged open card stays mounted');
  assert(await evaluate(`${element(titleImageFrame)} === window.titleFixtureFrame`),
    'Changing the reader title and attachment binding does not restart a consented image frame');
  assert.equal(await subjectText(0), `Тема: Re: ${openingTitle}`, 'Recompare the unchanged message with the new reader title');
  await present(`${titleCard} summary[draggable="true"] .msg-subject`);
  assert.deepEqual(await attachmentChips(0), liveChips(attachmentBinding));
  assert.deepEqual(attachmentReads(), [], 'Displaying attachment chips does not fetch the viewer or files');
  const getTabs = async () => (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()).filter(tab => tab.type === 'page');
  const originalTabIds = (await getTabs()).map(tab => tab.id);
  async function downloadFixture(card, binding, filename, expected = Buffer.from(binding), label = binding) {
    const downloadPath = join(profile, `download-${label}`);
    await mkdir(downloadPath);
    await client.send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath});
    await nativeClick(`${card} a.attachment[href="${attachmentRoute}/${binding}"]`);
    assert.deepEqual(await until('native attachment download', () => readFile(join(downloadPath, filename))
      .catch(error => { if (error.code !== 'ENOENT') throw error; })), expected);
    assert.deepEqual(await readdir(downloadPath), [filename]);
  }
  async function nativeClick(selector) {
    const target = element(selector);
    const {x, y} = await until(`stable and unobstructed native click target: ${selector}`, async () => {
      const point = await evaluate(`(async () => {
        const el = ${target};
        if (!el?.getClientRects().length) return null;
        const read = () => {
          if (!el.isConnected || ${target} !== el) return null;
          const {x: left, y: top, width, height} = el.getBoundingClientRect();
          const x = left + width / 2, y = top + height / 2;
          if (!width || !height || !el.contains(document.elementFromPoint(x, y))) return null;
          return {x, y, width, height, viewportWidth: innerWidth, viewportHeight: innerHeight};
        };
        el.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
        const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
        await frame();
        const first = read();
        await frame();
        const second = read();
        return first && JSON.stringify(first) === JSON.stringify(second) ? second : null;
      })()`, true);
      if (!point) return false;
      await client.send('Input.dispatchMouseEvent', {type: 'mouseMoved', x: point.x, y: point.y});
      // Moving the real pointer can itself change the hit target. Never press a
      // stale coordinate over the folder sidebar.
      return await evaluate(`(() => {
        const el = ${target};
        if (!el) return false;
        const {x, y, width, height, viewportWidth, viewportHeight} = ${JSON.stringify(point)};
        const r = el.getBoundingClientRect();
        return innerWidth === viewportWidth && innerHeight === viewportHeight &&
          r.width === width && r.height === height && r.x + width / 2 === x && r.y + height / 2 === y &&
          el.contains(document.elementFromPoint(x, y));
      })()`) && point;
    });
    await client.send('Input.dispatchMouseEvent', {type: 'mousePressed', x, y, button: 'left', clickCount: 1});
    await client.send('Input.dispatchMouseEvent', {type: 'mouseReleased', x, y, button: 'left', clickCount: 1});
  }
  const downloads = [[0, 'same.pdf'], [1, 'same.pdf'], [12, 'section.docx']];
  for (const [index, filename] of downloads) {
    const binding = `${attachmentBinding}-${index}`;
    await downloadFixture(titleCard, binding, filename, index === 0 ? nativeBytes : Buffer.from(binding));
  }
  assert.deepEqual(attachmentReads(), downloads.map(([index]) => `${attachmentRoute}/${attachmentBinding}-${index}`));
  assert.deepEqual((await getTabs()).map(tab => tab.id), originalTabIds, 'Click does not open a viewer tab');
  assert.equal(await evaluate('location.href'), `${origin}/`, 'Server attachment response leaves the workspace open');

  manifestFailure = true;
  await click(manifestButton);
  await until('per-card manifest error is retryable', () => evaluate(`${element(manifestStatus)}?.textContent.includes('Попробуйте ещё раз')`));
  assert.deepEqual(await attachmentChips(2), []);
  manifestFailure = false;
  let releaseManifest;
  holdManifest = new Promise(resolve => { releaseManifest = resolve; });
  manifestBinding = 'refreshed-manifest';
  detailTitle = 'Start discovery with the mixed manifest';
  sendSync();
  await until('mixed manifest fixture is active', () => readerTitleIs(detailTitle));
  await click(manifestButton);
  await until('explicit manifest request is pending', () => attachmentReads().at(-1)?.endsWith('/refreshed-manifest'));
  assert.equal(await evaluate(`${element(manifestButton)}.getAttribute('aria-disabled')`), 'true');
  const beforeQuiet = attachmentReads();
  manifestBinding = 'rotated-manifest';
  detailTitle = 'Updated thread while waiting for the attachment list';
  sendSync();
  await until('quiet detail refresh rotates the pending manifest token', () => readerTitleIs(detailTitle));
  assert.equal(await evaluate(`${element(manifestButton)}.getAttribute('aria-disabled')`), 'true');
  assert.deepEqual(attachmentReads(), beforeQuiet, 'SSE must not fetch any attachment or manifest');
  releaseManifest();
  holdManifest = undefined;
  await present(`${manifestCard} a.attachment`);
  const mixedChips = [
    chip('refreshed-manifest.docx', `${attachmentRoute}/refreshed-manifest-part`),
    chip('refreshed-manifest.docx Файл слишком большой для скачивания.'),
    chip('empty.txt Пустой файл.'),
    chip('unsupported.docx Кодировка вложения не поддерживается.'),
  ];
  assert.deepEqual(await attachmentChips(2), mixedChips,
    'A pending discovery survives same-context token churn; only available parts keep a link');
  manifestBinding = 'rotated-again';
  detailTitle = 'Updated thread after expanding the attachment list';
  sendSync();
  await until('quiet detail refresh rotates the expanded manifest token', () => readerTitleIs(detailTitle));
  assert.deepEqual(await attachmentChips(2), mixedChips, 'The already expanded list survives SSE token renewal');
  assert.deepEqual(attachmentReads(), beforeQuiet, 'SSE does not rediscover an expanded list');
  assert.equal(await evaluate(`${element(manifestStatus)}?.textContent`), 'Найдено вложений: 4.');
  assert.deepEqual(await attachmentChips(0), liveChips(attachmentBinding));
  assert.equal(await evaluate(`${element(titleImageFrame)} === window.titleFixtureFrame`), true);
  assert(!attachmentReads().includes(`${attachmentRoute}/refreshed-manifest-part`), 'Discovery does not fetch the file itself');
  const desktopSize = await evaluate('[innerWidth, innerHeight]');
  await click('[data-pane-target="reader"]');
  await client.send('Emulation.setDeviceMetricsOverride', {width: 390, height: 900, deviceScaleFactor: 1, mobile: false});
  await until('narrow reader viewport applied', () => evaluate(
    `innerWidth === 390 && matchMedia('(max-width: 700px)').matches && document.body.dataset.pane === 'reader'`));
  assert.equal(await evaluate(`[...document.querySelectorAll('${manifestCard} .attachment small')]
    .filter(reason => reason.getClientRects().length).length`), 3, 'Unavailable reasons remain visible in the narrow reader');
  await client.send('Emulation.clearDeviceMetricsOverride');
  const manifestLink = `${manifestCard}[open] a.attachment[href="${attachmentRoute}/refreshed-manifest-part"]`;
  await until('desktop viewport restored with the selected reader and expanded manifest', async () =>
    await evaluate(`innerWidth === ${desktopSize[0]} && innerHeight === ${desktopSize[1]} &&
      matchMedia('(min-width: 1001px)').matches &&
      ${element('.sidebar')}?.getClientRects().length > 0 &&
      ${element(`${titleRow}[aria-pressed="true"]`)} !== null &&
      ${element(manifestLink)}?.getClientRects().length > 0`) &&
    await readerTitleIs(detailTitle) && await evaluate(`${element(manifestStatus)}?.textContent === 'Найдено вложений: 4.'`));
  assert.deepEqual(await attachmentChips(2), mixedChips, 'Responsive layout keeps the expanded manifest unchanged');
  const beforePointerDownload = journal.length;
  await downloadFixture(manifestCard, 'refreshed-manifest-part', 'refreshed-manifest.docx', nativeBytes);
  assert.deepEqual(journal.slice(beforePointerDownload).map(entry => entry.pathname),
    [`${attachmentRoute}/refreshed-manifest-part`], 'The native click only requests the file, not a different folder');
  assert(await readerTitleIs(detailTitle), 'Native download stays in the selected reader');

  // Jump wall time only. No five-minute sleeps or scheduled renewal is needed.
  const staleBinding = `${attachmentBinding}-0`;
  const exactRefresh = (path, uid, validity) => ({
    method: 'GET', pathname: `${attachmentRoute}/refresh`, path, live: false, uid, validity,
  });
  const readRefreshes = () => journal.filter(entry => entry.pathname === `${attachmentRoute}/refresh`);
  const expectedDirect = exactRefresh(inbox, '11', '310');
  const expectedManifest = exactRefresh(reviewed, '12', '421');
  const firstLiveLink = `${titleCard} a.attachment[href="${attachmentRoute}/${staleBinding}"]`;
  const actionStart = journal.length;
  await evaluate('window.fixtureRealNow = Date.now; Date.now = () => window.fixtureRealNow() + 310000');
  fixtureClockOffset = 310;
  assert.deepEqual(readRefreshes(), []);
  let beforeClick = attachmentReads().length;
  refreshCase = 'section-version';
  await nativeClick(`${manifestCard} a.attachment`);
  await until('reject a changed section version', () => evaluate(
    `${element(manifestStatus)}?.textContent.includes('Не удалось обновить ссылку')`));
  assert.deepEqual(attachmentReads().slice(beforeClick), [
    `${attachmentRoute}/refresh`, `${attachmentRoute}/manifest/renewed-manifest`,
  ]);
  refreshCase = undefined;
  beforeClick = attachmentReads().length;
  await downloadFixture(manifestCard, 'refreshed-manifest-part', 'refreshed-manifest.docx', nativeBytes, 'renewed-section');
  assert.deepEqual(attachmentReads().slice(beforeClick), [
    `${attachmentRoute}/refresh`, `${attachmentRoute}/manifest/renewed-manifest`, `${attachmentRoute}/renewed-manifest-part`,
  ]);
  assert.deepEqual(readRefreshes(), [expectedManifest, expectedManifest],
    'Section renewal uses the card’s Reviewed UID and epoch, not INBOX aliases');

  for (const variant of ['context', 'ordinal', 'version']) {
    refreshCase = variant;
    beforeClick = attachmentReads().length;
    await nativeClick(firstLiveLink);
    await until(`reject a refreshed ${variant} mismatch`, () => evaluate(
      `${element(`${titleCard} [data-attachment-status]`)}?.textContent.includes('Не удалось обновить ссылку')`));
    assert.deepEqual(attachmentReads().slice(beforeClick), [`${attachmentRoute}/refresh`]);
  }
  refreshCase = undefined;
  let releaseRefresh;
  holdAttachmentRefresh = new Promise(resolve => { releaseRefresh = resolve; });
  beforeClick = attachmentReads().length;
  await nativeClick(firstLiveLink);
  await until('direct renewal in flight before collapsing the card', () => attachmentReads().length > beforeClick);
  await nativeClick(`${titleCard} > summary`);
  await until('card is closed', () => evaluate(`!${element(titleCard)}.open`));
  await until('Chromium aborts the exact refresh when the card closes', () => canceledAttachmentRefreshes === 1);
  releaseRefresh();
  holdAttachmentRefresh = undefined;
  // Reopen explicitly; canceled response cannot launch a download.
  await nativeClick(`${titleCard} > summary`);
  await present(firstLiveLink);
  await downloadFixture(titleCard, staleBinding, 'same.pdf', nativeBytes, 'renewed-direct');
  assert.deepEqual(attachmentReads().slice(beforeClick), [
    `${attachmentRoute}/refresh`, `${attachmentRoute}/refresh`, `${attachmentRoute}/renewed-pdf`,
  ]);
  assert.deepEqual(readRefreshes(), [expectedManifest, expectedManifest, ...Array(5).fill(expectedDirect)]);
  assert(!journal.slice(actionStart).some(entry => entry.pathname === '/api/workspace/folders/messages'),
    'Renewing a part never reloads the conversation');
  assert.deepEqual((await getTabs()).map(tab => tab.id), originalTabIds);
  assert.equal(await evaluate('location.href'), `${origin}/`);
  manifestBinding = 'empty-manifest';
  detailTitle = 'Updated empty attachment list';
  sendSync();
  await until('empty manifest fixture in current card', () => readerTitleIs(detailTitle));
  await click(manifestButton);
  await until('empty manifest status', () => evaluate(`${element(manifestStatus)}?.textContent === 'Вложений нет.'`));
  assert.deepEqual(await attachmentChips(2), []);
  await present(`${titleRow}[draggable="true"]`);
  assert.equal(posts().length, 0);
  await unloadWorkspace();
  inboxCount = undefined;
  detailTitle = undefined;
  attachmentBinding = manifestBinding = undefined;
  fixtureClockOffset = 0;
  fastBrowserClock = false;

  complete = true;
  await loadWorkspace();
  await drag(draggable, '[data-agent-folder="7"]');
  assert.equal(posts().length, 0, 'A virtual drop must not request a preview');
  await openChecklist();
  const eligibleRows = ['receive-a', 'receive-b', 'receive-c'];
  assert.equal(await evaluate("document.querySelectorAll('#moveWholeThread').length"), 1,
    'Selection and clearing share one control');
  assert.equal(await evaluate(`!!${element('#clearMoveRows')}`), false, 'There is no separate clear button');
  assert(await bulkAvailable(), 'A complete preview offers select-all');
  await click('#moveOne');
  assert.deepEqual(await checkedRows(), ['receive-a'], 'A legacy IMAP preview has no anchor flag');
  await clickCheckbox('receive-a');
  assert.deepEqual(await checkedRows(), ['receive-a'], 'A second click keeps the single choice selected');
  await clickCheckbox('receive-b');
  assert.deepEqual(await checkedRows(), ['receive-b'], 'Single-letter selection replaces the previous choice');
  assert.equal(confirms().length, 0, 'Choosing a mode or a letter must not move anything');
  await click(bulkToggle);
  assert.deepEqual(await checkedRows(), eligibleRows, 'Select-all excludes Sent without opt-in and blocked rows');
  assert(await bulkAvailable(), 'The same control can clear the selection');
  await click(bulkToggle);
  assert.deepEqual(await checkedRows(), [], 'Clicking again clears all checks');
  assert.equal(await disabled(confirm), true, 'Clearing disables confirmation');
  await clickCheckbox('receive-b');
  assert.deepEqual(await checkedRows(), ['receive-b'], 'Start with a manual partial selection');
  await click(bulkToggle);
  assert.deepEqual(await checkedRows(), eligibleRows, 'A partial selection must be completed, not cleared');
  await click(includeSent);
  assert.equal(await checkboxDisabled('sent-a'), false);
  assert.deepEqual(await checkedRows(), ['receive-a', 'receive-b', 'receive-c'], 'Opt-in is not selection');
  await clickCheckbox('sent-a');
  assert.deepEqual(await checkedRows(), ['receive-a', 'receive-b', 'receive-c', 'sent-a']);
  await click(includeSent);
  assert.equal(await checkboxDisabled('sent-a'), true);
  assert.deepEqual(await checkedRows(), ['receive-a', 'receive-b', 'receive-c'], 'Disabling Sent clears only Sent checks');
  await click(includeSent);
  assert.equal(await checkboxChecked('sent-a'), false, 'Re-enabling Sent must not restore old checks');
  await click(bulkToggle);
  assert.deepEqual(await checkedRows(), [...eligibleRows, 'sent-a', 'sent-b'], 'Opted-in Sent rows count as eligible');
  await click(cancel);
  await until('checklist closes on cancel', async () => !await visible(dialog));
  assert.deepEqual(posts().map(r => r.pathname), [previewRoute], 'Cancelling must not submit a confirmation');
  assert.equal(moved.size, 0);
  // Reopen without reloading; options and all selections are per operation.
  await openChecklist();
  await click(cancel);
  await until('reopened checklist closes on cancel', async () => !await visible(dialog));
  assert.deepEqual(posts().map(r => r.pathname), [previewRoute, previewRoute]);
  await unloadWorkspace();

  complete = false;
  for (const unknown of [false, true]) {
    journal.length = 0;
    moved.clear();
    failRead = !unknown;
    uncertain = unknown;
    await loadWorkspace();
    await watchOrderWarnings();
    moveReadOrder = true;
    const preview = await openChecklist();
    assert(!await bulkAvailable(), 'An empty incomplete preview must not offer select-all');
    if (!unknown) {
      await clickCheckbox('receive-b');
      assert.deepEqual(await checkedRows(), ['receive-b']);
      assert(await bulkAvailable(), 'An incomplete preview offers clear after a manual check');
      await click(bulkToggle);
      assert.deepEqual(await checkedRows(), [], 'The incomplete preview clears rather than selecting more rows');
      assert.equal(await disabled(confirm), true, 'Clearing disables confirmation');
      assert(!await bulkAvailable(), 'Clearing must not enable select-all in an incomplete preview');
    }
    await click(includeSent);
    assert.deepEqual(await checkedRows(), []);
    for (const id of selectedRows) await clickCheckbox(id);
    assert.deepEqual(await checkedRows(), selectedRows);
    assert.equal(await disabled(confirm), false, 'Identified rows can be moved from an incomplete preview');
    assert.equal(confirms().length, 0, 'Checking rows does not commit a move');
    const confirmationGate = Promise.withResolvers();
    const readGate = Promise.withResolvers();
    const affected = [inbox, reviewed, sent, destination];
    holdConfirmation = confirmationGate.promise;
    holdMoveReads = {paths: new Set(affected), promise: readGate.promise};
    const afterConfirm = () => lists().filter(r => journal.indexOf(r) > journal.indexOf(confirms()[0]));
    try {
      await click(confirm);
      await until('held confirmation', () => confirms().some(r => r.body));
      assert(await visible(dialog), 'Confirmation dialog still shows progress before an answer');
      assert(!await visible(movePanel), 'No result before the confirm response');
      assert.deepEqual(afterConfirm(), [], 'Rereads do not begin before confirmation responds');
      confirmationGate.resolve();
      await until('all affected live lists are held after confirmation', () =>
        affected.every(path => afterConfirm().some(r => r.path === path && r.method === 'GET' && r.heldMoveRead)));
      assert.equal(afterConfirm()[0].path, inbox, 'The visible page is requested before inactive folders');
      await present(moveDismiss);
      await toastStyle(movePanel, unknown ? 'warning' : 'success');
      assert.match(await noticeText(), unknown ? /Filed.*Результат неизвестен: 3/ : /Filed.*Перенесено: 3/);
      assert(await visible('#moveResultDetails'), 'Per-message results are available while reads are held');
      assert.match(await evaluate(`${element('#moveResultList')}.textContent`),
        unknown ? /Результат неизвестен: Move this receipt/ : /Перенесено: Move this receipt/);
      assert(afterConfirm().every(r => !r.releasedMoveRead), 'The painted outcome precedes every folder response');
    } finally {
      confirmationGate.resolve();
      readGate.resolve();
      holdConfirmation = holdMoveReads = undefined;
    }
    assert.deepEqual(posts().map(r => r.pathname), [previewRoute, confirmRoute]);
    const body = confirms()[0].body;
    assert.deepEqual({...body, selected_row_ids: [...body.selected_row_ids].sort()}, {
      preview_id: preview.previewId, selected_row_ids: selectedRows.map(wireId).sort(), include_sent: true,
    });
    if (!unknown) {
      const retry = '#retryMoveReads:not([hidden]):enabled';
      await present(retry);
      assert.match(await evaluate(`${element('#moveNoticeText')}.textContent`), /Перенесено: 3/);
      await toastStyle(movePanel, 'warning');
      const beforeRetry = journal.length;
      await click(retry);
      await rowText('Remaining fixture');
      assert.deepEqual(journal.slice(beforeRetry).filter(r => r.pathname.endsWith('/folders/threads'))
        .map(r => [r.method, r.path, r.live]), [['GET', inbox, true]]);
    } else {
      await rowText('Remaining fixture');
      assert.match(await evaluate(`${element('#moveNoticeText')}.textContent`), /Результат неизвестен: 3.*не повторяй перенос/);
      await toastStyle(movePanel, 'warning');
    }
    assert.equal(await orderWarnings(), 0, 'Post-MOVE reads never show the folder opening warning');
    moveReadOrder = false;
    assert.equal(confirms().length, 1, 'A failed read or uncertain response must not retry a confirmation');
    const beforeReload = journal.length;
    await client.send('Page.reload', {ignoreCache: true});
    await until('fresh inbox after reload', () => lists().some(r => journal.indexOf(r) >= beforeReload && r.path === inbox && r.live));
    await rowText('Remaining fixture');
    await click(target);
    await rowText('Moved fixture');
    assert(afterConfirm().every(r => r.live),
      'Affected folders must not revert to the stale archive');
    assert.deepEqual(posts().map(r => r.pathname), [previewRoute, confirmRoute], 'Read/reload must not repeat either POST');
    await unloadWorkspace();
  }

  // SSE takes ownership while the MOVE list is pending and its refresh fails.
  // The detached GET can still see the updated mailbox, but cannot update the visible list.
  journal.length = 0;
  moved.clear();
  uncertain = failRead = false;
  const ownershipGate = Promise.withResolvers();
  moveOwnershipCase = {promise: ownershipGate.promise};
  try {
    await loadWorkspace();
    await until('SSE connection ready for ownership test', () => events.size > 0);
    await openChecklist();
    await clickCheckbox('receive-a');
    await click(confirm);
    await until('original MOVE list request held', () => lists().some(r => r.moveOwner === 'original'));
    sendSync();
    await until('SSE owner failed and detached GET succeeded', () =>
      lists().some(r => r.moveOwner === 'reconcile') &&
      lists().some(r => r.moveOwner === 'detached' && r.responseStatus === 200));
    ownershipGate.resolve();
    await until('quiet list failure rendered', () => evaluate(
      `${element('#catalogNote')}.textContent.includes('Не удалось обновить список веток')`));
    await rowText('Original fixture thread');
    const retry = '#retryMoveReads:not([hidden]):enabled';
    await present(retry);
    await toastStyle(movePanel, 'warning');
    assert.match(await noticeText(), /Перенесено: 1.*Не удалось обновить/);
    assert.doesNotMatch(await noticeText(), /Серверные папки обновлены/);
    const beforeRetry = journal.length;
    moveOwnershipCase = undefined;
    await click(retry);
    await rowText('Remaining fixture');
    await until('retry reports fresh rendered list', async () => /Серверные папки обновлены/.test(await noticeText()));
    assert.deepEqual(journal.slice(beforeRetry).filter(r => r.pathname.endsWith('/folders/threads'))
      .map(r => [r.method, r.path, r.live]), [['GET', inbox, true]]);
    assert.deepEqual(posts().map(r => r.pathname), [previewRoute, confirmRoute]);
  } finally {
    ownershipGate.resolve();
    moveOwnershipCase = undefined;
    await unloadWorkspace();
  }

  journal.length = 0;
  moved.clear();
  uncertain = failRead = false;
  const cards = '#reader details.message[data-mail-index]';
  const cardHeader = async id => {
    const subject = fixtures.find(([key]) => key === id)[3];
    const index = await until(`reader header for ${id}`, () => evaluate(
      `[...document.querySelectorAll(${JSON.stringify(cards)})].find(card =>
        card.querySelector(':scope > summary strong')?.textContent === ${JSON.stringify(subject)}
      )?.dataset.mailIndex`));
    return `${cards}[data-mail-index="${index}"] > summary`;
  };
  async function watchForDialogs() {
    await evaluate(`(() => {
      window.cardDialogMutations = 0;
      new MutationObserver(records => {
        for (const record of records) {
          if (record.type === 'attributes' && record.target.tagName === 'DIALOG') window.cardDialogMutations++;
          for (const node of record.addedNodes) {
            if (node.matches?.('dialog[open]') || node.querySelector?.('dialog[open]')) window.cardDialogMutations++;
          }
        }
      }).observe(document.body, {subtree:true, childList:true, attributes:true, attributeFilter:['open']});
    })()`);
    await assertNoDialog();
  }
  async function assertNoDialog() {
    assert.deepEqual(await evaluate('[document.querySelectorAll("dialog[open]").length, window.cardDialogMutations]'),
      [0, 0], 'A reader-header drop must never open a dialog, even briefly');
  }
  const dropCard = async (id, folderTarget = target) => drag(`${await cardHeader(id)} > .msg-heading`, folderTarget);
  const expectPreview = (entry, from, uid) => {
    assert.equal(entry.pathname, previewRoute);
    assert.deepEqual(entry.body, {scope: 'message', anchor: anchor(from, uid), destination_folder: destination});
  };
  const liveFolderReads = (requests, paths) => paths.every(path => requests.some(r =>
    r.method === 'GET' && r.pathname.endsWith('/folders/threads') && r.path === path && r.live));
  moveEnabled = false;
  await client.send('Page.navigate', {url: origin});
  await rowText('Original fixture thread');
  await click('#rows [data-thread]');
  const disabledHeader = await cardHeader('receive-a');
  assert.equal(await evaluate(`${element(disabledHeader)}.draggable`), false);
  assert.equal(await visible(`${disabledHeader} ~ [data-move-hint]`), false);
  await unloadWorkspace();
  moveEnabled = true;
  await loadWorkspace();
  await watchForDialogs();
  await click(draggable);
  const inbound = await cardHeader('receive-c');
  const posted = await cardHeader('sent-a');
  const protectedHeader = await cardHeader('trash-a');
  assert(journal.some(r => r.pathname.endsWith('/folders/messages') && r.path === inbox && r.live),
    'Cards come from an explicit live detail read');
  await present(`${inbound}[draggable="true"]`);
  await present(`${posted}[draggable="true"]`);
  const unconfirmedHeader = await cardHeader('receive-b');
  for (const [header, reason] of [
    [protectedHeader, 'Письма из этой папки защищены от переноса.'],
    [unconfirmedHeader, 'Расположение письма на сервере не подтверждено.'],
  ]) {
    const hint = `${header} ~ [data-move-hint]`;
    assert.equal(await evaluate(`${element(header)}.draggable`), false);
    assert.equal(await visible(hint), false);
    for (let i = 0; i < 2; i++) {
      await click(header);
      assert(await visible(`${hint} dd`));
      assert.deepEqual(await evaluate(`[...document.querySelectorAll('${hint} dd')].map(node => node.textContent)`), [reason]);
      await click(header);
    }
  }
  await click(inbound);
  assert.equal(await visible(`${inbound} ~ [data-move-hint]`), false);
  await click(inbound);
  await client.send('Emulation.setDeviceMetricsOverride', {width: 390, height: 900, deviceScaleFactor: 1, mobile: false});
  await click('[data-pane-target="reader"]');
  for (const [header, reason] of [
    [inbound, 'Для перетаскивания расширьте окно.'],
    [protectedHeader, 'Письма из этой папки защищены от переноса.'],
    [unconfirmedHeader, 'Расположение письма на сервере не подтверждено.'],
  ]) {
    await click(header);
    const detail = `${header} ~ [data-move-hint] dd`;
    await until(`narrow card: ${reason}`, async () => await visible(detail) &&
      await evaluate(`${element(detail)}.textContent === ${JSON.stringify(reason)}`));
    assert.equal(await evaluate(`${element(header)}.draggable`), false);
    await click(header);
  }
  await client.send('Emulation.clearDeviceMetricsOverride');
  await present(`${inbound}[draggable="true"]`);
  const mediaButton = `${cards}[open] [data-mail-action="media"]`;
  await present(mediaButton);
  const activeBeforeDrag = await activeSender();
  assert(activeBeforeDrag);
  await drag(mediaButton, target);
  await dropCard('trash-a');
  await dropCard('filed-a');
  await assertNoDialog();
  assert.deepEqual(posts(), [], 'Controls, protected sources and same-folder drops must not write');
  assert.equal(await activeSender(), activeBeforeDrag, 'Dragging preserves the current reading selection');

  for (const scenario of ['protected', 'error', 'stale', 'expired', 'multirow', 'wrong source', 'unexpected Sent']) {
    const before = posts().length;
    cardPreviewCase = scenario;
    await dropCard('receive-a');
    await assertNoDialog();
    await until(`${scenario} reader preview`, () => posts().length > before);
    await present(moveDismiss);
    const requests = posts().slice(before);
    assert.deepEqual(requests.map(r => r.pathname), [previewRoute], `${scenario}: no confirmation or retry`);
    expectPreview(requests[0], inbox, 11);
    assert.deepEqual([...moved], []);
    await assertNoDialog();
    const beforeDismiss = journal.length;
    await click(moveDismiss);
    assert.deepEqual(journal.slice(beforeDismiss), [], 'Dismissing a result does not send a request');
  }
  cardPreviewCase = undefined;

  // A folder change invalidates the pending move even though the original card stays visible.
  const beforeNavigation = posts().length;
  const gate = Promise.withResolvers();
  let progressStyle;
  holdCardPreview = gate.promise;
  try {
    await dropCard('receive-c');
    await until('held reader preview', () => posts().length > beforeNavigation && posts().at(-1).body);
    progressStyle = await toastStyle(movePanel, 'progress');
    assert.match(await noticeText(), /Filed/);
    await assertNoDialog();
    await click(target);
    await rowText('Previously filed fixture');
    assert(await evaluate(`!!${element(inbound)}`), 'Folder navigation retains the original live card');
  } finally {
    gate.resolve();
    holdCardPreview = undefined;
  }
  await present(draggable);
  const abandoned = posts().slice(beforeNavigation);
  assert.deepEqual(abandoned.map(r => r.pathname), [previewRoute], 'The original card must still be current at confirm');
  expectPreview(abandoned[0], reviewed, 12);
  assert.deepEqual([...moved], []);
  await assertNoDialog();
  await click('[data-server-folder][title="INBOX"]');
  await rowText('Original fixture thread');
  await present(draggable);
  await click(draggable);

  async function directCardMove(id, from, uid, include_sent, whilePreviewing) {
    const before = journal.length;
    await dropCard(id);
    await assertNoDialog();
    if (whilePreviewing) await whilePreviewing(before);
    await until(`live refresh of ${from}, ${destination} and the current reader folder`, () => {
      const after = journal.slice(before);
      const commit = after.findIndex(r => r.pathname === confirmRoute);
      return commit >= 0 && liveFolderReads(after.slice(commit + 1), [from, destination, inbox]);
    });
    await until('direct MOVE rereads complete', async () => /Серверные папки обновлены/.test(await noticeText()));
    const requests = journal.slice(before).filter(r => r.method === 'POST');
    assert.deepEqual(requests.map(r => r.pathname), [previewRoute, confirmRoute]);
    expectPreview(requests[0], from, uid);
    assert.deepEqual(requests[1].body,
      {preview_id: requests[0].previewId, selected_row_ids: [wireId(id)], include_sent});
    await assertNoDialog();
    const notice = await evaluate(`${element('#moveNoticeText')}.textContent`);
    if (uncertain) {
      assert.match(notice, /Результат неизвестен: 1.*не повторяй перенос/);
    } else {
      assert.match(notice, /Перенесено: 1.*Серверные папки обновлены/);
      await until('reader reflects the moved card’s new location', async () => {
        const header = await cardHeader(id);
        return evaluate(`${element(header)}.querySelector('.msg-role').textContent.includes('Filed')`);
      });
    }
  }

  const sidebarGate = Promise.withResolvers();
  const cardGate = Promise.withResolvers();
  holdSidebarUnread = sidebarGate.promise;
  try {
    const beforeCatalog = journal.length;
    await click('#refreshCatalog');
    await until('sidebar unread enrichment held', () => journal.slice(beforeCatalog).some(r =>
      r.pathname === '/api/workspace/folders' && r.unread === 'full'));
    await evaluate(`window.moveTargetBeforeUnread = ${element(target)};`);
    assert.equal(await visible(`${target} .counter`), false);
    holdCardPreview = cardGate.promise;
    await directCardMove('receive-c', reviewed, 12, false, async before => {
      await until('direct card preview still held', () => journal.slice(before).some(r =>
        r.pathname === previewRoute && r.body?.scope === 'message'));
      assert(journal.slice(before).every(r => r.pathname !== confirmRoute));
      sidebarGate.resolve();
      await until('sidebar enrichment updates destination badge in place', () =>
        evaluate(`${element(`${target} .counter`)}?.textContent === '4'`));
      assert(await evaluate(`window.moveTargetBeforeUnread === ${element(target)}`));
      assert(journal.slice(before).every(r => r.pathname !== confirmRoute));
      cardGate.resolve();
    });
  } finally {
    holdSidebarUnread = holdCardPreview = undefined;
    sidebarGate.resolve();
    cardGate.resolve();
  }
  await toastStyle(movePanel, 'success');
  assert.deepEqual([...moved], ['receive-c']);
  await rowText('Original fixture thread');
  assert.match(await evaluate(`${element(await cardHeader('sent-a'))}.querySelector('.msg-role').textContent`), /Sent/);

  await directCardMove('sent-a', sent, 31, true);
  assert.deepEqual([...moved], ['receive-c', 'sent-a']);
  assert.match(await evaluate(`${element(await cardHeader('sent-b'))}.querySelector('.msg-role').textContent`), /Sent/);

  await click(target);
  await rowText('Moved fixture');
  await click(draggable);
  await cardHeader('receive-c');
  await cardHeader('sent-a');
  assert.equal(await evaluate(`${element('#reader')}.textContent.includes('Keep sent reply')`), false);
  await assertNoDialog();
  await click('[data-server-folder][title="INBOX"]');
  await rowText('Original fixture thread');
  await present(draggable);
  await openChecklist(); // A deliberate Sent-card drop must not carry forward the thread's opt-in.
  assert(await evaluate('window.cardDialogMutations > 0'), 'The observer detects the real thread dialog');
  await click(cancel);
  await until('thread checklist closes', async () => !await visible(dialog));

  await unloadWorkspace();
  journal.length = 0;
  moved.clear();
  uncertain = true;
  await loadWorkspace();
  await watchForDialogs();
  await click(draggable);
  await directCardMove('receive-c', reviewed, 12, false);
  assert.deepEqual([...moved], [], 'Uncertain fixture leaves the original physical location unchanged');
  for (const reload of [false, true]) {
    if (reload) {
      const beforeReload = journal.length;
      await client.send('Page.reload', {ignoreCache: true});
      await until('fresh inbox after uncertain card confirmation', () =>
        liveFolderReads(journal.slice(beforeReload), [inbox]));
      await rowText('Original fixture thread');
      await present(draggable);
      await watchForDialogs();
      await click(draggable);
    }
    assert.equal(await evaluate(`${element(await cardHeader('receive-c'))}.draggable`), false,
      'Uncertainty prevents retrying the same physical source, including after reload');
    await dropCard('receive-c');
    await assertNoDialog();
    assert.deepEqual(posts().map(r => r.pathname), [previewRoute, confirmRoute],
      'Uncertain confirmation must not be retried automatically or by re-dragging the same card');
  }
  // Partial delivery is a warning, while a definitive preflight rejection is an error.
  const outcomes = {};
  for (const [scenario, severity, result] of [
    ['success', 'success', /Перенесено: 2/],
    ['partial', 'warning', /Перенесено: 1.*Не перенесено: 1/],
    ['rejected', 'error', /Папка назначения изменилась/],
  ]) {
    await unloadWorkspace();
    journal.length = 0;
    moved.clear();
    uncertain = false;
    confirmationCase = scenario;
    await loadWorkspace();
    await watchToastMotion();
    const baseline = await layout();
    await openChecklist();
    await clickCheckbox('receive-a');
    await clickCheckbox('receive-b');
    const readGate = Promise.withResolvers();
    holdMoveReads = {paths: new Set([inbox, destination]), promise: readGate.promise};
    const heldLists = () => lists().filter(r => r.heldMoveRead);
    try {
      await click(confirm);
      await until(`${scenario} folder GETs held`, () => heldLists().length === 2);
      await present(moveDismiss);
      const appeared = Date.now();
      const style = await toastStyle(movePanel, severity);
      assert.match(await noticeText(), /Filed/);
      assert.match(await noticeText(), result);
      assert(heldLists().every(r => !r.releasedMoveRead), `${scenario} is visible before either folder responds`);
      const expectedMoved = {success: ['receive-a', 'receive-b'], partial: ['receive-a'], rejected: []};
      assert.deepEqual([...moved], expectedMoved[scenario]);
      const box = await toastBox(movePanel);
      assertBottomRight(box);
      assert.deepEqual(await layout(), baseline, 'Desktop notice must not shift the header or content');
      await snapshotNotice(movePanel,severity);

      if (scenario === 'success') {
        await click('[data-server-folder][title="Reviewed"]');
        await rowText('Reviewed fixture');
      } else {
        holdMoveReads = undefined;
        readGate.resolve();
        await until('rereads complete', async () => /Серверные папки обновлены/.test(await noticeText()));
      }
      if (scenario === 'partial') {
        // An existing notice must not obscure a subsequent checklist, even on a small screen.
        await openChecklist();
        await clickCheckbox('receive-b');
        await assertDialogControls(confirm, cancel);
        await client.send('Emulation.setDeviceMetricsOverride', {width: 390, height: 650, deviceScaleFactor: 1, mobile: false});
        await until('mobile checklist viewport', () => evaluate('innerWidth === 390'));
        await assertDialogControls(confirm, cancel);
        await nativeClick(cancel);
        await until('mobile checklist canceled', async () => !await visible(dialog));
        await client.send('Emulation.clearDeviceMetricsOverride');
      }
      await expectToastGone(movePanel, box, baseline);
      const motion = await toastMotion();
      assert(motion.includes('notice-enter') && motion.includes('notice-leave'), `${scenario} flies in and out`);
      outcomes[severity] = {style, box, lifetime: Date.now() - appeared};
    } finally {
      holdMoveReads = undefined;
      readGate.resolve();
    }
    if (scenario === 'success') {
      await until('late folder responses released', () => heldLists().every(r => r.releasedMoveRead));
      await present(draggable); // MOVE is no longer pending.
      await rowText('Reviewed fixture');
      assert(!await visible(movePanel), 'A late successful refresh does not reopen a dismissed result');
    }
    assert.equal(confirms().length, 1);
  }
  assert(outcomes.error.lifetime > outcomes.success.lifetime, 'Errors linger longer than a successful result');

  // A real UI action outside MOVE uses the same overlay. Simulate a browser
  // that cannot remember image consent; the image frame is a local stub.
  confirmationCase = undefined;
  await click(draggable);
  await present(mediaButton);
  await click('[data-pane-target="reader"]');
  await client.send('Emulation.setDeviceMetricsOverride', {width: 390, height: 650, deviceScaleFactor: 1, mobile: false});
  await client.send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'reduce'}]});
  await until('mobile reader and reduced motion', () => evaluate(
    "innerWidth === 390 && matchMedia('(prefers-reduced-motion: reduce)').matches"));
  const mobileBaseline = await layout();
  await watchToastMotion();
  await click(mediaButton);
  await present('#mediaDialog[open]');
  await click('#alwaysLoadImages');
  await evaluate(`window.fixtureSetItem = Storage.prototype.setItem;
    Storage.prototype.setItem = function (...args) {
      if (this === localStorage) throw new Error('Synthetic storage unavailable');
      return window.fixtureSetItem.apply(this, args);
    }`);
  await click('#mediaDialog button[value="load"]');
  await until('image consent notice in the same overlay', () => evaluate(
    `${element(toastStackCard)}?.textContent.includes('Не удалось запомнить настройку')`));
  await evaluate('Storage.prototype.setItem = window.fixtureSetItem');
  const infoStyle = await toastStyle(toastStackCard, 'info');
  const mobileBox = await toastBox(toastStackCard);
  assertBottomRight(mobileBox);
  assert.deepEqual(mobileBox.shape, outcomes.error.box.shape, 'Move and unrelated events share the same card shape');
  assert.deepEqual(await layout(), mobileBaseline, 'Mobile notice must not shift the header or content');
  await snapshotNotice(toastStackCard,'phone');
  const mobileDismiss = `${toastStackCard} .notification-dismiss`;
  await evaluate(`${element(mobileDismiss)}.focus({preventScroll: true})`);
  assert(await evaluate(`document.activeElement === ${element(mobileDismiss)}`), 'Dismiss can receive focus');
  await delay(outcomes.success.lifetime + 250);
  assert(await visible(toastStackCard), 'A focused notification remains available past its usual lifetime');
  await evaluate(`${element(mobileDismiss)}.blur()`);
  await expectToastGone(toastStackCard, mobileBox, mobileBaseline);
  assert.deepEqual(await toastMotion(), [], 'Reduced-motion notices appear and close without animation');
  const styles = {info: infoStyle, ...Object.fromEntries(Object.entries(outcomes).map(([type, {style}]) => [type, style]))};
  for (const property of ['title', 'icon']) {
    assert.equal(new Set(Object.values(styles).map(style => style[property])).size, 4, `Each severity has a distinct ${property}`);
  }
  for (const [type, color] of Object.entries({
    info: 'rgb(159, 195, 255)', success: 'rgb(142, 214, 179)',
    warning: 'rgb(239, 197, 134)', error: 'rgb(255, 163, 167)',
  })) {
    assert.deepEqual(styles[type].colors, {title: color, glyph: color, accent: color}, `${type} palette`);
  }
  assert.notEqual(progressStyle.icon, outcomes.success.style.icon, 'Progress and completion use different glyphs');
  console.log('Workspace smoke passed: titles/counts, attachment renewal and downloads, thread/single-card MOVE, and responsive notifications.');
} catch (error) {
  if (client?.runtimeErrors.length) console.error(client.runtimeErrors.join('\n'));
  throw error;
} finally {
  client?.close();
  if (browser && browser.exitCode === null) {
    const stopped = once(browser, 'exit');
    browser.kill();
    await stopped;
  }
  server.closeAllConnections();
  server.close();
  await rm(profile, {recursive: true, force: true, maxRetries: 8, retryDelay: 150});
}
