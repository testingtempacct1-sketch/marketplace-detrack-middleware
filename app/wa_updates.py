"""WhatsApp delivery updates for every driver-delivered order (Shopify, TikTok, Shopee, WhatsApp/custom, bot orders):
'on the way' (with tracking link) when the driver picks up,
'delivered' when done (+ the delivery photo if the customer messaged in the last 24h).
Inside WhatsApp's 24h window a normal message is sent; outside it, an approved template (created by the deploy script).
"""
import logging
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta

import requests
from fastapi import APIRouter, Depends
from sqlalchemy import text

from app import whatsapp_cloud as wa
from app.admin_security import require_admin_key
from app.database import SessionLocal
from app.models import DriverJob, OrderSync, TrackingToken

logger = logging.getLogger(__name__)
router = APIRouter()
PUBLIC = "https://api.zenzufudurians.com.sg"
POD_DIR = "/opt/marketplace-detrack-middleware/pod_photos"
LOOKBACK_DAYS = 14
_started = False

TPL = {  # name -> (category, {lang: (body, button text)})
    "zzf_on_the_way": {
        "en": ("Hi {{1}}, your Zen Zu Fu order {{2}} is on the way 🚚 Tap below to track your delivery live.", "Track delivery"),
        "zh_CN": ("您好 {{1}}，您的曾祖父订单 {{2}} 正在配送中 🚚 点下方实时追踪。", "追踪配送")},
    "zzf_delivered": {
        "en": ("Hi {{1}}, your Zen Zu Fu order {{2}} has been delivered ✅ Thank you for choosing Zen Zu Fu Durians, enjoy! 🌿 "
               "The delivery photo is on your tracking page.", "View delivery"),
        "zh_CN": ("您好 {{1}}，您的曾祖父订单 {{2}} 已送达 ✅ 感谢选择曾祖父榴莲，请慢慢享用！🌿 送货照片可在追踪页面查看。", "查看送达")},
}
TPL.update({
    "iconic_tree_on_the_way": {
        "en": ("Hi {{1}}, your Christmas tree order {{2}} from The Iconic Shop is on the way 🎄 Tap below to track your delivery live.", "Track delivery"),
        "zh_CN": ("您好 {{1}}，您在 The Iconic Shop 订购的圣诞树（订单 {{2}}）正在配送中 🎄 点下方实时追踪。", "追踪配送")},
    "iconic_tree_delivered": {
        "en": ("Hi {{1}}, your Christmas tree order {{2}} from The Iconic Shop has been delivered ✅ Thank you and Merry Christmas! 🎄 "
               "The delivery photo is on your tracking page.", "View delivery"),
        "zh_CN": ("您好 {{1}}，您在 The Iconic Shop 订购的圣诞树（订单 {{2}}）已送达 ✅ 感谢您，圣诞快乐！🎄 送货照片可在追踪页面查看。", "查看送达")},
})
TREE_TEXT = {
    "on_way": ("🎄 Your Christmas tree order *{ref}* from The Iconic Shop is on the way!\nTrack it live: {url}",
               "🎄 您在 The Iconic Shop 订购的圣诞树（订单 *{ref}*）正在配送中！\n实时追踪：{url}"),
    "delivered": ("✅ Your Christmas tree order *{ref}* from The Iconic Shop has been delivered. Thank you and Merry Christmas! 🎄\n{url}",
                  "✅ 您在 The Iconic Shop 订购的圣诞树（订单 *{ref}*）已送达。感谢您，圣诞快乐！🎄\n{url}"),
}
TREE_WORDS = re.compile(r"christmas\s*trees?|x-?mas\s*trees?|圣诞树|聖誕樹|\bnordmann\b|\bnoble\s*fir\b|\bfraser\s*fir\b|\bfir\b", re.I)


