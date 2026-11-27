"""Read a pre-order delivery date from TikTok SKU / product names, e.g. 'MSW x2 + Black Gold x1, 23 Dec'.
Only a single clear date counts: ranges like '23-26 Dec' or two different dates are ignored."""
import re
from datetime import date, datetime, timedelta

_MON = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_M = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY_MON = re.compile(r"(?<![\d/])(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?" + _M + r"(?![a-z])", re.I)
_MON_DAY = re.compile(r"(?<![a-z])" + _M + r"\s*(\d{1,2})(?:st|nd|rd|th)?(?!\d)", re.I)
_RANGE_BEFORE = re.compile(r"(?:(?<![a-z\d])\d{1,2}(?:st|nd|rd|th)?|" + _M + r")\s*(?:-|–|—|~|to)\s*$", re.I)
_RANGE_AFTER = re.compile(r"^\s*(?:-|–|—|~|to)\s*(?:\d|" + _M + ")", re.I)
MAX_DAYS_AHEAD = 120


def _dates_in(text, ref):
    found = set()
    for rx, di, mi in ((_DAY_MON, 1, 2), (_MON_DAY, 2, 1)):
        for m in rx.finditer(text or ""):
            if _RANGE_BEFORE.search(text[:m.start()]) or _RANGE_AFTER.search(text[m.end():]):
                continue
            try:
                day, mon = int(m.group(di)), _MON[m.group(mi).lower()[:3]]
                d = date(ref.year, mon, day)
            except (ValueError, KeyError):
                continue
            if d < ref - timedelta(days=30):
                try:
                    d = date(ref.year + 1, mon, day)
                except ValueError:
                    continue
            if ref <= d <= ref + timedelta(days=MAX_DAYS_AHEAD):
                found.add(d)
    return found


def find_date(sku_texts, title_texts, ref):
    """ISO date string if exactly one clear date is found (SKU names first, then titles), else None."""
    for texts in (sku_texts, title_texts):
        found = set()
        for t in texts:
            found |= _dates_in(t, ref)
        if len(found) == 1:
            return found.pop().isoformat()
        if len(found) > 1:
            return None
    return None


def order_ref_date(order):
    ts = order.get("paid_time") or order.get("create_time")
    try:
        return (datetime.utcfromtimestamp(int(ts)) + timedelta(hours=8)).date()
    except Exception:
        return (datetime.utcnow() + timedelta(hours=8)).date()


def preorder_date_from_tiktok(order):
    """For connectors/tiktok_shop.py: pre-order date of a TikTok API order, or None (= deliver today)."""
    try:
        items = order.get("line_items") or []
        return find_date([i.get("sku_name") or "" for i in items], [i.get("product_name") or "" for i in items],
                         order_ref_date(order))
    except Exception:
        return None


def preorder_date_from_items(items_json, ref):
    """For orders already saved: names look like 'Product - SKU [seller sku]'."""
    import json
    try:
        names = [str(i.get("name") or "") for i in json.loads(items_json or "[]")]
    except Exception:
        return None
    skus = [n.split(" - ", 1)[1] if " - " in n else "" for n in names]
    titles = [n.split(" - ", 1)[0] for n in names]
    return find_date(skus, titles, ref)
