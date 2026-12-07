"""WhatsApp Cloud API (Meta) for the Zen Zu Fu ordering number.
Stage 1: receive messages (signed webhook), store them, send text / buttons / lists / images, Telegram alert for each
incoming message. While WA_BOT_MODE=test the bot only answers the numbers in WA_TEST_NUMBERS; everyone else gets no
automatic reply (their message still reaches Telegram).
Settings (.env.whatsapp, separate from .env): WA_PHONE_NUMBER_ID, WA_WABA_ID, WA_APP_ID, WA_TOKEN, WA_APP_SECRET, WA_VERIFY_TOKEN,
                 WA_GRAPH_VERSION (default v25.0), WA_BOT_MODE (off|test|live), WA_TEST_NUMBERS (comma list, 65XXXXXXXX)
"""
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

import requests
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import text

from app.admin_security import require_admin_key
from app.database import SessionLocal

logger = logging.getLogger(__name__)
router = APIRouter()
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env.whatsapp"  # own file: the main settings refuse unknown keys
_env_cache = {"mtime": None, "vals": {}}


# ── settings ─────────────────────────────────────────────────────────────────
def cfg(name, default=""):
    """Read from the process environment, else from the app's .env (re-read when the file changes)."""
    v = os.getenv(name)
    if v not in (None, ""):
        return v
    try:
        mt = _ENV_FILE.stat().st_mtime
        if mt != _env_cache["mtime"]:
            vals = {}
            for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
                m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$", line)
                if m and not line.lstrip().startswith("#"):
                    vals[m.group(1)] = m.group(2).strip().strip('"').strip("'")
            _env_cache.update(mtime=mt, vals=vals)
        return _env_cache["vals"].get(name, default) or default
    except OSError:
        return default


def _graph(path):
    return f"https://graph.facebook.com/{cfg('WA_GRAPH_VERSION', 'v25.0')}/{path.lstrip('/')}"


def _headers():
    return {"Authorization": f"Bearer {cfg('WA_TOKEN')}", "Content-Type": "application/json"}


def configured():
    return bool(cfg("WA_TOKEN") and cfg("WA_PHONE_NUMBER_ID") and cfg("WA_APP_SECRET"))


# ── storage ──────────────────────────────────────────────────────────────────
def _ensure(db):
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_contacts (wa_id VARCHAR(32) PRIMARY KEY, name TEXT, lang VARCHAR(5), "
                    "last_in_at TIMESTAMP, created_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_referrals (msg_id VARCHAR(128) PRIMARY KEY, wa_id VARCHAR(32), source_type VARCHAR(20), "
                    "source_id VARCHAR(64), headline TEXT, source_url TEXT, ctwa_clid TEXT, created_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_messages (msg_id VARCHAR(128) PRIMARY KEY, wa_id VARCHAR(32), direction VARCHAR(3), "
                    "mtype VARCHAR(20), body TEXT, status VARCHAR(20), error TEXT, created_at TIMESTAMP, updated_at TIMESTAMP)"))
    db.commit()


def _save_msg(db, msg_id, wa_id, direction, mtype, body, status=None, error=None):
    if db.execute(text("SELECT 1 FROM wa_messages WHERE msg_id = :i"), {"i": msg_id}).first():
        return False
    now = datetime.utcnow()
    db.execute(text("INSERT INTO wa_messages (msg_id, wa_id, direction, mtype, body, status, error, created_at, updated_at) "
                    "VALUES (:i, :w, :d, :t, :b, :s, :e, :n, :n)"),
               {"i": msg_id, "w": wa_id, "d": direction, "t": mtype, "b": body, "s": status, "e": error, "n": now})
    db.commit()
    return True


def _touch_contact(db, wa_id, name):
    now = datetime.utcnow()
    if db.execute(text("SELECT 1 FROM wa_contacts WHERE wa_id = :w"), {"w": wa_id}).first():
        db.execute(text("UPDATE wa_contacts SET name = COALESCE(:n, name), last_in_at = :t WHERE wa_id = :w"),
                   {"n": name, "t": now, "w": wa_id})
    else:
        db.execute(text("INSERT INTO wa_contacts (wa_id, name, last_in_at, created_at) VALUES (:w, :n, :t, :t)"),
                   {"w": wa_id, "n": name, "t": now})
    db.commit()


