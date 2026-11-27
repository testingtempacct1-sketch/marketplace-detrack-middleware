from app.preorder_date import preorder_date_from_tiktok  # pre-order date from SKU name
from app.schemas import StandardOrder, StandardOrderItem


def tiktok_order_to_standard(order: dict) -> StandardOrder:
    """Convert TikTok Shop API order to StandardOrder format."""
    order_id = str(order.get("id", ""))

    # Get recipient info
    recipient = order.get("recipient_address", {})
    customer_name = recipient.get("name") or "TikTok Customer"
    
    # Clean phone number - remove (+65) prefix
    phone = recipient.get("phone_number", "")
    phone = phone.replace("(+65)", "").replace("+65", "").strip()
    if phone and not phone.startswith("+"):
        phone = f"+65{phone}"

    # Build address
    address = recipient.get("address_detail") or recipient.get("full_address") or ""
    postal_code = recipient.get("postal_code") or None

    # Get items
    line_items = order.get("line_items", [])
    items = []
    for item in line_items:
        name = item.get("product_name", "Item")
        sku_name = item.get("sku_name", "")
        sku = item.get("seller_sku", "")
        
        # Combine product name + SKU name + seller SKU
        full_name = name
        if sku_name:
            full_name = f"{name} - {sku_name}"
        if sku:
            full_name = f"{full_name} [{sku}]"
            
        items.append(StandardOrderItem(
            name=full_name,
            quantity=item.get("quantity", 1),
            sku=sku,
        ))

    if not items:
        items = [StandardOrderItem(name="TikTok Order", quantity=1)]

    return StandardOrder(
        source="tiktok_shop",
        source_order_id=order_id,
        source_order_name=None,
        customer_name=customer_name,
        phone=phone,
        address=address,
        postal_code=postal_code,
        items=items,
        remarks=f"TikTok Order ID:{order_id}" + (f". Customer Message:{order.get('buyer_message')}" if order.get('buyer_message') else ""),
        delivery_date=preorder_date_from_tiktok(order),
        order_value=_tiktok_total(order),
    )


def _tiktok_total(order: dict):
    """Order total from TikTok's payment block, or None if absent."""
    try:
        return float((order.get("payment") or {}).get("total_amount"))
    except (TypeError, ValueError):
        return None
