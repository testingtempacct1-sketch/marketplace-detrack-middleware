"""Reliability helpers: missed-order catch-up, throttled alerts, Shopify fulfilment with retry."""
import html as _html
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from app.database import SessionLocal
from app.models import OrderSync

logger = logging.getLogger(__name__)

CATCHUP_MIN_AGE_MIN = 10      # give the webhook time to arrive first
CATCHUP_MAX_AGE_DAYS = 3
CATCHUP_MAX_PER_RUN = 20
ALERT_COOLDOWN_HOURS = 6

_last_alert: dict = {}


def _alert(message: str) -> None:
    try:
        from app.telegram_client import send_telegram_message
        send_telegram_message(message)
    except Exception as exc:
        logger.warning(f"[Reliability] Telegram alert failed: {exc}")


def _throttled_alert(key: str, message: str) -> None:
    now = datetime.utcnow()
    last = _last_alert.get(key)
    if last and now - last < timedelta(hours=ALERT_COOLDOWN_HOURS):
        return
    _last_alert[key] = now
    _alert(message)


def _parse_dt(value):
    """Parse an ISO time (TikTok gives unix seconds, Shopify gives ISO text) to naive UTC."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            return datetime.utcfromtimestamp(int(value))
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _exists(db, platform_id: str) -> bool:
    platform_id = str(platform_id)
    if db.query(OrderSync.id).filter(OrderSync.source_order_id == platform_id).first():
        return True
    if db.query(OrderSync.id).filter(
        OrderSync.remarks.contains(f"TikTok Order ID:{platform_id}")
    ).first():
        return True
    return False


def _age_ok(created) -> bool:
    """True if the order is old enough (webhook had its chance) and not too old."""
    if created is None:
        return False
    age = datetime.utcnow() - created
    return timedelta(minutes=CATCHUP_MIN_AGE_MIN) <= age <= timedelta(days=CATCHUP_MAX_AGE_DAYS)


# ---------------- TikTok ----------------

def _catchup_tiktok(db, budget: int) -> list:
    from app.tiktok_shop_client import get_order_list, get_order_detail
    from app.connectors.tiktok_shop import tiktok_order_to_standard
    from app.sync_service import create_order_and_send_to_detrack

    recovered = []
    listing = get_order_list("AWAITING_SHIPMENT", page_size=50) or {}
    for o in listing.get("orders", []) or []:
        if len(recovered) >= budget:
            break
        oid = str(o.get("id") or "")
        if not oid or _exists(db, oid):
            continue
        detail_list = get_order_detail([oid]).get("orders", []) or []
        if not detail_list:
            continue
        detail = detail_list[0]
        if detail.get("status") != "AWAITING_SHIPMENT":
            continue
        if not _age_ok(_parse_dt(detail.get("create_time") or o.get("create_time"))):
            continue
        std = tiktok_order_to_standard(detail)
        result = create_order_and_send_to_detrack(db, std)
        if result.get("created", True) is not False:
            recovered.append(("TikTok", oid, std.customer_name))
    return recovered


# ---------------- Shopify ----------------

_SHOPIFY_QUERY = """
query CatchUp($q: String!) {
  orders(first: 50, query: $q, sortKey: CREATED_AT, reverse: true) {
    edges { node {
      legacyResourceId
      name
      createdAt
      cancelledAt
      phone
      note
      tags
      totalPriceSet { shopMoney { amount } }
      shippingAddress { firstName lastName phone address1 address2 city province country zip }
      customer { firstName lastName phone }
      lineItems(first: 50) { edges { node { name quantity sku } } }
    } }
  }
}
"""


def _shopify_node_to_payload(node: dict) -> dict:
    """Map a GraphQL order node to the REST-webhook shape the existing adapter reads."""
    ship = node.get("shippingAddress") or {}
    cust = node.get("customer") or {}
    return {
        "id": node.get("legacyResourceId"),
        "name": node.get("name"),
        "phone": node.get("phone"),
        "note": node.get("note"),
        "tags": ", ".join(node.get("tags") or []),
        "source_name": "",
        "total_price": ((node.get("totalPriceSet") or {}).get("shopMoney") or {}).get("amount"),
        "shipping_address": {
            "first_name": ship.get("firstName"), "last_name": ship.get("lastName"),
            "phone": ship.get("phone"), "address1": ship.get("address1"),
            "address2": ship.get("address2"), "city": ship.get("city"),
            "province": ship.get("province"), "country": ship.get("country"),
            "zip": ship.get("zip"),
        },
        "customer": {
            "first_name": cust.get("firstName"), "last_name": cust.get("lastName"),
            "phone": cust.get("phone"),
        },
        "line_items": [
            {"name": e["node"].get("name"), "quantity": e["node"].get("quantity"), "sku": e["node"].get("sku")}
            for e in ((node.get("lineItems") or {}).get("edges") or [])
        ],
    }


def _catchup_shopify(db, budget: int) -> list:
    from app.shopify_admin_client import shopify_graphql
    from app.connectors.shopify import shopify_order_to_standard
    from app.sync_service import create_order_and_send_to_detrack

    since = (datetime.utcnow() - timedelta(days=CATCHUP_MAX_AGE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    q = f"status:open fulfillment_status:unfulfilled created_at:>={since}"
    data = shopify_graphql(_SHOPIFY_QUERY, {"q": q})
    edges = (((data or {}).get("data") or {}).get("orders") or {}).get("edges") or []

    recovered = []
    for e in edges:
        if len(recovered) >= budget:
            break
        node = e.get("node") or {}
        oid = str(node.get("legacyResourceId") or "")
        if not oid or node.get("cancelledAt") or _exists(db, oid):
            continue
        if not _age_ok(_parse_dt(node.get("createdAt"))):
            continue
        std = shopify_order_to_standard(_shopify_node_to_payload(node))
        result = create_order_and_send_to_detrack(db, std)
        if result.get("created", True) is not False:
            recovered.append(("Shopify", oid, std.customer_name))
    return recovered


def run_order_catchup() -> list:
    """Find open platform orders that never reached the dashboard and create them."""
    db = SessionLocal()
    recovered = []
    try:
        jobs = [("TikTok", _catchup_tiktok), ("Shopify", _catchup_shopify)]
        try:
            from app.tiktok_shops import active_shops, catchup_shop
            for _row in active_shops(db):
                jobs.append((_row.display_name, (lambda d, b, _r=_row: catchup_shop(d, _r, b))))
        except Exception as exc:
            db.rollback()
            logger.error(f"[Catch-up] Could not list extra TikTok shops: {exc}")
        for name, fn in jobs:
            try:
                recovered += fn(db, CATCHUP_MAX_PER_RUN - len(recovered))
            except Exception as exc:
                db.rollback()
                logger.error(f"[Catch-up] {name} check failed: {exc}")
                _throttled_alert(
                    f"catchup_{name}",
                    f"⚠ ORDER CATCH-UP FAILED ({name})\n"
                    f"The check for missed {name} orders could not run:\n{_html.escape(str(exc))[:300]}\n"
                    f"New orders may be missing from the dashboard. Check the {name} connection.",
                )
        if recovered:
            lines = "\n".join(f"• {p} {oid} — {_html.escape(str(n or ''))}" for p, oid, n in recovered)
            _alert(
                f"\U0001f4e5 MISSED ORDERS RECOVERED ({len(recovered)})\n{lines}\n"
                f"These never arrived by webhook. They are on the dashboard now and labels are queued."
            )
            logger.warning(f"[Catch-up] Recovered {len(recovered)} missed order(s)")
    finally:
        db.close()
    return recovered


# ---------------- Shopify fulfilment with retry ----------------

def fulfil_shopify_order(db, order, notify_customer: bool = False) -> str:
    """Fulfil the Shopify order and remember the outcome in order.shopify_fulfilled.
    Returns 'done', 'blocked' (dry run / not allowed, nothing marked) or 'retry' / 'gave_up'."""
    from app.shopify_admin_client import create_shopify_fulfilment

    if order.shopify_fulfilled in ("fulfilled", "gave_up"):
        return "done" if order.shopify_fulfilled == "fulfilled" else "gave_up"
    try:
        res = create_shopify_fulfilment(
            shopify_order_id=order.shopify_order_id,
            tracking_number=order.detrack_do_number,
            notify_customer=notify_customer,
        )
        if res.get("created"):
            order.shopify_fulfilled = "fulfilled"
            db.commit()
            return "done"
        if str(res.get("display_fulfillment_status") or "").upper() == "FULFILLED":
            order.shopify_fulfilled = "fulfilled"   # already done on Shopify
            db.commit()
            return "done"
        if res.get("blocked_by") in ("SHOPIFY_FULFILMENT_DRY_RUN=true", "SHOPIFY_FULFILMENT_ALLOWED=false"):
            return "blocked"
        raise RuntimeError(res.get("message") or f"blocked_by={res.get('blocked_by')}")
    except Exception as exc:
        cur = order.shopify_fulfilled or ""
        n = int(cur[5:]) + 1 if cur.startswith("retry") and cur[5:].isdigit() else 1
        if n >= 3:
            order.shopify_fulfilled = "gave_up"
            db.commit()
            _alert(
                f"⚠ SHOPIFY FULFILMENT FAILED (gave up after 3 tries)\n"
                f"Order: {_html.escape(order.shopify_order_name or order.detrack_do_number or str(order.id))}\n"
                f"DO: {order.detrack_do_number}\n"
                f"Error: {_html.escape(str(exc))[:300]}\n"
                f"Mark it fulfilled in Shopify by hand."
            )
            return "gave_up"
        order.shopify_fulfilled = f"retry{n}"
        db.commit()
        logger.error(f"[Shopify] Fulfilment failed (try {n}) for order #{order.id}: {exc}")
        return "retry"


def run_shopify_fulfilment_retry() -> None:
    from app.config import settings
    if settings.shopify_fulfilment_dry_run or not settings.shopify_fulfilment_allowed:
        return
    db = SessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(days=7)
        orders = (
            db.query(OrderSync)
            .filter(
                OrderSync.shopify_order_id.isnot(None),
                OrderSync.source.in_(["shopify", "shopify_draft_order"]),
                OrderSync.delivery_status == "completed",
                OrderSync.updated_at >= cutoff,
                (OrderSync.shopify_fulfilled.is_(None)) | (OrderSync.shopify_fulfilled.like("retry%")),
            )
            .limit(30)
            .all()
        )
        for o in orders:
            fulfil_shopify_order(db, o)
            time.sleep(0.3)
    except Exception as exc:
        logger.error(f"[Shopify retry] Error: {exc}")
    finally:
        db.close()


# ---------------- Housekeeping: disk space and backup freshness ----------------

BACKUP_DIR = "/var/backups/zzf"
DISK_PATH = "/"
DISK_ALERT_PCT = 85
BACKUP_MAX_AGE_HOURS = 30


def run_housekeeping_check() -> list:
    """Hourly: warn when the disk is nearly full or the nightly backup has stopped. Returns the problems found."""
    import os
    import shutil
    problems = []
    try:
        du = shutil.disk_usage(DISK_PATH)
        pct = round(du.used * 100 / du.total)
        if pct >= DISK_ALERT_PCT:
            problems.append("disk")
            _throttled_alert(
                "disk",
                f"⚠ SERVER DISK {pct}% FULL\n"
                f"{du.free // (1024 * 1024)} MB free. When it fills up, orders and photos cannot be saved.\n"
                f"Clear old backups, logs or photos.",
            )
    except Exception as exc:
        logger.error(f"[Housekeeping] Disk check failed: {exc}")
    try:
        newest = None
        if os.path.isdir(BACKUP_DIR):
            for name in os.listdir(BACKUP_DIR):
                p = os.path.join(BACKUP_DIR, name)
                if os.path.isfile(p):
                    m = os.path.getmtime(p)
                    newest = m if newest is None or m > newest else newest
        age_h = None if newest is None else (time.time() - newest) / 3600
        if age_h is None or age_h > BACKUP_MAX_AGE_HOURS:
            problems.append("backup")
            when = "No backup file was found" if age_h is None else f"The newest backup is {int(age_h)} hours old"
            _throttled_alert(
                "backup",
                f"⚠ NIGHTLY BACKUP NOT RUNNING\n{when} in {BACKUP_DIR}.\n"
                f"Check the backup cron job on the server.",
            )
    except Exception as exc:
        logger.error(f"[Housekeeping] Backup check failed: {exc}")
    return problems
