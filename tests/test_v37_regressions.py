from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch
import urllib.parse

import fitz
from fastapi.testclient import TestClient
from PIL import Image
import pytest

import ai_engine
import config
import converters
import persistence
import scripts.backup_db as backup_db
import server


ROOT = Path(__file__).resolve().parents[1]


def _setup_isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "test_v37.db") -> Path:
    db_path = tmp_path / name
    monkeypatch.setattr(persistence, "DATABASE", db_path)
    persistence.init_db()
    return db_path


def _make_sample_pdf(path: Path, lines_by_page: list[list[str]]) -> Path:
    with fitz.open() as doc:
        for lines in lines_by_page:
            page = doc.new_page()
            y = 72
            for line in lines:
                page.insert_text((72, y), line, fontsize=12)
                y += 18
        doc.save(str(path))
    return path


def _login_user_client(email: str, password: str = "StrongPass!987", tier: str = "free") -> tuple[TestClient, dict]:
    user = persistence.get_user_by_email(email)
    if not user:
        user_id = persistence.create_user(email, password)
        user = persistence.get_user(user_id)
    if tier != "free":
        persistence.set_user_tier(user["id"], tier, expires_at=int(time.time()) + 30 * 86400)
        user = persistence.get_user(user["id"])
    session = persistence.create_session_for_user(user["id"])
    client = TestClient(server.app)
    client.cookies.set("paperplane_token", session["token"])
    return client, user


def _admin_session_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    admin_email = server.PRIMARY_ADMIN_EMAIL
    secret_session = "v37-admin-session-token"
    monkeypatch.setattr(
        server,
        "get_admin_session",
        lambda tok: {"email": admin_email, "role": "superadmin"} if tok == secret_session else None,
    )
    client = TestClient(server.app)
    client.headers.update({"X-Admin-Session": secret_session})
    return client


def test_v37_version_1_0_0_and_public_url_trusted_origins():
    assert server.app.version == "1.0.0"
    assert "Paperplane/1.0" in (ROOT / "converters.py").read_text(encoding="utf-8")
    assert "Paperplane/1.0" in (ROOT / "server.py").read_text(encoding="utf-8")

    env = {
        **os.environ,
        "PAPERPLANE_SKIP_DOTENV": "1",
        "PAPERPLANE_PUBLIC_URL": "https://paperplane-demo.example.com/app",
    }
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, config; print(json.dumps({'hosts': config.TRUSTED_HOSTS, 'origins': config.ALLOWED_ORIGINS}))",
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    cfg = json.loads(probe.stdout)
    assert "paperplane-demo.example.com" in cfg["hosts"]
    assert "https://paperplane-demo.example.com" in cfg["origins"]

    assert isinstance(config.TRUSTED_HOSTS, list) and len(config.TRUSTED_HOSTS) >= 2
    client = TestClient(server.app)
    health = client.get("/api/health")
    assert health.status_code == 200
    assert "1.0.0" in str(health.json().get("version"))
    assert client.get("/").status_code == 200


def test_v37_id549_exam_pass_blocked_by_active_paid_30d_plan(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "CASHFREE_APP_ID", "cf_app")
    monkeypatch.setattr(server, "CASHFREE_SECRET_KEY", "cf_secret")
    monkeypatch.setattr(server, "_cashfree_checkout_issue", lambda: None)

    for higher_tier in ("student_pro", "cyber_cafe", "pro", "developer"):
        email = f"paid-{higher_tier}@example.com"
        client, user = _login_user_client(email, tier=higher_tier)
        resp = client.post(
            "/api/billing/checkout-session",
            json={"tier": "exam_pass"},
            headers={"Origin": "http://testserver"},
        )
        assert resp.status_code == 409, f"Expected 409 for {higher_tier}, got {resp.status_code}: {resp.text}"
        detail_msg = resp.json().get("detail", "").lower()
        assert "already" in detail_msg or "exam pass" in detail_msg

        persistence.record_billing_event(
            f"order_blocked_{higher_tier}",
            "cashfree.order_created",
            user["id"],
            {"tier": "exam_pass"},
        )
        settled = persistence.settle_billing_order(user["id"], f"order_blocked_{higher_tier}", "exam_pass", "upi", {})
        assert settled is False
        assert persistence.get_user(user["id"])["tier"] == higher_tier


