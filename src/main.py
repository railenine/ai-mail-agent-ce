"""Main FastAPI application with email monitoring service."""

import asyncio
import hmac
import logging
from contextlib import aclosing, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from starlette.middleware.trustedhost import TrustedHostMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from src import __version__
from src.api import panel_login
from src.api.local_https import local_https
from src.api.panel_login import COOKIE as PANEL_COOKIE
from src.api.archive_assist import complete as hermes_complete
from src.api.mail_chat_jobs import close_jobs
from src.api.community_updates import background_checks
from src.api.compose import close_deliveries
from src.api.router import api_router
from src.api.security import protect_panel, validate_panel_auth
from src.api.setup import Wizard, router as setup_router
from src.config import settings
from src.db import AsyncSessionLocal, init_db, close_db_connection, engine
from src.mail.imap_client import IMAPClient
from src.mail.monitor import EmailMonitor
from src.mail.events import mail_events
from src.mail.archive import archive_worker
from src.mail.sync_checks import SyncChecks
from src.mail.filing_worker import filing_worker
from src.mail.draft_worker import draft_worker
from src.mail.delivery_queue import delivery_worker
from src.mail.hermes_learning import enabled as learning_enabled, learning_worker

logging.basicConfig(
    level=logging.INFO if not settings.debug else logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Protocol debug logs include raw message data.
logging.getLogger("aioimaplib").setLevel(logging.INFO)


class _RedactAttachmentURL(logging.Filter):
    """Uvicorn access records must not retain short-lived attachment bindings."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path = args[2]
            for prefix in ("/api/workspace/folders/attachments/", "/api/workspace/folders/pdf/"):
                if path.startswith(prefix):
                    record.args = (*args[:2], prefix + "[redacted]", *args[3:])
                    break
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactAttachmentURL())

logger = logging.getLogger(__name__)

# Global instances
email_monitor: EmailMonitor | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: startup and shutdown."""
    global email_monitor

    logger.info("Starting AI Mail Agent...")
    validate_panel_auth()

    # Local SQLite is bootstrapped here; PostgreSQL is managed by Alembic.
    if engine.dialect.name == "sqlite":
        await init_db()
        logger.info("Local database initialized")

    app.state.wizard = None
    app.state.sync_checks = SyncChecks()
    if settings.app_setup_key.get_secret_value():
        wizard = Wizard()
        await wizard.load()
        app.state.wizard = wizard
        app.state.archive_wakeup = asyncio.Event()
    email_monitor = None
    archive_task = None
    filing_task = None
    draft_task = None
    delivery_task = None
    delivery_stop = asyncio.Event()
    learning_task = None
    update_task = None
    async def start_mail_services():
        global email_monitor
        nonlocal archive_task, filing_task, draft_task, learning_task, update_task, delivery_task
        if settings.app_auth_enabled and update_task is None:
            update_task = asyncio.create_task(background_checks())
        if learning_enabled() and learning_task is None:
            learning_task = asyncio.create_task(learning_worker(AsyncSessionLocal, hermes_complete))
        if settings.imap_enabled and not email_monitor and (not app.state.wizard or settings.mail_sync_on_start):
            imap_client = IMAPClient(
                host=settings.imap_host,
                port=settings.imap_port,
                username=settings.imap_user,
                password=settings.imap_password,
                use_ssl=True,
            )

            archive_wakeup = app.state.archive_wakeup if app.state.wizard else (
                asyncio.Event() if settings.mail_sync_on_start else None
            )
            app.state.archive_wakeup = archive_wakeup
            email_monitor = EmailMonitor(imap_client, archive_wakeup=archive_wakeup)
            app.state.mail_monitor = email_monitor
            if settings.mail_sync_on_start:
                archive_client = IMAPClient(settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password)
                filing_ready = asyncio.Event() if settings.imap_move_enabled else None
                if filing_ready is not None:
                    filing_task = asyncio.create_task(filing_worker(filing_ready))
                app.state.sync_settings_changed = asyncio.Event()
                archive_task = asyncio.create_task(archive_worker(
                    archive_client, settings.mail_storage_path, archive_wakeup, filing_ready=filing_ready,
                    settings_changed=app.state.sync_settings_changed, checks=app.state.sync_checks,
                ))
                app.state.sync_checks.attach(archive_task, archive_wakeup)
            await email_monitor.start()
            draft_task = asyncio.create_task(draft_worker(AsyncSessionLocal, settings.mail_storage_path))
        elif not settings.imap_enabled:
            logger.info("IMAP monitor is disabled")

        if delivery_task is None:
            app.state.delivery_wakeup = asyncio.Event()
            delivery_task = asyncio.create_task(delivery_worker(
                AsyncSessionLocal, app.state.delivery_wakeup, getattr(app.state, "archive_wakeup", None), stop=delivery_stop,
            ))

    app.state.start_mail_services = start_mail_services
    try:
        if not app.state.wizard or app.state.wizard.owner:
            await start_mail_services()
        async with local_https(app, settings):
            yield
    finally:
        try:
            # Let a claimed SMTP transaction finish before cancelling the worker.
            if delivery_task is not None:
                delivery_stop.set()
                app.state.delivery_wakeup.set()
                await asyncio.wait([delivery_task], timeout=5)
            tasks = [task for task in (archive_task, filing_task, learning_task, draft_task, delivery_task, update_task)
                     if task is not None]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if email_monitor:
                await email_monitor.stop()
        finally:
            email_monitor = None
            app.state.mail_monitor = None
            await close_jobs()
            await close_deliveries()
            await close_db_connection()


app = FastAPI(
    title="AI Mail Agent",
    version=__version__,
    debug=settings.debug,
    lifespan=lifespan,
)

app.middleware("http")(protect_panel)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.app_allowed_hosts, www_redirect=False)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=settings.app_trusted_proxies)

