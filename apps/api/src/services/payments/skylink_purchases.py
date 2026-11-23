"""Sanar y Criar: cart purchases paid with Pago Móvil through Skylink Pay.

The buyer picks «Pago Móvil (Skylink)» in the cart. ``cart_checkout`` creates
an ordinary purchase (``method="skylink"``, ``provider="skylink"``; its child
orders keep ``provider="manual"`` so the cart's pending guard and every
purchase read work unchanged) with the bolívares FROZEN at Skylink's BCV rate,
then ``open_charge`` creates the charge at Skylink and the browser goes to
its page. She pays there and comes back to ``/store/pago/resultado?token_ws=``.

Golden rule (``apply_consultation``): a purchase is paid only when
``skylink.consult_charge(token)`` says "authorized" AND its buyOrder is the
purchase code AND its amount is exactly the frozen céntimos. The return to
the site and the notice (webhook) only say which charge to consult. Who
consults: the purchase page while it is pending (``refresh_purchase``,
throttled), the notice, and a sweep every 90 seconds (``sweep_once``) over the
purchases of the last 3 days that Skylink has not closed yet.

A paid purchase goes through the same steps as one confirmed by hand
(duplicates cancelled, fulfillment, one access email). Test modes
(simulator, or real with SKYLINK_MONTO_PRUEBA_VES) mark the purchase
``raw.skylink.test`` and its orders ``environment="sandbox"``, so the sales
figures skip them; with real money only org admins can use it, so a
Bs. 20 test never sells a product to a visitor.

What is kept in ``purchase.raw["skylink"]``: token, payment_url, amount_cents,
rate, test, link_expires_at, last_status, final, payment {method, bank,
reference}, mismatch. The token opens the purchase: it is never logged.
"""

import asyncio
import logging
import re
import time
from datetime import timedelta
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException, Request
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.payments.purchases import PaymentsPurchase
from src.services.payments import manual_methods as mm
from src.services.payments import skylink
from src.services.payments.checkout import _capture_lock, _is_org_admin
from src.services.payments.common import as_utc, iso, utcnow

logger = logging.getLogger(__name__)

PROVIDER = "skylink"
METHOD = mm.SKYLINK
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{8,200}$")
# The sweep looks this far back (a late payment of an expired purchase still counts).
SWEEP_LOOKBACK = timedelta(days=3)
SWEEP_INTERVAL_SECONDS = 90
SWEEP_STARTUP_DELAY_SECONDS = 45
# The purchase page polls: Skylink is asked at most once per purchase in this window.
REFRESH_EVERY_SECONDS = 4
# A purchase stays "pending" a bit longer than its link, so a payment made at
# the last minute is still pending (not expired) when Skylink confirms it.
EXPIRY_MARGIN = timedelta(minutes=5)

MISMATCH_REASON = "El pago que recibimos no coincide con este pedido. Escríbenos y lo revisamos."
FAILED_REASON = "Skylink no aprobó el pago. Puedes intentarlo de nuevo desde el carrito."
OPEN_FAILED_MESSAGE = "No pudimos abrir el pago con Skylink. Intenta de nuevo en unos minutos."
UNAVAILABLE_MESSAGE = "Pago Móvil con Skylink no está disponible en este momento."