def test_v37_id550_refund_and_chargeback_webhook_revokes_paid_entitlement(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "CASHFREE_SECRET_KEY", "cf_webhook_secret_key")

    client, user = _login_user_client("refund-target@example.com", tier="student_pro")
    order_id = "PP_STUDENT_V37_REFUND1"
    persistence.record_billing_event(
        order_id,
        "cashfree.order_created",
        user["id"],
        {"user_id": user["id"], "tier": "student_pro", "currency": "INR", "amount": 99.0, "gateway_environment": "PRODUCTION"},
    )
    persistence.settle_billing_order(
        user["id"],
        order_id,
        "student_pro",
        "upi",
        {"order_amount": 99.0, "order_currency": "INR", "gateway_environment": "PRODUCTION"},
    )
    assert persistence.get_user(user["id"])["tier"] == "student_pro"

    payload_obj = {
        "type": "REFUND_STATUS_WEBHOOK",
        "data": {
            "refund": {"order_id": order_id, "refund_status": "SUCCESS"},
            "order": {"order_id": order_id},
        },
    }
    raw_body = json.dumps(payload_obj).encode("utf-8")
    ts = str(int(time.time()))
    sig = base64.b64encode(
        hmac.new(b"cf_webhook_secret_key", ts.encode("utf-8") + raw_body, hashlib.sha256).digest()
    ).decode("ascii")

    wh_resp = client.post(
        "/api/billing/cashfree-webhook",
        content=raw_body,
        headers={"x-webhook-timestamp": ts, "x-webhook-signature": sig, "Content-Type": "application/json"},
    )
    assert wh_resp.status_code == 200
    assert persistence.get_user(user["id"])["tier"] == "free"
    orders = persistence.get_user_billing_history(user["id"])
    assert any(o["order_id"] == order_id and str(o["status"]).upper() == "REFUNDED" for o in orders)


def test_v37_id557_id559_cashfree_customer_details_and_sqlite_single_use_nonces(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "CASHFREE_APP_ID", "cf_app")
    monkeypatch.setattr(server, "CASHFREE_SECRET_KEY", "cf_secret")
    monkeypatch.setattr(server, "CASHFREE_DEFAULT_CUSTOMER_PHONE", "")
    monkeypatch.setattr(server, "_cashfree_checkout_issue", lambda: None)

    captured_payloads: list[dict] = []

    def fake_cf_request(method, path, body=None):
        if method == "POST" and path == "/orders":
            captured_payloads.append(body)
            return {"payment_session_id": "sess_v37_1", "order_id": body["order_id"]}
        return {}

    monkeypatch.setattr(server, "_cashfree_request", fake_cf_request)
    client, user = _login_user_client("alice.smith@example.com")
    r1 = client.post(
        "/api/billing/checkout-session",
        json={"tier": "exam_pass"},
        headers={"Origin": "http://testserver"},
    )
    assert r1.status_code == 200
    cust1 = captured_payloads[-1]["customer_details"]
    assert cust1["customer_id"] == user["id"]
    assert cust1["customer_email"] == "alice.smith@example.com"
    assert cust1["customer_name"]
    assert "customer_phone" not in cust1

    r2 = client.post(
        "/api/billing/checkout-session",
        json={"tier": "exam_pass", "customer_phone": "+91 9876543210", "customer_name": "Alice Smith"},
        headers={"Origin": "http://testserver"},
    )
    assert r2.status_code == 200
    cust2 = captured_payloads[-1]["customer_details"]
    assert cust2["customer_name"] == "Alice Smith"
    assert cust2["customer_phone"] == "919876543210"
    assert cust2["customer_phone"] != "9999999999"

    token = server._sign_checkout_return_cookie("user-123", "PP_ORDER_99")
    assert server._verify_checkout_return_cookie(token, "PP_ORDER_99") == "user-123"
    assert server._verify_checkout_return_cookie(token, "PP_ORDER_99") is None


