"""MIME composition from verified mail sources and editable draft fields."""

import asyncio
import hashlib
import hmac
import html
import json
import re
import nh3
from contextlib import asynccontextmanager
from email import policy
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate

from sqlalchemy import select

from src.config import settings
from src.db import Email
from src.mail.archive_attachments import (
    ArchiveLimitExceeded, ArchiveUnavailable, MAX_MIME_LINES, MAX_ORIGINAL_BYTES,
    _line_breaks, _parse_original, attachment_parts, payload_is_downloadable, read_verified_original,
)
from src.mail.draft_attachments import add_to_message
from src.mail.folder_browse import _PlainHTML, bounded_folder_literal
from src.mail.folders import move_source_state
from src.mail.imap_client import IMAPClient
from src.mail.imap_move import listed_mailbox, IMAPMoveError


class ComposeError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class DeliveryRejected(Exception):
    """No recipient could have received this submission."""


class CopyPending(Exception):
    """No APPEND was attempted; retrying the copy is safe."""


class CopyUnknown(Exception):
    """A previous APPEND may have reached the server; only reconcile."""


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")


def _stamp(identity):
    from src.api.workspace_reader import read_flag_key

    return hmac.digest(read_flag_key(), b"compose-source-v1\0" + _encoded(identity), "sha256").hex()


def normalize_source(source):
    from src.api.workspace_reader import read_body_selector, read_flag_key, reader_account_context

    if type(source.get("archive_id")) is int and source["archive_id"] > 0:
        return {"archive_id": source["archive_id"]}
    if "read_binding" in source:
        card = read_body_selector(source["read_binding"], read_flag_key())
        if card:
            wire = card.folder.wire_name or card.folder.path.encode("utf-8")
            identity = {**card.location, "wire": wire.hex(), "account": reader_account_context()}
            return {**identity, "stamp": _stamp(identity)}
    elif "stamp" in source:
        identity = {k: source.get(k) for k in ("folder", "uid_validity", "uid", "wire", "account")}
        if identity["account"] == reader_account_context() and hmac.compare_digest(_stamp(identity), source["stamp"]):
            return {**identity, "stamp": source["stamp"]}
    raise ComposeError(409, "Откройте исходное письмо заново.")


def source_key(source: dict) -> str:
    return hashlib.sha256(_encoded(normalize_source(source))).hexdigest()


def _mailbox_identity():
    return hashlib.sha256(_encoded([settings.imap_host.casefold(), settings.imap_port, settings.imap_user])).hexdigest()


def _saved_source(source):
    """The owner-scoped database row holds an already verified physical locator."""
    if "archive_id" in source:
        return normalize_source(source)
    if source.get("mailbox") != _mailbox_identity():
        raise ComposeError(409, "Изменился почтовый аккаунт исходного письма.")
    if (not isinstance(source.get("folder"), str) or not 1 <= len(source["folder"]) <= 1024
            or not isinstance(source.get("wire"), str) or not re.fullmatch(r"(?:[a-f0-9]{2}){1,8192}", source["wire"])
            or not all(type(source.get(key)) is int and 0 < source[key] <= 4294967295
                       for key in ("uid_validity", "uid"))
            or not re.fullmatch(r"[a-f0-9]{64}", source.get("sha256", ""))):
        raise ComposeError(409, "Сохранённое положение исходного письма недоступно.")
    # _original verifies the exact current folder, wire name and UID epoch.
    # prepare_outgoing verifies the fetched MIME digest before using any part.
    return source


@asynccontextmanager
async def _imap():
    if not settings.imap_enabled:
        raise ComposeError(503, "IMAP отключён.")
    client = IMAPClient(settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password)
    try:
        await client.connect(select_mailbox=False)
        yield client
    finally:
        await client.disconnect(logout=False)


