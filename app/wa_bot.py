"""WhatsApp ordering bot (stage 2: conversation up to the confirmed order summary; payment is added in stage 3).
Products, sizes, prices, photos and stock come live from Shopify (Active products only). English / 中文.
Flow: language -> main menu -> product list -> size -> quantity -> cart -> date -> name -> postal code (OneMap) -> unit
      -> phone -> notes -> summary -> confirm.
Settings (dashboard 'WHATSAPP BOT'): delivery fee, free-delivery threshold, same-day cut-off hour, days ahead, hidden products.
"""
import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from fastapi import APIRouter, Body, Depends
from sqlalchemy import text

from app import whatsapp_cloud as wa
from app.admin_security import require_admin_key
from app.database import SessionLocal

logger = logging.getLogger(__name__)
router = APIRouter()
SGT = ZoneInfo("Asia/Singapore")
SESSION_RESET_HOURS = 24
HUMAN_HOLD_HOURS = 2
DEFAULTS = {"delivery_fee": "10", "free_threshold": "", "cutoff_hour": "20", "days_ahead": "7", "hidden_products": "[]"}
_cat = {"t": 0, "data": None}


# ── text ─────────────────────────────────────────────────────────────────────
T = {
    "choose_lang": ("Hi{n}! Welcome to Zen Zu Fu Durians 🌿\n欢迎来到曾祖父榴莲！\n\nPlease choose a language / 请选择语言", None),
    "menu": ("What would you like to do?", "请问需要什么帮助？"),
    "b_order": ("🛒 Order now", "🛒 立即下单"), "b_prices": ("📋 Price list", "📋 价目表"), "b_human": ("💬 Talk to us", "💬 联系客服"),
    "pick_product": ("Choose a durian 👇", "请选择榴莲 👇"), "b_view": ("View durians", "查看榴莲"),
    "none_available": ("Sorry, everything is sold out right now 🙏 Please check back soon!", "抱歉，目前全部售罄 🙏 请稍后再来看看！"),
    "from": ("From ${p}", "${p} 起"),
    "pick_size": ("*{name}*\nChoose a size:\n{lines}", "*{name}*\n请选择份量：\n{lines}"),
    "sold_out_item": ("Sorry, that one just sold out. Please choose another.", "抱歉，刚刚售罄了，请选择其他。"),
    "ask_qty": ("How many boxes of *{item}*? Tap a number or type it (max 20).", "*{item}* 要几盒？请点选或输入数量（最多20）。"),
    "bad_qty": ("Please type a number from 1 to 20.", "请输入1到20之间的数字。"),
    "added": ("Added ✅\n\n{cart}", "已加入 ✅\n\n{cart}"),
    "cart_title": ("🛒 *Your cart*", "🛒 *购物车*"),
    "cart_empty": ("Your cart is empty.", "购物车是空的。"),
    "subtotal": ("Subtotal", "小计"), "delivery": ("Delivery", "运费"), "total": ("Total", "总计"), "free": ("FREE", "免运费"),
    "free_more": ("Add ${amt} more for FREE delivery 🚚", "再买 ${amt} 即可免运费 🚚"),
    "b_more": ("➕ Add more", "➕ 继续添加"), "b_checkout": ("✅ Checkout", "✅ 结账"), "b_clear": ("🗑 Clear cart", "🗑 清空"),
    "cleared": ("Cart cleared.", "购物车已清空。"),
    "pick_date": ("📅 Choose a delivery date (same-day orders before {cut}):", "📅 请选择送货日期（当天送货请于{cut}前下单）："),
    "b_dates": ("Pick a date", "选择日期"), "today": ("Today", "今天"), "tomorrow": ("Tomorrow", "明天"),
    "preorder_date": ("📅 This is a pre-order for *{d}*, so it will be delivered on that date.", "📅 这是预购商品，将于 *{d}* 送达。"),
    "preorder_clash": ("Your cart has pre-order items for different dates. Please order them separately.",
                       "购物车里有不同日期的预购商品，请分开下单。"),
    "ask_name": ("👤 Name for the delivery?", "👤 收货人姓名？"),
    "b_use": ("Use \"{v}\"", "用「{v}」"),
    "reuse_addr": ("Deliver to the same address as last time?\n\n{addr}", "送到上次的地址吗？\n\n{addr}"),
    "b_yes": ("✅ Yes", "✅ 是"), "b_change": ("✏️ Change", "✏️ 更改"),
    "ask_postal": ("📍 Your 6-digit postal code?", "📍 请输入6位邮区编号："),
    "bad_postal": ("That doesn't look like a postal code. Please type the 6 digits, e.g. 560123.", "邮区编号格式不对，请输入6位数字，例如 560123。"),
    "confirm_addr": ("Is this the address?\n\n{addr}", "地址是这个吗？\n\n{addr}"),
    "b_no_type": ("✏️ No, I'll type it", "✏️ 不是，我自己输入"),
    "ask_full_addr": ("Please type the full address (block, street, building).", "请输入完整地址（座号、街名、大厦）。"),
    "ask_unit": ("🏢 Unit number? e.g. #12-345", "🏢 单位号码？例如 #12-345"), "b_no_unit": ("🏠 No unit (landed)", "🏠 没有（有地住宅）"),
    "ask_phone": ("📞 Contact number for the driver?", "📞 司机联系电话？"), "b_this_number": ("Use this number", "用这个号码"),
    "bad_phone": ("Please type an 8-digit Singapore number, e.g. 91234567.", "请输入8位新加坡电话，例如 91234567。"),
    "ask_notes": ("📝 Any notes for the delivery? (e.g. call on arrival) Type them, or tap No notes.", "📝 送货备注？（例如到了请打电话）请输入，或点“没有”。"),
    "b_no_notes": ("No notes", "没有"),
    "summary": ("🧾 *Order summary*\n\n{items}\n\n{money}\n\n📅 {date}\n👤 {name}\n📍 {addr}\n📞 {phone}{notes}",
                "🧾 *订单确认*\n\n{items}\n\n{money}\n\n📅 {date}\n👤 {name}\n📍 {addr}\n📞 {phone}{notes}"),
    "b_confirm": ("✅ Confirm & pay", "✅ 确认并付款"), "b_edit": ("✏️ Edit", "✏️ 修改"), "b_cancel": ("❌ Cancel", "❌ 取消"),
    "price_changed": ("Note: some prices or stock changed, the summary above is updated.", "注意：部分价格或库存已更新，以上为最新明细。"),
    "cutoff_passed": ("It's past {cut} now, so the earliest delivery is tomorrow. Please choose the date again.",
                      "已过{cut}，最早明天送达，请重新选择日期。"),
    "confirmed_test": ("✅ Order {ref} saved.\n\n(Test) The payment link will appear here once payments are switched on.",
                       "✅ 订单 {ref} 已保存。\n\n（测试）付款功能开通后，付款链接会在这里出现。"),
    "edit_what": ("What would you like to change?", "要修改什么？"),
    "b_e_items": ("🛒 Items", "🛒 商品"), "b_e_date": ("📅 Date", "📅 日期"), "b_e_addr": ("📍 Address", "📍 地址"),
    "cancelled": ("Order cancelled. Type *menu* any time to start again.", "订单已取消。随时输入 *菜单* 重新开始。"),
    "human": ("Sure! Someone from our team will reply here shortly 🙏\n(Type *menu* to go back to the bot.)",
              "好的！客服会尽快在这里回复您 🙏\n（输入 *菜单* 返回自助下单。）"),
    "lang_set": ("✅ English it is.", "✅ 已切换为中文。"),
    "unknown": ("Sorry, I didn't get that. Tap a button above, or type *menu*.", "抱歉，我不太明白。请点选上面的按钮，或输入 *菜单*。"),
    "price_list": ("📋 *Price list*\n\n{lines}", "📋 *价目表*\n\n{lines}"),
}


