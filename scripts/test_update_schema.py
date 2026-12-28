"""Supervisor adapter tests. No daemon, accounts or network access required."""
import os
import subprocess

import pytest

import update_schema as schema

DB = "a" * 64
TASK = "b" * 32
TRIAL = "ce_check_" + TASK
OLD = schema.OLD
NEW = schema.NEW
SYNC = schema.SYNC


class Fixture:
    """Observe only a closed command vocabulary and synthetic database responses."""
    def __init__(self):
        self.commands = []
        self.sql = []
        self.fault = None
        self.free = b"33554432"
        self.owner = b""
        self.version = OLD.encode()
        self.staged = None

    def run(self, *cmd, data=b"", timeout=None, output=None, stdin=None):
        assert cmd[0] == "exec"
        if cmd[1] == "-i":
            cmd = cmd[2:]
        else:
            cmd = cmd[1:]
        assert cmd[0] == DB
        action = cmd[1]
        self.commands.append(action)
        if self.fault == action:
            raise subprocess.CalledProcessError(1, ["private-command"], stderr=b"private-error")
        if action == "psql":
            assert "-X" in cmd and "ON_ERROR_STOP=1" in cmd and "-w" in cmd
            database = cmd[cmd.index("-d") + 1]
            assert database in ("mailagent", TRIAL)
            sql = data.decode("ascii")
            self.sql.append((database, sql))
            if "pg_database_size(" in sql:
                return b"1048576\n"
            if "shobj_description(" in sql:
                return self.owner
            if "$clean$" in sql:
                return b""
            if "$move$" not in sql:
                return self.version
            assert "ACCESS EXCLUSIVE MODE" in sql and "INTO STRICT rev" in sql
            assert sql.count("DO $check$") == 2 and sql.rstrip().endswith("COMMIT;")
            if self.fault == "move":
                raise subprocess.TimeoutExpired("private-command", 900)
            return next(r.encode() for r in (OLD, NEW, SYNC) if f"SET version_num='{r}'" in sql)
        if action == "df":
            assert cmd[2:] == ("-Pk", "/var/lib/postgresql/data")
            return b"header\nsda 99000000 1 " + self.free + b" 1% /var/lib/postgresql/data\n"
        if action == "createdb":
            assert cmd[-2:] == (TRIAL, "ce-check-" + TASK)
            self.owner = b"t"
        elif action == "pg_restore":
            assert cmd[-2:] == ("-d", TRIAL)
            assert "--single-transaction" in cmd and "--exit-on-error" in cmd
            # Child processes inherit the descriptor offset, not the
            # position maintained by Python's buffered reader.
            assert stdin and stdin.tell() == 0 and os.lseek(stdin.fileno(), 0, os.SEEK_CUR) == 0
            assert stdin.read(5) == b"PGDMP" and not data
            self.staged = stdin
        elif action == "dropdb":
            assert cmd[-1] == TRIAL and self.owner == b"t"
            self.owner = b""
        else:
            pytest.fail(action)


@pytest.mark.parametrize("txid", ["", "../not-an-id", TASK + "\n", TASK.upper(), TASK + "';", 0, None])
def test_invalid_transaction_cannot_send_sql(txid, tmp_path):
    docker = Fixture()
    with pytest.raises(schema.SchemaError):
        schema.transition(docker, DB, OLD, NEW, txid)
    with pytest.raises(schema.SchemaError):
        schema.rehearse(docker, DB, tmp_path, NEW, OLD, txid)
    with pytest.raises(schema.SchemaError):
        schema.cleanup(docker, DB, txid)
    assert not docker.commands


def test_unreviewed_routes_and_non_container_rejected_before_io():
    docker = Fixture()
    for source, target in ((OLD, OLD), (NEW, NEW), ("somewhere", NEW), (OLD, "latest"), (OLD, SYNC), (SYNC, OLD)):
        with pytest.raises(schema.SchemaError):
            schema.transition(docker, DB, source, target, TASK)
    with pytest.raises(schema.SchemaError):
        schema.revision(docker, "postgres")
    assert not docker.commands


@pytest.mark.parametrize("raw", [b"", b"foreign", OLD.encode() + b"\n" + NEW.encode(), b"private"])
def test_revision_requires_a_single_reviewed_value(raw):
    docker = Fixture()
    assert schema.revision(docker, DB) == OLD
    docker.version = raw
    with pytest.raises(schema.SchemaError):
        schema.revision(docker, DB)
    assert all("ACCESS SHARE MODE" in sql for _, sql in docker.sql)


@pytest.mark.parametrize("free", [b"0", b"524288", b"unknown", b"-1"])
def test_low_or_unknown_space_blocks_mutation_but_not_recovery(tmp_path, free):
    docker = Fixture()
    docker.free = free
    (tmp_path / "database.dump").write_bytes(b"PGDMP" + bytes(16384))
    with pytest.raises(schema.SchemaError):
        schema.rehearse(docker, DB, tmp_path, OLD, NEW, TASK)
    with pytest.raises(schema.SchemaError):
        schema.transition(docker, DB, OLD, NEW, TASK)
    assert "createdb" not in docker.commands and all("$move$" not in sql for _, sql in docker.sql)
    schema.transition(docker, DB, OLD, NEW, TASK, recover=True)
    assert "THEN RETURN" in docker.sql[-1][1]


def test_incomplete_dump_stops_before_creating_database(tmp_path):
    docker = Fixture()
    (tmp_path / "database.dump").write_bytes(b"invalid")
    with pytest.raises(schema.SchemaError):
        schema.rehearse(docker, DB, tmp_path, OLD, NEW, TASK)
    assert "createdb" not in docker.commands