def is_tree_order(o):
    """True when the order's items (or remarks) are Christmas trees."""
    try:
        names = " ".join(str(i.get("name") or "") for i in json.loads(o.items_json or "[]"))
    except (ValueError, TypeError, AttributeError):
        names = o.items_json or ""
    return bool(TREE_WORDS.search(names))


TEXT = {
    "on_way": ("🚚 Your order *{ref}* is on the way!\nTrack it live: {url}", "🚚 您的订单 *{ref}* 正在配送中！\n实时追踪：{url}"),
    "delivered": ("✅ Your order *{ref}* has been delivered. Thank you for choosing Zen Zu Fu Durians, enjoy! 🌿\n{url}",
                  "✅ 您的订单 *{ref}* 已送达。感谢选择曾祖父榴莲，请慢慢享用！🌿\n{url}"),
}


def _ensure(db):
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_notify (ref VARCHAR(16) NOT NULL, kind VARCHAR(20) NOT NULL, how VARCHAR(20), "
                    "error TEXT, sent_at TIMESTAMP, PRIMARY KEY (ref, kind))"))
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_notify_orders (order_sync_id INTEGER NOT NULL, kind VARCHAR(20) NOT NULL, wa_id VARCHAR(32), "
                    "how VARCHAR(20), error TEXT, sent_at TIMESTAMP, PRIMARY KEY (order_sync_id, kind))"))
    for col in ("msg_id VARCHAR(128)", "ref VARCHAR(80)"):
        try:
            db.execute(text(f"ALTER TABLE wa_notify_orders ADD COLUMN {col}"))
            db.commit()
        except Exception:
            db.rollback()  # already there
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_notify_state (id INTEGER PRIMARY KEY, started_at TIMESTAMP)"))
    if not db.execute(text("SELECT 1 FROM wa_notify_state WHERE id = 1")).first():
        db.execute(text("INSERT INTO wa_notify_state (id, started_at) VALUES (1, :t)"), {"t": datetime.utcnow()})
    db.commit()


def _started_at(db):
    r = db.execute(text("SELECT started_at FROM wa_notify_state WHERE id = 1")).first()
    return r[0] if not isinstance(r[0], str) else datetime.fromisoformat(r[0])


def tracking_url(db, order_sync_id):
    t = db.query(TrackingToken).filter(TrackingToken.order_sync_id == order_sync_id).first()
    if not t:
        t = TrackingToken(order_sync_id=order_sync_id, token=secrets.token_urlsafe(16))
        db.add(t)
        db.commit()
    return t.token, f"{PUBLIC}/track/{t.token}"


def _pod_file(job):
    p = (job.pod_photo_url or "") if job is not None else ""
    if p.startswith("pod/"):
        f = os.path.join(POD_DIR, p[4:])
        return f if os.path.isfile(f) else None
    return None


def sg_whatsapp(phone):
    """'+65 9123 4567' / '91234567' / '6591234567' -> '6591234567'; masked or non-Singapore numbers -> None."""
    if not phone or "*" in phone:
        return None
    d = re.sub(r"\D", "", phone)
    if len(d) == 8 and d[0] in "3689":
        d = "65" + d
    return d if re.fullmatch(r"65[3689]\d{7}", d) else None


def order_ref(o):
    m = re.search(r"Order ID:\s*(\S+)", o.remarks or "")
    if o.source and o.source.startswith("tiktok") and m:
        return m.group(1)
    if o.shopify_order_name:
        return o.shopify_order_name
    return o.source_order_id if o.source == "shopee" else (o.detrack_do_number or o.source_order_id or str(o.id))


_alerted = {}


def _alert_once(key, msg, minutes=60):
    now = time.time()
    if now - _alerted.get(key, 0) > minutes * 60:
        _alerted[key] = now
        wa._alert(msg)


