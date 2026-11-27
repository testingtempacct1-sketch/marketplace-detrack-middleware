"""
Driver API — backend for the Zen Zu Fu driver mobile app.
Handles authentication, job management, GPS tracking.
"""
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models import Driver, DriverJob, DriverLocation, DriverSession, OrderSync

logger = logging.getLogger(__name__)


def _hash_pin(pin: str) -> str:
    return hashlib.sha256(pin.encode()).hexdigest()


def _generate_token() -> str:
    return secrets.token_urlsafe(32)


# ── AUTH ──────────────────────────────────────────────────────────────────────

def driver_login(db: Session, name: str, pin: str) -> dict:
    """Authenticate driver and return session token."""
    pin_hash = _hash_pin(pin)
    driver = db.query(Driver).filter(
        Driver.name == name,
        Driver.pin_hash == pin_hash,
        Driver.is_active == "true",
    ).first()

    if not driver:
        return {"success": False, "reason": "Invalid name or PIN"}

    # Create session token (expires in 24 hours)
    token = _generate_token()
    session = DriverSession(
        driver_id=driver.id,
        token=token,
        expires_at=datetime.utcnow() + timedelta(hours=24),
    )
    db.add(session)
    db.commit()

    logger.info(f"[Driver] Login: {driver.name}")
    return {
        "success": True,
        "driver_id": driver.id,
        "name": driver.name,
        "token": token,
        "expires_at": session.expires_at.isoformat(),
    }


def verify_driver_token(db: Session, token: str) -> Driver | None:
    """Verify driver session token. Returns driver or None."""
    session = db.query(DriverSession).filter(
        DriverSession.token == token,
        DriverSession.expires_at > datetime.utcnow(),
    ).first()
    if not session:
        return None
    return db.query(Driver).filter(Driver.id == session.driver_id).first()


def driver_logout(db: Session, token: str) -> dict:
    """Invalidate driver session token."""
    session = db.query(DriverSession).filter(DriverSession.token == token).first()
    if session:
        db.delete(session)
        db.commit()
    return {"success": True}


# ── JOBS ──────────────────────────────────────────────────────────────────────

def get_driver_jobs(db: Session, driver_id: int, date: str = None) -> dict:
    """Get all jobs assigned to a driver for a given date."""
    from datetime import timezone, timedelta
    if not date:
        sgt = timezone(timedelta(hours=8))
        date = datetime.now(sgt).strftime("%Y-%m-%d")

    # Get orders assigned to this driver for the date
    driver = db.query(Driver).filter(Driver.id == driver_id).first()
    if not driver:
        return {"success": False, "reason": "Driver not found"}

    from sqlalchemy import or_
    open_order_ids = [
        j.order_sync_id for j in db.query(DriverJob).filter(
            DriverJob.driver_id == driver_id,
            DriverJob.status.in_(["picked_up", "on_hold"]),
            DriverJob.order_sync_id.isnot(None),
        ).all()
    ]
    orders = db.query(OrderSync).filter(
        OrderSync.assigned_driver == driver.name,
        OrderSync.sync_status != "cancelled",
        or_(OrderSync.delivery_date == date, OrderSync.id.in_(open_order_ids)),
    ).all()

    jobs = []
    for order in orders:
        # Check if driver_job record exists
        driver_job = db.query(DriverJob).filter(
            DriverJob.order_sync_id == order.id,
            DriverJob.driver_id == driver_id,
        ).first()

        # Create driver_job if not exists
        if not driver_job:
            driver_job = DriverJob(
                driver_id=driver_id,
                order_sync_id=order.id,
                do_number=order.detrack_do_number,
                delivery_date=order.delivery_date,
                status="assigned",
            )
            db.add(driver_job)
            db.commit()
            db.refresh(driver_job)

        import json
        items = []
        if order.items_json:
            try:
                raw = json.loads(order.items_json)
                import re
                for item in raw:
                    name = item.get("name", "Item")
                    name = re.sub("【[^】]*】", "", name).strip()
                    name = re.sub(r"\[[^\]]*\]\s*$", "", name).strip()
                    items.append({"name": name, "quantity": item.get("quantity", 1)})
            except Exception:
                pass

        jobs.append({
            "job_id": driver_job.id,
            "order_sync_id": order.id,
            "do_number": order.detrack_do_number,
            "customer_name": order.customer_name,
            "phone": order.phone,
            "address": order.address,
            "postal_code": order.postal_code,
            "items": items,
            "remarks": order.remarks,
            "delivery_time": order.delivery_time,
            "status": driver_job.status,
            "tracking_link": order.tracking_link,
            "picked_up_at": driver_job.picked_up_at.isoformat() if driver_job.picked_up_at else None,
            "delivered_at": driver_job.delivered_at.isoformat() if driver_job.delivered_at else None,
        })

    completed = sum(1 for j in jobs if j["status"] == "delivered")
    pending = sum(1 for j in jobs if j["status"] in ("assigned", "picked_up", "heading_to", "on_hold"))
    failed = sum(1 for j in jobs if j["status"] == "failed")

    return {
        "success": True,
        "date": date,
        "total": len(jobs),
        "completed": completed,
        "pending": pending,
        "failed": failed,
        "jobs": jobs,
    }


