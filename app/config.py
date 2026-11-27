from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "Marketplace Detrack Middleware"
    database_url: str = "sqlite:///./middleware.db"

    detrack_api_key: str = ""
    detrack_base_url: str = "https://app.detrack.com/api/v2/jobs"
    detrack_webhook_secret: str = ""

    shopify_webhook_secret: str = ""
    shopify_store_domain: str = ""
    shopify_admin_access_token: str = ""
    shopify_client_id: str = ""
    shopify_client_secret: str = ""
    shopify_admin_scopes: str = ""
    shopify_fulfilment_dry_run: bool = True
    shopify_fulfilment_allowed: bool = False

    admin_api_key: str = ""
    use_detrack: bool = True  # False = skip Detrack, orders go straight to the driver app

    # Telegram alerts
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_customer_bot_token: str = ""
    telegram_webhook_secret: str = ""  # shared secret Telegram sends with every webhook call
    tiktok_webhook_enforce: bool = False  # True = reject TikTok webhooks with a bad signature

    # PrintNode
    printnode_api_key: str = ""
    use_print_queue: bool = False  # Set to True to use internal print queue instead of PrintNode
    printnode_printer_id: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_whatsapp_number: str = ""
    twilio_whatsapp_dispatched_sid: str = ""
    twilio_whatsapp_completed_sid: str = ""
    twilio_whatsapp_notify_number: str = ""
    tiktok_app_key: str = ""
    tiktok_app_secret: str = ""
    tiktok_access_token: str = ""
    tiktok_refresh_token: str = ""
    tiktok_shop_id: str = ""
    tiktok_shop_cipher: str = ""


    class Config:
        env_file = ".env"


settings = Settings()