def test_v37_id554_id556_id560_cleanup_authz_env_contacts_and_production_sender(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    pro_client, _ = _login_user_client("pro-user@example.com", tier="pro")
    assert pro_client.post("/api/system/cleanup").status_code == 403

    admin_client = _admin_session_client(monkeypatch)
    assert admin_client.post("/api/system/cleanup").status_code == 200

    assert "@paperplane.qd.je" not in config.SUPPORT_EMAIL
    assert "@gmail.com" not in (config.SUPPORT_EMAIL or "")
    for rel in ("server.py", "config.py", "email_service.py", "web/index.html", "web/assets/app.js"):
        text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
        assert "@paperplane.qd.je" not in text, f"Found forbidden @paperplane.qd.je in {rel}"

    monkeypatch.setattr(server, "SUPPORT_EMAIL", "")
    monkeypatch.setattr(server, "GRIEVANCE_OFFICER_EMAIL", "")
    monkeypatch.setattr(server, "GRIEVANCE_OFFICER_NAME", "")
    client = TestClient(server.app)
    grievance_html = client.get("/grievance").text
    assert "mailto:" not in grievance_html
    assert "Support Tickets" in grievance_html

    sender_probe = subprocess.run(
        [sys.executable, "-c", "import email_service; email_service.validate_production_sender()"],
        cwd=str(ROOT),
        env={
            **os.environ,
            "PAPERPLANE_SKIP_DOTENV": "1",
            "PAPERPLANE_ENV": "production",
            "RESEND_API_KEY": "re_live_123456",
            "SMTP_ENABLED": "false",
            "SMTP_FROM_EMAIL": "",
            "TESTING": "",
        },
        capture_output=True,
        text=True,
    )
    assert sender_probe.returncode != 0
    assert "SMTP_FROM_EMAIL" in (sender_probe.stderr + sender_probe.stdout)


def test_v37_id558_id563_id566_ai_retry_fallback_busy_message_and_latex_masking(monkeypatch):
    sleep_calls: list[float] = []
    monkeypatch.setattr(ai_engine.time, "sleep", lambda s: sleep_calls.append(float(s)))

    monkeypatch.setattr(
        ai_engine,
        "_runtime_ai_config",
        lambda: {
            "provider": "bluesminds",
            "model": "openai/gpt-oss-20b",
            "base_url": "https://api.bluesminds.com/v1",
            "api_key": "bm_test_key",
            "fallback": {"provider": "openai", "model": "gpt-4o-mini", "base_url": "https://api.openai.com/v1", "api_key": "oai_key"},
        },
    )

    attempts = {"count": 0}

    def fake_open_ai_request(req, timeout=None):
        attempts["count"] += 1
        if attempts["count"] <= 2:
            import urllib.error

            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                hdrs={},
                fp=io.BytesIO(b'{"error":"rate_limited"}'),
            )

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n'
                yield b"data: [DONE]\n"

        return _Resp()

    with patch("ai_engine._open_ai_request", fake_open_ai_request):
        chunks = list(ai_engine.stream_bluesminds("sys", "user"))
    assert "".join(chunks) == "Hello"
    assert sleep_calls[:2] == [2.0, 6.0]

    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_record_ai_provider_status", lambda *_a, **_kw: None)

    def always_429(*_a, **_kw):
        raise RuntimeError("HTTP 429 rate limit exceeded")

    monkeypatch.setattr(ai_engine, "_provider_request", always_429)
    with pytest.raises(RuntimeError) as fallback_exc:
        ai_engine.complete_with_configured_fallback("sys", "hi", RuntimeError("HTTP 429"))
    assert str(fallback_exc.value) == ai_engine.AI_BUSY_MESSAGE
    assert "429" not in str(fallback_exc.value)

    with pytest.raises(RuntimeError) as call_exc:
        ai_engine.call_llm("sys", "hi")
    assert ai_engine.is_ai_busy_error(call_exc.value)

    sample = "Solve $5x + 3 = 13$ and total fee is $250.00 today."
    masked, stored = ai_engine._mask_math_spans(sample)
    assert "$5x + 3 = 13$" not in masked
    assert "$250.00" in masked
    assert ai_engine._unmask_math_spans(masked, stored) == sample


