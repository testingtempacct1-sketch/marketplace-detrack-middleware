"""WhatsApp <-> Telegram relay for 'Talk to us' and any message the bot doesn't answer.
Customer messages (text, photos) are forwarded to every admin of the admin Telegram bot. An admin answers by REPLYING
(swipe left) to the forwarded message: the text or photo goes to the customer on WhatsApp from the business number.
'🤖 Back to bot' hands the chat back. WhatsApp only allows free replies within 24h of the customer's last message.
"""
import logging
from datetime import datetime, timedelta

import requests
from sqlalchemy import text

from app import admin_bot as ab
from app import whatsapp_cloud as wa
from app.database import SessionLocal

logger = logging.getLogger(__name__)
HOLD_HOURS = 2
_orig_process = None


def _ensure(db):
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_relay (chat_id VARCHAR(40) NOT NULL, tg_msg_id INTEGER NOT NULL, wa_id VARCHAR(32), "
                    "created_at TIMESTAMP, PRIMARY KEY (chat_id, tg_msg_id))"))
    db.commit()


def _remember(db, chat_id, resp, wa_id):
    try:
        mid = (resp.json().get("result") or {}).get("message_id") if resp is not None else None
    except ValueError:
        mid = None
    if mid:
        db.execute(text("INSERT INTO wa_relay (chat_id, tg_msg_id, wa_id, created_at) VALUES (:c, :m, :w, :t)"),
                   {"c": str(chat_id), "m": int(mid), "w": wa_id, "t": datetime.utcnow()})
        db.commit()


def _hold(db, wa_id, hours=HOLD_HOURS):
    """Keep the bot quiet for this customer while a person is chatting."""
    until = datetime.utcnow() + timedelta(hours=hours) if hours else None
    if db.execute(text("SELECT 1 FROM wa_sessions WHERE wa_id = :w"), {"w": wa_id}).first():
        db.execute(text("UPDATE wa_sessions SET human_until = :u, state = :s WHERE wa_id = :w"),
                   {"u": until, "s": "human" if hours else "menu", "w": wa_id})
    else:
        db.execute(text("INSERT INTO wa_sessions (wa_id, state, data, human_until, updated_at) VALUES (:w, :s, '{\"cart\": []}', :u, :t)"),
                   {"w": wa_id, "s": "human" if hours else "menu", "u": until, "t": datetime.utcnow()})
    db.commit()


def _log(db, user_id, action, detail):
    try:
        ab.log(db, user_id, action, detail)
    except Exception as e:
        db.rollback()
        logger.warning(f"[Relay] admin log failed: {e}")


def _name(db, wa_id):
    r = db.execute(text("SELECT name FROM wa_contacts WHERE wa_id = :w"), {"w": wa_id}).first()
    return (r[0] if r and r[0] else "Customer")


def _send_tg_photo(cfg, chat_id, data, mime, caption, buttons):
    import json
    return requests.post(f"https://api.telegram.org/bot{cfg['token']}/sendPhoto",
                         data={"chat_id": chat_id, "caption": caption[:1000], "parse_mode": "HTML",
                               "reply_markup": json.dumps({"inline_keyboard": buttons})},
                         files={"photo": ("photo", data, mime)}, timeout=60)


def forward(wa_id, name, m, desc):
    """Called by whatsapp_cloud for every customer message the bot didn't answer."""
    cfg = ab.load_config()
    if not cfg or not cfg.get("admins"):
        wa._alert(f"💬 <b>WhatsApp</b> from {wa._esc(name or 'customer')} (+{wa_id}):\n{wa._esc(desc)[:800]}")
        return
    db = SessionLocal()
    try:
        _ensure(db)
        head = f"💬 <b>{ab.esc(name or _name(db, wa_id))}</b> (+{wa_id}) on WhatsApp"
        buttons = [[ab.btn("🤖 Back to bot", f"wab:{wa_id}"), ab.url_btn("📞 Call", f"https://wa.me/{wa_id}")]]
        foot = "\n\n<i>↩️ Reply to this message (swipe left) to answer on WhatsApp.</i>"
        photo = None
        if m.get("type") == "image":
            try:
                photo = wa.download_media((m.get("image") or {}).get("id"))
            except Exception as e:
                logger.warning(f"[Relay] photo download failed: {e}")
        for chat_id in dict.fromkeys(cfg["admins"]):
            if photo:
                cap = (m.get("image") or {}).get("caption") or ""
                resp = _send_tg_photo(cfg, chat_id, photo[0], photo[1], f"{head}\n{ab.esc(cap)}{foot}", buttons)
            else:
                resp = ab.send(cfg, chat_id, f"{head}\n{ab.esc(desc)[:3000]}{foot}", buttons)
            _remember(db, chat_id, resp, wa_id)
    finally:
        db.close()


