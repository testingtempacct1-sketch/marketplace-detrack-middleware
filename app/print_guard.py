"""Printer computer selector (one active label printer at a time).

Each print client sends X-Print-Client-Id (a random code it keeps), X-Print-Client-Name
(its computer name) and, on heartbeats, X-Print-Client-Printer ("online|<printer>" or
"offline|<printer>"). Only the ACTIVE computer may collect labels; every other client is
refused, and old clients without an ID are always refused. If no computer has ever been
chosen, the first client with an ID becomes active. Printing can also be PAUSED: then no
computer gets labels and they wait. Choose, pause, rename or remove computers from the
admin bot or the dashboard. A removed computer comes back on the list if it connects again. Completing or failing a job a client already holds is never blocked.
"""
import logging
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.admin_security import require_admin_key
from app.config import settings
from app.database import SessionLocal, get_db

logger = logging.getLogger(__name__)
router = APIRouter()
GUARDED = re.compile(r"^/print-queue/pending/?$|^/print-client/heartbeat/?$")
ALERT_EVERY = timedelta(hours=1)
FORMER_ALERT_EVERY = timedelta(hours=24)
OLD_CLIENT_SHOW = timedelta(minutes=30)   # blocked old clients are listed while seen within this time
ONLINE_WITHIN = timedelta(minutes=3)
PAUSED = "__paused__"

_ready = False


def _ensure(db):
    global _ready
    if _ready:
        return
    db.execute(text("CREATE TABLE IF NOT EXISTS print_client_guard ("
                    "id INTEGER PRIMARY KEY, approved_id VARCHAR(80), approved_name VARCHAR(120), approved_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS print_client_seen ("
                    "client_key VARCHAR(120) PRIMARY KEY, client_id VARCHAR(80), name VARCHAR(120), ip VARCHAR(60), "
                    "first_seen TIMESTAMP, last_seen TIMESTAMP, last_alert TIMESTAMP, was_approved BOOLEAN DEFAULT FALSE)"))
    db.commit()
    for col, typ in (("label", "VARCHAR(60)"), ("removed", "BOOLEAN DEFAULT FALSE"),
                     ("printer_online", "BOOLEAN"), ("printer_name", "VARCHAR(120)"), ("printer_back_at", "TIMESTAMP")):
        try:
            db.execute(text(f"ALTER TABLE print_client_seen ADD COLUMN {col} {typ}"))
            db.commit()
        except Exception:
            db.rollback()
    _ready = True


def _ts(v):
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


def _guard_row(db):
    return db.execute(text("SELECT approved_id, approved_name, approved_at FROM print_client_guard WHERE id = 1")).first()


def _set_active(db, client_id, name):
    now = datetime.utcnow()
    row = _guard_row(db)
    if row and row[0] and row[0] != PAUSED and row[0] != client_id:
        # the computer being replaced: no "blocked" alert straight after a deliberate switch
        db.execute(text("UPDATE print_client_seen SET was_approved = TRUE, last_alert = :t WHERE client_id = :c"),
                   {"c": row[0], "t": now})
    if row:
        db.execute(text("UPDATE print_client_guard SET approved_id = :c, approved_name = :n, approved_at = :t WHERE id = 1"),
                   {"c": client_id, "n": name, "t": now})
    else:
        db.execute(text("INSERT INTO print_client_guard (id, approved_id, approved_name, approved_at) VALUES (1, :c, :n, :t)"),
                   {"c": client_id, "n": name, "t": now})
    db.commit()


def display_name(c):
    return c.get("label") or c.get("name") or ("Old print client" if c.get("legacy") else c.get("id"))


def list_computers(db):
    """{'active': key or None, 'paused': bool, 'computers': [...], 'old_clients': [...]}"""
    _ensure(db)
    row = _guard_row(db)
    active_id = row[0] if row else None
    now = datetime.utcnow()
    comps, old = [], []
    rows = db.execute(text("SELECT client_key, client_id, name, ip, last_seen, label, removed, printer_online, printer_name "
                           "FROM print_client_seen ORDER BY last_seen DESC")).fetchall()
    for r in rows:
        last = _ts(r[4])
        c = {"key": r[0], "id": r[1], "name": r[2], "ip": r[3], "last_seen": last, "label": r[5],
             "removed": bool(r[6]), "printer_online": (None if r[7] is None else bool(r[7])), "printer_name": r[8], "legacy": not r[1],
             "online": bool(last and now - last <= ONLINE_WITHIN)}
        c["active"] = bool(r[1] and r[1] == active_id)
        c["display"] = display_name(c)
        if c["legacy"]:
            if last and now - last <= OLD_CLIENT_SHOW:
                old.append(c)
        elif not c["removed"] or c["active"]:
            comps.append(c)
    comps.sort(key=lambda c: (not c["active"], not c["online"], -(c["last_seen"] or datetime.min).timestamp()))
    return {"active": next((c["key"] for c in comps if c["active"]), None), "paused": active_id == PAUSED,
            "computers": comps, "old_clients": old}


