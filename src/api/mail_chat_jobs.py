"""Session-bound Hermes jobs and the owner's durable conversation history."""
import asyncio
import logging
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response

from src.api.archive_assist import _slots
from src.api.mail_chat import ChatRequest, run_chat
from src.api.mail_documents import DocumentSelection, preview_files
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


@dataclass
class ChatJob:
    owner: str
    context: dict
    id: UUID = field(default_factory=uuid4)
    status: str = "queued"
    progress: str = "В очереди"
    result: dict | None = None
    error: str | None = None
    task: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None
    history_owner: str | None = None
    saved: bool | None = None
    finishing: bool = False

    def view(self):
        return {"id": self.id, "status": self.status, "progress": self.progress,
                "context": self.context, "result": self.result, "error": self.error, "saved": self.saved}


_jobs: dict[UUID, ChatJob] = {}


def _owner(request):
    if not settings.app_auth_enabled:
        # The panel middleware admits loopback only in this mode.
        return "loopback"
    if getattr(request.state, "panel_cookie_authenticated", False):
        key = session_digest(request)
        if key:
            return key
    raise HTTPException(403, detail="Войдите в почтовую панель.")


def _get(job_id, request):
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


async def _run(job, payload):
    async def report(message):
        job.progress = message

    try:
        async with _slots:
            job.status, job.progress = "running", "Подбираю письма"
            async with asyncio.timeout(30 * 60), AsyncSessionLocal() as db:
                result = await run_chat(db, payload, report)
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
        job.status, job.progress = "error", ""
        job.error = exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, str) else "Истекло время ожидания Hermes."
    except Exception as exc:
        # Exception messages from model providers or SQL can contain mail.
        log.error("Mail chat job failed (%s)", type(exc).__name__)
        job.status, job.progress, job.error = "error", "", "Не удалось получить ответ Hermes. Повторите запрос."


def _verify_translation(payload, request):
    """Only reopen an exact fragment of this session's completed translation."""
    try:
        job = _get(UUID(payload.selection_job_id), request)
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
    _owner(request)
    response.headers["Cache-Control"] = "private, no-store"
    async with AsyncSessionLocal() as db:
        return {"files": await preview_files(db, payload.files)}


@router.post("/jobs", status_code=202)
async def submit(payload: ChatRequest, request: Request):
    owner = _owner(request)
    if payload.selection_job_id:
        _verify_translation(payload, request)
    if not settings.hermes_api_url or not settings.hermes_api_key.get_secret_value():
        raise HTTPException(503, detail="Hermes ещё не подключён к почтовой панели.")
    if sum(job.task is not None for job in _jobs.values()) >= MAX_PENDING:
        raise HTTPException(429, detail="Очередь Hermes занята. Попробуйте позже.")
    if len(_jobs) >= MAX_RECORDS:
        _forget(next(key for key, job in _jobs.items() if job.task is None))
    one_shot = payload.preset in ("documents", "research")
    context = payload.model_dump(exclude={"history", "instruction"} if one_shot else {"history"})
    job = ChatJob(owner, context)
    if not one_shot and payload.preset in history.SAVED_PRESETS:
        job.history_owner = owner_key()
    _jobs[job.id] = job
    job.task = asyncio.create_task(_run(job, payload))
    job.task.add_done_callback(lambda task: _finished(job, task))
    return job.view()


@router.get("/jobs/{job_id}")
async def status(job_id: UUID, request: Request):
    return _get(job_id, request).view()


@router.delete("/jobs/{job_id}")
async def cancel(job_id: UUID, request: Request):
    job = _get(job_id, request)
    if job.task and not job.task.done() and not job.finishing:
        job.task.cancel()
        job.status, job.progress = "cancelled", "Запрос остановлен"
    return job.view()


async def close_jobs():
    tasks = [job.task for job in _jobs.values() if job.task is not None]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    for key in list(_jobs):
        _forget(key)
