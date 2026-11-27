import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.sync_service import auto_retry_failed_detrack_jobs

logger = logging.getLogger(__name__)

SGT = ZoneInfo("Asia/Singapore")

_scheduler: BackgroundScheduler | None = None


def _run_retry_job() -> None:
    """Background job that runs every 5 minutes to retry failed Detrack syncs."""
    db: Session = SessionLocal()
    try:
        results = auto_retry_failed_detrack_jobs(db)
        if results["attempted"] > 0:
            logger.info(
                f"[Scheduler] Retry run complete — "
                f"attempted={results['attempted']}, "
                f"succeeded={results['succeeded']}, "
                f"failed={results['failed']}, "
                f"permanent={results['permanent']}"
            )
    except Exception as exc:
        logger.error(f"[Scheduler] Retry job error: {exc}")
    finally:
        db.close()


def _run_daily_delivery_alert():
    """Send Telegram alert at 1pm SGT with today's pending deliveries."""
    from app.database import SessionLocal
    from app.models import OrderSync
    from app.telegram_client import send_telegram_message
    from datetime import datetime, timezone, timedelta

    sgt = timezone(timedelta(hours=8))
    today = datetime.now(sgt).date().isoformat()

    db = SessionLocal()
    try:
        orders = db.query(OrderSync).filter(
            OrderSync.delivery_date == today,
            OrderSync.sync_status.in_(["sent_to_detrack", "internal", "whatsapp_order", "print_only"]),
            OrderSync.delivery_status.in_(["info_recv", "created", "out_for_delivery"]),
        ).all()

        if not orders:
            send_telegram_message(f"📦 No pending deliveries for today ({today})")
            return

        msg = f"📦 TODAY'S PENDING DELIVERIES ({today})\n"
        msg += f"Total: {len(orders)} orders\n\n"

        for order in orders:
            msg += f"• {order.detrack_do_number} — {order.customer_name}\n"

        send_telegram_message(msg)
    finally:
        db.close()


def _run_daily_summary() -> None:
    """Background job that runs at 9am SGT to send a daily Telegram summary."""
    from app.models import OrderSync
    from app.telegram_client import send_daily_summary

    db: Session = SessionLocal()
    try:
        today_sgt = datetime.now(SGT).strftime("%Y-%m-%d")

        total = db.query(OrderSync).count()

        rows = (
            db.query(OrderSync.source, OrderSync.sync_status, func.count(OrderSync.id))
            .group_by(OrderSync.source, OrderSync.sync_status)
            .all()
        )

        by_source = {}
        for source, status, count in rows:
            source = source or "unknown"
            if source not in by_source:
                by_source[source] = {"total": 0}
            by_source[source][status] = count
            by_source[source]["total"] += count

        completed = (
            db.query(OrderSync)
            .filter(OrderSync.delivery_status == "completed")
            .count()
        )
        cancelled = (
            db.query(OrderSync)
            .filter(OrderSync.sync_status == "cancelled")
            .count()
        )
        failed = (
            db.query(OrderSync)
            .filter(OrderSync.sync_status == "detrack_failed")
            .count()
        )
        permanent = (
            db.query(OrderSync)
            .filter(OrderSync.sync_status == "detrack_failed_permanent")
            .count()
        )

        send_daily_summary(
            date_sgt=today_sgt,
            total_orders=total,
            by_source=by_source,
            completed=completed,
            cancelled=cancelled,
            failed=failed,
            permanent=permanent,
        )

        logger.info(f"[Scheduler] Daily summary sent for {today_sgt}.")

    except Exception as exc:
        logger.error(f"[Scheduler] Daily summary error: {exc}")
    finally:
        db.close()


