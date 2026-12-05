from __future__ import annotations

import base64
import asyncio
import csv
import difflib
import gc
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
from html import escape as html_escape
from html.parser import HTMLParser
import io
import ipaddress
from functools import lru_cache
import json
import logging
import multiprocessing
import os
import re
import shutil
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from itertools import islice
import urllib.request
import urllib.error
import urllib.parse
import uuid
import zipfile
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import Any, Callable
from pathlib import Path

import config
import persistence
import fitz  # PyMuPDF
import uvicorn
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse, Response, RedirectResponse
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from starlette.middleware.trustedhost import TrustedHostMiddleware
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from config import (
    ALLOWED_ORIGINS, CLAMAV_HOST, CLAMAV_PORT, JOBS_DIR,
    JOB_TTL_SECONDS, MAX_FILE_SIZE, OPENAI_API_KEY, GEMINI_API_KEY,
    RATE_LIMIT_PER_MINUTE, REQUIRE_AUTH, S3_BUCKET, 
    FREE_TIER_DAILY_LIMIT, FREE_TIER_MAX_FILE_SIZE_MB, PRO_TIER_PRICE_INR,
    DEV_TIER_PRICE_INR,
    EXAM_PASS_PRICE_INR, STUDENT_PRO_PRICE_INR, STUDENT_ANNUAL_PRICE_INR, CYBER_CAFE_PRICE_INR,
    TRUSTED_HOSTS,
    ALLOW_BILLING_SIMULATION, ALLOW_TEST_PAYMENTS, ENVIRONMENT, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, SECURE_COOKIES, COOKIE_SAMESITE,
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM, SMTP_USE_TLS, SUPPORT_EMAIL,
    AGENTROUTER_API_KEY, AGENTROUTER_BASE_URL, AGENTROUTER_MODEL,
    FREE_API_CALLS_PER_DAY, FREE_AI_CALLS_PER_DAY, FREE_MAX_FILE_SIZE_MB, FREE_CONCURRENT_JOBS,
    PAPERPLANE_PUBLIC_URL,
    CASHFREE_APP_ID, CASHFREE_SECRET_KEY, CASHFREE_ENV,
    CASHFREE_ENV_CONFIG_ERROR, CASHFREE_API_VERSION, CASHFREE_BASE_URL, CASHFREE_DEFAULT_CUSTOMER_PHONE,
    CLEANUP_INTERVAL_SECONDS, EMERGENCY_DISK_FREE_PERCENT,
    EMERGENCY_DISK_FREE_BYTES, EMERGENCY_JOB_AGE_SECONDS
)
import email_service
import threading
from persistence import (
    authenticate, consume_rate_limit, create_api_key, create_job as persist_job,
    create_session, create_google_session, create_user, create_user_with_hash, delete_expired_jobs, delete_session, get_job, get_job_internal, get_user,
    get_user_by_email, get_user_by_payment_order, get_billing_event_payload, get_user_tier, set_user_tier,
    get_daily_usage, check_operation_quota,
    record_billing_event, init_db, list_api_keys, revoke_api_key, update_job,
    create_password_reset_token, verify_and_consume_reset_token, update_user_password,
    get_developer_api_usage, check_and_consume_developer_quota, refund_developer_quota,
    get_idempotent_job, record_idempotent_job, compact_database,
    add_waitlist_entry, get_waitlist_count,
    create_email_otp, delete_email_otp, retire_older_email_otps, verify_email_otp, can_resend_otp,
    has_pending_email_otp, get_email_resend_cooldown, get_user_billing_history, delete_user_account,
    otp_account_lock_remaining, record_otp_failure, clear_otp_failures,
    consume_guest_job_token,
    verify_user_credentials, create_session_for_user,
    record_audit_event, get_recent_audit_logs, delete_job_record, _password_hash,
    admin_get_analytics, admin_get_all_users, admin_get_waitlist,
    get_admin_auth_gate_state, get_admin_lockout_remaining, record_admin_failed_attempt, reset_admin_failed_attempts,
    set_admin_recovery_otp, verify_admin_recovery_otp,
    set_admin_pending_otp, clear_admin_pending_otp, verify_admin_otp,
    create_admin_code_challenge, get_admin_code_challenge, consume_admin_code_challenge,
    summarize_device_name, create_admin_session, get_admin_session,
    revoke_admin_session, admin_get_extended_analytics,
    admin_delete_user, admin_cleanup_probe_accounts,
    add_user_feedback, admin_get_feedbacks, admin_delete_feedback,
    create_support_ticket, list_support_tickets_for_user,
    admin_get_support_tickets, admin_update_support_ticket_status, admin_delete_support_ticket,
    admin_get_revenue_analytics, admin_get_ai_config, admin_set_ai_config
)
from email_service import (
    send_login_notification,
    send_password_reset_email,
    send_password_changed_notification,
    send_otp_email,
    send_waitlist_alert,
    send_admin_login_otp,
    send_admin_unlock_otp,
    send_admin_lockout_alert,
    send_support_ticket_alert,
    send_support_reply_email,
)
try:
    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_requests
    HAS_GOOGLE_AUTH = True
except ImportError:
    HAS_GOOGLE_AUTH = False

import converters
import watermark_job_worker
import pdf_to_word_job_worker
import ai_engine
import security_forms_engine

ROOT = Path(__file__).parent
JOBS = JOBS_DIR
CHUNKED_UPLOADS_DIR = Path(config.DATA_DIR) / "staged_uploads"
CHUNKED_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_CHUNK_BYTES = 5 * 1024 * 1024
UPLOAD_SESSION_TTL_SECONDS = 60 * 60
MAX_WATERMARK_IMAGE_BYTES = 25 * 1024 * 1024
logger = logging.getLogger(__name__)
executor = ThreadPoolExecutor(max_workers=max(4, int(os.getenv("PAPERPLANE_WORKERS", "4"))))


def _mounted_volume_for(path: Path) -> tuple[bool, str | None]:
    """Return whether path is covered by a non-root mount inside the container."""
    resolved = path.resolve()
    mount_points: list[Path] = []
    try:
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if len(fields) < 5:
                continue
            raw_mount = fields[4]
            mount_text = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), raw_mount)
            mount_path = Path(mount_text).resolve()
            if mount_path == Path("/"):
                continue
            try:
                resolved.relative_to(mount_path)
                mount_points.append(mount_path)
            except ValueError:
                continue
    except OSError:
        if os.path.ismount(path):
            return True, str(resolved)
        return False, None

    if not mount_points:
        return False, None
    mount_path = max(mount_points, key=lambda candidate: len(candidate.parts))
    return True, str(mount_path)


def _persistence_snapshot() -> dict[str, Any]:
    db_path = Path(persistence.DATABASE).resolve()
    data_dir = Path(config.DATA_DIR).resolve()
    try:
        stat = db_path.stat()
        db_size = stat.st_size
        db_mtime = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime))
    except OSError:
        db_size = None
        db_mtime = None

    row_counts: dict[str, int | None] = {}
    try:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)) as connection:
            for table in ("users", "jobs", "api_keys", "app_waitlist"):
                try:
                    row_counts[table] = int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                except sqlite3.Error:
                    row_counts[table] = None
    except sqlite3.Error:
        row_counts = {table: None for table in ("users", "jobs", "api_keys", "app_waitlist")}

    mounted, mount_path = _mounted_volume_for(db_path)
    return {
        "data_dir": str(data_dir),
        "database_path": str(db_path),
        "database_size_bytes": db_size,
        "database_mtime_utc": db_mtime,
        "row_counts": row_counts,
        "database_on_mounted_volume": mounted,
        "mount_path": mount_path,
    }


# Admin authentication — 3-factor owner security
def _required_admin_setting(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} must be set before starting Paperplane.")
    return value


ADMIN_SECRET_KEY = _required_admin_setting("PAPERPLANE_ADMIN_KEY")
ADMIN_SECRET_CODE = _required_admin_setting("PAPERPLANE_ADMIN_CODE")
PRIMARY_ADMIN_EMAIL = "mdhammad2906@gmail.com"
ADMIN_ALERT_EMAIL = os.getenv("ADMIN_ALERT_EMAIL", PRIMARY_ADMIN_EMAIL).strip().lower() or PRIMARY_ADMIN_EMAIL
ADMIN_OWNER_EMAILS = frozenset({
    PRIMARY_ADMIN_EMAIL,
    "mdhammad29006@gmail.com",
})
logger.info(
    "Admin auth config loaded from env (owner_emails=%d, alert_email_configured=%s)",
    len(ADMIN_OWNER_EMAILS),
    bool(ADMIN_ALERT_EMAIL),
)


def _require_admin(
    x_admin_session: str = Header(default="", alias="X-Admin-Session"),
) -> dict:
    """Require a session created only after the full owner MFA flow."""
    session = get_admin_session(x_admin_session)
    if not session or session["email"] not in ADMIN_OWNER_EMAILS:
        raise HTTPException(status_code=401, detail="Authentication required. Please complete owner verification.")
    return session

# Workload-based execution timeouts (in seconds)
COMPRESS_TIMEOUT_SECONDS = 60.0    # multi-pass downsampling & stream compression
OCR_TIMEOUT_SECONDS = 90.0         # page-by-page C++ Tesseract OCR execution
GRAYSCALE_TIMEOUT_SECONDS = 45.0   # 150-DPI monochrome rasterization per page
WATERMARK_TIMEOUT_SECONDS = 180.0  # per-document overlay rendering; surface a terminal result instead of leaving jobs processing indefinitely
MERGE_TIMEOUT_SECONDS = 840.0       # large image-heavy jobs; Nginx allows 900s
AI_SUMMARY_REQUEST_TIMEOUT_SECONDS = 760.0  # bounded within frontend/proxy 900s ceiling
AI_TRANSLATION_REQUEST_TIMEOUT_SECONDS = 760.0  # bounded batches for large multi-page PDFs
PDF_TO_MARKDOWN_TIMEOUT_SECONDS = 480.0  # typography/table extraction for long PDFs; no automatic retry
PDF_TO_WORD_TIMEOUT_MIN_SECONDS = 120.0
PDF_TO_WORD_TIMEOUT_PER_PAGE_SECONDS = 2.0
PDF_TO_WORD_TIMEOUT_MAX_SECONDS = 600.0

_CONVERTER_POOL = ThreadPoolExecutor(
    max_workers=min(32, max(4, (os.cpu_count() or 4) * 2)),
    thread_name_prefix="converter_worker"
)


def run_converter_with_timeout(
    func: Callable,
    *args,
    timeout_seconds: float,
    tool_name: str,
    source_path: Path | None = None,
    output_path: Path | None = None,
    retry_hint: str = "",
    **kwargs
) -> Any:
    """Executes a converter operation bounded by a strict timeout.

    Cleans up any partial or corrupt output file on timeout/failure,
    logs server-side diagnostic metrics without leaking document payloads,
    and returns a clean, user-actionable error.
    """
    start_time = time.time()
    future = _CONVERTER_POOL.submit(func, *args, **kwargs)
    try:
        return future.result(timeout=timeout_seconds)
    except concurrent.futures.TimeoutError:
        elapsed = round(time.time() - start_time, 2)
        if output_path and output_path.exists():
            try:
                output_path.unlink(missing_ok=True)
            except Exception:
                pass
        in_size_kb = round(source_path.stat().st_size / 1024, 1) if (source_path and source_path.exists()) else "unknown"
        logger.error(
            "Operation '%s' timed out after %.2fs (limit: %.1fs, input size: %s KB). Retry hint: %s",
            tool_name, elapsed, timeout_seconds, in_size_kb, retry_hint
        )
        raise TimeoutError(
            f"{tool_name.capitalize()} processing timed out after {int(timeout_seconds)}s. {retry_hint}"
        )
    except Exception as exc:
        elapsed = round(time.time() - start_time, 2)
        if output_path and output_path.exists():
            try:
                output_path.unlink(missing_ok=True)
            except Exception:
                pass
        in_size_kb = round(source_path.stat().st_size / 1024, 1) if (source_path and source_path.exists()) else "unknown"
        logger.error(
            "Operation '%s' failed after %.2fs (input size: %s KB): %s",
            tool_name, elapsed, in_size_kb, exc
        )
        raise


def _run_watermark_worker_with_timeout(
    source: Path,
    output: Path,
    operation: str,
    options: dict,
    *,
    image_path: Path | None = None,
    timeout_seconds: float = WATERMARK_TIMEOUT_SECONDS,
    worker_target: Callable = watermark_job_worker.run_watermark_job,
) -> Path:
    """Run native PDF overlay work in a killable process with a hard deadline."""
    context = multiprocessing.get_context("spawn")
    parent_pipe, worker_pipe = context.Pipe(duplex=False)
    process = context.Process(
        target=worker_target,
        args=(worker_pipe, str(source), str(output), operation, options, str(image_path) if image_path else None),
        name=f"paperplane-{operation}-worker",
        daemon=True,
    )
    started = time.monotonic()
    succeeded = False
    try:
        process.start()
        worker_pipe.close()
        process.join(timeout_seconds)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            if process.is_alive():
                raise RuntimeError(f"{operation.capitalize()} worker could not be stopped after timeout.")
            output.unlink(missing_ok=True)
            elapsed = round(time.monotonic() - started, 2)
            logger.error("Operation '%s' worker process %s terminated at timeout after %.2fs (limit: %.3fs).", operation, process.pid, elapsed, timeout_seconds)
            raise TimeoutError(
                f"{operation.replace('_', ' ').capitalize()} processing timed out after {max(1, int(timeout_seconds))}s. "
                "The worker was stopped. The document may be unusually large or complex; try fewer pages or a smaller file."
            )

        if parent_pipe.poll(1):
            succeeded, error_type, error_message = parent_pipe.recv()
            if succeeded:
                succeeded = True
                return output
            output.unlink(missing_ok=True)
            if error_type == "ValueError":
                raise ValueError(error_message)
            raise RuntimeError(error_message or f"{operation.capitalize()} worker failed.")

        output.unlink(missing_ok=True)
        raise RuntimeError(f"{operation.capitalize()} worker exited without a result (exit code {process.exitcode}).")
    finally:
        worker_pipe.close()
        parent_pipe.close()
        if process.pid is not None:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            process.close()
        if not succeeded:
            try:
                output.unlink(missing_ok=True)
            except OSError as cleanup_error:
                logger.warning("Unable to remove partial output after %s worker failure: %s", operation, cleanup_error)


def _pdf_to_word_timeout_seconds(source: Path) -> float:
    """Scale a hard PDF-to-Word deadline to the input's page count."""
    try:
        with fitz.open(str(source)) as document:
            page_count = document.page_count
    except Exception:
        page_count = 0
    return min(
        PDF_TO_WORD_TIMEOUT_MAX_SECONDS,
        max(PDF_TO_WORD_TIMEOUT_MIN_SECONDS, page_count * PDF_TO_WORD_TIMEOUT_PER_PAGE_SECONDS),
    )


def _run_pdf_to_word_worker_with_timeout(
    source: Path,
    output: Path,
    pages: str = "all",
    *,
    timeout_seconds: float | None = None,
    worker_target: Callable = pdf_to_word_job_worker.run_pdf_to_word_job_worker,
) -> Path:
    """Convert PDF to Word in a killable process so a stuck native call cannot occupy a job worker forever."""
    deadline = timeout_seconds if timeout_seconds is not None else _pdf_to_word_timeout_seconds(source)
    context = multiprocessing.get_context("spawn")
    parent_pipe, worker_pipe = context.Pipe(duplex=False)
    process = context.Process(
        target=worker_target,
        args=(worker_pipe, str(source), str(output), pages),
        name="paperplane-pdf-to-word-worker",
        daemon=True,
    )
    started = time.monotonic()
    try:
        process.start()
        worker_pipe.close()
        process.join(deadline)
        if process.is_alive():
            process.terminate()
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join(5)
            if process.is_alive():
                raise RuntimeError("PDF-to-Word worker could not be stopped after timeout.")
            output.unlink(missing_ok=True)
            elapsed = round(time.monotonic() - started, 2)
            logger.error(
                "PDF-to-Word worker process %s terminated at timeout after %.2fs (limit: %.3fs).",
                process.pid, elapsed, deadline,
            )
            raise TimeoutError(
                f"PDF to Word processing timed out after {max(1, int(deadline))}s. "
                "The worker was stopped; try fewer pages or a smaller file."
            )

        if parent_pipe.poll(1):
            succeeded, error_type, error_message = parent_pipe.recv()
            if succeeded and output.is_file():
                return output
            output.unlink(missing_ok=True)
            if error_type == "ValueError":
                raise ValueError(error_message)
            raise RuntimeError(error_message or f"PDF to Word worker exited without an output (exit code {process.exitcode}).")

        output.unlink(missing_ok=True)
        raise RuntimeError(f"PDF to Word worker exited without a result (exit code {process.exitcode}).")
    finally:
        worker_pipe.close()
        parent_pipe.close()
        if process.pid is not None:
            if process.is_alive():
                process.kill()
                process.join(5)
            process.close()

def _should_disable_docs(environment: str, configured_enable: str | None = None) -> bool:
    """Fail closed; interactive API docs require an explicit non-production opt-in."""
    if str(environment or "").strip().lower() in {"prod", "production"}:
        return True
    configured = os.getenv("PAPERPLANE_ENABLE_DOCS", "") if configured_enable is None else configured_enable
    return str(configured).strip().lower() not in ("true", "1", "yes")


DISABLE_DOCS = _should_disable_docs(ENVIRONMENT)
app = FastAPI(
    title="Paperplane PDF Enterprise API",
    version=os.getenv("PAPERPLANE_RELEASE_VERSION", "1.0.0").strip() or "1.0.0",
    docs_url=None if DISABLE_DOCS else "/api-docs",
    redoc_url=None if DISABLE_DOCS else "/redoc",
    openapi_url=None if DISABLE_DOCS else "/openapi.json",
    servers=[{"url": PAPERPLANE_PUBLIC_URL or "/", "description": "Primary Server"}] if PAPERPLANE_PUBLIC_URL else None,
)
init_db()
email_service.validate_production_sender()
_admin_secret_fingerprint = hashlib.sha256(
    f"{ADMIN_SECRET_KEY}:{ADMIN_SECRET_CODE}".encode("utf-8")
).hexdigest()
_admin_sessions_rotated = persistence.invalidate_admin_sessions_on_secret_change(_admin_secret_fingerprint)
logger.info(
    "Admin auth config loaded from env (key_configured=%s, code_configured=%s, rotated_sessions=%s)",
    bool(ADMIN_SECRET_KEY),
    bool(ADMIN_SECRET_CODE),
    _admin_sessions_rotated,
)
logger.info("Persistence startup snapshot: %s", json.dumps(_persistence_snapshot(), sort_keys=True))
logger.info("AI startup readiness: %s", json.dumps(ai_engine.get_ai_configuration_health(), sort_keys=True))

# Restore the public scheme/host only from explicitly trusted proxy peers.
# Never accept forwarded IPs from arbitrary clients: admin throttles and
# lockout decisions depend on the resulting client address.
TRUSTED_PROXY_HOSTS = os.getenv("PAPERPLANE_TRUSTED_PROXY_HOSTS", "127.0.0.1,::1").strip()
if "*" in {host.strip() for host in TRUSTED_PROXY_HOSTS.split(",")}:
    raise RuntimeError("PAPERPLANE_TRUSTED_PROXY_HOSTS must list trusted peers explicitly.")

# Production-hardened Trusted hosts and CORS middleware (Wildcard origins strictly excluded)
if TRUSTED_HOSTS:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=TRUSTED_HOSTS)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"],
    allow_headers=["*"],
)



def get_client_ip(request: Request) -> str:
    """Use the client address resolved by the trusted proxy middleware."""
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


GUEST_QUOTA_COOKIE = "paperplane_guest_quota"
GUEST_QUOTA_COOKIE_MAX_AGE = 30 * 24 * 60 * 60


def _guest_quota_cookie_value() -> tuple[str, str]:
    """Create a signed, opaque browser identifier and its stable quota digest."""
    random_id = secrets.token_urlsafe(32)
    signature = hmac.new(config.JWT_SECRET.encode("utf-8"), random_id.encode("ascii"), hashlib.sha256).hexdigest()
    quota_id = hmac.new(
        config.JWT_SECRET.encode("utf-8"), f"guest-quota:{random_id}".encode("ascii"), hashlib.sha256
    ).hexdigest()[:32]
    return f"{random_id}.{signature}", quota_id


def _guest_quota_id_from_cookie(value: str | None) -> str | None:
    if not value or len(value) > 160:
        return None
    random_id, separator, supplied_signature = value.rpartition(".")
    if not separator or not re.fullmatch(r"[A-Za-z0-9_-]{32,64}", random_id):
        return None
    expected = hmac.new(config.JWT_SECRET.encode("utf-8"), random_id.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied_signature, expected):
        return None
    return hmac.new(
        config.JWT_SECRET.encode("utf-8"), f"guest-quota:{random_id}".encode("ascii"), hashlib.sha256
    ).hexdigest()[:32]


def quota_client_identity(request: Request) -> str:
    """Keep guest daily usage separate per browser and network address."""
    device_id = getattr(request.state, "guest_quota_id", None)
    if not device_id:
        device_id = _guest_quota_id_from_cookie(request.cookies.get(GUEST_QUOTA_COOKIE))
    return f"{get_client_ip(request)}|{device_id}" if device_id else get_client_ip(request)


_BILLABLE_AI_ENDPOINTS = {
    "/api/ai/chat",
    "/api/ai/chat/stream",
    "/api/ai/summarize",
    "/api/ai/extract",
    "/api/ai/translate",
}


def _quota_identity_from_request(request: Request) -> str | None:
    token = (request.headers.get("x-api-key") or "").strip()
    authorization = request.headers.get("authorization", "")
    if not token and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token:
        token = (request.cookies.get("paperplane_token") or "").strip()
    return authenticate(token) if token else None


def _quota_limit_response(usage: int, tier: str, authenticated: bool) -> JSONResponse:
    if authenticated:
        message = f"Daily limit reached ({FREE_TIER_DAILY_LIMIT}/{FREE_TIER_DAILY_LIMIT} operations on Free Tier). Paid plans have no daily operation cap; upload and batch limits still apply."
    else:
        message = f"Daily guest limit reached ({FREE_TIER_DAILY_LIMIT}/{FREE_TIER_DAILY_LIMIT} operations). Create a free account or choose a paid plan with no daily operation cap; upload and batch limits still apply."
    return JSONResponse(status_code=402, content={
        "detail": {"code": "TIER_LIMIT_REACHED", "message": message, "limit": FREE_TIER_DAILY_LIMIT, "usage": usage, "tier": tier}
    })


@app.middleware("http")
async def attach_session_isolation_headers_and_cookies(request: Request, call_next):
    """Prevent shared caching on auth/billing endpoints and commit single-use return recovery cookies."""
    response = await call_next(request)
    path = request.url.path
    if (
        path in {"/api/auth/me", "/api/billing/status", "/api/billing/orders", "/api/quota/check", "/api/support/tickets"}
        or path.startswith("/api/billing/verify-order/")
    ):
        response.headers["Cache-Control"] = "private, no-store"
        existing_vary = response.headers.get("Vary", "")
        vary_parts = [part.strip() for part in existing_vary.split(",") if part.strip()]
        if not any(part.lower() == "cookie" for part in vary_parts):
            vary_parts.append("Cookie")
        response.headers["Vary"] = ", ".join(vary_parts)
    for cookie_args in getattr(request.state, "_billing_set_cookies", []) or []:
        key, value, max_age, cookie_path, samesite = cookie_args
        response.set_cookie(
            key=key,
            value=value,
            max_age=max_age,
            httponly=True,
            secure=SECURE_COOKIES,
            samesite=samesite,
            path=cookie_path,
        )
    for del_args in getattr(request.state, "_billing_del_cookies", []) or []:
        key, cookie_path, samesite = del_args
        response.delete_cookie(
            key=key,
            path=cookie_path,
            httponly=True,
            secure=SECURE_COOKIES,
            samesite=samesite,
        )
    return response


@app.middleware("http")
async def count_ai_and_studio_operations(request: Request, call_next):
    """Apply the same free daily operation quota to billable AI and Studio POST workflows."""
    path = request.url.path
    expected_user = (request.headers.get("x-paperplane-expected-user") or "").strip()
    try:
        if expected_user and (path.startswith("/api/ai/") or path.startswith("/api/studio/")):
            actual_identity = _quota_identity_from_request(request) or ""
            if actual_identity != expected_user:
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "Your active account session changed in another tab. Refresh this page before continuing.",
                        "code": "SESSION_USER_MISMATCH",
                    },
                )
        # Reads such as /api/ai/capabilities are called while rendering tool pages.
        # Counting them against the provider request budget lets ordinary navigation
        # exhaust the user's 12 AI calls/minute before they submit a single document.
        provider_ai_call = request.method == "POST" and (
            path in _BILLABLE_AI_ENDPOINTS or path == "/api/ai/test-connection"
        )
        if provider_ai_call:
            identity = _quota_identity_from_request(request) or get_client_ip(request)
            if not consume_rate_limit(f"ai-account:{identity}", 12, window_seconds=60):
                return JSONResponse(
                    status_code=429,
                    content={"detail": "AI request limit exceeded. Try again in a minute."},
                    headers={"Retry-After": "60"},
                )
        _non_billable_studio_posts = {
            "/api/studio/forms/analyze",
            "/api/studio/security/inspect",
            "/api/studio/compress/analyze",
            "/api/studio/sign/verify",
        }
        billable = request.method == "POST" and (
            path in _BILLABLE_AI_ENDPOINTS
            or (path.startswith("/api/studio/") and path not in _non_billable_studio_posts)
        )
        if not billable:
            user_id = None
            reservation = None
        else:
            user_id = _quota_identity_from_request(request)
            reservation = False
    except sqlite3.OperationalError:
        return JSONResponse(status_code=503, content={"detail": "Database busy while checking session. Please retry."})
    if not billable:
        return await call_next(request)
    if REQUIRE_AUTH and not user_id:
        return await call_next(request)
    client_ip = quota_client_identity(request)
    allowed, usage, tier = check_operation_quota(user_id, client_ip, FREE_TIER_DAILY_LIMIT)
    if not allowed:
        return _quota_limit_response(usage, tier, bool(user_id))

    subject = f"user:{user_id}" if user_id else f"ip:{client_ip}"
    usage_day = date.today().isoformat()
    limit = FREE_TIER_DAILY_LIMIT if tier == "free" else None
    count = persistence.reserve_daily_usage(subject, limit, usage_day)
    if count is None:
        return _quota_limit_response(get_daily_usage(subject, usage_day), tier, bool(user_id))

    try:
        response = await call_next(request)
    except BaseException:
        persistence.refund_daily_usage(subject, usage_day)
        raise
    if response.status_code >= 400:
        persistence.refund_daily_usage(subject, usage_day)
        return response

    if path == "/api/ai/chat/stream":
        body_iterator = response.body_iterator

        async def refund_incomplete_stream():
            completed = False
            try:
                async for chunk in body_iterator:
                    data = chunk.decode("utf-8", errors="ignore") if isinstance(chunk, bytes) else str(chunk)
                    completed = completed or data.startswith("event: done\n")
                    yield chunk
            finally:
                if not completed:
                    persistence.refund_daily_usage(subject, usage_day)

        response.body_iterator = refund_incomplete_stream()
        response.headers["X-Paperplane-Operations-Today"] = str(count)
        return response

    response.headers["X-Paperplane-Operations-Today"] = str(count)
    return response


# Starlette installs newly added middleware outside earlier middleware.
# Quotas and authentication must see the address normalized by the trusted edge.
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=TRUSTED_PROXY_HOSTS)


@app.middleware("http")
async def guest_quota_device_cookie(request: Request, call_next):
    """Issue a signed browser ID so one Docker proxy IP cannot exhaust every guest quota."""
    cookie_value = request.cookies.get(GUEST_QUOTA_COOKIE)
    quota_id = _guest_quota_id_from_cookie(cookie_value)
    new_cookie_value = None
    if quota_id is None:
        new_cookie_value, quota_id = _guest_quota_cookie_value()
    request.state.guest_quota_id = quota_id
    response = await call_next(request)
    if new_cookie_value:
        response.set_cookie(
            key=GUEST_QUOTA_COOKIE,
            value=new_cookie_value,
            max_age=GUEST_QUOTA_COOKIE_MAX_AGE,
            httponly=True,
            secure=SECURE_COOKIES,
            samesite=COOKIE_SAMESITE,
            path="/",
        )
    return response

# Periodic background cleanup daemon
#
# Cleanup is deliberately owned by this daemon.  Request handlers may ask the
# daemon to run sooner, but they must never walk the jobs directory or delete
# files themselves.  That keeps disk cleanup out of latency-sensitive API
# requests and prevents concurrent request threads from racing the purger.
cleanup_requested = threading.Event()


def periodic_cleanup_worker():
    while True:
        try:
            # Run every 24 hours, or immediately when an administrative
            # trigger queues a cleanup request.
            cleanup_requested.wait(timeout=CLEANUP_INTERVAL_SECONDS)
            cleanup_requested.clear()
            cleanup_expired_jobs()
        except Exception:
            # Cleanup must never terminate the daemon or affect API traffic.
            logger.exception("Background cleanup failed")


cleanup_thread = threading.Thread(target=periodic_cleanup_worker, daemon=True)
cleanup_thread.start()


# Full Operations Catalog
OPERATIONS = {
    # 1. Organize PDF
    "merge": {"label": "Merge PDF", "category": "Organize PDF", "accept": "pdf", "implemented": True, "description": "Combine PDFs in the order you add them into one unified document."},
    "split": {"label": "Split / extract", "category": "Organize PDF", "accept": "pdf", "implemented": True, "description": "Extract specific pages or page ranges into a clean new PDF."},
    "remove": {"label": "Remove pages", "category": "Organize PDF", "accept": "pdf", "implemented": True, "description": "Delete unwanted pages from any PDF document."},
    "rotate": {"label": "Rotate PDF", "category": "Organize PDF", "accept": "pdf", "implemented": True, "description": "Rotate pages 90, 180, or 270 degrees clockwise."},
    "organize": {"label": "Page Organizer", "category": "Organize PDF", "accept": "pdf", "implemented": True, "description": "Reorder pages by entering their page numbers in the desired output order."},
    "scan_pdf": {"label": "Scan to PDF", "category": "Organize PDF", "accept": "image", "implemented": True, "description": "Create A4, US Letter, or original-size (200 DPI) PDFs from photos. Server processing applies automatic contrast and sharpness enhancement; browser processing stays on this device and skips enhancement."},

    # 2. Optimize PDF
    "compress": {"label": "Compress PDF", "category": "Optimize PDF", "accept": "pdf", "implemented": True, "description": "True lossy & lossless compression optimizing image streams and deflating structures."},
    "repair": {"label": "Repair PDF", "category": "Optimize PDF", "accept": "pdf", "implemented": True, "description": "Rebuild corrupted, unreadable, or damaged PDF files."},
    "ocr": {"label": "OCR PDF", "category": "Optimize PDF", "accept": "pdf", "implemented": True, "description": "Inject searchable text layer into scanned documents."},

    # 3. Convert to PDF
    "jpg_to_pdf": {"label": "JPG/PNG to PDF", "category": "Convert to PDF", "accept": "image", "implemented": True, "description": "Convert JPG, PNG, and TIFF images into a high-quality PDF."},
    "word_to_pdf": {"label": "Word to PDF", "category": "Convert to PDF", "accept": "office", "implemented": True, "description": "Convert Microsoft Word (.docx) documents to PDF."},
    "excel_to_pdf": {"label": "Excel to PDF", "category": "Convert to PDF", "accept": "office", "implemented": True, "description": "Convert Excel spreadsheets (.xlsx) to formatted landscape PDF."},
    "powerpoint_to_pdf": {"label": "PowerPoint to PDF", "category": "Convert to PDF", "accept": "office", "implemented": True, "description": "Convert PowerPoint presentations (.pptx) to PDF slides."},
    "html_to_pdf": {"label": "HTML to PDF", "category": "Convert to PDF", "accept": "url", "implemented": True, "description": "Convert a publicly reachable web page URL to PDF; this form does not accept pasted HTML snippets."},

    # 4. Convert from PDF
    "pdf_to_jpg": {"label": "PDF to JPG", "category": "Convert from PDF", "accept": "pdf", "implemented": True, "description": "Export selected pages or the full document as high-resolution images bundled in a ZIP archive."},
    "pdf_to_word": {"label": "PDF to Word", "category": "Convert from PDF", "accept": "pdf", "implemented": True, "description": "Convert PDF documents to editable Microsoft Word (.docx)."},
    "pdf_to_excel": {"label": "PDF to Excel", "category": "Convert from PDF", "accept": "pdf", "implemented": True, "description": "Extract structured tables into an Excel (.xlsx) workbook."},
    "pdf_to_powerpoint": {"label": "PDF to PowerPoint", "category": "Convert from PDF", "accept": "pdf", "implemented": True, "description": "Convert PDF pages into PowerPoint presentation slides (.pptx)."},
    "pdf_to_pdfa": {"label": "PDF to PDF/A", "category": "Convert from PDF", "accept": "pdf", "implemented": True, "description": "Convert documents to PDF/A-1b (default) or PDF/A-2b using Ghostscript and an sRGB output profile."},
    "pdf_to_text": {"label": "PDF to Text", "category": "Convert from PDF", "accept": "pdf", "implemented": True, "description": "Extract plain selectable text from document streams."},
    "pdf_to_markdown": {"label": "PDF to Markdown", "category": "Convert from PDF", "accept": "pdf", "implemented": True, "description": "Convert formatted documents into structured Markdown."},

    # 5. Edit PDF
    "edit": {"label": "Add Text & Stamps", "category": "Edit PDF", "accept": "pdf", "implemented": True, "description": "Add text, stamps, and positioned content over PDF pages. Existing PDF text cannot be selected or replaced."},
    "annotate": {"label": "Annotate PDF", "category": "Edit PDF", "accept": "pdf", "implemented": True, "description": "Highlight, underline, strike through, add sticky notes, or place rectangles on PDF pages."},
    "crop": {"label": "Crop PDF", "category": "Edit PDF", "accept": "pdf", "implemented": True, "description": "Trim page margins from top, bottom, left, and right."},
    "redact": {"label": "Redact PDF", "category": "Edit PDF", "accept": "pdf", "implemented": True, "description": "Permanently sanitize and black-out confidential keywords."},
    "watermark": {"label": "Watermark PDF", "category": "Edit PDF", "accept": "pdf", "implemented": True, "description": "Overlay dynamic text or image watermarks with custom opacity."},
    "page_numbers": {"label": "Page Numbers", "category": "Edit PDF", "accept": "pdf", "implemented": True, "description": "Add customizable page numbers to headers or footers."},

    # 6. Security
    "protect": {"label": "Protect PDF", "category": "Security", "accept": "pdf", "implemented": True, "description": "Encrypt a PDF with one password using AES-256; separate owner-password and permission controls are not provided."},
    "unlock": {"label": "Unlock PDF", "category": "Security", "accept": "pdf", "implemented": True, "description": "Remove password protection and permission restrictions."},
    "sign": {"label": "Signature Stamp", "category": "Security", "accept": "pdf", "implemented": True, "description": "Add a typed visual signature mark. It does not verify identity or create a certified or cryptographic signature."},

    # 7. Advanced & AI Tools
    "compare": {"label": "Compare PDF", "category": "Advanced", "accept": "pdf", "implemented": True, "description": "Compare downloads a .txt diff file listing differences between two versions."},
    "forms": {"label": "Fill PDF Form", "category": "Advanced", "accept": "pdf", "implemented": True, "description": "Populate interactive PDF form fields from JSON data."},
    "metadata": {"label": "PDF Metadata", "category": "Advanced", "accept": "pdf", "implemented": True, "description": "View and modify document metadata (Title, Author, Subject)."},
    "ai_chat": {"label": "AI PDF Chat", "category": "AI tools", "accept": "pdf", "implemented": True, "description": "Ask questions to your document with RAG and exact page citations."},
    "ai_extract": {"label": "Smart Metadata", "category": "AI tools", "accept": "pdf", "implemented": True, "description": "Extract invoices and resumes into structured JSON & CSV."},
    "summarize": {"label": "AI Summarize", "category": "AI tools", "accept": "pdf", "implemented": True, "description": "Generate an executive overview and key takeaways from a PDF of up to 120 pages."},
    "translate": {"label": "AI Translate", "category": "AI tools", "accept": "pdf", "implemented": True, "description": "Translate document content while preserving formatting."},
    "photo_resizer": {"label": "Exam Photo & Signature Resizer", "category": "Photo Tools", "accept": "image", "implemented": True, "description": "Resize photos and signatures to exact dimensions and KB limits for SSC, UPSC, and state exams."},
    "photo_compress": {"label": "Compress Photo / Image", "category": "Photo Tools", "accept": "image", "implemented": True, "description": "Compress JPG, PNG, or WebP photos to exact target KB or quality percentage."},
    "photo_resize": {"label": "Resize Photo Dimensions", "category": "Photo Tools", "accept": "image", "implemented": True, "description": "Resize photo width, height, passport format (3.5x4.5cm), or custom percentage."},
    "photo_merge": {"label": "Merge Photos into One", "category": "Photo Tools", "accept": "image", "implemented": True, "description": "Combine multiple photos side-by-side, stacked vertically, or in a photo collage."},
    "mask_aadhaar": {"label": "Mask Aadhaar Card", "category": "Security", "accept": "pdf_or_image", "implemented": True, "description": "Automatically redact first 8 digits of Aadhaar numbers per UIDAI guidelines."},
    "grayscale": {"label": "Convert to Grayscale", "category": "Organize PDF", "accept": "pdf", "implemented": True, "description": "Convert colored PDF pages to monochrome for printing. Output size varies, and colored pages may become image-based."},
    "flatten": {"label": "Flatten PDF Forms", "category": "Edit PDF", "accept": "pdf", "implemented": True, "description": "Bake all interactive form fields into the page content, creating a non-editable submission copy."},
}


# Public, human-readable URLs for every operation.  Keep this map explicit so
# the SEO surface stays stable even if an internal operation id changes.
OPERATION_SLUGS = {
    "merge": "merge-pdf",
    "split": "split-pdf",
    "remove": "remove-pages-pdf",
    "rotate": "rotate-pdf",
    "organize": "organize-pdf",
    "scan_pdf": "scan-to-pdf",
    "compress": "compress-pdf",
    "repair": "repair-pdf",
    "ocr": "ocr-pdf",
    "jpg_to_pdf": "jpg-to-pdf",
    "word_to_pdf": "word-to-pdf",
    "excel_to_pdf": "excel-to-pdf",
    "powerpoint_to_pdf": "powerpoint-to-pdf",
    "html_to_pdf": "html-to-pdf",
    "pdf_to_jpg": "pdf-to-jpg",
    "pdf_to_word": "pdf-to-word",
    "pdf_to_excel": "pdf-to-excel",
    "pdf_to_powerpoint": "pdf-to-powerpoint",
    "pdf_to_pdfa": "pdf-to-pdfa",
    "pdf_to_text": "pdf-to-text",
    "pdf_to_markdown": "pdf-to-markdown",
    "edit": "edit-pdf",
    "annotate": "annotate-pdf",
    "crop": "crop-pdf",
    "redact": "redact-pdf",
    "watermark": "watermark-pdf",
    "page_numbers": "add-page-numbers-to-pdf",
    "protect": "protect-pdf",
    "unlock": "unlock-pdf",
    "sign": "sign-pdf",
    "compare": "compare-pdf",
    "forms": "fill-pdf-form",
    "metadata": "pdf-metadata",
    "ai_chat": "ai-pdf-chat",
    "ai_extract": "extract-pdf-data",
    "summarize": "summarize-pdf",
    "translate": "translate-pdf",
    "photo_resizer": "ssc-photo-resizer",
    "photo_compress": "compress-image-online",
    "photo_resize": "resize-image-dimensions",
    "photo_merge": "merge-photos-online",
    "mask_aadhaar": "mask-aadhaar-card-online",
    "grayscale": "convert-pdf-to-grayscale",
    "flatten": "flatten-pdf",
}
SLUG_TO_OPERATION = {slug: operation for operation, slug in OPERATION_SLUGS.items()}

# Route-specific SEO content is intentionally data-driven.  Each operation has
# its own search intent, three technical FAQs, a concrete three-step workflow,
# and a four-link internal cluster so the public pages are useful documents,
# not 37 copies of the same landing template.
SEO_CATALOG = {
    "merge": {
        "title": "Merge PDF Files Online — Combine PDFs Free | Paperplane",
        "description": "Merge PDF files in the order you add them, then download one clean document with Paperplane's private PDF merger.",
        "heading": "Merge PDF files in the order you add them",
        "intro": "Combine contracts, scans, invoices, or reports into one PDF. Files are merged in the order you add them.",
        "how_to": ("Choose the PDFs to merge", "Check the file list; files merge in the order added", "Download the merged document"),
        "faqs": (
            ("Can I merge PDF files without uploading them?", "Yes. Choose browser processing to merge supported files in your browser. Larger or unsupported files can use temporary server processing; expired job files are removed on the configured cleanup schedule (24-hour retention by default)."),
            ("Does merging change page quality?", "Merging copies the source page objects into one document. It does not rasterize pages, so selectable text, vector artwork, and embedded images retain their source quality."),
            ("How many PDFs can I combine at once?", "The web workflow accepts batch uploads within the configured file and request limits. PDFs merge in the order you add them; remove files and add them again to change the order."),
        ),
        "related": ("split", "compress", "organize", "rotate"),
    },
    "split": {
        "title": "Split PDF Online — Extract Pages & Ranges Free | Paperplane",
        "description": "Split a PDF by page ranges, extract selected pages, or create separate files with Paperplane's precise online PDF splitter.",
        "heading": "Split a PDF by pages or ranges",
        "intro": "Extract only the pages you need from a long PDF and keep the result ready for sharing, archiving, or editing.",
        "how_to": ("Choose the source PDF", "Enter page numbers or ranges", "Download the extracted PDF files"),
        "faqs": (
            ("Can I split a PDF into selected pages?", "Yes. Enter individual pages such as 2,5,9 or ranges such as 3-7. Duplicate page selections are normalized before the output is written."),
            ("Will splitting preserve links and text?", "The page objects are copied rather than rendered as images, so selectable text, annotations, links, and vector content remain available when the source PDF supports them."),
            ("Can I split every page into its own PDF?", "Use the page-range workflow with a full range or the document split controls to generate separate page outputs, packaged for convenient download when multiple files are created."),
        ),
        "related": ("merge", "remove", "organize", "pdf_to_jpg"),
    },
    "remove": {
        "title": "Remove Pages from PDF Online — Delete PDF Pages | Paperplane",
        "description": "Delete unwanted pages from a PDF, preview the remaining document, and export a clean file with Paperplane's secure page remover.",
        "heading": "Remove unwanted pages from a PDF",
        "intro": "Clean up duplicate scans, blank pages, or confidential sections without rebuilding the entire document from scratch.",
        "how_to": ("Open the PDF page organizer", "Select pages to delete", "Confirm and download the cleaned PDF"),
        "faqs": (
            ("Can I delete more than one PDF page at a time?", "Yes. Select multiple thumbnails or enter page selections, then confirm the deletion. The service prevents deleting every page so the result remains a valid document."),
            ("Is deleting a page reversible?", "The exported PDF does not contain the deleted page objects. Keep the original file if you may need to restore those pages later."),
            ("Does the remaining PDF keep its original formatting?", "Yes. Remaining pages are retained as PDF page objects; page content is not converted into screenshots during deletion."),
        ),
        "related": ("organize", "split", "redact", "merge"),
    },
    "rotate": {
        "title": "Rotate an Entire PDF Online — Turn Pages 90° or 180° | Paperplane",
        "description": "Rotate every page in a PDF by 90, 180, or 270 degrees and download the corrected document with Paperplane.",
        "heading": "Rotate the entire PDF document",
        "intro": "Apply one rotation angle to every page in the document. To rotate selected pages independently, open Page Organizer.",
        "how_to": ("Upload the PDF", "Choose the rotation angle", "Download the reoriented PDF"),
        "faqs": (
            ("Can I rotate only one page in a PDF?", "This tool applies one angle to the entire document. Open Page Organizer to rotate individual pages."),
            ("Does rotation reduce image quality?", "No. Rotation updates the page orientation metadata and layout rather than re-encoding the page as a lower-quality image."),
            ("Can I rotate mixed portrait and landscape pages?", "Use Page Organizer to rotate selected pages independently. Rotate PDF applies one angle to all pages."),
        ),
        "related": ("organize", "crop", "merge", "pdf_to_jpg"),
    },
    "organize": {
        "title": "Organize PDF Pages Online — Reorder, Rotate & Delete | Paperplane",
        "description": "Reorder PDF pages by entering each page number once in the output order, then download the organized file.",
        "heading": "Reorder PDF pages by page number",
        "intro": "Enter every page number exactly once in the order you want, such as 3,1,2, and download the organized PDF.",
        "how_to": ("Load the PDF into Page Organizer", "Enter the complete output order as comma-separated page numbers", "Download and review the organized PDF"),
        "faqs": (
            ("Can I reorder PDF pages on a phone?", "Yes. Enter the desired page numbers in order, separated by commas, and include every page exactly once."),
            ("Can I rotate or delete pages here?", "Use Rotate PDF or Remove pages for those actions; Page Organizer changes page order."),
            ("How can I check the new page order?", "Open the downloaded PDF and review its pages before sharing it."),
        ),
        "related": ("merge", "remove", "rotate", "page_numbers"),
    },
    "scan_pdf": {
        "title": "Scan to PDF Online — Convert Photos & Scans | Paperplane",
        "description": "Turn photographed pages into A4, US Letter, or original-size PDFs. Server processing applies automatic contrast and sharpness enhancement; browser processing stays on this device and skips enhancement.",
        "heading": "Turn photos and scans into a readable PDF",
        "intro": "Prepare receipts, whiteboard photos, and paper documents for sharing with a focused scan-to-PDF workflow.",
        "how_to": ("Upload images in the order they should appear", "Choose A4, US Letter, or original size; browser mode stays local without enhancement, while server mode applies contrast and sharpness enhancement", "Export the PDF and check its page size and readability"),
        "faqs": (
            ("What image formats can I use for scan to PDF?", "The workflow accepts common image formats including JPG, PNG, TIFF, and WebP when the browser or server image decoder can verify them safely."),
            ("Which processing mode enhances scan images?", "Temporary server processing applies automatic contrast and sharpness enhancement. Browser processing keeps the images on this device and skips enhancement; the tool tells you this before export. Neither mode adds searchable text. Run OCR PDF afterward when you need text search or selection."),
            ("Can I combine multiple photographed pages?", "Yes. Add a batch of images, arrange their sequence, and export them as a single PDF document."),
        ),
        "related": ("jpg_to_pdf", "ocr", "compress", "organize"),
    },
    "compress": {
        "title": "Compress PDF Online — Reduce PDF File Size | Paperplane",
        "description": "Compress PDF files with lossless structure cleanup or quality-based image optimization while keeping documents usable and readable.",
        "heading": "Compress a PDF without guesswork",
        "intro": "Choose a balanced, smaller, or maximum reduction profile and compare the output size before sharing the result.",
        "how_to": ("Upload a PDF and inspect its size", "Choose lossless or quality-based compression", "Download the smaller verified PDF"),
        "faqs": (
            ("How much can PDF compression reduce a file?", "The reduction depends on image resolution, embedded fonts, duplicate objects, and stream structure. Text-heavy PDFs often shrink less than scan-heavy PDFs with large images."),
            ("Does compression make a PDF blurry?", "Lossless mode avoids image quality changes. Quality-based profiles may downsample or recompress images, so choose the balanced profile when readability matters."),
            ("Where is my PDF processed?", "Compression runs in Paperplane's temporary processing workspace. The source file and result are removed after the configured retention period (24 hours by default)."),
        ),
        "related": ("pdf_to_jpg", "repair", "ocr", "merge"),
    },
    "repair": {
        "title": "Repair PDF Online — Fix Corrupted PDF Files | Paperplane",
        "description": "Repair damaged or unreadable PDF files by rebuilding cross-reference data and validating the recovered document.",
        "heading": "Repair a damaged or unreadable PDF",
        "intro": "Attempt a controlled PDF repair when a viewer reports a broken xref table, missing objects, or a malformed file structure.",
        "how_to": ("Select the damaged PDF", "Run structural recovery", "Download and verify the repaired file"),
        "faqs": (
            ("What PDF problems can repair fix?", "Repair can recover files with damaged cross-reference tables, inconsistent object offsets, or recoverable stream structure. It cannot reconstruct bytes that were never saved."),
            ("Will repair change the visible pages?", "The repair process prioritizes preserving recoverable page objects. Always compare the result with the original because severely damaged files may lose unrecoverable content."),
            ("Is a repaired PDF safe to open?", "The output is validated before download, but users should still treat untrusted PDFs as untrusted and use sanitize controls when removing active content matters."),
        ),
        "related": ("compress", "metadata", "redact", "pdf_to_text"),
    },
    "ocr": {
        "title": "OCR PDF Online — Make Scanned PDFs Searchable | Paperplane",
        "description": "Run OCR on scanned PDF pages to add searchable text while keeping the original page image visible.",
        "heading": "Make a scanned PDF searchable with OCR",
        "intro": "Create a text layer for scanned invoices, receipts, forms, and archival documents so users can search and copy recognized text.",
        "how_to": ("Upload a scanned PDF", "After upload, select an available OCR language", "Download the searchable PDF"),
        "faqs": (
            ("Does OCR change the original scan?", "OCR adds recognized text behind or alongside the scanned page. The visual page remains available, while recognition accuracy depends on resolution, contrast, and language."),
            ("Which languages are supported?", "Available languages depend on the installed OCR language packs and deployment configuration. The interface reports runtime capability instead of claiming unsupported languages."),
            ("Can OCR recognize handwriting?", "Standard OCR is optimized for printed characters. Handwriting accuracy varies substantially and should be reviewed before relying on the extracted text."),
        ),
        "related": ("scan_pdf", "pdf_to_text", "compress", "pdf_to_markdown"),
    },
    "jpg_to_pdf": {
        "title": "JPG to PDF Converter — Convert Images to PDF Free | Paperplane",
        "description": "Convert selected JPG, PNG, TIFF, and WebP images into a PDF in the order you choose them.",
        "heading": "Convert images into one PDF",
        "intro": "Build a shareable PDF from photos, receipts, scans, or design exports without opening a full desktop office suite.",
        "how_to": ("Select JPG or other supported images", "Upload them in the order you want in the PDF", "Download the generated PDF"),
        "faqs": (
            ("Can I convert several JPG files into one PDF?", "Yes. Select multiple images in the order you want them to appear, then export them as pages in one PDF document."),
            ("What happens to image resolution?", "The converter preserves the source pixel data where practical and maps it to a PDF page. Very large images may be normalized to keep the output manageable."),
            ("Can I create a PDF from phone photos?", "Yes. Mobile browsers can select images from the device file picker, and the responsive workflow supports touch-first ordering."),
        ),
        "related": ("pdf_to_jpg", "scan_pdf", "compress", "merge"),
    },
    "word_to_pdf": {
        "title": "Word to PDF Converter — Convert DOCX to PDF | Paperplane",
        "description": "Convert DOCX and Word documents to PDF with layout-aware rendering and a verified download.",
        "heading": "Convert Word documents to PDF",
        "intro": "Turn editable DOCX files into shareable PDFs while preserving headings, tables, images, and page layout as faithfully as the installed converter allows.",
        "how_to": ("Choose a DOC or DOCX file", "Convert with the available document renderer", "Download the rendered PDF"),
        "faqs": (
            ("Will Word formatting be preserved in the PDF?", "The conversion uses the available document renderer and preserves supported styles, tables, images, headers, and footers. Complex fonts or unsupported features may vary by renderer."),
            ("Can I convert Word to PDF without Microsoft Word?", "Yes. Paperplane uses a local or configured document conversion engine, so Microsoft Word does not need to be installed on the browser device."),
            ("Can I protect the converted PDF afterward?", "Yes. Send the resulting PDF to Protect PDF to apply password encryption and permissions after the document conversion completes."),
        ),
        "related": ("pdf_to_word", "compress", "protect", "pdf_to_pdfa"),
    },
    "excel_to_pdf": {
        "title": "Excel to PDF Converter — Convert XLSX Spreadsheets | Paperplane",
        "description": "Convert Excel XLSX spreadsheets into readable PDF reports with sheet-aware rendering and privacy-first document processing.",
        "heading": "Convert Excel spreadsheets to PDF",
        "intro": "Create a fixed-layout PDF from workbooks, tables, and financial sheets for review, printing, and distribution.",
        "how_to": ("Upload an XLS or XLSX workbook", "Convert the workbook and review its pages", "Download the formatted PDF"),
        "faqs": (
            ("Can Excel to PDF include multiple worksheets?", "Yes. The converter can render workbook sheets supported by the installed Office engine. Review page counts and sheet breaks before distributing the output."),
            ("Why does a spreadsheet become landscape PDF?", "Wide tables generally need landscape orientation to keep columns legible. The conversion engine chooses a layout that fits the workbook content where possible."),
            ("Are formulas recalculated before conversion?", "Calculation behavior depends on the source workbook and converter. The resulting PDF contains rendered values and formatting, not editable spreadsheet formulas."),
        ),
        "related": ("pdf_to_excel", "compress", "protect", "word_to_pdf"),
    },
    "powerpoint_to_pdf": {
        "title": "PowerPoint to PDF Converter — Convert PPTX Slides | Paperplane",
        "description": "Convert PowerPoint presentations to PDF slide decks while retaining supported text, images, shapes, and slide order.",
        "heading": "Convert PowerPoint slides to PDF",
        "intro": "Share a stable, device-independent version of a presentation without asking recipients to install PowerPoint.",
        "how_to": ("Select a PPT or PPTX presentation", "Convert the slides with the available renderer", "Download the PDF slide deck"),
        "faqs": (
            ("Does PowerPoint to PDF keep the slide order?", "Yes. Slides are rendered in their source sequence unless you reorganize the exported PDF afterward with Page Organizer."),
            ("Are animations included in a PDF?", "PDF is a static format, so animations and transitions are represented by the slide's static content rather than playable motion."),
            ("Can I extract slides back to PowerPoint?", "Use PDF to PowerPoint for an editable reconstruction. Text and layout fidelity depends on the PDF structure and the conversion engine."),
        ),
        "related": ("pdf_to_powerpoint", "pdf_to_jpg", "compress", "protect"),
    },
    "html_to_pdf": {
        "title": "HTML to PDF Converter — Render Web Pages to PDF | Paperplane",
        "description": "Render a publicly reachable webpage URL into a PDF, then review the generated page breaks and layout.",
        "heading": "Convert a public webpage to PDF",
        "intro": "Create a portable PDF from a publicly reachable web page URL. This form accepts a URL, not pasted HTML snippets.",
        "how_to": ("Enter an allowed public URL", "Review the URL and start the conversion", "Download the rendered PDF"),
        "faqs": (
            ("Can HTML to PDF access private network URLs?", "No. The URL form blocks loopback, private-network, and metadata destinations. It accepts public URLs only and does not provide an HTML paste field."),
            ("Will CSS styles render in the PDF?", "Supported CSS is rendered by the configured browser engine. Highly dynamic scripts, cross-origin assets, and unsupported browser features may not reproduce exactly."),
            ("Can I use HTML to PDF for invoices?", "Yes, if the HTML is trusted and the page layout is designed for print. Validate fonts, page breaks, and external assets before using the output operationally."),
        ),
        "related": ("pdf_to_text", "pdf_to_markdown", "compress", "protect"),
    },
    "pdf_to_jpg": {
        "title": "PDF to JPG Converter — Convert PDF Pages to Images | Paperplane",
        "description": "Convert PDF pages to high-resolution JPG images in a ZIP bundle for previews, publishing, or image-based workflows.",
        "heading": "Convert PDF pages to JPG images",
        "intro": "Choose specific pages or rasterize the full document for systems that accept images instead of PDF files.",
        "how_to": ("Upload the source PDF", "Optionally enter page numbers or ranges, then choose an export resolution", "Download the selected JPG images"),
        "faqs": (
            ("Is PDF to JPG conversion lossless?", "JPG is a lossy image format. Choose an appropriate quality setting, or use a lossless image workflow when text and line art must remain pixel-perfect."),
            ("Can I convert only selected PDF pages?", "Yes. Enter page numbers or ranges such as 1, 3-5 in Pages to export. Leave the field blank to export every page."),
            ("Why is the result downloaded as a ZIP file?", "A multi-page PDF produces multiple image files. Packaging them in a ZIP keeps the page set together and avoids ambiguous browser downloads."),
        ),
        "related": ("jpg_to_pdf", "pdf_to_text", "compress", "split"),
    },
    "pdf_to_word": {
        "title": "PDF to Word Converter — Convert PDF to DOCX | Paperplane",
        "description": "Convert PDF files into editable Word DOCX documents with text extraction, layout reconstruction, and privacy-first processing.",
        "heading": "Convert PDF files to editable Word documents",
        "intro": "Recover editable paragraphs and tables from a PDF when the next step is revision rather than distribution.",
        "how_to": ("Select a text-based PDF", "Convert the document and review its text layout", "Download the editable DOCX file"),
        "faqs": (
            ("Will PDF to Word preserve the original layout?", "The converter reconstructs paragraphs, text blocks, and supported tables. Exact fidelity varies with columns, positioned text, embedded fonts, and scanned content."),
            ("Can scanned PDFs be converted to Word?", "Scanned pages need OCR before editable text can be reconstructed. Use OCR PDF first when the source contains page images rather than a text layer."),
            ("Does PDF to Word preserve signatures?", "Visual signature marks may convert as page artwork, but cryptographic signature semantics are not preserved as an editable Word signature."),
        ),
        "related": ("word_to_pdf", "ocr", "pdf_to_text", "compress"),
    },
    "pdf_to_excel": {
        "title": "PDF to Excel Converter — Extract Tables to XLSX | Paperplane",
        "description": "Extract structured PDF tables into Excel XLSX workbooks for analysis, cleanup, and downstream reporting.",
        "heading": "Convert PDF tables to Excel",
        "intro": "Move tabular data out of a report and into a workbook without manually retyping every row.",
        "how_to": ("Upload a table-containing PDF", "Convert the extracted content, then review the workbook", "Download the XLSX workbook"),
        "faqs": (
            ("Can PDF to Excel extract scanned tables?", "Scanned tables require OCR and table recognition. Results depend on scan quality, cell borders, column alignment, and the language model available to the converter."),
            ("Will formulas be created in the Excel output?", "The output represents extracted values and table structure. It does not infer business formulas that were not explicitly encoded in the PDF."),
            ("Why do merged cells need review?", "PDFs store visual positions rather than spreadsheet cell semantics. Merged headers and irregular columns may need spreadsheet cleanup after extraction."),
        ),
        "related": ("excel_to_pdf", "ocr", "pdf_to_text", "compress"),
    },
    "pdf_to_powerpoint": {
        "title": "PDF to PowerPoint Converter — Convert PDF to PPTX | Paperplane",
        "description": "Convert PDF pages into PowerPoint PPTX slides for editing, presentation reuse, or slide-based review.",
        "heading": "Convert a PDF into PowerPoint slides",
        "intro": "Rebuild a slide deck from a PDF when you need to edit supported text and visual elements in a presentation workspace.",
        "how_to": ("Choose the source PDF", "Convert the pages into slides", "Download and review the PPTX presentation"),
        "faqs": (
            ("Will each PDF page become a slide?", "The default workflow maps PDF pages to presentation slides. Complex page content may be represented as grouped or rasterized artwork depending on the source."),
            ("Can I edit text after conversion?", "Recognized text may be editable, while positioned glyphs, outlines, and scanned page images may remain visual content."),
            ("Are animations restored?", "No. A PDF contains static page appearances, so animations and transitions cannot be recovered from the source alone."),
        ),
        "related": ("powerpoint_to_pdf", "pdf_to_jpg", "pdf_to_text", "compress"),
    },
    "pdf_to_pdfa": {
        "title": "PDF to PDF/A Converter — Create Archive-Ready PDFs | Paperplane",
        "description": "Convert PDFs to PDF/A-1b (default) or PDF/A-2b archival format with normalized metadata, embedded resources, and validation-oriented output.",
        "heading": "Convert a PDF to archive-ready PDF/A",
        "intro": "Prepare long-term records for systems that require a standardized, self-contained archival PDF profile.",
        "how_to": ("Upload the source PDF", "Choose PDF/A conversion settings", "Download the archive-ready document"),
        "faqs": (
            ("What is PDF/A-1b?", "PDF/A-1b is an archival conformance profile focused on reliable visual reproduction. It restricts features that depend on external resources or dynamic behavior."),
            ("Why can a PDF/A conversion fail?", "Missing fonts, unsupported transparency, encrypted input, invalid metadata, or active content can prevent a document from meeting the selected archival profile."),
            ("Does PDF/A protect a file with a password?", "PDF/A is an archival conformance target, not an encryption feature. Apply Protect PDF separately when access control is required."),
        ),
        "related": ("metadata", "repair", "protect", "compress"),
    },
    "pdf_to_text": {
        "title": "PDF to Text Converter — Extract Text from PDF | Paperplane",
        "description": "Extract selectable text from PDF pages into a plain text file for search, copying, indexing, or downstream processing.",
        "heading": "Extract text from a PDF",
        "intro": "Turn a text-based PDF into a clean text stream when you need content without page styling or visual layout.",
        "how_to": ("Select a text-based PDF", "Extract text from the full document", "Download the plain text result"),
        "faqs": (
            ("Can PDF to Text extract text from scanned pages?", "Scanned pages contain images rather than characters. Run OCR PDF first to create a searchable text layer, then extract the recognized text."),
            ("Does extraction keep the original formatting?", "Plain text preserves reading order and line content where possible, but it does not retain fonts, colors, exact columns, or page graphics."),
            ("Can I extract only certain pages?", "PDF to Text currently exports the full document. To extract a subset, use Split / extract first, then run PDF to Text on the resulting file."),
        ),
        "related": ("ocr", "pdf_to_markdown", "pdf_to_word", "split"),
    },
    "pdf_to_markdown": {
        "title": "PDF to Markdown Converter — Export Structured Text | Paperplane",
        "description": "Convert PDF content into structured Markdown with headings, paragraphs, lists, and readable text blocks.",
        "heading": "Convert PDF content to Markdown",
        "intro": "Create a portable, developer-friendly text representation for documentation, notes, repositories, and knowledge bases.",
        "how_to": ("Upload a text-based or OCR PDF", "Convert the full document to Markdown", "Download the generated Markdown file"),
        "faqs": (
            ("Does PDF to Markdown preserve headings?", "The converter infers structure from text positioning and typography. Clear heading styles and consistent spacing improve the resulting Markdown hierarchy."),
            ("Can images be included in Markdown output?", "Text conversion focuses on document structure. Image extraction behavior depends on the source PDF and the selected export options."),
            ("Should I run OCR before Markdown conversion?", "Yes for scans. OCR gives the Markdown converter a text layer to work with instead of a page image with no characters."),
        ),
        "related": ("pdf_to_text", "ocr", "html_to_pdf", "pdf_to_word"),
    },
    "edit": {
        "title": "Add Text and Stamps to PDF Pages Online | Paperplane",
        "description": "Add new text, stamps, and positioned content over PDF pages. Existing PDF text cannot be selected or replaced.",
        "heading": "Add Text, Stamps & Shapes to PDF Pages",
        "intro": "Place new labels, dates, stamps, and visual marks over a PDF page. This workspace does not edit or replace text already in the PDF.",
        "how_to": ("Open a PDF in the add-content workspace", "Choose an available tool and place new content on the page", "Apply the overlays and export the updated PDF"),
        "faqs": (
            ("Can I edit existing PDF text?", "No. Existing text cannot currently be selected, replaced, or rewritten. This tool adds new content over the page."),
            ("Are added marks applied to the file or only displayed?", "Exporting writes the new positioned content into the output PDF so it remains visible when the file is opened elsewhere."),
            ("Can I add content to a PDF on a phone?", "Yes. The controls adapt for touch screens, although precise placement is easier on a larger display."),
        ),
        "related": ("annotate", "watermark", "sign", "redact"),
    },
    "annotate": {
        "title": "Annotate PDF Online — Highlight, Draw & Comment | Paperplane",
        "description": "Annotate PDF text with highlights, underlines, or strikeouts; add sticky notes or place rectangle marks in the browser-based workspace.",
        "heading": "Annotate PDF pages for review",
        "intro": "Mark up contracts, research papers, proofs, and drafts without changing the original page text underneath your review layer.",
        "how_to": ("Upload the PDF", "Choose an annotation type and its available options", "Save the annotated PDF for review"),
        "faqs": (
            ("Can I highlight text in a PDF?", "Yes, when the page contains selectable text. Image-only pages can still receive a rectangle mark, but text highlighting requires selectable text."),
            ("Are annotations permanent?", "Annotations are written into the exported PDF. Use Sanitize or flattening controls when a review copy must become a fixed visual document."),
            ("Can collaborators see my comments in another PDF viewer?", "Standard PDF annotation compatibility varies by viewer. Export and verify the result in the target review application before relying on a specific annotation type."),
        ),
        "related": ("edit", "redact", "sign", "forms"),
    },
    "crop": {
        "title": "Crop PDF Online — Trim Margins & Page Size | Paperplane",
        "description": "Crop every PDF page by removing the same top, bottom, left, and right margins from the document.",
        "heading": "Crop PDF pages to the content area",
        "intro": "Trim inconsistent scan borders and improve document presentation without resizing the content manually in a design tool.",
        "how_to": ("Open the PDF crop tool", "Enter the margins to remove from every page", "Download and verify the cropped document"),
        "faqs": (
            ("Does cropping delete the hidden content outside the box?", "Cropping changes the visible page area. For sensitive information, use hardened redaction or page deletion because cropping alone may not remove underlying objects."),
            ("Can I crop all pages with the same margins?", "Yes. This tool applies the same top, bottom, left, and right margins to every page. It does not set a different crop box for selected pages."),
            ("Can crop fix a sideways scan?", "Crop controls trim the page boundary. Use Rotate PDF first or afterward when the problem is page orientation rather than excess margins."),
        ),
        "related": ("rotate", "redact", "scan_pdf", "organize"),
    },
    "redact": {
        "title": "Redact PDF Online — Permanently Remove Sensitive Text | Paperplane",
        "description": "Redact confidential PDF text and regions with a hardened workflow that rewrites page content instead of drawing a removable black box.",
        "heading": "Permanently redact sensitive PDF content",
        "intro": "Remove confidential names, identifiers, and phrases from a document while verifying that the redacted value is absent from the output.",
        "how_to": ("Upload the source PDF", "Identify text or regions to redact", "Apply hardened redaction and verify the result"),
        "faqs": (
            ("Is a black rectangle enough to redact a PDF?", "No. A visual rectangle may leave the original text selectable underneath. Hardened redaction removes or replaces the affected content and verifies the target is not still extractable."),
            ("Can redaction be undone?", "A correctly exported redacted PDF is irreversible. Keep an access-controlled original separately if your retention policy requires it."),
            ("Does redaction remove metadata too?", "Redaction targets visible page content. Use PDF Security or Sanitize to remove metadata, attachments, annotations, and active content as a separate cleanup step."),
        ),
        "related": ("protect", "annotate", "metadata", "sign"),
    },
    "watermark": {
        "title": "Watermark PDF Online — Add Text or Image Watermarks | Paperplane",
        "description": "Add a transparent text or image watermark to PDF pages with adjustable opacity and the tool's built-in placement.",
        "heading": "Watermark PDF pages for ownership or status",
        "intro": "Label drafts, approvals, confidential copies, and branded documents with a watermark that stays visible in the exported PDF.",
        "how_to": ("Choose a PDF", "Enter watermark text or select an image, then set opacity", "Apply the watermark and download"),
        "faqs": (
            ("Can I watermark every page?", "Yes. Choose the full document scope or a selected page range before applying the overlay."),
            ("Can I change watermark opacity?", "Yes. Opacity controls let you balance visibility against readability so body text remains usable underneath the mark."),
            ("Is a watermark a security control?", "A watermark communicates status or ownership but does not prevent copying. Use Protect PDF, permissions, or redaction when access control or removal of content is required."),
        ),
        "related": ("page_numbers", "protect", "edit", "annotate"),
    },
    "page_numbers": {
        "title": "Add Page Numbers to PDF Online — Header & Footer | Paperplane",
        "description": "Add page numbers to PDF headers or footers with configurable placement, numbering offsets, and document-wide output.",
        "heading": "Add page numbers to a PDF",
        "intro": "Make reports, legal packets, and printed documents easier to navigate with consistent numbering applied at export time.",
        "how_to": ("Upload the PDF", "Choose position, format, and starting number", "Apply numbering and download"),
        "faqs": (
            ("Can numbering start at a custom value?", "Yes. Set the starting number and choose the placement pattern so front matter can use a different numbering convention when required."),
            ("Can I add numbers to only selected pages?", "The operation supports page-scoped options where available. Review the page range before applying numbering to avoid altering cover pages."),
            ("Will page numbers overlap existing content?", "Choose a margin-aware header or footer position and preview the document. Cropping or dense source layouts may require a larger offset."),
        ),
        "related": ("organize", "watermark", "edit", "merge"),
    },
    "protect": {
        "title": "Protect PDF Online — Password Encrypt with AES-256 | Paperplane",
        "description": "Protect a PDF with password-based AES-256 encryption. This tool does not provide separate owner-password or permission controls.",
        "heading": "Protect a PDF with strong password encryption",
        "intro": "Add a document-open password before sharing a PDF that contains private, regulated, or commercially sensitive information.",
        "how_to": ("Upload the PDF to the security tool", "Enter a password for the protected copy", "Encrypt and download the protected PDF"),
        "faqs": (
            ("What encryption does Protect PDF use?", "The security workflow targets AES-256 PDF encryption through the native PDF security engine when the required capability is available. Passwords are not stored after processing."),
            ("What is the difference between a user and owner password?", "The user password controls opening the document. The owner password controls permission changes and administrative operations supported by the PDF security handler."),
            ("Can I prevent copying or printing?", "This tool does not offer permission controls. It encrypts the PDF with the password you enter; use a PDF application with permission settings if you need viewer-level print or copy restrictions."),
        ),
        "related": ("unlock", "sign", "redact", "metadata"),
    },
    "unlock": {
        "title": "Unlock PDF Online — Remove Password Protection | Paperplane",
        "description": "Unlock a password-protected PDF when you have the valid password and export an unencrypted copy for authorized use.",
        "heading": "Unlock a PDF with the correct password",
        "intro": "Remove encryption or restrictive permissions from a document you are authorized to access, without attempting to bypass an unknown password.",
        "how_to": ("Choose the protected PDF", "Enter the valid user or owner password", "Download the authorized unencrypted copy"),
        "faqs": (
            ("Can Unlock PDF crack a forgotten password?", "No. The workflow authenticates against a supplied password and does not bypass unknown encryption or permissions."),
            ("What happens to the original protected file?", "The original upload is not modified. A separate unencrypted output is generated after successful authentication."),
            ("Can I protect the unlocked PDF again?", "Yes. After unlocking, use Protect PDF to apply a new password and permission policy for the next recipient."),
        ),
        "related": ("protect", "sign", "metadata", "redact"),
    },
    "sign": {
        "title": "Add a Visual Signature Stamp to a PDF | Paperplane",
        "description": "Add a typed visual signature mark to a PDF page. This stamp does not verify identity or create a certified or cryptographic signature.",
        "heading": "Add a visual signature stamp",
        "intro": "This tool places a typed visual mark on the page. It does not verify the signer’s identity or create a certified or cryptographic signature. For other signing and verification options, open Paperplane Studio → Digital Signatures.",
        "how_to": ("Upload the PDF and enter the printed name to show", "Run Signature Stamp to add the visual mark", "Download and review the marked PDF; the stamp is not identity verification"),
        "faqs": (
            ("Does this stamp verify who signed the document?", "No. It adds a visual mark only; it does not verify identity, create a cryptographic signature, or provide a certified e-signature workflow."),
            ("Does Paperplane provide a certificate authority?", "No. A visual stamp is not certificate-backed signing. Any cryptographic signature must be independently validated against a certificate chain trusted by its recipient."),
            ("Can I verify a signed PDF after downloading it?", "Yes. Use the verification workflow to inspect signature status, byte ranges, and integrity information supported by the document."),
        ),
        "related": ("protect", "unlock", "forms", "metadata"),
    },
    "compare": {
        "title": "Compare PDF Files Online — Find Document Differences | Paperplane",
        "description": "Compare two PDF versions and download a plain-text report of text and page-structure differences for review and change control.",
        "heading": "Compare two PDF versions side by side",
        "intro": "Find changes between drafts, signed versions, and revised reports without manually switching between separate viewer windows.",
        "how_to": ("Upload the original and revised PDFs", "Run the page and text comparison", "Download the plain-text comparison report"),
        "faqs": (
            ("Can Compare PDF detect layout changes?", "The comparison can identify page-level and text-level differences. Visual shifts, font substitutions, or complex graphics may require human review of the rendered pages."),
            ("Do both PDFs need the same page count?", "No. Added, removed, or reordered pages are useful comparison results and are reported as structural differences."),
            ("Can I compare scanned documents?", "Scans need OCR for meaningful text comparison. Without a text layer, the workflow can still compare rendered page appearances where supported."),
        ),
        "related": ("annotate", "pdf_to_text", "merge", "redact"),
    },
    "forms": {
        "title": "Fill PDF Forms Online — Populate & Flatten PDF Forms | Paperplane",
        "description": "Fill interactive PDF form fields, import or export JSON values, add fields, and flatten completed forms in one workspace.",
        "heading": "Fill and prepare interactive PDF forms",
        "intro": "Populate AcroForm fields, review required values, and create a stable flattened copy for submission or archiving.",
        "how_to": ("Open the interactive PDF form", "Fill fields or import JSON data", "Save, flatten, and download the completed form"),
        "faqs": (
            ("Can I import form values from JSON?", "Yes. The form workspace accepts field-name/value mappings so repeated or automated form filling does not require manual entry for every field."),
            ("What does flattening a PDF form do?", "Flattening bakes field appearances into page content and removes normal interactive editing behavior, which is useful for final submissions and archives."),
            ("Can I add new fields to a PDF?", "Supported field types can be placed with coordinates and labels. Verify the result in the target PDF reader because viewer support for advanced field features varies."),
        ),
        "related": ("edit", "sign", "pdf_to_text", "protect"),
    },
    "metadata": {
        "title": "Edit PDF Metadata Online — Change Author, Title & Subject | Paperplane",
        "description": "View and update supported PDF metadata such as title, author, and subject before publishing or archiving a document.",
        "heading": "Inspect and edit PDF metadata",
        "intro": "Clean up document identity fields and remove accidental author or application details before you share a PDF externally.",
        "how_to": ("Upload the PDF", "Review or update its title, author, and subject", "Save the updated metadata and download"),
        "faqs": (
            ("What PDF metadata can I change?", "The current editor updates the title, author, and subject fields. Other document properties can be inspected in some readers but are not editable here."),
            ("Does metadata editing change visible page content?", "No. Metadata is document-level information. It does not rewrite the visible page content unless you choose another editing or sanitization operation."),
            ("How do I remove metadata completely?", "Use the sanitize workflow to strip private metadata and related embedded content according to the selected cleanup policy."),
        ),
        "related": ("pdf_to_pdfa", "repair", "protect", "redact"),
    },
    "ai_chat": {
        "title": "AI PDF Chat — Ask Questions with Page Citations | Paperplane",
        "description": "Ask questions about a PDF and receive document-grounded answers with page citations when the configured AI provider is available.",
        "heading": "Ask questions about a PDF with citations",
        "intro": "Search a document conversationally when scanning headings and pages manually is slower than asking a focused question.",
        "how_to": ("Upload a supported PDF", "Ask a question about its contents", "Review the answer and cited pages"),
        "faqs": (
            ("Does AI PDF Chat work without an external AI provider?", "The application can expose a local fallback for supported retrieval workflows, but model-generated answers require the configured provider and policy. The UI reports unavailable capabilities honestly."),
            ("Are answers guaranteed to be correct?", "No. Treat generated answers as an assistive summary and inspect the cited source pages before making a legal, financial, or operational decision."),
            ("Can I use AI PDF Chat for confidential files?", "AI Chat sends document text to the AI service configured for this workspace. Review the provider and retention policy before uploading confidential files."),
        ),
        "related": ("pdf_to_text", "summarize", "ai_extract", "translate"),
    },
    "ai_extract": {
        "title": "Smart Metadata (Extract PDF Data) — AI Invoice & Resume Extraction | Paperplane",
        "description": "Extract structured invoice, receipt, or resume fields from PDFs into typed JSON and CSV when the configured AI engine is available.",
        "heading": "Smart Metadata — Extract structured data from a PDF",
        "intro": "Turn semi-structured documents into fields that can be reviewed, copied, or passed into a downstream business workflow.",
        "how_to": ("Upload an invoice, resume, or supported PDF", "Choose the extraction schema", "Review and export JSON or CSV"),
        "faqs": (
            ("What document types can Smart Metadata extract?", "The built-in schemas focus on common invoice and resume fields. Custom document layouts may require human review or a different extraction strategy."),
            ("Is the extracted JSON guaranteed to be complete?", "No. Extraction is probabilistic and depends on text quality, layout, and provider behavior. Always validate required fields before importing the result into a system of record."),
            ("Can I export extracted fields as CSV?", "Yes. Structured results can be normalized into a CSV representation suitable for spreadsheets and simple batch review."),
        ),
        "related": ("pdf_to_text", "ai_chat", "summarize", "pdf_to_excel"),
    },
    "summarize": {
        "title": "Summarize PDF Online — Generate an Executive Brief | Paperplane",
        "description": "Summarize a PDF into key points and an executive brief with page-grounded retrieval when the configured AI service is enabled.",
        "heading": "Summarize a PDF into its key points",
        "intro": "Get a fast orientation to a long report while keeping the original document available for checking important details.",
        "how_to": ("Upload the source PDF", "Generate the executive summary", "Review the brief with source references"),
        "faqs": (
            ("Can a summary replace reading the original PDF?", "No. A summary is a navigation aid, not a substitute for reviewing source language, exceptions, tables, and obligations that affect a decision."),
            ("Does summarization include page references?", "When retrieval and citation support are available, the generated brief can include source page references for targeted verification."),
            ("Can I summarize a scanned PDF?", "Scanned pages should be OCR-processed first so the summarizer has text to retrieve. Recognition quality directly affects the summary."),
        ),
        "related": ("ai_chat", "ai_extract", "ocr", "pdf_to_text"),
    },
    "translate": {
        "title": "Translate PDF Online — Convert Document Language | Paperplane",
        "description": "Translate PDF text into another language with layout-aware assistance when the configured translation engine is available.",
        "heading": "Translate PDF content for multilingual review",
        "intro": "Create a translated working copy while keeping the original document available for legal and editorial comparison.",
        "how_to": ("Upload a text-based or OCR PDF", "Choose the target language in the visible selector", "Review and download the translated copy"),
        "faqs": (
            ("Does translation preserve the exact PDF layout?", "Layout preservation depends on text length, fonts, columns, and the translation engine. Longer translated phrases may reflow or require manual review."),
            ("Is the translated PDF legally certified?", "No. Machine translation is not a certified legal translation. Use a qualified translator for contracts, filings, or regulated communications."),
            ("Can I translate a scanned PDF?", "Run OCR first so the translation engine can access text. Image-only pages cannot be reliably translated without recognition."),
        ),
        "related": ("ocr", "pdf_to_text", "ai_chat", "summarize"),
    },
    "photo_resizer": {
        "title": "Exam Photo & Signature Resizer for SSC & UPSC (20KB - 50KB) | Paperplane",
        "description": "Resize and compress photos and signatures for SSC CGL, CHSL, MTS, GD Constable forms to exact 20-50KB and 10-20KB limits.",
        "heading": "Exam Photo & Signature Resizer for SSC & UPSC",
        "intro": "Quickly resize photos and signature images to the exact dimensions (3.5x4.5cm, 4x2cm) and file size requirements (20KB-50KB) of Indian recruitment portals.",
        "how_to": ("Upload candidate photo or signature image", "Choose the exam preset (SSC, UPSC, IBPS)", "Download the verified resized image or PDF"),
        "faqs": (
            ("What is the exact SSC photo size?", "SSC requires a passport photo between 20 KB and 50 KB, with dimensions of approximately 3.5 cm width by 4.5 cm height (350x450 px)."),
            ("What is the SSC signature size requirement?", "SSC signatures must be between 10 KB and 20 KB with dimensions of 4.0 cm width by 2.0 cm height."),
            ("Can I export as JPG or PDF?", "Yes. You can download the output directly as an optimized JPG image or a single-page PDF document."),
        ),
        "related": ("jpg_to_pdf", "compress", "crop", "scan_pdf"),
    },
    "mask_aadhaar": {
        "title": "Mask Aadhaar Card Online Free — UIDAI Compliant First 8 Digits Redaction | Paperplane",
        "description": "Create a PDF or image copy with the first 8 digits of an Aadhaar number masked. Review the exported file before sharing.",
        "heading": "Mask Aadhaar Card PDF & Image Online",
        "intro": "Create a shareable copy with the first 8 digits masked, then review the exported file carefully before sharing it.",
        "how_to": ("Upload Aadhaar PDF or scan image", "Click Mask Aadhaar Now", "Download your UIDAI-compliant masked PDF"),
        "faqs": (
            ("How should I check a masked Aadhaar copy?", "Open the exported file and verify the first eight digits are fully obscured on every page before sharing. Server-powered job files are removed after the configured retention period (24 hours by default)."),
            ("Does it work on password-protected e-Aadhaar PDFs?", "Use our Unlock PDF tool first to remove the master password, then mask the first 8 digits."),
            ("Are the first 8 digits permanently unrecoverable?", "Yes. True redaction removes the covered text and image content from the output PDF."),
        ),
        "related": ("redact", "protect", "unlock", "compress"),
    },
    "grayscale": {
        "title": "Convert PDF to Grayscale for Printing | Paperplane",
        "description": "Convert colored PDF pages to grayscale for monochrome printing. Output size can vary, and image-based pages may not retain selectable text.",
        "heading": "Convert PDF to Grayscale",
        "intro": "Convert colored PDF pages to grayscale for black-and-white printing. Already-grayscale files are preserved; color pages are rendered as images, so file size can increase and their text may no longer be selectable.",
        "how_to": ("Upload your color PDF", "Click Convert to Grayscale", "Download your grayscale PDF"),
        "faqs": (
            ("Does grayscale conversion reduce file size?", "Not always. Already-grayscale PDFs are preserved, while converting color pages to images can increase file size. Use Compress PDF when reducing size is your goal."),
            ("Will text remain selectable?", "Text remains selectable when the source is already grayscale. Color pages are rendered to grayscale images and may need OCR before their text can be searched or copied."),
            ("Is the conversion reversible?", "No. Once colored pages are converted to grayscale, their original color data is not recoverable from the output file."),
            ("Does it work on scanned PDFs?", "Yes. Scanned image PDFs are fully supported and every embedded image is converted."),
        ),
        "related": ("compress", "remove", "rotate", "merge"),
    },
    "flatten": {
        "title": "Flatten PDF Forms Online Free | Paperplane",
        "description": "Flatten interactive PDF form fields into the page content online for free. Create a non-editable final submission copy.",
        "heading": "Flatten PDF Form Fields",
        "intro": "Permanently bake all AcroForm field appearances into the page — essential for final submission, archiving, and preventing further editing.",
        "how_to": ("Upload your fillable PDF form", "Click Flatten Form Fields", "Download the permanently flattened PDF"),
        "faqs": (
            ("What does flattening a PDF do?", "Flattening converts interactive field widgets into static page content. The PDF looks the same but fields can no longer be typed in."),
            ("Can I unflatten a flattened PDF?", "No. Flattening is permanent and irreversible. Keep the original fillable PDF before flattening."),
            ("Does flattening reduce file size?", "Usually yes, as interactive form metadata and widget streams are removed."),
        ),
        "related": ("forms", "protect", "compress", "sign"),
    },
    "photo_compress": {
        "title": "Compress Photo & Image Online Free (Target KB) | Paperplane",
        "description": "Compress JPG, PNG, and WebP images to exact target KB size online for free.",
        "heading": "Compress Photos & Images Online",
        "intro": "Reduce image file size to exact target KB or quality percentage quickly and privately.",
        "how_to": ("Upload your image file", "Choose target file size (KB) or quality", "Download your optimized image"),
        "faqs": (
            ("Can I compress to exact KB limits?", "Yes, Paperplane uses intelligent binary search optimization to reach your desired file size."),
            ("Does photo compression affect image clarity?", "Our algorithm balances visual fidelity and file compression to preserve details."),
            ("Which image formats are supported?", "JPG, JPEG, PNG, and WebP are supported."),
        ),
        "related": ("photo_resizer", "photo_resize", "jpg_to_pdf", "compress"),
    },
    "photo_resize": {
        "title": "Resize Photo Dimensions Online Free | Paperplane",
        "description": "Resize image dimensions (width, height, passport photo) online for free.",
        "heading": "Resize Photo & Image Dimensions",
        "intro": "Easily resize image dimensions, passport presets (3.5x4.5cm), or scale percentages.",
        "how_to": ("Upload photo or image", "Set custom dimensions or pick a preset", "Download your resized image"),
        "faqs": (
            ("Can I resize for passport photos?", "Yes, standard 3.5x4.5 cm and 350x450 px presets are built-in."),
            ("Is aspect ratio preserved?", "Yes, specifying width or height automatically calculates the proportional aspect ratio."),
            ("Is processing private?", "Yes, image resizing runs directly in your browser or through secure isolated processing."),
        ),
        "related": ("photo_resizer", "photo_compress", "crop", "scan_pdf"),
    },
    "photo_merge": {
        "title": "Merge Photos into One Online Free | Paperplane",
        "description": "Combine multiple photos side-by-side or stacked vertically online for free.",
        "heading": "Merge Multiple Photos into One Image",
        "intro": "Combine multiple photos into a single horizontal, vertical, or grid collage image.",
        "how_to": ("Select 2 or more photos", "Choose layout (vertical, horizontal, grid)", "Download your merged image"),
        "faqs": (
            ("How many photos can I combine?", "You can combine 2 to 20 photos into a single image."),
            ("What layout styles are available?", "Vertical stacking, horizontal side-by-side, and 2x2 grid are available."),
            ("Can I export to PDF as well?", "Yes, use our JPG to PDF tool to compile images into a multi-page PDF."),
        ),
        "related": ("photo_resizer", "jpg_to_pdf", "merge", "scan_pdf"),
    },
}

# Category landing pages are useful entry points for search visitors, but are
# deliberately kept separate from the 37-operation sitemap inventory.
WORKSPACE_PAGES = {
    "settings": ("Paperplane Settings", "Manage your account, theme, billing, and browser storage."),
    "pricing": ("Paperplane Pricing", "Compare free browser tools and INR plans for exam, student, and high-volume PDF work."),
    "faq": ("Frequently asked questions", "Learn how browser processing, server limits, and file retention work."),
    "feedback": ("Feedback", "Send an idea, report a bug, or tell Paperplane about your experience."),
    "history": ("Temporary results — no saved history", "Paperplane does not keep a job or download history list. Open the tool where you created a result to access its temporary download; server links expire automatically."),
    "ai-intelligence": ("AI Document Intelligence", "Work with your PDF using chat, Smart Metadata, and Executive Brief."),
}

GRIEVANCE_OFFICER_NAME = os.getenv("PAPERPLANE_GRIEVANCE_OFFICER_NAME", "").strip()
GRIEVANCE_OFFICER_EMAIL = os.getenv("PAPERPLANE_GRIEVANCE_OFFICER_EMAIL", "").strip()
GRIEVANCE_OFFICER_PHONE = os.getenv("PAPERPLANE_GRIEVANCE_OFFICER_PHONE", "").strip()
GRIEVANCE_OFFICER_ADDRESS = os.getenv("PAPERPLANE_GRIEVANCE_OFFICER_ADDRESS", "").strip()
LEGAL_PAGE_SLUGS = {"privacy", "terms", "cookies", "data-deletion", "dmca", "accessibility", "grievance"}
INFO_PAGES_WITHOUT_WORKFLOW = LEGAL_PAGE_SLUGS | {"about", "contact", "refund", "security", "status", "developers", "reset-password"}


def _resolved_support_email() -> str:
    env_val = os.getenv("SUPPORT_EMAIL", "").strip()
    if env_val:
        return env_val
    return str(getattr(config, "SUPPORT_EMAIL", "") or SUPPORT_EMAIL or "").strip()


def _resolved_grievance_details() -> dict[str, str]:
    return {
        "name": os.getenv("PAPERPLANE_GRIEVANCE_OFFICER_NAME", GRIEVANCE_OFFICER_NAME).strip(),
        "email": os.getenv("PAPERPLANE_GRIEVANCE_OFFICER_EMAIL", GRIEVANCE_OFFICER_EMAIL).strip(),
        "phone": os.getenv("PAPERPLANE_GRIEVANCE_OFFICER_PHONE", GRIEVANCE_OFFICER_PHONE).strip(),
        "address": os.getenv("PAPERPLANE_GRIEVANCE_OFFICER_ADDRESS", GRIEVANCE_OFFICER_ADDRESS).strip(),
    }


def _support_channel_text() -> str:
    sup = _resolved_support_email()
    return sup if sup else "in-app Support Tickets under Settings → Customer Support"


def _support_channel_html() -> str:
    sup = _resolved_support_email()
    if sup:
        escaped = html_escape(sup, quote=True)
        return f'<a href="mailto:{escaped}">{escaped}</a>'
    return '<a href="/settings">in-app Support Tickets under Settings &rarr; Customer Support</a>'


def _support_mailto_strip_html() -> str:
    sup = _resolved_support_email()
    if not sup:
        return '<span id="support-direct-ticket-note">Support requests are handled via the ticket form below.</span>'
    escaped = html_escape(sup, quote=True)
    return (
        f'<span>Direct Email: <a href="mailto:{escaped}?subject=Paperplane%20PDF%20Support" '
        f'id="support-direct-mailto">{escaped}</a></span>'
    )


def _grievance_details_html() -> str:
    details = _resolved_grievance_details()
    items = []
    if details["name"]:
        items.append(f'<li><strong>Name / Designation:</strong> {html_escape(details["name"])}</li>')
    if details["email"]:
        escaped_email = html_escape(details["email"], quote=True)
        items.append(f'<li><strong>Email:</strong> <a href="mailto:{escaped_email}">{escaped_email}</a></li>')
    if details["phone"]:
        items.append(f'<li><strong>Phone:</strong> {html_escape(details["phone"])}</li>')
    if details["address"]:
        items.append(f'<li><strong>Postal Address:</strong> {html_escape(details["address"])}</li>')
    if not items:
        return (
            "<p>Grievance Officer contact details have not been published in environment configuration yet. "
            "Submit formal DPDP or compliance requests using <strong>Settings &rarr; Customer Support</strong> "
            "for acknowledgment within 24 hours.</p>"
        )
    return "<ul>\n" + "\n".join(f"                    {item}" for item in items) + "\n                  </ul>"


SEO_LANDING_PAGES = {
    "compress-pdf-to-100kb": {
        "title": "Compress PDF to 100KB Online Free — SSC, UPSC & Govt Forms | Paperplane",
        "description": "Compress PDF documents to strictly under 100KB online for free. Ideal for SSC CGL, UPSC, NTA, state PSC, and government job uploads.",
        "heading": "Compress PDF to under 100 KB for Government Applications",
        "category": "Optimize PDF",
        "intro": "Ensure your PDF certificate, marksheet, or application complies with strict 100KB upload limits. Safe, private, and verified.",
        "related": ("compress", "photo_resizer", "merge", "pdf_to_jpg"),
    },
    "compress-pdf-to-200kb": {
        "title": "Compress PDF to 200KB Online Free — UPSC, NTA, NEET Forms | Paperplane",
        "description": "Reduce PDF file size to under 200KB online. Perfect for UPSC, NTA NEET, GATE, and university admission portals.",
        "heading": "Compress PDF to under 200 KB Online",
        "category": "Optimize PDF",
        "intro": "Quickly reduce PDF size to 200KB without quality loss for online applications and email attachments.",
        "related": ("compress", "photo_resizer", "split", "jpg_to_pdf"),
    },
    "convert-pdf": {
        "title": "Convert PDF Online — Free PDF Converter | Paperplane",
        "description": "Convert PDF files to Word, Excel, PowerPoint, JPG, text, Markdown, and PDF/A locally or online with Paperplane.",
        "heading": "Convert PDF files to the format you need",
        "category": "Convert PDF",
        "intro": "Turn PDFs into editable Office files, images, text, or archive-ready PDF/A documents with a clear workflow and privacy-first processing.",
        "related": ("pdf_to_word", "word_to_pdf", "pdf_to_jpg", "pdf_to_excel"),
    },
    "pdf-security": {
        "title": "PDF Security Tools — Protect, Unlock, Sign & Redact PDFs | Paperplane",
        "description": "Protect, unlock, sign, sanitize, and permanently redact PDF files with Paperplane's privacy-first security tools.",
        "heading": "Secure PDF documents without losing control",
        "category": "PDF Security",
        "intro": "Apply password protection, visual or cryptographic signatures, sanitization, and irreversible redaction from one focused PDF security workspace.",
        "related": ("protect", "unlock", "sign", "redact"),
    },
    "download": {
        "title": "Download Paperplane — Available Apps & Web App | Paperplane",
        "description": "Check current Paperplane downloads. Native installers are not available yet; use the full PDF workspace in your browser.",
        "heading": "Paperplane Downloads",
        "category": "Downloads",
        "intro": "There are no desktop or mobile installers to download yet. The Paperplane PDF workspace is available now in your browser.",
        "related": ("merge", "split", "compress", "edit"),
    },
    "apps": {
        "title": "Paperplane PDF Apps — Platform Availability | Paperplane",
        "description": "See Paperplane's desktop and mobile app availability and request release updates for your platform.",
        "heading": "Paperplane Apps for Desktop and Mobile",
        "category": "Platform Availability",
        "intro": "Native apps are in development. Choose a platform below to join its release-update waitlist; no installer is available yet.",
        "related": ("merge", "split", "compress", "edit"),
    },
    "privacy": {
        "title": "Privacy Policy & Data Handling | Paperplane",
        "description": "Read the Paperplane PDF privacy policy and learn which supported tools run in your browser and how temporary server processing works.",
        "heading": "Paperplane Privacy Policy & Data Protection",
        "category": "Compliance",
        "intro": "Some supported PDF operations can run in your browser. Server-powered job files expire after the configured retention period (24 hours by default); browser-saved Studio and AI Docs work remains on this device until cleared.",
        "related": ("protect", "unlock", "redact", "mask_aadhaar"),
    },
    "terms": {
        "title": "Terms of Service & Usage Policy | Paperplane",
        "description": "Paperplane PDF Terms of Service, acceptable use policy, API service terms, and billing conditions.",
        "heading": "Terms of Service",
        "category": "Compliance",
        "intro": "Review the conditions governing use of Paperplane PDF platform, API access, and enterprise billing.",
        "related": ("protect", "sign", "forms", "unlock"),
    },
    "refund": {
        "title": "Refund and Tax Information | Paperplane",
        "description": "Paperplane INR billing, GST, and limited refund eligibility for Exam Pass, Student & Educator, and All-In-One plans.",
        "heading": "Refund, Tax & Billing Information",
        "category": "Billing",
        "intro": "Paid plans and Exam Passes are purchased in INR via Cashfree as one-time payments with applicable taxes shown at checkout and do not auto-renew. Completed orders are non-refundable once unlocked, except for verified duplicate charges, accidental double payments, or verified technical failures where the purchased plan could not be activated. Submit your Cashfree order ID within 7 days via %%SUPPORT_CHANNEL%% for review within 5 business days.",
        "related": ("protect", "sign", "metadata", "redact"),
    },
    "contact": {
        "title": "Contact Paperplane Support | Paperplane",
        "description": "Contact Paperplane support via in-app Support Tickets or configured support email.",
        "heading": "Contact Paperplane Support",
        "category": "Support",
        "intro": "Submit an in-app ticket under Settings -> Customer Support (or write to %%SUPPORT_CHANNEL%%) with a clear description and, for billing inquiries, your order ID. Support responses target 2 business days.",
        "related": ("ai_chat", "summarize", "translate", "ocr"),
    },
    "cookies": {
        "title": "Cookie Policy & Local Storage | Paperplane",
        "description": "Learn how Paperplane uses essential authentication cookies, anti-abuse tokens, and browser storage for Studio workspace recovery.",
        "heading": "Cookie Policy & Browser Storage Disclosure",
        "category": "Compliance",
        "intro": "Paperplane uses strictly necessary HttpOnly session cookies for authentication, anti-abuse tokens, and optional local browser storage for offline Studio recovery.",
        "related": ("protect", "unlock", "redact", "mask_aadhaar"),
    },
    "data-deletion": {
        "title": "Data Deletion & Account Removal | Paperplane",
        "description": "Delete your Paperplane account immediately from Settings or verify how temporary uploaded PDFs and AI job files expire automatically.",
        "heading": "Data Deletion & Account Removal",
        "category": "Compliance",
        "intro": "Delete your account anytime inside Settings -> Delete My Account to remove sessions, API keys, tickets, and temporary files, or reach out via %%SUPPORT_CHANNEL%% for manual verification.",
        "related": ("protect", "unlock", "redact", "mask_aadhaar"),
    },
    "dmca": {
        "title": "DMCA & Copyright Notice | Paperplane",
        "description": "Submit copyright infringement notices or counter-notices for Paperplane PDF services under applicable copyright law.",
        "heading": "DMCA & Copyright Policy",
        "category": "Compliance",
        "intro": "Send copyright takedown notices containing URL/job identifiers, proof of ownership, and signature via %%SUPPORT_CHANNEL%% (Attn: Copyright & DMCA Desk).",
        "related": ("protect", "watermark", "sign", "redact"),
    },
    "accessibility": {
        "title": "Accessibility Statement | Paperplane",
        "description": "Read Paperplane PDF's WCAG 2.1 AA accessibility goals, keyboard navigation support, and how to report assistive technology barriers.",
        "heading": "Accessibility Statement",
        "category": "Compliance",
        "intro": "Paperplane targets WCAG 2.1 AA keyboard navigation, screen-reader landmarks, and high-contrast themes. Report any barrier via %%SUPPORT_CHANNEL%%.",
        "related": ("edit", "forms", "ocr", "pdf_to_text"),
    },
    "grievance": {
        "title": "Grievance Officer & Nodal Contact | Paperplane",
        "description": "DPDP Act and IT Rules Grievance Officer contact details, escalation channel, and resolution timeline for Paperplane PDF.",
        "heading": "Grievance Officer & Nodal Contact",
        "category": "Compliance",
        "intro": "%%GRIEVANCE_INTRO%%",
        "related": ("protect", "redact", "mask_aadhaar", "sign"),
    },
    "status": {
        "title": "Paperplane Service Status | Paperplane",
        "description": "Live Paperplane service health status reported from /api/health.",
        "heading": "Paperplane Service Status",
        "category": "Service status",
        "intro": "Live health telemetry below is read directly from /api/health. No live uptime monitor or third-party incident feed is connected yet; use %%SUPPORT_CHANNEL%% to report a service issue.",
        "related": ("merge", "compress", "repair", "ocr"),
    },
    "reset-password": {
        "title": "Reset Account Password | Paperplane",
        "description": "Reset your Paperplane PDF account password securely with your verification token.",
        "heading": "Reset Account Password",
        "category": "Account Security",
        "intro": "Enter your new password to regain access to your Paperplane account and cloud document storage.",
        "related": ("protect", "unlock", "sign", "merge"),
    },
    "about": {
        "title": "About Paperplane PDF — Privacy-First Document Tools",
        "description": "Learn how Paperplane combines browser-local PDF tools with temporary isolated processing, OCR, conversion, and AI document intelligence.",
        "heading": "About Paperplane PDF",
        "category": "Company & Architecture",
        "intro": "Paperplane is a focused PDF workspace where supported document tools can run directly inside your browser and server-powered conversions clean up temporary files automatically.",
        "related": ("merge", "compress", "ocr", "ai_chat"),
    },
    "security": {
        "title": "Security & File Handling | Paperplane PDF",
        "description": "Review Paperplane's browser-local processing model, AES-256 PDF protection, permanent redaction, Aadhaar masking, and automatic temporary file cleanup.",
        "heading": "Document security and processing controls",
        "category": "Security",
        "intro": "Choose browser-local execution for supported edits and forms, encrypt files with AES-256 PDF protection, or permanently flatten, sanitize, and redact sensitive regions.",
        "related": ("protect", "redact", "mask_aadhaar", "unlock"),
    },
    "developers": {
        "title": "Developer REST API & Code Workbench | Paperplane",
        "description": f"Integrate {len(OPERATIONS)} PDF, Office, and image tools into your application with the Paperplane REST API.",
        "heading": "Developer REST API reference",
        "category": "Developers",
        "intro": "Integrate high-speed conversion, organization, and AI operations into your backend apps, CI/CD pipelines, or microservices with dedicated API keys.",
        "related": ("merge", "split", "compress", "ocr"),
    },
}


def public_site_url(request: Request) -> str:
    """Return the public canonical origin without leaking an internal proxy URL."""
    return PAPERPLANE_PUBLIC_URL or str(request.base_url).rstrip("/")


def seo_page_context(operation: str | None, landing_slug: str | None = None) -> dict:
    if landing_slug in {"tool-desk", "studio"}:
        landing = {
            "tool-desk": {
                "title": "Paperplane PDF Tool Desk — Browse All PDF Tools",
                "description": "Browse and search Paperplane PDF tools by task, with clear routes for organizing, converting, editing, and protecting documents.",
                "heading": "Find the right PDF tool for your task",
                "category": "PDF tools",
                "intro": "Search the tool directory, choose a category, and open a focused workflow for your document.",
                "related": ("merge", "split", "compress", "edit"),
            },
            "studio": {
                "title": "Paperplane Advanced PDF Studio — Edit and Organize PDFs",
                "description": "Open Paperplane PDF Studio to view, annotate, organize, and export PDF documents in a responsive workspace.",
                "heading": "Work with PDF pages in Studio",
                "category": "PDF Studio",
                "intro": "Open a PDF or create a page, then use the page list and document tools to make and export changes.",
                "related": ("merge", "split", "edit", "sign"),
            },
        }[landing_slug]
        return {
            **landing,
            "operation": None,
            "slug": landing_slug,
            "how_to": (
                "Open the tool directory or Studio workspace",
                "Choose a document task and add your PDF",
                "Review and download the finished result",
            ),
            "faqs": (
                ("Can I use Paperplane on a phone?", "Yes. The web workspace adapts to mobile browsers and touch controls."),
                ("Can I use these pages without an account?", "Many document workflows are available without signing in; account features depend on the selected service."),
                ("Are uploaded files kept permanently?", "Processing and retention depend on the selected workflow. Review the privacy information for details."),
            ),
        }

    if landing_slug in WORKSPACE_PAGES:
        title, description = WORKSPACE_PAGES[landing_slug]
        context = seo_page_context(None, None)
        context.update(title=title + " | Paperplane", description=description, heading=title,
                       category="Workspace", intro=description, slug=landing_slug)
        return context

    if landing_slug:
        landing = dict(SEO_LANDING_PAGES[landing_slug])
        details = _resolved_grievance_details()
        populated_parts = [v for k in ("name", "email", "phone", "address") if (v := details[k])]
        grievance_intro = (
            f"Grievance Officer: {', '.join(populated_parts)}. Complaints are acknowledged within 24 hours and resolved within 15 days under IT Rules & DPDP obligations."
            if populated_parts
            else "Grievance Officer contact details are managed via deployment configuration. Submit formal complaints via in-app Support Tickets under Settings -> Customer Support for acknowledgment within 24 hours and review within 15 business days."
        )
        intro_text = landing["intro"].replace("%%SUPPORT_CHANNEL%%", _support_channel_text()).replace("%%GRIEVANCE_INTRO%%", grievance_intro)
        how_to = (
            ("Check your platform's app availability", "Join the waitlist for release updates", "Use Paperplane in your browser while apps are pending")
            if landing_slug in {"download", "apps"}
            else ()
            if landing_slug in INFO_PAGES_WITHOUT_WORKFLOW
            else ("Choose the workflow for your task", "Follow the controls shown in that workspace", "Review the result or information provided")
        )
        return {
            "title": landing["title"],
            "description": landing["description"],
            "heading": landing["heading"],
            "category": landing["category"],
            "intro": intro_text,
            "operation": None,
            "slug": landing_slug,
            "related": landing["related"],
            "how_to": how_to,
            "faqs": (
                ("Is Paperplane free to use?", "Paperplane includes free workflows for everyday PDF tasks. Browser-local processing is available for Merge, Split / extract, Remove pages, Rotate PDF, Page Organizer, Scan to PDF, JPG/PNG to PDF, PDF-to-JPG, Grayscale PDF, Crop PDF, Add Text & Stamps, Sign PDF, Fill PDF Forms, Flatten PDF forms, Edit PDF Metadata, PDF-to-Text, Compare PDF text, PDF-to-Markdown (basic), PDF-to-Word (text-first), Page Numbers, text and image watermarks, and photo tools."),
                ("Are files stored permanently?", "No. Server-mode job files use isolated storage and an automatic lifecycle cleanup policy."),
                ("Can I use these tools on mobile?", "Yes. The web workspace adapts to Android and iOS browsers with touch-friendly controls."),
            ),
        }

    if operation is None:
        return {
            "title": "Paperplane PDF — Free Online PDF Tools & Private Editor",
            "description": "Merge, split, compress, convert, edit, sign, protect, and organize PDF files with Paperplane's privacy-first online tools.",
            "heading": "Every tool you need to work with PDFs in one place",
            "category": "PDF tools",
            "intro": f"A responsive PDF workspace with {len(OPERATIONS)} focused tools, clear upload steps, and temporary processing for server-powered tasks.",
            "operation": None,
            "slug": "",
            "related": ("merge", "compress", "pdf_to_word", "sign"),
            "how_to": ("Choose a PDF tool", "Add the source document", "Download the verified output"),
            "faqs": (
                ("Where are files processed?", "Merge, Split / extract, Remove pages, Rotate PDF, Page Organizer, Scan to PDF, JPG/PNG to PDF, PDF-to-JPG, Grayscale PDF, Crop PDF, Add Text & Stamps, Sign PDF, Fill PDF Forms, Flatten PDF forms, Edit PDF Metadata, PDF-to-Text, Compare PDF text, PDF-to-Markdown (basic), PDF-to-Word (text-first), Page Numbers, text and image watermarks, basic Annotate PDF text markup for exact single-block phrases (not sticky notes or rectangles), and photo tools can run in your browser when browser processing is selected. Grayscale renders colored pages at 150 DPI and may remove searchable text; already-grayscale files stay unchanged. Browser-local Scan to PDF skips automatic contrast/sharpness enhancement; choose temporary server processing for enhancement. Non-PNG/JPEG image watermarks and other tasks use temporary server processing after your choice; expired job files are removed on the configured cleanup schedule (24-hour retention by default)."),
                ("What PDF operations are available?", "The catalog covers organizing, compression, conversion, editing, security, and document intelligence workflows."),
                ("Does Paperplane work on phones?", "Yes. The public web workspace is responsive and uses touch-sized controls on mobile browsers."),
                ("Where can I check plan prices and usage limits?", "Pricing lists current plan prices. File-size and usage limits depend on your account and the tool; check the limit shown in the workspace before starting a job."),
                ("Where can I find refund information?", "Review our published Refund and Tax Information page alongside your plan terms before paying."),
                ("How do I report a problem or contact the team?", f"Use our Feedback form or reach out via {_support_channel_text()} to report an issue."),
            ),
        }

    info = OPERATIONS[operation]
    seo = SEO_CATALOG[operation]
    return {
        "title": seo["title"],
        "description": seo["description"],
        "heading": seo["heading"],
        "category": info["category"],
        "intro": seo["intro"],
        "operation": operation,
        "slug": OPERATION_SLUGS[operation or "merge"],
        "related": seo["related"],
        "how_to": seo["how_to"],
        "faqs": seo["faqs"],
    }


def render_seo_content(context: dict) -> str:
    """Build crawlable content shown below the interactive workspace."""
    related_links = []
    for related_operation in context["related"]:
        related_info = OPERATIONS[related_operation]
        related_slug = OPERATION_SLUGS[related_operation]
        related_links.append(
            f'<a class="seo-related-link" href="/{related_slug}">{html_escape(related_info["label"])}</a>'
        )

    faq_questions = tuple(context["faqs"]) + (
        ("Does Paperplane keep a job history?", "No. This version does not provide a recent-files or job-history page. Download the result when processing finishes; temporary server job files are removed by the retention cleanup."),
    )

    faq_html = "".join(
        f'<details class="seo-faq-item"><summary>{html_escape(question)}</summary><p>{html_escape(answer)}</p></details>'
        for question, answer in faq_questions
    )
    related_html = " ".join(related_links)

    details_by_operation = {
        "ocr": (
            "Select a scanned PDF in the upload area; supported size limits are shown beside it.",
            "After selecting the file, choose a language from the available control before recognition; no quality setting is shown.",
            "Download the searchable copy and check several pages for recognition quality.",
        ),
        "translate": (
            "Select a text PDF or an OCR-processed scan in the upload area above.",
            "The target-language selector is available before upload; choose a language before starting the translation.",
            "Review the translated pages and text layer before sharing the output.",
        ),
        "html_to_pdf": (
            "Enter a public web address in the URL field above; private network destinations are blocked.",
            "Check the URL you entered, then run the conversion. This form does not offer separate page-size controls.",
            "Open the generated PDF and review its page breaks, fonts, and images.",
        ),
        "pdf_to_word": (
            "Select a text-based PDF. Scanned documents need OCR before conversion.",
            "The converter uses its built-in layout reconstruction; this page has no OCR settings selector.",
            "Open the DOCX output and check paragraphs, tables, and page layout.",
        ),
        "pdf_to_excel": (
            "Select a PDF that contains tables or aligned text.",
            "The conversion extracts available tabular content; it does not show table-region previews before running.",
            "Open the XLSX output and check row and column alignment in a spreadsheet app.",
        ),
        "pdf_to_powerpoint": (
            "Select the PDF whose pages you want to reuse as slides.",
            "The converter creates slides from the source pages using its built-in reconstruction behavior.",
            "Open the PPTX output and review text, images, and slide order.",
        ),
        "pdf_to_jpg": (
            "Select the PDF whose pages should become images.",
            "Optionally enter page numbers or ranges, such as 1, 3-5; leave the field blank to export every page, then choose a resolution.",
            "Download the ZIP and review the selected page images at the chosen resolution.",
        ),
        "word_to_pdf": (
            "Select a DOC or DOCX file in the upload area above.",
            "The installed document renderer converts the file; this page has no OCR or page-layout controls.",
            "Open the PDF output and check headings, tables, images, and page breaks.",
        ),
        "powerpoint_to_pdf": (
            "Select a PPT or PPTX presentation in the upload area above.",
            "The installed presentation renderer converts the slides; this page has no orientation or output-options controls.",
            "Open the PDF and check slide order, text, and images.",
        ),
        "excel_to_pdf": (
            "Select an Excel workbook in the upload area above.",
            "The converter uses its built-in sheet and page-layout behavior; no sheet selector is shown.",
            "Open the PDF and check the rendered pages and page breaks.",
        ),
        "scan_pdf": (
            "Select photos or scans in the sequence you want them in the PDF.",
            "Choose A4, US Letter, or the photo's original printed size at 200 DPI. Images are fitted without stretching.",
            "Download the PDF and check page size, order, and readability.",
        ),
        "watermark": (
            "Select a PDF in the upload area above.",
            "Enter watermark text or select an image, then set opacity. Placement uses the tool's built-in layout.",
            "Download the watermarked PDF and check that the mark is legible without obscuring content.",
        ),
        "protect": (
            "Select the PDF you are authorized to protect.",
            "Enter the password requested by the form; this tool does not expose separate owner-password or permission controls.",
            "Download the encrypted copy and verify it opens with the password you entered.",
        ),
        "metadata": (
            "Select the PDF whose document properties you want to update.",
            "Review or edit only the title, author, and subject fields shown above.",
            "Download the updated PDF and check its properties in a PDF reader.",
        ),
        "annotate": (
            "Select a PDF to annotate in the workspace above.",
            "After selecting the PDF, choose an annotation type and enter only the options displayed for that type.",
            "Export the PDF, then reopen it to confirm the annotations appear as expected.",
        ),
    }
    operation = context.get("operation")
    if operation in details_by_operation:
        step_details = details_by_operation[operation]
    elif context.get("slug") in {"download", "apps"}:
        step_details = (
            "Check the platform cards to see which native builds are currently available.",
            "Use the waitlist form to request release updates for your device.",
            "The browser-based Paperplane tools remain available while native builds are not released.",
        )
    elif operation:
        step_details = (
            "The upload area above lists the supported file types and limits for this tool.",
            "Use only the controls shown in the workspace; file-dependent options appear after selection when needed.",
            "Review the result details, then download and open the output to check it.",
        )
    elif not context.get("slug"):
        step_details = (
            "Browse the tool directory and open the workflow that matches your task.",
            "Add the source file in that workflow; supported formats and available controls are shown there.",
            "Review the generated file before saving or sharing it.",
        )
    else:
        step_details = (
            "Open the relevant Paperplane workspace from the navigation above.",
            "Follow the controls shown on that page for the selected task.",
            "Review any result or account information before leaving the page.",
        )

    howto_html = ""
    if context.get("how_to"):
        howto_html = f"""
        <div class="seo-howto-grid">
          {''.join(f'<article class="seo-howto-step"><span>{index:02d}</span><h3>{html_escape(step)}</h3><p>{html_escape(step_details[index - 1] if index - 1 < len(step_details) else "Follow the on-screen steps to complete this action.")}</p></article>' for index, step in enumerate(context['how_to'], 1))}
        </div>"""

    return f"""
    <section class="seo-content" aria-labelledby="seo-page-heading">
      <div class="seo-content-inner">
        <div class="seo-eyebrow">{html_escape(context['category'])} · privacy-first workflow</div>
        <h2 id="seo-page-heading">{html_escape(context['heading'])}</h2>
        <p class="seo-lede">{html_escape(context['intro'])}</p>
{howto_html}
        <p class="seo-limits-link"><a href="/pricing#pricing-limits-table">View per-tool file-size, batch, page, and daily-use limits on Pricing</a></p>
        <div class="seo-faq"><h3>Frequently asked questions</h3>{faq_html}</div>
        <nav class="seo-related" aria-label="Related PDF tools"><strong>Related tools</strong>{related_html}</nav>
      </div>
    </section>
    """


def render_web_page(request: Request, operation: str | None = None, landing_slug: str | None = None) -> str:
    context = seo_page_context(operation, landing_slug)
    site_url = public_site_url(request)
    canonical_path = f"/{context['slug']}" if context["slug"] else "/"
    canonical_url = f"{site_url}{canonical_path}"
    description = html_escape(context["description"], quote=True)
    title = html_escape(context["title"], quote=True)
    json_graph = [
        {
            "@type": "SoftwareApplication",
            "name": f"Paperplane PDF — {context['heading']}",
            "applicationCategory": "BusinessApplication",
            "applicationSubCategory": context["category"],
            "operatingSystem": "Web",
            "url": canonical_url,
            "description": context["description"],
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "INR"},
        },
        {
            "@type": "FAQPage",
            "mainEntity": [
                {
                    "@type": "Question",
                    "name": question,
                    "acceptedAnswer": {"@type": "Answer", "text": answer},
                }
                for question, answer in context["faqs"]
            ],
        },
    ]
    if context.get("how_to"):
        json_graph.insert(
            1,
            {
                "@type": "HowTo",
                "name": f"How to use {context['heading']}",
                "step": [
                    {"@type": "HowToStep", "position": index, "name": step, "text": step}
                    for index, step in enumerate(context["how_to"], 1)
                ],
            },
        )
    json_ld = json.dumps(
        {
            "@context": "https://schema.org",
            "@graph": json_graph,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    session_token = request.cookies.get("paperplane_token")
    page_user_id = persistence.authenticate(session_token) if session_token else None
    page_tier = persistence.get_user_tier(page_user_id) if page_user_id else None
    plan_limits = plan_limits_payload(page_tier, authenticated=bool(page_user_id))
    bootstrap = json.dumps({
        "operations": OPERATIONS,
        "planLimits": plan_limits,
        "pricing": public_pricing_catalog(),
        "billingGatewayActive": _cashfree_checkout_issue() is None,
    }, ensure_ascii=True).replace("<", r"\u003c")
    html = html.replace("<!-- WORKSPACE_BOOTSTRAP_SLOT -->",
                        '<script id="paperplane-bootstrap" type="application/json">' + bootstrap + "</script>")
    for token, value in {
        "%%FREE_DAILY%%": plan_limits["free_operations_per_day"],
        "%%AI_PAGES%%": plan_limits["ai_document_page_limit"],
        "%%AI_CHAT_CHARS%%": plan_limits["ai_chat_question_max_chars"],
        "%%COPYRIGHT_YEAR%%": date.today().year,
        "%%APP_VERSION%%": app.version,
        "%%TOOL_COUNT%%": len(OPERATIONS),
        "%%EXAM_PRICE%%": EXAM_PASS_PRICE_INR,
        "%%STUDENT_PRICE%%": STUDENT_PRO_PRICE_INR,
        "%%CAFE_PRICE%%": CYBER_CAFE_PRICE_INR,
        "%%GUEST_MB%%": plan_limits["guest_max_file_size_mb"],
        "%%FREE_MB%%": plan_limits["free_max_file_size_mb"],
        "%%PREMIUM_MB%%": plan_limits["exam_pass_max_file_size_mb"],
        "%%PRO_MB%%": plan_limits["pro_max_file_size_mb"],
        "%%BATCH_FILES%%": plan_limits["max_batch_files"],
        "%%SUPPORT_CHANNEL_HTML%%": _support_channel_html(),
        "%%SUPPORT_MAILTO_STRIP%%": _support_mailto_strip_html(),
        "%%GRIEVANCE_DETAILS_HTML%%": _grievance_details_html(),
        "%%CANONICAL_ORIGIN%%": html_escape(site_url.rstrip("/"), quote=True),
    }.items():
        html = html.replace(token, str(value))
    if DISABLE_DOCS:
        html = re.sub(
            r'<a\b(?=[^>]*href="/docs")[^>]*>.*?</a>',
            '',
            html,
            count=1,
            flags=re.DOTALL,
        )
        html = re.sub(r'<a\b(?=[^>]*href="/redoc")[^>]*>.*?</a>', '', html, flags=re.DOTALL)
    meta = f"""
  <meta name="description" content="{description}" />
  <meta name="robots" content="index,follow,max-image-preview:large" />
  <link rel="canonical" href="{html_escape(canonical_url, quote=True)}" />
  <meta property="og:type" content="website" />
  <meta property="og:title" content="{title}" />
  <meta property="og:description" content="{description}" />
  <meta property="og:url" content="{html_escape(canonical_url, quote=True)}" />
  <meta property="og:site_name" content="Paperplane PDF" />
  <meta property="og:image" content="{html_escape(site_url.rstrip('/') + '/assets/app-512.png', quote=True)}" />
  <meta name="twitter:card" content="summary" />
  <meta name="twitter:title" content="{title}" />
  <meta name="twitter:description" content="{description}" />
  <meta name="twitter:image" content="{html_escape(site_url.rstrip('/') + '/assets/app-512.png', quote=True)}" />
  <script type="application/ld+json">{json_ld}</script>
  """
    html = html.replace("<!-- SEO_META_SLOT -->", meta)
    html = html.replace("<!-- SEO_CONTENT_SLOT -->", render_seo_content(context) if landing_slug not in WORKSPACE_PAGES else "")
    if landing_slug == "status" and '<div id="service-status-live-card"' not in html:
        html = html.replace(
            '<div class="seo-faq">',
            '<div id="service-status-live-card" class="dashboard-redirect-notice" role="status" aria-live="polite" style="margin: 18px 0;"><div class="dashboard-redirect-copy"><strong>Live Service Health Telemetry</strong><span id="service-status-live-detail">Checking /api/health…</span></div></div><div class="seo-faq">',
            1,
        )
    ttl_hours = max(1, int(getattr(config, "JOB_TTL_SECONDS", JOB_TTL_SECONDS) or JOB_TTL_SECONDS) // 3600)
    if ttl_hours != 24:
        html = html.replace(
            "configured retention period (24 hours by default)",
            f"configured retention period ({ttl_hours} hour{'s' if ttl_hours != 1 else ''})",
        )
        html = html.replace(
            "24-hour retention by default",
            f"{ttl_hours}-hour retention",
        )
        html = html.replace(
            "(24 hours by default)",
            f"({ttl_hours} hour{'s' if ttl_hours != 1 else ''})",
        )
    if landing_slug in SEO_LANDING_PAGES and landing_slug not in (LEGAL_PAGE_SLUGS | {"developers", "reset-password", "download", "apps"}):
        # These are focused landing pages that share the SPA shell. Keep a
        # route-specific page heading available for the initial browser view.
        html = html.replace("<h1>Tool Desk</h1>", f"<h1>{html_escape(context['heading'])}</h1>", 1)
    if landing_slug in LEGAL_PAGE_SLUGS:
        legal_heading_tag = f"<h1 id=\"legal-page-title\">{html_escape(context['heading'])}</h1>"
        html = html.replace('<h2 id="legal-page-title">Paperplane Legal & Privacy Center</h2>', legal_heading_tag, 1)
        html = html.replace('<h2 id="legal-page-title">Paperplane Legal &amp; Privacy Center</h2>', legal_heading_tag, 1)
        html = html.replace("<h2>Paperplane Legal & Privacy Center</h2>", legal_heading_tag, 1)
        html = html.replace("<h2>Paperplane Legal &amp; Privacy Center</h2>", legal_heading_tag, 1)
    elif landing_slug == "developers":
        html = html.replace("<h2>Developer REST API v1 reference</h2>", f"<h1>{html_escape(context['heading'])}</h1>", 1)
    elif landing_slug == "reset-password":
        reset_heading = html_escape(context["heading"])
        html = html.replace('<h3 id="reset-password-title">Create New Password</h3>', f'<h1 id="reset-password-title">{reset_heading}</h1>', 1)
    elif landing_slug == "apps":
        html = html.replace("<h3>Native PDF Apps, Coming Soon</h3>", f"<h1>{html_escape(context['heading'])}</h1>", 1)
    elif landing_slug == "download":
        html = html.replace('<h1 id="web-download-heading">Paperplane Downloads</h1>', f"<h1>{html_escape(context['heading'])}</h1>", 1)
    if landing_slug in WORKSPACE_PAGES:
        title, description = WORKSPACE_PAGES[landing_slug]
        html = html.replace('<div id="view-home" class="home-container">', '<div id="view-home" class="home-container" hidden>', 1)
        html = html.replace('<b id="crumb-tool">Directory</b>', f'<b id="crumb-tool">{html_escape(title)}</b>', 1)
        if landing_slug == "ai-intelligence":
            html = html.replace('id="view-ai-studio" class="ai-studio-wrapper" hidden',
                                'id="view-ai-studio" class="ai-studio-wrapper"', 1)
        else:
            html = html.replace(f'id="view-{landing_slug}" class="workspace-page" hidden',
                                f'id="view-{landing_slug}" class="workspace-page"', 1)
    page_title = title if landing_slug not in WORKSPACE_PAGES or "| Paperplane" in title else f"{title} | Paperplane"
    html = html.replace("<title>Paperplane PDF - Online PDF Tools &amp; Editor</title>", f"<title>{page_title}</title>")

    # Render the first meaningful viewport for crawlers and no-JavaScript
    # visitors.  The browser still hydrates the same shell after the
    # operation catalog loads, but it no longer flashes the home directory or
    # displays the default Merge PDF copy on a deep tool URL.
    if operation is not None:
        info = OPERATIONS[operation]
        html = html.replace('class="seo-content"', f'class="seo-content" data-operation="{operation}"', 1)
        accept = info["accept"]
        if accept == "url":
            hint = "Public HTTP or HTTPS website URL. No file upload required."
            html = html.replace('<div class="dropzone" id="dropzone">', '<div class="dropzone" id="dropzone" hidden>', 1)
        else:
            file_kind = {"image": "Images", "office": "Office documents", "pdf_or_image": "PDFs and images"}.get(accept, "PDF files")
            batch = {
                "merge": f"Up to {plan_limits['max_batch_files']} files per run",
                "jpg_to_pdf": f"Up to {plan_limits['max_batch_files']} images per run",
                "scan_pdf": f"Up to {plan_limits['max_batch_files']} files per run",
                "compare": "Exactly two PDFs per run",
                "photo_merge": "Merge 2–12 photos per run",
            }.get(operation, "One file per run")
            hint = (f"Guests: up to {plan_limits['guest_max_file_size_mb']} MB per file. Signed-in Free and one-time paid plans have no plan-specific file cap, "
                    f"within the {plan_limits['platform_max_file_size_mb']} MB service maximum. Exam Pass: up to {plan_limits['exam_pass_max_file_size_mb']} MB. {batch}.")
        html = html.replace(
            '<small id="file-hint">PDF tools · file size and batch limits are shown for the selected tool</small>',
            f'<small id="file-hint">{html_escape(hint)}</small>', 1,
        )
        html = html.replace(
            '<div id="view-home" class="home-container">',
            '<div id="view-home" class="home-container" hidden>',
            1,
        )
        html = html.replace(
            '<div id="view-tool-desk" class="tool-desk-container" hidden>',
            '<div id="view-tool-desk" class="tool-desk-container">',
            1,
        )
        html = html.replace(
            '<span class="tool-category-badge" id="tool-hero-cat">Organize PDF</span>',
            f'<span class="tool-category-badge" id="tool-hero-cat">{html_escape(info["category"])}</span>',
            1,
        )
        html = html.replace(
            '<h1 id="tool-title">Merge PDF</h1>',
            f'<h1 id="tool-title">{html_escape(info["label"])}</h1>',
            1,
        )
        html = html.replace(
            '<p id="tool-description">Combine multiple PDFs into one unified document with custom ordering.</p>',
            f'<p id="tool-description">{html_escape(info["description"])}</p>',
            1,
        )
        html = html.replace(
            '<span class="tool-desk-breadcrumb" id="desk-breadcrumb-label">Tool Workflow</span>',
            f'<span class="tool-desk-breadcrumb" id="desk-breadcrumb-label">{html_escape(info["category"])} / {html_escape(info["label"])}</span>',
            1,
        )
        # Synchronize topbar breadcrumb on initial SSR render
        html = html.replace('<span id="crumb-category">All Tools</span>', f'<span id="crumb-category">{html_escape(info["category"])}</span>', 1)
        html = html.replace('<span id="crumb-category">Organize PDF</span>', f'<span id="crumb-category">{html_escape(info["category"])}</span>', 1)
        html = html.replace('<b id="crumb-tool">Directory</b>', f'<b id="crumb-tool">{html_escape(info["label"])}</b>', 1)
        html = html.replace('<b id="crumb-tool">Merge PDF</b>', f'<b id="crumb-tool">{html_escape(info["label"])}</b>', 1)
    elif landing_slug in ("tool-desk", None):
        html = html.replace(
            '<div id="view-home" class="home-container">',
            '<div id="view-home" class="home-container" hidden>',
            1,
        )
        html = html.replace(
            '<div id="view-tool-desk-directory" class="tool-desk-directory" hidden>',
            '<div id="view-tool-desk-directory" class="tool-desk-directory">',
            1,
        )
        html = html.replace('<span id="crumb-category">All Tools</span>', '<span id="crumb-category">Workspace</span>', 1)
        html = html.replace('<span id="crumb-category">Organize PDF</span>', '<span id="crumb-category">Workspace</span>', 1)
        html = html.replace('<b id="crumb-tool">Directory</b>', '<b id="crumb-tool">Tool Desk</b>', 1)
        html = html.replace('<b id="crumb-tool">Merge PDF</b>', '<b id="crumb-tool">Tool Desk</b>', 1)
    elif landing_slug == "studio":
        html = html.replace(
            '<div id="view-home" class="home-container">',
            '<div id="view-home" class="home-container" hidden>',
            1,
        )
        html = html.replace(
            '<div id="view-pdf-studio" class="pdf-studio" hidden>',
            '<div id="view-pdf-studio" class="pdf-studio">',
            1,
        )
        html = html.replace('<span id="crumb-category">All Tools</span>', '<span id="crumb-category">Workspace</span>', 1)
        html = html.replace('<span id="crumb-category">Organize PDF</span>', '<span id="crumb-category">Workspace</span>', 1)
        html = html.replace('<b id="crumb-tool">Directory</b>', '<b id="crumb-tool">Advanced PDF Studio</b>', 1)
        html = html.replace('<b id="crumb-tool">Merge PDF</b>', '<b id="crumb-tool">Advanced PDF Studio</b>', 1)
    elif landing_slug in LEGAL_PAGE_SLUGS:
        html = html.replace(
            '<div id="view-home" class="home-container">',
            '<div id="view-home" class="home-container" hidden>',
            1,
        )
        html = html.replace(
            '<div id="view-legal" class="full-page-view legal-full-view" hidden>',
            '<div id="view-legal" class="full-page-view legal-full-view">',
            1,
        )
        legal_titles = {
            "privacy": "Privacy Policy",
            "terms": "Terms of Service",
            "cookies": "Cookie Policy",
            "data-deletion": "Data Deletion",
            "dmca": "DMCA Policy",
            "accessibility": "Accessibility",
            "grievance": "Grievance Officer",
        }
        legal_title = legal_titles.get(landing_slug, "Legal Center")
        html = html.replace('<span id="crumb-category">All Tools</span>', '<span id="crumb-category">Legal Center</span>', 1)
        html = html.replace('<span id="crumb-category">Organize PDF</span>', '<span id="crumb-category">Legal Center</span>', 1)
        html = html.replace('<b id="crumb-tool">Directory</b>', f'<b id="crumb-tool">{legal_title}</b>', 1)
        html = html.replace('<b id="crumb-tool">Merge PDF</b>', f'<b id="crumb-tool">{legal_title}</b>', 1)
        if landing_slug != "privacy":
            html = html.replace('id="full-privacy-pane"', 'id="full-privacy-pane" hidden', 1)
            html = html.replace(f'id="full-{landing_slug}-pane" hidden', f'id="full-{landing_slug}-pane"', 1)
            html = html.replace(
                'id="full-legal-tab-privacy" class="legal-view-tab-btn active"',
                'id="full-legal-tab-privacy" class="legal-view-tab-btn"',
                1,
            )
            html = html.replace(
                f'id="full-legal-tab-{landing_slug}" class="legal-view-tab-btn"',
                f'id="full-legal-tab-{landing_slug}" class="legal-view-tab-btn active"',
                1,
            )
    elif landing_slug == "developers":
        html = html.replace(
            '<div id="view-home" class="home-container">',
            '<div id="view-home" class="home-container" hidden>',
            1,
        )
        html = html.replace(
            '<div id="view-api-docs" class="full-page-view api-docs-full-view" hidden>',
            '<div id="view-api-docs" class="full-page-view api-docs-full-view">',
            1,
        )
        html = html.replace('<span id="crumb-category">All Tools</span>', '<span id="crumb-category">Developers</span>', 1)
        html = html.replace('<span id="crumb-category">Organize PDF</span>', '<span id="crumb-category">Developers</span>', 1)
        html = html.replace('<b id="crumb-tool">Directory</b>', '<b id="crumb-tool">REST API Workspace</b>', 1)
        html = html.replace('<b id="crumb-tool">Merge PDF</b>', '<b id="crumb-tool">REST API Workspace</b>', 1)
    elif landing_slug == "reset-password":
        html = html.replace(
            'class="modal-backdrop" id="reset-password-modal" hidden',
            'class="modal-backdrop" id="reset-password-modal"',
            1,
        )
        html = html.replace(
            'id="reset-password-modal" class="modal-backdrop" hidden',
            'id="reset-password-modal" class="modal-backdrop"',
            1,
        )
        has_reset_token = bool((request.query_params.get("token") or request.query_params.get("reset_token") or "").strip())
        if not has_reset_token:
            html = html.replace(
                'id="reset-password-subtitle"',
                'id="reset-password-subtitle" hidden',
                1,
            )
            html = html.replace(
                'id="reset-password-missing-token" hidden',
                'id="reset-password-missing-token"',
                1,
            )
            html = html.replace(
                '<form id="reset-password-form">',
                '<form id="reset-password-form" hidden>',
                1,
            )
        html = html.replace('<span id="crumb-category">All Tools</span>', '<span id="crumb-category">Account</span>', 1)
        html = html.replace('<span id="crumb-category">Organize PDF</span>', '<span id="crumb-category">Account</span>', 1)
        html = html.replace('<b id="crumb-tool">Directory</b>', '<b id="crumb-tool">Reset Password</b>', 1)
        html = html.replace('<b id="crumb-tool">Merge PDF</b>', '<b id="crumb-tool">Reset Password</b>', 1)
    else:
        # Home directory view: ensure topbar breadcrumb accurately shows Directory
        html = html.replace('<span id="crumb-category">Organize PDF</span>', '<span id="crumb-category">All Tools</span>', 1)
        html = html.replace('<b id="crumb-tool">Merge PDF</b>', '<b id="crumb-tool">Directory</b>', 1)

    # Keep only the active view's heading as <h1> so crawlers and screen
    # readers never hit a hidden drawer/modal <h1> ahead of the page title.
    active_h1_marker = None
    if operation is not None:
        active_h1_marker = 'id="tool-title"'
    elif landing_slug in LEGAL_PAGE_SLUGS:
        active_h1_marker = 'id="legal-page-title"'
    elif landing_slug == "reset-password":
        active_h1_marker = 'id="reset-password-title"'
    elif landing_slug == "studio":
        active_h1_marker = 'id="studio-page-heading"'
    elif landing_slug == "download":
        active_h1_marker = "<h1>Paperplane Downloads</h1>"
    elif landing_slug == "apps":
        active_h1_marker = "<h1>Paperplane Apps for Desktop and Mobile</h1>"
    elif landing_slug == "ai-intelligence":
        active_h1_marker = "AI Document Intelligence"
    elif landing_slug in {"settings", "pricing", "faq", "feedback", "history"}:
        active_h1_marker = WORKSPACE_PAGES[landing_slug][0]
    elif landing_slug in SEO_LANDING_PAGES:
        active_h1_marker = html_escape(SEO_LANDING_PAGES[landing_slug]["heading"])
    else:
        active_h1_marker = ">Tool Desk<"

    def _demote_inactive_h1(match: re.Match) -> str:
        full_tag = match.group(0)
        if active_h1_marker and active_h1_marker in full_tag:
            return full_tag
        attrs = match.group(1) or ""
        inner = match.group(2)
        if 'class="' in attrs:
            attrs = re.sub(r'class="([^"]*)"', r'class="\1 workspace-fallback-heading"', attrs, count=1)
        else:
            attrs = f'{attrs} class="workspace-fallback-heading"'
        return f"<h2{attrs}>{inner}</h2>"

    seo_slot_marker = "<!-- Crawlable tool education and FAQ content is injected per route. -->"
    if seo_slot_marker in html:
        head_part, tail_part = html.split(seo_slot_marker, 1)
        head_part = re.sub(r"<h1([^>]*)>(.*?)</h1>", _demote_inactive_h1, head_part, flags=re.DOTALL)
        html = head_part + seo_slot_marker + tail_part
    else:
        html = re.sub(r"<h1([^>]*)>(.*?)</h1>", _demote_inactive_h1, html, flags=re.DOTALL)

    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "private, no-store", "Vary": "Cookie"},
    )


# ----------------------------------------------------------------------
# Authentication & Authorization Dependency
# ----------------------------------------------------------------------

def current_user(
    request: Request = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key")
) -> str | None:
    token = None
    if x_api_key:
        token = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif request and request.cookies.get("paperplane_token"):
        token = request.cookies.get("paperplane_token").strip()

    try:
        user_id = authenticate(token) if token else None
    except sqlite3.OperationalError as exc:
        raise HTTPException(503, "Database busy while checking session. Please retry.") from exc

    if REQUIRE_AUTH and not user_id:
        raise HTTPException(
            status_code=401,
            detail="Authentication is required. Please log in or provide a valid Bearer token or X-API-Key."
        )
    return user_id


def _optional_request(request: Request) -> Request:
    return request


def _resolve_optional_user_id(request: Request) -> str | None:
    token = None
    x_api_key = request.headers.get("x-api-key", "")
    auth = request.headers.get("authorization", "")
    if x_api_key:
        token = x_api_key.strip()
    elif auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    elif request.cookies.get("paperplane_token"):
        token = request.cookies.get("paperplane_token").strip()
    if not token:
        return None
    try:
        return authenticate(token)
    except sqlite3.OperationalError:
        raise HTTPException(503, "Database busy while checking session. Please retry.")
    except Exception:
        return None


def _assert_expected_user_identity(request: Request | None, user_id: str | None) -> None:
    if not isinstance(request, Request):
        return
    expected = (request.headers.get("x-paperplane-expected-user") or "").strip()
    if expected and (user_id or "") != expected:
        raise HTTPException(
            status_code=409,
            detail="Your active account session changed in another tab. Refresh this page before continuing.",
        )


def _normalize_otp_input(raw_otp: Any) -> str:
    return re.sub(r"[\s\-\u200b-\u200d\ufeff]", "", str(raw_otp or ""))


def require_developer_key(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key")
) -> str:
    """
    Enforces Developer API key authentication via Authorization: Bearer <key> header.
    Rejects keys passed via query parameters with a 400 error.
    """
    if "api_key" in request.query_params or "key" in request.query_params:
        raise HTTPException(
            status_code=400,
            detail="API keys must be sent via 'Authorization: Bearer YOUR_API_KEY' header, not in query parameters."
        )

    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif x_api_key:
        token = x_api_key.strip()
    elif request.cookies.get("paperplane_token"):
        token = request.cookies.get("paperplane_token").strip()

    if not token:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Provide your Paperplane API key via 'Authorization: Bearer YOUR_API_KEY' header."
        )

    user_id = authenticate(token)
    if not user_id:
        raise HTTPException(
            status_code=401,
            detail="Invalid or revoked Paperplane API key. Check your key in Settings or generate a new one."
        )
    if get_user_tier(user_id) not in ("developer", "cyber_cafe"):
        raise HTTPException(403, "Developer API access requires the All-In-One Pro & Developer plan.")
    return user_id



def enforce_rate_limit(request_key: str, limit: int | None = None) -> None:
    max_reqs = limit if limit is not None else RATE_LIMIT_PER_MINUTE
    if not consume_rate_limit(request_key, max_reqs):
        raise HTTPException(status_code=429, detail="Rate limit exceeded. Try again in a minute.", headers={"Retry-After": "60"})


def enforce_account_rate_limit(request_key: str, limit: int, window_seconds: int = 60) -> None:
    if not consume_rate_limit(request_key, limit, window_seconds=window_seconds):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Try again later.",
            headers={"Retry-After": str(max(1, int(window_seconds)))},
        )


def enforce_otp_account_lock(email: str, purpose: str) -> None:
    remaining = otp_account_lock_remaining(email, purpose)
    if remaining:
        raise HTTPException(
            status_code=429,
            detail="Too many incorrect verification codes. Request a new code after the lock expires.",
            headers={"Retry-After": str(remaining)},
        )


def raise_invalid_otp(email: str, purpose: str) -> None:
    remaining = record_otp_failure(email, purpose)
    if remaining:
        raise HTTPException(
            status_code=429,
            detail="Too many incorrect verification codes. Request a new code after the lock expires.",
            headers={"Retry-After": str(remaining)},
        )
    raise HTTPException(400, "Invalid or expired verification code.")


def deliver_otp_or_raise(background_tasks: BackgroundTasks, email: str, code: str, purpose: str) -> None:
    # The automated test harness captures an OTP through its explicitly gated
    # dev_otp response. Outside that harness, never say a code was sent unless
    # a configured mail provider confirms delivery.
    if (ENVIRONMENT != "production" and os.getenv("TESTING") == "True"):
        background_tasks.add_task(send_otp_email, email, code, purpose)
        return
    delivery_accepted = send_otp_email(email, code, purpose)
    if not delivery_accepted:
        logger.error("otp_delivery_failed purpose=%s provider_dispatch=exhausted_or_unavailable", purpose)
        delete_email_otp(email, purpose, code)
        raise HTTPException(503, "Email delivery is unavailable. Please try again later or contact support.")
    logger.info("otp_delivery_accepted purpose=%s", purpose)


def parse_options(raw: str) -> dict:
    if not raw or not raw.strip():
        return {}
    raw_str = raw.strip()
    try:
        return json.loads(raw_str)
    except json.JSONDecodeError:
        # Relaxed parsing fallback for single quotes, trailing commas, or Python dict syntax
        try:
            import ast
            parsed_ast = ast.literal_eval(raw_str)
            if isinstance(parsed_ast, dict):
                return parsed_ast
        except Exception:
            pass

        parsed = {}
        cleaned = re.sub(r"^[\{\[]|[\}\]]$", "", raw_str).strip()
        for line in cleaned.splitlines():
            line = line.strip().rstrip(",")
            if ":" in line:
                k, v = line.split(":", 1)
                parsed[k.strip().strip('"\'')] = v.strip().strip('"\'')
        if parsed:
            return parsed
        raise HTTPException(400, "Invalid options JSON. Please verify format.")


UPLOAD_CHUNK_SIZE = 64 * 1024
MAX_BATCH_FILES = 100
STANDARD_BATCH_FILES = 10


def max_batch_files_for_tier(tier: str | None = None) -> int:
    """Large 100-file batches are reserved for the full Pro/Developer offer."""
    normalized = str(tier or "free").strip().lower()
    return MAX_BATCH_FILES if normalized in {"pro", "developer", "cyber_cafe"} else STANDARD_BATCH_FILES


def plan_limits_payload(tier: str | None = None, authenticated: bool = False) -> dict[str, int]:
    """Public upload and usage limits, including the platform's hard file ceiling."""
    platform_max_mb = MAX_FILE_SIZE // (1024 * 1024)
    return {
        "free_operations_per_day": FREE_TIER_DAILY_LIMIT,
        "ai_document_page_limit": AI_DOCUMENT_PAGE_LIMIT,
        "ai_chat_question_max_chars": AI_CHAT_QUESTION_MAX_CHARS,
        "guest_max_file_size_mb": min(FREE_TIER_MAX_FILE_SIZE_MB, platform_max_mb),
        "free_max_file_size_mb": platform_max_mb,
        "exam_pass_max_file_size_mb": min(500, platform_max_mb),
        "pro_max_file_size_mb": platform_max_mb,
        "platform_max_file_size_mb": platform_max_mb,
        "authenticated": int(bool(authenticated)),
        "max_batch_files": max_batch_files_for_tier(tier),
    }


def upload_limit_bytes_for_tier(tier: str | None, authenticated: bool = False) -> int:
    """Return the tier cap, always bounded by the configured platform maximum.

    Guest uploads retain a 50 MiB cap. Signed-in Free users and one-time paid
    plans have no additional plan-level file cap. The time-limited Exam Pass is
    the Premium Pack and is capped at 500 MiB. MAX_FILE_SIZE remains the hard
    infrastructure safety ceiling, so "unlimited" never means unbounded input.
    """
    normalized = str(tier or "free").strip().lower()
    if normalized == "exam_pass":
        return min(MAX_FILE_SIZE, 500 * 1024 * 1024)
    if normalized in {"pro", "developer", "student_pro", "cyber_cafe"} or (normalized == "free" and authenticated):
        return MAX_FILE_SIZE
    return min(MAX_FILE_SIZE, FREE_TIER_MAX_FILE_SIZE_MB * 1024 * 1024)


def upload_limit_bytes_for_user(user_id: str | None) -> int:
    user = get_user(user_id) if user_id else None
    tier = user.get("tier", "free") if user else "free"
    return upload_limit_bytes_for_tier(tier, authenticated=bool(user))


def save_upload_spooled(
    upload_file: UploadFile,
    destination: Path,
    max_bytes: int = MAX_FILE_SIZE,
) -> int:
    """Stream an uploaded multipart body to disk without buffering the file.

    UploadFile.file is already a seekable temporary file managed by Starlette;
    reading it in fixed-size chunks keeps the application heap bounded even
    when several large uploads are accepted concurrently.
    """
    total_bytes = 0
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with destination.open("wb") as out_file:
            while chunk := upload_file.file.read(UPLOAD_CHUNK_SIZE):
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        413,
                        f"File exceeds maximum allowed limit of {max_bytes // (1024 * 1024)} MB.",
                    )
                out_file.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return total_bytes


def save_upload(upload: UploadFile, directory: Path, max_bytes: int = MAX_FILE_SIZE) -> Path:
    safe_name = Path(upload.filename or "document.pdf").name
    destination = directory / f"{uuid.uuid4().hex}_{safe_name}"
    save_upload_spooled(upload, destination, max_bytes=max_bytes)
    return destination


def validate_upload(path: Path, expected: str, operation: str = "") -> None:
    with path.open("rb") as stream:
        header = stream.read(1024)

    if expected == "pdf_or_image":
        expected = "pdf" if b"%PDF-" in header else "image"

    if expected == "pdf":
        # Accept readers' common compatibility case where a short preamble
        # precedes the PDF header, but still require PyMuPDF to parse at least
        # one real page below. A signature alone must never pass as a document.
        if b"%PDF-" not in header:
            raise ValueError("The uploaded file does not have a valid PDF header (%PDF-).")
        if operation == "repair":
            # The repair engine must be allowed to inspect a damaged PDF that
            # a normal parser cannot open; it performs its own recovery checks.
            return
        try:
            document = fitz.open(str(path))
            try:
                if document.page_count < 1:
                    raise ValueError("The uploaded PDF contains no readable pages.")
            finally:
                document.close()
        except Exception as error:
            if isinstance(error, ValueError) and str(error) == "The uploaded PDF contains no readable pages.":
                raise
            # PyMuPDF's native open failure can retain a Windows file handle in
            # its traceback. Do not chain that native exception into the API
            # error: callers need to remove the rejected upload immediately.
            error.__traceback__ = None
            raise ValueError("The uploaded PDF is damaged or unreadable. Please choose a valid PDF.") from None

    if expected == "image":
        try:
            with Image.open(path) as image:
                image.verify()
        except Exception as error:
            raise ValueError("The uploaded image could not be decoded safely.") from error

    if expected == "office":
        if path.stat().st_size == 0:
            raise ValueError("The uploaded Office file is empty.")
        suffix = path.suffix.lower()
        allowed_by_operation = {
            "excel_to_pdf": ({".xlsx", ".xls", ".csv"}, "Excel file (.xlsx, .xls, .csv)"),
            "word_to_pdf": ({".docx", ".doc", ".odt", ".rtf"}, "Word document (.docx, .doc, .odt, .rtf)"),
            "powerpoint_to_pdf": ({".pptx", ".ppt", ".odp"}, "PowerPoint presentation (.pptx, .ppt, .odp)"),
        }
        allowed, description = allowed_by_operation.get(
            operation,
            ({".xlsx", ".xls", ".csv", ".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".odp"}, "Office document"),
        )
        if suffix not in allowed:
            raise ValueError(f"Please provide a valid {description}.")

        ole_signature = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        if suffix == ".csv":
            if header.startswith(b"%PDF-") or b"\x00" in header:
                raise ValueError("Please provide a readable CSV file, not a PDF or binary file.")
            try:
                with path.open("r", encoding="utf-8-sig", newline="") as stream:
                    first_rows = list(islice(csv.reader(stream), 2))
                if not first_rows or not any(cell.strip() for row in first_rows for cell in row):
                    raise ValueError("The CSV file is empty or contains no readable rows.")
            except UnicodeDecodeError as error:
                raise ValueError("The CSV file is not valid UTF-8 text.") from error
        elif suffix in {".xls", ".doc", ".ppt"}:
            if not header.startswith(ole_signature):
                raise ValueError(f"Please provide a valid {description}.")
        else:
            required_members = {
                ".xlsx": {"[Content_Types].xml", "xl/workbook.xml"},
                ".docx": {"[Content_Types].xml", "word/document.xml"},
                ".pptx": {"[Content_Types].xml", "ppt/presentation.xml"},
                ".odt": {"mimetype", "content.xml"},
                ".odp": {"mimetype", "content.xml"},
                ".rtf": set(),
            }
            if suffix == ".rtf":
                try:
                    with path.open("rb") as stream:
                        sample = stream.read(4096).lstrip()
                    if not sample.startswith(b"{\\rtf"):
                        raise ValueError("Please provide a valid RTF document.")
                except OSError as error:
                    raise ValueError("The RTF document could not be read.") from error
            else:
                try:
                    with zipfile.ZipFile(path) as archive:
                        names = set(archive.namelist())
                        if not required_members[suffix].issubset(names):
                            raise ValueError(f"Please provide a valid {description}.")
                        # Force the small structural parts to decompress so a fake or
                        # truncated ZIP cannot pass validation and consume quota.
                        for member in required_members[suffix]:
                            archive.read(member)
                except (OSError, zipfile.BadZipFile, RuntimeError) as error:
                    raise ValueError(f"Please provide a valid {description}.") from error

    if CLAMAV_HOST:
        try:
            with socket.create_connection((CLAMAV_HOST, CLAMAV_PORT), timeout=15) as client:
                client.sendall(b"zINSTREAM\0")
                with path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        client.sendall(len(chunk).to_bytes(4, "big") + chunk)
                client.sendall((0).to_bytes(4, "big"))
                result = client.recv(4096).decode(errors="replace")
            if "FOUND" in result:
                raise ValueError("Upload rejected by malware scanner.")
            if "OK" not in result:
                raise ValueError("Malware scanner returned an invalid response.")
        except OSError as error:
            raise ValueError("Malware scanner is unavailable; upload rejected by policy.") from error


def _cleanup_upload_path(path: Path, *, is_directory: bool = False) -> bool:
    """Remove rejected uploads reliably when native PDF parsers release Windows handles lazily."""
    for attempt in range(12):
        try:
            if is_directory:
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt == 11:
                logger.warning("upload_cleanup_failed path=%s directory=%s", path, is_directory)
                return False
            gc.collect()
            time.sleep(0.05 * (attempt + 1))
    return False


def save_pdf_upload(upload_file: UploadFile, destination: Path, user_id: str | None = None) -> Path:
    """Spool and validate a PDF upload while keeping the request heap bounded."""
    save_upload_spooled(upload_file, destination, max_bytes=upload_limit_bytes_for_user(user_id))
    try:
        validate_upload(destination, "pdf")
    except ValueError as error:
        _cleanup_upload_path(destination)
        raise HTTPException(422, str(error)) from error
    return destination


async def save_upload_spooled_async(
    upload_file: UploadFile,
    destination: Path,
    max_bytes: int = MAX_FILE_SIZE,
) -> int:
    """Run blocking spool I/O off the event loop for async upload routes."""
    return await asyncio.to_thread(save_upload_spooled, upload_file, destination, max_bytes)


async def save_pdf_upload_async(upload_file: UploadFile, destination: Path, user_id: str | None = None) -> Path:
    """Async wrapper for bounded PDF spooling and validation."""
    return await asyncio.to_thread(save_pdf_upload, upload_file, destination, user_id)


def _purge_job_directories(job_ids: list[str]) -> int:
    purged = 0
    for job_id in job_ids:
        target = JOBS / job_id
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
            purged += 1
    return purged


def _purge_stale_libreoffice_profiles(now: float, minimum_age_seconds: int = 15 * 60) -> int:
    """Remove orphaned isolated profiles while leaving active conversions alone."""
    stale_profiles = 0
    temp_root = Path(tempfile.gettempdir())
    for profile_dir in temp_root.glob("paperplane-lo-*"):
        try:
            if profile_dir.is_dir() and (now - profile_dir.stat().st_mtime) > minimum_age_seconds:
                shutil.rmtree(profile_dir, ignore_errors=True)
                stale_profiles += 1
        except OSError:
            continue
    return stale_profiles


def _emergency_disk_threshold_reached() -> bool:
    usage = shutil.disk_usage(config.DATA_DIR)
    free_percent = (usage.free / usage.total * 100) if usage.total else 0
    return free_percent < EMERGENCY_DISK_FREE_PERCENT or usage.free < EMERGENCY_DISK_FREE_BYTES


def emergency_aggressive_purge() -> dict:
    """Free completed artifacts quickly when the data volume is under pressure."""
    before_free = shutil.disk_usage(config.DATA_DIR).free
    now = time.time()
    deleted_jobs = delete_expired_jobs(EMERGENCY_JOB_AGE_SECONDS)
    purged_directories = _purge_job_directories(deleted_jobs)
    stale_profiles = _purge_stale_libreoffice_profiles(now)
    vacuum = compact_database(500)
    after_free = shutil.disk_usage(config.DATA_DIR).free
    reclaimed_mb = max(0, after_free - before_free) / (1024 * 1024)
    logger.warning(
        "Emergency disk threshold triggered: reclaimed %s megabytes.",
        round(reclaimed_mb, 2),
    )
    return {
        "purged_directories": purged_directories,
        "deleted_jobs_count": len(deleted_jobs),
        "stale_libreoffice_profiles": stale_profiles,
        "database_vacuum": vacuum,
        "reclaimed_megabytes": round(reclaimed_mb, 2),
        "timestamp": now,
    }


def cleanup_expired_jobs() -> dict:
    """Purge job data and stale isolated conversion profiles."""
    now = time.time()
    effective_ttl = max(1, int(getattr(config, "JOB_TTL_SECONDS", JOB_TTL_SECONDS) or JOB_TTL_SECONDS))
    emergency = None
    if _emergency_disk_threshold_reached():
        emergency = emergency_aggressive_purge()

    purged_directories = 0
    if JOBS.exists():
        for directory in JOBS.iterdir():
            if directory.is_dir() and (now - directory.stat().st_mtime) > effective_ttl:
                shutil.rmtree(directory, ignore_errors=True)
                purged_directories += 1
    deleted_jobs = delete_expired_jobs(effective_ttl)
    purged_directories += _purge_job_directories(deleted_jobs)

    # LibreOffice uses one isolated profile per conversion.  If a worker is
    # killed after spawning soffice.bin, the profile directory can outlive the
    # request.  Reap only old, namespaced profiles so active conversions are
    # never touched.
    stale_lo_profiles = _purge_stale_libreoffice_profiles(now)

    vacuum = compact_database()
    return {
        "purged_directories": purged_directories,
        "deleted_jobs_count": len(deleted_jobs),
        "stale_libreoffice_profiles": stale_lo_profiles,
        "database_vacuum": vacuum,
        "ttl_seconds": effective_ttl,
        "emergency": emergency,
        "timestamp": now
    }



def parse_pages(spec: str, total: int) -> list[int]:
    result: list[int] = []
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            if "-" in item:
                parts = item.split("-", 1)
                if not parts[0].strip() or not parts[1].strip():
                    raise ValueError(f"Invalid range '{item}'. Specify format like '1-3'.")
                start, end = int(parts[0].strip()), int(parts[1].strip())
                if start > end:
                    raise ValueError(f"Invalid page range '{item}': start must not exceed end.")
                values = range(start, end + 1)
            else:
                values = [int(item)]
        except ValueError as e:
            if "Invalid" in str(e):
                raise
            raise ValueError(f"Invalid page specification '{item}'. Use numbers or ranges like '1-3, 5'.") from None
        for page in values:
            if page < 1 or page > total:
                raise ValueError(f"Page {page} is outside 1-{total}.")
            if page not in result:
                result.append(page)
    if not result:
        raise ValueError("Enter at least one page or range.")
    return result


def pdf_bytes(writer: PdfWriter) -> bytes:
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def overlay(width: float, height: float, text: str, kind: str, options: dict) -> bytes:
    return watermark_job_worker._overlay(width, height, text, kind, options)


# ----------------------------------------------------------------------
# Centralized Processing Dispatcher
# ----------------------------------------------------------------------

def _safe_int(val, default: int) -> int:
    if val is None:
        return default
    try:
        if isinstance(val, (int, float)):
            return int(val)
        val_str = str(val).strip()
        first_token = val_str.split()[0]
        return int(first_token)
    except Exception:
        return default


def _open_pypdf_reader(path: Path, password: str = "") -> PdfReader | None:
    """Open a PDF with pypdf, unlocking owner-only encrypted PDFs via PyMuPDF when needed."""
    reader = PdfReader(str(path), strict=False)
    if not reader.is_encrypted:
        return reader
    if reader.decrypt(password):
        return reader
    with fitz.open(str(path)) as fdoc:
        if fdoc.needs_pass and not fdoc.authenticate(password):
            return None
        unlocked_bytes = fdoc.tobytes()
    return PdfReader(io.BytesIO(unlocked_bytes), strict=False)


def _merge_pdf_inputs(inputs: list[Path], output: Path, options: dict) -> Path:
    passwords = options.get("passwords", {})
    global_pw = str(options.get("password", ""))
    writer = PdfWriter()
    merged_metadata: dict[str, str] = {}
    for idx, path in enumerate(inputs):
        pw = passwords.get(path.name) or passwords.get(str(idx)) or global_pw
        reader = _open_pypdf_reader(path, pw)
        if reader is None:
            raise ValueError(f"File '{path.name}' is password protected. Please provide a valid password.")
        if not merged_metadata and reader.metadata:
            for key in ("/Title", "/Author", "/Subject", "/Keywords"):
                val = str(reader.metadata.get(key) or "").strip()
                if val and val.lower() not in {"untitled", "anonymous", "unspecified"}:
                    merged_metadata[key] = val
        for page in reader.pages:
            writer.add_page(page)
    if merged_metadata:
        writer.add_metadata(merged_metadata)
    output.write_bytes(pdf_bytes(writer))
    return output


def _clean_output_stem(source: Path | None, options: dict | None = None) -> str:
    orig = str((options or {}).get("_original_filename") or "").strip()
    if orig:
        raw_stem = converters.clean_display_stem(orig, "document")
    elif source is not None:
        raw_stem = converters.clean_display_stem(source, "document")
    else:
        raw_stem = "document"
    cleaned = re.sub(r"^(?:\d{1,4}[-_])?(?:[0-9a-fA-F]{16,32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})[_-]+", "", raw_stem).strip(" _-")
    return cleaned or "document"


def process(operation: str, inputs: list[Path], options: dict, output_dir: Path) -> Path:
    source = inputs[0] if inputs else None
    stem = _clean_output_stem(source, options)
    output = output_dir / f"{stem}_{operation}.pdf"

    last_reported_progress = 12

    def write_job_progress(percent: int, message: str) -> None:
        nonlocal last_reported_progress
        progress_path = output_dir / ".job-progress.json"
        tmp_path = output_dir / ".job-progress.json.tmp"
        try:
            clamped = max(last_reported_progress, min(100, int(percent)))
            last_reported_progress = clamped
            tmp_path.write_text(
                json.dumps({"progress": clamped, "message": str(message)}),
                encoding="utf-8",
            )
            tmp_path.replace(progress_path)
        except Exception:
            pass

    if operation == "merge":
        if len(inputs) < 2:
            raise ValueError("Select at least two PDFs to merge.")
        output = output_dir / f"{stem}_merged.pdf"

    # 1. Office to PDF Conversions
    if operation == "word_to_pdf":
        return converters.word_to_pdf(source, output)
    if operation == "excel_to_pdf":
        return converters.excel_to_pdf(source, output)
    if operation == "powerpoint_to_pdf":
        return converters.powerpoint_to_pdf(source, output)
    if operation == "html_to_pdf":
        url = str(options.get("url", "")).strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("HTML conversion requires a valid http:// or https:// URL.")
        parsed_url = urllib.parse.urlsplit(url)
        host_part = re.sub(r"[^a-zA-Z0-9.-]+", "_", str(parsed_url.netloc or "").split(":")[0]).strip("._")
        path_part = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(parsed_url.path or "").strip("/")).strip("._")
        url_stem = "_".join(part for part in (host_part, path_part) if part)[:64].strip("._")
        if url_stem:
            output = output_dir / f"{url_stem}_html_to_pdf.pdf"
        return converters.html_to_pdf(url, output, is_url=True)

    # 2. PDF to Office / Standard formats
    if operation == "pdf_to_word":
        docx_output = output.with_suffix(".docx")
        return _run_pdf_to_word_worker_with_timeout(
            source, docx_output, pages=options.get("pages", "all")
        )
    if operation == "pdf_to_excel":
        xlsx_output = output.with_suffix(".xlsx")
        return converters.pdf_to_excel(source, xlsx_output, pages=options.get("pages", "all"))
    if operation == "pdf_to_powerpoint":
        pptx_output = output.with_suffix(".pptx")
        return converters.pdf_to_powerpoint(source, pptx_output, pages=options.get("pages", "all"), mode=options.get("mode", "visual"))
    if operation == "pdf_to_pdfa":
        return converters.pdf_to_pdfa(source, output, conformance=str(options.get("conformance") or "1b"))

    # 3. True Compression, Repair & OCR (Phase 4)
    if operation == "compress":
        preset = options.get("preset", "balanced")
        target_size_kb = options.get("target_size_kb")
        target_size_bytes = _safe_int(target_size_kb, 0) * 1024 if target_size_kb else None
        quality = _safe_int(options.get("quality"), 65)
        max_dpi = _safe_int(options.get("dpi"), 150)
        compression_result = run_converter_with_timeout(
            converters.compress_pdf,
            source, output,
            quality=quality, max_dpi=max_dpi,
            preset=preset, target_size_bytes=target_size_bytes,
            timeout_seconds=COMPRESS_TIMEOUT_SECONDS,
            tool_name="compress",
            source_path=source,
            output_path=output,
            retry_hint="The file may contain high complexity or dense raster assets. Try choosing a lower resolution preset or compressing a smaller page range."
        )
        if compression_result.get("content_preserved_original"):
            (output_dir / ".job-warning").write_text(
                "Compression could have damaged page content, so the readable original was preserved. The requested file-size target was not reached.",
                encoding="utf-8",
            )
        elif compression_result.get("smaller_original_preserved") and compression_result.get("note"):
            (output_dir / ".job-warning").write_text(
                str(compression_result["note"]), encoding="utf-8"
            )
        elif not compression_result.get("target_achieved", True) and compression_result.get("note"):
            (output_dir / ".job-warning").write_text(
                str(compression_result["note"]), encoding="utf-8"
            )
        return output

    if operation == "repair":
        mode = options.get("mode", "automatic")
        try:
            return converters.repair_pdf(source, output, mode=mode)
        except OSError as error:
            logging.getLogger("paperplane").warning("PDF repair storage failure: %s", error)
            raise RuntimeError("The repair service could not read or write the file. Please retry later.") from error
        except Exception as error:
            logging.getLogger("paperplane").warning("PDF repair failed: %s", error)
            raise ValueError("This PDF is too damaged to repair automatically.") from error

    if operation == "scan_pdf":
        return converters.scan_to_pdf(inputs, output, enhance=True, page_size=str(options.get("page_size", "a4")))

    if operation == "photo_resizer":
        preset = options.get("preset", "ssc_photo")
        target_kb = _safe_int(options.get("target_kb"), 50)
        as_pdf = str(options.get("format", "jpg")).lower() == "pdf"
        return converters.resize_exam_image(source, output, preset=preset, target_kb=target_kb, as_pdf=as_pdf)

    if operation == "photo_compress":
        target_kb = _safe_int(options.get("target_kb"), 100)
        quality = _safe_int(options.get("quality"), 75)
        raw_orig = str(options.get("_original_filename") or (source.name if source else "")).strip()
        src_ext = Path(raw_orig).suffix.lower() if raw_orig else ""
        keep_ext = src_ext if src_ext in {".jpg", ".jpeg", ".png", ".webp"} else ".jpg"
        photo_out = output_dir / f"{stem}_compress{keep_ext}"
        return converters.compress_photo(source, photo_out, target_kb=target_kb, quality=quality)

    if operation == "photo_resize":
        width = _safe_int(options.get("width"), 0) or None
        height = _safe_int(options.get("height"), 0) or None
        scale_percent = _safe_int(options.get("scale_percent"), 0) or None
        raw_orig = str(options.get("_original_filename") or (source.name if source else "")).strip()
        src_ext = Path(raw_orig).suffix.lower() if raw_orig else ""
        keep_ext = src_ext if src_ext in {".jpg", ".jpeg", ".png", ".webp"} else ".jpg"
        photo_out = output_dir / f"{stem}_resize{keep_ext}"
        return converters.resize_photo(source, photo_out, width=width, height=height, scale_percent=scale_percent)

    if operation == "photo_merge":
        layout = str(options.get("layout", "vertical")).lower()
        return converters.merge_photos(inputs, output, layout=layout)

    if operation == "mask_aadhaar":
        with source.open("rb") as stream:
            is_pdf = b"%PDF-" in stream.read(1024)
        if is_pdf:
            return security_forms_engine.mask_aadhaar_pdf(source, output)
        return security_forms_engine.mask_aadhaar_image(source, output.with_suffix(".png"))

    if operation == "grayscale":
        run_converter_with_timeout(
            converters.convert_pdf_to_grayscale,
            source, output,
            timeout_seconds=GRAYSCALE_TIMEOUT_SECONDS,
            tool_name="grayscale",
            source_path=source,
            output_path=output,
            retry_hint="The document may contain complex high-resolution pages. Try splitting the PDF into smaller batches before converting."
        )
        return output

    if operation == "flatten":
        security_forms_engine.flatten_pdf_forms(source, output)
        return output

    if operation == "ocr":
        language = options.get("language", "eng")
        pages = options.get("pages", "all")
        mode = options.get("mode", "scanned_only")
        dpi = int(options.get("dpi", 150))
        ocr_page_total = 1
        try:
            with fitz.open(str(source)) as ocr_probe_doc:
                ocr_page_total = max(1, len(ocr_probe_doc))
        except Exception:
            ocr_page_total = 1
        effective_ocr_timeout = (
            OCR_TIMEOUT_SECONDS
            if OCR_TIMEOUT_SECONDS < 10.0
            else max(OCR_TIMEOUT_SECONDS, min(600.0, 30.0 + ocr_page_total * 6.0))
        )
        run_converter_with_timeout(
            converters.ocr_pdf,
            source, output,
            language=language,
            pages=pages,
            mode=mode,
            dpi=dpi,
            timeout_seconds=effective_ocr_timeout,
            tool_name="ocr",
            source_path=source,
            output_path=output,
            retry_hint="The document contains heavy scanned graphics. Try running OCR on a smaller page selection or reducing the DPI setting."
        )
        return output

    # 4. Core PDF Organization (Merge, Split, Remove, Rotate, Organize)
    if operation == "merge":
        return run_converter_with_timeout(
            _merge_pdf_inputs, inputs, output, options,
            timeout_seconds=MERGE_TIMEOUT_SECONDS,
            tool_name="merge",
            source_path=inputs[0] if inputs else None,
            output_path=output,
            retry_hint="The merge exceeded its processing window. Try fewer files or split the source documents into smaller batches."
        )

    if operation == "organize":
        page_specs = options.get("pages", [])
        doc = fitz.open(str(source))
        if isinstance(page_specs, str):
            raw_items = [part.strip() for part in page_specs.split(",")]
            if not raw_items or any(not item for item in raw_items):
                raise ValueError("Enter the page order, for example 3,1,2.")
            try:
                page_specs = [int(item) for item in raw_items]
            except ValueError as error:
                raise ValueError("Page order must be comma-separated page numbers, for example 3,1,2.") from error
        if not isinstance(page_specs, list) or not page_specs:
            raise ValueError("Enter the complete page order, for example 3,1,2.")
        normalized_specs = []
        for item in page_specs:
            if isinstance(item, int) and not isinstance(item, bool):
                page_num, rotation = item, 0
            elif isinstance(item, dict):
                try:
                    page_num = int(item.get("page", 0))
                    rotation = int(item.get("rotation", 0))
                except (TypeError, ValueError) as error:
                    raise ValueError("Each ordered page must have a valid page number and rotation.") from error
            else:
                raise ValueError("Each ordered page must be a page number or page object.")
            if page_num < 1 or page_num > len(doc):
                raise ValueError(f"Page order includes page {page_num}, but this PDF has {len(doc)} pages.")
            normalized_specs.append((page_num, rotation))
        page_numbers = [page_num for page_num, _ in normalized_specs]
        if len(page_numbers) != len(doc) or sorted(page_numbers) != list(range(1, len(doc) + 1)):
            raise ValueError("Page order must include every page exactly once.")
        new_doc = fitz.open()
        for page_num, rot in normalized_specs:
            p_num = page_num - 1
            if 0 <= p_num < len(doc):
                new_doc.insert_pdf(doc, from_page=p_num, to_page=p_num)
                if rot:
                    new_doc[-1].set_rotation(rot)
        new_doc.save(str(output), garbage=4, deflate=True)
        return output

    if operation == "translate":
        target_lang = str(options.get("target_language", "es")).strip() or "es"
        translation_report: dict = {}
        try:
            result_path = ai_engine.translate_pdf_layout(
                source,
                output,
                target_lang=target_lang,
                report=translation_report,
                progress_callback=write_job_progress,
            )
        except RuntimeError as exc:
            _status_code, detail, _headers = translation_failure_response(exc)
            raise RuntimeError(detail) from exc
        meta_path = output_dir / ".job-meta.json"
        meta_tmp = output_dir / ".job-meta.json.tmp"
        meta_tmp.write_text(
            json.dumps(
                {
                    "translation_status": translation_report.get("translation_status", "failed"),
                    "translated_fraction": float(translation_report.get("translated_fraction", 0.0)),
                    "translated_block_fraction": float(translation_report.get("translated_block_fraction", 0.0)),
                    "warnings_count": len(translation_report.get("warnings", [])),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        meta_tmp.replace(meta_path)
        return result_path

    if operation == "annotate":
        annots = options.get("annotations", [])
        if not annots:
            annot_type = str(options.get("annot_type", "")).strip().lower()
            annotation_text = str(options.get("text", "")).strip()
            comment_text = str(options.get("content", "")).strip()
            if not annot_type:
                raise ValueError("Choose an annotation type and enter its content before running Annotate PDF.")
            if annot_type in {"note", "sticky_note", "comment"} and not (comment_text or annotation_text):
                raise ValueError("Enter comment text for the sticky note.")
            if annot_type in {"highlight", "underline", "strikeout"} and not annotation_text:
                raise ValueError("Enter the text to find and annotate.")
            annots = [{
                "type": "sticky_note" if annot_type == "note" else annot_type,
                "page": max(1, int(options.get("page", 1))),
                "text": annotation_text,
                "content": comment_text or annotation_text,
                "rect": [float(x) for x in str(options.get("rect", "72,72,250,120")).split(",")],
                "point": [float(options.get("x", 72)), float(options.get("y", 72))],
            }]
        return converters.annotate_pdf(source, output, annotations=annots)

    if operation == "summarize":
        enforce_ai_document_page_limit(source)
        summary_res = ai_engine.summarize_pdf(
            source,
            include_citations=True,
            progress_callback=write_job_progress,
        )
        summary, citations = summary_res if isinstance(summary_res, tuple) else (str(summary_res), [])
        offline = "Executive Summary (Offline Analysis)" in summary
        meta_path = output_dir / ".job-meta.json"
        meta_tmp = output_dir / ".job-meta.json.tmp"
        meta_tmp.write_text(
            json.dumps(
                {
                    "summary": summary,
                    "citations": citations,
                    "summary_mode": "offline_extractive" if offline else "provider_synthesized",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        meta_tmp.replace(meta_path)
        res_file = output.with_suffix(".txt")
        res_file.write_text(summary, encoding="utf-8")
        return res_file

    if operation == "ai_extract":
        doc_type = options.get("document_type", "auto")
        entities = ai_engine.extract_metadata_entities(source, doc_type=doc_type)
        res_file = output.with_suffix(".json")
        res_file.write_text(json.dumps(entities, indent=2, ensure_ascii=False), encoding="utf-8")
        return res_file

    if operation == "ai_chat":
        question = str(options.get("question", "")).strip() or "Summarize the key contents of this document."
        chat_res = ai_engine.chat_with_pdf(source, question)
        res_file = output.with_suffix(".json")
        res_file.write_text(json.dumps(chat_res, indent=2, ensure_ascii=False), encoding="utf-8")
        return res_file

    if operation in {"jpg_to_pdf", "png_to_pdf", "images_to_pdf"}:
        return converters.images_to_pdf(
            inputs, output,
            page_size=options.get("page_size", "a4"),
            orientation=options.get("orientation", "auto"),
            margin_pt=float(options.get("margin", 0.0)),
            fit_mode=options.get("fit_mode", "fit")
        )

    if operation == "text_to_pdf":
        return converters.text_to_pdf(source, output)

    if operation == "markdown_to_pdf":
        return converters.markdown_to_pdf(source, output)

    if operation in {"edit", "crop", "redact"}:
        document = fitz.open(str(source))
        if operation == "edit":
            page_number = max(1, int(options.get("page", 1))) - 1
            if page_number >= len(document):
                raise ValueError("The selected page does not exist.")
            text = str(options.get("text", "")).strip()
            if not text:
                raise ValueError("Enter text to add.")
            document[page_number].insert_text(
                (float(options.get("x", 72)), float(options.get("y", 72))),
                text,
                fontsize=float(options.get("font_size", 14)),
                color=(0.1, 0.12, 0.12)
            )
        elif operation == "crop":
            margins = [float(options.get(key, 0)) for key in ("left", "top", "right", "bottom")]
            for page in document:
                rect = page.rect
                page.set_cropbox(fitz.Rect(rect.x0 + margins[0], rect.y0 + margins[1], rect.x1 - margins[2], rect.y1 - margins[3]))
        else:
            terms = [term.strip() for term in str(options.get("terms", "")).split(",") if term.strip()]
            if not terms:
                raise ValueError("Enter at least one term to redact.")
            matches = 0
            for page in document:
                for term in terms:
                    rects = converters.search_page_rects(page, term)
                    for rect in rects:
                        page.add_redact_annot(rect, fill=(0, 0, 0))
                        matches += 1
                page.apply_redactions()
            if matches == 0:
                raise ValueError("No matching text was found. Nothing was redacted.")
        document.save(output, garbage=4, deflate=True)
        return output

    if operation == "compare":
        if len(inputs) != 2:
            raise ValueError("Compare requires exactly two PDF files.")
        with fitz.open(str(inputs[0])) as left_doc, fitz.open(str(inputs[1])) as right_doc:
            left = "\n".join(page.get_text() for page in left_doc)
            right = "\n".join(page.get_text() for page in right_doc)
        original_names = options.get("_original_filenames", [])
        from_name = (
            converters.clean_display_filename(original_names[0], "document_a.pdf")
            if len(original_names) > 0
            else converters.clean_display_filename(inputs[0], "document_a.pdf")
        )
        to_name = (
            converters.clean_display_filename(original_names[1], "document_b.pdf")
            if len(original_names) > 1
            else converters.clean_display_filename(inputs[1], "document_b.pdf")
        )
        report = "\n".join(difflib.unified_diff(left.splitlines(), right.splitlines(), fromfile=from_name, tofile=to_name, lineterm=""))
        result = output.with_suffix(".txt")
        if report:
            changed_lines = [line for line in report.splitlines() if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))]
            verdict = f"Verdict: {len(changed_lines)} changed text lines found."
            body = report
        else:
            verdict = "Verdict: Files are identical in selectable text — no differences found."
            body = "No text differences found."
        result.write_text(f"{verdict}\n\n{body}\n", encoding="utf-8")
        return result

    # 5. Reader / Writer operations
    if operation == "unlock":
        reader = PdfReader(str(source), strict=False)
    else:
        reader = _open_pypdf_reader(source, "")
        if reader is None:
            raise ValueError("This PDF is encrypted. Use Unlock PDF first.")

    writer = PdfWriter()

    if operation == "split" or operation == "remove":
        if operation == "split" and (options.get("split_mode") == "all_pages" or options.get("split_all")):
            zip_output = output.with_suffix(".zip")
            doc = fitz.open(str(source))
            try:
                with zipfile.ZipFile(zip_output, "w", zipfile.ZIP_DEFLATED) as zf:
                    for idx in range(len(doc)):
                        p_doc = fitz.open()
                        p_doc.insert_pdf(doc, from_page=idx, to_page=idx)
                        zf.writestr(f"{stem}_page_{idx+1:03d}.pdf", p_doc.tobytes(deflate=True, garbage=3))
                        p_doc.close()
            finally:
                doc.close()
            return zip_output

        selected = parse_pages(options.get("pages", ""), len(reader.pages))
        if operation == "remove":
            selected = [p for p in range(1, len(reader.pages) + 1) if p not in selected]
        for number in selected:
            writer.add_page(reader.pages[number - 1])

    elif operation == "rotate":
        degrees = _safe_int(options.get("degrees"), 90)
        for page in reader.pages:
            page.rotate(degrees)
            writer.add_page(page)

    elif operation in {"watermark", "page_numbers"}:
        wm_image_data = options.get("watermark_image_data")
        if operation == "watermark" and wm_image_data:
            if not isinstance(wm_image_data, str) or "," not in wm_image_data:
                raise ValueError("Watermark image data URL is invalid. Choose a supported PNG or JPEG file.")
            header, encoded_image = str(wm_image_data).split(",", 1)
            if header.lower() not in {"data:image/png;base64", "data:image/jpeg;base64", "data:image/jpg;base64"}:
                raise ValueError("Watermark image must be a PNG or JPEG file.")
            # Reject oversized payloads before base64 decoding or writing them
            # to disk. The browser worker applies the same 25 MiB file limit.
            if len(encoded_image) > ((MAX_WATERMARK_IMAGE_BYTES + 2) // 3) * 4:
                raise ValueError("Watermark image exceeds the 25 MiB processing limit. Choose a smaller image.")
            try:
                img_bytes = base64.b64decode(encoded_image, validate=True)
            except (ValueError, base64.binascii.Error) as error:
                raise ValueError("Watermark image data is invalid. Choose a supported PNG or JPEG file.") from error
            if len(img_bytes) > MAX_WATERMARK_IMAGE_BYTES:
                raise ValueError("Watermark image exceeds the 25 MiB processing limit. Choose a smaller image.")
            temp_img = output_dir / f"wm_{uuid.uuid4().hex[:8]}.png"
            temp_img.write_bytes(img_bytes)
            try:
                _run_watermark_worker_with_timeout(
                    source,
                    output,
                    operation,
                    options,
                    image_path=temp_img,
                    timeout_seconds=WATERMARK_TIMEOUT_SECONDS,
                )
                return output
            finally:
                temp_img.unlink(missing_ok=True)

        if operation == "watermark" and not wm_image_data:
            text = (options.get("text") or "").strip()
            if not text:
                raise ValueError("Please provide watermark text or select an image.")
            label = text
        else:
            label = options.get("text", "CONFIDENTIAL") if operation == "watermark" else ""

        return _run_watermark_worker_with_timeout(
            source,
            output,
            operation,
            options,
            timeout_seconds=WATERMARK_TIMEOUT_SECONDS,
        )

    elif operation == "protect":
        password = (options.get("password") or options.get("user_password") or "").strip()
        owner_pw = (options.get("owner_password") or "").strip()
        if not password and not owner_pw:
            raise ValueError("A non-empty password is required to encrypt this PDF.")
        perms = {
            "allow_printing": options.get("allow_printing", True),
            "allow_copying": options.get("allow_copying", True),
            "allow_modifying": options.get("allow_modifying", False),
            "allow_annotating": options.get("allow_annotating", False),
            "allow_form_filling": options.get("allow_form_filling", True)
        }
        return security_forms_engine.protect_pdf(source, output, user_password=password, owner_password=owner_pw, permissions=perms)

    elif operation == "unlock":
        password = (options.get("password") or "").strip()
        if not password:
            raise ValueError("Please provide the password to unlock this protected PDF.")
        return security_forms_engine.unlock_pdf(source, output, password=password)

    elif operation == "forms":
        fields = options.get("fields", {})
        if isinstance(fields, str):
            fields_str = fields.strip()
            if fields_str.startswith("{") and fields_str.endswith("}"):
                try:
                    fields = json.loads(fields_str)
                except Exception:
                    parsed = {}
                    for line in fields_str.strip("{}").splitlines():
                        if ":" in line:
                            k, v = line.split(":", 1)
                            parsed[k.strip().strip('"\'')] = v.strip().strip('"\',')
                    fields = parsed
            else:
                parsed = {}
                for line in fields_str.splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        parsed[k.strip().strip('"\'')] = v.strip().strip('"\',')
                fields = parsed

        if not isinstance(fields, dict) or not fields:
            raise ValueError("Provide form fields as a valid JSON object (e.g. {\"Field_Name\": \"Value\"}).")
        _, filled_count = security_forms_engine.fill_pdf_forms_with_count(source, output, fields)
        if options.get("flatten", False):
            security_forms_engine.flatten_pdf_forms(output, output)
        meta_path = output_dir / ".job-meta.json"
        existing_meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                existing_meta = {}
        existing_meta["fields_filled"] = int(filled_count)
        meta_path.write_text(json.dumps(existing_meta, separators=(",", ":")), encoding="utf-8")
        return output

    elif operation == "metadata":
        # Update only edited fields via MuPDF so original Creator, Producer,
        # CreationDate, ModDate, and XMP streams remain intact without injecting 'pypdf'.
        doc_meta = fitz.open(str(source))
        try:
            existing_meta = dict(doc_meta.metadata or {})
            raw_info_entries: dict[str, tuple[str, str]] = {}
            orig_info_xref = doc_meta.xref_get_key(-1, "Info")
            if orig_info_xref[0] == "xref":
                orig_ix = int(orig_info_xref[1].split()[0])
                for pdf_key in ("Creator", "Producer", "CreationDate", "ModDate"):
                    ktype, kval = doc_meta.xref_get_key(orig_ix, pdf_key)
                    if ktype not in ("null", "") and kval:
                        raw_info_entries[pdf_key] = (ktype, kval)
            meta_out: dict[str, str] = {}
            for key in ("title", "author", "subject", "keywords", "creator", "producer", "creationDate", "modDate"):
                val = str(existing_meta.get(key) or "").strip()
                if val:
                    meta_out[key] = val
            for option_name in ("title", "author", "subject", "creator"):
                if option_name in options:
                    val = str(options[option_name] or "").strip()
                    if val:
                        meta_out[option_name] = val
                    else:
                        meta_out.pop(option_name, None)
            doc_meta.set_metadata(meta_out)
            info_xref = doc_meta.xref_get_key(-1, "Info")
            if info_xref[0] == "xref":
                ix = int(info_xref[1].split()[0])
                for pdf_key, (_ktype, kval) in raw_info_entries.items():
                    opt_name = pdf_key[0].lower() + pdf_key[1:]
                    if opt_name not in options and meta_out.get(opt_name):
                        doc_meta.xref_set_key(ix, pdf_key, f"({kval})" if _ktype == "string" and not kval.startswith("(") else kval)
                for option_name, pdf_name in (
                    ("title", "Title"), ("author", "Author"), ("subject", "Subject"),
                    ("keywords", "Keywords"), ("creator", "Creator"), ("producer", "Producer"),
                    ("creationDate", "CreationDate"), ("modDate", "ModDate"),
                ):
                    if not meta_out.get(option_name):
                        doc_meta.xref_set_key(ix, pdf_name, "null")
            doc_meta.save(str(output), garbage=3, deflate=True)
        finally:
            doc_meta.close()
        return output

    elif operation == "sign":
        sig_data = options.get("signature_data")
        signer_name = options.get("signer_name") or options.get("signature") or "Signed"
        sign_mode = options.get("mode", "visual")
        if sign_mode == "digital":
            cert_pem, key_pem = security_forms_engine.generate_test_certificate(signer_name)
            return security_forms_engine.sign_pdf_digitally(
                source, output, cert_pem, key_pem,
                reason=options.get("reason", "Signed with Paperplane"),
                location=options.get("location", "Paperplane Workstation")
            )
        else:
            return security_forms_engine.add_visual_signature(
                source, output, sig_data or signer_name,
                signer_name=signer_name,
                signature_color=options.get("signature_color", "#243b53"),
                page_background=options.get("mark_background", "unknown")
            )

    elif operation == "pdf_to_text":
        txt_output = output.with_suffix(".txt")
        return converters.pdf_to_text(source, txt_output, pages=options.get("pages", "all"))

    elif operation == "pdf_to_markdown":
        md_output = output.with_suffix(".md")
        return run_converter_with_timeout(
            converters.pdf_to_markdown,
            source,
            md_output,
            pages=options.get("pages", "all"),
            document_name=options.get("_original_filename"),
            timeout_seconds=PDF_TO_MARKDOWN_TIMEOUT_SECONDS,
            tool_name="PDF to Markdown",
            source_path=source,
            output_path=md_output,
            retry_hint="If this long document still exceeds the processing budget, split it into smaller page ranges and try again.",
        )

    elif operation == "pdf_to_html":
        html_output = output.with_suffix(".html")
        return converters.pdf_to_html(
            source,
            html_output,
            pages=options.get("pages", "all"),
            document_name=options.get("_original_filename"),
        )

    elif operation in {"pdf_to_jpg", "pdf_to_png", "pdf_to_webp", "pdf_to_images"}:
        fmt = "png" if "png" in operation else ("webp" if "webp" in operation else "jpg")
        dpi = _safe_int(options.get("dpi"), 150)
        quality = _safe_int(options.get("quality"), 85)
        pages = options.get("pages", "all")
        return converters.pdf_to_images(source, output, fmt=fmt, dpi=dpi, pages=pages, quality=quality)

    output.write_bytes(pdf_bytes(writer))
    if operation == "split":
        with fitz.open(str(source)) as original_pdf, fitz.open(str(output)) as split_pdf:
            if len(split_pdf) != len(selected):
                output.unlink(missing_ok=True)
                raise RuntimeError("Split output page count did not match the requested pages.")
            for output_index, source_page_number in enumerate(selected):
                source_text = " ".join(original_pdf[source_page_number - 1].get_text("text").split())
                output_text = " ".join(split_pdf[output_index].get_text("text").split())
                if source_text != output_text:
                    output.unlink(missing_ok=True)
                    raise RuntimeError("Split output content did not match the requested pages.")
    return output


# ----------------------------------------------------------------------
# API Routes
# ----------------------------------------------------------------------

def translation_ai_available() -> bool:
    """Translations require the configured upstream model; local fallback must not masquerade as translation."""
    return not ai_engine.AI_KILL_SWITCH and ai_engine._has_configured_ai_key()


def translation_failure_response(error: RuntimeError) -> tuple[int, str, dict[str, str]]:
    """Map safe translation provider failure classes to an actionable HTTP result."""
    message = str(error)
    status_match = re.search(r"upstream HTTP (\d{3})", message, re.IGNORECASE)
    if status_match:
        upstream_status = int(status_match.group(1))
        if upstream_status in (401, 403, 404):
            return (
                503,
                f"The translation provider rejected its authentication, model, or endpoint configuration (upstream HTTP {upstream_status}).",
                {},
            )
        if upstream_status == 429:
            return 429, "The translation provider is rate limited (upstream HTTP 429). Please retry shortly.", {"Retry-After": "30"}
        if upstream_status in (408, 504):
            return 504, f"The translation provider timed out (upstream HTTP {upstream_status}). Please retry later.", {"Retry-After": "5"}
        if 500 <= upstream_status <= 599:
            return 502, f"The translation provider is unavailable (upstream HTTP {upstream_status}). Please retry later.", {"Retry-After": "5"}
        return 502, f"The translation provider rejected the request (upstream HTTP {upstream_status}).", {}
    if "network timeout" in message.lower():
        return 504, "The translation provider timed out or could not be reached. Please retry later.", {"Retry-After": "5"}
    if "invalid structured response" in message.lower():
        return 502, "The translation provider returned an invalid response. Please retry later.", {"Retry-After": "5"}
    if "no selectable text was found" in message.lower():
        return 422, message, {}
    if "no text was translated" in message.lower():
        return 422, "No text was translated. No translated PDF was produced.", {}
    if "minimum 50%" in message.lower() and re.search(
        r"only \d+% of text blocks.*minimum 50%", message, re.IGNORECASE
    ):
        return 422, message, {}
    if "minimum 10%" in message.lower() and re.search(r"only \d+% of source text changed", message, re.IGNORECASE):
        return 422, message, {}
    return 502, "Translation provider failed during document processing. Please retry later.", {"Retry-After": "5"}


@app.get("/api/operations")
def get_operations():
    chrome_ok = bool(converters.find_chrome_executable())
    tesseract_ok = bool(shutil.which("tesseract"))
    ai_ok = not ai_engine.AI_KILL_SWITCH and bool(ai_engine._has_configured_ai_key())
    translation_ai_ok = translation_ai_available()

    result = {}
    for op_id, op_info in OPERATIONS.items():
        info = dict(op_info)
        info["implemented"] = True
        
        # Determine dynamic runtime availability
        if op_id == "html_to_pdf":
            info["available"] = chrome_ok
            info["status"] = "AVAILABLE" if chrome_ok else "DEPENDENCY_MISSING"
            info["prerequisite"] = None if chrome_ok else "Requires Chrome or Chromium browser binary"
        elif op_id == "ocr":
            info["available"] = tesseract_ok
            info["status"] = "AVAILABLE" if tesseract_ok else "DEPENDENCY_MISSING"
            info["prerequisite"] = None if tesseract_ok else "Requires Tesseract OCR engine installed"
        elif op_id == "pdf_to_pdfa":
            prerequisite = converters.pdfa_dependency_issue()
            info["available"] = prerequisite is None
            info["status"] = "AVAILABLE" if prerequisite is None else "DEPENDENCY_MISSING"
            info["prerequisite"] = prerequisite
        elif op_id in ("ai_chat", "ai_extract", "summarize"):
            info["available"] = ai_ok or op_id == "ai_extract"
            info["status"] = "AVAILABLE" if info["available"] else "SERVICE_UNAVAILABLE"
            info["prerequisite"] = None if ai_ok else ("Local extraction available; provider-backed extraction disabled" if op_id == "ai_extract" else "Requires the Paperplane AI service to be configured and enabled")
        elif op_id == "translate":
            info["available"] = translation_ai_ok
            info["status"] = "AVAILABLE" if translation_ai_ok else "SERVICE_UNAVAILABLE"
            info["prerequisite"] = None if translation_ai_ok else "Requires the Paperplane AI translation service to be configured and enabled"
        else:
            info["available"] = True
            info["status"] = "AVAILABLE"
            info["prerequisite"] = None
        result[op_id] = info
    return result


@app.get("/api/seo/{operation}")
def get_seo_operation(operation: str):
    """Return the crawlable content model used when the SPA changes tools."""
    if operation not in OPERATIONS:
        raise HTTPException(status_code=404, detail="Unknown operation")
    context = seo_page_context(operation)
    context["faqs"] = tuple(context.get("faqs", ())) + (
        ("Does Paperplane keep a job history?", "No. This version does not provide a recent-files or job-history page. Download the result when processing finishes; temporary server job files are removed by the retention cleanup."),
    )
    return context


@app.get("/api/integrations")
def get_integrations():
    ai_ok = not ai_engine.AI_KILL_SWITCH and bool(ai_engine._has_configured_ai_key())
    return {
        "ai": ai_ok,
        "ai_status": "connected" if ai_ok else "not_configured",
        "object_storage": bool(S3_BUCKET),
        "billing": bool(CASHFREE_APP_ID and CASHFREE_SECRET_KEY),
        "billing_provider": "cashfree",
        "auth": REQUIRE_AUTH,
        "queue": True,
        "malware_scan": bool(CLAMAV_HOST),
        "libreoffice": bool(converters.find_libreoffice_executable()),
        "chrome": bool(converters.find_chrome_executable()),
    }


def _configured_uvicorn_workers() -> int:
    try:
        raw = int(os.getenv("PAPERPLANE_WORKERS", "4"))
    except ValueError:
        raw = 4
    return 1 if os.name == "nt" else max(1, raw)


@app.get("/api/health")
def health():
    effective_ttl = max(1, int(getattr(config, "JOB_TTL_SECONDS", JOB_TTL_SECONDS) or JOB_TTL_SECONDS))
    return {
        "status": "ok",
        "service": "paperplane-pdf",
        "version": app.version,
        "auth_required": REQUIRE_AUTH,
        "workers": _configured_uvicorn_workers(),
        "max_file_size_mb": MAX_FILE_SIZE // (1024 * 1024),
        "job_ttl_hours": effective_ttl // 3600
    }


@app.post("/api/system/cleanup", include_in_schema=False)
def trigger_system_cleanup(
    request: Request,
    user_id: str | None = Depends(current_user),
    x_admin_session: str = Header(default="", alias="X-Admin-Session"),
):
    """Queue an administrative cleanup without doing disk work in the request (superadmin/admin only, ID 554)."""
    admin_session = get_admin_session(x_admin_session) if x_admin_session else None
    is_admin_owner_session = bool(admin_session and admin_session.get("email") in ADMIN_OWNER_EMAILS)
    user = get_user(user_id) if user_id else None
    if not is_admin_owner_session and not user_id:
        raise HTTPException(401, "Authentication is required to trigger maintenance cleanup.")
    user_email = str((user or {}).get("email") or "").strip().lower()
    user_tier = str((user or {}).get("tier") or "").strip().lower()
    if not is_admin_owner_session and not (user and (user_tier == "admin" or user_email in ADMIN_OWNER_EMAILS)):
        raise HTTPException(403, "Administrative privileges required.")
    rate_subject = admin_session["email"] if is_admin_owner_session else user_id
    enforce_rate_limit(f"system_cleanup:{rate_subject}", limit=5)
    cleanup_requested.set()
    return {
        "status": "queued",
        "message": "Ephemeral storage purge queued for the background cleanup daemon.",
    }



# ----------------------------------------------------------------------
# Auth & Developer API Endpoints
# ----------------------------------------------------------------------

def _auth_response_data(session: dict, user_id: str | None = None, extra: dict | None = None) -> dict:
    """Pure HttpOnly cookie auth helper: omits token from JSON in production to prevent JS/XSS exfiltration."""
    data = {
        "status": "success",
        "email": session.get("email"),
    }
    if user_id:
        data["user_id"] = user_id
    if extra:
        data.update(extra)
    # Session token is strictly delivered via secure HttpOnly cookie.
    # It is only exposed in response body if TESTING is True for automated test harness assertions.
    if (ENVIRONMENT != "production" and os.getenv("TESTING") == "True"):
        data["token"] = session.get("token")
    return data


@app.post("/api/auth/register")
async def register(
    response: Response,
    request: Request,
    background_tasks: BackgroundTasks,
    email: str | None = Form(None),
    password: str | None = Form(None),
    confirm_password: str | None = Form(None),
    otp: str | None = Form(None),
    require_otp: str | None = Form(None)
):
    if "application/json" in request.headers.get("content-type", ""):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(400, "Registration JSON must be a valid object.") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "Registration JSON must be an object.")
        email = payload.get("email", email)
        password = payload.get("password", password)
        confirm_password = payload.get("confirm_password", confirm_password)
        otp = payload.get("otp", otp)

    if not isinstance(email, str) or not isinstance(password, str) or not email or not password:
        raise HTTPException(400, "Email and password are required.")
    client_ip = get_client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    enforce_rate_limit(f"reg:{client_ip}", limit=15)

    clean_email = email.lower().strip()
    if "@" not in clean_email or "." not in clean_email:
        raise HTTPException(400, "Please provide a valid email address.")
    enforce_account_rate_limit(f"reg-account:{clean_email}", limit=5, window_seconds=3600)

    if confirm_password is not None and confirm_password != password:
        raise HTTPException(400, "Passwords do not match.")

    if len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")

    existing_user = get_user_by_email(clean_email)
    # Match password-hashing CPU cost before checking/acting on account existence to mitigate timing enumeration (ID 572).
    salt = secrets.token_hex(16)
    pw_hash = _password_hash(password, salt)

    # Case 1: OTP was submitted to complete registration
    if otp:
        if existing_user:
            raise HTTPException(400, "Invalid or expired verification code.")
        enforce_otp_account_lock(clean_email, "signup")
        clean_otp = _normalize_otp_input(otp)
        payload = verify_email_otp(clean_email, "signup", clean_otp)
        if payload is None:
            record_audit_event("signup_otp_failed", email=clean_email, ip_address=client_ip, user_agent=user_agent)
            raise_invalid_otp(clean_email, "signup")
        clear_otp_failures(clean_email, "signup")

        user_id = create_user(clean_email, password)
        session = create_session(clean_email, password)
        response.set_cookie(
            key="paperplane_token",
            value=session["token"],
            max_age=14 * 86400,
            httponly=True,
            secure=SECURE_COOKIES,
            samesite=COOKIE_SAMESITE,
            path="/"
        )
        background_tasks.add_task(send_login_notification, session["email"], client_ip, user_agent)
        return _auth_response_data(session, user_id=user_id)

    generic_message = (
        f"If {clean_email} is eligible for a new account, a 6-digit verification code has been dispatched. "
        "Check your inbox or use Sign In if you already have an account."
    )
    if existing_user:
        return {
            "status": "otp_required",
            "email": clean_email,
            "purpose": "signup",
            "resend_cooldown": 60,
            "message": generic_message,
        }

    # Every registration requires email verification, regardless of client flags.
    otp_code = create_email_otp(clean_email, "signup", {"password_hash": pw_hash, "salt": salt})
    deliver_otp_or_raise(background_tasks, clean_email, otp_code, "signup")
    res = {
        "status": "otp_required",
        "email": clean_email,
        "purpose": "signup",
        "resend_cooldown": get_email_resend_cooldown(clean_email, "signup"),
        "message": generic_message,
    }
    if (ENVIRONMENT != "production" and os.getenv("TESTING") == "True"):
        res["dev_otp"] = otp_code
    return res


@app.post("/api/auth/login")
async def login(
    response: Response,
    request: Request,
    background_tasks: BackgroundTasks,
    email: str | None = Form(None),
    password: str | None = Form(None),
    otp: str | None = Form(None),
    require_otp: str | None = Form(None)
):
    if "application/json" in request.headers.get("content-type", ""):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(400, "Login JSON must be a valid object.") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "Login JSON must be an object.")
        email = payload.get("email", email)
        password = payload.get("password", password)
        otp = payload.get("otp", otp)
        require_otp = payload.get("require_otp", require_otp)

    if not isinstance(email, str) or not isinstance(password, str) or not email or not password:
        raise HTTPException(400, "Email and password are required.")

    client_ip = get_client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    enforce_rate_limit(f"login:{client_ip}", limit=25)

    clean_email = email.lower().strip()

    # Case 1: OTP was submitted to complete 2FA login
    if otp:
        enforce_otp_account_lock(clean_email, "login")
        clean_otp = _normalize_otp_input(otp)
        payload = verify_email_otp(clean_email, "login", clean_otp)
        if payload is None:
            record_audit_event("login_otp_failed", email=clean_email, ip_address=client_ip, user_agent=user_agent)
            raise_invalid_otp(clean_email, "login")
        clear_otp_failures(clean_email, "login")
        
        user = get_user_by_email(clean_email)
        if not user:
            raise HTTPException(401, "Account not found.")
        session = create_session_for_user(user["id"])
        response.set_cookie(
            key="paperplane_token",
            value=session["token"],
            max_age=14 * 86400,
            httponly=True,
            secure=SECURE_COOKIES,
            samesite=COOKIE_SAMESITE,
            path="/"
        )
        background_tasks.add_task(send_login_notification, session["email"], client_ip, user_agent)
        return _auth_response_data(session, extra={"expires_in": session["expires_at"]})

    # Verify user credentials
    user = verify_user_credentials(clean_email, password)
    if not user:
        record_audit_event("login_failed", email=clean_email, ip_address=client_ip, user_agent=user_agent, details="Invalid credentials")
        raise HTTPException(401, "Invalid email or password.")

    # Case 2: Two-factor OTP requested (e.g. from the website login page)
    if require_otp and str(require_otp).lower() in ("1", "true", "yes"):
        otp_code = create_email_otp(clean_email, "login", {"user_id": user["id"]})
        deliver_otp_or_raise(background_tasks, clean_email, otp_code, "login")
        res = {
            "status": "otp_required",
            "email": clean_email,
            "purpose": "login",
            "resend_cooldown": get_email_resend_cooldown(clean_email, "login"),
            "message": f"A 6-digit verification code has been dispatched to {clean_email}."
        }
        if (ENVIRONMENT != "production" and os.getenv("TESTING") == "True"):
            res["dev_otp"] = otp_code
        return res

    # Case 3: Direct login (backward compatibility for automated test suite and CLI)
    try:
        session = create_session(clean_email, password)
        response.set_cookie(
            key="paperplane_token",
            value=session["token"],
            max_age=14 * 86400,
            httponly=True,
            secure=SECURE_COOKIES,
            samesite=COOKIE_SAMESITE,
            path="/"
        )
        background_tasks.add_task(send_login_notification, session["email"], client_ip, user_agent)
        return _auth_response_data(session, extra={"expires_in": session["expires_at"]})
    except ValueError as error:
        raise HTTPException(401, str(error)) from error


@app.post("/api/auth/verify-signup-otp", include_in_schema=False)
async def verify_signup_otp(response: Response, request: Request, background_tasks: BackgroundTasks):
    client_ip = get_client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    enforce_rate_limit(f"otp_verify:{client_ip}", limit=30)

    email = ""
    otp = ""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
            email = body.get("email", "")
            otp = body.get("otp", "")
        except Exception:
            pass
    else:
        try:
            form = await request.form()
            email = form.get("email", "")
            otp = form.get("otp", "")
        except Exception:
            pass

    clean_email = str(email).lower().strip()
    clean_otp = _normalize_otp_input(otp)

    if not clean_email or not clean_otp:
        raise HTTPException(400, "Email and OTP code are required.")

    enforce_otp_account_lock(clean_email, "signup")
    payload = verify_email_otp(clean_email, "signup", clean_otp)
    if payload is None:
        record_audit_event("signup_otp_failed", email=clean_email, ip_address=client_ip, user_agent=user_agent)
        raise_invalid_otp(clean_email, "signup")
    clear_otp_failures(clean_email, "signup")

    pw_hash = payload.get("password_hash")
    salt = payload.get("salt")
    if pw_hash and salt:
        try:
            user_id = create_user_with_hash(clean_email, pw_hash, salt)
        except Exception as err:
            if "UNIQUE constraint" in str(err):
                user = get_user_by_email(clean_email)
                user_id = user["id"] if user else None
            else:
                raise HTTPException(500, "Failed to create user account.")
    else:
        pw = payload.get("password")
        if not pw:
            raise HTTPException(400, "Registration session has expired. Please sign up again.")
        try:
            user_id = create_user(clean_email, pw)
        except Exception as err:
            if "UNIQUE constraint" in str(err):
                user = get_user_by_email(clean_email)
                user_id = user["id"] if user else None
            else:
                raise HTTPException(500, "Failed to create user account.")

    session = create_session_for_user(user_id)
    response.set_cookie(
        key="paperplane_token",
        value=session["token"],
        max_age=14 * 86400,
        httponly=True,
        secure=SECURE_COOKIES,
        samesite=COOKIE_SAMESITE,
        path="/"
    )
    record_audit_event("signup_success", email=clean_email, ip_address=client_ip, user_agent=user_agent, user_id=user_id)
    background_tasks.add_task(send_login_notification, session["email"], client_ip, user_agent)
    return _auth_response_data(session, user_id=user_id)


@app.post("/api/auth/verify-login-otp", include_in_schema=False)
async def verify_login_otp(response: Response, request: Request, background_tasks: BackgroundTasks):
    client_ip = get_client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    enforce_rate_limit(f"otp_verify:{client_ip}", limit=30)

    email = ""
    otp = ""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
            email = body.get("email", "")
            otp = body.get("otp", "")
        except Exception:
            pass
    else:
        try:
            form = await request.form()
            email = form.get("email", "")
            otp = form.get("otp", "")
        except Exception:
            pass

    clean_email = str(email).lower().strip()
    clean_otp = _normalize_otp_input(otp)

    if not clean_email or not clean_otp:
        raise HTTPException(400, "Email and OTP code are required.")

    enforce_otp_account_lock(clean_email, "login")
    payload = verify_email_otp(clean_email, "login", clean_otp)
    if payload is None:
        record_audit_event("login_otp_failed", email=clean_email, ip_address=client_ip, user_agent=user_agent)
        raise_invalid_otp(clean_email, "login")
    clear_otp_failures(clean_email, "login")

    user = get_user_by_email(clean_email)
    if not user:
        raise HTTPException(401, "Account not found.")

    if payload.get("user_id") and payload["user_id"] != user["id"]:
        record_audit_event("login_otp_mismatch", email=clean_email, ip_address=client_ip, user_agent=user_agent)
        raise HTTPException(401, "Verification challenge mismatch.")

    session = create_session_for_user(user["id"])
    response.set_cookie(
        key="paperplane_token",
        value=session["token"],
        max_age=14 * 86400,
        httponly=True,
        secure=SECURE_COOKIES,
        samesite=COOKIE_SAMESITE,
        path="/"
    )
    record_audit_event("login_success", email=clean_email, ip_address=client_ip, user_agent=user_agent, user_id=user["id"])
    background_tasks.add_task(send_login_notification, session["email"], client_ip, user_agent)
    return _auth_response_data(session, user_id=user["id"], extra={"expires_in": session["expires_at"]})


@app.post("/api/auth/resend-otp", include_in_schema=False)
async def resend_otp(request: Request, background_tasks: BackgroundTasks):
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"otp_resend:{client_ip}", limit=15)

    email = ""
    purpose = "login"
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
            email = body.get("email", "")
            purpose = body.get("purpose", "login")
        except Exception:
            pass
    else:
        try:
            form = await request.form()
            email = form.get("email", "")
            purpose = form.get("purpose", "login")
        except Exception:
            pass

    clean_email = str(email).lower().strip()
    clean_purpose = str(purpose).lower().strip()
    if clean_purpose not in ("login", "signup"):
        clean_purpose = "login"

    if not clean_email or "@" not in clean_email:
        raise HTTPException(400, "A valid email address is required.")

    allowed, remaining = can_resend_otp(clean_email, clean_purpose, cooldown=60)
    if not allowed:
        raise HTTPException(
            429,
            f"Please wait {remaining} seconds before requesting a new code.",
            headers={"Retry-After": str(remaining)},
        )

    if clean_purpose == "login":
        user = get_user_by_email(clean_email)
        if not user:
            raise HTTPException(404, "No account exists with this email address.")
        otp_code = create_email_otp(clean_email, "login", {"user_id": user["id"]}, replace_existing=False)
    else:
        if not has_pending_email_otp(clean_email, "signup"):
            raise HTTPException(410, "Registration session has expired. Please submit Create Account again.")
        otp_code = create_email_otp(clean_email, clean_purpose, None, replace_existing=False)

    deliver_otp_or_raise(background_tasks, clean_email, otp_code, clean_purpose)
    retire_older_email_otps(clean_email, clean_purpose, otp_code)

    res = {
        "status": "success",
        "resend_cooldown": get_email_resend_cooldown(clean_email, clean_purpose),
        "message": "A new verification code has been sent. Any previous code is now invalid; use the latest code."
    }
    if (ENVIRONMENT != "production" and os.getenv("TESTING") == "True"):
        res["dev_otp"] = otp_code
    return res


def _validate_google_claims(claims: dict) -> str:
    """Validate Google OAuth2 ID token claims and return the verified email address."""
    if claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise HTTPException(401, "Invalid Google token: issuer mismatch.")
    if claims.get("aud") != GOOGLE_CLIENT_ID:
        raise HTTPException(401, "Invalid Google token: audience mismatch.")
    if claims.get("email_verified") not in (True, "true"):
        raise HTTPException(401, "Google email is not verified.")
    email = str(claims.get("email") or "").strip()
    if not email:
        raise HTTPException(401, "No email in Google token.")
    return email


def _verify_google_id_token(credential: str) -> str:
    """Verify a Google JWT ID token via google-auth with tokeninfo endpoint fallback."""
    if HAS_GOOGLE_AUTH:
        try:
            id_info = google_id_token.verify_oauth2_token(
                credential,
                google_requests.Request(),
                GOOGLE_CLIENT_ID,
            )
            return _validate_google_claims(id_info)
        except HTTPException:
            raise
        except Exception:
            pass

    try:
        tokeninfo_url = f"https://oauth2.googleapis.com/tokeninfo?{urllib.parse.urlencode({'id_token': credential})}"
        req = urllib.request.Request(tokeninfo_url, headers={"User-Agent": "Paperplane/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return _validate_google_claims(data)
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(401, f"Google token verification failed: {err}") from err


def _exchange_google_auth_code(code: str) -> str:
    """Exchange a GIS popup OAuth2 authorization code for a verified Google ID token."""
    if not GOOGLE_CLIENT_SECRET:
        raise HTTPException(
            503,
            "Google OAuth2 authorization-code flow is not configured (missing GOOGLE_CLIENT_SECRET).",
        )
    form_body = urllib.parse.urlencode({
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": "postmessage",
        "grant_type": "authorization_code",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=form_body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Paperplane/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            token_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = "Google authorization code exchange failed."
        try:
            err_body = json.loads(err.read().decode("utf-8", errors="replace"))
            err_desc = err_body.get("error_description") or err_body.get("error")
            if err_desc:
                detail = f"Google sign-in failed: {err_desc}"
        except Exception:
            pass
        raise HTTPException(401, detail) from err
    except Exception as err:
        raise HTTPException(502, "Could not reach Google OAuth token endpoint.") from err

    id_token = str(token_data.get("id_token") or "").strip()
    if not id_token:
        raise HTTPException(401, "Google token exchange did not return an ID token.")
    return id_token


@app.post("/api/auth/google")
def google_auth(response: Response, request: Request, background_tasks: BackgroundTasks, payload: dict = Body(default={})):
    """
    Authenticates via Google OAuth2 ID Token or popup authorization code.
    Verifies signature, audience, and issuer against Google's public keys.
    If Google OAuth is not configured on this host, returns 503 Service Unavailable.
    """
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"google_auth:{client_ip}", limit=20)

    credential = str(payload.get("credential") or payload.get("id_token") or "").strip()
    auth_code = str(payload.get("code") or "").strip()
    if not GOOGLE_CLIENT_ID:
        # In non-production testing environment, allow test credential if simulation explicitly enabled
        if ALLOW_BILLING_SIMULATION and ENVIRONMENT != "production" and payload.get("test_mode") and payload.get("email"):
            email = payload.get("email")
        else:
            raise HTTPException(
                status_code=503,
                detail="Google OAuth2 authentication is not configured in this deployment (missing GOOGLE_CLIENT_ID). Please use email/password sign-in."
            )
    else:
        if not credential and auth_code:
            credential = _exchange_google_auth_code(auth_code)
        if not credential:
            raise HTTPException(400, "Missing Google credential, id_token, or authorization code.")
        email = _verify_google_id_token(credential)

    try:
        session = create_google_session(email)
        response.set_cookie(
            key="paperplane_token",
            value=session["token"],
            max_age=14 * 86400,
            httponly=True,
            secure=SECURE_COOKIES,
            samesite=COOKIE_SAMESITE,
            path="/"
        )
        background_tasks.add_task(send_login_notification, session["email"], client_ip)
        return _auth_response_data(session, extra={
            "tier": session["tier"],
            "expires_in": session["expires_at"],
            "message": "Signed in with Google successfully."
        })
    except Exception as err:
        raise HTTPException(500, "Google authentication session creation failed.") from err


@app.get("/api/auth/config")
def get_auth_config():
    """Returns safe public authentication configuration for the browser."""
    return {
        "google_enabled": bool(GOOGLE_CLIENT_ID),
        "google_client_id": GOOGLE_CLIENT_ID or None,
        "google_code_flow_enabled": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET),
    }


@app.post("/api/auth/logout")
def logout(response: Response, request: Request, user_id: str | None = Depends(current_user)):
    """Logs out user, invalidating session in SQLite and clearing cookie."""
    token = request.cookies.get("paperplane_token")
    auth_hdr = request.headers.get("authorization", "")
    if not token and auth_hdr.lower().startswith("bearer "):
        token = auth_hdr[7:].strip()
    if token:
        delete_session(token)
    response.delete_cookie(
        key="paperplane_token",
        path="/",
        httponly=True,
        secure=SECURE_COOKIES,
        samesite=COOKIE_SAMESITE,
    )
    return {"status": "success", "authenticated": False, "message": "Logged out successfully."}


@app.post("/api/auth/forgot-password", include_in_schema=False)
async def forgot_password(request: Request, background_tasks: BackgroundTasks):
    """
    Initiates secure password reset. Generates cryptographically secure single-use token.
    Dispatches email via SMTP if configured; in dev mode, surfaces reset URL.
    Returns generic response to prevent account enumeration.
    """
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"forgot:{client_ip}", limit=10)

    target_email = ""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            payload = await request.json()
            target_email = payload.get("email", "")
        except Exception:
            pass
    else:
        try:
            form = await request.form()
            target_email = form.get("email", "")
        except Exception:
            pass

    target_email = str(target_email).lower().strip()
    if not target_email or "@" not in target_email:
        raise HTTPException(400, "Please provide a valid email address.")

    res = create_password_reset_token(target_email)
    dev_url = None
    if res:
        token, uid = res
        base_url = (PAPERPLANE_PUBLIC_URL or str(request.base_url)).rstrip("/")
        reset_link = f"{base_url}/?reset_token={token}"

        # Dispatch async branded transactional email
        background_tasks.add_task(send_password_reset_email, target_email, token, base_url)

        # In non-production testing environment, offer safe dev link for verification
        if ENVIRONMENT != "production":
            dev_url = reset_link

    resp = {
        "status": "success",
        "message": "If an account exists, reset instructions will be sent when the email service accepts the request. If no email arrives, check spam or contact support."
    }
    if dev_url:
        resp["dev_reset_url"] = dev_url
    return resp


@app.post("/api/auth/reset-password", include_in_schema=False)
async def reset_password(request: Request, background_tasks: BackgroundTasks):
    """
    Consumes password reset token and sets new password. Invalidates all active sessions.
    """
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"reset:{client_ip}", limit=15)

    tok = ""
    pw = ""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            payload = await request.json()
            tok = payload.get("token", "")
            pw = payload.get("new_password", "")
        except Exception:
            pass
    else:
        try:
            form = await request.form()
            tok = form.get("token", "")
            pw = form.get("new_password", "")
        except Exception:
            pass

    tok = str(tok).strip()
    pw = str(pw).strip()

    if not tok:
        raise HTTPException(400, "Reset token is required.")
    if len(pw) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")

    try:
        user_id = verify_and_consume_reset_token(tok, pw)
        if not user_id:
            raise HTTPException(400, "Invalid or expired password reset link. Please request a new one.")
        user = get_user(user_id) if user_id else None
        if user and user.get("email"):
            background_tasks.add_task(send_password_changed_notification, user["email"], client_ip)
        return {
            "status": "success",
            "message": "Password successfully reset. You may now sign in with your new password."
        }
    except ValueError as err:
        raise HTTPException(400, str(err)) from err


@app.post("/api/user/change-password")
async def change_password(
    request: Request,
    background_tasks: BackgroundTasks,
    user_id: str | None = Depends(current_user)
):
    """
    Changes password for authenticated user in Settings.
    """
    if not user_id:
        raise HTTPException(401, "Authentication required to change password.")

    old_pw = ""
    new_pw = ""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            payload = await request.json()
            old_pw = payload.get("old_password", "")
            new_pw = payload.get("new_password", "")
        except Exception:
            pass
    else:
        try:
            form = await request.form()
            old_pw = form.get("old_password", "")
            new_pw = form.get("new_password", "")
        except Exception:
            pass

    old_pw = str(old_pw).strip()
    new_pw = str(new_pw).strip()

    if not old_pw:
        raise HTTPException(400, "Current password is required.")
    if len(new_pw) < 8:
        raise HTTPException(400, "New password must be at least 8 characters.")

    client_ip = get_client_ip(request)
    try:
        update_user_password(user_id, old_pw, new_pw)
        user = get_user(user_id)
        if user and user.get("email"):
            background_tasks.add_task(send_password_changed_notification, user["email"], client_ip)
        return {"status": "success", "message": "Password updated successfully."}
    except ValueError as err:
        raise HTTPException(400, str(err)) from err


@app.post("/api/waitlist")
async def join_waitlist(request: Request, background_tasks: BackgroundTasks):
    """
    Early-access waiting list registration for native desktop and mobile clients.
    """
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"waitlist:{client_ip}", limit=15)

    email = ""
    platform = "all"
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            payload = await request.json()
            email = payload.get("email", "")
            platform = payload.get("platform", "all")
        except Exception:
            pass
    else:
        try:
            form = await request.form()
            email = form.get("email", "")
            platform = form.get("platform", "all")
        except Exception:
            pass

    if not isinstance(email, str) or not email.strip() or len(email.strip()) > 254:
        raise HTTPException(422, "Please provide a valid email address of at most 254 characters.")
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", email):
        raise HTTPException(422, "Please provide a valid email address.")
    if not isinstance(platform, str) or len(platform.strip()) > 32 or any(ord(char) < 32 for char in platform):
        raise HTTPException(422, "Platform must be a supported text value.")
    platform = platform.strip().lower()
    if platform not in {"all", "windows", "macos", "linux", "android", "ios"}:
        raise HTTPException(422, "Platform is not supported.")

    try:
        result = add_waitlist_entry(email, platform, client_ip)
        # Fire-and-forget admin alert email
        background_tasks.add_task(
            send_waitlist_alert,
            signup_email=email,
            platform=platform,
            waitlist_position=result.get("waitlist_position", 0),
            ip_address=client_ip,
        )
        return result
    except ValueError as err:
        raise HTTPException(400, str(err)) from err




@app.get("/api/auth/me")
def get_current_user_profile(request: Request, user_id: str | None = Depends(current_user)):
    _assert_expected_user_identity(request, user_id)
    if not user_id:
        return {"authenticated": False}
    all_pricing = public_pricing_catalog()
    tier = get_user_tier(user_id)
    plan_limits = plan_limits_payload(tier, authenticated=True)
    user = get_user(user_id)
    if not user:
        return {"authenticated": False}
    paid_tiers = ("pro", "developer", "student_pro", "cyber_cafe", "exam_pass")
    is_pro = tier in paid_tiers
    is_dev = tier in {"developer", "cyber_cafe"}
    usage = get_daily_usage(f"user:{user_id}")
    tier_labels = {
        "developer": "Developer",
        "pro": "Legacy Pro",
        "student_pro": "Student & Educator",
        "cyber_cafe": "All-In-One Pro & Developer",
        "exam_pass": "Exam Pass",
        "free": "Free",
    }
    label = tier_labels.get(tier, "Free")
    return {
        "authenticated": True,
        "user_id": user["id"],
        "email": user["email"],
        "tier": tier,
        "tier_label": label,
        "is_pro": is_pro,
        "is_dev": is_dev,
        "subscription_status": user.get("subscription_status", "inactive"),
        "subscription_expires_at": user.get("subscription_expires_at"),
        "created_at": user["created_at"],
        "daily_limit": None if is_pro else FREE_TIER_DAILY_LIMIT,
        "usage_today": usage,
        "remaining_today": "Unlimited" if is_pro else max(0, FREE_TIER_DAILY_LIMIT - usage),
        "pricing": all_pricing,
        "plan_limits": plan_limits,
        "billing_gateway_active": _cashfree_checkout_issue() is None,
    }


@app.post("/api/auth/request-delete-otp", include_in_schema=False)
def request_delete_account_otp(
    request: Request,
    background_tasks: BackgroundTasks,
    user_id: str | None = Depends(current_user),
):
    """Send a fresh 6-digit verification code to confirm self-service account deletion (ID 571)."""
    _assert_expected_user_identity(request, user_id)
    if not user_id:
        raise HTTPException(401, "Sign in to request a deletion code.")
    user = get_user(user_id)
    if not user or not user.get("email"):
        raise HTTPException(404, "Account not found.")
    clean_email = str(user["email"]).strip().lower()
    enforce_account_rate_limit(f"delete-otp:{clean_email}", limit=5, window_seconds=3600)
    allowed, remaining = can_resend_otp(clean_email, "delete_account", cooldown=60)
    if not allowed:
        raise HTTPException(
            429,
            f"Please wait {remaining} seconds before requesting another deletion code.",
            headers={"Retry-After": str(remaining)},
        )
    otp_code = create_email_otp(clean_email, "delete_account", {"user_id": user_id}, replace_existing=True)
    deliver_otp_or_raise(background_tasks, clean_email, otp_code, "delete_account")
    payload = {
        "status": "otp_sent",
        "resend_cooldown": get_email_resend_cooldown(clean_email, "delete_account"),
        "message": f"A 6-digit deletion confirmation code was sent to {clean_email}.",
    }
    if ENVIRONMENT != "production" and os.getenv("TESTING") == "True":
        payload["dev_otp"] = otp_code
    return payload


@app.delete("/api/auth/account", tags=["Authentication"])
async def delete_own_account(request: Request, response: Response, user_id: str | None = Depends(current_user)):
    """Immediately delete the signed-in user's account, sessions, API keys, and job directories."""
    _assert_expected_user_identity(request, user_id)
    if not user_id:
        raise HTTPException(401, "Sign in to delete your account.")
    user = get_user(user_id)
    if not user:
        raise HTTPException(404, "Account not found.")

    confirm_email = ""
    password = ""
    otp = ""
    try:
        if "application/json" in (request.headers.get("content-type", "") or "").lower():
            payload = await request.json()
            if isinstance(payload, dict):
                confirm_email = str(payload.get("confirm_email") or "").strip().lower()
                password = str(payload.get("password") or "")
                otp = _normalize_otp_input(payload.get("otp") or "")
    except Exception:
        pass
    user_email = str(user.get("email") or "").strip().lower()
    if confirm_email and confirm_email != user_email:
        raise HTTPException(400, "Confirmation email does not match your signed-in account.")

    # ID 571: require either valid current password OR fresh email OTP for account deletion.
    verified = False
    if password and persistence.verify_user_password(user_id, password):
        verified = True
    elif otp:
        enforce_otp_account_lock(user_email, "delete_account")
        otp_payload = verify_email_otp(user_email, "delete_account", otp)
        if otp_payload and otp_payload.get("user_id") == user_id:
            clear_otp_failures(user_email, "delete_account")
            verified = True
        else:
            record_otp_failure(user_email, "delete_account")
            raise HTTPException(403, "Invalid or expired deletion confirmation code.")
    elif password:
        raise HTTPException(403, "Current password is incorrect.")
    if not verified:
        raise HTTPException(
            400,
            "Enter your current password or a fresh 6-digit email verification code to delete your account.",
        )

    job_ids: list[str] = []
    try:
        deleted = delete_user_account(user_id, job_ids_out=job_ids)
    except ValueError as err:
        raise HTTPException(409, str(err)) from err
    if not deleted:
        raise HTTPException(404, "Account not found.")

    for job_id in job_ids:
        shutil.rmtree(JOBS / job_id, ignore_errors=True)

    response.delete_cookie(
        key="paperplane_token",
        path="/",
        httponly=True,
        secure=SECURE_COOKIES,
        samesite=COOKIE_SAMESITE,
    )
    record_audit_event("self_account_deleted", ip_address=get_client_ip(request), user_agent=request.headers.get("user-agent", ""))
    return {
        "status": "deleted",
        "authenticated": False,
        "message": "Your account, API keys, sessions, and temporary job directories have been removed.",
    }


# ----------------------------------------------------------------------
# Cashfree Payment Gateway (PG v2023-08-01) & Billing Endpoints
# ----------------------------------------------------------------------


def public_pricing_catalog() -> dict:
    return {
        "free": {"inr": 0, "label": "Free"},
        "exam_pass": {"inr": EXAM_PASS_PRICE_INR, "label": "Exam Pass"},
        "student_pro": {"inr": STUDENT_PRO_PRICE_INR, "label": "Student & Educator"},
        "cyber_cafe": {"inr": CYBER_CAFE_PRICE_INR, "label": "All-In-One Pro & Developer"},
    }


def _cashfree_checkout_issue() -> str | None:
    if CASHFREE_ENV_CONFIG_ERROR:
        return "invalid_gateway_environment"
    env_override = os.getenv("PAPERPLANE_ALLOW_TEST_PAYMENTS")
    if env_override is not None:
        allow_test_in_prod = env_override.strip().lower() in ("true", "1", "yes")
    else:
        allow_test_in_prod = bool(ALLOW_TEST_PAYMENTS)
    allow_test_in_prod = allow_test_in_prod and not os.getenv("TESTING")
    if ENVIRONMENT == "production" and CASHFREE_ENV != "PROD" and not allow_test_in_prod:
        return "production_requires_prod_gateway"
    if CASHFREE_ENV == "PROD" and ENVIRONMENT != "production":
        return "production_gateway_requires_production"
    if not CASHFREE_APP_ID or not CASHFREE_SECRET_KEY:
        return "missing_gateway_credentials"
    return None


def _billing_simulation_enabled() -> bool:
    return ENVIRONMENT == "development" and ALLOW_BILLING_SIMULATION


def _cashfree_headers(idempotency_key: str | None = None) -> dict[str, str]:
    headers = {
        "x-client-id": CASHFREE_APP_ID,
        "x-client-secret": CASHFREE_SECRET_KEY,
        "x-api-version": CASHFREE_API_VERSION,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if idempotency_key:
        headers["x-idempotency-key"] = idempotency_key
        headers["x-request-id"] = idempotency_key
    return headers


def _cashfree_request(method: str, path: str, body: dict | None = None) -> dict:
    if CASHFREE_ENV_CONFIG_ERROR or not CASHFREE_BASE_URL:
        raise RuntimeError("Cashfree checkout is unavailable because its environment is invalid.")
    if not CASHFREE_APP_ID or not CASHFREE_SECRET_KEY:
        raise HTTPException(503, "Cashfree payment processing is not configured for this deployment.")
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"{CASHFREE_BASE_URL.rstrip('/')}/{path.lstrip('/')}",
        data=payload,
        headers=_cashfree_headers(str(uuid.uuid4())),
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        logging.getLogger("paperplane").warning("Cashfree HTTP %s on %s: %s", error.code, path, detail[:300])
        exc = HTTPException(502, f"Cashfree API request failed ({error.code}).")
        exc._cashfree_status = error.code  # type: ignore[attr-defined]
        exc._cashfree_body = detail[:300]  # type: ignore[attr-defined]
        raise exc from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise HTTPException(502, "Cashfree API is temporarily unreachable.") from error
    except json.JSONDecodeError as error:
        raise HTTPException(502, "Cashfree returned an invalid response.") from error


def _cashfree_payment_matches(created: dict, paid_order: dict) -> bool:
    environment = created.get("gateway_environment")
    if environment and environment != CASHFREE_ENV:
        return False
    if environment is None and ENVIRONMENT == "production":
        return False
    if "amount" not in created and environment is None:
        # Legacy sandbox fixtures and in-flight development orders predate amount tracking.
        return ENVIRONMENT == "development"
    try:
        return (str(paid_order.get("order_currency", "")).upper() == created.get("currency")
                and Decimal(str(paid_order.get("order_amount"))) == Decimal(str(created["amount"])))
    except (InvalidOperation, KeyError):
        return False


def _cashfree_tier_from_order(order_id: str) -> str:
    payload = get_billing_event_payload(order_id) or {}
    tier = str(payload.get("tier", "pro")).lower()
    return tier if tier in {"pro", "developer", "student_pro", "cyber_cafe", "exam_pass"} else "pro"


def _cashfree_payment_method(payment_data: dict | None) -> str:
    """Normalize Cashfree's payment_method object for the user billing record."""
    if not isinstance(payment_data, dict):
        return "cashfree"
    method = payment_data.get("payment_method")
    if isinstance(method, str) and method.strip():
        return method.strip().lower()
    if isinstance(method, dict):
        for name in ("upi", "card", "netbanking", "wallet", "paylater", "bank_transfer"):
            if method.get(name) is not None:
                return name
        for name in method:
            if isinstance(name, str) and name.strip():
                return name.strip().lower()
    return "cashfree"


@app.get("/api/billing/status")
def billing_status(request: Request, user_id: str | None = Depends(current_user)):
    _assert_expected_user_identity(request, user_id)
    client_ip = quota_client_identity(request)
    user = get_user(user_id) if user_id else None
    tier = get_user_tier(user_id)
    subject = f"user:{user_id}" if user_id else f"ip:{client_ip}"
    usage = get_daily_usage(subject)
    paid_tiers = ("pro", "developer", "student_pro", "cyber_cafe", "exam_pass")
    is_pro = tier in paid_tiers
    is_dev = tier in {"developer", "cyber_cafe"}
    tier_labels = {
        "developer": "Developer",
        "pro": "Legacy Pro",
        "student_pro": "Student & Educator",
        "cyber_cafe": "All-In-One Pro & Developer",
        "exam_pass": "Exam Pass",
        "free": "Free",
    }
    label = tier_labels.get(tier, "Free")
    subscription_status = user.get("subscription_status", "inactive") if user else "inactive"
    subscription_expires_at = user.get("subscription_expires_at") if user else None
    validity_label = None
    if is_pro:
        if subscription_expires_at:
            validity_label = f"Active ({label})"
        elif tier == "pro":
            validity_label = "Legacy Pro · Active (no expiry date)"
        else:
            validity_label = f"Active ({label})"
    return {
        "tier": tier,
        "tier_label": label,
        "is_pro": is_pro,
        "is_dev": is_dev,
        "is_unlimited": is_pro,
        "daily_limit": None if is_pro else FREE_TIER_DAILY_LIMIT,
        "usage_today": usage,
        "remaining_today": "Unlimited" if is_pro else max(0, FREE_TIER_DAILY_LIMIT - usage),
        "pricing": public_pricing_catalog(),
        "plan_limits": plan_limits_payload(tier, authenticated=bool(user_id)),
        "subscription_status": subscription_status,
        "subscription_expires_at": subscription_expires_at,
        "subscription_validity_label": validity_label,
        "has_payment_customer": bool(user and user.get("payment_customer_id")),
        "billing_gateway_active": _cashfree_checkout_issue() is None,
    }


@app.get("/api/quota/check")
def check_daily_quota_status(request: Request, user_id: str | None = Depends(current_user)):
    """Check whether the caller still has remaining daily server quota without consuming one."""
    _assert_expected_user_identity(request, user_id)
    client_ip = quota_client_identity(request)
    allowed, usage, tier = check_operation_quota(user_id, client_ip, FREE_TIER_DAILY_LIMIT)
    is_paid = tier in ("pro", "developer", "student_pro", "cyber_cafe", "exam_pass")
    limit = None if is_paid else FREE_TIER_DAILY_LIMIT
    remaining = None if is_paid else max(0, FREE_TIER_DAILY_LIMIT - usage)
    if allowed:
        message = ""
    elif user_id:
        message = f"Daily limit reached ({FREE_TIER_DAILY_LIMIT}/{FREE_TIER_DAILY_LIMIT} operations on Free Tier). Paid plans have no daily operation cap; upload and batch limits still apply."
    else:
        message = f"Daily guest limit reached ({FREE_TIER_DAILY_LIMIT}/{FREE_TIER_DAILY_LIMIT} operations). Create a free account or choose a paid plan with no daily operation cap; upload and batch limits still apply."
    return {
        "allowed": allowed,
        "tier": tier,
        "signed_in": bool(user_id),
        "usage_today": usage,
        "daily_limit": limit,
        "remaining_today": remaining if remaining is not None else "Unlimited",
        "message": message,
    }


@app.get("/api/billing/orders")
def billing_orders_history(request: Request, user_id: str | None = Depends(current_user)):
    _assert_expected_user_identity(request, user_id)
    if not user_id:
        raise HTTPException(401, "Authentication is required to view order history.")
    return {"status": "ok", "orders": get_user_billing_history(user_id)}


def _sign_checkout_return_cookie(user_id: str, order_id: str, ttl_seconds: int = 1800) -> str:
    nonce = secrets.token_urlsafe(16)
    exp = int(time.time()) + max(60, int(ttl_seconds))
    body = f"{user_id}|{order_id}|{exp}|{nonce}"
    secret = str(getattr(config, "SESSION_SECRET_KEY", "") or "").encode("utf-8")
    sig = hmac.new(secret, body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{body}|{sig}"


def _verify_checkout_return_cookie(raw_cookie: str | None, expected_order_id: str) -> str | None:
    if not raw_cookie or not expected_order_id:
        return None
    parts = str(raw_cookie).split("|")
    if len(parts) != 5:
        return None
    uid, oid, exp_raw, nonce, sig = parts
    if oid != expected_order_id or not uid or not nonce:
        return None
    try:
        exp = int(exp_raw)
    except ValueError:
        return None
    now = int(time.time())
    if exp < now:
        return None
    body = f"{uid}|{oid}|{exp_raw}|{nonce}"
    secret = str(getattr(config, "SESSION_SECRET_KEY", "") or "").encode("utf-8")
    expected_sig = hmac.new(secret, body.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, sig):
        return None
    if not persistence.consume_checkout_return_nonce(nonce, float(exp)):
        return None
    return uid


@app.post("/api/billing/checkout-session")
def create_checkout_session(
    request: Request,
    payload: dict = Body(default={}),
    user_id: str | None = Depends(current_user),
):
    _assert_expected_user_identity(request, user_id)
    if not user_id:
        raise HTTPException(401, "Authentication is required to subscribe.")
    user = get_user(user_id)
    if not user:
        raise HTTPException(404, "User not found.")

    target_tier = str(payload.get("tier", "cyber_cafe")).lower()
    currency = str(payload.get("currency", "INR")).upper()
    if currency != "INR":
        raise HTTPException(400, "Paperplane checkout currently supports INR only.")
    checkout_issue = _cashfree_checkout_issue()
    if checkout_issue and not (checkout_issue == "missing_gateway_credentials" and _billing_simulation_enabled()):
        logger.warning("Cashfree checkout blocked: %s", checkout_issue)
        raise HTTPException(503, "Payments are temporarily unavailable. Please try again later.")
    offered = {"exam_pass", "student_pro", "cyber_cafe"}
    if ENVIRONMENT == "development":
        offered.update({"pro", "developer"})
    if target_tier not in offered:
        raise HTTPException(422, "Choose a currently offered plan.")
    has_higher, active_plan = persistence.has_active_higher_tier_for_plan(user, target_tier)
    if has_higher:
        raise HTTPException(
            409,
            f"Your account already has an active higher-tier plan ({active_plan}). "
            f"Purchasing {target_tier} is blocked so it cannot downgrade your existing entitlement.",
        )
    if target_tier == "exam_pass":
        amount = EXAM_PASS_PRICE_INR
    elif target_tier == "student_pro":
        amount = STUDENT_PRO_PRICE_INR
    elif target_tier == "cyber_cafe":
        amount = CYBER_CAFE_PRICE_INR
    elif target_tier == "developer":
        amount = DEV_TIER_PRICE_INR
    else:
        amount = PRO_TIER_PRICE_INR
    order_id = f"order_pp_{user_id[:8]}_{uuid.uuid4().hex}"
    public_url = (PAPERPLANE_PUBLIC_URL or str(request.base_url)).rstrip("/")
    # The redirect only means checkout returned to the merchant. Payment is
    # activated exclusively after verify_cashfree_order sees Cashfree PAID.
    return_url = f"{public_url}/?billing=return&order_id={urllib.parse.quote(order_id, safe='')}"
    order_meta = {"return_url": return_url}
    if PAPERPLANE_PUBLIC_URL.startswith("https://"):
        order_meta["notify_url"] = f"{public_url}/api/billing/cashfree-webhook"
    raw_name = str(payload.get("customer_name") or "").strip()
    if not raw_name:
        local_email = str(user.get("email") or "").split("@", 1)[0]
        raw_name = re.sub(r"[^A-Za-z0-9 ._'-]+", " ", local_email).strip() or "Paperplane User"
    raw_phone = re.sub(r"\D+", "", str(payload.get("customer_phone") or CASHFREE_DEFAULT_CUSTOMER_PHONE or ""))
    customer_details = {
        "customer_id": user["id"],
        "customer_email": user["email"],
        "customer_name": raw_name[:80],
    }
    if raw_phone and raw_phone != "9999999999" and 10 <= len(raw_phone) <= 15:
        customer_details["customer_phone"] = raw_phone
    order_payload = {
        "order_id": order_id,
        "order_amount": amount,
        "order_currency": currency,
        "customer_details": customer_details,
        "order_meta": order_meta,
        "order_note": f"Paperplane PDF {target_tier.capitalize()} Plan",
    }

    if checkout_issue == "missing_gateway_credentials":
        demo_expires_at = (
            time.time() + 86400
            if target_tier == "exam_pass"
            else time.time() + 30 * 86400
            if target_tier in {"student_pro", "cyber_cafe"}
            else None
        )
        set_user_tier(
            user_id, tier=target_tier, status="active",
            customer_id=f"demo_cashfree_{uuid.uuid4().hex[:12]}",
            expires_at=demo_expires_at,
            cashfree_order_id=order_id, payment_method="cashfree_demo",
        )
        record_billing_event(order_id, "cashfree.demo_order_activated", user["id"], {"user_id": user_id, "tier": target_tier, "currency": currency, "amount": amount, "gateway_environment": "SIMULATION"})
        return {"status": "success", "mode": "demo_activated", "order_id": order_id, "environment": CASHFREE_ENV, "tier": target_tier}

    try:
        data = _cashfree_request("POST", "/orders", order_payload)
    except HTTPException as cf_exc:
        if (
            getattr(cf_exc, "_cashfree_status", None) == 400
            and "customer_phone" in str(getattr(cf_exc, "_cashfree_body", "") or "").lower()
            and "customer_phone" not in customer_details
        ):
            raise HTTPException(
                422,
                "Enter a valid 10–15 digit mobile number to continue with Cashfree checkout.",
            ) from cf_exc
        raise
    payment_session_id = data.get("payment_session_id")
    if not payment_session_id:
        raise HTTPException(502, "Cashfree did not return a payment session.")
    persistence.attach_billing_order(user_id, order_id)
    record_billing_event(order_id, "cashfree.order_created", user["id"], {"user_id": user_id, "tier": target_tier, "currency": currency, "amount": amount, "gateway_environment": CASHFREE_ENV, "cashfree_order": data})
    req_state = getattr(request, "state", None)
    if req_state is not None:
        ticket_val = _sign_checkout_return_cookie(user_id, order_id)
        existing_set = list(getattr(req_state, "_billing_set_cookies", []) or [])
        existing_set.append(("pp_checkout_return", ticket_val, 1800, "/api/billing", "lax"))
        req_state._billing_set_cookies = existing_set
    return {"status": "success", "payment_session_id": payment_session_id, "order_id": order_id, "environment": CASHFREE_ENV}


@app.get("/api/billing/verify-order/{order_id}")
def verify_cashfree_order(
    order_id: str,
    user_id: str | None = Depends(_resolve_optional_user_id),
    request: Request = Depends(_optional_request),
):
    req = request if isinstance(request, Request) else None
    if req is not None and user_id:
        _assert_expected_user_identity(req, user_id)

    recovered_from_ticket = False
    created_order = get_billing_event_payload(order_id)
    if not user_id and req is not None:
        candidate_uid = _verify_checkout_return_cookie(req.cookies.get("pp_checkout_return"), order_id)
        if candidate_uid:
            cand_user = get_user(candidate_uid)
            owns_cand = bool(
                cand_user
                and (
                    cand_user.get("cashfree_order_id") == order_id
                    or (created_order and created_order.get("user_id") == candidate_uid)
                )
            )
            if owns_cand:
                user_id = candidate_uid
                recovered_from_ticket = True

    if not user_id:
        raise HTTPException(401, "Authentication is required.")

    user = get_user(user_id)
    owns_legacy_order = user and user.get("cashfree_order_id") == order_id
    if not user or not (owns_legacy_order or (created_order and created_order.get("user_id") == user_id)):
        raise HTTPException(404, "Payment order not found for this account.")

    if req is not None and (recovered_from_ticket or req.cookies.get("pp_checkout_return")):
        req_state = getattr(req, "state", None)
        if req_state is not None:
            del_list = list(getattr(req_state, "_billing_del_cookies", []) or [])
            del_list.append(("pp_checkout_return", "/api/billing", "lax"))
            req_state._billing_del_cookies = del_list
            if recovered_from_ticket:
                recovered_session = create_session_for_user(user_id)
                set_list = list(getattr(req_state, "_billing_set_cookies", []) or [])
                set_list.append(("paperplane_token", recovered_session["token"], 14 * 86400, "/", COOKIE_SAMESITE))
                req_state._billing_set_cookies = set_list

    data = _cashfree_request("GET", f"/orders/{urllib.parse.quote(order_id, safe='')}")
    if str(data.get("order_status", "")).upper() != "PAID":
        return {"status": str(data.get("order_status", "PENDING")).lower(), "order_id": order_id, "tier": user.get("tier", "free")}
    if (not created_order or created_order.get("user_id") != user_id
            or data.get("order_id") != order_id or not _cashfree_payment_matches(created_order, data)):
        raise HTTPException(409, "The payment could not be matched to this checkout.")
    tier = _cashfree_tier_from_order(order_id)
    customer_id = (data.get("customer_details") or {}).get("customer_id") or user_id
    if customer_id != user_id:
        raise HTTPException(409, "The payment could not be matched to this account.")
    payment_method = _cashfree_payment_method(data.get("payment"))
    if not persistence.settle_billing_order(
        user_id, order_id, tier, payment_method, {**data, "gateway_environment": created_order.get("gateway_environment")}
    ):
        has_higher, active_plan = persistence.has_active_higher_tier_for_plan(get_user(user_id), tier)
        if has_higher:
            raise HTTPException(
                409,
                f"This {tier} purchase could not be applied because your active {active_plan} entitlement is already active.",
            )
        raise HTTPException(404, "Payment account not found.")
    refreshed_user = get_user(user_id)
    active_tier = get_user_tier(user_id)
    tier_labels = {
        "free": "Free",
        "exam_pass": "Exam Pass",
        "student_pro": "Student & Educator",
        "pro": "Legacy Pro",
        "developer": "Developer",
        "cyber_cafe": "All-In-One Pro & Developer",
    }
    return {
        "status": "paid",
        "tier": active_tier,
        "tier_label": tier_labels.get(active_tier, active_tier.replace("_", " ").title()),
        "order_id": order_id,
        "subscription_expires_at": refreshed_user.get("subscription_expires_at") if refreshed_user else None,
        "session_recovered": recovered_from_ticket,
    }


@app.post("/api/billing/cashfree-webhook", include_in_schema=False)
async def cashfree_webhook(request: Request):
    raw_body = await request.body()
    timestamp = request.headers.get("x-webhook-timestamp", "")
    received_signature = request.headers.get("x-webhook-signature", "")
    if not CASHFREE_SECRET_KEY or not timestamp or not received_signature:
        raise HTTPException(400, "Cashfree webhook signature headers are missing.")
    expected_signature = base64.b64encode(
        hmac.new(CASHFREE_SECRET_KEY.encode("utf-8"), timestamp.encode("utf-8") + raw_body, hashlib.sha256).digest()
    ).decode("ascii")
    if not hmac.compare_digest(expected_signature, received_signature):
        raise HTTPException(400, "Cashfree webhook signature verification failed.")
    try:
        event = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HTTPException(400, "Invalid Cashfree webhook JSON payload.") from error

    event_type = event.get("type", "")
    data = event.get("data") or {}
    order_data = data.get("order") or {}
    payment_data = data.get("payment") or {}
    customer_data = data.get("customer_details") or {}
    order_id = order_data.get("order_id") or payment_data.get("order_id")
    customer_id = (
        customer_data.get("customer_id")
        or payment_data.get("customer_id")
        or order_data.get("customer_id")
    )
    event_id = (
        request.headers.get("x-idempotency-header")
        or request.headers.get("x-webhook-id")
        or f"cashfree_{hashlib.sha256(raw_body).hexdigest()}"
    )
    created_order = get_billing_event_payload(order_id) if isinstance(order_id, str) else None
    audited_event = {**event}
    audited_event.pop("gateway_environment", None)
    audited_event.pop("matches_checkout", None)
    if created_order and created_order.get("gateway_environment"):
        audited_event["gateway_environment"] = created_order["gateway_environment"]
    if event_type == "PAYMENT_SUCCESS_WEBHOOK":
        user_id = (created_order or {}).get("user_id")
        matches = bool(user_id and (not customer_id or customer_id == user_id)
                       and str(payment_data.get("payment_status", "")).upper() == "SUCCESS"
                       and _cashfree_payment_matches(created_order, order_data))
        if matches:
            tier = _cashfree_tier_from_order(order_id)
            persistence.settle_billing_order(user_id, order_id, tier, _cashfree_payment_method(payment_data), audited_event)
        else:
            audited_event["matches_checkout"] = False
    elif event_type in {
        "REFUND_STATUS_WEBHOOK",
        "DISPUTE_CREATED_WEBHOOK",
        "DISPUTE_UPDATED_WEBHOOK",
        "DISPUTE_CLOSED_WEBHOOK",
        "CHARGEBACK_WEBHOOK",
        "CHARGEBACK_CREATED_WEBHOOK",
    }:
        refund_data = data.get("refund") or {}
        dispute_data = data.get("dispute") or {}
        refund_order_id = order_id or refund_data.get("order_id") or dispute_data.get("order_id")
        refund_status = str(refund_data.get("refund_status") or dispute_data.get("dispute_status") or "").upper()
        decided_lost_dispute_statuses = {
            "LOST",
            "MERCHANT_LOST",
            "CLOSED_LOST",
            "CLOSED_CUSTOMER_FAVOR",
            "CUSTOMER_WON",
            "CHARGEBACK_LOST",
            "RESOLVED_CUSTOMER_FAVOR",
            "ACCEPTED",
        }
        should_revoke = (
            refund_status in {"SUCCESS", "PROCESSED", "COMPLETED"}
            if event_type == "REFUND_STATUS_WEBHOOK"
            else refund_status in decided_lost_dispute_statuses
        )
        if should_revoke and isinstance(refund_order_id, str) and refund_order_id:
            created_for_refund = created_order or get_billing_event_payload(refund_order_id) or {}
            target_uid = created_for_refund.get("user_id") or customer_id or ""
            persistence.revoke_order_entitlement(
                str(target_uid),
                refund_order_id,
                event_type.lower(),
                audited_event,
            )
    record_billing_event(f"webhook:{event_id}", event_type, customer_id, audited_event)
    return {"status": "OK"}


@app.post("/api/billing/simulate-pro", include_in_schema=False)
def simulate_pro(user_id: str = Depends(current_user)):
    """Developer test endpoint to activate the legacy Pro plan."""
    if not _billing_simulation_enabled():
        raise HTTPException(403, "Billing simulation is disabled in production environments.")
    if not user_id:
        raise HTTPException(401, "Sign in first to simulate Pro tier.")
    set_user_tier(user_id, tier="pro", status="active")
    return {"status": "success", "tier": "pro", "message": "Legacy Pro test plan activated."}


@app.post("/api/billing/simulate-dev", include_in_schema=False)
def simulate_dev(user_id: str = Depends(current_user)):
    """Developer test endpoint to toggle Developer API tier."""
    if not _billing_simulation_enabled():
        raise HTTPException(403, "Billing simulation is disabled in production environments.")
    if not user_id:
        raise HTTPException(401, "Sign in first to simulate Developer tier.")
    set_user_tier(user_id, tier="developer", status="active")
    return {"status": "success", "tier": "developer", "message": "Developer test plan activated."}


@app.post("/api/billing/simulate-free", include_in_schema=False)
def simulate_free(user_id: str = Depends(current_user)):
    """Developer test endpoint to reset to Free tier."""
    if not _billing_simulation_enabled():
        raise HTTPException(403, "Billing simulation is disabled in production environments.")
    if not user_id:
        raise HTTPException(401, "Sign in first.")
    set_user_tier(user_id, tier="free", status="inactive")
    return {"status": "success", "tier": "free", "message": "Reset to Free!"}


# ----------------------------------------------------------------------
# AI Endpoints (Chat, Summarize, Extract, Translate)
# ----------------------------------------------------------------------

AI_DOCUMENT_PAGE_LIMIT = ai_engine.SUMMARY_PAGE_LIMIT
AI_CHAT_QUESTION_MAX_CHARS = 4_000


def enforce_ai_document_page_limit(pdf_path: Path) -> None:
    """Keep every AI PDF workflow within the published page cap."""
    try:
        with fitz.open(pdf_path) as document:
            page_count = document.page_count
    except (fitz.FileDataError, fitz.EmptyFileError) as error:
        raise HTTPException(422, "This PDF is damaged or empty.") from error
    if page_count > AI_DOCUMENT_PAGE_LIMIT:
        raise HTTPException(
            422,
            f"AI document workflows accept up to {AI_DOCUMENT_PAGE_LIMIT} pages. Split the PDF and try again.",
        )


def validate_ai_chat_question(question: str) -> None:
    if len(question) > AI_CHAT_QUESTION_MAX_CHARS:
        raise HTTPException(
            422,
            f"AI Chat questions are limited to {AI_CHAT_QUESTION_MAX_CHARS:,} characters.",
        )

def _parse_chat_history(raw_history: str | None) -> list[dict[str, str]]:
    if not raw_history:
        return []
    try:
        parsed = json.loads(raw_history)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    clean: list[dict[str, str]] = []
    for item in parsed[-8:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        text = str(item.get("text") or item.get("content") or "").strip()
        if role in {"user", "assistant"} and text:
            clean.append({"role": role, "text": text[:600]})
    return clean[-6:]


def _format_history_block(history_items: list[dict[str, str]]) -> str:
    if not history_items:
        return ""
    lines = [
        f"{'User' if item['role'] == 'user' else 'Assistant'}: {item['text']}"
        for item in history_items
    ]
    return "RECENT CONVERSATION HISTORY:\n" + "\n".join(lines) + "\n\n"


@app.post("/api/ai/session-kb/clear")
async def ai_clear_session_kb(
    request: Request,
    doc_key: str = Form(""),
    user_id: str | None = Depends(current_user),
):
    """Immediately drop RAM-only extracted chunks for the active AI chat document."""
    _assert_expected_user_identity(request, user_id)
    base_identity = user_id or quota_client_identity(request)
    ai_engine.clear_session_document_kb(f"{base_identity}|active")
    if doc_key.strip():
        ai_engine.clear_session_document_kb(f"{base_identity}|{doc_key.strip()[:80]}")
    return {"status": "cleared"}


@app.post("/api/ai/chat")
async def ai_chat(
    request: Request,
    file: UploadFile | None = File(None),
    question: str = Form(...),
    doc_key: str = Form(""),
    history: str = Form("[]"),
    user_id: str | None = Depends(current_user)
):
    _assert_expected_user_identity(request, user_id)
    validate_ai_chat_question(question)
    temp_dir = Path(tempfile.mkdtemp())
    base_identity = user_id or quota_client_identity(request)
    session_kb_key = f"{base_identity}|{doc_key.strip()[:80] or 'active'}"
    try:
        if file is None:
            cached_kb = ai_engine.get_session_document_kb(session_kb_key) or ai_engine.get_session_document_kb(f"{base_identity}|active")
            greeting = ai_engine._simple_greeting_reply(question)
            if greeting:
                return {"answer": greeting, "citations": [], "retrieval_method": None, "fallback_used": False}
            private_reply = ai_engine._private_information_request_reply(question)
            if private_reply:
                return {"answer": private_reply, "citations": [], "retrieval_method": None, "fallback_used": False}
            if ai_engine._is_code_request(question):
                return {"answer": ai_engine._CODE_SCOPE_REPLY, "citations": [], "retrieval_method": None, "fallback_used": False}
            if ai_engine._is_identity_question(question):
                return {"answer": ai_engine._PAPERPLANE_IDENTITY, "citations": [], "retrieval_method": None, "fallback_used": False}
            if cached_kb and cached_kb.get("chunks"):
                chunks = cached_kb["chunks"]
                broad_summary = ai_engine.is_broad_document_chat_query(question)
                chosen = (
                    ai_engine._select_broad_summary_chunks(chunks, max_pages=16)
                    if broad_summary
                    else ai_engine.LightweightRAG(chunks).search(question, top_k=8)
                )
                allow_broad_fallback = broad_summary or not ai_engine._substantive_query_tokens(question)
                if not chosen and allow_broad_fallback:
                    chosen = ai_engine._select_broad_summary_chunks(chunks, max_pages=16)
                if chosen:
                    citations = sorted({c.page_number for c in chosen})
                    ctx = "\n\n---\n\n".join(f"[Page {c.page_number}]:\n{c.text}" for c in chosen)
                    hist_block = _format_history_block(_parse_chat_history(history))
                    prompt = (
                        f"DOCUMENT METADATA\nFilename: {cached_kb.get('filename', 'document.pdf')}\n"
                        f"Page count: {cached_kb.get('page_count', len(citations))}\n\n"
                        f"{hist_block}DOCUMENT EXCERPTS:\n{ctx}\n\nUSER QUESTION: {question}"
                    )
                    sys_prompt = ai_engine._PAPERPLANE_SYSTEM_PROMPT + " Answer accurately using only the provided document excerpts and cite factual claims as [Page X]."
                    if ai_engine.AI_KILL_SWITCH or not ai_engine._has_configured_ai_key():
                        ans = ai_engine._offline_rag_fallback(sys_prompt, f"DOCUMENT EXCERPTS:\n{ctx}\n\nUSER QUESTION: {question}")
                        ans, aligned = ai_engine.align_answer_citations(ans, citations)
                        return {"answer": ans, "citations": aligned, "retrieval_method": "Session Memory Extraction", "fallback_used": True}
                    ans = await asyncio.to_thread(ai_engine.call_llm, sys_prompt, prompt, 50)
                    ans = ai_engine._guard_ai_output(ans)
                    if ai_engine.is_safety_classifier_output(ans):
                        ans = ai_engine._offline_rag_fallback(sys_prompt, f"DOCUMENT EXCERPTS:\n{ctx}\n\nUSER QUESTION: {question}")
                    ans, aligned = ai_engine.align_answer_citations(ans, citations)
                    return {"answer": ans, "citations": aligned, "retrieval_method": "Session Document KB", "fallback_used": False}
            if ai_engine._is_document_question(question):
                return {"answer": "No PDF is open. Upload a document for a cited answer, or ask a general question directly.", "citations": [], "retrieval_method": None}
            correction = ai_engine.correct_false_premise(None, question)
            if correction:
                return {"answer": correction, "citations": [], "retrieval_method": None, "fallback_used": False}
            answer = await asyncio.to_thread(ai_engine.call_llm, ai_engine._PAPERPLANE_SYSTEM_PROMPT, question, 35)
            answer = ai_engine._guard_ai_output(answer)
            return {"answer": answer, "citations": [], "retrieval_method": None, "fallback_used": False}
        temp_pdf = temp_dir / "chat_doc.pdf"
        await save_upload_spooled_async(file, temp_pdf, max_bytes=upload_limit_bytes_for_user(user_id))
        enforce_ai_document_page_limit(temp_pdf)
        chunks_loaded = await asyncio.to_thread(ai_engine.extract_chunks_from_pdf, temp_pdf)
        pg_cnt, pg_meta = await asyncio.to_thread(ai_engine._pdf_metadata_facts, temp_pdf)
        ai_engine.store_session_document_kb(session_kb_key, file.filename or "document.pdf", pg_cnt, chunks_loaded, pg_meta)
        ai_engine.store_session_document_kb(f"{base_identity}|active", file.filename or "document.pdf", pg_cnt, chunks_loaded, pg_meta)
        return await asyncio.to_thread(ai_engine.chat_with_pdf, temp_pdf, question, file.filename)
    except ValueError as ve:
        raise HTTPException(status_code=503, detail=str(ve))
    except RuntimeError as re_err:
        err_str = str(re_err)
        if ai_engine.is_ai_busy_error(re_err):
            raise HTTPException(
                status_code=429,
                detail=ai_engine.AI_BUSY_MESSAGE,
                headers={"Retry-After": "15"},
            )
        if re.search(r"\bHTTP\s+\d{3}\b", err_str, re.IGNORECASE):
            raise HTTPException(status_code=502, detail="Paperplane AI could not complete this request. Please try again.")
        raise HTTPException(status_code=502, detail=err_str)
    except HTTPException:
        raise
    except Exception as err:
        logging.getLogger("paperplane").error("AI chat failed: %s", err)
        raise HTTPException(status_code=502, detail="AI request failed, please try again")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/ai/chat/stream")
async def ai_chat_stream(
    request: Request,
    file: UploadFile | None = File(None),
    question: str = Form(...),
    doc_key: str = Form(""),
    history: str = Form("[]"),
    user_id: str | None = Depends(current_user),
):
    """SSE chat endpoint: reports real work stages and streams upstream content deltas."""
    _assert_expected_user_identity(request, user_id)
    validate_ai_chat_question(question)
    temp_dir = Path(tempfile.mkdtemp())
    base_identity = user_id or quota_client_identity(request)
    session_kb_key = f"{base_identity}|{doc_key.strip()[:80] or 'active'}"
    parsed_history = _parse_chat_history(history)
    hist_block = _format_history_block(parsed_history)

    def frame(kind: str, **data: Any) -> str:
        return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def events():
        try:
            yield frame("stage", stage="Thinking…")
            greeting = ai_engine._simple_greeting_reply(question)
            if greeting:
                yield frame("replace", text=greeting)
                yield frame("done", citations=[], mode="direct_conversation")
                return
            private_reply = ai_engine._private_information_request_reply(question)
            if private_reply:
                yield frame("replace", text=private_reply)
                yield frame("done", citations=[])
                return
            if ai_engine._is_code_request(question):
                yield frame("replace", text=ai_engine._CODE_SCOPE_REPLY)
                yield frame("done", citations=[])
                return
            if ai_engine._is_identity_question(question):
                yield frame("replace", text=ai_engine._PAPERPLANE_IDENTITY)
                yield frame("done", citations=[])
                return

            citations: list[int] = []
            system_prompt = ai_engine._PAPERPLANE_SYSTEM_PROMPT
            user_prompt = question
            document_question = ai_engine._is_document_question(question)
            broad_summary = ai_engine.is_broad_document_chat_query(question)
            cached_kb = (
                None
                if file is not None
                else (
                    ai_engine.get_session_document_kb(session_kb_key)
                    or (ai_engine.get_session_document_kb(f"{base_identity}|active") if parsed_history else None)
                )
            )
            has_doc_context = file is not None or bool(cached_kb and cached_kb.get("chunks"))
            if has_doc_context:
                if file is not None:
                    temp_pdf = temp_dir / "chat_stream.pdf"
                    await save_upload_spooled_async(file, temp_pdf, max_bytes=upload_limit_bytes_for_user(user_id))
                    enforce_ai_document_page_limit(temp_pdf)
                    if re.search(r"\b(how many pages?|page count|number of pages|document title|pdf title|file name|filename|title of (?:this|the) (?:document|pdf)|what(?:'s| is) (?:the )?(?:document )?title)\b", question, re.IGNORECASE):
                        metadata_result = await asyncio.to_thread(ai_engine.chat_with_pdf, temp_pdf, question, file.filename)
                        yield frame("replace", text=metadata_result["answer"])
                        yield frame("done", citations=metadata_result.get("citations", []), mode="document_metadata")
                        return
                    yield frame("stage", stage="Extracting…")
                    chunks = await asyncio.to_thread(ai_engine.extract_chunks_from_pdf, temp_pdf)
                    page_count, pdf_metadata = await asyncio.to_thread(ai_engine._pdf_metadata_facts, temp_pdf)
                    doc_filename = file.filename or "document.pdf"
                    ai_engine.store_session_document_kb(session_kb_key, doc_filename, page_count, chunks, pdf_metadata)
                    ai_engine.store_session_document_kb(f"{base_identity}|active", doc_filename, page_count, chunks, pdf_metadata)
                else:
                    temp_pdf = None
                    chunks = cached_kb["chunks"]
                    page_count = int(cached_kb.get("page_count") or 1)
                    pdf_metadata = dict(cached_kb.get("metadata") or {})
                    doc_filename = str(cached_kb.get("filename") or "document.pdf")
                document_title = pdf_metadata.get("title") or doc_filename
                system_prompt += (
                    "\n\nDOCUMENT METADATA\n"
                    f"Filename: {doc_filename}\n"
                    f"Page count: {page_count}\n"
                    f"Title: {document_title}\n"
                )
                sparse_response = await asyncio.to_thread(
                    ai_engine.sparse_document_text_response, chunks, page_count, question
                )
                if sparse_response:
                    yield frame("replace", text=sparse_response["answer"])
                    yield frame("done", citations=[], mode="sparse_text_guidance")
                    return
                if temp_pdf is not None:
                    correction = await asyncio.to_thread(ai_engine.correct_false_premise, temp_pdf, question)
                    if correction:
                        yield frame("replace", text=correction)
                        yield frame("done", citations=[])
                        return
                yield frame("stage", stage="Analysing…")
                if not chunks:
                    yield frame("replace", text="No readable text was found in this document to answer your question.")
                    yield frame("done", citations=[])
                    return
                yield frame("stage", stage="Searching…")
                requested = ai_engine._requested_page_number(question)
                if requested is not None:
                    chosen = [chunk for chunk in chunks if chunk.page_number == requested]
                elif broad_summary:
                    chosen = ai_engine._select_broad_summary_chunks(chunks, max_pages=16)
                else:
                    chosen = ai_engine.LightweightRAG(chunks).search(question, top_k=8)
                # Keep loaded short documents or conversational follow-ups grounded in the PDF
                # when no specific unmatched term is queried (ID 490), without masking absent search hits.
                allow_broad_fallback = broad_summary or (
                    chunks
                    and not ai_engine._substantive_query_tokens(question)
                    and (page_count <= 5 or document_question or parsed_history)
                )
                if not chosen and chunks and allow_broad_fallback:
                    chosen = ai_engine._select_broad_summary_chunks(chunks, max_pages=16)
                if not chosen:
                    if document_question:
                        yield frame("replace", text="No relevant information found in the document for your question.")
                        yield frame("done", citations=[])
                        return
                    if ai_engine.AI_KILL_SWITCH or not ai_engine._has_configured_ai_key():
                        yield frame("replace", text="No matching passage was found in the open PDF. Clear the PDF or ask about text inside the document.")
                        yield frame("done", citations=[])
                        return
                    citations = []
                    system_prompt = ai_engine._PAPERPLANE_SYSTEM_PROMPT + " No matching passage was found in the open PDF; answer the user's general question concisely without inventing PDF citations."
                    user_prompt = f"{hist_block}{question}" if hist_block else question
                else:
                    citations = sorted({chunk.page_number for chunk in chosen})
                    context = "\n\n---\n\n".join(f"[Page {chunk.page_number}]:\n{chunk.text}" for chunk in chosen)
                    system_prompt += " Answer accurately using only the provided document excerpts and cite factual claims as [Page X]."
                    user_prompt = f"{hist_block}DOCUMENT EXCERPTS:\n{context}\n\nUSER QUESTION: {question}"
            else:
                if file is None and document_question:
                    yield frame("replace", text="No PDF is open. Upload a document for a cited answer, or ask a general question directly.")
                    yield frame("done", citations=[])
                    return
                yield frame("stage", stage="Analysing…")
                correction = await asyncio.to_thread(ai_engine.correct_false_premise, None, question)
                if correction:
                    yield frame("replace", text=correction)
                    yield frame("done", citations=[])
                    return

            # With the external provider deliberately disabled, PDF chat still
            # returns a clearly labelled local extractive answer. It never
            # represents that answer as model-generated.
            if has_doc_context and (
                ai_engine.AI_KILL_SWITCH or not ai_engine._has_configured_ai_key()
            ):
                offline_prompt = f"DOCUMENT EXCERPTS:\n{context}\n\nUSER QUESTION: {question}" if citations else user_prompt
                local_answer = ai_engine._offline_rag_fallback(system_prompt, offline_prompt)
                local_answer, local_citations = ai_engine.align_answer_citations(local_answer, citations)
                yield frame("stage", stage="Generating…")
                for word in re.findall(r"\S+\s*", local_answer):
                    yield frame("token", text=word)
                    await asyncio.sleep(0.02)
                yield frame("done", citations=local_citations, mode="local_extraction")
                return

            yield frame("stage", stage="Generating…")
            stream = iter(ai_engine.stream_bluesminds(system_prompt, user_prompt))
            sentinel = object()

            def get_next():
                try:
                    return next(stream)
                except StopIteration:
                    return sentinel

            accumulated = ""
            pending_output = ""
            full_answer = ""
            max_forbidden_len = max([len(ai_engine.BLUESMINDS_MODEL or "")] + [len(word) for word in ("nemotron", "nvidia", "bluesminds", "openai", "anthropic", "google gemini")])
            # Hold the entire possible self-identification phrase. A short
            # rolling tail is unsafe because the introduction might already
            # have been emitted before the provider name arrives in a later
            # SSE delta.
            identity_guard_buffer = max(180, max_forbidden_len + 140)
            while True:
                try:
                    piece = await asyncio.to_thread(get_next)
                except Exception as stream_error:
                    fallback_answer = await asyncio.to_thread(
                        ai_engine.complete_with_configured_fallback,
                        system_prompt,
                        user_prompt,
                        stream_error,
                    )
                    if not fallback_answer:
                        raise
                    # A fallback response replaces the possibly partial stream
                    # so users receive one coherent answer and one citation set.
                    full_answer, fallback_citations = ai_engine.align_answer_citations(
                        ai_engine._guard_ai_output(fallback_answer), citations
                    )
                    pending_output = ""
                    yield frame("replace", text=full_answer)
                    yield frame("done", citations=fallback_citations, mode="provider_fallback")
                    return
                if piece is sentinel:
                    break
                accumulated += piece
                full_answer += piece
                pending_output += piece
                guarded_full_answer = ai_engine._guard_ai_output(full_answer)
                if guarded_full_answer == ai_engine._PAPERPLANE_IDENTITY and full_answer != guarded_full_answer:
                    yield frame("replace", text=guarded_full_answer)
                    accumulated = ""
                    pending_output = ""
                    full_answer = guarded_full_answer
                    break
                safe_limit = max(0, len(pending_output) - identity_guard_buffer)
                safe_len = max(pending_output.rfind(" ", 0, safe_limit), pending_output.rfind("\n", 0, safe_limit), pending_output.rfind("\t", 0, safe_limit))
                if safe_len >= 0:
                    yield frame("token", text=pending_output[:safe_len + 1])
                    pending_output = pending_output[safe_len + 1:]
            if pending_output:
                yield frame("token", text=pending_output)
            final_answer, aligned_citations = ai_engine.align_answer_citations(
                ai_engine._guard_ai_output(full_answer), citations
            )
            # Replace the streamed draft once with its citation-validated final
            # form; chips and inline page references now share one source.
            yield frame("replace", text=final_answer)
            yield frame("done", citations=aligned_citations)
        except ValueError as exc:
            logging.getLogger("paperplane").warning("AI stream configuration issue: %s", exc)
            yield frame("error", message="AI provider is not configured")
        except Exception as exc:
            logging.getLogger("paperplane").warning("AI stream failed: %s", exc)
            if ai_engine.is_ai_busy_error(exc):
                yield frame("error", message=ai_engine.AI_BUSY_MESSAGE)
                return
            yield frame("error", message="Paperplane AI could not complete the request. Please try again.")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/ai/summarize")
async def ai_summarize(
    request: Request,
    file: UploadFile = File(...),
    user_id: str | None = Depends(current_user)
):
    _assert_expected_user_identity(request, user_id)
    temp_dir = Path(tempfile.mkdtemp())
    summary_task: asyncio.Task | None = None
    defer_temp_cleanup = False
    try:
        temp_pdf = temp_dir / "summary_doc.pdf"
        await save_upload_spooled_async(file, temp_pdf, max_bytes=upload_limit_bytes_for_user(user_id))
        enforce_ai_document_page_limit(temp_pdf)

        def build_summary() -> tuple[str, list[int]]:
            res = ai_engine.summarize_pdf(temp_pdf, include_citations=True)
            return res if isinstance(res, tuple) else (str(res), [])

        summary_task = asyncio.create_task(asyncio.to_thread(build_summary))
        try:
            summary, citations = await asyncio.wait_for(
                asyncio.shield(summary_task),
                timeout=AI_SUMMARY_REQUEST_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            defer_temp_cleanup = True
            summary_task.add_done_callback(lambda _task: shutil.rmtree(temp_dir, ignore_errors=True))
            raise HTTPException(
                status_code=504,
                detail="The AI provider did not return an executive brief before the request deadline. No output was created; retry later.",
                headers={"Retry-After": "5"},
            ) from exc
        except asyncio.CancelledError:
            defer_temp_cleanup = True
            summary_task.add_done_callback(lambda _task: shutil.rmtree(temp_dir, ignore_errors=True))
            raise
        offline = "Executive Summary (Offline Analysis)" in summary
        return {"status": "success", "summary": summary, "citations": citations,
                "summary_mode": "offline_extractive" if offline else "provider_synthesized"}
    except ValueError as ve:
        status = 422 if str(ve).startswith("Executive Brief accepts") else 503
        raise HTTPException(status_code=status, detail=str(ve)) from ve
    except RuntimeError as re:
        if ai_engine.is_ai_busy_error(re):
            raise HTTPException(status_code=503, detail=ai_engine.AI_BUSY_MESSAGE, headers={"Retry-After": "15"}) from re
        raise HTTPException(status_code=502, detail=str(re))
    except HTTPException:
        raise
    except Exception as err:
        if ai_engine.is_ai_busy_error(err):
            raise HTTPException(status_code=503, detail=ai_engine.AI_BUSY_MESSAGE, headers={"Retry-After": "15"}) from err
        logging.getLogger("paperplane").error("AI summarize failed: %s", err)
        raise HTTPException(status_code=502, detail="AI request failed, please try again")
    finally:
        if not defer_temp_cleanup:
            shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/ai/extract")
async def ai_extract(
    request: Request,
    file: UploadFile = File(...),
    doc_type: str = Form("auto"),
    user_id: str | None = Depends(current_user)
):
    _assert_expected_user_identity(request, user_id)
    temp_dir = Path(tempfile.mkdtemp())
    try:
        temp_pdf = temp_dir / "extract_doc.pdf"
        await save_pdf_upload_async(file, temp_pdf, user_id=user_id)
        enforce_ai_document_page_limit(temp_pdf)
        data = await asyncio.to_thread(ai_engine.extract_metadata_entities, temp_pdf, doc_type)
        return {"status": "success", "data": data}
    except HTTPException:
        raise
    except (fitz.FileDataError, fitz.EmptyFileError) as error:
        raise HTTPException(422, "This PDF is damaged or empty.") from error
    except Exception as err:
        if ai_engine.is_ai_busy_error(err):
            raise HTTPException(status_code=503, detail=ai_engine.AI_BUSY_MESSAGE, headers={"Retry-After": "15"}) from err
        logging.getLogger("paperplane").warning("Smart Metadata failed (%s)", type(err).__name__)
        raise HTTPException(502, "Smart Metadata could not read this PDF. Please try again.") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/ai/translate")
async def ai_translate_endpoint(
    request: Request,
    file: UploadFile = File(...),
    target_language: str = Form("es"),
    user_id: str | None = Depends(current_user)
):
    _assert_expected_user_identity(request, user_id)
    if not translation_ai_available():
        raise HTTPException(503, "AI translation is unavailable because the Paperplane AI translation service is not configured or enabled.")
    if not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,8})?", target_language):
        raise HTTPException(422, "Choose a supported target language.")
    temp_dir = Path(tempfile.mkdtemp())
    translation_task: asyncio.Task | None = None
    defer_temp_cleanup = False
    try:
        temp_pdf = temp_dir / "translate_input.pdf"
        await save_pdf_upload_async(file, temp_pdf, user_id=user_id)
        enforce_ai_document_page_limit(temp_pdf)
        out_pdf = temp_dir / f"translated_{target_language}.pdf"
        translation_report: dict = {}
        translation_task = asyncio.create_task(asyncio.to_thread(
            ai_engine.translate_pdf_layout,
            temp_pdf,
            out_pdf,
            target_lang=target_language,
            report=translation_report,
        ))
        try:
            await asyncio.wait_for(asyncio.shield(translation_task), timeout=AI_TRANSLATION_REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            defer_temp_cleanup = True
            translation_task.add_done_callback(lambda _task: shutil.rmtree(temp_dir, ignore_errors=True))
            raise HTTPException(status_code=504, detail="The translation provider did not return a result before the request deadline. No translated PDF was created; retry later.", headers={"Retry-After": "5"}) from exc
        except asyncio.CancelledError:
            defer_temp_cleanup = True
            translation_task.add_done_callback(lambda _task: shutil.rmtree(temp_dir, ignore_errors=True))
            raise
        content = out_pdf.read_bytes()
        translate_headers = _studio_download_headers(file, f"translated_{target_language}")
        translate_headers.update({
            "X-Paperplane-Translation-Mode": translation_report.get("translation_status", "failed"),
            "X-Paperplane-Translated-Fraction": f"{translation_report.get('translated_fraction', 0):.8f}",
            "X-Paperplane-Translated-Block-Fraction": f"{translation_report.get('translated_block_fraction', 0):.8f}",
            "X-Paperplane-Translation-Warnings": str(len(translation_report.get("warnings", []))),
        })
        return StreamingResponse(
            io.BytesIO(content),
            media_type="application/pdf",
            headers=translate_headers,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="AI translation is not configured for this workspace.") from exc
    except RuntimeError as exc:
        status_code, detail, headers = translation_failure_response(exc)
        logging.getLogger("paperplane").warning("AI translation failed: %s", detail)
        raise HTTPException(status_code=status_code, detail=detail, headers=headers) from exc
    except Exception as exc:
        logging.getLogger("paperplane").error("AI translation failed unexpectedly (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Translation provider failed during document processing. Please retry later.", headers={"Retry-After": "5"}) from exc
    finally:
        if not defer_temp_cleanup:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _render_executive_brief_pdf(summary_text: str, title: str = "Executive Brief") -> bytes:
    """Render an Executive Brief into a multi-page Unicode PDF without WinAnsi fallback loss."""
    from html import escape as html_escape

    font_dir = Path(__file__).resolve().parent / "deploy" / "fonts"
    local_font = font_dir / "FreeSans.ttf"
    archive = fitz.Archive(str(font_dir)) if local_font.is_file() else None

    def inline_html(raw: str) -> str:
        escaped = html_escape(raw)
        escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
        return escaped

    blocks_html: list[str] = [
        f"<h1>{html_escape(title or 'Executive Brief')}</h1>",
        "<p class=\"subtitle\">Paperplane PDF · AI Document Intelligence Brief</p>",
    ]
    in_list = False
    for raw_line in summary_text.splitlines():
        line = raw_line.strip()
        if not line:
            if in_list:
                blocks_html.append("</ul>")
                in_list = False
            continue
        heading_match = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading_match:
            if in_list:
                blocks_html.append("</ul>")
                in_list = False
            level = min(4, max(2, len(heading_match.group(1))))
            blocks_html.append(f"<h{level}>{inline_html(heading_match.group(2))}</h{level}>")
            continue
        if re.match(r"^[-*•]\s+", line):
            if not in_list:
                blocks_html.append("<ul>")
                in_list = True
            bullet_text = inline_html(re.sub(r"^[-*•]\s+", "", line))
            blocks_html.append(f"<li>{bullet_text}</li>")
            continue
        if in_list:
            blocks_html.append("</ul>")
            in_list = False
        blocks_html.append(f"<p>{inline_html(line)}</p>")
    if in_list:
        blocks_html.append("</ul>")

    font_face_css = (
        "@font-face { font-family: 'PaperplaneBody'; src: url('FreeSans.ttf'); font-weight: normal; }"
        if local_font.is_file()
        else ""
    )
    css = (
        f"{font_face_css}"
        "body { font-family: 'PaperplaneBody', 'Noto Sans Devanagari', 'DejaVu Sans', sans-serif; "
        "font-size: 10.5pt; line-height: 1.48; color: #162124; margin: 0; }"
        "h1 { font-size: 18pt; margin: 0 0 4pt 0; color: #0f172a; }"
        ".subtitle { font-size: 9pt; color: #526266; margin: 0 0 14pt 0; border-bottom: 1pt solid #d9e2ec; padding-bottom: 6pt; }"
        "h2, h3 { font-size: 13pt; margin: 12pt 0 5pt 0; color: #0f172a; }"
        "h4 { font-size: 11pt; margin: 10pt 0 4pt 0; color: #1e3a4c; }"
        "p { margin: 0 0 6pt 0; }"
        "ul { margin: 2pt 0 8pt 14pt; padding-left: 10pt; }"
        "li { margin: 0 0 4pt 0; }"
    )
    html_doc = f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>{css}</style></head><body>{''.join(blocks_html)}</body></html>"
    story = fitz.Story(html=html_doc, archive=archive) if archive is not None else fitz.Story(html=html_doc)
    buffer = io.BytesIO()
    writer = fitz.DocumentWriter(buffer)
    mediabox = fitz.paper_rect("letter")
    where = mediabox + fitz.Rect(48, 48, -48, -48)
    more = True
    pages_rendered = 0
    while more and pages_rendered < 250:
        pages_rendered += 1
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device, None)
        writer.end_page()
    writer.close()
    return buffer.getvalue()


@app.post("/api/ai/summarize/pdf")
def ai_summarize_pdf_export(payload: dict = Body(default={})):
    """Export an Executive Brief directly as a formatted multi-page Unicode PDF."""
    summary = str(payload.get("summary") or "").strip()
    if not summary:
        raise HTTPException(422, "Executive brief text is required to generate a PDF.")
    if len(summary) > 512_000:
        raise HTTPException(413, "Executive brief exceeds the maximum export length.")
    raw_name = str(payload.get("filename") or "document_executive_brief.pdf").strip()
    clean_stem = re.sub(r'[^A-Za-z0-9._-]+', '_', Path(raw_name.replace("\\", "/")).stem).strip("._") or "executive_brief"
    out_name = clean_stem if clean_stem.endswith(".pdf") else f"{clean_stem}.pdf"
    title = str(payload.get("title") or clean_stem.replace("_", " ")).strip()[:140] or "Executive Brief"
    try:
        pdf_bytes_out = _render_executive_brief_pdf(summary, title=title)
    except Exception as err:
        logger.warning("Executive Brief PDF generation failed: %s", err)
        raise HTTPException(500, "Could not generate Executive Brief PDF.") from err
    return StreamingResponse(
        io.BytesIO(pdf_bytes_out),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )


def _studio_output_name(upload_or_name: UploadFile | str | None, suffix: str, ext: str = "pdf") -> str:
    raw_name = getattr(upload_or_name, "filename", upload_or_name)
    stem = _clean_output_stem(None, {"_original_filename": str(raw_name or "document.pdf")})
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "document"
    safe_suffix = re.sub(r"[^A-Za-z0-9_-]+", "_", suffix).strip("_-") or "output"
    return f"{safe_stem}_{safe_suffix}.{ext.lstrip('.')}"


def _studio_download_headers(upload_or_name: UploadFile | str | None, suffix: str, ext: str = "pdf") -> dict[str, str]:
    filename = _studio_output_name(upload_or_name, suffix, ext=ext)
    return {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Access-Control-Expose-Headers": "Content-Disposition",
    }


@app.get("/api/ai/capabilities", tags=["AI Intelligence"])
def ai_capabilities(probe: bool = False):
    """Expose AI readiness plus non-secret active provider/model labels without leaking credentials."""
    runtime_cfg = ai_engine._runtime_ai_config()
    active_provider = str(runtime_cfg.get("provider") or "").strip() or None
    active_model = str(runtime_cfg.get("model") or "").strip() or None
    fallback_cfg = runtime_cfg.get("fallback") if isinstance(runtime_cfg.get("fallback"), dict) else {}
    fallback_provider = str(fallback_cfg.get("provider") or "").strip() or None
    fallback_model = str(fallback_cfg.get("model") or "").strip() or None

    if ai_engine.AI_KILL_SWITCH:
        return {
            "executive_brief_available": False,
            "reason": "ai_service_disabled",
        }
    available = bool(ai_engine._current_bluesminds_api_key()) or bool(runtime_cfg.get("api_key"))
    if not available:
        return {
            "executive_brief_available": False,
            "reason": "ai_service_not_configured",
        }
    if runtime_cfg.get("configuration_error"):
        return {
            "executive_brief_available": False,
            "reason": "ai_service_misconfigured",
            "provider": active_provider,
            "model": active_model,
        }
    if ai_engine.is_non_general_chat_model(active_model):
        return {
            "executive_brief_available": False,
            "reason": "ai_service_unsuitable_target",
            "provider": active_provider,
            "model": active_model,
        }
    if probe:
        health = ai_engine.test_bluesminds_connectivity()
        if health.get("status") not in ("connected", "inference_succeeded"):
            return {
                "executive_brief_available": False,
                "reason": "ai_upstream_unreachable",
                "provider": active_provider,
                "model": active_model,
            }
    payload = {
        "executive_brief_available": True,
        "reason": None,
        "provider": active_provider,
        "model": active_model,
    }
    if fallback_provider and fallback_model:
        payload["fallback_provider"] = fallback_provider
        payload["fallback_model"] = fallback_model
    return payload


@app.get("/api/ai/test-connection", tags=["AI Intelligence"])
@app.post("/api/ai/test-connection", tags=["AI Intelligence"])
def general_ai_test_connection():
    """
    Public connection test endpoint for UI and workspace callers.
    Safely checks the configured AI service without leaking secrets.
    """
    result = ai_engine.test_bluesminds_connectivity()
    status = result.get("status")
    if status in ("connected", "inference_succeeded"):
        return {
            "status": "connected",
            "message": "Short AI connection check passed. Full PDF workflows can still fail or time out.",
            "fallback_active": bool(result.get("fallback_active")),
        }
    if status == "configuration_missing":
        return {"status": status, "message": "AI provider is not configured", "fallback_active": False}
    http_status = result.get("http_status")
    error_label = f" (HTTP {int(http_status)})" if isinstance(http_status, int) else ""
    return {
        "status": "connection_error",
        "message": f"AI connection failed{error_label}. Check the configured AI service and try again.",
        "fallback_active": False,
    }


@app.post("/api/pdf/annotate")
async def pdf_annotate_endpoint(
    file: UploadFile = File(...),
    annotations: str = Form("[]"),
    user_id: str | None = Depends(current_user)
):
    temp_dir = Path(tempfile.mkdtemp())
    try:
        temp_pdf = temp_dir / "annot_input.pdf"
        save_pdf_upload(file, temp_pdf, user_id=user_id)
        out_pdf = temp_dir / "annotated.pdf"
        parsed = json.loads(annotations)
        converters.annotate_pdf(temp_pdf, out_pdf, annotations=parsed)
        content = out_pdf.read_bytes()
        return StreamingResponse(
            io.BytesIO(content),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "annotated"),
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)



# ----------------------------------------------------------------------
# Phase 2: Studio Editor Backend Endpoints
# ----------------------------------------------------------------------

def _prepare_studio_input_pdf(
    source: Path, password: str, temp_dir: Path
) -> tuple[Path, bool, int]:
    """Authenticate an encrypted Studio PDF with the viewer password into an unlocked work copy."""
    doc = fitz.open(str(source))
    try:
        if not doc.is_encrypted and not doc.needs_pass:
            return source, False, int(doc.permissions)
        clean_pw = password or ""
        needs_open_pw = bool(doc.needs_pass)
        if needs_open_pw:
            if not clean_pw or doc.authenticate(clean_pw) == 0:
                raise HTTPException(
                    400,
                    "This PDF is password-protected. Enter its open password in Studio before modifying it.",
                )
        elif doc.authenticate("") == 0 and clean_pw:
            doc.authenticate(clean_pw)
        perms = int(doc.permissions)
        unlocked_path = temp_dir / "studio_unlocked_work.pdf"
        unlocked_path.write_bytes(doc.tobytes(encryption=fitz.PDF_ENCRYPT_NONE, garbage=0, deflate=False))
        return unlocked_path, needs_open_pw, perms
    finally:
        doc.close()


def _reencrypt_studio_output_if_needed(
    output: Path, password: str, perms: int
) -> None:
    """Preserve AES-256 open protection after a Studio mutation when the source PDF was locked."""
    if not password or not output.exists():
        return
    doc = fitz.open(str(output))
    try:
        protected_bytes = doc.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw=password,
            owner_pw=password,
            permissions=perms,
            deflate=True,
        )
    finally:
        doc.close()
    output.write_bytes(protected_bytes)


def _studio_error_json(status_code: int, message: str, retry_hint: str) -> JSONResponse:
    """Return a structured Studio JSON error with both error and detail fields."""
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": False,
            "error": message,
            "retry_hint": retry_hint,
            "detail": message,
        },
    )


@app.post("/api/studio/apply-edits")
def studio_apply_edits(
    file: UploadFile = File(...),
    edits: str = Form("[]"),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Bake all editor annotations/objects (text overlays, images, shapes,
    freehand strokes, signature marks) into a real PDF using PyMuPDF.

    edits: JSON array of EditorObject records (see Phase 2 editor.js schema).
    Each object contains: type, page (1-based), docX, docY, docW, docH,
    and type-specific payload (text content, imageData base64, stroke points, etc.)

    Returns: the modified PDF as a streaming response.

    IMPORTANT: Text objects are inserted as PDF text overlays (NOT
    in-place modification of existing PDF content). This is clearly
    labelled in the UI as "Text Overlay". True in-content editing of
    existing PDF text is not supported by this stack safely.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        # Save upload
        in_path = temp_dir / "input.pdf"
        save_pdf_upload(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = _prepare_studio_input_pdf(in_path, password, temp_dir)

        # Parse edit objects
        try:
            edit_list = json.loads(edits or "[]")
        except json.JSONDecodeError as e:
            raise HTTPException(400, f"Invalid edits JSON: {e}")

        if not isinstance(edit_list, list):
            raise HTTPException(400, "edits must be a JSON array.")

        out_path = temp_dir / "edited.pdf"
        converters.apply_editor_annotations(work_in_path, out_path, edit_list)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return FileResponse(
            out_path, media_type="application/pdf", filename=_studio_output_name(file, "edited"),
            background=BackgroundTask(shutil.rmtree, temp_dir, ignore_errors=True),
        )
    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as err:
        shutil.rmtree(temp_dir, ignore_errors=True)
        logger.warning("Studio export failed (%s)", type(err).__name__)
        raise HTTPException(500, "Unable to export this PDF. Reopen the file and try again.") from err


@app.post("/api/studio/page/insert")
async def studio_page_insert(
    file: UploadFile = File(...),
    after_page: int = Form(0),   # 1-based; 0 = prepend before page 1
    width: float = Form(595),
    height: float = Form(842),
    orientation: str = Form("portrait"),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Insert a blank page into the PDF after the specified page number.
    Configurable width, height, and orientation.
    after_page=0 inserts before the first page.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        doc = fitz.open(str(work_in_path))
        total = len(doc)

        insert_at = max(0, min(after_page, total))  # clamp
        target_w = float(width)
        target_h = float(height)
        if orientation.lower() == "landscape" and target_w < target_h:
            target_w, target_h = target_h, target_w
        elif orientation.lower() == "portrait" and target_w > target_h:
            target_w, target_h = target_h, target_w

        doc.insert_page(insert_at, width=target_w, height=target_h)

        out_path = temp_dir / "with_page.pdf"
        doc.save(str(out_path), garbage=4, deflate=True)
        doc.close()
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "with_page"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Page insert failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/page/delete")
async def studio_page_delete(
    file: UploadFile = File(...),
    page_number: int | None = Form(None),   # 1-based (single page)
    pages: str | None = Form(None),         # JSON array of 1-based pages
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Delete one or more pages from the PDF.
    Refuses if attempting to delete all pages.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        doc = fitz.open(str(work_in_path))
        total = len(doc)

        to_delete = []
        if pages:
            try:
                parsed = json.loads(pages)
                if isinstance(parsed, list):
                    to_delete = [int(p) for p in parsed]
            except Exception as e:
                raise HTTPException(400, f"Invalid pages JSON: {e}")
        elif page_number is not None:
            to_delete = [int(page_number)]
        else:
            raise HTTPException(400, "Must provide page_number or pages.")

        to_delete_set = set(to_delete)
        if total <= 1:
            raise HTTPException(400, "Cannot delete the only page in the document.")
        if len(to_delete_set) >= total:
            raise HTTPException(400, "Cannot delete all pages in the document.")

        for p in to_delete_set:
            if p < 1 or p > total:
                raise HTTPException(400, f"Page {p} is out of range (1–{total}).")

        # Delete from highest to lowest index so subsequent indices do not shift
        for p in sorted(to_delete_set, reverse=True):
            doc.delete_page(p - 1)

        out_path = temp_dir / "deleted_page.pdf"
        # A one-page delete already rewrites the page tree. Skipping full stream
        # re-deflation alongside level-1 garbage collection keeps Studio page
        # deletion fast on large multi-page PDFs while keeping output valid.
        doc.save(str(out_path), garbage=1, deflate=False)
        doc.close()
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "deleted_page"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Page delete failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/page/duplicate")
async def studio_page_duplicate(
    file: UploadFile = File(...),
    page_number: int | None = Form(None),   # 1-based (single page)
    pages: str | None = Form(None),         # JSON array of 1-based pages
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Duplicate one or more pages and insert copies immediately after each original.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        doc = fitz.open(str(work_in_path))
        total = len(doc)

        to_dup = []
        if pages:
            try:
                parsed = json.loads(pages)
                if isinstance(parsed, list):
                    to_dup = [int(p) for p in parsed]
            except Exception as e:
                raise HTTPException(400, f"Invalid pages JSON: {e}")
        elif page_number is not None:
            to_dup = [int(page_number)]
        else:
            raise HTTPException(400, "Must provide page_number or pages.")

        for p in to_dup:
            if p < 1 or p > total:
                raise HTTPException(400, f"Page {p} out of range.")

        src_doc = fitz.open(str(work_in_path))
        # Duplicate from highest to lowest index to maintain stable insertion relative to original
        for p in sorted(to_dup, reverse=True):
            doc.insert_pdf(src_doc, from_page=p - 1, to_page=p - 1, start_at=p)
        src_doc.close()

        out_path = temp_dir / "duplicated.pdf"
        doc.save(str(out_path), garbage=4, deflate=True)
        doc.close()
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "duplicated"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Page duplicate failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# ----------------------------------------------------------------------
# Phase 3: Page Organizer, Reorder, Rotate, Crop, Resize, Extract, Split, Import
# ----------------------------------------------------------------------

@app.post("/api/studio/pages/reorder")
def studio_pages_reorder(
    file: UploadFile = File(...),
    order: str = Form(...),  # JSON array of page indices
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Reorder pages in a PDF document in-place.
    order: JSON array of 0-based or 1-based page indices representing desired new order.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        save_pdf_upload(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = _prepare_studio_input_pdf(in_path, password, temp_dir)

        try:
            order_list = json.loads(order)
            if not isinstance(order_list, list):
                raise ValueError("order must be a JSON array.")
            order_list = [int(x) for x in order_list]
        except Exception as e:
            raise HTTPException(400, f"Invalid order parameter: {e}")

        doc = fitz.open(str(work_in_path))
        total = len(doc)
        doc.close()

        if len(order_list) == 0:
            raise HTTPException(400, "Page order list cannot be empty.")

        # Detect 1-based vs 0-based list
        min_val = min(order_list)
        max_val = max(order_list)
        if min_val >= 1 and max_val == total and len(order_list) == total:
            # Convert 1-based to 0-based
            order_list = [x - 1 for x in order_list]
        elif max_val >= total or min_val < 0:
            raise HTTPException(400, f"Page indices outside range 0..{total - 1}.")

        out_path = temp_dir / "reordered.pdf"
        converters.reorder_pdf_pages(work_in_path, out_path, order_list)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return FileResponse(
            out_path, media_type="application/pdf", filename=_studio_output_name(file, "reordered"),
            background=BackgroundTask(shutil.rmtree, temp_dir, ignore_errors=True),
        )
    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as err:
        shutil.rmtree(temp_dir, ignore_errors=True)
        logger.warning("Studio reorder failed (%s)", type(err).__name__)
        raise HTTPException(500, "Unable to reorder this PDF. Reopen the file and try again.") from err


@app.post("/api/studio/pages/rotate")
async def studio_pages_rotate(
    file: UploadFile = File(...),
    pages: str = Form("all"),       # "all" or JSON array of 1-based pages
    degrees: int = Form(90),        # degrees e.g. 90, 180, 270, -90
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Rotate specified pages or all pages by given degrees (+90, -90, 180, 270).
    Persists rotation directly to PDF page geometry.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        pages_parsed: list[int] | str = "all"
        if pages != "all":
            try:
                pages_parsed = json.loads(pages)
                if not isinstance(pages_parsed, list):
                    pages_parsed = [int(pages)]
                else:
                    pages_parsed = [int(x) for x in pages_parsed]
            except Exception:
                # Handle comma-separated string e.g. "1,2,3"
                try:
                    pages_parsed = [int(x.strip()) for x in pages.split(",") if x.strip()]
                except Exception as e:
                    raise HTTPException(400, f"Invalid pages format: {e}")

        out_path = temp_dir / "rotated.pdf"
        await asyncio.to_thread(converters.rotate_pdf_pages, work_in_path, out_path, pages_parsed, degrees)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "rotated"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Page rotate failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/pages/crop")
async def studio_pages_crop(
    file: UploadFile = File(...),
    pages: str = Form("all"),       # "all" or JSON array of 1-based pages
    box: str = Form(...),           # JSON object {x, y, width, height} or [x0, y0, x1, y1]
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Apply crop box in 72 DPI PDF user points to specified pages.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        pages_parsed: list[int] | str = "all"
        if pages != "all":
            try:
                pages_parsed = json.loads(pages)
                if not isinstance(pages_parsed, list):
                    pages_parsed = [int(pages)]
                else:
                    pages_parsed = [int(x) for x in pages_parsed]
            except Exception:
                try:
                    pages_parsed = [int(x.strip()) for x in pages.split(",") if x.strip()]
                except Exception as e:
                    raise HTTPException(400, f"Invalid pages format: {e}")

        try:
            box_data = json.loads(box)
        except Exception as e:
            raise HTTPException(400, f"Invalid box JSON: {e}")

        out_path = temp_dir / "cropped.pdf"
        await asyncio.to_thread(converters.crop_pdf_pages, work_in_path, out_path, pages_parsed, box_data)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "cropped"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Page crop failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/pages/resize")
async def studio_pages_resize(
    file: UploadFile = File(...),
    pages: str = Form("all"),       # "all" or JSON array of 1-based pages
    target_w: float = Form(...),     # Width in points
    target_h: float = Form(...),     # Height in points
    mode: str = Form("scale"),       # 'scale', 'center', or 'crop'
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Resize specified pages to target dimensions (pt).
    mode: 'scale' (proportional vector fit), 'center' (centered), 'crop' (mediabox adjustment).
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        pages_parsed: list[int] | str = "all"
        if pages != "all":
            try:
                pages_parsed = json.loads(pages)
                if not isinstance(pages_parsed, list):
                    pages_parsed = [int(pages)]
                else:
                    pages_parsed = [int(x) for x in pages_parsed]
            except Exception:
                try:
                    pages_parsed = [int(x.strip()) for x in pages.split(",") if x.strip()]
                except Exception as e:
                    raise HTTPException(400, f"Invalid pages format: {e}")

        out_path = temp_dir / "resized.pdf"
        await asyncio.to_thread(
            converters.resize_pdf_pages, work_in_path, out_path, pages_parsed, float(target_w), float(target_h), mode
        )
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "resized"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Page resize failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/pages/extract")
async def studio_pages_extract(
    file: UploadFile = File(...),
    pages: str = Form(...),  # JSON array of 1-based page numbers in desired sequence
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Extract a subset of pages into a new PDF document.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, _was_encrypted, _orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        try:
            pages_list = json.loads(pages)
            if not isinstance(pages_list, list):
                pages_list = [int(pages)]
            else:
                pages_list = [int(x) for x in pages_list]
        except Exception:
            try:
                pages_list = [int(x.strip()) for x in pages.split(",") if x.strip()]
            except Exception as e:
                raise HTTPException(400, f"Invalid pages format: {e}")

        if not pages_list:
            raise HTTPException(400, "No pages specified for extraction.")

        out_path = temp_dir / "extracted.pdf"
        await asyncio.to_thread(converters.extract_pdf_pages, work_in_path, out_path, pages_list)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "extracted"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Page extract failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/pages/import")
async def studio_pages_import(
    base_file: UploadFile = File(...),
    import_file: UploadFile = File(...),
    pages: str = Form("[]"),                # JSON list of 1-based page numbers or empty for all
    insert_after_page: int = Form(0),        # 0 = beginning, N = after page N
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Cross-document page import: import selected pages from import_file into base_file.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        base_path = temp_dir / "base.pdf"
        await save_pdf_upload_async(base_file, base_path, user_id=user_id)
        work_base_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, base_path, password, temp_dir
        )

        import_path = temp_dir / "import.pdf"
        await save_pdf_upload_async(import_file, import_path, user_id=user_id)

        pages_list: list[int] | None = None
        if pages and pages != "[]":
            try:
                parsed = json.loads(pages)
                if isinstance(parsed, list) and len(parsed) > 0:
                    pages_list = [int(x) for x in parsed]
            except Exception:
                try:
                    pages_list = [int(x.strip()) for x in pages.split(",") if x.strip()]
                except Exception as e:
                    raise HTTPException(400, f"Invalid pages parameter: {e}")

        out_path = temp_dir / "imported.pdf"
        await asyncio.to_thread(
            converters.import_pdf_pages, work_base_path, import_path, out_path, pages_list, insert_after_page
        )
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(base_file, "imported"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Cross-document page import failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/documents/merge")
async def studio_documents_merge(
    files: list[UploadFile] = File(...),
    order: str = Form("[]"),  # Optional JSON list of filename strings or indices
    user_id: str | None = Depends(current_user)
):
    """
    Merge multiple PDF files into one unified document with specified ordering.
    """
    if len(files) < 2:
        raise HTTPException(400, "At least two PDF files are required for merging.")

    temp_dir = Path(tempfile.mkdtemp())
    try:
        saved_paths: dict[str, Path] = {}
        path_list: list[Path] = []

        for idx, f in enumerate(files):
            p = temp_dir / f"doc_{idx}_{f.filename}"
            save_pdf_upload(f, p, user_id=user_id)
            saved_paths[f.filename] = p
            path_list.append(p)

        # Apply ordering if provided
        final_sources: list[Path] = []
        if order and order != "[]":
            try:
                order_spec = json.loads(order)
                if isinstance(order_spec, list) and len(order_spec) > 0:
                    for item in order_spec:
                        if isinstance(item, int) and 0 <= item < len(path_list):
                            final_sources.append(path_list[item])
                        elif isinstance(item, str) and item in saved_paths:
                            final_sources.append(saved_paths[item])
            except Exception:
                final_sources = path_list
        if not final_sources:
            final_sources = path_list

        out_name = _studio_output_name(files[0] if files else "document.pdf", "merged")
        out_path = temp_dir / out_name
        converters.merge_pdf_documents(final_sources, out_path)

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(files[0] if files else "document.pdf", "merged")
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Document merge failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/documents/split")
async def studio_documents_split(
    file: UploadFile = File(...),
    mode: str = Form(...),   # 'ranges' or 'every_n'
    param: str = Form(...),  # e.g. "1-2, 3-5" or "2"
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Split a PDF by page ranges or every N pages.
    Returns standalone PDF if 1 part produced, or a ZIP archive containing all parts if multiple.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        split_dir = temp_dir / "split_output"
        try:
            created_files = await asyncio.to_thread(
                converters.split_pdf_document, work_in_path, split_dir, mode, param
            )
        except ValueError as err:
            raise HTTPException(400, str(err)) from err

        if not created_files:
            raise HTTPException(400, "No files generated from split operation.")

        if was_encrypted:
            for part_path in created_files:
                _reencrypt_studio_output_if_needed(part_path, password, orig_perms)

        if len(created_files) == 1:
            return StreamingResponse(
                io.BytesIO(created_files[0].read_bytes()),
                media_type="application/pdf",
                headers=_studio_download_headers(file, "split"),
            )

        # Multiple files: package into a ZIP archive
        zip_path = temp_dir / "split_documents.zip"
        with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
            for f in created_files:
                zf.write(str(f), arcname=f.name)

        return StreamingResponse(
            io.BytesIO(zip_path.read_bytes()),
            media_type="application/zip",
            headers=_studio_download_headers(file, "split", ext="zip"),
        )
    except ValueError as err:
        raise HTTPException(400, str(err)) from err
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Split document failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/pages/metadata")
async def studio_pages_metadata(
    file: UploadFile = File(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Retrieve structural metadata per page: dimensions, rotation, orientation, and logical labels.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, _was_encrypted, _orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        data = await asyncio.to_thread(converters.get_pdf_metadata_pages, work_in_path)
        return JSONResponse({"ok": True, "data": data})
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Failed to extract page metadata: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# =============================================================================
# Phase 4 Studio Endpoints: Compression, Repair & OCR
# =============================================================================

@app.get("/api/studio/ocr/languages")
def studio_ocr_languages():
    """Returns list of genuinely installed OCR language models found in tessdata/."""
    langs = converters.get_installed_ocr_languages()
    return JSONResponse({"ok": True, "languages": langs})


@app.post("/api/studio/ocr")
async def studio_ocr(
    file: UploadFile = File(...),
    language: str = Form("eng"),
    pages: str = Form("all"),       # "all" or JSON list of 1-based page numbers
    mode: str = Form("scanned_only"),  # "scanned_only" | "all" | "selected"
    dpi: int = Form(150),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Performs genuine OCR and adds a searchable text layer to the PDF.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        pages_parsed: list[int] | str = "all"
        if pages != "all":
            try:
                pages_parsed = json.loads(pages)
                if not isinstance(pages_parsed, list):
                    pages_parsed = [int(pages)]
                else:
                    pages_parsed = [int(x) for x in pages_parsed]
            except Exception:
                try:
                    pages_parsed = [int(x.strip()) for x in pages.split(",") if x.strip()]
                except Exception as e:
                    raise HTTPException(400, f"Invalid pages format: {e}")

        out_path = temp_dir / "ocr_result.pdf"
        with fitz.open(str(work_in_path)) as ocr_probe_doc:
            ocr_page_total = max(1, len(ocr_probe_doc))
        scaled_ocr_timeout = (
            OCR_TIMEOUT_SECONDS
            if OCR_TIMEOUT_SECONDS < 10.0
            else max(OCR_TIMEOUT_SECONDS, min(600.0, 30.0 + ocr_page_total * 5.0))
        )
        report = await asyncio.to_thread(
            run_converter_with_timeout,
            converters.ocr_pdf,
            work_in_path, out_path,
            language=language,
            pages=pages_parsed,
            mode=mode,
            dpi=dpi,
            timeout_seconds=scaled_ocr_timeout,
            tool_name="ocr",
            source_path=work_in_path,
            output_path=out_path,
            retry_hint="Try running OCR on a smaller page selection or reducing the DPI setting."
        )
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        headers = {
            **_studio_download_headers(file, "ocr_searchable"),
            "X-Pages-Processed": str(report["pages_processed"]),
            "X-Pages-OCRed": str(report["pages_ocrd"]),
            "X-Already-Searchable": str(report["pages_already_searchable"]),
            "X-Pages-Failed": str(report["pages_failed"]),
            "X-Language": report["language"],
            "X-Extracted-Chars": str(report["extracted_chars"]),
            "X-Elapsed-Seconds": str(report["elapsed_seconds"]),
            "X-Original-Size": str(report["original_size"]),
            "X-Output-Size": str(report["output_size"]),
            "Access-Control-Expose-Headers": "X-Pages-Processed, X-Pages-OCRed, X-Already-Searchable, X-Pages-Failed, X-Language, X-Extracted-Chars, X-Elapsed-Seconds, X-Original-Size, X-Output-Size"
        }

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=headers
        )
    except HTTPException as he:
        if he.status_code == 400:
            return _studio_error_json(400, str(he.detail), "Please verify file format and security restrictions.")
        raise
    except TimeoutError as te:
        return JSONResponse(
            status_code=504,
            content={
                "ok": False,
                "error": str(te),
                "retry_hint": "Try running OCR on a smaller page selection or reducing the DPI setting.",
                "detail": str(te)
            }
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": str(ve),
                "retry_hint": "Please verify OCR language models and PDF validity.",
                "detail": str(ve)
            }
        )
    except Exception as err:
        logger.error("Studio OCR processing failed: %s", err)
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": f"OCR processing failed: {err}",
                "retry_hint": "Please try again with a smaller file or standard DPI.",
                "detail": f"OCR processing failed: {err}"
            }
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/compress/analyze")
async def studio_compress_analyze(
    file: UploadFile = File(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Analyzes PDF structure and returns compression potential report.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, _was_encrypted, _orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        report = await asyncio.to_thread(converters.analyze_pdf_compression, work_in_path)
        return JSONResponse({"ok": True, "analysis": report})
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Compression analysis failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/compress")
async def studio_compress(
    file: UploadFile = File(...),
    preset: str = Form("balanced"),
    target_size_kb: int | None = Form(None),
    quality: int = Form(65),
    max_dpi: int = Form(150),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Compresses PDF using chosen preset ('extreme', 'high', 'balanced', 'high_quality', 'lossless')
    or target size in KB.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        target_bytes = int(target_size_kb) * 1024 if target_size_kb and target_size_kb > 0 else None
        out_path = temp_dir / "compressed.pdf"

        report = await asyncio.to_thread(
            run_converter_with_timeout,
            converters.compress_pdf,
            work_in_path, out_path,
            quality=quality, max_dpi=max_dpi,
            preset=preset, target_size_bytes=target_bytes,
            timeout_seconds=COMPRESS_TIMEOUT_SECONDS,
            tool_name="compress",
            source_path=work_in_path,
            output_path=out_path,
            retry_hint="Try selecting a lower resolution preset or splitting the document."
        )
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        headers = {
            **_studio_download_headers(file, "compressed"),
            "X-Original-Size": str(report["original_size"]),
            "X-Output-Size": str(report["output_size"]),
            "X-Saved-Bytes": str(report["saved_bytes"]),
            "X-Percent-Saved": str(report["percent_saved"]),
            "X-Preset-Used": str(report["preset_used"]),
            "X-Target-Achieved": "true" if report.get("target_achieved", True) else "false",
            "X-Compression-Note": report.get("note") or "",
            "Access-Control-Expose-Headers": "X-Original-Size, X-Output-Size, X-Saved-Bytes, X-Percent-Saved, X-Preset-Used, X-Target-Achieved, X-Compression-Note"
        }

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=headers
        )
    except HTTPException as he:
        if he.status_code == 400:
            return _studio_error_json(400, str(he.detail), "Please verify file format and security restrictions.")
        raise
    except TimeoutError as te:
        return JSONResponse(
            status_code=504,
            content={
                "ok": False,
                "error": str(te),
                "retry_hint": "Try selecting a lower resolution preset or splitting the document.",
                "detail": str(te)
            }
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": str(ve),
                "retry_hint": "Please verify file format and security restrictions.",
                "detail": str(ve)
            }
        )
    except Exception as err:
        logger.error("Studio compression failed: %s", err)
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": f"Compression failed: {err}",
                "retry_hint": "Please try again or select a different preset.",
                "detail": f"Compression failed: {err}"
            }
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/repair")
async def studio_repair(
    file: UploadFile = File(...),
    mode: str = Form("automatic"),  # 'automatic' | 'advanced' | 'validate_only'
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    Validates or repairs corrupted, malformed, or truncated PDFs.
    """
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        save_upload_spooled(file, in_path, max_bytes=upload_limit_bytes_for_user(user_id))
        work_in_path, was_encrypted, orig_perms = in_path, False, 0
        try:
            work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
                _prepare_studio_input_pdf, in_path, password, temp_dir
            )
        except HTTPException:
            raise
        except Exception:
            work_in_path, was_encrypted, orig_perms = in_path, False, 0

        out_path = temp_dir / "repaired.pdf"
        try:
            report = await asyncio.to_thread(
                converters.repair_pdf_advanced, work_in_path, out_path, mode=mode
            )
        except ValueError as ve:
            raise HTTPException(422, str(ve)) from ve

        if mode == "validate_only":
            return JSONResponse({"ok": True, "report": report})
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)

        headers = {
            **_studio_download_headers(file, "repaired"),
            "X-Repair-Valid": str(report["valid"]),
            "X-Recovered-Pages": str(report["recovered_pages"]),
            "X-Unrecoverable-Pages": str(report["unrecoverable_pages"]),
            "Access-Control-Expose-Headers": "X-Repair-Valid, X-Recovered-Pages, X-Unrecoverable-Pages"
        }

        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=headers
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Repair failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# ----------------------------------------------------------------------
# Phase 5 Studio Conversion Endpoints
# ----------------------------------------------------------------------

@app.get("/api/studio/conversions/capabilities")
def studio_conversion_capabilities():
    """Returns dynamic conversion capabilities and detected local engines."""
    return JSONResponse(converters.get_conversion_capabilities())


_STUDIO_TO_PDF_CONVERTERS = {
    ".docx": converters.word_to_pdf,
    ".doc": converters.word_to_pdf,
    ".xlsx": converters.excel_to_pdf,
    ".xls": converters.excel_to_pdf,
    ".pptx": converters.powerpoint_to_pdf,
    ".ppt": converters.powerpoint_to_pdf,
    ".md": converters.markdown_to_pdf,
    ".markdown": converters.markdown_to_pdf,
    ".txt": converters.text_to_pdf,
}


def _run_studio_conversion_sync(
    in_path: Path,
    in_suffix: str,
    out_path: Path,
    fmt: str,
    opts: dict[str, Any],
) -> tuple[Path, str, dict[str, Any], bytes]:
    """Execute synchronous Studio file conversion cleanly outside the async event loop."""
    if fmt == "pdf":
        if in_suffix in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif"):
            converters.images_to_pdf(
                [in_path], out_path,
                page_size=opts.get("page_size", "a4"),
                orientation=opts.get("orientation", "auto"),
                margin_pt=float(opts.get("margin", 0.0)),
                fit_mode=opts.get("fit_mode", "fit"),
            )
        elif in_suffix in (".html", ".htm"):
            converters.html_to_pdf(in_path.read_text(encoding="utf-8", errors="replace"), out_path, is_url=False)
        elif in_suffix in _STUDIO_TO_PDF_CONVERTERS:
            _STUDIO_TO_PDF_CONVERTERS[in_suffix](in_path, out_path)
        else:
            raise HTTPException(400, f"Unsupported source format '{in_suffix}' for PDF conversion.")
    elif fmt in ("docx", "word"):
        converters.pdf_to_word(in_path, out_path, pages=opts.get("pages", "all"))
    elif fmt in ("xlsx", "excel"):
        converters.pdf_to_excel(in_path, out_path, pages=opts.get("pages", "all"))
    elif fmt in ("pptx", "powerpoint"):
        converters.pdf_to_powerpoint(in_path, out_path, pages=opts.get("pages", "all"), mode=opts.get("mode", "visual"))
    elif fmt in ("jpg", "jpeg", "png", "webp"):
        dpi = int(opts.get("dpi", 150))
        quality = int(opts.get("quality", 85))
        out_path = converters.pdf_to_images(in_path, out_path, fmt=fmt, dpi=dpi, pages=opts.get("pages", "all"), quality=quality)
    elif fmt in ("txt", "text"):
        converters.pdf_to_text(in_path, out_path, pages=opts.get("pages", "all"))
    elif fmt in ("md", "markdown"):
        converters.pdf_to_markdown(in_path, out_path, pages=opts.get("pages", "all"))
    elif fmt == "html":
        converters.pdf_to_html(in_path, out_path, pages=opts.get("pages", "all"))
    elif fmt == "pdfa":
        converters.pdf_to_pdfa(in_path, out_path, conformance=str(opts.get("conformance") or "1b"))
        fmt = "pdf"
    else:
        raise HTTPException(400, f"Unsupported conversion target format: '{fmt}'.")

    val_report = converters.validate_conversion_output(out_path, expected_format=out_path.suffix.lstrip("."))
    return out_path, fmt, val_report, out_path.read_bytes()


def _run_images_to_pdf_sync(
    saved_paths: list[Path],
    out_pdf: Path,
    page_size: str,
    orientation: str,
    margin: float,
    fit_mode: str,
) -> tuple[dict[str, Any], bytes]:
    """Execute batch image-to-PDF conversion and output read outside the async event loop."""
    converters.images_to_pdf(
        saved_paths, out_pdf,
        page_size=page_size,
        orientation=orientation,
        margin_pt=margin,
        fit_mode=fit_mode,
    )
    val_report = converters.validate_conversion_output(out_pdf, "pdf")
    return val_report, out_pdf.read_bytes()


@app.post("/api/studio/convert")
@app.post("/api/conversions")
async def studio_convert(
    file: UploadFile = File(None),
    target_format: str = Form(...),
    options: str = Form("{}"),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """
    High-fidelity studio conversion endpoint.
    Converts source document into target format with validation and real progress.
    """
    if not file:
        raise HTTPException(400, "A source file is required for conversion.")

    fmt = target_format.lower().strip().lstrip(".")
    opts = parse_options(options)

    MEDIA_TYPES = {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
        "zip": "application/zip",
        "txt": "text/plain; charset=utf-8",
        "md": "text/markdown; charset=utf-8",
        "html": "text/html; charset=utf-8",
    }

    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_stem = Path(file.filename or "document").stem
        in_suffix = Path(file.filename or "document.pdf").suffix.lower()
        in_path = temp_dir / f"input{in_suffix}"
        await save_upload_spooled_async(file, in_path, max_bytes=upload_limit_bytes_for_user(user_id))
        if in_suffix == ".pdf" and fmt != "pdf":
            in_path, _was_encrypted, _orig_perms = await asyncio.to_thread(
                _prepare_studio_input_pdf, in_path, password, temp_dir
            )

        out_ext = f".{fmt}" if fmt != "zip" else ".zip"
        out_path = temp_dir / f"{in_stem}_converted{out_ext}"

        start_t = time.time()
        out_path, fmt, val_report, content_bytes = await asyncio.to_thread(
            _run_studio_conversion_sync, in_path, in_suffix, out_path, fmt, opts
        )
        elapsed = round(time.time() - start_t, 2)

        media_type = MEDIA_TYPES.get(out_path.suffix.lstrip("."), "application/octet-stream")
        download_name = f"{in_stem}_{fmt}{out_path.suffix}"

        headers = {
            "Content-Disposition": f'attachment; filename="{download_name}"',
            "X-Conversion-Format": fmt,
            "X-Conversion-Time": str(elapsed),
            "X-Conversion-Valid": str(val_report["valid"]),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Conversion-Format, X-Conversion-Time, X-Conversion-Valid"
        }

        return StreamingResponse(
            io.BytesIO(content_bytes),
            media_type=media_type,
            headers=headers
        )
    except HTTPException:
        raise
    except ValueError as ve:
        raise HTTPException(422, str(ve)) from ve
    except Exception as err:
        raise HTTPException(500, f"Conversion failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/convert/images-to-pdf")
async def studio_images_to_pdf(
    files: list[UploadFile] = File(...),
    page_size: str = Form("a4"),
    orientation: str = Form("auto"),
    margin: float = Form(0.0),
    fit_mode: str = Form("fit"),
    user_id: str | None = Depends(current_user)
):
    """Batch converts multiple uploaded images into a clean, unified PDF with customizable layout."""
    if not files:
        raise HTTPException(400, "No image files provided.")

    temp_dir = Path(tempfile.mkdtemp())
    try:
        saved_paths = []
        for idx, upload in enumerate(files):
            ext = Path(upload.filename or f"img_{idx}.jpg").suffix.lower()
            if ext not in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif"):
                ext = ".jpg"
            img_p = temp_dir / f"img_{idx:03d}{ext}"
            size = await save_upload_spooled_async(upload, img_p, max_bytes=upload_limit_bytes_for_user(user_id))
            if size == 0:
                img_p.unlink(missing_ok=True)
                continue
            saved_paths.append(img_p)

        if not saved_paths:
            raise HTTPException(400, "All uploaded image files were empty.")

        out_pdf = temp_dir / "images_combined.pdf"
        val_report, pdf_bytes = await asyncio.to_thread(
            _run_images_to_pdf_sync,
            saved_paths,
            out_pdf,
            page_size,
            orientation,
            margin,
            fit_mode,
        )

        headers = {
            **_studio_download_headers(files[0] if files else "images", "combined"),
            "X-Converted-Pages": str(val_report["metrics"]["pages"]),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Converted-Pages"
        }

        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers=headers
        )
    except HTTPException:
        raise
    except ValueError as ve:
        raise HTTPException(422, str(ve)) from ve
    except Exception as err:
        raise HTTPException(500, f"Images to PDF failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)



@app.get("/api/studio/pdf-info")
async def studio_pdf_info(
    url: str,
    user_id: str | None = Depends(current_user)
):
    """Return basic metadata (page count, page dimensions) for a PDF served at a URL."""
    # Only allow our own job download URLs or /assets/ paths for safety
    if not (url.startswith("/api/jobs/") or url.startswith("/assets/")):
        raise HTTPException(403, "Only internal PDF URLs are permitted.")

# ----------------------------------------------------------------------
# Phase 6: PDF Forms, Signing & Security Studio Endpoints
# ----------------------------------------------------------------------

@app.post("/api/studio/forms/analyze")
async def studio_forms_analyze(
    file: UploadFile = File(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Analyzes all interactive AcroForm widgets across document pages."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, _was_encrypted, _orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )
        analysis = await asyncio.to_thread(security_forms_engine.analyze_pdf_forms, work_in_path)
        return analysis
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Form analysis failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/forms/add-field")
async def studio_forms_add_field(
    file: UploadFile = File(...),
    field_data: str = Form(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Adds a new interactive form field (text, checkbox, combobox, radio, etc.) to the PDF."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "field_added.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )
        parsed_data = parse_options(field_data)
        await asyncio.to_thread(security_forms_engine.add_form_field, work_in_path, out_path, parsed_data)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "form_field_added"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Add form field failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/forms/fill")
async def studio_forms_fill(
    file: UploadFile = File(...),
    field_values: str = Form(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Fills interactive form fields with supplied key-value pairs."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "filled.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )
        values = parse_options(field_values)
        _, filled_count = await asyncio.to_thread(security_forms_engine.fill_pdf_forms_with_count, work_in_path, out_path, values)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers={
                **_studio_download_headers(file, "form_filled"),
                "X-Fields-Filled": str(filled_count),
                "Access-Control-Expose-Headers": "Content-Disposition, X-Fields-Filled",
            },
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Form fill failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/forms/flatten")
async def studio_forms_flatten(
    file: UploadFile = File(...),
    field_values: str = Form(""),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Bakes form appearances into static vector page content, removing interactive widgets."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        filled_path = temp_dir / "filled_before_flatten.pdf"
        out_path = temp_dir / "flattened.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )
        source_for_flatten = work_in_path
        if field_values and field_values.strip() not in {"", "{}", "null"}:
            values = parse_options(field_values)
            if isinstance(values, dict) and values:
                await asyncio.to_thread(security_forms_engine.fill_pdf_forms, work_in_path, filled_path, values)
                source_for_flatten = filled_path
        await asyncio.to_thread(security_forms_engine.flatten_pdf_forms, source_for_flatten, out_path)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "forms_flattened"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Form flatten failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/forms/reset")
async def studio_forms_reset(
    file: UploadFile = File(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Resets all form fields to default/blank states."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "reset.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )
        await asyncio.to_thread(security_forms_engine.reset_pdf_forms, work_in_path, out_path)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "forms_reset"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Form reset failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/forms/export")
async def studio_forms_export(
    file: UploadFile = File(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Exports all form field values into JSON."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, _was_encrypted, _orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )
        data = await asyncio.to_thread(security_forms_engine.export_form_data, work_in_path)
        return JSONResponse(data)
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Form export failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/forms/import")
async def studio_forms_import(
    file: UploadFile = File(...),
    data: str = Form(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Imports form field data from JSON dictionary."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "imported.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )
        imported_values = parse_options(data)
        await asyncio.to_thread(security_forms_engine.import_form_data, work_in_path, out_path, imported_values)
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "forms_imported"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Form import failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/sign/visual")
async def studio_sign_visual(
    file: UploadFile = File(...),
    signature_data: str = Form(...),
    page: int = Form(0),
    rect: str | None = Form(None),
    signer_name: str = Form("Signed"),
    date_str: str = Form(""),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Applies a visual electronic signature (drawn or typed) onto a document page."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "visual_signed.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        rect_coords = None
        if rect:
            try:
                rect_coords = json.loads(rect)
            except Exception:
                pass

        await asyncio.to_thread(
            security_forms_engine.add_visual_signature,
            work_in_path, out_path, signature_data,
            page_num=page, rect=rect_coords,
            signer_name=signer_name, date_str=date_str
        )
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "visually_signed"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Visual signature failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/sign/digital")
async def studio_sign_digital(
    file: UploadFile = File(...),
    signer_name: str = Form("Verified Signer"),
    reason: str = Form("Document Integrity Verification"),
    location: str = Form("Paperplane Workstation"),
    visual_appearance: str | None = Form(None),
    custom_cert: UploadFile | None = File(None),
    custom_key: UploadFile | None = File(None),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Signs a PDF using standard detached PKCS#7 / CMS digital signatures (SHA-256 + RSA-2048)."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "digitally_signed.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, _was_encrypted, _orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        if custom_cert and custom_key:
            cert_path = temp_dir / "custom.crt"
            key_path = temp_dir / "custom.key"
            save_upload_spooled(custom_cert, cert_path, max_bytes=1024 * 1024)
            save_upload_spooled(custom_key, key_path, max_bytes=1024 * 1024)
            cert_pem = cert_path.read_bytes()
            key_pem = key_path.read_bytes()
        else:
            cert_pem, key_pem = await asyncio.to_thread(
                security_forms_engine.generate_test_certificate, signer_name
            )

        vis_dict = None
        if visual_appearance:
            try:
                vis_dict = json.loads(visual_appearance)
            except Exception:
                pass

        await asyncio.to_thread(
            security_forms_engine.sign_pdf_digitally,
            work_in_path, out_path, cert_pem, key_pem,
            reason=reason, location=location, visual_appearance=vis_dict
        )
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "digitally_signed"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Digital signing failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/sign/verify")
async def studio_sign_verify(
    file: UploadFile = File(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Cryptographically inspects and verifies all detached digital signatures."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        report = await asyncio.to_thread(security_forms_engine.verify_pdf_signatures, in_path, password=password)
        return report
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Signature verification failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/security/protect")
async def studio_security_protect(
    file: UploadFile = File(...),
    user_password: str = Form(""),
    owner_password: str = Form(""),
    permissions: str | None = Form(None),
    user_id: str | None = Depends(current_user)
):
    """Encrypts a PDF using modern AES-256 and configurable permission bitmasks."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "protected.pdf"
        save_pdf_upload(file, in_path, user_id=user_id)

        perms_dict = None
        if permissions:
            try:
                perms_dict = json.loads(permissions)
            except Exception:
                pass

        security_forms_engine.protect_pdf(
            in_path, out_path,
            user_password=user_password,
            owner_password=owner_password,
            permissions=perms_dict
        )
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "protected"),
        )
    except HTTPException:
        raise
    except ValueError as ve:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": str(ve),
                "retry_hint": "Please provide a valid non-empty password.",
                "detail": str(ve)
            }
        )
    except Exception as err:
        logger.error("Studio protection failed: %s", err)
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": f"PDF protection failed: {err}",
                "retry_hint": "Please verify PDF format and try again.",
                "detail": f"PDF protection failed: {err}"
            }
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/security/unlock")
async def studio_security_unlock(
    file: UploadFile = File(...),
    password: str = Form(...),
    user_id: str | None = Depends(current_user)
):
    """Authenticates against a password-protected PDF and produces an unencrypted copy."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "unlocked.pdf"
        save_pdf_upload(file, in_path, user_id=user_id)

        security_forms_engine.unlock_pdf(in_path, out_path, password=password)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "unlocked"),
        )
    except HTTPException:
        raise
    except ValueError as ve:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": str(ve),
                "retry_hint": "Please verify the password and document protection state.",
                "detail": str(ve)
            }
        )
    except Exception as err:
        logger.error("Studio unlock failed: %s", err)
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": f"PDF unlock failed: {err}",
                "retry_hint": "Please try again.",
                "detail": f"PDF unlock failed: {err}"
            }
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/security/inspect")
async def studio_security_inspect(
    file: UploadFile = File(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Inspects encryption algorithm, active permissions, metadata, embedded JavaScript, and attachments."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)

        report = await asyncio.to_thread(security_forms_engine.inspect_pdf_security, in_path, password=password)
        return report
    except HTTPException:
        raise
    except (fitz.FileDataError, fitz.EmptyFileError, ValueError) as err:
        raise HTTPException(422, f"Security inspection could not read this PDF: {err}") from err
    except Exception as err:
        logger.warning("Studio security inspect failed (%s): %s", type(err).__name__, err)
        raise HTTPException(500, f"Security inspection failed: {err}") from err
    finally:
        _cleanup_upload_path(temp_dir, is_directory=True)


@app.post("/api/studio/security/sanitize")
async def studio_security_sanitize(
    file: UploadFile = File(...),
    options: str | None = Form(None),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Removes sensitive document metadata, attachments, annotations, and active JavaScript."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "sanitized.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        opts_dict = None
        if options:
            try:
                opts_dict = json.loads(options)
            except Exception:
                pass

        sanitize_report: dict[str, Any] = {}
        await asyncio.to_thread(
            security_forms_engine.sanitize_pdf, work_in_path, out_path, targets=opts_dict, report=sanitize_report
        )
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers={
                **_studio_download_headers(file, "sanitized"),
                "X-Paperplane-Sanitize-Report": json.dumps(sanitize_report, separators=(",", ":")),
            }
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Sanitization failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/studio/security/redact")
async def studio_security_redact(
    file: UploadFile = File(...),
    redactions: str = Form(...),
    password: str = Form(""),
    user_id: str | None = Depends(current_user)
):
    """Permanently obliterates text glyphs and vectors via hardened redaction."""
    temp_dir = Path(tempfile.mkdtemp())
    try:
        in_path = temp_dir / "input.pdf"
        out_path = temp_dir / "redacted.pdf"
        await save_pdf_upload_async(file, in_path, user_id=user_id)
        work_in_path, was_encrypted, orig_perms = await asyncio.to_thread(
            _prepare_studio_input_pdf, in_path, password, temp_dir
        )

        redactions_list = parse_options(redactions)
        if isinstance(redactions_list, dict):
            redactions_list = [redactions_list]

        try:
            await asyncio.to_thread(
                security_forms_engine.apply_hardened_redaction,
                work_in_path,
                out_path,
                redactions_list,
                require_match=True,
            )
        except ValueError as err:
            raise HTTPException(422, detail=str(err)) from err
        if was_encrypted:
            _reencrypt_studio_output_if_needed(out_path, password, orig_perms)
        return StreamingResponse(
            io.BytesIO(out_path.read_bytes()),
            media_type="application/pdf",
            headers=_studio_download_headers(file, "redacted"),
        )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(500, f"Redaction failed: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)





_DRIVE_DOWNLOAD_HOSTS = {"drive.google.com", "drive.usercontent.google.com"}
_DRIVE_DOWNLOAD_PATHS = {"/uc", "/download"}
_DRIVE_CONFIRM_FIELDS = {"id", "export", "confirm", "uuid", "resourcekey"}


class _DriveDownloadForm(HTMLParser):
    """Extract only the public Drive download form or explicit download link, never arbitrary links."""

    def __init__(self):
        super().__init__()
        self.action: str | None = None
        self.fields: dict[str, str] = {}
        self.in_download_form = False
        self.direct_link: str | None = None

    def handle_starttag(self, tag, attrs):
        props = dict(attrs)
        if tag == "form":
            self.in_download_form = props.get("id") == "download-form" and (props.get("method") or "get").lower() == "get"
            if self.in_download_form:
                self.action = props.get("action")
        elif tag == "input" and self.in_download_form:
            name = (props.get("name") or "").lower()
            if name in _DRIVE_CONFIRM_FIELDS and props.get("type") == "hidden":
                self.fields[name] = (props.get("value") or "")[:256]
        elif tag == "a" and not self.direct_link:
            href = props.get("href") or ""
            anchor_id = (props.get("id") or "").lower()
            if (anchor_id == "uc-download-link" or ("export=download" in href and "confirm=" in href)):
                self.direct_link = href

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_download_form = False


def _drive_download_url(url: str, parsed: urllib.parse.SplitResult) -> tuple[str, str | None, dict]:
    path_match = re.fullmatch(r"/file/d/([A-Za-z0-9_-]+)/?(?:view|preview|edit)?/?", parsed.path)
    query = urllib.parse.parse_qs(parsed.query)
    file_id = path_match.group(1) if path_match else query.get("id", [""])[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", file_id):
        return url, None, {}
    params = {"export": "download", "id": file_id, "confirm": "t"}
    for name in ("resourcekey", "uuid", "confirm"):
        value = query.get(name, [""])[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
            params[name] = value
    return "https://drive.usercontent.google.com/download?" + urllib.parse.urlencode(params), file_id, params


def _confirm_drive_download(raw: bytes, final_url: str, file_id: str, params: dict) -> str | None:
    if len(raw) > 256 * 1024:
        return None
    origin = urllib.parse.urlsplit(final_url)
    if origin.scheme != "https" or origin.hostname not in _DRIVE_DOWNLOAD_HOSTS:
        return None
    form = _DriveDownloadForm()
    form.feed(raw.decode("utf-8", "replace"))
    if form.action and form.fields.get("id") == file_id:
        target = urllib.parse.urlsplit(urllib.parse.urljoin(final_url, form.action))
        if (target.scheme != "https" or target.hostname not in _DRIVE_DOWNLOAD_HOSTS
                or target.username or target.password or target.port not in (None, 443)
                or target.path not in _DRIVE_DOWNLOAD_PATHS):
            return None
        fields = {**params, **{name: value for name, value in form.fields.items()
                              if re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value)}}
        fields["export"] = "download"
        return urllib.parse.urlunsplit(("https", target.hostname, target.path, urllib.parse.urlencode(fields), ""))
    if form.direct_link:
        target = urllib.parse.urlsplit(urllib.parse.urljoin(final_url, form.direct_link))
        if (target.scheme == "https" and target.hostname in _DRIVE_DOWNLOAD_HOSTS
                and not target.username and not target.password and target.port in (None, 443)
                and target.path in _DRIVE_DOWNLOAD_PATHS):
            q = urllib.parse.parse_qs(target.query)
            if q.get("id", [""])[0] == file_id:
                fields = {k: v[0] for k, v in q.items() if k in _DRIVE_CONFIRM_FIELDS and v and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", v[0])}
                fields["export"] = "download"
                return urllib.parse.urlunsplit(("https", target.hostname, target.path, urllib.parse.urlencode(fields), ""))
    return None


_CLOUD_ARTIFACTS_DIR = JOBS / "_cloud_artifacts"
_CLOUD_ARTIFACT_LOCK = threading.Lock()
_CLOUD_ARTIFACTS: dict[str, dict[str, Any]] = {}


def _cloud_artifact_meta_path(artifact_id: str) -> Path:
    return _CLOUD_ARTIFACTS_DIR / f"{artifact_id}.json"


def _write_cloud_artifact_meta(artifact_id: str, entry: dict[str, Any]) -> None:
    """Persist cloud import artifact metadata on shared disk for multi-worker Uvicorn."""
    _CLOUD_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = _cloud_artifact_meta_path(artifact_id)
    tmp_path = _CLOUD_ARTIFACTS_DIR / f".{artifact_id}.{uuid.uuid4().hex}.tmp"
    tmp_path.write_text(json.dumps(entry), encoding="utf-8")
    os.replace(tmp_path, meta_path)


def _prune_cloud_artifacts(now: float | None = None) -> None:
    ts = time.time() if now is None else now
    expired_paths: list[Path] = []
    with _CLOUD_ARTIFACT_LOCK:
        for aid in list(_CLOUD_ARTIFACTS.keys()):
            if float(_CLOUD_ARTIFACTS[aid].get("expires_at", 0)) <= ts:
                meta = _CLOUD_ARTIFACTS.pop(aid, None)
                if meta and meta.get("path"):
                    expired_paths.append(Path(meta["path"]))
                expired_paths.append(_cloud_artifact_meta_path(aid))
        if _CLOUD_ARTIFACTS_DIR.is_dir():
            for meta_file in _CLOUD_ARTIFACTS_DIR.glob("*.json"):
                try:
                    entry = json.loads(meta_file.read_text(encoding="utf-8"))
                    if float(entry.get("expires_at", 0)) <= ts:
                        expired_paths.append(meta_file)
                        if entry.get("path"):
                            expired_paths.append(Path(entry["path"]))
                except Exception:
                    expired_paths.append(meta_file)
            for stale_claimed in _CLOUD_ARTIFACTS_DIR.glob("*.claimed"):
                try:
                    if (ts - stale_claimed.stat().st_mtime) > 60:
                        expired_paths.append(stale_claimed)
                except OSError:
                    pass
    for p in expired_paths:
        p.unlink(missing_ok=True)


@app.get("/api/cloud/sync/artifact/{artifact_id}", include_in_schema=False)
def download_cloud_sync_artifact(
    artifact_id: str,
    request: Request,
    user_id: str | None = Depends(current_user),
):
    _assert_expected_user_identity(request, user_id)
    if not re.fullmatch(r"[0-9a-f]{32}", artifact_id or ""):
        raise HTTPException(404, "Cloud import artifact not found.")
    _prune_cloud_artifacts()
    req_scope = f"user:{user_id}" if user_id else f"ip:{quota_client_identity(request)}"
    meta_path = _cloud_artifact_meta_path(artifact_id)
    path: Path | None = None
    filename = "cloud_imported.pdf"
    with _CLOUD_ARTIFACT_LOCK:
        entry: dict[str, Any] | None = None
        from_disk = False
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    entry = loaded
                    from_disk = True
            except Exception:
                entry = None
        if entry is None:
            entry = _CLOUD_ARTIFACTS.get(artifact_id)
        if not entry or float(entry.get("expires_at", 0)) <= time.time() or entry.get("scope") != req_scope:
            raise HTTPException(404, "Cloud import artifact not found or expired.")
        path = Path(entry["path"])
        filename = str(entry.get("filename") or "cloud_imported.pdf")
        if from_disk:
            claimed_path = _CLOUD_ARTIFACTS_DIR / f"{artifact_id}.{uuid.uuid4().hex}.claimed"
            try:
                os.replace(meta_path, claimed_path)
            except FileNotFoundError as exc:
                raise HTTPException(404, "Cloud import artifact not found or expired.") from exc
            finally:
                claimed_path.unlink(missing_ok=True)
        _CLOUD_ARTIFACTS.pop(artifact_id, None)
    if not path or not path.is_file():
        raise HTTPException(404, "Cloud import artifact has expired.")
    return FileResponse(
        path,
        filename=filename,
        media_type="application/pdf",
        background=BackgroundTask(path.unlink, missing_ok=True),
    )


@app.post("/api/cloud/sync")
def cloud_sync(
    request: Request,
    file_url: str = Form(...),
    provider: str = Form("direct"),
    user_id: str | None = Depends(current_user)
):
    """Imports remote PDF files safely from Google Drive, Dropbox, OneDrive, or public HTTPS URL."""
    url = file_url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Invalid URL: Must start with http:// or https://")
    parsed_url = urllib.parse.urlsplit(url)
    hostname = (parsed_url.hostname or "").lower().rstrip(".")
    if parsed_url.username or parsed_url.password:
        raise HTTPException(400, "Invalid URL: embedded credentials are not allowed")

    # Normalize only the documented Drive hosts. User-supplied provider names
    # cannot opt into confirmation handling for any other domain.
    drive_id = None
    drive_params = {}
    provider = "direct"
    if hostname in _DRIVE_DOWNLOAD_HOSTS:
        url, drive_id, drive_params = _drive_download_url(url, parsed_url)
        provider = "Google Drive"
    elif hostname == "dropbox.com" or hostname.endswith(".dropbox.com"):
        url = re.sub(r"[?&]dl=0", "", url)
        url += ("&" if "?" in url else "?") + "dl=1"
        provider = "Dropbox"
    elif hostname == "1drv.ms" or hostname.endswith(".1drv.ms") or hostname == "onedrive.live.com":
        provider = "OneDrive"

    sync_limit = min(upload_limit_bytes_for_user(user_id), int(getattr(config, "CLOUD_SYNC_MAX_BYTES", 50 * 1024 * 1024)))
    inline_limit = int(getattr(config, "CLOUD_SYNC_INLINE_DATA_URL_MAX_BYTES", 16 * 1024 * 1024))
    temp_dir: Path | None = None
    temp_file: Path | None = None
    keep_artifact = False

    try:
        response_metadata: dict[str, str] = {}
        raw_bytes: bytes | None = None
        if converters.safe_fetch_url is converters._ORIGINAL_SAFE_FETCH_URL:
            temp_dir = Path(tempfile.mkdtemp(prefix="paperplane-cloud-"))
            temp_file = temp_dir / "payload.bin"
            _, content_type, file_size = converters.safe_fetch_url_to_file(
                url,
                temp_file,
                max_size=sync_limit,
                timeout=30,
                response_metadata=response_metadata,
            )
            with temp_file.open("rb") as fh:
                head_bytes = fh.read(512)
            if drive_id and not head_bytes.startswith(b"%PDF-") and file_size <= 256 * 1024:
                confirm_url = _confirm_drive_download(
                    temp_file.read_bytes(), response_metadata.get("final_url", url), drive_id, drive_params
                )
                if confirm_url:
                    response_metadata.clear()
                    _, content_type, file_size = converters.safe_fetch_url_to_file(
                        confirm_url,
                        temp_file,
                        max_size=sync_limit,
                        timeout=30,
                        response_metadata=response_metadata,
                    )
                    with temp_file.open("rb") as fh:
                        head_bytes = fh.read(512)
        else:
            raw_bytes, content_type = converters.safe_fetch_url(
                url,
                max_size=sync_limit,
                timeout=30,
                response_metadata=response_metadata,
            )
            if drive_id and not raw_bytes.startswith(b"%PDF-"):
                confirm_url = _confirm_drive_download(
                    raw_bytes, response_metadata.get("final_url", url), drive_id, drive_params
                )
                if confirm_url:
                    response_metadata.clear()
                    raw_bytes, content_type = converters.safe_fetch_url(
                        confirm_url, max_size=sync_limit,
                        timeout=30, response_metadata=response_metadata,
                    )
            if len(raw_bytes) > sync_limit:
                raise ValueError(f"Remote file exceeds maximum allowed size ({sync_limit // (1024 * 1024)} MB).")
            file_size = len(raw_bytes)
            head_bytes = raw_bytes[:512]

        is_html = "html" in content_type.lower() or head_bytes.lstrip().lower().startswith(
            (b"<!doctype", b"<html", b"<body", b"<head", b"<!--")
        )
        if not head_bytes.startswith(b"%PDF-") and is_html:
            if provider == "Google Drive":
                raise ValueError("Google Drive returned a preview, confirmation, or sign-in page. Allow anyone with the link to download, or use a direct PDF URL.")
            raise ValueError("The provided link returned an HTML webpage or login screen instead of a direct file. Ensure it is publicly accessible without login or use a direct download URL.")

        if not head_bytes.startswith(b"%PDF-"):
            media_type = (content_type or "unknown content type").split(";", 1)[0].strip().lower()
            if provider == "Google Drive":
                raise ValueError(
                    f"Google Drive returned {media_type or 'an unknown file type'}, not a PDF. "
                    "Check that the shared link points to the PDF itself and is available to anyone with the link."
                )
            raise ValueError(
                f"Cloud Import accepts PDF files only; this link returned {media_type or 'an unknown file type'}. "
                "Use the matching converter for other file types."
            )
        try:
            imported_pdf = fitz.open(str(temp_file), filetype="pdf") if temp_file is not None else fitz.open(stream=raw_bytes, filetype="pdf")
            page_count = imported_pdf.page_count
            imported_pdf.close()
        except Exception as invalid_pdf:
            raise ValueError("The link returned a damaged or unreadable PDF. Choose a valid PDF and try again.") from invalid_pdf
        if page_count < 1:
            raise ValueError("The linked PDF has no pages to import.")
        disposition = response_metadata.get("content_disposition", "")
        filename_match = (
            re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", disposition, re.IGNORECASE)
            or re.search(r'filename\s*=\s*"([^"\r\n]+)"', disposition, re.IGNORECASE)
            or re.search(r"filename\s*=\s*([^;\s]+)", disposition, re.IGNORECASE)
        )
        filename = urllib.parse.unquote(filename_match.group(1)).strip() if filename_match else ""
        if not filename:
            final_path = urllib.parse.urlsplit(response_metadata.get("final_url", "")).path
            path_name = urllib.parse.unquote(final_path.rsplit("/", 1)[-1])
            filename = path_name if path_name.lower().endswith(".pdf") else "cloud_imported.pdf"
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        filename = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "_", filename).strip(" .")
        if not filename:
            filename = "cloud_imported.pdf"
        if not filename.lower().endswith(".pdf"):
            filename = f"{Path(filename).stem or 'cloud_imported'}.pdf"
        filename = filename[:180]
        content_type = "application/pdf"

        if temp_file is not None and file_size > inline_limit:
            _prune_cloud_artifacts()
            _CLOUD_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
            artifact_id = uuid.uuid4().hex
            artifact_path = _CLOUD_ARTIFACTS_DIR / f"{artifact_id}.pdf"
            shutil.move(str(temp_file), str(artifact_path))
            req_scope = f"user:{user_id}" if user_id else f"ip:{quota_client_identity(request)}"
            entry = {
                "path": str(artifact_path),
                "filename": filename,
                "scope": req_scope,
                "expires_at": time.time() + 600,
            }
            with _CLOUD_ARTIFACT_LOCK:
                _write_cloud_artifact_meta(artifact_id, entry)
                _CLOUD_ARTIFACTS[artifact_id] = entry
            keep_artifact = True
            return {
                "status": "success",
                "provider": provider,
                "filename": filename,
                "size": file_size,
                "page_count": page_count,
                "content_type": content_type,
                "download_url": f"/api/cloud/sync/artifact/{artifact_id}",
            }

        payload_bytes = temp_file.read_bytes() if temp_file is not None else raw_bytes
        b64_data = base64.b64encode(payload_bytes or b"").decode("utf-8")
        return {
            "status": "success",
            "provider": provider,
            "filename": filename,
            "size": file_size,
            "page_count": page_count,
            "content_type": content_type,
            "data_url": f"data:{content_type};base64,{b64_data}"
        }
    except ValueError as val_err:
        message = str(val_err)
        if "exceeds maximum allowed size" in message.lower():
            max_mb = max(1, sync_limit // (1024 * 1024))
            raise HTTPException(
                413,
                f"Remote file exceeds Cloud Import limit ({max_mb} MB). Download it locally and upload the file directly.",
            ) from val_err
        if provider == "Google Drive" and any(
            token in message.lower() for token in ("could not resolve hostname", "timed out", "connection failed", "network is unreachable")
        ):
            message = "Google Drive could not be reached. Confirm the file is shared with anyone who has the link, then retry or use a direct PDF download URL."
        raise HTTPException(400, message) from val_err
    except HTTPException:
        raise
    except converters.RemoteFetchHTTPError as error:
        logger.warning(
            "Cloud import upstream rejected provider=%s host=%s status=%d content_type=%s",
            provider, error.host, error.status_code, error.content_type or "unknown",
        )
        if provider == "Google Drive":
            if "html" in error.content_type:
                detail = f"Google Drive returned an HTML response (HTTP {error.status_code}); check public sharing or use a direct PDF URL."
            else:
                detail = f"Google Drive returned HTTP {error.status_code}; check public sharing and confirm the link points to a PDF."
        else:
            detail = f"The linked host returned HTTP {error.status_code}; check the public URL and try again."
        raise HTTPException(400, detail) from None
    except Exception as err:
        logger.warning(
            "Cloud import fetch failed provider=%s host=%s error_type=%s",
            provider, hostname or "unknown", type(err).__name__,
        )
        reason = type(err).__name__
        if provider == "Google Drive":
            raise HTTPException(400, f"Google Drive could not be reached ({reason}). Confirm public sharing or use a direct PDF download URL.") from err
        raise HTTPException(400, f"Cloud file sync failed ({reason}). Check that the link is public and points directly to a PDF file.") from err
    finally:
        if temp_dir and temp_dir.exists():
            if keep_artifact:
                for leftover in temp_dir.iterdir():
                    leftover.unlink(missing_ok=True)
            shutil.rmtree(temp_dir, ignore_errors=True)


# ----------------------------------------------------------------------
# Page Organizer Endpoints
# ----------------------------------------------------------------------

@app.post("/api/organize/thumbnails")
async def organize_thumbnails(
    file: UploadFile = File(...),
    user_id: str | None = Depends(current_user),
):
    """Generates preview thumbnails for each page in an uploaded PDF."""
    temp_dir = Path(tempfile.mkdtemp(prefix="paperplane-thumbnails-"))
    try:
        input_path = temp_dir / "input.pdf"
        save_pdf_upload(file, input_path, user_id=user_id)
        doc = fitz.open(str(input_path))
        thumbnails = []
        for page_idx, page in enumerate(doc, 1):
            pix = page.get_pixmap(dpi=72)
            img_base64 = base64.b64encode(pix.tobytes("png")).decode("utf-8")
            thumbnails.append({
                "page": page_idx,
                "width": page.rect.width,
                "height": page.rect.height,
                "thumbnail": f"data:image/png;base64,{img_base64}"
            })
        return {"total_pages": len(doc), "pages": thumbnails}
    except Exception as err:
        raise HTTPException(422, f"Failed to render PDF pages: {err}") from err
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# ----------------------------------------------------------------------
# Job Runner & Management
# ----------------------------------------------------------------------

def run_job(
    job_id: str, operation: str, paths: list[Path], options: dict, user_id: str | None,
    usage_reservation: tuple[str, str] | None = None,
) -> None:
    job_dir = JOBS / job_id
    try:
        update_job(job_id, status="processing", progress=12)
        result = process(operation, paths, options, job_dir)
        update_job(
            job_id,
            status="completed",
            progress=100,
            warning=(job_dir / ".job-warning").read_text(encoding="utf-8")
            if (job_dir / ".job-warning").exists() else None,
            output_name=result.name,
            output_size=result.stat().st_size
        )
    except Exception as error:
        if usage_reservation:
            persistence.refund_daily_usage(*usage_reservation)
        error_msg = str(error.detail) if isinstance(error, HTTPException) else str(error)
        update_job(job_id, status="failed", progress=100, error=error_msg)


@app.get("/api/jobs/{job_id}")
def job_status(
    job_id: str,
    request: Request,
    user_id: str | None = Depends(current_user)
):
    _assert_expected_user_identity(request, user_id)
    effective_token = request.cookies.get(f"guest_job_{job_id}") or request.headers.get("X-Guest-Token")
    row = get_job(job_id, user_id=user_id, guest_token=effective_token)
    if not row:
        raise HTTPException(404, "Job not found.")
    res = dict(row)
    res.pop("guest_token", None)
    res.pop("user_id", None)
    job_dir_resolved = (JOBS / job_id).resolve()
    if res.get("status") in {"queued", "processing"}:
        progress_path = (job_dir_resolved / ".job-progress.json").resolve()
        if progress_path.parent == job_dir_resolved and progress_path.is_file():
            try:
                prog_data = json.loads(progress_path.read_text(encoding="utf-8"))
                if isinstance(prog_data, dict):
                    if isinstance(prog_data.get("progress"), (int, float)):
                        prog_val = max(0, min(100, int(prog_data["progress"])))
                        res["progress"] = max(int(res.get("progress") or 0), prog_val)
                    if prog_data.get("message"):
                        res["progress_message"] = str(prog_data["message"])
            except Exception:
                pass
    if res.get("status") == "completed":
        meta_path = (job_dir_resolved / ".job-meta.json").resolve()
        if meta_path.parent == job_dir_resolved and meta_path.is_file():
            try:
                meta_data = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(meta_data, dict):
                    for key in (
                        "summary",
                        "citations",
                        "summary_mode",
                        "translation_status",
                        "translated_fraction",
                        "translated_block_fraction",
                        "warnings_count",
                        "fields_filled",
                    ):
                        if key in meta_data:
                            res[key] = meta_data[key]
            except Exception as error:
                logger.warning("Could not read metadata for job %s (%s)", job_id, type(error).__name__)
    if res.get("status") == "completed" and str(res.get("output_name") or "").lower().endswith(".pdf"):
        job_dir = (JOBS / job_id).resolve()
        output_path = (job_dir / str(res["output_name"])).resolve()
        if output_path.parent == job_dir and output_path.is_file():
            try:
                with fitz.open(str(output_path)) as output_pdf:
                    if not output_pdf.needs_pass:
                        res["page_count"] = output_pdf.page_count
                    else:
                        # Encryption tools preserve source pages. The output
                        # count is not readable without the user's password.
                        source_candidates = [
                            path for path in job_dir.glob("*.pdf")
                            if path.resolve() != output_path and path.is_file()
                        ]
                        for source_path in source_candidates[:1]:
                            with fitz.open(str(source_path)) as source_pdf:
                                res["page_count"] = source_pdf.page_count
                            break
            except Exception as error:
                logger.warning("Could not count completed PDF pages for job %s (%s)", job_id, type(error).__name__)
    if res.get("operation") == "metadata" and res.get("status") == "completed" and res.get("output_name"):
        job_dir = (JOBS / job_id).resolve()
        output_path = (job_dir / str(res["output_name"])).resolve()
        if output_path.parent == job_dir and output_path.is_file():
            try:
                output_reader = PdfReader(str(output_path))
                info = output_reader.metadata or {}
                def info_value(key: str) -> str:
                    value = info.get(key)
                    return str(value) if value is not None else ""
                res["output_metadata"] = {
                    "title": info_value("/Title"),
                    "author": info_value("/Author"),
                    "subject": info_value("/Subject"),
                    "keywords": info_value("/Keywords"),
                    "creator": info_value("/Creator"),
                    "producer": info_value("/Producer"),
                    "creation_date": info_value("/CreationDate"),
                    "modification_date": info_value("/ModDate"),
                    "page_count": len(output_reader.pages),
                }
            except Exception as error:
                logger.warning("Could not summarize completed metadata job %s (%s)", job_id, type(error).__name__)
    return res


def _chunked_upload_session_dir(upload_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id or ""):
        raise HTTPException(404, "Upload session not found.")
    return CHUNKED_UPLOADS_DIR / upload_id


def _load_chunked_upload_session(upload_id: str, request: Request, user_id: str | None) -> tuple[Path, dict]:
    session_dir = _chunked_upload_session_dir(upload_id)
    manifest_path = session_dir / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(404, "Upload session not found.") from None
    if time.time() - float(manifest.get("created_at", 0)) > UPLOAD_SESSION_TTL_SECONDS:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise HTTPException(410, "Upload session expired. Start the upload again.")
    guest_identity = hashlib.sha256(quota_client_identity(request).encode("utf-8")).hexdigest()
    if manifest.get("user_id") != user_id or (not user_id and manifest.get("guest_identity") != guest_identity):
        raise HTTPException(404, "Upload session not found.")
    return session_dir, manifest


def _cleanup_expired_chunked_uploads(now: float | None = None) -> None:
    cutoff = (time.time() if now is None else now) - UPLOAD_SESSION_TTL_SECONDS
    try:
        session_dirs = list(CHUNKED_UPLOADS_DIR.iterdir())
    except OSError:
        return
    for session_dir in session_dirs:
        if not session_dir.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", session_dir.name):
            continue
        try:
            created_at = float(json.loads((session_dir / "manifest.json").read_text(encoding="utf-8")).get("created_at", 0))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            created_at = 0
        if created_at < cutoff:
            shutil.rmtree(session_dir, ignore_errors=True)


def _app_job_submission_subject(request: Request, user_id: str | None) -> str:
    if user_id:
        return f"user:{user_id}"
    guest_hash = hashlib.sha256(quota_client_identity(request).encode("utf-8")).hexdigest()
    return f"guest:{guest_hash}"


def _existing_idempotent_app_job(request: Request, response: Response, user_id: str | None,
                                 idempotency_key: str | None) -> dict | None:
    if not idempotency_key:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._:-]{16,128}", idempotency_key):
        raise HTTPException(400, "Idempotency-Key must contain 16–128 safe characters.")
    existing = persistence.get_app_job_submission(
        idempotency_key, _app_job_submission_subject(request, user_id)
    )
    if not existing:
        return None
    if existing.get("key_conflict"):
        raise HTTPException(409, "This Idempotency-Key belongs to another account or guest session.")
    job = get_job(existing["job_id"], user_id=user_id, guest_token=existing.get("guest_token"))
    if not job:
        persistence.delete_app_job_submission(idempotency_key)
        return None
    if existing.get("guest_token"):
        response.set_cookie(
            key=f"guest_job_{existing['job_id']}", value=existing["guest_token"],
            max_age=JOB_TTL_SECONDS, httponly=True, secure=SECURE_COOKIES,
            samesite=COOKIE_SAMESITE, path="/",
        )
    response.status_code = 200
    return {
        "job_id": existing["job_id"], "operation": job["operation"],
        "status": job["status"], "idempotent": True,
        "status_url": f"/api/jobs/{existing['job_id']}",
        "download_url": f"/api/jobs/{existing['job_id']}/download",
    }


@app.post("/api/uploads/chunked", status_code=201)
async def start_chunked_upload(request: Request, user_id: str | None = Depends(current_user)):
    _assert_expected_user_identity(request, user_id)
    _cleanup_expired_chunked_uploads()
    client_ip = get_client_ip(request)
    enforce_account_rate_limit(f"job-account:{user_id or client_ip}", limit=20, window_seconds=60)
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, "Upload session details are invalid.") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Upload session details are invalid.")
    operation = str(payload.get("operation", "")).strip()
    files = payload.get("files")
    if operation not in OPERATIONS or not OPERATIONS[operation].get("implemented"):
        raise HTTPException(400, "Choose an available operation before uploading.")
    if not isinstance(files, list) or not files:
        raise HTTPException(400, "Select at least one file to upload.")
    batch_limit = max_batch_files_for_tier(get_user_tier(user_id))
    max_files = batch_limit if operation in {"merge", "jpg_to_pdf", "scan_pdf"} else {"compare": 2, "photo_merge": min(12, batch_limit)}.get(operation, 1)
    if len(files) > max_files:
        raise HTTPException(400, f"This operation accepts at most {max_files} files.")
    tier = get_user_tier(user_id)
    per_file_limit = upload_limit_bytes_for_tier(tier, authenticated=bool(user_id))
    normalized_files = []
    for item in files:
        if not isinstance(item, dict):
            raise HTTPException(400, "Upload file details are invalid.")
        filename = Path(str(item.get("name", "document.pdf")).replace("\\", "/")).name
        filename = "".join(char for char in filename if char.isprintable())[:180] or "document.pdf"
        try:
            size = int(item.get("size", 0))
        except (TypeError, ValueError):
            raise HTTPException(400, "Upload file size is invalid.") from None
        if size <= 0 or size > per_file_limit:
            raise HTTPException(413, f"{filename} exceeds the upload limit for your plan.")
        chunk_count = (size + UPLOAD_CHUNK_BYTES - 1) // UPLOAD_CHUNK_BYTES
        normalized_files.append({"name": filename, "size": size, "chunk_count": chunk_count,
                                 "received": [False] * chunk_count})
    if operation == "merge" and len(normalized_files) < 2:
        raise HTTPException(400, "Select at least two PDFs to merge.")
    upload_id = uuid.uuid4().hex
    session_dir = CHUNKED_UPLOADS_DIR / upload_id
    session_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
    guest_identity = hashlib.sha256(quota_client_identity(request).encode("utf-8")).hexdigest()
    manifest = {"created_at": time.time(), "operation": operation, "user_id": user_id,
                "guest_identity": guest_identity if not user_id else None, "files": normalized_files}
    (session_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    logger.info("job_upload phase=chunked_started upload_id=%s operation=%s file_count=%d total_bytes=%d",
                upload_id, operation, len(normalized_files), sum(item["size"] for item in normalized_files))
    return {"upload_id": upload_id, "chunk_bytes": UPLOAD_CHUNK_BYTES,
            "chunk_counts": [item["chunk_count"] for item in normalized_files]}


@app.delete("/api/uploads/chunked/{upload_id}")
async def discard_chunked_upload(
    upload_id: str,
    request: Request,
    user_id: str | None = Depends(current_user),
):
    _assert_expected_user_identity(request, user_id)
    session_dir, manifest = _load_chunked_upload_session(upload_id, request, user_id)
    shutil.rmtree(session_dir, ignore_errors=True)
    logger.info("job_upload phase=chunked_discarded upload_id=%s file_count=%d", upload_id, len(manifest.get("files", [])))
    return {"deleted": True}


@app.put("/api/uploads/chunked/{upload_id}/{file_index}/{chunk_index}", status_code=204)
async def put_chunked_upload_part(
    upload_id: str,
    file_index: int,
    chunk_index: int,
    request: Request,
    user_id: str | None = Depends(current_user),
):
    _assert_expected_user_identity(request, user_id)
    session_dir, manifest = _load_chunked_upload_session(upload_id, request, user_id)
    if file_index < 0 or file_index >= len(manifest["files"]):
        raise HTTPException(404, "Upload file not found.")
    file_data = manifest["files"][file_index]
    if chunk_index < 0 or chunk_index >= file_data["chunk_count"]:
        raise HTTPException(404, "Upload part not found.")
    if file_data["received"][chunk_index]:
        raise HTTPException(409, "This upload part was already received.")
    expected_size = min(UPLOAD_CHUNK_BYTES, file_data["size"] - chunk_index * UPLOAD_CHUNK_BYTES)
    content_length = request.headers.get("content-length")
    if content_length and (not content_length.isdigit() or int(content_length) != expected_size):
        raise HTTPException(400, "Upload part size does not match the session.")
    part_path = session_dir / f"file-{file_index}-chunk-{chunk_index}.part"
    try:
        received_bytes = 0
        with part_path.open("xb") as part:
            async for body in request.stream():
                received_bytes += len(body)
                if received_bytes > expected_size:
                    raise HTTPException(413, "Upload part exceeds the expected size.")
                part.write(body)
        if received_bytes != expected_size:
            part_path.unlink(missing_ok=True)
            raise HTTPException(400, "Upload part size does not match the session.")
    except FileExistsError:
        raise HTTPException(409, "This upload part was already received.") from None
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise
    file_data["received"][chunk_index] = True
    manifest_path = session_dir / "manifest.json"
    temporary_manifest = session_dir / "manifest.tmp"
    temporary_manifest.write_text(json.dumps(manifest), encoding="utf-8")
    os.replace(temporary_manifest, manifest_path)
    return Response(status_code=204)


@app.post("/api/uploads/chunked/{upload_id}/commit", status_code=202)
async def commit_chunked_upload(
    upload_id: str,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: str | None = Depends(current_user),
):
    _assert_expected_user_identity(request, user_id)
    existing = _existing_idempotent_app_job(request, response, user_id, idempotency_key)
    if existing:
        return existing
    session_dir, manifest = _load_chunked_upload_session(upload_id, request, user_id)
    if any(not all(item["received"]) for item in manifest["files"]):
        raise HTTPException(409, "The upload is incomplete. Retry the missing parts before continuing.")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, "Operation settings are invalid.") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Operation settings are invalid.")
    operation = str(payload.get("operation", "")).strip()
    options = payload.get("options", {})
    if operation != manifest["operation"] or not isinstance(options, dict):
        raise HTTPException(400, "Upload operation settings do not match the session.")
    if len(json.dumps(options, ensure_ascii=False)) > 64 * 1024:
        raise HTTPException(413, "Operation settings are too large.")

    temporary_output_dir = Path(tempfile.mkdtemp(prefix=f"{upload_id}-assembled-", dir=CHUNKED_UPLOADS_DIR))
    uploads: list[UploadFile] = []
    try:
        for file_index, file_data in enumerate(manifest["files"]):
            file_dir = temporary_output_dir / str(file_index)
            file_dir.mkdir(parents=True, exist_ok=True)
            assembled = file_dir / Path(str(file_data["name"] or "document.pdf")).name
            with assembled.open("xb") as destination:
                for chunk_index in range(file_data["chunk_count"]):
                    part = session_dir / f"file-{file_index}-chunk-{chunk_index}.part"
                    with part.open("rb") as chunk:
                        shutil.copyfileobj(chunk, destination, length=1024 * 1024)
            if assembled.stat().st_size != file_data["size"]:
                raise HTTPException(400, "Assembled upload size did not match the declared file size.")
            uploads.append(UploadFile(filename=file_data["name"], file=assembled.open("rb")))
        logger.info("job_upload phase=chunked_assembled upload_id=%s operation=%s file_count=%d total_bytes=%d",
                    upload_id, operation, len(uploads), sum(item["size"] for item in manifest["files"]))
        result = create_job_endpoint(
            request, response, operation, json.dumps(options, ensure_ascii=False), uploads,
            user_id=user_id, idempotency_key=idempotency_key,
        )
        response.status_code = 202
        return result
    finally:
        for upload in uploads:
            upload.file.close()
        shutil.rmtree(temporary_output_dir, ignore_errors=True)
        shutil.rmtree(session_dir, ignore_errors=True)


@app.post("/api/jobs/create", status_code=202)
@app.post("/api/jobs", status_code=202)
def create_job_endpoint(
    request: Request,
    response: Response,
    operation: str = Form(...),
    options: str = Form("{}"),
    files: list[UploadFile] = File(default=[]),
    user_id: str | None = Depends(current_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _assert_expected_user_identity(request, user_id)
    existing = _existing_idempotent_app_job(request, response, user_id, idempotency_key)
    if existing:
        return existing
    upload_started_at = time.monotonic()
    # Freemium Tier & Daily Quota Check
    client_ip = get_client_ip(request)
    quota_ip = quota_client_identity(request)
    enforce_account_rate_limit(f"job-account:{user_id or client_ip}", limit=20, window_seconds=60)
    allowed, usage_count, user_tier = check_operation_quota(user_id, quota_ip, FREE_TIER_DAILY_LIMIT)
    if not allowed:
        if user_id:
            quota_msg = f"Daily limit reached ({FREE_TIER_DAILY_LIMIT}/{FREE_TIER_DAILY_LIMIT} operations on Free Tier). Paid plans have no daily operation cap; upload and batch limits still apply."
        else:
            quota_msg = f"Daily guest limit reached ({FREE_TIER_DAILY_LIMIT}/{FREE_TIER_DAILY_LIMIT} operations). Create a free account or choose a paid plan with no daily operation cap; upload and batch limits still apply."
        raise HTTPException(
            status_code=402,
            detail={
                "code": "TIER_LIMIT_REACHED",
                "message": quota_msg,
                "limit": FREE_TIER_DAILY_LIMIT,
                "usage": usage_count,
                "tier": user_tier
            }
        )

    if operation not in OPERATIONS:
        raise HTTPException(400, f"Unknown operation: {operation}")

    if not OPERATIONS[operation]["implemented"]:
        raise HTTPException(501, OPERATIONS[operation].get("description", "Operation not available."))
    if operation == "translate" and not translation_ai_available():
        raise HTTPException(503, "AI translation is unavailable because the Paperplane AI translation service is not configured or enabled.")

    parsed_options = parse_options(options)
    if operation == "translate":
        target_language = str(parsed_options.get("target_language", "es")).strip() or "es"
        if not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,8})?", target_language):
            raise HTTPException(422, "Choose a supported target language.")

    if files:
        parsed_options.setdefault("_original_filename", Path((files[0].filename or "document.pdf").replace("\\", "/")).name)

    # Allow url conversion without files
    if operation == "html_to_pdf":
        files = []
    elif not files:
        raise HTTPException(400, "Please select at least one file to process.")

    # Batch limits (up to 100 for merge/scan/images)
    batch_limit = max_batch_files_for_tier(get_user_tier(user_id))
    max_files = batch_limit if operation in {"merge", "jpg_to_pdf", "scan_pdf"} else {"compare": 2, "photo_merge": min(12, batch_limit)}.get(operation, 1)
    if operation == "photo_merge" and len(files) < 2:
        raise HTTPException(400, "Select at least two photos to merge.")
    if len(files) > max_files:
        raise HTTPException(400, f"This operation accepts at most {max_files} files.")

    if operation == "compare":
        parsed_options["_original_filenames"] = [
            "".join(char for char in str(file.filename or "document.pdf").replace("\\", "/").rsplit("/", 1)[-1] if char.isprintable())[:180]
            or "document.pdf"
            for file in files
        ]

    expected = OPERATIONS[operation]["accept"]
    job_id, guest_token = persist_job(operation, user_id, JOB_TTL_SECONDS)
    if guest_token:
        response.set_cookie(
            key=f"guest_job_{job_id}",
            value=guest_token,
            max_age=JOB_TTL_SECONDS,
            httponly=True,
            secure=SECURE_COOKIES,
            samesite=COOKIE_SAMESITE,
            path="/"
        )
    
    job_dir = JOBS / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        paths = []
        upload_limit_bytes = upload_limit_bytes_for_tier(user_tier, authenticated=bool(user_id))
        for file_index, file in enumerate(files, start=1):
            file_started_at = time.monotonic()
            p = save_upload(file, job_dir, max_bytes=upload_limit_bytes)
            uploaded_bytes = p.stat().st_size
            logger.info(
                "job_upload phase=spooled job_id=%s operation=%s file_index=%d file_count=%d bytes=%d elapsed_ms=%d",
                job_id, operation, file_index, len(files), uploaded_bytes,
                int((time.monotonic() - file_started_at) * 1000),
            )
            validation_started_at = time.monotonic()
            validate_upload(p, expected, operation)
            logger.info(
                "job_upload phase=validated job_id=%s operation=%s file_index=%d bytes=%d elapsed_ms=%d",
                job_id, operation, file_index, uploaded_bytes,
                int((time.monotonic() - validation_started_at) * 1000),
            )
            paths.append(p)

        if operation == "merge" and len(paths) < 2:
            raise HTTPException(400, "Select at least two PDFs to merge.")
        if operation in {"translate", "summarize", "ai_extract", "ai_chat"} and paths:
            enforce_ai_document_page_limit(paths[0])

        # Failed uploads never spend quota. Keep a reservation for queued AI
        # work so that failure can refund the day on which it was submitted.
        subject = f"user:{user_id}" if user_id else f"ip:{quota_ip}"
        usage_day = date.today().isoformat()
        limit = FREE_TIER_DAILY_LIMIT if user_tier == "free" else None
        usage_today = persistence.reserve_daily_usage(subject, limit, usage_day)
        if usage_today is None:
            limit_response = _quota_limit_response(get_daily_usage(subject), user_tier, bool(user_id))
            raise HTTPException(402, json.loads(limit_response.body)["detail"])
        reservation = (subject, usage_day)
        usage_refunded = False
        submission_recorded = False
        try:
            if idempotency_key:
                submission_recorded = persistence.record_app_job_submission(
                    idempotency_key, _app_job_submission_subject(request, user_id), job_id,
                    guest_token, ttl=JOB_TTL_SECONDS,
                )
            if idempotency_key and not submission_recorded:
                persistence.refund_daily_usage(subject, usage_day)
                usage_refunded = True
                update_job(job_id, status="failed", error="Duplicate idempotent submission discarded.")
                shutil.rmtree(job_dir, ignore_errors=True)
                delete_job_record(job_id)
                existing = _existing_idempotent_app_job(request, response, user_id, idempotency_key)
                if existing:
                    return existing
                raise HTTPException(409, "The submission key was already claimed. Retry with a new key.")
            executor.submit(run_job, job_id, operation, paths, parsed_options, user_id, reservation)
        except Exception:
            if not usage_refunded:
                persistence.refund_daily_usage(subject, usage_day)
            if submission_recorded:
                persistence.delete_app_job_submission(idempotency_key)
            raise
        logger.info(
            "job_upload phase=enqueued job_id=%s operation=%s file_count=%d total_bytes=%d elapsed_ms=%d",
            job_id, operation, len(paths), sum(path.stat().st_size for path in paths),
            int((time.monotonic() - upload_started_at) * 1000),
        )
        response.headers["X-Paperplane-Operations-Today"] = str(usage_today)
        return {
            "job_id": job_id,
            "status": "queued",
            "status_url": f"/api/jobs/{job_id}",
            "download_url": f"/api/jobs/{job_id}/download"
        }
    except HTTPException as error:
        update_job(job_id, status="failed", error=str(error.detail))
        for upload in files:
            try:
                upload.file.close()
            except Exception:
                pass
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
        _cleanup_upload_path(job_dir, is_directory=True)
        raise HTTPException(error.status_code, error.detail) from None
    except Exception as error:
        update_job(job_id, status="failed", error=str(error))
        for upload in files:
            try:
                upload.file.close()
            except Exception:
                pass
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
        _cleanup_upload_path(job_dir, is_directory=True)
        raise HTTPException(422, str(error)) from error


@app.get("/api/jobs/{job_id}/download")
def download(
    job_id: str,
    request: Request,
    user_id: str | None = Depends(current_user)
):
    _assert_expected_user_identity(request, user_id)
    directory = JOBS / job_id
    cookie_key = f"guest_job_{job_id}"
    effective_token = request.cookies.get(cookie_key) or request.headers.get("X-Guest-Token")
    row = get_job(job_id, user_id=user_id, guest_token=effective_token)
    if not row:
        raise HTTPException(404, "Job not found.")
    if row["status"] != "completed":
        raise HTTPException(409, f"Job is {row['status']}.")

    def owner_scoped_file(path: Path, filename: str) -> FileResponse:
        file_response = FileResponse(path, filename=filename, media_type="application/octet-stream")
        if not row["user_id"]:
            if not consume_guest_job_token(job_id, effective_token or "", grace_seconds=600):
                raise HTTPException(404, "Job not found.")
            if request.cookies.get(cookie_key):
                file_response.set_cookie(
                    key=cookie_key,
                    value=effective_token or "",
                    max_age=600,
                    path="/",
                    httponly=True,
                    secure=SECURE_COOKIES,
                    samesite=COOKIE_SAMESITE,
                )
        return file_response

    out_name = row["output_name"] or "document.pdf"
    if row["output_name"]:
        target = (directory / row["output_name"]).resolve()
        if target.is_relative_to(directory.resolve()) and target.exists():
            return owner_scoped_file(target, out_name)

    # Fallback only to real non-input artifacts (never re-serve staged `{uuid}_` uploads)
    if directory.exists():
        upload_prefix_re = re.compile(r"^[0-9a-fA-F]{32}_")
        candidates = [
            p for p in directory.iterdir()
            if p.is_file()
            and not p.name.endswith(".tmp")
            and not p.name.startswith(".job-")
            and not upload_prefix_re.match(p.name)
        ]
        if candidates:
            cand = candidates[-1].resolve()
            if cand.is_relative_to(directory.resolve()) and cand.exists():
                clean_name = converters.clean_display_filename(cand.name, cand.name)
                return owner_scoped_file(cand, clean_name)

    raise HTTPException(404, "Job output not found or expired.")


@app.delete("/api/jobs/{job_id}")
def delete_job(
    job_id: str,
    request: Request,
    user_id: str | None = Depends(current_user)
):
    _assert_expected_user_identity(request, user_id)
    effective_token = request.cookies.get(f"guest_job_{job_id}") or request.headers.get("X-Guest-Token")
    row = get_job(job_id, user_id=user_id, guest_token=effective_token)
    if not row:
        raise HTTPException(404, "Job not found.")
    directory = JOBS / job_id
    if directory.exists():
        shutil.rmtree(directory, ignore_errors=True)
    delete_job_record(job_id)
    return {"deleted": True}


# ----------------------------------------------------------------------
# Public Paperplane PDF Developer REST API (v1)
# ----------------------------------------------------------------------

def _dev_rate_limit_headers(usage: dict) -> dict[str, str]:
    return {
        "X-RateLimit-Limit": str(usage.get("daily_limit", FREE_API_CALLS_PER_DAY)),
        "X-RateLimit-Remaining": str(usage.get("calls_remaining", 0)),
        "X-RateLimit-Reset": str(usage.get("reset_timestamp", 0)),
        "X-RateLimit-AI-Limit": str(usage.get("ai_limit", FREE_AI_CALLS_PER_DAY)),
        "X-RateLimit-AI-Remaining": str(usage.get("ai_remaining", 0)),
    }


@app.get("/api/v1/operations", tags=["Developer API v1"])
def list_v1_operations():
    """Lists all available PDF operations and their capabilities."""
    catalog = []
    for op_name, op_info in OPERATIONS.items():
        catalog.append({
            "operation": op_name,
            "label": op_info.get("label", op_name),
            "category": op_info.get("category", "General"),
            "accepts": op_info.get("accept", "pdf"),
            "implemented": bool(op_info.get("implemented", False)),
            "description": op_info.get("description", "")
        })
    return {
        "total_operations": len(catalog),
        "operations": catalog
    }


@app.get("/api/v1/account/usage", tags=["Developer API v1"])
def developer_account_usage(user_id: str = Depends(require_developer_key)):
    """Returns the authenticated developer account's daily API allowance and current usage."""
    usage = get_developer_api_usage(user_id)
    return JSONResponse(usage, headers=_dev_rate_limit_headers(usage))


@app.post("/api/v1/jobs", status_code=202, tags=["Developer API v1"])
async def create_v1_job(
    request: Request,
    operation: str = Form(...),
    options: str = Form("{}"),
    files: list[UploadFile] = File(default=[]),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: str = Depends(require_developer_key)
):
    """
    Submits a new PDF processing job to the Paperplane REST API engine.
    Supports Idempotency-Key header, daily free tier quota enforcement, and concurrency controls.
    """
    # 1. Idempotency Check
    if idempotency_key:
        cached_job_id = get_idempotent_job(idempotency_key, user_id)
        if cached_job_id:
            existing_job = get_job(cached_job_id, user_id=user_id)
            if existing_job:
                usage = get_developer_api_usage(user_id)
                return JSONResponse(
                    {
                        "job_id": existing_job["id"],
                        "operation": existing_job["operation"],
                        "status": existing_job["status"],
                        "idempotent": True,
                        "status_url": f"/api/v1/jobs/{existing_job['id']}",
                        "download_url": f"/api/v1/jobs/{existing_job['id']}/download",
                        "created_at": existing_job["created_at"],
                    },
                    status_code=200,
                    headers=_dev_rate_limit_headers(usage)
                )

    # 2. Pre-validate operation
    if operation not in OPERATIONS:
        raise HTTPException(400, f"Unknown operation: '{operation}'. See /api/v1/operations for available tools.")

    if not OPERATIONS[operation].get("implemented", False):
        raise HTTPException(501, OPERATIONS[operation].get("description", "Operation not currently implemented."))
    if operation == "translate" and not translation_ai_available():
        raise HTTPException(503, "AI translation is unavailable because the Paperplane AI translation service is not configured or enabled.")

    is_ai = operation in {"summarize", "ai_chat", "ai_extract", "translate"}

    # 3. Read and check file sizes
    if operation != "html_to_pdf" and not files:
        raise HTTPException(400, "Please supply at least one input file in the 'files' multipart form field.")

    batch_limit = max_batch_files_for_tier(get_user_tier(user_id))
    max_files = batch_limit if operation in {"merge", "jpg_to_pdf", "scan_pdf"} else {"compare": 2, "photo_merge": min(12, batch_limit)}.get(operation, 1)
    if operation == "photo_merge" and len(files) < 2:
        raise HTTPException(400, "Select at least two photos to merge.")
    if len(files) > max_files:
        raise HTTPException(400, f"Operation '{operation}' accepts at most {max_files} input file(s).")

    staging_dir = Path(tempfile.mkdtemp(prefix="paperplane-upload-"))
    staged_files: list[tuple[str, Path]] = []
    total_bytes = 0
    try:
        for f in files:
            original_name = f.filename or "input.pdf"
            staged_path = staging_dir / f"{uuid.uuid4().hex}_{Path(original_name).name}"
            total_bytes += await save_upload_spooled_async(f, staged_path, max_bytes=upload_limit_bytes_for_user(user_id))
            staged_files.append((original_name, staged_path))
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    # 4. Quota and Concurrency Check
    allowed, quota_err, usage = check_and_consume_developer_quota(
        user_id,
        is_ai=is_ai,
        file_size_bytes=total_bytes
    )
    if not allowed:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise HTTPException(
            status_code=429,
            detail={
                "code": "QUOTA_EXHAUSTED",
                "message": quota_err,
                "usage": usage
            },
            headers=_dev_rate_limit_headers(usage)
        )

    # 5. Parse options
    try:
        parsed_options = parse_options(options)
    except Exception as parse_err:
        shutil.rmtree(staging_dir, ignore_errors=True)
        refund_developer_quota(user_id, is_ai=is_ai)
        raise HTTPException(400, f"Invalid options JSON: {parse_err}") from parse_err
    if operation == "translate":
        target_language = str(parsed_options.get("target_language", "es")).strip() or "es"
        if not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,8})?", target_language):
            shutil.rmtree(staging_dir, ignore_errors=True)
            refund_developer_quota(user_id, is_ai=is_ai)
            raise HTTPException(422, "Choose a supported target language.")

    if operation == "pdf_to_markdown" and staged_files:
        # Preserve the user-visible upload name for the Markdown H1; staged
        # paths include random job identifiers and must not leak into exports.
        parsed_options["_original_filename"] = Path(staged_files[0][0].replace("\\", "/")).name

    # 6. Create Job and Disk Directory
    job_id, _ = persist_job(operation, user_id, JOB_TTL_SECONDS)
    if idempotency_key:
        record_idempotent_job(idempotency_key, user_id, job_id, ttl=JOB_TTL_SECONDS)

    job_dir = JOBS / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    expected = OPERATIONS[operation]["accept"]
    try:
        saved_paths = []
        for orig_name, staged_path in staged_files:
            safe_name = Path(orig_name).name
            dest = job_dir / f"{uuid.uuid4().hex}_{safe_name}"
            shutil.move(str(staged_path), str(dest))
            validate_upload(dest, expected, operation)
            saved_paths.append(dest)
        if operation in {"translate", "summarize", "ai_extract", "ai_chat"} and saved_paths:
            enforce_ai_document_page_limit(saved_paths[0])

        executor.submit(run_job, job_id, operation, saved_paths, parsed_options, user_id)
        return JSONResponse(
            {
                "job_id": job_id,
                "operation": operation,
                "status": "queued",
                "status_url": f"/api/v1/jobs/{job_id}",
                "download_url": f"/api/v1/jobs/{job_id}/download",
                "created_at": time.time(),
                "expires_in_seconds": JOB_TTL_SECONDS
            },
            status_code=202,
            headers=_dev_rate_limit_headers(usage)
        )
    except HTTPException as http_err:
        refund_developer_quota(user_id, is_ai=is_ai)
        update_job(job_id, status="failed", error=str(http_err.detail))
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception as upload_err:
        refund_developer_quota(user_id, is_ai=is_ai)
        update_job(job_id, status="failed", error=str(upload_err))
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(422, f"Failed to accept input files: {upload_err}") from upload_err
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


@app.get("/api/v1/jobs/{job_id}", tags=["Developer API v1"])
def get_v1_job(job_id: str, user_id: str = Depends(require_developer_key)):
    """Retrieves the status, progress, error, and artifact metadata of a specific developer job."""
    row = get_job(job_id, user_id=user_id)
    if not row:
        raise HTTPException(404, "Job not found or access denied.")
    usage = get_developer_api_usage(user_id)
    job_data = dict(row)
    job_data.pop("guest_token", None)
    job_data["status_url"] = f"/api/v1/jobs/{job_id}"
    job_data["download_url"] = f"/api/v1/jobs/{job_id}/download"
    return JSONResponse(job_data, headers=_dev_rate_limit_headers(usage))


@app.get("/api/v1/jobs/{job_id}/download", tags=["Developer API v1"])
def download_v1_job_output(job_id: str, user_id: str = Depends(require_developer_key)):
    """Downloads the verified output artifact produced by a completed developer job."""
    directory = JOBS / job_id
    row = get_job(job_id, user_id=user_id)
    if not row:
        raise HTTPException(404, "Job not found or access denied.")
    if row["status"] != "completed":
        raise HTTPException(409, f"Job status is '{row['status']}'. Output can only be downloaded once completed.")

    if row["output_name"]:
        target = (directory / row["output_name"]).resolve()
        if target.is_relative_to(directory.resolve()) and target.exists():
            return FileResponse(target, filename=row["output_name"])

    if directory.exists():
        candidates = [p for p in directory.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
        if candidates:
            cand = candidates[-1].resolve()
            if cand.is_relative_to(directory.resolve()) and cand.exists():
                return FileResponse(cand, filename=cand.name)

    raise HTTPException(404, "Job output artifact not found or expired.")


@app.delete("/api/v1/jobs/{job_id}", tags=["Developer API v1"])
def delete_v1_job(job_id: str, user_id: str = Depends(require_developer_key)):
    """Cancels or deletes a job and purges its stored files."""
    row = get_job(job_id, user_id=user_id)
    if not row:
        raise HTTPException(404, "Job not found or access denied.")
    directory = JOBS / job_id
    if directory.exists():
        shutil.rmtree(directory, ignore_errors=True)
    update_job(job_id, status="cancelled", error="Cancelled by user via API.")
    return {"deleted": True, "job_id": job_id}


# Developer API Key Management Endpoints (v1 & legacy developer alias)
@app.get("/api/v1/keys", tags=["Developer API v1"])
@app.get("/api/developer/keys", tags=["Developer Keys"])
def list_keys_endpoint(request: Request, user_id: str | None = Depends(current_user)):
    effective_user_id = user_id or authenticate(request.cookies.get("paperplane_token"))
    if not effective_user_id:
        raise HTTPException(401, "Authentication required to manage API keys.")
    return {"keys": list_api_keys(effective_user_id)}


@app.post("/api/v1/keys", tags=["Developer API v1"])
@app.post("/api/developer/keys", tags=["Developer Keys"])
async def create_key_endpoint(
    request: Request,
    user_id: str | None = Depends(current_user)
):
    effective_user_id = user_id or authenticate(request.cookies.get("paperplane_token"))
    if not effective_user_id:
        raise HTTPException(401, "Authentication required to generate an API key.")
    tier = get_user_tier(effective_user_id)
    if tier not in ("developer", "cyber_cafe"):
        raise HTTPException(403, "API key creation requires the All-In-One Pro & Developer plan.")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json":
        try:
            body = await request.json()
        except ValueError as error:
            raise HTTPException(400, "Invalid JSON request.") from error
        if not isinstance(body, dict):
            raise HTTPException(400, "Request must be a JSON object.")
    else:
        body = await request.form()
    name = str(body.get("name") or "Default API Key").strip()
    if not name or len(name) > 100:
        raise HTTPException(400, "Key name must be between 1 and 100 characters.")
    key_id, raw_key = create_api_key(effective_user_id, name)
    return {
        "id": key_id,
        "key_id": key_id,
        "name": name,
        "tier": tier,
        "api_key": raw_key,
        "key_prefix": raw_key[:12] + "...",
        "created_at": time.time(),
        "warning": "Copy your secret API key now. It cannot be displayed again."
    }


@app.delete("/api/v1/keys/{key_id}", tags=["Developer API v1"])
@app.delete("/api/developer/keys/{key_id}", tags=["Developer Keys"])
def revoke_key_endpoint(
    key_id: str,
    request: Request,
    user_id: str | None = Depends(current_user)
):
    effective_user_id = user_id or authenticate(request.cookies.get("paperplane_token"))
    if not effective_user_id:
        raise HTTPException(401, "Authentication required to revoke an API key.")
    success = revoke_api_key(key_id, effective_user_id)
    if not success:
        raise HTTPException(404, "API key not found or already revoked.")
    return {"revoked": True, "key_id": key_id}


# Direct AI Endpoints for Developers
async def _execute_v1_ai_pdf_request(
    file: UploadFile,
    user_id: str,
    worker: Callable[[Path], Any],
) -> JSONResponse:
    """Validate, enforce page cap & developer quota, and run blocking AI inference in a worker thread."""
    temp_dir = Path(tempfile.mkdtemp(prefix="paperplane-upload-"))
    tmp_path = temp_dir / "input.pdf"
    try:
        file_size = await save_upload_spooled_async(file, tmp_path, max_bytes=upload_limit_bytes_for_user(user_id))
        enforce_ai_document_page_limit(tmp_path)
        allowed, quota_err, usage = check_and_consume_developer_quota(
            user_id, is_ai=True, file_size_bytes=file_size
        )
        if not allowed:
            raise HTTPException(429, detail=quota_err, headers=_dev_rate_limit_headers(usage))
        try:
            payload = await asyncio.to_thread(worker, tmp_path)
        except Exception as err:
            if ai_engine.is_ai_busy_error(err):
                raise HTTPException(
                    503,
                    detail=ai_engine.AI_BUSY_MESSAGE,
                    headers={"Retry-After": "15", **_dev_rate_limit_headers(usage)},
                ) from err
            raise
        return JSONResponse(payload, headers=_dev_rate_limit_headers(usage))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/v1/ai/summarize", tags=["Developer AI"])
async def api_v1_ai_summarize(
    file: UploadFile = File(...),
    user_id: str = Depends(require_developer_key)
):
    """Summarizes an uploaded PDF using document-grounded AI inference."""
    return await _execute_v1_ai_pdf_request(
        file, user_id, lambda path: {"summary": ai_engine.summarize_pdf(path)}
    )


@app.post("/api/v1/ai/extract", tags=["Developer AI"])
async def api_v1_ai_extract(
    file: UploadFile = File(...),
    doc_type: str = Form("auto"),
    user_id: str = Depends(require_developer_key)
):
    """Extracts structured entities from an uploaded PDF using AI inference."""
    return await _execute_v1_ai_pdf_request(
        file, user_id, lambda path: ai_engine.extract_metadata_entities(path, doc_type=doc_type)
    )


def _remove_ai_identity_fields(value: Any) -> Any:
    """Remove upstream identity fields recursively from public AI JSON contracts."""
    hidden_keys = {"provider", "provider_name", "model", "model_name", "upstream_provider", "upstream_model"}
    if isinstance(value, dict):
        return {
            key: _remove_ai_identity_fields(item)
            for key, item in value.items()
            if str(key).casefold() not in hidden_keys
        }
    if isinstance(value, list):
        return [_remove_ai_identity_fields(item) for item in value]
    return value


@app.post("/api/v1/ai/chat", tags=["Developer AI"])
async def api_v1_ai_chat(
    file: UploadFile = File(...),
    question: str = Form(...),
    user_id: str = Depends(require_developer_key)
):
    """Answers questions grounded in the content of the uploaded PDF with page citations."""
    return await _execute_v1_ai_pdf_request(
        file, user_id, lambda path: _remove_ai_identity_fields(ai_engine.chat_with_pdf(path, question))
    )


@app.get("/api/v1/ai/test-connection", tags=["Developer AI"])
@app.post("/api/v1/ai/test-connection", tags=["Developer AI"])
def test_ai_connection(user_id: str = Depends(require_developer_key)):
    """
    Explicit authenticated connectivity test for the configured AI service.
    Returns status and diagnostic details without exposing API secrets.
    """
    result = ai_engine.test_bluesminds_connectivity()
    return _remove_ai_identity_fields(result)


@app.get("/developers", response_class=HTMLResponse, tags=["Web Pages"])
def developers_page(request: Request):
    return render_web_page(request, landing_slug="developers")


# ----------------------------------------------------------------------
# Web Interface Hosting
# ----------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return render_web_page(request)


@app.post("/", include_in_schema=False)
async def index_post_return(request: Request):
    """Convert cross-site gateway POST redirects into a 303 GET so SameSite=Lax cookies stay attached."""
    billing = str(request.query_params.get("billing") or "").strip().lower()
    order_id = str(request.query_params.get("order_id") or "").strip()
    if not order_id or not billing:
        try:
            form = await request.form()
            order_id = order_id or str(form.get("order_id") or "").strip()
            if not billing and order_id:
                billing = "return"
            else:
                billing = billing or str(form.get("billing") or "").strip().lower()
        except Exception:
            pass
    if billing == "return" and re.fullmatch(r"[A-Za-z0-9_-]{4,96}", order_id or ""):
        target = f"/?billing=return&order_id={urllib.parse.quote(order_id, safe='')}"
    else:
        target = "/"
    return RedirectResponse(url=target, status_code=303, headers={"Cache-Control": "no-store"})


@app.get("/download", response_class=HTMLResponse, tags=["Web Pages"])
@app.get("/apps", response_class=HTMLResponse, tags=["Web Pages"])
def download_page(request: Request):
    page_slug = request.url.path.strip("/").lower()
    return render_web_page(request, landing_slug=page_slug if page_slug in {"download", "apps"} else "download")


@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
@app.get("/signin", response_class=HTMLResponse, include_in_schema=False)
@app.get("/signup", response_class=HTMLResponse, include_in_schema=False)
@app.get("/register", response_class=HTMLResponse, include_in_schema=False)
def auth_entry_page(request: Request):
    return render_web_page(request, landing_slug="tool-desk")


@app.get("/tool-desk", response_class=HTMLResponse, include_in_schema=False)
def tool_desk_page(request: Request):
    return render_web_page(request, landing_slug="tool-desk")


@app.get("/tools", include_in_schema=False)
def legacy_tools_redirect():
    return RedirectResponse(url="/tool-desk", status_code=301)


@app.get("/all-tools", include_in_schema=False)
def all_tools_redirect():
    return RedirectResponse(url="/tool-desk", status_code=301)


@app.get("/studio", response_class=HTMLResponse, include_in_schema=False)
def studio_workspace_page(request: Request):
    return render_web_page(request, landing_slug="studio")


@app.get("/settings", response_class=HTMLResponse, include_in_schema=False)
def settings_page(request: Request):
    return render_web_page(request, landing_slug="settings")


@app.get("/pricing", response_class=HTMLResponse, include_in_schema=False)
def pricing_page(request: Request):
    return render_web_page(request, landing_slug="pricing")


@app.get("/dashboard", include_in_schema=False)
def dashboard_redirect():
    resp = RedirectResponse(url="/tool-desk", status_code=301)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    resp.set_cookie(
        key="paperplane_dashboard_notice",
        value="1",
        max_age=30,
        httponly=False,
        samesite=COOKIE_SAMESITE,
        secure=SECURE_COOKIES,
        path="/",
    )
    return resp


@app.get("/ai-docs", include_in_schema=False)
def ai_docs_redirect():
    return RedirectResponse(url="/ai-intelligence", status_code=301)


@app.get("/tools/{tool_slug}", include_in_schema=False)
def legacy_nested_tool(tool_slug: str):
    canonical = LEGACY_SLUG_REDIRECTS.get(tool_slug, tool_slug)
    if canonical not in SLUG_TO_OPERATION:
        raise HTTPException(404, "Tool not found.")
    return RedirectResponse(url=f"/{canonical}", status_code=301)


@app.get("/privacy", response_class=HTMLResponse)
def privacy_route(request: Request):
    return render_web_page(request, landing_slug="privacy")


@app.get("/terms", response_class=HTMLResponse)
def terms_route(request: Request):
    return render_web_page(request, landing_slug="terms")


@app.get("/cookies", response_class=HTMLResponse)
def cookies_route(request: Request):
    return render_web_page(request, landing_slug="cookies")


@app.get("/data-deletion", response_class=HTMLResponse)
def data_deletion_route(request: Request):
    return render_web_page(request, landing_slug="data-deletion")


@app.get("/dmca", response_class=HTMLResponse)
def dmca_route(request: Request):
    return render_web_page(request, landing_slug="dmca")


@app.get("/accessibility", response_class=HTMLResponse)
def accessibility_route(request: Request):
    return render_web_page(request, landing_slug="accessibility")


@app.get("/grievance", response_class=HTMLResponse)
def grievance_route(request: Request):
    return render_web_page(request, landing_slug="grievance")


@app.get("/gdpr", include_in_schema=False)
def gdpr_alias_redirect():
    return RedirectResponse(url="/privacy#gdpr-rights", status_code=301)


@app.get("/disclaimer", include_in_schema=False)
def disclaimer_alias_redirect():
    return RedirectResponse(url="/terms#service-disclaimer", status_code=301)


@app.get("/reset-password", response_class=HTMLResponse)
def reset_password_page(request: Request):
    return render_web_page(request, landing_slug="reset-password")


@app.get("/docs", include_in_schema=False)
def docs_redirect():
    return RedirectResponse(url="/spec/swagger")


@app.get("/api-docs", include_in_schema=False)
def api_docs_help_fallback():
    return RedirectResponse(url="/spec/swagger")


@app.get("/api/docs", include_in_schema=False)
def api_slash_docs_redirect():
    return RedirectResponse(url="/spec/swagger", status_code=301)


@app.get("/refunds", include_in_schema=False)
def refunds_alias_redirect():
    return RedirectResponse(url="/refund", status_code=301)


@app.get("/results", include_in_schema=False)
def results_alias_redirect():
    return RedirectResponse(url="/history", status_code=301)


@app.get("/spec/openapi.json", include_in_schema=False)
def public_openapi_schema():
    """Publish the generated API contract without exposing application data or credentials."""
    return JSONResponse(app.openapi())


@app.get("/spec/swagger", response_class=HTMLResponse, include_in_schema=False)
def public_swagger_reference():
    response = get_swagger_ui_html(
        openapi_url="/spec/openapi.json",
        title="Paperplane API — Swagger UI",
        swagger_favicon_url="/favicon.ico",
    )
    html = response.body.decode("utf-8")
    html, replaced = re.subn(
        r"<script>\s*const ui = SwaggerUIBundle\(.*?</script>",
        '<script src="/assets/swagger-init.js"></script>',
        html,
        count=1,
        flags=re.DOTALL,
    )
    if replaced != 1:
        raise RuntimeError("Swagger UI initialization template changed unexpectedly.")
    html, mount_replaced = re.subn(
        r'<div id="swagger-ui">\s*</div>',
        '<div id="swagger-ui"><div id="swagger-ui-loading" role="status" aria-live="polite">Loading interactive API documentation…</div></div>',
        html,
        count=1,
    )
    if mount_replaced != 1:
        raise RuntimeError("Swagger UI mount template changed unexpectedly.")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/spec/redoc", response_class=HTMLResponse, include_in_schema=False)
def public_redoc_reference():
    return get_redoc_html(
        openapi_url="/spec/openapi.json",
        title="Paperplane API — ReDoc",
        redoc_favicon_url="/favicon.ico",
    )


if DISABLE_DOCS:
    @app.get("/redoc", include_in_schema=False)
    def redoc_redirect():
        return RedirectResponse(url="/spec/redoc")


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "service": "Paperplane PDF Platform",
        "version": app.version,
        "timestamp": time.time(),
    }


@app.get("/manifest.webmanifest", include_in_schema=False)
def web_app_manifest():
    manifest_path = ROOT / "web" / "assets" / "manifest.webmanifest"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Web app manifest is unavailable.")
    return FileResponse(
        manifest_path,
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/service-worker.js", include_in_schema=False)
@app.get("/sw.js", include_in_schema=False)
def service_worker_script():
    worker_path = ROOT / "web" / "assets" / "service-worker.js"
    if not worker_path.is_file():
        raise HTTPException(status_code=404, detail="App shell worker is unavailable.")
    return FileResponse(
        worker_path,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/api/health/persistence", include_in_schema=False)
def persistence_health(_: None = Depends(_require_admin)):
    """Expose resolved persistence diagnostics only to an MFA-authenticated owner."""
    return _persistence_snapshot()


@app.get("/favicon.ico")
def favicon_icon():
    fav_file = ROOT / "web" / "assets" / "favicon.svg"
    if fav_file.exists():
        return FileResponse(fav_file, media_type="image/svg+xml")
    return Response(status_code=204)



app.mount("/assets", StaticFiles(directory=ROOT / "web" / "assets"), name="assets")


@app.get("/robots.txt", include_in_schema=False)
def robots_txt(request: Request):
    site_url = public_site_url(request)
    body = "\n".join(
        [
            "User-agent: *",
            "Allow: /",
            "Disallow: /api/",
            "Disallow: /api-docs",
            "Disallow: /redoc",
            "Disallow: /spec/",
            f"Sitemap: {site_url}/sitemap.xml",
            "",
        ]
    )
    return Response(content=body, media_type="text/plain")


@app.get("/ads.txt", include_in_schema=False)
def ads_txt():
    publisher_id = os.getenv("PAPERPLANE_ADSENSE_PUBLISHER_ID", "").strip()
    if publisher_id and publisher_id != "pub-XXXXXXXXXXXXXXXX":
        content = f"google.com, {publisher_id}, DIRECT, f08c47fec0942fa0\n"
    else:
        content = "# Paperplane PDF ads.txt — configure PAPERPLANE_ADSENSE_PUBLISHER_ID in production.\n"
    return Response(content=content, media_type="text/plain")


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request):
    site_url = public_site_url(request)
    paths = ["/", "/tool-desk", "/studio"]
    paths.extend(f"/{slug}" for slug in OPERATION_SLUGS.values())
    paths.extend(f"/{slug}" for slug in SEO_LANDING_PAGES)
    paths.extend(("/pricing", "/faq", "/ai-intelligence"))
    paths = list(dict.fromkeys(paths))
    urls = "".join(
        f"<url><loc>{html_escape(site_url + path, quote=True)}</loc><changefreq>weekly</changefreq><priority>{'1.0' if path != '/' else '1.0'}</priority></url>"
        for path in paths
    )
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    return Response(content=xml, media_type="application/xml")


LEGACY_SLUG_REDIRECTS = {
    "metadata": "pdf-metadata",
    "resize-photo": "resize-image-dimensions",
    "photo-resize": "resize-image-dimensions",
    "compress-photo": "compress-image-online",
    "photo-compress": "compress-image-online",
    "compress-photos": "compress-image-online",
    "ai-chat": "ai-pdf-chat",
    "chat-pdf": "ai-pdf-chat",
    "pdf-chat": "ai-pdf-chat",
    "plans": "pricing",
    "billing": "pricing",
    "scan-pdf": "scan-to-pdf",
    "fill-form": "fill-pdf-form",
    "ai-translate": "translate-pdf",
    "ai-summarize": "summarize-pdf",
    "remove-pages": "remove-pages-pdf",
    "exam-photo-signature-resizer": "ssc-photo-resizer",
    "mask-aadhaar": "mask-aadhaar-card-online",
    "flatten-pdf-forms": "flatten-pdf",
    "page-numbers": "add-page-numbers-to-pdf",
    "add-page-numbers": "add-page-numbers-to-pdf",
    "smart-metadata": "extract-pdf-data",
    "extract-metadata": "extract-pdf-data",
    "compress": "compress-pdf",
    "merge": "merge-pdf",
    "split": "split-pdf",
    "organize": "organize-pdf",
    "rotate": "rotate-pdf",
    "repair": "repair-pdf",
    "ocr": "ocr-pdf",
    "watermark": "watermark-pdf",
    "protect": "protect-pdf",
    "unlock": "unlock-pdf",
    "sign": "sign-pdf",
    "extract-pages": "split-pdf",
    "grayscale-pdf": "convert-pdf-to-grayscale",
    "pdf-to-ppt": "pdf-to-powerpoint",
    "ppt-to-pdf": "powerpoint-to-pdf",
    "png-to-pdf": "jpg-to-pdf",
    "image-to-pdf": "jpg-to-pdf",
    "images-to-pdf": "jpg-to-pdf",
    "compress-pdf-to-500kb": "compress-pdf",
    "delete-pages": "remove-pages-pdf",
    "delete-pdf-pages": "remove-pages-pdf",
    "reorder-pdf": "organize-pdf",
    "reorder-pages": "organize-pdf",
    "edit": "edit-pdf",
    "pdf-converter": "convert-pdf",
    "compress-image": "compress-image-online",
    "resize-image": "resize-image-dimensions",
    "merge-photos": "merge-photos-online",
    "page-organizer": "organize-pdf",
    "add-text": "edit-pdf",
    "add-text-stamps": "edit-pdf",
    "exam-resizer": "ssc-photo-resizer",
}


@app.api_route("/admin", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
def admin_portal_page():
    """Visual admin portal for the platform owner with 3-factor authentication and visual analytics."""
    return HTMLResponse(content="""<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>Admin Console — Paperplane PDF</title>
  <style>
    :root {
      --bg: #0b1113;
      --card-bg: #141f22;
      --card-border: #26373b;
      --text: #f0f5f4;
      --text-muted: #8ca3a2;
      --accent: #ff4b26;
      --accent-hover: #e03e1b;
      --pro-color: #fbbf24;
      --dev-color: #c084fc;
      --free-color: #94a3b8;
      --green: #10b981;
      --red: #ef4444;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
    }
    header {
      background: #111a1d;
      border-bottom: 1px solid var(--card-border);
      padding: 14px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .logo-badge {
      display: flex;
      align-items: center;
      gap: 12px;
      font-size: 18px;
      font-weight: 700;
    }
    .logo-icon {
      width: 34px;
      height: 34px;
      background: var(--accent);
      border-radius: 8px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-weight: 900;
      color: #fff;
    }
    .env-tag {
      font-size: 11px;
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 6px;
      background: #1c2b2f;
      color: var(--green);
      border: 1px solid #23483f;
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .header-actions {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .btn {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      color: var(--text);
      padding: 8px 16px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      text-decoration: none;
      transition: all 0.15s;
    }
    .btn:hover { background: #1c2b2f; border-color: #385055; }
    .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
    .btn-primary:hover { background: var(--accent-hover); }
    .btn-danger { background: #3b1414; border-color: #632323; color: #ff8585; }
    .btn-danger:hover { background: #4a1919; }

    main {
      flex: 1;
      max-width: 1340px;
      width: 100%;
      margin: 0 auto;
      padding: 28px 24px;
    }

    /* Auth Screens Container */
    .auth-card {
      max-width: 480px;
      margin: 60px auto;
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 16px;
      padding: 36px;
      text-align: center;
      box-shadow: 0 16px 40px rgba(0,0,0,0.5);
    }
    .auth-card h1 { font-size: 22px; margin-bottom: 8px; }
    .auth-card p { color: var(--text-muted); font-size: 13.5px; margin-bottom: 24px; line-height: 1.5; }

    /* Input with Eye toggle */
    .field-group {
      text-align: left;
      margin-bottom: 16px;
    }
    .field-label {
      font-size: 12px;
      font-weight: 600;
      color: var(--text-muted);
      margin-bottom: 6px;
      display: block;
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .input-wrapper {
      position: relative;
      display: flex;
      align-items: center;
    }
    .input-field {
      width: 100%;
      padding: 12px 42px 12px 14px;
      background: #0f1618;
      border: 1px solid var(--card-border);
      border-radius: 8px;
      color: var(--text);
      font-size: 14px;
      outline: none;
      transition: border-color 0.15s;
    }
    .input-field:focus { border-color: var(--accent); }
    .toggle-eye {
      position: absolute;
      right: 12px;
      background: none;
      border: none;
      color: var(--text-muted);
      cursor: pointer;
      font-size: 16px;
      padding: 4px;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .toggle-eye:hover { color: #fff; }

    .error-msg {
      color: #f87171;
      background: #3b1414;
      border: 1px solid #7f1d1d;
      padding: 10px 14px;
      border-radius: 8px;
      font-size: 13px;
      margin-bottom: 16px;
      display: none;
      text-align: left;
    }
    .info-note {
      font-size: 12px;
      color: var(--text-muted);
      background: #0f181a;
      border: 1px dashed var(--card-border);
      padding: 10px 12px;
      border-radius: 8px;
      margin-bottom: 20px;
      text-align: left;
      line-height: 1.4;
    }

    /* Lockout Screen */
    #lockout-screen {
      border-color: #ef4444;
      background: #1c0f0f;
    }

    /* Environment Live Banner */
    .system-banner {
      background: #101c1e;
      border: 1px solid #1e3a3f;
      border-radius: 10px;
      padding: 12px 18px;
      margin-bottom: 24px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      font-size: 13px;
    }
    .system-banner strong { color: var(--green); }

    /* Dashboard Metrics Grid */
    .metric-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 16px;
      margin-bottom: 28px;
    }
    .metric-card {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 20px;
      position: relative;
    }
    .metric-card .title {
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: var(--text-muted);
      margin-bottom: 6px;
    }
    .metric-card .value {
      font-size: 28px;
      font-weight: 800;
      color: var(--text);
    }
    .metric-card .sub {
      font-size: 12px;
      color: var(--text-muted);
      margin-top: 4px;
    }

    /* Visual Analytics Section */
    .analytics-section {
      display: grid;
      grid-template-columns: 2fr 1fr;
      gap: 20px;
      margin-bottom: 28px;
    }
    @media (max-width: 900px) {
      .analytics-section { grid-template-columns: 1fr; }
    }
    .analytics-section > .chart-card { min-width: 0; }
    .bar-chart-container {
      inline-size: 100%;
      min-width: 0;
      overflow-x: auto;
      overscroll-behavior-inline: contain;
    }
    .bar-chart-container .bar-col { flex: 0 0 24px; }
    .table-container:focus-visible,
    .bar-chart-container:focus-visible {
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }
    @media (max-width: 600px) {
      header {
        flex-wrap: wrap;
        gap: 12px;
        padding: 12px 16px;
      }
      .tabs {
        flex-wrap: wrap;
        min-width: 0;
        max-width: 100%;
      }
      .tab-btn { flex: 1 1 95px; }
      .header-actions {
        flex-wrap: wrap;
        margin-inline-start: auto;
      }
      main { padding: 20px 14px; }
      .chart-card { padding: 14px; }
      .chart-card h3 { flex-wrap: wrap; gap: 8px; }
    }
    .chart-card {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 20px;
    }
    .chart-card h3 {
      font-size: 14px;
      font-weight: 700;
      color: var(--text);
      margin-bottom: 16px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .bar-chart-container {
      display: flex;
      align-items: flex-end;
      gap: 8px;
      height: 160px;
      padding-top: 20px;
      border-bottom: 1px solid var(--card-border);
    }
    .bar-col {
      flex: 1;
      display: flex;
      flex-direction: column;
      align-items: center;
      height: 100%;
      justify-content: flex-end;
      gap: 6px;
    }
    .bar-fill {
      width: 100%;
      max-width: 28px;
      background: var(--accent);
      border-radius: 4px 4px 0 0;
      min-height: 4px;
      transition: height 0.3s ease;
      cursor: pointer;
    }
    .bar-fill:hover { background: #ff6b4d; }
    .bar-label {
      font-size: 10px;
      color: var(--text-muted);
      text-align: center;
      white-space: nowrap;
    }
    .bar-value {
      font-size: 10px;
      color: #fff;
      font-weight: 700;
    }

    /* Tier Meter Bar */
    .meter-bar {
      height: 16px;
      border-radius: 8px;
      overflow: hidden;
      display: flex;
      background: #111a1d;
      margin-bottom: 16px;
      border: 1px solid var(--card-border);
    }
    .meter-seg-free { background: var(--free-color); height: 100%; }
    .meter-seg-pro { background: var(--pro-color); height: 100%; }
    .meter-seg-dev { background: var(--dev-color); height: 100%; }
    .legend-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
      font-size: 12.5px;
    }
    .legend-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .legend-dot {
      width: 10px;
      height: 10px;
      border-radius: 50%;
      display: inline-block;
      margin-right: 8px;
    }
    .tier-breakdown-table {
      margin-top: 8px;
      font-size: 12.5px;
    }
    .tier-breakdown-table caption.visually-hidden {
      position: absolute;
      inline-size: 1px;
      block-size: 1px;
      padding: 0;
      margin: -1px;
      overflow: hidden;
      clip-path: inset(50%);
      white-space: nowrap;
      border: 0;
    }
    .tier-breakdown-table th,
    .tier-breakdown-table td {
      padding: 6px 4px;
    }
    .tier-breakdown-table td:last-child,
    .tier-breakdown-table th:last-child {
      text-align: right;
    }

    /* Toolbar & Tabs */
    .toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 20px;
    }
    .tabs {
      display: flex;
      background: #10191c;
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 4px;
      gap: 4px;
    }
    .tab-btn {
      padding: 8px 18px;
      background: transparent;
      border: none;
      color: var(--text-muted);
      border-radius: 6px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s;
    }
    .tab-btn.active {
      background: var(--card-bg);
      color: #fff;
      box-shadow: 0 2px 8px rgba(0,0,0,0.3);
    }
    .search-box {
      background: #0f1618;
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 8px 14px;
      color: #fff;
      font-size: 13px;
      min-width: 240px;
    }

    /* Data Tables */
    .table-container {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      overflow-x: auto;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      text-align: left;
    }
    th {
      background: #111a1d;
      padding: 12px 16px;
      color: var(--text-muted);
      font-weight: 600;
      border-bottom: 1px solid var(--card-border);
    }
    td {
      padding: 12px 16px;
      border-bottom: 1px solid #1a282c;
    }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: rgba(255,255,255,0.02); }
    .table-container select {
      background: #0f1618;
      border: 1px solid var(--card-border);
      border-radius: 6px;
      color: var(--text);
      padding: 4px 8px;
      font-size: 12px;
    }

    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
    }
    .badge-free { background: #1e293b; color: #94a3b8; }
    .badge-pro { background: #3b280c; color: #fbbf24; border: 1px solid #78350f; }
    .badge-dev { background: #2e1065; color: #c084fc; border: 1px solid #581c87; }
    .badge-platform { background: #162a26; color: #34d399; }

    /* Filter pills */
    .filter-pills {
      display: flex;
      gap: 6px;
      margin-left: 8px;
    }
    .pill {
      font-size: 11px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 999px;
      cursor: pointer;
      border: 1px solid var(--card-border);
      background: #0f1618;
      color: var(--text-muted);
    }
    .pill.active { background: #26373b; color: #fff; border-color: #3d555c; }

    /* Revenue & Financial Analytics */
    .revenue-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 16px;
      margin-bottom: 24px;
    }
    .revenue-card {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 20px;
    }
    .revenue-card.highlight {
      border-color: #10b981;
      background: #0d221c;
    }
    .revenue-card .title {
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: var(--text-muted);
      margin-bottom: 6px;
    }
    .revenue-card .value {
      font-size: 26px;
      font-weight: 800;
      color: var(--text);
    }
    .revenue-card .sub {
      font-size: 12px;
      color: var(--text-muted);
      margin-top: 4px;
    }

    /* Form Panels for AI & Config */
    .form-panel {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 24px;
      max-width: 760px;
    }
    .form-group {
      margin-bottom: 20px;
      text-align: left;
    }
    .form-select, .form-input {
      width: 100%;
      padding: 10px 14px;
      background: #0f1618;
      border: 1px solid var(--card-border);
      border-radius: 8px;
      color: var(--text);
      font-size: 14px;
      outline: none;
      box-sizing: border-box;
    }
    .form-select:focus, .form-input:focus {
      border-color: var(--accent);
    }
    .form-help {
      font-size: 12px;
      color: var(--text-muted);
      margin-top: 6px;
      line-height: 1.4;
    }
    .btn-xs {
      padding: 4px 8px;
      font-size: 11px;
      border-radius: 6px;
    }
    .star-gold { color: #fbbf24; }
    .star-gray { color: #475569; }
  </style>
</head>
<body>
  <header>
    <div class="logo-badge">
      <div class="logo-icon">P</div>
      <span>Paperplane Admin Console</span>
      <span class="env-tag" id="header-env">Live System</span>
    </div>
    <div class="header-actions" id="header-actions" style="display: none;">
      <span style="font-size: 12px; color: var(--green); display: flex; align-items: center; gap: 4px;">● Session Active</span>
      <button class="btn" id="btn-refresh">🔄 Refresh</button>
      <button class="btn btn-danger" id="btn-logout">Logout</button>
    </div>
  </header>

  <main>
    <!-- Screen 0: Superadmin Email Verification Gate (triggered after 3 failed attempts; no 24h lockout) -->
    <div id="recovery-screen" class="auth-card" style="display: none;">
      <div style="font-size: 46px; margin-bottom: 12px;">🔐</div>
      <h1 style="color: #fbbf24;">Owner Email Verification Required</h1>
      <p style="color: #fcd34d;">
        3 consecutive failed admin login attempts were detected. Enter the 6-digit verification code sent to the configured superadmin email address to grant 3 fresh attempts.
      </p>
      <div id="recovery-error" class="error-msg"></div>
      <div id="recovery-status" class="info-note" style="border-color: #d97706; color: #fde68a;">
        ⏱️ Enter the 6-digit code sent to the configured superadmin email address, or click Send / Resend Code below.
      </div>
      <div class="field-group" style="text-align: center;">
        <label class="field-label" style="text-align: center;" for="recovery-otp-input">6-Digit Superadmin Verification Code</label>
        <input type="text" id="recovery-otp-input" class="input-field" maxlength="6" style="font-size: 26px; font-weight: 800; letter-spacing: 10px; text-align: center; font-family: monospace; padding: 14px;" placeholder="000000" autocomplete="off" />
      </div>
      <button class="btn btn-primary" id="btn-verify-recovery" style="width: 100%; justify-content: center; padding: 12px; margin-bottom: 10px;">Verify Code &amp; Grant 3 Attempts &rarr;</button>
      <button class="btn" style="width: 100%; justify-content: center;" id="btn-resend-recovery">📬 Send / Resend Verification Code</button>
    </div>

    <!-- Screen 1: Step 1 Auth (Owner Email + Admin Secret Key -> Email OTP) -->
    <div id="step1-screen" class="auth-card">
      <div class="logo-icon" style="width:48px;height:48px;font-size:24px;margin:0 auto 16px;">P</div>
      <h1>Owner Authentication</h1>
      <p>Step 1 of 3: Enter your administrator email and secret key to receive a one-time email code.</p>

      <div id="auth-error" class="error-msg"></div>

      <div class="field-group">
        <label class="field-label" for="admin-email-input">Owner email</label>
        <input type="email" id="admin-email-input" class="input-field" autocomplete="username" required />
        <label class="field-label" for="admin-key-input" style="margin-top: 12px;">Admin Secret Key</label>
        <div class="input-wrapper">
          <input type="password" id="admin-key-input" class="input-field" placeholder="Paste your 64-character admin key..." autocomplete="off" />
          <button type="button" class="toggle-eye" id="toggle-key-eye" title="Toggle visibility">👁️</button>
        </div>
      </div>

      <div class="info-note">
        🛡️ <strong>Verification Policy:</strong> Every 3 consecutive failed attempts require superadmin email OTP verification before granting 3 fresh attempts.
      </div>

      <button class="btn btn-primary" id="btn-submit-step1" style="width: 100%; justify-content: center; padding: 12px;">Verify Key &amp; Send Email OTP &rarr;</button>
    </div>

    <!-- Screen 2: Step 2 Auth (6-Digit Email OTP) -->
    <div id="step2-screen" class="auth-card" style="display: none;">
      <div style="font-size: 42px; margin-bottom: 12px;">📬</div>
      <h1>Two-Factor Verification</h1>
      <p>Step 2 of 3: Enter the 6-digit one-time code sent to the configured owner email address.</p>

      <div id="otp-error" class="error-msg"></div>

      <div class="field-group" style="text-align: center;">
        <label class="field-label" style="text-align: center;" for="admin-otp-input">Enter 6-Digit Code</label>
        <input type="text" id="admin-otp-input" class="input-field" maxlength="16" inputmode="numeric" style="font-size: 26px; font-weight: 800; letter-spacing: 10px; text-align: center; font-family: monospace; padding: 14px;" placeholder="000000" autocomplete="off" />
      </div>

      <div class="info-note" style="text-align: center;">
        ⏱️ Code is valid for 10 minutes. Check your spam/junk folder if not received.
      </div>

      <button class="btn btn-primary" id="btn-submit-step2" style="width: 100%; justify-content: center; padding: 12px; margin-bottom: 12px;">Verify Code &amp; Continue &rarr;</button>
      <button class="btn" id="btn-back-step1" style="width: 100%; justify-content: center;">&larr; Back to Step 1</button>
    </div>

    <!-- Screen 2b / Step 3: Enter Admin Secret Code AFTER OTP verification -->
    <div id="step3-screen" class="auth-card" style="display: none;">
      <div style="font-size: 42px; margin-bottom: 12px;">🔑</div>
      <h1>Admin Secret Code</h1>
      <p>Step 3 of 3: Email OTP verified. Enter your Admin Secret Code to unlock the owner console.</p>

      <div id="code-error" class="error-msg"></div>

      <div class="field-group">
        <label class="field-label" for="admin-code-input">Admin Secret Code</label>
        <div class="input-wrapper">
          <input type="password" id="admin-code-input" class="input-field" placeholder="Enter owner secret code..." autocomplete="off" />
          <button type="button" class="toggle-eye" id="toggle-code-eye" title="Toggle visibility">👁️</button>
        </div>
      </div>

      <button class="btn btn-primary" id="btn-submit-step3" style="width: 100%; justify-content: center; padding: 12px; margin-bottom: 12px;">Verify Secret Code &amp; Unlock Console &rarr;</button>
      <button class="btn" id="btn-back-step1-from-3" style="width: 100%; justify-content: center;">&larr; Restart Owner Login</button>
    </div>

    <!-- Screen 3: Unlocked Dashboard (Full Power & Visuals) -->
    <div id="dashboard-view" style="display: none;">
      <!-- System Connection Banner -->
      <div class="system-banner">
        <div>
          <span style="margin: 0 10px; color: var(--card-border);">|</span>
          <span>Environment: <strong id="live-env-name">Live</strong></span>
          <span style="margin: 0 10px; color: var(--card-border);">|</span>
          <span>Security: <strong style="color: var(--green);">Verified</strong></span>
        </div>
        <div style="color: var(--text-muted); font-size: 12px;" id="live-time-now"></div>
      </div>

      <!-- Top Metrics Grid -->
      <div class="metric-grid">
        <div class="metric-card">
          <div class="title">Total Registered</div>
          <div class="value" id="m-total-users">-</div>
          <div class="sub" id="m-new-7d">0 new last 7 days · all tiers combined</div>
        </div>
        <div class="metric-card">
          <div class="title">Paid Web Plans</div>
          <div class="value" style="color: var(--pro-color);" id="m-pro-users">-</div>
          <div class="sub">Pro, Student, Exam Pass + All-In-One</div>
        </div>
        <div class="metric-card">
          <div class="title">Developer API</div>
          <div class="value" style="color: var(--dev-color);" id="m-dev-users">-</div>
          <div class="sub">Developer + All-In-One API access</div>
        </div>
        <div class="metric-card">
          <div class="title">Free Tier</div>
          <div class="value" style="color: var(--free-color);" id="m-free-users">-</div>
          <div class="sub">Standard Free accounts only</div>
        </div>
        <div class="metric-card">
          <div class="title">Active Today</div>
          <div class="value" style="color: var(--green);" id="m-today-active">-</div>
          <div class="sub">Active processing users</div>
        </div>
        <div class="metric-card">
          <div class="title">Waitlist Signups</div>
          <div class="value" style="color: var(--accent);" id="m-total-waitlist">-</div>
          <div class="sub">Native apps waitlist</div>
        </div>
        <div class="metric-card">
          <div class="title">Total Jobs Run</div>
          <div class="value" id="m-total-jobs">-</div>
          <div class="sub" id="m-jobs-today">0 jobs created today (UTC)</div>
        </div>
      </div>

      <!-- Visual Analytics Section -->
      <div class="analytics-section">
        <!-- 14-Day Signup Trend Bar Chart -->
        <div class="chart-card">
          <h3>
            <span>📈 14-Day User Signups Trend</span>
            <span style="font-size: 11px; font-weight: normal; color: var(--text-muted);">Daily Registrations</span>
          </h3>
          <div class="bar-chart-container" id="bar-chart-container" role="region" aria-label="14-day signup trend chart; scroll horizontally to inspect each date" tabindex="0">
            <!-- Dynamically rendered bars -->
          </div>
        </div>

        <!-- Tier Breakdown Distribution Meter -->
        <div class="chart-card">
          <h3>
            <span>🎯 Plan Breakdown</span>
            <span style="font-size: 11px; font-weight: normal; color: var(--text-muted);" id="tier-ratio-label">Ratio</span>
          </h3>
          <div class="meter-bar">
            <div id="meter-plan-segments" style="display:flex;width:100%;height:100%;"></div>
          </div>
          <table class="tier-breakdown-table">
            <caption class="visually-hidden">Account distribution by plan</caption>
            <thead><tr><th scope="col">Plan</th><th scope="col">Accounts</th><th scope="col">Share</th></tr></thead>
            <tbody id="plan-breakdown-rows"></tbody>
          </table>
        </div>
      </div>

      <!-- Action Toolbar -->
      <div class="toolbar">
        <div class="tabs">
          <button class="tab-btn active" id="tab-users-btn">Registered Users (<span id="count-users">0</span>)</button>
          <button class="tab-btn" id="tab-revenue-btn">💰 Revenue &amp; Payouts</button>
          <button type="button" class="tab-btn" id="tab-sessions-btn">Admin sessions (<span id="count-sessions">0</span>)</button>
          <button class="tab-btn" id="tab-feedback-btn">💬 User Feedback (<span id="count-feedback">0</span>)</button>
          <button class="tab-btn" id="tab-support-btn">🛟 Support Tickets (<span id="count-support">0</span>)</button>
          <button class="tab-btn" id="tab-ai-btn">🤖 AI Settings</button>
          <button class="tab-btn" id="tab-waitlist-btn">App Waitlist (<span id="count-waitlist">0</span>)</button>
          <button class="tab-btn" id="tab-audit-btn">Security Audits (<span id="count-audit">0</span>)</button>
        </div>
        <div style="display: flex; gap: 10px; align-items: center; flex-wrap: wrap;">
          <button id="btn-clean-probes" class="btn btn-danger" title="Clean all dummy and test probe accounts">🧹 Clean Test Probes</button>
          <button id="btn-launch-reset" class="btn btn-danger" title="Preview and clean test users, test feedback, and TEST orders before launch">🚀 Reset for Launch</button>
          <input type="text" id="search-input" class="search-box" placeholder="Filter by email or query..." />
          <button id="btn-export-users" class="btn">📥 Export Users CSV</button>
          <button id="btn-export-waitlist" class="btn">📥 Export Waitlist CSV</button>
        </div>
      </div>

      <!-- Users Table Panel -->
      <div class="table-container" id="panel-users" role="region" aria-label="User directory table" tabindex="0">
        <div style="padding: 12px 16px; background: #111a1d; border-bottom: 1px solid var(--card-border); display: flex; align-items: center; gap: 8px;">
          <span style="font-size: 12px; color: var(--text-muted);">Quick Filter:</span>
          <div class="filter-pills">
            <span class="pill active" data-filter="all">All</span>
            <span class="pill" data-filter="pro">Pro Only</span>
            <span class="pill" data-filter="developer">Developer Only</span>
            <span class="pill" data-filter="free">Free Only</span>
          </div>
        </div>
        <table>
          <thead>
            <tr>
              <th>User Email</th>
              <th>Tier</th>
              <th>Registered At</th>
              <th>Last Active</th>
              <th>Status</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody id="users-tbody">
            <tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 30px;">Loading live user directory...</td></tr>
          </tbody>
        </table>
      </div>

      <!-- Revenue & Payouts Panel -->
      <div id="panel-revenue" style="display: none;">
        <div class="revenue-grid">
          <div class="revenue-card">
            <div class="title">Paying Customers</div>
            <div class="value" id="rev-paying-count" style="color: var(--pro-color);">-</div>
            <div class="sub">Active Pro &amp; Developer Subscribers</div>
          </div>
          <div class="revenue-card">
            <div class="title">Verified Production Gross</div>
            <div class="value" id="rev-gross-revenue">-</div>
            <div class="sub">Unique paid production INR orders</div>
          </div>
          <div class="revenue-card">
            <div class="title">Estimated Gateway Fees (<span id="rev-fee-rate">—</span>)</div>
            <div class="value" id="rev-gateway-fees" style="color: #f87171;">-</div>
            <div class="sub">Configured fee plus GST on that fee</div>
          </div>
          <div class="revenue-card highlight">
            <div class="title">Estimated Net Payout</div>
            <div class="value" id="rev-net-payout" style="color: var(--green);">-</div>
            <div class="sub">Before refunds, disputes, and settlement adjustments</div>
          </div>
        </div>

        <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding: 0 4px 12px;">
          <p class="text-muted" id="rev-revenue-basis" style="margin: 0; font-size: 12px;"></p>
          <div style="display: flex; align-items: center; gap: 10px;">
            <span id="rev-unknown-summary" style="font-size: 12px; color: var(--text-muted);">UNKNOWN orders: 0</span>
            <button type="button" id="btn-reconcile-unknown" class="btn btn-xs">🔄 Reconcile UNKNOWN Orders</button>
          </div>
        </div>

        <div class="table-container" role="region" aria-label="Paying customers and recent transactions" tabindex="0">
          <div style="padding: 14px 18px; background: #111a1d; border-bottom: 1px solid var(--card-border); font-weight: 700; font-size: 14px;">
            💳 Paying Customers &amp; Recent Transactions
          </div>
          <table>
            <thead>
              <tr>
                <th>Customer Email</th>
                <th>Subscribed Tier</th>
                <th>Order / Transaction ID</th>
                <th>Amount (INR)</th>
                <th>Gateway environment</th>
                <th>Created Date</th>
                <th>Payment Status</th>
              </tr>
            </thead>
            <tbody id="revenue-tbody">
              <tr><td colspan="7" style="text-align: center; color: var(--text-muted); padding: 30px;">Loading financial ledger...</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <section id="panel-sessions" class="table-container" style="display: none;" aria-label="Admin sessions" tabindex="0">
        <div id="sessions-permission-note" style="padding: 12px 16px; background: #111a1d; border-bottom: 1px solid var(--card-border); font-size: 12.5px; color: var(--text-muted);">
          Active administrator sessions with device details.
        </div>
        <table>
          <thead><tr><th>Owner account</th><th>Role</th><th>Device</th><th>IP / Location</th><th>Signed in</th><th>Last active</th><th>Expires</th><th>Action</th></tr></thead>
          <tbody id="sessions-tbody"></tbody>
        </table>
      </section>

      <!-- User Feedback Panel -->
      <div id="panel-feedback" style="display: none;">
        <p id="feedback-refresh-status" role="status">Feedback refreshes while this tab is open.</p>
        <div class="table-container" role="region" aria-label="User feedback table" tabindex="0">
          <div style="padding: 12px 16px; background: #111a1d; border-bottom: 1px solid var(--card-border); display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;">
            <div style="display: flex; align-items: center; gap: 8px;">
              <span style="font-size: 12px; color: var(--text-muted);">Feedback Filter:</span>
              <div class="filter-pills feedback-pills">
                <span class="pill active" data-fb-filter="all">All</span>
                <span class="pill" data-fb-filter="bug">Bug Reports</span>
                <span class="pill" data-fb-filter="suggestion">Feature Requests</span>
                <span class="pill" data-fb-filter="general">General / Praise</span>
              </div>
            </div>
            <div style="font-size: 12px; color: var(--text-muted);" id="feedback-summary-count">0 total reviews</div>
          </div>
          <table>
            <thead>
              <tr>
                <th style="width: 120px;">Rating</th>
                <th style="width: 130px;">Category</th>
                <th>Feedback Message</th>
                <th>User / Email</th>
                <th>Submitted</th>
                <th>IP Address</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody id="feedback-tbody">
              <tr><td colspan="7" style="text-align: center; color: var(--text-muted); padding: 30px;">Loading customer feedback...</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Support Tickets Panel -->
      <div id="panel-support" style="display: none;">
        <div class="table-container" role="region" aria-label="Support tickets table" tabindex="0">
          <div style="padding: 12px 16px; background: #111a1d; border-bottom: 1px solid var(--card-border); display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;">
            <div style="display: flex; align-items: center; gap: 8px;">
              <span style="font-size: 12px; color: var(--text-muted);">Ticket Filter:</span>
              <div class="filter-pills support-pills">
                <span class="pill active" data-support-filter="all">All</span>
                <span class="pill" data-support-filter="open">Open</span>
                <span class="pill" data-support-filter="resolved">Resolved</span>
              </div>
            </div>
            <div style="font-size: 12px; color: var(--text-muted);" id="support-summary-count">0 tickets</div>
          </div>
          <table>
            <thead>
              <tr>
                <th>Ref</th>
                <th>Status</th>
                <th>Category</th>
                <th>Subject &amp; Message</th>
                <th>Contact &amp; Order</th>
                <th>Submitted</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody id="support-tbody">
              <tr><td colspan="7" style="text-align: center; color: var(--text-muted); padding: 30px;">Loading support tickets...</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- AI Settings Panel -->
      <div id="panel-ai" style="display: none;">
        <div class="form-panel">
          <h2 style="font-size: 18px; margin-bottom: 6px;">🤖 Platform AI Configuration</h2>
          <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 24px;">
            Configure AI provider endpoint, models, and API credentials dynamically. Keys are encrypted in DB and securely masked to prevent leaks.
          </p>

          <div id="ai-save-msg" class="error-msg" style="display: none;"></div>

          <div class="form-group">
            <label class="field-label" for="ai-provider-select">AI Provider Architecture</label>
            <select id="ai-provider-select" class="form-select">
              <option value="openai_compatible">OpenAI-Compatible / Universal Gateway</option>
              <option value="nvidia">NVIDIA NIM (integrate.api.nvidia.com)</option>
              <option value="bluesminds">Bluesminds Gateway</option>
              <option value="openrouter">OpenRouter AI</option>
              <option value="anthropic">Anthropic (Claude Direct / Proxy)</option>
              <option value="gemini">Google Gemini / AI Studio</option>
              <option value="deepseek">DeepSeek AI</option>
            </select>
            <div class="form-help">Universal endpoint compatible with standard /chat/completions REST protocol.</div>
          </div>

          <div class="form-group">
            <label class="field-label" for="ai-baseurl-input">API Base URL</label>
            <input type="text" id="ai-baseurl-input" class="form-input" placeholder="https://api.bluesminds.com/v1" />
            <div class="form-help">Base URL for chat completions (e.g., https://api.bluesminds.com/v1, https://openrouter.ai/api/v1).</div>
          </div>

          <div class="form-group">
            <label class="field-label" for="ai-model-input">Model Name / Identifier</label>
            <input type="text" id="ai-model-input" class="form-input" placeholder="openai/gpt-oss-20b" />
            <div class="form-help">Target model ID (e.g. openai/gpt-oss-20b, gpt-4o-mini, anthropic/claude-3-5-sonnet, deepseek-chat).</div>
          </div>

          <div class="form-group">
            <label class="field-label" for="ai-apikey-input">API Secret Key</label>
            <div class="input-wrapper">
              <input type="password" id="ai-apikey-input" class="input-field" placeholder="sk-••••••••••••" autocomplete="off" />
              <button type="button" class="toggle-eye" id="toggle-ai-key-eye" title="Toggle visibility">👁️</button>
            </div>
            <div class="form-help">Securely masked (sk-••••••••1234). Enter a new key to update, or leave unchanged.</div>
          </div>

          <fieldset class="form-panel" style="margin-top: 18px; padding: 16px; border: 1px solid var(--border-light); border-radius: 10px;">
            <legend style="padding: 0 8px; font-weight: 700;">Translation and document AI fallback (optional)</legend>
            <p class="form-help">If the primary provider is rate-limited or unavailable, Paperplane can try this separately configured provider. Its key is encrypted before storage.</p>
            <div class="form-group">
              <label class="field-label" for="ai-fallback-provider-select">Fallback provider</label>
              <select id="ai-fallback-provider-select" class="form-select">
                <option value="">Disabled</option>
                <option value="openai_compatible">OpenAI-Compatible / Universal Gateway</option>
                <option value="nvidia">NVIDIA NIM (integrate.api.nvidia.com)</option>
                <option value="bluesminds">Bluesminds Gateway</option>
                <option value="openrouter">OpenRouter AI</option>
                <option value="anthropic">Anthropic (Claude Direct / Proxy)</option>
                <option value="gemini">Google Gemini / AI Studio</option>
                <option value="deepseek">DeepSeek AI</option>
              </select>
            </div>
            <div class="form-group">
              <label class="field-label" for="ai-fallback-baseurl-input">Fallback API base URL</label>
              <input type="url" id="ai-fallback-baseurl-input" class="form-input" autocomplete="url" />
            </div>
            <div class="form-group">
              <label class="field-label" for="ai-fallback-model-input">Fallback model</label>
              <input type="text" id="ai-fallback-model-input" class="form-input" autocomplete="off" />
            </div>
            <div class="form-group">
              <label class="field-label" for="ai-fallback-apikey-input">Fallback API secret key</label>
              <input type="password" id="ai-fallback-apikey-input" class="form-input" autocomplete="new-password" />
              <div class="form-help">Leave blank to keep the saved fallback key. Disable the provider to remove it.</div>
            </div>
          </fieldset>

          <div id="ai-provider-health-alert" role="status" aria-live="polite" style="display: none; margin-top: 16px; padding: 12px; border-radius: 8px; font-size: 13px;"></div>
          <div style="display: flex; gap: 12px; align-items: center; margin-top: 24px;">
            <button class="btn btn-primary" id="btn-save-ai">💾 Save AI Configuration</button>
            <button class="btn" id="btn-test-ai">⚡ Test Connection</button>
            <span id="ai-test-status" style="font-size: 13px; margin-left: 10px;"></span>
          </div>
        </div>
      </div>

      <!-- Waitlist Table Panel -->
      <div class="table-container" id="panel-waitlist" style="display: none;" role="region" aria-label="Waitlist table" tabindex="0">
        <table>
          <thead>
            <tr>
              <th># Position</th>
              <th>Email</th>
              <th>Platform</th>
              <th>Signup Time</th>
              <th>IP Address</th>
            </tr>
          </thead>
          <tbody id="waitlist-tbody">
            <tr><td colspan="5" style="text-align: center; color: var(--text-muted); padding: 30px;">Loading waitlist directory...</td></tr>
          </tbody>
        </table>
      </div>

      <!-- Security Audit Trail Panel -->
      <div class="table-container" id="panel-audit" style="display: none;" role="region" aria-label="Security audit table" tabindex="0">
        <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 16px; background: #111a1d; border-bottom: 1px solid var(--card-border); flex-wrap: wrap;">
          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
            <label for="audit-date-filter" style="font-size: 12px; color: var(--text-muted);">Filter by UTC date:</label>
            <input type="date" id="audit-date-filter" style="background: #172327; color: var(--text-main); border: 1px solid var(--card-border); border-radius: 6px; padding: 4px 8px; font-size: 12px;" />
            <button type="button" class="btn btn-xs" id="audit-date-clear-btn">Clear Date</button>
          </div>
          <span style="font-size: 12px; color: var(--text-muted);">Showing 25 security events per page</span>
        </div>
        <table>
          <thead>
            <tr>
              <th>Event Type</th>
              <th>Target Email</th>
              <th>IP Address</th>
              <th class="audit-loc-col">Approximate location</th>
              <th>Timestamp</th>
              <th>Details</th>
            </tr>
          </thead>
          <tbody id="audit-tbody">
            <tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 30px;">Loading security audit logs...</td></tr>
          </tbody>
        </table>
        <div id="audit-pagination" style="display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 16px; border-top: 1px solid var(--border-color); flex-wrap: wrap;">
          <span id="audit-page-info" style="font-size: 13px; color: var(--text-muted);">Showing recent security events</span>
          <div style="display: flex; gap: 8px;">
            <button type="button" class="btn btn-xs" id="audit-prev-btn" disabled>Previous</button>
            <button type="button" class="btn btn-xs" id="audit-next-btn" disabled>Next</button>
          </div>
        </div>
      </div>
    </div>
  </main>

  <!-- Support Reply Modal (ID 553) -->
  <div id="support-reply-modal" style="display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.68); z-index: 2000; align-items: center; justify-content: center; padding: 16px;">
    <div class="auth-card" style="max-width: 520px; width: 100%; margin: 0; text-align: left;">
      <h2 style="margin-bottom: 6px;">Reply to Support Ticket</h2>
      <p id="support-reply-meta" style="font-size: 12.5px; color: var(--text-muted); margin-bottom: 12px;"></p>
      <div id="support-reply-error" class="error-msg"></div>
      <div class="field-group">
        <label class="field-label" for="support-reply-text">Email Reply Message</label>
        <textarea id="support-reply-text" class="input-field" rows="5" placeholder="Write the reply to send to the customer's email..."></textarea>
      </div>
      <label style="display: flex; align-items: center; gap: 8px; font-size: 13px; margin: 10px 0 16px; cursor: pointer;">
        <input type="checkbox" id="support-reply-resolve" checked />
        <span>Also mark ticket as Resolved</span>
      </label>
      <div style="display: flex; gap: 10px; justify-content: flex-end;">
        <button type="button" class="btn" id="btn-cancel-support-reply">Cancel</button>
        <button type="button" class="btn btn-primary" id="btn-send-support-reply">Send Reply Email</button>
      </div>
    </div>
  </div>

  <!-- Launch Reset Modal (ID 564) -->
  <div id="launch-reset-modal" style="display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.72); z-index: 2000; align-items: center; justify-content: center; padding: 16px;">
    <div class="auth-card" style="max-width: 620px; width: 100%; max-height: 90vh; overflow-y: auto; margin: 0; text-align: left;">
      <h2 style="margin-bottom: 6px;">🚀 Reset for Launch</h2>
      <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 12px;">
        Review counts of synthetic test users, test feedback rows, and TEST/SIMULATION orders before confirming. Live PROD PAID orders are never touched.
      </p>
      <div id="launch-reset-error" class="error-msg"></div>
      <div id="launch-reset-preview-box" class="info-note" style="font-size: 12.5px; line-height: 1.5; margin-bottom: 14px;">Loading launch reset preview...</div>
      <div class="field-group">
        <label class="field-label" for="launch-reset-confirm-input">Type <code>LAUNCH</code> to confirm cleanup</label>
        <input type="text" id="launch-reset-confirm-input" class="input-field" placeholder="Type LAUNCH" autocomplete="off" />
      </div>
      <div class="field-group" style="display: flex; gap: 10px; align-items: flex-end; flex-wrap: wrap;">
        <div style="flex: 1 1 180px;">
          <label class="field-label" for="launch-reset-otp-input">Fresh Admin Email OTP (6 digits)</label>
          <input type="text" id="launch-reset-otp-input" class="input-field" maxlength="10" placeholder="000000" autocomplete="off" />
        </div>
        <button type="button" class="btn" id="btn-send-launch-reset-otp">📬 Send Admin OTP</button>
      </div>
      <div style="display: flex; gap: 10px; justify-content: flex-end; margin-top: 16px;">
        <button type="button" class="btn" id="btn-cancel-launch-reset">Cancel</button>
        <button type="button" class="btn btn-danger" id="btn-confirm-launch-reset">Confirm &amp; Execute Reset</button>
      </div>
    </div>
  </div>

  <script src="/assets/admin.js?v=27" defer></script>
</body>
</html>""")


@app.get("/{tool_slug}", response_class=HTMLResponse, include_in_schema=False)
def tool_landing_page(tool_slug: str, request: Request):
    if tool_slug == "admin":
        return admin_portal_page()
    if tool_slug in LEGACY_SLUG_REDIRECTS:
        return RedirectResponse(url=f"/{LEGACY_SLUG_REDIRECTS[tool_slug]}", status_code=301)
    operation = SLUG_TO_OPERATION.get(tool_slug)
    if operation:
        return render_web_page(request, operation=operation)
    if tool_slug in SEO_LANDING_PAGES or tool_slug in WORKSPACE_PAGES:
        return render_web_page(request, landing_slug=tool_slug)
    raise HTTPException(status_code=404, detail="Page not found")


@app.get("/api/admin/audit-summary", include_in_schema=False)
def get_admin_audit_summary(
    _: None = Depends(_require_admin),
    limit: int = 25,
    offset: int = 0,
    date: str = "",
):
    """Owner-only paginated view of logins, registrations, and platform security activity."""
    safe_limit = max(1, min(500, int(limit or 25)))
    safe_offset = max(0, int(offset or 0))
    clean_date = str(date or "").strip()
    logs = get_recent_audit_logs(limit=safe_limit, offset=safe_offset, date_str=clean_date or None)
    for event in logs:
        event["location"] = _lookup_admin_location(event.get("ip_address") or "")
    total_count = persistence.get_audit_logs_count(date_str=clean_date or None)
    return {
        "status": "success",
        "total_records": len(logs),
        "total_count": total_count,
        "limit": safe_limit,
        "offset": safe_offset,
        "date": clean_date,
        "geoip_configured": bool(os.getenv("PAPERPLANE_GEOIP_DB", "").strip()),
        "recent_activity": logs
    }


# ---------------------------------------------------------------------------
# Owner-only Admin Dashboard & Multi-Factor Auth endpoints
# ---------------------------------------------------------------------------

async def _read_limited_admin_json(request: Request, max_bytes: int = 8192) -> dict[str, Any]:
    """Read bounded JSON even when the caller omits Content-Length."""
    declared_length = request.headers.get("content-length", "")
    if declared_length.isdigit() and int(declared_length) > max_bytes:
        raise HTTPException(status_code=413, detail="Admin request is too large.")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="Admin request is too large.")
        chunks.append(chunk)
    try:
        body = json.loads(b"".join(chunks))
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as error:
        raise HTTPException(status_code=400, detail="Request must contain valid JSON.") from error
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request must be a JSON object.")
    return body


@app.get("/api/admin/auth/status", include_in_schema=False)
def admin_auth_status(request: Request):
    """Return the requesting source address's failure/verification state without owner PII."""
    return persistence.get_admin_auth_gate_state(get_client_ip(request))


async def _dispatch_recovery_otp_if_possible(client_ip: str) -> str | None:
    """Best-effort dispatch of recovery OTP to the configured superadmin email."""
    otp = f"{secrets.randbelow(1_000_000):06d}"
    challenge = persistence.set_admin_recovery_otp(otp, client_ip, expires_in=600)
    delivered = await asyncio.to_thread(
        send_admin_unlock_otp,
        to_email=PRIMARY_ADMIN_EMAIL,
        otp_code=otp,
        client_ip=client_ip,
    )
    if not delivered:
        return None
    record_audit_event("admin_recovery_otp_dispatched", email=PRIMARY_ADMIN_EMAIL, ip_address=client_ip, details="Superadmin recovery OTP dispatched after 3 failed attempts")
    return challenge


async def _handle_failed_admin_attempt(client_ip: str, audit_event: str, detail_prefix: str) -> JSONResponse:
    attempts, verification_required = record_admin_failed_attempt(client_ip)
    record_audit_event(audit_event, email=ADMIN_ALERT_EMAIL, ip_address=client_ip, details=f"Failed attempt {attempts}/3")
    if verification_required:
        recovery_challenge = await _dispatch_recovery_otp_if_possible(client_ip)
        return JSONResponse(
            {
                "detail": "3 failed attempts recorded. Email verification (OTP sent to the configured superadmin email) is required to grant 3 fresh attempts.",
                "verification_required": True,
                "attempts_remaining": 0,
                **({"recovery_challenge": recovery_challenge} if recovery_challenge else {}),
            },
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )
    remaining_attempts = max(0, 3 - attempts)
    return JSONResponse(
        {
            "detail": f"{detail_prefix} {remaining_attempts} attempt(s) remaining before superadmin email verification is required.",
            "verification_required": False,
            "attempts_remaining": remaining_attempts,
        },
        status_code=401,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/admin/auth/recovery/send", include_in_schema=False)
async def admin_auth_recovery_send(request: Request):
    """Send or resend the superadmin recovery OTP to mdhammad2906@gmail.com after 3 failures."""
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"admin_recovery_send:{client_ip}", limit=8)
    challenge = await _dispatch_recovery_otp_if_possible(client_ip)
    if not challenge:
        raise HTTPException(status_code=503, detail="Superadmin verification email could not be delivered. Please try again later.")
    return JSONResponse({"status": "recovery_otp_sent", "challenge": challenge}, headers={"Cache-Control": "no-store"})


@app.post("/api/admin/auth/recovery/verify", include_in_schema=False)
async def admin_auth_recovery_verify(request: Request):
    """Verify the superadmin recovery OTP to grant 3 fresh admin login attempts (no 24h lockout)."""
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"admin_recovery_verify:{client_ip}", limit=12)
    body = await _read_limited_admin_json(request)
    otp = re.sub(r"[\s\-]+", "", str(body.get("otp", ""))).strip()
    challenge = str(body.get("challenge", "")).strip()
    if not persistence.verify_admin_recovery_otp(otp, challenge, client_ip):
        record_audit_event("admin_recovery_otp_failed", email=PRIMARY_ADMIN_EMAIL, ip_address=client_ip, details="Invalid or expired superadmin recovery OTP")
        raise HTTPException(status_code=401, detail="Invalid or expired verification code. Request a new code sent to the superadmin email.")
    record_audit_event("admin_recovery_otp_verified", email=PRIMARY_ADMIN_EMAIL, ip_address=client_ip, details="Granted 3 fresh admin login attempts")
    return JSONResponse({"status": "unlocked", "verification_required": False, "attempts_remaining": 3}, headers={"Cache-Control": "no-store"})


@app.post("/api/admin/auth/step1", include_in_schema=False)
async def admin_auth_step1(request: Request):
    """Step 1: Validate owner email + Admin Secret Key and email 6-digit OTP."""
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"admin_step1:{client_ip}", limit=15)

    if len(ADMIN_SECRET_KEY) < 64 or len(ADMIN_SECRET_CODE) < 8 or not ADMIN_ALERT_EMAIL:
        raise HTTPException(status_code=503, detail="Owner authentication is not configured on this server.")

    gate = persistence.get_admin_auth_gate_state(client_ip)
    if gate["verification_required"]:
        return JSONResponse(
            {
                "detail": "3 consecutive failed attempts recorded. Complete superadmin email verification to grant 3 fresh attempts.",
                "verification_required": True,
                "attempts_remaining": 0,
            },
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    body = await _read_limited_admin_json(request)
    admin_key = str(body.get("admin_key", "")).strip()
    owner_email = str(body.get("email") or PRIMARY_ADMIN_EMAIL).strip().lower()

    key_ok = bool(
        ADMIN_SECRET_KEY
        and hmac.compare_digest(admin_key.encode("utf-8"), ADMIN_SECRET_KEY.encode("utf-8"))
    )
    if not (key_ok and owner_email in ADMIN_OWNER_EMAILS):
        return await _handle_failed_admin_attempt(client_ip, "admin_auth_failed", "Invalid owner email or admin secret key.")

    otp = f"{secrets.randbelow(1_000_000):06d}"
    challenge = set_admin_pending_otp(otp, owner_email, client_ip, expires_in=600)

    delivered = await asyncio.to_thread(
        send_admin_login_otp,
        to_email=owner_email,
        otp_code=otp,
        client_ip=client_ip,
    )
    if not delivered:
        clear_admin_pending_otp(challenge)
        record_audit_event(
            "admin_otp_delivery_failed",
            email=ADMIN_ALERT_EMAIL,
            ip_address=client_ip,
            details="Configured email provider did not accept the admin OTP.",
        )
        raise HTTPException(
            status_code=503,
            detail="Owner verification email could not be delivered. Please try again later.",
        )
    record_audit_event("admin_otp_dispatched", email=owner_email, ip_address=client_ip, details="Admin OTP dispatched to owner")
    return JSONResponse({"status": "otp_sent", "challenge": challenge}, headers={"Cache-Control": "no-store"})


@app.post("/api/admin/auth/step2", include_in_schema=False)
async def admin_auth_step2(request: Request, background_tasks: BackgroundTasks):
    """Step 2: Validate 6-digit email OTP and advance to post-OTP Admin Secret Code verification (ID 460 / ID 565)."""
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"admin_step2:{client_ip}", limit=15)

    gate = await asyncio.to_thread(persistence.get_admin_auth_gate_state, client_ip)
    if gate["verification_required"]:
        return JSONResponse(
            {
                "detail": "3 consecutive failed attempts recorded. Complete superadmin email verification to grant 3 fresh attempts.",
                "verification_required": True,
                "attempts_remaining": 0,
            },
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    body = await _read_limited_admin_json(request)
    otp = re.sub(r"[\s\-]+", "", str(body.get("otp", ""))).strip()
    challenge = str(body.get("challenge", "")).strip()

    def _verify_and_issue():
        origin_ip = persistence.get_admin_challenge_ip(challenge)
        email = verify_admin_otp(otp, challenge, client_ip)
        if email not in ADMIN_OWNER_EMAILS:
            return origin_ip, None, None
        cc = persistence.create_admin_code_challenge(email, client_ip, expires_in=300)
        return origin_ip, email, cc

    challenge_origin_ip, owner_email, code_challenge = await asyncio.to_thread(_verify_and_issue)
    if owner_email not in ADMIN_OWNER_EMAILS or not code_challenge:
        if challenge_origin_ip and persistence._admin_ip_key(challenge_origin_ip) != persistence._admin_ip_key(client_ip):
            background_tasks.add_task(record_admin_failed_attempt, challenge_origin_ip)
        return await _handle_failed_admin_attempt(client_ip, "admin_otp_failed", "Invalid or expired OTP code.")

    background_tasks.add_task(
        record_audit_event,
        "admin_otp_verified",
        email=owner_email,
        ip_address=client_ip,
        details="OTP verified; awaiting Admin Secret Code",
    )
    return JSONResponse(
        {"status": "code_required", "code_challenge": code_challenge},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/admin/auth/step3", include_in_schema=False)
async def admin_auth_step3(request: Request):
    """Step 3: Validate Admin Secret Code AFTER OTP verification and issue admin session token (ID 460)."""
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"admin_step3:{client_ip}", limit=15)

    gate = persistence.get_admin_auth_gate_state(client_ip)
    if gate["verification_required"]:
        return JSONResponse(
            {
                "detail": "3 consecutive failed attempts recorded. Complete superadmin email verification to grant 3 fresh attempts.",
                "verification_required": True,
                "attempts_remaining": 0,
            },
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    body = await _read_limited_admin_json(request)
    code_challenge = str(body.get("code_challenge", "")).strip()
    admin_code = str(body.get("admin_code", "")).strip()

    owner_email = persistence.get_admin_code_challenge(code_challenge, client_ip)
    if owner_email not in ADMIN_OWNER_EMAILS:
        raise HTTPException(status_code=401, detail="OTP verification session expired. Restart owner authentication.")

    code_ok = bool(
        ADMIN_SECRET_CODE
        and admin_code
        and hmac.compare_digest(admin_code.encode("utf-8"), ADMIN_SECRET_CODE.encode("utf-8"))
    )
    if not code_ok:
        return await _handle_failed_admin_attempt(client_ip, "admin_secret_code_failed", "Invalid Admin Secret Code.")

    persistence.consume_admin_code_challenge(code_challenge, client_ip)
    reset_admin_failed_attempts(client_ip)
    user_agent = request.headers.get("user-agent", "")
    device_name = summarize_device_name(user_agent)
    session_token = create_admin_session(
        owner_email,
        client_ip,
        ttl_seconds=14400,
        user_agent=user_agent,
        device_name=device_name,
    )
    role = "superadmin" if owner_email == PRIMARY_ADMIN_EMAIL else "admin"
    record_audit_event("admin_login_success", email=owner_email, ip_address=client_ip, user_agent=user_agent,
                       details=f"Owner authenticated via 3-factor post-OTP secret code ({device_name})")

    return JSONResponse(
        {"status": "authenticated", "session_token": session_token, "expires_in": 14400, "role": role},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/admin/auth/logout", include_in_schema=False)
def admin_auth_logout(session: dict = Depends(_require_admin)):
    revoke_admin_session(session["id"])
    return {"status": "logged_out"}


@app.get("/api/admin/sessions", include_in_schema=False)
def admin_sessions(session: dict = Depends(_require_admin)):
    can_revoke = session["email"] == PRIMARY_ADMIN_EMAIL
    active = []
    for row in persistence.list_admin_sessions():
        if row["email"] not in ADMIN_OWNER_EMAILS:
            continue
        row_role = "superadmin" if row["email"] == PRIMARY_ADMIN_EMAIL else "admin"
        ip = row.get("client_ip") or "unknown"
        active.append({
            "id": row["id"],
            "email": row["email"],
            "role": row_role,
            "device_name": row.get("device_name") or "Unknown device",
            "client_ip": ip,
            "location": _lookup_admin_location(ip),
            "created_at": row["created_at"],
            "last_active_at": row.get("last_active_at") or row["created_at"],
            "expires_at": row["expires_at"],
            "current": row["id"] == session["id"],
        })
    return JSONResponse(
        {
            "sessions": active,
            "can_revoke": can_revoke,
            "viewer_role": "superadmin" if can_revoke else "admin",
        },
        headers={"Cache-Control": "no-store"},
    )


@app.delete("/api/admin/sessions/{session_id}", include_in_schema=False)
def admin_logout_other_session(session_id: str, request: Request, session: dict = Depends(_require_admin)):
    if session["email"] != PRIMARY_ADMIN_EMAIL:
        raise HTTPException(
            status_code=403,
            detail="Only the superadmin (mdhammad2906@gmail.com) can remove or log out active admin sessions.",
        )
    if session_id == session["id"]:
        raise HTTPException(409, "Use Logout to end your current session.")
    if not revoke_admin_session(session_id):
        raise HTTPException(404, "This admin session has already ended.")
    record_audit_event("admin_session_revoked", email=session["email"], ip_address=get_client_ip(request),
                       details="Superadmin revoked an active admin session.")
    return {"status": "logged_out"}


@lru_cache(maxsize=512)
def _lookup_admin_location(ip: str) -> str | None:
    clean_ip = str(ip or "").strip()
    if not clean_ip or clean_ip.lower() == "unknown":
        return None
    try:
        address = ipaddress.ip_address(clean_ip)
    except ValueError:
        return None
    if not address.is_global:
        return None
    path = os.getenv("PAPERPLANE_GEOIP_DB", "").strip()
    if not path:
        return None
    try:
        import maxminddb

        with maxminddb.open_database(path) as reader:
            entry = reader.get(str(address)) or {}
        city = (entry.get("city") or {}).get("names", {}).get("en")
        regions = entry.get("subdivisions") or []
        region = regions[0].get("names", {}).get("en") if regions else None
        country = (entry.get("country") or {}).get("names", {}).get("en")
        return ", ".join(dict.fromkeys(part for part in (city, region, country) if part)) or None
    except (OSError, ValueError, ImportError):
        return None


@app.get("/api/admin/dashboard", include_in_schema=False)
def admin_dashboard(_: None = Depends(_require_admin)):
    """Full visual analytics and telemetry snapshot for the owner dashboard."""
    analytics = admin_get_extended_analytics()
    for event in analytics["recent_audits"]:
        event["location"] = _lookup_admin_location(event.get("ip_address") or "")
    return {
        "status": "ok",
        "environment": os.getenv("PAPERPLANE_ENV", "production"),
        "db_location": os.getenv("PAPERPLANE_DATA_DIR", "/data"),
        "geoip_configured": bool(os.getenv("PAPERPLANE_GEOIP_DB", "").strip()),
        **analytics
    }


@app.get("/api/admin/users", include_in_schema=False)
def admin_list_users(_: None = Depends(_require_admin)):
    """List all registered users with tier, signup date, and last active date."""
    users = admin_get_all_users()
    return {"status": "ok", "count": len(users), "users": users}


@app.post("/api/admin/users/set-plan", include_in_schema=False)
async def admin_set_user_plan(request: Request, session: dict = Depends(_require_admin)):
    body = await _read_limited_admin_json(request)
    user_id = body.get("user_id")
    tier = body.get("tier")
    if not isinstance(user_id, str) or not isinstance(tier, str) or tier not in public_pricing_catalog():
        raise HTTPException(422, "Choose a user and a currently offered plan.")
    if not await asyncio.to_thread(persistence.admin_update_user_access, user_id, session["email"], get_client_ip(request), tier):
        raise HTTPException(404, "User not found.")
    return {"status": "ok", "tier": tier}


@app.post("/api/admin/users/reset-usage", include_in_schema=False)
async def admin_reset_user_usage(request: Request, session: dict = Depends(_require_admin)):
    body = await _read_limited_admin_json(request)
    user_id = body.get("user_id")
    if not isinstance(user_id, str):
        raise HTTPException(422, "Choose a user.")
    if not await asyncio.to_thread(persistence.admin_update_user_access, user_id, session["email"], get_client_ip(request)):
        raise HTTPException(404, "User not found.")
    return {"status": "ok"}


def _safe_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formulas after leading whitespace/control characters."""
    text = "" if value is None else str(value)
    if re.match(r"^[\x00-\x20\uFEFF]*[=+\-@]", text):
        return "'" + text
    return text


@app.get("/api/admin/waitlist", include_in_schema=False)
def admin_list_waitlist(_: None = Depends(_require_admin)):
    """List all waitlist entries."""
    entries = admin_get_waitlist()
    return {"status": "ok", "count": len(entries), "entries": entries}


@app.get("/api/admin/users/export.csv", include_in_schema=False)
def admin_export_users_csv(_: None = Depends(_require_admin)):
    """Download all registered users as a CSV file."""
    users = admin_get_all_users()
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=["id", "email", "tier", "created_at", "subscription_status", "last_active_date"],
                            extrasaction="ignore")
    writer.writeheader()
    for u in users:
        writer.writerow({k: _safe_csv_cell(u.get(k, "")) for k in writer.fieldnames})
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=paperplane_users.csv"}
    )


@app.get("/api/admin/waitlist/export.csv", include_in_schema=False)
def admin_export_waitlist_csv(_: None = Depends(_require_admin)):
    """Download all waitlist emails as a CSV file."""
    entries = admin_get_waitlist()
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=["id", "email", "platform", "created_at", "ip_address"])
    writer.writeheader()
    for e in entries:
        writer.writerow({k: _safe_csv_cell(e.get(k, "")) for k in writer.fieldnames})
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=paperplane_waitlist.csv"}
    )


# ---------------------------------------------------------------------------
# Feedback & Extended Admin Management Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/feedback")
async def submit_user_feedback(request: Request):
    """Public customer feedback submission widget endpoint."""
    client_ip = get_client_ip(request)
    enforce_rate_limit(f"feedback:{client_ip}", limit=20)
    content_length = request.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > 8192:
        raise HTTPException(status_code=413, detail="Feedback request exceeds the 8 KB limit.")
    body_chunks: list[bytes] = []
    body_size = 0
    async for chunk in request.stream():
        body_size += len(chunk)
        if body_size > 8192:
            raise HTTPException(status_code=413, detail="Feedback request exceeds the 8 KB limit.")
        body_chunks.append(chunk)
    try:
        body = json.loads(b"".join(body_chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=400, detail="Feedback request must be valid JSON.") from error
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Feedback request must be a JSON object.")

    raw_email = body.get("email", "")
    raw_rating = body.get("rating", 5)
    raw_category = body.get("category", "general")
    raw_message = body.get("message", "")
    if not isinstance(raw_email, str) or len(raw_email.strip()) > 254:
        raise HTTPException(status_code=422, detail="Feedback email must be a valid address of at most 254 characters.")
    email = raw_email.strip().lower()
    if email and not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", email):
        raise HTTPException(status_code=422, detail="Feedback email must be a valid email address.")
    if not isinstance(raw_rating, int) or isinstance(raw_rating, bool) or not 1 <= raw_rating <= 5:
        raise HTTPException(status_code=422, detail="Feedback rating must be an integer from 1 to 5.")
    if not isinstance(raw_category, str) or raw_category.strip().lower() not in {"general", "suggestion", "bug"}:
        raise HTTPException(status_code=422, detail="Feedback category is not supported.")
    if not isinstance(raw_message, str):
        raise HTTPException(status_code=422, detail="Feedback message must be text.")
    message = raw_message.strip()
    if not message:
        raise HTTPException(status_code=422, detail="Feedback message is required.")
    if len(message) > 1000:
        raise HTTPException(status_code=422, detail="Feedback message cannot exceed 1000 characters.")
    rating = raw_rating
    category = raw_category.strip().lower()

    # Optional active user resolution
    user_id = None
    token = None
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    elif request.cookies.get("paperplane_token"):
        token = request.cookies.get("paperplane_token").strip()
    if token:
        try:
            user_id = authenticate(token)
        except Exception:
            user_id = None

    try:
        saved = add_user_feedback(
            email=email,
            rating=rating,
            category=category,
            message=message,
            user_id=user_id,
            ip_address=client_ip
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"status": "ok", "message": "Thank you for your valuable feedback!", "feedback_id": saved["id"]}


@app.get("/api/admin/feedback", include_in_schema=False)
def admin_list_feedback(_: None = Depends(_require_admin)):
    """List all user feedback entries."""
    feedbacks = admin_get_feedbacks()
    return {"status": "ok", "count": len(feedbacks), "feedbacks": feedbacks}


@app.delete("/api/admin/feedback/{feedback_id}", include_in_schema=False)
def admin_remove_feedback(feedback_id: str, _: None = Depends(_require_admin)):
    """Delete a user feedback entry."""
    ok = admin_delete_feedback(feedback_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Feedback entry not found.")
    return {"status": "ok", "deleted": feedback_id}


@app.post("/api/support")
async def submit_support_ticket_endpoint(
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Accept guided customer support requests and email the solo founder."""
    client_ip = get_client_ip(request)
    enforce_account_rate_limit(f"support:{client_ip}", limit=8, window_seconds=300)
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(422, "Support payload must be valid JSON.") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "Support payload must be a JSON object.")

    user_id = _resolve_optional_user_id(request)
    _assert_expected_user_identity(request, user_id)
    user = get_user(user_id) if user_id else None

    email = str(payload.get("email") or (user.get("email") if user else "") or "").strip()
    category = str(payload.get("category") or "general").strip().lower()
    subject = str(payload.get("subject") or "").strip()
    message = str(payload.get("message") or "").strip()
    order_id = str(payload.get("order_id") or "").strip()
    page_context = payload.get("page_context") if isinstance(payload.get("page_context"), dict) else None

    try:
        saved = create_support_ticket(
            email=email,
            category=category,
            subject=subject,
            message=message,
            user_id=user_id,
            order_id=order_id,
            page_context=page_context,
            ip_address=client_ip,
        )
    except ValueError as err:
        raise HTTPException(422, detail=str(err)) from err

    background_tasks.add_task(
        send_support_ticket_alert,
        saved["ticket_ref"],
        saved["email"],
        saved["category"],
        saved["subject"],
        message,
        order_id=order_id,
        page_context=page_context,
        ip_address=client_ip,
    )
    return {
        "status": "ok",
        "ticket_ref": saved["ticket_ref"],
        "ticket": saved,
        "message": f"Ticket {saved['ticket_ref']} logged. Replies typically arrive within 24-48 hours via email.",
    }


@app.get("/api/support/tickets")
def list_my_support_tickets(request: Request, user_id: str | None = Depends(current_user)):
    _assert_expected_user_identity(request, user_id)
    if not user_id:
        raise HTTPException(401, "Sign in to view your submitted support tickets.")
    return {"status": "ok", "tickets": list_support_tickets_for_user(user_id)}


@app.get("/api/admin/support", include_in_schema=False)
def admin_list_support_tickets(_: None = Depends(_require_admin)):
    tickets = admin_get_support_tickets()
    return {"status": "ok", "count": len(tickets), "tickets": tickets}


@app.post("/api/admin/support/{ticket_id}/status", include_in_schema=False)
async def admin_set_support_ticket_status(
    ticket_id: str,
    payload: dict = Body(default={}),
    _: None = Depends(_require_admin),
):
    status_val = str(payload.get("status") or "").strip().lower()
    try:
        ok = admin_update_support_ticket_status(ticket_id, status_val)
    except ValueError as err:
        raise HTTPException(422, detail=str(err)) from err
    if not ok:
        raise HTTPException(404, detail="Support ticket not found.")
    return {"status": "ok", "ticket_id": ticket_id, "ticket_status": status_val}


@app.post("/api/admin/support/{ticket_id}/reply", include_in_schema=False)
async def admin_reply_to_support_ticket(
    ticket_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    session: dict = Depends(_require_admin),
):
    """Send an email reply to a customer support ticket and optionally resolve it (ID 553)."""
    body = await _read_limited_admin_json(request)
    reply_message = str(body.get("reply_message", "") or body.get("message", "")).strip()
    mark_resolved = bool(body.get("mark_resolved", False))
    if len(reply_message) < 2 or len(reply_message) > 4000:
        raise HTTPException(422, detail="Reply message must be between 2 and 4000 characters.")

    existing = persistence.admin_get_support_ticket(ticket_id)
    if not existing:
        raise HTTPException(404, detail="Support ticket not found.")

    actor_email = str((session or {}).get("email") or PRIMARY_ADMIN_EMAIL)
    updated = persistence.admin_reply_support_ticket(
        ticket_id,
        reply_message,
        actor_email,
        mark_resolved=mark_resolved,
    )
    if not updated:
        raise HTTPException(404, detail="Support ticket not found.")

    email_sent = bool(
        send_support_reply_email(
            updated["email"],
            updated["ticket_ref"],
            updated["subject"],
            reply_message,
        )
    )
    background_tasks.add_task(
        record_audit_event,
        "admin_support_reply",
        email=updated["email"],
        ip_address=get_client_ip(request),
        details=f"Admin reply recorded for ticket {updated['ticket_ref']} (email_sent={email_sent})",
    )
    return {
        "status": "ok",
        "ticket": updated,
        "email_sent": email_sent,
        "message": (
            f"Reply emailed to {updated['email']}."
            if email_sent
            else "Reply saved on the ticket, but outbound email delivery is unavailable in this environment."
        ),
    }


@app.delete("/api/admin/support/{ticket_id}", include_in_schema=False)
def admin_remove_support_ticket(ticket_id: str, _: None = Depends(_require_admin)):
    ok = admin_delete_support_ticket(ticket_id)
    if not ok:
        raise HTTPException(404, detail="Support ticket not found.")
    return {"status": "ok", "deleted": ticket_id}


@app.get("/api/admin/revenue", include_in_schema=False)
def admin_revenue_data(_: None = Depends(_require_admin)):
    """Revenue analytics with gateway fee calculations and net bank payout."""
    rev = admin_get_revenue_analytics()
    return {"status": "ok", **rev}


def _protected_admin_emails() -> set[str]:
    protected = set(ADMIN_OWNER_EMAILS) | {ADMIN_ALERT_EMAIL}
    protected.update(
        item.strip().lower()
        for item in os.getenv("PAPERPLANE_PROTECTED_USER_EMAILS", "").split(",")
        if item.strip()
    )
    return protected


def _purge_admin_job_artifacts(job_ids: list[str]) -> tuple[int, list[str]]:
    root = Path(JOBS).resolve()
    removed = 0
    pending: list[str] = []
    for job_id in job_ids:
        target = (root / str(job_id)).resolve()
        if target == root or not target.is_relative_to(root):
            pending.append(str(job_id))
            continue
        try:
            if target.exists():
                shutil.rmtree(target)
            removed += 1
        except OSError:
            pending.append(str(job_id))
    return removed, pending


@app.post("/api/admin/users/delete", include_in_schema=False)
async def admin_remove_user(request: Request, _: None = Depends(_require_admin)):
    """Permanently delete a single user account."""
    body = await _read_limited_admin_json(request)
    user_id = str(body.get("user_id", "")).strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")

    job_ids: list[str] = []
    try:
        ok = admin_delete_user(
            user_id,
            protected_emails=_protected_admin_emails(),
            job_ids_out=job_ids,
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if not ok:
        raise HTTPException(status_code=404, detail="User not found.")
    purged, pending = _purge_admin_job_artifacts(job_ids)
    return {
        "status": "ok",
        "deleted_user_id": user_id,
        "job_artifacts_removed": purged,
        "job_artifacts_pending": pending,
        "financial_ledger_anonymized": True,
    }


@app.post("/api/admin/users/cleanup-probes", include_in_schema=False)
async def admin_cleanup_probes(request: Request, _: None = Depends(_require_admin)):
    """Preview probe matches; delete only the exact reviewed candidate IDs."""
    body = await _read_limited_admin_json(request)
    confirm = body.get("confirm", False)
    candidate_ids = body.get("candidate_ids", [])
    if not isinstance(confirm, bool) or not isinstance(candidate_ids, list) or len(candidate_ids) > 500:
        raise HTTPException(status_code=400, detail="Invalid cleanup confirmation.")
    if any(not isinstance(item, str) or not item.strip() for item in candidate_ids):
        raise HTTPException(status_code=400, detail="Candidate IDs must be non-empty strings.")
    try:
        result = admin_cleanup_probe_accounts(
            confirm=confirm,
            candidate_ids=candidate_ids,
            protected_emails=_protected_admin_emails(),
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if confirm:
        purged, pending = _purge_admin_job_artifacts(result.pop("job_ids", []))
        result["job_artifacts_removed"] = purged
        result["job_artifacts_pending"] = pending
    return {"status": "ok", **result}


@app.get("/api/admin/launch-reset/preview", include_in_schema=False)
def admin_launch_reset_preview(_: None = Depends(_require_admin)):
    """Preview test accounts, test feedback rows, and TEST orders for owner launch reset review (ID 564)."""
    preview = persistence.admin_preview_launch_reset(protected_emails=_protected_admin_emails())
    return {"status": "ok", **preview}


@app.post("/api/admin/launch-reset/challenge", include_in_schema=False)
async def admin_launch_reset_challenge(request: Request, session: dict = Depends(_require_admin)):
    """Send a fresh 6-digit admin OTP confirming intent to run Reset for Launch (ID 564)."""
    target_email = str((session or {}).get("email") or PRIMARY_ADMIN_EMAIL).strip()
    if target_email not in ADMIN_OWNER_EMAILS:
        target_email = PRIMARY_ADMIN_EMAIL
    client_ip = get_client_ip(request)
    otp_code = f"{secrets.randbelow(1_000_000):06d}"
    challenge_id = set_admin_pending_otp(otp_code, target_email, client_ip, expires_in=600)
    delivered = await asyncio.to_thread(
        send_admin_login_otp,
        to_email=target_email,
        otp_code=otp_code,
        client_ip=client_ip,
    )
    if not delivered and ENVIRONMENT == "production" and not (os.getenv("TESTING") == "True"):
        clear_admin_pending_otp(challenge_id)
        raise HTTPException(503, "Could not email admin verification code. Check outbound email configuration.")
    local_part, _, domain_part = target_email.partition("@")
    masked_target = f"{local_part[:2]}***@{domain_part}" if domain_part else "***"
    payload = {
        "status": "otp_sent",
        "challenge": challenge_id,
        "sent_to": masked_target,
    }
    if ENVIRONMENT != "production" and os.getenv("TESTING") == "True":
        payload["dev_otp"] = otp_code
    return payload


@app.post("/api/admin/launch-reset", include_in_schema=False)
async def admin_launch_reset_execute(
    request: Request,
    background_tasks: BackgroundTasks,
    session: dict = Depends(_require_admin),
):
    """Execute owner-confirmed launch reset after typed LAUNCH confirmation and fresh admin OTP (ID 564)."""
    body = await _read_limited_admin_json(request)
    if str(body.get("confirm_text") or "").strip() != "LAUNCH":
        raise HTTPException(400, "Type LAUNCH exactly to confirm the launch reset.")

    otp = re.sub(r"[\s\-]+", "", str(body.get("otp") or "")).strip()
    challenge = str(body.get("challenge") or "").strip()
    client_ip = get_client_ip(request)
    verified_email = verify_admin_otp(otp, challenge, client_ip)
    if verified_email not in ADMIN_OWNER_EMAILS:
        raise HTTPException(401, "Invalid or expired admin OTP for launch reset.")

    user_ids = body.get("user_ids")
    feedback_ids = body.get("feedback_ids")
    test_order_ids = body.get("test_order_ids")
    preview = persistence.admin_preview_launch_reset(protected_emails=_protected_admin_emails())
    if user_ids is None:
        user_ids = [item["id"] for item in preview["test_users"]]
    if feedback_ids is None:
        feedback_ids = [item["id"] for item in preview["test_feedback"]]
    if test_order_ids is None:
        test_order_ids = [item["order_id"] for item in preview["test_orders"]]
    if not all(isinstance(x, list) for x in (user_ids, feedback_ids, test_order_ids)):
        raise HTTPException(400, "user_ids, feedback_ids, and test_order_ids must be lists.")

    try:
        result = persistence.admin_execute_launch_reset(
            user_ids=user_ids,
            feedback_ids=feedback_ids,
            test_order_ids=test_order_ids,
            protected_emails=_protected_admin_emails(),
        )
    except ValueError as err:
        raise HTTPException(409, detail=str(err)) from err

    purged, pending = _purge_admin_job_artifacts(result.pop("job_ids", []))
    result["job_artifacts_removed"] = purged
    result["job_artifacts_pending"] = pending
    background_tasks.add_task(
        record_audit_event,
        "admin_launch_reset",
        email=str((session or {}).get("email") or verified_email),
        ip_address=client_ip,
        details=(
            f"Launch reset removed users={result['deleted_users_count']}, "
            f"feedback={result['deleted_feedback_count']}, test_orders={result['deleted_test_orders_count']}"
        ),
    )
    return {"status": "ok", **result}


@app.post("/api/admin/billing/reconcile-unknown", include_in_schema=False)
async def admin_reconcile_unknown_orders(
    request: Request,
    background_tasks: BackgroundTasks,
    session: dict = Depends(_require_admin),
):
    """Query Cashfree for UNKNOWN / unresolved billing orders and classify PAID, FAILED, or EXPIRED (ID 564)."""
    body = await _read_limited_admin_json(request)
    confirm = bool(body.get("confirm", False))
    min_age_hours = float(body.get("min_age_hours") or 0.0)
    unknown_list = persistence.admin_list_unknown_billing_orders(min_age_hours=min_age_hours)
    if not confirm:
        return {"status": "ok", "preview": True, "count": len(unknown_list), "orders": unknown_list}

    reconciled: list[dict] = []
    errors: list[dict] = []
    for item in unknown_list:
        oid = item["order_id"]
        created_order = get_billing_event_payload(oid) or {}
        try:
            cf_data = _cashfree_request("GET", f"/orders/{urllib.parse.quote(oid, safe='')}")
            cf_status = str(cf_data.get("order_status") or "").strip().upper()
            if cf_status == "PAID":
                resolved_status = "PAID"
                uid = item.get("user_id") or created_order.get("user_id")
                tier = _cashfree_tier_from_order(oid)
                if uid and created_order and _cashfree_payment_matches(created_order, cf_data):
                    payment_method = _cashfree_payment_method(cf_data.get("payment"))
                    persistence.settle_billing_order(
                        uid, oid, tier, payment_method, {**cf_data, "gateway_environment": created_order.get("gateway_environment") or CASHFREE_ENV}
                    )
            elif cf_status in {"EXPIRED", "TERMINATED"}:
                resolved_status = "EXPIRED"
            else:
                resolved_status = "FAILED"
            env = str(created_order.get("gateway_environment") or CASHFREE_ENV or "PROD").upper()
            updated = persistence.admin_record_reconciled_billing_order(
                oid,
                resolved_status=resolved_status,
                cashfree_payload=cf_data,
                gateway_environment=env,
            )
            if updated:
                reconciled.append({"order_id": oid, "resolved_status": resolved_status, "gateway_environment": env})
        except HTTPException as exc:
            if exc.status_code == 502 and "404" in str(exc.detail):
                fallback_status = "EXPIRED" if float(item.get("age_hours") or 0) >= 24.0 else "FAILED"
                env = str(created_order.get("gateway_environment") or item.get("gateway_environment") or "TEST").upper()
                if persistence.admin_record_reconciled_billing_order(
                    oid,
                    resolved_status=fallback_status,
                    cashfree_payload={"order_status": fallback_status, "note": "Cashfree returned 404 during reconciliation"},
                    gateway_environment=env,
                ):
                    reconciled.append({"order_id": oid, "resolved_status": fallback_status, "gateway_environment": env})
            else:
                errors.append({"order_id": oid, "detail": str(exc.detail)})

    background_tasks.add_task(
        record_audit_event,
        "admin_reconcile_unknown_orders",
        email=str((session or {}).get("email") or PRIMARY_ADMIN_EMAIL),
        ip_address=get_client_ip(request),
        details=f"Reconciled {len(reconciled)} UNKNOWN/pending order(s); errors={len(errors)}",
    )
    return {
        "status": "ok",
        "preview": False,
        "reconciled_count": len(reconciled),
        "reconciled": reconciled,
        "errors": errors,
        "remaining_unknown_count": len(persistence.admin_list_unknown_billing_orders(min_age_hours=0.0)),
    }


@app.get("/api/admin/ai-config", include_in_schema=False)
def admin_fetch_ai_config(_: None = Depends(_require_admin)):
    """Get active AI provider, model, base URL, and masked API key."""
    return {"status": "ok", "config": admin_get_ai_config()}


@app.get("/api/admin/ai-health", include_in_schema=False)
def admin_ai_health(_: None = Depends(_require_admin)):
    """Return sanitized provider readiness; the admin can run Test Connection for reachability."""
    return ai_engine.get_ai_configuration_health()


@app.post("/api/admin/ai-config", include_in_schema=False)
async def admin_update_ai_config(request: Request, _: None = Depends(_require_admin)):
    """Update AI model, base URL, provider, or API key dynamically."""
    body = await _read_limited_admin_json(request)
    provider = str(body.get("provider", "")).strip()
    model = str(body.get("model", "")).strip()
    base_url = str(body.get("base_url", "")).strip()
    api_key = str(body.get("api_key", "")).strip() or None
    fallback_provider = body.get("fallback_provider")
    if fallback_provider is not None and not isinstance(fallback_provider, str):
        raise HTTPException(status_code=422, detail="Fallback provider must be a string.")
    fallback_model = body.get("fallback_model")
    fallback_base_url = body.get("fallback_base_url")
    fallback_api_key = body.get("fallback_api_key")
    if any(value is not None and not isinstance(value, str)
           for value in (fallback_model, fallback_base_url, fallback_api_key)):
        raise HTTPException(status_code=422, detail="Fallback provider fields must be text.")

    try:
        updated = admin_set_ai_config(
            provider=provider, model=model, base_url=base_url, api_key=api_key,
            fallback_provider=fallback_provider,
            fallback_model=fallback_model,
            fallback_base_url=fallback_base_url,
            fallback_api_key=fallback_api_key,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {"status": "ok", "config": updated}


@app.post("/api/admin/ai-test", include_in_schema=False)
def admin_test_ai(_: None = Depends(_require_admin)):
    """Test AI connectivity with current active configuration."""
    from ai_engine import test_bluesminds_connectivity
    res = test_bluesminds_connectivity()
    return {"status": "ok", "result": res}





@app.exception_handler(404)
async def custom_404_handler(request: Request, exc: HTTPException):
    accept = (request.headers.get("accept") or "").lower()
    is_api_or_static = request.url.path.startswith(("/api/", "/assets/", "/static/", "/spec/"))
    wants_json = "application/json" in accept and "text/html" not in accept
    if not is_api_or_static and not wants_json and request.method in {"GET", "HEAD"}:
        signed_in_user = None
        try:
            uid = _resolve_optional_user_id(request)
            if uid:
                signed_in_user = get_user(uid)
        except Exception:
            signed_in_user = None
        if signed_in_user and signed_in_user.get("email"):
            safe_email = html_escape(str(signed_in_user["email"]), quote=True)
            auth_nav_html = f'<a href="/settings" class="nav-cta" title="Signed in as {safe_email}">Account · {safe_email}</a>'
        else:
            auth_nav_html = '<a href="/login" class="nav-cta">Sign In</a>'
        return HTMLResponse(
            status_code=404,
            headers={"Cache-Control": "private, no-store"},
            content=f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>404 Page Not Found — Paperplane PDF</title>
  <script src="/assets/theme-init.js?v=13"></script>
  <style>
    * {{ box-sizing: border-box; }}
    :root {{ --bg: #0f1618; --panel: #141e21; --border: #28393d; --text: #f0f5f4; --muted: #94a3b8; --nav-text: #d8e2df; }}
    html[data-paperplane-theme="light"] {{ --bg: #f8faf9; --panel: #ffffff; --border: #d9e2ec; --text: #142023; --muted: #4b5563; --nav-text: #142023; }}
    body {{ display: flex; flex-direction: column; min-height: 100vh; min-height: 100dvh; background: var(--bg); color: var(--text); font-family: system-ui, -apple-system, sans-serif; margin: 0; text-align: center; }}
    .site-nav {{ width: 100%; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px 20px; padding: 12px clamp(16px, 4vw, 32px); border-bottom: 1px solid var(--border); background: var(--panel); }}
    .site-brand {{ display: inline-flex; align-items: center; gap: 10px; color: var(--text); font-size: 16px; font-weight: 800; letter-spacing: -.03em; text-decoration: none; }}
    .site-brand-mark {{ width: 28px; height: 28px; border-radius: 8px; background: #ff4b26; color: #fff; display: grid; place-items: center; }}
    .site-nav-links {{ display: flex; align-items: center; justify-content: flex-end; flex-wrap: wrap; gap: 6px 14px; }}
    .site-nav-links a {{ min-height: 36px; display: inline-flex; align-items: center; padding: 0 10px; border-radius: 999px; color: var(--nav-text); font-size: 13px; font-weight: 600; text-decoration: none; }}
    .site-nav-links a:hover, .site-nav-links a:focus-visible {{ background: rgba(255, 75, 38, 0.12); color: #ff4b26; }}
    .site-nav-links a.nav-cta {{ background: #ff4b26; color: #ffffff; padding: 0 14px; max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: inline-block; line-height: 36px; }}
    main {{ flex: 1; display: grid; place-items: center; padding: 20px 12px; }}
    .box {{ width: min(100%, 480px); padding: 40px 24px; background: var(--panel); border: 1px solid var(--border); border-radius: 16px; box-shadow: 0 20px 48px rgba(0,0,0,0.2); margin: 0; }}
    h1 {{ font-size: 72px; margin: 0; color: #ff4b26; font-weight: 800; line-height: 1; }}
    h2 {{ font-size: 22px; margin: 16px 0 12px; }}
    p {{ color: var(--muted); font-size: 14px; line-height: 1.6; margin-bottom: 24px; }}
    .btn {{ display: inline-flex; align-items: center; gap: 8px; background: #ff4b26; color: #fff; padding: 12px 24px; border-radius: 8px; text-decoration: none; font-weight: 700; font-size: 14px; transition: background 0.15s; }}
    .btn:hover {{ background: #e03e1b; }}
  </style>
</head>
<body>
  <header class="site-nav">
    <a class="site-brand" href="/" aria-label="Paperplane PDF Home">
      <span class="site-brand-mark" aria-hidden="true"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><line x1="22" y1="2" x2="11" y2="13"></line><polygon points="22 2 15 22 11 13 2 9 22 2"></polygon></svg></span>
      <span>paperplane</span>
    </a>
    <nav class="site-nav-links" aria-label="Main navigation">
      <a href="/tool-desk">Tool Desk</a>
      <a href="/studio">Studio</a>
      <a href="/ai-intelligence">AI Docs</a>
      <a href="/pricing">Pricing</a>
      {auth_nav_html}
    </nav>
  </header>
  <main>
  <div class="box">
    <h1>404</h1>
    <h2>Page Not Found</h2>
    <p>The PDF tool or resource you are looking for does not exist or may have been moved.</p>
    <a href="/" class="btn">← Return to All Tools</a>
  </div>
  </main>
</body>
</html>"""
        )
    return JSONResponse(status_code=404, content={"detail": "Not Found"})



if __name__ == "__main__":
    from app import configured_port

    uvicorn.run(
        "server:app",
        host=os.getenv("PAPERPLANE_HOST", "127.0.0.1"),
        port=configured_port(),
        reload=False,
    )