async def _original(db, source):
    if "archive_id" in source:
        path = await db.scalar(select(Email.raw_archive_path).where(
            Email.id == source["archive_id"], Email.archive_trashed_at.is_(None)))
        if not path:
            raise ComposeError(409, "Оригинал письма недоступен в архиве.")
        try:
            original = await asyncio.to_thread(read_verified_original, settings.mail_storage_path, path)
        except (ArchiveUnavailable, ArchiveLimitExceeded) as exc:
            raise ComposeError(409, "Не удалось проверить оригинал письма в архиве.") from exc
        return original.message, original.sha256
    try:
        async with _imap() as client:
            _, folders = await client.list_reader_folders(discover_move=False)
            folder = listed_mailbox(folders, source["folder"])
            if ((folder.wire_name or folder.path.encode("utf-8")).hex() != source["wire"]
                    or (await client.examine_reader_folder(folder))[0] != source["uid_validity"]):
                raise ComposeError(409, "Исходное письмо переместилось.")
            uid = source["uid"]
            lines = await client._fetch_section_lines(uid, f"(UID RFC822.SIZE BODY.PEEK[]<0.{MAX_ORIGINAL_BYTES}>)",
                                                     MAX_ORIGINAL_BYTES, MAX_ORIGINAL_BYTES + 8192)
            raw = bounded_folder_literal(lines, uid, MAX_ORIGINAL_BYTES)
            if not raw or not client.reader_identity_intact or _line_breaks(raw) > MAX_MIME_LINES:
                raise ComposeError(409, "Не удалось получить полный оригинал письма.")
    except ComposeError:
        raise
    except IMAPMoveError as exc:
        raise ComposeError(409, "Исходная папка недоступна.") from exc
    except Exception as exc:
        raise ComposeError(503, "Не удалось прочитать оригинал письма на IMAP.") from exc
    try:
        return await asyncio.to_thread(_parse_original, raw), hashlib.sha256(raw).hexdigest()
    except ArchiveLimitExceeded as exc:
        raise ComposeError(413, "Слишком сложная структура исходного письма.") from exc


def _header(value):
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\x7f]", value):
        raise ComposeError(422, "Недопустимый символ в заголовке письма.")
    return value


def _address(value):
    value = _header(value).strip()
    try:
        parsed = Address(addr_spec=value)
        if not parsed.domain or not parsed.username or not parsed.username.isascii():
            raise ValueError
        domain = parsed.domain.encode("idna").decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", domain) or ".." in domain:
            raise ValueError
        return Address(username=parsed.username, domain=domain).addr_spec
    except (ValueError, UnicodeError, IndexError, HeaderParseError) as exc:
        raise ComposeError(422, "Проверьте адрес электронной почты.") from exc


def sender_address():
    configured = settings.smtp_from_address.strip() or settings.smtp_user.strip()
    if configured in {"", "user@example.com"}:
        raise DeliveryRejected("Настройте адрес отправителя SMTP.")
    try:
        return _address(configured)
    except ComposeError as exc:
        raise DeliveryRejected("Настройте корректный SMTP_FROM_ADDRESS.") from exc


def _smtp_sender() -> str:
    """Validate local delivery settings without connecting or changing a draft."""
    if (settings.smtp_host.strip() in {"", "smtp.example.com"} or
            settings.smtp_user.strip() in {"", "user@example.com"} or
            settings.smtp_password in {"", "changeme"}):
        raise DeliveryRejected("Настройте исходящий SMTP на сервере.")
    return sender_address()


def outgoing_configured() -> bool:
    # Treat incomplete setup as unavailable in discovery only. Do not normalize
    # credentials or narrow the set of passwords accepted by the SMTP transport.
    if (not 1 <= settings.smtp_port <= 65535 or not settings.smtp_password.strip()
            or settings.smtp_password == "your-mail-app-password"):
        return False
    try:
        _smtp_sender()
    except DeliveryRejected:
        return False
    return True


def _header_addresses(message, field):
    result = []
    for header in message.get_all(field, []):
        for addr in getattr(header, "addresses", ()):
            try:
                result.append(_address(addr.addr_spec))
            except ComposeError:
                continue
    return result