def pickup_job(db: Session, job_id: int, driver_id: int, lat: str, lng: str, scanned_do: str = None) -> dict:
    """Mark a job as picked up."""
    job = db.query(DriverJob).filter(
        DriverJob.id == job_id,
        DriverJob.driver_id == driver_id,
    ).first()

    if not job:
        return {"success": False, "reason": "Job not found"}

    if scanned_do and job.do_number and scanned_do != job.do_number:
        return {"success": False, "reason": f"Wrong order scanned. Expected {job.do_number}"}

    refusal = _job_state_refusal(db, job, ("assigned",), "pick up")
    if refusal:
        return refusal

    job.status = "picked_up"
    job.picked_up_at = datetime.utcnow()
    job.picked_up_lat = lat
    job.picked_up_lng = lng
    job.updated_at = datetime.utcnow()
    db.commit()

    # Update order delivery status
    if job.order_sync_id:
        order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        if order:
            order.delivery_status = "out_for_delivery"
            db.commit()

    # Ship TikTok order immediately on pickup
    if job.order_sync_id:
        order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        if order and order.source == "tiktok_shop" and order.remarks:
            try:
                import re
                m = re.search(r"TikTok Order ID:(\d+)", order.remarks)
                if m:
                    tiktok_order_id = m.group(1)
                    from app.tiktok_shop_client import get_order_detail, ship_package
                    order_data = get_order_detail([tiktok_order_id])
                    orders_list = order_data.get("orders", [])
                    if orders_list:
                        tiktok_status = orders_list[0].get("status")
                        if tiktok_status == "AWAITING_SHIPMENT":
                            packages = orders_list[0].get("packages", [])
                            for pkg in packages:
                                ship_package(pkg.get("id"), tiktok_order_id)
                            logger.info(f"[Driver] TikTok shipped on pickup: {tiktok_order_id}")
            except Exception as e:
                logger.error(f"[Driver] TikTok ship on pickup failed: {e}")

    logger.info(f"[Driver] Job #{job_id} picked up at {lat},{lng}")
    return {"success": True, "job_id": job_id, "status": "picked_up"}


