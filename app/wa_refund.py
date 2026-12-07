"""Refunds for cancelled WhatsApp bot orders (paid with Stripe).
When a paid bot order is cancelled (dashboard or admin bot), every admin gets a Telegram prompt:
  💸 Full refund · ✏️ Partial (type the amount) · 🚫 No refund
The first admin to choose decides; the others are told. The refund is made in Stripe, checked until it settles
(PayNow refunds are processed in the background), then the customer is told on WhatsApp. A failed refund
(e.g. Stripe balance already paid out) is reported in Telegram.
Needs the Stripe restricted key to have Refunds: Write.
"""
import logging
import re
import threading
import time
from datetime import datetime, timedelta

import requests
from sqlalchemy import text

from app import admin_bot as ab
from app import wa_bot as bot
from app import wa_pay as pay
from app import whatsapp_cloud as wa
from app.database import SessionLocal
from app.models import OrderSync

logger = logging.getLogger(__name__)
PARTIAL_WAIT_MIN = 10
_orig_process = None
_started = False

TPL_NAME = "zzf_refund"
TPL = {"en": "Hi {{1}}, we have refunded ${{2}} for your Zen Zu Fu order {{3}}. It usually reaches your account within a few working days.",
       "zh_CN": "您好 {{1}}，您的曾祖父订单 {{3}} 已退款 ${{2}}，通常几个工作日内到账。"}
MSG = {"en": "💸 We've refunded *${amt}* for your order *{ref}*. It usually reaches your account within a few working days. Sorry for the trouble 🙏",
       "zh": "💸 您的订单 *{ref}* 已退款 *${amt}*，通常几个工作日内到账。抱歉给您带来不便 🙏"}


def _ensure(db):
    pay._ensure(db)
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_refunds (ref VARCHAR(16) PRIMARY KEY, prompted_at TIMESTAMP, decision VARCHAR(10), "
                    "amount NUMERIC(10,2), refund_id VARCHAR(80), status VARCHAR(20), decided_by VARCHAR(60), decided_at TIMESTAMP, "
                    "error TEXT, notified_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_refund_pending (chat_id VARCHAR(40) PRIMARY KEY, ref VARCHAR(16), created_at TIMESTAMP)"))
    db.commit()


def _admins():
    cfg = ab.load_config()
    return cfg, (list(dict.fromkeys(cfg["admins"])) if cfg else [])


def _money(x):
    return f"{float(x):,.2f}"


# ── detect cancelled paid orders ─────────────────────────────────────────────
def check_cancelled(db):
    _ensure(db)
    first_run = not db.execute(text("SELECT 1 FROM wa_refund_pending WHERE chat_id = '__installed__'")).first()
    rows = db.execute(text("SELECT o.ref, o.order_sync_id FROM wa_orders o WHERE o.status = 'paid' AND o.order_sync_id IS NOT NULL "
                           "AND NOT EXISTS (SELECT 1 FROM wa_refunds r WHERE r.ref = o.ref)")).fetchall()
    n = 0
    for ref, oid in rows:
        osync = db.get(OrderSync, oid)
        if not osync or not ab.is_cancelled(osync):
            continue
        if first_run:  # cancelled before this feature existed: no prompt
            db.execute(text("INSERT INTO wa_refunds (ref, prompted_at, decision, status, decided_by) VALUES (:r, :t, 'before', 'none', 'install')"),
                       {"r": ref, "t": datetime.utcnow()})
            db.commit()
            continue
        db.execute(text("INSERT INTO wa_refunds (ref, prompted_at) VALUES (:r, :t)"), {"r": ref, "t": datetime.utcnow()})
        db.commit()
        prompt(db, ref)
        n += 1
    if first_run:
        db.execute(text("INSERT INTO wa_refund_pending (chat_id, ref, created_at) VALUES ('__installed__', NULL, :t)"), {"t": datetime.utcnow()})
        db.commit()
    return n