def get_state(db):
    """Short form used by the admin bot: {'approved': {...} or None, 'others': [...]}"""
    s = list_computers(db)
    act = next((c for c in s["computers"] if c["active"]), None)
    return {"approved": ({"id": act["id"], "name": act["display"], "since": None} if act else None),
            "paused": s["paused"], "others": [c for c in s["computers"] if not c["active"]] + s["old_clients"]}


def _find(db, key):
    return next((c for c in list_computers(db)["computers"] if c["key"] == key), None)


def activate(db, key):
    c = _find(db, key)
    if not c or c["legacy"]:
        return None
    if c["removed"]:
        db.execute(text("UPDATE print_client_seen SET removed = FALSE WHERE client_key = :k"), {"k": key})
    _set_active(db, c["id"], c["display"])
    logger.info(f"[PrintGuard] Active printer computer: {c['display']} ({c['id']})")
    return c["display"]


def approve_client(db, client_id, name=None):  # kept for older callers
    _ensure(db)
    c = _find(db, client_id)
    return activate(db, client_id) if c else None


def pause(db):
    _ensure(db)
    _set_active(db, PAUSED, "Paused")
    logger.info("[PrintGuard] Printing paused")


def rename(db, key, label):
    _ensure(db)
    label = " ".join((label or "").split())[:60] or None
    db.execute(text("UPDATE print_client_seen SET label = :l WHERE client_key = :k"), {"l": label, "k": key})
    row = _guard_row(db)
    c = _find(db, key)
    if row and c and row[0] == c["id"]:
        db.execute(text("UPDATE print_client_guard SET approved_name = :n WHERE id = 1"), {"n": c["display"]})
    db.commit()
    return c["display"] if c else None


def remove(db, key):
    _ensure(db)
    c = _find(db, key)
    if not c:
        db.execute(text("DELETE FROM print_client_seen WHERE client_key = :k AND client_id IS NULL"), {"k": key})
        db.commit()
        return True
    if c["active"]:
        return False
    db.execute(text("UPDATE print_client_seen SET removed = TRUE WHERE client_key = :k"), {"k": key})
    db.commit()
    return True


def _alert(msg):
    try:
        from app.telegram_client import send_telegram_message
        send_telegram_message(msg)
    except Exception as e:
        logger.warning(f"[PrintGuard] alert failed: {e}")


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def check(client_id, name, ip, printer=None):
    """True if this client may collect labels / send heartbeats."""
    client_id = (client_id or "").strip()[:80]
    name = (name or "").strip()[:120] or None
    p_online, p_name = None, None
    if printer:
        st, _, pn = printer.partition("|")
        p_online, p_name = st.strip().lower() == "online", (pn.strip()[:120] or None)
    db = SessionLocal()
    try:
        _ensure(db)
        row = _guard_row(db)
        active_id, active_name = (row[0], row[1]) if row else (None, None)
        if client_id and not active_id:
            _set_active(db, client_id, name or client_id)
            _alert(f"🖨 <b>{_esc(name or client_id)}</b> is now the label printer.\n"
                   "Only this computer can print labels. Change it in the admin bot → 🖨 Check the printer.")
            active_id, active_name = client_id, name
        key = client_id or f"legacy:{ip}"
        now = datetime.utcnow()
        seen = db.execute(text("SELECT last_alert, was_approved, removed, label, printer_online FROM print_client_seen WHERE client_key = :k"),
                          {"k": key}).first()
        if seen:
            back = p_online is True and seen[4] is not None and not bool(seen[4])  # printer just came back
            db.execute(text("UPDATE print_client_seen SET last_seen = :t, ip = :ip, name = COALESCE(:n, name), "
                            "printer_online = COALESCE(:po, printer_online), printer_name = COALESCE(:pn, printer_name), removed = FALSE"
                            + (", printer_back_at = :t" if back else "") + " WHERE client_key = :k"),
                       {"t": now, "ip": ip, "n": name, "k": key, "po": p_online, "pn": p_name})
            if back:
                logger.info(f"[PrintGuard] Printer back online on {name or key}")
        else:
            db.execute(text("INSERT INTO print_client_seen (client_key, client_id, name, ip, first_seen, last_seen, was_approved, "
                            "removed, printer_online, printer_name) VALUES (:k, :c, :n, :ip, :t, :t, FALSE, FALSE, :po, :pn)"),
                       {"k": key, "c": client_id or None, "n": name, "ip": ip, "t": now, "po": p_online, "pn": p_name})
        db.commit()
        if client_id and client_id == active_id:
            return True
        if active_id == PAUSED and client_id:
            return False  # paused on purpose: no alerts
        last_alert = _ts(seen[0]) if seen else None
        if not last_alert:  # alert once per computer, never repeat
            who = _esc((seen[3] if seen and seen[3] else None) or name or ("an old print client" if not client_id else client_id))
            how = ("It is running an old version of the print client. Switch it off on that computer."
                   if not client_id else "To print from it instead: admin bot → 🖨 Check the printer → Make active.")
            how += "\n<i>You won't get this alert again for this computer.</i>"
            _alert(f"⚠️ <b>Blocked a print client</b>\n{who} ({_esc(ip)}) tried to collect labels, but "
                   f"<b>{_esc(active_name or '—')}</b> is the active printer.\n{how}")
            db.execute(text("UPDATE print_client_seen SET last_alert = :t WHERE client_key = :k"), {"t": now, "k": key})
            db.commit()
        logger.warning(f"[PrintGuard] Blocked print client {name or '-'} id={client_id or '-'} ip={ip}")
        return False
    finally:
        db.close()


