"""Reprint failed labels automatically once the printer has shown it works again.
A label that gave up (all retries failed, e.g. printer away) is sent again when the active print computer
is online with its printer ready (the print client checks the printer is really connected) AND either
SETTLE_MIN minutes have passed since the failure, or since the failure a label printed, a computer was made
active, or the printer came back (not connected -> connected). At most MAX_AUTO automatic reprints per order, MIN_GAP_MIN apart."""
import logging
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import func, text

from app.database import SessionLocal
from app.models import OrderSync, OrderSyncLog, PrintQueue

logger = logging.getLogger(__name__)
EVERY_MIN = 3
MAX_AUTO = 2
MIN_GAP_MIN = 15
SETTLE_MIN = 15        # printer ready this long after a failure -> reprint even without other proof
LOOKBACK_DAYS = 7


def _ensure(db):
    db.execute(text("CREATE TABLE IF NOT EXISTS auto_reprint (order_sync_id INTEGER PRIMARY KEY, attempts INTEGER, last_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS auto_reprint_state (id INTEGER PRIMARY KEY, last_run TIMESTAMP)"))
    if not db.execute(text("SELECT 1 FROM auto_reprint_state WHERE id = 1")).first():
        db.execute(text("INSERT INTO auto_reprint_state (id, last_run) VALUES (1, NULL)"))
    db.commit()


def _ts(v):
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v).replace("Z", ""))
    except Exception:
        return None


def printer_ready(db):
    """(ready, proof_at): active computer online with printer ready, and the latest of: made active / printer came back."""
    try:
        from app.print_guard import list_computers
        s = list_computers(db)
        if s["paused"]:
            return False, None
        act = next((c for c in s["computers"] if c["active"]), None)
        if not act or not act["online"] or act.get("printer_online") is False:
            return False, None
    except Exception:
        pass
    from app.print_queue_client import get_client_state
    st = get_client_state(db)
    if not st.get("client_alive") or st.get("printer_online") is not True:
        return False, None
    proof = None
    try:
        row = db.execute(text("SELECT approved_id, approved_at FROM print_client_guard WHERE id = 1")).first()
        if row:
            proof = _ts(row[1])
            try:
                back = db.execute(text("SELECT printer_back_at FROM print_client_seen WHERE client_id = :c"), {"c": row[0]}).first()
                if back and _ts(back[0]) and (not proof or _ts(back[0]) > proof):
                    proof = _ts(back[0])
            except Exception:
                db.rollback()
    except Exception:
        db.rollback()
    return True, proof


def cleanup_superseded(db):
    """Old failed print jobs of an order that has a newer print job (or whose label has printed since) are
    no longer needed: mark them cancelled so they don't count as failed or get printed twice."""
    n = 0
    failed = db.query(PrintQueue).filter(PrintQueue.status == "failed", PrintQueue.order_sync_id.isnot(None)).all()
    for j in failed:
        newer = db.query(PrintQueue.id).filter(PrintQueue.order_sync_id == j.order_sync_id, PrintQueue.id > j.id).first()
        o = db.get(OrderSync, j.order_sync_id)
        if newer or (o and o.label_printed == "printed"):
            j.status = "cancelled"
            j.error_message = ("Superseded: a later print of this label replaced it. " + (j.error_message or ""))[:1000]
            j.updated_at = datetime.utcnow()
            n += 1
    if n:
        db.commit()
        logger.info(f"[AutoReprint] Cleared {n} old failed print job(s) replaced by later prints")
    return n


def cleanup_cancelled(db):
    """Cancelled orders whose label never printed: cancel any waiting/failed print job and set the label
    status to 'skipped' (shown as print cancelled) instead of leaving it as queued/failed."""
    since = datetime.utcnow() - timedelta(days=LOOKBACK_DAYS)
    orders = db.query(OrderSync).filter(OrderSync.created_at >= since,
                                        OrderSync.label_printed.in_(["queued", "pending", "printing", "failed"])).all()
    n = 0
    for o in orders:
        if not (o.sync_status == "cancelled" or o.delivery_status == "cancelled"):
            continue
        for j in db.query(PrintQueue).filter(PrintQueue.order_sync_id == o.id, PrintQueue.status.in_(["pending", "failed"])).all():
            j.status = "cancelled"
            j.error_message = "Order cancelled before printing"
            j.updated_at = datetime.utcnow()
        if db.query(PrintQueue.id).filter(PrintQueue.order_sync_id == o.id, PrintQueue.status == "printing").first():
            continue  # being printed right now: let it finish, it will show as printed
        o.label_printed = "skipped"
        o.updated_at = datetime.utcnow()
        db.add(OrderSyncLog(order_sync_id=o.id, log_type="print", from_status=None, to_status="skipped",
                            note="Label not printed: order was cancelled before printing", created_at=datetime.utcnow()))
        n += 1
    if n:
        db.commit()
        logger.info(f"[AutoReprint] {n} cancelled order(s): label marked as not printed")
    return n


