from datetime import datetime

from sqlalchemy import Boolean, Numeric, Column, DateTime, ForeignKey, Integer, BigInteger, String, Text, UniqueConstraint

from app.database import Base


class OrderSync(Base):
    __tablename__ = "order_sync"

    id = Column(Integer, primary_key=True, index=True)

    source = Column(String(50), nullable=False)
    source_order_id = Column(String(100), nullable=False)
    shopify_order_id = Column(String(100), nullable=True)
    shopify_order_name = Column(String(100), nullable=True)
    shopify_order_admin_url = Column(String(255), nullable=True)

    customer_name = Column(String(255), nullable=True)
    phone = Column(String(50), nullable=True)
    address = Column(Text, nullable=True)
    postal_code = Column(String(20), nullable=True)

    items_json = Column(Text, nullable=True)
    remarks = Column(Text, nullable=True)
    delivery_date = Column(String(20), nullable=True)
    delivery_time = Column(String(50), nullable=True)
    tiktok_synced = Column(String(20), nullable=True)
    shopify_fulfilled = Column(String(20), nullable=True)  # FIX-1234: fulfilled / retry1-2 / gave_up
    cancel_requested = Column(Boolean, nullable=True, default=False)  # customer cancelled while driver held it

    detrack_job_id = Column(String(100), nullable=True)
    detrack_do_number = Column(String(100), nullable=True)

    sync_status = Column(String(50), nullable=False, default="pending")
    delivery_status = Column(String(100), nullable=True)
    error_message = Column(Text, nullable=True)

    # Retry tracking
    retry_count = Column(Integer, nullable=False, default=0)
    last_retry_at = Column(DateTime, nullable=True)
    next_retry_at = Column(DateTime, nullable=True)

    # Print tracking
    label_printed = Column(String(20), nullable=True)  # "printed", "failed", "skipped"
    label_print_error = Column(Text, nullable=True)
    order_value = Column(Numeric(10, 2), nullable=True)
    assigned_driver = Column(String(100), nullable=True)
    tracking_link = Column(String(500), nullable=True)
    whatsapp_sent_at = Column(DateTime, nullable=True)  # tracking link sent via WhatsApp

    # Self collect tracking
    is_self_pickup = Column(Boolean, nullable=True, default=False)
    collected_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("source", "source_order_id", name="uq_source_order"),
    )


class OrderSyncLog(Base):
    __tablename__ = "order_sync_log"

    id = Column(Integer, primary_key=True, index=True)

    order_sync_id = Column(Integer, ForeignKey("order_sync.id", ondelete="CASCADE"), nullable=False, index=True)

    # "sync" or "delivery"
    log_type = Column(String(20), nullable=False)

    from_status = Column(String(100), nullable=True)
    to_status = Column(String(100), nullable=True)

    note = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)


class PrintQueue(Base):
    __tablename__ = "print_queue"

    id = Column(Integer, primary_key=True, index=True)

    # Link to order
    order_sync_id = Column(Integer, ForeignKey("order_sync.id", ondelete="SET NULL"), nullable=True)
    do_number = Column(String(100), nullable=True)

    # Print job details
    title = Column(String(255), nullable=True)
    pdf_url = Column(Text, nullable=True)       # URL to download PDF
    pdf_data = Column(Text, nullable=True)      # Base64 encoded PDF (if stored directly)
    printer_name = Column(String(255), nullable=True)  # target printer

    # Status: pending, printing, printed, failed, cancelled
    status = Column(String(20), nullable=False, default="pending")
    error_message = Column(Text, nullable=True)

    # Retry tracking
    retry_count = Column(Integer, nullable=False, default=0)
    last_retry_at = Column(DateTime, nullable=True)

    # Timestamps
    created_at = Column(DateTime, default=datetime.utcnow)
    printed_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


class Driver(Base):
    __tablename__ = "drivers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    phone = Column(String(50), nullable=True)
    pin_hash = Column(String(255), nullable=False)  # hashed PIN
    is_active = Column(String(10), nullable=False, default="true")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class DriverJob(Base):
    __tablename__ = "driver_jobs"

    id = Column(Integer, primary_key=True, index=True)
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=False, index=True)
    order_sync_id = Column(Integer, ForeignKey("order_sync.id", ondelete="SET NULL"), nullable=True, index=True)
    do_number = Column(String(100), nullable=True)
    delivery_date = Column(String(20), nullable=True)

    # Status: assigned, picked_up, heading_to, delivered, failed
    status = Column(String(20), nullable=False, default="assigned")

    # Pickup details
    picked_up_at = Column(DateTime, nullable=True)
    picked_up_lat = Column(String(50), nullable=True)
    picked_up_lng = Column(String(50), nullable=True)

    # Delivery details
    delivered_at = Column(DateTime, nullable=True)
    delivered_lat = Column(String(50), nullable=True)
    delivered_lng = Column(String(50), nullable=True)
    pod_photo_url = Column(Text, nullable=True)
    received_by = Column(String(255), nullable=True)

    # Failure details
    failed_at = Column(DateTime, nullable=True)
    fail_reason = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class DriverLocation(Base):
    __tablename__ = "driver_locations"

    id = Column(Integer, primary_key=True, index=True)
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=False, index=True)
    lat = Column(String(50), nullable=False)
    lng = Column(String(50), nullable=False)
    speed = Column(String(20), nullable=True)
    accuracy = Column(String(20), nullable=True)
    tracked_at = Column(DateTime, default=datetime.utcnow)


class DriverSession(Base):
    __tablename__ = "driver_sessions"

    id = Column(Integer, primary_key=True, index=True)
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=False, index=True)
    token = Column(String(255), nullable=False, unique=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class TrackingToken(Base):
    __tablename__ = "tracking_tokens"

    id = Column(Integer, primary_key=True, index=True)
    order_sync_id = Column(Integer, ForeignKey("order_sync.id", ondelete="CASCADE"), nullable=False, index=True)
    token = Column(String(100), nullable=False, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=True)


class TikTokShop(Base):
    """An extra TikTok shop (label-only). The first shop still uses the .env settings."""
    __tablename__ = "tiktok_shops"

    id = Column(Integer, primary_key=True, index=True)
    shop_key = Column(String(20), nullable=False, unique=True, index=True)
    display_name = Column(String(100), nullable=False)
    label_subtitle = Column(String(100), nullable=True)
    app_key = Column(String(100), nullable=True)
    app_secret = Column(String(255), nullable=True)
    access_token = Column(Text, nullable=True)
    refresh_token = Column(Text, nullable=True)
    access_expires_at = Column(BigInteger, nullable=True)
    refresh_expires_at = Column(BigInteger, nullable=True)
    tiktok_shop_id = Column(String(50), nullable=True, index=True)
    shop_cipher = Column(Text, nullable=True)
    api_shop_name = Column(String(200), nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    last_refresh_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