def _without_seen(addresses, seen):
    result = []
    for address in addresses:
        key = address.casefold()
        if key not in seen:
            seen.add(key)
            result.append(address)
    return result


def _decoded_text(part):
    content = part.get_payload(decode=True) or b""
    try:
        value = content.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:
        value = content.decode("utf-8", errors="replace")
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _source_body(message, *, draft_limit=True):
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    value = _decoded_text(part)
    if part.get_content_type() == "text/html":
        parser = _PlainHTML()
        parser.feed(value)
        value = parser.text()
    return value if not draft_limit or len(value) <= 180_000 else value[:180_000] + "\n[…цитата сокращена…]"


def _attachments(message):
    for item in attachment_parts(message):
        if not item.downloadable:
            continue
        data = item.part.get_payload(decode=True)
        if payload_is_downloadable(item.part, data):
            filename = re.sub(r"[\x00-\x1f\x7f/\\]", "_", item.filename)[:240]
            yield {"id": item.part_id, "name": filename, "size": len(data)}, item.part.get_content_type(), data


def _prefill(message, mode):
    if mode not in {"reply", "reply_all", "forward"}:
        raise ComposeError(422, "Неизвестный режим ответа.")
    identities = {v.strip().casefold() for v in (settings.imap_user, settings.smtp_user,
                  settings.smtp_from_address, *settings.smtp_self_addresses) if v.strip()}
    to, cc = [], []
    subject = " ".join(str(message.get("Subject", "")).splitlines()).strip()
    sender = _header_addresses(message, "from")
    original_to = _header_addresses(message, "to")
    if mode != "forward":
        outgoing = bool(sender) and all(addr.casefold() in identities for addr in sender)
        reply_to = _header_addresses(message, "reply-to")
        # A service may send as the owner but direct replies to a distinct contact.
        if outgoing and not any(addr.casefold() not in identities for addr in reply_to):
            target = original_to
        else:
            target = reply_to or sender
        to = _without_seen(target, identities)
        if mode == "reply_all":
            to.extend(_without_seen(original_to, identities))
            cc = _without_seen(_header_addresses(message, "cc"), identities)
        prefix = "Re:"
        body = ""
    else:
        prefix = "Fwd:"
        quote = _source_body(message)
        body = "\n\n---------- Пересылаемое письмо ----------\n" + "\n".join(
            f"{label}: {message.get(field, '')}" for label, field in
            (("От", "From"), ("Дата", "Date"), ("Тема", "Subject"), ("Кому", "To")) if message.get(field)
        ) + "\n\n" + quote
    if not subject.lower().startswith(prefix.lower()):
        subject = (prefix + " " + subject).strip()
    return dict(to=to, cc=cc, bcc=[], subject=subject, body=body)


async def load_source(db, source: dict, mode: str) -> dict:
    canonical = normalize_source(source)
    message, digest = await _original(db, canonical)
    prefill = _prefill(message, mode)
    files = [meta for meta, _, _ in _attachments(message)] if mode == "forward" else []
    if "archive_id" not in canonical:
        canonical = {key: canonical[key] for key in ("folder", "wire", "uid_validity", "uid")}
        canonical["mailbox"] = _mailbox_identity()
    return {**prefill, "attachments": files, "source": {**canonical, "sha256": digest}}


_MSG_ID = re.compile(r"<[^<>\s\x00-\x1f\x7f]+@[^<>\s\x00-\x1f\x7f]+>")


# Only the four controls in the composer produce formatting. Bound each token and
# escape all input before creating HTML, including URL attribute values.
_FORMAT = re.compile(r"\*\*([^*\n]{1,2048})\*\*|\*([^*\n]{1,2048})\*|\[([^\[\]\n]{1,512})\]\((https?://[^\s()<>]{1,2048})\)", re.I)


