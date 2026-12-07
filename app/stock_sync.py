"""Stock sync, two-way: TikTok SKUs are linked to Shopify sizes (one Shopify size can have several TikTok SKUs, e.g. a normal
listing and a live-exclusive copy). Every minute, for each linked size:
  new number = last agreed number + Shopify's change since then + each linked TikTok SKU's change since then
and both sides are set to it. So stock can be edited on TikTok (usual) or Shopify, and a sale anywhere (TikTok, website,
WhatsApp bot) is counted once. The first round after switching on starts from TikTok's numbers.
The Iconic Shop (print_only orders) is never touched. Nothing is changed until syncing is switched on.
"""
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import text

from app.admin_security import require_admin_key
from app.database import SessionLocal, get_db
from app.models import OrderSync, OrderSyncLog

logger = logging.getLogger(__name__)
router = APIRouter()

LOOP_SECONDS = 60
ORDER_LOOKBACK_DAYS = 3
TIKTOK_LIVE = ("ACTIVATE",)

_cache = {"tiktok": (0, None), "shopify": (0, None)}
_started = False
_lock = threading.Lock()


# ── storage ──────────────────────────────────────────────────────────────────
def _ensure(db):
    db.execute(text("CREATE TABLE IF NOT EXISTS stock_links (tiktok_sku_id VARCHAR(40) PRIMARY KEY, tiktok_product_id VARCHAR(40), "
                    "tiktok_label TEXT, shopify_variant_id VARCHAR(80), shopify_item_id VARCHAR(80), shopify_label TEXT, "
                    "how VARCHAR(12), created_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS stock_moves (order_sync_id INTEGER NOT NULL, shopify_item_id VARCHAR(80) NOT NULL, "
                    "reason VARCHAR(12) NOT NULL, delta INTEGER, note TEXT, created_at TIMESTAMP, "
                    "PRIMARY KEY (order_sync_id, shopify_item_id, reason))"))
    db.execute(text("CREATE TABLE IF NOT EXISTS stock_push (tiktok_sku_id VARCHAR(40) PRIMARY KEY, last_qty INTEGER, pushed_at TIMESTAMP, "
                    "lower_since TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS stock_base (shopify_variant_id VARCHAR(80) PRIMARY KEY, base INTEGER, updated_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS stock_state (id INTEGER PRIMARY KEY, enabled BOOLEAN, last_order_id INTEGER, "
                    "last_run TIMESTAMP, last_error TEXT, location_id VARCHAR(80))"))
    if not db.execute(text("SELECT 1 FROM stock_state WHERE id = 1")).first():
        db.execute(text("INSERT INTO stock_state (id, enabled, last_order_id) VALUES (1, :f, 0)"), {"f": False})
    db.commit()


def _state(db):
    _ensure(db)
    r = db.execute(text("SELECT enabled, last_order_id, last_run, last_error, location_id FROM stock_state WHERE id = 1")).first()
    return {"enabled": bool(r[0]), "last_order_id": r[1] or 0, "last_run": r[2], "last_error": r[3], "location_id": r[4]}


def _set_state(db, **kw):
    for k, v in kw.items():
        db.execute(text(f"UPDATE stock_state SET {k} = :v WHERE id = 1"), {"v": v})
    db.commit()


def _links(db, confirmed_only=False):
    _ensure(db)
    q = "SELECT tiktok_sku_id, tiktok_product_id, tiktok_label, shopify_variant_id, shopify_item_id, shopify_label, how FROM stock_links"
    if confirmed_only:
        q += " WHERE how IN ('auto', 'manual')"
    return [dict(zip(("sku", "product", "tlabel", "variant", "item", "slabel", "how"), r)) for r in db.execute(text(q))]


def _alert(msg):
    try:
        from app.telegram_client import send_telegram_message
        send_telegram_message(msg)
    except Exception as e:
        logger.warning(f"[Stock] alert failed: {e}")


