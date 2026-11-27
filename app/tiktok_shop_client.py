import hashlib
import hmac
import json
import logging
import time
import requests
from app.config import settings

logger = logging.getLogger(__name__)

TIKTOK_API_BASE = "https://open-api.tiktokglobalshop.com"
API_VERSION = "202309"


def _is_configured() -> bool:
    return bool(
        settings.tiktok_app_key
        and settings.tiktok_app_secret
        and settings.tiktok_access_token
        and settings.tiktok_shop_cipher
    )


def _generate_sign(path: str, params: dict, body: str = "", app_secret: str = None) -> str:
    """Generate TikTok Shop API signature."""
    secret = app_secret or settings.tiktok_app_secret
    # Exclude sign and access_token from signing
    sign_params = {k: v for k, v in params.items() if k not in ["sign", "access_token"]}
    sorted_params = sorted(sign_params.items())
    param_str = "".join(f"{k}{v}" for k, v in sorted_params)
    string_to_sign = f"{secret}{path}{param_str}{body}{secret}"
    return hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()


def _base_params(shop=None) -> dict:
    """Get base params for every request. `shop` is an extra shop's credentials; None means the main shop."""
    return {
        "app_key": shop.app_key if shop else settings.tiktok_app_key,
        "timestamp": str(int(time.time())),
        "shop_cipher": shop.shop_cipher if shop else settings.tiktok_shop_cipher,
    }


def _get(path: str, extra_params: dict = None, shop=None) -> dict:
    """Make GET request to TikTok Shop API."""
    params = _base_params(shop)
    if extra_params:
        params.update(extra_params)
    params["sign"] = _generate_sign(path, params, app_secret=shop.app_secret if shop else None)

    response = requests.get(
        f"{TIKTOK_API_BASE}{path}",
        params=params,
        headers={"x-tts-access-token": shop.access_token if shop else settings.tiktok_access_token},
        timeout=15,
    )
    data = response.json()
    if data.get("code") != 0:
        raise Exception(f"TikTok API error {data.get('code')}: {data.get('message')}")
    return data.get("data", {})


def _post(path: str, body: dict = None, extra_params: dict = None, shop=None) -> dict:
    """Make POST request to TikTok Shop API."""
    params = _base_params(shop)
    if extra_params:
        params.update(extra_params)
    body_str = json.dumps(body or {}, separators=(",", ":"))
    params["sign"] = _generate_sign(path, params, body_str, app_secret=shop.app_secret if shop else None)

    response = requests.post(
        f"{TIKTOK_API_BASE}{path}",
        params=params,
        headers={
            "x-tts-access-token": shop.access_token if shop else settings.tiktok_access_token,
            "Content-Type": "application/json",
        },
        data=body_str,
        timeout=15,
    )
    data = response.json()
    if data.get("code") != 0:
        raise Exception(f"TikTok API error {data.get('code')}: {data.get('message')}")
    return data.get("data", {})


def get_order_detail(order_id_list: list, shop=None) -> dict:
    """Get full order details from TikTok Shop."""
    return _get(
        f"/order/{API_VERSION}/orders",
        extra_params={"ids": ",".join(order_id_list)},
        shop=shop,
    )


def get_order_list(order_status: str = "AWAITING_SHIPMENT", page_size: int = 10, shop=None) -> dict:
    """Get list of orders by status.
    
    Status values: UNPAID, ON_HOLD, AWAITING_SHIPMENT, AWAITING_COLLECTION,
                   PARTIALLY_SHIPPING, IN_TRANSIT, DELIVERED, COMPLETED, CANCELLED
    """
    return _post(
        f"/order/{API_VERSION}/orders/search",
        body={"order_status": order_status},
        extra_params={"page_size": str(page_size)},
        shop=shop,
    )


def ship_package(package_id: str, tracking_number: str, delivery_option_id: str = "7083316167611254529") -> dict:
    """Mark package as shipped for Singapore Shipped by Seller orders."""
    import logging as _sp_log
    _sp_log.info(f"[ship_package] called: package_id={package_id}, tracking={tracking_number}, delivery_option={delivery_option_id}")
    return _post(
        f"/fulfillment/{API_VERSION}/packages/{package_id}/ship",
        body={
            "handover_method": "DROP_OFF",
            "self_shipment": {
                "tracking_number": tracking_number,
                "shipping_provider_id": delivery_option_id,
            },
            "package_id": package_id,
        },
    )


def deliver_package(package_id: str) -> dict:
    """Mark package as delivered (Seller Own Fleet)."""
    return _post(
        f"/fulfillment/{API_VERSION}/packages/deliver",
        body={
            "packages": [{"id": package_id, "delivery_type": "DELIVERY_SUCCESS"}]
        },
    )


def refresh_access_token() -> dict:
    """Refresh expired access token."""
    response = requests.get(
        "https://auth.tiktok-shops.com/api/v2/token/refresh",
        params={
            "app_key": settings.tiktok_app_key,
            "app_secret": settings.tiktok_app_secret,
            "refresh_token": settings.tiktok_refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=15,
    )
    return response.json()
