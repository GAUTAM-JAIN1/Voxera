"""
Phase 3B: Two-way interactive Telegram bot.

Signed owner deep-link tokens, Telegram Bot API client, interactive message
formatters, and the Task 3A outbox channel handlers for telegram_owner /
telegram_customer. Pure deterministic async Python -- 0 LLM calls.

Does not modify main.py, models.py, database.py, outbox_dispatcher.py,
voice_io.py, or frontend/.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import struct
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy import select

from backend.config import settings
from backend.models import OrderBooking
from backend.services import outbox_dispatcher as od

logger = logging.getLogger("voxera.telegram_bot")

_HMAC_LEN = 8  # 64-bit truncated HMAC keeps the /start payload under Telegram's 64-char cap

# ----------------------------------------------------------------------------
# Config helpers
# ----------------------------------------------------------------------------

def bot_token() -> Optional[str]:
    return os.environ.get("TELEGRAM_BOT_TOKEN") or None

def bot_username() -> str:
    return os.environ.get("TELEGRAM_BOT_USERNAME", "VoxeraOpsBot")

def is_bot_configured() -> bool:
    return bot_token() is not None

def _signing_secret() -> str:
    secret = (getattr(settings, "JWT_SECRET", "") or "").strip()
    if len(secret) < 16:
        secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if len(secret) < 16:
        raise RuntimeError("JWT_SECRET or TELEGRAM_WEBHOOK_SECRET must be >=16 chars to sign owner link tokens.")
    return secret

# ----------------------------------------------------------------------------
# 1. Signed owner deep-link tokens
# ----------------------------------------------------------------------------

def create_owner_link_token(agent_id: str, owner_id: str, ttl_seconds: int = 900) -> str:
    body = uuid.UUID(agent_id).bytes + uuid.UUID(owner_id).bytes + struct.pack(">I", int(time.time()) + ttl_seconds)
    mac = hmac.new(_signing_secret().encode("utf-8"), body, hashlib.sha256).digest()[:_HMAC_LEN]
    return base64.urlsafe_b64encode(body + mac).rstrip(b"=").decode("ascii")

def verify_owner_link_token(token: str) -> Tuple[str, str]:
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != token:
            raise ValueError("non-canonical token encoding")
        body, mac = raw[:-_HMAC_LEN], raw[-_HMAC_LEN:]
        agent_bytes, owner_bytes, exp_bytes = body[:16], body[16:32], body[32:36]
        if len(agent_bytes) != 16 or len(owner_bytes) != 16 or len(exp_bytes) != 4:
            raise ValueError("malformed token")
    except Exception as exc:  # noqa: BLE001 -- any decode failure is an invalid token
        raise ValueError(f"malformed token: {exc}") from exc

    expected = hmac.new(_signing_secret().encode("utf-8"), body, hashlib.sha256).digest()[:_HMAC_LEN]
    if not hmac.compare_digest(mac, expected):
        raise ValueError("invalid token signature")
    if struct.unpack(">I", exp_bytes)[0] < int(time.time()):
        raise ValueError("token expired")
    return str(uuid.UUID(bytes=agent_bytes)), str(uuid.UUID(bytes=owner_bytes))

def build_owner_deep_link(agent_id: str, owner_id: str) -> str:
    return f"https://t.me/{bot_username()}?start=ow_{create_owner_link_token(agent_id, owner_id)}"

def build_customer_tracking_link(public_code: str) -> str:
    return f"https://t.me/{bot_username()}?start=or_{public_code}"

# ----------------------------------------------------------------------------
# 2. Telegram Bot API helpers (injectable httpx.AsyncClient for tests)
# ----------------------------------------------------------------------------

async def _call(method: str, payload: Dict[str, Any], http_client: Optional[httpx.AsyncClient] = None) -> httpx.Response:
    token = bot_token()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not configured")
    owned = http_client is None
    client = http_client or httpx.AsyncClient(timeout=5.0)
    try:
        return await client.post(f"https://api.telegram.org/bot{token}/{method}", json=payload)
    finally:
        if owned:
            await client.aclose()

async def send_telegram_message(
    chat_id: Any, text: str, reply_markup: Optional[Dict[str, Any]] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> httpx.Response:
    payload: Dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return await _call("sendMessage", payload, http_client)

async def answer_callback_query(
    callback_query_id: str, text: str, http_client: Optional[httpx.AsyncClient] = None
) -> httpx.Response:
    return await _call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text}, http_client)

async def edit_message_reply_markup(
    chat_id: Any, message_id: Any, reply_markup: Optional[Dict[str, Any]] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> httpx.Response:
    payload: Dict[str, Any] = {"chat_id": chat_id, "message_id": message_id}
    payload["reply_markup"] = reply_markup if reply_markup is not None else {"inline_keyboard": []}
    return await _call("editMessageReplyMarkup", payload, http_client)

def inline_keyboard(buttons: List[Tuple[str, str]]) -> Dict[str, Any]:
    return {"inline_keyboard": [[{"text": text, "callback_data": data}] for text, data in buttons]}

# ----------------------------------------------------------------------------
# 3. Interactive message formatters
# ----------------------------------------------------------------------------

def format_owner_order_card(order: OrderBooking, payload: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    lines = []
    if payload.get("event") == "order.sla_escalated":
        lines.append("URGENT: Waiting >90s")
    lines.append(f"Order {order.public_code}")
    for item in order.items_json or []:
        qty = item.get("qty", 1)
        lines.append(f"- {qty}x {item.get('name', '')}")
    lines.append(f"Total: Rs.{order.verified_total}")
    lines.append(f"Customer: {order.customer_name}")
    slot_label = payload.get("slot_label")
    if order.slot_id and slot_label:
        lines.append(f"Slot: {slot_label}")
    keyboard = inline_keyboard([("Accept", f"cb:accept:{order.id}"), ("Reject", f"cb:reject:{order.id}")])
    return "\n".join(lines), keyboard

def format_customer_status_text(order: OrderBooking, payload: Dict[str, Any]) -> str:
    status = payload.get("status", order.status)
    if status == "accepted":
        return f"Order #{order.public_code} Confirmed by Kitchen"
    if status == "ready":
        return f"Order #{order.public_code} Ready for Pickup/Delivery"
    if status == "rejected":
        return f"Order #{order.public_code} Unable to Fulfill -- Rejected"
    return f"Order #{order.public_code}: {status}"

# ----------------------------------------------------------------------------
# 4. Task 3A outbox channel handlers
# ----------------------------------------------------------------------------

async def _telegram_owner_handler(ctx: od.DeliveryContext) -> od.DeliveryOutcome:
    agent = ctx.agent
    chat_id = getattr(agent, "telegram_owner_chat_id", None) if agent else None
    if not chat_id:
        return od.DeliveryOutcome(success=False, error="owner telegram not linked")
    if not is_bot_configured():
        return od.DeliveryOutcome(success=False, error="TELEGRAM_BOT_TOKEN not configured")
    order = (await ctx.db.execute(select(OrderBooking).where(OrderBooking.id == ctx.row.order_id))).scalar_one_or_none()
    if order is None:
        return od.DeliveryOutcome(success=False, error="order not found")
    text, keyboard = format_owner_order_card(order, ctx.row.payload_json or {})
    try:
        resp = await send_telegram_message(chat_id, text, reply_markup=keyboard, http_client=ctx.http_client)
    except Exception as exc:  # noqa: BLE001
        return od.DeliveryOutcome(success=False, error=str(exc)[:500])
    ok = 200 <= resp.status_code < 300
    return od.DeliveryOutcome(success=ok, http_status=resp.status_code,
                              error=None if ok else f"telegram non-2xx: {resp.status_code}")

async def _telegram_customer_handler(ctx: od.DeliveryContext) -> od.DeliveryOutcome:
    order = (await ctx.db.execute(select(OrderBooking).where(OrderBooking.id == ctx.row.order_id))).scalar_one_or_none()
    if order is None:
        return od.DeliveryOutcome(success=False, error="order not found")
    chat_id = order.customer_telegram_chat_id or (ctx.row.payload_json or {}).get("chat_id")
    if not chat_id:
        return od.DeliveryOutcome(success=True, http_status=204, error=None)  # not linked yet; no retries wasted
    if not is_bot_configured():
        return od.DeliveryOutcome(success=False, error="TELEGRAM_BOT_TOKEN not configured")
    text = format_customer_status_text(order, ctx.row.payload_json or {})
    try:
        resp = await send_telegram_message(chat_id, text, http_client=ctx.http_client)
    except Exception as exc:  # noqa: BLE001
        return od.DeliveryOutcome(success=False, error=str(exc)[:500])
    ok = 200 <= resp.status_code < 300
    return od.DeliveryOutcome(success=ok, http_status=resp.status_code,
                              error=None if ok else f"telegram non-2xx: {resp.status_code}")

def register_telegram_handlers() -> None:
    od.register_channel_handler("telegram_owner", _telegram_owner_handler)
    od.register_channel_handler("telegram_customer", _telegram_customer_handler)
