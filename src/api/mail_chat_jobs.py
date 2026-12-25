"""Short-lived, browser-session-bound conversations for the single-process panel."""
import asyncio
import logging
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request

from src.api.archive_assist import _slots
from src.api.mail_chat import ChatRequest, run_chat
from src.api.panel_login import session_digest
from src.api.workspace import MoveRoute
from src.config import settings
from src.db.session import AsyncSessionLocal

router = APIRouter(prefix="/mail-chat/jobs", route_class=MoveRoute)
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

    def view(self):
        return {"id": self.id, "status": self.status, "progress": self.progress,
                "context": self.context, "result": self.result, "error": self.error}


_jobs: dict[UUID, ChatJob] = {}


def _owner(request):
    if not settings.app_auth_enabled:
        # The panel middleware admits loopback only in this mode.
        return "loopback"
    if request.state.panel_cookie_authenticated:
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


async def _run(job, payload):
    async def report(message):
        job.progress = message

    try:
        async with _slots:
            job.status, job.progress = "running", "Подбираю письма"
            async with asyncio.timeout(30 * 60), AsyncSessionLocal() as db:
                job.result = await run_chat(db, payload, report)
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


@router.post("", status_code=202)
async def submit(payload: ChatRequest, request: Request):
    owner = _owner(request)
    if not settings.hermes_api_url or not settings.hermes_api_key.get_secret_value():
        raise HTTPException(503, detail="Hermes ещё не подключён к почтовой панели.")
    if sum(job.task is not None for job in _jobs.values()) >= MAX_PENDING:
        raise HTTPException(429, detail="Очередь Hermes занята. Попробуйте позже.")
    if len(_jobs) >= MAX_RECORDS:
        _forget(next(key for key, job in _jobs.items() if job.task is None))
    job = ChatJob(owner, payload.model_dump(exclude={"history"}))
    _jobs[job.id] = job
    job.task = asyncio.create_task(_run(job, payload))
    job.task.add_done_callback(lambda task: _finished(job, task))
    return job.view()


@router.get("/{job_id}")
async def status(job_id: UUID, request: Request):
    return _get(job_id, request).view()


@router.delete("/{job_id}")
async def cancel(job_id: UUID, request: Request):
    job = _get(job_id, request)
    if job.task and not job.task.done():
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