# ── TikTok ───────────────────────────────────────────────────────────────────
def tiktok_catalog(force=False):
    """All TikTok products with their SKUs: [{id, title, status, skus:[{id, seller_sku, price, qty, warehouse_id}]}]"""
    t, data = _cache["tiktok"]
    if data is not None and not force and time.time() - t < 60:
        return data
    from app.tiktok_shop_client import _post
    out, token = [], ""
    while True:
        extra = {"page_size": "100"}
        if token:
            extra["page_token"] = token
        d = _post("/product/202309/products/search", body={"status": "ALL"}, extra_params=extra)
        for p in d.get("products", []):
            skus = []
            for s in p.get("skus", []):
                inv = s.get("inventory") or []
                price = (s.get("price") or {}).get("sale_price") or (s.get("price") or {}).get("tax_exclusive_price")
                skus.append({"id": str(s["id"]), "seller_sku": s.get("seller_sku") or "", "price": price,
                             "qty": sum(int(i.get("quantity") or 0) for i in inv),
                             "warehouse_id": (inv[0].get("warehouse_id") if inv else None)})
            out.append({"id": str(p["id"]), "title": p.get("title") or "", "status": p.get("status"), "skus": skus})
        token = d.get("next_page_token") or ""
        if not token:
            break
    _cache["tiktok"] = (time.time(), out)
    return out


def tiktok_set_qty(product_id, sku_qty):
    """sku_qty: [(sku_id, warehouse_id, qty)] for one product."""
    from app.tiktok_shop_client import _post
    body = {"skus": [{"id": s, "inventory": [{"warehouse_id": w, "quantity": int(q)} if w else {"quantity": int(q)}]}
                     for s, w, q in sku_qty]}
    return _post(f"/product/202309/products/{product_id}/inventory/update", body=body)


# ── Shopify ──────────────────────────────────────────────────────────────────
_VARIANTS_Q = """query($after: String) { products(first: 50, after: $after, query: "status:active OR status:draft") {
  pageInfo { hasNextPage endCursor }
  nodes { id title status variants(first: 50) { nodes { id title sku price inventoryQuantity
    inventoryItem { id tracked inventoryLevels(first: 5) { nodes { location { id } } } } } } } } }"""


def shopify_catalog(force=False):
    """[{variant, item, product_title, variant_title, label, status, sku, price, qty, location}]"""
    t, data = _cache["shopify"]
    if data is not None and not force and time.time() - t < 60:
        return data
    from app.shopify_admin_client import shopify_graphql
    out, after = [], None
    while True:
        d = shopify_graphql(_VARIANTS_Q, {"after": after})["data"]["products"]
        for p in d["nodes"]:
            for v in p["variants"]["nodes"]:
                item = v.get("inventoryItem") or {}
                lv = ((item.get("inventoryLevels") or {}).get("nodes") or [])
                vt = "" if v["title"] == "Default Title" else v["title"]
                out.append({"variant": v["id"], "item": item.get("id"), "product_title": p["title"], "variant_title": vt,
                            "label": p["title"] + (f" · {vt}" if vt else ""), "status": p["status"], "sku": v.get("sku") or "",
                            "price": v.get("price"), "qty": int(v.get("inventoryQuantity") or 0),
                            "location": (lv[0]["location"]["id"] if lv else None)})
        if not d["pageInfo"]["hasNextPage"]:
            break
        after = d["pageInfo"]["endCursor"]
    _cache["shopify"] = (time.time(), out)
    return out


_ADJUST_M = """mutation($input: InventoryAdjustQuantitiesInput!) {
  inventoryAdjustQuantities(input: $input) @idempotent(key: "%s") {
    inventoryAdjustmentGroup { id } userErrors { field message } } }"""


def shopify_adjust(item_id, location_id, delta, key, ref):
    """Change Shopify 'available' stock by delta. key makes a retry safe (Shopify ignores a repeat)."""
    from app.shopify_admin_client import shopify_graphql
    inp = {"name": "available", "reason": "correction", "referenceDocumentUri": ref,
           "changes": [{"delta": int(delta), "inventoryItemId": item_id, "locationId": location_id, "changeFromQuantity": None}]}
    r = shopify_graphql(_ADJUST_M % key, {"input": inp})
    errs = ((r.get("data") or {}).get("inventoryAdjustQuantities") or {}).get("userErrors") or r.get("errors")
    if errs:
        raise RuntimeError(f"Shopify stock change failed: {errs}")
    _cache["shopify"] = (0, _cache["shopify"][1])
    return r


def _location(db):
    st = _state(db)
    if st["location_id"]:
        return st["location_id"]
    locs = [v["location"] for v in shopify_catalog() if v["location"]]
    if not locs:
        raise RuntimeError("No Shopify stock location found (is inventory tracked?)")
    loc = max(set(locs), key=locs.count)
    _set_state(db, location_id=loc)
    return loc


