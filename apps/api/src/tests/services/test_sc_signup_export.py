"""Sanar y Criar: consented sign-ups copied to the marketing sheet."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlmodel import select

from src.db.sc_signup_export.signup_export import SignupExport, utcnow
from src.services import sc_signup_export as export

URL = "https://script.google.com/macros/s/abc/exec"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("SC_SHEETS_URL", URL)
    monkeypatch.setenv("SC_SHEETS_SECRET", "s" * 32)


def test_only_the_guide_counts():
    assert export.origen_of("/regalo?origen=guia-gratis&guia=1") == "guia-gratis"
    assert export.origen_of("/regalo?origen=ventana-web") == "ventana-web"
    for path in ("/regalo?origen=test", "/regalo?resultado=cita&origen=guia-gratis",
                 "/regalo?resultado=&origen=guia-gratis&resultado=cita", "/regalo", None, "/otra?origen=guia-gratis"):
        assert export.origen_of(path) is None


def test_cells_are_never_formulas():
    assert export.cell("=IMPORTXML(1)") == "'=IMPORTXML(1)"
    assert export.cell("\t+1") == "'+1"
    assert export.cell("Ana\nMaría") == "Ana María"


def test_settings(monkeypatch):
    monkeypatch.setenv("SC_SHEETS_SECRET", "s" * 32)
    for url in ("", "http://script.google.com/x", "https://evil.com/script.google.com"):
        monkeypatch.setenv("SC_SHEETS_URL", url)
        assert export.settings() is None
    monkeypatch.setenv("SC_SHEETS_URL", URL)
    assert export.settings() == (URL, "s" * 32)
    monkeypatch.setenv("SC_SHEETS_SECRET", "corto")
    assert export.settings() is None


async def _consent(db, user, org, consent="2026-11", path="/regalo?origen=guia-gratis"):
    return await export.record_consent(db, user_id=user.id, org_id=org.id, consent=consent, return_path=path)


async def test_no_row_without_the_box_or_from_the_test(db, org, regular_user):
    for consent in (None, False, True, "", "Versión!"):
        assert not await _consent(db, regular_user, org, consent=consent)
    assert not await _consent(db, regular_user, org, path="/regalo?resultado=cita&origen=test")
    assert (await db.execute(select(SignupExport))).first() is None


async def _verify(db, user, value):
    from src.db.users import User

    row = await db.get(User, user.id)
    row.email_verified = value
    row.first_name = "=Ana"
    db.add(row)
    await db.commit()


async def test_waits_for_the_verified_email_and_sends_once(db, org, regular_user, configured):
    assert await _consent(db, regular_user, org)
    await _verify(db, regular_user, False)
    with patch.object(export, "_post", new=AsyncMock(return_value=True)) as post:
        assert await export.send_due(db) == {"sent": 0, "failed": 0}
        await _verify(db, regular_user, True)
        assert (await export.send_due(db))["sent"] == 1
        assert (await export.send_due(db))["sent"] == 0
    body = post.call_args.args[1]
    assert set(body) == {"secret", "event_id", "nombre", "apellido", "correo", "fecha_registro", "origen"}
    assert body["nombre"] == "'=Ana" and body["origen"] == "guia-gratis"


async def test_withdrawn_is_never_sent(db, org, regular_user, configured):
    await _consent(db, regular_user, org)
    await _verify(db, regular_user, True)
    row = (await db.execute(select(SignupExport))).scalars().one()
    row.status = "withdrawn"
    db.add(row)
    await db.commit()
    with patch.object(export, "_post", new=AsyncMock(return_value=True)) as post:
        await export.send_due(db)
    post.assert_not_called()


async def test_keeps_retrying(db, org, regular_user, configured):
    await _consent(db, regular_user, org)
    await _verify(db, regular_user, True)
    with patch.object(export, "_post", new=AsyncMock(side_effect=httpx.ConnectError("x"))):
        assert (await export.send_due(db))["failed"] == 1
        assert (await export.send_due(db))["failed"] == 0  # waits before trying again
        for _ in range(export.ALERT_ATTEMPTS + 2):
            row = (await db.execute(select(SignupExport))).scalars().one()
            row.next_attempt_at = utcnow() - timedelta(seconds=1)
            db.add(row)
            await db.commit()
            await export.send_due(db)
        row = (await db.execute(select(SignupExport))).scalars().one()
        assert row.status == "pending"
        row.consent_at = utcnow() - timedelta(days=90)  # however long the sheet was off
        row.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.add(row)
        await db.commit()
    with patch.object(export, "_post", new=AsyncMock(return_value=True)):
        assert (await export.send_due(db))["sent"] == 1


async def test_off_without_configuration(db, org, regular_user, monkeypatch):
    monkeypatch.delenv("SC_SHEETS_URL", raising=False)
    await _consent(db, regular_user, org)
    await _verify(db, regular_user, True)
    with patch.object(export, "_post", new=AsyncMock()) as post:
        await export.send_due(db)
    post.assert_not_called()


async def test_follows_only_google(monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url)))
        if request.method == "POST":
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(export.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    target = "https://script.googleusercontent.com/macros/echo?x=1"
    assert await export._post(URL, {"a": 1}) is True
    assert seen[1][0] == "GET"
    target = "https://evil.example/x"
    assert await export._post(URL, {"a": 1}) is False
    assert not any("evil" in url for _, url in seen)
