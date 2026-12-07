import logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
import json
import logging
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from app.admin_security import require_admin_key
from app.detrack_webhook_security import require_detrack_webhook_key
from app.config import settings
from app.connectors.shopify import (
    mock_shopify_order_to_standard,
    shopify_order_to_standard,
)
from app.connectors.shopee import mock_shopee_order_to_standard
from app.connectors.tiktok_shop import tiktok_order_to_standard
from app.database import Base, engine, get_db
from app.schemas import StandardOrder
from app.sync_service import (
    create_or_get_order_sync,
    create_order_and_send_to_detrack,
    list_recent_order_syncs,
    retry_failed_detrack_sync,
    update_delivery_status_from_detrack,
    handle_shopify_order_cancelled,
    cancel_shopee_detrack_job,
    _order_sync_to_dict,
)
from app.webhook_security import verify_shopify_hmac
from app.db_maintenance import ensure_order_sync_schema
from app.scheduler import start_scheduler, stop_scheduler
from app.shopify_admin_client import (
    ShopifyAdminAPIError,
    build_shopify_fulfilment_dry_run,
    create_shopify_fulfilment,
    get_shopify_fulfilment_plan,
    get_shopify_order_by_id,
)
from app.models import OrderSync, OrderSyncLog, PrintQueue


Base.metadata.create_all(bind=engine)
ensure_order_sync_schema()


app = FastAPI(title=settings.app_name)


@app.on_event("startup")
def on_startup():
    start_scheduler()
    # Set up Telegram bot webhook
    try:
        from app.telegram_bot import setup_webhook
        import asyncio
        asyncio.create_task(setup_webhook()) if hasattr(asyncio, 'get_running_loop') else None
        logging.info("[TelegramBot] Webhook setup scheduled")
    except Exception as e:
        logging.warning(f"[TelegramBot] Failed to setup webhook: {e}")


@app.on_event("shutdown")
def on_shutdown():
    stop_scheduler()


