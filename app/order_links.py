"""Linked deliveries: orders from the same customer (same phone + postal code + delivery date) are linked
into one stop. Each order keeps its own label and its own TikTok/Shopify record, but:
  - the later label carries a COMBINED banner naming the other order(s)
  - the driver scans ANY label of the stop -> all linked orders are picked up (TikTok marks each shipped)
  - the driver completes/fails one -> all linked orders are completed/failed with the same photo/reason
  - the driver fee counts one per stop (Driver Summary + Google Sheet)
  - a late order matching a stop a driver already has becomes an ADD-ON: alert + label naming the driver; if that
    driver delivers the stop without it, the add-on is split off automatically as its own delivery
Auto-links any channel except label-only (print_only) orders. Manual link/unlink from dashboard and admin bot.
"""
import logging
import re
import sys
import threading
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session, object_session

from app.admin_security import require_admin_key
from app.database import SessionLocal, get_db
from app.models import OrderSync, OrderSyncLog

logger = logging.getLogger(__name__)
router = APIRouter()
LOOKBACK_DAYS = 3
DONE = ("completed", "cancelled", "returned")


# ── storage ──────────────────────────────────────────────────────────────────
def _ensure(db):
    db.execute(text("CREATE TABLE IF NOT EXISTS order_links (order_sync_id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL, "
                    "how VARCHAR(10), linked_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS order_link_state (id INTEGER PRIMARY KEY, last_run TIMESTAMP, last_checked_id INTEGER)"))
    if not db.execute(text("SELECT 1 FROM order_link_state WHERE id = 1")).first():
        db.execute(text("INSERT INTO order_link_state (id, last_run, last_checked_id) VALUES (1, NULL, 0)"))
    db.commit()


def _phone(v):
    d = re.sub(r"\D", "", v or "")
    return d[-8:] if len(d) >= 8 else None


def _postal(v):
    d = re.sub(r"\D", "", v or "")
    return d[-6:] if len(d) >= 6 else None


def _ref(o):
    m = re.search(r"TikTok Order ID:\s*(\d+)", o.remarks or "")
    return m.group(1) if m else (o.detrack_do_number or o.source_order_id or f"#{o.id}")