def t(lang, key, **kw):
    en, zh = T[key]
    s = zh if (lang == "zh" and zh) else en
    return s.format(**kw) if kw else s


# ── settings ─────────────────────────────────────────────────────────────────
def _ensure(db):
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_bot_settings (k VARCHAR(40) PRIMARY KEY, v TEXT)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_sessions (wa_id VARCHAR(32) PRIMARY KEY, state VARCHAR(40), data TEXT, "
                    "human_until TIMESTAMP, updated_at TIMESTAMP)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_order_ads (ref VARCHAR(16) PRIMARY KEY, source_type VARCHAR(20), source_id VARCHAR(64), "
                    "headline TEXT)"))
    db.execute(text("CREATE TABLE IF NOT EXISTS wa_orders (ref VARCHAR(16) PRIMARY KEY, wa_id VARCHAR(32), status VARCHAR(20), "
                    "lang VARCHAR(5), items_json TEXT, subtotal NUMERIC(10,2), fee NUMERIC(10,2), total NUMERIC(10,2), "
                    "delivery_date VARCHAR(10), name TEXT, phone VARCHAR(20), address TEXT, postal VARCHAR(10), unit VARCHAR(30), "
                    "notes TEXT, pay_ref TEXT, pay_url TEXT, order_sync_id INTEGER, created_at TIMESTAMP, updated_at TIMESTAMP, paid_at TIMESTAMP)"))
    db.commit()


def get_settings(db):
    _ensure(db)
    s = dict(DEFAULTS)
    for k, v in db.execute(text("SELECT k, v FROM wa_bot_settings")):
        s[k] = v
    out = {"delivery_fee": float(s["delivery_fee"] or 0), "cutoff_hour": int(s["cutoff_hour"] or 20),
           "days_ahead": max(1, min(30, int(s["days_ahead"] or 7))),
           "free_threshold": float(s["free_threshold"]) if str(s["free_threshold"]).strip() not in ("", "None") else None}
    try:
        out["hidden_products"] = list(json.loads(s["hidden_products"] or "[]"))
    except ValueError:
        out["hidden_products"] = []
    return out