def send_update(db, wa_id, lang, name, kind, refs, token, url, job=None, tree=False):
    """Returns (how, error, whatsapp message id). tree=True: Christmas tree wording under The Iconic Shop."""
    first = (name or "there").split()[0][:30]
    zh = lang == "zh"
    ref = ", ".join(refs)[:60]
    try:
        if wa.within_window(db, wa_id):
            mid_main = wa.send_text(wa_id, (TREE_TEXT if tree else TEXT)[kind][1 if zh else 0].format(ref=ref, url=url))
            how = "text"
            f = _pod_file(job) if kind == "delivered" else None
            if f:
                with open(f, "rb") as fh:
                    mid = wa.upload_media(fh.read(), mimetypes.guess_type(f)[0] or "image/jpeg", os.path.basename(f))
                wa.send_image_id(wa_id, mid, "📷 送货照片" if zh else "📷 Delivery photo")
                how = "text+photo"
            return how, None, mid_main
        tpl = ("iconic_tree_on_the_way" if kind == "on_way" else "iconic_tree_delivered") if tree else \
              ("zzf_on_the_way" if kind == "on_way" else "zzf_delivered")
        mid_main = wa.send_template(wa_id, tpl, "zh_CN" if zh else "en", (first, ref),
                         url_param=token)
        return "template", None, mid_main
    except Exception as e:
        err = str(e)[:400]
        logger.warning(f"[WA updates] {kind} to +{wa_id} ({ref}) failed: {err}")
        low = err.lower()
        if "template" in low or "132001" in low or "access token" in low or "190:" in low:
            _alert_once(f"tpl-{kind}", f"⚠️ WhatsApp '{kind}' updates are failing: {wa._esc(err)[:250]}")
        return None, err, None


def run_once(db):
    """Every driver pickup / delivery since this feature started -> one WhatsApp message per customer (all platforms)."""
    _ensure(db)
    start = _started_at(db)
    jobs = (db.query(DriverJob).filter(DriverJob.status.in_(("picked_up", "delivered")))
            .filter((DriverJob.picked_up_at >= start) | (DriverJob.delivered_at >= start)).all())
    bot_orders = {r[0]: r[1:] for r in db.execute(text("SELECT order_sync_id, ref, wa_id, lang, name FROM wa_orders WHERE order_sync_id IS NOT NULL"))}
    groups = {}  # (wa_id, kind) -> [orders]
    for job in jobs:
        kind = "delivered" if job.status == "delivered" else "on_way"
        when = job.delivered_at if kind == "delivered" else job.picked_up_at
        if not job.order_sync_id or not when or when < start:
            continue
        o = db.get(OrderSync, job.order_sync_id)
        if not o or o.sync_status == "cancelled" or o.delivery_status == "cancelled" or (o.sync_status == "print_only" and (o.source or "").startswith("tiktok")):
            continue
        if db.execute(text("SELECT 1 FROM wa_notify_orders WHERE order_sync_id = :o AND kind = :k"), {"o": o.id, "k": kind}).first():
            continue
        b = bot_orders.get(o.id)
        if b and db.execute(text("SELECT 1 FROM wa_notify WHERE ref = :r AND kind = :k"), {"r": b[0], "k": kind}).first():
            continue  # sent by the earlier bot-only version
        if b:
            ref, wa_id, lang, name = b
        else:
            wa_id = sg_whatsapp(o.phone)
            ref, lang, name = order_ref(o), (wa.get_lang(db, wa_id) if wa_id else None) or "en", o.customer_name
        if not wa_id:
            db.execute(text("INSERT INTO wa_notify_orders (order_sync_id, kind, wa_id, how, error, sent_at, ref) VALUES (:o, :k, NULL, 'skipped', :e, :t, :r)"),
                       {"o": o.id, "k": kind, "e": f"no Singapore WhatsApp number ({(o.phone or '')[:20]})", "t": datetime.utcnow(), "r": order_ref(o)})
            db.commit()
            continue
        groups.setdefault((wa_id, kind), []).append((o, job, ref, lang, name))
    sent = 0
    for (wa_id, kind), items in groups.items():
        o, job, ref, lang, name = items[0]
        token, url = tracking_url(db, o.id)
        tree = all(is_tree_order(x[0]) for x in items)
        how, err, msg_id = send_update(db, wa_id, lang, name, kind, [x[2] for x in items], token, url, job, tree=tree)
        for x in items:
            db.execute(text("INSERT INTO wa_notify_orders (order_sync_id, kind, wa_id, how, error, sent_at, msg_id, ref) "
                            "VALUES (:o, :k, :w, :h, :e, :t, :m, :r)"),
                       {"o": x[0].id, "k": kind, "w": wa_id, "h": how or "failed", "e": err, "t": datetime.utcnow(), "m": msg_id, "r": x[2]})
        db.commit()
        sent += 1 if how else 0
    return sent