def _rich_body(body):
    if not any(marker in body for marker in ("*", "](", "- ")):
        return None
    formatted = []
    listing = changed = False
    for line in body.split("\n"):
        bullet = line.startswith("- ")
        if bullet != listing:
            formatted.append("<ul>" if bullet else "</ul>")
            listing = bullet
        if bullet:
            changed = True
            line = line[2:]
        rendered, offset = [], 0
        for match in _FORMAT.finditer(line):
            changed = True
            rendered.append(html.escape(line[offset:match.start()]))
            bold, italic, title, url = match.groups()
            if url:
                rendered.append(f'<a href="{html.escape(url, quote=True)}">{html.escape(title)}</a>')
            elif bold:
                rendered.append("<strong>" + html.escape(bold) + "</strong>")
            else:
                rendered.append("<em>" + html.escape(italic) + "</em>")
            offset = match.end()
        rendered.append(html.escape(line[offset:]))
        tag = "li" if bullet else "div"
        formatted.append("<" + tag + ">" + ("".join(rendered) or "<br>") + "</" + tag + ">")
    if listing:
        formatted.append("</ul>")
    return "".join(formatted) if changed else None


def clean_editor_html(value, *, quoted=False):
    tags = {"div", "p", "br", "b", "strong", "i", "em", "ul", "ol", "li", "a"}
    if quoted:
        tags.update({"blockquote", "pre", "table", "thead", "tbody", "tr", "th", "td"})
    return nh3.clean(value, tags=tags,
                     attributes={"a": {"href"}}, url_schemes={"http", "https"},
                     attribute_filter=lambda tag, attr, val: val if (
                         val.lower().startswith(("http://", "https://")) and "\n" not in val and "\r" not in val
                     ) else None,
                     link_rel="noopener noreferrer")


def _delivery_html(value):
    # The pre-wrap editor can mix literal newlines, divs and brs. After
    # sanitization, the only user-controlled attribute (href) is single-line.
    # Encode text breaks for clients that ignore CSS. Preserve authored blank
    # blocks in our reader without changing how it compacts incoming quotes.
    markup = clean_editor_html(value)
    if not markup:
        return markup
    markup = re.sub(r"\r\n?|\n", "<br>", markup)
    return f'<div style="white-space:pre-wrap">{markup}</div>'


def text_as_html(text):
    return html.escape(text).replace("\n", "<br>")


def delivery_headers(draft, *, draft_copy=False):
    headers = {"Subject": _header(draft.subject)}
    envelope, seen = [], set()
    for field in ("to", "cc", "bcc"):
        addresses = _without_seen((_address(value) for value in getattr(draft, field)), seen)
        envelope.extend(addresses)
        if addresses and (field != "bcc" or draft_copy):
            headers[field] = ", ".join(addresses)
    if not envelope and not draft_copy:
        raise ComposeError(422, "Укажите хотя бы одного получателя.")
    return headers, envelope