def save_settings(db, new):
    _ensure(db)
    cur = get_settings(db)
    vals = {"delivery_fee": new.get("delivery_fee", cur["delivery_fee"]), "free_threshold": new.get("free_threshold", cur["free_threshold"]),
            "cutoff_hour": new.get("cutoff_hour", cur["cutoff_hour"]), "days_ahead": new.get("days_ahead", cur["days_ahead"]),
            "hidden_products": json.dumps(new.get("hidden_products", cur["hidden_products"]))}
    vals["delivery_fee"] = f"{max(0.0, float(vals['delivery_fee'] or 0)):.2f}"
    ft = vals["free_threshold"]
    vals["free_threshold"] = "" if ft in (None, "", "None") else f"{max(0.0, float(ft)):.2f}"
    vals["cutoff_hour"] = str(max(0, min(23, int(vals["cutoff_hour"]))))
    vals["days_ahead"] = str(max(1, min(30, int(vals["days_ahead"]))))
    for k, v in vals.items():
        db.execute(text("DELETE FROM wa_bot_settings WHERE k = :k"), {"k": k})
        db.execute(text("INSERT INTO wa_bot_settings (k, v) VALUES (:k, :v)"), {"k": k, "v": str(v)})
    db.commit()
    return get_settings(db)


# ── products (Shopify) ───────────────────────────────────────────────────────
_PRODUCTS_Q = """{ products(first: 50, query: "status:active", sortKey: TITLE) { nodes { id title handle
  featuredImage { url } variants(first: 20) { nodes { id title price inventoryQuantity inventoryPolicy availableForSale } } } } }"""


def catalog(force=False):
    if _cat["data"] is not None and not force and time.time() - _cat["t"] < 60:
        return _cat["data"]
    from app.shopify_admin_client import shopify_graphql
    out = []
    for p in shopify_graphql(_PRODUCTS_Q)["data"]["products"]["nodes"]:
        vs = []
        for v in p["variants"]["nodes"]:
            qty = int(v.get("inventoryQuantity") or 0)
            in_stock = bool(v.get("availableForSale")) and (qty > 0 or v.get("inventoryPolicy") == "CONTINUE")
            vs.append({"id": v["id"], "title": "" if v["title"] == "Default Title" else v["title"], "price": float(v["price"]),
                       "qty": qty, "in_stock": in_stock})
        out.append({"id": p["id"], "title": p["title"], "image": (p.get("featuredImage") or {}).get("url"), "variants": vs})
    _cat.update(t=time.time(), data=out)
    return out


_CJK = re.compile(r"[㐀-鿿豈-﫿【】（）]+")


def pname(title, lang):
    """'Black Gold Musang King 黑金猫山王' -> English part or Chinese part."""
    zh = "".join(re.findall(r"[㐀-鿿豈-﫿]+", title or ""))
    en = re.sub(r"\s+", " ", _CJK.sub(" ", title or "")).strip(" |-")
    if lang == "zh" and zh:
        return zh
    return en or title


def short_id(gid):
    return gid.rsplit("/", 1)[-1]


def visible_products(db, wa_id):
    st = get_settings(db)
    ignore_stock = wa.cfg("WA_BOT_MODE", "test") == "test" and wa.is_test_number(wa_id) and wa.cfg("WA_TEST_IGNORE_STOCK", "1") == "1"
    out = []
    for p in catalog():
        if short_id(p["id"]) in st["hidden_products"]:
            continue
        vs = [v for v in p["variants"] if v["in_stock"] or ignore_stock]
        if vs:
            out.append({**p, "variants": vs})
    return out


def find_variant(db, wa_id, vid):
    for p in visible_products(db, wa_id):
        for v in p["variants"]:
            if short_id(v["id"]) == vid:
                return p, v
    return None, None


# ── session ──────────────────────────────────────────────────────────────────
def load(db, wa_id):
    r = db.execute(text("SELECT state, data, human_until, updated_at FROM wa_sessions WHERE wa_id = :w"), {"w": wa_id}).first()
    if not r:
        return {"state": "new", "data": {"cart": []}, "human_until": None}
    upd = r[3] if not isinstance(r[3], str) else datetime.fromisoformat(r[3])
    data = json.loads(r[1] or "{}")
    if upd and datetime.utcnow() - upd > timedelta(hours=SESSION_RESET_HOURS):
        data = {"cart": [], "last": data.get("last")}
        return {"state": "menu", "data": data, "human_until": None}
    hu = r[2] if not isinstance(r[2], str) else datetime.fromisoformat(r[2])
    data.setdefault("cart", [])
    return {"state": r[0], "data": data, "human_until": hu}


def save(db, wa_id, sess):
    now = datetime.utcnow()
    p = {"w": wa_id, "s": sess["state"], "d": json.dumps(sess["data"], ensure_ascii=False), "h": sess.get("human_until"), "t": now}
    if db.execute(text("SELECT 1 FROM wa_sessions WHERE wa_id = :w"), {"w": wa_id}).first():
        db.execute(text("UPDATE wa_sessions SET state = :s, data = :d, human_until = :h, updated_at = :t WHERE wa_id = :w"), p)
    else:
        db.execute(text("INSERT INTO wa_sessions (wa_id, state, data, human_until, updated_at) VALUES (:w, :s, :d, :h, :t)"), p)
    db.commit()


# ── helpers ──────────────────────────────────────────────────────────────────
def money(x):
    return f"${x:,.2f}"