def latest_referral(db, wa_id, days=7):
    """Most recent ad this customer came from in the last `days` days, or None."""
    r = db.execute(text("SELECT source_type, source_id, headline, created_at FROM wa_referrals WHERE wa_id = :w AND created_at >= :s "
                        "ORDER BY created_at DESC"), {"w": wa_id, "s": datetime.utcnow() - timedelta(days=days)}).first()
    return dict(zip(("source_type", "source_id", "headline", "at"), r)) if r else None


def get_lang(db, wa_id):
    r = db.execute(text("SELECT lang FROM wa_contacts WHERE wa_id = :w"), {"w": wa_id}).first()
    return r[0] if r else None


def set_lang(db, wa_id, lang):
    db.execute(text("UPDATE wa_contacts SET lang = :l WHERE wa_id = :w"), {"l": lang, "w": wa_id})
    db.commit()


# ── sending ──────────────────────────────────────────────────────────────────
def _send(to, payload, log_body):
    if not configured():
        raise RuntimeError("WhatsApp is not configured (see .env.whatsapp)")
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, **payload}
    r = requests.post(_graph(f"{cfg('WA_PHONE_NUMBER_ID')}/messages"), headers=_headers(), json=body, timeout=20)
    data = r.json() if r.content else {}
    db = SessionLocal()
    try:
        _ensure(db)
        if r.status_code >= 400 or "error" in data:
            err = (data.get("error") or {})
            msg = f"{err.get('code')}: {err.get('message')} {((err.get('error_data') or {}).get('details') or '')}".strip()
            _save_msg(db, f"err-{datetime.utcnow().timestamp()}-{to}", to, "out", payload.get("type"), log_body, "failed", msg)
            raise RuntimeError(f"WhatsApp send failed: {msg}")
        mid = ((data.get("messages") or [{}])[0]).get("id") or f"out-{datetime.utcnow().timestamp()}"
        _save_msg(db, mid, to, "out", payload.get("type"), log_body, "sent")
        return mid
    finally:
        db.close()


def send_text(to, body, preview_url=False):
    return _send(to, {"type": "text", "text": {"body": body[:4096], "preview_url": preview_url}}, body)


def send_buttons(to, body, buttons, header=None, footer=None, image_url=None):
    """buttons: [(id, title)] max 3, title max 20 chars."""
    inter = {"type": "button", "body": {"text": body[:1024]},
             "action": {"buttons": [{"type": "reply", "reply": {"id": i[:256], "title": t[:20]}} for i, t in buttons[:3]]}}
    if image_url:
        inter["header"] = {"type": "image", "image": {"link": image_url}}
    elif header:
        inter["header"] = {"type": "text", "text": header[:60]}
    if footer:
        inter["footer"] = {"text": footer[:60]}
    return _send(to, {"type": "interactive", "interactive": inter}, body + " " + " | ".join(t for _, t in buttons))


def send_list(to, body, button_label, rows, header=None, footer=None, section_title=None):
    """rows: [(id, title<=24, description<=72)] max 10."""
    inter = {"type": "list", "body": {"text": body[:4096]},
             "action": {"button": button_label[:20], "sections": [{"title": (section_title or "Menu")[:24],
                        "rows": [{"id": i[:200], "title": t[:24], "description": (d or "")[:72]} for i, t, d in rows[:10]]}]}}
    if header:
        inter["header"] = {"type": "text", "text": header[:60]}
    if footer:
        inter["footer"] = {"text": footer[:60]}
    return _send(to, {"type": "interactive", "interactive": inter}, body + " [list: " + ", ".join(t for _, t, _ in rows) + "]")


def send_image(to, url, caption=None):
    return _send(to, {"type": "image", "image": {"link": url, **({"caption": caption[:1024]} if caption else {})}}, f"[image] {caption or ''}")


def send_image_id(to, media_id, caption=None):
    return _send(to, {"type": "image", "image": {"id": media_id, **({"caption": caption[:1024]} if caption else {})}}, f"[image] {caption or ''}")


