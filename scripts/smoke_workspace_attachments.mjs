// node scripts/smoke_workspace_attachments.mjs [python] [chromium]  (Node 22+)
// Isolated FastAPI/SQLite and disposable Chromium; all mail and media are synthetic.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {cp, mkdir, mkdtemp, readdir, readFile, rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';

const root = fileURLToPath(new URL('..', import.meta.url));
const python = process.argv[2] ?? join(root, '.venv',
  process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const chromium = process.argv[3] ?? [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  process.env['ProgramFiles(x86)'] && join(process.env['ProgramFiles(x86)'], 'Microsoft/Edge/Application/msedge.exe'),
  '/usr/bin/chromium', '/usr/bin/google-chrome',
].find(path => path && existsSync(path));
assert(chromium, 'Pass a Chromium executable as the second argument');
const imageUrl = 'https://workspace-attachment-images.invalid/fixture.png';
const png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/qp0AAAAASUVORK5CYII=';

const seed = String.raw`
import re, socket, sys, time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile
sys.path.insert(0, sys.argv[1])

import uvicorn
from sqlalchemy import select
from src.api import workspace
from src.config import settings
from src.db import AsyncSessionLocal, Email
from src.db.archive_models import EmailMailbox
from src.mail import live_attachments
from src.mail.archive_workspace import FolderCoverage, account, workspace_archive
from src.mail.events import mail_events
from src.mail.folder_browse import BODY_LIMIT, FolderHeader
from src.mail.imap_client import IMAPClient
from src.main import app

now = datetime.now(UTC)
location = {"folder": "INBOX", "uid_validity": 314, "uid": 41}
sender = "fixture@example.test"
live_subject = "Live attachment fixture"
live_id = "<fixture@example.test>"
large_uid = 42
large_id = "<large-live@example.test>"
large_subject = "Truncated live document fixture"
large_body = "The live document body, before the hidden attachment"
docx_name = "live-report.docx"
docx_type = "vnd.openxmlformats-officedocument.wordprocessingml.document"
docx = BytesIO()
with ZipFile(docx, "w") as package:
    package.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
        <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
        <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
        </Types>""")
    package.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
        <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
        </Relationships>""")
    package.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
        <w:body><w:p><w:r><w:t>Synthetic document</w:t></w:r></w:p></w:body></w:document>""")
docx_bytes = docx.getvalue()
Path("expected.docx").write_bytes(docx_bytes)
message = EmailMessage(policy=policy.SMTP)
message["From"], message["To"] = sender, "live-doc@example.test"
message["Subject"], message["Message-ID"], message["Date"] = large_subject, large_id, format_datetime(now)
message.set_content(large_body)
# Unnamed inline data fills the preview without giving it a file to list.
message.add_attachment(b"x" * BODY_LIMIT, maintype="application", subtype="octet-stream",
                       disposition="inline")
message.add_attachment(docx_bytes, maintype="application",
                       subtype=docx_type, filename=docx_name)
large_raw = message.as_bytes()
assert large_raw.index(docx_name.encode()) >= BODY_LIMIT
alias = EmailMessage(policy=policy.SMTP)
alias["From"], alias["Subject"], alias["Message-ID"], alias["Date"] = sender, live_subject, live_id, format_datetime(now)
alias.set_content("Live-only message body")
alias.add_attachment(b"display only", maintype="application", subtype="octet-stream", filename="report.bin")
# A live label exists, but its unsupported transfer encoding cannot authorize
# downloading. The archive original at email 101 must not supply a substitute.
alias.get_payload()[-1].replace_header("Content-Transfer-Encoding", "x-fixture")
raw_by_uid = {location["uid"]: alias.as_bytes(), large_uid: large_raw}
cross_uid = 43
cross_subject = "Cross-folder attachment fixture"
cross_root = "<cross-root@example.test>"
cross_reply = "<cross-reply@example.test>"
cross_name = "cross-folder.bin"
cross_sender = "filed-reply@example.test"
later = now + timedelta(hours=1)
for folder_name, subject, msg_id, author, date, payloads in [
    ("INBOX", cross_subject, cross_root, sender, now, [b"inbox UID collision"]),
    ("Filed", "Re: " + cross_subject, cross_reply, cross_sender, later,
     [b"filed first part", b"filed second \x00\xff part"]),
]:
    cross = EmailMessage(policy=policy.SMTP)
    cross["From"], cross["Subject"], cross["Message-ID"], cross["Date"] = author, subject, msg_id, format_datetime(date)
    if folder_name == "Filed":
        cross["In-Reply-To"] = cross["References"] = cross_root
    cross.set_content(f"{folder_name} cross-folder fixture body")
    for payload in payloads:
        cross.add_attachment(payload, maintype="application", subtype="octet-stream", filename=cross_name)
    if folder_name == "INBOX":
        raw_by_uid[cross_uid] = cross.as_bytes()
    else:
        filed_raw = cross.as_bytes()
filed_header = FolderHeader(cross_uid, "Re: " + cross_subject, cross_sender, later, False,
                            cross_reply, (cross_reply, cross_root))
original_lifespan = app.router.lifespan_context

def original(recipient, payloads=()):
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = "Re: " + recipient.split("@")[0]
    message.set_content("Unchanged message body")
    for payload in payloads:
        message.add_attachment(payload, maintype="application", subtype="octet-stream",
                               filename="report.bin")
    raw = message.as_bytes()
    digest = sha256(raw).hexdigest()
    path = Path("mail-storage").resolve() / digest[:2] / (digest + ".eml")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return str(path)

@asynccontextmanager
async def seeded(app):
    async with original_lifespan(app):
        async with AsyncSessionLocal() as db:
            db.add_all([
                Email(id=101, message_id=live_id, sender=sender, received_at=now,
                      subject="Archive attachment fixture", body_text="Unchanged message body",
                      body_html='<p>Unchanged message body</p><img src="${imageUrl}" alt="Fixture image">',
                      raw_archive_path=original("initial@example.test")),
                Email(id=41, message_id="<decoy@example.test>", sender=sender, received_at=now,
                      subject="Unrelated UID collision",
                      raw_archive_path=original("decoy@example.test", [b"decoy bytes"])),
            ])
            await db.flush()
            db.add(EmailMailbox(email_id=101, last_seen_at=now, **location))
            await db.commit()
        yield

class FakeIMAP(IMAPClient):
    def __init__(self):
        super().__init__("unused.invalid", 993, "synthetic", "")
        self.client = self
        self.protocol = SimpleNamespace()

    @property
    def mailbox_epoch_revision(self):
        return 0  # The synthetic server has a stable epoch and no unsolicited updates.

    async def _list_folder_rows(self, *, special_use=False):
        return [b'LIST () "/" "INBOX"', b'LIST () "/" "Filed"']

    async def _discover_move_folder_rows(self):
        return True, await self._list_folder_rows()

    async def folder_unread_counts(self, folders):
        return {}

    async def examine(self, wire):
        assert wire in {'"INBOX"', '"Filed"'}
        self.selected = wire.strip('"')
        total = (1 + 2 * int(settings.imap_move_enabled)) if self.selected == location["folder"] else int(settings.imap_move_enabled)
        epoch = location["uid_validity"] if self.selected == location["folder"] else 731
        return SimpleNamespace(result="OK", lines=[
            f"{total} EXISTS".encode(), f'OK [UIDVALIDITY {epoch}] stable'.encode(),
            b"EXAMINE done",
        ])

    async def browse_folder_headers(self, total, offset):
        if self.selected != location["folder"] or offset >= total:
            return []
        rows = [FolderHeader(41, live_subject, sender, now, False, live_id, (live_id,))]
        if total == 3:
            rows.append(FolderHeader(large_uid, large_subject, sender, now, False, large_id, (large_id,)))
            rows.append(FolderHeader(cross_uid, cross_subject, sender, now, False, cross_root, (cross_root,)))
        return rows

    browse_received_headers = browse_folder_headers

    async def sender_headers(self, addresses):
        return [], False

    async def find_thread_headers(self, identifiers):
        if self.selected == "Filed" and cross_root in identifiers:
            return [filed_header], False
        return [], False

    async def browse_attachment_uids(self, uids):
        # The synthetic server above knows the MIME parts of each seeded message.
        return set(uids) & ({cross_uid} if self.selected == "Filed" else {41, large_uid, cross_uid})

    async def uid(self, command, uids, fields):
        uid = int(uids)
        assert command == "FETCH" and uid in raw_by_uid
        assert settings.imap_move_enabled or uid == location["uid"]
        if self.selected == "Filed":
            assert uid == cross_uid
            raw, seq = filed_raw, 1
        else:
            assert self.selected == location["folder"]
            raw, seq = raw_by_uid[uid], uid - location["uid"] + 1
        start = f'{seq} FETCH (UID {uid} '
        if match := re.search(r"BODY\.PEEK\[HEADER\.FIELDS \(([^)]+)\)\]<0\.(\d+)>", fields):
            names = set(match[1].lower().encode().split())
            headers = raw.split(b"\r\n\r\n", 1)[0].split(b"\r\n")
            data = b"\r\n".join(line for line in headers if line.partition(b":")[0].lower() in names) + b"\r\n\r\n"
            assert len(data) < int(match[2])
            start += f'FLAGS () INTERNALDATE "02-Jan-2026 08:00:00 +0000" BODY[HEADER.FIELDS ({match[1]})]<0> '
        else:
            match = re.search(r"BODY\.PEEK\[\]<0\.(\d+)>", fields)
            assert match and "RFC822.SIZE" in fields, fields
            limit = int(match[1])
            data = raw[:limit]
            if self.selected == "Filed":
                print("FILED MIME READ", flush=True)
            elif limit > BODY_LIMIT:
                assert uid == large_uid
                print("LARGE MIME READ", flush=True)
            start += f"RFC822.SIZE {len(raw)} BODY[]<0> "
        start += f"{{{len(data)}}}"
        return SimpleNamespace(result="OK", lines=[start.encode(), data, b")", b"FETCH done"])

@asynccontextmanager
async def fake_imap(*, timeout_seconds=20):
    yield FakeIMAP()

@app.post("/__smoke/original/{stage}", status_code=204)
async def update(stage: str):
    assert stage in {"added", "removed", "restored"}
    with_parts = stage != "removed"
    async with AsyncSessionLocal() as db:
        row = await db.get(Email, 101)
        row.raw_archive_path = original(f"{stage}@example.test",
                                       [b"first\x00part", b"second\xffpart"] if with_parts else [])
        row.attachments_metadata = [{"filename": "report.bin"}] * 2 if with_parts else []
        await db.commit()
    mail_events.changed()

@app.post("/__smoke/folders/archive", status_code=204)
async def enable_archived_folders():
    settings.imap_enabled = True
    settings.mail_sync_on_start = True
    settings.imap_move_enabled = True
    supports_move, folders = await FakeIMAP().discover_move_folders()
    # The completed scan contains the seeded INBOX original. The live server
    # also offers newer test messages for the later explicit IMAP reads.
    async with AsyncSessionLocal() as db:
        mailbox = await db.scalar(select(EmailMailbox).where(EmailMailbox.email_id == 101))
        coverage = {
            "INBOX": FolderCoverage.from_headers(mailbox.uid_validity, {mailbox.uid: SimpleNamespace(unread=not mailbox.is_read)}),
            "Filed": FolderCoverage.from_headers(731, {}),
        }
        await workspace_archive.publish(db, account(db, settings.mail_storage_path), workspace_archive.generation,
                                        folders, supports_move, coverage)
        assert workspace_archive.current(db) is not None

@app.post("/__smoke/attachment-clock/{mode}", status_code=204)
async def attachment_clock(mode: str):
    assert mode in {"once", "twice"}
    offset = 310 if mode == "once" else 620
    live_attachments.time = SimpleNamespace(time=lambda: time.time() + offset)

workspace.imap_session = fake_imap
app.router.lifespan_context = seeded
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    print(origin, flush=True)
    uvicorn.Server(uvicorn.Config(app, proxy_headers=False, access_log=False)).run(sockets=[listener])
`;

async function waitFor(label, probe) {
  const until = Date.now() + 10000;
  while (Date.now() < until) {
    const result = await probe();
    if (result) return result;
    await delay(40);
  }
  throw new Error(`Timed out: ${label}`);
}

async function connect(url) {
  const ws = new WebSocket(url);
  const pending = new Map();
  const events = new Map();
  let serial = 0;
  ws.addEventListener('message', ({data}) => {
    const reply = JSON.parse(data);
    if (reply.id) pending.get(reply.id)?.(reply);
    else events.get(reply.method)?.(reply.params);
  });
  await once(ws, 'open', {signal: AbortSignal.timeout(10000)});
  return {
    ws, events,
    send(method, params = {}) {
      const id = ++serial;
      return new Promise((resolve, reject) => {
        const timeout = setTimeout(() => {
          pending.delete(id);
          reject(new Error(`Timed out: ${method}`));
        }, 10000);
        pending.set(id, ({result, error}) => {
          clearTimeout(timeout);
          pending.delete(id);
          if (error) reject(new Error(`${method}: ${error.message}`));
          else resolve(result);
        });
        ws.send(JSON.stringify({id, method, params}));
      });
    },
  };
}

const preferredTemp = join(tmpdir(), 'opencode');
const work = await mkdtemp(join(existsSync(preferredTemp) ? preferredTemp : tmpdir(), 'workspace-attachments-'));
let backend, browser, cdp, backendLog = '', browserLog = '', phase = 'startup';
const q = selector => `document.querySelector(${JSON.stringify(selector)})`;
const card = '#reader [data-mail-index="0"]';
const frame = `${card} iframe[title="Fixture image"]`;
const links = `${card} a.attachment`;
const folderThread = '[data-thread="imap-41"]';
const largeThread = '[data-thread="imap-42"]';
const manifestButton = `${card} [data-mail-action="attachment-manifest"]`;
const attachmentStatus = `${card} [data-attachment-status]`;
const attachmentPath = '/api/workspace/folders/attachments';
const bodyPath = '/api/workspace/folders/message-body';
try {
  await cp(join(root, 'static'), join(work, 'static'), {recursive: true});
  await cp(join(root, 'design/mail-workspace.html'), join(work, 'design/mail-workspace.html'));
  const env = {
    ...Object.fromEntries(Object.entries(process.env)
      .filter(([key]) => /^(PATH|SYSTEMROOT|WINDIR|SYSTEMDRIVE|TEMP|TMP|HOME)$/i.test(key))),
    DATABASE_USE_POSTGRES: 'false', DATABASE_URL: 'sqlite+aiosqlite:///smoke.sqlite3',
    IMAP_ENABLED: 'false', IMAP_MOVE_ENABLED: 'false', MAIL_SYNC_ON_START: 'false', APP_AUTH_ENABLED: 'false',
  };
  backend = spawn(python, ['-c', seed, root], {cwd: work, env, stdio: ['ignore', 'pipe', 'pipe']});
  let stdout = '';
  backend.stdout.on('data', chunk => stdout += chunk);
  backend.stderr.on('data', chunk => backendLog += chunk);
  backend.on('error', error => backendLog += error);
  const origin = await waitFor('synthetic server address', () => stdout.match(/^http:\/\/127\.0\.0\.1:\d+/m)?.[0]);
  const request = async (path, method = 'GET', headers = {}) => {
    const response = await fetch(origin + path, {
      method, signal: AbortSignal.timeout(3000), headers: method === 'POST' ? {...headers, Origin: origin} : headers,
    });
    if (!response.ok) throw new Error(`${method} ${path}: ${response.status} ${await response.text()}`);
    return response.status === 204 ? undefined : await response.json();
  };
  await waitFor('synthetic server ready', () => fetch(`${origin}/health`, {signal: AbortSignal.timeout(500)})
    .then(response => response.ok, () => false));

  browser = spawn(chromium, [
    '--headless', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--disable-component-update', '--disable-sync', '--disable-site-isolation-trials',
    '--disable-features=IsolateSandboxedIframes', '--proxy-server=http://127.0.0.1:1',
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--remote-debugging-port=0',
    `--user-data-dir=${join(work, 'browser')}`, '--window-size=1400,1000', 'about:blank',
  ], {stdio: ['ignore', 'ignore', 'pipe']});
  browser.stderr.on('data', chunk => browserLog += chunk);
  browser.on('error', error => browserLog += error);
  const debugPort = await waitFor('Chromium DevTools port', () => readFile(join(work, 'browser/DevToolsActivePort'), 'utf8')
    .then(text => text.split('\n')[0], () => false));
  const tabs = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`)).json();
  cdp = await connect(tabs.find(tab => tab.type === 'page' && tab.url === 'about:blank').webSocketDebuggerUrl);
  const {send, events} = cdp;
  const evaluate = async (expression, awaitPromise = false) => {
    const {result, exceptionDetails} = await send('Runtime.evaluate', {expression, returnByValue: true, awaitPromise});
    assert(!exceptionDetails, exceptionDetails?.exception?.description ?? expression);
    return result.value;
  };
  const click = async (selector, index = 0) => {
    const target = `document.querySelectorAll(${JSON.stringify(selector)})[${index}]`;
    await waitFor(`visible ${selector}[${index}]`, () => evaluate(`${target}?.getClientRects().length > 0`));
    const {x, y} = await evaluate(`(() => {
      const el = ${target};
      el.scrollIntoView({block: 'center', behavior: 'instant'});
      const rect = el.getBoundingClientRect();
      return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
    })()`);
    await send('Input.dispatchMouseEvent', {type: 'mousePressed', x, y, button: 'left', clickCount: 1});
    await send('Input.dispatchMouseEvent', {type: 'mouseReleased', x, y, button: 'left', clickCount: 1});
  };
  let stream = false, imageHits = 0, imageError;
  const requested = [], bodyRequests = [], responses = new Map();
  events.set('Network.requestWillBeSent', ({request}) => {
    requested.push(request.url);
    if (new URL(request.url).pathname === bodyPath) bodyRequests.push(request);
  });
  events.set('Network.responseReceived', ({response}) => {
    if (response.url.startsWith(`${origin}${attachmentPath}/`)) responses.set(response.url, response);
    if (response.url === `${origin}/api/workspace/events` && response.status === 200) stream = true;
  });
  events.set('Fetch.requestPaused', ({requestId}) => {
    imageHits++;
    void send('Fetch.fulfillRequest', {requestId, responseCode: 200, body: png, responseHeaders: [
      {name: 'Content-Type', value: 'image/png'}, {name: 'Cache-Control', value: 'no-store'},
    ]}).catch(error => { imageError = error; });
  });
  await send('Network.enable');
  await send('Fetch.enable', {patterns: [{urlPattern: imageUrl}]});
  await send('Page.navigate', {url: origin});
  const linkPaths = () => evaluate(`Array.from(document.querySelectorAll(${JSON.stringify(links)}),
    link => link.getAttribute('href'))`);
  const checkLinks = async expectedDigest => {
    const paths = await linkPaths();
    assert.equal(paths.length, 2);
    const urls = paths.map(path => new URL(path, origin));
    for (const [part, url] of urls.entries()) {
      assert.equal(url.origin, origin);
      assert.equal(url.pathname, `/api/workspace/archive/101/attachments/${part}`);
      const digest = url.searchParams.get('original_sha256');
      assert.match(digest, /^[a-f0-9]{64}$/);
      assert.equal(digest, expectedDigest);
    }
    return urls;
  };
  const waitForText = (selector, text) => waitFor(text, () => evaluate(
    `${q(selector)}?.innerText.includes(${JSON.stringify(text)})`));

  phase = 'open local message and load one image';
  await click('[data-thread="email-101"]');
  await waitForText(card, 'initial@example.test');
  assert.deepEqual(await linkPaths(), []);
  await click(`${card} [data-mail-action="media"]`);
  await click('#mediaDialog button[value="load"]');
  await waitForText(`${card} [data-mail-image-status]`, 'Изображения показаны.');
  await evaluate(`window.originalFrame = ${q(frame)}`);
  await waitFor('SSE connected', () => stream);
  const checkPreservedImage = async () => {
    assert.ifError(imageError);
    assert(await evaluate(`${q(frame)} === window.originalFrame && window.originalFrame.isConnected`));
    assert.equal(imageHits, 1);
  };

  phase = 'quiet refresh adds links and native downloads retain each MIME ordinal';
  await request('/__smoke/original/added', 'POST');
  const [updated] = await request('/api/workspace/threads/email-101');
  assert.equal(updated.to?.[0], 'added@example.test');
  assert.deepEqual(updated.attachment_downloads.map(part => [part.part_id, part.filename]),
    [[0, 'report.bin'], [1, 'report.bin']]);
  await waitForText(card, 'added@example.test');
  const originalLinks = await checkLinks(updated.attachment_downloads[0].original_sha256);
  await checkPreservedImage();
  for (const [index, expected] of [Buffer.from('first\x00part', 'latin1'), Buffer.from('second\xffpart', 'latin1')].entries()) {
    // Separate directories preserve both native files even if a browser overwrites same-name downloads.
    const downloadPath = join(work, `download-${index}`);
    await mkdir(downloadPath);
    await send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath});
    await click(links, index);
    const bytes = await waitFor(`completed download ${index}`, () =>
      readFile(join(downloadPath, 'report.bin')).catch(error => {
        if (error.code !== 'ENOENT') throw error;
        return false;
      }));
    assert.deepEqual(bytes, expected);
  }

  phase = 'quiet refresh removes links without replacing the image';
  await request('/__smoke/original/removed', 'POST');
  await waitForText(card, 'removed@example.test');
  assert.deepEqual(await linkPaths(), []);
  await checkPreservedImage();
  assert.equal((await fetch(originalLinks[0], {signal: AbortSignal.timeout(3000)})).status, 404);

  phase = 'physical archive folder renders links with the local ID, not the UID';
  await request('/__smoke/original/restored', 'POST');
  await request('/__smoke/folders/archive', 'POST');
  await click('#refreshCatalog');
  const archiveThread = '[data-thread="archive-101"]';
  await waitForText(archiveThread, 'Archive attachment fixture');
  await click(archiveThread);
  await waitForText(card, 'restored@example.test');
  const {messages: [archived]} = await request('/api/workspace/folders/messages?archive_first=true&path=INBOX&uid_validity=314&uids=41');
  const restoredDigest = archived.attachment_downloads[0].original_sha256;
  await checkLinks(restoredDigest);
  assert.notEqual(restoredDigest, updated.attachment_downloads[0].original_sha256);
  assert.equal((await fetch(originalLinks[0], {signal: AbortSignal.timeout(3000)})).status, 404);
  assert.equal(await evaluate(`${q(`${card} > summary`)}.draggable`), false);

  phase = 'explicit live view has MOVE and image identity, but no download link';
  const beforeAliasBody = bodyRequests.length;
  await click('#folderSource');
  await waitForText(folderThread, 'Live attachment fixture');
  await click(folderThread);
  await waitForText(card, 'Live-only message body');
  if (!(await evaluate(`${q(card)}.open`))) await click(`${card} > summary`);
  await waitForText(`${card} .attachment`, 'report.bin');
  assert.deepEqual(await linkPaths(), []);
  await waitFor('verified live history enables MOVE', () => evaluate(`${q(`${card} > summary`)}.draggable`));
  const [aliasBodyRequest] = bodyRequests.slice(beforeAliasBody);
  assert.equal(bodyRequests.length, beforeAliasBody + 1);
  assert.equal(aliasBodyRequest.url, `${origin}${bodyPath}`);
  const binding = Object.entries(aliasBodyRequest.headers).find(([key]) => key.toLowerCase() === 'x-mail-body-binding')?.[1];
  assert.match(binding, /^[A-Za-z0-9_-]+$/);
  const page = await request('/api/workspace/folders/threads?path=INBOX&live_only=true&counts=deferred&representative=body');
  const aliasRow = page.threads.find(row => row.representative_uid === 41);
  assert.deepEqual(aliasRow.uids, [41]);
  const selected = await request(bodyPath, 'GET', {'X-Mail-Body-Binding': binding});
  assert.equal(selected.body_text.trim(), 'Live-only message body');
  assert.equal(selected.body_context, aliasRow.body_context);
  assert.deepEqual(selected.mailbox_locations, [{folder: 'INBOX', uid_validity: 314, uid: 41}]);
  assert.equal(selected.image_email_id, 101);
  assert.equal(selected.move_anchor, null);
  assert.equal(selected.archive_id, null);
  assert.deepEqual(selected.live_attachments, []);
  assert.deepEqual(selected.attachment_downloads, []);
  const {thread_subject: liveTitle, messages: [live]} = await request(
    '/api/workspace/folders/messages?path=INBOX&uid_validity=314&uids=41&live_only=true');
  assert.equal(liveTitle, 'Live attachment fixture');
  assert.equal(live.subject, liveTitle);
  assert.equal(live.uid, 41);
  assert.equal(live.image_email_id, 101);
  assert.equal(live.move_anchor?.uid, 41);
  assert.equal(live.archive_id ?? null, null);
  assert.deepEqual(live.attachment_downloads ?? [], []);
  assert.deepEqual(live.live_attachments ?? [], []);
  assert.equal(live.manifest_binding ?? null, null);
  assert.equal(await evaluate(`Boolean(${q(manifestButton)})`), false);

  const largeBody = 'The live document body, before the hidden attachment';
  const docxName = 'live-report.docx';
  const openLarge = async () => {
    await click(largeThread);
    await waitForText(card, largeBody);
    if (!(await evaluate(`${q(card)}.open`))) await click(`${card} > summary`);
    await waitForText(manifestButton, 'Показать вложения');
    await waitFor('large card history enables MOVE', () => evaluate(`${q(`${card} > summary`)}.draggable`));
  };
  const openAlias = async () => {
    await click(folderThread);
    await waitForText(card, 'Live-only message body');
    assert.deepEqual(await linkPaths(), []);
  };
  const detailPath = '/api/workspace/folders/messages?path=INBOX&uid_validity=314&uids=42&live_only=true';
  const liveRequests = () => requested.filter(url => url.startsWith(`${origin}${attachmentPath}/`));
  const refreshRequests = () => requested.filter(url => {
    const parsed = new URL(url);
    if (parsed.pathname !== `${attachmentPath}/refresh`) return false;
    assert.deepEqual(Object.fromEntries(parsed.searchParams), {path: 'INBOX', uid_validity: '314', uid: '42'});
    return true;
  });
  const actionRequests = () => requested.filter(url => url.startsWith(`${origin}${attachmentPath}/`)
    || [bodyPath, '/api/workspace/folders/messages'].includes(new URL(url).pathname));
  const fullReads = () => (stdout.match(/^LARGE MIME READ$/gm) ?? []).length;
  const browserTurn = () => evaluate(`new Promise(resolve =>
    requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))`, true);
  const jumpWallClock = async (mode, offsetMs) => {
    // Advance wall time alone: timers and performance.now() keep running normally,
    // as if the user returned to an already open tab after the binding expired.
    await request(`/__smoke/attachment-clock/${mode}`, 'POST');
    await evaluate(`window.smokeRealNow ??= Date.now; Date.now = () => window.smokeRealNow() + ${offsetMs}; true`);
    await browserTurn();
  };

  phase = 'truncated live preview advertises discovery without reading the hidden part';
  await openLarge();
  await waitForText(card, 'Показано начало письма.');
  const {messages: [truncated]} = await request(detailPath);
  assert.equal(truncated.uid, 42);
  assert.equal(truncated.truncated, true);
  assert.deepEqual(truncated.attachment_location, {folder: 'INBOX', uid_validity: 314, uid: 42});
  assert.match(truncated.attachment_context, /^[a-f0-9]{64}$/);
  const checkLifetime = data => {
    assert(Number.isInteger(data.attachment_server_time));
    const ttl = data.attachment_expires_at - data.attachment_server_time;
    assert(ttl > 0 && ttl <= 300, `Unexpected relative attachment lifetime: ${ttl}`);
  };
  checkLifetime(truncated);
  assert.match(truncated.manifest_binding, /^[A-Za-z0-9_-]+$/);
  assert.deepEqual(truncated.attachments, []);
  assert.deepEqual(truncated.live_attachments, []);
  assert.deepEqual(await linkPaths(), []);
  assert.equal(await evaluate(`${q(card)}.innerText.includes(${JSON.stringify(docxName)})`), false);
  await browserTurn();
  assert.deepEqual(liveRequests(), []);
  assert.equal(fullReads(), 0);

  phase = 'malformed paths and an expired manifest fail server-side without fetching MIME';
  const unavailable = async (url, detail) => {
    const response = await fetch(url, {signal: AbortSignal.timeout(3000)});
    assert.equal(response.status, 404);
    assert.match(response.headers.get('cache-control'), /\bno-store\b/);
    const data = await response.json();
    assert.match(data.detail, /attachment unavailable/i);
    if (detail) assert.equal(data.detail, detail);
    return data.detail;
  };
  const notFound = await unavailable(`${origin}${attachmentPath}/manifest/not+a+binding`);
  await unavailable(`${origin}${attachmentPath}/not+a+binding`, notFound);
  await jumpWallClock('once', 310_000);
  await unavailable(`${origin}${attachmentPath}/manifest/${truncated.manifest_binding}`, notFound);
  assert.deepEqual(liveRequests(), [], 'Idle expiry alone does not make attachment requests');
  assert.equal(fullReads(), 0);
  assert.deepEqual(await linkPaths(), []);
  assert.notEqual(await evaluate(`${q(manifestButton)}.getAttribute('aria-disabled')`), 'true');

  phase = 'an expired manifest click refreshes its attachment binding; the held result cannot modify another card';
  // Delay only delivery of the real HTTP response to the app. Intentionally
  // ignore abort for this one request to exercise the late-response guard too.
  await evaluate(`(() => {
    const realFetch = window.fetch;
    window.fetch = async (path, options) => {
      if (!String(path).startsWith(${JSON.stringify(`${attachmentPath}/manifest/`)})) return realFetch(path, options);
      window.fetch = realFetch;
      const response = await realFetch(path, {...options, signal: undefined});
      const data = await response.json();
      window.heldManifest = {status: response.status, data};
      await new Promise(resolve => { window.releaseManifest = resolve; });
      return {ok: response.ok, status: response.status, json: () => {
        window.manifestReplayed = true;
        return Promise.resolve(data);
      }};
    };
    return true;
  })()`);
  const beforeManifest = actionRequests().length;
  await click(manifestButton);
  await waitForText(attachmentStatus, 'Проверяем вложения');
  const held = await waitFor('successful manifest held in Chromium', () => evaluate('window.heldManifest'));
  assert.equal(held.status, 200);
  assert.equal(held.data.attachment_context, truncated.attachment_context);
  assert.deepEqual(held.data.attachment_location, truncated.attachment_location);
  checkLifetime(held.data);
  assert.deepEqual(held.data.attachments, [docxName]);
  assert.deepEqual(held.data.live_attachments.map(part => [part.display_index, part.part_id, part.filename]),
    [[0, 0, docxName]]);
  const [manifestRefresh, newManifest] = actionRequests().slice(beforeManifest);
  assert.deepEqual(refreshRequests(), [manifestRefresh]);
  assert.equal(liveRequests().length, 2);
  assert.notEqual(newManifest, `${origin}${attachmentPath}/manifest/${truncated.manifest_binding}`);
  assert(newManifest.startsWith(`${origin}${attachmentPath}/manifest/`));
  assert.equal(responses.get(manifestRefresh)?.status, 200);
  await waitFor('first full MIME read logged', () => fullReads() >= 1);
  assert.equal(fullReads(), 1);
  assert.deepEqual(await linkPaths(), []);
  await openAlias();
  await evaluate('window.releaseManifest(); true');
  await waitFor('late manifest consumed', () => evaluate('window.manifestReplayed'));
  await browserTurn();
  await waitForText(card, 'Live-only message body');
  assert.equal(await evaluate(`${q(card)}.innerText.includes(${JSON.stringify(docxName)})`), false);
  assert.deepEqual(await linkPaths(), []);

  phase = 'explicit discovery renders a same-origin link and native download preserves the DOCX';
  await openLarge();
  assert.deepEqual(await linkPaths(), []);
  assert.equal(liveRequests().length, 2);
  const beforeDiscovery = actionRequests().length;
  await click(manifestButton);
  await waitForText(links, docxName);
  const liveLinks = await linkPaths();
  assert.equal(liveLinks.length, 1);
  const [docxHref] = liveLinks;
  const docxURL = new URL(docxHref, origin);
  assert.equal(docxURL.origin, origin);
  assert.match(docxURL.pathname, /^\/api\/workspace\/folders\/attachments\/[A-Za-z0-9_-]+$/);
  // Reopening reads a fresh representative preview, but does not keep or read
  // the aborted manifest. Explicit discovery can use the newly issued link.
  const discoveryRequests = actionRequests().slice(beforeDiscovery);
  assert.equal(discoveryRequests.length, 1);
  assert(discoveryRequests[0].startsWith(`${origin}${attachmentPath}/manifest/`));
  assert.equal(responses.get(discoveryRequests[0])?.status, 200);
  await waitFor('second full MIME read logged', () => fullReads() >= 2);
  assert.equal(fullReads(), 2);
  const nativePath = join(work, 'native-live');
  await mkdir(nativePath);
  await send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath: nativePath});
  const pages = async () => (await send('Target.getTargets')).targetInfos
    .filter(target => target.type === 'page').map(target => target.targetId).sort();
  const originalPages = await pages();
  const originalURL = await evaluate('location.href');
  const beforeDownload = actionRequests().length;
  await click(links);
  const bytes = await waitFor('completed live DOCX download', () => readFile(join(nativePath, docxName)).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return false;
  }));
  assert.deepEqual(bytes, await readFile(join(work, 'expected.docx')));
  assert.deepEqual(actionRequests().slice(beforeDownload), [docxURL.href]);
  const response = await waitFor('download response observed', () => responses.get(docxURL.href));
  assert.equal(response.status, 200);
  assert.equal(response.mimeType, 'application/vnd.openxmlformats-officedocument.wordprocessingml.document');
  const headers = Object.fromEntries(Object.entries(response.headers).map(([key, value]) => [key.toLowerCase(), value]));
  assert.match(headers['content-disposition'], /^attachment;/i);
  await waitFor('download full MIME read logged', () => fullReads() >= 3);
  assert.equal(fullReads(), 3);
  assert.deepEqual(await pages(), originalPages);
  assert.equal(await evaluate('location.href'), originalURL);
  assert.equal(requested.some(url => /\/(?:mail-pdf\.(?:html|mjs)|folders\/pdf\/)/.test(url)), false);

  phase = 'expired manifest-derived link refreshes and downloads exactly one native DOCX';
  const renewalPath = join(work, 'native-renewed');
  await mkdir(renewalPath);
  await send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath: renewalPath});
  const beforeRenewal = actionRequests().length;
  await jumpWallClock('twice', 620_000);
  await unavailable(docxURL, notFound);
  assert.equal(fullReads(), 3);
  assert.equal(actionRequests().length, beforeRenewal);
  await click(links);
  const renewedBytes = await waitFor('completed renewed DOCX download', () =>
    readFile(join(renewalPath, docxName)).catch(error => {
      if (error.code !== 'ENOENT') throw error;
      return false;
    }));
  assert.deepEqual(renewedBytes, bytes);
  await browserTurn();
  const renewalRequests = actionRequests().slice(beforeRenewal);
  assert.equal(renewalRequests.length, 3);
  const [freshDetail, freshManifest, freshDownload] = renewalRequests;
  assert.deepEqual(refreshRequests(), [manifestRefresh, freshDetail]);
  assert(freshManifest.startsWith(`${origin}${attachmentPath}/manifest/`));
  assert.notEqual(freshManifest, discoveryRequests[0]);
  assert(freshDownload.startsWith(`${origin}${attachmentPath}/`));
  assert.notEqual(freshDownload, docxURL.href);
  const renewedResponse = await waitFor('renewed download response observed', () => responses.get(freshDownload));
  assert.equal(renewedResponse.status, 200);
  assert.equal(renewedResponse.mimeType, response.mimeType);
  assert.match(Object.entries(renewedResponse.headers).find(([key]) =>
    key.toLowerCase() === 'content-disposition')?.[1], /^attachment;/i);
  assert.deepEqual(await readdir(renewalPath), [docxName]);
  await waitFor('renewed manifest and download MIME reads', () => fullReads() >= 5);
  assert.equal(fullReads(), 5);
  assert.deepEqual(await pages(), originalPages);
  assert.equal(await evaluate('location.href'), originalURL);
  await waitForText(card, largeBody);

  phase = 'explicit click downloads the exact second attachment from the Filed neighbor in INBOX';
  const senderText = 'filed-reply@example.test';
  const beforeCross = liveRequests().length;
  const neighbor = await (async () => {
    const before = bodyRequests.length;
    await click('[data-thread="imap-43"]');
    await waitForText('#reader details[open] .letter-body', 'INBOX cross-folder fixture body');
    const index = await waitFor('Filed reply in the same conversation', () => evaluate(`
      [...document.querySelectorAll('#reader details[data-mail-index]')].find(node =>
        node.querySelector(':scope > summary').textContent.includes(${JSON.stringify(senderText)}))
        ?.dataset.mailIndex`));
    const selector = `#reader [data-mail-index="${index}"]`;
    assert.equal(await evaluate(`${q(selector)}.open`), false, 'A newer neighbor is initially collapsed');
    assert.equal(bodyRequests.length, before + 1, 'Only the chosen INBOX message is read until expansion');
    return selector;
  })();
  const filedReads = () => (stdout.match(/^FILED MIME READ$/gm) ?? []).length;
  assert.equal(liveRequests().length, beforeCross, 'Opening a thread never fetches its attachments');
  assert.equal(filedReads(), 0, 'No Filed body read while its card is collapsed');
  await click(`${neighbor} > summary`);
  await waitForText(`${neighbor} .letter-body`, 'Filed cross-folder fixture body');
  const neighborLinks = `${neighbor} a.attachment`;
  const crossURLs = await waitFor('two same-named attachment links on the Filed card', () => evaluate(`
    [...document.querySelectorAll(${JSON.stringify(neighborLinks)})].map(node => ({url: node.href, name: node.textContent.trim()}))`)
    .then(items => items.length === 2 && items));
  assert.deepEqual(crossURLs.map(item => item.name), ['cross-folder.bin', 'cross-folder.bin']);
  assert.notEqual(crossURLs[0].url, crossURLs[1].url);
  assert(crossURLs.every(({url}) => new URL(url).origin === origin &&
    /^\/api\/workspace\/folders\/attachments\/[A-Za-z0-9_-]+$/.test(new URL(url).pathname)));
  await browserTurn();
  assert.equal(liveRequests().length, beforeCross, 'Opening a card never fetches its attachments');
  await waitFor('exact Filed body preview was read', () => filedReads() === 1);
  const crossPath = join(work, 'native-filed');
  await mkdir(crossPath);
  await send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath: crossPath});
  await click(neighborLinks, 1);
  const crossBytes = await waitFor('completed second Filed attachment', () =>
    readFile(join(crossPath, 'cross-folder.bin')).catch(error => {
      if (error.code !== 'ENOENT') throw error;
      return false;
    }));
  assert.deepEqual(crossBytes, Buffer.from('filed second \x00\xff part', 'latin1'));
  assert.deepEqual(liveRequests().slice(beforeCross), [crossURLs[1].url], 'Only the clicked Filed part is downloaded');
  await waitFor('exact Filed original was subsequently read for the download', () => filedReads() === 2);
  assert.equal(await evaluate(`${q('[data-server-folder][title="INBOX"]')}.getAttribute('aria-pressed')`), 'true');
  assert.equal(await evaluate('location.href'), originalURL);
  assert.deepEqual(await pages(), originalPages);

  console.log('Workspace attachment smoke passed (archive, live native downloads, expiry renewal, stale response guard, cross-folder file).');
} catch (error) {
  console.error(`Failed: ${phase}\n${backendLog}\n${browserLog}`);
  throw error;
} finally {
  cdp?.ws.close();
  await Promise.all([browser, backend].map(async child => {
    if (!child?.pid || child.exitCode !== null || child.signalCode !== null) return;
    const exited = once(child, 'exit', {signal: AbortSignal.timeout(5000)});
    child.kill();
    await exited.catch(() => {});
  }));
  await rm(work, {recursive: true, force: true, maxRetries: 8, retryDelay: 150});
}
