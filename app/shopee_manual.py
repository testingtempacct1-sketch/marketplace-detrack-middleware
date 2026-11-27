"""Shopee orders sent from the Seller Centre browser extension ("Send to Zen Zu Fu").

The extension reads one order page in the seller's own logged-in Chrome, the
seller checks a preview, and on Confirm it posts here. Orders go through the
same pipeline as every other channel (label, print queue, driver app), with
source "shopee" and the Shopee order number as source_order_id, so a second
click on the same order is refused as a duplicate.
"""
import logging
import re
from datetime import date

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session

from app.admin_security import require_admin_key
from app.database import get_db
from app.models import OrderSync

logger = logging.getLogger(__name__)
router = APIRouter()

ORDER_SN_RE = re.compile(r"^[0-9A-Z]{10,20}$")


def _find(db: Session, order_sn: str):
    return (
        db.query(OrderSync)
        .filter(OrderSync.source == "shopee", OrderSync.source_order_id == order_sn)
        .first()
    )


def _summary(o) -> dict:
    return {
        "order_sync_id": o.id,
        "detrack_do_number": o.detrack_do_number,
        "sync_status": o.sync_status,
        "delivery_status": o.delivery_status,
        "delivery_date": o.delivery_date,
    }


def _clean_order_sn(raw: str) -> str:
    sn = re.sub(r"\s+", "", str(raw or "")).upper()
    if not ORDER_SN_RE.match(sn):
        raise HTTPException(status_code=400, detail="Invalid Shopee order number.")
    return sn


@router.get("/orders/shopee-manual/{order_sn}")
def shopee_manual_exists(
    order_sn: str,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    sn = _clean_order_sn(order_sn)
    o = _find(db, sn)
    return {"exists": bool(o), **(_summary(o) if o else {})}


@router.post("/orders/shopee-manual")
def create_shopee_manual_order(
    order_sn: str = Body(...),
    customer_name: str = Body(...),
    phone: str = Body(...),
    address: str = Body(...),
    postal_code: str = Body(...),
    delivery_date: str = Body(default=""),
    slot: str = Body(default=""),
    items: list = Body(...),
    note: str = Body(default=""),
    order_value: float | None = Body(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    from app.schemas import StandardOrder, StandardOrderItem
    from app.sync_service import create_order_and_send_to_detrack

    sn = _clean_order_sn(order_sn)
    name = (customer_name or "").strip()
    addr = " ".join((address or "").split())
    digits = re.sub(r"\D", "", phone or "")
    postal = re.sub(r"\D", "", postal_code or "")

    problems = []
    for label, value in (("name", name), ("phone", phone), ("address", address)):
        if "*" in (value or ""):
            problems.append(f"{label} is masked by Shopee")
    if not name:
        problems.append("name is empty")
    if len(digits) == 10 and digits.startswith("65"):
        digits = digits[2:]
    if len(digits) < 8:
        problems.append("phone number is incomplete")
    if not addr:
        problems.append("address is empty")
    if len(postal) != 6:
        problems.append("postal code must be 6 digits")
    if delivery_date:
        try:
            date.fromisoformat(delivery_date)
        except ValueError:
            problems.append("delivery date must be YYYY-MM-DD")

    clean_items = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        iname = " ".join(str(it.get("name") or "").split())
        try:
            qty = int(it.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 0
        if not iname or qty < 1:
            problems.append("an item has no name or quantity")
            continue
        clean_items.append(StandardOrderItem(name=iname[:200], quantity=qty, sku=(it.get("sku") or None)))
    if not clean_items:
        problems.append("no items")

    if problems:
        raise HTTPException(status_code=400, detail="; ".join(problems))

    existing = _find(db, sn)
    if existing:
        return {"created": False, "duplicate": True, "message": "Already sent.", **_summary(existing)}

    remarks = [f"Shopee Order ID:{sn}"]
    if slot.strip():
        remarks.append(f"Slot: {slot.strip()}")
    if note.strip():
        remarks.append(note.strip())

    order = StandardOrder(
        source="shopee",
        source_order_id=sn,
        source_order_name=sn,
        customer_name=name,
        phone=digits,
        address=addr,
        postal_code=postal,
        items=clean_items,
        remarks=" | ".join(remarks),
        delivery_date=delivery_date or None,
        order_value=order_value,
    )
    result = create_order_and_send_to_detrack(db, order)
    logger.info(f"[ShopeeManual] {sn}: {result.get('message')} (order {result.get('order_sync_id')})")
    o = _find(db, sn)
    return {
        "created": bool(result.get("created")),
        "duplicate": not result.get("created"),
        "message": result.get("message"),
        **(_summary(o) if o else {}),
    }
