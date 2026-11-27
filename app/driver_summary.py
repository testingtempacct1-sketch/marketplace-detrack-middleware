"""Per-driver day summary for the dashboard, for any date.

Scheduled columns (total, out, held/returned, progress) use the job's delivery date.
"Delivered" and the fee use the time the driver marked it delivered (Singapore day),
the same rule as the Google Sheet, so both always agree.
"""
import json
from datetime import date as _date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.admin_security import require_admin_key
from app.database import get_db
from app.models import Driver, DriverJob
from app.order_links import stop_key as _stop_key  # one delivery fee per linked stop

router = APIRouter()
SGT = timedelta(hours=8)


def _fee() -> float:
    try:
        with open("/root/zzf-sheets.json", encoding="utf-8") as f:
            return float(json.load(f).get("fee", 10))
    except Exception:
        return 10.0


@router.get("/admin/drivers/day-summary")
def day_summary(
    date: str | None = Query(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    try:
        day = _date.fromisoformat(date) if date else (datetime.utcnow() + SGT).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    start = datetime(day.year, day.month, day.day) - SGT
    end = start + timedelta(days=1)
    fee = _fee()

    jobs = (
        db.query(DriverJob)
        .filter(or_(DriverJob.delivery_date == day.isoformat(),
                    (DriverJob.delivered_at >= start) & (DriverJob.delivered_at < end)))
        .all()
    )
    names = {d.id: d.name for d in db.query(Driver).all()}
    per = {}
    for j in jobs:
        r = per.setdefault(j.driver_id, {"driver_id": j.driver_id, "name": names.get(j.driver_id, f"Driver {j.driver_id}"),
                                         "total": 0, "assigned": 0, "picked_up": 0, "held": 0, "failed": 0,
                                         "scheduled_delivered": 0, "_done": set()})
        if j.delivery_date == day.isoformat():
            r["total"] += 1
            if j.status == "assigned": r["assigned"] += 1
            elif j.status == "picked_up": r["picked_up"] += 1
            elif j.status in ("on_hold", "returned"): r["held"] += 1
            elif j.status == "failed": r["failed"] += 1
            elif j.status == "delivered": r["scheduled_delivered"] += 1
        if j.status == "delivered" and j.delivered_at and start <= j.delivered_at < end:
            r["_done"].add(_stop_key(db, j.order_sync_id) if j.order_sync_id else ("j", j.id))

    drivers, done_all = [], set()
    for r in per.values():
        done = r.pop("_done")
        done_all |= done
        r["delivered"] = len(done)
        r["fee"] = r["delivered"] * fee
        r["progress"] = round(r["scheduled_delivered"] * 100 / r["total"]) if r["total"] else None
        drivers.append(r)
    drivers.sort(key=lambda r: (-r["delivered"], r["name"].lower()))
    keys = ("total", "assigned", "picked_up", "held", "failed", "scheduled_delivered")
    totals = {k: sum(r[k] for r in drivers) for k in keys}
    totals["delivered"] = len(done_all)
    totals["fee"] = totals["delivered"] * fee
    totals["progress"] = round(totals["scheduled_delivered"] * 100 / totals["total"]) if totals["total"] else None
    return {"date": day.isoformat(), "fee_per_delivery": fee, "drivers": drivers, "totals": totals}