@router.get("/admin/wa-updates/recent")
def api_recent(limit: int = 50, _=Depends(require_admin_key)):
    """Latest tracking / delivered messages with what WhatsApp reported back (sent, delivered, read, failed)."""
    db = SessionLocal()
    try:
        _ensure(db)
        wa._ensure(db)
        rows = db.execute(text(
            "SELECT n.order_sync_id, n.kind, n.wa_id, n.how, n.error, n.sent_at, n.ref, m.status, m.error, o.customer_name "
            "FROM wa_notify_orders n LEFT JOIN wa_messages m ON m.msg_id = n.msg_id LEFT JOIN order_sync o ON o.id = n.order_sync_id "
            "ORDER BY n.sent_at DESC LIMIT :l"), {"l": min(limit, 300)}).fetchall()
        out = []
        for oid, kind, w, how, err, at, ref, st, werr, cust in rows:
            if how == "skipped":
                status = "skipped"
            elif how == "failed" or st == "failed":
                status = "failed"
            else:
                status = st or "sent"
            out.append({"order_sync_id": oid, "ref": ref, "customer": cust, "wa_id": w, "kind": kind, "how": how, "status": status,
                        "error": werr or err, "sent_at": at})
        return out
    finally:
        db.close()


def _loop():
    time.sleep(40)
    while True:
        db = SessionLocal()
        try:
            run_once(db)
        except Exception as e:
            db.rollback()
            logger.error(f"[WA updates] round failed: {e}")
        finally:
            db.close()
        time.sleep(60)


# ── templates ────────────────────────────────────────────────────────────────
def create_templates():
    out = []
    for name, langs in TPL.items():
        for lang, (body, btn) in langs.items():
            comp = [{"type": "BODY", "text": body, "example": {"body_text": [["Jordan", "WA2611290001"]]}},
                    {"type": "BUTTONS", "buttons": [{"type": "URL", "text": btn, "url": f"{PUBLIC}/track/{{{{1}}}}",
                                                     "example": [f"{PUBLIC}/track/abc123XYZ"]}]}]
            r = requests.post(wa._graph(f"{wa.cfg('WA_WABA_ID')}/message_templates"), headers=wa._headers(), timeout=30,
                              json={"name": name, "language": lang, "category": "UTILITY", "components": comp})
            j = r.json()
            out.append((name, lang, j.get("status") or (j.get("error") or {}).get("error_user_msg") or (j.get("error") or {}).get("message")))
    return out


def template_status():
    r = requests.get(wa._graph(f"{wa.cfg('WA_WABA_ID')}/message_templates"), headers=wa._headers(), timeout=30,
                     params={"fields": "name,language,status,rejected_reason", "limit": 100})
    return [(t["name"], t["language"], t["status"], t.get("rejected_reason")) for t in r.json().get("data", []) if t["name"] in TPL]


@router.get("/admin/wa-updates/templates")
def api_templates(_=Depends(require_admin_key)):
    return [dict(zip(("name", "language", "status", "rejected_reason"), t)) for t in template_status()]


def install(app):
    global _started
    app.include_router(router)
    if not _started and os.getenv("WA_UPDATES_JOB", "1") != "0":
        _started = True
        threading.Thread(target=_loop, daemon=True, name="wa-updates").start()
