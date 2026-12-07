"""WhatsApp bot payments with Stripe Checkout (PayNow + card).
Confirm & pay -> Stripe Checkout link (30 min) sent as a button -> Stripe webhook -> WhatsApp order created through the
same function as the dashboard (label prints, linking, driver) -> customer + Telegram confirmation.
Reminder after 20 min; expired link -> 'Pay again' button. Stock sync (if ON) lowers Shopify stock for paid bot orders.
Settings (.env.payments): STRIPE_KEY (restricted key, Checkout Sessions: Write), STRIPE_WEBHOOK_SECRET (whsec_...)
"""
import hashlib
import hmac
import inspect
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text

from app import whatsapp_cloud as wa
from app import wa_bot as bot
from app.admin_security import require_admin_key
from app.database import SessionLocal

logger = logging.getLogger(__name__)
router = APIRouter()
_FILE = Path(__file__).resolve().parent.parent / ".env.payments"
_c = {"mtime": None, "vals": {}}
LINK_MINUTES = 30
REMIND_AFTER_MIN = 20
STRIPE = "https://api.stripe.com/v1"
_started = False

P = {
    "pay": ("💳 *Order {ref}* — total *{total}*\n\nTap the button to pay by PayNow or card. The link is valid for {mins} minutes.\n"
            "(Your bank app will show the payee as Stripe — that's our payment provider.)",
            "💳 *订单 {ref}* — 总计 *{total}*\n\n请点按钮用 PayNow 或银行卡付款，链接{mins}分钟内有效。\n（银行App里收款方会显示为 Stripe，这是我们的付款服务商。）"),
    "b_pay": ("Pay {total}", "付款 {total}"),
    "remind": ("⏰ Just a reminder — order *{ref}* is waiting for payment. The link above expires in about {mins} minutes.",
               "⏰ 温馨提醒：订单 *{ref}* 还未付款，以上链接约{mins}分钟后失效。"),
    "expired": ("⌛ The payment link for order *{ref}* has expired. Tap below for a new one, or type *menu* to start over.",
                "⌛ 订单 *{ref}* 的付款链接已失效。点下方获取新链接，或输入 *菜单* 重新开始。"),
    "b_again": ("💳 Pay again", "💳 重新付款"),
    "paid": ("✅ *Payment received — thank you!*\n\nOrder *{ref}*\n{items}\n*Total paid: {total}*\n\n📅 Delivery: {date}\n📍 {addr}\n\n"
             "We'll send you the tracking link when your durians are on the way 🚚",
             "✅ *已收到付款，谢谢！*\n\n订单 *{ref}*\n{items}\n*已付：{total}*\n\n📅 送货：{date}\n📍 {addr}\n\n榴莲出发时我们会发送追踪链接 🚚"),
    "failed": ("❌ The payment for order *{ref}* didn't go through. Tap below to try again.", "❌ 订单 *{ref}* 付款未成功，请点下方重试。"),
    "link_error": ("Sorry, we couldn't create the payment link just now. Our team has been told and will contact you shortly 🙏",
                   "抱歉，暂时无法生成付款链接。我们已通知客服，会尽快联系您 🙏"),
    "not_found": ("Sorry, that order can't be paid any more. Type *menu* to start a new order.", "抱歉，该订单已无法付款。输入 *菜单* 重新下单。"),
}


def p(lang, key, **kw):
    en, zh = P[key]
    return (zh if lang == "zh" else en).format(**kw)


def cfg(name):
    try:
        mt = _FILE.stat().st_mtime
        if mt != _c["mtime"]:
            vals = {}
            for line in _FILE.read_text(encoding="utf-8").splitlines():
                m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$", line)
                if m and not line.lstrip().startswith("#"):
                    vals[m.group(1)] = m.group(2).strip().strip('"').strip("'")
            _c.update(mtime=mt, vals=vals)
        return _c["vals"].get(name, "")
    except OSError:
        return ""


def _ensure(db):
    bot._ensure(db)
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_pay (ref VARCHAR(16) PRIMARY KEY, session_id VARCHAR(120), url TEXT, attempt INTEGER, "
                    "expires_at TIMESTAMP, reminded_at TIMESTAMP, method VARCHAR(20), updated_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_pay_events (event_id VARCHAR(80) PRIMARY KEY, created_at TIMESTAMP)"))
    db.commit()


