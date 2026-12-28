"""Import an authenticated private backup into fresh, stopped Docker volumes.

The caller holds the manager's exclusive lock, verifies the source (including
tar entries) and supplies a private immutable copy outside the target tree.
No running installation is ever replaced. No mail worker starts here.
"""
import hashlib
import json
import os
from pathlib import Path
import re

import community_updater as updater
import server_control as control
import setup_env
from community_updater import Stop, require


UNSAFE = "Нужны чистая папка Community той же версии и проверенная копия стандартной установки."
SETTINGS = "Не удалось проверить настройки .env для восстановления. Проверьте параметры стандартной установки."
RETRY = "Восстановление прервано. Проверьте Docker и место на диске. Повторите с той же копией и портом."
CHANGED = "Изменились файлы, образ или тома Docker. Восстановление остановлено для защиты данных."
WRONG = "Выберите ту же копию и порт, с которыми начинали восстановление."
# Only settings emitted by the wizards and the optional large archive profile.
# Never import executable, interpreter, arbitrary Docker or filesystem settings.
_ALLOWED = set("""
APP_PORT COMPOSE_PROJECT_NAME DATABASE_USE_POSTGRES POSTGRES_HOST POSTGRES_PORT
POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD APP_ALLOWED_HOSTS APP_TRUSTED_PROXIES
APP_SETUP_KEY APP_AUTH_ENABLED APP_AUTH_USERNAME APP_AUTH_PASSWORD APP_TOTP_REQUIRED
APP_TOTP_SECRET SECRET_KEY DEBUG IMAP_ENABLED IMAP_MOVE_ENABLED MAIL_SYNC_ON_START
IMAP_HOST IMAP_PORT IMAP_USER IMAP_PASSWORD SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASSWORD
SMTP_AUTH_METHOD SMTP_FROM_ADDRESS SMTP_SELF_ADDRESSES SMTP_SENT_COPY_MODE SMTP_SENT_FOLDER
HERMES_BACKGROUND_LEARNING_ENABLED HERMES_API_URL HERMES_API_KEY MAIL_ARCHIVE_INDEX_PROFILE
""".split())


def _plain(raw):
    if raw.startswith("'") and raw.endswith("'"):
        result = raw[1:-1].replace("\\'", "'")
    elif raw.startswith('"'):
        result = json.loads(raw)
    else:
        result = raw
    require(isinstance(result, str) and setup_env.quoted(result) == raw, UNSAFE)
    return result


def validate_settings(source: Path) -> dict[str, str]:
    """Check portability before stopping the source and before importing it."""
    try:
        encoded = control.configuration(source)
        require(encoded.keys() <= _ALLOWED and encoded.get("DEBUG", "false") == "false", SETTINGS)
        values = {}
        for key, raw in encoded.items():
            if key in {"APP_ALLOWED_HOSTS", "APP_TRUSTED_PROXIES", "SMTP_SELF_ADDRESSES"}:
                # The manual setup examples use bare JSON arrays. Unquoted
                # interpolation and ambiguous escapes must never be expanded.
                value = raw if raw.startswith("[") else _plain(raw)
                require(not any(c in value for c in ("$", "\\", "#")), SETTINGS)
                entries = json.loads(value)
                require(isinstance(entries, list) and all(
                    isinstance(item, str) and item.isprintable() for item in entries), SETTINGS)
            elif key in {"SMTP_PASSWORD", "IMAP_PASSWORD"} and re.fullmatch(r"'[a-zA-Z0-9._:/@+-]*'", raw):
                # The README quotes even simple passwords. Other literals
                # continue to require unambiguous setup_env quoting.
                value = raw[1:-1]
            else:
                value = _plain(raw)
            values[key] = value
        setup_env.build_env(values)
        return values
    except Exception:
        raise Stop(SETTINGS) from None


def _configuration(source, port):
    values = validate_settings(source)
    old = values["COMPOSE_PROJECT_NAME"]
    # Preserve owner and application keys. Rotate PostgreSQL credentials,
    # project identity and port, and remove any previous proxy trust.
    values.update(setup_env.docker_settings(), APP_PORT=str(port),
                  APP_ALLOWED_HOSTS=json.dumps(["127.0.0.1", "localhost"]), APP_TRUSTED_PROXIES="[]")
    require(old != values["COMPOSE_PROJECT_NAME"], UNSAFE)
    return values