def test_v37_id551_rtl_arabic_and_cjk_translation_layout(tmp_path, monkeypatch):
    pdf_in = _make_sample_pdf(tmp_path / "en_sample.pdf", [["Quarterly Financial Summary"]])
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_has_configured_ai_key", lambda: True)
    monkeypatch.setattr(
        ai_engine,
        "_translate_text_batch",
        lambda blocks, target_language, deadline=None: {
            bid: (f"التقرير المالي {bid}" if "arab" in target_language.lower() or target_language == "ar" else f"財務概要 {bid}")
            for bid, _ in blocks
        },
    )

    out_ar = tmp_path / "out_ar.pdf"
    ai_engine.translate_pdf_layout(pdf_in, out_ar, target_language="ar")
    assert out_ar.exists()
    with fitz.open(str(out_ar)) as doc:
        assert len(doc[0].get_text().strip()) > 0

    out_ja = tmp_path / "out_ja.pdf"
    ai_engine.translate_pdf_layout(pdf_in, out_ja, target_language="ja")
    assert out_ja.exists()
    with fitz.open(str(out_ja)) as doc:
        assert "財務" in doc[0].get_text()

    css_rules = ai_engine._translation_font_face_css()
    if css_rules:
        assert "file://" not in css_rules


def test_v37_id562_html_to_pdf_ssrf_redirects_and_chrome_isolation(tmp_path, monkeypatch):
    def fake_resolve_public(host: str, port: int = 80):
        if host in {"127.0.0.1", "localhost", "evil-private.example"}:
            raise ValueError("Host resolved to non-public/private IP")
        return ["93.184.216.34"]

    monkeypatch.setattr(converters, "_resolve_public_host_ips", fake_resolve_public)
    out_pdf = tmp_path / "blocked.pdf"
    with pytest.raises(ValueError, match=r"(?i)private|security guard|not allowed"):
        converters.html_to_pdf("http://evil-private.example/", out_pdf, is_url=True)

    seen_commands: list[list[str]] = []
    captured_html: list[str] = []

    def fake_safe_fetch(url, max_size=0, timeout=0, response_metadata=None):
        if response_metadata is not None:
            response_metadata["final_url"] = "https://example.com/article"
        return (
            b'<html><head><meta http-equiv="refresh" content="0;url=http://169.254.169.254/">'
            b'<script>fetch("http://127.0.0.1")</script></head>'
            b'<body onload="evil()"><h1>Hello World</h1><img src="/logo.png"></body></html>',
            "text/html; charset=utf-8",
        )

    def fake_subprocess_run(command, **_kwargs):
        seen_commands.append(list(command))
        html_arg = [arg for arg in command if arg.startswith("file://")][0]
        local_html_path = Path(urllib.parse.unquote(html_arg.replace("file://", "", 1)))
        captured_html.append(local_html_path.read_text(encoding="utf-8"))
        out_arg = [arg for arg in command if arg.startswith("--print-to-pdf=")][0].split("=", 1)[1]
        with fitz.open() as doc:
            doc.new_page().insert_text((72, 72), "Safe Rendered PDF")
            doc.save(out_arg)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(converters, "find_chrome_executable", lambda: "/usr/bin/google-chrome")
    monkeypatch.setattr(converters, "safe_fetch_url", fake_safe_fetch)
    with patch("subprocess.run", fake_subprocess_run):
        res = converters.html_to_pdf("https://example.com/article", tmp_path / "safe.pdf", is_url=True)

    assert res.exists()
    cmd = seen_commands[0]
    assert "--disable-javascript" in cmd
    assert any(a.startswith("--host-resolver-rules=MAP example.com 93.184.216.34, MAP * ~NOTFOUND") for a in cmd)
    assert cmd[-2].startswith("--print-to-pdf=")
    assert "<script" not in captured_html[0].lower()
    assert "onload=" not in captured_html[0].lower()
    assert "http-equiv" not in captured_html[0].lower()