def _order(db, ref):
    r = db.execute(text("SELECT ref, wa_id, status, lang, items_json, subtotal, fee, total, delivery_date, name, phone, address, postal, "
                        "unit, notes, order_sync_id FROM wa_orders WHERE ref = :r"), {"r": ref}).first()
    if not r:
        return None
    o = dict(zip(("ref", "wa_id", "status", "lang", "items_json", "subtotal", "fee", "total", "delivery_date", "name", "phone", "address",
                  "postal", "unit", "notes", "order_sync_id"), r))
    o["items"] = json.loads(o["items_json"] or "[]")
    for k in ("subtotal", "fee", "total"):
        o[k] = float(o[k] or 0)
    return o


# ── Stripe ───────────────────────────────────────────────────────────────────
def _flat(prefix, v, out):
    if isinstance(v, dict):
        for k, x in v.items():
            _flat(f"{prefix}[{k}]" if prefix else k, x, out)
    elif isinstance(v, list):
        for i, x in enumerate(v):
            _flat(f"{prefix}[{i}]", x, out)
    elif v is not None:
        out.append((prefix, str(v).lower() if isinstance(v, bool) else str(v)))
    return out


def stripe_post(path, data, idem=None):
    key = cfg("STRIPE_KEY")
    if not key:
        raise RuntimeError("STRIPE_KEY is not set in .env.payments")
    h = {"Authorization": f"Bearer {key}"}
    if idem:
        h["Idempotency-Key"] = idem
    r = requests.post(f"{STRIPE}/{path}", data=_flat("", data, []), headers=h, timeout=30)
    j = r.json()
    if r.status_code >= 400:
        raise RuntimeError(f"Stripe {r.status_code}: {(j.get('error') or {}).get('message')}")
    return j


def create_session(o, attempt):
    lang = o["lang"] or "en"
    items = [{"price_data": {"currency": "sgd", "unit_amount": int(round(i["price"] * 100)),
                             "product_data": {"name": (i["name"] or "Item")[:250]}}, "quantity": int(i["quantity"])} for i in o["items"]]
    if o["fee"] > 0:
        items.append({"price_data": {"currency": "sgd", "unit_amount": int(round(o["fee"] * 100)), "product_data": {"name": "Delivery fee"}},
                      "quantity": 1})
    data = {"mode": "payment", "allowed_payment_method_types": ["paynow", "card"], "line_items": items, "client_reference_id": o["ref"],
            "metadata": {"ref": o["ref"], "wa_id": o["wa_id"]}, "payment_intent_data": {"description": f"Zen Zu Fu WhatsApp order {o['ref']}",
            "metadata": {"ref": o["ref"]}}, "locale": "zh" if lang == "zh" else "en",
            "success_url": "https://wa.me/" + re.sub(r"\D", "", wa.cfg("WA_DISPLAY_NUMBER", "6580101910")),
            "expires_at": int(time.time()) + LINK_MINUTES * 60 + 30}
    s = stripe_post("checkout/sessions", data, idem=f"zzf-{o['ref']}-{attempt}")
    total_cents = int(round(o["total"] * 100))
    if s.get("amount_total") is not None and int(s["amount_total"]) != total_cents:
        raise RuntimeError(f"Stripe total {s['amount_total']} != order total {total_cents}")
    return s


