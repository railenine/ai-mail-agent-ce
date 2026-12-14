"""Physical mailbox hierarchy and the archive's explicit empty folders."""
import base64
import re
import unicodedata

from sqlalchemy import select

from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, PhysicalArchiveFolder
from src.mail.folders import MailboxFolder


class FolderProblem(Exception):
    def __init__(self, code, status=409):
        self.code, self.status = code, status


def component(name, delimiter):
    if (not name or name != name.strip() or name in (".", "..") or len(name) > 255 or
            delimiter and delimiter in name or any(unicodedata.category(char) in {"Cc", "Cs"} for char in name)):
        raise FolderProblem("invalid_folder_name", 422)
    return name


def new_path(name, parent, delimiter):
    component(name, delimiter)
    path = f"{parent}{delimiter}{name}" if parent is not None else name
    if len(path) > 1024:
        raise FolderProblem("invalid_folder_name", 422)
    return path


def wire_component(name):
    """Modified UTF-7 for a UTF8=ACCEPT-disabled IMAP4rev1 session."""
    def encoded(match):
        raw = base64.b64encode(match[0].encode("utf-16-be")).rstrip(b"=").replace(b"/", b",")
        return "&" + raw.decode("ascii") + "-"
    return re.sub(r"[^ -~]+", encoded, name.replace("&", "&-")).encode("ascii")


def children_allowed(folder):
    blocked = {rb"\noinferiors", rb"\nonexistent"}
    return bool(folder.delimiter and not blocked.intersection(f.lower() for f in folder.flags))


def folder_named(folders, path):
    def same(value):
        return value == path or path.upper() == "INBOX" and value.upper() == "INBOX"
    matches = [f for f in folders if same(f.path)]
    if len(matches) > 1:
        raise FolderProblem("ambiguous_folder")
    return matches[0] if matches else None


async def local_folders(db):
    return [MailboxFolder(folder.path, folder.delimiter, True, folder_conflict=folder.folder_conflict)
            for folder in await db.scalars(select(PhysicalArchiveFolder).order_by(PhysicalArchiveFolder.path))]


async def reconcile_folder_names(db, listed):
    """Reserve user-created archive names before importing any live UID at the same path."""
    paths = {f.path for f in listed}
    conflicts = set()
    for folder in await db.scalars(select(PhysicalArchiveFolder)):
        observed = folder.path in paths
        if observed:
            conflicts.add(folder.path)
        if folder.folder_conflict != observed:
            folder.folder_conflict = observed
    return conflicts


async def archive_folders(db, snapshot):
    """Use retained paths even when the IMAP catalog is unavailable."""
    folders = {f.path: f for f in snapshot.index.folders} if snapshot and snapshot.index else {}
    paths = await db.scalars(select(ArchivedFolderMembership.folder).union(select(EmailMailbox.folder)))
    for path in paths:
        if path not in folders:
            delimiter = "/" if "/" in path or "." not in path else "."
            folders[path] = MailboxFolder(path, delimiter, True)
    folders.update({f.path:f for f in await local_folders(db)})
    return list(folders.values())
