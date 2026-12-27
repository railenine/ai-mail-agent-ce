"""Owner TOTP verification and persistent replay/rate controls (SQLite/PostgreSQL)."""
import base64
import hmac
import re
import secrets

from sqlalchemy import case, delete, text, update

from src.db.panel_session import PanelChallenge, PanelCounter

CHALLENGE_LIFETIME = 300
ATTEMPT_WINDOW = 300
MAX_ATTEMPTS = 5


def matching_step(seed: bytes, code: str, now: int) -> int | None:
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    current = now // 30
    for step in (current, current - 1, current + 1):
        mac = hmac.digest(seed, step.to_bytes(8, "big"), "sha1")
        offset = mac[-1] & 15
        value = int.from_bytes(mac[offset:offset + 4], "big") & 0x7fffffff
        if hmac.compare_digest(code, f"{value % 1000000:06d}"):
            return step
    return None


async def issue(db, target, digest, now):
    raw = secrets.token_urlsafe(32)
    await db.execute(delete(PanelChallenge).where(PanelChallenge.expires_at <= now))
    db.add(PanelChallenge(digest=digest("challenge:" + raw), target=target,
                          expires_at=now + CHALLENGE_LIFETIME))
    return raw


def _counter_id(seed: bytes) -> str:
    return hmac.digest(seed, b"panel-totp-counter/v1", "sha256").hex()


async def record_enrollment(db, seed_text: str, step: int, now: int):
    """Reserve the verified step before enabling sign-in, even on a setup retry."""
    await db.execute(text(
        "INSERT INTO panel_totp_counters (key_id, last_step, window_start, attempts) "
        "VALUES (:key_id, :step, :now, 0) ON CONFLICT (key_id) DO UPDATE "
        "SET last_step = excluded.last_step "
        "WHERE panel_totp_counters.last_step < excluded.last_step"),
        {"key_id": _counter_id(base64.b32decode(seed_text)), "step": step, "now": now})


async def verify(db, challenge_digest: str, seed_text: str, code: str, now: int):
    # The first statement locks the live challenge before any reads. This also
    # avoids a deferred SQLite read transaction trying to upgrade to a writer.
    target = await db.scalar(update(PanelChallenge).where(
        PanelChallenge.digest == challenge_digest, PanelChallenge.expires_at > now,
    ).values(expires_at=PanelChallenge.expires_at).returning(PanelChallenge.target))
    if target is None:
        return None, 410
    seed = base64.b32decode(seed_text)
    key_id = _counter_id(seed)
    await db.execute(text(
        "INSERT INTO panel_totp_counters (key_id, last_step, window_start, attempts) "
        "VALUES (:key_id, -1, :now, 0) ON CONFLICT (key_id) DO NOTHING"),
        {"key_id": key_id, "now": now})
    expired = PanelCounter.window_start <= now - ATTEMPT_WINDOW
    # Atomic quota across tabs, workers and newly issued challenges.
    attempt = await db.scalar(update(PanelCounter).where(
        PanelCounter.key_id == key_id, expired | (PanelCounter.attempts < MAX_ATTEMPTS),
    ).values(window_start=case((expired, now), else_=PanelCounter.window_start),
             attempts=case((expired, 1), else_=PanelCounter.attempts + 1)).returning(PanelCounter.attempts))
    if attempt is None:
        return target, 429
    step = matching_step(seed, code, now)
    if step is None:
        return target, 401
    fresh = await db.scalar(update(PanelCounter).where(
        PanelCounter.key_id == key_id, PanelCounter.last_step < step,
    ).values(last_step=step, attempts=0, window_start=now).returning(PanelCounter.last_step))
    if fresh is None:
        return target, 401
    await db.execute(delete(PanelChallenge).where(PanelChallenge.digest == challenge_digest))
    return target, 200
