"""Sanar y Criar: cart purchases paid with Pago Móvil through Skylink Pay
(services/payments/skylink.py and skylink_purchases.py), through the router.

The simulator stands in for Skylink (in memory, no network); the real mode is
exercised with a fake HTTP transport. The rule under test everywhere: a
purchase is paid only when the consultation says "authorized" AND the
buyOrder and the frozen céntimos match.
"""

import hashlib
from types import SimpleNamespace
import hmac
import json
from unittest.mock import patch

import httpx
import pytest
from sqlmodel import select

from src.db.payments.payments import PaymentsOrder
from src.db.payments.purchases import PaymentsPurchase
from src.services.payments import skylink, skylink_purchases
from src.tests.payments.conftest import ORG_ID
from src.tests.payments.test_cart_manual import (  # noqa: F401
    _access,
    _drain_emails,
    _new_offer,
    _quote,
    _rows,
    bcv_source,
    ebook_course,
    ebook_offer,
)

BASE = f"/api/v1/payments/{ORG_ID}"
SIM = "/api/v1/payments/skylink/simulador"


@pytest.fixture(autouse=True)
def skylink_env(monkeypatch):
    for name in ("SKYLINK_MODO", "SKYLINK_CODIGO_COMERCIO", "SKYLINK_API_KEY", "SKYLINK_ID_COMERCIO",
                 "SKYLINK_BASE_URL", "SKYLINK_MONTO_PRUEBA_VES", "SKYLINK_DURACION_MINUTOS",
                 "SKYLINK_TASA_PRUEBA", "SKYLINK_PERMITIR_PRUEBAS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SKYLINK_MODO", "simulador")
    monkeypatch.setenv("SKYLINK_TASA_PRUEBA", "300")
    # The simulator is a test mode: open only in development (or a staging).
    with patch("src.services.payments.skylink._is_development", return_value=True):
        skylink._simulated.clear()
        skylink._rate_cache = None
        skylink_purchases._last_refresh.clear()
        yield monkeypatch


@pytest.fixture
async def panel_on(db, org):
    """Skylink switched on in Pagos › Configuración (what the admin card saves)."""
    from src.db.payments.payments import PaymentsConfig

    cfg = PaymentsConfig(org_id=org.id, provider="manual", enabled=False, active=False,
                         provider_config={"skylink": {"enabled": True}})
    db.add(cfg)
    await db.commit()
    return cfg


async def _skylink_checkout(client, current, user, uuids):
    current.set(user)
    return await client.post(f"{BASE}/cart/checkout",
                             json={"offer_uuids": uuids, "provider": "skylink", "method": "skylink"})


async def _get(client, current, user, purchase_uuid):
    current.set(user)
    return await client.get(f"{BASE}/purchases/{purchase_uuid}")


def _token(purchase_row: PaymentsPurchase) -> str:
    return purchase_row.raw["skylink"]["token"]


async def _purchase_row(db, purchase_uuid) -> PaymentsPurchase:
    (row,) = await _rows(db, PaymentsPurchase, PaymentsPurchase.purchase_uuid == purchase_uuid)
    return row


async def _decide(client, token, decision):
    return await client.post(f"{SIM}/{token}", content=f"decision={decision}&banco=Banesco&referencia=12345678",
                             headers={"content-type": "application/x-www-form-urlencoded"})