def now_sgt():
    return datetime.now(SGT)


def cut_label(h, lang="en"):
    if lang == "zh":
        return f"{'上午' if h < 12 else '晚上' if h >= 18 else '下午'}{(h % 12) or 12}点"
    return f"{(h % 12) or 12}{'am' if h < 12 else 'pm'}"


def date_label(d, lang):
    today = now_sgt().date()
    wk_en = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][d.weekday()]
    wk_zh = "一二三四五六日"[d.weekday()]
    base = f"{d.day} {d.strftime('%b')} ({wk_en})" if lang != "zh" else f"{d.month}月{d.day}日（周{wk_zh}）"
    if d == today:
        return f"{t(lang, 'today')}, {base}" if lang != "zh" else f"{t(lang, 'today')} {base}"
    if d == today + timedelta(days=1):
        return f"{t(lang, 'tomorrow')}, {base}" if lang != "zh" else f"{t(lang, 'tomorrow')} {base}"
    return base


def available_dates(db):
    st = get_settings(db)
    n = now_sgt()
    first = n.date() if n.hour < st["cutoff_hour"] else n.date() + timedelta(days=1)
    return [first + timedelta(days=i) for i in range(st["days_ahead"] + (1 if first == n.date() else 0))][:10]


def preorder_date(cart):
    try:
        from app.preorder_date import find_date
    except ImportError:
        return None, False
    found = set()
    ref = now_sgt().date()
    for it in cart:
        d = find_date([it.get("variant_title") or ""], [it.get("title") or ""], ref)
        if d:
            found.add(d)
    if len(found) > 1:
        return None, True
    return (found.pop() if found else None), False


def totals(db, cart):
    st = get_settings(db)
    sub = round(sum(i["price"] * i["qty"] for i in cart), 2)
    free = st["free_threshold"] is not None and sub >= st["free_threshold"]
    fee = 0.0 if (free or not cart) else st["delivery_fee"]
    more = None if (free or st["free_threshold"] is None) else round(st["free_threshold"] - sub, 2)
    return sub, fee, round(sub + fee, 2), more


def item_line(i, lang):
    name = pname(i["title"], lang) + (f" · {i['variant_title']}" if i.get("variant_title") else "")
    return f"• {name} × {i['qty']} — {money(i['price'] * i['qty'])}"


def cart_text(db, cart, lang):
    if not cart:
        return t(lang, "cart_empty")
    sub, fee, tot, more = totals(db, cart)
    lines = [t(lang, "cart_title"), *[item_line(i, lang) for i in cart], "", f"{t(lang, 'subtotal')}: {money(sub)}",
             f"{t(lang, 'delivery')}: {t(lang, 'free') if fee == 0 else money(fee)}", f"*{t(lang, 'total')}: {money(tot)}*"]
    if more and more > 0:
        lines.append(t(lang, "free_more", amt=f"{more:,.2f}"))
    return "\n".join(lines)


def refresh_cart(db, wa_id, cart):
    """Re-price from Shopify; drop sold-out items. Returns (cart, changed)."""
    out, changed = [], False
    for i in cart:
        p, v = find_variant(db, wa_id, i["vid"])
        if not v:
            changed = True
            continue
        if abs(v["price"] - i["price"]) > 0.001:
            changed = True
        out.append({**i, "price": v["price"], "title": p["title"], "variant_title": v["title"]})
    return out, changed


def onemap(postal):
    try:
        r = requests.get("https://www.onemap.gov.sg/api/common/elastic/search", timeout=10,
                         params={"searchVal": postal, "returnGeom": "N", "getAddrDetails": "Y", "pageNum": 1})
        res = [x for x in (r.json().get("results") or []) if x.get("POSTAL") == postal]
        if not res:
            return None
        x = res[0]
        blk, road, bld = (x.get("BLK_NO") or "").strip(), (x.get("ROAD_NAME") or "").strip(), (x.get("BUILDING") or "").strip()
        parts = [f"{blk} {road}".strip()]
        if bld and bld.upper() != "NIL":
            parts.append(bld)
        return ", ".join(p for p in parts if p).title().replace("Blk", "Blk") + f", Singapore {postal}"
    except Exception as e:
        logger.warning(f"[WA bot] OneMap lookup failed: {e}")
        return None


def full_address(d):
    a = d.get("address") or ""
    unit = d.get("unit")
    return f"{unit} {a}".strip() if unit else a


def _digits(v):
    return re.sub(r"\D", "", v or "")


def new_ref():
    return "WA" + now_sgt().strftime("%y%m%d") + secrets.token_hex(2).upper()


# ── screens ──────────────────────────────────────────────────────────────────
def show_menu(db, w, lang):
    wa.send_buttons(w, t(lang, "menu"), [("m_order", t(lang, "b_order")), ("m_prices", t(lang, "b_prices")), ("m_human", t(lang, "b_human"))])


