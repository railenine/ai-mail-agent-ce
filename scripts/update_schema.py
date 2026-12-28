"""Host-side PostgreSQL 16 transitions for flag dates and the archive index.

The supervisor stops writers first. No command, SQL or database identifier is
read from the downloaded release. Keep sparse flag values through a switch.
The disposable synchronization index can be rebuilt from the archived mail.
"""
from functools import wraps
import hashlib
from pathlib import Path
import re
import subprocess


OLD = "a6c881f20ed3"
NEW = "f4e3b2ca1100"
SYNC = "f6b81d430014"
_SQL_DIR = Path(__file__).resolve().parents[1] / "alembic"
_SYNC_DIGEST = {
    "sync_up.sql": "040e4e65f689d7d8e22aad09d082d08288e8f30bddd1ece5eab05f7ac589195f",
    "sync_down.sql": "1542482f959d84d85ddad6066dda1c57e27a5fbb1282b179ad1ac67e6293907f",
}
_LIVE = "mailagent"
_USER = "mailuser"
_KEYS = {"emails": ("id",), "live_mail_marks": ("account", "folder", "epoch", "uid")}
_COLUMNS = {"flagged_at": "timestamp with time zone", "changed_at": "timestamp with time zone",
            "flag_version": "character varying(32)"}


class SchemaError(RuntimeError):
    """Deliberately omit SQL output, connection details, and mail data."""


