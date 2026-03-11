import os

class Config:
    # ── Telegram ──────────────────────────────────────────────────────────────
    API_ID        = int(os.environ.get("API_ID", 0))
    API_HASH      = os.environ.get("API_HASH", "")
    BOT_TOKEN     = os.environ.get("BOT_TOKEN", "")
    OWNER_ID      = int(os.environ.get("OWNER_ID", 0))

    # ── Cloudflare ────────────────────────────────────────────────────────────
    CF_WORKER_URL = os.environ.get("CF_WORKER_URL", "").rstrip("/")
    API_SECRET    = os.environ.get("API_SECRET", "")   # shared secret between bot and CF Worker

    # ── Cloudflare R2 (S3-compatible API) ─────────────────────────────────────
    R2_ACCOUNT_ID  = os.environ.get("R2_ACCOUNT_ID", "")
    R2_ACCESS_KEY  = os.environ.get("R2_ACCESS_KEY", "")
    R2_SECRET_KEY  = os.environ.get("R2_SECRET_KEY", "")
    R2_BUCKET_NAME = os.environ.get("R2_BUCKET_NAME", "filebot")

    # ── Optional ──────────────────────────────────────────────────────────────
    MY_PASS        = os.environ.get("MY_PASS", "")
    UPDATES_CHANNEL= os.environ.get("UPDATES_CHANNEL", "")
    PORT           = int(os.environ.get("PORT", 8080))