def prompt(db, ref):
    o = pay._order(db, ref)
    cfg, admins = _admins()
    method = (db.execute(text("SELECT method FROM wa_pay WHERE ref = :r"), {"r": ref}).first() or [None])[0] or "Stripe"
    body = (f"❌ <b>Paid WhatsApp order {ref} was cancelled</b>\n{ab.esc(o['name'])} (+{o['wa_id']})\n"
            + "\n".join(f"• {ab.esc(i['name'])} × {i['quantity']}" for i in o["items"])
            + f"\nPaid <b>${_money(o['total'])}</b> by {ab.esc(method)}\n\nRefund the customer?")
    buttons = [[ab.btn(f"💸 Full refund ${_money(o['total'])}", f"wrf:{ref}:full")],
               [ab.btn("✏️ Partial (type amount)", f"wrf:{ref}:part"), ab.btn("🚫 No refund", f"wrf:{ref}:none")]]
    if not cfg:
        wa._alert(f"❌ Paid WhatsApp order {ref} cancelled — refund ${_money(o['total'])} in Stripe if needed (admin bot not set up).")
        return
    for chat in admins:
        ab.send(cfg, chat, body, buttons)


# ── decisions ────────────────────────────────────────────────────────────────
def _claim(db, ref, decision, amount, who):
    res = db.execute(text("UPDATE wa_refunds SET decision = :d, amount = :a, decided_by = :w, decided_at = :t, status = :s "
                          "WHERE ref = :r AND decision IS NULL"),
                     {"d": decision, "a": amount, "w": who, "t": datetime.utcnow(), "s": "requested" if amount else "none", "r": ref})
    db.commit()
    return res.rowcount == 1


def _tell_others(cfg, chat_id, text_):
    for other in _admins()[1]:
        if str(other) != str(chat_id):
            ab.send(cfg, other, text_)


def _stripe_get(path):
    r = requests.get(f"{pay.STRIPE}/{path}", headers={"Authorization": f"Bearer {pay.cfg('STRIPE_KEY')}"}, timeout=30)
    j = r.json()
    if r.status_code >= 400:
        raise RuntimeError(f"Stripe {r.status_code}: {(j.get('error') or {}).get('message')}")
    return j


def do_refund(db, ref, amount):
    sid = (db.execute(text("SELECT session_id FROM wa_pay WHERE ref = :r"), {"r": ref}).first() or [None])[0]
    if not sid:
        raise RuntimeError("no Stripe payment found for this order")
    pi = _stripe_get(f"checkout/sessions/{sid}").get("payment_intent")
    if isinstance(pi, dict):
        pi = pi.get("id")
    if not pi:
        raise RuntimeError("Stripe session has no payment")
    r = pay.stripe_post("refunds", {"payment_intent": pi, "amount": int(round(amount * 100)), "reason": "requested_by_customer",
                                    "metadata": {"ref": ref}}, idem=f"zzf-refund-{ref}-{int(round(amount * 100))}")
    db.execute(text("UPDATE wa_refunds SET refund_id = :i, status = :s, error = NULL WHERE ref = :r"),
               {"i": r["id"], "s": r.get("status") or "pending", "r": ref})
    db.commit()
    return r


def decide(cfg, db, chat_id, user_id, who, ref, decision, amount=None):
    _ensure(db)
    o = pay._order(db, ref)
    if not o:
        ab.send(cfg, chat_id, "Order not found.")
        return
    if decision == "full":
        amount = float(o["total"])
    if decision in ("full", "part") and not (0 < float(amount) <= float(o["total"]) + 0.001):
        ab.send(cfg, chat_id, f"The amount must be between $0.01 and ${_money(o['total'])}.")
        return
    if not _claim(db, ref, decision, amount if decision != "none" else None, who):
        r = db.execute(text("SELECT decision, amount, decided_by FROM wa_refunds WHERE ref = :r"), {"r": ref}).first()
        ab.send(cfg, chat_id, f"Already handled by {ab.esc(r[2] if r else 'someone')}: "
                              + ("no refund" if r and r[0] == "none" else f"refund ${_money(r[1] or 0)}" if r else ""))
        return
    try:
        ab.log(db, user_id, "wa_refund", f"{ref} {decision} {amount or ''}")
    except Exception:
        db.rollback()
    if decision == "none":
        db.execute(text("UPDATE wa_orders SET status = 'cancelled', updated_at = :t WHERE ref = :r"), {"t": datetime.utcnow(), "r": ref})
        db.commit()
        ab.send(cfg, chat_id, f"🚫 No refund for {ref}. The customer hasn't been messaged — reply to them via WhatsApp if needed.")
        _tell_others(cfg, chat_id, f"🚫 {ab.esc(who)} chose no refund for {ref}.")
        return
    try:
        r = do_refund(db, ref, float(amount))
    except Exception as e:
        db.execute(text("UPDATE wa_refunds SET status = 'failed', error = :e WHERE ref = :r"), {"e": str(e)[:400], "r": ref})
        db.commit()
        ab.send(cfg, chat_id, f"❌ Refund for {ref} failed: {ab.esc(str(e))[:300]}\nRefund it in the Stripe dashboard instead.")
        _tell_others(cfg, chat_id, f"❌ {ab.esc(who)} tried to refund {ref} but Stripe refused: {ab.esc(str(e))[:200]}")
        return
    st = r.get("status")
    ab.send(cfg, chat_id, f"💸 Refund of ${_money(amount)} for {ref} sent to Stripe ({st}). The customer is told once it goes through.")
    _tell_others(cfg, chat_id, f"💸 {ab.esc(who)} refunded ${_money(amount)} for {ref}.")
    if st == "succeeded":
        finish(db, ref)