class TestClient:
    def test_signature_matches_the_kit(self):
        body = skylink.compact_json({"sessionId": "s", "amount": 100, "buyOrder": "SYC-1", "nested": {"b": 1, "a": None}})
        assert body == '{"amount":100,"buyOrder":"SYC-1","nested":{"a":null,"b":1},"sessionId":"s"}'
        expected = hmac.new(b"k", b"POST\n/p\n1\n" + body.encode(), hashlib.sha256).hexdigest()
        assert skylink.sign_request("k", "POST", "/p", "1", body) == expected
        get = hmac.new(b"k", b"GET\n/p\n1\nnull", hashlib.sha256).hexdigest()
        assert skylink.sign_request("k", "GET", "/p", "1", None) == get

    def test_amounts_and_statuses(self):
        assert skylink.cents_of(2500) == 2500
        assert skylink.cents_of("2500") == 2500
        assert skylink.cents_of("25.00") == 2500
        assert skylink.cents_of("25,5") == 2550
        assert skylink.cents_of(None) is None
        assert skylink.cents_of("abc") is None
        assert skylink.translate_status("AUTHORIZED") == "pagado"
        assert skylink.translate_status("nullified") == "fallido"
        assert skylink.translate_status("expired") == "expirado"
        assert skylink.translate_status("something-new") == "pendiente"

    def test_modes(self, skylink_env):
        skylink_env.setenv("SKYLINK_MODO", "")
        assert skylink.blocked()
        skylink_env.setenv("SKYLINK_MODO", "real")
        assert skylink.problems() == ["SKYLINK_CODIGO_COMERCIO", "SKYLINK_API_KEY"]
        skylink_env.setenv("SKYLINK_CODIGO_COMERCIO", "C1")
        skylink_env.setenv("SKYLINK_API_KEY", "secret")
        assert skylink.environment() == "produccion" and not skylink.blocked()
        skylink_env.setenv("SKYLINK_MONTO_PRUEBA_VES", "20")
        assert skylink.environment() == "prueba" and skylink.test_amount_cents() == 2000
        skylink_env.setenv("SKYLINK_MONTO_PRUEBA_VES", "500")
        assert skylink.environment() == "apagado"
        skylink_env.setenv("SKYLINK_MONTO_PRUEBA_VES", "20")
        with patch("src.services.payments.skylink._is_development", return_value=False):
            assert skylink.blocked()
            skylink_env.setenv("SKYLINK_PERMITIR_PRUEBAS", "1")
            assert not skylink.blocked()
        notices = " ".join(m for _, m in skylink.startup_notices())
        assert "secret" not in notices and "C1" not in notices

    def test_notice_texts(self):
        texts = skylink.notice_texts({"eventType": "transaction.authorized",
                                      "data": {"token": "tok_123456", "buyOrder": "SYC-ABCDEF", "n": [1, "x"]}})
        assert "tok_123456" in texts and "SYC-ABCDEF" in texts


@pytest.mark.usefixtures("panel_on")
class TestQuote:
    async def test_offered_with_the_frozen_bolivares(self, client, current, regular_user, offer):
        quote = await _quote(client, current, regular_user, [offer["offer_uuid"]])
        entry = quote["methods"][0]
        assert entry["method"] == "skylink" and entry["currency"] == "VES"
        assert entry["amount"] == 7500.0  # US$ 25 x 300
        assert entry["test"] is True

    async def test_listed_for_the_offer_pages(self, client, current, offer, skylink_env):
        """The offer pages show «add to cart» from checkout/providers."""
        current.set(None)

        async def cart_methods():
            providers = (await client.get(f"{BASE}/checkout/providers")).json()
            return [m for p in providers if p["provider"] == "manual" for m in p["methods"]]

        assert await cart_methods() == ["skylink"]
        skylink_env.setenv("SKYLINK_MODO", "real")
        skylink_env.setenv("SKYLINK_CODIGO_COMERCIO", "C1")
        skylink_env.setenv("SKYLINK_API_KEY", "secret")
        skylink_env.setenv("SKYLINK_MONTO_PRUEBA_VES", "20")
        assert await cart_methods() == []  # a real-money test is not for the public
        skylink_env.setenv("SKYLINK_MODO", "")
        assert await cart_methods() == []

    async def test_off_when_not_configured(self, client, current, regular_user, offer, skylink_env):
        skylink_env.setenv("SKYLINK_MODO", "")
        quote = await _quote(client, current, regular_user, [offer["offer_uuid"]])
        assert all(m["method"] != "skylink" for m in quote["methods"])
        response = await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])
        assert response.status_code == 400

    async def test_real_money_test_only_for_admins(self, client, current, regular_user, admin_user, offer,
                                                   skylink_env):
        skylink_env.setenv("SKYLINK_MODO", "real")
        skylink_env.setenv("SKYLINK_CODIGO_COMERCIO", "C1")
        skylink_env.setenv("SKYLINK_API_KEY", "secret")
        skylink_env.setenv("SKYLINK_MONTO_PRUEBA_VES", "20")
        cfg = SimpleNamespace(provider_config={"skylink": {"enabled": True}})
        assert not skylink_purchases.offered_to(False, cfg)
        assert skylink_purchases.offered_to(True, cfg)
        response = await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])
        assert response.status_code == 400


