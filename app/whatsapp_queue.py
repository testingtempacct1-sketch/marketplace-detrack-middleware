"""WhatsApp send queue for tracking links (one tap per order, no WhatsApp API).

The dashboard lists orders that are out for delivery and have a tracking link.
Clicking "Open WhatsApp" opens the customer's chat with the message typed in;
the dashboard then records the send here so nobody gets the link twice.
"""
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.admin_security import require_admin_key
from app.database import get_db
from app.models import OrderSync

router = APIRouter()


def _sgt_midnight_utc() -> datetime:
    now_sgt = datetime.utcnow() + timedelta(hours=8)
    return datetime(now_sgt.year, now_sgt.month, now_sgt.day) - timedelta(hours=8)


def _row(o: OrderSync) -> dict:
    return {
        "id": o.id,
        "detrack_do_number": o.detrack_do_number,
        "source": o.source,
        "source_order_id": o.source_order_id,
        "shopify_order_name": o.shopify_order_name,
        "remarks": o.remarks,
        "customer_name": o.customer_name,
        "phone": o.phone,
        "delivery_date": o.delivery_date,
        "delivery_status": o.delivery_status,
        "assigned_driver": o.assigned_driver,
        "tracking_link": o.tracking_link,
        "whatsapp_sent_at": (o.whatsapp_sent_at.isoformat() + "Z") if o.whatsapp_sent_at else None,
    }


@router.get("/whatsapp-queue")
def whatsapp_queue(_: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    since = _sgt_midnight_utc()
    rows = (
        db.query(OrderSync)
        .filter(
            OrderSync.tracking_link.isnot(None),
            OrderSync.sync_status.notin_(["cancelled", "archived"]),
            or_(
                OrderSync.delivery_status == "out_for_delivery",
                OrderSync.whatsapp_sent_at >= since,
            ),
        )
        .order_by(OrderSync.id.asc())
        .limit(300)
        .all()
    )
    data = [_row(o) for o in rows]
    data.sort(key=lambda r: (r["whatsapp_sent_at"] is not None, r["id"]))
    return {"data": data, "pending": sum(1 for r in data if not r["whatsapp_sent_at"])}


@router.post("/orders/{order_sync_id}/whatsapp-sent")
def mark_whatsapp_sent(
    order_sync_id: int,
    undo: bool = False,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    o = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Order not found")
    o.whatsapp_sent_at = None if undo else datetime.utcnow()
    db.commit()
    return {"success": True, **_row(o)}
