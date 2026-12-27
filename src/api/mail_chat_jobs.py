"""Session-bound Hermes jobs and the owner's durable conversation history."""
import asyncio
import logging
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response

from src.api.archive_assist import _slots
from src.api.mail_chat import ChatRequest, run_chat
from src.api.mail_documents import DocumentSelection, preview_files, preview_digest
from src.api import mail_chat_history as history
from src.api.panel_login import session_digest
from src.api.workspace import MoveRoute
from src.config import settings
from src.db.session import AsyncSessionLocal
from src.mail.message_marks import owner_key

router = APIRouter(prefix="/mail-chat", route_class=MoveRoute)
log = logging.getLogger(__name__)
RESULT_LIFETIME = 2 * 60 * 60
MAX_RECORDS = 96
MAX_PENDING = 8
PREVIEW_LIFETIME = 600


@dataclass
class ChatJob:
    owner: str
    context: dict
    id: UUID = field(default_factory=uuid4)
    status: str = "queued"
    progress: str = "В очереди"
    result: dict | None = None
    error: str | None = None
    error_code: str | None = None
    task: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None
    history_owner: str | None = None
    saved: bool | None = None
    finishing: bool = False

    def view(self):
        return {"id": self.id, "status": self.status, "progress": self.progress,
                "context": self.context, "result": self.result, "error": self.error, "saved": self.saved,
                "error_code": self.error_code}


_jobs: dict[UUID, ChatJob] = {}


@dataclass(frozen=True)
class _Preview:
    owner: str
    files: tuple
    digest: str
    expiry: asyncio.TimerHandle


_previews: dict[str, _Preview] = {}


def _selection(files):
    return tuple((f.id, f.part_id, f.source_ref) for f in files)


def _remember(owner, refs, files):
    if any(item["error"] for item in files):
        return None
    if len(_previews) >= MAX_RECORDS:
        _previews.pop(next(iter(_previews))).expiry.cancel()
    token = uuid4().hex
    expiry = asyncio.get_running_loop().call_later(PREVIEW_LIFETIME, _previews.pop, token, None)
    _previews[token] = _Preview(owner, _selection(refs), preview_digest(files), expiry)
    return token


def _bind_preview(payload, owner):
    selection = _selection(payload.files)
    # Pre-API3 clients submit only the refs. They must have previewed the same
    # ordered selection in this session too. Never downgrade an explicit ID.
    if payload.preview_id:
        view = _previews.get(payload.preview_id)
    else:
        view = next((p for p in reversed(_previews.values()) if p.owner == owner and p.files == selection), None)
    if (view and view.owner == owner and view.files == selection
            and view.expiry.when() > asyncio.get_running_loop().time()):
        payload._preview_digest = view.digest
    elif payload.preview_id:
        raise HTTPException(409, detail="Проверка устарела или выбор изменился. Откройте предпросмотр заново.")


def _owner(request):
    if not settings.app_auth_enabled:
        # The panel middleware admits loopback only in this mode.
        return "loopback"
    if getattr(request.state, "panel_cookie_authenticated", False):
        key = session_digest(request)
        if key:
            return key
    raise HTTPException(403, detail="Войдите в почтовую панель.")


def get_session_job(job_id, request):
    owner = _owner(request)
    job = _jobs.get(job_id)
    if job is None or job.owner != owner:
        raise HTTPException(404, detail="Срок хранения диалога истёк. Можно задать вопрос ещё раз.")
    return job


def _forget(job_id):
    job = _jobs.pop(job_id, None)
    if job and job.expiry:
        job.expiry.cancel()


def _finished(job, task):
    # A queued task may be cancelled before its coroutine runs.
    if task.cancelled():
        job.status, job.progress = "cancelled", "Запрос остановлен"
    job.task = None
    if job.id in _jobs:
        job.expiry = asyncio.get_running_loop().call_later(RESULT_LIFETIME, _forget, job.id)


@router.post("/history")
async def chat_history(payload: history.HistoryPage, request: Request, response: Response):
    _owner(request)
    response.headers["Cache-Control"] = "private, no-store"
    async with AsyncSessionLocal() as db:
        return await history.page(db, owner_key(), payload)


@router.post("/history/clear")
async def clear_history(payload: history.Conversation, request: Request):
    _owner(request)
    owner = owner_key()
    async with AsyncSessionLocal() as db:
        members = await payload.members(db)
        matches = [job for job in _jobs.values() if job.history_owner == owner and
                   (job.context["scope"] == "mailbox" if members is None else job.context.get("email_id") in members)]
        if any(job.status in ("queued", "running") for job in matches):
            raise HTTPException(409, detail="Дождитесь завершения запроса Hermes или остановите его.")
        deleted = await history.erase(db, owner, members)
    # Also invalidate the short-lived results referenced by other browser tabs.
    for job in matches:
        _forget(job.id)
    return {"deleted": deleted}