def _read(path):
    control.regular(path)
    require(path.stat().st_size <= 8192, CHANGED)
    data = json.loads(path.read_bytes())
    require(isinstance(data, dict), CHANGED)
    return data


def _volumes(docker):
    fingerprints = {}
    for key in ("postgres_data", "mail_archive"):
        name = f"{docker.project}_{key}"
        item, = json.loads(docker.run("volume", "inspect", name))
        labels = item["Labels"]
        require(item["Name"] == name and item["Driver"] == "local" and not item["Options"]
                and labels["com.docker.compose.project"] == docker.project
                and labels["com.docker.compose.volume"] == key, CHANGED)
        fingerprints[key] = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
    return fingerprints


def check_ready(docker, record_path):
    """Check that the first explicit start can never create missing storage."""
    ready = _read(record_path)
    require(ready["project"] == docker.project and ready["installation"] == docker.identity()
            and ready["image"] == docker.inspect(docker.image, "Id")
            and ready["volumes"] == _volumes(docker), CHANGED)
    return True


def _sql(docker, db, query):
    return docker.run("exec", "-i", db, "psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                      "-U", "mailuser", "-d", "mailagent", data=query.encode("ascii"), timeout=3600).strip()


# All transient write authority must be renewed after restore. A queued send
# might have completed on the original instance after the snapshot was taken.
# Preserve the editable content, never retry SMTP or sent-copy writes.
_SANITIZE = """
BEGIN;
TRUNCATE public.panel_sessions, public.panel_challenges;
UPDATE public.compose_drafts SET status='draft', error=NULL, message_id=NULL, outgoing=NULL,
    scheduled_at=NULL, timezone=NULL, delivery_identity=NULL, version=version+1, updated_at=now()
    WHERE status IN ('grace','scheduled','preparing');
UPDATE public.compose_drafts SET status='unknown', error='delivery_unknown',
    version=version+1, updated_at=now() WHERE status='sending';
UPDATE public.compose_drafts SET status='copy_unknown', error='copy_unconfirmed',
    version=version+1, updated_at=now() WHERE status='copying';
TRUNCATE public.archive_sync_dirty, public.archive_sync_log;
UPDATE public.archive_sync_state SET instance=replace(gen_random_uuid()::text, '-', ''),
    version=0, floor=0, rules=0, pruned_at=0 WHERE slot=1;
INSERT INTO public.archive_sync_dirty SELECT id, true FROM public.emails;
COMMIT;
"""

_INSTANCE = "SELECT instance FROM public.archive_sync_state WHERE slot=1;"
_TABLES = "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='public';"


def _restore_data(docker, db, source, initial):
    # The initial instance ID changes only on a successful pg_restore.
    # An interrupted single transaction can be retried without erasing mail.
    stamp = _sql(docker, db, _INSTANCE)
    if stamp == initial.encode():
        require(_sql(docker, db, "SELECT count(*) FROM public.emails;") == b"0", CHANGED)
        _sql(docker, db, "TRUNCATE public.archive_sync_state, public.alembic_version;")
        stamp = b""
    if not stamp:
        with (source / "database.dump").open("rb") as stream:
            toc = docker.run("exec", "-i", db, "pg_restore", "--list", stdin=stream, timeout=3600)
        data = re.findall(rb"^\d+; \d+ \d+ TABLE DATA public ([a-z0-9_]+) \S+\r?$", toc, re.M)
        require(sorted(data) == sorted(_sql(docker, db, _TABLES).splitlines()), UNSAFE)
        with (source / "database.dump").open("rb") as stream:
            docker.run("exec", "-i", db, "pg_restore", "-w", "-U", "mailuser", "-d", "mailagent",
                       "--exit-on-error", "--single-transaction", "--data-only", "--disable-triggers",
                       "--no-owner", "--no-privileges", stdin=stream, timeout=7200)
        stamp = _sql(docker, db, _INSTANCE)
    require(updater.schema.revision(docker, db) == updater.update_plan.SYNC
            and re.fullmatch(rb"[0-9a-f]{32}", stamp), UNSAFE)
    _sql(docker, db, _SANITIZE)


# Run only code from the manager and reviewed local image. No web server,
# background learning, mailbox synchronization or SMTP worker is started.
_VERIFY = """
import asyncio, hashlib
from pathlib import Path
from sqlalchemy import select
from src.config import settings
from src.db import AsyncSessionLocal, Email, engine
from src.mail import setup_owner
from src.mail.archive_attachments import stored_original

async def verify():
    if settings.app_setup_key.get_secret_value():
        owner = setup_owner.read_owner()
        if not owner:
            raise RuntimeError()
        setup_owner.apply_owner(owner)
    elif Path(settings.mail_storage_path, '.community-owner.json').exists():
        raise RuntimeError()
    async with AsyncSessionLocal() as db:
        refs = await db.stream_scalars(select(Email.raw_archive_path).where(
            Email.raw_archive_path.is_not(None)).execution_options(yield_per=128))
        async for ref in refs:
            path = stored_original(settings.mail_storage_path, ref)
            if path is None:
                raise RuntimeError()
            with path.open('rb') as raw:
                if hashlib.file_digest(raw, 'sha256').hexdigest() != path.stem:
                    raise RuntimeError()
    await engine.dispose()

asyncio.run(verify())
"""


def _container(docker, image, *cmd):
    require(docker.inspect(docker.image, "Id") == image, CHANGED)
    docker.run(*docker.compose, "run", "--rm", "--no-deps", "-T", "app", *cmd, timeout=7200)


def _import(docker, source, job, journal, progress):
    require(docker.installation == job["stage"], CHANGED)
    if job["phase"] == "build":
        progress("Готовим отдельную установку Community…")
        image = docker.build(control.ROOT, docker.image)
        require(re.fullmatch("sha256:[0-9a-f]{64}", image), CHANGED)
        job.update(image=image, phase="schema")
        updater.save(journal, job)
    image = job["image"]
    require(docker.inspect(docker.image, "Id") == image, CHANGED)
    if job["phase"] in ("schema", "data", "files"):
        progress("Восстанавливаем PostgreSQL в отдельном томе…")
        require(set(control.containers(docker, job["port"])) <= {"db"}, CHANGED)
        docker.run(*docker.compose, "up", "-d", "--wait", "--wait-timeout", "120",
                   "--no-recreate", "db", timeout=600)
        db = docker.container("db")
        identity = docker.database_identity(db)
        if job["phase"] == "schema":
            _container(docker, image, "python", "-m", "alembic", "upgrade", "head")
            initial = _sql(docker, db, _INSTANCE).decode("ascii")
            require(re.fullmatch("[0-9a-f]{32}", initial), CHANGED)
            job.update(phase="data", db=identity, initial=initial, volumes=_volumes(docker))
            updater.save(journal, job)
        require(identity == job["db"] and _volumes(docker) == job["volumes"], CHANGED)
        if job["phase"] == "data":
            _restore_data(docker, db, source, job["initial"])
            job.update(phase="files")
            updater.save(journal, job)
        progress("Восстанавливаем почтовый архив и проверяем оригиналы писем…")
        # Only the new mail volume is writable. Never rehydrate pending
        # installer intents or a former updater lease on another machine.
        with (source / "archive.tar").open("rb") as stream:
            docker.run("run", "--rm", "-i", "--network=none", "--read-only", "--mount",
                       f"type=volume,source={docker.volume},target=/archive", "--entrypoint", "tar", image,
                       "-C", "/archive", "--no-same-owner", "--no-same-permissions",
                       "--exclude=./.updates", "--exclude=.updates", "-xf", "-", stdin=stream, timeout=7200)
        _container(docker, image, "python", "-c", _VERIFY)
        job.update(phase="publish")
        updater.save(journal, job)
    require(job["phase"] == "publish", CHANGED)
    # Do not leave an app container with a restart policy until the owner
    # explicitly approves running the recovered installation.
    remaining = control.containers(docker, job["port"])
    require(set(remaining) <= {"db"} and _volumes(docker) == job["volumes"], CHANGED)
    docker.run(*docker.compose, "down", "--timeout", "60", timeout=120)
    require(not control.containers(docker, job["port"]) and _volumes(docker) == job["volumes"], CHANGED)


def _prepare(root, source, port, journal):
    manifest = _read(source / "manifest.json")
    require(manifest["version"] == updater._helper_version()
            and updater.update_plan.expected(manifest["version"]) == updater.update_plan.SYNC, UNSAFE)
    digest = hashlib.sha256((source / "manifest.json").read_bytes()).hexdigest()
    values = _configuration(source, port)
    if os.path.lexists(journal):
        job = _read(journal)
        require(job.get("port") == port and job.get("manifest") == digest, WRONG)
        project = job.get("project")
        require(isinstance(project, str) and re.fullmatch("mail-[a-f0-9]{16}", project)
                and project != control.configuration(source)["COMPOSE_PROJECT_NAME"], CHANGED)
        if job.get("phase") != "publish":
            setup_env.require_fresh(root)
    else:
        setup_env.require_fresh(root)
        require(all(p.name == "worker.lock" for p in journal.parent.iterdir()), UNSAFE)
        project = values["COMPOSE_PROJECT_NAME"]
        job = dict(port=port, id=manifest["id"], manifest=digest, project=project, phase="prepare")
        updater.save(journal, job)

    work = updater.private(journal.parent / ("restore-" + project))
    layout = work / "docker-compose.yml"
    trusted = (root / "docker-compose.yml").read_bytes()
    if not os.path.lexists(layout):
        require(job["phase"] == "prepare", CHANGED)
        with layout.open("xb") as stream:
            stream.write(trusted)
    control.regular(layout)
    require(layout.read_bytes() == trusted, CHANGED)
    values["COMPOSE_PROJECT_NAME"] = project
    if os.path.lexists(work / ".env"):
        values["POSTGRES_PASSWORD"] = _plain(control.configuration(work)["POSTGRES_PASSWORD"])
        require((work / ".env").read_bytes() == setup_env.build_env(values).encode(), CHANGED)
    if job["phase"] == "prepare":
        expected = control.local_engine(work, values)
        if not os.path.lexists(work / ".env"):
            setup_env.save_new(work, values)
        job.update(phase="build", stage=expected)
        updater.save(journal, job)
    return updater.Docker(work), job, values


def restore(root: Path, source: Path, port: int, progress):
    """Consume only a verified copy. No paths or Docker output in the response."""
    try:
        require(root == control.ROOT and not source.resolve().is_relative_to(root), UNSAFE)
        control.Control(root)._layout()
        control.available(port)
        journal = root / ".community-updater" / "restore.json"
        staging, job, values = _prepare(root, source, port, journal)
        _import(staging, source, job, journal, progress)
        progress("Проверяем тома и завершаем восстановление…")
        if not os.path.lexists(root / ".env"):
            setup_env.save_new(root, values)
        control.regular(root / ".env")
        require((root / ".env").read_bytes() == setup_env.build_env(values).encode(), CHANGED)
        target = updater.Docker(root)
        require(target.env["DOCKER_HOST"] == staging.env["DOCKER_HOST"]
                and staging.identity() == staging.installation and not control.containers(target, port), CHANGED)
        updater.save(journal.parent / "installing.json", target.installation)
        ready = journal.parent / "restored.json"
        updater.save(ready, dict(project=job["project"], installation=target.installation,
                                 image=job["image"], volumes=job["volumes"]))
        check_ready(target, ready)
        journal.unlink()
        # If cleanup fails after commit, the private staging directory is
        # harmless and retrying an already committed restore is impossible.
        try:
            for name in (".env", "docker-compose.yml"):
                (staging.root / name).unlink(missing_ok=True)
            staging.root.rmdir()
        except OSError:
            pass
    except Stop:
        raise
    except control.Refused as exc:
        raise Stop(str(exc)) from None
    except Exception:
        raise Stop(RETRY) from None