@pytest.mark.usefixtures("panel_on")
class TestFlow:
    async def test_approved_grants_access_once(self, client, current, db, regular_user, offer, course,
                                               sent_emails):
        response = await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["method"] == "skylink" and body["status"] == "pending"
        assert body["pay_currency"] == "VES" and body["pay_amount"] == 7500.0
        assert body["skylink"]["payment_url"].startswith("http")
        assert body["payment"] is None and body["can_cancel"] is False
        row = await _purchase_row(db, body["purchase_uuid"])
        assert row.provider == "skylink" and row.raw["skylink"]["amount_cents"] == 750000
        token = _token(row)
        assert "token" not in json.dumps(body["skylink"])

        # The simulator page and its decision.
        page = await client.get(f"{SIM}/{token}")
        assert page.status_code == 200 and "Bs. 7.500,00" in page.text and row.code in page.text
        decided = await _decide(client, token, "aprobar")
        assert decided.status_code == 303
        assert decided.headers["location"].endswith(f"/store/pago/resultado?token_ws={token}")

        # Back with token_ws: which purchase, consulted before answering.
        current.set(regular_user)
        back = await client.get(f"{BASE}/purchases/skylink/{token}")
        assert back.status_code == 200 and back.json() == {"purchase_uuid": body["purchase_uuid"]}
        paid = (await _get(client, current, regular_user, body["purchase_uuid"])).json()
        assert paid["status"] == "paid"
        assert paid["skylink"]["reference"] == "12345678" and paid["skylink"]["payment_url"] is None
        assert (await _access(client, current, regular_user, course))["has_access"] is True
        orders = await _rows(db, PaymentsOrder, PaymentsOrder.user_id == regular_user.id)
        assert [o.status for o in orders] == ["paid"]
        assert orders[0].raw["environment"] == "sandbox"  # simulator: out of the sales figures

        # Consulting again (sweep, notice) changes nothing and sends no second email.
        await skylink_purchases.sweep_once(db)
        await skylink_purchases.refresh_purchase(db, None, row.id, force=True)
        await _drain_emails_now()
        subjects = [c.kwargs["subject"] for c in sent_emails.call_args_list]
        assert sum("acceso" in s.lower() for s in subjects) <= 1

    async def test_rejected_and_late_approval(self, client, current, db, regular_user, offer, course):
        first = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        token = _token(await _purchase_row(db, first["purchase_uuid"]))
        await _decide(client, token, "rechazar")
        rejected = (await _get(client, current, regular_user, first["purchase_uuid"])).json()
        assert rejected["status"] == "rejected"
        assert "no aprobó" in rejected["reject_reason"]
        assert (await _access(client, current, regular_user, course))["has_access"] is False

        # A new try is a new purchase (the rejected one no longer blocks it).
        second = await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])
        assert second.status_code == 201, second.text
        second = second.json()
        assert second["purchase_uuid"] != first["purchase_uuid"]
        token2 = _token(await _purchase_row(db, second["purchase_uuid"]))
        await _decide(client, token2, "aprobar-tarde")
        skylink_purchases._last_refresh.clear()
        assert (await _get(client, current, regular_user, second["purchase_uuid"])).json()["status"] == "pending"
        skylink._simulated[token2].approve_at = 0  # the 10 seconds went by
        skylink_purchases._last_refresh.clear()
        assert (await _get(client, current, regular_user, second["purchase_uuid"])).json()["status"] == "paid"

    async def test_double_click_reuses_the_charge(self, client, current, regular_user, offer):
        a = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        b = await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])
        assert b.status_code == 201
        assert b.json()["purchase_uuid"] == a["purchase_uuid"]
        assert len(skylink._simulated) == 1

    async def test_mismatch_is_never_paid(self, client, current, db, regular_user, offer, course):
        body = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        row = await _purchase_row(db, body["purchase_uuid"])
        token = _token(row)
        skylink._simulated[token].amount = 100  # Skylink says Bs. 1,00 was paid
        await _decide(client, token, "aprobar")
        result = (await _get(client, current, regular_user, body["purchase_uuid"])).json()
        assert result["status"] == "rejected" and result["skylink"]["mismatch"] is True
        assert (await _access(client, current, regular_user, course))["has_access"] is False

        # Another purchase's buyOrder: not paid either.
        skylink_purchases._last_refresh.clear()
        other = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        token2 = _token(await _purchase_row(db, other["purchase_uuid"]))
        skylink._simulated[token2].buy_order = "SYC-OTRO00"
        await _decide(client, token2, "aprobar")
        assert (await _get(client, current, regular_user, other["purchase_uuid"])).json()["status"] == "rejected"

    async def test_return_is_only_for_the_buyer(self, client, current, db, regular_user, outsider, offer):
        body = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        token = _token(await _purchase_row(db, body["purchase_uuid"]))
        current.set(outsider)
        assert (await client.get(f"{BASE}/purchases/skylink/{token}")).status_code == 404
        assert (await client.get(f"{BASE}/purchases/skylink/bad%20token")).status_code == 404
        current.set(regular_user)
        cancel = await client.post(f"{BASE}/purchases/{body['purchase_uuid']}/cancel")
        assert cancel.status_code == 409

    async def test_skylink_down_cancels_the_new_purchase(self, client, current, db, regular_user, offer):
        async def boom(**_):
            raise skylink.SkylinkError("caído")

        with patch.object(skylink, "create_charge", new=boom):
            response = await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])
        assert response.status_code == 503
        (row,) = await _rows(db, PaymentsPurchase)
        assert row.status == "cancelled"
        # Nothing blocks a new try.
        assert (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).status_code == 201

    async def test_late_payment_of_an_expired_purchase_still_counts(self, client, current, db, regular_user,
                                                                    offer, course):
        body = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        row = await _purchase_row(db, body["purchase_uuid"])
        token = _token(row)
        row.status = "expired"
        db.add(row)
        await db.commit()
        await _decide(client, token, "aprobar")
        stats = await skylink_purchases.sweep_once(db)
        assert stats == {"checked": 1, "paid": 1}
        assert (await _get(client, current, regular_user, body["purchase_uuid"])).json()["status"] == "paid"
        assert (await _access(client, current, regular_user, course))["has_access"] is True


