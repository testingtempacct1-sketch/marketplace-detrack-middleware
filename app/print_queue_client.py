"""
Internal print queue client — replaces PrintNode.
Stores print jobs in DB for the laptop client to poll and print.
"""
import base64
import logging
from datetime import datetime
from sqlalchemy.orm import Session
from app.models import PrintQueue

logger = logging.getLogger(__name__)

MAX_PRINT_ATTEMPTS = 3


def _pdf_to_png(pdf_bytes: bytes) -> bytes:
    """Convert PDF to PNG at 300 DPI for Brother QL printer."""
    try:
        import fitz
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        page = doc[0]
        mat = fitz.Matrix(300 / 72, 300 / 72)
        pix = page.get_pixmap(matrix=mat, alpha=False)
        png_bytes = pix.tobytes("png")
        doc.close()
        return png_bytes
    except Exception as e:
        logger.warning(f"[PrintQueue] PDF to PNG failed: {e}, using PDF")
        return pdf_bytes


def submit_print_job(
    db: Session,
    pdf_bytes: bytes,
    title: str,
    order_sync_id: int = None,
    do_number: str = None,
    printer_name: str = None,
) -> dict:
    """Submit a print job to the queue. Converts PDF to PNG first."""
    try:
        # Convert PDF to PNG for correct sizing on Brother QL printer
        image_bytes = _pdf_to_png(pdf_bytes)
        pdf_b64 = base64.b64encode(image_bytes).decode("utf-8")

        job = PrintQueue(
            order_sync_id=order_sync_id,
            do_number=do_number,
            title=title,
            pdf_data=pdf_b64,
            printer_name=printer_name,
            status="pending",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        logger.info(f"[PrintQueue] Job #{job.id} queued — {title}")
        return {"queued": True, "job_id": job.id}

    except Exception as exc:
        logger.error(f"[PrintQueue] Failed to queue job: {exc}")
        return {"queued": False, "reason": str(exc)}


def get_pending_jobs(db: Session, printer_name: str = None) -> list:
    """Get all pending print jobs (called by laptop client)."""
    query = db.query(PrintQueue).filter(PrintQueue.status == "pending")
    if printer_name:
        query = query.filter(
            (PrintQueue.printer_name == printer_name) |
            (PrintQueue.printer_name.is_(None))
        )
    jobs = query.order_by(PrintQueue.created_at.asc()).all()
    from app.models import OrderSync
    keep = []
    for job in jobs:
        if job.order_sync_id:
            order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
            if order and (order.sync_status == "cancelled" or order.delivery_status == "cancelled"):
                job.status = "cancelled"
                job.error_message = "Order cancelled before printing"
                job.updated_at = datetime.utcnow()
                continue
        keep.append(job)
    db.commit()
    return keep


def mark_job_printed(db: Session, job_id: int) -> dict:
    """Mark a print job as successfully printed."""
    job = db.query(PrintQueue).filter(PrintQueue.id == job_id).first()
    if not job:
        return {"success": False, "reason": "Job not found"}
    job.status = "printed"
    job.printed_at = datetime.utcnow()
    job.updated_at = datetime.utcnow()
    db.commit()
    if job.order_sync_id:
        from app.models import OrderSync
        order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
        if order and order.label_printed != "skipped":
            order.label_printed = "printed"
            order.label_print_error = None
            db.commit()
    logger.info(f"[PrintQueue] Job #{job_id} marked as printed")
    return {"success": True}


def mark_job_failed(db: Session, job_id: int, error: str) -> dict:
    """Mark a print job as failed."""
    job = db.query(PrintQueue).filter(PrintQueue.id == job_id).first()
    if not job:
        return {"success": False, "reason": "Job not found"}
    job.status = "failed"
    job.error_message = error
    job.retry_count = (job.retry_count or 0) + 1
    job.last_retry_at = datetime.utcnow()
    job.updated_at = datetime.utcnow()
    db.commit()
    logger.warning(f"[PrintQueue] Job #{job_id} failed: {error}")
    try:
        if job.order_sync_id and (job.retry_count or 0) >= MAX_PRINT_ATTEMPTS:
            from app.models import OrderSync
            order = db.query(OrderSync).filter(OrderSync.id == job.order_sync_id).first()
            if order:
                order.label_printed = "failed"
                order.label_print_error = error
                db.commit()
                from app.telegram_client import send_print_failure_alert
                send_print_failure_alert(
                    order_sync_id=order.id,
                    source=order.source,
                    source_order_id=order.source_order_id,
                    detrack_do_number=order.detrack_do_number,
                    error=error,
                )
    except Exception as exc:
        logger.warning(f"[PrintQueue] Failure alert error: {exc}")
    return {"success": True}


def cancel_job(db: Session, job_id: int) -> dict:
    """Cancel a pending print job."""
    job = db.query(PrintQueue).filter(PrintQueue.id == job_id).first()
    if not job:
        return {"success": False, "reason": "Job not found"}
    job.status = "cancelled"
    job.updated_at = datetime.utcnow()
    db.commit()
    logger.info(f"[PrintQueue] Job #{job_id} cancelled")
    return {"success": True}


def get_printer_status(db: Session) -> dict:
    """Check if laptop client is active by checking recent activity."""
    from datetime import timedelta
    recent = (
        db.query(PrintQueue)
        .filter(PrintQueue.status == "printed")
        .filter(PrintQueue.printed_at >= datetime.utcnow() - timedelta(minutes=30))
        .count()
    )
    pending = db.query(PrintQueue).filter(PrintQueue.status == "pending").count()
    failed = db.query(PrintQueue).filter(PrintQueue.status == "failed").count()
    return {
        "pending": pending,
        "failed": failed,
        "recently_printed": recent,
        **get_client_state(db),
    }


def cancel_pending_for_order(db: Session, order_sync_id: int) -> int:
    """Cancel waiting or failed label jobs for an order that was cancelled or deleted."""
    jobs = db.query(PrintQueue).filter(
        PrintQueue.order_sync_id == order_sync_id,
        PrintQueue.status.in_(["pending", "failed"]),
    ).all()
    for job in jobs:
        job.status = "cancelled"
        job.error_message = "Order cancelled before printing"
        job.updated_at = datetime.utcnow()
    db.commit()
    return len(jobs)


def record_heartbeat(db: Session, printer_online: bool, printer_name: str | None = None) -> None:
    """Called by the laptop client every poll: when it last checked in and the printer state."""
    from sqlalchemy import text
    db.execute(
        text(
            "INSERT INTO print_client_status (id, last_seen, printer_online, printer_name) "
            "VALUES (1, :t, :o, :n) "
            "ON CONFLICT (id) DO UPDATE SET last_seen = :t, printer_online = :o, printer_name = :n"
        ),
        {"t": datetime.utcnow(), "o": printer_online, "n": printer_name},
    )
    db.commit()


def get_client_state(db: Session) -> dict:
    """Is the laptop client alive (heartbeat in the last 3 minutes) and is its printer online?"""
    from datetime import timedelta
    from sqlalchemy import text
    row = db.execute(
        text("SELECT last_seen, printer_online, printer_name FROM print_client_status WHERE id = 1")
    ).first()
    if not row or not row[0]:
        return {"client_alive": False, "printer_online": None, "printer_name": None, "last_seen": None}
    alive = datetime.utcnow() - row[0] < timedelta(minutes=3)
    return {
        "client_alive": alive,
        "printer_online": row[1] if alive else None,
        "printer_name": row[2],
        "last_seen": row[0].isoformat(),
    }