def _build_mime(draft, message, message_id, *, draft_copy=False):
    mime = EmailMessage(policy=policy.SMTP)
    try:
        if draft_copy and settings.smtp_user.strip() in {"", "user@example.com"} and not settings.smtp_from_address.strip():
            if "@" in settings.imap_user:
                mime["From"] = _address(settings.imap_user)
        else:
            mime["From"] = sender_address()
    except DeliveryRejected as exc:
        raise ComposeError(503, str(exc)) from exc
    headers, envelope = delivery_headers(draft, draft_copy=draft_copy)
    for field, value in headers.items():
        mime[field] = value
    if not _MSG_ID.fullmatch(message_id):
        raise ComposeError(422, "Некорректный Message-ID.")
    mime["Message-ID"] = message_id
    mime["Date"] = formatdate(localtime=False, usegmt=True)
    options = getattr(draft, "source", None) or {}
    parent = _MSG_ID.search(str(message.get("Message-ID", ""))) if message is not None else None
    if parent:
        ancestors = _MSG_ID.findall(str(message.get("References") or message.get("In-Reply-To") or ""))
        mime["In-Reply-To"] = parent[0]
        mime["References"] = " ".join(dict.fromkeys([ref for ref in ancestors[-40:] if ref != parent[0]] + [parent[0]]))
    elif draft.mode == "new" and options.get("reminder_for"):
        # Server-verified wait link, also used for the owner's IMAP draft.
        reminder = options["reminder_for"]
        if not _MSG_ID.fullmatch(reminder):
            raise ComposeError(422, "Некорректная ссылка на письмо.")
        mime["In-Reply-To"] = reminder
        mime["References"] = reminder
    plain_body = draft.body
    stored_html = getattr(draft, "body_html", None)
    rich_body = None
    if not options.get("plain_text"):
        rich_body = _delivery_html(stored_html) if stored_html is not None else _rich_body(plain_body)
    if draft.mode in {"reply", "reply_all"} and options.get("include_quote", True):
        # Quote the verified source, including its own quoted correspondence.
        # Other messages grouped in the folder may have different recipients.
        quote = _source_body(message, draft_limit=False)
        sender = str(message.get("From") or "Отправитель")
        heading = ", ".join(filter(None, (str(message.get("Date") or ""), sender))) + ":"
        if not options.get("plain_text"):
            html_part = message.get_body(preferencelist=("html",))
            quote_html = clean_editor_html(_decoded_text(html_part), quoted=True) if html_part else ""
            rich_body = ((rich_body or text_as_html(plain_body)) + "<p>" + html.escape(heading) + "</p><blockquote>"
                         + (quote_html or text_as_html(quote)) + "</blockquote>")
        plain_body += "\n\n" + heading + "\n" + "\n".join("> " + line for line in quote.split("\n"))
    mime.set_content(plain_body, cte="quoted-printable")
    if rich_body:
        mime.add_alternative(rich_body, subtype="html", cte="quoted-printable")
    selected = set(draft.attachment_ids)
    forwarded_bytes = 0
    if selected and message is not None:
        for meta, kind, data in _attachments(message):
            if meta["id"] in selected:
                forwarded_bytes += len(data)
                major, minor = kind.split("/", 1)
                mime.add_attachment(data, maintype=major, subtype=minor, filename=meta["name"])
                selected.remove(meta["id"])
    if selected:
        raise ComposeError(409, "Вложение исходного письма недоступно.")
    return mime, envelope, forwarded_bytes


async def prepare_outgoing(db, draft, message_id: str) -> tuple[bytes, list[str]]:
    return await _serialize(db, draft, message_id, draft_copy=False)


async def prepare_draft_copy(db, draft, message_id: str) -> bytes:
    # Bcc belongs in the owner's editable draft only. Never return an SMTP envelope.
    raw, _ = await _serialize(db, draft, message_id, draft_copy=True)
    return raw


async def _serialize(db, draft, message_id, *, draft_copy):
    message = None
    if draft.mode != "new":
        message, digest = await _original(db, _saved_source(draft.source))
        if digest != draft.source.get("sha256"):
            raise ComposeError(409, "Исходное письмо изменилось. Откройте новый черновик.")
    # Quoting, base64 and final serialization can otherwise block unrelated
    # folder requests on the API event loop for multi-megabyte emails.
    mime, envelope, forwarded_bytes = await asyncio.to_thread(_build_mime, draft, message, message_id, draft_copy=draft_copy)
    await add_to_message(db, getattr(draft, "id", None), mime, forwarded_bytes=forwarded_bytes)
    return await asyncio.to_thread(mime.as_bytes), envelope

