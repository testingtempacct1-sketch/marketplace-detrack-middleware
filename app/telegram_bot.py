"""
Zen Zu Fu Telegram Bot - webhook mode
Customers look up an order by TikTok order ID or by their exact 8-digit mobile number.
The reply shows a masked name, the status and a tracking link, never the address.
"""
import logging
import re
import time

from app.config import settings

logger = logging.getLogger(__name__)

WEBHOOK_URL = "https://api.zenzufudurians.com.sg/webhooks/telegram"

MAX_LOOKUPS = 8
WINDOW_SECONDS = 600
_lookups: dict = {}


def _rate_limited(chat_id) -> bool:
    """True if this chat has used up its lookups for the current window."""
    now = time.time()
    if len(_lookups) > 5000:
        _lookups.clear()
    recent = [t for t in _lookups.get(chat_id, []) if now - t < WINDOW_SECONDS]
    if len(recent) >= MAX_LOOKUPS:
        _lookups[chat_id] = recent
        return True
    recent.append(now)
    _lookups[chat_id] = recent
    return False


def mask_name(name) -> str:
    n = (name or "").strip()
    if not n:
        return "Customer"
    if len(n) <= 2:
        return n[0] + "\u2022"
    if len(n) <= 4:
        return n[0] + "\u2022" * (len(n) - 1)
    return n[0] + "\u2022" * 4 + n[-3:]


def _md(text: str) -> str:
    """Escape characters that break Telegram's legacy Markdown."""
    return re.sub(r"([_*`\[])", r"\\\1", text)


def _parse_query(text: str):
    """Returns ('order', digits), ('phone', last 8 digits) or (None, None)."""
    clean = re.sub(r"[\s\-]", "", text)
    if clean.startswith("+"):
        clean = clean[1:]
    if not (clean.isascii() and clean.isdigit()):
        return None, None
    if len(clean) >= 12:
        return "order", clean
    if len(clean) == 10 and clean.startswith("65"):
        clean = clean[2:]
    if len(clean) == 8:
        return "phone", clean
    return None, None


def _find_by_order_id(db, digits: str):
    from app.models import OrderSync
    order = db.query(OrderSync).filter(OrderSync.detrack_do_number == digits).first()
    if not order:
        order = db.query(OrderSync).filter(
            OrderSync.remarks.contains(f"TikTok Order ID:{digits}")
        ).first()
    return order


def _find_by_phone(db, last8: str):
    """Exact match on the full mobile number, ignoring spaces, +65 and dashes."""
    from sqlalchemy import func
    from app.models import OrderSync
    candidates = (
        db.query(OrderSync)
        .filter(func.regexp_replace(OrderSync.phone, "[^0-9]", "", "g").like(f"%{last8}"))
        .filter(OrderSync.sync_status != "archived")
        .order_by(OrderSync.id.desc())
        .limit(20)
        .all()
    )
    for o in candidates:
        digits = re.sub(r"\D", "", o.phone or "")
        if digits[-8:] == last8 and (len(digits) == 8 or (len(digits) == 10 and digits.startswith("65"))):
            return o
    return None


async def setup_webhook():
    """Register webhook with Telegram."""
    if not settings.telegram_customer_bot_token:
        return
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"https://api.telegram.org/bot{settings.telegram_customer_bot_token}/setWebhook",
                json={"url": WEBHOOK_URL, **({"secret_token": settings.telegram_webhook_secret} if settings.telegram_webhook_secret else {})},
                timeout=10,
            )
            data = r.json()
            if data.get("ok"):
                logger.info(f"[TelegramBot] Webhook set: {WEBHOOK_URL}")
            else:
                logger.warning(f"[TelegramBot] Webhook setup failed: {data}")
    except Exception as e:
        logger.warning(f"[TelegramBot] Webhook setup error: {e}")


async def process_update(update: dict):
    """Process incoming Telegram update."""
    from app.database import SessionLocal
    from app.models import TrackingToken
    import secrets
    import httpx

    message = update.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    text = (message.get("text") or "").strip()

    if not chat_id or not text:
        return

    async def reply(msg):
        async with httpx.AsyncClient() as client:
            await client.post(
                f"https://api.telegram.org/bot{settings.telegram_customer_bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": msg, "parse_mode": "Markdown"},
                timeout=10,
            )

    if text == "/start":
        await reply(
            "\U0001f95c *Welcome to Zen Zu Fu Delivery Bot!*\n\n"
            "To track your order, send us:\n"
            "\u2022 Your *TikTok Order ID*\n"
            "\u2022 Or your *8-digit mobile number*\n\n"
            "Example: `584903281509828232`\n"
            "Example: `91234567`"
        )
        return

    kind, value = _parse_query(text)
    if not kind:
        await reply(
            "Please send your TikTok Order ID or your 8-digit mobile number.\n\n"
            "Example: `584903281509828232`\n"
            "Example: `91234567`"
        )
        return

    if _rate_limited(chat_id):
        await reply("Too many attempts. Please wait a few minutes and try again.")
        return

    db = SessionLocal()
    try:
        order = _find_by_order_id(db, value) if kind == "order" else _find_by_phone(db, value)

        if not order:
            await reply(
                "\u274c Order not found.\n\n"
                "Check your TikTok Order ID, or the 8-digit mobile number you used when ordering."
            )
            return

        existing = db.query(TrackingToken).filter(
            TrackingToken.order_sync_id == order.id
        ).first()

        if existing:
            token = existing.token
        else:
            token = secrets.token_urlsafe(16)
            db.add(TrackingToken(order_sync_id=order.id, token=token))
            db.commit()

        tracking_url = f"https://api.zenzufudurians.com.sg/track/{token}"

        status_labels = {
            "info_recv": "\U0001f4e6 Order Received",
            "created": "\U0001f4e6 Order Received",
            "out_for_delivery": "\U0001f69a Out for Delivery",
            "completed": "\u2705 Delivered",
            "failed": "\u274c Delivery Failed",
            "cancelled": "\U0001f6ab Cancelled",
            "on_hold": "\u23f8 Delivery On Hold",
            "returned": "\u21a9 Returned to Warehouse",
        }
        status = status_labels.get(order.delivery_status, "\U0001f4e6 Processing")

        await reply(
            f"*Your Order*\n\n"
            f"\U0001f464 {_md(mask_name(order.customer_name))}\n"
            f"Status: {status}\n\n"
            f"\U0001f517 [Track Your Order]({tracking_url})\n\n"
            f"_Tap the link to see live driver location_"
        )

    except Exception as e:
        logger.error(f"[TelegramBot] Error: {e}")
        await reply("Sorry, something went wrong. Please try again.")
    finally:
        db.close()
