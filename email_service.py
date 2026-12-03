from __future__ import annotations

import json
import logging
import os
import re
import smtplib
import urllib.error
import urllib.request
import time
import uuid
from datetime import datetime, timezone
from html import escape
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid

logger = logging.getLogger("paperplane.email")

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").replace(" ", "").strip()
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL", "").strip() or os.getenv("SMTP_FROM", "").strip()
SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "Paperplane PDF Security")
SMTP_ENABLED = os.getenv("SMTP_ENABLED", "false").lower() in ("true", "1", "yes")
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "").strip()
PAPERPLANE_PUBLIC_URL = os.getenv("PAPERPLANE_PUBLIC_URL", "http://localhost:8000").rstrip("/")


def validate_production_sender() -> None:
    """Fail fast in production when outbound email is enabled without a valid From address."""
    env_mode = os.getenv("PAPERPLANE_ENV", "development").strip().lower()
    if env_mode != "production" or os.getenv("TESTING"):
        return
    if "pytest" in __import__("sys").modules:
        return
    has_provider = bool(RESEND_API_KEY or (SMTP_ENABLED and SMTP_HOST))
    if has_provider and not (_has_transactional_sender() or _has_authenticated_mailbox_smtp()):
        raise RuntimeError(
            "Production email delivery requires SMTP_FROM_EMAIL set to a verified non-consumer sending domain "
            "(or a matching authenticated SMTP_USER mailbox)."
        )


def _resolved_support_email() -> str:
    return (os.getenv("SUPPORT_EMAIL", "") or SUPPORT_EMAIL or "").strip()


def _support_footer_text() -> str:
    sup = _resolved_support_email()
    return f"\nSupport: {sup}" if sup else ""


def _support_footer_html() -> str:
    sup = _resolved_support_email()
    if not sup:
        return ""
    safe_sup = escape(sup, quote=True)
    return (
        f' <span style="margin:0 6px;">&middot;</span> '
        f'Support: <a href="mailto:{safe_sup}" style="color:#8da5a3;text-decoration:none;">{safe_sup}</a>'
    )

# Consumer mailbox domains are unsuitable when unauthenticated or paired with a
# separate API relay, because third-party relays cannot align SPF/DKIM/DMARC.
_CONSUMER_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "outlook.com",
    "hotmail.com", "live.com", "icloud.com", "me.com", "aol.com",
})


def _has_transactional_sender() -> bool:
    """Return whether the configured From address is a non-consumer mailbox."""
    address = SMTP_FROM_EMAIL.strip()
    match = re.fullmatch(r"[^@\s<>]+@([^@\s<>]+)", address)
    return bool(match and "." in match.group(1) and match.group(1).lower() not in _CONSUMER_MAIL_DOMAINS)


def _has_authenticated_mailbox_smtp() -> bool:
    """Return whether SMTP is explicitly authenticated for the exact configured mailbox."""
    from_addr = SMTP_FROM_EMAIL.strip().lower()
    user_addr = SMTP_USER.strip().lower()
    if not (SMTP_ENABLED and SMTP_HOST.strip() and user_addr and SMTP_PASSWORD.strip()):
        return False
    return bool(re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", from_addr) and from_addr == user_addr)


def _build_email_headers(from_addr: str) -> tuple[str, str, str]:
    """Return unique Date, Message-ID, and X-Entity-Ref-ID headers to prevent threading."""
    domain_match = re.search(r"@([^@\s<>]+)$", (from_addr or "").strip())
    domain = domain_match.group(1) if domain_match else None
    return formatdate(localtime=False), make_msgid(domain=domain), uuid.uuid4().hex


def _normalize_recipient_email(to_email: str) -> str:
    """Normalize whitespace while preserving valid subaddressing (+tag) in recipient addresses."""
    return str(to_email or "").strip()


def _send_resend_api(to_email: str, subject: str, html_body: str, text_body: str) -> bool:
    """Dispatches email via official Resend HTTPS REST API."""
    clean_recipient = _normalize_recipient_email(to_email)
    if not clean_recipient or "@" not in clean_recipient:
        logger.warning("Transactional email skipped: invalid recipient address")
        return False
    if not _has_transactional_sender():
        logger.error("Transactional email refused: From address must use a controlled sending domain, not a consumer mailbox.")
        return False
    try:
        from_email = SMTP_FROM_EMAIL.strip()
        if not from_email:
            logger.error("Transactional email refused: SMTP_FROM_EMAIL is not configured.")
            return False
        sender_header = f"{SMTP_FROM_NAME} <{from_email}>" if SMTP_FROM_NAME else from_email
        _date_hdr, message_id, entity_ref = _build_email_headers(from_email)
        payload = {
            "from": sender_header,
            "to": [clean_recipient],
            "subject": subject,
            "html": html_body,
            "text": text_body,
            "headers": {
                "X-Entity-Ref-ID": entity_ref,
                "Message-ID": message_id,
            },
        }
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "Paperplane-Email/1.0"
            },
            method="POST"
        )
        retry_delays = (0.25, 0.75)
        for attempt in range(len(retry_delays) + 1):
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if 200 <= resp.status < 300:
                        logger.info("Transactional email accepted by Resend API")
                        return True
                    status = int(resp.status)
            except urllib.error.HTTPError as http_err:
                status = int(http_err.code)
                if status not in (408, 425, 429) and status < 500:
                    logger.warning("Resend rejected transactional email with non-retryable HTTP status %s", status)
                    return False
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt >= len(retry_delays):
                    logger.warning("Resend transport failed after %s attempts (%s)", attempt + 1, type(exc).__name__)
                    return False
                logger.warning("Resend transport failed (%s); retry %s/%s", type(exc).__name__, attempt + 1, len(retry_delays))
                time.sleep(retry_delays[attempt])
                continue
            except Exception as exc:
                logger.warning("Resend dispatch failed (%s)", type(exc).__name__)
                return False

            if status not in (408, 425, 429) and status < 500:
                logger.warning("Resend returned non-retryable HTTP status %s", status)
                return False
            if attempt >= len(retry_delays):
                logger.warning("Resend exhausted retries after HTTP status %s", status)
                return False
            logger.warning("Resend returned transient HTTP status %s; retry %s/%s", status, attempt + 1, len(retry_delays))
            time.sleep(retry_delays[attempt])
        return False
    except Exception as exc:
        logger.warning("Resend setup failed (%s)", type(exc).__name__)
        return False


