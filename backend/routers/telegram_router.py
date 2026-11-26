"""
Phase 3B: Telegram linking + webhook router.

GET/DELETE /api/agents/{agent_id}/telegram/link (Bearer-authed, tenant-scoped)
and POST /api/telegram/webhook (called by Telegram servers). 0 LLM calls.

Does not modify main.py, models.py, database.py, outbox_dispatcher.py,
voice_io.py, or frontend/.
"""
from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.models import Agent, NotificationOutbox, OrderBooking, User
from backend.services import telegram_bot
from backend.services.auth_service import get_current_user

logger = logging.getLogger("voxera.telegram_router")

router = APIRouter(prefix="/api", tags=["telegram"])
telegram_router = router  # convenience alias

# pending_owner -> accepted/rejected ; accepted -> ready
_VALID_TRANSITIONS = {
    ("pending_owner", "accept"): "accepted",
    ("pending_owner", "reject"): "rejected",
    ("accepted", "ready"): "ready",
}

def _webhook_secret() -> Optional[str]:
    return os.environ.get("TELEGRAM_WEBHOOK_SECRET") or None

def _mask_chat_id(chat_id: Optional[str]) -> Optional[str]:
    if not chat_id:
        return None
    s = str(chat_id)
    return f"***{s[-3:]}" if len(s) > 3 else "***"

async def _get_owned_agent(db: AsyncSession, agent_id: str, user_id: str) -> Agent:
    agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
    if agent is None or agent.user_id != user_id:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent

async def _notify(coro) -> None:
    """Telegram API failures must never break the webhook/callback flow; DB state is already committed."""
    try:
        await coro
    except Exception:  # noqa: BLE001
        logger.exception("telegram notify call failed")

# ----------------------------------------------------------------------------
# Owner link management
# ----------------------------------------------------------------------------

