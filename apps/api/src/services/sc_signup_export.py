"""Sanar y Criar: copy the sign-ups of the free guide to the marketing sheet.

Only accounts that (1) ticked the consent box of the sign-up form, (2) came
for the free guide (never from the test: its result says something about a
child) and (3) verified their email, so nobody can consent for someone else's
address. Sent: first name, last name, email, sign-up date, where she came from
and ``event_id`` (the account's uuid, the same one the browser event carries).

Off unless ``SC_SHEETS_URL`` (a Google Apps Script web app) and
``SC_SHEETS_SECRET`` are set; consents are still recorded and sent later. The
script answers ``{"ok": true}`` and ignores an ``event_id`` it already has, so
a retry never duplicates a row. Nothing here raises into a request, and logs
carry row ids only.
"""

import asyncio
import logging
import os
import re
from datetime import timedelta
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.sc_signup_export.signup_export import SignupExport, utcnow
from src.db.users import User
from src.services.users.sc_return_path import safe_return_path

logger = logging.getLogger(__name__)

ORIGENES = ("guia-gratis", "ventana-web")
CONSENT_VERSION = re.compile(r"^[a-z0-9-]{1,32}$")
INTERVAL_SECONDS = 60
STARTUP_DELAY_SECONDS = 30
BATCH = 25
# From here on every failure is an error in the log; it keeps trying (12 h).
ALERT_ATTEMPTS = 12
_HOSTS = ("script.google.com", "script.googleusercontent.com")


def origen_of(return_path: Any) -> Optional[str]:
    """The guide's origin of a ``/regalo`` path; None for anything else (the
    test, a path with a result, a direct sign-up)."""
    path = safe_return_path(return_path)
    if not path:
        return None
    query = parse_qs(urlsplit(path).query)
    if "resultado" in query:
        return None
    origen = (query.get("origen") or [""])[0].strip().lower()
    return origen if origen in ORIGENES else None


async def record_consent(db_session: AsyncSession, *, user_id: Optional[int], org_id: int, consent: Any,
                         return_path: Any) -> bool:
    """Keep the consent of a new account. ``consent`` is the wording's version,
    sent only when the box is ticked. Never raises."""
    origen = origen_of(return_path)
    if not user_id or origen is None or not isinstance(consent, str) or not CONSENT_VERSION.fullmatch(consent):
        return False
    try:
        db_session.add(SignupExport(user_id=user_id, org_id=org_id, origen=origen, consent_version=consent))
        await db_session.commit()
        return True
    except Exception:
        logger.exception("Sign-up export: could not record the consent of user %s", user_id)
        try:
            await db_session.rollback()
        except Exception:
            pass
        return False


def settings() -> Optional[tuple[str, str]]:
    url = (os.environ.get("SC_SHEETS_URL") or "").strip()
    secret = (os.environ.get("SC_SHEETS_SECRET") or "").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != _HOSTS[0] or len(secret) < 20:
        return None
    return url, secret


def cell(value: Any, limit: int = 200) -> str:
    """Plain text for a sheet: no line breaks, and never a formula."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()[:limit]
    return f"'{text}" if text[:1] in ("=", "+", "-", "@") else text


def payload_of(user: User, row: SignupExport) -> dict:
    return {
        "event_id": user.user_uuid,
        "nombre": cell(user.first_name),
        "apellido": cell(user.last_name),
        "correo": cell(user.email, 320),
        "fecha_registro": row.consent_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "origen": row.origen,
    }


async def _post(url: str, body: dict) -> bool:
    """Apps Script answers with a redirect to its result, read with a GET. Only
    Google's two hosts are followed."""
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        response = await client.post(url, json=body)
        for _ in range(3):
            if response.status_code not in (301, 302, 303, 307, 308):
                break
            target = response.headers.get("location") or ""
            parts = urlsplit(target)
            if parts.scheme != "https" or parts.hostname not in _HOSTS:
                return False
            response = await client.get(target)
        try:
            data = response.json()
        except ValueError:
            return False
        return response.status_code == 200 and isinstance(data, dict) and data.get("ok") is True


async def send_due(db_session: AsyncSession) -> dict:
    stats = {"sent": 0, "failed": 0}
    config = settings()
    if config is None:
        return stats
    url, secret = config
    now = utcnow()
    rows = (await db_session.execute(
        select(SignupExport, User).join(User, User.id == SignupExport.user_id)  # type: ignore[arg-type]
        .where(
            SignupExport.status == "pending",
            SignupExport.next_attempt_at <= now,
            User.email_verified == True,  # noqa: E712
        ).order_by(SignupExport.id).limit(BATCH)
    )).all()
    for row, user in rows:
        row_id = row.id
        try:
            ok = await _post(url, {"secret": secret, **payload_of(user, row)})
        except Exception as exc:
            logger.warning("Sign-up export %s: %s", row_id, type(exc).__name__)
            ok = False
        row.attempts += 1
        if ok:
            row.status, row.sent_at = "sent", utcnow()
            stats["sent"] += 1
        else:
            stats["failed"] += 1
            if row.attempts >= ALERT_ATTEMPTS:
                logger.error("Sign-up export %s: %s failed attempts", row_id, row.attempts)
            row.next_attempt_at = utcnow() + timedelta(minutes=min(2 ** min(row.attempts, 10), 720))
        db_session.add(row)
        await db_session.commit()
    return stats


_task: Optional[asyncio.Task] = None


def _claim() -> bool:
    try:
        from src.core.redis import get_redis_client

        client = get_redis_client()
        return client is None or bool(client.set("sc_signup_export:tick", "1", nx=True, ex=INTERVAL_SECONDS - 10))
    except Exception:
        return True


async def _loop() -> None:
    from src.core.events.database import _async_session_factory

    await asyncio.sleep(STARTUP_DELAY_SECONDS)
    while True:
        try:
            if settings() is not None and _claim():
                async with _async_session_factory() as db_session:
                    stats = await send_due(db_session)
                if any(stats.values()):
                    logger.info("Sign-up export: %s", stats)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Sign-up export tick failed")
        await asyncio.sleep(INTERVAL_SECONDS)


def start() -> None:
    """Start the minute tick. Never raises; no-op in tests."""
    global _task
    if os.getenv("TESTING", "false").lower() == "true" or _task is not None:
        return
    try:
        _task = asyncio.create_task(_loop())
    except Exception:
        logger.exception("Could not start the sign-up export")


async def stop() -> None:
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass
