"""Zen Zu Fu admin assistant (Telegram, no AI).

Approved admins send a phone number, an order number or a name to look things up,
or use the menu buttons. Every action reuses the dashboard's own functions, and
anything that changes data asks for confirmation first and is logged.

Config: /root/zzf-admin-bot.json
  {"token": "<BotFather token>", "secret": "<random>", "admins": [123], "slots": ["7-11pm"]}
Anyone not in admins is ignored (told their Telegram ID on /start, for setup).
"""
import json
import logging
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta

import requests
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Column, DateTime, String, Text, func, or_

from app.database import Base, SessionLocal
from app.models import Driver, DriverJob, OrderSync, TrackingToken

logger = logging.getLogger(__name__)
router = APIRouter()

CONFIG_PATH = os.environ.get("ZZF_ADMIN_BOT_CONFIG", "/root/zzf-admin-bot.json")
WEBHOOK_PATH = "/webhooks/telegram-admin"
PUBLIC_URL = "https://api.zenzufudurians.com.sg"
SGT = timedelta(hours=8)
SESSION_MINUTES = 30
WA_TEMPLATE = "Hi {name}, your Zen Zu Fu order {order} is on the way! 🚚 Track your delivery live here: {link}"
STATUS = {
    "info_recv": "Waiting for driver", "created": "Waiting for driver", "out_for_delivery": "Out for delivery",
    "completed": "Delivered", "failed": "Delivery failed", "on_hold": "On hold", "returned": "Returned",
    "cancelled": "Cancelled", None: "—",
}
CANCEL_REASONS = ["Customer cancelled", "Duplicate order", "Out of stock", "Wrong details"]
HOLD_REASONS = ["Customer asked to deliver later", "Customer not reachable", "Address problem", "Payment issue"]
EDIT_FIELDS = [("name", "Name"), ("phone", "Phone"), ("address", "Address"), ("items", "Items"),
               ("date", "Delivery date"), ("slot", "Time slot"), ("note", "Note")]
LABEL_SOURCES = [("shopify", "Shopify"), ("tiktok_shop", "TikTok"), ("shopee", "Shopee"), ("whatsapp", "Custom / WhatsApp")]


class AdminBotSession(Base):
    __tablename__ = "admin_bot_sessions"
    chat_id = Column(String(40), primary_key=True)
    state = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


class AdminBotLog(Base):
    __tablename__ = "admin_bot_log"
    id = Column(String(40), primary_key=True)
    user_id = Column(String(40))
    action = Column(String(40))
    detail = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


_tables_ready = False


def _ensure_tables():
    global _tables_ready
    if not _tables_ready:
        from app.database import engine
        AdminBotSession.__table__.create(bind=engine, checkfirst=True)
        AdminBotLog.__table__.create(bind=engine, checkfirst=True)
        _tables_ready = True


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        return None
    cfg["admins"] = [str(x) for x in cfg.get("admins", [])] + [str(x) for x in cfg.get("viewers", [])]
    cfg.setdefault("slots", ["7-11pm"])
    return cfg


# ── Telegram API ─────────────────────────────────────────────────────────────

def tg(cfg, method, **payload):
    try:
        r = requests.post(f"https://api.telegram.org/bot{cfg['token']}/{method}", json=payload, timeout=15)
        if r.status_code != 200:
            logger.warning(f"[AdminBot] {method} failed: {r.text[:200]}")
        return r
    except Exception as e:
        logger.warning(f"[AdminBot] {method} error: {e}")
        return None


def send(cfg, chat_id, text, buttons=None):
    payload = {"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    return tg(cfg, "sendMessage", **payload)


def send_photo(cfg, chat_id, path, caption=""):
    try:
        with open(path, "rb") as f:
            requests.post(f"https://api.telegram.org/bot{cfg['token']}/sendPhoto",
                          data={"chat_id": chat_id, "caption": caption[:1000]}, files={"photo": f}, timeout=30)
    except Exception as e:
        logger.warning(f"[AdminBot] sendPhoto error: {e}")


def esc(s):
    return (str(s) if s is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def btn(text, data):
    return {"text": text[:60], "callback_data": data[:64]}


def url_btn(text, url):
    return {"text": text[:60], "url": url}


# ── Sessions and log ─────────────────────────────────────────────────────────

def get_state(db, chat_id):
    s = db.get(AdminBotSession, str(chat_id))
    if not s or not s.state:
        return None
    if s.updated_at and datetime.utcnow() - s.updated_at > timedelta(minutes=SESSION_MINUTES):
        s.state = None
        db.commit()
        return None
    return json.loads(s.state)


def set_state(db, chat_id, state):
    s = db.get(AdminBotSession, str(chat_id))
    if not s:
        s = AdminBotSession(chat_id=str(chat_id))
        db.add(s)
    s.state = json.dumps(state) if state else None
    s.updated_at = datetime.utcnow()
    db.commit()


def log(db, user_id, action, detail=""):
    db.add(AdminBotLog(id=f"{time.time_ns()}", user_id=str(user_id), action=action, detail=str(detail)[:2000]))
    db.commit()


# ── Helpers ──────────────────────────────────────────────────────────────────

def today_sgt():
    return (datetime.utcnow() + SGT).date()


def sgt(dt, fmt="%-d %b, %-I:%M %p"):
    return (dt + SGT).strftime(fmt) if dt else ""


def ago(dt):
    if not dt:
        return "never"
    m = int((datetime.utcnow() - dt).total_seconds() // 60)
    if m < 1:
        return "just now"
    if m < 60:
        return f"{m}m ago"
    if m < 48 * 60:
        return f"{m // 60}h ago"
    return f"{m // 1440}d ago"


def digits(s):
    return re.sub(r"\D", "", s or "")


def wa_phone(p):
    d = digits(p)
    if len(d) == 8:
        return "65" + d if d[0] in "89" else None
    if len(d) == 10 and d.startswith("65"):
        return d if d[2] in "89" else None
    return d if 10 <= len(d) <= 15 else None


def items_list(o):
    try:
        return json.loads(o.items_json or "[]")
    except Exception:
        return []


def items_text(o):
    its = items_list(o)
    if its:
        return ", ".join(f"{i.get('quantity', 1)}× {i.get('name', '')}" for i in its)
    return "" if (o.items_json or "").strip() in ("", "[]") else o.items_json


def order_ref(o):
    m = re.search(r"Order ID:\s*(\S+)", o.remarks or "")
    if o.source and o.source.startswith("tiktok") and m:
        return m.group(1)
    if o.shopify_order_name:
        return o.shopify_order_name
    return o.source_order_id if o.source == "shopee" else (o.detrack_do_number or o.source_order_id)


def source_name(o):
    s = (o.source or "").lower()
    for k, v in (("shopify", "Shopify"), ("tiktok", "TikTok"), ("shopee", "Shopee"), ("whatsapp", "Custom")):
        if k in s:
            return v
    return o.source or "—"


def is_marketplace(o):
    return any(k in (o.source or "") for k in ("shopify", "tiktok", "shopee"))


def is_cancelled(o):
    return o.sync_status == "cancelled" or o.delivery_status == "cancelled"


def is_done(o):
    return o.delivery_status == "completed" or bool(o.collected_at)


def latest_job(db, o):
    return db.query(DriverJob).filter(DriverJob.order_sync_id == o.id).order_by(DriverJob.id.desc()).first()


def tracking_url(db, o):
    if o.tracking_link:
        return o.tracking_link
    t = db.query(TrackingToken).filter(TrackingToken.order_sync_id == o.id).first()
    return f"{PUBLIC_URL}/track/{t.token}" if t else None


def wa_link(db, o, template=WA_TEMPLATE):
    phone, url = wa_phone(o.phone), tracking_url(db, o)
    if not (phone and url):
        return None
    from urllib.parse import quote
    text = (template.replace("{name}", (o.customer_name or "").strip() or "there")
            .replace("{order}", str(order_ref(o))).replace("{link}", url)
            .replace("{driver}", o.assigned_driver or "our driver"))
    return f"https://wa.me/{phone}?text={quote(text)}"


def phone_matches(db, last8, limit=200):
    rows = (db.query(OrderSync).filter(OrderSync.phone.like(f"%{last8[-4:]}%"))
            .order_by(OrderSync.id.desc()).limit(2000).all())
    return [o for o in rows if digits(o.phone).endswith(last8)][:limit]


def find_order(db, text):
    t = text.strip()
    q = db.query(OrderSync)
    if t.startswith("#"):
        return q.filter(OrderSync.shopify_order_name == t).order_by(OrderSync.id.desc()).first()
    up = t.upper()
    o = q.filter(or_(OrderSync.detrack_do_number == up, OrderSync.source_order_id == t,
                     OrderSync.source_order_id == up)).order_by(OrderSync.id.desc()).first()
    if o:
        return o
    if t.isdigit():
        o = q.filter(OrderSync.shopify_order_name == f"#{t}").first()
        if o:
            return o
        return q.filter(OrderSync.remarks.like(f"%Order ID:{t}%")).order_by(OrderSync.id.desc()).first()
    return None


def parse_item(text):
    m = re.match(r"^\s*(\d{1,3})\s*[x×]?\s+(.+)$", text) or re.match(r"^\s*(.+?)\s*[x×]\s*(\d{1,3})\s*$", text)
    if m:
        a, b = m.groups()
        qty, name = (int(a), b) if a.isdigit() else (int(b), a)
    else:
        qty, name = 1, text
    name = " ".join(name.split())[:200]
    return {"name": name, "quantity": max(1, min(qty, 999))} if name and not name.isdigit() else None


def parse_items(text):
    out = []
    for part in re.split(r"[,\n;]+", text):
        if part.strip():
            it = parse_item(part)
            if not it:
                return None
            out.append(it)
    return out or None


def parse_date(t):
    t = t.strip().lower()
    if t in ("today", "tdy"):
        return today_sgt()
    if t in ("tomorrow", "tmr", "tml"):
        return today_sgt() + timedelta(days=1)
    try:
        return date.fromisoformat(t)
    except ValueError:
        return None


def remark_parts(remarks):
    return [p.strip() for p in (remarks or "").split(" | ") if p.strip()]


def set_remark(remarks, kind, value):
    """Change the 'Slot:' part or the free note in remarks, keeping order IDs and the other part."""
    parts = remark_parts(remarks)
    keep = [p for p in parts if "Order ID:" in p]
    slot = next((p for p in parts if p.startswith("Slot:")), "")
    note = " | ".join(p for p in parts if "Order ID:" not in p and not p.startswith("Slot:"))
    if kind == "slot":
        slot = f"Slot: {value}" if value else ""
    else:
        note = value
    return " | ".join(x for x in keep + [slot, note] if x) or None


def current_note(o):
    return " | ".join(p for p in remark_parts(o.remarks) if "Order ID:" not in p and not p.startswith("Slot:"))


# ── Views ────────────────────────────────────────────────────────────────────

def order_card(db, o):
    lines = [f"<b>{esc(source_name(o))} · {esc(order_ref(o))}</b>",
             f"DO: <code>{esc(o.detrack_do_number or '—')}</code>",
             f"👤 {esc(o.customer_name or '—')} · {esc(o.phone or '—')}",
             f"🏠 {esc(o.address or '—')}{' ' + esc(o.postal_code) if o.postal_code and o.postal_code not in (o.address or '') else ''}",
             f"📦 {esc(items_text(o) or '—')}",
             f"📅 {esc(o.delivery_date or '—')}{' · ' + esc(o.delivery_time) if o.delivery_time else ''}"
             + (" · self pickup" if o.is_self_pickup else "")]
    linked = []
    try:
        from app.order_links import members as _link_members
        linked = [m for m in _link_members(db, o.id) if m.id != o.id]
        if linked:
            lines.append("🔗 Combined delivery with " + ", ".join(esc(order_ref(m)) for m in linked))
    except Exception:
        pass
    note = current_note(o)
    if note:
        lines.append(f"📝 {esc(note[:200])}")
    if is_cancelled(o):
        status = "Cancelled"
    elif o.collected_at:
        status = f"Collected {sgt(o.collected_at)}"
    else:
        status = STATUS.get(o.delivery_status, o.delivery_status or "—")
    if o.sync_status == "print_only":
        status = "Label only (other shop)"
    lines.append(f"\n<b>Status: {esc(status)}</b>")
    job = latest_job(db, o)
    if job:
        if job.picked_up_at:
            lines.append(f"🚚 {esc(o.assigned_driver or '')} picked up {sgt(job.picked_up_at)}")
        if job.status == "delivered" and job.delivered_at:
            lines.append(f"✅ Delivered {sgt(job.delivered_at)}" + (f" · received by {esc(job.received_by)}" if job.received_by else ""))
        if job.status in ("failed", "on_hold") and job.fail_reason:
            lines.append(f"⚠️ {esc(job.fail_reason)}")
    lines.append(f"🖨 Label: {esc(o.label_printed or '—')}")
    url = tracking_url(db, o)
    if url:
        lines.append(f"📍 {esc(url)}")

    b = []
    row = []
    if digits(o.phone):
        row.append(btn("👤 Customer", f"c:{digits(o.phone)[-8:]}"))
    wl = wa_link(db, o)
    if wl and not is_cancelled(o):
        row.append(url_btn("💬 WhatsApp link", wl))
    if row:
        b.append(row)
    if job and job.status == "delivered" and job.pod_photo_url:
        b.append([btn("📷 Delivery photo", f"p:{o.id}")])
    if o.sync_status == "print_only" or is_cancelled(o):
        return "\n".join(lines), b
    try:
        from app.tiktok_ship import why_not as _tt_why_not
        if (o.source or "").startswith("tiktok"):
            if o.tiktok_synced in ("shipped", "delivered"):
                lines.insert(-2 if url else -1, "📦 Shipped out on TikTok")
            elif not _tt_why_not(o):
                b.append([btn("📦 Ship out on TikTok", f"ts:{o.id}")])
    except ImportError:
        pass
    if not is_done(o) and o.delivery_status != "out_for_delivery":
        try:
            import app.order_links  # noqa: F401
            b.append([btn("✂️ Unlink", f"lu:{o.id}") if linked else btn("🔗 Link with another order", f"lk:{o.id}")]
                     + ([btn("🔗 Add another", f"lk:{o.id}")] if linked else []))
        except ImportError:
            pass
    row = [btn("🔁 Reprint", f"r:{o.id}")]
    if o.label_printed in ("queued", "printing", "failed") or (o.label_printed is None and not is_done(o)):
        row.append(btn("⛔ Cancel print", f"cp:{o.id}"))
    b.append(row)
    if not is_done(o):
        row = [btn("✏️ Edit", f"ed:{o.id}")]
        if o.delivery_status in ("on_hold", "returned"):
            row.append(btn("▶️ Release", f"rl:{o.id}"))
        else:
            row.append(btn("⏸ Hold", f"h:{o.id}"))
        b.append(row)
        row = []
        if o.is_self_pickup and not o.collected_at:
            row.append(btn("✅ Mark collected", f"mc:{o.id}"))
        row.append(btn("🚫 Cancel order", f"x:{o.id}"))
        b.append(row)
    return "\n".join(lines), b


def customer_view(db, last8):
    orders = phone_matches(db, last8)
    if not orders:
        return f"No customer with phone {esc(last8)}.", [[btn("➕ New order with this number", f"n:{last8}")]]
    live = [o for o in orders if not is_cancelled(o)]
    o0 = orders[0]
    first = min((o.created_at for o in live if o.created_at), default=None)
    last = max((o.created_at for o in live if o.created_at), default=None)
    lines = [f"<b>{esc(o0.customer_name or 'Customer')}</b> · {esc(o0.phone)}",
             f"🏠 {esc(o0.address or '—')}",
             f"🧾 {len(live)} order(s)" + (f" · first {sgt(first, '%-d %b %Y')} · last {sgt(last, '%-d %b %Y')}" if first else "")]
    for o in live:
        if o.delivery_date == today_sgt().isoformat():
            lines.append(f"Today: {esc(order_ref(o))} — {esc(STATUS.get(o.delivery_status, o.delivery_status))}")
    lines.append("\nRecent orders:")
    buttons = []
    for o in orders[:5]:
        tag = " (cancelled)" if is_cancelled(o) else ""
        lines.append(f"• {esc(o.delivery_date or sgt(o.created_at, '%Y-%m-%d'))} · {esc(items_text(o)[:60])}{tag}")
        buttons.append([btn(f"{order_ref(o)} · {o.delivery_date or ''}", f"o:{o.id}")])
    buttons.append([btn("➕ New order for this customer", f"n:{last8}")])
    return "\n".join(lines), buttons


def name_search(db, text):
    rows = (db.query(OrderSync).filter(func.lower(OrderSync.customer_name).like(f"%{text.lower()}%"))
            .order_by(OrderSync.id.desc()).limit(300).all())
    people = {}
    for o in rows:
        k = digits(o.phone)[-8:]
        if k and k not in people:
            people[k] = o
    if not people:
        return f"No customer named “{esc(text)}”.", None
    if len(people) == 1:
        return customer_view(db, next(iter(people)))
    buttons = [[btn(f"{o.customer_name} · {o.phone}", f"c:{k}")] for k, o in list(people.items())[:10]]
    more = f" (showing 10 of {len(people)})" if len(people) > 10 else ""
    return f"{len(people)} customers match “{esc(text)}”{more}. Pick one:", buttons


def list_view(db, kind):
    today = today_sgt().isoformat()
    q = db.query(OrderSync).filter(OrderSync.sync_status.notin_(["cancelled", "archived", "print_only"]))
    if kind == "today":
        rows, title = q.filter(OrderSync.delivery_date == today).order_by(OrderSync.id).all(), "All orders for today"
    elif kind == "out":
        rows, title = (q.filter(OrderSync.delivery_status == "out_for_delivery")
                       .order_by(OrderSync.assigned_driver).all(), "Orders on the road now")
    else:
        week = (today_sgt() - timedelta(days=7)).isoformat()
        rows = q.filter(or_(OrderSync.delivery_status.in_(["failed", "on_hold", "returned"]),
                            (OrderSync.label_printed == "failed") & (OrderSync.delivery_date >= week))
                        ).order_by(OrderSync.id).all()
        title = "Orders that need attention"
    if not rows:
        return f"<b>{title}</b>\nNothing here.", [[btn("⬅️ Menu", "m:")]]
    counts = {}
    for o in rows:
        k = STATUS.get(o.delivery_status, o.delivery_status)
        counts[k] = counts.get(k, 0) + 1
    head = f"<b>{title}: {len(rows)}</b>\n" + " · ".join(f"{k} {v}" for k, v in counts.items())
    if kind == "prob":
        lbl = sum(1 for o in rows if o.label_printed == "failed")
        if lbl:
            head += f"\n🖨 Label failed: {lbl}"
    buttons = []
    for o in rows[:30]:
        extra = f" · {o.assigned_driver}" if kind == "out" and o.assigned_driver else ""
        if kind == "prob" and o.label_printed == "failed":
            extra += " · 🖨 failed"
        buttons.append([btn(f"{(o.customer_name or '')[:18]} · {STATUS.get(o.delivery_status, o.delivery_status)}{extra}", f"o:{o.id}")])
    if len(rows) > 30:
        head += f"\n(showing first 30 of {len(rows)})"
    return head, buttons


def menu():
    return [[btn("➕ Create a new order", "n:")],
            [btn("📦 All orders for today", "l:today")],
            [btn("🚚 Orders on the road now", "l:out")],
            [btn("❗ Orders that need attention", "l:prob")],
            [btn("📲 Send tracking links to customers", "wq:")],
            [btn("💰 Driver deliveries & pay", "sm:")],
            [btn("👨‍✈️ Manage drivers", "dl:")],
            [btn("🖨 Check the printer", "pr:")],
            [btn("📈 Today's numbers", "st:")],
            [btn("🏆 Best customers", "tc:month")],
            [btn("🏷 Print a label only (no order)", "lb:")]]


HELP = ("<b>Look something up</b> by sending me:\n"
        "• a phone number → that customer and their orders\n"
        "• an order number (TikTok, Shopee, ZF-…, #1042) → the order, with buttons to edit, hold, cancel or reprint\n"
        "• a name → matching customers\n\n"
        "<b>Or tap a button:</b>\n"
        "➕ <b>Create a new order</b> – step by step; the label prints automatically\n"
        "📦 <b>All orders for today</b> – everything due for delivery today\n"
        "🚚 <b>On the road now</b> – orders drivers have picked up\n"
        "❗ <b>Need attention</b> – failed or held deliveries, and labels that didn't print\n"
        "📲 <b>Send tracking links</b> – open WhatsApp with the tracking message ready for each customer\n"
        "💰 <b>Driver deliveries & pay</b> – deliveries and $ per driver, any day\n"
        "👨‍✈️ <b>Manage drivers</b> – who is online, add a driver, reset PIN, deactivate\n"
        "🖨 <b>Check the printer</b> – is the laptop and printer working, any labels waiting\n"
        "📈 <b>Today's numbers</b> – orders by shop, delivered, cancelled, pay\n"
        "🏆 <b>Best customers</b> – top customers this month or all time\n"
        "🏷 <b>Print a label only</b> – print a shipping label without creating an order\n\n"
        "/menu shows this again · /cancel stops any form")


# ── Reports ──────────────────────────────────────────────────────────────────

def driver_rows(db):
    from app.models import DriverLocation
    try:
        from app.models import DriverSession
        active = {s.driver_id for s in db.query(DriverSession).filter(DriverSession.expires_at > datetime.utcnow()).all()}
    except Exception:
        active = None
    start = datetime.combine(today_sgt(), datetime.min.time()) - SGT
    out = []
    for d in db.query(Driver).order_by(Driver.is_active.desc(), Driver.name).all():
        loc = (db.query(DriverLocation).filter(DriverLocation.driver_id == d.id)
               .order_by(DriverLocation.tracked_at.desc()).first())
        delivered = (db.query(DriverJob).filter(DriverJob.driver_id == d.id, DriverJob.status == "delivered",
                                                DriverJob.delivered_at >= start).count())
        if d.is_active != "true":
            dot, state = "⛔", "Deactivated"
        elif active is not None and d.id not in active:
            dot, state = "⚪", f"Logged out · seen {ago(loc.tracked_at) if loc else 'never'}"
        elif loc and loc.tracked_at and datetime.utcnow() - loc.tracked_at <= timedelta(minutes=5):
            dot, state = "🟢", f"Live · {ago(loc.tracked_at)}"
        elif loc and loc.tracked_at and datetime.utcnow() - loc.tracked_at <= timedelta(minutes=30):
            dot, state = "🟠", f"No signal · {ago(loc.tracked_at)}"
        else:
            dot, state = "🔴", f"Offline · {ago(loc.tracked_at) if loc else 'no GPS yet'}"
        out.append({"d": d, "loc": loc, "dot": dot, "state": state, "delivered": delivered})
    return out


def drivers_view(db):
    rows = driver_rows(db)
    if not rows:
        return "No drivers yet.", [[btn("➕ Add driver", "dn:")]]
    lines = ["<b>Drivers</b>"] + [f"{r['dot']} <b>{esc(r['d'].name)}</b> · {esc(r['state'])} · {r['delivered']} delivered today" for r in rows]
    b = [[btn(f"{r['dot']} {r['d'].name}", f"dv:{r['d'].id}")] for r in rows]
    b.append([btn("➕ Add driver", "dn:")])
    return "\n".join(lines), b


def driver_view(db, did):
    r = next((x for x in driver_rows(db) if x["d"].id == did), None)
    if not r:
        return "Driver not found.", None
    d = r["d"]
    lines = [f"{r['dot']} <b>{esc(d.name)}</b>", f"📞 {esc(d.phone or '—')}", f"Status: {esc(r['state'])}",
             f"Delivered today: {r['delivered']}"]
    b = []
    if r["loc"]:
        b.append([btn("📍 Show on map", f"dm:{d.id}")])
    if d.is_active == "true":
        b.append([btn("🔑 Reset PIN", f"dp:{d.id}"), btn("⛔ Deactivate", f"dd:{d.id}")])
    else:
        b.append([btn("✅ Reactivate", f"da:{d.id}")])
    b.append([btn("⬅️ Drivers", "dl:")])
    return "\n".join(lines), b


def summary_view(db, day):
    try:
        from app.driver_summary import day_summary
    except ImportError:
        return "Driver summary is not installed on the server.", None
    data = day_summary(date=day.isoformat(), _=True, db=db)
    fee = data.get("fee_per_delivery", 10)
    label = "today" if day == today_sgt() else day.strftime("%a %-d %b %Y")
    lines = [f"<b>Driver deliveries & pay · {label}</b>"]
    if not data.get("drivers"):
        lines.append("No driver activity on this day.")
    for d in data.get("drivers", []):
        lines.append(f"• <b>{esc(d['name'])}</b>: {d['delivered']} delivered · ${d['fee']:.0f}"
                     + (f" · {d['picked_up']} out" if d.get("picked_up") else "")
                     + (f" · {d['held']} held" if d.get("held") else ""))
    t = data.get("totals", {})
    if data.get("drivers"):
        lines.append(f"\n<b>TOTAL: {t.get('delivered', 0)} delivered · ${t.get('fee', 0):.0f}</b> (${fee:.0f} each)")
    prev, nxt = day - timedelta(days=1), day + timedelta(days=1)
    b = [[btn("◀️", f"sm:{prev}"), btn("Today", "sm:"), btn("▶️", f"sm:{nxt}")]]
    return "\n".join(lines), b


def printer_view(db):
    from app.print_queue_client import get_printer_status
    s = get_printer_status(db)
    alive = s.get("client_alive")
    online = s.get("printer_online")
    lines = ["<b>Printer check</b>",
             f"Print client: {'🟢 running' if alive else '🔴 not running'}"
             + (f" (last seen {sgt(datetime.fromisoformat(s['last_seen']))})" if s.get("last_seen") and not alive else ""),
             f"Printer: {'🟢 online' if online else ('🔴 offline' if online is False else '— unknown')}"
             + (f" · {esc(s.get('printer_name'))}" if s.get("printer_name") else ""),
             f"Labels waiting: {s.get('pending', 0)} · failed: {s.get('failed', 0)} · printed last 30 min: {s.get('recently_printed', 0)}"]
    if s.get("pending") and not alive:
        lines.append("\nLabels will print when the laptop and print client are back on.")
    b = []
    try:
        from app.print_guard import list_computers
        g = list_computers(db)
        lines.append("\n<b>Label printer computer</b>" + (" — ⏸ PAUSED, labels are waiting" if g["paused"] else ""))
        if not g["computers"]:
            lines.append("None yet. The first computer running the new print client becomes it.")
        for c in g["computers"]:
            lines.append(f"{'●' if c['active'] else '○'} {esc(c['display'])} — {computer_status(c)}" + (" <b>(active)</b>" if c["active"] else ""))
            b.append([btn(f"{'✅' if c['active'] else '🖥'} {c['display']}", f"pc:{c['key']}")])
        for c in g["old_clients"]:
            lines.append(f"🚫 Old print client ({esc(c['ip'])}) · seen {ago(c['last_seen'])} — blocked, switch it off")
        if not g["paused"]:
            b.append([btn("⏸ Pause printing", "pp:")])
    except ImportError:
        pass
    b.append([btn("↺ Refresh", "pr:")])
    return "\n".join(lines), b


def computer_status(c):
    if not c["online"]:
        return f"⚪ offline · last seen {ago(c['last_seen'])}"
    if c.get("printer_online") is not None and not c["printer_online"]:
        return "🟠 online · printer not ready"
    return "🟢 online · printer ready"


def computer_card(db, key):
    from app.print_guard import list_computers
    g = list_computers(db)
    c = next((x for x in g["computers"] if x["key"] == key), None)
    if not c:
        return "That computer is no longer on the list.", [[btn("🖨 Check the printer", "pr:")]]
    lines = [f"🖥 <b>{esc(c['display'])}</b>" + (" (active)" if c["active"] else ""),
             f"Computer name: {esc(c['name'] or '—')} · {esc(c['ip'] or '')}",
             f"Status: {computer_status(c)}"]
    if c.get("printer_name"):
        lines.append(f"Printer: {esc(c['printer_name'])}")
    b = []
    if not c["active"]:
        b.append([btn("✅ Make this the label printer", f"pa:{key}")])
    b.append([btn("✏️ Rename", f"pn:{key}")] + ([] if c["active"] else [btn("🗑 Remove from list", f"prm:{key}")]))
    b.append([btn("⬅️ Back", "pr:")])
    return "\n".join(lines), b


def stats_view(db):
    today = today_sgt().isoformat()
    rows = (db.query(OrderSync).filter(OrderSync.delivery_date == today,
                                       OrderSync.sync_status.notin_(["archived", "print_only"])).all())
    live = [o for o in rows if not is_cancelled(o)]
    by_src = {}
    for o in live:
        by_src[source_name(o)] = by_src.get(source_name(o), 0) + 1
    st = {}
    for o in live:
        k = "Collected" if o.collected_at else STATUS.get(o.delivery_status, o.delivery_status)
        st[k] = st.get(k, 0) + 1
    lines = [f"<b>Today's numbers ({today_sgt():%-d %b})</b>",
             f"Orders: {len(live)}" + (f" ({', '.join(f'{k} {v}' for k, v in by_src.items())})" if by_src else ""),
             "Status: " + (", ".join(f"{k} {v}" for k, v in st.items()) or "—"),
             f"Cancelled: {len(rows) - len(live)}",
             f"Labels not printed: {sum(1 for o in live if o.label_printed in ('failed', 'queued', None))}"]
    try:
        from app.driver_summary import day_summary
        t = day_summary(date=today, _=True, db=db).get("totals", {})
        lines.append(f"Delivered by drivers: {t.get('delivered', 0)} · fees ${t.get('fee', 0):.0f}")
    except Exception:
        pass
    return "\n".join(lines), [[btn("💰 Driver deliveries & pay", "sm:")], [btn("📦 All orders for today", "l:today")]]


def top_view(db, period):
    from app.main import get_top_customers
    if period == "month":
        t = today_sgt()
        res = get_top_customers(limit=10, source=None, date_from=t.replace(day=1).isoformat(),
                                date_to=t.isoformat(), _=True, db=db)
        title = f"Best customers · {t:%B %Y}"
    else:
        res = get_top_customers(limit=10, source=None, date_from=None, date_to=None, _=True, db=db)
        title = "Best customers · all time"
    lines = [f"<b>{title}</b>"]
    for i, c in enumerate(res.get("customers", []), 1):
        spent = f" · ${c['total_spent']:.0f}" if c.get("total_spent") else ""
        lines.append(f"{i}. {esc(c['customer_name'])} — {c['order_count']} order{'s' if c['order_count'] != 1 else ''}{spent}")
    if len(lines) == 1:
        lines.append("No delivered orders in this period.")
    return "\n".join(lines), [[btn("This month", "tc:month"), btn("All time", "tc:all")]]


def wa_queue_view(db):
    try:
        from app.whatsapp_queue import whatsapp_queue
    except ImportError:
        return "The WhatsApp queue is not installed on the server.", None
    rows = whatsapp_queue(_=True, db=db).get("data", [])
    todo = [r for r in rows if not r.get("whatsapp_sent_at")]
    sent = len(rows) - len(todo)
    if not rows:
        return "<b>Send tracking links</b>\nNo orders out for delivery yet. Orders appear here when a driver scans them.", None
    lines = [f"<b>Send tracking links</b> · {len(todo)} to send · {sent} sent today",
             "Tap 💬 to open WhatsApp with the message typed, press send, then tap ✓ here."]
    b = []
    for r in todo[:20]:
        o = db.get(OrderSync, r["id"])
        link = wa_link(db, o) if o else None
        if link:
            b.append([url_btn(f"💬 {(r.get('customer_name') or '')[:20]}", link), btn("✓ Sent", f"ws:{r['id']}")])
        else:
            lines.append(f"• {esc(r.get('customer_name'))}: no mobile number")
    b.append([btn("↺ Refresh", "wq:")])
    return "\n".join(lines), b


# ── Multi-step forms ─────────────────────────────────────────────────────────

def popular_items(db, n=8):
    counts = {}
    for (ij,) in db.query(OrderSync.items_json).order_by(OrderSync.id.desc()).limit(500).all():
        try:
            for i in json.loads(ij or "[]"):
                name = (i.get("name") or "").strip()
                if name and len(name) <= 40:
                    counts[name] = counts.get(name, 0) + 1
        except Exception:
            pass
    return [k for k, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:n]]


FORM_STEPS = {
    "order": ("phone", "name", "address", "items", "date", "slot", "note"),
    "label": ("ref", "source", "phone", "name", "address", "items", "date"),
    "driver": ("dname", "dphone"),
}


def summary(st):
    if st["form"] == "driver":
        return f"<b>New driver — please check</b>\n👨‍✈️ {esc(st['dname'])}\n📞 {esc(st.get('dphone') or '—')}"
    head = "New order" if st["form"] == "order" else "Custom label"
    lines = [f"<b>{head} — please check</b>"]
    if st["form"] == "label":
        lines.append(f"🏷 {esc(st['ref'])} · {esc(dict(LABEL_SOURCES).get(st['source'], st['source']))}")
    lines += [f"👤 {esc(st['name'])} · {esc(st['phone'] or '—')}",
              f"🏠 {esc(st['address'])}{'' if st['postal'] in st['address'] else ' · ' + esc(st['postal'])}",
              "📦 " + ", ".join(f"{i['quantity']}× {esc(i['name'])}" for i in st['items']),
              f"📅 {esc(st['date'])}{' · ' + esc(st['slot']) if st.get('slot') else ''}"]
    if st.get("note"):
        lines.append(f"📝 {esc(st['note'])}")
    if st["form"] == "label":
        lines.append("\nThis prints a label only. It does not create an order for the drivers.")
    return "\n".join(lines)


def summary_buttons(st):
    fields = {"order": [("name", "Name"), ("address", "Address"), ("items", "Items"), ("date", "Date"),
                        ("slot", "Slot"), ("note", "Note")],
              "label": [("ref", "Label no."), ("name", "Name"), ("address", "Address"), ("items", "Items"), ("date", "Date")],
              "driver": [("dname", "Name"), ("dphone", "Phone")]}[st["form"]]
    rows = [[btn("✅ Confirm", "f:ok")]]
    for i in range(0, len(fields), 3):
        rows.append([btn(f"✏️ {lbl}", f"e:{k}") for k, lbl in fields[i:i + 3]])
    rows.append([btn("❌ Cancel", "f:cancel")])
    return rows


def ask(cfg, db, chat_id, st):
    """Ask for the next missing field of the form, or show the summary."""
    st["step"] = next((s for s in FORM_STEPS[st["form"]] if s not in st), "confirm")
    set_state(db, chat_id, st)
    step = st["step"]
    title = {"order": "➕ <b>New order</b>\n", "label": "🏷 <b>Custom label</b>\n", "driver": "➕ <b>New driver</b>\n"}[st["form"]]
    first = step == FORM_STEPS[st["form"]][0]
    pre = (title + "(/cancel to stop)\n") if first else ""
    if step == "phone":
        send(cfg, chat_id, pre + "Customer's phone number?",
             [[btn("No phone", "t:-")]] if st["form"] == "label" else None)
    elif step == "name":
        send(cfg, chat_id, pre + "Customer's name?")
    elif step == "address":
        send(cfg, chat_id, "Delivery address, including the 6-digit postal code?")
    elif step == "items":
        got = ", ".join(f"{i['quantity']}× {esc(i['name'])}" for i in st.get("_items", []))
        b = [[btn(p, f"i:{k}")] for k, p in enumerate(popular_items(db))]
        if st.get("_items"):
            b.append([btn("✔️ Done with items", "i:done")])
        send(cfg, chat_id, (f"Items so far: {got}\n\n" if got else "") +
             "Add an item: tap one, or type it like <code>2 MSW 1kg</code>.", b)
    elif step == "date":
        t = today_sgt()
        send(cfg, chat_id, "Delivery date? Tap one, or type it as YYYY-MM-DD.",
             [[btn(f"Today ({t:%-d %b})", f"d:{t}"), btn(f"Tomorrow ({t + timedelta(days=1):%-d %b})", f"d:{t + timedelta(days=1)}")]])
    elif step == "slot":
        send(cfg, chat_id, "Delivery time slot? Type it, e.g. <code>7-11pm</code>, or skip.", [[btn("No slot", "s:-")]])
    elif step == "note":
        send(cfg, chat_id, "Note for the driver? Type it, or skip.", [[btn("Skip", "t:-")]])
    elif step == "ref":
        send(cfg, chat_id, pre + "Order number to print on the label? (e.g. the marketplace order number)",
             [[btn("Make one up for me", "t:-")]])
    elif step == "source":
        send(cfg, chat_id, "Which shop is it for?", [[btn(lbl, f"sr:{k}")] for k, lbl in LABEL_SOURCES])
    elif step == "dname":
        send(cfg, chat_id, pre + "Driver's name? This is what they type to log in.")
    elif step == "dphone":
        send(cfg, chat_id, "Driver's phone number?", [[btn("Skip", "t:-")]])
    else:
        send(cfg, chat_id, summary(st), summary_buttons(st))


def start_form(cfg, db, chat_id, form, phone8=""):
    st = {"form": form}
    if form == "order" and phone8:
        st["phone"] = phone8
        prev = phone_matches(db, phone8, limit=1)
        if prev:
            p = prev[0]
            st["_prev"] = {"name": p.customer_name or "", "address": p.address or "", "postal": p.postal_code or ""}
            set_state(db, chat_id, st)
            send(cfg, chat_id, f"➕ <b>New order</b> (/cancel to stop)\nReturning customer:\n👤 {esc(p.customer_name)}\n🏠 {esc(p.address)}",
                 [[btn("Use these", "u:yes"), btn("Change", "u:no")]])
            return
    ask(cfg, db, chat_id, st)


def clean_phone(t):
    d = digits(t)
    if len(d) == 10 and d.startswith("65"):
        d = d[2:]
    return d if len(d) >= 8 else None


def form_text(cfg, db, chat_id, st, t):
    step = st.get("step")
    if step == "phone":
        d = clean_phone(t)
        if not d:
            send(cfg, chat_id, "That doesn't look like a phone number. Please send 8 digits, e.g. 91234567.")
            return
        if st["form"] == "order" and len(d) == 8:
            st.pop("phone", None)
            start_form(cfg, db, chat_id, "order", d)
            return
        st["phone"] = d
    elif step in ("name", "dname"):
        if not t:
            return
        if step == "dname":
            if db.query(Driver).filter(func.lower(Driver.name) == t.lower()).first():
                send(cfg, chat_id, "A driver with that name already exists. Please use a different name.")
                return
        st[step] = t[:100]
    elif step == "dphone":
        d = clean_phone(t)
        if not d:
            send(cfg, chat_id, "Please send 8 digits, or tap Skip.")
            return
        st["dphone"] = d
    elif step == "address":
        pcs = re.findall(r"\b\d{6}\b", t)
        if not pcs:
            send(cfg, chat_id, "I couldn't find a 6-digit postal code. Please send the full address including it.")
            return
        st["address"], st["postal"] = " ".join(t.split())[:300], pcs[-1]
    elif step == "items":
        if st.pop("_qty_for_last", False) and t.isdigit() and st.get("_items"):
            st["_items"][-1]["quantity"] = max(1, min(int(t), 999))
        else:
            it = parse_item(t)
            if not it:
                send(cfg, chat_id, "Please type the item with its name, e.g. <code>2 MSW 1kg</code>.")
                set_state(db, chat_id, st)
                return
            st.setdefault("_items", []).append(it)
    elif step == "date":
        d = parse_date(t)
        if not d:
            send(cfg, chat_id, "Please use the format YYYY-MM-DD, e.g. 2026-12-01, or tap a button.")
            return
        if d < today_sgt():
            send(cfg, chat_id, "That date is in the past. Please send today or a later date.")
            return
        st["date"] = d.isoformat()
    elif step == "slot":
        st["slot"] = t[:50]
    elif step == "note":
        st["note"] = t[:300]
    elif step == "ref":
        st["ref"] = re.sub(r"\s+", "", t)[:60]
    elif step == "source":
        send(cfg, chat_id, "Please tap one of the shop buttons.")
        return
    elif step == "confirm":
        send(cfg, chat_id, "Use the buttons to confirm, edit or cancel.", summary_buttons(st))
        return
    ask(cfg, db, chat_id, st)


def finish_form(cfg, db, chat_id, user_id, st):
    set_state(db, chat_id, None)
    if st["form"] == "order":
        from app.main import create_whatsapp_order
        remarks = set_remark(set_remark("", "slot", st.get("slot") or ""), "note", st.get("note") or "") or ""
        res = create_whatsapp_order(customer_name=st["name"], phone=st["phone"], address=st["address"],
                                    postal_code=st["postal"], delivery_date=st["date"], items=st["items"],
                                    remarks=remarks, create_detrack_job=False, _=True, db=db)
        o = db.get(OrderSync, res.get("order_sync_id")) if isinstance(res, dict) and res.get("order_sync_id") else None
        if o and st.get("slot"):
            o.delivery_time = st["slot"]
            db.commit()
        log(db, user_id, "create_order", f"{o.detrack_do_number if o else '?'} {json.dumps(st)[:1500]}")
        lbl = {"queued": "label queued for printing", "printed": "label printed",
               "failed": "⚠️ label failed to print — tap Reprint"}.get(o.label_printed if o else "", "label sent")
        b = [[btn("📄 Open order", f"o:{o.id}")]] if o else None
        send(cfg, chat_id, f"✅ Created <code>{esc(o.detrack_do_number if o else '')}</code> · {lbl}", b)
    elif st["form"] == "label":
        from app.main import print_custom_label
        res = print_custom_label(do_number=st["ref"], source=st["source"], customer_name=st["name"], phone=st["phone"] or "",
                                 address=st["address"], postal_code=st["postal"], delivery_date=st["date"],
                                 items=st["items"], remarks="", create_detrack_job=False, _=True)
        log(db, user_id, "custom_label", json.dumps(st)[:1500])
        ok = isinstance(res, dict) and res.get("printed")
        send(cfg, chat_id, f"🏷 Label {esc(st['ref'])}: " + ("sent to the printer." if ok else
             f"⚠️ could not be printed ({esc((res or {}).get('reason', 'unknown'))})."))
    elif st["form"] == "driver":
        from app.driver_api import create_driver
        pin = f"{secrets.randbelow(10000):04d}"
        res = create_driver(db, st["dname"], pin, st.get("dphone"))
        if not res.get("success"):
            send(cfg, chat_id, f"Could not add driver: {esc(res.get('reason'))}")
            return
        log(db, user_id, "add_driver", st["dname"])
        send(cfg, chat_id, f"✅ Driver <b>{esc(st['dname'])}</b> added.\nLogin name: <code>{esc(st['dname'])}</code>\n"
             f"PIN: <code>{pin}</code>\n\nPass the PIN to the driver, then delete this message.",
             [[btn("👨‍✈️ Drivers", "dl:")]])


def form_button(cfg, db, chat_id, user_id, st, data):
    kind, _, val = data.partition(":")
    if kind == "u":
        prev = st.pop("_prev", {})
        if val == "yes":
            postal = prev.get("postal") or (re.findall(r"\b\d{6}\b", prev.get("address", "")) or [""])[-1]
            if prev.get("name"):
                st["name"] = prev["name"]
            if prev.get("address") and postal:
                st["address"], st["postal"] = prev["address"], postal
    elif kind == "i":
        if val == "done":
            if st.get("_items"):
                st["items"] = st.pop("_items")
        else:
            pops = popular_items(db)
            if val.isdigit() and int(val) < len(pops):
                st.setdefault("_items", []).append({"name": pops[int(val)], "quantity": 1})
                st["_qty_for_last"] = True
                send(cfg, chat_id, f"Added 1× {esc(pops[int(val)])}. Type a number to change its quantity, or add another item.")
    elif kind == "d":
        st["date"] = val
    elif kind == "s":
        st["slot"] = "" if val == "-" else (cfg["slots"][int(val)] if val.isdigit() and int(val) < len(cfg["slots"]) else "")
    elif kind == "sr":
        if val in dict(LABEL_SOURCES):
            st["source"] = val
    elif kind == "t":
        step = st.get("step")
        if step == "note":
            st["note"] = ""
        elif step == "ref":
            st["ref"] = "LBL-" + (datetime.utcnow() + SGT).strftime("%y%m%d%H%M%S")
        elif step in ("phone", "dphone"):
            st[step] = ""
    elif kind == "e":
        if val == "address":
            st.pop("address", None)
            st.pop("postal", None)
        elif val == "items":
            st["_items"] = []
            st.pop("items", None)
        else:
            st.pop(val, None)
    elif kind == "f":
        if val == "cancel":
            set_state(db, chat_id, None)
            send(cfg, chat_id, "Cancelled. Nothing was created.", menu())
            return
        if val == "ok" and st.get("step") == "confirm":
            finish_form(cfg, db, chat_id, user_id, st)
            return
    ask(cfg, db, chat_id, st)


# ── Order actions (cancel, edit, hold, collected, print) ─────────────────────

def get_order(db, val):
    return db.get(OrderSync, int(val)) if str(val).isdigit() else None


def marketplace_note(o):
    return (f"\n\nℹ️ This only changes Zen Zu Fu. The {source_name(o)} order itself is unchanged; "
            f"cancel or refund it in {source_name(o)} if needed.") if is_marketplace(o) else ""


def edit_prompt(cfg, chat_id, o, field):
    cur = {"name": o.customer_name, "phone": o.phone, "address": o.address, "items": items_text(o),
           "date": o.delivery_date, "slot": o.delivery_time, "note": current_note(o)}[field]
    hint = {"address": "Send the full new address, including the 6-digit postal code.",
            "items": "Send all the items, separated by commas, e.g. <code>2 MSW 1kg, 1 D24 1kg</code>.",
            "date": "Send the new date as YYYY-MM-DD, or tap a button.",
            "slot": "Type the new time slot, e.g. 7-11pm, or tap No slot.", "note": "Send the new note, or tap Clear."}.get(field, "Send the new value.")
    b = None
    if field == "date":
        t = today_sgt()
        b = [[btn("Today", f"ev:{t}"), btn("Tomorrow", f"ev:{t + timedelta(days=1)}")]]
    elif field == "slot":
        b = [[btn("No slot", "ev:")]]
    elif field == "note":
        b = [[btn("Clear note", "ev:")]]
    send(cfg, chat_id, f"Current {dict(EDIT_FIELDS)[field].lower()}: {esc(cur or '—')}\n\n{hint}", b)


def edit_value(cfg, db, chat_id, st, t):
    o = get_order(db, st["id"])
    if not o:
        set_state(db, chat_id, None)
        return
    f = st["field"]
    if f == "phone":
        d = clean_phone(t)
        if not d:
            send(cfg, chat_id, "Please send 8 digits, e.g. 91234567.")
            return
        st["new"] = d
    elif f == "address":
        pcs = re.findall(r"\b\d{6}\b", t)
        if not pcs:
            send(cfg, chat_id, "I couldn't find a 6-digit postal code. Please send the full address including it.")
            return
        st["new"], st["postal"] = " ".join(t.split())[:300], pcs[-1]
    elif f == "items":
        its = parse_items(t)
        if not its:
            send(cfg, chat_id, "Please type items like <code>2 MSW 1kg, 1 D24 1kg</code>.")
            return
        st["new"] = its
    elif f == "date":
        d = parse_date(t)
        if not d or d < today_sgt():
            send(cfg, chat_id, "Please send today or a later date as YYYY-MM-DD.")
            return
        st["new"] = d.isoformat()
    else:
        st["new"] = t[:300]
    st["step"] = "confirm"
    set_state(db, chat_id, st)
    shown = ", ".join(f"{i['quantity']}× {i['name']}" for i in st["new"]) if f == "items" else (st["new"] or "(empty)")
    warn = ""
    if o.delivery_status == "out_for_delivery":
        warn = f"\n\n⚠️ {esc(o.assigned_driver or 'The driver')} already has this order with the old label. Tell them about the change."
    send(cfg, chat_id, f"Change {dict(EDIT_FIELDS)[f].lower()} of <b>{esc(order_ref(o))}</b> to:\n<b>{esc(shown)}</b>?{warn}"
         + marketplace_note(o), [[btn("✅ Yes, change it", "ec:"), btn("❌ No", "ex:")]])


def apply_edit(cfg, db, chat_id, user_id, st):
    from app.main import update_order
    o = get_order(db, st["id"])
    set_state(db, chat_id, None)
    if not o or is_done(o) or is_cancelled(o):
        send(cfg, chat_id, "This order can no longer be edited.")
        return
    f, new = st["field"], st["new"]
    # Endpoint functions called directly need every argument: their defaults are FastAPI markers.
    kw = {k: None for k in ("customer_name", "phone", "address", "postal_code", "remarks", "delivery_date",
                            "delivery_time", "is_self_pickup", "items_json")}
    if f == "name":
        kw["customer_name"] = new
    elif f == "phone":
        kw["phone"] = new
    elif f == "address":
        kw["address"], kw["postal_code"] = new, st["postal"]
    elif f == "items":
        kw["items_json"] = json.dumps([{"name": i["name"], "quantity": i["quantity"], "sku": None} for i in new])
    elif f == "date":
        kw["delivery_date"] = new
    elif f == "slot":
        kw["delivery_time"] = new or ""
        kw["remarks"] = set_remark(o.remarks, "slot", new) or ""
    elif f == "note":
        kw["remarks"] = set_remark(o.remarks, "note", new) or ""
    res = update_order(order_sync_id=o.id, sync_to_detrack=False, _=True, db=db, **kw)
    log(db, user_id, "edit_order", f"{o.detrack_do_number} {f} -> {json.dumps(new)[:500]}")
    send(cfg, chat_id, f"✏️ {esc(res.get('message', 'Updated.'))}\n\nThe printed label still shows the old details. Reprint it?",
         [[btn("🔁 Reprint label", f"r:{o.id}"), btn("No", f"o:{o.id}")]])


def order_action(cfg, db, chat_id, user_id, kind, val):
    """Returns (text, buttons) to send, or None if already handled."""
    parts = val.split(":")
    o = get_order(db, parts[0])
    if not o:
        return "Order not found.", None
    ref = esc(order_ref(o))

    if kind == "x":  # cancel: choose reason
        if is_done(o):
            return "This order is already delivered or collected, so it can't be cancelled here.", None
        if is_cancelled(o):
            return "This order is already cancelled.", None
        b = [[btn(r, f"xr:{o.id}:{k}")] for k, r in enumerate(CANCEL_REASONS)]
        b.append([btn("Other reason (type it)", f"xt:{o.id}")])
        return f"🚫 Cancel <b>{ref}</b> for {esc(o.customer_name)}? Choose a reason:", b
    if kind == "xt":
        set_state(db, chat_id, {"form": "cancel_reason", "id": o.id})
        return "Type the reason for cancelling:", None
    if kind == "xr":
        reason = CANCEL_REASONS[int(parts[1])] if len(parts) > 1 and parts[1].isdigit() and int(parts[1]) < len(CANCEL_REASONS) else "Cancelled"
        return cancel_confirm(o, reason)
    if kind == "xc":
        st = get_state(db, chat_id) or {}
        reason = st.get("reason") if st.get("form") == "cancel_ready" and st.get("id") == o.id else None
        if reason is None:
            k = parts[1] if len(parts) > 1 else ""
            reason = CANCEL_REASONS[int(k)] if k.isdigit() and int(k) < len(CANCEL_REASONS) else "Cancelled"
        set_state(db, chat_id, None)
        if is_done(o) or is_cancelled(o):
            return "This order can no longer be cancelled.", None
        from app.sync_service import _cancel_order_internal
        result = _cancel_order_internal(db, o, f"Cancelled via admin bot: {reason}")
        log(db, user_id, "cancel_order", f"{o.detrack_do_number} {reason} -> {result}")
        msg = {"cancelled": f"🚫 <b>{ref}</b> cancelled. Any queued label was removed.",
               "held": f"⏸ <b>{ref}</b>: the driver already has it, so it was put on hold instead. The driver must bring it back.",
               "delivered": f"<b>{ref}</b> was already delivered, so it was not cancelled."}.get(result, f"Result: {esc(result)}")
        return msg + marketplace_note(o), [[btn("📄 Open order", f"o:{o.id}")]]

    if kind == "ed":
        if is_done(o) or is_cancelled(o):
            return "Delivered, collected or cancelled orders can't be edited.", None
        b = [[btn(lbl, f"ef:{o.id}:{k}") for k, lbl in EDIT_FIELDS[i:i + 3]] for i in range(0, len(EDIT_FIELDS), 3)]
        return f"✏️ Edit <b>{ref}</b>. What do you want to change?", b
    if kind == "ef":
        field = parts[1] if len(parts) > 1 else ""
        if field not in dict(EDIT_FIELDS) or is_done(o) or is_cancelled(o):
            return "This order can no longer be edited.", None
        set_state(db, chat_id, {"form": "edit", "id": o.id, "field": field, "step": "value"})
        edit_prompt(cfg, chat_id, o, field)
        return None

    if kind == "h":
        if is_done(o) or is_cancelled(o):
            return "This order can't be put on hold.", None
        b = [[btn(r, f"hc:{o.id}:{k}")] for k, r in enumerate(HOLD_REASONS)]
        return f"⏸ Put <b>{ref}</b> on hold? Choose a reason (it can be released later):", b
    if kind == "hc":
        k = parts[1] if len(parts) > 1 else ""
        reason = HOLD_REASONS[int(k)] if k.isdigit() and int(k) < len(HOLD_REASONS) else "On hold"
        from app.driver_api import hold_order
        hold_order(db, o, reason, "Admin")
        log(db, user_id, "hold", f"{o.detrack_do_number} {reason}")
        db.refresh(o)
        return f"⏸ <b>{ref}</b> is on hold: {esc(reason)}.", [[btn("▶️ Release", f"rl:{o.id}"), btn("📄 Open order", f"o:{o.id}")]]
    if kind == "rl":
        from app.driver_api import release_order
        res = release_order(db, o)
        log(db, user_id, "release", o.detrack_do_number)
        return f"▶️ <b>{ref}</b> released: {esc(STATUS.get(res.get('status'), res.get('status')))}.", [[btn("📄 Open order", f"o:{o.id}")]]

    if kind == "mc":
        if o.collected_at:
            return "Already marked as collected.", None
        return (f"✅ Mark <b>{ref}</b> ({esc(o.customer_name)}) as collected by the customer?",
                [[btn("✅ Yes, collected", f"mcy:{o.id}"), btn("❌ No", f"o:{o.id}")]])
    if kind == "mcy":
        from app.main import mark_order_collected
        res = mark_order_collected(order_sync_id=o.id, _=True, db=db)
        log(db, user_id, "collected", o.detrack_do_number)
        return (f"✅ <b>{ref}</b> marked as collected." if res.get("collected") else esc(res.get("message", "Not changed."))), \
            [[btn("📄 Open order", f"o:{o.id}")]]

    if kind == "lk":
        set_state(db, chat_id, {"form": "link_with", "id": o.id})
        return (f"🔗 Link <b>{ref}</b> ({esc(o.customer_name)}) with which order?\n"
                "Send the other order's number (TikTok / Shopify / Shopee order ID, DO number or #id). /cancel to stop.", None)
    if kind == "lu":
        from app.order_links import unlink as _unlink
        if o.delivery_status == "out_for_delivery":
            return "This order is already with a driver, so it can't be unlinked now.", [[btn("📄 Open order", f"o:{o.id}")]]
        _unlink(db, o.id, "admin bot")
        log(db, user_id, "unlink", order_ref(o))
        return f"✂️ <b>{ref}</b> is now a separate delivery.", [[btn("📄 Open order", f"o:{o.id}")]]

    if kind == "ts":
        from app.tiktok_ship import why_not as _tt_why_not, tiktok_id as _tt_id
        r = _tt_why_not(o)
        if r:
            return esc(r), [[btn("📄 Open order", f"o:{o.id}")]]
        return (f"📦 Mark <b>{ref}</b> ({esc(o.customer_name)}) as shipped on TikTok now?\n"
                f"Tracking number: <code>{esc(_tt_id(o))}</code>. The customer sees it as shipped. This can't be undone.",
                [[btn("📦 Yes, ship out", f"tsy:{o.id}"), btn("❌ No", f"o:{o.id}")]])
    if kind == "tsy":
        from app.tiktok_ship import ship_out
        res = ship_out(db, o, "admin bot")
        log(db, user_id, "tiktok_ship", f"{o.detrack_do_number} {res['result']} {res['message']}")
        icon = "✅" if res["result"] == "shipped" else ("ℹ️" if res["ok"] else "⚠️")
        return f"{icon} <b>{ref}</b>: {esc(res['message'])}", [[btn("📄 Open order", f"o:{o.id}")]]

    if kind == "cp":
        from app.main import cancel_print_retry
        res = cancel_print_retry(order_sync_id=o.id, _=True, db=db)
        log(db, user_id, "cancel_print", o.detrack_do_number)
        n = res.get("queued_labels_cancelled", 0)
        return f"⛔ Printing cancelled for <b>{ref}</b> ({n} waiting label(s) removed). Tap Reprint any time to print it again.", \
            [[btn("🔁 Reprint", f"r:{o.id}")]]
    if kind == "r":
        from app.main import reprint_order_label
        reprint_order_label(order_sync_id=o.id, _=True, db=db)
        log(db, user_id, "reprint", o.detrack_do_number)
        return f"🔁 Label for <b>{ref}</b> sent to the printer.", None
    if kind == "ws":
        from app.whatsapp_queue import mark_whatsapp_sent
        mark_whatsapp_sent(order_sync_id=o.id, undo=False, _=True, db=db)
        return wa_queue_view(db)
    return None


def cancel_confirm(o, reason):
    k = CANCEL_REASONS.index(reason) if reason in CANCEL_REASONS else ""
    warn = ""
    if o.delivery_status == "out_for_delivery":
        warn = f"\n⚠️ {esc(o.assigned_driver or 'A driver')} already has it. It will be put on hold, and the driver must bring it back."
    return (f"Cancel <b>{esc(order_ref(o))}</b> for {esc(o.customer_name)}?\nReason: {esc(reason)}{warn}",
            [[btn("✅ Yes, cancel order", f"xc:{o.id}:{k}"), btn("❌ No", f"o:{o.id}")]])


def driver_action(cfg, db, chat_id, user_id, kind, val):
    d = db.get(Driver, int(val)) if val.isdigit() else None
    if not d:
        return "Driver not found.", None
    if kind == "dv":
        return driver_view(db, d.id)
    if kind == "dm":
        from app.models import DriverLocation
        loc = (db.query(DriverLocation).filter(DriverLocation.driver_id == d.id)
               .order_by(DriverLocation.tracked_at.desc()).first())
        if not loc:
            return f"No GPS from {esc(d.name)} yet.", None
        tg(cfg, "sendLocation", chat_id=chat_id, latitude=float(loc.lat), longitude=float(loc.lng))
        return f"📍 {esc(d.name)} · last GPS {ago(loc.tracked_at)} ({sgt(loc.tracked_at)})", None
    if kind == "dp":
        return f"🔑 Give <b>{esc(d.name)}</b> a new PIN? The old PIN stops working.", \
            [[btn("✅ Yes, new PIN", f"dpy:{d.id}"), btn("❌ No", f"dv:{d.id}")]]
    if kind == "dpy":
        from app.main import reset_driver_pin
        pin = f"{secrets.randbelow(10000):04d}"
        reset_driver_pin(driver_id=d.id, pin=pin, _=True, db=db)
        log(db, user_id, "reset_pin", d.name)
        return (f"🔑 New PIN for <b>{esc(d.name)}</b>: <code>{pin}</code>\n\nPass it to the driver, then delete this message.",
                [[btn("👨‍✈️ Drivers", "dl:")]])
    if kind == "dd":
        return f"⛔ Deactivate <b>{esc(d.name)}</b>? They will be logged out and can't log in. Their delivery history is kept.", \
            [[btn("✅ Yes, deactivate", f"ddy:{d.id}"), btn("❌ No", f"dv:{d.id}")]]
    if kind == "ddy":
        from app.main import deactivate_driver
        deactivate_driver(driver_id=d.id, _=True, db=db)
        try:
            from app.models import DriverSession
            db.query(DriverSession).filter(DriverSession.driver_id == d.id).delete()
            db.commit()
        except Exception:
            db.rollback()
        log(db, user_id, "deactivate_driver", d.name)
        return driver_view(db, d.id)
    if kind == "da":
        d.is_active = "true"
        db.commit()
        log(db, user_id, "reactivate_driver", d.name)
        return driver_view(db, d.id)
    return None


def printer_action(cfg, db, chat_id, user_id, kind, val):
    from app import print_guard as pg
    if kind == "pc":
        return computer_card(db, val)
    if kind == "pp":
        return ("⏸ Pause printing? No computer will print labels. New labels wait until you choose a computer again.",
                [[btn("✅ Yes, pause", "ppy:"), btn("❌ No", "pr:")]])
    if kind == "ppy":
        pg.pause(db)
        log(db, user_id, "pause_printing", "")
        return "⏸ Printing paused. Labels will wait. Choose a computer in 🖨 Check the printer to start again.", \
            [[btn("🖨 Check the printer", "pr:")]]
    g = pg.list_computers(db)
    c = next((x for x in g["computers"] if x["key"] == val), None)
    if not c:
        return "That computer is no longer on the list.", [[btn("🖨 Check the printer", "pr:")]]
    if kind == "pa":
        cur = next((x["display"] for x in g["computers"] if x["active"]), None)
        warn = "" if c["online"] else "\n⚠️ It is offline right now. Labels will wait until it comes online."
        return (f"Make <b>{esc(c['display'])}</b> the label printer?\n"
                + (f"<b>{esc(cur)}</b> will stop receiving labels. " if cur else "")
                + f"Labels already waiting go to the new one.{warn}",
                [[btn("✅ Yes, switch", f"pay:{val}"), btn("❌ No", f"pc:{val}")]])
    if kind == "pay":
        name = pg.activate(db, val)
        log(db, user_id, "activate_printer", f"{name} {val}")
        return f"🖨 <b>{esc(name)}</b> is now the label printer.", [[btn("🖨 Check the printer", "pr:")]]
    if kind == "pn":
        set_state(db, chat_id, {"form": "pc_rename", "key": val})
        return f"Type a new name for <b>{esc(c['display'])}</b>, e.g. <code>Shop Mac</code>:", None
    if kind == "prm":
        return (f"Remove <b>{esc(c['display'])}</b> from the list? It can't print. If its print client runs again, it reappears.",
                [[btn("✅ Yes, remove", f"prmy:{val}"), btn("❌ No", f"pc:{val}")]])
    if kind == "prmy":
        ok = pg.remove(db, val)
        log(db, user_id, "remove_printer", c["display"])
        return ("🗑 Removed." if ok else "Choose another computer first."), [[btn("🖨 Check the printer", "pr:")]]
    return None


# ── Dispatcher ───────────────────────────────────────────────────────────────

def handle_text(cfg, db, chat_id, user_id, text):
    t = (text or "").strip()
    if t in ("/start", "/menu", "/help"):
        set_state(db, chat_id, None)
        send(cfg, chat_id, HELP, menu())
        return
    if t == "/cancel":
        set_state(db, chat_id, None)
        send(cfg, chat_id, "Stopped. Nothing was changed.", menu())
        return
    st = get_state(db, chat_id)
    if st:
        form = st.get("form")
        if form in FORM_STEPS:
            form_text(cfg, db, chat_id, st, t)
            return
        if form == "edit" and st.get("step") == "value":
            edit_value(cfg, db, chat_id, st, t)
            return
        if form == "link_with":
            from app.order_links import link as _link, _find as _link_find
            set_state(db, chat_id, None)
            a = get_order(db, str(st["id"]))
            other = _link_find(db, t)
            if not other:
                send(cfg, chat_id, f"Couldn't find order <code>{esc(t[:40])}</code>. Nothing was changed.",
                     [[btn("📄 Open order", f"o:{st['id']}")]])
                return
            try:
                ms, warn = _link(db, st["id"], other.id, "admin bot")
            except ValueError as e:
                send(cfg, chat_id, f"⚠️ {esc(str(e))}", [[btn("📄 Open order", f"o:{st['id']}")]])
                return
            log(db, user_id, "link", f"{st['id']} + {other.id}")
            send(cfg, chat_id, f"🔗 Linked {len(ms)} orders into one delivery:\n" + "\n".join(f"• {esc(order_ref(m))} · {esc(m.customer_name)}" for m in ms)
                 + ("\n⚠️ " + esc(warn) if warn else "") + "\nThe driver scans any one label to take them all.",
                 [[btn("📄 Open order", f"o:{st['id']}")]])
            return
        if form == "pc_rename":
            from app.print_guard import rename
            set_state(db, chat_id, None)
            n = rename(db, st["key"], t)
            log(db, user_id, "rename_printer", f"{st['key']} -> {t[:60]}")
            send(cfg, chat_id, f"✏️ Renamed to <b>{esc(n)}</b>." if n else "That computer is no longer on the list.",
                 [[btn("🖨 Check the printer", "pr:")]])
            return
        if form == "cancel_reason":
            o = get_order(db, st["id"])
            set_state(db, chat_id, {"form": "cancel_ready", "id": st["id"], "reason": t[:200]})
            if o:
                msg, b = cancel_confirm(o, t[:200])
                send(cfg, chat_id, msg, b)
            return
        if form in ("edit", "cancel_ready"):
            send(cfg, chat_id, "Please use the buttons above, or /cancel.")
            return
    if t == "/new":
        start_form(cfg, db, chat_id, "order")
        return
    log(db, user_id, "lookup", t[:100])
    d = digits(t)
    compact = t.replace("-", "").replace(" ", "")
    if re.fullmatch(r"(\+?65)?[689]\d{7}", compact):
        msg, b = customer_view(db, d[-8:])
    elif len(t) >= 3 and find_order(db, t) is not None:
        msg, b = order_card(db, find_order(db, t))
    elif re.search(r"[A-Za-z]", t) and len(t) >= 2 and not re.fullmatch(r"ZF-.*", t, re.I):
        msg, b = name_search(db, t)
    else:
        msg, b = "I couldn't find that. " + HELP, menu()
    send(cfg, chat_id, msg, b)


ORDER_ACTIONS = {"x", "xt", "xr", "xc", "ed", "ef", "h", "hc", "rl", "mc", "mcy", "cp", "r", "ws", "ts", "tsy", "lk", "lu"}
DRIVER_ACTIONS = {"dv", "dm", "dp", "dpy", "dd", "ddy", "da"}


def handle_callback(cfg, db, chat_id, user_id, data):
    kind, _, val = data.partition(":")
    st = get_state(db, chat_id)
    if kind in ("u", "i", "d", "s", "t", "e", "f", "sr"):
        if not st or st.get("form") not in FORM_STEPS:
            send(cfg, chat_id, "That form has expired. Start again from the menu.", menu())
            return
        form_button(cfg, db, chat_id, user_id, st, data)
        return
    if kind in ("ev", "ec", "ex"):
        if not st or st.get("form") != "edit":
            send(cfg, chat_id, "That edit has expired. Open the order and tap Edit again.")
            return
        if kind == "ev":
            edit_value(cfg, db, chat_id, st, val)
        elif kind == "ec" and st.get("step") == "confirm":
            apply_edit(cfg, db, chat_id, user_id, st)
        elif kind == "ex":
            set_state(db, chat_id, None)
            send(cfg, chat_id, "Not changed.", [[btn("📄 Open order", f"o:{st['id']}")]])
        return
    res = None
    if kind == "m":
        res = (HELP, menu())
    elif kind == "n":
        start_form(cfg, db, chat_id, "order", val)
    elif kind == "lb":
        start_form(cfg, db, chat_id, "label")
    elif kind == "dn":
        start_form(cfg, db, chat_id, "driver")
    elif kind == "l":
        res = list_view(db, val)
    elif kind == "c":
        res = customer_view(db, val)
    elif kind == "o":
        o = get_order(db, val)
        res = order_card(db, o) if o else ("Order not found.", None)
    elif kind == "p":
        o = get_order(db, val)
        job = latest_job(db, o) if o else None
        from app.driver_api import POD_DIR
        name = (job.pod_photo_url or "")[4:] if job and (job.pod_photo_url or "").startswith("pod/") else ""
        path = os.path.join(POD_DIR, name) if re.fullmatch(r"[A-Za-z0-9_\-]+\.jpg", name) else ""
        if path and os.path.exists(path):
            send_photo(cfg, chat_id, path, f"{order_ref(o)} · delivered {sgt(job.delivered_at)}")
        else:
            res = ("The photo is no longer available (photos are kept 90 days).", None)
    elif kind == "wq":
        res = wa_queue_view(db)
    elif kind == "sm":
        res = summary_view(db, parse_date(val) if val else today_sgt())
    elif kind == "pr":
        res = printer_view(db)
    elif kind in ("pc", "pa", "pay", "pp", "ppy", "pn", "prm", "prmy"):
        res = printer_action(cfg, db, chat_id, user_id, kind, val)
    elif kind == "st":
        res = stats_view(db)
    elif kind == "tc":
        res = top_view(db, val)
    elif kind == "dl":
        res = drivers_view(db)
    elif kind in ORDER_ACTIONS:
        res = order_action(cfg, db, chat_id, user_id, kind, val)
    elif kind in DRIVER_ACTIONS:
        res = driver_action(cfg, db, chat_id, user_id, kind, val)
    if res:
        send(cfg, chat_id, res[0], res[1])


def process(update: dict):
    cfg = load_config()
    if not cfg:
        return
    _ensure_tables()
    msg = update.get("message") or {}
    cb = update.get("callback_query") or {}
    frm = msg.get("from") or cb.get("from") or {}
    user_id = str(frm.get("id", ""))
    chat = msg.get("chat") or (cb.get("message") or {}).get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id or not user_id:
        return
    if cb.get("id"):
        tg(cfg, "answerCallbackQuery", callback_query_id=cb["id"])
    if chat.get("type") != "private":
        return
    if user_id not in cfg["admins"]:
        if msg.get("text") in ("/start", "/id"):
            send(cfg, chat_id, f"This bot is private. Your Telegram ID is <code>{esc(user_id)}</code>.")
        return
    db = SessionLocal()
    try:
        if cb:
            handle_callback(cfg, db, chat_id, user_id, cb.get("data") or "")
        elif msg.get("text"):
            handle_text(cfg, db, chat_id, user_id, msg["text"])
    except Exception as e:
        logger.exception(f"[AdminBot] error: {e}")
        db.rollback()
        send(cfg, chat_id, "Something went wrong. Please try again or use the dashboard.")
    finally:
        db.close()


@router.post(WEBHOOK_PATH)
async def admin_bot_webhook(request: Request):
    import hmac
    cfg = load_config()
    if not cfg:
        return JSONResponse({"ok": False}, status_code=404)
    got = request.headers.get("x-telegram-bot-api-secret-token") or ""
    if not hmac.compare_digest(got.encode(), str(cfg.get("secret", "")).encode()):
        return JSONResponse({"ok": False}, status_code=401)
    update = await request.json()
    from starlette.concurrency import run_in_threadpool
    await run_in_threadpool(process, update)
    return {"ok": True}
