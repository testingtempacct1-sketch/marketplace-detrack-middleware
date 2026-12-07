"""Order tracking on the website (www.zenzufudurians.com.sg/pages/track).

- /track/<token>?embed=1  -> the normal tracking page, made to sit inside the website page (iframe):
                             no green header, reports its height to the website, framing allowed only by our site.
- /track/<token>          -> once TRACK_SITE_URL is set in .env.whatsapp, forwards to <site>?t=<token>, so every
                             existing link (WhatsApp templates, admin bot, dashboard) opens on the website.
                             Without TRACK_SITE_URL nothing changes.
- POST /public/track-lookup {"order": "...", "phone": "..."} -> {"ok": true, "t": token} when the order number AND
                             the phone number match one order. Rate-limited per visitor and overall.
- WhatsApp text messages use the website link once TRACK_SITE_URL is set.
- Meta Conversions API: a 'TrackOrder' event (hashed phone) when a tracking page is opened on the website, once
  META_PIXEL_ID and META_CAPI_TOKEN are set in .env.whatsapp (optional META_CAPI_TEST_CODE for Events Manager tests).
"""
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import requests

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.database import SessionLocal
from app.models import OrderSync, TrackingToken

logger = logging.getLogger(__name__)
router = APIRouter()

ENV_FILE = Path(__file__).resolve().parent.parent / ".env.whatsapp"
SITE_ORIGINS = ("https://www.zenzufudurians.com.sg", "https://zenzufudurians.com.sg")
FRAME_ANCESTORS = " ".join(SITE_ORIGINS) + " https://*.myshopify.com https://admin.shopify.com"
TRACK_RE = re.compile(r"/track/([A-Za-z0-9_-]{8,64})/?")

DARK = """<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@500;600;700&family=DM+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<style>
.header{display:none!important}
html,body{height:auto!important;background:#1C1A17!important;color:#F6EFE2!important;font-family:'DM Sans',-apple-system,sans-serif!important}
.status-bar{background:#1C1A17!important;border-bottom:1px solid #5A5246!important;color:#F6EFE2!important}
.status-text{font-family:'Cormorant Garamond',Georgia,serif!important;font-size:22px!important;font-weight:600!important;color:#F6EFE2!important}
.info-card{background:#1C1A17!important;border:1px solid #5A5246!important;color:#F6EFE2!important}
.info-label{color:#E3A82B!important;text-transform:uppercase;letter-spacing:.06em;font-size:11px!important}
.info-value{color:#F6EFE2!important}
.info-card div[style*="color:#666"]{color:#F6EFE2!important;opacity:.7}
.info-card img{background:#2a2722!important}
.refresh-btn{background:transparent!important;color:#E3A82B!important;border:1px solid #E3A82B!important;font-family:'DM Sans',sans-serif!important;font-weight:600}
#map{border-top:1px solid #5A5246;border-bottom:1px solid #5A5246}
.leaflet-tile{filter:invert(1) hue-rotate(180deg) brightness(.85) contrast(.9)}
.leaflet-container{background:#1C1A17!important}
.leaflet-popup-content-wrapper,.leaflet-popup-tip{background:#1C1A17!important;color:#F6EFE2!important;border:1px solid #5A5246}
a{color:#E3A82B}
</style>"""
EMBED = (DARK.encode() + b"<script>(function(){var last=0;"
         b"function s(){try{var h=Math.ceil(document.body.getBoundingClientRect().height);if(h&&h!==last){last=h;"
         b"parent.postMessage({zzfTrackHeight:h},'*')}}catch(e){}}window.addEventListener('load',s);"
         b"window.addEventListener('resize',s);setTimeout(s,600);setTimeout(s,2000);setTimeout(s,5000);})();</script>")

_cache = {"at": 0.0, "vals": {}}


def setting(name):
    """Values from .env.whatsapp (re-read every minute, so no restart is needed to switch things on/off)."""
    if time.time() - _cache["at"] > 60:
        vals = {}
        try:
            for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
                k, _, v = line.partition("=")
                if k.strip() and not k.strip().startswith("#"):
                    vals[k.strip()] = v.strip().strip('"').strip("'")
        except FileNotFoundError:
            pass
        _cache.update(at=time.time(), vals=vals)
    return _cache["vals"].get(name, "")


