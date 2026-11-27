"""Ship out TikTok orders early (pre-orders): marks the order as shipped on TikTok with the
TikTok order ID as the tracking number, same as the automatic ship-out on driver pickup.
Used by the dashboard (per order and in bulk), the admin bot, and an automatic job that ships out
pre-orders (delivery date after today) every day at BATCH_HOUR SGT, plus, as a safety net, any TikTok order
still not shipped AUTO_HOURS before TikTok's own ship-by deadline (rts_sla_time).
Delivery is still marked on TikTok automatically when the driver completes the order."""
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.admin_security import require_admin_key
from app.database import SessionLocal, get_db
from app.models import OrderSync, OrderSyncLog

logger = logging.getLogger(__name__)
router = APIRouter()
SHIP_DAYS = 3          # estimate only, until TikTok's real deadline has been read
LOOKBACK_DAYS = 30
AUTO_HOURS = 2         # safety net: auto ship-out when TikTok's deadline is this close
BATCH_HOUR = 22        # 10pm SGT: ship out all pre-orders not shipped yet
AUTO_EVERY_MIN = 20
AUTO_ON = os.getenv("TIKTOK_AUTO_SHIP", "1") != "0"


def _ensure(db):
    db.execute(text("CREATE TABLE IF NOT EXISTS tiktok_ship_sla (order_sync_id INTEGER PRIMARY KEY, rts_sla TIMESTAMP, "
                    "tiktok_status VARCHAR(40), checked_at TIMESTAMP, fail_alerted BOOLEAN DEFAULT FALSE)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS tiktok_ship_state (id INTEGER PRIMARY KEY, last_run TIMESTAMP)"))
    db.commit()
    try:
        db.execute(text("ALTER TABLE tiktok_ship_state ADD COLUMN last_batch VARCHAR(10)"))
        db.commit()
    except Exception:
        db.rollback()
    if not db.execute(text("SELECT 1 FROM tiktok_ship_state WHERE id = 1")).first():
        db.execute(text("INSERT INTO tiktok_ship_state (id, last_run) VALUES (1, NULL)"))
    db.commit()


def _ts(v):
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v).replace("Z", ""))
    except Exception:
        return None


def tiktok_id(o):
    m = re.search(r"TikTok Order ID:\s*(\d+)", o.remarks or "")
    return m.group(1) if m else None


def why_not(o):
    """None if the order can be shipped out on TikTok, else the reason in plain words."""
    if not (o.source or "").startswith("tiktok"):
        return "Not a TikTok order."
    if o.sync_status == "print_only":
        return "This is an order from the other shop (label only)."
    if o.sync_status == "cancelled" or o.delivery_status == "cancelled":
        return "This order is cancelled."
    if not tiktok_id(o):
        return "No TikTok order ID on this order."
    if o.tiktok_synced in ("shipped", "delivered"):
        return "Already shipped out on TikTok."
    if o.delivery_status in ("completed", "out_for_delivery") or o.collected_at:
        return "Already shipped out on TikTok (the driver has it or it is delivered)."
    return None


def _log(db, o, note):
    try:
        db.add(OrderSyncLog(order_sync_id=o.id, log_type="tiktok", from_status=None, to_status="shipped",
                            note=note, created_at=datetime.utcnow()))
    except Exception:
        pass


