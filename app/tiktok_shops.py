"""Extra TikTok shops (label-only).

Each extra shop is a row in the tiktok_shops table (its own seller account, tokens and shop cipher).
Its orders are saved with source "tiktok_<key>" and sync_status "print_only": the label is printed with the
shop's own name, but the order is never sent to the driver flow and never synced back to TikTok.
The first shop keeps using the .env settings exactly as before.
"""
import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime

import requests

from app.config import settings
from app.models import OrderSync, TikTokShop

logger = logging.getLogger(__name__)

KEY_RE = re.compile(r"^[a-z0-9]{1,20}$")
OPEN_API = "https://open-api.tiktokglobalshop.com"
AUTH_API = "https://auth.tiktok-shops.com"
SCOPES = (
    "seller.order.info,seller.fulfillment.basic,seller.delivery.status.write,"
    "seller.authorization.info,seller.logistics,seller.return_refund.basic"
)


class ShopCreds:
    """What the TikTok client needs to talk to one shop."""

    def __init__(self, app_key, app_secret, access_token, shop_cipher, key="", name=""):
        self.app_key = app_key or ""
        self.app_secret = app_secret or ""
        self.access_token = access_token or ""
        self.shop_cipher = shop_cipher or ""
        self.key = key
        self.name = name


def creds_for(row: TikTokShop) -> ShopCreds:
    return ShopCreds(
        row.app_key or settings.tiktok_app_key,
        row.app_secret or settings.tiktok_app_secret,
        row.access_token,
        row.shop_cipher,
        key=row.shop_key,
        name=row.display_name,
    )


def source_for(key: str) -> str:
    return f"tiktok_{key}"


def key_from_source(source) -> str | None:
    s = (source or "").lower()
    if s.startswith("tiktok_") and s != "tiktok_shop":
        return s[len("tiktok_"):]
    return None


def get_shop(db, key: str):
    return db.query(TikTokShop).filter(TikTokShop.shop_key == key).first()


def active_shops(db) -> list:
    """Enabled shops that are fully connected."""
    rows = db.query(TikTokShop).filter(TikTokShop.enabled.is_(True)).all()
    return [r for r in rows if r.access_token and r.shop_cipher]


def resolve_shop(db, forced_key=None, tiktok_shop_id=None):
    """Which extra shop does a webhook belong to? None means the first (main) shop."""
    if forced_key:
        return get_shop(db, forced_key)
    if tiktok_shop_id:
        row = db.query(TikTokShop).filter(TikTokShop.tiktok_shop_id == str(tiktok_shop_id)).first()
        if row is not None:
            return row
    return None


# ---------------- store name on the label ----------------

_name_cache = {"at": 0.0, "map": {}}


def label_identity(source) -> tuple | None:
    """(header name, subtitle) for an extra shop's label, or None for the main shop."""
    key = key_from_source(source)
    if not key:
        return None
    now = time.time()
    if now - _name_cache["at"] > 60:
        try:
            from app.database import SessionLocal
            db = SessionLocal()
            try:
                _name_cache["map"] = {
                    r.shop_key: (r.display_name, r.label_subtitle or "")
                    for r in db.query(TikTokShop).all()
                }
            finally:
                db.close()
            _name_cache["at"] = now
        except Exception as exc:
            logger.warning(f"[TikTokShops] Could not load shop names: {exc}")
    return _name_cache["map"].get(key)


def forget_names() -> None:
    _name_cache["at"] = 0.0


# ---------------- TikTok API calls for authorisation ----------------