def deliver_job(db: Session, job_id: int, driver_id: int, lat: str, lng: str, received_by: str = None, pod_photo_url: str = None, photo_base64: str = None) -> dict:
    """Mark a job as delivered."""
    job = db.query(DriverJob).filter(
        DriverJob.id == job_id,
        DriverJob.driver_id == driver_id,
    ).first()

    if not job:
        return {"success": False, "reason": "Job not found"}

    refusal = _job_state_refusal(db, job, ("picked_up",), "deliver")
    if refusal:
        return refusal

    job.status = "delivered"
    job.delivered_at = datetime.utcnow()
    job.delivered_lat = lat
    job.delivered_lng = lng
    job.received_by = received_by
    if photo_base64:
        saved = save_pod_photo(job_id, photo_base64)
        if saved:
            pod_photo_url = saved
    job.pod_photo_url = pod_photo_url
    job.updated_at = datetime.utcnow()
    db.commit()

    # Update order delivery status
    if job.order_sync_id:
        order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        if order:
            order.delivery_status = "completed"
            db.commit()

            # Fulfill Shopify order
            if order.shopify_order_id and order.source in ("shopify", "shopify_draft_order"):
                try:
                    from app.reliability import fulfil_shopify_order
                    outcome = fulfil_shopify_order(db, order)
                    logger.info(f"[Driver] Shopify fulfilment {order.shopify_order_id}: {outcome}")
                except Exception as e:
                    logger.error(f"[Driver] Shopify fulfillment failed: {e}")

            # Fulfill TikTok order immediately
            if order.source == "tiktok_shop" and order.remarks:
                try:
                    import re
                    m = re.search(r"TikTok Order ID:(\d+)", order.remarks)
                    if m:
                        tiktok_order_id = m.group(1)
                        from app.tiktok_shop_client import get_order_detail, ship_package, deliver_package
                        order_data = get_order_detail([tiktok_order_id])
                        orders_list = order_data.get("orders", [])
                        if orders_list:
                            tiktok_status = orders_list[0].get("status")
                            packages = orders_list[0].get("packages", [])
                            for pkg in packages:
                                if tiktok_status == "AWAITING_SHIPMENT":
                                    ship_package(pkg.get("id"), tiktok_order_id)
                                    import time as _t; _t.sleep(1)
                                deliver_package(pkg.get("id"))
                            logger.info(f"[Driver] TikTok fulfilled: {tiktok_order_id}")
                except Exception as e:
                    logger.error(f"[Driver] TikTok fulfillment failed: {e}")

    logger.info(f"[Driver] Job #{job_id} delivered at {lat},{lng}")
    return {"success": True, "job_id": job_id, "status": "delivered"}


def fail_job(db: Session, job_id: int, driver_id: int, lat: str, lng: str, reason: str) -> dict:
    """Mark a job as failed."""
    job = db.query(DriverJob).filter(
        DriverJob.id == job_id,
        DriverJob.driver_id == driver_id,
    ).first()

    if not job:
        return {"success": False, "reason": "Job not found"}

    refusal = _job_state_refusal(db, job, ("picked_up",), "mark as failed")
    if refusal:
        return refusal

    job.status = "failed"
    job.failed_at = datetime.utcnow()
    job.fail_reason = reason
    job.updated_at = datetime.utcnow()
    db.commit()

    # Update order delivery status
    if job.order_sync_id:
        order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        if order:
            order.delivery_status = "failed"
            db.commit()

    logger.info(f"[Driver] Job #{job_id} failed: {reason}")
    return {"success": True, "job_id": job_id, "status": "failed"}


# ── GPS ───────────────────────────────────────────────────────────────────────

def update_driver_location(db: Session, driver_id: int, lat: str, lng: str, speed: str = None, accuracy: str = None) -> dict:
    """Update driver GPS location."""
    location = DriverLocation(
        driver_id=driver_id,
        lat=lat,
        lng=lng,
        speed=speed,
        accuracy=accuracy,
        tracked_at=datetime.utcnow(),
    )
    db.add(location)
    db.commit()
    return {"success": True}


def get_driver_last_location(db: Session, driver_id: int) -> dict:
    """Get driver's last known location."""
    location = db.query(DriverLocation).filter(
        DriverLocation.driver_id == driver_id,
    ).order_by(DriverLocation.tracked_at.desc()).first()

    if not location:
        return {"success": False, "reason": "No location found"}

    return {
        "success": True,
        "lat": location.lat,
        "lng": location.lng,
        "speed": location.speed,
        "tracked_at": location.tracked_at.isoformat(),
    }


# ── ADMIN ─────────────────────────────────────────────────────────────────────

def create_driver(db: Session, name: str, pin: str, phone: str = None) -> dict:
    """Create a new driver."""
    existing = db.query(Driver).filter(Driver.name == name).first()
    if existing:
        return {"success": False, "reason": "Driver name already exists"}

    driver = Driver(
        name=name,
        phone=phone,
        pin_hash=_hash_pin(pin),
        is_active="true",
    )
    db.add(driver)
    db.commit()
    db.refresh(driver)
    logger.info(f"[Driver] Created driver: {name}")
    return {"success": True, "driver_id": driver.id, "name": driver.name}


def list_drivers(db: Session) -> dict:
    """List all active drivers."""
    drivers = db.query(Driver).filter(Driver.is_active == "true").all()
    return {
        "count": len(drivers),
        "drivers": [{"id": d.id, "name": d.name, "phone": d.phone} for d in drivers],
    }

