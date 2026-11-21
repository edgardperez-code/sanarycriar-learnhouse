"""Sanar y Criar: Skylink Pay client (Pago Móvil / débito inmediato verified
by the gateway). Python port of the client tested with real money on
2026-11-20 (todovendingca, docs/kit-skylink-pago-movil). It knows nothing
about purchases: that lives in ``skylink_purchases.py``.

API (Skylink Pay panel, "Desarrolladores API"):
  Base:      https://dev-axis-payment.valinkgroup.com (SKYLINK_BASE_URL)
  Headers:   X-Api-Key, X-Commerce-Code, X-Commerce-Id (= code), X-Timestamp
             (ms) and X-Signature.
  Signature: hex(HMAC-SHA256(API key, METHOD \\n path \\n timestamp \\n body)),
             body as compact JSON with keys sorted A-Z at every level; a GET
             (no body) signs the text "null".
  Create:    POST /api/v1/merchant/transactions
             {amount (céntimos, int), buyOrder, currency "VES",
              expirable true, installments 1, sessionId} -> {token, url}
  Consult:   GET  /api/v1/merchant/transactions/token/{token}
  Rate:      GET  /api/v1/merchant/rates/bcv (raw.tipocambio when rate="0")
  Return:    the buyer comes back to the panel's FIXED return URL with
             ?token_ws=<token>. That proves nothing.
  Notice:    POST JSON (eventType "transaction.authorized") to the panel's
             notifications URL, x-signature = hex(HMAC-SHA256(API key, body)).
             Even signed, it only says which charge to consult again.

Golden rule: a purchase is paid only when the CONSULTATION by token says
"authorized" and the amount in Bs. and the buyOrder both match.

Modes (SKYLINK_MODO, read on every use):
- empty: off. The cart never offers Skylink.
- "simulador": fake gateway inside this API (/payments/skylink/simulador/<token>),
  in memory, no money. Purchases are test purchases.
- "real": the real API. Needs SKYLINK_CODIGO_COMERCIO and SKYLINK_API_KEY.
  With SKYLINK_MONTO_PRUEBA_VES (1 to 30 Bs.) every purchase charges ONLY that
  amount and is a test purchase. Without it, payments are real.

The API key, the merchant code and signatures are never logged.
"""

import asyncio
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Optional
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://dev-axis-payment.valinkgroup.com"
TIMEOUT_SECONDS = 15.0
STORE_NAME = "Sanar y Criar"

Mode = Literal["apagado", "simulador", "real"]
Environment = Literal["apagado", "simulador", "prueba", "produccion"]
ChargeStatus = Literal["pendiente", "pagado", "fallido", "expirado"]


class SkylinkError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class SkylinkNotConfigured(Exception):
    """Configuration missing: the store answers "payments unavailable"."""


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


# ------------------------------------------------------------ mode and env


def mode() -> Mode:
    value = _env("SKYLINK_MODO").lower()
    if value == "real":
        return "real"
    if value == "simulador":
        return "simulador"
    return "apagado"


