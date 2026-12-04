from __future__ import annotations

import os
import logging
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).parent
if not os.getenv("PAPERPLANE_SKIP_DOTENV"):
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass

PAPERPLANE_PUBLIC_URL = os.getenv("PAPERPLANE_PUBLIC_URL", "").strip().rstrip("/")

DATA_DIR = Path(os.getenv("PAPERPLANE_DATA_DIR", ROOT / "runtime_data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
BACKUP_DIR = Path(os.getenv("PAPERPLANE_BACKUP_DIR", DATA_DIR / "backups"))
JOBS_DIR = DATA_DIR / "jobs"
JOBS_DIR.mkdir(exist_ok=True)
DATABASE = DATA_DIR / "paperplane.sqlite3"

# File size limits (Default: 500 MB per file, batch limit up to 100 files)
MAX_FILE_SIZE = int(os.getenv("PAPERPLANE_MAX_FILE_SIZE", 500 * 1024 * 1024))
import secrets

# Ephemeral storage lifecycle: 24 hours (86,400 seconds) by default.
# Deployments can override this through PAPERPLANE_JOB_TTL_SECONDS when shorter
# or longer download windows are required.
JOB_TTL_SECONDS = int(os.getenv("PAPERPLANE_JOB_TTL_SECONDS", 24 * 60 * 60))
CLEANUP_INTERVAL_SECONDS = max(
    60,
    int(os.getenv("PAPERPLANE_CLEANUP_INTERVAL_SECONDS", 15 * 60)),
)
EMERGENCY_DISK_FREE_PERCENT = 15
EMERGENCY_DISK_FREE_BYTES = 2 * 1024 * 1024 * 1024
EMERGENCY_JOB_AGE_SECONDS = 30 * 60
REQUIRE_AUTH = os.getenv("PAPERPLANE_REQUIRE_AUTH", "false").lower() in {"true", "1", "yes"}
RATE_LIMIT_PER_MINUTE = int(os.getenv("PAPERPLANE_RATE_LIMIT_PER_MINUTE", "120"))

# Runtime Environment & Production Safety Controls
ENVIRONMENT = os.getenv("PAPERPLANE_ENV", "development").lower()
ALLOW_BILLING_SIMULATION = os.getenv(
    "PAPERPLANE_ALLOW_BILLING_SIMULATION",
    "false"
).lower() in ("true", "1", "yes")
ALLOW_TEST_PAYMENTS = os.getenv(
    "PAPERPLANE_ALLOW_TEST_PAYMENTS",
    "false"
).lower() in ("true", "1", "yes")

# Google OAuth2 Credential Verification
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")


# Cookie Security Settings
SECURE_COOKIES = os.getenv("PAPERPLANE_SECURE_COOKIES", "true" if ENVIRONMENT == "production" else "false").lower() in ("true", "1", "yes")
if "pytest" in sys.modules or os.getenv("TESTING"):
    SECURE_COOKIES = False
COOKIE_SAMESITE = os.getenv("PAPERPLANE_COOKIE_SAMESITE", "lax").lower()

# Transactional Email & Security Notifications (Resend API & SMTP)
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "").strip()
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL", "").strip() or SMTP_FROM
SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "Paperplane PDF Security")
SMTP_ENABLED = os.getenv("SMTP_ENABLED", "false").lower() in ("true", "1", "yes")
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").lower() in ("true", "1", "yes")
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "").strip()

# Production-safe CORS & Host whitelisting (wildcard '*' strictly excluded)
raw_origins = os.getenv(
    "PAPERPLANE_ALLOWED_ORIGINS",
    "http://127.0.0.1:8501,http://localhost:8501,http://127.0.0.1:8000,http://localhost:8000"
)
ALLOWED_ORIGINS = [
    item.strip()
    for item in raw_origins.split(",")
    if item.strip() and item.strip() != "*"
]
if not ALLOWED_ORIGINS:
    ALLOWED_ORIGINS = ["http://127.0.0.1:8501", "http://localhost:8501"]

raw_hosts = os.getenv(
    "PAPERPLANE_TRUSTED_HOSTS",
    "127.0.0.1,localhost,0.0.0.0,testserver"
)
TRUSTED_HOSTS = [
    item.strip()
    for item in raw_hosts.split(",")
    if item.strip() and item.strip() != "*"
]
for h in ["127.0.0.1", "localhost", "testserver"]:
    if h not in TRUSTED_HOSTS:
        TRUSTED_HOSTS.append(h)
# Optional healthcheck Host headers (e.g., internal LB or probe hostnames).
for h in os.getenv("PAPERPLANE_HEALTHCHECK_HOSTS", "").split(","):
    clean_hc = h.strip().lower().rstrip(".")
    if clean_hc and clean_hc != "*" and clean_hc not in TRUSTED_HOSTS:
        TRUSTED_HOSTS.append(clean_hc)
# Railway sends deploy health checks with this host even when the public
# service domain is different. Accept it only in an actual Railway runtime.
if os.getenv("RAILWAY_SERVICE_ID") and "healthcheck.railway.app" not in TRUSTED_HOSTS:
    TRUSTED_HOSTS.append("healthcheck.railway.app")