def _run_print_retry_job() -> None:
    """
    Background job that runs every 5 minutes.
    Checks if printer is online, then retries failed label prints.
    """
    from app.printnode_client import get_printer_info, print_shipping_label
    from app.models import OrderSync

    db: Session = SessionLocal()
    try:
        # Check if PrintNode is configured
        from app.config import settings
        if settings.use_print_queue or not settings.printnode_api_key or not settings.printnode_printer_id:
            return

        # Check if printer is online
        printer = get_printer_info()
        if not printer:
            logger.debug("[Scheduler] Printer not found — skipping print retry.")
            return

        # Check printer state - must be online not offline/disconnected
        printer_state = printer.get("state", "")
        if printer_state != "online":
            logger.debug(f"[Scheduler] Printer state: {printer_state} — skipping print retry.")
            return

        # Find orders with failed label prints
        failed_prints = (
            db.query(OrderSync)
            .filter(OrderSync.label_printed == "failed")
            .filter(OrderSync.sync_status != "cancelled")
            .all()
        )

        if not failed_prints:
            return

        logger.info(f"[Scheduler] Printer online — retrying {len(failed_prints)} failed label(s).")

        # Mark all as "printing" immediately to prevent duplicate submissions
        for order in failed_prints:
            order.label_printed = "printing"
        db.commit()

        success = 0
        for order in failed_prints:
            result = print_shipping_label(order)
            if result.get("printed"):
                order.label_printed = ("queued" if result.get("queued") else "printed")
                order.label_print_error = None
                success += 1
                logger.info(f"[Scheduler] Label reprinted for order #{order.id} — {order.detrack_do_number}")
            else:
                order.label_printed = "failed"
                order.label_print_error = result.get("reason")
            db.commit()

        if success > 0:
            logger.info(f"[Scheduler] Print retry complete — {success}/{len(failed_prints)} succeeded.")

    except Exception as exc:
        logger.error(f"[Scheduler] Print retry job error: {exc}")
    finally:
        db.close()


def _run_token_refresh():
    """Auto-refresh TikTok access token daily."""
    try:
        from app.tiktok_shop_client import refresh_access_token
        from app.config import settings
        import re

        result = refresh_access_token()
        data = result.get('data', {})
        new_token = data.get('access_token')
        new_refresh = data.get('refresh_token')

        if new_token and new_refresh:
            # Update .env file
            env_path = '/opt/marketplace-detrack-middleware/.env'
            with open(env_path, 'r') as f:
                env_content = f.read()
            env_content = re.sub(r'TIKTOK_ACCESS_TOKEN=.*', f'TIKTOK_ACCESS_TOKEN={new_token}', env_content)
            env_content = re.sub(r'TIKTOK_REFRESH_TOKEN=.*', f'TIKTOK_REFRESH_TOKEN={new_refresh}', env_content)
            with open(env_path, 'w') as f:
                f.write(env_content)
            # Update settings in memory so new token is used immediately
            from app.config import settings
            settings.tiktok_access_token = new_token
            settings.tiktok_refresh_token = new_refresh
            logger.info(f"[TikTok] Access token refreshed successfully")
        else:
            logger.error(f"[TikTok] Token refresh failed — no token in response")
            from app.reliability import _throttled_alert
            _throttled_alert("token", "\u26a0 TIKTOK TOKEN REFRESH FAILED\n"
                "TikTok did not return a new token. Orders will stop arriving when the current one expires.\n"
                "Re-authorise the TikTok app and update TIKTOK_ACCESS_TOKEN / TIKTOK_REFRESH_TOKEN in .env.")
    except Exception as e:
        logger.error(f"[TikTok] Token refresh error: {e}")
        try:
            from app.reliability import _throttled_alert
            _throttled_alert("token", "\u26a0 TIKTOK TOKEN REFRESH FAILED\n"
                f"Error: {str(e)[:300]}\n"
                "Orders will stop arriving when the current token expires. Re-authorise the TikTok app and update .env.")
        except Exception:
            pass