@pytest.mark.usefixtures("panel_on")
class TestReviewFixes:
    async def test_admin_cannot_reject_a_pending_skylink_purchase(self, client, current, db, regular_user,
                                                                  admin_user, offer, course):
        body = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        token = _token(await _purchase_row(db, body["purchase_uuid"]))
        current.set(admin_user)
        refused = await client.post(f"{BASE}/purchases/{body['purchase_uuid']}/reject",
                                    json={"reason": "No llegó el comprobante"})
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == "SKYLINK_AUTOMATIC"
        assert (await _purchase_row(db, body["purchase_uuid"])).status == "pending"
        await _decide(client, token, "aprobar")
        assert (await _get(client, current, regular_user, body["purchase_uuid"])).json()["status"] == "paid"

    async def test_sweep_finishes_a_paid_purchase_without_access(self, client, current, db, regular_user,
                                                                  offer, course):
        body = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        token = _token(await _purchase_row(db, body["purchase_uuid"]))
        await _decide(client, token, "aprobar")

        async def crash(*args, **kwargs):
            raise RuntimeError("restart half way")

        with patch.object(skylink_purchases, "finish_paid", new=crash):
            # refresh_purchase never raises: the failure is logged.
            await skylink_purchases.refresh_purchase(db, None, (await _purchase_row(db, body["purchase_uuid"])).id,
                                                     force=True)
        row = await _purchase_row(db, body["purchase_uuid"])
        assert row.status == "paid"
        assert (await _access(client, current, regular_user, course))["has_access"] is False
        await skylink_purchases.sweep_once(db)
        assert (await _access(client, current, regular_user, course))["has_access"] is True

    async def test_closed_order_gets_the_contact_number(self, client, current, db, regular_user, admin_user,
                                                        offer):
        current.set(admin_user)
        saved = await client.put(f"{BASE}/manual/settings", json={"whatsapp": "584128824634", "enabled": False})
        assert saved.status_code == 200, saved.text
        body = (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).json()
        assert body["whatsapp_number"] is None
        token = _token(await _purchase_row(db, body["purchase_uuid"]))
        await _decide(client, token, "rechazar")
        closed = (await _get(client, current, regular_user, body["purchase_uuid"])).json()
        assert closed["status"] == "rejected" and closed["whatsapp_number"] == "584128824634"
        assert closed["payment"] is None and closed["whatsapp_url"] is None


