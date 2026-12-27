"""Short-lived receipts for the single archive worker in this application."""
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

from src.config import settings
from src.mail.message_marks import account_key, owner_key


def _identity():
    return owner_key(), account_key()


@dataclass
class _Check:
    identity: tuple[str, str] = field(default_factory=_identity)
    id: str = field(default_factory=lambda: uuid4().hex)
    requested_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    finished_at: datetime | None = None
    state: str = "queued"
    reason: str | None = None
    manual: bool = False


class SyncChecks:
    """All transitions are synchronous on the same event loop as archive_worker."""

    def __init__(self):
        self._history = deque(maxlen=32)
        self._active = None
        self._last_success = None
        self._repeat_until = 0
        self._worker = None
        self._wakeup = None

    def attach(self, worker, wakeup):
        self._worker = worker
        self._worker_identity = _identity()
        self._wakeup = wakeup
        worker.add_done_callback(self._stopped)

    def _stopped(self, worker):
        if self._worker is worker:
            self._worker = None
            if self._active:
                self.finish("error", "interrupted")

    @property
    def last_success_at(self):
        if self._last_success and self._last_success.identity == _identity():
            return self._last_success.finished_at
        return None

    def _result(self, check):
        return dict(id=check.id, state=check.state, reason=check.reason, requested_at=check.requested_at,
                    started_at=check.started_at, finished_at=check.finished_at, last_success_at=self.last_success_at)

    def get(self, check_id):
        identity = _identity()
        for check in reversed(self._history):
            if check.id == check_id and check.identity == identity:
                return self._result(check)
        return None

    def request(self):
        if not settings.imap_enabled:
            reason = "imap_disabled"
        elif not settings.mail_sync_on_start:
            reason = "sync_disabled"
        elif self._worker is None or self._worker.done() or self._worker_identity != _identity():
            reason = "worker_unavailable"
        else:
            reason = None
        if reason:
            check = _Check(state="skipped", reason=reason)
            check.finished_at = check.requested_at
            self._history.append(check)
            return self._result(check)
        if self._active:
            # Never set wakeup when joining a scan. A signal received during
            # the scan is intentionally treated as a request for another pass.
            self._active.manual = True
            return self._result(self._active)
        if self._history and monotonic() < self._repeat_until:
            recent = self._history[-1]
            if recent.manual and recent.identity == _identity():
                return self._result(recent)
        self._active = _Check(manual=True)
        self._history.append(self._active)
        self._wakeup.set()
        return self._result(self._active)

    def begin(self):
        if self._active is None:
            self._active = _Check()
            self._history.append(self._active)
        self._active.started_at = datetime.now(UTC)
        self._active.state = "running"
        return self._active.manual

    def finish(self, state, reason=None):
        check, self._active = self._active, None
        check.state = state
        check.reason = reason
        check.finished_at = datetime.now(UTC)
        if state == "completed":
            self._last_success = check
        # A quick first pass can finish between two taps.
        self._repeat_until = monotonic() + 2 if check.manual else 0