def _esc(v):
    return str(v or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def linkable(o):
    """Can this order take part in a linked stop at all?"""
    return bool(o and o.sync_status not in ("cancelled", "archived", "print_only")
                and o.delivery_status not in DONE and not o.collected_at and not o.is_self_pickup)


def group_of(db, order_id):
    _ensure(db)
    r = db.execute(text("SELECT group_id FROM order_links WHERE order_sync_id = :i"), {"i": order_id}).first()
    return r[0] if r else None


def members(db, order_id, active_only=True):
    """Orders in the same stop as order_id (including itself), oldest first. [] if not linked."""
    g = group_of(db, order_id)
    if g is None:
        return []
    ids = [r[0] for r in db.execute(text("SELECT order_sync_id FROM order_links WHERE group_id = :g ORDER BY order_sync_id"), {"g": g})]
    out = [o for o in (db.get(OrderSync, i) for i in ids) if o]
    if active_only:
        out = [o for o in out if o.sync_status not in ("cancelled", "archived") and o.delivery_status != "cancelled"]
    return out if len(out) > 1 else []


def stop_key(db, order_id):
    """Key used to count deliveries: one per stop."""
    if not order_id:
        return None
    try:
        g = group_of(db, order_id)
    except Exception:
        db.rollback()
        g = None
    return ("g", g) if g is not None else ("o", order_id)


def _log(db, o, note):
    db.add(OrderSyncLog(order_sync_id=o.id, log_type="sync", from_status=None, to_status=None, note=note, created_at=datetime.utcnow()))


def _alert(msg):
    try:
        from app.telegram_client import send_telegram_message
        send_telegram_message(msg)
    except Exception as e:
        logger.warning(f"[Links] alert failed: {e}")


def _put(db, order_ids, group_id, how):
    now = datetime.utcnow()
    for i in order_ids:
        if db.execute(text("SELECT 1 FROM order_links WHERE order_sync_id = :i"), {"i": i}).first():
            db.execute(text("UPDATE order_links SET group_id = :g, how = :h, linked_at = :t WHERE order_sync_id = :i"),
                       {"g": group_id, "h": how, "t": now, "i": i})
        else:
            db.execute(text("INSERT INTO order_links (order_sync_id, group_id, how, linked_at) VALUES (:i, :g, :h, :t)"),
                       {"g": group_id, "h": how, "t": now, "i": i})


def _picked(o):
    return o.delivery_status == "out_for_delivery"


# ── linking ──────────────────────────────────────────────────────────────────
def _driver_of(o):
    return o.assigned_driver or "the driver"


def auto_link(db, o, notify=True):
    """Link o with matching orders (same phone + postal code + delivery date, not yet delivered).
    If a matching order is already with a driver, o becomes an add-on to that stop. Returns the stop members."""
    _ensure(db)
    if not linkable(o) or _picked(o) or group_of(db, o.id) is not None:
        return members(db, o.id)
    ph, pc, day = _phone(o.phone), _postal(o.postal_code), o.delivery_date
    if not (ph and pc and day):
        return []
    since = datetime.utcnow() - timedelta(days=LOOKBACK_DAYS + 30)
    cands = (db.query(OrderSync)
             .filter(OrderSync.id != o.id, OrderSync.delivery_date == day, OrderSync.created_at >= since,
                     OrderSync.phone.isnot(None), OrderSync.postal_code.isnot(None)).all())
    match = [c for c in cands if linkable(c) and _phone(c.phone) == ph and _postal(c.postal_code) == pc]
    if not match:
        return []
    groups = {group_of(db, c.id) for c in match} - {None}
    g = min(groups) if groups else min([o.id] + [c.id for c in match])
    ids = {o.id} | {c.id for c in match}
    for other in groups - {g}:  # fold other groups into this one
        ids |= {r[0] for r in db.execute(text("SELECT order_sync_id FROM order_links WHERE group_id = :x"), {"x": other})}
    _put(db, ids, g, "auto")
    _log(db, o, "Linked into one delivery with " + ", ".join(_ref(c) for c in match) + " (same phone, postal code and date)")
    db.commit()
    ms = members(db, o.id)
    out = [c for c in match if _picked(c)]
    if notify and ms and out:
        drv = ", ".join(sorted({_driver_of(c) for c in out}))
        _alert(f"🔗 <b>Late add-on for {_esc(o.customer_name)}</b>: {_esc(_ref(o))} matches "
               + ", ".join(_esc(_ref(c)) for c in out) + f", which <b>{_esc(drv)}</b> already has (delivery {_esc(day)}).\n"
               f"Give the new box to {_esc(drv)} before they leave. If they don't take it, it becomes a separate delivery "
               f"automatically once the first order is delivered.")
    elif notify and ms:
        _alert(f"🔗 <b>Linked {len(ms)} orders for {_esc(o.customer_name)}</b> — same address &amp; delivery date ({_esc(day)}).\n"
               + "\n".join(f"• {_esc(_ref(m))}" for m in ms)
               + "\nPack them together. The driver scans any one label to take the whole delivery.")
    logger.info(f"[Links] auto-linked {[m.id for m in ms]}")
    return ms


def link(db, a_id, b_id, who="admin"):
    _ensure(db)
    a, b = db.get(OrderSync, a_id), db.get(OrderSync, b_id)
    if not a or not b or a.id == b.id:
        raise ValueError("Choose two different orders.")
    for o in (a, b):
        if not linkable(o):
            raise ValueError(f"{_ref(o)} can't be linked (cancelled, delivered, collected, self-pickup or label-only).")
    ga, gb = group_of(db, a.id), group_of(db, b.id)
    g = min([x for x in (ga, gb) if x is not None] or [min(a.id, b.id)])
    ids = {a.id, b.id}
    for other in {ga, gb} - {None, g}:
        ids |= {r[0] for r in db.execute(text("SELECT order_sync_id FROM order_links WHERE group_id = :x"), {"x": other})}
    if ga == g:
        ids |= {r[0] for r in db.execute(text("SELECT order_sync_id FROM order_links WHERE group_id = :x"), {"x": g})}
    _put(db, ids, g, "manual")
    note = f"Linked into one delivery with {_ref(b)} by {who}"
    _log(db, a, note)
    _log(db, b, f"Linked into one delivery with {_ref(a)} by {who}")
    warn = None
    if a.delivery_date != b.delivery_date:
        warn = f"Note: different delivery dates ({a.delivery_date} and {b.delivery_date}) — the driver can only take each on its own date."
    db.commit()
    return members(db, a.id), warn


def unlink(db, order_id, who="admin", note=None):
    """Take one order out of its stop. If one order is left, the stop is dissolved."""
    _ensure(db)
    g = group_of(db, order_id)
    if g is None:
        return False
    db.execute(text("DELETE FROM order_links WHERE order_sync_id = :i"), {"i": order_id})
    rest = [r[0] for r in db.execute(text("SELECT order_sync_id FROM order_links WHERE group_id = :g"), {"g": g})]
    if len(rest) == 1:
        db.execute(text("DELETE FROM order_links WHERE group_id = :g"), {"g": g})
    elif rest and order_id == g:  # keep group id = lowest remaining member
        db.execute(text("UPDATE order_links SET group_id = :n WHERE group_id = :g"), {"n": min(rest), "g": g})
    o = db.get(OrderSync, order_id)
    if o:
        _log(db, o, note or f"Unlinked from its combined delivery by {who}")
    db.commit()
    return True


def recheck(db):
    """Auto-links whose orders no longer match (date/address/phone edited, cancelled, ...) are taken apart."""
    _ensure(db)
    broken = []
    gids = [r[0] for r in db.execute(text("SELECT DISTINCT group_id FROM order_links"))]
    for g in gids:
        rows = db.execute(text("SELECT order_sync_id, how FROM order_links WHERE group_id = :g ORDER BY order_sync_id"), {"g": g}).fetchall()
        os_ = []
        for oid, how in rows:
            o = db.get(OrderSync, oid)
            if o is None:
                db.execute(text("DELETE FROM order_links WHERE order_sync_id = :i"), {"i": oid})
            else:
                os_.append((o, how))
        live = [(o, how) for o, how in os_ if o.sync_status not in ("cancelled", "archived") and o.delivery_status != "cancelled"]
        if len(live) < 2:
            if any(o.delivery_status in DONE and o.delivery_status != "cancelled" for o, _ in os_):
                continue  # finished stop: keep the record (fees count one per stop)
            db.execute(text("DELETE FROM order_links WHERE group_id = :g"), {"g": g})
            continue
        done = [o for o, _ in live if o.delivery_status == "completed"]
        if done:
            if _recently_delivered(db, done):
                continue  # completing linked orders together right now
            for o, _how in live:
                if o.delivery_status != "completed":
                    unlink(db, o.id, note="Split off: the rest of its combined delivery was delivered without it")
                    broken.append((done[0], o, "split"))
            continue
        if any(_picked(o) for o, _ in live):
            continue  # with a driver: leave as is
        base = live[0][0]
        key = (_phone(base.phone), _postal(base.postal_code), base.delivery_date)
        for o, how in live[1:]:
            if how == "auto" and (_phone(o.phone), _postal(o.postal_code), o.delivery_date) != key:
                unlink(db, o.id, note="Unlinked automatically: date or address no longer matches the other order")
                broken.append((base, o, "changed"))
    db.commit()
    for base, o, why in broken:
        if why == "split":
            _alert(f"✂️ <b>{_esc(_ref(o))}</b> ({_esc(o.customer_name)}) will be a <b>separate delivery</b>: "
                   f"{_esc(_driver_of(base))} already delivered {_esc(_ref(base))} without it.")
        else:
            _alert(f"✂️ <b>Unlinked</b> {_esc(_ref(o))} from {_esc(_ref(base))} ({_esc(o.customer_name)}): the delivery date or "
                   f"address was changed, so they are separate deliveries now.")
    return broken


def _recently_delivered(db, orders, minutes=2):
    from app.models import DriverJob
    from sqlalchemy import func
    t = db.query(func.max(DriverJob.delivered_at)).filter(DriverJob.order_sync_id.in_([o.id for o in orders])).scalar()
    if isinstance(t, str):
        try:
            t = datetime.fromisoformat(t)
        except ValueError:
            t = None
    return bool(t and datetime.utcnow() - t < timedelta(minutes=minutes))


def scan_new(db):
    """Link orders created since the last check (backup for orders whose label printed before linking)."""
    _ensure(db)
    last = db.execute(text("SELECT last_checked_id FROM order_link_state WHERE id = 1")).first()[0] or 0
    if not last:
        last = (db.query(OrderSync.id).order_by(OrderSync.id.desc()).first() or (0,))[0]  # start from now on first run
        db.execute(text("UPDATE order_link_state SET last_checked_id = :i WHERE id = 1"), {"i": last})
        db.commit()
        return 0
    new = db.query(OrderSync).filter(OrderSync.id > last).order_by(OrderSync.id).all()
    n = 0
    for o in new:
        if len(auto_link(db, o)) > 1:
            n += 1
        last = o.id
    db.execute(text("UPDATE order_link_state SET last_checked_id = :i WHERE id = 1"), {"i": last})
    db.commit()
    return n


# ── hooks into labels and the driver app ─────────────────────────────────────
def label_banner(db, o):
    ms = members(db, o.id)
    if not ms:
        return None
    others = [m for m in ms if m.id != o.id]
    out = [m for m in others if _picked(m)]
    if out and not _picked(o):
        drv = ", ".join(sorted({_driver_of(m) for m in out}))
        return f"*** ADD-ON for driver {drv} - same stop as " + ", ".join(_ref(m) for m in out) + " ***"
    pos = [m.id for m in ms].index(o.id) + 1
    return (f"*** COMBINED DELIVERY {pos} of {len(ms)} - pack with "
            + ", ".join(_ref(m) for m in others) + " ***")


def _wrap_print(orig):
    def print_shipping_label(order_sync, *a, **k):
        banner = None
        try:
            db = object_session(order_sync)
            if db is not None:
                auto_link(db, order_sync)
                banner = label_banner(db, order_sync)
        except Exception as e:
            logger.warning(f"[Links] label check failed: {e}")
        if not banner:
            return orig(order_sync, *a, **k)
        before = order_sync.remarks
        order_sync.remarks = banner + ("\n" + before if before else "")
        try:
            return orig(order_sync, *a, **k)
        finally:
            order_sync.remarks = before
    print_shipping_label._links = True
    return print_shipping_label


def _items(o):
    import json
    out = []
    try:
        for it in json.loads(o.items_json or "[]"):
            name = re.sub("【[^】]*】", "", it.get("name") or "Item").strip()
            name = re.sub(r"\[[^\]]*\]\s*$", "", name).strip()
            out.append({"name": name, "quantity": it.get("quantity", 1)})
    except Exception:
        pass
    return out


def _wrap_scan(orig):
    def scan_and_pickup(db, driver_id, do_number, lat, lng, *a, **k):
        res = orig(db, driver_id, do_number, lat, lng, *a, **k)
        if not (isinstance(res, dict) and res.get("success")):
            return res
        try:
            o = db.query(OrderSync).filter(OrderSync.detrack_do_number == do_number,
                                           OrderSync.sync_status.notin_(["cancelled", "archived"])).first()
            ms = members(db, o.id) if o else []
            if not ms:
                return res
            got, skipped, already = [o], [], []
            for m in ms:
                if m.id == o.id:
                    continue
                if m.delivery_status == "out_for_delivery":
                    already.append(m)
                    continue
                if m.delivery_status in DONE or m.collected_at:
                    continue
                r2 = orig(db, driver_id, m.detrack_do_number, lat, lng, *a, **k)
                if isinstance(r2, dict) and r2.get("success"):
                    got.append(m)
                    res["items"] = list(res.get("items") or []) + _items(m)
                else:
                    skipped.append(f"{_ref(m)}: {(r2 or {}).get('reason', 'not picked up')}")
            note = f"COMBINED DELIVERY: {len(got)} orders picked up together - " + ", ".join(_ref(m) for m in got)
            if already:
                note = ("ADD-ON: same stop as " + ", ".join(_ref(m) for m in already)
                        + f" ({', '.join(sorted({_driver_of(m) for m in already}))} already has it) - deliver together")
                if len(got) > 1:
                    note += " | also picked up: " + ", ".join(_ref(m) for m in got[1:])
            if skipped:
                note += " | NOT included: " + "; ".join(skipped)
            res["remarks"] = note + ("\n" + res["remarks"] if res.get("remarks") else "")
            res["linked_orders"] = [{"do_number": m.detrack_do_number, "ref": _ref(m)} for m in got]
            logger.info(f"[Links] scan {do_number}: picked up {len(got)} linked orders")
        except Exception as e:
            logger.error(f"[Links] linked pickup failed: {e}")
        return res
    scan_and_pickup._links = True
    return scan_and_pickup


def _wrap_pickup(orig, scan_orig):
    """Pickup of an assigned job (not by scanning): also pick up the rest of the stop."""
    def pickup_job(db, job_id, driver_id, lat, lng, scanned_do=None, *a, **k):
        res = orig(db, job_id, driver_id, lat, lng, scanned_do, *a, **k)
        if not (isinstance(res, dict) and res.get("success")):
            return res
        try:
            from app.models import DriverJob
            job = db.get(DriverJob, job_id)
            for m in (members(db, job.order_sync_id) if job and job.order_sync_id else []):
                if m.id == job.order_sync_id or m.delivery_status == "out_for_delivery" or m.delivery_status in DONE or m.collected_at:
                    continue
                scan_orig(db, driver_id, m.detrack_do_number, lat, lng)
        except Exception as e:
            logger.error(f"[Links] linked pickup (job) failed: {e}")
        return res
    pickup_job._links = True
    return pickup_job


def _siblings_jobs(db, job_id, driver_id, status="picked_up"):
    from app.models import DriverJob
    job = db.get(DriverJob, job_id)
    if not job or not job.order_sync_id:
        return []
    ids = [m.id for m in members(db, job.order_sync_id) if m.id != job.order_sync_id]
    if not ids:
        return []
    return db.query(DriverJob).filter(DriverJob.order_sync_id.in_(ids), DriverJob.driver_id == driver_id,
                                      DriverJob.status == status).all()


def _wrap_deliver(orig):
    def deliver_job(db, job_id, driver_id, lat, lng, received_by=None, pod_photo_url=None, photo_base64=None, *a, **k):
        sib = []
        try:
            sib = _siblings_jobs(db, job_id, driver_id)
        except Exception as e:
            logger.warning(f"[Links] sibling lookup failed: {e}")
        res = orig(db, job_id, driver_id, lat, lng, received_by, pod_photo_url, photo_base64, *a, **k)
        if isinstance(res, dict) and res.get("success") and sib:
            from app.models import DriverJob
            photo = (db.get(DriverJob, job_id).pod_photo_url if db.get(DriverJob, job_id) else None) or pod_photo_url
            for j in sib:
                try:
                    orig(db, j.id, driver_id, lat, lng, received_by, photo, None if photo else photo_base64, *a, **k)
                except Exception as e:
                    logger.error(f"[Links] completing linked job {j.id} failed: {e}")
            res["linked_completed"] = len(sib)
            logger.info(f"[Links] job {job_id} delivered with {len(sib)} linked job(s)")
        return res
    deliver_job._links = True
    return deliver_job


def _wrap_fail(orig):
    def fail_job(db, job_id, driver_id, lat, lng, reason, *a, **k):
        sib = []
        try:
            sib = _siblings_jobs(db, job_id, driver_id)
        except Exception:
            pass
        res = orig(db, job_id, driver_id, lat, lng, reason, *a, **k)
        if isinstance(res, dict) and res.get("success"):
            for j in sib:
                try:
                    orig(db, j.id, driver_id, lat, lng, reason, *a, **k)
                except Exception as e:
                    logger.error(f"[Links] failing linked job {j.id} failed: {e}")
        return res
    fail_job._links = True
    return fail_job


def _install_wrappers():
    import app.driver_api as da
    import app.printnode_client as pn
    if not getattr(pn.print_shipping_label, "_links", False):
        pn.print_shipping_label = _wrap_print(pn.print_shipping_label)
    scan_orig = getattr(da.scan_and_pickup, "_orig", da.scan_and_pickup)
    if not getattr(da.scan_and_pickup, "_links", False):
        w = _wrap_scan(da.scan_and_pickup)
        w._orig = scan_orig
        da.scan_and_pickup = w
    for name, wrap in (("deliver_job", _wrap_deliver), ("fail_job", _wrap_fail),
                       ("pickup_job", lambda f: _wrap_pickup(f, scan_orig))):
        f = getattr(da, name)
        if not getattr(f, "_links", False):
            w = wrap(f)
            setattr(da, name, w)
            main = sys.modules.get("app.main")
            if main is not None and hasattr(main, name):
                setattr(main, name, w)  # main.py imported these names directly


# ── API (dashboard) ──────────────────────────────────────────────────────────
def _find(db, ref):
    ref = str(ref or "").strip().lstrip("#")
    if not ref:
        return None
    if ref.isdigit() and len(ref) < 9:
        o = db.get(OrderSync, int(ref))
        if o:
            return o
    return (db.query(OrderSync).filter(OrderSync.detrack_do_number == ref).first()
            or db.query(OrderSync).filter(OrderSync.source_order_id == ref).first()
            or db.query(OrderSync).filter(OrderSync.remarks.contains(ref)).first())


def _card(m):
    return {"id": m.id, "ref": _ref(m), "do_number": m.detrack_do_number, "customer_name": m.customer_name,
            "delivery_date": m.delivery_date, "status": m.delivery_status, "source": m.source}


@router.get("/admin/order-links")
def api_list(_: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    """Linked stops from 2 days ago onwards, plus a map order id -> group for the order tables."""
    _ensure(db)
    since = (datetime.utcnow() + timedelta(hours=8) - timedelta(days=2)).date().isoformat()
    rows = db.execute(text("SELECT order_sync_id, group_id, how FROM order_links ORDER BY group_id, order_sync_id")).fetchall()
    groups, by_order = {}, {}
    for oid, g, how in rows:
        o = db.get(OrderSync, oid)
        if not o:
            continue
        groups.setdefault(g, {"group": g, "how": how, "orders": []})["orders"].append(_card(o))
    out = []
    for g, v in groups.items():
        live = [c for c in v["orders"] if c["status"] != "cancelled"]
        if len(live) < 2:
            continue
        for c in v["orders"]:
            by_order[c["id"]] = {"group": g, "count": len(live), "with": [x["ref"] for x in live if x["id"] != c["id"]]}
        if max((c["delivery_date"] or "") for c in live) >= since:
            v["orders"] = live
            v["customer_name"] = live[0]["customer_name"]
            v["delivery_date"] = live[0]["delivery_date"]
            out.append(v)
    out.sort(key=lambda v: (v["delivery_date"] or "", v["group"]))
    return {"stops": out, "by_order": by_order}


@router.post("/admin/order-links/link")
def api_link(a: str = Body(...), b: str = Body(...), _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    oa, ob = _find(db, a), _find(db, b)
    if not oa or not ob:
        raise HTTPException(404, f"Order not found: {a if not oa else b}")
    try:
        ms, warn = link(db, oa.id, ob.id, "dashboard")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "orders": [_card(m) for m in ms], "warning": warn}


@router.post("/admin/order-links/unlink")
def api_unlink(order_id: int = Body(..., embed=True), _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    o = db.get(OrderSync, order_id)
    if not o:
        raise HTTPException(404, "Order not found")
    if o.delivery_status == "out_for_delivery":
        raise HTTPException(400, "This order is already with a driver.")
    return {"ok": unlink(db, order_id, "dashboard")}


# ── background job ───────────────────────────────────────────────────────────
def _claim(db):
    _ensure(db)
    now = datetime.utcnow()
    r = db.execute(text("UPDATE order_link_state SET last_run = :n WHERE id = 1 AND (last_run IS NULL OR last_run < :c)"),
                   {"n": now, "c": now - timedelta(seconds=50)})
    db.commit()
    return r.rowcount == 1


def _loop():
    time.sleep(45)
    while True:
        db = SessionLocal()
        try:
            if _claim(db):
                scan_new(db)
                recheck(db)
        except Exception as e:
            logger.error(f"[Links] job error: {e}")
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()
        time.sleep(60)


_started = False


def install(app):
    global _started
    app.include_router(router)
    _install_wrappers()
    import os
    if os.getenv("ORDER_LINKS_JOB", "1") != "0" and not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="order-links").start()