def scan_and_pickup(db: Session, driver_id: int, do_number: str, lat: str, lng: str) -> dict:
    """Driver scans a label — self-assigns and marks as picked up."""
    # Find order by DO number
    order = db.query(OrderSync).filter(
        OrderSync.detrack_do_number == do_number,
        OrderSync.sync_status.notin_(["cancelled", "archived"]),
    ).first()

    if not order:
        return {"success": False, "reason": f"Order {do_number} not found"}

    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    if order.delivery_status == "cancelled":
        return {"success": False, "reason": f"Order {do_number} was cancelled"}
    if order.sync_status == "print_only" and (order.source or "").lower().startswith("tiktok_") and order.source != "tiktok_shop":
        return {"success": False, "reason": f"Order {do_number} is a label-only order from another shop. It is not part of the delivery flow"}
    if order.delivery_status == "on_hold":
        return {"success": False, "reason": f"Order {do_number} is ON HOLD - do not deliver"}
    if order.delivery_status == "returned":
        return {"success": False, "reason": f"Order {do_number} was returned to the warehouse - release it first"}
    if order.collected_at:
        return {"success": False, "reason": f"Order {do_number} was already collected by the customer"}
    if order.delivery_status == "completed":
        return {"success": False, "reason": f"Order {do_number} is already delivered"}
    if order.delivery_date and order.delivery_date > today:
        return {"success": False, "reason": f"Order {do_number} is scheduled for {order.delivery_date}, not today"}

    # Block self-pickup orders
    if order.is_self_pickup:
        return {"success": False, "reason": f"Order {do_number} is for self-pickup — customer will collect at shop"}

    driver = db.query(Driver).filter(Driver.id == driver_id).first()
    if not driver:
        return {"success": False, "reason": "Driver not found"}

    # Check if already picked up by another driver
    existing_job = db.query(DriverJob).filter(
        DriverJob.order_sync_id == order.id,
        DriverJob.status.in_(["picked_up", "delivered", "on_hold"]),
    ).first()

    if existing_job and existing_job.status == "on_hold":
        return {"success": False, "reason": f"Order {do_number} is ON HOLD - return it to the warehouse first"}
    if existing_job and existing_job.status == "delivered":
        return {"success": False, "reason": f"Order {do_number} is already delivered"}
    if existing_job and existing_job.status == "picked_up" and existing_job.driver_id == driver_id:
        return {"success": False, "reason": f"You already scanned order {do_number}"}

    if existing_job and existing_job.driver_id != driver_id:
        other_driver = db.query(Driver).filter(Driver.id == existing_job.driver_id).first()
        return {"success": False, "reason": f"Order already picked up by {other_driver.name if other_driver else 'another driver'}"}

    # Get or create driver_job
    driver_job = db.query(DriverJob).filter(
        DriverJob.order_sync_id == order.id,
        DriverJob.driver_id == driver_id,
    ).first()

    if not driver_job:
        driver_job = DriverJob(
            driver_id=driver_id,
            order_sync_id=order.id,
            do_number=do_number,
            delivery_date=order.delivery_date,
            status="assigned",
        )
        db.add(driver_job)
        db.commit()
        db.refresh(driver_job)

    # Mark as picked up
    driver_job.status = "picked_up"
    driver_job.picked_up_at = datetime.utcnow()
    driver_job.picked_up_lat = lat
    driver_job.picked_up_lng = lng
    driver_job.updated_at = datetime.utcnow()

    # Self-assign driver to order
    order.assigned_driver = driver.name
    order.delivery_status = "out_for_delivery"
    if not order.tracking_link:
        from app.models import TrackingToken
        tt = db.query(TrackingToken).filter(TrackingToken.order_sync_id == order.id).first()
        if not tt:
            tt = TrackingToken(order_sync_id=order.id, token=secrets.token_urlsafe(16))
            db.add(tt)
            db.flush()
        order.tracking_link = f"https://api.zenzufudurians.com.sg/track/{tt.token}"
    db.commit()

    import json as json_module
    items = []
    if order.items_json:
        try:
            raw = json_module.loads(order.items_json)
            import re
            for item in raw:
                name = item.get("name", "Item")
                name = re.sub("【[^】]*】", "", name).strip()
                name = re.sub(r"\[[^\]]*\]\s*$", "", name).strip()
                items.append({"name": name, "quantity": item.get("quantity", 1)})
        except Exception:
            pass

    # Ship TikTok order immediately on scan pickup
    if order.source == "tiktok_shop" and order.remarks:
        try:
            import re as _re
            m = _re.search(r"TikTok Order ID:(\d+)", order.remarks)
            if m:
                tiktok_order_id = m.group(1)
                from app.tiktok_shop_client import get_order_detail, ship_package
                order_data = get_order_detail([tiktok_order_id])
                orders_list = order_data.get("orders", [])
                if orders_list and orders_list[0].get("status") == "AWAITING_SHIPMENT":
                    packages = orders_list[0].get("packages", [])
                    for pkg in packages:
                        ship_package(pkg.get("id"), tiktok_order_id)
                    logger.info(f"[Driver] TikTok shipped on scan: {tiktok_order_id}")
        except Exception as e:
            logger.error(f"[Driver] TikTok ship on scan failed: {e}")

    logger.info(f"[Driver] {driver.name} scanned and picked up {do_number}")
    return {
        "success": True,
        "job_id": driver_job.id,
        "do_number": do_number,
        "customer_name": order.customer_name,
        "address": order.address,
        "postal_code": order.postal_code,
        "items": items,
        "remarks": order.remarks,
        "status": "picked_up",
        "tracking_link": order.tracking_link,
    }