# ── matching ─────────────────────────────────────────────────────────────────
FAMILIES = [  # (key, words in titles, seller SKU letters)
    ("black_gold", ["black gold", "黑金"], ["PHBG", "BG"]),
    ("old_tree", ["old tree", "老树", "mao shan wang", "musang king msw"], ["MSW"]),
    ("red_prawn", ["red prawn", "红虾"], ["RP"]),
    ("black_thorn", ["black thorn", "黑刺"], ["BT"]),
    ("golden_phoenix", ["golden phoenix", "金凤", "金鳳", "jinfeng"], ["GP"]),
    ("pahang_msw", ["pahang musang king", "彭亨猫山王"], []),
    ("mangosteen", ["mangosteen"], []),
]


def _is_bogo(title):
    return "bogo" in (title or "").lower() or "1+1" in (title or "")


def _family_from_title(title):
    t = (title or "").lower()
    hits = [k for k, words, _ in FAMILIES if any(w in t for w in words)]
    return hits[0] if len(hits) == 1 else None


def _family_from_sku(seller_sku):
    letters = re.sub(r"[^A-Z]", "", (seller_sku or "").upper())
    for k, _, codes in FAMILIES:
        if any(letters == c for c in codes):
            return k
    return None


def _size_from_sku(seller_sku, bogo):
    m = re.search(r"\d+", seller_sku or "")
    if not m:
        return None
    n = int(m.group())
    if bogo:
        return {2: "b1", 4: "b2"}.get(n)
    return {1: "s1", 3: "s3", 5: "s5"}.get(n)


def _size_from_variant(vt):
    t = (vt or "").lower().replace(" ", "")
    if "[1+1]" in t or "1000g" in t:
        return "b1"
    if "[2+2]" in t or "2000g" in t:
        return "b2"
    m = re.search(r"(\d+)g", t)
    if m:
        return {500: "s1", 400: "s1", 1500: "s3", 1200: "s3", 2500: "s5"}.get(int(m.group(1)))
    return None


def _same_price(a, b):
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        return False


def suggest(tiktok_product, sku, shop):
    """Best Shopify variant for a TikTok SKU, or None if not certain. Same SKU code on both sides always wins."""
    code = (sku.get("seller_sku") or "").strip().upper()
    if code:
        same = [v for v in shop if v["item"] and (v.get("sku") or "").strip().upper() == code and v["status"] in ("ACTIVE", "DRAFT")]
        if len(same) == 1:
            return same[0]
    bogo = _is_bogo(tiktok_product["title"])
    fam = _family_from_sku(sku["seller_sku"]) or _family_from_title(tiktok_product["title"])
    if not fam:
        return None
    cands = [v for v in shop if v["item"] and _family_from_title(v["product_title"]) == fam and _is_bogo(v["product_title"]) == bogo
             and v["status"] in ("ACTIVE", "DRAFT")]
    if not cands:
        return None
    size = _size_from_sku(sku["seller_sku"], bogo)
    if size:
        by_size = [v for v in cands if _size_from_variant(v["variant_title"]) == size]
        if len(by_size) == 1:
            return by_size[0]
        if len(by_size) > 1:  # e.g. an ACTIVE and a DRAFT listing: prefer ACTIVE, then same price
            act = [v for v in by_size if v["status"] == "ACTIVE"] or by_size
            pr = [v for v in act if _same_price(v["price"], sku["price"])]
            return (pr or act)[0] if len(pr or act) == 1 else None
    by_price = [v for v in cands if _same_price(v["price"], sku["price"])]
    return by_price[0] if len(by_price) == 1 else None


def rematch(db, auto_confirm=False):
    """Create suggestions for live TikTok SKUs that aren't linked yet."""
    _ensure(db)
    have = {l["sku"] for l in _links(db)}
    shop = shopify_catalog(force=True)
    n = 0
    for p in tiktok_catalog(force=True):
        if p["status"] not in TIKTOK_LIVE:
            continue
        for s in p["skus"]:
            if s["id"] in have:
                continue
            v = suggest(p, s, shop)
            if not v:
                continue
            db.execute(text("INSERT INTO stock_links (tiktok_sku_id, tiktok_product_id, tiktok_label, shopify_variant_id, shopify_item_id, "
                            "shopify_label, how, created_at) VALUES (:s, :p, :tl, :v, :i, :sl, :h, :t)"),
                       {"s": s["id"], "p": p["id"], "tl": _tlabel(p, s), "v": v["variant"], "i": v["item"], "sl": v["label"],
                        "h": "auto" if auto_confirm else "suggested", "t": datetime.utcnow()})
            n += 1
    db.commit()
    return n