def _send_smtp(to_email: str, subject: str, html_body: str, text_body: str) -> bool:
    """Dispatches an email synchronously via SMTP with TLS. Returns True on success."""
    clean_recipient = _normalize_recipient_email(to_email)
    if not clean_recipient or "@" not in clean_recipient:
        logger.warning("SMTP dispatch skipped: invalid recipient address")
        return False
    if not SMTP_ENABLED or not SMTP_HOST:
        return False
    if not _has_transactional_sender() and not _has_authenticated_mailbox_smtp():
        logger.error("Transactional email refused: From address must use a controlled sending domain or matching authenticated SMTP mailbox.")
        return False

    msg = MIMEMultipart("alternative")
    date_hdr, message_id, entity_ref = _build_email_headers(SMTP_FROM_EMAIL)
    msg["Subject"] = subject
    msg["From"] = formataddr((SMTP_FROM_NAME, SMTP_FROM_EMAIL))
    msg["To"] = clean_recipient
    msg["Date"] = date_hdr
    msg["Message-ID"] = message_id
    msg["X-Entity-Ref-ID"] = entity_ref

    part1 = MIMEText(text_body, "plain", "utf-8")
    part2 = MIMEText(html_body, "html", "utf-8")
    msg.attach(part1)
    msg.attach(part2)
    raw_msg = msg.as_string()

    retry_delays = (0.3,)
    for attempt in range(len(retry_delays) + 1):
        server = None
        try:
            if SMTP_PORT == 465:
                server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=10)
            else:
                server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10)
                server.ehlo()
                server.starttls()
                server.ehlo()

            if SMTP_USER and SMTP_PASSWORD:
                server.login(SMTP_USER, SMTP_PASSWORD)

            rejected = server.sendmail(SMTP_FROM_EMAIL, [clean_recipient], raw_msg)
            if rejected:
                logger.warning("SMTP rejected recipient(s): %s", list(rejected.keys()))
                return False
            logger.info("Transactional email accepted by SMTP")
            return True
        except (smtplib.SMTPException, OSError) as exc:
            if attempt < len(retry_delays):
                logger.warning("SMTP transient failure (%s); retrying", type(exc).__name__)
                time.sleep(retry_delays[attempt])
                continue
            logger.warning("SMTP transactional delivery failed (%s)", type(exc).__name__)
            return False
        except Exception as exc:
            logger.warning("SMTP transactional delivery failed (%s)", type(exc).__name__)
            return False
        finally:
            if server is not None:
                try:
                    server.quit()
                except Exception:
                    pass
    return False


def _dispatch_email(to_email: str, subject: str, html_body: str, text_body: str, *, allow_simulated: bool = True) -> bool:
    """Prefer the authenticated transactional API, then SMTP, with no false delivery success."""
    clean_recipient = _normalize_recipient_email(to_email)
    if not clean_recipient or "@" not in clean_recipient or re.search(r"[\r\n\x00]", clean_recipient):
        logger.warning("Transactional email refused: malformed recipient address")
        return False
    has_provider = bool(RESEND_API_KEY or (SMTP_ENABLED and SMTP_HOST))
    can_resend = bool(RESEND_API_KEY and _has_transactional_sender())
    can_smtp = bool(SMTP_ENABLED and SMTP_HOST and (_has_transactional_sender() or _has_authenticated_mailbox_smtp()))
    if has_provider and not (can_resend or can_smtp):
        logger.error("Transactional email refused: configure a From address on a controlled, authenticated sending domain.")
        return False

    # Prefer the API sender because it provides provider-managed domain
    # authentication and delivery reporting; SMTP is a fallback only.
    if can_resend:
        resend_ok = _send_resend_api(clean_recipient, subject, html_body, text_body)
        if resend_ok:
            return True
        logger.warning("Resend API failed, checking SMTP fallback...")

    if can_smtp:
        smtp_ok = _send_smtp(clean_recipient, subject, html_body, text_body)
        if smtp_ok:
            return True

    if allow_simulated:
        logger.info(
            "Email dispatch simulated for %s (Subject: %s)\n[DISPATCH PREVIEW]:\n%s",
            to_email, subject, text_body
        )
        return True
    logger.error("Transactional email was not delivered because no configured provider accepted the message.")
    return False