def hold_job(db: Session, job_id: int, driver_id: int, lat: str, lng: str, reason: str) -> dict:
    """Driver puts a job on hold."""
    job = db.query(DriverJob).filter(
        DriverJob.id == job_id,
        DriverJob.driver_id == driver_id,
    ).first()

    if not job:
        return {"success": False, "reason": "Job not found"}

    if job.status not in ("assigned", "picked_up"):
        return {"success": False, "reason": f"Cannot put on hold - this job is {job.status.replace('_', ' ')}."}

    if job.order_sync_id:
        _order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        _driver = db.query(Driver).filter(Driver.id == driver_id).first()
        if _order:
            _held = hold_order(db, _order, reason, f"Driver {_driver.name if _driver else '?'}")
            if _held.get("held"):
                return {"success": True, "job_id": job_id, "status": "on_hold"}
            return {"success": False, "reason": _held.get("reason", "Could not put on hold")}

    prev_status = job.status
    job.status = "on_hold"
    job.fail_reason = reason
    job.updated_at = datetime.utcnow()
    db.commit()

    # Send Telegram alert
    try:
        from app.telegram_client import send_telegram_message
        driver = db.query(Driver).filter(Driver.id == driver_id).first()
        order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        do_num = job.do_number or (order.detrack_do_number if order else "N/A")
        driver_name = driver.name if driver else "Unknown"
        send_telegram_message(
            f"⏸ JOB ON HOLD\n"
            f"Driver: {driver_name}\n"
            f"DO: {do_num}\n"
            f"Reason: {reason}\n"
            f"Previous status: {prev_status}"
        )
    except Exception as e:
        logger.warning(f"[Driver] Telegram alert failed: {e}")

    logger.info(f"[Driver] Job #{job_id} put on hold: {reason}")
    return {"success": True, "job_id": job_id, "status": "on_hold"}


def return_to_warehouse(db: Session, job_id: int, driver_id: int, lat: str, lng: str) -> dict:
    """Driver returns cancelled order to warehouse."""
    job = db.query(DriverJob).filter(
        DriverJob.id == job_id,
        DriverJob.driver_id == driver_id,
    ).first()

    if not job:
        return {"success": False, "reason": "Job not found"}

    if job.status not in ("on_hold", "failed"):
        return {"success": False, "reason": "Only a job on hold or failed can be returned to the warehouse."}

    job.status = "returned"
    job.updated_at = datetime.utcnow()
    if job.order_sync_id:
        _order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        if _order:
            _prev = _order.delivery_status
            _order.delivery_status = "returned"
            _order.updated_at = datetime.utcnow()
            _log_delivery(db, _order, _prev, "returned", "Returned to the warehouse by the driver")
            if getattr(_order, "cancel_requested", False):
                try:
                    from app.print_queue_client import cancel_pending_for_order
                    cancel_pending_for_order(db, _order.id)
                except Exception as _exc:
                    logger.warning(f"[Driver] Could not cancel pending label: {_exc}")
                _order.sync_status = "cancelled"
                _order.delivery_status = "cancelled"
                _log_delivery(db, _order, "returned", "cancelled", "Customer cancelled; order is back at the warehouse")
    db.commit()

    # Send Telegram alert
    try:
        from app.telegram_client import send_telegram_message
        driver = db.query(Driver).filter(Driver.id == driver_id).first()
        order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        do_num = job.do_number or (order.detrack_do_number if order else "N/A")
        driver_name = driver.name if driver else "Unknown"
        send_telegram_message(
            f"↩ ORDER RETURNED TO WAREHOUSE\n"
            f"Driver: {driver_name}\n"
            f"DO: {do_num}\n"
            f"Cancelled order returned successfully" + (" - order is now marked CANCELLED" if (order and getattr(order, "cancel_requested", False)) else "")
        )
    except Exception as e:
        logger.warning(f"[Driver] Telegram alert failed: {e}")

    logger.info(f"[Driver] Job #{job_id} returned to warehouse")
    return {"success": True, "job_id": job_id, "status": "returned"}