@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    # DB connectivity check
    db_ok = False
    db_error = None
    try:
        from sqlalchemy import text
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception as exc:
        db_error = str(exc)

    # Detrack API reachability check
    detrack_ok = False
    detrack_error = None
    try:
        if not settings.use_detrack:
            detrack_ok = True
        else:
            import requests as req
            response = req.get(
                settings.detrack_base_url,
                headers={"X-API-Key": settings.detrack_api_key},
                params={"limit": 1},
                timeout=5,
            )
            detrack_ok = response.status_code < 500
    except Exception as exc:
        detrack_error = str(exc)

    # Failed order counts
    failed_count = 0
    permanent_count = 0
    try:
        failed_count = (
            db.query(OrderSync)
            .filter(OrderSync.sync_status == "detrack_failed")
            .count()
        )
        permanent_count = (
            db.query(OrderSync)
            .filter(OrderSync.sync_status == "detrack_failed_permanent")
            .count()
        )
    except Exception:
        pass

    # SSL certificate expiry check
    ssl_ok = False
    ssl_days_remaining = None
    ssl_error = None
    try:
        import subprocess
        import re
        result = subprocess.run(
            ["certbot", "certificates"],
            capture_output=True, text=True, timeout=10
        )
        match = re.search(r"VALID: (\d+) days", result.stdout)
        if match:
            ssl_days_remaining = int(match.group(1))
            ssl_ok = ssl_days_remaining > 14
        else:
            ssl_error = "Could not parse certificate expiry"
    except Exception as exc:
        ssl_error = str(exc)

    overall = "ok" if db_ok and detrack_ok and ssl_ok else "degraded"

    return {
        "status": overall,
        "service": settings.app_name,
        "checks": {
            "database": {"ok": db_ok, "error": db_error},
            "detrack_api": {"ok": detrack_ok, "error": detrack_error, "disabled": not settings.use_detrack},
            "ssl_certificate": {
                "ok": ssl_ok,
                "days_remaining": ssl_days_remaining,
                "error": ssl_error,
            },
        },
        "detrack_failed_pending_retry": failed_count,
        "detrack_failed_permanent": permanent_count,
    }


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    html_path = Path(__file__).parent / "templates" / "dashboard.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/orders/search")
def search_orders(
    q: str | None = Query(default=None, description="Search by customer name, order ref, or DO number"),
    date: str | None = Query(default=None, description="Filter by delivery date (YYYY-MM-DD)"),
    source: str | None = Query(default=None, description="Filter by source (shopify, tiktok_shop, shopee)"),
    status: str | None = Query(default=None, description="Filter by sync_status"),
    delivery_status: str | None = Query(default=None, description="Filter by delivery_status"),
    driver: str | None = Query(default=None, description="Filter by assigned driver"),
    limit: int = Query(default=50, ge=1, le=200),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    query = db.query(OrderSync)

    if q:
        search = f"%{q}%"
        query = query.filter(
            (OrderSync.customer_name.ilike(search))
            | (OrderSync.source_order_id.ilike(search))
            | (OrderSync.detrack_do_number.ilike(search))
            | (OrderSync.shopify_order_name.ilike(search))
            | (OrderSync.remarks.ilike(search))
            | (OrderSync.phone.ilike(search))
            | _phone_digits_match(q)
        )

    if date:
        query = query.filter(OrderSync.delivery_date == date)

    if source:
        query = query.filter(OrderSync.source.ilike(f"%{source}%"))

    if status:
        query = query.filter(OrderSync.sync_status == status)
    if delivery_status:
        query = query.filter(OrderSync.delivery_status == delivery_status)

    if driver:
        query = query.filter(OrderSync.assigned_driver == driver)
    records = query.order_by(OrderSync.id.desc()).limit(limit).all()

    return {
        "count": len(records),
        "filters": {"q": q, "date": date, "source": source, "status": status},
        "orders": [_order_sync_to_dict(r) for r in records],
    }


@app.get("/orders/stats")
def order_stats(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Returns order counts broken down by source and sync_status."""
    from sqlalchemy import func

    rows = (
        db.query(OrderSync.source, OrderSync.sync_status, func.count(OrderSync.id))
        .group_by(OrderSync.source, OrderSync.sync_status)
        .all()
    )

    # Build breakdown by source
    by_source = {}
    total_by_status = {}

    for source, status, count in rows:
        source = source or "unknown"
        if source not in by_source:
            by_source[source] = {"total": 0}
        by_source[source][status] = count
        by_source[source]["total"] += count
        total_by_status[status] = total_by_status.get(status, 0) + count

    from datetime import datetime, timezone, timedelta
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    today_rows = (
        db.query(OrderSync.delivery_status, func.count(OrderSync.id))
        .filter(OrderSync.delivery_date == today)
        .filter(OrderSync.sync_status != "archived")
        .group_by(OrderSync.delivery_status)
        .all()
    )
    today_counts = {(ds or "none"): n for ds, n in today_rows}
    return {
        "by_source": by_source,
        "by_status": total_by_status,
        "total": sum(total_by_status.values()),
        "today": {
            "date": today,
            "total": sum(today_counts.values()),
            "by_delivery_status": today_counts,
        },
    }


@app.get("/orders/recent")
def recent_orders(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    from sqlalchemy import func
    total = db.query(func.count(OrderSync.id)).scalar()
    orders = list_recent_order_syncs(db, limit=limit, offset=offset)
    return {
        "count": len(orders),
        "total": total,
        "limit": limit,
        "offset": offset,
        "orders": orders,
    }


@app.get("/orders/failed")
def failed_orders(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """List all orders that have permanently failed and need manual intervention."""
    records = (
        db.query(OrderSync)
        .filter(
            OrderSync.sync_status.in_(
                ["detrack_failed", "detrack_failed_permanent"]
            )
        )
        .order_by(OrderSync.id.desc())
        .all()
    )

    return {
        "count": len(records),
        "orders": [
            {
                "id": r.id,
                "source": r.source,
                "source_order_id": r.source_order_id,
                "customer_name": r.customer_name,
                "detrack_do_number": r.detrack_do_number,
                "sync_status": r.sync_status,
                "retry_count": r.retry_count,
                "last_retry_at": r.last_retry_at.isoformat() if r.last_retry_at else None,
                "next_retry_at": r.next_retry_at.isoformat() if r.next_retry_at else None,
                "error_message": r.error_message,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in records
        ],
    }


@app.get("/orders/drivers")
def get_drivers(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get list of unique driver names."""
    from sqlalchemy import distinct
    drivers = db.query(distinct(OrderSync.assigned_driver)).filter(
        OrderSync.assigned_driver.isnot(None)
    ).order_by(OrderSync.assigned_driver).all()
    return {"drivers": [d[0] for d in drivers]}


@app.get("/vehicles/{driver_name}/jobs")
def get_driver_jobs_map(
    driver_name: str,
    date: str | None = Query(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get today's jobs for a specific driver — merges Detrack + internal DB."""
    import requests as req
    from datetime import datetime, timezone, timedelta
    from app.models import Driver, DriverJob
    sgt = timezone(timedelta(hours=8))
    today = date or datetime.now(sgt).strftime('%Y-%m-%d')
    result = []

    # 1. Try Detrack first
    try:
        if not settings.use_detrack:
            raise RuntimeError("Detrack disabled")
        response = req.get(
            'https://app.detrack.com/api/v2/dn/jobs',
            headers={'X-API-Key': settings.detrack_api_key},
            params={'date': today, 'assign_to': driver_name, 'page_size': 50},
            timeout=10,
        )
        jobs = response.json().get('data', [])
        for j in jobs:
            result.append({
                'id': j.get('id'),
                'do_number': j.get('do_number'),
                'address': j.get('address'),
                'postal_code': j.get('postal_code'),
                'customer': j.get('deliver_to_collect_from'),
                'status': j.get('tracking_status_code'),
                'pod_lat': j.get('pod_lat'),
                'pod_lng': j.get('pod_lng'),
                'tracking_link': j.get('tracking_link'),
                'head_to_delivery_at': j.get('head_to_delivery_at'),
                'items_count': j.get('items_count'),
                'source': 'detrack',
            })
    except Exception as e:
        if settings.use_detrack:
            logging.warning(f"[DriverJobs] Detrack fetch failed: {e}")

    # 2. Also fetch from internal DB
    try:
        from sqlalchemy import or_
        _d0 = datetime.strptime(today, "%Y-%m-%d")
        _day_start = _d0 - timedelta(hours=8)          # SGT midnight in UTC
        _day_end = _day_start + timedelta(days=1)
        driver = db.query(Driver).filter(Driver.name == driver_name).first()
        if driver:
            driver_jobs = (
                db.query(DriverJob)
                .join(OrderSync, DriverJob.order_sync_id == OrderSync.id)
                .filter(
                    DriverJob.driver_id == driver.id,
                    # GAPFIX-1: also jobs scanned/delivered today (overdue or re-dated orders)
                    or_(
                        OrderSync.delivery_date == today,
                        DriverJob.picked_up_at.between(_day_start, _day_end),
                        DriverJob.delivered_at.between(_day_start, _day_end),
                    ),
                )
                .all()
            )
            existing_dos = {j['do_number'] for j in result}
            for dj in driver_jobs:
                order = db.query(OrderSync).filter(OrderSync.id == dj.order_sync_id).first()
                if not order or order.detrack_do_number in existing_dos:
                    continue
                status_map = {
                    'assigned': 'info_recv',
                    'picked_up': 'out_for_delivery',
                    'delivered': 'completed',
                    'failed': 'failed',
                    'on_hold': 'on_hold',
                    'returned': 'returned',
                }
                result.append({
                    'id': dj.id,
                    'do_number': order.detrack_do_number,
                    'address': order.address,
                    'postal_code': order.postal_code,
                    'customer': order.customer_name,
                    'status': status_map.get(dj.status, dj.status),
                    'pod_lat': float(dj.delivered_lat) if dj.delivered_lat else None,
                    'pod_lng': float(dj.delivered_lng) if dj.delivered_lng else None,
                    'tracking_link': order.tracking_link,
                    'head_to_delivery_at': None,
                    'items_count': None,
                    'source': 'app',
                })
    except Exception as e:
        logging.warning(f"[DriverJobs] Internal DB fetch failed: {e}")

    return {"driver": driver_name, "date": today, "jobs": result}


@app.get("/vehicles/locations")
def get_vehicle_locations(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get all driver locations — merges Detrack + internal app drivers."""
    import requests as req
    from app.models import Driver, DriverLocation
    from sqlalchemy import func

    data = []
    detrack_names = set()

    # 1. Fetch from Detrack
    try:
        if not settings.use_detrack:
            raise RuntimeError("Detrack disabled")
        response = req.get(
            "https://app.detrack.com/api/v2/vehicles",
            headers={"X-API-Key": settings.detrack_api_key},
            timeout=10,
        )
        detrack_data = response.json().get("data", [])
        for v in detrack_data:
            data.append({
                "name": v.get("name"),
                "detrack_id": v.get("detrack_id"),
                "lat": v.get("lat"),
                "lng": v.get("lng"),
                "speed": v.get("speed", 0),
                "address": v.get("address"),
                "tracked_at": v.get("tracked_at"),
                "no_gps": v.get("no_gps"),
                "source": "detrack",
            })
            detrack_names.add((v.get("name") or "").lower())
    except Exception as e:
        if settings.use_detrack:
            logging.warning(f"[Vehicles] Detrack fetch failed: {e}")

    # 2. Fetch from internal DB (app drivers not in Detrack)
    try:
        latest = (
            db.query(
                DriverLocation.driver_id,
                func.max(DriverLocation.tracked_at).label("latest")
            )
            .group_by(DriverLocation.driver_id)
            .subquery()
        )
        locations = (
            db.query(DriverLocation, Driver)
            .join(latest, (DriverLocation.driver_id == latest.c.driver_id) & (DriverLocation.tracked_at == latest.c.latest))
            .join(Driver, Driver.id == DriverLocation.driver_id)
            .filter(Driver.is_active == "true")
            .all()
        )
        from app.models import DriverSession as _DS
        from datetime import datetime as _dt
        _active = {s.driver_id for s in db.query(_DS).filter(_DS.expires_at > _dt.utcnow()).all()}
        for loc, driver in locations:
            if driver.name.lower() not in detrack_names:
                data.append({
                    "name": driver.name,
                    "detrack_id": str(driver.id),
                    "lat": float(loc.lat) if loc.lat else None,
                    "lng": float(loc.lng) if loc.lng else None,
                    "speed": round(max(float(loc.speed), 0) * 3.6) if loc.speed else 0,
                    "address": None,
                    "tracked_at": (loc.tracked_at.isoformat() + "Z") if loc.tracked_at else None,
                    "no_gps": loc.lat is None,
                    "source": "app",
                    "logged_in": driver.id in _active,
                })
    except Exception as e:
        logging.warning(f"[Vehicles] Internal DB fetch failed: {e}")

    return {"data": data}


@app.get("/printnode/status")
def get_printnode_status(
    _: bool = Depends(require_admin_key),
):
    """Get PrintNode printer and computer status."""
    from app.printnode_client import get_printer_info
    try:
        printer = get_printer_info()
        if not printer:
            return {"printer": None, "computer": None, "error": "Printer not found"}
        return {
            "printer": {
                "name": printer.get("name"),
                "state": printer.get("state"),
            },
            "computer": {
                "name": printer.get("computer", {}).get("name"),
                "state": printer.get("computer", {}).get("state"),
            }
        }
    except Exception as e:
        return {"printer": None, "computer": None, "error": str(e)}


@app.get("/analytics/top-customers")
def get_top_customers(
    limit: int = Query(default=10, ge=1, le=50),
    source: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get top customers by order count."""
    from sqlalchemy import func
    query = db.query(
        OrderSync.customer_name,
        func.count(OrderSync.id).label("order_count"),
        func.sum(OrderSync.order_value).label("total_spent"),
        func.min(OrderSync.delivery_date).label("first_order"),
        func.max(OrderSync.delivery_date).label("last_order"),
    ).filter(
        OrderSync.customer_name.isnot(None),
        OrderSync.delivery_status == "completed",
        OrderSync.source.in_(["tiktok_shop", "shopify", "shopee", "whatsapp"]),
    )
    if source:
        query = query.filter(OrderSync.source == source)
    if date_from:
        query = query.filter(OrderSync.delivery_date >= date_from)
    if date_to:
        query = query.filter(OrderSync.delivery_date <= date_to)
    results = (
        query.group_by(OrderSync.customer_name)
        .order_by(func.sum(OrderSync.order_value).desc().nullslast())
        .limit(limit)
        .all()
    )
    return {
        "customers": [
            {
                "customer_name": r.customer_name,
                "order_count": r.order_count,
                "total_spent": float(r.total_spent) if r.total_spent else 0,
                "first_order": r.first_order,
                "last_order": r.last_order,
            }
            for r in results
        ]
    }


@app.get("/orders/failed-prints")
def get_failed_prints(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get orders with failed label prints."""
    from app.sync_service import _order_sync_to_dict
    orders = (
        db.query(OrderSync)
        .filter(OrderSync.label_printed == "failed")
        .order_by(OrderSync.id.desc())
        .limit(50)
        .all()
    )
    return {"count": len(orders), "orders": [_order_sync_to_dict(o) for o in orders]}


@app.post("/orders/{order_sync_id}/cancel-print")
def cancel_print_retry(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Cancel print retry for an order."""
    from datetime import datetime
    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    order.label_printed = "skipped"
    order.updated_at = datetime.utcnow()
    db.commit()
    from app.print_queue_client import cancel_pending_for_order
    cancelled_jobs = cancel_pending_for_order(db, order.id)
    return {"cancelled": True, "order_sync_id": order_sync_id, "queued_labels_cancelled": cancelled_jobs}


@app.get("/orders/{order_sync_id}")
def get_order_by_id(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get a single order by ID."""
    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return _order_sync_to_dict(order)


@app.get("/orders/{order_sync_id}/label")
def preview_order_label(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Preview the shipping label PDF for a specific order in the browser."""
    from app.label_generator import generate_label_pdf
    import json

    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    # Parse items with duplicate merging
    import re as _re
    items = []
    if order.items_json:
        try:
            raw_items = json.loads(order.items_json)
            merged = {}
            for item in raw_items:
                name = item.get("name") or "Item"
                name = _re.sub("【[^】]*】", "", name).strip()
                name = _re.sub("\\[[^\\]]*\\]\\s*$", "", name).strip()
                key = item.get("sku") or name
                qty = item.get("quantity") or 1
                if key in merged:
                    merged[key]["quantity"] += qty
                else:
                    merged[key] = {"description": name, "quantity": qty}
            items = list(merged.values())
        except Exception:
            items = [{"description": "Order items", "quantity": 1}]
    pdf_bytes = generate_label_pdf(
        do_number=order.detrack_do_number or "",
        source=order.source or "shopify",
        customer_name=order.customer_name or "",
        phone=order.phone or "",
        address=order.address or "",
        postal_code=order.postal_code,
        items=items,
        remarks=order.remarks,
        delivery_date=order.delivery_date,
    )

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename=label-{order.detrack_do_number or order_sync_id}.pdf"
        },
    )


@app.get("/admin/label/test")
def preview_test_label(
    _: bool = Depends(require_admin_key),
):
    """Generate and preview a sample shipping label with dummy data."""
    from app.label_generator import generate_label_pdf
    from datetime import datetime
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Asia/Singapore")).strftime("%Y-%m-%d")

    pdf_bytes = generate_label_pdf(
        do_number="ZF-SH-1352",
        source="shopify",
        customer_name="John Tan Wei Ming",
        phone="+65 91234567",
        address="123 Tampines Street 45, #08-12",
        postal_code="529538",
        items=[
            {"description": "Black Thorn 黑刺 Durian 1500g", "quantity": 1},
            {"description": "Mao Shan Wang 猫山王 400g", "quantity": 2},
        ],
        remarks="Please call before delivery. Leave at door if no answer.",
        delivery_date=today,
    )

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": "inline; filename=test-label.pdf"
        },
    )


@app.put("/orders/{order_sync_id}")
def update_order(
    order_sync_id: int,
    customer_name: str | None = Body(default=None),
    phone: str | None = Body(default=None),
    address: str | None = Body(default=None),
    postal_code: str | None = Body(default=None),
    remarks: str | None = Body(default=None),
    delivery_date: str | None = Body(default=None),
    delivery_time: str | None = Body(default=None),
    is_self_pickup: bool | None = Body(default=None),
    items_json: str | None = Body(default=None),
    sync_to_detrack: bool = Body(default=True),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Update order details and optionally sync changes to Detrack."""
    from app.detrack_client import DetrackAPIError
    from datetime import datetime
    import requests as req

    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    # Track what changed
    changes = []

    if customer_name is not None and customer_name != order.customer_name:
        order.customer_name = customer_name
        changes.append("customer_name")

    if phone is not None and phone != order.phone:
        order.phone = phone
        changes.append("phone")

    if address is not None and address != order.address:
        order.address = address
        changes.append("address")

    if postal_code is not None and postal_code != order.postal_code:
        order.postal_code = postal_code
        changes.append("postal_code")

    if remarks is not None and remarks != order.remarks:
        order.remarks = remarks
        changes.append("remarks")

    if delivery_date is not None and delivery_date != order.delivery_date:
        order.delivery_date = delivery_date
        changes.append("delivery_date")
    if delivery_time is not None and delivery_time != order.delivery_time:
        order.delivery_time = delivery_time
        changes.append("delivery_time")
    if is_self_pickup is not None and is_self_pickup != bool(order.is_self_pickup):
        order.is_self_pickup = is_self_pickup
        changes.append("is_self_pickup")

    if items_json is not None and items_json != order.items_json:
        order.items_json = items_json
        changes.append("items")

    if not changes:
        return {
            "updated": False,
            "message": "No changes detected.",
            "order_sync_id": order_sync_id,
        }

    order.updated_at = datetime.utcnow()

    # Sync changes to Detrack if job exists
    detrack_sync_result = None
    if sync_to_detrack and order.detrack_job_id:
        try:
            import json
            items = []
            if order.items_json:
                try:
                    raw_items = json.loads(order.items_json)
                    items = [
                        {
                            "description": item.get("name") or "Item",
                            "quantity": item.get("quantity") or 1,
                            "sku": item.get("sku"),
                        }
                        for item in raw_items
                    ]
                except Exception:
                    pass

            payload = {
                "data": {
                    "deliver_to": order.customer_name,
                    "deliver_to_collect_from": order.customer_name,
                    "phone_number": order.phone,
                    "address": order.address,
                    "postal_code": order.postal_code,
                    "instructions": order.remarks or "",
                    "date": order.delivery_date,
                }
            }

            if items:
                payload["data"]["items"] = items

            response = req.put(
                f"{settings.detrack_base_url}/{order.detrack_job_id}",
                headers={
                    "Content-Type": "application/json",
                    "X-API-Key": settings.detrack_api_key,
                },
                json=payload,
                timeout=10,
            )
            detrack_sync_result = {
                "synced": response.status_code < 400,
                "status_code": response.status_code,
            }
        except Exception as exc:
            detrack_sync_result = {"synced": False, "error": str(exc)}

    db.commit()
    db.refresh(order)

    return {
        "updated": True,
        "message": f"Order updated. Changed: {', '.join(changes)}",
        "order_sync_id": order_sync_id,
        "changes": changes,
        "detrack_sync": detrack_sync_result,
    }


@app.post("/orders/{order_sync_id}/reprint")
def reprint_order_label(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Manually reprint the shipping label for an order."""
    from app.printnode_client import print_shipping_label
    from datetime import datetime

    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    result = print_shipping_label(order)

    if result.get("printed"):
        order.label_printed = ("queued" if result.get("queued") else "printed")
        order.label_print_error = None
    else:
        order.label_printed = "failed"
        order.label_print_error = result.get("reason", "Unknown error")
        try:
            from app.telegram_client import send_print_failure_alert
            send_print_failure_alert(
                order_sync_id=order.id,
                source=order.source,
                source_order_id=order.source_order_id,
                detrack_do_number=order.detrack_do_number,
                error=result.get("reason", "Unknown error"),
            )
        except Exception as tel_exc:
            logging.warning(f"[Reprint] Telegram alert failed: {tel_exc}")

    order.updated_at = datetime.utcnow()
    db.commit()

    return {
        "reprinted": result.get("printed", False),
        "order_sync_id": order_sync_id,
        "detrack_do_number": order.detrack_do_number,
        "result": result,
    }


@app.get("/orders/{order_sync_id}/logs")
def get_order_logs(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    logs = (
        db.query(OrderSyncLog)
        .filter(OrderSyncLog.order_sync_id == order_sync_id)
        .order_by(OrderSyncLog.created_at.asc())
        .all()
    )

    # Fetch POD details from Detrack if available
    pod = {}
    if order.detrack_job_id:
        try:
            from app.detrack_client import get_detrack_job
            job = get_detrack_job(order.detrack_job_id)
            if job:
                pod = {
                    "pod_time": job.get("pod_time"),
                    "received_by": job.get("received_by_sent_by"),
                    "signature_url": job.get("signature_file_url"),
                    "photos": [job.get(f"photo_{i}_file_url") for i in range(1, 11) if job.get(f"photo_{i}_file_url")],
                    "note": job.get("note"),
                    "reason": job.get("reason"),
                }
        except Exception:
            pass

    if not pod:
        try:
            from app.models import DriverJob
            dj = (
                db.query(DriverJob)
                .filter(DriverJob.order_sync_id == order.id, DriverJob.status == "delivered")
                .order_by(DriverJob.id.desc())
                .first()
            )
            if dj:
                photos = []
                if dj.pod_photo_url and dj.pod_photo_url.startswith("pod/"):
                    photos = [f"https://api.zenzufudurians.com.sg/{dj.pod_photo_url}?key={settings.admin_api_key}"]
                pod = {
                    "pod_time": dj.delivered_at.isoformat() if dj.delivered_at else None,
                    "received_by": dj.received_by,
                    "signature_url": None,
                    "photos": photos,
                    "note": None,
                    "reason": None,
                }
        except Exception:
            pass

    return {
        "order_sync_id": order_sync_id,
        "source_order_id": order.source_order_id,
        "customer_name": order.customer_name,
        "remarks": order.remarks,
        "pod": pod,
        "logs": [
            {
                "id": log.id,
                "log_type": log.log_type,
                "from_status": log.from_status,
                "to_status": log.to_status,
                "note": log.note,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in logs
        ],
    }


@app.get("/admin/shopify/orders/{shopify_order_id}")
def admin_get_shopify_order(
    shopify_order_id: str,
    _: bool = Depends(require_admin_key),
):
    try:
        order = get_shopify_order_by_id(shopify_order_id)
    except ShopifyAdminAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return {
        "found": True,
        "order": order,
    }


@app.get("/admin/shopify/orders/{shopify_order_id}/fulfilment-plan")
def admin_get_shopify_fulfilment_plan(
    shopify_order_id: str,
    _: bool = Depends(require_admin_key),
):
    try:
        plan = get_shopify_fulfilment_plan(shopify_order_id)
    except ShopifyAdminAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return plan


@app.post("/admin/shopify/orders/{shopify_order_id}/fulfilment-dry-run")
def admin_shopify_fulfilment_dry_run(
    shopify_order_id: str,
    tracking_number: str | None = Body(default=None),
    tracking_url: str | None = Body(default=None),
    notify_customer: bool = Body(default=False),
    _: bool = Depends(require_admin_key),
):
    try:
        result = build_shopify_fulfilment_dry_run(
            shopify_order_id=shopify_order_id,
            tracking_number=tracking_number,
            tracking_url=tracking_url,
            notify_customer=notify_customer,
        )
    except ShopifyAdminAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return result


@app.post("/admin/shopify/orders/{shopify_order_id}/fulfil")
def admin_shopify_fulfil_order(
    shopify_order_id: str,
    tracking_number: str | None = Body(default=None),
    tracking_url: str | None = Body(default=None),
    notify_customer: bool = Body(default=False),
    _: bool = Depends(require_admin_key),
):
    try:
        result = create_shopify_fulfilment(
            shopify_order_id=shopify_order_id,
            tracking_number=tracking_number,
            tracking_url=tracking_url,
            notify_customer=notify_customer,
        )
    except ShopifyAdminAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return result


@app.post("/admin/shopee/orders/{shopee_order_sn}/cancel-detrack")
def admin_cancel_shopee_detrack_job(
    shopee_order_sn: str,
    _: bool = Depends(require_admin_key),
):
    return cancel_shopee_detrack_job(shopee_order_sn)


@app.post("/admin/print-custom-label")
def print_custom_label(
    do_number: str = Body(...),
    source: str = Body(default="shopify"),
    customer_name: str = Body(...),
    phone: str = Body(default=""),
    address: str = Body(...),
    postal_code: str = Body(default=""),
    delivery_date: str = Body(default=""),
    items: list = Body(default=[]),
    remarks: str = Body(default=""),
    create_detrack_job: bool = Body(default=False),
    _: bool = Depends(require_admin_key),
):
    """Print a custom label without needing a Shopify order."""
    from app.label_generator import generate_label_pdf
    from app.printnode_client import print_label

    if not items:
        items = [{"name": "Order items", "quantity": 1}]

    pdf_bytes = generate_label_pdf(
        do_number=do_number,
        source=source,
        customer_name=customer_name,
        phone=phone,
        address=address,
        postal_code=postal_code or None,
        items=items,
        remarks=remarks or None,
        delivery_date=delivery_date or None,
    )

    print_result = print_label(pdf_bytes, title=f"Custom Label — {do_number}", do_number=do_number)

    # Send Telegram alert if print failed
    if not print_result.get("printed"):
        try:
            from app.telegram_client import send_print_failure_alert
            send_print_failure_alert(
                order_sync_id=0,
                source=source,
                source_order_id=do_number,
                detrack_do_number=do_number,
                error=print_result.get("reason", "Unknown error"),
            )
        except Exception as tel_exc:
            logging.warning(f"[CustomLabel] Telegram alert failed: {tel_exc}")

    # Always save to DB, optionally create Detrack job
    detrack_result = None

    # Only save as print_only if NOT creating a Detrack job
    if not create_detrack_job:
        try:
            from app.models import OrderSync
            from app.database import get_db as get_db_session
            import json as json_module

            db_gen = get_db_session()
            db = next(db_gen)
            try:
                items_json = json_module.dumps([
                    {"name": item.get("name", "Item"), "quantity": item.get("quantity", 1)}
                    for item in items
                ])
                order_sync = OrderSync(
                    source=source,
                    source_order_id=do_number,
                    shopify_order_id=None,
                    shopify_order_name=None,
                    customer_name=customer_name,
                    phone=phone,
                    address=address,
                    postal_code=postal_code or None,
                    items_json=items_json,
                    remarks=remarks or None,
                    delivery_date=delivery_date or None,
                    detrack_do_number=do_number,
                    detrack_job_id=None,
                    sync_status="print_only",
                    delivery_status="info_recv",
                    label_printed="printed" if print_result.get("printed") else "failed",
                    label_print_error=print_result.get("reason"),
                    retry_count=0,
                )
                db.add(order_sync)
                db.commit()
            finally:
                db.close()
        except Exception as db_exc:
            logging.warning(f"[CustomLabel] DB save failed: {db_exc}")

    if create_detrack_job:
        try:
            from app.detrack_client import create_detrack_job as create_job
            from app.schemas import StandardOrder, StandardOrderItem
            from app.mapper import map_standard_order_to_detrack
            from app.models import OrderSync
            from app.database import get_db as get_db_session
            from datetime import datetime
            import json as json_module

            std_items = [
                StandardOrderItem(
                    name=item.get("name", "Item"),
                    quantity=item.get("quantity", 1),
                )
                for item in items
            ]

            order = StandardOrder(
                source=source,
                source_order_id=do_number,
                source_order_name=do_number,
                customer_name=customer_name,
                phone=phone,
                address=address,
                postal_code=postal_code or None,
                items=std_items,
                remarks=remarks or None,
                delivery_date=delivery_date or None,
            )

            detrack_payload = map_standard_order_to_detrack(order)
            detrack_payload["data"]["do_number"] = do_number
            detrack_response = create_job(detrack_payload)
            job_id = detrack_response.get("data", {}).get("id")

            # Save to DB
            db_gen = get_db_session()
            db = next(db_gen)
            try:
                items_json = json_module.dumps([
                    {"name": item.name, "quantity": item.quantity}
                    for item in std_items
                ])
                order_sync = OrderSync(
                    source=source,
                    source_order_id=do_number,
                    shopify_order_id=None,
                    shopify_order_name=None,
                    customer_name=customer_name,
                    phone=phone,
                    address=address,
                    postal_code=postal_code or None,
                    items_json=items_json,
                    remarks=remarks or None,
                    delivery_date=delivery_date or None,
                    detrack_do_number=do_number,
                    detrack_job_id=job_id,
                    sync_status="sent_to_detrack",
                    delivery_status="created",
                    label_printed="printed" if print_result.get("printed") else "failed",
                    label_print_error=print_result.get("reason"),
                    retry_count=0,
                )
                db.add(order_sync)
                db.commit()
                # Update the print_only record if it was already saved
                existing = db.query(OrderSync).filter(
                    OrderSync.source_order_id == do_number,
                    OrderSync.sync_status == "print_only"
                ).first()
                if existing:
                    existing.sync_status = "sent_to_detrack"
                    existing.delivery_status = "created"
                    existing.detrack_job_id = job_id
                    db.commit()
                    detrack_result = {"created": True, "job_id": job_id, "order_sync_id": existing.id}
                else:
                    detrack_result = {"created": True, "job_id": job_id, "order_sync_id": order_sync.id}
            finally:
                db.close()
        except Exception as exc:
            detrack_result = {"created": False, "error": str(exc)}

    return {**print_result, "detrack_result": detrack_result}


@app.get("/admin/print-custom-label/preview")
def preview_custom_label(
    do_number: str = Query(...),
    source: str = Query(default="shopify"),
    customer_name: str = Query(...),
    phone: str = Query(default=""),
    address: str = Query(...),
    postal_code: str = Query(default=""),
    delivery_date: str = Query(default=""),
    remarks: str = Query(default=""),
    _: bool = Depends(require_admin_key),
):
    """Preview a custom label as PDF in browser."""
    from app.label_generator import generate_label_pdf

    pdf_bytes = generate_label_pdf(
        do_number=do_number,
        source=source,
        customer_name=customer_name,
        phone=phone,
        address=address,
        postal_code=postal_code or None,
        items=[{"description": "Order items", "quantity": 1}],
        remarks=remarks or None,
        delivery_date=delivery_date or None,
    )

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=custom-{do_number}.pdf"},
    )


# ── TIKTOK SHOP DIRECT INTEGRATION ───────────────────────────────

@app.get("/tiktok/oauth/start")
async def tiktok_oauth_start(shop: str = Query(default=""), _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    """Generate TikTok Shop OAuth URL. Add ?shop=<key> for an extra (label-only) shop."""
    _app_key, _state = settings.tiktok_app_key, "zenzufu"
    if shop:
        from app import tiktok_shops as _ts
        _row = _ts.get_shop(db, shop)
        if _row is None:
            return {"error": f"Unknown shop '{shop}'. Create it first with POST /admin/tiktok-shops."}
        _app_key, _state = (_row.app_key or settings.tiktok_app_key), f"shop:{shop}"
    auth_url = (
        f"https://auth.tiktok-shops.com/oauth/authorize"
        f"?app_key={_app_key}"
        f"&state={_state}"
        f"&scope=seller.order.info,seller.fulfillment.basic,seller.delivery.status.write,seller.authorization.info,seller.logistics,seller.return_refund.basic,seller.product.basic,seller.product.write"
    )
    return {"auth_url": auth_url, "message": "Open this URL in browser to authorize"}


@app.get("/tiktok/shops")
async def tiktok_get_shops(_: bool = Depends(require_admin_key)):
    """Get list of authorized TikTok shops to find shop_id and shop_cipher."""
    import requests as req
    import time
    import hmac
    import hashlib

    path = "/authorization/202309/shops"
    timestamp = str(int(time.time()))
    params = {
        "app_key": settings.tiktok_app_key,
        "access_token": settings.tiktok_access_token,
        "timestamp": timestamp,
        "version": "202309",
    }

    # Generate signature - exclude sign and access_token, sort remaining params
    sign_params = {k: v for k, v in params.items() if k not in ["sign", "access_token"]}
    sorted_params = sorted(sign_params.items())
    param_str = "".join(f"{k}{v}" for k, v in sorted_params)
    string_to_sign = f"{settings.tiktok_app_secret}{path}{param_str}{settings.tiktok_app_secret}"
    sign = hmac.new(
        settings.tiktok_app_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    params["sign"] = sign

    response = req.get(
        f"https://open-api.tiktokglobalshop.com{path}",
        params=params,
        headers={"x-tts-access-token": settings.tiktok_access_token},
        timeout=15,
    )
    return response.json()


@app.get("/tiktok/oauth/callback")
async def tiktok_oauth_callback(code: str = Query(...), state: str = Query(default=""), db: Session = Depends(get_db)):
    """Handle TikTok Shop OAuth callback to get access token."""
    import requests as req
    if state.startswith("shop:"):
        from app import tiktok_shops as _ts
        _row = _ts.get_shop(db, state[5:])
        if _row is None:
            return {"success": False, "error": "Unknown shop"}
        try:
            _info = _ts.complete_authorisation(db, _row, code)
            return {"success": True, "message": f"Connected: {_info['shop_name']}. You can close this page.", **_info}
        except Exception as _e:
            db.rollback()
            logging.error(f"[TikTok OAuth] Could not save shop {state[5:]}: {str(_e).splitlines()[0][:200] if str(_e) else type(_e).__name__}")
            return {"success": False, "error": "Could not save the connection. Please tell the shop admin; the details are in the server log."}
    try:
        response = req.get(
            "https://auth.tiktok-shops.com/api/v2/token/get",
            params={
                "app_key": settings.tiktok_app_key,
                "app_secret": settings.tiktok_app_secret,
                "auth_code": code,
                "grant_type": "authorized_code",
            },
            timeout=15,
        )
        data = response.json()
        token_data = data.get("data", {})
        return {
            "success": True,
            "message": "Copy these to your .env file",
            "access_token": token_data.get("access_token"),
            "refresh_token": token_data.get("refresh_token"),
            "open_id": token_data.get("open_id"),
            "seller_name": token_data.get("seller_name"),
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


# ── EXTRA TIKTOK SHOPS (label-only) ───────────────────────────────

def _extra_shop_for_body(db, body: bytes):
    """The extra shop a webhook belongs to (matched by its TikTok shop_id), or None for the main shop."""
    import json as _json
    from app import tiktok_shops as _ts
    try:
        payload = _json.loads(body)
    except Exception:
        return None
    return _ts.resolve_shop(db, None, payload.get("shop_id"))


def _extra_shop_webhook_response(db, row, body: bytes, request: Request):
    import json as _json
    from fastapi.responses import JSONResponse
    from app import tiktok_shops as _ts
    if not row.enabled:
        return {"received": True, "ignored": "shop disabled"}
    sig_ok = _ts.verify_signature(row, body, request.headers.get("authorization") or "")
    logging.info(f"[TikTok Webhook] shop={row.shop_key} signature valid={sig_ok}")
    if settings.tiktok_webhook_enforce and not sig_ok:
        return JSONResponse({"received": False, "error": "invalid signature"}, status_code=401)
    try:
        payload = _json.loads(body)
    except Exception:
        return {"received": False, "error": "bad json"}
    logging.info(f"[TikTok Webhook] shop={row.shop_key} event type: {payload.get('type')}, data: {str(payload.get('data'))[:200]}")
    return _ts.process_webhook_event(db, row, payload)


@app.post("/webhooks/tiktok/orders/{shop_key}")
async def tiktok_extra_shop_webhook(shop_key: str, request: Request, db: Session = Depends(get_db)):
    """Webhook address for an extra shop that uses its own TikTok app."""
    from app import tiktok_shops as _ts
    try:
        body = await request.body()
        row = _ts.get_shop(db, shop_key)
        if row is None:
            return {"received": False, "error": "unknown shop"}
        return _extra_shop_webhook_response(db, row, body, request)
    except Exception as exc:
        logging.error(f"[TikTok Webhook] shop={shop_key} error: {exc}")
        return {"received": False, "error": str(exc)}


def _shop_summary(row) -> dict:
    return {
        "key": row.shop_key,
        "display_name": row.display_name,
        "label_subtitle": row.label_subtitle or "",
        "enabled": bool(row.enabled),
        "connected": bool(row.access_token and row.shop_cipher),
        "tiktok_shop_id": row.tiktok_shop_id,
        "tiktok_shop_name": row.api_shop_name,
        "own_app": bool(row.app_key),
        "access_token_expires_at": row.access_expires_at,
        "refresh_token_expires_at": row.refresh_expires_at,
        "last_refresh_at": row.last_refresh_at.isoformat() if row.last_refresh_at else None,
        "last_error": row.last_error,
        "separate_webhook_path": f"/webhooks/tiktok/orders/{row.shop_key}",
    }


@app.post("/admin/tiktok-shops")
def add_tiktok_shop(
    shop_key: str = Body(...),
    display_name: str = Body(...),
    subtitle: str = Body(default=""),
    app_key: str = Body(default=""),
    app_secret: str = Body(default=""),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Register an extra label-only TikTok shop. Then open /tiktok/oauth/start?shop=<key> and have the seller authorise it."""
    from fastapi import HTTPException
    from app import tiktok_shops as _ts
    key = (shop_key or "").strip().lower()
    if not _ts.KEY_RE.match(key):
        raise HTTPException(status_code=400, detail="key must be 1-20 lowercase letters or digits")
    if not (display_name or "").strip():
        raise HTTPException(status_code=400, detail="display_name is required")
    if _ts.get_shop(db, key) is not None:
        raise HTTPException(status_code=409, detail="a shop with this key already exists")
    from app.models import TikTokShop
    row = TikTokShop(shop_key=key, display_name=display_name.strip(), label_subtitle=(subtitle or "").strip() or None,
                     app_key=(app_key or "").strip() or None, app_secret=(app_secret or "").strip() or None, enabled=True)
    db.add(row)
    db.commit()
    _ts.forget_names()
    return {"created": True, "shop": _shop_summary(row),
            "next": f"Open /tiktok/oauth/start?shop={key} (with the admin key) and send the returned link to that seller to authorise."}


@app.get("/admin/tiktok-shops")
def list_tiktok_shops(_: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    from app.models import TikTokShop
    return {"shops": [_shop_summary(r) for r in db.query(TikTokShop).order_by(TikTokShop.id).all()]}


@app.post("/admin/tiktok-shops/{shop_key}/enabled")
def set_tiktok_shop_enabled(shop_key: str, value: bool = Query(...), _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    from fastapi import HTTPException
    from app import tiktok_shops as _ts
    row = _ts.get_shop(db, shop_key)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown shop")
    row.enabled = bool(value)
    db.commit()
    return _shop_summary(row)


@app.get("/admin/tiktok-shops/{shop_key}/check")
def check_tiktok_shop(shop_key: str, _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    """Make one real TikTok call with this shop's credentials."""
    from fastapi import HTTPException
    from app import tiktok_shops as _ts
    from app.tiktok_shop_client import get_order_list
    row = _ts.get_shop(db, shop_key)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown shop")
    try:
        listing = get_order_list("AWAITING_SHIPMENT", page_size=5, shop=_ts.creds_for(row)) or {}
        return {"ok": True, "awaiting_shipment_orders_seen": len(listing.get("orders", []) or [])}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/admin/tiktok-shops/{shop_key}/refresh-token")
def refresh_tiktok_shop_token_now(shop_key: str, _: bool = Depends(require_admin_key), db: Session = Depends(get_db)):
    from fastapi import HTTPException
    from app import tiktok_shops as _ts
    if _ts.get_shop(db, shop_key) is None:
        raise HTTPException(status_code=404, detail="unknown shop")
    return {"results": _ts.refresh_shop_tokens()}


@app.post("/webhooks/tiktok/orders")
async def tiktok_order_webhook(request: Request, db: Session = Depends(get_db)):
    """Handle TikTok Shop order webhooks directly."""
    import json as json_module
    import hmac
    import hashlib

    try:
        body = await request.body()
        try:
            _extra = _extra_shop_for_body(db, body)
        except Exception as _exc:
            logging.error(f"[TikTok Webhook] Extra shop lookup failed: {_exc}")
            _extra = None
        if _extra is not None:
            return _extra_shop_webhook_response(db, _extra, body, request)
        sig = (request.headers.get("authorization") or "").strip()
        expected = hmac.new(
            settings.tiktok_app_secret.encode("utf-8"),
            (settings.tiktok_app_key + body.decode("utf-8", errors="ignore")).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        sig_ok = bool(sig) and hmac.compare_digest(sig, expected)
        logging.info(f"[TikTok Webhook] signature valid={sig_ok}")
        if settings.tiktok_webhook_enforce and not sig_ok:
            from fastapi.responses import JSONResponse
            return JSONResponse({"received": False, "error": "invalid signature"}, status_code=401)
        payload = json_module.loads(body)

        event_type = payload.get("type")
        data = payload.get("data", {})

        logging.info(f"[TikTok Webhook] Event type: {event_type}, data: {str(data)[:200]}")

        # Handle order status change - new orders
        if event_type == 1:
            order_id = data.get("order_id")
            order_status = data.get("order_status")

            if order_status == "AWAITING_SHIPMENT" and order_id:
                try:
                    from app.tiktok_shop_client import get_order_detail
                    from app.connectors.tiktok_shop import tiktok_order_to_standard
                    from app.sync_service import create_order_and_send_to_detrack

                    order_detail = get_order_detail([order_id])
                    orders = order_detail.get("orders", [])

                    for order in orders:
                        std_order = tiktok_order_to_standard(order)
                        result = create_order_and_send_to_detrack(db, std_order)
                        logging.info(f"[TikTok] Created order for {order_id}: {result.get('detrack_do_number')}")

                except Exception as exc:
                    logging.error(f"[TikTok] Error processing order {order_id}: {exc}")

        # Handle cancellation - event type 11
        elif event_type == 11:
            order_id = data.get("order_id")
            # TikTok sends cancel_status not cancellation_status
            cancel_status = data.get("cancel_status") or data.get("cancellation_status")
            logging.info(f"[TikTok] Cancellation event for order {order_id}, status: {cancel_status}")

            if cancel_status == "CANCELLATION_REQUEST_SUCCESS" and order_id:
                try:
                    # Find order in DB by TikTok order ID in remarks
                    order_sync = (
                        db.query(OrderSync)
                        .filter(OrderSync.remarks.contains(f"TikTok Order ID:{order_id}"))
                        .first()
                    )
                    if order_sync and order_sync.sync_status == "cancelled":
                        logging.info(f"[TikTok] Order {order_id} already cancelled — skipping")
                    elif order_sync and not settings.use_detrack:
                        from app.sync_service import _cancel_order_internal
                        outcome = _cancel_order_internal(db, order_sync, f"TikTok {order_id}")
                        logging.info(f"[TikTok] Order {order_id} cancel handled internally: {outcome}")
                    elif order_sync and hold_if_picked_up(db, order_sync, f"TikTok {order_id}"):
                        logging.info(f"[TikTok] Order {order_id} cancelled after pickup, job put on hold")
                    elif order_sync:
                        result = None
                        if order_sync.detrack_job_id:
                            try:
                                from app.detrack_client import delete_detrack_job
                                result = delete_detrack_job(order_sync.detrack_job_id)
                            except Exception as exc:
                                logging.warning(f"[TikTok] Detrack delete failed, cancelling anyway: {exc}")
                        from app.print_queue_client import cancel_pending_for_order
                        cancel_pending_for_order(db, order_sync.id)
                        order_sync.sync_status = "cancelled"
                        order_sync.delivery_status = "cancelled"
                        # Only skip if not already printed
                        if order_sync.label_printed != "printed":
                            order_sync.label_printed = "skipped"
                        db.commit()
                        logging.info(f"[TikTok] Cancelled Detrack job for order {order_id}: {result}")
                        # Send Telegram alert
                        try:
                            from app.telegram_client import send_telegram_message
                            label_status = "✅ Already printed" if order_sync.label_printed == "printed" else "⚠️ Not printed"
                            msg = (
                                f"🚫 ORDER CANCELLED\n"
                                f"DO: {order_sync.detrack_do_number}\n"
                                f"Customer: {order_sync.customer_name}\n"
                                f"TikTok ID: {order_id}\n"
                                f"Label: {label_status}"
                            )
                            send_telegram_message(msg)
                        except Exception as tel_exc:
                            logging.warning(f"[TikTok] Telegram cancel alert failed: {tel_exc}")
                    else:
                        logging.warning(f"[TikTok] Order {order_id} not found in DB for cancellation")
                except Exception as exc:
                    logging.error(f"[TikTok] Error cancelling order {order_id}: {exc}")

        return {"received": True, "type": event_type}

    except Exception as exc:
        logging.error(f"[TikTok Webhook] Error: {exc}")
        return {"received": False, "error": str(exc)}


@app.post("/orders/whatsapp")
def create_whatsapp_order(
    customer_name: str = Body(...),
    phone: str = Body(default=""),
    address: str = Body(...),
    postal_code: str = Body(default=""),
    delivery_date: str = Body(default=""),
    items: list = Body(default=[]),
    remarks: str = Body(default=""),
    create_detrack_job: bool = Body(default=False),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Create a WhatsApp order — saves to DB, prints label, NO Detrack job."""
    from app.label_generator import generate_label_pdf
    from app.printnode_client import print_label
    from app.mapper import _build_detrack_do_number
    from app.schemas import StandardOrder, StandardOrderItem
    from datetime import datetime

    if not items:
        items = [{"name": "Order items", "quantity": 1}]

    # Build StandardOrder
    std_items = [
        StandardOrderItem(
            name=item.get("name", "Item"),
            quantity=item.get("quantity", 1),
            sku=item.get("sku"),
        )
        for item in items
    ]

    order = StandardOrder(
        source="whatsapp",
        source_order_id=f"{datetime.now().strftime('%Y%m%d%H%M%S')}",
        source_order_name=None,
        customer_name=customer_name,
        phone=phone,
        address=address,
        postal_code=postal_code or None,
        items=std_items,
        remarks=remarks or None,
        delivery_date=delivery_date or None,
    )

    # Generate DO number
    do_number = _build_detrack_do_number(order)
    order.source_order_name = do_number.replace("ZF-WA-", "")

    # Save to DB
    items_json = json.dumps([
        {"name": item.name, "quantity": item.quantity, "sku": item.sku}
        for item in std_items
    ])

    order_sync = OrderSync(
        source="whatsapp",
        source_order_id=order.source_order_id,
        shopify_order_id=None,
        shopify_order_name=None,
        customer_name=customer_name,
        phone=phone,
        address=address,
        postal_code=postal_code or None,
        items_json=items_json,
        remarks=remarks or None,
        delivery_date=delivery_date or None,
        detrack_do_number=do_number,
        detrack_job_id=None,
        sync_status="whatsapp_order",
        delivery_status="info_recv",
        retry_count=0,
    )
    db.add(order_sync)
    db.commit()
    db.refresh(order_sync)

    # Print label
    pdf_bytes = generate_label_pdf(
        do_number=do_number,
        source="whatsapp",
        customer_name=customer_name,
        phone=phone,
        address=address,
        postal_code=postal_code or None,
        items=[{"description": item.name, "quantity": item.quantity} for item in std_items],
        remarks=remarks or None,
        delivery_date=delivery_date or None,
    )

    print_result = print_label(pdf_bytes, title=f"WhatsApp Label — {do_number}", order_sync_id=order_sync.id, do_number=do_number)

    if print_result.get("printed"):
        order_sync.label_printed = ("queued" if print_result.get("queued") else "printed")
        order_sync.label_print_error = None
    else:
        order_sync.label_printed = "failed"
        order_sync.label_print_error = print_result.get("reason")
        # Send Telegram alert
        try:
            from app.telegram_client import send_print_failure_alert
            send_print_failure_alert(
                order_sync_id=order_sync.id,
                source=order_sync.source,
                source_order_id=order_sync.source_order_id,
                detrack_do_number=order_sync.detrack_do_number,
                error=print_result.get("reason", "Unknown error"),
            )
        except Exception as tel_exc:
            logging.warning(f"[WhatsApp] Telegram alert failed: {tel_exc}")

    db.commit()

    # Optionally create Detrack job
    detrack_result = None
    if create_detrack_job:
        try:
            from app.detrack_client import create_detrack_job as create_job
            from app.mapper import map_standard_order_to_detrack
            detrack_payload = map_standard_order_to_detrack(order)
            detrack_response = create_job(detrack_payload)
            order_sync.detrack_job_id = detrack_response.get("data", {}).get("id")
            order_sync.delivery_status = "created"
            order_sync.sync_status = "sent_to_detrack"
            db.commit()
            detrack_result = {"created": True, "job_id": order_sync.detrack_job_id}
        except Exception as exc:
            detrack_result = {"created": False, "error": str(exc)}

    return {
        "created": True,
        "order_sync_id": order_sync.id,
        "do_number": do_number,
        "label_printed": order_sync.label_printed,
        "print_result": print_result,
        "detrack_result": detrack_result,
    }


@app.delete("/orders/{order_sync_id}")
def delete_order(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Delete an order from the dashboard and Detrack."""
    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    detrack_result = {"skipped": True}
    if order.detrack_job_id:
        try:
            from app.detrack_client import delete_detrack_job
            result = delete_detrack_job(order.detrack_job_id)
            detrack_result = {"deleted": True, "result": result}
        except Exception as exc:
            detrack_result = {"deleted": False, "error": str(exc)}
    from app.print_queue_client import cancel_pending_for_order
    cancel_pending_for_order(db, order.id)
    db.delete(order)
    db.commit()
    return {
        "deleted": True,
        "order_sync_id": order_sync_id,
        "detrack_result": detrack_result,
        "message": f"Order #{order_sync_id} deleted successfully.",
    }


@app.post("/orders/{order_sync_id}/mark-collected")
def mark_order_collected(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Mark an order as self-collected. For Shopify/TikTok orders, auto-completes Detrack job."""
    from app.shopify_admin_client import create_shopify_fulfilment
    from datetime import datetime
    import requests as req

    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    if order.collected_at:
        return {"collected": False, "message": "Order already marked as collected."}

    order.collected_at = datetime.utcnow()
    order.delivery_status = "completed"
    order.updated_at = datetime.utcnow()

    # Delete Detrack job for self-collect orders
    detrack_result = {"skipped": True}
    if order.detrack_job_id:
        try:
            from app.detrack_client import delete_detrack_job
            delete_result = delete_detrack_job(order.detrack_job_id)
            detrack_result = {"deleted": True, "result": delete_result}
            order.sync_status = "cancelled"
            logging.info(f"[Collect] Deleted Detrack job for self-collect order {order.detrack_do_number}")
        except Exception as exc:
            detrack_result = {"deleted": False, "error": str(exc)}
            logging.error(f"[Collect] Failed to delete Detrack job: {exc}")
    shopify_result = None

    # Fulfill in Shopify if applicable
    if order.shopify_order_id and order.source in ("shopify", "shopify_draft_order"):
        try:
            from app.reliability import fulfil_shopify_order
            _outcome = fulfil_shopify_order(db, order)
            shopify_result = {"created": _outcome == "done", "outcome": _outcome}
        except Exception as exc:
            shopify_result = {"created": False, "error": str(exc)}

    # TikTok: ship + mark delivered, same as a driver delivery
    tiktok_result = None
    if order.source == "tiktok_shop" and order.remarks:
        try:
            import re as _re, time as _t
            m = _re.search(r"TikTok Order ID:(\d+)", order.remarks)
            if m:
                from app.tiktok_shop_client import get_order_detail, ship_package, deliver_package
                tid = m.group(1)
                lst = get_order_detail([tid]).get("orders", [])
                if lst:
                    st = lst[0].get("status")
                    for pkg in lst[0].get("packages", []):
                        if st == "AWAITING_SHIPMENT":
                            ship_package(pkg.get("id"), tid)
                            _t.sleep(1)
                        if st in ("AWAITING_SHIPMENT", "IN_TRANSIT"):
                            deliver_package(pkg.get("id"))
                    order.tiktok_synced = "delivered"
                    tiktok_result = {"updated": True, "tiktok_status_before": st}
                else:
                    tiktok_result = {"updated": False, "error": "not found on TikTok yet"}
        except Exception as exc:
            tiktok_result = {"updated": False, "error": str(exc)}
            logging.error(f"[Collect] TikTok update failed: {exc}")

    db.commit()

    return {
        "collected": True,
        "order_sync_id": order_sync_id,
        "do_number": order.detrack_do_number,
        "detrack_result": detrack_result,
        "shopify_result": shopify_result,
        "tiktok_result": tiktok_result,
    }


@app.post("/admin/fulfill-completed-orders")
def fulfill_completed_orders(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Trigger Shopify fulfillment for all completed Detrack orders that haven't been fulfilled yet."""
    from app.shopify_admin_client import create_shopify_fulfilment
    from datetime import datetime

    # Find completed orders with shopify_order_id that need fulfillment
    completed_orders = (
        db.query(OrderSync)
        .filter(OrderSync.delivery_status == "completed")
        .filter(OrderSync.shopify_order_id.isnot(None))
        .filter(OrderSync.shopify_order_id != "")
        .filter(OrderSync.sync_status == "sent_to_detrack")
        .all()
    )

    if not completed_orders:
        return {"fulfilled": 0, "message": "No completed orders to fulfill."}

    fulfilled = 0
    errors = 0
    results = []

    for order in completed_orders:
        try:
            result = create_shopify_fulfilment(
                shopify_order_id=order.shopify_order_id,
                detrack_do_number=order.detrack_do_number,
            )
            results.append({
                "id": order.id,
                "do_number": order.detrack_do_number,
                "shopify_order_name": order.shopify_order_name,
                "result": result,
            })
            if result.get("created") or result.get("would_call_shopify") == False:
                fulfilled += 1
        except Exception as exc:
            errors += 1
            results.append({
                "id": order.id,
                "do_number": order.detrack_do_number,
                "error": str(exc),
            })

    return {
        "fulfilled": fulfilled,
        "total": len(completed_orders),
        "errors": errors,
        "results": results,
    }


@app.post("/admin/sync-detrack-statuses")
def sync_detrack_statuses(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Bulk sync delivery statuses from Detrack for all active orders."""
    import requests as req
    from datetime import datetime

    # Get all active orders
    active_orders = (
        db.query(OrderSync)
        .filter(OrderSync.sync_status == "sent_to_detrack")
        .filter(OrderSync.detrack_job_id.isnot(None))
        .all()
    )

    if not active_orders:
        return {"synced": 0, "message": "No active orders to sync."}

    updated = 0
    errors = 0

    for order in active_orders:
        try:
            response = req.get(
                f"{settings.detrack_base_url}/{order.detrack_job_id}",
                headers={
                    "Content-Type": "application/json",
                    "X-API-Key": settings.detrack_api_key,
                },
                timeout=10,
            )

            if response.status_code == 200:
                data = response.json().get("data", {})
                new_status = data.get("tracking_status_code") or data.get("status")

                if new_status and new_status != order.delivery_status:
                    old_status = order.delivery_status
                    order.delivery_status = new_status
                    order.updated_at = datetime.utcnow()
                    updated += 1
                    logging.info(
                        f"[SyncDetrack] Order #{order.id} {order.detrack_do_number}: "
                        f"{old_status} → {new_status}"
                    )
        except Exception as exc:
            errors += 1
            logging.error(f"[SyncDetrack] Error syncing order #{order.id}: {exc}")

    db.commit()

    return {
        "synced": updated,
        "total": len(active_orders),
        "errors": errors,
        "message": f"Updated {updated}/{len(active_orders)} orders.",
    }


@app.post("/orders/test-standard")
def test_standard_order(  # LOCK-TEST-ENDPOINTS
    order: StandardOrder,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    result = create_or_get_order_sync(db, order)
    return result


@app.post("/orders/test-send-detrack")
def test_send_detrack(  # LOCK-TEST-ENDPOINTS
    order: StandardOrder,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    result = create_order_and_send_to_detrack(db, order)
    return result


@app.post("/orders/retry-failed/{order_sync_id}")
def retry_failed_order(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    result = retry_failed_detrack_sync(db, order_sync_id)
    return result


@app.post("/connectors/shopify/test")
def test_shopify_connector(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    order = mock_shopify_order_to_standard()
    result = create_order_and_send_to_detrack(db, order)
    return result


@app.post("/connectors/shopee/test")
def test_shopee_connector(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    order = mock_shopee_order_to_standard()
    result = create_order_and_send_to_detrack(db, order)
    return result


@app.post("/connectors/tiktok-shop/test")
def test_tiktok_shop_connector(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    order = mock_tiktok_shop_order_to_standard()
    result = create_order_and_send_to_detrack(db, order)
    return result


@app.api_route("/webhooks/detrack/job-status", methods=["GET", "POST"])
async def detrack_job_status_webhook(
    request: Request,
    _: bool = Depends(require_detrack_webhook_key),
    db: Session = Depends(get_db),
):
    # GET requests are verification pings — just return OK
    if request.method == "GET":
        return {"status": "ok", "message": "Detrack webhook endpoint ready."}

    # POST requests contain the actual job status update
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    result = update_delivery_status_from_detrack(db, payload)

    return {
        "received": True,
        "result": result,
    }


@app.post("/webhooks/shopify/orders-create")
async def shopify_orders_create_webhook(
    request: Request,
    x_shopify_hmac_sha256: str | None = Header(default=None),
    x_shopify_topic: str | None = Header(default=None),
    x_shopify_shop_domain: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    raw_body = await request.body()

    is_valid = verify_shopify_hmac(
        raw_body=raw_body,
        received_hmac=x_shopify_hmac_sha256,
        secret=settings.shopify_webhook_secret,
    )

    if not is_valid:
        raise HTTPException(status_code=401, detail="Invalid Shopify webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    order = shopify_order_to_standard(payload)
    result = create_order_and_send_to_detrack(db, order)

    return {
        "received": True,
        "topic": x_shopify_topic,
        "shop": x_shopify_shop_domain,
        "result": result,
    }


@app.post("/webhooks/shopify/orders-cancelled")
async def shopify_order_cancelled_webhook(
    request: Request,
    x_shopify_hmac_sha256: str | None = Header(default=None),
    x_shopify_topic: str | None = Header(default=None),
    x_shopify_shop_domain: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    raw_body = await request.body()

    is_valid = verify_shopify_hmac(
        raw_body=raw_body,
        received_hmac=x_shopify_hmac_sha256,
        secret=settings.shopify_webhook_secret,
    )

    if not is_valid:
        raise HTTPException(status_code=401, detail="Invalid Shopify webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    result = handle_shopify_order_cancelled(db, payload)

    return {
        "received": True,
        "topic": x_shopify_topic,
        "shop": x_shopify_shop_domain,
        "result": result,
    }

# ── PRINT QUEUE API ────────────────────────────────────────────────────────────

@app.get("/print-queue/pending")
def get_pending_print_jobs(
    printer_name: str | None = Query(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get all pending print jobs — called by laptop client."""
    from app.print_queue_client import get_pending_jobs
    jobs = get_pending_jobs(db, printer_name=printer_name)
    return {
        "count": len(jobs),
        "jobs": [
            {
                "id": j.id,
                "do_number": j.do_number,
                "title": j.title,
                "pdf_data": j.pdf_data,
                "printer_name": j.printer_name,
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
            for j in jobs
        ],
    }


@app.post("/print-queue/{job_id}/complete")
def complete_print_job(
    job_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Mark a print job as completed — called by laptop client."""
    from app.print_queue_client import mark_job_printed
    return mark_job_printed(db, job_id)


@app.post("/print-queue/{job_id}/fail")
def fail_print_job(
    job_id: int,
    error: str = Body(default="Unknown error", embed=True),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Mark a print job as failed — called by laptop client."""
    from app.print_queue_client import mark_job_failed
    return mark_job_failed(db, job_id, error)


@app.post("/print-queue/{job_id}/cancel")
def cancel_print_job(
    job_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Cancel a pending print job."""
    from app.print_queue_client import cancel_job
    return cancel_job(db, job_id)


@app.get("/print-queue/status")
def get_print_queue_status(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get print queue status."""
    from app.print_queue_client import get_printer_status
    return get_printer_status(db)

@app.get("/print-client/download")
def download_print_client(
    _: bool = Depends(require_admin_key),
):
    """Download the laptop print client script."""
    from fastapi.responses import FileResponse
    import os
    client_path = os.path.join(os.path.dirname(__file__), "..", "laptop_print_client.py")
    client_path = os.path.abspath(client_path)
    if not os.path.exists(client_path):
        raise HTTPException(status_code=404, detail="Print client not found")
    return FileResponse(
        client_path,
        media_type="text/plain",
        filename="laptop_print_client.py"
    )

# ── DRIVER API ────────────────────────────────────────────────────────────────

from app.driver_api import (
    driver_login, verify_driver_token, driver_logout,
    get_driver_jobs, pickup_job, deliver_job, fail_job,
    update_driver_location, get_driver_last_location,
    create_driver, list_drivers, hold_if_picked_up,
)
from app.models import Driver, DriverJob, DriverLocation, DriverSession


def require_driver_token(
    x_driver_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> Driver:
    if not x_driver_token:
        raise HTTPException(status_code=401, detail="Driver token required")
    driver = verify_driver_token(db, x_driver_token)
    if not driver:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return driver


class DriverLoginRequest(BaseModel):
    name: str
    pin: str

@app.post("/driver/login")
def api_driver_login(
    request: DriverLoginRequest,
    db: Session = Depends(get_db),
):
    """Driver login with name and PIN."""
    return driver_login(db, request.name, request.pin)


@app.post("/driver/logout")
def api_driver_logout(
    x_driver_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Driver logout."""
    if x_driver_token:
        driver_logout(db, x_driver_token)
    return {"success": True}


@app.get("/driver/jobs")
def api_get_driver_jobs(
    date: str | None = Query(default=None),
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Get today's jobs for the authenticated driver."""
    return get_driver_jobs(db, driver.id, date)


@app.post("/driver/jobs/{job_id}/pickup")
def api_pickup_job(
    job_id: int,
    lat: str = Body(...),
    lng: str = Body(...),
    scanned_do: str | None = Body(default=None),
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Mark a job as picked up."""
    return pickup_job(db, job_id, driver.id, lat, lng, scanned_do)


@app.post("/driver/jobs/{job_id}/deliver")
def api_deliver_job(
    job_id: int,
    lat: str = Body(...),
    lng: str = Body(...),
    received_by: str | None = Body(default=None),
    pod_photo_url: str | None = Body(default=None),
    photo_base64: str | None = Body(default=None),
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Mark a job as delivered with POD."""
    return deliver_job(db, job_id, driver.id, lat, lng, received_by, pod_photo_url, photo_base64)


@app.post("/driver/jobs/{job_id}/fail")
def api_fail_job(
    job_id: int,
    lat: str = Body(...),
    lng: str = Body(...),
    reason: str = Body(...),
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Mark a job as failed."""
    return fail_job(db, job_id, driver.id, lat, lng, reason)


@app.post("/driver/location")
def api_update_location(
    lat: str = Body(...),
    lng: str = Body(...),
    speed: str | None = Body(default=None),
    accuracy: str | None = Body(default=None),
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Update driver GPS location."""
    return update_driver_location(db, driver.id, lat, lng, speed, accuracy)


@app.get("/driver/location")
def api_get_location(
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Get driver last known location."""
    return get_driver_last_location(db, driver.id)


# ── DRIVER ADMIN ──────────────────────────────────────────────────────────────

@app.post("/admin/drivers")
def api_create_driver(
    name: str = Body(...),
    pin: str = Body(...),
    phone: str | None = Body(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Create a new driver (admin only)."""
    return create_driver(db, name, pin, phone)


@app.get("/admin/drivers")
def api_list_drivers(
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """List all drivers (admin only)."""
    return list_drivers(db)


@app.get("/admin/drivers/{driver_id}/jobs")
def api_get_driver_jobs_admin(
    driver_id: int,
    date: str | None = Query(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get jobs for a specific driver (admin only)."""
    return get_driver_jobs(db, driver_id, date)

# ── CUSTOMER TRACKING ─────────────────────────────────────────────────────────

@app.get("/track/{token}")
def customer_tracking_page(token: str):
    """Customer tracking page."""
    from fastapi.responses import HTMLResponse
    from app.models import TrackingToken, OrderSync, DriverLocation, Driver
    from sqlalchemy import func
    import json

    db_gen = get_db()
    db = next(db_gen)

    try:
        # Find tracking token
        tracking = db.query(TrackingToken).filter(TrackingToken.token == token).first()
        if not tracking:
            return HTMLResponse("<h1>Tracking link not found</h1>", status_code=404)

        order = db.query(OrderSync).filter(OrderSync.id == tracking.order_sync_id).first()
        if not order:
            return HTMLResponse("<h1>Order not found</h1>", status_code=404)

        # Get driver location
        driver_lat = None
        driver_lng = None
        driver_name = None

        if order.assigned_driver and order.delivery_status == "out_for_delivery":
            driver = db.query(Driver).filter(Driver.name == order.assigned_driver).first()
            if driver:
                loc = db.query(DriverLocation).filter(
                    DriverLocation.driver_id == driver.id
                ).order_by(DriverLocation.tracked_at.desc()).first()
                if loc:
                    driver_lat = float(loc.lat)
                    driver_lng = float(loc.lng)
                    driver_name = driver.name

        status_labels = {
            "info_recv": "Order Received",
            "out_for_delivery": "Out for Delivery",
            "completed": "Delivered",
            "failed": "Delivery Failed",
            "cancelled": "Cancelled",
            "created": "Order Received",
            "on_hold": "Delivery On Hold",
            "returned": "Returned to Warehouse",
        }
        status = status_labels.get(order.delivery_status, order.delivery_status or "Processing")
        from app.tracking_pod import pod_info as _pod_info, pod_html as _pod_html
        _pod = _pod_info(db, order)
        _pod_block = _pod_html(_pod, token)
        _map_style = ' style="display:none"' if _pod else ""

        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Track Your Order - Zen Zu Fu</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css"/>
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ font-family: -apple-system, sans-serif; background: #f9f9f7; }}
.header {{ background: #2d7d46; color: white; padding: 16px 20px; }}
.header h1 {{ font-size: 20px; }}
.header p {{ font-size: 13px; opacity: 0.8; margin-top: 4px; }}
.status-bar {{ background: white; padding: 16px 20px; border-bottom: 1px solid #e8e8e4; display: flex; align-items: center; gap: 12px; }}
.status-dot {{ width: 12px; height: 12px; border-radius: 50%; background: {"#22c55e" if order.delivery_status == "completed" else "#f59e0b" if order.delivery_status == "out_for_delivery" else "#3b82f6"}; }}
.status-text {{ font-size: 16px; font-weight: 600; }}
#map {{ height: 400px; }}
.info {{ padding: 20px; }}
.info-card {{ background: white; border-radius: 10px; padding: 16px; border: 1px solid #e8e8e4; margin-bottom: 12px; }}
.info-label {{ font-size: 12px; color: #666; margin-bottom: 4px; }}
.info-value {{ font-size: 15px; color: #1a1a1a; }}
.refresh-btn {{ background: #2d7d46; color: white; border: none; padding: 12px 24px; border-radius: 8px; font-size: 15px; width: 100%; cursor: pointer; }}
</style>
</head>
<body>
<div class="header">
  <h1>🥜 Zen Zu Fu</h1>
  <p>Order Tracking</p>
</div>
<div class="status-bar">
  <div class="status-dot"></div>
  <div class="status-text">{status}</div>
</div>
{_pod_block}<div id="map"{_map_style}></div>
<div class="info">
  <div class="info-card">
    <div class="info-label">Customer</div>
    <div class="info-value">{order.customer_name or "—"}</div>
  </div>
  <div class="info-card">
    <div class="info-label">Delivery Address</div>
    <div class="info-value">{_public_address(order.address)}</div>
  </div>
  {"<div class='info-card'><div class='info-label'>Driver</div><div class='info-value'>" + driver_name + "</div></div>" if driver_name else ""}
  <button class="refresh-btn" onclick="location.reload()">↺ Refresh</button>
</div>
<script>
var map = L.map('map').setView([1.3521, 103.8198], 12);
L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png').addTo(map);

{"var driverMarker = L.marker([" + str(driver_lat) + "," + str(driver_lng) + "], {icon: L.divIcon({html: '<div style=\"background:#2d7d46;color:white;border-radius:50%;width:36px;height:36px;display:flex;align-items:center;justify-content:center;font-size:16px;border:2px solid white\">🚗</div>', iconSize:[36,36], iconAnchor:[18,18]})}).addTo(map).bindPopup('Driver: " + (driver_name or "") + "').openPopup();" if driver_lat else ""}

var deliveryIcon = L.divIcon({{html: '<div style="background:#e74c3c;color:white;border-radius:50%;width:36px;height:36px;display:flex;align-items:center;justify-content:center;font-size:16px;border:2px solid white">🏠</div>', iconSize:[36,36], iconAnchor:[18,18]}});

{"L.marker([" + str(driver_lat) + "," + str(driver_lng) + "]).addTo(map);" if driver_lat else ""}

{"map.setView([" + str(driver_lat) + "," + str(driver_lng) + "], 14);" if driver_lat else ""}
</script>
</body>
</html>"""
        return HTMLResponse(html)
    finally:
        db.close()


@app.post("/orders/{order_sync_id}/tracking-token")
def generate_tracking_token(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Generate a tracking token for an order."""
    import secrets
    from app.models import TrackingToken
    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    # Check if token already exists
    existing = db.query(TrackingToken).filter(TrackingToken.order_sync_id == order_sync_id).first()
    if existing:
        return {"token": existing.token, "url": f"https://api.zenzufudurians.com.sg/track/{existing.token}"}

    token = secrets.token_urlsafe(16)
    tracking = TrackingToken(order_sync_id=order_sync_id, token=token)
    db.add(tracking)
    db.commit()
    return {"token": token, "url": f"https://api.zenzufudurians.com.sg/track/{token}"}

@app.post("/webhooks/telegram")
async def telegram_webhook(request: Request):
    """Receive Telegram bot updates via webhook."""
    if settings.telegram_webhook_secret:
        import hmac
        got = request.headers.get("x-telegram-bot-api-secret-token") or ""
        if not hmac.compare_digest(got.encode(), settings.telegram_webhook_secret.encode()):
            from fastapi.responses import JSONResponse
            return JSONResponse({"ok": False}, status_code=401)
    try:
        update = await request.json()
        from app.telegram_bot import process_update
        await process_update(update)
    except Exception as e:
        logging.error(f"[TelegramBot] Webhook error: {e}")
    return {"ok": True}

@app.post("/driver/scan")
def api_scan_pickup(
    do_number: str = Body(...),
    lat: str = Body(...),
    lng: str = Body(...),
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Driver scans label — self-assigns order and marks as picked up."""
    from app.driver_api import scan_and_pickup
    return scan_and_pickup(db, driver.id, do_number, lat, lng)

@app.get("/admin/drivers/summary")
def get_drivers_summary(
    date: str | None = Query(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Get daily job summary for all drivers."""
    from datetime import datetime, timezone, timedelta
    from app.models import Driver, DriverJob
    from sqlalchemy import func, case
    sgt = timezone(timedelta(hours=8))
    today = date or datetime.now(sgt).strftime("%Y-%m-%d")

    drivers = db.query(Driver).filter(Driver.is_active == "true").all()
    result = []

    for driver in drivers:
        jobs = db.query(DriverJob).filter(
            DriverJob.driver_id == driver.id,
            DriverJob.delivery_date == today,
        ).all()

        total = len(jobs)
        picked_up = sum(1 for j in jobs if j.status == "picked_up")
        delivered = sum(1 for j in jobs if j.status == "delivered")
        failed = sum(1 for j in jobs if j.status == "failed")
        assigned = sum(1 for j in jobs if j.status == "assigned")
        on_hold = sum(1 for j in jobs if j.status == "on_hold")
        returned_n = sum(1 for j in jobs if j.status == "returned")

        if total > 0:
            result.append({
                "driver_id": driver.id,
                "name": driver.name,
                "phone": driver.phone,
                "total": total,
                "assigned": assigned,
                "on_hold": on_hold,
                "returned": returned_n,
                "picked_up": picked_up,
                "delivered": delivered,
                "failed": failed,
            })

    return {"date": today, "drivers": result}

@app.post("/admin/drivers/{driver_id}/reset-pin")
def reset_driver_pin(
    driver_id: int,
    pin: str = Body(...),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Reset driver PIN."""
    import hashlib
    from app.models import Driver
    driver = db.query(Driver).filter(Driver.id == driver_id).first()
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")
    driver.pin_hash = hashlib.sha256(pin.encode()).hexdigest()
    db.commit()
    return {"success": True, "message": f"PIN reset for {driver.name}"}

@app.post("/admin/drivers/{driver_id}/deactivate")
def deactivate_driver(
    driver_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Deactivate a driver."""
    from app.models import Driver
    driver = db.query(Driver).filter(Driver.id == driver_id).first()
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")
    driver.is_active = "false"
    db.commit()
    return {"success": True, "message": f"{driver.name} deactivated"}

@app.get("/print-client/startup-bat")
def download_startup_bat(
    _: bool = Depends(require_admin_key),
):
    """Download Windows startup batch file."""
    from fastapi.responses import FileResponse
    import os
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ZenZuFu_PrintClient.bat"))
    return FileResponse(path, media_type="text/plain", filename="ZenZuFu_PrintClient.bat")


@app.get("/print-client/startup-xml")
def download_startup_xml(
    _: bool = Depends(require_admin_key),
):
    """Download Windows Task Scheduler XML."""
    from fastapi.responses import FileResponse
    import os
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ZenZuFu_PrintClient.xml"))
    return FileResponse(path, media_type="text/xml", filename="ZenZuFu_PrintClient.xml")

@app.post("/driver/jobs/{job_id}/hold")
def api_hold_job(
    job_id: int,
    lat: str = Body(...),
    lng: str = Body(...),
    reason: str = Body(...),
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Put a job on hold."""
    from app.driver_api import hold_job
    return hold_job(db, job_id, driver.id, lat, lng, reason)


@app.post("/driver/jobs/{job_id}/return")
def api_return_job(
    job_id: int,
    lat: str = Body(...),
    lng: str = Body(...),
    driver: Driver = Depends(require_driver_token),
    db: Session = Depends(get_db),
):
    """Return cancelled order to warehouse."""
    from app.driver_api import return_to_warehouse
    return return_to_warehouse(db, job_id, driver.id, lat, lng)


@app.post("/print-client/heartbeat")
def print_client_heartbeat(
    printer_online: bool = Body(...),
    printer_name: str | None = Body(default=None),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Laptop print client reports it is running and whether the printer is online."""
    from app.print_queue_client import record_heartbeat
    record_heartbeat(db, printer_online, printer_name)
    return {"ok": True}


@app.post("/orders/{order_sync_id}/hold")
def admin_hold_order(
    order_sync_id: int,
    reason: str = Body(default="Order cancelled", embed=True),
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Admin puts an order on hold (for example a customer cancellation)."""
    from app.driver_api import hold_order
    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    return hold_order(db, order, reason or "Order cancelled", "Admin")


@app.post("/orders/{order_sync_id}/release")
def admin_release_order(
    order_sync_id: int,
    _: bool = Depends(require_admin_key),
    db: Session = Depends(get_db),
):
    """Admin releases a held or returned order."""
    from app.driver_api import release_order
    order = db.query(OrderSync).filter(OrderSync.id == order_sync_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    return release_order(db, order)


@app.get("/pod/{filename}")
def get_pod_photo(filename: str, _: bool = Depends(require_admin_key)):
    """Serve a proof-of-delivery photo. Admin key required."""
    import os
    import re
    from fastapi.responses import FileResponse
    from app.driver_api import POD_DIR
    if not re.fullmatch(r"[A-Za-z0-9_\-]+\.jpg", filename):
        raise HTTPException(status_code=400, detail="Bad filename")
    path = os.path.join(POD_DIR, filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Photo not found")
    return FileResponse(path, media_type="image/jpeg")


def _public_address(address):
    """Address for the public tracking page: drop the unit number (the #xx-xxx part)."""
    import re
    if not address:
        return "\u2014"
    return re.sub(r"\s*#\S*", "", address).strip() or "\u2014"


def _phone_digits_match(q: str):
    """Search helper: match digits only, so 91234567 finds +65 9123 4567."""
    import re
    from sqlalchemy import func, false
    digits = re.sub(r"\D", "", q or "")
    if len(digits) < 4:
        return false()
    return func.regexp_replace(OrderSync.phone, "[^0-9]", "", "g").like(f"%{digits}%")

# Shopee one-click orders from the Seller Centre extension
from app.shopee_manual import router as _shopee_manual_router
app.include_router(_shopee_manual_router)

# WhatsApp tracking-link send queue
from app.whatsapp_queue import router as _wa_queue_router
app.include_router(_wa_queue_router)

# Daily delivery fees to Google Sheets
from app.sheets_sync import router as _delivery_sheet_router
app.include_router(_delivery_sheet_router)

# Driver summary for any day (dashboard)
from app.driver_summary import router as _driver_day_summary_router
app.include_router(_driver_day_summary_router)

# Proof of delivery photo on the tracking page
from app.tracking_pod import router as _tracking_pod_router
app.include_router(_tracking_pod_router)

# Admin assistant bot (Telegram)
from app.admin_bot import router as _admin_bot_router
app.include_router(_admin_bot_router)

# One-printer safeguard: only the approved print client gets labels
from app.print_guard import install as _print_guard_install
_print_guard_install(app)

# TikTok ship-out (pre-orders): dashboard + admin bot
from app.tiktok_ship import install as _tiktok_ship_install
_tiktok_ship_install(app)

# Auto reprint of failed labels once the printer works again
from app.auto_reprint import install as _auto_reprint_install
_auto_reprint_install(app)

# Linked deliveries (same customer, address and date = one stop)
from app.order_links import install as _order_links_install
_order_links_install(app)

# /health/uptime for UptimeRobot (503 when the database is down)
from app.uptime_check import install as _uptime_install
_uptime_install(app)

# Stock sync: Shopify is the master stock, pushed to linked TikTok SKUs
from app.stock_sync import install as _stock_sync_install
_stock_sync_install(app)

# WhatsApp Cloud API (ordering number)
from app.whatsapp_cloud import install as _wa_install
_wa_install(app)
from app.wa_bot import install as _wa_bot_install
_wa_bot_install(app)
from app.wa_pay import install as _wa_pay_install
_wa_pay_install(app)
from app.wa_updates import install as _wa_updates_install
_wa_updates_install(app)
from app.wa_relay import install as _wa_relay_install
_wa_relay_install(app)
from app.wa_refund import install as _wa_refund_install
_wa_refund_install(app)

# Order tracking on the website (www.zenzufudurians.com.sg/pages/track)
from app.track_site import install as _track_site_install
_track_site_install(app)