def _run_shop_token_refresh():
    """Daily: renew the access tokens of the extra TikTok shops (label-only)."""
    try:
        from app.tiktok_shops import refresh_shop_tokens
        results = refresh_shop_tokens()
        if results:
            logger.info(f"[TikTokShops] Token refresh: {results}")
    except Exception as e:
        logger.error(f"[TikTokShops] Token refresh error: {e}")


def _run_tracking_link_sync():
    """Sync tracking links and driver names for today's orders missing them."""
    from app.database import SessionLocal
    from app.models import OrderSync
    from app.detrack_client import get_detrack_job
    from datetime import datetime, timezone, timedelta
    import time

    sgt = timezone(timedelta(hours=8))
    today = datetime.now(sgt).date().isoformat()

    db = SessionLocal()
    try:
        orders = db.query(OrderSync).filter(
            OrderSync.detrack_job_id.isnot(None),
            OrderSync.delivery_date == today,
            (OrderSync.tracking_link.is_(None)) | (OrderSync.assigned_driver.is_(None)),
        ).all()

        if not orders:
            db.close()
            return

        updated = 0
        for order in orders:
            try:
                job = get_detrack_job(order.detrack_job_id)
                if job:
                    if job.get('tracking_link') and not order.tracking_link:
                        order.tracking_link = job.get('tracking_link')
                        updated += 1
                    if job.get('assign_to') and not order.assigned_driver:
                        order.assigned_driver = job.get('assign_to')
                        updated += 1
                time.sleep(0.2)
            except Exception:
                pass

        db.commit()
        if updated:
            logger.info(f"[TrackingSync] Updated {updated} orders with tracking/driver info")
    finally:
        db.close()


def _run_tiktok_sync():
    """Backup sync: make sure TikTok knows about orders the driver app shipped or delivered.
    Looks back 7 days and remembers what it has done in order_sync.tiktok_synced."""
    from app.tiktok_shop_client import ship_package, get_order_detail, deliver_package
    from app.database import SessionLocal
    from app.models import OrderSync
    from datetime import datetime, timezone, timedelta
    import re, time
    db = SessionLocal()
    try:
        sgt = timezone(timedelta(hours=8))
        since = (datetime.now(sgt).date() - timedelta(days=7)).isoformat()
        orders = db.query(OrderSync).filter(
            OrderSync.source == "tiktok_shop",
            OrderSync.delivery_status.in_(["completed", "out_for_delivery"]),
            OrderSync.remarks.contains("TikTok Order ID:"),
            OrderSync.delivery_date >= since,
            (OrderSync.tiktok_synced.is_(None))
            | ((OrderSync.delivery_status == "completed") & (OrderSync.tiktok_synced == "shipped")),
        ).all()

        if not orders:
            return

        logger.info(f"[TikTok Sync] Found {len(orders)} orders to sync")
        success = 0
        failed = 0
        skipped = 0

        for order in orders:
            try:
                m = re.search(r"TikTok Order ID:(\d+)", order.remarks or "")
                if not m:
                    order.tiktok_synced = "skipped"
                    db.commit()
                    skipped += 1
                    continue
                tiktok_order_id = m.group(1)
                orders_list = get_order_detail([tiktok_order_id]).get("orders", [])
                if not orders_list:
                    skipped += 1  # TikTok does not have it yet, try again next run
                    continue
                tiktok_status = orders_list[0].get("status")
                packages = orders_list[0].get("packages", [])

                if order.delivery_status == "completed":
                    if tiktok_status in ("DELIVERED", "COMPLETED"):
                        order.tiktok_synced = "delivered"
                    elif tiktok_status in ("AWAITING_SHIPMENT", "IN_TRANSIT"):
                        if not packages:
                            skipped += 1
                            continue
                        for pkg in packages:
                            if tiktok_status == "AWAITING_SHIPMENT":
                                ship_package(pkg.get("id"), tiktok_order_id)
                                time.sleep(1)
                            deliver_package(pkg.get("id"))
                        order.tiktok_synced = "delivered"
                        success += 1
                    else:
                        order.tiktok_synced = "skipped"
                        skipped += 1
                else:
                    if tiktok_status == "AWAITING_SHIPMENT":
                        if not packages:
                            skipped += 1
                            continue
                        for pkg in packages:
                            ship_package(pkg.get("id"), tiktok_order_id)
                        order.tiktok_synced = "shipped"
                        success += 1
                    elif tiktok_status in ("IN_TRANSIT", "DELIVERED", "COMPLETED"):
                        order.tiktok_synced = "shipped"
                    else:
                        order.tiktok_synced = "skipped"
                        skipped += 1
                db.commit()
                time.sleep(0.3)
            except Exception as e:
                db.rollback()
                logger.error(f"[TikTok Sync] Failed {order.detrack_do_number}: {e}")
                failed += 1

        logger.info(f"[TikTok Sync] Done - Success: {success}, Failed: {failed}, Skipped: {skipped}")
    except Exception as e:
        logger.error(f"[TikTok Sync] Error: {e}")
    finally:
        db.close()