def _tlabel(p, s):
    title = re.sub(r"【[^】]*】|\[[^\]]*\]", "", p["title"]).split("|")[0].strip() or p["title"]
    return f"{title} · {s['seller_sku'] or ('$' + str(s['price']))}"


# ── orders: TikTok -> Shopify ────────────────────────────────────────────────
def _tiktok_id(o):
    m = re.search(r"TikTok Order ID:\s*(\d+)", o.remarks or "")
    return m.group(1) if m else (o.source_order_id if (o.source_order_id or "").isdigit() else None)


def _cancelled(o):
    return o.sync_status == "cancelled" or o.delivery_status == "cancelled"


def order_lines(o):
    """[(tiktok_sku_id, qty)] for a Zen Zu Fu TikTok order (empty for anything else)."""
    if o.source != "tiktok_shop" or o.sync_status == "print_only":
        return []
    tid = _tiktok_id(o)
    if not tid:
        return []
    from app.tiktok_shop_client import get_order_detail
    orders = (get_order_detail([tid]) or {}).get("orders") or []
    if not orders:
        raise RuntimeError(f"TikTok order {tid} not found")
    out = {}
    for li in orders[0].get("line_items") or []:
        sid = str(li.get("sku_id") or "")
        if sid:
            out[sid] = out.get(sid, 0) + int(li.get("quantity") or 1)
    return list(out.items())


def _move(db, o, item, reason, delta, note, loc):
    if db.execute(text("SELECT 1 FROM stock_moves WHERE order_sync_id = :o AND shopify_item_id = :i AND reason = :r"),
                  {"o": o.id, "i": item, "r": reason}).first():
        return False
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"zzf-stock/{o.id}/{item}/{reason}"))
    shopify_adjust(item, loc, delta, key, f"logistics://zenzufu/order/{o.id}/{reason}")
    db.execute(text("INSERT INTO stock_moves (order_sync_id, shopify_item_id, reason, delta, note, created_at) "
                    "VALUES (:o, :i, :r, :d, :n, :t)"), {"o": o.id, "i": item, "r": reason, "d": delta, "n": note, "t": datetime.utcnow()})
    db.add(OrderSyncLog(order_sync_id=o.id, log_type="sync", from_status=None, to_status=None, note=note, created_at=datetime.utcnow()))
    db.commit()
    return True


def deduct_order(db, o):
    """Lower Shopify stock for one order. Returns number of sizes changed. Marks the order done even if nothing is linked."""
    links = {l["sku"]: l for l in _links(db, confirmed_only=True)}
    lines = order_lines(o)
    per_item = {}
    for sid, q in lines:
        l = links.get(sid)
        if l:
            per_item.setdefault(l["item"], [0, l["slabel"]])[0] += q
    if not per_item:
        db.execute(text("INSERT INTO stock_moves (order_sync_id, shopify_item_id, reason, delta, note, created_at) "
                        "SELECT :o, '-', 'order', 0, :n, :t WHERE NOT EXISTS (SELECT 1 FROM stock_moves WHERE order_sync_id = :o "
                        "AND shopify_item_id = '-' AND reason = 'order')"),
                   {"o": o.id, "n": "no linked items", "t": datetime.utcnow()})
        db.commit()
        if lines:
            unlinked = [s for s, _ in lines if s not in links]
            logger.info(f"[Stock] order {o.id}: TikTok SKU(s) not linked {unlinked}")
        return 0
    loc = _location(db)
    n = 0
    for item, (q, label) in per_item.items():
        n += _move(db, o, item, "order", -q, f"Stock: Shopify {label} -{q} (TikTok order)", loc)
    return n


def restock_cancelled(db):
    rows = db.execute(text("SELECT m.order_sync_id, m.shopify_item_id, m.delta FROM stock_moves m WHERE m.reason = 'order' "
                           "AND m.delta < 0 AND NOT EXISTS (SELECT 1 FROM stock_moves r WHERE r.order_sync_id = m.order_sync_id "
                           "AND r.shopify_item_id = m.shopify_item_id AND r.reason = 'restock')")).fetchall()
    n = 0
    for oid, item, delta in rows:
        o = db.get(OrderSync, oid)
        if not o or not _cancelled(o):
            continue
        label = next((l["slabel"] for l in _links(db) if l["item"] == item), item)
        n += _move(db, o, item, "restock", -delta, f"Stock: Shopify {label} +{-delta} (order cancelled)", _location(db))
    return n