# Automatically trust the configured PAPERPLANE_PUBLIC_URL hostname/origin (ID 561).
_parsed_public_url = urlsplit(PAPERPLANE_PUBLIC_URL) if PAPERPLANE_PUBLIC_URL else None
if _parsed_public_url and _parsed_public_url.hostname:
    _public_host = _parsed_public_url.hostname.lower().rstrip(".")
    if _public_host and _public_host not in TRUSTED_HOSTS:
        TRUSTED_HOSTS.append(_public_host)
    if _parsed_public_url.scheme in {"http", "https"} and _parsed_public_url.netloc:
        _public_origin = f"{_parsed_public_url.scheme}://{_parsed_public_url.netloc}"
        if _public_origin not in ALLOWED_ORIGINS:
            ALLOWED_ORIGINS.append(_public_origin)

# Cryptographic Session & JWT Secrets with safe random fallback
_configured_session_secret = (
    os.getenv("PAPERPLANE_SESSION_SECRET", "").strip()
    or os.getenv("SESSION_SECRET_KEY", "").strip()
    or os.getenv("JWT_SECRET", "").strip()
)
_configured_jwt_secret = os.getenv("JWT_SECRET", "").strip() or _configured_session_secret
if ENVIRONMENT == "production":
    public_origin = urlsplit(PAPERPLANE_PUBLIC_URL)
    public_host = (public_origin.hostname or "").lower().rstrip(".")
    if (
        public_origin.scheme != "https"
        or not public_host
        or public_origin.username
        or public_origin.password
        or public_host == "localhost"
        or public_host.endswith(".localhost")
        or public_host.endswith(".local")
    ):
        raise RuntimeError(
            "Production requires PAPERPLANE_PUBLIC_URL to be an absolute HTTPS origin on a public host."
        )
if (
    ENVIRONMENT == "production"
    and "pytest" not in sys.modules
    and not os.getenv("TESTING")
    and len(_configured_session_secret) < 32
):
    raise RuntimeError(
        "Production requires PAPERPLANE_SESSION_SECRET (or a supported alias) with at least 32 characters."
    )
SESSION_SECRET_KEY = _configured_session_secret or f"paperplane-sec-{secrets.token_hex(32)}"
JWT_SECRET = _configured_jwt_secret or SESSION_SECRET_KEY

CLAMAV_HOST = os.getenv("PAPERPLANE_CLAMAV_HOST", "")
CLAMAV_PORT = int(os.getenv("PAPERPLANE_CLAMAV_PORT", "3310"))

# AI Providers (Google Gemini gemini-1.5-flash, OpenAI, or local offline fallback)
AI_PROVIDER = os.getenv("PAPERPLANE_AI_PROVIDER", "gemini")
GEMINI_MODEL = os.getenv("PAPERPLANE_GEMINI_MODEL", "gemini-1.5-flash")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", os.getenv("GOOGLE_API_KEY", ""))
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

# Cashfree Payment Gateway (PG v2023-08-01)
#
# CASHFREE_ENV controls the API host only. Keep these credentials server-side;
# the browser receives a short-lived payment_session_id, never the secret key.
CASHFREE_APP_ID = os.getenv("CASHFREE_APP_ID", "").strip()
CASHFREE_SECRET_KEY = os.getenv("CASHFREE_SECRET_KEY", "").strip()
CASHFREE_ENV_RAW = os.getenv("CASHFREE_ENV", "PROD" if ENVIRONMENT == "production" else "TEST").strip().upper()
CASHFREE_ENV_CONFIG_ERROR = CASHFREE_ENV_RAW not in {"TEST", "SANDBOX", "PROD"}
CASHFREE_ENV = ("TEST" if CASHFREE_ENV_RAW == "SANDBOX" else CASHFREE_ENV_RAW) if not CASHFREE_ENV_CONFIG_ERROR else "INVALID"
if CASHFREE_ENV_CONFIG_ERROR:
    logging.getLogger("paperplane").critical(
        "CASHFREE_ENV must be TEST/SANDBOX or PROD; checkout is disabled until it is corrected."
    )
CASHFREE_API_VERSION = "2023-08-01"
CASHFREE_BASE_URL = (
    "https://sandbox.cashfree.com/pg"
    if CASHFREE_ENV == "TEST"
    else "https://api.cashfree.com/pg" if CASHFREE_ENV == "PROD" else ""
)
CASHFREE_DEFAULT_CUSTOMER_PHONE = os.getenv("CASHFREE_DEFAULT_CUSTOMER_PHONE", "").strip()