def show_products(db, w, lang, sess):
    ps = visible_products(db, w)
    if not ps:
        wa.send_text(w, t(lang, "none_available"))
        sess["state"] = "menu"
        return
    rows = [(f"p:{short_id(p['id'])}", pname(p["title"], lang)[:24], t(lang, "from", p=f"{min(v['price'] for v in p['variants']):,.2f}"))
            for p in ps[:10]]
    wa.send_list(w, t(lang, "pick_product"), t(lang, "b_view"), rows)
    sess["state"] = "pick_product"


def show_sizes(db, w, lang, sess, pid):
    p = next((x for x in visible_products(db, w) if short_id(x["id"]) == pid), None)
    if not p:
        wa.send_text(w, t(lang, "sold_out_item"))
        return show_products(db, w, lang, sess)
    vs = p["variants"]
    if len(vs) == 1:
        sess["data"]["vid"] = short_id(vs[0]["id"])
        return ask_qty(db, w, lang, sess, p, vs[0])
    lines = "\n".join(f"• {v['title']} — {money(v['price'])}" for v in vs)
    body = t(lang, "pick_size", name=pname(p["title"], lang), lines=lines)
    if len(vs) <= 3:
        wa.send_buttons(w, body, [(f"v:{short_id(v['id'])}", v["title"][:20]) for v in vs], image_url=p["image"])
    else:
        if p["image"]:
            wa.send_image(w, p["image"])
        wa.send_list(w, body, t(lang, "b_view"), [(f"v:{short_id(v['id'])}", v["title"][:24], money(v["price"])) for v in vs[:10]])
    sess["state"] = "pick_size"


def ask_qty(db, w, lang, sess, p, v):
    item = pname(p["title"], lang) + (f" · {v['title']}" if v["title"] else "")
    wa.send_buttons(w, t(lang, "ask_qty", item=item), [("q:1", "1"), ("q:2", "2"), ("q:3", "3")])
    sess["data"]["vid"] = short_id(v["id"])
    sess["state"] = "qty"


def show_cart(db, w, lang, sess, prefix_key=None):
    body = cart_text(db, sess["data"]["cart"], lang)
    if prefix_key:
        body = t(lang, prefix_key, cart=body)
    if sess["data"]["cart"]:
        wa.send_buttons(w, body, [("c_more", t(lang, "b_more")), ("c_checkout", t(lang, "b_checkout")), ("c_clear", t(lang, "b_clear"))])
        sess["state"] = "cart"
    else:
        wa.send_text(w, body)
        show_menu(db, w, lang)
        sess["state"] = "menu"


def ask_date(db, w, lang, sess):
    d, clash = preorder_date(sess["data"]["cart"])
    if clash:
        wa.send_text(w, t(lang, "preorder_clash"))
        return show_cart(db, w, lang, sess)
    if d:
        sess["data"]["date"] = d
        wa.send_text(w, t(lang, "preorder_date", d=date_label(date.fromisoformat(d), lang)))
        return after_date(db, w, lang, sess)
    st = get_settings(db)
    rows = [(f"d:{x.isoformat()}", date_label(x, lang)[:24], "") for x in available_dates(db)]
    wa.send_list(w, t(lang, "pick_date", cut=cut_label(st["cutoff_hour"], lang)), t(lang, "b_dates"), rows)
    sess["state"] = "date"


def after_date(db, w, lang, sess):
    last = sess["data"].get("last")
    if last and last.get("address") and not sess["data"].get("editing"):
        addr = f"{last.get('name')}\n{full_address(last)}\n📞 {last.get('phone')}"
        wa.send_buttons(w, t(lang, "reuse_addr", addr=addr), [("r_yes", t(lang, "b_yes")), ("r_change", t(lang, "b_change"))])
        sess["state"] = "reuse"
        return
    ask_name(db, w, lang, sess)


def ask_name(db, w, lang, sess):
    prof = sess["data"].get("profile_name")
    if prof:
        wa.send_buttons(w, t(lang, "ask_name"), [("n_profile", t(lang, "b_use", v=prof[:12]))])
    else:
        wa.send_text(w, t(lang, "ask_name"))
    sess["state"] = "name"


def ask_postal(db, w, lang, sess):
    wa.send_text(w, t(lang, "ask_postal"))
    sess["state"] = "postal"


def ask_unit(db, w, lang, sess):
    wa.send_buttons(w, t(lang, "ask_unit"), [("u_none", t(lang, "b_no_unit"))])
    sess["state"] = "unit"


def ask_phone(db, w, lang, sess):
    wa.send_buttons(w, t(lang, "ask_phone") + f"\n(+{w})", [("ph_this", t(lang, "b_this_number"))])
    sess["state"] = "phone"


def ask_notes(db, w, lang, sess):
    wa.send_buttons(w, t(lang, "ask_notes"), [("no_notes", t(lang, "b_no_notes"))])
    sess["state"] = "notes"