def ship_out(db, o, who="Admin"):
    """Returns {'ok': bool, 'result': 'shipped'|'already'|'error', 'message': str}."""
    reason = why_not(o)
    if reason:
        already = reason.startswith("Already")
        return {"ok": already, "result": "already" if already else "error", "message": reason}
    tid = tiktok_id(o)
    from app.tiktok_shop_client import get_order_detail, ship_package
    try:
        orders = get_order_detail([tid]).get("orders", [])
    except Exception as e:
        return {"ok": False, "result": "error", "message": f"TikTok did not answer: {e}"}
    if not orders:
        return {"ok": False, "result": "error", "message": "TikTok can't find this order."}
    status = orders[0].get("status")
    packages = [p.get("id") for p in orders[0].get("packages", []) if p.get("id")]
    if status in ("IN_TRANSIT", "AWAITING_COLLECTION"):
        o.tiktok_synced = "shipped"
        db.commit()
        return {"ok": True, "result": "already", "message": "Already shipped out on TikTok."}
    if status in ("DELIVERED", "COMPLETED"):
        o.tiktok_synced = "delivered"
        db.commit()
        return {"ok": True, "result": "already", "message": "Already delivered on TikTok."}
    if status == "CANCELLED":
        return {"ok": False, "result": "error", "message": "This order is cancelled on TikTok."}
    if status == "ON_HOLD":
        return {"ok": False, "result": "error", "message": "TikTok still has this order on hold (buyer can cancel for a short time). Try again later."}
    if status == "UNPAID":
        return {"ok": False, "result": "error", "message": "The buyer hasn't paid yet."}
    if status != "AWAITING_SHIPMENT":
        return {"ok": False, "result": "error", "message": f"TikTok status is {status}, so it can't be shipped out now."}
    if not packages:
        return {"ok": False, "result": "error", "message": "TikTok hasn't created the package yet. Try again in a few minutes."}
    try:
        for pid in packages:
            ship_package(pid, tid)
            time.sleep(0.3)
    except Exception as e:
        logger.error(f"[TikTokShip] {tid} failed: {e}")
        return {"ok": False, "result": "error", "message": f"TikTok refused: {e}"}
    o.tiktok_synced = "shipped"
    _log(db, o, f"Shipped out on TikTok by {who} (tracking {tid})")
    db.commit()
    logger.info(f"[TikTokShip] Shipped out {tid} ({o.detrack_do_number}) by {who}")
    return {"ok": True, "result": "shipped", "message": "Shipped out on TikTok."}


def pending(db):
    """TikTok orders not yet shipped out on TikTok, soonest deadline first."""
    since = datetime.utcnow() - timedelta(days=LOOKBACK_DAYS)
    rows = (db.query(OrderSync)
            .filter(OrderSync.source.like("tiktok%"), OrderSync.created_at >= since,
                    OrderSync.remarks.contains("TikTok Order ID:"))
            .order_by(OrderSync.created_at.asc()).all())
    _ensure(db)
    sla = {r[0]: _ts(r[1]) for r in db.execute(text("SELECT order_sync_id, rts_sla FROM tiktok_ship_sla")).fetchall()}
    out = []
    for o in rows:
        if why_not(o):
            continue
        ship_by = sla.get(o.id)
        estimated = ship_by is None
        if estimated:
            ship_by = (o.created_at + timedelta(days=SHIP_DAYS)) if o.created_at else None
        out.append({"id": o.id, "tiktok_order_id": tiktok_id(o), "customer_name": o.customer_name,
                    "delivery_date": o.delivery_date, "delivery_time": o.delivery_time,
                    "do_number": o.detrack_do_number,
                    "created_at": o.created_at.isoformat() + "Z" if o.created_at else None,
                    "ship_by": ship_by.isoformat() + "Z" if ship_by else None,
                    "ship_by_estimated": estimated,
                    "hours_left": round((ship_by - datetime.utcnow()).total_seconds() / 3600, 1) if ship_by else None})
    out.sort(key=lambda x: x["ship_by"] or "9")
    return out