_last_queue_alert = None


def _queue_reason(db) -> str:
    from app.print_queue_client import get_client_state
    s = get_client_state(db)
    if not s["client_alive"]:
        return "The laptop print client is not running (no signal for 3 minutes)."
    if s["printer_online"] is False:
        return "The client is running but the printer is offline. Check the USB cable and power."
    return "The client and printer look fine. Check print_client.log on the laptop."


def _run_print_queue_retry() -> None:
    """Requeue labels that failed to print (3 attempts), unless the order was cancelled."""
    from datetime import timedelta
    from app.models import PrintQueue, OrderSync
    db = SessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(minutes=2)
        jobs = db.query(PrintQueue).filter(
            PrintQueue.status == "failed",
            PrintQueue.retry_count < 3,
            PrintQueue.last_retry_at < cutoff,
        ).all()
        for job in jobs:
            order = None
            if job.order_sync_id:
                order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
            if order and (order.sync_status == "cancelled" or order.delivery_status == "cancelled"):
                job.status = "cancelled"
                job.error_message = "Order cancelled before printing"
            else:
                job.status = "pending"
            job.updated_at = datetime.utcnow()
        if jobs:
            db.commit()
            logger.info(f"[Scheduler] Print queue retry: {len(jobs)} job(s) requeued or cancelled.")
    finally:
        db.close()


def _run_print_queue_watch() -> None:
    """Alert if labels have waited in the print queue more than 10 minutes."""
    global _last_queue_alert
    from datetime import timedelta
    from app.models import PrintQueue
    from app.telegram_client import send_telegram_message
    db = SessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(minutes=10)
        waiting = db.query(PrintQueue).filter(
            PrintQueue.status == "pending",
            PrintQueue.updated_at < cutoff,
        ).count()
        if waiting == 0:
            _last_queue_alert = None
            return
        now = datetime.utcnow()
        if _last_queue_alert and now - _last_queue_alert < timedelta(minutes=30):
            return
        _last_queue_alert = now
        send_telegram_message(
            f"\U0001f5a8 {waiting} label(s) waiting over 10 minutes. "
            f"{_queue_reason(db)}"
        )
    finally:
        db.close()


def _run_pod_cleanup() -> None:
    """Daily: delete proof-of-delivery photos older than the retention period."""
    from app.driver_api import cleanup_old_pod_photos
    db = SessionLocal()
    try:
        removed = cleanup_old_pod_photos(db)
        if removed:
            logger.info(f"[Scheduler] POD cleanup removed {removed} old photo(s).")
    finally:
        db.close()


def _run_order_catchup() -> None:
    try:
        from app.reliability import run_order_catchup
        run_order_catchup()
    except Exception as exc:
        logger.error(f"[Scheduler] Catch-up error: {exc}")