def site_url():
    site = setting("TRACK_SITE_URL")
    return site if site.startswith("https://") else ""


def site_link(token):
    site = site_url()
    return f"{site}?t={token}" if site else None


# ── lookup ──────────────────────────────────────────────────────────────────

_lock = threading.Lock()
_fails = {}            # ip -> deque of failed attempt times
_all = deque()         # every lookup (overall cap)
IP_FAILS, IP_WINDOW = 8, 900
ALL_MAX, ALL_WINDOW = 300, 3600


def _ip(request):
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[-1].strip()       # the address nginx saw
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


def _limited(ip):
    now = time.time()
    with _lock:
        while _all and now - _all[0] > ALL_WINDOW:
            _all.popleft()
        q = _fails.get(ip)
        while q and now - q[0] > IP_WINDOW:
            q.popleft()
        if len(_all) >= ALL_MAX or (q and len(q) >= IP_FAILS):
            return True
        _all.append(now)
        return False


def _failed(ip):
    with _lock:
        _fails.setdefault(ip, deque()).append(time.time())
        if len(_fails) > 5000:
            _fails.clear()


def _norm(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _ref(o):
    try:
        from app.wa_updates import order_ref
        return order_ref(o)
    except Exception:
        return None


def find_order(db, order_no, phone):
    q, digits = _norm(order_no), re.sub(r"\D", "", phone or "")[-8:]
    if len(q) < 3 or len(digits) < 8:
        return None
    since = datetime.utcnow() - timedelta(days=180)
    rows = (db.query(OrderSync).filter(OrderSync.phone.contains(digits[-4:]))
            .filter(OrderSync.created_at >= since).order_by(OrderSync.id.desc()).limit(500).all())
    for o in rows:
        if re.sub(r"\D", "", o.phone or "")[-8:] != digits:
            continue
        keys = {_norm(o.shopify_order_name), _norm(o.source_order_id), _norm(o.detrack_do_number), _norm(_ref(o))} - {""}
        if q in keys:
            return o
    return None


def get_token(db, order_sync_id):
    t = db.query(TrackingToken).filter(TrackingToken.order_sync_id == order_sync_id).first()
    if not t:
        t = TrackingToken(order_sync_id=order_sync_id, token=secrets.token_urlsafe(16))
        db.add(t)
        db.commit()
    return t.token


def _cors(resp, request):
    origin = request.headers.get("origin", "")
    if origin in SITE_ORIGINS or origin.endswith(".myshopify.com"):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


@router.options("/public/track-lookup")
def lookup_options(request: Request):
    return _cors(Response(status_code=204), request)


@router.post("/public/track-lookup")
async def lookup(request: Request):
    ip = _ip(request)
    if _limited(ip):
        return _cors(JSONResponse({"ok": False, "error": "Too many tries. Please wait 15 minutes, or WhatsApp us at +65 8010 1910."}, status_code=429), request)
    try:
        data = json.loads((await request.body()).decode("utf-8") or "{}")
    except Exception:
        data = {}
    order_no, phone = str(data.get("order", ""))[:60], str(data.get("phone", ""))[:30]
    db = SessionLocal()
    try:
        o = find_order(db, order_no, phone)
        if not o:
            _failed(ip)
            return _cors(JSONResponse({"ok": False, "error": "We couldn't find that order. Please check the order number and the phone number used for the order."}), request)
        return _cors(JSONResponse({"ok": True, "t": get_token(db, o.id)}), request)
    except Exception as e:
        logger.error(f"[TrackSite] lookup failed: {e}")
        return _cors(JSONResponse({"ok": False, "error": "Something went wrong. Please try again."}, status_code=500), request)
    finally:
        db.close()



# ── Meta Conversions API: 'TrackOrder' when a customer opens their tracking page on the website ───────────────

_capi_sent = {}


def _sha(v):
    return hashlib.sha256(v.encode("utf-8")).hexdigest()


def _capi_phone(phone):
    if not phone or "*" in phone:
        return None
    d = re.sub(r"\D", "", phone)
    if len(d) == 8 and d[0] in "3689":
        d = "65" + d
    return d if len(d) >= 10 else None


def capi_track_open(token, ip, ua, fbp="", fbc=""):
    """Runs in a background thread. At most one event per tracking link per 12 hours."""
    pixel, key = setting("META_PIXEL_ID"), setting("META_CAPI_TOKEN")
    if not pixel or not key:
        return
    now = time.time()
    if now - _capi_sent.get(token, 0) < 12 * 3600:
        return
    _capi_sent[token] = now
    if len(_capi_sent) > 20000:
        _capi_sent.clear()
    db = SessionLocal()
    try:
        t = db.query(TrackingToken).filter(TrackingToken.token == token).first()
        o = db.get(OrderSync, t.order_sync_id) if t else None
        ph = _capi_phone(o.phone) if o else None
        if not o or not ph:
            return
        user = {"ph": [_sha(ph)], "client_ip_address": ip, "client_user_agent": ua[:500]}
        if o.customer_name:
            first = re.sub(r"[^a-z]", "", o.customer_name.split()[0].lower()) if o.customer_name.split() else ""
            if first:
                user["fn"] = [_sha(first)]
        user["country"] = [_sha("sg")]
        if re.fullmatch(r"fb\.\d\.\d+\.[A-Za-z0-9_.-]{1,200}", fbp or ""):
            user["fbp"] = fbp
        if re.fullmatch(r"fb\.\d\.\d+\.[A-Za-z0-9_.-]{1,500}", fbc or ""):
            user["fbc"] = fbc
        event = {"event_name": "TrackOrder", "event_time": int(now), "action_source": "website",
                 "event_id": f"track-{token}-{datetime.utcnow():%Y%m%d}",
                 "event_source_url": site_link(token) or f"https://api.zenzufudurians.com.sg/track/{token}",
                 "user_data": user,
                 "custom_data": {"order_status": o.delivery_status or "", "source": o.source or "",
                                 "value": float(o.order_value) if o.order_value else 0, "currency": "SGD"}}
        body = {"data": [event]}
        test = setting("META_CAPI_TEST_CODE")
        if test:
            body["test_event_code"] = test
        r = requests.post(f"https://graph.facebook.com/v25.0/{pixel}/events", params={"access_token": key}, json=body, timeout=15)
        if r.status_code != 200:
            logger.warning(f"[TrackSite] Meta event failed: {r.text[:300]}")
    except Exception as e:
        logger.warning(f"[TrackSite] Meta event error: {e}")
    finally:
        db.close()

# ── install ─────────────────────────────────────────────────────────────────

def install(app):
    app.include_router(router)

    @app.middleware("http")
    async def _track_site(request: Request, call_next):
        m = TRACK_RE.fullmatch(request.url.path)
        if not m or request.method not in ("GET", "HEAD"):
            return await call_next(request)
        if request.query_params.get("embed") != "1":
            link = site_link(m.group(1))
            return RedirectResponse(link, status_code=302) if link else await call_next(request)
        resp = await call_next(request)
        body = b"".join([chunk async for chunk in resp.body_iterator])
        if resp.status_code == 200:
            body = body.replace(b"</body>", EMBED + b"</body>", 1)
            if request.method == "GET":
                qp = request.query_params
                threading.Thread(target=capi_track_open, args=(m.group(1), _ip(request), request.headers.get("user-agent", ""),
                                                               qp.get("fbp", ""), qp.get("fbc", "")), daemon=True).start()
        headers = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-length", "x-frame-options", "content-security-policy")}
        headers["Content-Security-Policy"] = "frame-ancestors " + FRAME_ANCESTORS
        return Response(body, status_code=resp.status_code, headers=headers)

    # WhatsApp text messages (inside the 24h window) carry the website link once it is switched on.
    try:
        import app.wa_updates as wu
        if not getattr(wu.tracking_url, "_site", False):
            orig = wu.tracking_url

            def tracking_url(db, order_sync_id):
                token, url = orig(db, order_sync_id)
                return token, site_link(token) or url
            tracking_url._site = True
            wu.tracking_url = tracking_url
    except Exception as e:
        logger.warning(f"[TrackSite] WhatsApp link hook not installed: {e}")
