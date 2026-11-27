"""Daily delivery fees to Google Sheets.

Counts completed driver deliveries per Singapore day (by the time the driver
marked the job delivered), multiplies by the fee, and keeps one row per day in
its own tab ("Delivery fees (auto)" by default). The monthly tabs pull from it
with SUMIFS, so this code never writes into the owner's own layout.

Config file /root/zzf-sheets.json:
  {"sheet_id": "...", "key_file": "/root/zzf-sheets-key.json", "fee": 10, "tab": "Delivery fees (auto)"}
No config file = feature off (the job does nothing).
"""
import json
import logging
import os
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.admin_security import require_admin_key
from app.database import SessionLocal, get_db
from app.models import DriverJob
from app.order_links import stop_key as _stop_key  # one delivery fee per linked stop

logger = logging.getLogger(__name__)
router = APIRouter()

CONFIG_PATH = os.environ.get("ZZF_SHEETS_CONFIG", "/root/zzf-sheets.json")
API = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HEADER = ["Date", "Deliveries", "Delivery fee"]
SGT = timedelta(hours=8)
EPOCH = date(1899, 12, 30)  # Google Sheets date serial 0


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        return None
    if not cfg.get("sheet_id") or not cfg.get("key_file"):
        raise ValueError("zzf-sheets.json needs sheet_id and key_file")
    cfg.setdefault("fee", 10)
    cfg.setdefault("tab", "Delivery fees (auto)")
    return cfg


def sgt_today() -> date:
    return (datetime.utcnow() + SGT).date()


def deliveries_on(db: Session, day: date) -> int:
    """Completed deliveries whose delivered time falls on this Singapore day. One per order."""
    start = datetime(day.year, day.month, day.day) - SGT
    end = start + timedelta(days=1)
    jobs = (
        db.query(DriverJob.id, DriverJob.order_sync_id)
        .filter(DriverJob.status == "delivered", DriverJob.delivered_at >= start, DriverJob.delivered_at < end)
        .all()
    )
    return len({(_stop_key(db, j.order_sync_id) if j.order_sync_id else ("j", j.id)) for j in jobs})


def daily_counts(db: Session, days: int, until: date = None):
    until = until or sgt_today()
    return [(until - timedelta(days=i), deliveries_on(db, until - timedelta(days=i))) for i in range(days - 1, -1, -1)]


def _session(cfg):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(cfg["key_file"], scopes=SCOPES)
    return AuthorizedSession(creds)


def _check(resp, what):
    if resp.status_code >= 300:
        try:
            msg = resp.json().get("error", {}).get("message", resp.text[:200])
        except Exception:
            msg = resp.text[:200]
        raise RuntimeError(f"{what} failed ({resp.status_code}): {msg}")
    return resp.json() if resp.content else {}


def _quote(tab):
    return "'" + tab.replace("'", "''") + "'"


def _format(s, sid, gid):
    """Date column as yyyy-mm-dd, fee column as dollars. Re-applied every run so new rows can't lose it."""
    _check(s.post(f"{API}/{sid}:batchUpdate", json={"requests": [
        {"repeatCell": {"range": {"sheetId": gid, "startColumnIndex": 0, "endColumnIndex": 1, "startRowIndex": 1},
                        "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}}},
                        "fields": "userEnteredFormat.numberFormat"}},
        {"repeatCell": {"range": {"sheetId": gid, "startColumnIndex": 2, "endColumnIndex": 3, "startRowIndex": 1},
                        "cell": {"userEnteredFormat": {"numberFormat": {"type": "CURRENCY", "pattern": "\"$\"#,##0.00"}}},
                        "fields": "userEnteredFormat.numberFormat"}},
    ]}), "Format tab")


def _ensure_tab(s, sid, tab):
    meta = _check(s.get(f"{API}/{sid}", params={"fields": "sheets.properties"}), "Read spreadsheet")
    for sh in meta.get("sheets", []):
        if sh["properties"]["title"] == tab:
            return sh["properties"]["sheetId"]
    res = _check(s.post(f"{API}/{sid}:batchUpdate", json={"requests": [{"addSheet": {"properties": {"title": tab}}}]}),
                 "Create tab")
    gid = res["replies"][0]["addSheet"]["properties"]["sheetId"]
    _check(s.put(f"{API}/{sid}/values/{_quote(tab)}!A1:C1", params={"valueInputOption": "RAW"},
                 json={"values": [HEADER]}), "Write header")
    return gid


def _cell_to_date(v):
    if isinstance(v, (int, float)):
        return EPOCH + timedelta(days=int(v))
    if isinstance(v, str):
        try:
            return date.fromisoformat(v.strip()[:10])
        except ValueError:
            return None
    return None


def write_rows(cfg, counts):
    """Insert or update one row per day. Returns (updated, added)."""
    s = _session(cfg)
    sid, tab, fee = cfg["sheet_id"], cfg["tab"], float(cfg["fee"])
    gid = _ensure_tab(s, sid, tab)
    got = _check(s.get(f"{API}/{sid}/values/{_quote(tab)}!A:A",
                       params={"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER"}),
                 "Read dates")
    rows = {}
    for i, r in enumerate(got.get("values", []), start=1):
        d = _cell_to_date(r[0]) if r else None
        if d and d not in rows:
            rows[d] = i
    updates, new = [], []
    for d, n in counts:
        vals = [n, n * fee]
        if d in rows:
            updates.append({"range": f"{_quote(tab)}!B{rows[d]}:C{rows[d]}", "values": [vals]})
        else:
            new.append([d.isoformat()] + vals)
    if updates:
        _check(s.post(f"{API}/{sid}/values:batchUpdate",
                      json={"valueInputOption": "USER_ENTERED", "data": updates}), "Update rows")
    if new:
        _check(s.post(f"{API}/{sid}/values/{_quote(tab)}!A:C:append",
                      params={"valueInputOption": "USER_ENTERED", "insertDataOption": "OVERWRITE"},
                      json={"values": new}), "Add rows")
    _format(s, sid, gid)
    return len(updates), len(new)


def run_sync(days: int = 3, db: Session = None):
    cfg = load_config()
    if not cfg:
        return {"skipped": "not configured"}
    own = db is None
    db = db or SessionLocal()
    try:
        counts = daily_counts(db, days)
    finally:
        if own:
            db.close()
    updated, added = write_rows(cfg, counts)
    logger.info(f"[DeliverySheet] synced {len(counts)} day(s): {updated} updated, {added} added")
    return {"days": [{"date": d.isoformat(), "deliveries": n, "fee": n * float(cfg["fee"])} for d, n in counts],
            "updated": updated, "added": added}


def scheduled_sync():
    try:
        run_sync(days=3)
    except Exception as e:
        logger.error(f"[DeliverySheet] sync failed: {e}")
        try:
            from app.reliability import _throttled_alert
            _throttled_alert("delivery_sheet", f"⚠️ Delivery fee sheet update failed\n{str(e)[:300]}")
        except Exception:
            pass


@router.get("/admin/delivery-sheet/preview")
def preview(days: int = 7, _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    days = max(1, min(days, 62))
    cfg = load_config()
    fee = float(cfg["fee"]) if cfg else 10.0
    return {"configured": bool(cfg),
            "days": [{"date": d.isoformat(), "deliveries": n, "fee": n * fee} for d, n in daily_counts(db, days)]}


@router.post("/admin/delivery-sheet/sync")
def sync_now(days: int = 3, _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    days = max(1, min(days, 62))
    try:
        return run_sync(days=days, db=db)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e)[:300])