class TestPanelSwitch:
    async def test_off_until_the_admin_turns_it_on(self, client, current, regular_user, admin_user, offer):
        quote = await _quote(client, current, regular_user, [offer["offer_uuid"]])
        assert all(m["method"] != "skylink" for m in quote["methods"])
        assert (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).status_code == 400

        current.set(admin_user)
        state = (await client.get(f"{BASE}/skylink/settings")).json()
        assert state["enabled"] is False and state["ready"] is True and state["offered"] is False
        assert state["return_url"].endswith("/store/pago/resultado")
        assert state["notify_url"].endswith("/api/v1/payments/skylink/aviso")
        on = await client.put(f"{BASE}/skylink/settings", json={"enabled": True})
        assert on.status_code == 200 and on.json()["offered"] is True

        quote = await _quote(client, current, regular_user, [offer["offer_uuid"]])
        assert quote["methods"][0]["method"] == "skylink"
        assert (await _skylink_checkout(client, current, regular_user, [offer["offer_uuid"]])).status_code == 201

        current.set(admin_user)
        off = await client.put(f"{BASE}/skylink/settings", json={"enabled": False})
        assert off.json()["enabled"] is False
        quote = await _quote(client, current, regular_user, [offer["offer_uuid"]])
        assert all(m["method"] != "skylink" for m in quote["methods"])

    async def test_cannot_turn_on_without_the_server_config(self, client, current, admin_user, offer,
                                                            skylink_env):
        skylink_env.setenv("SKYLINK_MODO", "real")
        current.set(admin_user)
        state = (await client.get(f"{BASE}/skylink/settings")).json()
        assert state["ready"] is False
        assert state["missing"] == ["SKYLINK_CODIGO_COMERCIO", "SKYLINK_API_KEY"]
        refused = await client.put(f"{BASE}/skylink/settings", json={"enabled": True})
        assert refused.status_code == 400
        assert refused.json()["detail"]["code"] == "SKYLINK_NOT_CONFIGURED"
        assert "secret" not in refused.text
        skylink_env.setenv("SKYLINK_CODIGO_COMERCIO", "C1")
        skylink_env.setenv("SKYLINK_API_KEY", "secret")
        state = (await client.get(f"{BASE}/skylink/settings")).json()
        assert state["ready"] is True and state["environment"] == "produccion"
        assert "secret" not in json.dumps(state) and "C1" not in json.dumps(state)

    async def test_switch_survives_saving_pago_movil(self, client, current, admin_user, offer):
        current.set(admin_user)
        await client.put(f"{BASE}/skylink/settings", json={"enabled": True})
        saved = await client.put(f"{BASE}/manual/settings", json={"whatsapp": "584128824634"})
        assert saved.status_code == 200, saved.text
        assert (await client.get(f"{BASE}/skylink/settings")).json()["enabled"] is True

    async def test_only_admins(self, client, current, regular_user):
        current.set(regular_user)
        assert (await client.get(f"{BASE}/skylink/settings")).status_code in (401, 403)
        assert (await client.put(f"{BASE}/skylink/settings", json={"enabled": True})).status_code in (401, 403)