def _hold_if_picked_up_v1(db: Session, order_sync, label: str = "Order") -> bool:
    """If a driver already scanned this order, put the job on hold and alert. Returns True if held."""
    job = db.query(DriverJob).filter(
        DriverJob.order_sync_id == order_sync.id,
        DriverJob.status == "picked_up",
    ).first()
    if not job:
        return False
    job.status = "on_hold"
    job.fail_reason = "Order cancelled by customer"
    job.updated_at = datetime.utcnow()
    db.commit()
    try:
        from app.telegram_client import send_telegram_message
        driver = db.query(Driver).filter(Driver.id == job.driver_id).first()
        send_telegram_message(
            f"\U0001f6ab ORDER CANCELLED - DRIVER HAS IT\n"
            f"{label}\n"
            f"DO: {order_sync.detrack_do_number}\n"
            f"Driver: {driver.name if driver else 'Unknown'}\n"
            f"Job put ON HOLD - driver must return it to the warehouse"
        )
    except Exception as exc:
        logger.warning(f"[Driver] Cancel alert failed: {exc}")
    return True


def hold_order(db: Session, order, reason: str, by: str, title: str | None = None, alert: bool = True) -> dict:
    """Put an order on hold: the order and any open driver job both become on_hold."""
    if order.delivery_status == "completed":
        return {"held": False, "reason": "Order is already delivered"}
    jobs = db.query(DriverJob).filter(
        DriverJob.order_sync_id == order.id,
        DriverJob.status.in_(["assigned", "picked_up"]),
    ).all()
    driver_name = None
    for job in jobs:
        job.status = "on_hold"
        job.fail_reason = reason
        job.updated_at = datetime.utcnow()
        d = db.query(Driver).filter(Driver.id == job.driver_id).first()
        if d:
            driver_name = d.name
    _prev = order.delivery_status
    order.delivery_status = "on_hold"
    order.updated_at = datetime.utcnow()
    _log_delivery(db, order, _prev, "on_hold", f"{reason} (by {by})")
    db.commit()
    if alert:
        try:
            from app.telegram_client import send_telegram_message
            head = title or ("ORDER ON HOLD - DRIVER HAS IT" if driver_name else "ORDER ON HOLD")
            send_telegram_message(
                f"\u23f8 {head}\n"
                f"DO: {order.detrack_do_number}\n"
                f"Customer: {order.customer_name}\n"
                f"Reason: {reason}\n"
                f"Held by: {by}\n"
                f"Phone: {order.phone or '-'}\n"
                f"Driver: {driver_name or 'not picked up yet'}"
            )
        except Exception as exc:
            logger.warning(f"[Hold] Telegram alert failed: {exc}")
    return {"held": True, "driver": driver_name}


def release_order(db: Session, order) -> dict:
    """Release a held order. Driver still has it -> back to picked up. Otherwise back to ready to scan."""
    if order.delivery_status not in ("on_hold", "returned"):
        return {"released": False, "reason": "Order is not on hold"}
    if getattr(order, "cancel_requested", False):
        return {"released": False, "reason": "The customer cancelled this order. It cannot be released. Wait for the driver to return it."}
    jobs = db.query(DriverJob).filter(
        DriverJob.order_sync_id == order.id,
        DriverJob.status == "on_hold",
    ).all()
    for job in jobs:
        job.status = "picked_up"
        job.fail_reason = None
        job.updated_at = datetime.utcnow()
    _prev = order.delivery_status
    order.delivery_status = "out_for_delivery" if jobs else "info_recv"
    order.updated_at = datetime.utcnow()
    _log_delivery(db, order, _prev, order.delivery_status, "Released by admin")
    db.commit()
    return {"released": True, "status": order.delivery_status}