def finish(db, ref):
    """Refund succeeded: update the order and tell the customer."""
    r = db.execute(text("SELECT amount, notified_at FROM wa_refunds WHERE ref = :r"), {"r": ref}).first()
    if not r or r[1]:
        return
    o = pay._order(db, ref)
    amt = float(r[0])
    full = abs(amt - float(o["total"])) < 0.005
    db.execute(text("UPDATE wa_orders SET status = :s, updated_at = :t WHERE ref = :r"),
               {"s": "refunded" if full else "part_refunded", "t": datetime.utcnow(), "r": ref})
    db.execute(text("UPDATE wa_refunds SET status = 'succeeded', notified_at = :t WHERE ref = :r"), {"t": datetime.utcnow(), "r": ref})
    db.commit()
    lang = o["lang"] or "en"
    first = (o["name"] or "there").split()[0][:30]
    try:
        if wa.within_window(db, o["wa_id"]):
            wa.send_text(o["wa_id"], MSG["zh" if lang == "zh" else "en"].format(amt=_money(amt), ref=ref))
        else:
            wa.send_template(o["wa_id"], TPL_NAME, "zh_CN" if lang == "zh" else "en", (first, _money(amt), ref))
    except Exception as e:
        logger.error(f"[Refund] telling {o['wa_id']} about {ref} failed: {e}")
        wa._alert(f"⚠️ Refund for {ref} went through, but the customer couldn't be told on WhatsApp: {wa._esc(str(e))[:200]}")


def poll_pending(db):
    rows = db.execute(text("SELECT ref, refund_id FROM wa_refunds WHERE status IN ('pending', 'requires_action', 'requested') "
                           "AND refund_id IS NOT NULL")).fetchall()
    for ref, rid in rows:
        try:
            st = _stripe_get(f"refunds/{rid}").get("status")
        except Exception as e:
            logger.warning(f"[Refund] status of {ref} unknown: {e}")
            continue
        if st == "succeeded":
            finish(db, ref)
        elif st in ("failed", "canceled"):
            db.execute(text("UPDATE wa_refunds SET status = :s WHERE ref = :r"), {"s": st, "r": ref})
            db.commit()
            wa._alert(f"❌ <b>Refund for WhatsApp order {ref} {st}</b> in Stripe — usually because the Stripe balance was already paid out. "
                      "Please refund the customer another way (e.g. PayNow) and tell them.")
        elif st and st != "pending":
            db.execute(text("UPDATE wa_refunds SET status = :s WHERE ref = :r"), {"s": st, "r": ref})
            db.commit()