def send_link(db, ref, again=False):
    _ensure(db)
    o = _order(db, ref)
    if not o or o["status"] not in ("awaiting_payment", "expired", "failed"):
        return False
    lang = o["lang"] or "en"
    row = db.execute(text("SELECT attempt FROM wa_pay WHERE ref = :r"), {"r": ref}).first()
    attempt = (row[0] or 0) + 1 if row else 1
    try:
        s = create_session(o, attempt)
    except Exception as e:
        logger.error(f"[WA pay] Stripe link for {ref} failed: {e}")
        wa.send_text(o["wa_id"], p(lang, "link_error"))
        wa._alert(f"⚠️ <b>Stripe link failed</b> for WhatsApp order {ref} (+{o['wa_id']}): {wa._esc(str(e))[:300]}")
        return False
    now = datetime.utcnow()
    vals = {"r": ref, "s": s["id"], "u": s["url"], "a": attempt, "e": now + timedelta(minutes=LINK_MINUTES), "t": now}
    if row:
        db.execute(text("UPDATE wa_pay SET session_id = :s, url = :u, attempt = :a, expires_at = :e, reminded_at = NULL, updated_at = :t "
                        "WHERE ref = :r"), vals)
    else:
        db.execute(text("INSERT INTO wa_pay (ref, session_id, url, attempt, expires_at, updated_at) VALUES (:r, :s, :u, :a, :e, :t)"), vals)
    db.execute(text("UPDATE wa_orders SET status = 'awaiting_payment', pay_ref = :s, pay_url = :u, updated_at = :t WHERE ref = :r"), vals)
    db.commit()
    total = bot.money(o["total"])
    send_cta(o["wa_id"], p(lang, "pay", ref=ref, total=total, mins=LINK_MINUTES), p(lang, "b_pay", total=total), s["url"])
    return True


def send_cta(to, body, label, url):
    """WhatsApp 'open link' button; falls back to plain text with the link."""
    try:
        return wa._send(to, {"type": "interactive", "interactive": {"type": "cta_url", "body": {"text": body[:1024]},
                        "action": {"name": "cta_url", "parameters": {"display_text": label[:20], "url": url}}}}, f"{body} [{label}]")
    except Exception as e:
        logger.warning(f"[WA pay] link button failed ({e}), sending text")
        return wa.send_text(to, f"{body}\n\n{url}", preview_url=False)


# ── paid -> real order ───────────────────────────────────────────────────────
def _create_order(db, o, method):
    import app.main as main
    fn = getattr(main, "create_whatsapp_order")
    addr = bot.full_address({"address": o["address"], "unit": o["unit"]})
    notes = f"WhatsApp bot order {o['ref']} · paid by {method or 'Stripe'}" + (f" · Note: {o['notes']}" if o.get("notes") else "")
    kwargs = {"customer_name": o["name"] or "WhatsApp customer", "phone": o["phone"] or f"+{o['wa_id']}", "address": addr,
              "postal_code": o["postal"] or "", "delivery_date": o["delivery_date"] or "",
              "items": [{"name": i["name"], "quantity": int(i["quantity"]), "sku": None} for i in o["items"]],
              "remarks": notes, "create_detrack_job": False, "_": True, "db": db}
    accepted = set(inspect.signature(fn).parameters)
    res = fn(**{k: v for k, v in kwargs.items() if k in accepted})
    return (res or {}).get("order_sync_id")


def _deduct_stock(db, o, order_sync_id):
    try:
        import app.stock_sync as ss
        from app.models import OrderSync
        if not ss._state(db)["enabled"] or not order_sync_id:
            return
        cat = {v["variant"].rsplit("/", 1)[-1]: v for v in ss.shopify_catalog(force=True)}
        loc = ss._location(db)
        osync = db.get(OrderSync, order_sync_id)
        for i in o["items"]:
            v = cat.get(str(i.get("variant_id")))
            if v and v["item"]:
                ss._move(db, osync, v["item"], "order", -int(i["quantity"]), f"Stock: Shopify {v['label']} -{i['quantity']} (WhatsApp order)", loc)
    except Exception as e:
        logger.error(f"[WA pay] stock deduction for {o['ref']} failed: {e}")
        wa._alert(f"⚠️ Stock not lowered for WhatsApp order {o['ref']}: {wa._esc(str(e))[:200]} — please adjust Shopify by hand.")