def send_template(to, name, lang, body_params=(), url_param=None):
    comps = []
    if body_params:
        comps.append({"type": "body", "parameters": [{"type": "text", "text": str(x)[:200]} for x in body_params]})
    if url_param is not None:
        comps.append({"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": str(url_param)}]})
    return _send(to, {"type": "template", "template": {"name": name, "language": {"code": lang}, "components": comps}},
                 f"[template {name}/{lang}] " + " | ".join(map(str, body_params)))


def upload_media(data, mime, filename="file"):
    r = requests.post(_graph(f"{cfg('WA_PHONE_NUMBER_ID')}/media"), headers={"Authorization": f"Bearer {cfg('WA_TOKEN')}"},
                      data={"messaging_product": "whatsapp", "type": mime}, files={"file": (filename, data, mime)}, timeout=60)
    j = r.json()
    if "id" not in j:
        raise RuntimeError(f"WhatsApp media upload failed: {(j.get('error') or {}).get('message')}")
    return j["id"]


def download_media(media_id):
    """(bytes, mime) of a customer's photo/voice/document."""
    info = requests.get(_graph(media_id), headers=_headers(), timeout=20).json()
    if "url" not in info:
        raise RuntimeError(f"WhatsApp media lookup failed: {(info.get('error') or {}).get('message')}")
    r = requests.get(info["url"], headers={"Authorization": f"Bearer {cfg('WA_TOKEN')}"}, timeout=60)
    r.raise_for_status()
    return r.content, info.get("mime_type") or "application/octet-stream"


def within_window(db, wa_id, hours=23.5):
    """True if the customer messaged in the last ~24h (free-form messages allowed)."""
    r = db.execute(text("SELECT last_in_at FROM wa_contacts WHERE wa_id = :w"), {"w": wa_id}).first()
    if not r or not r[0]:
        return False
    t = r[0] if not isinstance(r[0], str) else datetime.fromisoformat(r[0])
    return datetime.utcnow() - t < timedelta(hours=hours)


def mark_read(msg_id):
    try:
        requests.post(_graph(f"{cfg('WA_PHONE_NUMBER_ID')}/messages"), headers=_headers(),
                      json={"messaging_product": "whatsapp", "status": "read", "message_id": msg_id}, timeout=10)
    except Exception as e:
        logger.warning(f"[WA] mark read failed: {e}")


# ── account helpers (setup) ──────────────────────────────────────────────────
def phone_info():
    r = requests.get(_graph(cfg("WA_PHONE_NUMBER_ID")), headers=_headers(), timeout=20,
                     params={"fields": "display_phone_number,verified_name,name_status,status,quality_rating,platform_type,code_verification_status"})
    return r.json()


def register_number(pin):
    r = requests.post(_graph(f"{cfg('WA_PHONE_NUMBER_ID')}/register"), headers=_headers(), timeout=30,
                      json={"messaging_product": "whatsapp", "pin": str(pin)})
    return r.json()


def subscribe_app():
    r = requests.post(_graph(f"{cfg('WA_WABA_ID')}/subscribed_apps"), headers=_headers(), timeout=20)
    return r.json()


# ── incoming ─────────────────────────────────────────────────────────────────
def _digits(v):
    return re.sub(r"\D", "", v or "")


def is_test_number(wa_id):
    nums = {_digits(x) for x in cfg("WA_TEST_NUMBERS").split(",") if _digits(x)}
    return _digits(wa_id) in nums