def show_summary(db, w, lang, sess):
    d = sess["data"]
    cart, changed = refresh_cart(db, w, d["cart"])
    d["cart"] = cart
    if not cart:
        wa.send_text(w, t(lang, "sold_out_item"))
        return show_products(db, w, lang, sess)
    if d.get("date") and not preorder_date(cart)[0] and date.fromisoformat(d["date"]) not in available_dates(db):
        wa.send_text(w, t(lang, "cutoff_passed", cut=cut_label(get_settings(db)["cutoff_hour"], lang)))
        return ask_date(db, w, lang, sess)
    sub, fee, tot, more = totals(db, cart)
    money_lines = f"{t(lang, 'subtotal')}: {money(sub)}\n{t(lang, 'delivery')}: {t(lang, 'free') if fee == 0 else money(fee)}\n*{t(lang, 'total')}: {money(tot)}*"
    body = t(lang, "summary", items="\n".join(item_line(i, lang) for i in cart), money=money_lines,
             date=date_label(date.fromisoformat(d["date"]), lang), name=d.get("name"), addr=full_address(d), phone=d.get("phone"),
             notes=f"\n📝 {d['notes']}" if d.get("notes") else "")
    if changed:
        body += "\n\n" + t(lang, "price_changed")
    wa.send_buttons(w, body, [("s_confirm", t(lang, "b_confirm")), ("s_edit", t(lang, "b_edit")), ("s_cancel", t(lang, "b_cancel"))])
    d.pop("editing", None)
    sess["state"] = "summary"


def confirm_order(db, w, lang, sess):
    d = sess["data"]
    cart, _ = refresh_cart(db, w, d["cart"])
    if not cart:
        wa.send_text(w, t(lang, "sold_out_item"))
        return show_products(db, w, lang, sess)
    sub, fee, tot, _ = totals(db, cart)
    ref = new_ref()
    now = datetime.utcnow()
    items = [{"name": pname(i["title"], "en") + (f" {i['variant_title']}" if i.get("variant_title") else ""), "quantity": i["qty"],
              "price": i["price"], "variant_id": i["vid"], "title": i["title"], "variant_title": i.get("variant_title")} for i in cart]
    db.execute(text("INSERT INTO wa_orders (ref, wa_id, status, lang, items_json, subtotal, fee, total, delivery_date, name, phone, address, "
                    "postal, unit, notes, created_at, updated_at) VALUES (:r, :w, 'awaiting_payment', :l, :i, :s, :f, :t, :d, :n, :p, :a, "
                    ":pc, :u, :no, :c, :c)"),
               {"r": ref, "w": w, "l": lang, "i": json.dumps(items, ensure_ascii=False), "s": sub, "f": fee, "t": tot, "d": d["date"],
                "n": d.get("name"), "p": d.get("phone"), "a": d.get("address"), "pc": d.get("postal"), "u": d.get("unit"),
                "no": d.get("notes"), "c": now})
    db.commit()
    ad = wa.latest_referral(db, w)
    if ad:
        db.execute(text("INSERT INTO wa_order_ads (ref, source_type, source_id, headline) VALUES (:r, :t, :s, :h)"),
                   {"r": ref, "t": ad["source_type"], "s": ad["source_id"], "h": ad["headline"]})
        db.commit()
    ddate = d["date"]
    d["last"] = {k: d.get(k) for k in ("name", "phone", "address", "postal", "unit")}
    d["cart"], d["order_ref"] = [], ref
    for k in ("date", "notes", "vid"):
        d.pop(k, None)
    sess["state"] = "awaiting_payment"
    if PAY_HANDLER:
        PAY_HANDLER(db, w, lang, ref)
    else:
        wa.send_text(w, t(lang, "confirmed_test", ref=ref))
    wa._alert(f"🧾 <b>WhatsApp bot order {ref}</b> (awaiting payment)\n{wa._esc(d['last'].get('name'))} · +{w}\n"
              + "\n".join(wa._esc(item_line(i, "en")) for i in cart)
              + f"\nTotal {money(tot)} · {wa._esc(date_label(date.fromisoformat(ddate), 'en'))}"
              + (f"\n📣 From ad: {wa._esc((ad['headline'] or ad['source_id'] or '')[:80])}" if ad else ""))


PAY_HANDLER = None  # stage 3: fn(db, wa_id, lang, ref) sends the payment link


# ── main handler ─────────────────────────────────────────────────────────────
GREET = {"hi", "hello", "hey", "menu", "start", "菜单", "你好", "开始", "main menu", "主菜单"}


