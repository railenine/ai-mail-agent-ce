"""Use the same bounded, read-only evaluation for filing previews and the worker."""
from types import SimpleNamespace

from anyio import CapacityLimiter, to_thread
from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased

from src.db import Email
from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, ImapFilingConfig, ImapFilingReceipt
from src.mail.conditional_threads import condition_matches
from src.mail.archive_threads import HTML_CHARS, _html_text
from src.mail.folders import is_move_target
from src.mail.message_marks import account_key, batches

_html_workers = CapacityLimiter(2)


def filing_columns(rules):
    columns = [Email.id, Email.subject, Email.sender, Email.recipients]
    if any(f["field"] == "text" for rule in rules if rule["enabled"] for f in rule["filters"]):
        columns.extend((
            func.substr(Email.body_text, 1, HTML_CHARS + 1).label("body_text"),
            case((func.nullif(Email.body_text, "").is_(None),
                  func.substr(Email.body_html, 1, HTML_CHARS + 1))).label("markup"),
        ))
    return columns


async def match_filing_row(row, rules):
    """Return the first provable match. An ambiguous higher priority rule blocks lower ones."""
    plain = getattr(row, "body_text", None) or ""
    markup = getattr(row, "markup", None)
    unknown_body = len(plain) > HTML_CHARS or (markup and len(markup) > HTML_CHARS)
    if markup and not unknown_body:
        plain, status = await to_thread.run_sync(_html_text, markup, limiter=_html_workers)
        unknown_body = status != "html_text"
    message = SimpleNamespace(subject=row.subject, recipients=row.recipients, sender=row.sender, body_text=plain)
    for rule in rules:
        if not rule["enabled"]:
            continue
        checks = [None if condition["field"] == "text" and unknown_body
                  else condition_matches(message, condition) for condition in rule["filters"]]
        if rule["match"] == "all" and False in checks:
            continue
        if rule["match"] == "any" and True in checks:
            return rule, False
        if None in checks:
            return None, True
        if rule["match"] == "all":
            return rule, False
    return None, False


async def first_filing_match(db, email_id, rules):
    row = (await db.execute(select(*filing_columns(rules)).where(
        Email.id == email_id, Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None),
    ))).one_or_none()
    return await match_filing_row(row, rules) if row is not None else (None, False)


async def filed_inbox_copies(db, folders, coverage, changes):
    """Resolve split observations of a rule-directed filing using the same archived original."""
    eligible = {folder.path for folder in folders if folder.path in coverage and is_move_target(folder)}
    inbox = next((path for path in eligible if path.upper() == "INBOX"), None)
    if not inbox:
        return []
    events = {}
    for email_id, delta in changes.items():
        if len(delta) != 1:
            continue
        row, before, after, _ = delta[0]
        if row.folder == inbox and before == coverage[inbox].validity and after is None:
            events[email_id] = inbox
        elif row.folder in eligible and row.folder != inbox and before is None and after == coverage[row.folder].validity:
            events[email_id] = row.folder
    if not events:
        return []
    config = await db.get(ImapFilingConfig, account_key())
    if not config:
        return []
    targets = {r["destination"] for r in config.rules if r["enabled"]} & (eligible - {inbox})
    targets = {p for p in targets if config.destination_epochs.get(p) == coverage[p].validity}
    if not targets:
        return []

    source = ArchivedFolderMembership
    target = aliased(ArchivedFolderMembership)
    live = EmailMailbox
    other = aliased(EmailMailbox)
    query = select(source, live.folder, live.uid_validity, *filing_columns(config.rules)).select_from(source).join(
        Email, Email.id == source.email_id,
    ).join(live, live.email_id == source.email_id).join(
        target, (target.email_id == source.email_id) & (target.folder == live.folder),
    ).where(
        source.folder == inbox, live.folder.in_(targets),
        Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None),
        ~select(other.id).where(other.email_id == source.email_id, other.id != live.id).exists(),
        ~select(ImapFilingReceipt.email_id).where(ImapFilingReceipt.account == config.account,
            ImapFilingReceipt.email_id == source.email_id, ImapFilingReceipt.state != "confirmed").exists(),
    )
    matched = []
    for ids in batches(events):
        rows = await db.stream(query.where(source.email_id.in_(ids)).execution_options(yield_per=4))
        try:
            async for row in rows:
                member, destination = row[0], row.folder
                if row.uid_validity != coverage[destination].validity or events[row.id] not in {inbox, destination}:
                    continue
                rule, incomplete = await match_filing_row(row, config.rules)
                if not incomplete and rule and rule["destination"] == destination:
                    matched.append((member, destination))
        finally:
            await rows.close()
    return matched
