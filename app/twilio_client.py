import logging
from app.config import settings

logger = logging.getLogger(__name__)


def _is_configured() -> bool:
    return bool(
        settings.twilio_account_sid
        and settings.twilio_auth_token
        and settings.twilio_whatsapp_number
    )


def send_whatsapp_dispatched(customer_name: str, phone: str, do_number: str, tracking_link: str = None) -> dict:
    if not _is_configured() or not settings.twilio_whatsapp_dispatched_sid or not phone:
        return {"sent": False, "reason": "Not configured or no phone"}

    try:
        from twilio.rest import Client

        phone_clean = phone.strip().replace(" ", "")
        if not phone_clean.startswith("+"):
            phone_clean = f"+65{phone_clean}"

        client = Client(settings.twilio_account_sid, settings.twilio_auth_token)

        content_variables = {
            "1": customer_name or "Customer",
            "2": do_number,
            "3": tracking_link or "",
        }

        message = client.messages.create(
            from_=settings.twilio_whatsapp_number,
            to=f"whatsapp:{phone_clean}",
            content_sid=settings.twilio_whatsapp_dispatched_sid,
            content_variables=str(content_variables).replace("'", '"'),
        )
        logger.info(f"[Twilio] Dispatched WhatsApp sent to {phone_clean} for {do_number} — SID: {message.sid}")

        if settings.twilio_whatsapp_notify_number:
            notify_number = settings.twilio_whatsapp_notify_number
            if not notify_number.startswith("whatsapp:"):
                notify_number = f"whatsapp:{notify_number}"
            client.messages.create(
                from_=settings.twilio_whatsapp_number,
                to=notify_number,
                content_sid=settings.twilio_whatsapp_dispatched_sid,
                content_variables=str(content_variables).replace("'", '"'),
            )

        return {"sent": True, "message_sid": message.sid}
    except Exception as exc:
        logger.error(f"[Twilio] Failed to send dispatched WhatsApp for {do_number}: {exc}")
        return {"sent": False, "reason": str(exc)}
