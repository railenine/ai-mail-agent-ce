"""SQLite equivalent of the disposable sync index in f6b81d430014.

A single dirty row coalesces writes until the next sync. The original mail
transaction owns the marker as well, including raw SQL, cascades and imports.
"""
from uuid import uuid4

_TABLES = (
    "CREATE TABLE archive_sync_state (slot INTEGER PRIMARY KEY CHECK (slot=1), instance TEXT NOT NULL, "
    "version INTEGER NOT NULL, floor INTEGER NOT NULL, rules INTEGER NOT NULL, pruned_at INTEGER NOT NULL)",
    "CREATE TABLE archive_sync_dirty (email_id INTEGER PRIMARY KEY, structural INTEGER NOT NULL)",
    "CREATE TABLE archive_sync_log (email_id INTEGER NOT NULL, since INTEGER NOT NULL, until_rev INTEGER, "
    "structure_rev INTEGER NOT NULL, recorded_at INTEGER NOT NULL, payload TEXT, PRIMARY KEY (since,email_id))",
    "CREATE UNIQUE INDEX archive_sync_open ON archive_sync_log(email_id) WHERE until_rev IS NULL",
    "CREATE INDEX archive_sync_expiry ON archive_sync_log(recorded_at,since)",
)

# Key, structural fields, local mark fields. Ignore e.g. IMAP last_seen_at.
_SOURCES = {
    "emails": (
        "id", "message_id, thread_id, subject, sender, recipients, body_text, body_html, received_at, attachments_metadata, archive_trashed_at, imap_identifiers, raw_archive_path",
        "is_read, is_favorite, is_important, follow_up, flag_version",
    ),
    "email_mailboxes": (
        "email_id", "email_id, folder, uid, uid_validity",
        "is_read",
    ),
    "archived_folder_memberships": (
        "email_id", "email_id, folder",
        "is_read, last_live_epoch",
    ),
    "email_reader_headers": (
        "email_id", "email_id, subject, original_sha256, to_addresses, cc_addresses",
        "",
    ),
    "folder_thread_settings": (
        "0", "scope_key, path, mode, rules, revision",
        "",
    ),
    "compose_drafts": (
        "source_archive_id", "source_archive_id, message_id, sent_folder, status",
        "",
    ),
}


def _trigger(table, key, kind, event, columns=""):
    when = ""
    if columns:
        event += " OF " + columns
        when = " WHEN " + " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in columns.split(", "))
    # Include both sides when a location changes its archived owner.
    records = ("NEW",) if event == "INSERT" else ("OLD",) if event == "DELETE" else ("OLD", "NEW")
    if len(records) > 1 and (key in ("0", "id") or kind == "marks"):
        records = ("NEW",)
    statements = []
    for record in records:
        source = f"{record}.{key}" if key != "0" else "0"
        condition = f"{source} IS NOT NULL"
        if table == "compose_drafts":
            condition += f" AND {record}.status='sent'"
        statements.append(
            f"INSERT INTO archive_sync_dirty(email_id,structural) SELECT {source},{int(kind != 'marks')} "
            f"WHERE {condition} ON CONFLICT(email_id) DO UPDATE SET structural=structural OR excluded.structural;"
        )
    return (f"CREATE TRIGGER archive_sync_{table}_{kind} AFTER {event} ON {table}{when} BEGIN "
            + " ".join(statements) + " END")


async def install_sqlite(connection):
    exists = await connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_sync_state'")
    if exists.scalar():
        return
    for sql in _TABLES:
        await connection.exec_driver_sql(sql)
    for table, (key, structure, marks) in _SOURCES.items():
        for event in ("INSERT", "DELETE"):
            await connection.exec_driver_sql(_trigger(table, key, event.lower(), event))
        await connection.exec_driver_sql(_trigger(table, key, "structure", "UPDATE", structure))
        if marks:
            await connection.exec_driver_sql(_trigger(table, key, "marks", "UPDATE", marks))
    await connection.exec_driver_sql("INSERT INTO archive_sync_state VALUES(1,?,0,0,0,0)", (uuid4().hex,))
    await connection.exec_driver_sql("INSERT INTO archive_sync_dirty SELECT id,1 FROM emails")
