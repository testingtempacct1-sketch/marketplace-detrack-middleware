"""/health/uptime: tiny check for UptimeRobot's free HTTP monitor.
200 "OK" when the app and database work, 503 when the database does not answer (so the monitor alerts)."""
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse
from sqlalchemy import text

from app.database import SessionLocal

router = APIRouter()


@router.api_route("/health/uptime", methods=["GET", "HEAD"], include_in_schema=False)
def uptime():
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        return PlainTextResponse("OK")
    except Exception:
        return PlainTextResponse("DATABASE DOWN", status_code=503)
    finally:
        db.close()


def install(app):
    app.include_router(router)