def test_v37_id552_cloud_sync_streaming_cap_and_artifact_download(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "CLOUD_SYNC_MAX_BYTES", 1024)
    monkeypatch.setattr(config, "CLOUD_SYNC_INLINE_DATA_URL_MAX_BYTES", 256)

    pdf_bytes_big = b"%PDF-1.4\n" + (b"A" * 2048)

    def mock_stream_too_big(_url, write_chunk, max_size=0, timeout=0, response_metadata=None):
        write_chunk(pdf_bytes_big[:600])
        if 1200 > max_size:
            raise ValueError(f"Remote file exceeds maximum allowed size ({max_size // (1024 * 1024) or 1} MB).")
        return "application/pdf", 1200

    monkeypatch.setattr(converters, "_stream_safe_url", mock_stream_too_big)
    user_a, _ = _login_user_client("cloud-a@example.com")
    resp_big = user_a.post("/api/cloud/sync", data={"file_url": "https://example.com/huge.pdf"})
    assert resp_big.status_code == 413

    small_pdf_path = _make_sample_pdf(tmp_path / "small_sync.pdf", [["Cloud sync doc"]])
    small_pdf_bytes = small_pdf_path.read_bytes()
    monkeypatch.setattr(config, "CLOUD_SYNC_MAX_BYTES", len(small_pdf_bytes) + 4096)
    monkeypatch.setattr(config, "CLOUD_SYNC_INLINE_DATA_URL_MAX_BYTES", 128)

    def mock_stream_ok(_url, write_chunk, max_size=0, timeout=0, response_metadata=None):
        if response_metadata is not None:
            response_metadata["final_url"] = "https://example.com/report.pdf"
        write_chunk(small_pdf_bytes)
        return "application/pdf", len(small_pdf_bytes)

    monkeypatch.setattr(converters, "_stream_safe_url", mock_stream_ok)
    resp_ok = user_a.post("/api/cloud/sync", data={"file_url": "https://example.com/report.pdf"})
    assert resp_ok.status_code == 200
    body = resp_ok.json()
    dl_url = body["download_url"]
    assert dl_url.startswith("/api/cloud/sync/artifact/")

    user_b, _ = _login_user_client("cloud-b@example.com")
    assert user_b.get(dl_url).status_code == 404
    assert user_a.get(dl_url).status_code == 200
    assert user_a.get(dl_url).status_code == 404