def _relay_reply(cfg, db, chat_id, user_id, msg, wa_id):
    who = ((msg.get("from") or {}).get("first_name") or "Admin")
    cust = _name(db, wa_id)
    if not wa.within_window(db, wa_id):
        ab.send(cfg, chat_id, f"⚠️ Not sent: {ab.esc(cust)} last messaged more than 24 hours ago, and WhatsApp only allows replies "
                              f"within 24 hours. Call them instead, or wait for them to message again.",
                [[ab.url_btn("📞 Call / open chat", f"https://wa.me/{wa_id}")]])
        return
    try:
        if msg.get("photo"):
            fid = msg["photo"][-1]["file_id"]
            f = ab.tg(cfg, "getFile", file_id=fid).json()["result"]["file_path"]
            data = requests.get(f"https://api.telegram.org/file/bot{cfg['token']}/{f}", timeout=60).content
            mid = wa.upload_media(data, "image/jpeg", "photo.jpg")
            wa.send_image_id(wa_id, mid, msg.get("caption"))
            sent = "📷 photo" + (f": {msg['caption']}" if msg.get("caption") else "")
        elif msg.get("text"):
            wa.send_text(wa_id, msg["text"])
            sent = msg["text"]
        else:
            ab.send(cfg, chat_id, "Only text and photos can be sent to WhatsApp from here.")
            return
    except Exception as e:
        ab.send(cfg, chat_id, f"❌ Not sent to {ab.esc(cust)}: {ab.esc(str(e))[:300]}")
        return
    _hold(db, wa_id)
    _log(db, user_id, "wa_reply", f"{wa_id}: {sent[:200]}")
    ab.send(cfg, chat_id, f"✅ Sent to {ab.esc(cust)} on WhatsApp. The bot stays quiet for {HOLD_HOURS}h.",
            [[ab.btn("🤖 Back to bot", f"wab:{wa_id}")]])
    for other in dict.fromkeys(cfg["admins"]):
        if str(other) != str(chat_id):
            r = ab.send(cfg, other, f"↩️ {ab.esc(who)} replied to <b>{ab.esc(cust)}</b> (+{wa_id}):\n{ab.esc(sent)[:1500]}")
            _remember(db, other, r, wa_id)


def _back_to_bot(cfg, db, chat_id, user_id, wa_id):
    _hold(db, wa_id, hours=0)
    lang = wa.get_lang(db, wa_id) or "en"
    note = "✅ 已转回自助下单。输入 *菜单* 开始。" if lang == "zh" else "✅ You're back with our ordering bot. Type *menu* any time."
    sent = True
    if wa.within_window(db, wa_id):
        try:
            wa.send_text(wa_id, note)
        except Exception:
            sent = False
    _log(db, user_id, "wa_bot_back", wa_id)
    ab.send(cfg, chat_id, f"🤖 {ab.esc(_name(db, wa_id))} is back with the bot." + ("" if sent else " (They couldn't be told — outside 24h.)"))


def process(update):
    """Runs before the admin bot: catches replies to forwarded WhatsApp messages and 'Back to bot' taps."""
    try:
        msg = update.get("message") or {}
        cb = update.get("callback_query") or {}
        rep = msg.get("reply_to_message") or {}
        data = cb.get("data") or ""
        if rep or data.startswith("wab:"):
            cfg = ab.load_config()
            frm = msg.get("from") or cb.get("from") or {}
            chat = msg.get("chat") or (cb.get("message") or {}).get("chat") or {}
            if cfg and chat.get("type") == "private" and str(frm.get("id")) in cfg["admins"]:
                try:
                    ab._ensure_tables()
                except Exception:
                    pass
                db = SessionLocal()
                try:
                    _ensure(db)
                    if data.startswith("wab:"):
                        ab.tg(cfg, "answerCallbackQuery", callback_query_id=cb["id"])
                        _back_to_bot(cfg, db, chat["id"], str(frm["id"]), data[4:])
                        return
                    r = db.execute(text("SELECT wa_id FROM wa_relay WHERE chat_id = :c AND tg_msg_id = :m"),
                                   {"c": str(chat["id"]), "m": rep.get("message_id")}).first()
                    if r:
                        try:
                            _relay_reply(cfg, db, chat["id"], str(frm["id"]), msg, r[0])
                        except Exception as e:  # never fall through to the admin bot with a customer reply
                            logger.exception(f"[Relay] reply failed: {e}")
                            ab.send(cfg, chat["id"], f"⚠️ Something went wrong sending that reply: {ab.esc(str(e))[:200]}")
                        return
                finally:
                    db.close()
    except Exception as e:
        logger.exception(f"[Relay] error: {e}")
    return _orig_process(update)


def install(app=None):
    global _orig_process
    if _orig_process is None:
        _orig_process = ab.process
        ab.process = process
    wa.FORWARD = forward