def process_orders(db):
    """TikTok orders need no action here any more: TikTok lowers its own stock and the two-way sync carries the change
    to Shopify (a cancelled TikTok order raises TikTok again, which is carried over the same way)."""
    return 0


# ── two-way sync: changes on both sides are added up ─────────────────────────
_SET_M = """mutation($input: InventorySetQuantitiesInput!) {
  inventorySetQuantities(input: $input) @idempotent(key: "%s") {
    inventoryAdjustmentGroup { id } userErrors { field message code } } }"""


def shopify_set(item_id, location_id, qty, expect, key):
    """Set Shopify 'available' to qty only if it is still `expect` (otherwise Shopify refuses and we retry next round)."""
    from app.shopify_admin_client import shopify_graphql
    inp = {"name": "available", "reason": "correction", "referenceDocumentUri": "logistics://zenzufu/stock-sync",
           "quantities": [{"inventoryItemId": item_id, "locationId": location_id, "quantity": int(qty), "changeFromQuantity": int(expect)}]}
    r = shopify_graphql(_SET_M % key, {"input": inp})
    errs = ((r.get("data") or {}).get("inventorySetQuantities") or {}).get("userErrors") or r.get("errors")
    if errs:
        raise RuntimeError(f"Shopify stock set refused: {errs}")


def _bases(db):
    return {r[0]: r[1] for r in db.execute(text("SELECT shopify_variant_id, base FROM stock_base"))}


def _set_base(db, variant, qty):
    if db.execute(text("SELECT 1 FROM stock_base WHERE shopify_variant_id = :v"), {"v": variant}).first():
        db.execute(text("UPDATE stock_base SET base = :q, updated_at = :t WHERE shopify_variant_id = :v"),
                   {"q": qty, "t": datetime.utcnow(), "v": variant})
    else:
        db.execute(text("INSERT INTO stock_base (shopify_variant_id, base, updated_at) VALUES (:v, :q, :t)"),
                   {"v": variant, "q": qty, "t": datetime.utcnow()})


def _tt_index(force=True):
    out = {}
    for p in tiktok_catalog(force=force):
        for s in p["skus"]:
            out[s["id"]] = (p, s)
    return out


def plan_sync(db):
    """One entry per linked Shopify size: the new number and what changes on each side.
    new = last agreed number + Shopify's change since then + every linked TikTok SKU's change since then.
    First time (no agreed number yet): start from TikTok (the main linked listing)."""
    links = _links(db, confirmed_only=True)
    groups = {}
    for l in sorted(links, key=lambda x: x["sku"]):
        groups.setdefault(l["variant"], []).append(l)
    shop = {v["variant"]: v for v in shopify_catalog(force=True)}
    tt = _tt_index()
    bases = _bases(db)
    created = {r[0]: r[1] for r in db.execute(text("SELECT tiktok_sku_id, created_at FROM stock_links"))}
    plan = []
    for variant, ls in groups.items():
        v = shop.get(variant)
        skus = [(l, tt[l["sku"]]) for l in ls if l["sku"] in tt]
        if not v or not skus or not v["item"]:
            continue
        S = v["qty"]
        T = {l["sku"]: s["qty"] for l, (p, s) in skus}
        base = bases.get(variant)
        if base is None:
            live = [x for x in skus if x[1][0]["status"] == "ACTIVATE"] or skus
            main = min(live, key=lambda x: (str(created.get(x[0]["sku"]) or ""), x[0]["sku"]))
            new, why = max(0, main[1][1]["qty"]), f"start from TikTok {main[0]['tlabel']}"
        else:
            dS = S - base
            dT = sum(q - base for q in T.values())
            new, why = max(0, base + dS + dT), f"was {base}: website {dS:+d}, TikTok {dT:+d}"
        plan.append({"variant": variant, "item": v["item"], "location": v["location"], "label": v["label"], "shopify": S, "tiktok": T,
                     "new": new, "base": base, "why": why,
                     "tt_changes": [(p["id"], l["sku"], s["warehouse_id"], s["qty"], l["tlabel"]) for l, (p, s) in skus if s["qty"] != new]})
    return plan