async def _run(job, payload, runner):
    async def report(message):
        if job.status == "running":
            job.progress = message

    try:
        async with _slots:
            if job.status == "cancelled":
                return
            job.status, job.progress = "running", "Подбираю письма"
            async with asyncio.timeout(30 * 60), AsyncSessionLocal() as db:
                result = await runner(db, payload, report)
            if job.status == "cancelled":
                return
            job.finishing = True
            if job.history_owner and result.get("text", "").strip():
                # The answer remains available even if durable storage is down.
                try:
                    async with asyncio.timeout(5), AsyncSessionLocal.begin() as writer:
                        writer.add(history.exchange(job, payload, result))
                    job.saved = True
                except Exception as exc:
                    job.saved = False
                    log.warning("Chat history write failed (%s)", type(exc).__name__)
            job.result = result
            job.status, job.progress = "done", "Готово"
    except asyncio.CancelledError:
        raise
    except (HTTPException, TimeoutError) as exc:
        if job.status == "cancelled":
            return
        job.status, job.progress = "error", ""
        status = exc.status_code if isinstance(exc, HTTPException) else 504
        job.error_code = {409: "source_changed", 415: "image_rejected", 429: "busy", 504: "timeout",
                          502: "invalid_response", 503: "unavailable"}.get(status, "error")
        job.error = exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, str) else "Истекло время ожидания Hermes."
    except Exception as exc:
        if job.status == "cancelled":
            return
        # Exception messages from model providers or SQL can contain mail.
        log.error("Mail chat job failed (%s)", type(exc).__name__)
        job.error_code = "error"
        job.status, job.progress, job.error = "error", "", "Не удалось получить ответ Hermes. Повторите запрос."


def _verify_translation(payload, request):
    """Only reopen an exact fragment of this session's completed translation."""
    try:
        job = get_session_job(UUID(payload.selection_job_id), request)
    except HTTPException as error:
        if error.status_code != 404:
            raise
        raise HTTPException(409, detail="Перевод недоступен. Переведите письмо ещё раз.") from None
    address = ("scope", "email_id", "thread_anchor", "folder_path", "agent_folder_id")
    if (job.status != "done" or not job.result or job.result.get("kind") != "translate"
            or any(job.context.get(key) != getattr(payload, key) for key in address)
            or " ".join(payload.selection.split()) not in " ".join(job.result["text"].split())):
        raise HTTPException(409, detail="Выделение не совпадает с переводом. Переведите письмо ещё раз.")
    payload._verified_translation = True


@router.post("/documents/preview")
async def document_preview(payload: DocumentSelection, request: Request, response: Response):
    owner = _owner(request)
    response.headers["Cache-Control"] = "private, no-store"
    async with AsyncSessionLocal() as db:
        files = await preview_files(db, payload.files)
    token = _remember(owner, payload.files, files)
    for item in files:
        item.pop("locations", None)  # Internal parser offsets, not client-side coordinates.
    return {"files": files, "preview_id": token, "expires_in": PREVIEW_LIFETIME if token else 0}


@router.post("/jobs", status_code=202)
async def submit(payload: ChatRequest, request: Request):
    owner = _owner(request)
    if payload.selection_job_id:
        _verify_translation(payload, request)
    if payload.files:
        _bind_preview(payload, owner)
    one_shot = payload.preset in ("documents", "research")
    context = payload.model_dump(exclude={"history", "instruction"} if one_shot else {"history"})
    save = not one_shot and payload.preset in history.SAVED_PRESETS
    return _enqueue(owner, context, payload, run_chat, owner_key() if save else None)


def enqueue_temporary(owner: str, context: dict, payload, runner):
    return _enqueue(owner, context, payload, runner, None)


def _enqueue(owner, context, payload, runner, history_owner):
    if not settings.hermes_api_url or not settings.hermes_api_key.get_secret_value():
        raise HTTPException(503, detail="Hermes ещё не подключён к почтовой панели.")
    if sum(job.task is not None for job in _jobs.values()) >= MAX_PENDING:
        raise HTTPException(429, detail="Очередь Hermes занята. Попробуйте позже.")
    if len(_jobs) >= MAX_RECORDS:
        _forget(next(key for key, job in _jobs.items() if job.task is None))
    job = ChatJob(owner, context, history_owner=history_owner)
    _jobs[job.id] = job
    job.task = asyncio.create_task(_run(job, payload, runner))
    job.task.add_done_callback(lambda task: _finished(job, task))
    return job.view()


@router.get("/jobs/{job_id}")
async def status(job_id: UUID, request: Request):
    return get_session_job(job_id, request).view()


@router.delete("/jobs/{job_id}")
async def cancel(job_id: UUID, request: Request):
    job = get_session_job(job_id, request)
    if job.task and not job.task.done() and not job.finishing:
        job.task.cancel()
        job.status, job.progress = "cancelled", "Запрос остановлен"
    return job.view()


async def close_jobs():
    for view in _previews.values():
        view.expiry.cancel()
    _previews.clear()
    tasks = [job.task for job in _jobs.values() if job.task is not None]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    for key in list(_jobs):
        _forget(key)