@router.get("/admin/tiktok-ship/pending")
def api_pending(_: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    return {"orders": pending(db)}


@router.post("/admin/tiktok-ship")
def api_ship(ids: list[int] = Body(..., embed=True), _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    if not ids:
        raise HTTPException(400, "No orders chosen.")
    if len(ids) > 100:
        raise HTTPException(400, "At most 100 orders at a time.")
    results = []
    for i in ids:
        o = db.get(OrderSync, int(i))
        r = ship_out(db, o, "dashboard") if o else {"ok": False, "result": "error", "message": "Order not found."}
        results.append({"id": i, **r})
    return {"shipped": sum(r["result"] == "shipped" for r in results),
            "already": sum(r["result"] == "already" for r in results),
            "failed": sum(not r["ok"] for r in results), "results": results}


def _alert(msg):
    try:
        from app.telegram_client import send_telegram_message
        send_telegram_message(msg)
    except Exception as e:
        logger.warning(f"[TikTokShip] alert failed: {e}")


def _esc(v):
    return str(v or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def auto_run(db, now=None, dry=False, batch=False):
    """Read TikTok's ship-by deadline for every unshipped TikTok order and ship out those close to it.
    Returns {'checked': n, 'shipped': [...], 'failed': [...]}."""
    from app.tiktok_shop_client import get_order_detail
    _ensure(db)
    now = now or datetime.utcnow()
    since = now - timedelta(days=LOOKBACK_DAYS)
    rows = [o for o in db.query(OrderSync).filter(OrderSync.source.like("tiktok%"), OrderSync.created_at >= since,
                                                  OrderSync.remarks.contains("TikTok Order ID:")).all() if not why_not(o)]
    by_tid = {tiktok_id(o): o for o in rows}
    tids = list(by_tid)
    info = {}
    for i in range(0, len(tids), 50):
        try:
            for t in get_order_detail(tids[i:i + 50]).get("orders", []):
                info[str(t.get("id"))] = t
        except Exception as e:
            logger.warning(f"[TikTokShip] order detail failed: {e}")
        time.sleep(0.3)
    today = (now + timedelta(hours=8)).date().isoformat()
    shipped, batched, failed = [], [], []
    for tid, o in by_tid.items():
        t = info.get(tid)
        if not t:
            continue
        rts = t.get("rts_sla_time")
        rts_dt = datetime.utcfromtimestamp(int(rts)) if rts else None
        prev = db.execute(text("SELECT fail_alerted FROM tiktok_ship_sla WHERE order_sync_id = :i"), {"i": o.id}).first()
        if prev:
            db.execute(text("UPDATE tiktok_ship_sla SET rts_sla = :r, tiktok_status = :s, checked_at = :c WHERE order_sync_id = :i"),
                       {"r": rts_dt, "s": t.get("status"), "c": now, "i": o.id})
        else:
            db.execute(text("INSERT INTO tiktok_ship_sla (order_sync_id, rts_sla, tiktok_status, checked_at, fail_alerted) "
                            "VALUES (:i, :r, :s, :c, FALSE)"), {"r": rts_dt, "s": t.get("status"), "c": now, "i": o.id})
        db.commit()
        status = t.get("status")
        if dry:
            continue
        if status in ("IN_TRANSIT", "AWAITING_COLLECTION", "DELIVERED", "COMPLETED"):
            ship_out(db, o, "auto")  # just records that TikTok already has it as shipped
            continue
        near = bool(rts_dt) and rts_dt - now <= timedelta(hours=AUTO_HOURS)
        pre = batch and (o.delivery_date or "") > today
        if status == "ON_HOLD" and pre and not near:
            continue  # still in TikTok's cancel window: tomorrow's 10pm run picks it up
        if status != "AWAITING_SHIPMENT" or not (near or pre):
            continue
        r = ship_out(db, o, "10pm pre-order run" if pre else "auto (deadline)")
        if r["result"] == "shipped":
            (batched if pre and not near else shipped).append(o)
        elif not r["ok"]:
            failed.append((o, r["message"], bool(prev and prev[0])))
    if batched:
        lines = [f"• {_esc(tiktok_id(o))} · {_esc(o.customer_name)} · delivery {_esc(o.delivery_date)}" for o in batched[:40]]
        _alert(f"📦 <b>10pm pre-order ship-out on TikTok</b> ({len(batched)})\nMarked shipped (tracking = TikTok order ID):\n"
               + "\n".join(lines) + (f"\n…and {len(batched) - 40} more" if len(batched) > 40 else ""))
    if shipped:
        lines = [f"• {_esc(tiktok_id(o))} · {_esc(o.customer_name)} · delivery {_esc(o.delivery_date)}" for o in shipped[:30]]
        _alert(f"📦 <b>Auto ship-out on TikTok</b> ({len(shipped)})\nTikTok's ship-by deadline was near, so these are now "
               f"marked shipped (tracking = TikTok order ID):\n" + "\n".join(lines))
    new_fail = [(o, m) for o, m, alerted in failed if not alerted]
    if new_fail:
        lines = [f"• {_esc(tiktok_id(o))} · {_esc(o.customer_name)}: {_esc(m)}" for o, m in new_fail[:20]]
        _alert("⚠️ <b>Could not ship out on TikTok</b> — the ship-by deadline is near. Check these in TikTok Seller Center:\n"
               + "\n".join(lines))
        for o, _m in new_fail:
            db.execute(text("UPDATE tiktok_ship_sla SET fail_alerted = TRUE WHERE order_sync_id = :i"), {"i": o.id})
        db.commit()
    logger.info(f"[TikTokShip] auto: checked {len(info)}, shipped {len(shipped)}, failed {len(failed)}")
    return {"checked": len(info), "shipped": [o.id for o in batched + shipped], "failed": [o.id for o, _m, _a in failed]}


def backfill_dates(db, apply=True):
    """Orders already saved with today's date whose SKU names carry a pre-order date. Returns [(order, old, new)]."""
    from app.preorder_date import preorder_date_from_items
    since = datetime.utcnow() - timedelta(days=LOOKBACK_DAYS)
    changed = []
    for o in db.query(OrderSync).filter(OrderSync.source.like("tiktok%"), OrderSync.created_at >= since).all():
        if o.sync_status == "cancelled" or o.delivery_status in ("cancelled", "completed", "out_for_delivery") or o.collected_at:
            continue
        made = (o.created_at + timedelta(hours=8)).date()
        if o.delivery_date and o.delivery_date != made.isoformat():
            continue  # already has its own date (edited or set at intake)
        new = preorder_date_from_items(o.items_json, made)
        if new and new != o.delivery_date:
            changed.append((o, o.delivery_date, new))
            if apply:
                o.delivery_date = new
                o.updated_at = datetime.utcnow()
                db.add(OrderSyncLog(order_sync_id=o.id, log_type="sync", from_status=None, to_status=None,
                                    note=f"Pre-order delivery date set to {new} (from the TikTok SKU name)", created_at=datetime.utcnow()))
    if apply:
        db.commit()
    return changed


@router.post("/admin/tiktok-ship/check")
def api_check(_: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    """Re-read TikTok's ship-by deadlines now (ships nothing)."""
    return auto_run(db, dry=True)


def _claim_run(db):
    """Only one worker runs the job per period."""
    _ensure(db)
    now = datetime.utcnow()
    res = db.execute(text("UPDATE tiktok_ship_state SET last_run = :n WHERE id = 1 AND (last_run IS NULL OR last_run < :cut)"),
                     {"n": now, "cut": now - timedelta(minutes=AUTO_EVERY_MIN - 2)})
    db.commit()
    return res.rowcount == 1


def _batch_due(db, now=None):
    sgt = (now or datetime.utcnow()) + timedelta(hours=8)
    if sgt.hour < BATCH_HOUR:
        return False
    row = db.execute(text("SELECT last_batch FROM tiktok_ship_state WHERE id = 1")).first()
    return not row or row[0] != sgt.date().isoformat()


def _mark_batch(db, now=None):
    sgt = (now or datetime.utcnow()) + timedelta(hours=8)
    db.execute(text("UPDATE tiktok_ship_state SET last_batch = :d WHERE id = 1"), {"d": sgt.date().isoformat()})
    db.commit()


def _loop():
    time.sleep(90)
    while True:
        db = SessionLocal()
        try:
            if _claim_run(db):
                batch = _batch_due(db)
                auto_run(db, batch=batch)
                if batch:
                    _mark_batch(db)
        except Exception as e:
            logger.error(f"[TikTokShip] auto job error: {e}")
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()
        time.sleep(AUTO_EVERY_MIN * 60)


_started = False


def install(app):
    global _started
    app.include_router(router)
    if AUTO_ON and not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="tiktok-auto-ship").start()
