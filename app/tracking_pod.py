"""Proof of delivery on the customer tracking page.

The photo is served only through the order's own tracking link (/track/<token>/photo),
so it never needs the admin key and never exposes another order's photo.
"""
import html
import os
from datetime import timedelta

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.database import SessionLocal
from app.models import DriverJob, TrackingToken

router = APIRouter()
SGT = timedelta(hours=8)


def _pod_dir():
    from app.driver_api import POD_DIR
    return POD_DIR


def _photo_path(job):
    url = job.pod_photo_url or ""
    if not url.startswith("pod/"):
        return None
    name = url[4:]
    if "/" in name or "\\" in name or not name.endswith(".jpg"):
        return None
    path = os.path.join(_pod_dir(), name)
    return path if os.path.exists(path) else None


def _delivered_job(db, order_sync_id):
    return (
        db.query(DriverJob)
        .filter(DriverJob.order_sync_id == order_sync_id, DriverJob.status == "delivered")
        .order_by(DriverJob.delivered_at.desc())
        .first()
    )


def pod_info(db, order):
    """What to show for a delivered order, or None."""
    if not order or order.delivery_status != "completed":
        return None
    job = _delivered_job(db, order.id)
    if not job:
        return None
    when = (job.delivered_at + SGT).strftime("%-d %b %Y, %-I:%M %p") if job.delivered_at else ""
    return {"when": when, "received_by": (job.received_by or "").strip(), "has_photo": bool(_photo_path(job))}


def pod_html(pod, token):
    if not pod:
        return ""
    parts = ['<div class="info" style="padding-bottom:0"><div class="info-card">',
             '<div class="info-label">Proof of delivery</div>']
    if pod["when"]:
        parts.append(f'<div class="info-value">Delivered on {html.escape(pod["when"])}</div>')
    if pod["received_by"]:
        parts.append(f'<div class="info-value" style="margin-top:4px">Received by: {html.escape(pod["received_by"])}</div>')
    if pod["has_photo"]:
        src = f"/track/{html.escape(token)}/photo"
        parts.append(f'<a href="{src}" target="_blank" rel="noopener"><img src="{src}" alt="Delivery photo" '
                     'style="display:block;width:100%;max-height:480px;object-fit:contain;margin-top:12px;'
                     'border-radius:8px;background:#f0f0ec" loading="lazy"></a>'
                     '<div style="font-size:12px;color:#666;margin-top:6px">Tap the photo to enlarge.</div>')
    parts.append("</div></div>")
    return "".join(parts)


@router.get("/track/{token}/photo")
def tracking_photo(token: str):
    db = SessionLocal()
    try:
        t = db.query(TrackingToken).filter(TrackingToken.token == token).first()
        job = _delivered_job(db, t.order_sync_id) if t else None
        path = _photo_path(job) if job else None
        if not path:
            raise HTTPException(status_code=404, detail="Photo not available")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
    finally:
        db.close()
