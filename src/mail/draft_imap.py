"""Copy one editor revision to IMAP Drafts. Never send or expunge an entire mailbox."""
import re

from src.mail.imap_move import check_move_selection, listed_mailbox, search_uids


class MirrorUnavailable(Exception):
    """Stop without using a different folder, account, or UID."""


class StaleReceipt(MirrorUnavailable):
    """The owner or server changed the copy. Never remove by a guessed identity."""


def draft_folder(catalog):
    possible = [f for f in catalog if f.selectable and f.kind == "drafts" and not f.folder_conflict]
    special = [f for f in possible if rb"\drafts" in f.flags]
    candidates = special or possible
    if len(candidates) != 1:
        raise MirrorUnavailable
    return listed_mailbox(catalog, candidates[0].path)


async def _ok(client, command):
    response = await client._while_connected(command)
    if response.result != "OK":
        raise MirrorUnavailable
    return response.lines


async def _search(client, *criteria):
    lines = await _ok(client, client.client.uid_search(*criteria, charset=None))
    return search_uids(lines, limit=1, error="ambiguous_source")


async def find_copy(client, message_id):
    # IMAP HEADER is a substring search. Confirm the full ID before trusting a UID.
    if not re.fullmatch(r"<draft-[a-f0-9]{32}@mail-agent\.invalid>", message_id):
        raise MirrorUnavailable
    hits = await _search(client, "HEADER", "Message-ID", '"' + message_id + '"')
    if not hits:
        return None
    uid = next(iter(hits))
    headers = await client.browse_folder_uid_headers([uid])
    if len(headers) != 1 or headers[0].uid != uid or headers[0].message_id != message_id:
        raise MirrorUnavailable
    return uid


async def open_drafts(client):
    _, catalog = await client.list_reader_folders(discover_move=True)
    if "UIDPLUS" not in client.client.protocol.capabilities:
        raise MirrorUnavailable
    folder = draft_folder(catalog)
    epoch, _ = await client.examine_folder(folder, require_sticky=True)
    return folder, epoch


async def ensure_copy(client, folder, message_id, raw):
    # The same token survives a crash or a lost APPEND acknowledgement.
    uid = await find_copy(client, message_id)
    if not client.reader_identity_intact:
        raise MirrorUnavailable
    if uid is None:
        await _ok(client, client.client.append(raw, mailbox=folder.quoted_name(), flags=r"(\Draft \Seen)"))
        uid = await find_copy(client, message_id)
    if not uid or not client.reader_identity_intact:
        raise MirrorUnavailable
    return uid


async def retire_copy(client, folder, epoch, receipt):
    # Never follow a message to another mailbox. The owner might have moved or
    # edited the draft with another client. UIDVALIDITY fences reused UIDs.
    if receipt.folder != folder.path or receipt.epoch != epoch:
        raise StaleReceipt
    lines = await _ok(client, client.client.select(folder.quoted_name()))
    check_move_selection(lines, epoch)
    revision = client.mailbox_epoch_revision
    uid = await find_copy(client, receipt.message_id)
    if uid is None:
        return
    if receipt.uid is not None and receipt.uid != uid:
        raise StaleReceipt
    if await _search(client, "UID", str(uid), "DRAFT") != {uid}:
        raise StaleReceipt
    if client.mailbox_epoch_revision != revision:
        raise MirrorUnavailable
    await _ok(client, client.client.uid("STORE", str(uid), "+FLAGS.SILENT", r"(\Deleted)"))
    if client.mailbox_epoch_revision != revision:
        raise MirrorUnavailable
    await _ok(client, client.client.uid("EXPUNGE", str(uid)))
    if client.mailbox_epoch_revision != revision or await _search(client, "UID", str(uid)):
        raise MirrorUnavailable