def sync(db, dry_run=False):
    plan = plan_sync(db)
    if dry_run:
        return plan
    pending = [x for x in plan if x["shopify"] != x["new"] or x["tt_changes"]]
    if pending and any(x["tt_changes"] for x in pending):
        fresh = _tt_index()  # a TikTok sale between reading and writing would be lost: re-check just before writing
        for x in pending:
            if any(fresh.get(sku, (None, {"qty": q}))[1]["qty"] != q for sku, q in x["tiktok"].items()):
                x["skip"] = True
    loc = None
    done = []
    for x in plan:
        if x.get("skip"):
            continue
        try:
            if x["shopify"] != x["new"]:
                loc = loc or _location(db)
                key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"zzf-stock-set/{x['variant']}/{x['shopify']}->{x['new']}/{x['base']}"))
                shopify_set(x["item"], x["location"] or loc, x["new"], x["shopify"], key)
            by_product = {}
            for pid, sku, wid, had, label in x["tt_changes"]:
                by_product.setdefault(pid, []).append((sku, wid, x["new"]))
            for pid, rows in by_product.items():
                tiktok_set_qty(pid, rows)
            _set_base(db, x["variant"], x["new"])
            db.commit()
            if x["shopify"] != x["new"] or x["tt_changes"]:
                logger.info(f"[Stock] {x['label']}: -> {x['new']} ({x['why']})")
                done.append(x)
        except Exception as e:
            db.rollback()
            logger.warning(f"[Stock] {x['label']} not synced this round: {e}")
            _set_state(db, last_error=f"{x['label']}: {e}"[:500])
    _cache["tiktok"] = (0, _cache["tiktok"][1])
    _cache["shopify"] = (0, _cache["shopify"][1])
    return done


def push(db, dry_run=False):  # kept for older callers
    return sync(db, dry_run)


def run_once(db):
    with _lock:
        st = _state(db)
        if not st["enabled"]:
            return {"enabled": False}
        _set_state(db, last_error=None)
        out = {"enabled": True, "restocked": restock_cancelled(db)}
        out["synced"] = len(sync(db))
        _set_state(db, last_run=datetime.utcnow())
        return out


def _loop():
    time.sleep(20)
    fails = 0
    while True:
        db = SessionLocal()
        try:
            run_once(db)
            fails = 0
        except Exception as e:
            db.rollback()
            fails += 1
            logger.error(f"[Stock] sync round failed: {e}")
            try:
                _set_state(db, last_error=str(e)[:500])
            except Exception:
                db.rollback()
            if fails == 5:
                _alert(f"⚠️ <b>Stock sync</b> has failed 5 times in a row: {str(e)[:300]}")
        finally:
            db.close()
        time.sleep(LOOP_SECONDS)


# ── admin API ────────────────────────────────────────────────────────────────
@router.get("/admin/stock-links")
def api_list(refresh: bool = False, db=Depends(get_db), _=Depends(require_admin_key)):
    _ensure(db)
    st = _state(db)
    links = {l["sku"]: l for l in _links(db)}
    shop = shopify_catalog(force=refresh)
    shop_by = {v["variant"]: v for v in shop}
    rows = []
    for p in tiktok_catalog(force=refresh):
        live = p["status"] in TIKTOK_LIVE
        for s in p["skus"]:
            l = links.get(s["id"])
            if not live and not l:
                continue
            v = shop_by.get(l["variant"]) if l else None
            rows.append({"tiktok_sku_id": s["id"], "tiktok_product_id": p["id"], "tiktok": _tlabel(p, s), "tiktok_status": p["status"],
                         "tiktok_qty": s["qty"], "price": s["price"], "how": l["how"] if l else None,
                         "shopify_variant_id": l["variant"] if l else None, "shopify": l["slabel"] if l else None,
                         "shopify_qty": (max(0, v["qty"]) if v else None)})
    rows.sort(key=lambda r: (r["how"] is None, r["how"] != "suggested", r["tiktok"]))
    opts = [{"id": v["variant"], "label": v["label"] + (" (draft)" if v["status"] == "DRAFT" else ""), "qty": v["qty"]}
            for v in shop if v["item"]]
    return {"enabled": st["enabled"], "last_run": st["last_run"], "last_error": st["last_error"], "rows": rows, "shopify_options": opts,
            "counts": {"linked": sum(1 for r in rows if r["how"] in ("auto", "manual")),
                       "suggested": sum(1 for r in rows if r["how"] == "suggested"),
                       "not_linked": sum(1 for r in rows if not r["how"])}}


