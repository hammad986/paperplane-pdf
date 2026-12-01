import json
import re
import secrets
import time
from contextlib import closing
from pathlib import Path

import fitz
import pytest
from fastapi.testclient import TestClient

import ai_engine
import config
import persistence
import security_forms_engine
import server


ROOT = Path(__file__).resolve().parents[1]


def _isolate_temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    db_file = tmp_path / "qa_v34.db"
    monkeypatch.setattr(config, "DATABASE", db_file)
    monkeypatch.setattr(persistence, "DATABASE", db_file)
    persistence.init_db()
    return db_file


def _make_sample_pdf(path: Path, pages: int = 3, *, text_prefix: str = "Paperplane v34") -> Path:
    with fitz.open() as doc:
        for idx in range(1, pages + 1):
            page = doc.new_page()
            page.insert_text((72, 72), f"{text_prefix} Page {idx}", fontsize=12)
        doc.save(str(path), deflate=True)
    return path


def _make_form_pdf(path: Path) -> Path:
    with fitz.open() as doc:
        page = doc.new_page()
        widget = fitz.Widget()
        widget.field_name = "ApplicantName"
        widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        widget.rect = fitz.Rect(72, 72, 260, 98)
        widget.field_value = "Hammad"
        page.add_widget(widget)
        doc.save(str(path), deflate=True)
    return path


def _register_and_verify_user(client: TestClient, monkeypatch: pytest.MonkeyPatch, email: str, password: str) -> str:
    monkeypatch.setenv("TESTING", "True")
    monkeypatch.setattr(server, "ENVIRONMENT", "development")
    reg = client.post(
        "/api/auth/register",
        data={"email": email, "password": password, "confirm_password": password, "require_otp": "1"},
    )
    assert reg.status_code == 200
    reg_body = reg.json()
    dev_otp = reg_body.get("dev_otp")
    if dev_otp:
        ver = client.post("/api/auth/verify-signup-otp", json={"email": email, "otp": dev_otp})
        assert ver.status_code == 200
        return ver.json()["user_id"]
    return reg_body["user_id"]