def install(app):
    @app.middleware("http")
    async def print_guard(request, call_next):
        if GUARDED.match(request.url.path):
            provided = request.headers.get("x-admin-key") or request.query_params.get("key")
            if provided and settings.admin_api_key and provided == settings.admin_api_key:
                ip = request.client.host if request.client else "?"
                ok = await run_in_threadpool(check, request.headers.get("x-print-client-id"),
                                             request.headers.get("x-print-client-name"), ip,
                                             request.headers.get("x-print-client-printer"))
                if not ok:
                    return JSONResponse({"detail": "This computer is not the active label printer.",
                                         "not_approved": True}, status_code=403)
        return await call_next(request)

    app.include_router(router)


# ── Dashboard API ────────────────────────────────────────────────────────────

def _public(c):
    return {"key": c["key"], "name": c["display"], "computer_name": c["name"], "ip": c["ip"], "active": c["active"],
            "online": c["online"], "printer_online": c["printer_online"], "printer_name": c["printer_name"],
            "last_seen": (c["last_seen"].isoformat() + "Z") if c["last_seen"] else None, "legacy": c["legacy"]}


@router.post("/print-client/release/{job_id}")
def api_release(job_id: int, request: Request, _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    """Print client hands a label back (printer disconnected mid-print): wait in the queue, not a failed try."""
    g = db.execute(text("SELECT approved_id FROM print_client_guard WHERE id = 1")).first()
    if g and g[0] and request.headers.get("X-Print-Client-Id") != g[0]:
        raise HTTPException(403, "Only the active print computer can hand labels back")
    row = db.execute(text("SELECT status, order_sync_id FROM print_queue WHERE id = :i"), {"i": job_id}).first()
    if not row:
        raise HTTPException(404, "Job not found")
    if row[0] not in ("pending", "printing"):
        return {"ok": False, "status": row[0]}
    db.execute(text("UPDATE print_queue SET status = 'pending', updated_at = :t WHERE id = :i"), {"t": datetime.utcnow(), "i": job_id})
    if row[1]:
        db.execute(text("UPDATE order_sync SET label_printed = 'queued' WHERE id = :o AND label_printed = 'printing'"), {"o": row[1]})
    db.commit()
    logger.info(f"[PrintGuard] Job #{job_id} handed back to the queue (printer disconnected)")
    return {"ok": True}


@router.get("/admin/print-computers")
def api_list(_: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    s = list_computers(db)
    queue = {"waiting": None, "failed": None}
    try:
        rows = db.execute(text("SELECT status, COUNT(*) FROM print_queue WHERE status IN ('pending', 'printing', 'failed') "
                               "GROUP BY status")).fetchall()
        n = {r[0]: r[1] for r in rows}
        queue = {"waiting": n.get("pending", 0) + n.get("printing", 0), "failed": n.get("failed", 0)}
    except Exception:
        db.rollback()
    return {"paused": s["paused"], "computers": [_public(c) for c in s["computers"]],
            "old_clients": [_public(c) for c in s["old_clients"]], "queue": queue}


@router.post("/admin/print-computers/activate")
def api_activate(key: str = Body(..., embed=True), _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    name = activate(db, key)
    if not name:
        raise HTTPException(status_code=404, detail="Computer not found")
    return {"ok": True, "active": name}


@router.post("/admin/print-computers/pause")
def api_pause(_: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    pause(db)
    return {"ok": True}


@router.post("/admin/print-computers/rename")
def api_rename(key: str = Body(...), name: str = Body(...), _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    n = rename(db, key, name)
    if not n:
        raise HTTPException(status_code=404, detail="Computer not found")
    return {"ok": True, "name": n}


@router.post("/admin/print-computers/remove")
def api_remove(key: str = Body(..., embed=True), _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    if not remove(db, key):
        raise HTTPException(status_code=400, detail="Choose another computer (or pause) before removing the active one.")
    return {"ok": True}