def _safe(operation):
    @wraps(operation)
    def call(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except (OSError, subprocess.SubprocessError, ValueError):
            raise SchemaError("Не удалось проверить или изменить базу PostgreSQL.") from None
    return call


def _container(db):
    if not isinstance(db, str) or not re.fullmatch("[0-9a-f]{12,64}", db):
        raise SchemaError("Неверный контейнер PostgreSQL.")


def _validate(db, txid, before=OLD, after=NEW):
    _container(db)
    if not (isinstance(txid, str) and re.fullmatch("[0-9a-f]{32}", txid)
            and (before, after) in ((OLD, NEW), (NEW, OLD), (NEW, SYNC), (SYNC, NEW))):
        raise SchemaError("Недопустимый переход между версиями базы.")


def _sql(docker, db, database, sql):
    return docker.run("exec", "-i", db, "psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                      "-U", _USER, "-d", database, data=sql.encode("ascii"), timeout=1800).strip()


def _check_table(table, keys):
    pk = ", ".join(f"'{key}'" for key in keys)
    columns = ", ".join(f"'{column}'" for column in _COLUMNS)
    expected = ", ".join(f"('{column}', '{kind}')" for column, kind in _COLUMNS.items())
    return f"""
    IF (SELECT array_agg(a.attname::text ORDER BY k.ord)
        FROM pg_constraint p CROSS JOIN LATERAL unnest(p.conkey) WITH ORDINALITY k(num,ord)
        JOIN pg_attribute a ON a.attrelid=p.conrelid AND a.attnum=k.num
        WHERE p.conrelid='public.{table}'::regclass AND p.contype='p') IS DISTINCT FROM ARRAY[{pk}]
        OR NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='public.{table}'::regclass
            AND attname='follow_up' AND format_type(atttypid, atttypmod)='character varying(16)')
    THEN RAISE EXCEPTION 'Unexpected table'; END IF;
    SELECT count(*), count(*) FILTER (WHERE NOT attnotnull AND NOT atthasdef
        AND (attname::text, format_type(atttypid, atttypmod)) IN ({expected}))
        INTO present, correct FROM pg_attribute
        WHERE attrelid='public.{table}'::regclass AND NOT attisdropped AND attname IN ({columns});
    IF present <> correct OR present <> (CASE WHEN rev IN ('{NEW}','{SYNC}') THEN 3 ELSE 0 END)
        OR EXISTS (SELECT FROM pg_depend d JOIN pg_attribute a
                   ON d.refobjid=a.attrelid AND d.refobjsubid=a.attnum
                   WHERE d.refclassid='pg_class'::regclass AND a.attrelid='public.{table}'::regclass
                   AND NOT a.attisdropped AND a.attname IN ({columns}))
    THEN RAISE EXCEPTION 'Unexpected flag schema or dependencies'; END IF;
    """


def _check_sync():
    # Never remove an unrelated table with one of the expected names.
    tables = {
        "state": ("slot:int4 instance:varchar version:int8 floor:int8 rules:int8 pruned_at:int8", "slot"),
        "dirty": ("email_id:int4 structural:bool", "email_id"),
        "log": ("email_id:int4 since:int8 until_rev:int8 structure_rev:int8 recorded_at:int8 payload:text",
                "since,email_id"),
    }
    checks = []
    for name, (shape, keys) in tables.items():
        table = f"public.archive_sync_{name}"
        checks.append(f"""
        IF NOT EXISTS (SELECT FROM pg_class WHERE oid='{table}'::regclass
            AND relkind='r' AND relpersistence='p' AND NOT relhassubclass AND NOT relrowsecurity)
            OR (SELECT string_agg(a.attname || ':' || t.typname, ' ' ORDER BY a.attnum)
                FROM pg_attribute a JOIN pg_type t ON a.atttypid=t.oid
                WHERE a.attrelid='{table}'::regclass AND a.attnum>0 AND NOT a.attisdropped)
                IS DISTINCT FROM '{shape}'
            OR (SELECT string_agg(a.attname, ',' ORDER BY k.ord)
                FROM pg_constraint p CROSS JOIN LATERAL unnest(p.conkey) WITH ORDINALITY k(num,ord)
                JOIN pg_attribute a ON a.attrelid=p.conrelid AND a.attnum=k.num
                WHERE p.conrelid='{table}'::regclass AND p.contype='p') IS DISTINCT FROM '{keys}'
        THEN RAISE EXCEPTION 'Unexpected synchronization table'; END IF;
        """)
    return f"""
    IF rev='{SYNC}' THEN
        {''.join(checks)}
        IF (SELECT count(*) FROM public.archive_sync_state WHERE slot=1)<>1
            OR (SELECT count(*) FROM pg_index WHERE indrelid='public.archive_sync_log'::regclass
                AND indexrelid IN ('public.archive_sync_open'::regclass,'public.archive_sync_expiry'::regclass)
                AND indisvalid AND indisready)<>2
            OR (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
                WHERE t.tgfoid='public.archive_sync_mark()'::regprocedure
                AND c.relnamespace='public'::regnamespace AND t.tgenabled='O' AND NOT t.tgisinternal
                AND ((t.tgname='archive_sync_structure' AND c.relname IN ('emails','email_mailboxes',
                       'archived_folder_memberships','email_reader_headers','folder_thread_settings','compose_drafts'))
                    OR (t.tgname='archive_sync_moved' AND c.relname IN ('email_mailboxes','archived_folder_memberships'))
                    OR (t.tgname='archive_sync_mark' AND c.relname IN ('emails','email_mailboxes','archived_folder_memberships'))))<>11
        THEN RAISE EXCEPTION 'Incomplete synchronization index'; END IF;
    ELSIF to_regprocedure('public.archive_sync_mark()') IS NOT NULL OR EXISTS (
        SELECT FROM pg_class WHERE relnamespace='public'::regnamespace AND relname IN
            ('archive_sync_state','archive_sync_dirty','archive_sync_log','archive_sync_open','archive_sync_expiry'))
    THEN RAISE EXCEPTION 'Unexpected synchronization objects'; END IF;
    """


_CHECK = f"""
DO $check$
DECLARE rev text; present int; correct int;
BEGIN
    IF current_setting('server_version_num')::int / 10000 <> 16 OR EXISTS (
        SELECT FROM pg_class WHERE oid IN ('public.alembic_version'::regclass, 'public.emails'::regclass,
            'public.live_mail_marks'::regclass)
        AND (relkind <> 'r' OR relpersistence <> 'p' OR relhassubclass OR relrowsecurity)
    ) THEN RAISE EXCEPTION 'Unsupported database'; END IF;
    SELECT version_num INTO STRICT rev FROM public.alembic_version;
    IF rev IS NULL OR rev NOT IN ('{OLD}','{NEW}','{SYNC}') THEN RAISE EXCEPTION 'Unsupported revision'; END IF;
    {''.join(_check_table(t, k) for t, k in _KEYS.items())}
    {_check_sync()}
END $check$;
"""
_START = """
BEGIN;
SET LOCAL search_path=pg_catalog;
SET LOCAL lock_timeout='10s';
SET LOCAL statement_timeout='25min';
LOCK TABLE public.alembic_version, public.emails, public.live_mail_marks IN """
_END = "SELECT version_num FROM public.alembic_version; COMMIT;"


def _revision(docker, db, database):
    value = _sql(docker, db, database, _START + "ACCESS SHARE MODE;" + _CHECK + _END)
    if value not in (OLD.encode(), NEW.encode(), SYNC.encode()):
        raise SchemaError("Версия или структура базы не поддерживается.")
    return value.decode("ascii")


@_safe
def revision(docker, db):
    _container(db)
    return _revision(docker, db, _LIVE)


@_safe
def preflight(docker, db):
    """The database volume can be much smaller than the supervisor's disk."""
    _container(db)
    size = _sql(docker, db, _LIVE, "SELECT pg_catalog.pg_database_size(current_database());")
    disk = docker.run("exec", db, "df", "-Pk", "/var/lib/postgresql/data").splitlines()
    fields = disk[-1].split() if len(disk) >= 2 else []
    if len(fields) != 6 or not fields[3].isdigit() or not size.isdigit() or int(size) <= 0:
        raise SchemaError("Не удалось проверить свободное место в томе PostgreSQL.")
    # Allow for the restored tables, index builds, WAL and a fixed reserve.
    if int(fields[3]) * 1024 < 2 * int(size) + 512 * 1024**2:
        raise SchemaError("Недостаточно места в томе PostgreSQL для пробного восстановления.")


def _shadow(table, txid):
    return f"public.ce_flags_{table}_{txid}"


def _guard(shadow, txid):
    return f"""
    IF obj_description('{shadow}'::regclass, 'pg_class') IS DISTINCT FROM 'ce-flags-{txid}'
    THEN RAISE EXCEPTION 'Unrecognized flag snapshot'; END IF;
    """


def _change(table, target, txid, recover):
    shadow = _shadow(table, txid)
    keys = _KEYS[table]
    fields = ", ".join(_COLUMNS)
    if target == OLD:
        # A failed upgrade had no prior flag metadata. Only a requested
        # downgrade needs a durable copy for a failed old-image startup.
        keep = ""
        if not recover:
            keep = f"""
            CREATE TABLE {shadow} AS
                SELECT {', '.join(keys)}, follow_up, {fields} FROM public.{table}
                WHERE flagged_at IS NOT NULL OR changed_at IS NOT NULL OR flag_version IS NOT NULL;
            COMMENT ON TABLE {shadow} IS 'ce-flags-{txid}';
            """
        remove = ", ".join(f"DROP COLUMN {column}" for column in reversed(_COLUMNS))
        return keep + f"ALTER TABLE public.{table} {remove};"
    add = ", ".join(f"ADD COLUMN {name} {kind}" for name, kind in _COLUMNS.items())
    return f"ALTER TABLE public.{table} {add};"


def _restore_flags(txid):
    # Both shadow tables were created in one transaction. Refuse partial
    # or unowned snapshots before attempting any write to the mail tables.
    shadows = [_shadow(t, txid) for t in _KEYS]
    restore = f"LOCK TABLE {', '.join(shadows)} IN SHARE MODE;"
    restore += "".join(_guard(shadow, txid) for shadow in shadows)
    fields = ", ".join(_COLUMNS)
    empty = " AND ".join(f"t.{name} IS NULL" for name in _COLUMNS)
    values = ", ".join("s." + field for field in _COLUMNS)
    for table, keys in _KEYS.items():
        # A manual Compose restart might have imported more mail and
        # changed marks, including a remove/re-add of the same status.
        match = " AND ".join(f"t.{name}=s.{name}" for name in keys)
        restore += f"""
        UPDATE public.{table} t SET ({fields}) = ({values}) FROM {_shadow(table, txid)} s
        WHERE {match} AND t.follow_up IS NOT DISTINCT FROM s.follow_up AND {empty};
        """
    return restore


def _sync_sql(target):
    name = "sync_up.sql" if target == SYNC else "sync_down.sql"
    path = _SQL_DIR / name
    if _SQL_DIR.is_symlink() or path.is_symlink() or not path.is_file():
        raise SchemaError("Нет проверенного комплекта миграции синхронизации.")
    content = path.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(content).hexdigest() != _SYNC_DIGEST[name]:
        raise SchemaError("Файл миграции синхронизации не прошёл проверку.")
    return "\n".join("EXECUTE $ce_sync$" + stmt.strip() + "$ce_sync$;"
                     for stmt in content.decode("ascii").split("-- statement"))


def _transition(docker, db, database, before, after, txid, recover):
    source, target = (after, before) if recover else (before, after)
    # During recovery the original transaction may never have committed.
    # Decide under the same lock as the DDL, even after a process restart.
    already = f"IF rev='{target}' THEN RETURN; END IF;" if recover else ""
    restore = ""
    if recover and target == NEW and source == OLD:
        # Alembic may already have recreated empty columns after a manual
        # restart between downgrade and image switch. Recover the snapshot
        # in that case too. Without either table the downgrade never ran.
        absent = " AND ".join(f"to_regclass('{_shadow(t, txid)}') IS NULL" for t in _KEYS)
        already = f"IF rev='{NEW}' AND {absent} THEN RETURN; END IF;"
        restore = _restore_flags(txid)
    changes = (_sync_sql(target) if SYNC in (source, target)
               else "".join(_change(t, target, txid, recover) for t in _KEYS))
    sql = _START + "ACCESS EXCLUSIVE MODE;" + _CHECK + f"""
    DO $move$
    DECLARE rev text;
    BEGIN
        SELECT version_num INTO STRICT rev FROM public.alembic_version;
        {already}
        IF rev='{source}' THEN
            {changes}
            UPDATE public.alembic_version SET version_num='{target}' WHERE version_num='{source}';
            IF NOT FOUND THEN RAISE EXCEPTION 'Revision did not advance'; END IF;
        ELSE
            {"NULL;" if restore else "RAISE EXCEPTION 'Unexpected source';"}
        END IF;
        {restore}
    END $move$;
    """ + _CHECK + _END
    if _sql(docker, db, database, sql) != target.encode():
        raise SchemaError("Не удалось подтвердить переход базы.")


@_safe
def transition(docker, db, before, after, txid, *, recover=False):
    """Atomically switch a stopped installation or undo its journalled switch."""
    _validate(db, txid, before, after)
    if not recover:
        preflight(docker, db)
    _transition(docker, db, _LIVE, before, after, txid, recover)


def _trial(txid):
    return "ce_check_" + txid


def _drop_trial(docker, db, txid):
    # Never drop a pre-existing, unrelated database, even on restart.
    name = _trial(txid)
    found = _sql(docker, db, _LIVE, f"""
        SET search_path=pg_catalog;
        SELECT (datdba=current_user::regrole AND shobj_description(oid,'pg_database')='ce-check-{txid}') IS TRUE
        FROM pg_database WHERE datname='{name}';
    """)
    if found:
        if found != b"t":
            raise SchemaError("Имя тестовой базы занято другой установкой.")
        docker.run("exec", db, "dropdb", "-w", "-U", _USER, "--maintenance-db=" + _LIVE, "--force", name)


@_safe
def rehearse(docker, db, backup_dir, before, after, txid):
    """Replay the actual dump in a private database before touching live rows."""
    _validate(db, txid, before, after)
    preflight(docker, db)
    dump = backup_dir / "database.dump"
    if dump.is_symlink() or not dump.is_file():
        raise SchemaError("Нет резервной копии базы.")
    trial = _trial(txid)
    # pg_restore inherits the OS descriptor. A buffered seek(0) after the
    # magic check can leave the descriptor advanced by a full read-ahead.
    with dump.open("rb", buffering=0) as stream:
        if stream.read(5) != b"PGDMP":
            raise SchemaError("Неверный формат резервной копии.")
        stream.seek(0)
        docker.run("exec", db, "createdb", "-w", "-U", _USER, "--maintenance-db=" + _LIVE,
                   "--template=template0", trial, "ce-check-" + txid)
        try:
            docker.run("exec", "-i", db, "pg_restore", "-w", "-U", _USER, "--exit-on-error", "--no-owner",
                       "--no-acl", "--single-transaction", "-d", trial, stdin=stream, timeout=3600,
                       output=subprocess.DEVNULL)
            _transition(docker, db, trial, before, after, txid, False)
            _transition(docker, db, trial, before, after, txid, True)
        finally:
            _drop_trial(docker, db, txid)


@_safe
def cleanup(docker, db, txid):
    """Only after a durable terminal journal state. Safe to repeat."""
    _validate(db, txid)
    _drop_trial(docker, db, txid)
    statements = []
    for table in _KEYS:
        shadow = _shadow(table, txid)
        statements.append(f"""
            IF to_regclass('{shadow}') IS NOT NULL THEN
                {_guard(shadow, txid)}
                DROP TABLE {shadow};
            END IF;
        """)
    _sql(docker, db, _LIVE, "BEGIN; SET LOCAL search_path=pg_catalog; DO $clean$ BEGIN "
         + "".join(statements) + " END $clean$; COMMIT;")