def base_url() -> str:
    return (_env("SKYLINK_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


def _credentials() -> tuple[str, str, str]:
    code = _env("SKYLINK_CODIGO_COMERCIO")
    return code, _env("SKYLINK_ID_COMERCIO") or code, _env("SKYLINK_API_KEY")


def _test_amount_raw():
    """Céntimos of SKYLINK_MONTO_PRUEBA_VES, None when unset, "invalid" when
    set but unusable (then Skylink is off: never charge the real total by
    mistake when someone meant to test with Bs. 20)."""
    raw = _env("SKYLINK_MONTO_PRUEBA_VES")
    if not raw:
        return None
    try:
        bs = float(raw.replace(",", "."))
    except ValueError:
        return "invalid"
    if not math.isfinite(bs) or bs < 1 or bs > 30:
        return "invalid"
    return int(round(bs * 100))


def test_amount_cents() -> Optional[int]:
    value = _test_amount_raw()
    return value if isinstance(value, int) else None


def _is_development() -> bool:
    try:
        from src.services.payments.settings import is_development_mode

        return is_development_mode()
    except Exception:
        return False


def problems() -> list[str]:
    """What is missing to charge in the current mode (empty = ready). Names
    variables only, never their values."""
    current = mode()
    if current == "apagado":
        return ["SKYLINK_MODO (real o simulador)"]
    missing = []
    if _test_amount_raw() == "invalid":
        missing.append("SKYLINK_MONTO_PRUEBA_VES válido (de 1 a 30 Bs.) o vacío")
    if current == "real":
        if not base_url().startswith("https://"):
            missing.append("SKYLINK_BASE_URL (https)")
        code, _, api_key = _credentials()
        if not code:
            missing.append("SKYLINK_CODIGO_COMERCIO")
        if not api_key:
            missing.append("SKYLINK_API_KEY")
    return missing


def configured() -> bool:
    return not problems()


def environment() -> Environment:
    if not configured():
        return "apagado"
    if mode() == "simulador":
        return "simulador"
    return "prueba" if test_amount_cents() is not None else "produccion"


def test_mode() -> bool:
    """True when what Skylink charges now is not a real sale."""
    return environment() != "produccion"


def blocked() -> bool:
    """True when the Skylink checkout must stay closed: not configured, or a
    test mode on the public platform (not development mode), unless
    SKYLINK_PERMITIR_PRUEBAS=1 (a staging)."""
    env = environment()
    if env == "apagado":
        return True
    return env != "produccion" and not _is_development() and _env("SKYLINK_PERMITIR_PRUEBAS") != "1"


def charge_minutes() -> int:
    """How long a Skylink payment link counts as alive (5 to 60, default 15)."""
    try:
        value = int(_env("SKYLINK_DURACION_MINUTOS"))
    except ValueError:
        return 15
    return min(60, max(5, value))


def startup_notices() -> list[tuple[bool, str]]:
    """(serious, message) for the startup log, without values."""
    current = mode()
    if current == "apagado":
        return [(False, "Skylink Pay apagado (SKYLINK_MODO vacío)")]
    missing = problems()
    if missing:
        return [(True, f"Skylink Pay ({current}) sin configurar; falta: {', '.join(missing)}. No se ofrece en el carrito.")]
    env = environment()
    if blocked():
        return [(False, f"Skylink Pay en {env} fuera de desarrollo: cerrado (SKYLINK_PERMITIR_PRUEBAS=1 lo abre en un staging)")]
    if env == "simulador":
        return [(False, "Skylink Pay en SIMULADOR: no mueve dinero; los pedidos son de prueba")]
    if env == "prueba":
        return [(False, f"Skylink Pay REAL con monto de prueba (Bs. {test_amount_cents() / 100:.2f} por pedido): pedidos de prueba, solo administradores")]
    return [(False, "Skylink Pay en producción: los pagos son reales")]


# ------------------------------------------------------------------ status

_PAID = ("authorized",)
_FAILED = ("rejected", "failed", "nullified", "canceled", "cancelled")
_EXPIRED = ("expired",)


def translate_status(value: Any) -> ChargeStatus:
    """An unknown status leaves the purchase pending (the safe choice)."""
    status = str(value if value is not None else "").strip().lower()
    if status in _PAID:
        return "pagado"
    if status in _FAILED:
        return "fallido"
    if status in _EXPIRED:
        return "expirado"
    return "pendiente"


_INT_TEXT = re.compile(r"^\d+$")
_DEC_TEXT = re.compile(r"^\d+[.,]\d{1,2}$")


def cents_of(amount: Any) -> Optional[int]:
    """One reading of Skylink's ``amount``: a number or integer text =
    céntimos; text with decimals ("25.00", "25,00") = bolívares. None when
    missing or unreadable (then the amount does NOT match)."""
    if isinstance(amount, bool):
        return None
    if isinstance(amount, int):
        return amount
    if isinstance(amount, float):
        if not math.isfinite(amount):
            return None
        return int(amount) if amount.is_integer() else int(round(amount * 100))
    text = str(amount if amount is not None else "").strip()
    if _INT_TEXT.match(text):
        return int(text)
    if _DEC_TEXT.match(text):
        return int(round(float(text.replace(",", ".")) * 100))
    return None


# -------------------------------------------------- signature and API calls


def sort_keys(value: Any) -> Any:
    if isinstance(value, list):
        return [sort_keys(v) for v in value]
    if isinstance(value, dict):
        # Like JSON.stringify of the original: null values stay.
        return {k: sort_keys(value[k]) for k in sorted(value)}
    return value


def compact_json(value: Any) -> str:
    # Same text as JavaScript's JSON.stringify: no spaces, raw UTF-8.
    return json.dumps(sort_keys(value), separators=(",", ":"), ensure_ascii=False)


def sign_request(api_key: str, method: str, path: str, timestamp: str, body: Optional[str]) -> str:
    message = "\n".join([method, path, timestamp, body if body is not None else "null"])
    return hmac.new(api_key.encode(), message.encode(), hashlib.sha256).hexdigest()


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


_client: Optional[httpx.AsyncClient] = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS)
    return _client


async def _call_real(method: str, path: str, body: Any = None) -> dict:
    code, commerce_id, api_key = _credentials()
    if not code or not api_key:
        raise SkylinkNotConfigured("Faltan SKYLINK_CODIGO_COMERCIO o SKYLINK_API_KEY")
    text = None if body is None else compact_json(body)
    timestamp = str(int(time.time() * 1000))
    headers = {
        "content-type": "application/json",
        "accept": "application/json",
        "x-api-key": api_key,
        "x-commerce-code": code,
        "x-commerce-id": commerce_id,
        "x-timestamp": timestamp,
        "x-signature": sign_request(api_key, method, path, timestamp, text),
    }
    try:
        response = await _http().request(method, base_url() + path, headers=headers,
                                         content=text.encode() if text is not None else None)
    except httpx.HTTPError as exc:
        raise SkylinkError(f"No se pudo conectar con Skylink: {type(exc).__name__}") from None
    try:
        data = response.json()
    except ValueError:
        data = None
    result = _obj(data)
    if response.status_code >= 400 or data is None or result.get("success") is False:
        # Only Skylink's own message (never the headers sent).
        detail = _text(result.get("message")) or _text(result.get("error")) or f"HTTP {response.status_code}"
        raise SkylinkError(f"Skylink respondió con error: {detail[:200]}", response.status_code)
    return _obj(result["data"]) if "data" in result else result


# ------------------------------------------------ simulator (memory only)


@dataclass
class SimulatedCharge:
    token: str
    buy_order: str
    session_id: str
    amount: int
    status: str = "created"
    expires_at: float = 0.0
    approve_at: Optional[float] = None
    payment: dict = field(default_factory=dict)


_simulated: dict[str, SimulatedCharge] = {}
SIMULATOR_PATH = "/api/v1/payments/skylink/simulador"


def simulator_active() -> bool:
    return mode() == "simulador"


def simulated_charge(token: str) -> Optional[SimulatedCharge]:
    charge = _simulated.get(token)
    if charge is None:
        return None
    now = time.time()
    if charge.status == "created" and charge.approve_at is not None and now >= charge.approve_at:
        charge.status = "authorized"
    if charge.status == "created" and now > charge.expires_at:
        charge.status = "expired"
    return charge


def resolve_simulated(token: str, decision: str, payment: dict) -> tuple[bool, Optional[str]]:
    charge = simulated_charge(token)
    if charge is None:
        return False, "Cobro inexistente"
    if charge.status != "created" or charge.approve_at is not None:
        return True, None
    if decision == "aprobar":
        charge.status = "authorized"
    elif decision == "aprobar-tarde":
        charge.approve_at = time.time() + 10
    elif decision == "rechazar":
        charge.status = "rejected"
    elif decision != "volver":
        return False, "Decisión inválida"
    if decision != "volver":
        charge.payment = payment
    return True, None


def _create_simulated(buy_order: str, session_id: str, amount: int, api_base: str) -> dict:
    token = secrets.token_hex(24)
    _simulated[token] = SimulatedCharge(
        token=token, buy_order=buy_order, session_id=session_id, amount=amount,
        expires_at=time.time() + charge_minutes() * 60,
    )
    while len(_simulated) > 500:
        _simulated.pop(next(iter(_simulated)))
    return {"token": token, "url": f"{api_base.rstrip('/')}{SIMULATOR_PATH}/{token}", "amount": amount,
            "status": "created"}


# -------------------------------------------------------------- common API


@dataclass
class CreatedCharge:
    token: str
    payment_url: str
    amount_cents: Optional[int]  # None when Skylink did not send it


@dataclass
class Consultation:
    status: ChargeStatus
    skylink_status: str
    amount_cents: Optional[int]
    buy_order: Optional[str]
    method: Optional[str] = None
    bank: Optional[str] = None
    reference: Optional[str] = None


_URL = re.compile(r"^https?://", re.I)


async def create_charge(*, buy_order: str, session_id: str, amount_cents: int, api_base: str) -> CreatedCharge:
    """Create the charge. ``api_base`` is where the simulator serves its page."""
    if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents <= 0:
        raise SkylinkError(f"Monto inválido para Skylink: {amount_cents}")
    current = mode()
    if current == "real":
        data = await _call_real("POST", "/api/v1/merchant/transactions", {
            "amount": amount_cents,
            "buyOrder": buy_order,
            "currency": "VES",
            "expirable": True,
            "installments": 1,
            "sessionId": session_id,
        })
    elif current == "simulador":
        data = _create_simulated(buy_order, session_id, amount_cents, api_base)
    else:
        raise SkylinkNotConfigured("Skylink apagado (SKYLINK_MODO vacío)")
    token, url = _text(data.get("token")), _text(data.get("url"))
    if not token or not url or not _URL.match(url):
        raise SkylinkError("Skylink no devolvió token y url de pago")
    return CreatedCharge(token=token, payment_url=url, amount_cents=cents_of(data.get("amount")))


def _readable_method(value: Any) -> Optional[str]:
    text = _text(value)
    if not text:
        return None
    lower = text.lower()
    if "pago_movil" in lower or "mobile" in lower:
        return "mobile_payment"
    if "debit" in lower or "debito" in lower:
        return "immediate_debit"
    return text[:40]


async def consult_charge(token: str) -> Consultation:
    """The charge's status at Skylink (the source of truth)."""
    current = mode()
    if current == "real":
        d = await _call_real("GET", f"/api/v1/merchant/transactions/token/{quote(token, safe='')}")
        return Consultation(
            status=translate_status(d.get("status")),
            skylink_status=str(d.get("status") or "")[:40],
            amount_cents=cents_of(d.get("amount")),
            buy_order=_text(d.get("buyOrder")),
            method=_readable_method(d.get("paymentMethod")),
            bank=(_text(d.get("bankName")) or _text(d.get("bankCode")) or None),
            reference=_text(d.get("bankReference")),
        )
    if current == "simulador":
        charge = simulated_charge(token)
        if charge is None:
            raise SkylinkError("Cobro inexistente en el simulador (¿se reinició la API?)", 404)
        return Consultation(
            status=translate_status(charge.status),
            skylink_status=charge.status,
            amount_cents=charge.amount,
            buy_order=charge.buy_order,
            method=charge.payment.get("metodo"),
            bank=charge.payment.get("banco"),
            reference=charge.payment.get("referencia"),
        )
    raise SkylinkNotConfigured("Skylink apagado (SKYLINK_MODO vacío)")


# ---------------------------------------------------------------- BCV rate

_rate_cache: Optional[tuple[float, float]] = None  # (rate, valid until)
# After a failure, carts do not wait on Skylink again for a minute.
_rate_failed_until = 0.0
RATE_FAIL_TTL_SECONDS = 60
_rate_lock: Optional[asyncio.Lock] = None
RATE_TTL_SECONDS = 600


def _lock() -> asyncio.Lock:
    global _rate_lock
    if _rate_lock is None:
        _rate_lock = asyncio.Lock()
    return _rate_lock


async def bcv_rate() -> Optional[float]:
    """Bs. per US$ 1. Real: the official rate Skylink publishes (10 min in
    memory). Simulator: SKYLINK_TASA_PRUEBA or a fictitious 250. None when
    there is no rate: then nothing is charged."""
    global _rate_cache, _rate_failed_until
    if mode() != "real":
        try:
            value = float(_env("SKYLINK_TASA_PRUEBA").replace(",", "."))
        except ValueError:
            value = 0
        return value if math.isfinite(value) and value > 0 else 250.0
    if _rate_cache and time.time() < _rate_cache[1]:
        return _rate_cache[0]
    if time.time() < _rate_failed_until:
        return None
    async with _lock():
        if _rate_cache and time.time() < _rate_cache[1]:
            return _rate_cache[0]
        if time.time() < _rate_failed_until:
            return None  # another request failed while this one waited
        try:
            d = await _call_real("GET", "/api/v1/merchant/rates/bcv")
        except (SkylinkError, SkylinkNotConfigured) as exc:
            logger.error("[skylink] No se pudo leer la tasa BCV: %s", exc)
            _rate_failed_until = time.time() + RATE_FAIL_TTL_SECONDS
            return None
        rate = _positive(d.get("rate")) or _positive(_obj(d.get("raw")).get("tipocambio"))
        if rate is None:
            logger.error("[skylink] La tasa BCV de Skylink vino sin un valor usable")
            _rate_failed_until = time.time() + RATE_FAIL_TTL_SECONDS
            return None
        _rate_cache = (rate, time.time() + RATE_TTL_SECONDS)
        return rate


def _positive(value: Any) -> Optional[float]:
    try:
        number = float(str(value).replace(",", ".")) if value is not None else 0.0
    except ValueError:
        return None
    return number if math.isfinite(number) and number > 0 else None


# ------------------------------------------------------------ notice (webhook)


def _same_hex(expected: str, received: str) -> bool:
    return hmac.compare_digest(expected.encode(), received.strip().lower().encode())


def verify_notice_signature(raw_body: bytes, signature: Optional[str]) -> bool:
    """x-signature = hex(HMAC-SHA256(API key, body)), over the raw bytes or
    over the JSON with sorted keys. Never true outside real mode."""
    if mode() != "real":
        return False
    _, _, api_key = _credentials()
    if not api_key:
        raise SkylinkNotConfigured("Falta SKYLINK_API_KEY")
    if not signature or not raw_body:
        return False

    def mac(data: bytes) -> str:
        return hmac.new(api_key.encode(), data, hashlib.sha256).hexdigest()

    if _same_hex(mac(raw_body), signature):
        return True
    try:
        canonical = compact_json(json.loads(raw_body.decode("utf-8")))
    except (ValueError, UnicodeDecodeError):
        return False
    return _same_hex(mac(canonical.encode()), signature)


def notice_texts(value: Any, level: int = 0, out: Optional[list[str]] = None) -> list[str]:
    """Every text of a JSON (5 levels, 200 values), to find the token or the
    order code whatever the field is called."""
    out = [] if out is None else out
    if len(out) >= 200 or level > 5:
        return out
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value).strip()
        if 6 <= len(text) <= 200:
            out.append(text)
    elif isinstance(value, dict):
        for v in value.values():
            notice_texts(v, level + 1, out)
    elif isinstance(value, list):
        for v in value:
            notice_texts(v, level + 1, out)
    return out