# Include API routes
app.include_router(api_router)
app.include_router(setup_router)

# Keep bookmarks to the retired panel working behind the normal sign-in.
@app.get("/static/index.html", include_in_schema=False)
async def old_panel_bookmark():
    return RedirectResponse("/", status_code=307)


# Serve static files
app.mount("/static", StaticFiles(directory="static"), name="static")


_workspace_path = Path(__file__).resolve().parents[1] / "design/mail-workspace.html"
_workspace_html = _workspace_path.read_text(encoding="utf-8")


@app.get("/")
async def root(request: Request):
    if getattr(request.state, "panel_cookie_authenticated", False):
        logout = '<form class="session-logout" method="post" action="/logout"><button class="tab" type="submit">Выйти</button></form>'
        # A non-authorizing namespace lets drafts survive reloads in this tab only.
        scope = hmac.digest(request.cookies[PANEL_COOKIE].encode(), b"mail-draft-storage/v1", "sha256").hex()
        meta = f'<meta name="mail-draft-scope" content="{scope}">'
        meta += '<meta name="mail-personal" content="enabled"><meta name="mail-planner" content="enabled">'
        meta += '<meta name="mail-updates" content="enabled">'
        meta += '<meta name="mail-devices" content="enabled">'
        meta += '<meta name="mail-delivery" content="enabled"><meta name="mail-saved-searches" content="enabled">'
        html = _workspace_html.replace("<!-- session-controls -->", logout)
        if getattr(request.app.state, "wizard", None):
            stages = []
            if not settings.imap_enabled:
                stages.append("mail")
            elif not settings.mail_sync_on_start:
                stages.append("sync")
            if not settings.smtp_host:
                stages.append("smtp")
            if not settings.hermes_api_url or not settings.hermes_api_key.get_secret_value():
                stages.append("hermes")
            meta += '<meta name="mail-setup" content="' + " ".join(stages) + '">'
            meta += '<script defer src="/static/mail-setup.js"></script>'
            links = []
            if stages and stages[0] in {"mail", "sync"}:
                text = "Подключить почту" if stages[0] == "mail" else "Настроить синхронизацию"
                link = f'<a class="button" href="/setup">{text}</a>'
                html = html.replace("<!-- setup-inbox -->", '<div class="grouping-notice">' + link + '</div>')
                links.append(link)
            if "smtp" in stages and "mail" not in stages:
                links.append('<a class="button" href="/setup?part=smtp">Подключить отправку</a>')
            html = html.replace("<!-- setup-sync -->", " ".join(links))
            if "hermes" in stages:
                html = html.replace("<!-- setup-hermes -->",
                                    '<a class="button" href="/setup?part=hermes">Подключить Hermes</a>')
        return HTMLResponse(html.replace("</head>", meta + "</head>", 1))
    return FileResponse(_workspace_path, media_type="text/html")


@app.get("/mail/thread/{email_id}")
async def linked_thread_panel(email_id: str, request: Request):
    if not (email_id.isascii() and email_id.isdigit() and len(email_id) <= 10
            and not email_id.startswith("0") and int(email_id) <= 2_147_483_647):
        raise HTTPException(404, detail="Invalid archive link")
    return await root(request)


@app.get("/workspace")
async def workspace(request: Request):
    return RedirectResponse("/" + ("?" + request.url.query if request.url.query else ""), status_code=307)


@app.get("/api/workspace/events")
async def workspace_events(request: Request):
    async def events():
        cookie = getattr(request.state, "panel_cookie_authenticated", False)
        async with aclosing(mail_events.stream()) as stream:
            async for event in stream:
                if cookie and not await panel_login.signed_in(request):
                    break
                yield event

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.get("/api/workspace/events/revision")
async def workspace_event_revision():
    return JSONResponse({"revision": mail_events.revision}, headers={"Cache-Control": "no-store"})


@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "version": app.version,
        "monitor_running": email_monitor is not None and email_monitor.is_running,
        "imap_connected": email_monitor is not None and email_monitor.imap.is_connected,
    }