async def deliver(raw: bytes, recipients: list[str]) -> None:
    """Finish all RCPT commands before DATA. A lost final acknowledgement is ambiguous."""
    import aiosmtplib
    from aiosmtplib.errors import SMTPDataError

    sender = _smtp_sender()
    smtp = aiosmtplib.SMTP(hostname=settings.smtp_host, port=settings.smtp_port,
                           use_tls=settings.smtp_port == 465, start_tls=settings.smtp_port != 465,
                           validate_certs=True, timeout=30)
    try:
        try:
            await smtp.connect()
            if settings.smtp_auth_method == "cram-md5":
                await smtp.ehlo()
                await smtp.auth_crammd5(settings.smtp_user, settings.smtp_password)
            else:
                await smtp.login(settings.smtp_user, settings.smtp_password)
            await smtp.mail(sender)
            for recipient in recipients:
                await smtp.rcpt(recipient)
        except Exception as exc:
            raise DeliveryRejected("SMTP не принял отправку. Проверьте подключение и адреса.") from exc
        try:
            await smtp.data(raw)
        except SMTPDataError as exc:
            if 400 <= exc.code <= 599:
                raise DeliveryRejected("SMTP отклонил сообщение.") from exc
            raise
    finally:
        smtp.close()


async def _sent_match(client, message_id):
    response = await client._while_connected(client.client.uid_search(
        "HEADER", "Message-ID", '"' + message_id + '"', charset=None))
    if response.result != "OK":
        raise CopyPending("Не удалось проверить отправленные.")
    lines = response.lines[:-1]
    if len(lines) != 1 or not re.fullmatch(rb"(?:[1-9][0-9]{0,9}(?: [1-9][0-9]{0,9})*)?", bytes(lines[0])):
        raise CopyPending("Неполный ответ при поиске отправленного письма.")
    matches = [int(token) for token in lines[0].split()]
    if len(matches) > 20:
        raise CopyPending("Неоднозначный результат поиска отправленного письма.")
    if not matches:
        return False
    headers = await client.browse_folder_uid_headers(matches)
    if {h.uid for h in headers} != set(matches):
        raise CopyPending("Не удалось проверить заголовок отправленного письма.")
    return any(h.message_id == message_id for h in headers)


async def store_sent(db, draft, raw: bytes, *, allow_append: bool) -> str:
    """Search the exact folder before copying. The caller serializes and journals attempts."""
    from email.parser import BytesHeaderParser

    header = BytesHeaderParser(policy=policy.SMTP).parsebytes(raw)
    mid = str(header["Message-ID"] or "")
    if not re.fullmatch(r"<[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+>", mid):
        raise CopyPending("Неверный идентификатор отправленного письма.")
    attempting = False
    try:
        async with _imap() as client:
            _, catalog = await client.list_reader_folders(discover_move=False)
            folders = [f for f in catalog if f.selectable]
            if settings.smtp_sent_folder:
                candidates = [f for f in folders if f.path == settings.smtp_sent_folder]
            else:
                special = [f for f in folders if f.kind == "sent"]
                candidates = special or [f for f in folders if move_source_state(f) == "sent_opt_in"]
            if len(candidates) != 1:
                raise CopyPending("Укажите единственную папку SMTP_SENT_FOLDER.")
            folder = listed_mailbox(catalog, candidates[0].path)
            await client.examine_reader_folder(folder)
            match = await _sent_match(client, mid)
            if not client.reader_identity_intact:
                raise CopyPending("Во время проверки папка изменилась.")
            if match:
                return folder.path
            if not allow_append:
                raise CopyUnknown("Подтверждённая копия пока не найдена.")
            if settings.smtp_sent_copy_mode == "server":
                raise CopyPending("Ожидается автоматическая копия SMTP-сервера.")
            attempting = True
            response = await client._while_connected(client.client.append(raw, mailbox=folder.quoted_name(), flags=r"(\Seen)"))
            if response.result in {"NO", "BAD"}:
                attempting = False
                raise CopyPending("IMAP отклонил сохранение письма.")
            if response.result != "OK":
                raise CopyUnknown("Сервер не подтвердил сохранение письма.")
            return folder.path
    except CopyUnknown:
        raise
    except Exception as exc:
        if attempting or not allow_append:
            raise CopyUnknown("Проверьте наличие копии в отправленных.") from exc
        if isinstance(exc, CopyPending):
            raise
        raise CopyPending("Не удалось проверить папку отправленных.") from exc