def handle(db, w, name, m):
    _ensure(db)
    sess = load(db, w)
    d = sess["data"]
    if name:
        d["profile_name"] = name
    lang = wa.get_lang(db, w)
    rid = wa.reply_id(m) or ""
    raw = ((m.get("text") or {}).get("body") or "").strip() if m.get("type") == "text" else ""
    low = raw.lower()
    try:
        # human hand-over: stay quiet unless they ask for the menu
        if sess.get("human_until") and sess["human_until"] > datetime.utcnow() and low not in GREET:
            save(db, w, sess)
            return False
        sess["human_until"] = None
        if rid in ("lang_en", "lang_zh") or low in ("english", "中文"):
            lang = "zh" if (rid == "lang_zh" or low == "中文") else "en"
            wa.set_lang(db, w, lang)
            wa.send_text(w, t(lang, "lang_set"))
            show_menu(db, w, lang)
            sess["state"] = "menu"
            return True
        if not lang:
            wa.send_buttons(w, t("en", "choose_lang", n=f" {name}" if name else ""), [("lang_en", "English"), ("lang_zh", "中文")])
            sess["state"] = "lang"
            return True
        if low in GREET:
            show_menu(db, w, lang)
            sess["state"] = "menu"
            return True
        if low in ("cart", "购物车"):
            show_cart(db, w, lang, sess)
            return True
        if low in ("cancel", "取消"):
            d["cart"] = []
            wa.send_text(w, t(lang, "cancelled"))
            sess["state"] = "menu"
            return True

        st = sess["state"]
        if rid == "m_order" or rid == "c_more":
            show_products(db, w, lang, sess)
        elif rid == "m_prices":
            ps = visible_products(db, w)
            lines = "\n\n".join(f"*{pname(p['title'], lang)}*\n" + "\n".join(f"  {v['title'] or '—'}: {money(v['price'])}" for v in p["variants"])
                                for p in ps) or t(lang, "none_available")
            wa.send_text(w, t(lang, "price_list", lines=lines))
            show_menu(db, w, lang)
        elif rid == "m_human":
            sess["human_until"] = datetime.utcnow() + timedelta(hours=HUMAN_HOLD_HOURS)
            sess["state"] = "human"
            wa.send_text(w, t(lang, "human"))
            wa._alert(f"🙋 <b>WhatsApp: customer wants a person</b>\n{wa._esc(name or '')} (+{w})\nReply to them on WhatsApp (Telegram reply comes in a later stage).")
            save(db, w, sess)
            return False
        elif rid.startswith("p:"):
            show_sizes(db, w, lang, sess, rid[2:])
        elif rid.startswith("v:"):
            p, v = find_variant(db, w, rid[2:])
            if not v:
                wa.send_text(w, t(lang, "sold_out_item"))
                show_products(db, w, lang, sess)
            else:
                ask_qty(db, w, lang, sess, p, v)
        elif rid.startswith("q:") or (st == "qty" and raw):
            q = rid[2:] if rid.startswith("q:") else _digits(raw)
            if not q.isdigit() or not 1 <= int(q) <= 20:
                wa.send_text(w, t(lang, "bad_qty"))
            else:
                p, v = find_variant(db, w, d.get("vid", ""))
                if not v:
                    wa.send_text(w, t(lang, "sold_out_item"))
                    show_products(db, w, lang, sess)
                else:
                    ex = next((i for i in d["cart"] if i["vid"] == short_id(v["id"])), None)
                    if ex:
                        ex["qty"] = min(20, ex["qty"] + int(q))
                    else:
                        d["cart"].append({"vid": short_id(v["id"]), "title": p["title"], "variant_title": v["title"], "price": v["price"], "qty": int(q)})
                    show_cart(db, w, lang, sess, prefix_key="added")
        elif rid == "c_clear":
            d["cart"] = []
            wa.send_text(w, t(lang, "cleared"))
            show_menu(db, w, lang)
            sess["state"] = "menu"
        elif rid == "c_checkout":
            if not d["cart"]:
                show_cart(db, w, lang, sess)
            else:
                ask_date(db, w, lang, sess)
        elif rid.startswith("d:"):
            dd = rid[2:]
            if date.fromisoformat(dd) not in available_dates(db):
                wa.send_text(w, t(lang, "cutoff_passed", cut=cut_label(get_settings(db)["cutoff_hour"], lang)))
                ask_date(db, w, lang, sess)
            else:
                d["date"] = dd
                if d.get("editing") == "date":
                    show_summary(db, w, lang, sess)
                else:
                    after_date(db, w, lang, sess)
        elif rid == "r_yes":
            d.update({k: (d.get("last") or {}).get(k) for k in ("name", "phone", "address", "postal", "unit")})
            ask_notes(db, w, lang, sess)
        elif rid == "r_change":
            ask_name(db, w, lang, sess)
        elif rid == "n_profile" or (st == "name" and raw):
            d["name"] = (d.get("profile_name") if rid == "n_profile" else raw)[:60]
            ask_postal(db, w, lang, sess)
        elif st == "postal" and raw:
            pc = _digits(raw)
            if len(pc) != 6:
                wa.send_text(w, t(lang, "bad_postal"))
            else:
                addr = onemap(pc)
                d["postal"] = pc
                if addr:
                    d["address_guess"] = addr
                    wa.send_buttons(w, t(lang, "confirm_addr", addr=addr), [("a_yes", t(lang, "b_yes")), ("a_type", t(lang, "b_no_type"))])
                    sess["state"] = "confirm_addr"
                else:
                    wa.send_text(w, t(lang, "ask_full_addr"))
                    sess["state"] = "full_addr"
        elif rid == "a_yes":
            d["address"] = d.pop("address_guess", "")
            ask_unit(db, w, lang, sess)
        elif rid == "a_type":
            wa.send_text(w, t(lang, "ask_full_addr"))
            sess["state"] = "full_addr"
        elif st == "full_addr" and raw:
            pc = d.get("postal") or ""
            d["address"] = raw[:200] + (f", Singapore {pc}" if pc and pc not in raw else "")
            ask_unit(db, w, lang, sess)
        elif rid == "u_none" or (st == "unit" and raw):
            d["unit"] = None if rid == "u_none" else raw[:30]
            if d.get("editing") == "address":
                show_summary(db, w, lang, sess)
            else:
                ask_phone(db, w, lang, sess)
        elif rid == "ph_this" or (st == "phone" and raw):
            ph = w if rid == "ph_this" else _digits(raw)
            if rid != "ph_this":
                ph = ph[-8:] if len(ph) >= 8 else ph
                if not re.fullmatch(r"[3689]\d{7}", ph):
                    wa.send_text(w, t(lang, "bad_phone"))
                    save(db, w, sess)
                    return True
                ph = "65" + ph
            d["phone"] = "+" + ph
            ask_notes(db, w, lang, sess)
        elif rid == "no_notes" or (st == "notes" and raw):
            d["notes"] = None if rid == "no_notes" else raw[:200]
            show_summary(db, w, lang, sess)
        elif rid == "s_confirm" and st == "summary":
            confirm_order(db, w, lang, sess)
        elif rid == "s_edit":
            wa.send_buttons(w, t(lang, "edit_what"), [("e_items", t(lang, "b_e_items")), ("e_date", t(lang, "b_e_date")), ("e_addr", t(lang, "b_e_addr"))])
            sess["state"] = "edit"
        elif rid == "e_items":
            d["editing"] = "items"
            show_cart(db, w, lang, sess)
        elif rid == "e_date":
            d["editing"] = "date"
            ask_date(db, w, lang, sess)
        elif rid == "e_addr":
            d["editing"] = "address"
            ask_postal(db, w, lang, sess)
        elif rid == "s_cancel":
            d["cart"] = []
            wa.send_text(w, t(lang, "cancelled"))
            sess["state"] = "menu"
        else:
            # Anything the bot doesn't recognise (an ad's pre-filled text, a question, an old button) opens the menu.
            show_menu(db, w, lang)
            sess["state"] = "menu"
        return True
    finally:
        save(db, w, sess)