def _esc(v):
    return str(v or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _alert(msg):
    try:
        from app.telegram_client import send_telegram_message
        send_telegram_message(msg)
    except Exception as e:
        logger.warning(f"[WA] telegram alert failed: {e}")


def _describe(m):
    t = m.get("type")
    if t == "text":
        return (m.get("text") or {}).get("body", "")
    if t == "interactive":
        i = m.get("interactive") or {}
        r = i.get("button_reply") or i.get("list_reply") or {}
        return f"[tapped] {r.get('title', '')}"
    if t == "button":
        return f"[tapped] {(m.get('button') or {}).get('text', '')}"
    if t in ("image", "video", "audio", "document", "sticker"):
        cap = (m.get(t) or {}).get("caption")
        return f"[{t}]" + (f" {cap}" if cap else "")
    if t == "location":
        loc = m.get("location") or {}
        return f"[location] {loc.get('name') or ''} {loc.get('address') or ''} ({loc.get('latitude')}, {loc.get('longitude')})".strip()
    return f"[{t}]"


def reply_id(m):
    """id of the tapped button / list row, else None."""
    if m.get("type") == "interactive":
        i = m.get("interactive") or {}
        return (i.get("button_reply") or i.get("list_reply") or {}).get("id")
    if m.get("type") == "button":
        return (m.get("button") or {}).get("payload")
    return None


# Stage-1 test bot. Replaced by the ordering bot in later stages (hook: BOT_HANDLER).
def test_bot(db, wa_id, name, m):
    rid = reply_id(m)
    if rid == "lang_en":
        set_lang(db, wa_id, "en")
        send_text(wa_id, "✅ Language set to English.\n\nThis is the Zen Zu Fu test bot — ordering is coming soon. Type *menu* to see a sample list.")
    elif rid == "lang_zh":
        set_lang(db, wa_id, "zh")
        send_text(wa_id, "✅ 已设置为中文。\n\n这是曾祖父测试机器人，订购功能即将推出。输入 *菜单* 查看示例。")
    elif rid and rid.startswith("demo_"):
        send_text(wa_id, f"You picked: {_describe(m).replace('[tapped] ', '')} ✅")
    else:
        body = _describe(m).strip().lower()
        if body in ("menu", "菜单"):
            zh = get_lang(db, wa_id) == "zh"
            send_list(wa_id, "测试菜单 (示例)" if zh else "Sample menu (test only)", "查看" if zh else "View",
                      [("demo_bg", "Black Gold 黑金", "From $45.90"), ("demo_rp", "Red Prawn 红虾", "From $29.90")])
        else:
            send_buttons(wa_id, f"Hi {name or ''}! Welcome to Zen Zu Fu Durians 🌿\n欢迎来到曾祖父榴莲！\n\nPlease choose a language / 请选择语言",
                         [("lang_en", "English"), ("lang_zh", "中文")])


BOT_HANDLER = None  # set by the ordering bot module later: fn(db, wa_id, name, message) -> bool (handled)
FORWARD = None  # set by the Telegram relay: fn(wa_id, name, message, description) for messages the bot did not answer


def handle_message(m, name):
    db = SessionLocal()
    try:
        _ensure(db)
        wa_id, mid = m.get("from"), m.get("id")
        if not wa_id or not mid:
            return
        desc = _describe(m)
        if not _save_msg(db, mid, wa_id, "in", m.get("type"), desc):
            return  # Meta re-sent the same message
        _touch_contact(db, wa_id, name)
        ref = m.get("referral")
        if ref:  # chat started from a Click-to-WhatsApp ad (or a Facebook/Instagram post)
            try:
                db.execute(text("INSERT INTO wa_referrals (msg_id, wa_id, source_type, source_id, headline, source_url, ctwa_clid, created_at) "
                                "VALUES (:i, :w, :t, :s, :h, :u, :c, :n)"),
                           {"i": mid, "w": wa_id, "t": (ref.get("source_type") or "")[:20], "s": (ref.get("source_id") or "")[:64],
                            "h": (ref.get("headline") or ref.get("body") or "")[:300], "u": ref.get("source_url"), "c": ref.get("ctwa_clid"),
                            "n": datetime.utcnow()})
                db.commit()
            except Exception as e:
                db.rollback()
                logger.warning(f"[WA] saving ad referral failed: {e}")
        mark_read(mid)
        mode = cfg("WA_BOT_MODE", "test").lower()
        handled = False
        if mode == "live" or (mode == "test" and is_test_number(wa_id)):
            if BOT_HANDLER:
                handled = BOT_HANDLER(db, wa_id, name, m)
            else:
                test_bot(db, wa_id, name, m)
                handled = True
        if not handled and FORWARD:
            try:
                FORWARD(wa_id, name, m, desc)
            except Exception as e:
                logger.error(f"[WA] forwarding to Telegram failed: {e}")
                _alert(f"💬 <b>WhatsApp</b> from {_esc(name or 'customer')} (+{_esc(wa_id)}):\n{_esc(desc)[:800]}")
        elif not handled or mode != "live":
            _alert(f"💬 <b>WhatsApp</b> from {_esc(name or 'customer')} (+{_esc(wa_id)}):\n{_esc(desc)[:800]}"
                   + ("" if handled else "\n<i>(no automatic reply)</i>"))
    except Exception as e:
        logger.error(f"[WA] handling message failed: {e}")
        db.rollback()
    finally:
        db.close()


def handle_status(s):
    db = SessionLocal()
    try:
        _ensure(db)
        st = s.get("status")
        err = "; ".join(f"{e.get('code')}: {e.get('title') or e.get('message')}" for e in (s.get("errors") or [])) or None
        db.execute(text("UPDATE wa_messages SET status = :s, error = COALESCE(:e, error), updated_at = :t WHERE msg_id = :i"),
                   {"s": st, "e": err, "t": datetime.utcnow(), "i": s.get("id")})
        db.commit()
        if st == "failed":
            _alert(f"⚠️ <b>WhatsApp message to +{_esc(s.get('recipient_id'))} failed</b>: {_esc(err)}")
    except Exception as e:
        logger.error(f"[WA] status update failed: {e}")
        db.rollback()
    finally:
        db.close()


def _process(payload):
    for entry in payload.get("entry") or []:
        for ch in entry.get("changes") or []:
            v = ch.get("value") or {}
            if v.get("metadata", {}).get("phone_number_id") not in (None, cfg("WA_PHONE_NUMBER_ID")):
                continue
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in v.get("contacts") or []}
            for m in v.get("messages") or []:
                handle_message(m, names.get(m.get("from")))
            for s in v.get("statuses") or []:
                handle_status(s)