# ---------------------------------------------------- simulator page (HTML)

_BANKS = ("Banesco", "Mercantil", "Banco de Venezuela", "BBVA Provincial", "Bancamiga", "BNC")


def simulator_page(token: str, return_url: str) -> Optional[str]:
    charge = simulated_charge(token)
    if charge is None:
        return None
    e = html.escape
    whole, cents = divmod(charge.amount, 100)
    bs = f"{whole:,}".replace(",", ".") + f",{cents:02d}"
    closed = charge.status != "created" or charge.approve_at is not None
    status = "aprobándose…" if charge.approve_at is not None and charge.status == "created" else charge.status
    if closed:
        body = (f'<p class="muted">Este cobro ya no acepta acciones.</p>'
                f'<a href="{e(return_url)}">Volver a {e(STORE_NAME)}</a>')
    else:
        options = "".join(f"<option>{e(b)}</option>" for b in _BANKS)
        ref = str(int(time.time() * 1000))[-8:]
        body = f"""<form method="post">
<label for="banco">Banco desde el que pagas</label>
<select id="banco" name="banco">{options}</select>
<label for="referencia">Referencia (inventada)</label><input id="referencia" name="referencia" inputmode="numeric" value="{ref}">
<button class="ok" name="decision" value="aprobar">Simular pago aprobado</button>
<button class="tarde" name="decision" value="aprobar-tarde">Aprobar en 10 s (probar la espera)</button>
<button class="no" name="decision" value="rechazar">Simular pago rechazado</button>
<button class="vol" name="decision" value="volver">Volver sin pagar</button>
</form>"""
    return f"""<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Simulador de Skylink Pay</title><meta name="robots" content="noindex">
<style>
*{{box-sizing:border-box}}body{{margin:0;font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#eef1f6;color:#1d2433}}
.franja{{background:#fde68a;color:#78350f;text-align:center;padding:10px 16px;font-size:14px;font-weight:600}}
main{{max-width:460px;margin:24px auto;padding:0 16px}}
.caja{{background:#fff;border:1px solid #dfe3ea;border-radius:16px;padding:22px}}
.monto{{font-size:34px;font-weight:800;margin:4px 0}}.muted{{color:#5b6475;font-size:14px}}
label{{display:block;font-size:14px;font-weight:600;margin:12px 0 4px}}
input,select{{width:100%;height:44px;border:1px solid #c9cfd9;border-radius:10px;padding:0 12px;font:inherit}}
button{{width:100%;min-height:48px;border:0;border-radius:12px;font:600 16px system-ui;cursor:pointer;margin-top:10px}}
.ok{{background:#15803d;color:#fff}}.tarde{{background:#e0e7ff;color:#1e3a8a}}.no{{background:#fee2e2;color:#b91c1c}}.vol{{background:transparent;color:#5b6475;text-decoration:underline}}
</style></head><body>
<div class="franja">SIMULADOR LOCAL — esto NO es Skylink Pay y no mueve dinero</div>
<main><div class="caja">
<div class="muted">{e(STORE_NAME)} · Pedido {e(charge.buy_order)}</div>
<div class="monto">Bs. {e(bs)}</div>
<div class="muted">Pago Móvil · estado: <strong>{e(status)}</strong></div>
{body}
</div></main></body></html>"""