# ── admin ────────────────────────────────────────────────────────────────────
@router.get("/admin/wa-bot/settings")
def api_get(_=Depends(require_admin_key)):
    db = SessionLocal()
    try:
        st = get_settings(db)
        prods = [{"id": short_id(p["id"]), "title": p["title"], "sizes": len(p["variants"]),
                  "in_stock": sum(1 for v in p["variants"] if v["in_stock"]), "hidden": short_id(p["id"]) in st["hidden_products"]}
                 for p in catalog(force=True)]
        return {**st, "products": prods, "mode": wa.cfg("WA_BOT_MODE", "test")}
    finally:
        db.close()


@router.post("/admin/wa-bot/settings")
def api_save(payload: dict = Body(...), _=Depends(require_admin_key)):
    db = SessionLocal()
    try:
        return save_settings(db, payload)
    finally:
        db.close()


@router.get("/admin/wa-bot/orders")
def api_orders(limit: int = 30, _=Depends(require_admin_key)):
    db = SessionLocal()
    try:
        _ensure(db)
        rows = db.execute(text("SELECT ref, wa_id, status, total, delivery_date, name, created_at FROM wa_orders ORDER BY created_at DESC LIMIT :l"),
                          {"l": min(limit, 200)})
        return [dict(zip(("ref", "wa_id", "status", "total", "delivery_date", "name", "created_at"), r)) for r in rows]
    finally:
        db.close()


@router.get("/admin/wa-bot/ads")
def api_ads(days: int = 30, _=Depends(require_admin_key)):
    """Per ad: chats started, orders placed, orders paid, paid revenue (last `days` days)."""
    db = SessionLocal()
    try:
        _ensure(db)
        wa._ensure(db)
        since = datetime.utcnow() - timedelta(days=max(1, min(days, 365)))
        ads = {}
        for st, sid, head, w in db.execute(text("SELECT source_type, source_id, headline, wa_id FROM wa_referrals WHERE created_at >= :s"), {"s": since}):
            a = ads.setdefault(sid or head or "?", {"source_type": st, "source_id": sid, "headline": head, "chats": set(), "orders": 0,
                                                   "paid": 0, "revenue": 0.0})
            a["chats"].add(w)
            a["headline"] = a["headline"] or head
        for ref, st, sid, head, status, total in db.execute(text(
                "SELECT a.ref, a.source_type, a.source_id, a.headline, o.status, o.total FROM wa_order_ads a JOIN wa_orders o ON o.ref = a.ref "
                "WHERE o.created_at >= :s"), {"s": since}):
            a = ads.setdefault(sid or head or "?", {"source_type": st, "source_id": sid, "headline": head, "chats": set(), "orders": 0,
                                                   "paid": 0, "revenue": 0.0})
            a["orders"] += 1
            if status in ("paid", "part_refunded"):
                a["paid"] += 1
                a["revenue"] += float(total or 0)
        out = [{**{k: v for k, v in a.items() if k != "chats"}, "chats": len(a["chats"]), "revenue": round(a["revenue"], 2)} for a in ads.values()]
        return sorted(out, key=lambda x: (-x["revenue"], -x["chats"]))
    finally:
        db.close()


def install(app):
    app.include_router(router)
    wa.BOT_HANDLER = handle
