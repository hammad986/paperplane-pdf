import json
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from unittest import mock

import fitz
import pytest
from fastapi.testclient import TestClient

import ai_engine
import config
import converters
import email_service
import persistence
import security_forms_engine
import server


ROOT = Path(__file__).resolve().parents[1]


def _make_multipage_pdf(path: Path, pages: int = 20, *, with_annot: bool = False) -> Path:
    with fitz.open() as pdf:
        for idx in range(1, pages + 1):
            page = pdf.new_page()
            page.insert_text((72, 72), f"Page {idx} Paperplane QA Marker {idx}", fontsize=12)
            if idx == 1 and with_annot:
                page.add_highlight_annot(fitz.Rect(72, 60, 260, 82))
        pdf.set_metadata({"author": "Audit Author", "title": "Complex Academic PDF"})
        pdf.save(str(path), deflate=True)
    return path


def _isolate_temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    db_file = tmp_path / "qa_v32.db"
    monkeypatch.setattr(config, "DATABASE", db_file)
    monkeypatch.setattr(persistence, "DATABASE", db_file)
    persistence.init_db()
    return db_file


def test_id501_admin_otp_normalization_and_proxy_ip_resilience(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    long_admin_key = "unit-admin-key-v32-" + ("k" * 50)
    monkeypatch.setattr(server, "ADMIN_SECRET_KEY", long_admin_key)
    monkeypatch.setattr(server, "ADMIN_SECRET_CODE", "unit-admin-code-v32")
    monkeypatch.setattr(server, "PRIMARY_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setattr(server, "ADMIN_ALERT_EMAIL", "admin@example.com")
    monkeypatch.setattr(server, "ADMIN_OWNER_EMAILS", ["admin@example.com"])

    assert persistence._normalize_admin_otp("123 456") == "123456"
    assert persistence._normalize_admin_otp(" 98-76 54 ") == "987654"

    # Challenge created behind IPv4 NAT/proxy; verified from IPv6/secondary hop (ID 501)
    ch1 = persistence.create_admin_code_challenge("admin@example.com", "198.51.100.10", expires_in=300)
    assert persistence.get_admin_code_challenge(ch1, "2001:db8::99") == "admin@example.com"
    assert persistence.consume_admin_code_challenge(ch1, "2001:db8::99") == "admin@example.com"

    otp_ch = persistence.set_admin_pending_otp("654321", "admin@example.com", "198.51.100.10", expires_in=300)
    assert persistence.get_admin_challenge_ip(otp_ch) == "198.51.100.10"
    assert persistence.verify_admin_otp("000000", otp_ch, "2001:db8::99") is None
    assert persistence.verify_admin_otp("654-321", otp_ch, "2001:db8::99") == "admin@example.com"

    # Full 3-step FastAPI admin flow including spaced OTP & IP change
    sent_otps: list[str] = []

    def fake_send_admin_login_otp(to_email: str, otp_code: str, client_ip: str = "Unknown") -> bool:
        sent_otps.append(otp_code)
        return True

    monkeypatch.setattr(server, "send_admin_login_otp", fake_send_admin_login_otp)
    client = TestClient(server.app)

    r1 = client.post(
        "/api/admin/auth/step1",
        json={"admin_key": long_admin_key},
        headers={"X-Forwarded-For": "198.51.100.20"},
    )
    assert r1.status_code == 200
    step1_data = r1.json()
    challenge = step1_data["challenge"]
    otp_code = sent_otps[-1]

    # Wrong OTP decrements attempt count without invalidating valid challenge
    bad = client.post(
        "/api/admin/auth/step2",
        json={"otp": "000000", "challenge": challenge},
        headers={"X-Forwarded-For": "2001:db8::20"},
    )
    assert bad.status_code == 401
    assert "2 attempt" in bad.json()["detail"]

    spaced_otp = f"{otp_code[:3]} {otp_code[3:]}"
    good = client.post(
        "/api/admin/auth/step2",
        json={"otp": spaced_otp, "challenge": challenge},
        headers={"X-Forwarded-For": "2001:db8::20"},
    )
    assert good.status_code == 200
    code_challenge = good.json()["code_challenge"]

    r3 = client.post(
        "/api/admin/auth/step3",
        json={"admin_code": "unit-admin-code-v32", "code_challenge": code_challenge},
        headers={"X-Forwarded-For": "198.51.100.20"},
    )
    assert r3.status_code == 200
    r3_data = r3.json()
    assert r3_data["status"] == "authenticated"
    assert r3_data["session_token"]

    admin_js = (ROOT / "web" / "assets" / "admin.js").read_text(encoding="utf-8")
    assert "pp_admin_challenge" in admin_js
    assert "pp_admin_code_challenge" in admin_js


def test_id503_plus_subaddress_email_preserved_on_normalize_and_smtp(monkeypatch):
    raw = "Qa.User+v32tag@Example.COM "
    normalized = email_service._normalize_recipient_email(raw)
    assert normalized == "Qa.User+v32tag@Example.COM"
    assert "+v32tag" in normalized

    captured: list[tuple[str, list[str]]] = []

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, user, pw):
            pass

        def sendmail(self, sender, recipients, message):
            captured.append((sender, list(recipients)))
            return {}

        def quit(self):
            return (221, b"Bye")

    monkeypatch.setattr(email_service, "RESEND_API_KEY", "")
    monkeypatch.setattr(email_service, "SMTP_ENABLED", True)
    monkeypatch.setattr(email_service, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(email_service, "SMTP_PORT", 587)
    monkeypatch.setattr(email_service, "SMTP_USER", "mailer@example.test")
    monkeypatch.setattr(email_service, "SMTP_PASSWORD", "secret")
    monkeypatch.setattr(email_service, "SMTP_FROM_EMAIL", "mailer@example.test")
    monkeypatch.setattr(email_service.smtplib, "SMTP", FakeSMTP)

    ok = email_service._dispatch_email(
        "qa+tag123@example.com",
        "Paperplane OTP Test",
        "<p>123456</p>",
        "123456",
        allow_simulated=False,
    )
    assert ok is True
    assert captured and captured[0][1] == ["qa+tag123@example.com"]


def test_id502_id456_id497_billing_unlimited_and_exam_pass_expiry(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    uid_student = persistence.create_user("student_v32@example.com", "StrongPass!234")
    persistence.set_user_tier(uid_student, "student_pro", status="active", expires_at=time.time() + 86400 * 30)
    sess_student = persistence.create_session_for_user(uid_student)

    client = TestClient(server.app)
    client.cookies.set("paperplane_token", sess_student["token"])
    st = client.get("/api/billing/status")
    assert st.status_code == 200
    body = st.json()
    assert body["tier"] == "student_pro"
    assert body["daily_limit"] is None
    assert body["is_unlimited"] is True

    uid_exam = persistence.create_user("exam_v32@example.com", "StrongPass!234")
    before = time.time()
    assert persistence.settle_billing_order(
        uid_exam,
        "ord_exam_v32",
        "exam_pass",
        "upi",
        {"cf_payment_id": "pay_v32", "payment_status": "SUCCESS"},
    ) is True
    after = time.time()

    with sqlite3.connect(persistence.DATABASE) as conn:
        row = conn.execute(
            "SELECT tier, subscription_expires_at FROM users WHERE id = ?",
            (uid_exam,),
        ).fetchone()
    assert row is not None and row[0] == "exam_pass"
    # Exam pass expires ~24 hours later, not 30 days
    assert before + 86000 <= float(row[1]) <= after + 87000

    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    fmt_block = app_js.split("function formatPlanExpiryDate(epochSeconds)", 1)[1].split("}", 2)[0]
    assert "hour: '2-digit'" in fmt_block and "minute: '2-digit'" in fmt_block
    assert "state.billing?.is_unlimited" in app_js
    assert "isPaidTierData(state.billing)" in app_js.split("showDashboardRedirectNotice", 1)[1].split("if (settingsBtn)", 1)[0]


def test_id1_active_job_spared_during_expiry_sweep_and_404_retry_contract(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    uid = persistence.create_user("jobs_v32@example.com", "StrongPass!234")
    active_id, _ = persistence.create_job("compress", uid, ttl=60)
    done_id, _ = persistence.create_job("compress", uid, ttl=60)

    # Mark one processing (should extend & survive cutoff sweep) and one old completed
    persistence.update_job(active_id, status="processing", progress=40, progress_message="Compressing pages...")
    with sqlite3.connect(persistence.DATABASE) as conn:
        conn.execute("UPDATE jobs SET created_at = ?, expires_at = ? WHERE id = ?", (time.time() - 500, time.time() + 100, active_id))
        conn.execute("UPDATE jobs SET status = 'completed', created_at = ?, expires_at = ? WHERE id = ?", (time.time() - 500, time.time() - 10, done_id))
        conn.commit()

    removed = persistence.delete_expired_jobs(ttl_seconds=120)
    assert done_id in removed
    assert active_id not in removed
    active_job = persistence.get_job(active_id, user_id=uid)
    assert active_job is not None and active_job["status"] == "processing"

    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    assert "Number(error?.status) === 404" in app_js
    assert "id = 'result-retry-btn'" in app_js


def test_id495_id498_xhr_abort_rejection_and_cross_tab_quota_sync():
    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    xhr_block = app_js.split("async function safeFetch(", 1)[1].split("const contentType = response.headers", 1)[0]
    assert "if (requestOptions.signal?.aborted)" in xhr_block
    assert "onSignalAbort" in xhr_block
    assert "reject(new DOMException('The operation was aborted.', 'AbortError'))" in xhr_block
    assert "QUOTA_SYNC_STORAGE_KEY" in app_js
    assert "window.addEventListener('storage'" in app_js


def test_id359_id441_word_page_number_detection():
    assert ai_engine._requested_page_number("What word is written on page two?") == 2
    assert ai_engine._requested_page_number("Summarize the fourteenth page") == 14
    assert ai_engine._requested_page_number("Check page twenty carefully") == 20
    server_src = (ROOT / "server.py").read_text(encoding="utf-8")
    assert "ai_engine._requested_page_number(question)" in server_src


def test_id484_filename_preservation_in_local_worker_and_html_to_pdf():
    worker_js = (ROOT / "web" / "assets" / "local_pdf_worker.js").read_text(encoding="utf-8")
    for placeholder in ("pdf-pages-jpg.zip", "signed-document.pdf", "text-stamped.pdf", "filled-forms.pdf"):
        assert placeholder not in worker_js
    assert "outputFilenameFromSource(options" in worker_js
    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    assert "originalFilename: file.name" in app_js


def test_id491_id492_id428_large_doc_security_sanitize_sign_and_ui(tmp_path):
    src = _make_multipage_pdf(tmp_path / "bench24.pdf", pages=24, with_annot=True)
    cert_pem, key_pem = security_forms_engine.generate_test_certificate()

    audit = security_forms_engine.inspect_pdf_security(src)
    assert audit["has_metadata"] is True
    assert audit["page_count"] == 24

    # Sanitize with remove_annotations=False preserves annotations while removing metadata
    san_out = tmp_path / "bench24_san.pdf"
    srep = {}
    security_forms_engine.sanitize_pdf(
        src,
        san_out,
        {"remove_metadata": True, "remove_annotations": False},
        report=srep,
    )
    assert srep["annotations_removed"] == 0
    assert srep["metadata_keys_removed"]
    with fitz.open(str(san_out)) as san_doc:
        assert len(list(san_doc[0].annots())) == 1

    # Sign digitally keeps compressed streams instead of exploding size
    sig_out = tmp_path / "bench24_signed.pdf"
    security_forms_engine.sign_pdf_digitally(
        src,
        sig_out,
        cert_pem,
        key_pem,
        visual_appearance={"signer_name": "QA Signer", "page": 1, "x": 72, "y": 120, "width": 160, "height": 50},
    )
    sig_audit = security_forms_engine.inspect_pdf_security(sig_out)
    assert sig_audit["is_digitally_signed"] is True
    assert sig_audit["digital_signature_count"] == 1
    assert sig_out.stat().st_size < max(src.stat().st_size * 4, 200_000)

    sec_js = (ROOT / "web" / "assets" / "security_forms.js").read_text(encoding="utf-8")
    assert "reportBox.style.display = ''" in sec_js
    assert "btn-download-sanitized-pdf" in sec_js


def test_id374_id451_id499_id504_id496_studio_and_mobile_contracts():
    org_js = (ROOT / "web" / "assets" / "page_organizer.js").read_text(encoding="utf-8")
    assert "window.addEventListener('pointermove', onWindowPointerMove" in org_js
    assert "dragHandle.addEventListener('mousedown', e => {" in org_js
    assert "_computeDropIsAfter" in org_js
    assert "_prefetchPageDimensions" in org_js

    ed_js = (ROOT / "web" / "assets" / "editor.js").read_text(encoding="utf-8")
    assert "editCanvas.style.width = '100%';" in ed_js
    assert "ResizeObserver" in ed_js

    index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "<span>Sign Out</span> Sign Out of Paperplane" not in index_html
    assert "Sign Out of Paperplane" in index_html

    sw_js = (ROOT / "web" / "assets" / "service-worker.js").read_text(encoding="utf-8")
    assert "const CACHE_NAME = 'paperplane-shell-v271';" in sw_js
    assert "'/assets/app.js?v=267'" in sw_js
    assert "'/assets/styles.css?v=113'" in sw_js
    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    assert "function isStudioPdfDocAlive(doc)" in app_js


def test_id457_cashfree_return_runs_before_auth_check_and_recovers_session(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "CASHFREE_ENV", "SANDBOX")
    uid = persistence.create_user("cashfree_v32@example.com", "StrongPass!234")
    order_id = f"order_pp_{uid[:8]}_1234567890abcdef"
    persistence.attach_billing_order(uid, order_id)
    persistence.record_billing_event(
        order_id,
        "cashfree.order_created",
        uid,
        {"user_id": uid, "tier": "exam_pass", "currency": "INR", "amount": 19, "gateway_environment": "SANDBOX"},
    )
    monkeypatch.setattr(
        server,
        "_cashfree_request",
        lambda method, path: {
            "order_id": order_id,
            "order_status": "PAID",
            "order_amount": 19,
            "order_currency": "INR",
            "customer_details": {"customer_id": uid},
            "payment": {"upi": {"upi_id": "test@upi"}},
        },
    )

    client = TestClient(server.app)
    ticket = server._sign_checkout_return_cookie(uid, order_id)
    client.cookies.set("pp_checkout_return", ticket, path="/api/billing")
    resp = client.get(f"/api/billing/verify-order/{order_id}")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "paid"
    assert payload["tier"] == "exam_pass"
    assert payload["session_recovered"] is True
    assert client.cookies.get("paperplane_token")
    me = client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["authenticated"] is True and me.json()["tier"] == "exam_pass"

    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    init_tail = app_js.split("void checkExecutiveBriefAvailability();", 1)[1].split("const userNavigatedDuringStartup", 1)[0]
    assert "if (isVerifyingBillingReturn) {\n      await handleCashfreeReturn();" in init_tail


def test_id443_id435_id449_id450_auth_resilience_and_modal_feedback():
    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    assert "if (hadError && !explicitUnauthenticated) {" in app_js
    assert "if (!state.user?.authenticated && !hasInitializedTabAuth)" in app_js
    assert "return;\n    }" in app_js
    assert "function broadcastQuotaOperationsToday" in app_js
    bcast = app_js.split("function broadcastQuotaOperationsToday", 1)[1].split("window.dispatchEvent", 1)[0]
    assert "if (isPaidTierData(state.user) || isPaidTierData(state.billing)) return;" in bcast
    assert "showPromptBlockedFallback" in app_js
    assert "/\\b(?:wait|try again in)\\s+(\\d+)\\s+seconds?\\b/i" in app_js
    assert "$('#auth-form').noValidate = true;" in app_js
    assert "['login', 'signin', 'signup', 'register'].includes(pathSlug)" in app_js


def test_id394_offline_summary_preserves_inr_currency_forms():
    source_text = "Approved budget ceiling: (INR): 900,000. Alternate quotation: Rs.900000."
    assert ai_engine._source_amount_currency(source_text, "900,000") == "INR"
    summary_text = "- Approved budget ceiling: INR 900,000 [Page 1]"
    assert ai_engine._remove_unsupported_summary_currency(summary_text, source_text) == summary_text


def test_id150_id446_rotate_and_studio_delete_encrypted_pdfs(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    src = tmp_path / "encrypted_2p.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Protected Page 1", fontsize=12)
        pdf.new_page().insert_text((72, 72), "Protected Page 2", fontsize=12)
        pdf.save(
            str(src),
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw="open123",
            owner_pw="owner123",
            permissions=int(fitz.PDF_PERM_PRINT),
        )

    client = TestClient(server.app)
    with src.open("rb") as f:
        res = client.post(
            "/api/studio/page/delete",
            files={"file": ("encrypted_2p.pdf", f, "application/pdf")},
            data={"pages": "[1]", "password": "open123"},
        )
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    out_doc = fitz.open(stream=res.content, filetype="pdf")
    try:
        assert out_doc.needs_pass
        assert out_doc.authenticate("open123") != 0
        assert len(out_doc) == 1
        assert "Protected Page 2" in out_doc[0].get_text()
    finally:
        out_doc.close()

    # Non-password owner-restricted PDF rotates without failing encryption checks
    owner_src = tmp_path / "owner_only.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Owner Restricted Rotate", fontsize=12)
        pdf.save(
            str(owner_src),
            encryption=fitz.PDF_ENCRYPT_AES_256,
            owner_pw="owneronly",
            permissions=int(fitz.PDF_PERM_PRINT),
        )
    rot_out = tmp_path / "owner_only_rot.pdf"
    converters.rotate_pdf_pages(owner_src, rot_out, "all", 90)
    with fitz.open(str(rot_out)) as rotated:
        assert rotated[0].rotation == 90


def test_developer_keys_routes_single_registration_and_layout_contracts():
    get_routes = [
        r for r in server.app.routes
        if getattr(r, "path", None) == "/api/developer/keys" and "GET" in getattr(r, "methods", set())
    ]
    post_routes = [
        r for r in server.app.routes
        if getattr(r, "path", None) == "/api/developer/keys" and "POST" in getattr(r, "methods", set())
    ]
    del_routes = [
        r for r in server.app.routes
        if getattr(r, "path", None) == "/api/developer/keys/{key_id}" and "DELETE" in getattr(r, "methods", set())
    ]
    assert len(get_routes) == 1
    assert len(post_routes) == 1
    assert len(del_routes) == 1

    editor_js = (ROOT / "web" / "assets" / "editor.js").read_text(encoding="utf-8")
    assert "_applyToolStyles()" in editor_js
    assert "this._applyToolStyles();" in editor_js

    styles = (ROOT / "web" / "assets" / "styles.css").read_text(encoding="utf-8")
    assert "z-index: 4000 !important;" in styles
    assert "z-index: 400 !important;" in styles
    assert "scroll-margin-bottom: calc(104px + env(safe-area-inset-bottom, 0px));" in styles