def _error(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def info_of(purchase: PaymentsPurchase) -> dict:
    value = (purchase.raw or {}).get("skylink")
    return dict(value) if isinstance(value, dict) else {}


def token_of(purchase: PaymentsPurchase) -> Optional[str]:
    token = info_of(purchase).get("token")
    return token if isinstance(token, str) and token else None


def is_skylink(purchase: Optional[PaymentsPurchase]) -> bool:
    return purchase is not None and purchase.method == METHOD


# ------------------------------------------------------------ availability


def panel_enabled(cfg) -> bool:
    """Its switch in Pagos › Configuración (``provider_config["skylink"]`` of
    the org's manual config row). Off until an admin turns it on."""
    stored = (getattr(cfg, "provider_config", None) or {}).get("skylink")
    return isinstance(stored, dict) and stored.get("enabled") is True


def offered_to(is_admin: bool, cfg) -> bool:
    """The cart offers Skylink: switched on in the panel, configured in the
    server (not closed), and a real-money test only to admins."""
    if not panel_enabled(cfg) or skylink.blocked():
        return False
    return skylink.environment() != "prueba" or is_admin


async def quote_entry(amount_usd: Decimal, is_admin: bool, cfg) -> Optional[dict]:
    """The cart quote's ``methods`` entry, or None when not offered."""
    if not offered_to(is_admin, cfg):
        return None
    rate = await skylink.bcv_rate()
    entry = {"method": METHOD, "currency": "VES", "rate": rate, "rate_date": None, "rate_source": "skylink",
             "test": skylink.test_mode(), "amount": None, "error": None}
    if rate is None:
        entry["error"] = "FX_UNAVAILABLE"
        return entry
    from src.services.payments.fx import caracas_today

    entry["rate_date"] = caracas_today().isoformat()
    test_cents = skylink.test_amount_cents()
    entry["amount"] = (test_cents / 100 if test_cents is not None
                       else float(_ves(amount_usd, Decimal(str(rate)))))
    return entry


def _ves(amount_usd: Decimal, rate: Decimal) -> Decimal:
    from src.services.payments.fx import to_ves

    return to_ves(amount_usd, rate)


def plan(amount_usd: Decimal, rate: float) -> dict:
    """What a new purchase freezes: the bolívares it charges and how long it lives."""
    test_cents = skylink.test_amount_cents()
    amount_ves = (Decimal(test_cents) / 100 if test_cents is not None
                  else _ves(amount_usd, Decimal(str(rate)))).quantize(Decimal("0.01"))
    minutes = skylink.charge_minutes()
    return {
        "amount_ves": amount_ves,
        "amount_cents": int(amount_ves * 100),
        "rate": rate,
        "test": skylink.test_mode(),
        "environment": skylink.environment(),
        "minutes": minutes,
        "expires_in": timedelta(minutes=minutes) + EXPIRY_MARGIN,
    }


# ------------------------------------------------- panel (Pagos › Configuración)

SWITCH_UNREADY = "Para activarlo, primero hay que configurar Skylink en el servidor (Railway): falta {missing}."
SWITCH_BLOCKED = (
    "Skylink está en modo de prueba y en el sitio público ese modo está cerrado. "
    "Para la prueba de Bs. 20 falta SKYLINK_PERMITIR_PRUEBAS=1 en Railway."
)


def _notify_url(request: Optional[Request]) -> str:
    from src.services.payments.common import platform_base_url

    if skylink._is_development():
        base = _api_base(request)  # the API has its own port in development
    else:
        base = platform_base_url(request)  # the platform serves /api on its own domain
    return f"{base}/api/v1/payments/skylink/aviso"


def settings_state(cfg, request: Optional[Request]) -> dict:
    """What the card shows: the switch, whether the server is ready (variable
    names only, never values), the mode and the two URLs for Skylink's panel."""
    from src.services.payments.common import platform_base_url

    environment = skylink.environment()
    missing = [] if skylink.mode() != "apagado" else ["SKYLINK_MODO"]
    missing += [m.split(" ")[0] for m in skylink.problems() if not m.startswith("SKYLINK_MODO")]
    test_cents = skylink.test_amount_cents()
    enabled = panel_enabled(cfg)
    return {
        "enabled": enabled,
        # The server side is complete and open: the switch can be turned on.
        "ready": not skylink.blocked(),
        "environment": environment,
        "missing": missing,
        "test_amount_ves": test_cents / 100 if test_cents is not None and environment == "prueba" else None,
        "admins_only": environment == "prueba",
        # What buyers see right now.
        "offered": enabled and not skylink.blocked(),
        "return_url": f"{platform_base_url(request)}/store/pago/resultado",
        "notify_url": _notify_url(request),
    }


async def get_settings(db_session: AsyncSession, request: Optional[Request], org_id: int) -> dict:
    from src.services.payments.purchases import manual_config

    return settings_state(await manual_config(db_session, org_id), request)


async def update_settings(db_session: AsyncSession, request: Optional[Request], org_id: int,
                          enabled) -> dict:
    """Turn the switch on or off. Turning it on needs the server configured
    (and, for a real-money test on the public site, opened on purpose)."""
    from sqlalchemy.exc import IntegrityError

    from src.db.payments.payments import PaymentsConfig
    from src.services.payments.purchases import PROVIDER_ID, manual_config, purchase_error

    if not isinstance(enabled, bool):
        raise _error(400, "INVALID_FIELD", "Indica si Skylink está activo.", field="enabled")
    if enabled and skylink.blocked():
        state = settings_state(None, request)
        if state["missing"]:
            raise _error(400, "SKYLINK_NOT_CONFIGURED",
                         SWITCH_UNREADY.format(missing=", ".join(state["missing"])), missing=state["missing"])
        raise _error(400, "SKYLINK_BLOCKED", SWITCH_BLOCKED)
    cfg = await manual_config(db_session, org_id, for_update=True)
    if cfg is None:
        cfg = PaymentsConfig(org_id=org_id, provider=PROVIDER_ID, enabled=False, active=False, provider_config={})
    was = panel_enabled(cfg)
    stored = dict(cfg.provider_config or {})
    stored["skylink"] = {"enabled": enabled}
    cfg.provider_config = stored
    cfg.update_date = utcnow()
    db_session.add(cfg)
    try:
        await db_session.commit()
    except IntegrityError:
        await db_session.rollback()
        raise purchase_error("CONFLICT")
    await db_session.refresh(cfg)
    if was != enabled:
        logger.info("Skylink of org %s switched %s in the panel", org_id, "on" if enabled else "off")
    return settings_state(cfg, request)


# ------------------------------------------------------------ the charge


def _api_base(request: Optional[Request]) -> str:
    """Where this API is reached (the simulator's page lives here)."""
    if request is None:
        return ""
    base = str(request.base_url).rstrip("/")
    proto = request.headers.get("x-forwarded-proto")
    if proto in ("http", "https") and base.startswith(("http://", "https://")):
        base = proto + base[base.index("://"):]
    return base


async def open_charge(db_session: AsyncSession, request: Optional[Request], purchase_id: int) -> dict:
    """Create the Skylink charge of a new purchase and keep its token and
    link. If Skylink fails, the purchase is cancelled (nothing was charged)
    and the buyer gets a 503."""
    from src.services.payments.purchases import _close_children, _locked_purchase, _payload

    purchase = await db_session.get(PaymentsPurchase, purchase_id)
    info = info_of(purchase)
    try:
        charge = await skylink.create_charge(
            buy_order=purchase.code,
            session_id=purchase.purchase_uuid,
            amount_cents=int(info["amount_cents"]),
            api_base=_api_base(request),
        )
        problem = None
        if charge.amount_cents is not None and charge.amount_cents != int(info["amount_cents"]):
            # Never send her to pay an amount that is not the purchase's.
            problem = "amount_mismatch"
    except (skylink.SkylinkError, skylink.SkylinkNotConfigured) as exc:
        charge, problem = None, str(exc)

    async with _capture_lock(f"purchase:{purchase_id}"):
        purchase = await _locked_purchase(db_session, purchase_id)
        info = info_of(purchase)
        now = utcnow()
        if problem is None and charge is not None:
            info.update({
                "token": charge.token,
                "payment_url": charge.payment_url,
                "link_expires_at": iso(now + timedelta(minutes=int(info.get("minutes") or 15))),
            })
            purchase.raw = {**(purchase.raw or {}), "skylink": info}
            purchase.update_date = now
            db_session.add(purchase)
            await db_session.commit()
            logger.info("Purchase %s: Skylink charge created (Bs. %s, %s)", purchase.code,
                        purchase.amount_ves, info.get("environment"))
            return await _payload(db_session, request, purchase_id, admin=False)
        info["open_error"] = (problem or "")[:200]
        purchase.raw = {**(purchase.raw or {}), "skylink": info}
        purchase.status = "cancelled"
        purchase.reject_reason = OPEN_FAILED_MESSAGE
        purchase.closed_at = now
        purchase.update_date = now
        db_session.add(purchase)
        await _close_children(db_session, purchase_id, from_statuses=("pending",), to_status="cancelled",
                              reason="skylink_open_failed", enrollment_status="cancelled")
        await db_session.commit()
        if problem == "amount_mismatch":
            logger.error("DESCUADRE Skylink al crear el cobro del pedido %s: monto distinto", purchase.code)
        else:
            logger.error("Purchase %s: Skylink charge could not be created: %s", purchase.code, problem)
    raise _error(503, "SKYLINK_UNAVAILABLE", OPEN_FAILED_MESSAGE)


def link_alive(purchase: PaymentsPurchase) -> bool:
    info = info_of(purchase)
    until = info.get("link_expires_at")
    if purchase.status != "pending" or not info.get("payment_url") or not isinstance(until, str):
        return False
    from datetime import datetime

    try:
        return as_utc(datetime.fromisoformat(until.replace("Z", "+00:00"))) > utcnow()
    except ValueError:
        return False


def skylink_view(purchase: PaymentsPurchase) -> dict:
    """The ``skylink`` block of a serialized purchase (never the token)."""
    info = info_of(purchase)
    alive = link_alive(purchase)
    payment = info.get("payment") if isinstance(info.get("payment"), dict) else {}
    return {
        "payment_url": info.get("payment_url") if alive else None,
        "link_expires_at": info.get("link_expires_at"),
        "test": bool(info.get("test")),
        "waiting": purchase.status == "pending",
        "bank": payment.get("bank"),
        "reference": payment.get("reference"),
        "mismatch": bool(info.get("mismatch")),
    }


async def reusable_purchase(db_session: AsyncSession, org_id: int, user_id: int,
                            offer_ids: list[int]) -> Optional[int]:
    """A double click: her pending Skylink purchase of exactly these offers
    whose link is still alive (the same charge is reused)."""
    from src.db.payments.purchases import PaymentsPurchaseItem

    rows = (await db_session.execute(
        select(PaymentsPurchase).where(
            PaymentsPurchase.org_id == org_id,
            PaymentsPurchase.user_id == user_id,
            PaymentsPurchase.status == "pending",
            PaymentsPurchase.method == METHOD,
        ).order_by(PaymentsPurchase.id.desc())  # type: ignore[union-attr]
    )).scalars().all()
    wanted = set(offer_ids)
    for purchase in rows:
        if not link_alive(purchase):
            continue
        items = set((await db_session.execute(
            select(PaymentsPurchaseItem.offer_id).where(PaymentsPurchaseItem.purchase_id == purchase.id)
        )).scalars().all())
        if items == wanted:
            return purchase.id
    return None


async def close_dead_links(db_session: AsyncSession, request: Optional[Request], org_id: int,
                           user_id: int) -> None:
    """Before a new checkout: consult her pending Skylink purchases whose link
    is dead, so a paid one counts and an abandoned one stops blocking its
    products. One that Skylink still calls open is expired here (a late
    payment of it is still confirmed by the sweep)."""
    from src.services.payments.purchases import _close_children, _locked_purchase

    ids = list((await db_session.execute(
        select(PaymentsPurchase.id).where(
            PaymentsPurchase.org_id == org_id,
            PaymentsPurchase.user_id == user_id,
            PaymentsPurchase.status == "pending",
            PaymentsPurchase.method == METHOD,
        )
    )).scalars().all())
    for purchase_id in ids:
        purchase = await db_session.get(PaymentsPurchase, purchase_id)
        if purchase is None or link_alive(purchase):
            continue
        await refresh_purchase(db_session, request, purchase_id, force=True)
        async with _capture_lock(f"purchase:{purchase_id}"):
            purchase = await _locked_purchase(db_session, purchase_id)
            if purchase is None or purchase.status != "pending" or link_alive(purchase):
                await db_session.commit()
                continue
            now = utcnow()
            purchase.status = "expired"
            purchase.closed_at = now
            purchase.update_date = now
            db_session.add(purchase)
            await _close_children(db_session, purchase_id, from_statuses=("pending",), to_status="expired",
                                  reason="EXPIRED", enrollment_status="cancelled")
            await db_session.commit()
            logger.info("Purchase %s expired: its Skylink link is no longer alive", purchase.code)


# --------------------------------------------------- the golden rule


async def apply_consultation(db_session: AsyncSession, request: Optional[Request], purchase_id: int,
                             consultation: skylink.Consultation) -> str:
    """Apply what Skylink says about the purchase's charge. Returns what
    happened: paid | healed | mismatch | failed | expired | unchanged."""
    from src.services.payments.purchases import _close_children, _locked_purchase

    async with _capture_lock(f"purchase:{purchase_id}"):
        purchase = await _locked_purchase(db_session, purchase_id)
        if purchase is None or not is_skylink(purchase):
            await db_session.commit()
            return "unchanged"
        info = info_of(purchase)
        info["last_status"] = consultation.skylink_status
        info["checked_at"] = iso(utcnow())
        status = purchase.status
        now = utcnow()
        outcome = "unchanged"

        if consultation.status == "pagado":
            expected = info.get("amount_cents")
            matches = (
                consultation.buy_order == purchase.code
                and isinstance(expected, int)
                and consultation.amount_cents == expected
            )
            info["final"] = True
            if not matches:
                if status != "paid":
                    logger.error(
                        "DESCUADRE Skylink en el pedido %s: buyOrder %s, monto %s (esperado %s). Revisar a mano.",
                        purchase.code, consultation.buy_order, consultation.amount_cents, expected,
                    )
                    info["mismatch"] = {"buy_order": consultation.buy_order,
                                        "amount_cents": consultation.amount_cents, "at": iso(now)}
                    if status == "pending":
                        purchase.status = "rejected"
                        purchase.reject_reason = MISMATCH_REASON
                        purchase.closed_at = now
                        await _close_children(db_session, purchase_id, from_statuses=None, to_status="failed",
                                              reason="skylink_mismatch", enrollment_status="cancelled")
                    outcome = "mismatch"
            elif status == "voided":
                outcome = "unchanged"
            elif status != "paid":
                info["payment"] = {"method": consultation.method, "bank": (consultation.bank or "")[:60] or None,
                                   "reference": (consultation.reference or "")[:40] or None}
                purchase.status = "paid"
                # The bank's reference when Skylink gives it, else the charge itself.
                purchase.bank_reference = (consultation.reference or f"SKYLINK-{purchase.code}")[:100]
                purchase.confirmed_by_user_id = None
                purchase.confirmed_at = now
                purchase.closed_at = now
                purchase.reject_reason = None
                raw = dict(purchase.raw or {})
                if status != "pending":
                    raw["confirmed_from"] = status
                purchase.raw = raw
                outcome = "paid"
            else:
                outcome = "healed"
        elif consultation.status in ("fallido", "expirado"):
            info["final"] = True
            if status == "pending":
                purchase.status = "rejected" if consultation.status == "fallido" else "expired"
                purchase.reject_reason = FAILED_REASON if consultation.status == "fallido" else None
                purchase.closed_at = now
                await _close_children(
                    db_session, purchase_id, from_statuses=("pending",),
                    to_status="failed" if consultation.status == "fallido" else "expired",
                    reason=f"skylink_{consultation.skylink_status or consultation.status}"[:60],
                    enrollment_status="cancelled",
                )
                outcome = "failed" if consultation.status == "fallido" else "expired"

        purchase.raw = {**(purchase.raw or {}), "skylink": info}
        purchase.update_date = now
        db_session.add(purchase)
        await db_session.commit()
        code, buyer_id, org_id = purchase.code, purchase.user_id, purchase.org_id
        reference = purchase.bank_reference or ""
        paid_now = purchase.status == "paid"

    if outcome == "paid":
        logger.info("Purchase %s paid through Skylink (was %s)", code, status)
    elif outcome in ("failed", "expired"):
        logger.info("Purchase %s %s at Skylink (%s)", code, outcome, consultation.skylink_status)
    if not paid_now or outcome not in ("paid", "healed"):
        return outcome

    await finish_paid(db_session, request, purchase_id, only_if_missing=(outcome == "healed"))
    return outcome


async def finish_paid(db_session: AsyncSession, request: Optional[Request], purchase_id: int, *,
                      only_if_missing: bool) -> None:
    """The steps after "paid", as a confirmation by hand: duplicates
    cancelled, access granted, one email. Idempotent; the sweep runs it again
    for a recent paid purchase whose access is missing (a failure or a
    restart half way), so a payment never stays without its access."""
    from src.services.payments.purchases import (
        _cancel_duplicate_purchases,
        _child_orders,
        _fulfill_children,
        _send_paid_email_once,
    )
    from src.services.payments.fulfillment import PAID_STATUSES

    async with _capture_lock(f"purchase:{purchase_id}"):
        purchase = (await db_session.execute(
            select(PaymentsPurchase).where(PaymentsPurchase.id == purchase_id)
            .execution_options(populate_existing=True)
        )).scalars().first()
        if purchase is None or purchase.status != "paid" or not is_skylink(purchase):
            await db_session.commit()
            return
        code, buyer_id, org_id = purchase.code, purchase.user_id, purchase.org_id
        reference = purchase.bank_reference or ""
        emailed = bool(((purchase.raw or {}).get("emails") or {}).get("paid"))
        children = await _child_orders(db_session, purchase_id)
        complete = all(o.status in PAID_STATUSES or o.status == "refunded" for o in children)
        if only_if_missing and complete and emailed:
            await db_session.commit()
            return
        await _cancel_duplicate_purchases(db_session, org_id, purchase_id, buyer_id, code)
        if not complete:
            failures = await _fulfill_children(db_session, request, purchase_id, code, reference, PROVIDER)
            if failures:
                logger.error("Purchase %s: %s orders could not be fulfilled after Skylink paid", code, failures)
        await _send_paid_email_once(db_session, request, purchase_id)


# ------------------------------------------------------------ consulting

_last_refresh: dict[int, float] = {}


def _claim_refresh(purchase_id: int) -> bool:
    now = time.monotonic()
    if now - _last_refresh.get(purchase_id, 0.0) < REFRESH_EVERY_SECONDS:
        return False
    _last_refresh[purchase_id] = now
    if len(_last_refresh) > 2000:
        for key in list(_last_refresh)[:1000]:
            _last_refresh.pop(key, None)
    return True


def needs_consulting(purchase: Optional[PaymentsPurchase]) -> bool:
    """Skylink has not closed it yet: pending, or expired/cancelled here
    while the charge may still be paid."""
    if not is_skylink(purchase) or not token_of(purchase):
        return False
    info = info_of(purchase)
    if purchase.status == "pending":
        return True
    return purchase.status in ("expired", "cancelled") and not info.get("final")


async def refresh_purchase(db_session: AsyncSession, request: Optional[Request], purchase_id: int, *,
                           force: bool = False) -> Optional[str]:
    """Consult Skylink about one purchase and apply it. Never raises (a
    Skylink failure leaves the purchase as it is). None when not consulted."""
    purchase = await db_session.get(PaymentsPurchase, purchase_id)
    if not needs_consulting(purchase) or skylink.mode() == "apagado":
        return None
    if not force and not _claim_refresh(purchase_id):
        return None
    token = token_of(purchase)
    try:
        consultation = await skylink.consult_charge(token)
    except (skylink.SkylinkError, skylink.SkylinkNotConfigured) as exc:
        logger.warning("Purchase %s: Skylink consultation failed: %s", purchase.code, exc)
        return None
    try:
        return await apply_consultation(db_session, request, purchase_id, consultation)
    except Exception:
        logger.exception("Purchase %s: applying Skylink's status failed", purchase.code)
        try:
            await db_session.rollback()
        except Exception:
            pass
        return None


async def purchase_by_token(db_session: AsyncSession, token: str) -> Optional[PaymentsPurchase]:
    rows = (await db_session.execute(
        select(PaymentsPurchase).where(
            PaymentsPurchase.method == METHOD,
            PaymentsPurchase.raw["skylink"]["token"].as_string() == token,  # type: ignore[index]
        ).limit(2)
    )).scalars().all()
    return rows[0] if len(rows) == 1 else None


async def resolve_return(db_session: AsyncSession, request: Optional[Request], org_id: int, token: str,
                         user) -> dict:
    """The buyer is back from Skylink with ``token_ws``: which purchase it is
    (hers only). Consults Skylink first, so the page shows the result."""
    from src.services.payments.purchases import _require_user

    _require_user(user)
    if not isinstance(token, str) or not TOKEN_PATTERN.match(token):
        raise _error(404, "NOT_FOUND", "No encontramos este pago.")
    purchase = await purchase_by_token(db_session, token)
    if purchase is None or purchase.org_id != org_id:
        raise _error(404, "NOT_FOUND", "No encontramos este pago.")
    if purchase.user_id != user.id and not await _is_org_admin(db_session, user, org_id):
        raise _error(404, "NOT_FOUND", "No encontramos este pago.")
    await refresh_purchase(db_session, request, purchase.id, force=True)
    return {"purchase_uuid": purchase.purchase_uuid}


# ---------------------------------------------------------------- notice


async def handle_notice(db_session: AsyncSession, request: Request) -> tuple[int, dict]:
    """POST from Skylink's notifications URL. (status code, body)."""
    import json

    if skylink.mode() != "real":
        return 503, {"ok": False}
    raw = await request.body()
    if len(raw) > 1_000_000:
        return 413, {"ok": False}
    try:
        valid = skylink.verify_notice_signature(raw, request.headers.get("x-signature"))
    except skylink.SkylinkNotConfigured:
        return 503, {"ok": False}
    if not valid:
        logger.warning("Skylink notice with an invalid signature")
        return 401, {"ok": False}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return 400, {"ok": False}
    event = payload.get("eventType") if isinstance(payload, dict) else None
    logger.info("Aviso de Skylink (%s)", str(event or "sin tipo")[:60])
    texts = [t for t in skylink.notice_texts(payload) if len(t) <= 200]
    if not texts:
        return 200, {"ok": True}
    rows = (await db_session.execute(
        select(PaymentsPurchase).where(
            PaymentsPurchase.method == METHOD,
            (PaymentsPurchase.code.in_(texts))  # type: ignore[attr-defined]
            | (PaymentsPurchase.raw["skylink"]["token"].as_string().in_(texts)),  # type: ignore[index]
        ).limit(5)
    )).scalars().all()
    if len(rows) != 1:
        # Unknown (or ambiguous): 200 so Skylink stops retrying; the sweep still checks ours.
        return 200, {"ok": True}
    purchase = rows[0]
    if purchase.status == "paid" or not needs_consulting(purchase):
        return 200, {"ok": True}
    try:
        consultation = await skylink.consult_charge(token_of(purchase))
    except (skylink.SkylinkError, skylink.SkylinkNotConfigured) as exc:
        logger.warning("Skylink notice for %s: consultation failed: %s", purchase.code, exc)
        return 500, {"ok": False}
    await apply_consultation(db_session, request, purchase.id, consultation)
    return 200, {"ok": True}


# ---------------------------------------------------------------- sweep


async def sweep_once(db_session: AsyncSession) -> dict:
    """Consult every Skylink purchase of the last 3 days that Skylink has not closed."""
    since = utcnow() - SWEEP_LOOKBACK
    rows = (await db_session.execute(
        select(PaymentsPurchase).where(
            PaymentsPurchase.method == METHOD,
            PaymentsPurchase.status.in_(("pending", "expired", "cancelled")),  # type: ignore[attr-defined]
            PaymentsPurchase.creation_date >= since,
        ).order_by(PaymentsPurchase.id)
    )).scalars().all()
    ids = [p.id for p in rows if needs_consulting(p)]
    stats = {"checked": 0, "paid": 0}
    for purchase_id in ids:
        outcome = await refresh_purchase(db_session, None, purchase_id, force=True)
        if outcome is not None:
            stats["checked"] += 1
            stats["paid"] += outcome == "paid"
        await asyncio.sleep(0.2)
    # Paid but without (all) its access: finish it.
    paid_ids = list((await db_session.execute(
        select(PaymentsPurchase.id).where(
            PaymentsPurchase.method == METHOD,
            PaymentsPurchase.status == "paid",
            PaymentsPurchase.creation_date >= since,
        ).order_by(PaymentsPurchase.id)
    )).scalars().all())
    for purchase_id in paid_ids:
        try:
            await finish_paid(db_session, None, purchase_id, only_if_missing=True)
        except Exception:
            logger.exception("Skylink sweep: finishing purchase %s failed", purchase_id)
            try:
                await db_session.rollback()
            except Exception:
                pass
    return stats


_task: Optional[asyncio.Task] = None


def _claim_sweep() -> bool:
    try:
        from src.core.redis import get_redis_client

        client = get_redis_client()
        if client is None:
            return True
        return bool(client.set("sc_pay:skylink:sweep", "1", nx=True, ex=SWEEP_INTERVAL_SECONDS - 10))
    except Exception:
        return True


async def _loop() -> None:
    await asyncio.sleep(SWEEP_STARTUP_DELAY_SECONDS)
    from src.core.events.database import _async_session_factory

    while True:
        try:
            if skylink.mode() != "apagado" and _claim_sweep():
                async with _async_session_factory() as db_session:
                    stats = await sweep_once(db_session)
                if stats["checked"]:
                    logger.info("Skylink sweep: %s", stats)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Skylink sweep failed")
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


def start_sweep() -> None:
    """Log the configuration and start the sweep. Never raises; no-op in tests."""
    global _task
    try:
        for serious, message in skylink.startup_notices():
            (logger.error if serious else logger.info)(message)
        install_log_mask()
        from src.services.payments.settings import reconcile_enabled

        if not reconcile_enabled() or _task is not None or skylink.mode() == "apagado":
            return
        _task = asyncio.create_task(_loop())
    except Exception:
        logger.exception("Could not start the Skylink sweep")


async def stop_sweep() -> None:
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


# ------------------------------------------------- tokens out of the logs

_TOKEN_PATHS = re.compile(r"(/purchases/skylink/|/skylink/simulador/)[^/?\s\"']+")


class _MaskSkylinkTokens(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args and isinstance(record.args, tuple):
                record.args = tuple(_TOKEN_PATHS.sub(r"\1***", a) if isinstance(a, str) else a
                                    for a in record.args)
            if isinstance(record.msg, str):
                record.msg = _TOKEN_PATHS.sub(r"\1***", record.msg)
        except Exception:
            pass
        return True


_mask_installed = False


def install_log_mask() -> None:
    """The token opens the purchase: mask it in the access log."""
    global _mask_installed
    if _mask_installed:
        return
    logging.getLogger("uvicorn.access").addFilter(_MaskSkylinkTokens())
    _mask_installed = True