def hold_if_picked_up(db: Session, order_sync, label: str = "Order") -> bool:
    """Cancel handlers call this. If a driver already scanned the order, hold it and alert. Returns True if held."""
    job = db.query(DriverJob).filter(
        DriverJob.order_sync_id == order_sync.id,
        DriverJob.status == "picked_up",
    ).first()
    if not job:
        return False
    hold_order(db, order_sync, "Order cancelled by customer", label, title="ORDER CANCELLED - DRIVER HAS IT")
    order_sync.cancel_requested = True
    db.commit()
    return True


import base64 as _b64
import os as _os
import time as _time

POD_DIR = "/opt/marketplace-detrack-middleware/pod_photos"
MAX_POD_BYTES = 8 * 1024 * 1024


def save_pod_photo(job_id: int, photo_base64: str) -> str | None:
    """Save a proof-of-delivery photo to disk. Returns 'pod/<file>', or None if it could not be saved."""
    try:
        if "," in photo_base64[:64]:
            photo_base64 = photo_base64.split(",", 1)[1]
        raw = _b64.b64decode(photo_base64)
        if not raw or len(raw) > MAX_POD_BYTES:
            logger.warning(f"[POD] Job {job_id}: photo empty or too large ({len(raw)} bytes)")
            return None
        if raw[:3] != b"\xff\xd8\xff":
            logger.warning(f"[POD] Job {job_id}: not a JPEG, ignored")
            return None
        _os.makedirs(POD_DIR, exist_ok=True)
        name = f"job{job_id}_{int(_time.time())}.jpg"
        try:
            import io
            from PIL import Image, ImageOps
            img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
            img.thumbnail((1280, 1280))
            img.save(_os.path.join(POD_DIR, name), "JPEG", quality=70, optimize=True)
        except Exception as exc:
            logger.warning(f"[POD] Job {job_id}: resize failed, saving original: {exc}")
            with open(_os.path.join(POD_DIR, name), "wb") as f:
                f.write(raw)
        return f"pod/{name}"
    except Exception as exc:
        logger.error(f"[POD] Job {job_id}: could not save photo: {exc}")
        return None


POD_RETENTION_DAYS = 90


def cleanup_old_pod_photos(db: Session, days: int = POD_RETENTION_DAYS) -> int:
    """Delete photos older than `days` and clear their link on the job. Returns how many were removed."""
    if not _os.path.isdir(POD_DIR):
        return 0
    cutoff = _time.time() - days * 86400
    removed = 0
    for name in _os.listdir(POD_DIR):
        if not name.endswith(".jpg"):
            continue
        path = _os.path.join(POD_DIR, name)
        try:
            if _os.path.getmtime(path) < cutoff:
                _os.remove(path)
                db.query(DriverJob).filter(DriverJob.pod_photo_url == f"pod/{name}").update({"pod_photo_url": None})
                removed += 1
        except Exception as exc:
            logger.warning(f"[POD] Cleanup could not remove {name}: {exc}")
    db.commit()
    return removed


def _job_state_refusal(db: Session, job, allowed: tuple, action: str):
    """Returns a refusal dict if the job or its order is in a state that blocks the action, else None."""
    if job.status not in allowed:
        return {"success": False, "reason": f"Cannot {action} - this job is {job.status.replace('_', ' ')}."}
    if job.order_sync_id:
        order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        if order and order.delivery_status in ("cancelled", "on_hold", "returned"):
            return {"success": False, "reason": f"Cannot {action} - this order is {order.delivery_status.replace('_', ' ')}."}
    return None



def _log_delivery(db, order, from_status, to_status, note):
    """Write a delivery entry into the order history (shown under the arrow in the dashboard)."""
    from app.models import OrderSyncLog
    db.add(OrderSyncLog(
        order_sync_id=order.id,
        log_type="delivery",
        from_status=from_status,
        to_status=to_status,
        note=note,
    ))