def send_otp_email(to_email: str, otp_code: str, purpose: str = "login") -> bool:
    """Sends a 6-digit one-time password (OTP) verification email for signup or login."""
    norm_purpose = purpose.lower().strip()
    is_signup = norm_purpose == "signup"
    is_delete = norm_purpose == "delete_account"
    action_name = (
        "Confirm Your Account"
        if is_signup
        else "Confirm Account Deletion"
        if is_delete
        else "Sign-In Verification"
    )
    safe_to_email = escape(str(to_email), quote=True)
    subject = f"Paperplane PDF {action_name} verification"

    headline = (
        "Confirm Your Paperplane PDF Account"
        if is_signup
        else "Confirm Permanent Account Deletion"
        if is_delete
        else "Two-Factor Sign-In Verification"
    )
    explanation = (
        f"Thank you for creating an account with <strong style='color: #ffffff;'>{safe_to_email}</strong>. "
        f"Please enter the 6-digit one-time code below to verify your email and activate your account:"
        if is_signup
        else f"We received a request to permanently delete your Paperplane PDF account (<strong style='color: #ffffff;'>{safe_to_email}</strong>). "
        f"Enter the 6-digit confirmation code below inside Settings to complete account removal:"
        if is_delete
        else f"A sign-in request was initiated for your Paperplane PDF account (<strong style='color: #ffffff;'>{safe_to_email}</strong>). "
        f"Enter the 6-digit one-time verification code below to complete your login:"
    )

    text_body = (
        f"Hello,\n\n"
        f"{headline}\n\n"
        f"Your 6-digit one-time code is: {otp_code}\n\n"
        f"This code will expire in 10 minutes. If you do not see it right away, check Spam or All Mail.\n"
        f"If you did not initiate this request, you can safely disregard this message. Never share this code with anyone.\n\n"
        f"The Paperplane PDF Security Team\n{PAPERPLANE_PUBLIC_URL}{_support_footer_text()}"
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0d1416; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 540px; margin: 0 auto; background-color: #141e21; border: 1px solid #28393d; border-radius: 12px; padding: 28px; box-shadow: 0 4px 20px rgba(0,0,0,0.3);">
    <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 20px;">
      <div style="background-color: #ff4b26; width: 32px; height: 32px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; color: #ffffff; text-align: center; line-height: 32px;">P</div>
      <span style="font-size: 18px; font-weight: 700; color: #f0f5f4; margin-left: 8px;">Paperplane PDF</span>
    </div>
    <h2 style="font-size: 20px; color: #f0f5f4; margin-top: 0; margin-bottom: 12px;">{headline}</h2>
    <p style="color: #a3b8b6; font-size: 14px; line-height: 1.5; margin-bottom: 20px;">
      {explanation}
    </p>
    <div style="font-size: 36px; font-weight: 800; letter-spacing: 10px; color: #ff4b26; background: #1a2528; border: 1.5px dashed #ff4b26; padding: 18px 24px; text-align: center; border-radius: 10px; margin: 24px 0; font-family: monospace;">
      {otp_code}
    </div>
    <div style="background-color: #1a2528; border: 1px solid #33484c; border-radius: 8px; padding: 14px; margin-bottom: 24px; font-size: 13px;">
      <div style="margin-bottom: 6px;"><strong style="color: #a3b8b6;">Validity:</strong> <span style="color: #f0f5f4;">10 minutes</span></div>
      <div><strong style="color: #a3b8b6;">Security Notice:</strong> <span style="color: #a3b8b6;">Do not share this code with anyone. Paperplane staff will never ask for your code.</span></div>
      <div style="margin-top: 6px; color: #8da5a3;">Delivery tip: Requesting a new code invalidates older codes once the new email is accepted; check Spam or All Mail if delayed.</div>
    </div>
    <p style="color: #708684; font-size: 12px; line-height: 1.4; margin-bottom: 20px;">
      If you did not initiate this request, you can safely ignore this email.
    </p>
    <div style="border-top: 1px solid #28393d; padding-top: 18px; font-size: 12px; color: #708684; text-align: center;">
      Ephemeral Local Document Processing &middot; Privacy-First Security{_support_footer_html()}
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(to_email, subject, html_body, text_body, allow_simulated=False)


def send_login_notification(to_email: str, client_ip: str = "Unknown", user_agent: str = "") -> bool:
    """Sends a security notification when a user logs in."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = "Security Alert: Your Paperplane PDF account was logged in"
    safe_to_email = escape(str(to_email), quote=True)
    safe_client_ip = escape(str(client_ip), quote=True)
    safe_user_agent = escape(str(user_agent[:60]), quote=True)
    
    agent_info = f"\nBrowser / Device: {user_agent}" if user_agent else ""
    text_body = (
        f"Hello,\n\n"
        f"Your Paperplane PDF account ({to_email}) was successfully logged in.\n"
        f"Time: {now_utc}\n"
        f"IP Address: {client_ip}{agent_info}\n\n"
        f"If this was you, you can safely ignore this alert.\n"
        f"If you did not sign in, please secure your account immediately by resetting your password.\n\n"
        f"The Paperplane PDF Security Team\n{PAPERPLANE_PUBLIC_URL}{_support_footer_text()}"
    )

    ua_row = f'<div><strong style="color: #a3b8b6;">Device:</strong> <span style="color: #f0f5f4;">{safe_user_agent}</span></div>' if user_agent else ""

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0d1416; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 540px; margin: 0 auto; background-color: #141e21; border: 1px solid #28393d; border-radius: 12px; padding: 28px; box-shadow: 0 4px 20px rgba(0,0,0,0.3);">
    <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 20px;">
      <div style="background-color: #ff4b26; width: 32px; height: 32px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; color: #ffffff; text-align: center; line-height: 32px;">P</div>
      <span style="font-size: 18px; font-weight: 700; color: #f0f5f4; margin-left: 8px;">Paperplane PDF</span>
    </div>
    <h2 style="font-size: 20px; color: #f0f5f4; margin-top: 0; margin-bottom: 12px;">Your Account Was Logged In</h2>
    <p style="color: #a3b8b6; font-size: 14px; line-height: 1.5; margin-bottom: 20px;">
      Your Paperplane PDF account (<strong style="color: #ffffff;">{safe_to_email}</strong>) was successfully logged in.
    </p>
    <div style="background-color: #1a2528; border: 1px solid #33484c; border-radius: 8px; padding: 14px; margin-bottom: 24px; font-size: 13px;">
      <div style="margin-bottom: 6px;"><strong style="color: #a3b8b6;">Timestamp:</strong> <span style="color: #f0f5f4;">{now_utc}</span></div>
      <div style="margin-bottom: 6px;"><strong style="color: #a3b8b6;">Client IP:</strong> <span style="color: #f0f5f4;">{safe_client_ip}</span></div>
      {ua_row}
    </div>
    <p style="color: #a3b8b6; font-size: 13px; line-height: 1.5; margin-bottom: 24px;">
      If this was you, no action is needed. If you did not sign in or suspect unauthorized access, reset your password right away.
    </p>
    <div style="border-top: 1px solid #28393d; padding-top: 18px; font-size: 12px; color: #708684; text-align: center;">
      Ephemeral Local Document Processing &middot; Privacy-First Security{_support_footer_html()}
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(to_email, subject, html_body, text_body, allow_simulated=False)


def send_admin_login_otp(to_email: str, otp_code: str, client_ip: str = "Unknown") -> bool:
    """Dispatches a high-priority 6-digit OTP for owner admin authentication."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    safe_client_ip = escape(str(client_ip), quote=True)
    subject = "Paperplane PDF admin sign-in verification"

    text_body = (
        f"Admin Sign-In Verification\n\n"
        f"A login request was initiated for the Paperplane PDF Admin Console.\n\n"
        f"Your 6-digit verification code is: {otp_code}\n\n"
        f"Time: {now_utc}\n"
        f"IP: {client_ip}\n"
        f"Validity: 10 minutes\n\n"
        f"If you did not initiate this login, your credentials may be compromised. Lock down the server immediately.\n\n"
        f"— Paperplane PDF Security System"
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b1113; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 540px; margin: 0 auto; background-color: #141f22; border: 1px solid #26373b; border-radius: 12px; padding: 28px; box-shadow: 0 8px 30px rgba(0,0,0,0.5);">
    <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 20px;">
      <div style="background-color: #ff4b26; width: 34px; height: 34px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; color: #ffffff; text-align: center; line-height: 34px;">P</div>
      <span style="font-size: 18px; font-weight: 700; color: #f0f5f4; margin-left: 8px;">Paperplane Admin Security</span>
    </div>
    <h2 style="font-size: 20px; color: #f0f5f4; margin-top: 0; margin-bottom: 12px;">Admin Authentication OTP</h2>
    <p style="color: #8ca3a2; font-size: 14px; line-height: 1.5; margin-bottom: 20px;">
      A sign-in request was initiated for the Paperplane Owner Console from IP: <strong style="color: #ffffff;">{safe_client_ip}</strong>.
      Enter the one-time code below to unlock the dashboard:
    </p>
    <div style="font-size: 38px; font-weight: 900; letter-spacing: 12px; color: #ff4b26; background: #0f181a; border: 2px dashed #ff4b26; padding: 18px 24px; text-align: center; border-radius: 10px; margin: 24px 0; font-family: monospace;">
      {otp_code}
    </div>
    <div style="background-color: #0f181a; border: 1px solid #233438; border-radius: 8px; padding: 14px; margin-bottom: 24px; font-size: 13px;">
      <div style="margin-bottom: 6px;"><strong style="color: #8ca3a2;">Time:</strong> <span style="color: #f0f5f4;">{now_utc}</span></div>
      <div style="margin-bottom: 6px;"><strong style="color: #8ca3a2;">Validity:</strong> <span style="color: #34d399;">10 minutes</span></div>
      <div><strong style="color: #8ca3a2;">Notice:</strong> <span style="color: #f87171;">Never share this code with anyone.</span></div>
    </div>
    <div style="border-top: 1px solid #26373b; padding-top: 16px; font-size: 12px; color: #64748b; text-align: center;">
      Paperplane PDF &middot; Zero-Trust Ephemeral Infrastructure
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(to_email, subject, html_body, text_body, allow_simulated=False)


def send_admin_unlock_otp(to_email: str, otp_code: str, client_ip: str = "Unknown") -> bool:
    """Dispatch a 6-digit recovery OTP to the superadmin after 3 failed admin attempts."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    safe_client_ip = escape(str(client_ip), quote=True)
    subject = "Paperplane PDF admin retry verification"

    text_body = (
        f"Admin Retry Verification Required\n\n"
        f"3 consecutive failed admin login attempts were detected from IP {client_ip}.\n"
        f"Enter the 6-digit verification code below to grant 3 fresh sign-in attempts:\n\n"
        f"Verification code: {otp_code}\n\n"
        f"Time: {now_utc}\n"
        f"Validity: 10 minutes\n\n"
        f"If you did not initiate this request, review active admin sessions immediately.\n\n"
        f"— Paperplane PDF Security System"
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b1113; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 540px; margin: 0 auto; background-color: #141f22; border: 1px solid #d97706; border-radius: 12px; padding: 28px; box-shadow: 0 8px 30px rgba(0,0,0,0.5);">
    <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 20px;">
      <div style="background-color: #ff4b26; width: 34px; height: 34px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; color: #ffffff; text-align: center; line-height: 34px;">P</div>
      <span style="font-size: 18px; font-weight: 700; color: #f0f5f4; margin-left: 8px;">Paperplane Admin Verification</span>
    </div>
    <h2 style="font-size: 20px; color: #fbbf24; margin-top: 0; margin-bottom: 12px;">3 Failed Admin Attempts — Verify to Retry</h2>
    <p style="color: #8ca3a2; font-size: 14px; line-height: 1.5; margin-bottom: 20px;">
      Three consecutive failed admin login attempts were recorded from IP <strong style="color: #ffffff;">{safe_client_ip}</strong>.
      Enter this 6-digit code in the Admin Console to grant 3 fresh login attempts:
    </p>
    <div style="font-size: 38px; font-weight: 900; letter-spacing: 12px; color: #fbbf24; background: #0f181a; border: 2px dashed #f59e0b; padding: 18px 24px; text-align: center; border-radius: 10px; margin: 24px 0; font-family: monospace;">
      {otp_code}
    </div>
    <div style="background-color: #0f181a; border: 1px solid #233438; border-radius: 8px; padding: 14px; margin-bottom: 24px; font-size: 13px;">
      <div style="margin-bottom: 6px;"><strong style="color: #8ca3a2;">Time:</strong> <span style="color: #f0f5f4;">{now_utc}</span></div>
      <div style="margin-bottom: 6px;"><strong style="color: #8ca3a2;">Validity:</strong> <span style="color: #34d399;">10 minutes</span></div>
      <div><strong style="color: #8ca3a2;">Notice:</strong> <span style="color: #f87171;">Never share this code with anyone.</span></div>
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(to_email, subject, html_body, text_body, allow_simulated=False)


def send_admin_lockout_alert(to_email: str, client_ip: str = "Unknown", failure_reason: str = "") -> bool:
    """Dispatches a critical security lockout notification after 3 failed admin login attempts."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = "🚨 CRITICAL: Admin Console Locked (3 Failed Attempts) — Paperplane PDF"
    safe_client_ip = escape(str(client_ip), quote=True)
    safe_failure_reason = escape(str(failure_reason or "3 consecutive failed attempts on admin secret key/code"), quote=True)

    text_body = (
        f"CRITICAL SECURITY ALERT: ADMIN CONSOLE LOCKED\n\n"
        f"3 consecutive failed admin login attempts were detected on Paperplane PDF.\n\n"
        f"Action Taken: The Admin Console has been LOCKED FOR 24 HOURS.\n"
        f"No admin logins will be permitted until the 24-hour lockout expires.\n\n"
        f"Timestamp: {now_utc}\n"
        f"Source IP Address: {client_ip}\n"
        f"Reason: {failure_reason or '3 consecutive failed attempts on admin secret key/code'}\n\n"
        f"If this was NOT you, an unauthorized party may be attempting to access your administrative dashboard.\n"
        f"Server logs have been recorded with source IP and headers.\n\n"
        f"— Paperplane PDF Security Sentinel"
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b1113; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 560px; margin: 0 auto; background-color: #1a0f0f; border: 2px solid #ef4444; border-radius: 12px; padding: 28px; box-shadow: 0 8px 32px rgba(239,68,68,0.25);">
    <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 20px;">
      <div style="background-color: #ef4444; width: 34px; height: 34px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; color: #ffffff; text-align: center; line-height: 34px; font-size: 18px;">⚠️</div>
      <span style="font-size: 18px; font-weight: 800; color: #f87171; margin-left: 8px;">SECURITY LOCKOUT ENFORCED</span>
    </div>
    <h2 style="font-size: 20px; color: #ffffff; margin-top: 0; margin-bottom: 12px;">Admin Console Locked (3 Failed Attempts)</h2>
    <p style="color: #fca5a5; font-size: 14px; line-height: 1.5; margin-bottom: 20px;">
      3 consecutive incorrect login attempts were recorded for the Paperplane Owner Console.
      To prevent brute-force attacks, the console has been <strong>automatically locked for 24 hours</strong>.
    </p>
    <div style="background-color: #271414; border: 1px solid #7f1d1d; border-radius: 8px; padding: 16px; margin-bottom: 24px; font-size: 13px;">
      <div style="margin-bottom: 8px;"><strong style="color: #fca5a5;">Lock Duration:</strong> <span style="color: #ef4444; font-weight: 700;">24 Hours (No logins accepted)</span></div>
      <div style="margin-bottom: 8px;"><strong style="color: #fca5a5;">Detection Time:</strong> <span style="color: #ffffff;">{now_utc}</span></div>
      <div style="margin-bottom: 8px;"><strong style="color: #fca5a5;">Source IP:</strong> <span style="font-family: monospace; color: #ffffff;">{safe_client_ip}</span></div>
      <div><strong style="color: #fca5a5;">Cause:</strong> <span style="color: #ffffff;">{safe_failure_reason}</span></div>
    </div>
    <p style="color: #991b1b; font-size: 13px; line-height: 1.5; margin-bottom: 20px;">
      If you did not initiate these attempts, your server is actively resisting an unauthorized intrusion. The audit trail has captured all incoming network telemetry.
    </p>
    <div style="border-top: 1px solid #7f1d1d; padding-top: 16px; font-size: 12px; color: #7f1d1d; text-align: center;">
      Paperplane PDF &middot; Automated Intrusion Defense Sentinel
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(to_email, subject, html_body, text_body, allow_simulated=False)


def send_waitlist_alert(signup_email: str, platform: str = "all", waitlist_position: int = 0, ip_address: str = "") -> bool:
    """Notify the admin when a new user joins the waitlist."""
    admin_email = os.getenv("ADMIN_ALERT_EMAIL", "").strip()
    if not admin_email:
        logger.warning("Waitlist notification skipped because ADMIN_ALERT_EMAIL is not configured.")
        return False
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    safe_subject_email = re.sub(r"[\r\n\x00-\x1f\x7f]", "", str(signup_email))[:254]
    subject = f"🎉 New Waitlist Signup — {safe_subject_email}"
    safe_signup_email = escape(str(signup_email), quote=True)
    safe_platform = escape(str(platform), quote=True)
    safe_ip_address = escape(str(ip_address or "unknown"), quote=True)

    text_body = (
        f"New Paperplane PDF waitlist signup!\n\n"
        f"Email:    {signup_email}\n"
        f"Platform: {platform}\n"
        f"Position: #{waitlist_position}\n"
        f"Time:     {now_utc}\n"
        f"IP:       {ip_address or 'unknown'}\n\n"
        f"View dashboard: {PAPERPLANE_PUBLIC_URL}/admin\n\n"
        f"— Paperplane PDF Notifications"
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0d1416; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 540px; margin: 0 auto; background-color: #141e21; border: 1px solid #28393d; border-radius: 12px; padding: 28px; box-shadow: 0 4px 20px rgba(0,0,0,0.3);">
    <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 20px;">
      <div style="background-color: #ff4b26; width: 32px; height: 32px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; color: #ffffff; text-align: center; line-height: 32px;">P</div>
      <span style="font-size: 18px; font-weight: 700; color: #f0f5f4; margin-left: 8px;">Paperplane PDF</span>
    </div>
    <h2 style="font-size: 20px; color: #ff4b26; margin-top: 0; margin-bottom: 12px;">🎉 New Waitlist Signup!</h2>
    <div style="background-color: #1a2528; border: 1px solid #33484c; border-radius: 8px; padding: 14px; margin-bottom: 24px; font-size: 14px;">
      <div style="margin-bottom: 8px;"><strong style="color: #a3b8b6;">Email:</strong> <span style="color: #f0f5f4;">{safe_signup_email}</span></div>
      <div style="margin-bottom: 8px;"><strong style="color: #a3b8b6;">Platform:</strong> <span style="color: #f0f5f4;">{safe_platform}</span></div>
      <div style="margin-bottom: 8px;"><strong style="color: #a3b8b6;">Position:</strong> <span style="color: #ff4b26; font-weight: 700;">#{waitlist_position}</span></div>
      <div style="margin-bottom: 8px;"><strong style="color: #a3b8b6;">Signed up at:</strong> <span style="color: #f0f5f4;">{now_utc}</span></div>
      <div><strong style="color: #a3b8b6;">IP Address:</strong> <span style="color: #f0f5f4;">{safe_ip_address}</span></div>
    </div>
    <div style="border-top: 1px solid #28393d; padding-top: 18px; font-size: 12px; color: #708684; text-align: center;">
      Paperplane PDF &middot; Admin Notification System
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(admin_email, subject, html_body, text_body)


def send_support_ticket_alert(
    ticket_ref: str,
    reply_email: str,
    category: str,
    subject: str,
    message: str,
    *,
    order_id: str = "",
    page_context: dict | None = None,
    ip_address: str = "",
) -> bool:
    """Forward a customer support ticket summary cleanly to the configured owner alert mailbox."""
    admin_email = os.getenv("ADMIN_ALERT_EMAIL", "").strip() or os.getenv("SUPPORT_EMAIL", "").strip()
    if not admin_email:
        logger.warning("Support ticket %s email alert skipped because ADMIN_ALERT_EMAIL is not configured.", ticket_ref)
        return False
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    safe_subject = re.sub(r"[\r\n\x00-\x1f\x7f]", "", str(subject))[:120]
    safe_cat = re.sub(r"[\r\n\x00-\x1f\x7f]", "", str(category))[:40]
    email_subject = f"[{ticket_ref}] Paperplane Support ({safe_cat}): {safe_subject}"

    ctx_lines = "\n".join(f"  - {k}: {v}" for k, v in (page_context or {}).items()) or "  - (none attached)"
    text_body = (
        f"New Customer Support Ticket — {ticket_ref}\n\n"
        f"Reply-To Email: {reply_email}\n"
        f"Category:       {category}\n"
        f"Order ID:       {order_id or '—'}\n"
        f"Time (UTC):     {now_utc}\n"
        f"Client IP:      {ip_address or 'unknown'}\n\n"
        f"Subject:\n{subject}\n\n"
        f"Message:\n{message}\n\n"
        f"Context:\n{ctx_lines}\n\n"
        f"Review in Admin Console: {PAPERPLANE_PUBLIC_URL}/admin\n"
    )
    ctx_html = "".join(
        f"<div><strong style='color:#a3b8b6;'>{escape(str(k))}:</strong> <span style='color:#f0f5f4;'>{escape(str(v))}</span></div>"
        for k, v in (page_context or {}).items()
    )
    html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background:#0d1416; color:#f0f5f4; padding:24px;">
  <div style="max-width:580px; margin:0 auto; background:#141e21; border:1px solid #28393d; border-radius:12px; padding:24px;">
    <h2 style="margin:0 0 12px; color:#ff4b26;">Support Ticket {escape(ticket_ref)}</h2>
    <div style="background:#1a2528; border:1px solid #33484c; border-radius:8px; padding:12px; font-size:13px; margin-bottom:16px;">
      <div><strong style="color:#a3b8b6;">Reply To:</strong> <a style="color:#ff8a65;" href="mailto:{escape(reply_email, quote=True)}">{escape(reply_email)}</a></div>
      <div><strong style="color:#a3b8b6;">Category:</strong> {escape(category)}</div>
      <div><strong style="color:#a3b8b6;">Order ID:</strong> {escape(order_id or '—')}</div>
      <div><strong style="color:#a3b8b6;">Time:</strong> {now_utc}</div>
      {ctx_html}
    </div>
    <h3 style="margin:0 0 8px; font-size:15px;">{escape(subject)}</h3>
    <p style="white-space:pre-wrap; line-height:1.5; color:#d7e4e2; font-size:13.5px;">{escape(message)}</p>
  </div>
</body></html>"""
    return _dispatch_email(admin_email, email_subject, html_body, text_body, allow_simulated=True)


def send_password_reset_email(to_email: str, reset_token: str, base_url: str | None = None) -> bool:
    """Sends a cryptographically secure 30-minute password reset link."""
    domain = (base_url or PAPERPLANE_PUBLIC_URL).rstrip("/")
    reset_url = f"{domain}/?reset_token={reset_token}"
    safe_to_email = escape(str(to_email), quote=True)
    safe_reset_url = escape(reset_url, quote=True)
    subject = "Reset Your Paperplane PDF Password"

    text_body = (
        f"Hello,\n\n"
        f"We received a request to reset your Paperplane PDF password.\n"
        f"To reset your password, click the link below (valid for 30 minutes):\n\n"
        f"{reset_url}\n\n"
        f"If you did not request a password reset, please ignore this email.\n\n"
        f"The Paperplane PDF Team{_support_footer_text()}"
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0d1416; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 540px; margin: 0 auto; background-color: #141e21; border: 1px solid #28393d; border-radius: 12px; padding: 28px; box-shadow: 0 4px 20px rgba(0,0,0,0.3);">
    <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 20px;">
      <div style="background-color: #ff4b26; width: 32px; height: 32px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; color: #ffffff; text-align: center; line-height: 32px;">P</div>
      <span style="font-size: 18px; font-weight: 700; color: #f0f5f4; margin-left: 8px;">Paperplane PDF</span>
    </div>
    <h2 style="font-size: 20px; color: #f0f5f4; margin-top: 0; margin-bottom: 12px;">Reset Your Password</h2>
    <p style="color: #a3b8b6; font-size: 14px; line-height: 1.5; margin-bottom: 24px;">
      We received a request to reset the password for <strong style="color: #ffffff;">{safe_to_email}</strong>. Click the button below to choose a new password. This link expires in 30 minutes.
    </p>
    <div style="text-align: center; margin-bottom: 28px;">
      <a href="{safe_reset_url}" style="background-color: #ff4b26; color: #ffffff; padding: 12px 28px; font-size: 14px; font-weight: 600; text-decoration: none; border-radius: 8px; display: inline-block;">
        Reset Password &rarr;
      </a>
    </div>
    <p style="color: #708684; font-size: 12px; line-height: 1.4; margin-bottom: 20px;">
      Or copy and paste this URL into your browser:<br>
      <a href="{safe_reset_url}" style="color: #ff4b26; word-break: break-all;">{safe_reset_url}</a>
    </p>
    <p style="color: #a3b8b6; font-size: 12px; line-height: 1.4;">
      If you did not request this password reset, no action is needed and your account remains secure.
    </p>
    <div style="border-top: 1px solid #28393d; padding-top: 18px; font-size: 12px; color: #708684; text-align: center; margin-top: 24px;">
      Paperplane PDF &middot; Zero-Knowledge Document Privacy{_support_footer_html()}
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(to_email, subject, html_body, text_body, allow_simulated=False)


def send_password_changed_notification(to_email: str, client_ip: str = "Unknown") -> bool:
    """Sends a security confirmation when the password has been modified."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = "Security Alert: Your Paperplane PDF Password Was Changed"
    safe_to_email = escape(str(to_email), quote=True)
    safe_client_ip = escape(str(client_ip), quote=True)

    text_body = (
        f"Hello,\n\n"
        f"The password for your Paperplane PDF account ({to_email}) was successfully changed.\n"
        f"Time: {now_utc}\n"
        f"IP Address: {client_ip}\n\n"
        f"If you initiated this change, no further action is required.\n"
        f"If you did NOT change your password, please contact support and reset your password immediately.\n\n"
        f"The Paperplane PDF Security Team\n{PAPERPLANE_PUBLIC_URL}{_support_footer_text()}"
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0d1416; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 540px; margin: 0 auto; background-color: #141e21; border: 1px solid #28393d; border-radius: 12px; padding: 28px; box-shadow: 0 4px 20px rgba(0,0,0,0.3);">
    <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 20px;">
      <div style="background-color: #ff4b26; width: 32px; height: 32px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; color: #ffffff; text-align: center; line-height: 32px;">P</div>
      <span style="font-size: 18px; font-weight: 700; color: #f0f5f4; margin-left: 8px;">Paperplane PDF</span>
    </div>
    <h2 style="font-size: 20px; color: #f0f5f4; margin-top: 0; margin-bottom: 12px;">Password Changed Successfully</h2>
    <p style="color: #a3b8b6; font-size: 14px; line-height: 1.5; margin-bottom: 20px;">
      The password for your Paperplane PDF account (<strong style="color: #ffffff;">{safe_to_email}</strong>) was recently updated.
    </p>
    <div style="background-color: #1a2528; border: 1px solid #33484c; border-radius: 8px; padding: 14px; margin-bottom: 24px; font-size: 13px;">
      <div style="margin-bottom: 6px;"><strong style="color: #a3b8b6;">Changed At:</strong> <span style="color: #f0f5f4;">{now_utc}</span></div>
      <div><strong style="color: #a3b8b6;">Request IP:</strong> <span style="color: #f0f5f4;">{safe_client_ip}</span></div>
    </div>
    <p style="color: #a3b8b6; font-size: 13px; line-height: 1.5;">
      If you performed this action, you can safely disregard this message. If you did not authorize this change, please recover your account immediately.
    </p>
    <div style="border-top: 1px solid #28393d; padding-top: 18px; font-size: 12px; color: #708684; text-align: center; margin-top: 24px;">
      Paperplane PDF &middot; Ephemeral Document Infrastructure{_support_footer_html()}
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(to_email, subject, html_body, text_body, allow_simulated=False)


def send_support_reply_email(
    to_email: str,
    ticket_ref: str,
    original_subject: str,
    reply_message: str,
) -> bool:
    """Send an administrator reply directly to a user's support ticket email address."""
    safe_ref = re.sub(r"[\r\n\x00-\x1f\x7f]", "", str(ticket_ref))[:40]
    safe_subj = re.sub(r"[\r\n\x00-\x1f\x7f]", "", str(original_subject))[:120]
    subject = f"Re: [{safe_ref}] {safe_subj}"
    text_body = (
        f"Hello,\n\n"
        f"Update on your Paperplane PDF support ticket ({safe_ref}):\n\n"
        f"{reply_message}\n\n"
        f"The Paperplane PDF Support Team\n{PAPERPLANE_PUBLIC_URL}{_support_footer_text()}"
    )
    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0d1416; color: #f0f5f4; margin: 0; padding: 32px 16px;">
  <div style="max-width: 560px; margin: 0 auto; background-color: #141e21; border: 1px solid #28393d; border-radius: 12px; padding: 28px;">
    <h2 style="font-size: 18px; color: #ff4b26; margin: 0 0 12px;">Support Update &middot; {escape(safe_ref)}</h2>
    <p style="font-size: 13px; color: #a3b8b6; margin: 0 0 14px;">Re: <strong style="color: #f0f5f4;">{escape(safe_subj)}</strong></p>
    <div style="background: #1a2528; border: 1px solid #33484c; border-radius: 8px; padding: 16px; white-space: pre-wrap; line-height: 1.55; color: #f0f5f4; font-size: 14px;">{escape(reply_message)}</div>
    <div style="border-top: 1px solid #28393d; padding-top: 16px; font-size: 12px; color: #708684; text-align: center; margin-top: 22px;">
      Paperplane PDF Support{_support_footer_html()}
    </div>
  </div>
</body>
</html>"""
    return _dispatch_email(to_email, subject, html_body, text_body, allow_simulated=False)