@pytest.mark.parametrize("source,target", [(OLD, NEW), (NEW, OLD), (NEW, SYNC), (SYNC, NEW)])
def test_round_trip_only_touches_temporary_database(tmp_path, source, target):
    docker = Fixture()
    (tmp_path / "database.dump").write_bytes(b"PGDMP" + bytes(16384))
    schema.rehearse(docker, DB, tmp_path, source, target, TASK)
    assert docker.staged.closed and docker.commands[-1] == "dropdb"
    moves = [(database, sql) for database, sql in docker.sql if "$move$" in sql]
    assert [database for database, _ in moves] == [TRIAL, TRIAL]
    assert f"SET version_num='{target}'" in moves[0][1]
    assert f"SET version_num='{source}'" in moves[1][1]


@pytest.mark.parametrize("target,script", [(SYNC, "sync_up.sql"), (NEW, "sync_down.sql")])
def test_sync_sql_uses_only_reviewed_host_files(tmp_path, monkeypatch, target, script):
    source = SYNC if target == NEW else NEW
    expected = schema._sync_sql(target)
    if target == NEW:
        assert expected.count("DROP TABLE public.archive_sync_") == expected.count("DROP TABLE") == 3
    body = (schema._SQL_DIR / script).read_bytes().replace(b"\r\n", b"\n")
    monkeypatch.setattr(schema, "_SQL_DIR", tmp_path)
    with pytest.raises(schema.SchemaError):
        schema._sync_sql(target)
    (tmp_path / script).write_bytes(body.replace(b"\n", b"\r\n"))
    assert schema._sync_sql(target) == expected
    (tmp_path / script).write_bytes(body + b"\n-- modified")
    docker = Fixture()
    with pytest.raises(schema.SchemaError):
        schema.transition(docker, DB, source, target, TASK)
    assert not any("$move$" in sql for _, sql in docker.sql)


def test_recovering_archive_index_never_restores_or_drops_flags():
    docker = Fixture()
    schema.transition(docker, DB, NEW, SYNC, TASK, recover=True)
    sql = docker.sql[-1][1]
    assert "DROP TABLE public.archive_sync_state" in sql
    assert "ce_flags_" not in sql and "DROP COLUMN" not in sql


@pytest.mark.parametrize("fault", ["createdb", "pg_restore", "move"])
def test_failed_rehearsal_only_cleans_owned_database(tmp_path, fault):
    docker = Fixture()
    docker.fault = fault
    (tmp_path / "database.dump").write_bytes(b"PGDMP")
    with pytest.raises(schema.SchemaError) as error:
        schema.rehearse(docker, DB, tmp_path, OLD, NEW, TASK)
    assert "private" not in str(error.value)
    assert ("dropdb" in docker.commands) == (fault != "createdb")
    assert all(database != "mailagent" or "$move$" not in sql for database, sql in docker.sql)


def test_compensation_keeps_post_upgrade_mail_and_restores_only_the_same_marks():
    docker = Fixture()
    schema.transition(docker, DB, NEW, OLD, TASK)
    _, down = docker.sql[-1]
    assert down.count("DROP COLUMN") == 6 and down.count("CREATE TABLE") == 2
    assert "DELETE FROM" not in down and "message_id" not in down and "body_text" not in down
    schema.transition(docker, DB, NEW, OLD, TASK, recover=True)
    _, up = docker.sql[-1]
    assert up.count("ADD COLUMN") == 6 and up.count("IS NOT DISTINCT FROM s.follow_up") == 2
    assert "INSERT" not in up and "DROP TABLE" not in up
    assert all(f"t.{k}=s.{k}" in up for k in ("id", "account", "folder", "epoch", "uid"))
    assert "pg_restore" not in docker.commands
    schema.cleanup(docker, DB, TASK)
    _, cleanup = docker.sql[-1]
    assert cleanup.count("DROP TABLE") == 2 and cleanup.count("obj_description(") == 2
    assert TASK in cleanup and "CASCADE" not in cleanup


def test_recovery_after_compose_recreated_columns_still_restores_empty_metadata():
    docker = Fixture()
    schema.transition(docker, DB, NEW, OLD, TASK, recover=True)
    sql = docker.sql[-1][1].split("DO $move$")[1].split("END $move$;")[0]
    email = "public.ce_flags_emails_" + TASK
    live = "public.ce_flags_live_mail_marks_" + TASK
    assert f"IF rev='{NEW}' THEN RETURN;" not in sql
    assert (f"IF rev='{NEW}' AND to_regclass('{email}') IS NULL "
            f"AND to_regclass('{live}') IS NULL THEN RETURN;") in sql
    # Both table locks and ownership checks precede any restore, even
    # when the revision is already NEW and no columns need adding.
    ddl, restore = sql.split(f"LOCK TABLE {email}, {live} IN SHARE MODE;")
    assert ddl.rstrip().endswith("END IF;") and ddl.count("ADD COLUMN") == 6
    assert "ADD COLUMN" not in restore
    assert restore.split("UPDATE public.emails")[0].count("obj_description(") == 2
    assert restore.count("IS NOT DISTINCT FROM s.follow_up") == 2
    assert restore.count("t.flagged_at IS NULL AND t.changed_at IS NULL AND t.flag_version IS NULL") == 2
    assert "DROP TABLE" not in sql


def test_restart_does_not_remove_foreign_database():
    docker = Fixture()
    docker.owner = b"f"
    with pytest.raises(schema.SchemaError):
        schema.cleanup(docker, DB, TASK)
    assert "dropdb" not in docker.commands
    docker.owner = b"t"
    schema.cleanup(docker, DB, TASK)
    schema.cleanup(docker, DB, TASK)
    assert docker.commands.count("dropdb") == 1