def test_v37_id555_backup_verify_restore_and_offsite(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(tmp_path, monkeypatch, "source.db")
    persistence.create_user("backup@example.com", "BackupPass!123")
    backup_dir = tmp_path / "backups"
    offsite_dir = tmp_path / "offsite"

    monkeypatch.setattr(persistence, "DATABASE", db_file)
    monkeypatch.setattr(backup_db, "BACKUP_DIR", backup_dir)
    monkeypatch.setenv("PAPERPLANE_DB_PATH", str(db_file))
    monkeypatch.setenv("PAPERPLANE_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("PAPERPLANE_BACKUP_OFFSITE_DIR", str(offsite_dir))
    monkeypatch.setenv("PAPERPLANE_BACKUP_S3_BUCKET", "pp-offsite-bucket")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-ak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-sk")
    monkeypatch.setenv("AWS_REGION", "ap-south-1")

    uploaded_objects: dict[str, bytes] = {}

    def fake_s3_signed_request(method, bucket, key, payload=b"", **_kw):
        if method == "PUT":
            uploaded_objects[key] = payload
            return b""
        if method == "GET":
            return uploaded_objects.get(key, b"")
        return b""

    monkeypatch.setattr(backup_db, "_s3_signed_request", fake_s3_signed_request)
    created_backup = backup_db.run_once(retention_days=7, verify_restore=True)
    assert isinstance(created_backup, Path) and created_backup.exists()

    local_backups = sorted(backup_dir.glob("paperplane_backup_*.sqlite3"))
    offsite_backups = sorted(offsite_dir.glob("paperplane_backup_*.sqlite3"))
    assert len(local_backups) == 1
    assert len(offsite_backups) == 1
    sha = backup_db.sha256_file(local_backups[0])
    assert backup_db.sha256_file(offsite_backups[0]) == sha
    assert Path(f"{local_backups[0]}.sha256").exists()
    info = backup_db.verify_sqlite_backup(local_backups[0], expected_sha256=sha)
    assert info["status"] == "ok" and info["users"] == 1
    assert any(k.endswith(".sqlite3") and hashlib.sha256(v).hexdigest() == sha for k, v in uploaded_objects.items())


def test_v37_id553_id564_id565_admin_support_reply_launch_reset_reconcile_and_step2(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("TESTING", "True")
    monkeypatch.setattr(server, "ENVIRONMENT", "development")

    user_client, user = _login_user_client("ticket-user@example.com")
    ticket_res = user_client.post(
        "/api/support",
        json={"email": "ticket-user@example.com", "category": "billing_payment", "subject": "Need invoice", "message": "Please share my payment receipt for order."},
    )
    assert ticket_res.status_code in (200, 201)
    tickets = persistence.admin_get_support_tickets()
    assert len(tickets) == 1
    ticket_id = tickets[0]["id"]

    monkeypatch.setattr(server, "send_support_reply_email", lambda *_a, **_kw: True)
    admin_client = _admin_session_client(monkeypatch)
    reply_resp = admin_client.post(
        f"/api/admin/support/{ticket_id}/reply",
        json={"reply_message": "Your receipt is attached in billing history.", "mark_resolved": True},
    )
    assert reply_resp.status_code == 200
    assert reply_resp.json()["email_sent"] is True
    updated_ticket = persistence.admin_get_support_ticket(ticket_id)
    assert updated_ticket["status"] == "resolved"
    assert "billing history" in updated_ticket["last_reply"]

    test_uid = persistence.create_user("qa-throwaway@example.com", "TestPass!123")
    persistence.record_billing_event("order_test_1", "cashfree.order_created", test_uid, {"order_id": "order_test_1", "user_id": test_uid, "tier": "exam_pass", "gateway_environment": "TEST", "amount": 19})
    persistence.record_billing_event("order_unknown_1", "cashfree.order_created", user["id"], {"order_id": "order_unknown_1", "user_id": user["id"], "tier": "student_pro", "gateway_environment": "PROD", "amount": 99})
    persistence.record_billing_event("order_prod_live_1", "cashfree.order_created", user["id"], {"order_id": "order_prod_live_1", "user_id": user["id"], "tier": "student_pro", "gateway_environment": "PRODUCTION", "amount": 99})
    persistence.settle_billing_order(user["id"], "order_prod_live_1", "student_pro", "upi", {"order_id": "order_prod_live_1", "order_amount": 99, "gateway_environment": "PRODUCTION"})

    monkeypatch.setattr(server, "_cashfree_request", lambda _m, _p: {"order_status": "EXPIRED"})
    rec_resp = admin_client.post("/api/admin/billing/reconcile-unknown", json={"confirm": True})
    assert rec_resp.status_code == 200
    assert any(r["order_id"] == "order_unknown_1" and r["resolved_status"] == "EXPIRED" for r in rec_resp.json()["reconciled"])

    preview_resp = admin_client.get("/api/admin/launch-reset/preview")
    assert preview_resp.status_code == 200
    preview_data = preview_resp.json()
    assert not any(o.get("order_id") == "order_prod_live_1" for o in preview_data.get("test_orders", []))

    challenge = admin_client.post("/api/admin/launch-reset/challenge").json()
    bad_reset = admin_client.post(
        "/api/admin/launch-reset",
        json={"confirm_text": "WRONG", "challenge": challenge["challenge"], "otp": challenge["dev_otp"]},
    )
    assert bad_reset.status_code == 400

    good_reset = admin_client.post(
        "/api/admin/launch-reset",
        json={"confirm_text": "LAUNCH", "challenge": challenge["challenge"], "otp": challenge["dev_otp"]},
    )
    assert good_reset.status_code == 200
    assert any(o["order_id"] == "order_prod_live_1" for o in persistence.get_user_billing_history(user["id"]))

    admin_js = (ROOT / "web" / "assets" / "admin.js").read_text(encoding="utf-8")
    assert "Verifying, up to 30 s" in admin_js
    assert "step2Submitting" in admin_js
    assert "20000" in admin_js


def test_v37_id568_to_id572_photo_stems_hyphen_search_grace_delete_and_register(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("TESTING", "True")

    photo_in = tmp_path / "portrait.jpeg"
    Image.new("RGB", (600, 400), color=(25, 110, 200)).save(photo_in, format="JPEG", quality=92)
    comp_out = converters.compress_photo(photo_in, tmp_path / "portrait_compress.jpeg", quality=70)
    res_out = converters.resize_photo(photo_in, tmp_path / "portrait_resize.jpeg", width=300, height=200)
    assert comp_out.suffix == ".jpeg" and "_compress" in comp_out.stem
    assert res_out.suffix == ".jpeg" and "_resize" in res_out.stem

    hyphen_pdf = _make_sample_pdf(tmp_path / "hyphen.pdf", [["This is an extra-", "ordinary test case."]])
    with fitz.open(str(hyphen_pdf)) as doc:
        rects = converters.search_page_rects(doc[0], "extraordinary")
        assert len(rects) >= 1

    job_id, guest_token = persistence.create_job("compress", None, ttl=3600)
    persistence.update_job(job_id, status="done", progress=100, output_name="out.pdf")
    assert persistence.consume_guest_job_token(job_id, guest_token, grace_seconds=600) is True
    assert persistence.consume_guest_job_token(job_id, guest_token, grace_seconds=600) is True
    with sqlite3.connect(str(persistence.DATABASE)) as conn:
        conn.execute("UPDATE jobs SET first_downloaded_at = ? WHERE id = ?", (time.time() - 700, job_id))
        conn.commit()
    assert persistence.consume_guest_job_token(job_id, guest_token, grace_seconds=600) is False

    client = TestClient(server.app)
    reg_res = client.post("/api/auth/register", json={"email": "del-me@example.com", "password": "MySecretPassword!123"})
    assert reg_res.status_code == 200
    dup_res = client.post("/api/auth/register", json={"email": "del-me@example.com", "password": "MySecretPassword!123"})
    assert dup_res.status_code == 200
    assert dup_res.json().get("message") == reg_res.json().get("message")

    del_client, _ = _login_user_client("del-me@example.com", password="MySecretPassword!123")
    no_proof = del_client.delete("/api/auth/account")
    assert no_proof.status_code in (400, 403)
    wrong_pw = del_client.request("DELETE", "/api/auth/account", json={"password": "WrongPassword!999"})
    assert wrong_pw.status_code in (400, 403)

    otp_req = del_client.post("/api/auth/request-delete-otp")
    assert otp_req.status_code == 200
    del_ok = del_client.request("DELETE", "/api/auth/account", json={"otp": otp_req.json()["dev_otp"]})
    assert del_ok.status_code == 200
    assert persistence.get_user_by_email("del-me@example.com") is None


def test_global_ui_readiness_seo_dark_light_contrast_and_admin_select():
    client = TestClient(server.app)
    res = client.get("/pricing")
    assert res.status_code == 200
    html = res.text
    assert 'rel="apple-touch-icon" href="/assets/app-192.png"' in html
    assert 'property="og:image"' in html and "/assets/app-512.png" in html
    assert 'name="twitter:image"' in html and "/assets/app-512.png" in html
    assert "One-time UPI payment" not in html
    assert "international Visa &amp; Mastercard accepted" in html
    assert 'href="/assets/styles.css?v=113"' in html

    styles = (ROOT / "web" / "assets" / "styles.css").read_text(encoding="utf-8")
    assert "body.light-mode .payment-method-badge {" in styles
    assert "body.dark-mode :is(.workspace-page, .seo-content, .legal-article" in styles
    assert "body.light-mode #compress-stat-opp," in styles
    assert "body.light-mode .convert-dir-btn:not(.active) {" in styles
    assert "body.light-mode #settings-user-badge," in styles

    admin_html = client.get("/admin").text
    assert ".table-container select {" in admin_html
    sw_js = (ROOT / "web" / "assets" / "service-worker.js").read_text(encoding="utf-8")
    assert "paperplane-shell-v271" in sw_js
    assert "'/assets/styles.css?v=113'" in sw_js


def test_v37_post_audit_fixes_cloud_multiworker_cashfree_phone_and_ai_429_chain(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_CLOUD_ARTIFACTS_DIR", tmp_path / "cloud_artifacts")
    monkeypatch.setattr(config, "CLOUD_SYNC_INLINE_DATA_URL_MAX_BYTES", 64)

    small_pdf_path = _make_sample_pdf(tmp_path / "worker_sync.pdf", [["Multiworker Cloud PDF"]])
    small_pdf_bytes = small_pdf_path.read_bytes()

    def mock_stream(_url, write_chunk, max_size=0, timeout=0, response_metadata=None):
        if response_metadata is not None:
            response_metadata["final_url"] = "https://example.com/multi.pdf"
        write_chunk(small_pdf_bytes)
        return "application/pdf", len(small_pdf_bytes)

    monkeypatch.setattr(converters, "_stream_safe_url", mock_stream)
    user_a, _ = _login_user_client("worker-a@example.com")
    user_b, _ = _login_user_client("worker-b@example.com")

    sync_res = user_a.post("/api/cloud/sync", data={"file_url": "https://example.com/multi.pdf"})
    assert sync_res.status_code == 200
    dl_url = sync_res.json()["download_url"]

    # Simulate a second Uvicorn worker process with an empty in-memory dictionary.
    server._CLOUD_ARTIFACTS.clear()
    assert user_b.get(dl_url).status_code == 404
    assert user_a.get(dl_url).status_code == 200
    assert user_a.get(dl_url).status_code == 404

    # Cashfree 400 missing customer_phone becomes an actionable 422 message, while UI asks for phone.
    monkeypatch.setattr(server, "CASHFREE_APP_ID", "cf_app")
    monkeypatch.setattr(server, "CASHFREE_SECRET_KEY", "cf_secret")
    monkeypatch.setattr(server, "CASHFREE_DEFAULT_CUSTOMER_PHONE", "")
    monkeypatch.setattr(server, "_cashfree_checkout_issue", lambda: None)

    def missing_phone_400(method, path, body=None):
        import urllib.error

        raise urllib.error.HTTPError(
            "https://sandbox.cashfree.com/pg/orders",
            400,
            "Bad Request",
            hdrs={},
            fp=io.BytesIO(b'{"message":"customer_details.customer_phone is required"}'),
        )

    with patch("urllib.request.urlopen", side_effect=lambda req, timeout=15: missing_phone_400(req.get_method(), req.full_url)):
        cf_missing = user_a.post(
            "/api/billing/checkout-session",
            json={"tier": "exam_pass"},
            headers={"Origin": "http://testserver"},
        )
    assert cf_missing.status_code == 422
    assert "mobile number" in cf_missing.json()["detail"].lower()

    index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    assert 'id="checkout-customer-phone"' in index_html
    assert "customer_phone: phoneDigits" in app_js

    # Cause chain under AI_BUSY_MESSAGE preserves 429 rate-limit awareness for translation and brief recovery.
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_has_configured_ai_key", lambda: True)
    monkeypatch.setattr(ai_engine, "TRANSLATION_CALL_TIMEOUT_SECONDS", 25.0)
    monkeypatch.setattr(ai_engine, "_TRANSLATION_SINGLE_ATTEMPT", SimpleNamespace(active=True))

    def busy_from_429(*_a, **_kw):
        try:
            raise RuntimeError("AI service returned HTTP 429. Please try again.")
        except RuntimeError as inner:
            raise RuntimeError(ai_engine.AI_BUSY_MESSAGE) from inner

    monkeypatch.setattr(ai_engine, "call_llm", busy_from_429)
    with pytest.raises(RuntimeError, match="upstream HTTP 429"):
        ai_engine._translate_text_batch([(1, "Hello world")], "Spanish")

    sleep_waits: list[float] = []
    monkeypatch.setattr(ai_engine.time, "sleep", lambda s: sleep_waits.append(float(s)))
    calls = {"n": 0}

    def busy_429_once_then_ok(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            busy_from_429()
        return "Recovered summary"

    monkeypatch.setattr(ai_engine, "call_llm", busy_429_once_then_ok)
    res_fast = ai_engine._call_llm_single_with_fast_retry("sys", "user", timeout_seconds=30.0, deadline=time.monotonic() + 60.0)
    assert res_fast == "Recovered summary"
    assert calls["n"] == 2
    assert sleep_waits and sleep_waits[0] >= 1.2