def mark_paid(db, ref, method=None, session_id=None):
    _ensure(db)
    now = datetime.utcnow()
    res = db.execute(text("UPDATE wa_orders SET status = 'paid', paid_at = :t, updated_at = :t WHERE ref = :r "
                          "AND status IN ('awaiting_payment', 'expired', 'failed')"), {"t": now, "r": ref})
    db.commit()
    if res.rowcount != 1:
        return False  # already handled (Stripe can send the same event twice)
    if method:
        db.execute(text("UPDATE wa_pay SET method = :m WHERE ref = :r"), {"m": method, "r": ref})
        db.commit()
    o = _order(db, ref)
    lang = o["lang"] or "en"
    try:
        oid = _create_order(db, o, method)
        db.execute(text("UPDATE wa_orders SET order_sync_id = :i WHERE ref = :r"), {"i": oid, "r": ref})
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[WA pay] creating order for {ref} failed: {e}")
        wa._alert(f"🚨 <b>PAID WhatsApp order {ref} could not be created</b> — please enter it by hand.\n{wa._esc(o['name'])} +{o['wa_id']}\n"
                  + "\n".join(f"{wa._esc(i['name'])} × {i['quantity']}" for i in o["items"]) + f"\nTotal {bot.money(o['total'])} · {o['delivery_date']}\n"
                  + f"{wa._esc(bot.full_address(o))}\nError: {wa._esc(str(e))[:200]}")
        oid = None
    if oid:
        _deduct_stock(db, o, oid)
    d = date.fromisoformat(o["delivery_date"])
    items = "\n".join(f"• {i['name']} × {i['quantity']}" for i in o["items"])
    try:
        wa.send_text(o["wa_id"], p(lang, "paid", ref=ref, items=items, total=bot.money(o["total"]), date=bot.date_label(d, lang),
                                   addr=bot.full_address(o)))
    except Exception as e:
        logger.error(f"[WA pay] confirmation to {o['wa_id']} failed: {e}")
    late = ""
    n = bot.now_sgt()
    if d < n.date() or (d == n.date() and n.hour >= bot.get_settings(db)["cutoff_hour"]):
        late = "\n⚠️ <b>Paid after the same-day cut-off — please check the delivery date.</b>"
    wa._alert(f"✅ <b>WhatsApp order {ref} PAID</b> ({wa._esc(method or 'Stripe')}) {bot.money(o['total'])}\n{wa._esc(o['name'])} · +{o['wa_id']}\n"
              + "\n".join(f"{wa._esc(i['name'])} × {i['quantity']}" for i in o["items"]) + f"\n📅 {o['delivery_date']} · {wa._esc(bot.full_address(o))}"
              + (f"\nDashboard order #{oid}" if oid else "") + late)
    s = bot.load(db, o["wa_id"])
    if s["state"] == "awaiting_payment":
        s["state"] = "menu"
        bot.save(db, o["wa_id"], s)
    return True


def _set_status(db, ref, status):
    res = db.execute(text("UPDATE wa_orders SET status = :s, updated_at = :t WHERE ref = :r AND status = 'awaiting_payment'"),
                     {"s": status, "t": datetime.utcnow(), "r": ref})
    db.commit()
    return res.rowcount == 1


def mark_expired(db, ref, session_id):
    row = db.execute(text("SELECT session_id FROM wa_pay WHERE ref = :r"), {"r": ref}).first()
    if row and session_id and row[0] != session_id:
        return False  # an older link expired; a newer one is active
    if not _set_status(db, ref, "expired"):
        return False
    o = _order(db, ref)
    lang = o["lang"] or "en"
    try:
        wa.send_buttons(o["wa_id"], p(lang, "expired", ref=ref), [(f"pay_again:{ref}", p(lang, "b_again"))])
    except Exception as e:
        logger.warning(f"[WA pay] expiry message failed: {e}")
    return True


def mark_failed(db, ref):
    if not _set_status(db, ref, "failed"):
        return False
    o = _order(db, ref)
    lang = o["lang"] or "en"
    wa.send_buttons(o["wa_id"], p(lang, "failed", ref=ref), [(f"pay_again:{ref}", p(lang, "b_again"))])
    return True


# ── webhook ──────────────────────────────────────────────────────────────────
def verify_sig(raw, header, secret, tolerance=300):
    parts = dict(x.split("=", 1) for x in (header or "").split(",") if "=" in x)
    sigs = [v for k, v in (x.split("=", 1) for x in (header or "").split(",") if "=" in x) if k == "v1"]
    try:
        ts = int(parts.get("t", "0"))
    except ValueError:
        return False
    if not secret or not sigs or abs(time.time() - ts) > tolerance:
        return False
    good = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(good, s) for s in sigs)


def _method_of(sess):
    try:
        pi = sess.get("payment_intent")
        if isinstance(pi, dict):
            return (pi.get("payment_method_types") or [None])[0]
    except Exception:
        pass
    return (sess.get("payment_method_types") or [None])[0] if len(sess.get("payment_method_types") or []) == 1 else None