def _run_shopify_fulfilment_retry() -> None:
    try:
        from app.reliability import run_shopify_fulfilment_retry
        run_shopify_fulfilment_retry()
    except Exception as exc:
        logger.error(f"[Scheduler] Shopify retry error: {exc}")


def _run_housekeeping() -> None:
    try:
        from app.reliability import run_housekeeping_check
        run_housekeeping_check()
    except Exception as exc:
        logger.error(f"[Scheduler] Housekeeping error: {exc}")


def _run_delivery_sheet_sync() -> None:
    from app.sheets_sync import scheduled_sync
    scheduled_sync()


def start_scheduler() -> None:
    global _scheduler

    if _scheduler and _scheduler.running:
        return

    _scheduler = BackgroundScheduler(timezone="Asia/Singapore")

    _scheduler.add_job(
        _run_retry_job,
        trigger="interval",
        minutes=5,
        id="retry_failed_detrack_jobs",
        name="Retry failed Detrack jobs",
        replace_existing=True,
        next_run_time=datetime.now(),
    )

    _scheduler.add_job(
        _run_print_retry_job,
        trigger="interval",
        minutes=5,
        id="retry_failed_prints",
        name="Retry failed label prints",
        replace_existing=True,
    )

    _scheduler.add_job(
        _run_daily_delivery_alert,
        trigger="cron",
        hour=13,
        minute=0,
        timezone="Asia/Singapore",
        id="daily_delivery_alert",
        name="Daily 1pm delivery alert",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_daily_summary,
        trigger="cron",
        hour=9,
        minute=0,
        timezone="Asia/Singapore",
        id="daily_summary",
        name="Daily Telegram summary",
        replace_existing=True,
    )

    _scheduler.add_job(
        _run_token_refresh,
        trigger="cron",
        hour=1,
        minute=0,
        timezone="Asia/Singapore",
        id="refresh_tiktok_token",
        name="Auto-refresh TikTok access token",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_shop_token_refresh,
        trigger="cron",
        hour=1,
        minute=10,
        timezone="Asia/Singapore",
        id="refresh_tiktok_shop_tokens",
        name="Auto-refresh extra TikTok shop tokens",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_tracking_link_sync,
        trigger="interval",
        minutes=10,
        id="sync_tracking_links",
        name="Sync tracking links and driver names",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_tiktok_sync,
        trigger="interval",
        minutes=30,
        id="sync_tiktok_fulfillment",
        name="Sync TikTok fulfillment status",
        replace_existing=True,
        next_run_time=datetime.now(),
    )
    _scheduler.add_job(
        _run_print_queue_watch,
        trigger="interval",
        minutes=5,
        id="watch_print_queue",
        name="Watch print queue",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_print_queue_retry,
        trigger="interval",
        minutes=3,
        id="retry_print_queue",
        name="Retry failed print queue jobs",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_pod_cleanup,
        trigger="cron",
        hour=3,
        minute=0,
        timezone="Asia/Singapore",
        id="pod_cleanup",
        name="Delete old POD photos",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_order_catchup,
        trigger="interval",
        minutes=20,
        id="order_catchup",
        name="Catch up on missed orders",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_shopify_fulfilment_retry,
        trigger="interval",
        minutes=30,
        id="shopify_fulfilment_retry",
        name="Retry Shopify fulfilment",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_housekeeping,
        trigger="interval",
        minutes=60,
        id="housekeeping",
        name="Disk and backup check",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_delivery_sheet_sync,
        trigger="interval",
        minutes=30,
        id="delivery_sheet_sync",
        name="Delivery fees to Google Sheet",
        replace_existing=True,
    )
    _scheduler.start()
    logger.info("[Scheduler] Started — retry every 5min, print retry every 5min, daily summary 9AM SGT, TikTok sync every 30min.")


def stop_scheduler() -> None:
    global _scheduler

    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("[Scheduler] Stopped.")