def run(db, now=None):
    """Returns the list of order ids sent to print again."""
    _ensure(db)
    now = now or datetime.utcnow()
    try:
        cleanup_cancelled(db)
        cleanup_superseded(db)
    except Exception as e:
        logger.warning(f"[AutoReprint] cleanup failed: {e}")
        db.rollback()
    ready, activated_at = printer_ready(db)
    if not ready:
        return []
    last_ok = db.query(func.max(PrintQueue.printed_at)).filter(PrintQueue.status == "printed").scalar()
    last_ok = _ts(last_ok)
    proof = max([t for t in (last_ok, activated_at) if t], default=None)
    since = now - timedelta(days=LOOKBACK_DAYS)
    orders = db.query(OrderSync).filter(OrderSync.label_printed == "failed", OrderSync.created_at >= since).all()
    sent = []
    for o in orders:
        if o.sync_status == "cancelled" or o.delivery_status in ("cancelled", "completed") or o.collected_at:
            continue
        busy = db.query(PrintQueue).filter(PrintQueue.order_sync_id == o.id,
                                           PrintQueue.status.in_(["pending", "printing"])).first()
        if busy:
            continue
        failed_at = _ts(db.query(func.max(PrintQueue.last_retry_at)).filter(PrintQueue.order_sync_id == o.id).scalar()) \
            or o.updated_at or o.created_at
        proven = bool(proof and (not failed_at or proof > failed_at))
        settled = bool(failed_at and now - failed_at >= timedelta(minutes=SETTLE_MIN))
        if not (proven or settled):
            continue  # failed only moments ago and nothing has shown the printer works since
        row = db.execute(text("SELECT attempts, last_at FROM auto_reprint WHERE order_sync_id = :i"), {"i": o.id}).first()
        attempts = row[0] if row else 0
        if attempts >= MAX_AUTO or (row and _ts(row[1]) and now - _ts(row[1]) < timedelta(minutes=MIN_GAP_MIN)):
            continue
        try:
            from app.main import reprint_order_label
            reprint_order_label(order_sync_id=o.id, _=True, db=db)
        except Exception as e:
            logger.warning(f"[AutoReprint] #{o.id} failed to queue: {e}")
            db.rollback()
            continue
        if row:
            db.execute(text("UPDATE auto_reprint SET attempts = :a, last_at = :t WHERE order_sync_id = :i"),
                       {"a": attempts + 1, "t": now, "i": o.id})
        else:
            db.execute(text("INSERT INTO auto_reprint (order_sync_id, attempts, last_at) VALUES (:i, 1, :t)"), {"i": o.id, "t": now})
        db.commit()
        sent.append(o)
    if sent:
        try:
            from app.telegram_client import send_telegram_message
            esc = lambda v: str(v or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            lines = [f"• #{o.id} {esc(o.detrack_do_number or o.source_order_id)} · {esc(o.customer_name)}" for o in sent[:30]]
            send_telegram_message(f"🔁 <b>Printer is working again — reprinting {len(sent)} failed label(s)</b>\n" + "\n".join(lines))
        except Exception as e:
            logger.warning(f"[AutoReprint] alert failed: {e}")
        logger.info(f"[AutoReprint] Reprinted {len(sent)} failed label(s)")
    return [o.id for o in sent]


def _claim(db):
    _ensure(db)
    now = datetime.utcnow()
    res = db.execute(text("UPDATE auto_reprint_state SET last_run = :n WHERE id = 1 AND (last_run IS NULL OR last_run < :cut)"),
                     {"n": now, "cut": now - timedelta(minutes=EVERY_MIN - 1)})
    db.commit()
    return res.rowcount == 1


def _loop():
    time.sleep(60)
    while True:
        db = SessionLocal()
        try:
            if _claim(db):
                run(db)
        except Exception as e:
            logger.error(f"[AutoReprint] error: {e}")
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()
        time.sleep(EVERY_MIN * 60)


_started = False


def install(app):
    global _started
    import os
    if os.getenv("AUTO_REPRINT", "1") != "0" and not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="auto-reprint").start()