def _sign(app_secret: str, path: str, params: dict) -> str:
    sign_params = {k: v for k, v in params.items() if k not in ("sign", "access_token")}
    param_str = "".join(f"{k}{v}" for k, v in sorted(sign_params.items()))
    to_sign = f"{app_secret}{path}{param_str}{app_secret}"
    return hmac.new(app_secret.encode("utf-8"), to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


def exchange_auth_code(app_key: str, app_secret: str, code: str) -> dict:
    r = requests.get(
        f"{AUTH_API}/api/v2/token/get",
        params={"app_key": app_key, "app_secret": app_secret, "auth_code": code, "grant_type": "authorized_code"},
        timeout=15,
    )
    body = r.json()
    data = body.get("data") or {}
    if not data.get("access_token"):
        raise RuntimeError(f"TikTok did not return a token: {str(body)[:200]}")
    return data


def fetch_authorized_shops(app_key: str, app_secret: str, access_token: str) -> list:
    path = "/authorization/202309/shops"
    params = {"app_key": app_key, "timestamp": str(int(time.time())), "version": "202309"}
    params["sign"] = _sign(app_secret, path, params)
    r = requests.get(
        f"{OPEN_API}{path}", params=params, headers={"x-tts-access-token": access_token}, timeout=15
    )
    body = r.json()
    if body.get("code") != 0:
        raise RuntimeError(f"TikTok API error {body.get('code')}: {body.get('message')}")
    return (body.get("data") or {}).get("shops") or []


def complete_authorisation(db, row: TikTokShop, code: str) -> dict:
    """Called from the OAuth callback: store tokens, then find the shop id and cipher."""
    app_key = row.app_key or settings.tiktok_app_key
    app_secret = row.app_secret or settings.tiktok_app_secret
    tok = exchange_auth_code(app_key, app_secret, code)
    row.access_token = tok.get("access_token")
    row.refresh_token = tok.get("refresh_token")
    row.access_expires_at = tok.get("access_token_expire_in")
    row.refresh_expires_at = tok.get("refresh_token_expire_in")
    shops = fetch_authorized_shops(app_key, app_secret, row.access_token)
    if not shops:
        row.last_error = "Authorised, but TikTok lists no shops for this account."
        db.commit()
        raise RuntimeError(row.last_error)
    pick = next((s for s in shops if str(s.get("region", "")).upper() == "SG"), shops[0])
    row.tiktok_shop_id = str(pick.get("id") or "")
    row.shop_cipher = pick.get("cipher") or ""
    row.api_shop_name = pick.get("name") or ""
    row.last_error = None
    row.last_refresh_at = datetime.utcnow()
    db.commit()
    forget_names()
    return {"shop_key": row.shop_key, "shop_name": row.api_shop_name, "shop_id": row.tiktok_shop_id,
            "shops_found": len(shops)}


def refresh_shop_tokens() -> list:
    """Daily: renew each extra shop's access token. Alerts (throttled) when a renewal fails."""
    from app.database import SessionLocal
    from app.reliability import _throttled_alert

    results = []
    db = SessionLocal()
    try:
        for row in db.query(TikTokShop).filter(TikTokShop.enabled.is_(True)).all():
            if not row.refresh_token:
                continue
            try:
                r = requests.get(
                    f"{AUTH_API}/api/v2/token/refresh",
                    params={
                        "app_key": row.app_key or settings.tiktok_app_key,
                        "app_secret": row.app_secret or settings.tiktok_app_secret,
                        "refresh_token": row.refresh_token,
                        "grant_type": "refresh_token",
                    },
                    timeout=15,
                )
                data = (r.json() or {}).get("data") or {}
                if data.get("access_token") and data.get("refresh_token"):
                    row.access_token = data["access_token"]
                    row.refresh_token = data["refresh_token"]
                    row.access_expires_at = data.get("access_token_expire_in")
                    row.refresh_expires_at = data.get("refresh_token_expire_in")
                    row.last_refresh_at = datetime.utcnow()
                    row.last_error = None
                    db.commit()
                    results.append((row.shop_key, "ok"))
                else:
                    raise RuntimeError("TikTok did not return a new token")
            except Exception as exc:
                db.rollback()
                row = db.query(TikTokShop).filter(TikTokShop.shop_key == row.shop_key).first()
                if row is not None:
                    row.last_error = str(exc)[:300]
                    db.commit()
                results.append((getattr(row, "shop_key", "?"), f"failed: {exc}"))
                logger.error(f"[TikTokShops] Token refresh failed for {getattr(row, 'shop_key', '?')}: {exc}")
                _throttled_alert(
                    f"token_{getattr(row, 'shop_key', 'x')}",
                    f"⚠ TIKTOK TOKEN REFRESH FAILED ({getattr(row, 'display_name', '?')})\n"
                    f"{str(exc)[:300]}\n"
                    f"Orders from this shop will stop arriving when the token expires. "
                    f"Re-authorise the shop (open its connect link again).",
                )
    finally:
        db.close()
    return results


# ---------------- orders ----------------

def create_print_only_order(db, std, row: TikTokShop) -> dict:
    """Save an extra-shop order as label-only and print its label."""
    from app.mapper import map_standard_order_to_detrack
    from app.sync_service import _items_to_json, _log_status_change

    std.source = source_for(row.shop_key)
    existing = (
        db.query(OrderSync)
        .filter(OrderSync.source == std.source, OrderSync.source_order_id == std.source_order_id)
        .first()
    )
    if existing:
        return {"created": False, "message": "Order already exists. Skipping duplicate.",
                "order_sync_id": existing.id}

    payload = map_standard_order_to_detrack(std)
    order_sync = OrderSync(
        source=std.source,
        source_order_id=std.source_order_id,
        customer_name=std.customer_name,
        phone=std.phone,
        address=std.address,
        postal_code=std.postal_code,
        items_json=_items_to_json(std),
        remarks=std.remarks,
        delivery_date=payload["data"]["date"],
        order_value=std.order_value,
        detrack_do_number=payload["data"]["do_number"],
        sync_status="print_only",
        delivery_status=None,
        retry_count=0,
    )
    db.add(order_sync)
    db.commit()
    db.refresh(order_sync)
    try:
        _log_status_change(db, order_sync.id, "sync", "pending", "print_only",
                           f"Label-only order from {row.display_name}.")
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning(f"[TikTokShops] Status log failed: {exc}")

    try:
        from app.printnode_client import print_shipping_label
        from app.telegram_client import send_print_failure_alert
        order_sync.label_printed = "printing"
        db.commit()
        result = print_shipping_label(order_sync)
        if result.get("printed"):
            order_sync.label_printed = ("queued" if result.get("queued") else "printed")
            order_sync.label_print_error = None
        else:
            order_sync.label_printed = "failed"
            order_sync.label_print_error = result.get("reason", "Unknown error")
            send_print_failure_alert(
                order_sync_id=order_sync.id,
                source=order_sync.source,
                source_order_id=order_sync.source_order_id,
                detrack_do_number=order_sync.detrack_do_number,
                error=result.get("reason", "Unknown error"),
            )
        db.commit()
    except Exception as exc:
        logger.error(f"[TikTokShops] Label print error for order {order_sync.id}: {exc}")
    return {"created": True, "order_sync_id": order_sync.id, "detrack_do_number": order_sync.detrack_do_number}


def handle_cancel(db, row: TikTokShop, tiktok_order_id: str) -> str:
    """Customer cancelled: mark the order cancelled, drop an unprinted label, tell the owner."""
    from app.telegram_client import send_telegram_message

    source = source_for(row.shop_key)
    order = (
        db.query(OrderSync)
        .filter(OrderSync.source == source, OrderSync.remarks.contains(f"TikTok Order ID:{tiktok_order_id}"))
        .first()
    )
    if order is None:
        logger.warning(f"[TikTokShops] Cancel for unknown order {tiktok_order_id} ({row.shop_key})")
        return "not_found"
    if order.sync_status == "cancelled":
        return "already_cancelled"
    order.sync_status = "cancelled"
    order.delivery_status = "cancelled"
    order.updated_at = datetime.utcnow()
    db.commit()
    removed = 0
    try:
        from app.print_queue_client import cancel_pending_for_order
        removed = cancel_pending_for_order(db, order.id) or 0
    except Exception as exc:
        db.rollback()
        logger.warning(f"[TikTokShops] Could not cancel pending label: {exc}")
    # A label still waiting in the queue was just removed; otherwise it has already come out of the printer.
    was_printed = removed == 0 and order.label_printed == "printed"
    try:
        from app.sync_service import _log_status_change
        _log_status_change(db, order.id, "sync", "print_only", "cancelled", f"Cancelled on TikTok ({row.display_name}).")
        db.commit()
    except Exception:
        db.rollback()
    send_telegram_message(
        f"❌ {row.display_name} ORDER CANCELLED\n"
        f"TikTok ID: {tiktok_order_id}\n"
        + ("The label was already printed. Do not ship this parcel." if was_printed
           else "The label had not printed yet. It has been removed from the print queue.")
    )
    return "cancelled"


def verify_signature(row: TikTokShop, body: bytes, header_value: str) -> bool:
    c = creds_for(row)
    expected = hmac.new(
        c.app_secret.encode("utf-8"),
        (c.app_key + body.decode("utf-8", errors="ignore")).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return bool(header_value) and hmac.compare_digest(header_value.strip(), expected)


def process_webhook_event(db, row: TikTokShop, payload: dict) -> dict:
    """Order events for an extra shop."""
    from app.tiktok_shop_client import get_order_detail
    from app.connectors.tiktok_shop import tiktok_order_to_standard

    event_type = payload.get("type")
    data = payload.get("data") or {}
    if event_type == 1:
        order_id = data.get("order_id")
        if data.get("order_status") == "AWAITING_SHIPMENT" and order_id:
            try:
                detail = get_order_detail([order_id], shop=creds_for(row))
                for order in detail.get("orders", []) or []:
                    std = tiktok_order_to_standard(order)
                    res = create_print_only_order(db, std, row)
                    logger.info(f"[TikTokShops] {row.shop_key}: order {order_id} -> {res.get('detrack_do_number')}")
            except Exception as exc:
                db.rollback()
                logger.error(f"[TikTokShops] {row.shop_key}: error processing order {order_id}: {exc}")
    elif event_type == 11:
        order_id = data.get("order_id")
        status = data.get("cancel_status") or data.get("cancellation_status")
        if status == "CANCELLATION_REQUEST_SUCCESS" and order_id:
            try:
                handle_cancel(db, row, str(order_id))
            except Exception as exc:
                db.rollback()
                logger.error(f"[TikTokShops] {row.shop_key}: error cancelling {order_id}: {exc}")
    return {"received": True, "type": event_type}


# ---------------- missed-order catch-up for one extra shop ----------------

def catchup_shop(db, row: TikTokShop, budget: int) -> list:
    from app.reliability import _exists, _age_ok, _parse_dt
    from app.tiktok_shop_client import get_order_list, get_order_detail
    from app.connectors.tiktok_shop import tiktok_order_to_standard

    creds = creds_for(row)
    recovered = []
    listing = get_order_list("AWAITING_SHIPMENT", page_size=50, shop=creds) or {}
    for o in listing.get("orders", []) or []:
        if len(recovered) >= budget:
            break
        oid = str(o.get("id") or "")
        if not oid or _exists(db, oid):
            continue
        details = get_order_detail([oid], shop=creds).get("orders", []) or []
        if not details:
            continue
        detail = details[0]
        if detail.get("status") != "AWAITING_SHIPMENT":
            continue
        if not _age_ok(_parse_dt(detail.get("create_time") or o.get("create_time"))):
            continue
        std = tiktok_order_to_standard(detail)
        res = create_print_only_order(db, std, row)
        if res.get("created", True) is not False:
            recovered.append((row.display_name, oid, std.customer_name))
    return recovered