def test_id101_hammad_3factor_post_otp_recovery_and_session_revocation(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    admin_key = "K" * 64
    admin_code = "HammadCode#986"
    monkeypatch.setattr(server, "ADMIN_SECRET_KEY", admin_key)
    monkeypatch.setattr(server, "ADMIN_SECRET_CODE", admin_code)

    captured_otps: list[str] = []

    def fake_send_admin_otp(to_email: str, otp_code: str, client_ip: str = "") -> bool:
        captured_otps.append(otp_code)
        return True

    async def fake_dispatch_recovery(client_ip: str) -> str | None:
        otp = "654321"
        return persistence.set_admin_recovery_otp(otp, client_ip, expires_in=300)

    monkeypatch.setattr(server, "send_admin_login_otp", fake_send_admin_otp)
    monkeypatch.setattr(server, "_dispatch_recovery_otp_if_possible", fake_dispatch_recovery)

    client = TestClient(server.app)

    # 3 bad admin key attempts trigger superadmin recovery verification (no 24h lock)
    for idx in range(3):
        bad = client.post("/api/admin/auth/step1", json={"email": server.PRIMARY_ADMIN_EMAIL, "admin_key": f"wrong-{idx}"})
        if idx < 2:
            assert bad.status_code == 401
        else:
            assert bad.status_code == 403
            assert bad.json()["verification_required"] is True

    blocked = client.post("/api/admin/auth/step1", json={"email": server.PRIMARY_ADMIN_EMAIL, "admin_key": admin_key})
    assert blocked.status_code == 403
    assert blocked.json()["verification_required"] is True

    rec_send = client.post("/api/admin/auth/recovery/send")
    assert rec_send.status_code == 200
    challenge = rec_send.json()["challenge"]
    rec_verify = client.post("/api/admin/auth/recovery/verify", json={"otp": "654321", "challenge": challenge})
    assert rec_verify.status_code == 200
    assert rec_verify.json()["attempts_remaining"] == 3

    # Step 3 cannot bypass Step 2 OTP verification
    bypass = client.post("/api/admin/auth/step3", json={"code_challenge": "X" * 43, "admin_code": admin_code})
    assert bypass.status_code == 401

    # Valid Step 1 -> Step 2 (OTP) -> Step 3 (post-OTP Admin Secret Code)
    s1 = client.post("/api/admin/auth/step1", json={"email": server.PRIMARY_ADMIN_EMAIL, "admin_key": admin_key})
    assert s1.status_code == 200
    assert len(captured_otps) == 1
    s2 = client.post("/api/admin/auth/step2", json={"otp": captured_otps[0], "challenge": s1.json()["challenge"]})
    assert s2.status_code == 200
    code_challenge = s2.json()["code_challenge"]

    s3 = client.post("/api/admin/auth/step3", json={"code_challenge": code_challenge, "admin_code": admin_code})
    assert s3.status_code == 200
    super_token = s3.json()["session_token"]
    assert s3.json()["role"] == "superadmin"

    # Secondary owner session can be viewed and revoked by superadmin, not vice versa
    other_token = persistence.create_admin_session("mdhammad29006@gmail.com", "10.0.0.5", 3600, "OtherBrowser")
    sessions_res = client.get("/api/admin/sessions", headers={"X-Admin-Session": super_token})
    assert sessions_res.status_code == 200
    sessions = sessions_res.json()["sessions"]
    other_session = next(item for item in sessions if not item["current"])
    super_session = next(item for item in sessions if item["current"])

    forbidden = client.delete(f"/api/admin/sessions/{super_session['id']}", headers={"X-Admin-Session": other_token})
    assert forbidden.status_code == 403

    revoked = client.delete(f"/api/admin/sessions/{other_session['id']}", headers={"X-Admin-Session": super_token})
    assert revoked.status_code == 200
    assert persistence.get_admin_session(other_token) is None

    # Secret rotation invalidates existing superadmin sessions too (old key compromise mitigation)
    assert persistence.invalidate_admin_sessions_on_secret_change("new-rotated-fingerprint") is True
    assert persistence.get_admin_session(super_token) is None


def test_id453_four_consecutive_2fa_otp_logins(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "send_otp_email", lambda *_args, **_kwargs: True)
    client = TestClient(server.app)
    email = f"otp4_{secrets.token_hex(4)}@paperplane.test"
    password = f"Str0ng!{secrets.token_hex(6)}"
    _register_and_verify_user(client, monkeypatch, email, password)

    for attempt in range(4):
        client.post("/api/auth/logout")
        login_res = client.post(
            "/api/auth/login",
            data={"email": email, "password": password, "require_otp": "1"},
        )
        assert login_res.status_code == 200, f"Attempt {attempt + 1} login failed: {login_res.text}"
        otp = login_res.json()["dev_otp"]
        verify_res = client.post("/api/auth/verify-login-otp", json={"email": email, "otp": otp})
        assert verify_res.status_code == 200, f"Attempt {attempt + 1} OTP failed: {verify_res.text}"
        me_res = client.get("/api/auth/me")
        assert me_res.status_code == 200 and me_res.json()["authenticated"] is True


def test_id1_id2_id359_id493_ai_config_capabilities_classifier_and_translation(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-unit-test-secret-0001")
    monkeypatch.delenv("BLUESMINDS_API_KEY", raising=False)
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "")

    assert persistence.default_model_for_provider("nvidia")
    fallback = persistence.env_ai_fallback_config(primary_provider="bluesminds", primary_model="openai/gpt-oss-20b")
    assert fallback["provider"] == "nvidia"
    assert fallback["api_key"] == "nvapi-unit-test-secret-0001"

    assert ai_engine.is_safety_classifier_output('{"User Safety": "safe", "Response Safety": "safe"}') is True
    assert ai_engine.is_safety_classifier_output("The document summarizes quarterly earnings.") is False
    safe_label = ai_engine._safe_provider_failure_label(RuntimeError("upstream failure sk-secret-token-xyz"))
    assert "sk-secret-token-xyz" not in safe_label

    client = TestClient(server.app)
    caps = client.get("/api/ai/capabilities")
    assert caps.status_code == 200
    body = caps.json()
    assert body["executive_brief_available"] is True
    assert body["provider"]
    assert body["model"]
    assert "nvapi-unit-test-secret" not in caps.text

    monkeypatch.setattr(ai_engine, "test_bluesminds_connectivity", lambda: {"status": "inference_succeeded", "http_status": 200})
    probed = client.get("/api/ai/capabilities?probe=true")
    assert probed.status_code == 200
    assert probed.json()["executive_brief_available"] is True

    # AI progress milestones fire through completion/embedding steps
    pdf_in = _make_sample_pdf(tmp_path / "translate_v34.pdf", pages=1, text_prefix="Hello World")
    pdf_out = tmp_path / "translate_v34_es.pdf"
    progress_steps: list[int] = []
    monkeypatch.setattr(
        ai_engine,
        "_translate_text_batch",
        lambda batch, target_lang, deadline=None: {sid: f"ES:{txt}" for sid, txt in batch},
    )
    report: dict = {}
    ai_engine.translate_pdf_layout(
        pdf_in,
        pdf_out,
        target_lang="es",
        report=report,
        progress_callback=lambda pct, _msg: progress_steps.append(int(pct)),
    )
    assert pdf_out.is_file()
    assert report.get("translation_status") == "translated"
    assert any(pct >= 90 for pct in progress_steps)


def test_id428_security_inspect_69p_and_corrupt_returns_422(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    pdf_69 = _make_sample_pdf(tmp_path / "notes_69.pdf", pages=69)
    t0 = time.monotonic()
    report = security_forms_engine.inspect_pdf_security(pdf_69)
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0
    assert report["page_count"] == 69

    client = TestClient(server.app)
    with pdf_69.open("rb") as fh:
        res_ok = client.post("/api/studio/security/inspect", files={"file": ("notes_69.pdf", fh, "application/pdf")})
    assert res_ok.status_code == 200
    assert res_ok.json()["page_count"] == 69

    res_bad = client.post(
        "/api/studio/security/inspect",
        files={"file": ("corrupt.pdf", b"not a valid pdf payload", "application/pdf")},
    )
    assert res_bad.status_code == 422


def test_id433_forms_flatten_leaves_zero_widgets(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    form_pdf = _make_form_pdf(tmp_path / "form_v34.pdf")
    client = TestClient(server.app)
    with form_pdf.open("rb") as fh:
        res = client.post(
            "/api/studio/forms/flatten",
            files={"file": ("form_v34.pdf", fh, "application/pdf")},
            data={"values_json": json.dumps({"ApplicantName": "Hammad"})},
        )
    assert res.status_code == 200
    with fitz.open(stream=res.content, filetype="pdf") as out_doc:
        widget_count = sum(len(list(page.widgets() or [])) for page in out_doc)
    assert widget_count == 0


def test_id521_id466_id478_id498_routes_404_header_names_and_quota(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    client = TestClient(server.app)

    redir = client.get("/add-text-stamps", follow_redirects=False)
    assert redir.status_code == 301
    assert redir.headers["location"] == "/edit-pdf"

    guest_404 = client.get("/does-not-exist-v34", headers={"Accept": "text/html"})
    assert guest_404.status_code == 404
    assert 'href="/login"' in guest_404.text and "Sign In" in guest_404.text

    email = f"nav404_{secrets.token_hex(4)}@paperplane.test"
    _register_and_verify_user(client, monkeypatch, email, f"Str0ng!{secrets.token_hex(6)}")
    signed_404 = client.get("/does-not-exist-v34", headers={"Accept": "text/html"})
    assert signed_404.status_code == 404
    assert email in signed_404.text
    assert 'href="/settings"' in signed_404.text
    assert 'href="/login"' not in signed_404.text
    assert "no-store" in (signed_404.headers.get("cache-control") or "").lower()

    pdf_a = _make_sample_pdf(tmp_path / "report.pdf", pages=1, text_prefix="One")
    pdf_b = _make_sample_pdf(tmp_path / "two.pdf", pages=1, text_prefix="Two")
    with pdf_a.open("rb") as f1, pdf_b.open("rb") as f2:
        merged = client.post(
            "/api/studio/documents/merge",
            files=[("files", ("report.pdf", f1, "application/pdf")), ("files", ("two.pdf", f2, "application/pdf"))],
        )
    assert merged.status_code == 200
    disp = merged.headers.get("content-disposition") or ""
    assert "report_merged.pdf" in disp
    assert not re.search(r'filename="1[-_]', disp)

    assert server._clean_output_stem(Path("0001_0123456789abcdef0123456789abcdef_report.pdf"), {"_original_filename": "report.pdf"}) == "report"

    quota_res = client.get("/api/quota/check")
    assert quota_res.status_code == 200
    assert "no-store" in (quota_res.headers.get("cache-control") or "").lower()


def test_exam_pass_24h_validity_and_db_restart_persistence_id93(monkeypatch, tmp_path):
    db_path = _isolate_temp_db(monkeypatch, tmp_path)
    email = f"exam_{secrets.token_hex(4)}@paperplane.test"
    uid = persistence.create_user(email, f"Str0ng!{secrets.token_hex(6)}")
    before = time.time()
    assert persistence.settle_billing_order(uid, "order_exam_v34", "exam_pass", "upi", {"status": "PAID"}) is True
    after = time.time()

    user = persistence.get_user(uid)
    assert user["tier"] == "exam_pass"
    exp = float(user["subscription_expires_at"])
    assert before + 86390 <= exp <= after + 86410

    ticket = persistence.create_support_ticket(
        category="billing_payment",
        email=email,
        subject="Exam pass check",
        message="Testing restart persistence",
        user_id=uid,
    )

    # Simulate restart/re-init against same database file (ID 93)
    monkeypatch.setattr(config, "DATABASE", db_path)
    monkeypatch.setattr(persistence, "DATABASE", db_path)
    persistence.init_db()
    restored = persistence.get_user(uid)
    assert restored["tier"] == "exam_pass"
    assert abs(float(restored["subscription_expires_at"]) - exp) < 1.0
    tickets = persistence.list_support_tickets_for_user(uid)
    assert any(item["id"] == ticket["id"] for item in tickets)


def test_id522_id341_id340_id430_id467_v34_frontend_contracts():
    app_js = (ROOT / "web/assets/app.js").read_text(encoding="utf-8")
    editor_js = (ROOT / "web/assets/editor.js").read_text(encoding="utf-8")
    styles = (ROOT / "web/assets/styles.css").read_text(encoding="utf-8")
    index_html = (ROOT / "web/index.html").read_text(encoding="utf-8")
    sw_js = (ROOT / "web/assets/service-worker.js").read_text(encoding="utf-8")

    assert "willOperationRunLocally" in app_js
    assert "isKnownQuotaExhaustedForServerTool" in app_js
    assert "new BroadcastChannel(QUOTA_SYNC_STORAGE_KEY)" in app_js
    assert "studioEditsSessionKey" in app_js
    assert "mirrorStudioEditsRecordToSession" in app_js
    assert "state.studio.srcFile?.size !== file.size" not in app_js
    assert "window.persistPaperplaneStudioEdits?.({ immediate: true })" in editor_js

    assert ".topbar:has(#install-app-btn:not([hidden])) .topbar-right" in styles
    assert "display: contents !important;" in styles
    assert "scroll-margin-bottom: calc(122px + env(safe-area-inset-bottom, 0px)) !important;" in styles

    assert 'href="/assets/styles.css?v=109"' in index_html
    assert 'src="/assets/app.js?v=263"' in index_html
    assert 'src="/assets/editor.js?v=23"' in index_html
    assert 'src="/assets/page_organizer.js?v=31"' in index_html
    assert 'src="/assets/security_forms.js?v=6.3.0"' in index_html
    assert "const CACHE_NAME = 'paperplane-shell-v266';" in sw_js