@pytest.mark.usefixtures("panel_on")
class TestRealNotice:
    """Real mode against a fake Skylink (httpx transport)."""

    @pytest.fixture
    def real(self, skylink_env):
        skylink_env.setenv("SKYLINK_MODO", "real")
        skylink_env.setenv("SKYLINK_CODIGO_COMERCIO", "COM-1")
        skylink_env.setenv("SKYLINK_API_KEY", "llave-secreta")
        state = {"charges": {}, "requests": []}

        def handler(request: httpx.Request) -> httpx.Response:
            state["requests"].append(request)
            path = request.url.path
            ts = request.headers["x-timestamp"]
            body = request.content.decode() if request.content else None
            assert request.headers["x-signature"] == skylink.sign_request(
                "llave-secreta", request.method, path, ts, body)
            if path == "/api/v1/merchant/rates/bcv":
                return httpx.Response(200, json={"success": True, "data": {"rate": "0", "raw": {"tipocambio": 400}}})
            if path == "/api/v1/merchant/transactions" and request.method == "POST":
                sent = json.loads(body)
                token = f"tok{len(state['charges']) + 1:08d}"
                state["charges"][token] = {**sent, "status": "created"}
                return httpx.Response(200, json={"success": True, "data": {
                    "token": token, "url": f"https://pay.example/{token}", "amount": sent["amount"]}})
            if path.startswith("/api/v1/merchant/transactions/token/"):
                charge = state["charges"][path.rsplit("/", 1)[1]]
                return httpx.Response(200, json={"success": True, "data": {
                    "status": charge["status"], "amount": f"{charge['amount'] / 100:.2f}",
                    "buyOrder": charge["buyOrder"], "paymentMethod": "PAGO_MOVIL",
                    "bankName": "Banesco", "bankReference": "998877"}})
            return httpx.Response(404, json={"success": False, "message": "no"})

        skylink._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        yield state
        skylink._client = None

    def _sign(self, body: bytes) -> str:
        return hmac.new(b"llave-secreta", body, hashlib.sha256).hexdigest()

    async def test_notice_confirms_only_after_consulting(self, client, current, db, admin_user, offer, real,
                                                         course):
        response = await _skylink_checkout(client, current, admin_user, [offer["offer_uuid"]])
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["pay_amount"] == 10000.0  # US$ 25 x 400 (raw.tipocambio)
        (token,) = real["charges"]
        sent = real["charges"][token]
        assert sent["amount"] == 1000000 and sent["currency"] == "VES" and sent["buyOrder"] == body["code"]
        assert real["requests"][-1].headers["x-commerce-id"] == "COM-1"

        notice = json.dumps({"eventType": "transaction.authorized", "data": {"token": token}}).encode()
        # Unsigned or wrongly signed: refused.
        assert (await client.post("/api/v1/payments/skylink/aviso", content=notice)).status_code == 401
        bad = await client.post("/api/v1/payments/skylink/aviso", content=notice, headers={"x-signature": "00"})
        assert bad.status_code == 401
        # Signed but Skylink still says "created": nothing changes.
        ok = await client.post("/api/v1/payments/skylink/aviso", content=notice,
                               headers={"x-signature": self._sign(notice)})
        assert ok.status_code == 200
        assert (await _purchase_row(db, body["purchase_uuid"])).status == "pending"
        # Paid at Skylink: the notice makes us consult, and it matches.
        real["charges"][token]["status"] = "authorized"
        ok = await client.post("/api/v1/payments/skylink/aviso", content=notice,
                               headers={"x-signature": self._sign(notice)})
        assert ok.status_code == 200
        row = await _purchase_row(db, body["purchase_uuid"])
        assert row.status == "paid" and row.bank_reference == "998877"
        # An unknown charge: 200 so Skylink stops retrying.
        other = json.dumps({"eventType": "transaction.authorized", "data": {"token": "desconocido1"}}).encode()
        assert (await client.post("/api/v1/payments/skylink/aviso", content=other,
                                  headers={"x-signature": self._sign(other)})).status_code == 200

    async def test_notice_refused_outside_real_mode(self, client, skylink_env):
        response = await client.post("/api/v1/payments/skylink/aviso", content=b"{}",
                                     headers={"x-signature": "x"})
        assert response.status_code == 503


async def _drain_emails_now():
    from src.services.payments import purchase_emails

    await purchase_emails.drain_background_tasks()


async def test_token_masked_in_access_log():
    import logging

    skylink_purchases.install_log_mask()
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4", "GET", "/api/v1/payments/1/purchases/skylink/abcdef123456", "1.1", 200),
                               None)
    for f in logging.getLogger("uvicorn.access").filters:
        f.filter(record)
    assert "abcdef123456" not in record.getMessage()
    assert "/purchases/skylink/***" in record.getMessage()