@router.get("/webhooks/whatsapp")
def wa_verify(mode: str = Query(None, alias="hub.mode"), token: str = Query(None, alias="hub.verify_token"),
              challenge: str = Query(None, alias="hub.challenge")):
    if mode == "subscribe" and token and cfg("WA_VERIFY_TOKEN") and hmac.compare_digest(token, cfg("WA_VERIFY_TOKEN")):
        return PlainTextResponse(challenge or "")
    raise HTTPException(403, "verification failed")


@router.post("/webhooks/whatsapp")
async def wa_webhook(request: Request):
    raw = await request.body()
    sig = request.headers.get("x-hub-signature-256", "")
    secret = cfg("WA_APP_SECRET")
    good = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest() if secret else None
    if not good or not hmac.compare_digest(sig, good):
        logger.warning("[WA] webhook with bad signature rejected")
        raise HTTPException(401, "bad signature")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise HTTPException(400, "bad json")
    threading.Thread(target=_process, args=(payload,), daemon=True).start()  # answer Meta at once
    return {"ok": True}


# ── admin ────────────────────────────────────────────────────────────────────
@router.get("/admin/whatsapp/status")
def api_status(_=Depends(require_admin_key)):
    if not configured():
        return {"configured": False}
    return {"configured": True, "mode": cfg("WA_BOT_MODE", "test"), "test_numbers": cfg("WA_TEST_NUMBERS"), "phone": phone_info()}


@router.post("/admin/whatsapp/send-text")
def api_send_text(payload: dict = Body(...), _=Depends(require_admin_key)):
    to, body = _digits(payload.get("to")), (payload.get("text") or "").strip()
    if not to or not body:
        raise HTTPException(400, "to and text are required")
    try:
        return {"message_id": send_text(to, body)}
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@router.get("/admin/whatsapp/messages")
def api_messages(limit: int = 50, _=Depends(require_admin_key)):
    db = SessionLocal()
    try:
        _ensure(db)
        rows = db.execute(text("SELECT m.created_at, m.direction, m.wa_id, c.name, m.mtype, m.body, m.status, m.error FROM wa_messages m "
                               "LEFT JOIN wa_contacts c ON c.wa_id = m.wa_id ORDER BY m.created_at DESC LIMIT :l"), {"l": min(limit, 500)})
        return [dict(zip(("at", "dir", "wa_id", "name", "type", "body", "status", "error"), r)) for r in rows]
    finally:
        db.close()


def install(app):
    app.include_router(router)