@router.post("/admin/stock-links/rematch")
def api_rematch(db=Depends(get_db), _=Depends(require_admin_key)):
    return {"new_suggestions": rematch(db)}


@router.post("/admin/stock-links/link")
def api_link(payload: dict = Body(...), db=Depends(get_db), _=Depends(require_admin_key)):
    sid, vid = str(payload.get("tiktok_sku_id") or ""), str(payload.get("shopify_variant_id") or "")
    v = next((x for x in shopify_catalog() if x["variant"] == vid), None)
    ts = next(((p, s) for p in tiktok_catalog() for s in p["skus"] if s["id"] == sid), None)
    if not v or not ts or not v["item"]:
        raise HTTPException(400, "Unknown TikTok SKU or Shopify size")
    p, s = ts
    _ensure(db)
    db.execute(text("DELETE FROM stock_links WHERE tiktok_sku_id = :s"), {"s": sid})
    db.execute(text("INSERT INTO stock_links (tiktok_sku_id, tiktok_product_id, tiktok_label, shopify_variant_id, shopify_item_id, "
                    "shopify_label, how, created_at) VALUES (:s, :p, :tl, :v, :i, :sl, 'manual', :t)"),
               {"s": sid, "p": p["id"], "tl": _tlabel(p, s), "v": vid, "i": v["item"], "sl": v["label"], "t": datetime.utcnow()})
    db.commit()
    return {"ok": True}


@router.post("/admin/stock-links/confirm")
def api_confirm(payload: dict = Body(default={}), db=Depends(get_db), _=Depends(require_admin_key)):
    _ensure(db)
    sid = payload.get("tiktok_sku_id")
    if sid:
        db.execute(text("UPDATE stock_links SET how = 'manual' WHERE tiktok_sku_id = :s AND how = 'suggested'"), {"s": str(sid)})
    else:
        db.execute(text("UPDATE stock_links SET how = 'auto' WHERE how = 'suggested'"))
    db.commit()
    return {"ok": True}


@router.post("/admin/stock-links/unlink")
def api_unlink(payload: dict = Body(...), db=Depends(get_db), _=Depends(require_admin_key)):
    _ensure(db)
    sid = str(payload.get("tiktok_sku_id") or "")
    db.execute(text("DELETE FROM stock_links WHERE tiktok_sku_id = :s"), {"s": sid})
    db.execute(text("DELETE FROM stock_push WHERE tiktok_sku_id = :s"), {"s": sid})
    db.execute(text("DELETE FROM stock_base WHERE shopify_variant_id NOT IN (SELECT shopify_variant_id FROM stock_links)"))
    db.commit()
    return {"ok": True}


@router.get("/admin/stock-links/preview")
def api_preview(db=Depends(get_db), _=Depends(require_admin_key)):
    """What a sync round would change right now (nothing is changed)."""
    _ensure(db)
    if not _state(db)["enabled"]:
        db.execute(text("DELETE FROM stock_base"))  # switching on starts fresh from TikTok
        db.commit()
    out = []
    for x in sync(db, dry_run=True):
        if x["shopify"] != x["new"]:
            out.append({"where": "Website", "item": x["label"], "from": x["shopify"], "to": x["new"], "why": x["why"]})
        for _pid, _sku, _wid, had, label in x["tt_changes"]:
            out.append({"where": "TikTok", "item": label, "from": had, "to": x["new"], "why": x["why"]})
    return {"changes": out}


@router.post("/admin/stock-links/enable")
def api_enable(payload: dict = Body(...), db=Depends(get_db), _=Depends(require_admin_key)):
    _ensure(db)
    on = bool(payload.get("enabled"))
    if on and not _state(db)["enabled"]:
        top = (db.query(OrderSync.id).order_by(OrderSync.id.desc()).first() or (0,))[0]
        db.execute(text("DELETE FROM stock_base"))  # first round starts from TikTok's numbers
        db.commit()
        _set_state(db, enabled=True, last_order_id=top, last_error=None)
    elif not on:
        _set_state(db, enabled=False)
    return {"enabled": on}


@router.post("/admin/stock-links/run")
def api_run(db=Depends(get_db), _=Depends(require_admin_key)):
    return run_once(db)


def install(app):
    global _started
    app.include_router(router)
    if os.getenv("STOCK_SYNC_JOB", "1") != "0" and not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="stock-sync").start()