# ── Telegram hook ────────────────────────────────────────────────────────────
def process(update):
    try:
        msg = update.get("message") or {}
        cb = update.get("callback_query") or {}
        data = cb.get("data") or ""
        frm = msg.get("from") or cb.get("from") or {}
        chat = msg.get("chat") or (cb.get("message") or {}).get("chat") or {}
        cfg = ab.load_config()
        if cfg and chat.get("type") == "private" and str(frm.get("id")) in cfg["admins"]:
            who = frm.get("first_name") or str(frm.get("id"))
            if data.startswith("wrf:"):
                ab.tg(cfg, "answerCallbackQuery", callback_query_id=cb["id"])
                _, ref, kind = data.split(":", 2)
                db = SessionLocal()
                try:
                    _ensure(db)
                    if kind == "part":
                        db.execute(text("DELETE FROM wa_refund_pending WHERE chat_id = :c"), {"c": str(chat["id"])})
                        db.execute(text("INSERT INTO wa_refund_pending (chat_id, ref, created_at) VALUES (:c, :r, :t)"),
                                   {"c": str(chat["id"]), "r": ref, "t": datetime.utcnow()})
                        db.commit()
                        o = pay._order(db, ref)
                        ab.send(cfg, chat["id"], f"Type the amount to refund for {ref} (max ${_money(o['total'])}), e.g. <code>10</code> "
                                                 f"or <code>25.50</code>. Type <code>cancel</code> to stop.")
                    else:
                        decide(cfg, db, chat["id"], str(frm["id"]), who, ref, kind)
                finally:
                    db.close()
                return
            if msg.get("text") and not msg.get("reply_to_message"):
                db = SessionLocal()
                try:
                    _ensure(db)
                    p = db.execute(text("SELECT ref, created_at FROM wa_refund_pending WHERE chat_id = :c"), {"c": str(chat["id"])}).first()
                    if p:
                        made = p[1] if not isinstance(p[1], str) else datetime.fromisoformat(p[1])
                        t = msg["text"].strip().lower().replace("$", "")
                        if datetime.utcnow() - made <= timedelta(minutes=PARTIAL_WAIT_MIN):
                            if t in ("cancel", "/cancel", "stop"):
                                db.execute(text("DELETE FROM wa_refund_pending WHERE chat_id = :c"), {"c": str(chat["id"])})
                                db.commit()
                                ab.send(cfg, chat["id"], f"Partial refund for {p[0]} stopped. The buttons above still work.")
                                return
                            if re.fullmatch(r"\d+(\.\d{1,2})?", t):
                                o = pay._order(db, p[0])
                                if not o or not 0 < float(t) <= float(o["total"]) + 0.001:
                                    ab.send(cfg, chat["id"], f"The amount must be between $0.01 and ${_money(o['total'] if o else 0)}. "
                                                             "Type another amount, or <code>cancel</code>.")
                                    return
                                db.execute(text("DELETE FROM wa_refund_pending WHERE chat_id = :c"), {"c": str(chat["id"])})
                                db.commit()
                                decide(cfg, db, chat["id"], str(frm["id"]), who, p[0], "part", float(t))
                                return
                            ab.send(cfg, chat["id"], "Please type just the amount, e.g. <code>10</code> or <code>25.50</code>, or <code>cancel</code>.")
                            return
                        db.execute(text("DELETE FROM wa_refund_pending WHERE chat_id = :c"), {"c": str(chat["id"])})
                        db.commit()
                finally:
                    db.close()
    except Exception as e:
        logger.exception(f"[Refund] error: {e}")
    return _orig_process(update)


# ── loop / setup ─────────────────────────────────────────────────────────────
def run_once(db):
    _ensure(db)
    n = check_cancelled(db)
    poll_pending(db)
    return n


def _loop():
    time.sleep(50)
    while True:
        db = SessionLocal()
        try:
            run_once(db)
        except Exception as e:
            db.rollback()
            logger.error(f"[Refund] round failed: {e}")
        finally:
            db.close()
        time.sleep(60)


def create_template():
    out = []
    for lang, body in TPL.items():
        r = requests.post(wa._graph(f"{wa.cfg('WA_WABA_ID')}/message_templates"), headers=wa._headers(), timeout=30,
                          json={"name": TPL_NAME, "language": lang, "category": "UTILITY",
                                "components": [{"type": "BODY", "text": body, "example": {"body_text": [["Jordan", "55.90", "WA2611290001"]]}}]})
        j = r.json()
        out.append((lang, j.get("status") or (j.get("error") or {}).get("error_user_msg") or (j.get("error") or {}).get("message")))
    return out


def install(app=None):
    global _orig_process, _started
    if _orig_process is None:
        _orig_process = ab.process
        ab.process = process
    if not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="wa-refund").start()