# Freemium Tier Quotas & Multi-Tier Pricing Architecture.
# All customer-facing checkout is INR-only. There is no alternate currency path.
FREE_TIER_DAILY_LIMIT = int(os.getenv("PAPERPLANE_FREE_TIER_DAILY_LIMIT", "10"))
# App workflow upload caps, shared with /api/auth/me for UI copy.
FREE_TIER_MAX_FILE_SIZE_MB = int(os.getenv("PAPERPLANE_FREE_TIER_MAX_FILE_SIZE_MB", "50"))
CLOUD_SYNC_MAX_MB = max(1, int(os.getenv("PAPERPLANE_CLOUD_SYNC_MAX_MB", "50")))
CLOUD_SYNC_MAX_BYTES = CLOUD_SYNC_MAX_MB * 1024 * 1024
CLOUD_SYNC_INLINE_DATA_URL_MAX_BYTES = min(
    CLOUD_SYNC_MAX_BYTES,
    max(1, int(os.getenv("PAPERPLANE_CLOUD_SYNC_INLINE_MB", "16"))) * 1024 * 1024,
)
PRO_TIER_PRICE_INR = int(os.getenv("PAPERPLANE_PRO_PRICE_INR", "250"))
DEV_TIER_PRICE_INR = int(os.getenv("PAPERPLANE_DEV_PRICE_INR", "299"))
EXAM_PASS_PRICE_INR = int(os.getenv("PAPERPLANE_EXAM_PASS_PRICE_INR", "19"))
STUDENT_PRO_PRICE_INR = int(os.getenv("PAPERPLANE_STUDENT_PRO_PRICE_INR", "49"))
STUDENT_ANNUAL_PRICE_INR = int(os.getenv("PAPERPLANE_STUDENT_ANNUAL_PRICE_INR", "399"))
CYBER_CAFE_PRICE_INR = int(os.getenv("PAPERPLANE_CYBER_CAFE_PRICE_INR", "299"))

S3_BUCKET = os.getenv("PAPERPLANE_S3_BUCKET", "").strip()
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL", os.getenv("PAPERPLANE_S3_ENDPOINT_URL", "")).strip()
AWS_REGION = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1")).strip() or "us-east-1"
BACKUP_S3_BUCKET = os.getenv("PAPERPLANE_BACKUP_S3_BUCKET", S3_BUCKET).strip()
BACKUP_S3_PREFIX = os.getenv("PAPERPLANE_BACKUP_S3_PREFIX", "paperplane-backups/").strip() or "paperplane-backups/"
BACKUP_OFFSITE_DIR = os.getenv("PAPERPLANE_BACKUP_OFFSITE_DIR", "").strip()

# Bluesminds AI Provider Configuration
BLUESMINDS_API_KEY = os.getenv("BLUESMINDS_API_KEY", "").strip()
BLUESMINDS_BASE_URL = os.getenv("BLUESMINDS_BASE_URL", "https://api.bluesminds.com/v1").rstrip("/")
BLUESMINDS_MODEL = os.getenv("BLUESMINDS_MODEL", "openai/gpt-oss-20b")
BLUESMINDS_TIMEOUT_SECONDS = min(120, max(5, int(os.getenv("BLUESMINDS_TIMEOUT_SECONDS", "60"))))
BLUESMINDS_MAX_OUTPUT_TOKENS = int(os.getenv("BLUESMINDS_MAX_OUTPUT_TOKENS", "4096"))
AI_SETTINGS_ENCRYPTION_KEY = os.getenv("PAPERPLANE_AI_SETTINGS_ENCRYPTION_KEY", "").strip()
NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "").strip()
NVIDIA_BASE_URL = os.getenv("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1").rstrip("/")
NVIDIA_PRIMARY_MODEL = os.getenv("PAPERPLANE_NVIDIA_PRIMARY_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b").strip()
NVIDIA_FALLBACK_MODEL = os.getenv("PAPERPLANE_NVIDIA_FALLBACK_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b").strip()
PAYMENT_GATEWAY_FEE_PERCENT = float(os.getenv("PAPERPLANE_GATEWAY_FEE_PERCENT", "2.0"))
PAYMENT_GATEWAY_FEE_GST_PERCENT = float(os.getenv("PAPERPLANE_GATEWAY_FEE_GST_PERCENT", "18"))
# Legacy alias for test backwards compatibility
AGENTROUTER_API_KEY = BLUESMINDS_API_KEY
AGENTROUTER_BASE_URL = BLUESMINDS_BASE_URL
AGENTROUTER_MODEL = BLUESMINDS_MODEL
AGENTROUTER_TIMEOUT_SECONDS = BLUESMINDS_TIMEOUT_SECONDS
AGENTROUTER_MAX_RETRIES = 0
AGENTROUTER_MAX_OUTPUT_TOKENS = BLUESMINDS_MAX_OUTPUT_TOKENS
AI_KILL_SWITCH = os.getenv("PAPERPLANE_AI_KILL_SWITCH", "false").lower() in ("true", "1", "yes")

# Public Developer REST API Quotas (Free Tier Defaults)
FREE_API_CALLS_PER_DAY = int(os.getenv("PAPERPLANE_FREE_API_CALLS_PER_DAY", "10"))
FREE_AI_CALLS_PER_DAY = int(os.getenv("PAPERPLANE_FREE_AI_CALLS_PER_DAY", "3"))
FREE_MAX_FILE_SIZE_MB = int(os.getenv("PAPERPLANE_FREE_MAX_FILE_SIZE_MB", "10"))
FREE_CONCURRENT_JOBS = int(os.getenv("PAPERPLANE_FREE_CONCURRENT_JOBS", "2"))