def handle_event(ev):
    db = SessionLocal()
    try:
        _ensure(db)
        if db.execute(text("SELECT 1 FROM wa_pay_events WHERE event_id = :i"), {"i": ev.get("id")}).first():
            return
        typ, sess = ev.get("type"), (ev.get("data") or {}).get("object") or {}
        ref = (sess.get("metadata") or {}).get("ref") or sess.get("client_reference_id")
        if ref and _order(db, ref):
            if typ in ("checkout.session.completed", "checkout.session.async_payment_succeeded") and sess.get("payment_status") == "paid":
                mark_paid(db, ref, _method_of(sess) or "PayNow/card", sess.get("id"))
            elif typ == "checkout.session.async_payment_failed":
                mark_failed(db, ref)
            elif typ == "checkout.session.expired":
                mark_expired(db, ref, sess.get("id"))
        db.execute(text("INSERT INTO wa_pay_events (event_id, created_at) VALUES (:i, :t)"), {"i": ev.get("id"), "t": datetime.utcnow()})
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[WA pay] event {ev.get('id')} failed: {e}")
        raise
    finally:
        db.close()


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    raw = await request.body()
    if not verify_sig(raw, request.headers.get("stripe-signature"), cfg("STRIPE_WEBHOOK_SECRET")):
        logger.warning("[WA pay] Stripe webhook with bad signature rejected")
        raise HTTPException(400, "bad signature")
    ev = json.loads(raw.decode("utf-8"))
    try:
        handle_event(ev)
    except Exception:
        raise HTTPException(500, "processing failed")  # Stripe retries
    return {"received": True}


# ── reminders ────────────────────────────────────────────────────────────────
def remind_once(db):
    _ensure(db)
    now = datetime.utcnow()
    rows = db.execute(text("SELECT o.ref, o.wa_id, o.lang, p.expires_at FROM wa_orders o JOIN wa_pay p ON p.ref = o.ref WHERE o.status = "
                           "'awaiting_payment' AND p.reminded_at IS NULL AND p.updated_at <= :c AND p.expires_at > :n"),
                      {"c": now - timedelta(minutes=REMIND_AFTER_MIN), "n": now}).fetchall()
    for ref, w, lang, exp in rows:
        exp = exp if not isinstance(exp, str) else datetime.fromisoformat(exp)
        mins = max(1, int((exp - now).total_seconds() // 60))
        try:
            wa.send_text(w, p(lang or "en", "remind", ref=ref, mins=mins))
        except Exception as e:
            logger.warning(f"[WA pay] reminder for {ref} failed: {e}")
        db.execute(text("UPDATE wa_pay SET reminded_at = :n WHERE ref = :r"), {"n": now, "r": ref})
        db.commit()
    return len(rows)


def _loop():
    time.sleep(30)
    while True:
        db = SessionLocal()
        try:
            remind_once(db)
        except Exception as e:
            db.rollback()
            logger.error(f"[WA pay] reminder round failed: {e}")
        finally:
            db.close()
        time.sleep(120)


# ── bot hooks ────────────────────────────────────────────────────────────────
def pay_handler(db, wa_id, lang, ref):
    send_link(db, ref)


def wrap_handler(inner):
    def h(db, w, name, m):
        rid = wa.reply_id(m) or ""
        if rid.startswith("pay_again:"):
            ref = rid.split(":", 1)[1]
            o = _order(db, ref)
            if not o or o["wa_id"] != w or o["status"] not in ("expired", "failed", "awaiting_payment"):
                wa.send_text(w, p(wa.get_lang(db, w) or "en", "not_found"))
            else:
                send_link(db, ref, again=True)
            return True
        return inner(db, w, name, m)
    return h


@router.get("/admin/wa-pay/status")
def api_status(_=Depends(require_admin_key)):
    key = cfg("STRIPE_KEY")
    return {"stripe_key": (key[:8] + "…") if key else None, "webhook_secret_set": bool(cfg("STRIPE_WEBHOOK_SECRET")),
            "live": key.startswith(("rk_live", "sk_live")) if key else None}


def install(app):
    global _started
    app.include_router(router)
    bot.PAY_HANDLER = pay_handler
    wa.BOT_HANDLER = wrap_handler(bot.handle)
    if not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="wa-pay-remind").start()