@router.get("/agents/{agent_id}/telegram/link")
async def get_telegram_link(
    agent_id: str, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    agent = await _get_owned_agent(db, agent_id, current_user.id)
    linked = bool(agent.telegram_owner_chat_id)
    return {
        "linked": linked,
        "chat_id_masked": _mask_chat_id(agent.telegram_owner_chat_id) if linked else None,
        "deep_link_url": telegram_bot.build_owner_deep_link(agent.id, current_user.id),
        "bot_username": telegram_bot.bot_username(),
        "bot_configured": telegram_bot.is_bot_configured(),
    }

@router.delete("/agents/{agent_id}/telegram/link")
async def delete_telegram_link(
    agent_id: str, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    agent = await _get_owned_agent(db, agent_id, current_user.id)
    agent.telegram_owner_chat_id = None
    await db.commit()
    return {"linked": False}

# ----------------------------------------------------------------------------
# Webhook: /start binding
# ----------------------------------------------------------------------------

async def _bind_owner(db: AsyncSession, chat_id: Any, token: str) -> None:
    try:
        agent_id, owner_id = telegram_bot.verify_owner_link_token(token)
    except ValueError:
        await _notify(telegram_bot.send_telegram_message(chat_id, "This link is invalid or has expired."))
        return
    agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
    if agent is None or agent.user_id != owner_id:
        await _notify(telegram_bot.send_telegram_message(chat_id, "This link is invalid or has expired."))
        return
    agent.telegram_owner_chat_id = str(chat_id)
    await db.commit()
    await _notify(telegram_bot.send_telegram_message(chat_id, f"Linked! Order alerts for {agent.name} arrive here."))

async def _bind_customer(db: AsyncSession, chat_id: Any, public_code: str) -> None:
    order = (await db.execute(select(OrderBooking).where(OrderBooking.public_code == public_code))).scalar_one_or_none()
    if order is None:
        await _notify(telegram_bot.send_telegram_message(chat_id, f"We couldn't find order {public_code}."))
        return
    order.customer_telegram_chat_id = str(chat_id)
    await db.commit()
    text = f"Order #{order.public_code}\nStatus: {order.status}\nTotal: Rs.{order.verified_total}"
    await _notify(telegram_bot.send_telegram_message(chat_id, text))

async def _handle_start_message(db: AsyncSession, message: Dict[str, Any]) -> None:
    chat_id = message.get("chat", {}).get("id")
    text = (message.get("text") or "").strip()
    if chat_id is None or not text.startswith("/start"):
        return
    parts = text.split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""
    if payload.startswith("ow_"):
        await _bind_owner(db, chat_id, payload[len("ow_"):])
    elif payload.startswith("or_"):
        await _bind_customer(db, chat_id, payload[len("or_"):])

# ----------------------------------------------------------------------------
# Webhook: callback_query state machine
# ----------------------------------------------------------------------------

async def _handle_callback_query(db: AsyncSession, callback: Dict[str, Any]) -> None:
    callback_id = callback.get("id")
    chat_id = callback.get("from", {}).get("id")
    message = callback.get("message") or {}
    message_id = message.get("message_id")
    parts = (callback.get("data") or "").split(":")
    if len(parts) != 3 or parts[0] != "cb" or parts[1] not in ("accept", "reject", "ready"):
        await _notify(telegram_bot.answer_callback_query(callback_id, "Unknown action"))
        return
    action, order_id = parts[1], parts[2]

    order = (await db.execute(select(OrderBooking).where(OrderBooking.id == order_id))).scalar_one_or_none()
    if order is None:
        await _notify(telegram_bot.answer_callback_query(callback_id, "Order not found"))
        return
    agent = (await db.execute(select(Agent).where(Agent.id == order.agent_id))).scalar_one_or_none()
    if agent is None or str(chat_id) != str(agent.telegram_owner_chat_id):
        await _notify(telegram_bot.answer_callback_query(callback_id, "Unauthorized"))
        return

    new_status = _VALID_TRANSITIONS.get((order.status, action))
    if new_status is None:
        await _notify(telegram_bot.answer_callback_query(callback_id, f"Order is already {order.status}"))
        return

    order.status = new_status
    order.updated_at = datetime.now(timezone.utc)
    event = {"event": "order.status_updated", "order_id": order.id, "public_code": order.public_code, "status": new_status}
    db.add(NotificationOutbox(agent_id=order.agent_id, owner_id=order.owner_id, order_id=order.id,
                              channel="owner_dashboard", payload_json=dict(event), status="pending", attempts=0))
    if order.customer_telegram_chat_id:
        db.add(NotificationOutbox(agent_id=order.agent_id, owner_id=order.owner_id, order_id=order.id,
                                  channel="telegram_customer", payload_json=dict(event), status="pending", attempts=0))
    if agent.webhook_url:
        db.add(NotificationOutbox(agent_id=order.agent_id, owner_id=order.owner_id, order_id=order.id,
                                  channel="webhook", payload_json={**event, "event": f"order.{new_status}"},
                                  status="pending", attempts=0))
    await db.commit()

    await _notify(telegram_bot.answer_callback_query(callback_id, f"Order {new_status}"))
    if message_id is not None:
        markup = telegram_bot.inline_keyboard([("Mark Ready", f"cb:ready:{order.id}")]) if new_status == "accepted" else None
        await _notify(telegram_bot.edit_message_reply_markup(chat_id, message_id, reply_markup=markup))

# ----------------------------------------------------------------------------
# Webhook entrypoint
# ----------------------------------------------------------------------------

@router.post("/telegram/webhook")
async def telegram_webhook(request: Request, db: AsyncSession = Depends(get_db)) -> Dict[str, bool]:
    secret = _webhook_secret()
    if secret is not None:
        header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(header, secret):
            raise HTTPException(status_code=403, detail="invalid secret token")

    update = await request.json()
    if "message" in update:
        await _handle_start_message(db, update["message"])
    elif "callback_query" in update:
        await _handle_callback_query(db, update["callback_query"])
    return {"ok": True}
