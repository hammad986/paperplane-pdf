from __future__ import annotations

import base64
from email.message import Message
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request

import fitz
import pytest
from fastapi.testclient import TestClient
from PIL import Image
import uvicorn

import ai_engine
import app as app_entry
import config
import converters
import persistence
import server


ROOT = Path(__file__).resolve().parents[1]


def _make_sample_pdf(path: Path, text_lines: list[str] | None = None, *, pages: int = 1) -> Path:
    with fitz.open() as doc:
        for page_no in range(1, pages + 1):
            page = doc.new_page(width=595, height=842)
            lines = text_lines or [f"Page {page_no} verification text line for Paperplane PDF testing."]
            for idx, line in enumerate(lines):
                page.insert_text((56, 72 + idx * 20), line, fontsize=11)
        doc.save(str(path))
    return path


def _make_form_pdf(path: Path) -> Path:
    with fitz.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 70), "Test Form", fontsize=14)

        txt = fitz.Widget()
        txt.field_name = "full_name"
        txt.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        txt.rect = fitz.Rect(60, 100, 260, 130)
        txt.field_value = "Alice"
        page.add_widget(txt)

        chk = fitz.Widget()
        chk.field_name = "agree_terms"
        chk.field_type = fitz.PDF_WIDGET_TYPE_CHECKBOX
        chk.rect = fitz.Rect(60, 150, 80, 170)
        chk.field_value = False
        page.add_widget(chk)

        doc.save(str(path))
    return path


def _signed_cashfree_webhook(client: TestClient, secret: str, payload: dict):
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time() * 1000))
    sig = base64.b64encode(hmac.new(secret.encode("utf-8"), ts.encode("utf-8") + raw, hashlib.sha256).digest()).decode("ascii")
    return client.post(
        "/api/billing/cashfree-webhook",
        content=raw,
        headers={"x-webhook-timestamp": ts, "x-webhook-signature": sig},
    )


def test_id514_retention_24h_consistency_across_docs_health_and_pages():
    assert config.JOB_TTL_SECONDS == 86400
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    deploy = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    env_ex = (ROOT / ".env.example").read_text(encoding="utf-8")
    index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")

    assert "24 hours" in readme
    assert "PAPERPLANE_JOB_TTL_SECONDS=86400" in deploy
    assert "PAPERPLANE_JOB_TTL_SECONDS=86400" in env_ex
    assert "PAPERPLANE_GRIEVANCE_OFFICER_PHONE=" in env_ex
    assert "2 hours by default" not in index_html
    assert "24 hours by default" in index_html

    client = TestClient(server.app)
    health = client.get("/api/health").json()
    assert health["job_ttl_hours"] == 24
    privacy = client.get("/privacy")
    assert privacy.status_code == 200
    assert "24 hours" in privacy.text
    assert "2 hours by default" not in privacy.text


@pytest.mark.parametrize(
    "html_snippet",
    [
        '<html><body><img src="http://169.254.169.254/latest/meta-data/"></body></html>',
        '<html><body><script src="http://127.0.0.1:8000/internal.js"></script></body></html>',
        '<html><head><meta http-equiv="refresh" content="0;url=http://10.0.0.1/"></head><body>hi</body></html>',
        '<html><head><style>body{background:url(http://localhost:8080/a.png)}</style></head><body>hi</body></html>',
        '<html><body><iframe src="file:///etc/passwd"></iframe></body></html>',
    ],
)
def test_id573_raw_html_ssrf_blocked_before_chrome(tmp_path, monkeypatch, html_snippet):
    monkeypatch.setattr(converters, "find_chrome_executable", lambda: "/usr/bin/chromium")
    out_pdf = tmp_path / "out.pdf"
    with pytest.raises(ValueError, match="blocked|unsafe|private|loopback|http://|https://"):
        converters.html_to_pdf(html_snippet, out_pdf, is_url=False)


def test_id573_html_to_pdf_pins_public_dns_and_disables_js(tmp_path, monkeypatch):
    raw_html = '<html><body><img src="https://example.com/logo.png"><p>Ok</p></body></html>'
    out_pdf = tmp_path / "out.pdf"
    captured: dict = {}

    monkeypatch.setattr(converters, "find_chrome_executable", lambda: "/usr/bin/chromium")
    monkeypatch.setattr(converters, "is_safe_url", lambda url: (True, ""))
    monkeypatch.setattr(converters, "_resolve_public_host_ips", lambda host, port=443: ["93.184.216.34"] if host == "example.com" else [])

    def fake_chrome(_chrome, source_uri, target_pdf, **kwargs):
        captured["source_uri"] = source_uri
        captured["kwargs"] = kwargs
        _make_sample_pdf(target_pdf, ["Rendered Safe HTML"])
        return target_pdf

    monkeypatch.setattr(converters, "_run_chrome_html_file_to_pdf", fake_chrome)
    converters.html_to_pdf(raw_html, out_pdf, is_url=False)
    assert out_pdf.exists()
    assert captured["kwargs"].get("disable_js") is True
    assert "MAP example.com 93.184.216.34" in str(captured["kwargs"].get("host_resolver_rules") or "")


def test_id576_app_reads_dotenv_and_validates_port_and_workers(tmp_path, monkeypatch):
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text("PAPERPLANE_PORT=9123\nPAPERPLANE_WORKERS=2\n", encoding="utf-8")
    monkeypatch.delenv("PAPERPLANE_SKIP_DOTENV", raising=False)
    monkeypatch.delenv("PAPERPLANE_PORT", raising=False)
    monkeypatch.delenv("PAPERPLANE_WORKERS", raising=False)

    app_entry._load_local_dotenv(dotenv_file)
    assert os.environ.get("PAPERPLANE_PORT") == "9123"
    assert app_entry.configured_port(os.environ) == 9123
    kwargs = app_entry.build_uvicorn_kwargs(os.environ)
    assert kwargs["port"] == 9123
    assert kwargs["workers"] == 2

    with pytest.raises(ValueError, match=r"\.env"):
        app_entry.configured_port({"PAPERPLANE_PORT": "not-a-port"})
    with pytest.raises(ValueError, match=r"\.env"):
        app_entry.build_uvicorn_kwargs({"PAPERPLANE_PORT": "8000", "PAPERPLANE_WORKERS": "0"})


def test_id577_all_tier_downgrade_blocked_including_student_over_cyber_cafe(monkeypatch):
    secret = secrets.token_hex(24)
    monkeypatch.setattr(server, "CASHFREE_APP_ID", secrets.token_hex(12))
    monkeypatch.setattr(server, "CASHFREE_SECRET_KEY", secret)
    monkeypatch.setattr(server, "CASHFREE_ENV", "TEST")

    email = f"tier_{secrets.token_hex(6)}@example.invalid"
    password = secrets.token_urlsafe(20)
    user_id = persistence.create_user(email, password)
    token = persistence.create_session(email, password)["token"]
    persistence.set_user_tier(user_id, "cyber_cafe", expires_at=time.time() + 30 * 86400)

    user_obj = persistence.get_user(user_id)
    assert persistence.has_active_higher_tier_for_plan(user_obj, "student_pro")[0] is True
    assert persistence.has_active_higher_tier_for_plan(user_obj, "exam_pass")[0] is True
    assert persistence.has_active_higher_tier_for_plan(user_obj, "cyber_cafe")[0] is False

    client = TestClient(server.app, headers={"Authorization": f"Bearer {token}"})
    checkout = client.post("/api/billing/checkout-session", json={"tier": "student_pro"})
    assert checkout.status_code == 409
    assert "higher" in checkout.text.lower() or "active" in checkout.text.lower()

    order_id = f"pp_down_{secrets.token_hex(6)}"
    persistence.record_billing_event(
        order_id,
        "cashfree.order_created",
        user_id,
        {"order_id": order_id, "user_id": user_id, "tier": "student_pro", "amount": 49, "amount_inr": 49},
    )
    resp = _signed_cashfree_webhook(
        client,
        secret,
        {
            "type": "PAYMENT_SUCCESS_WEBHOOK",
            "data": {
                "order": {"order_id": order_id, "order_amount": 49, "order_currency": "INR", "order_tags": {"user_id": user_id, "tier": "student_pro"}},
                "payment": {"payment_status": "SUCCESS", "cf_payment_id": "cf_pay_49"},
            },
        },
    )
    assert resp.status_code == 200
    assert persistence.get_user_tier(user_id) == "cyber_cafe"


def test_id578_open_dispute_preserves_entitlement_decided_loss_revokes(monkeypatch):
    secret = secrets.token_hex(24)
    monkeypatch.setattr(server, "CASHFREE_APP_ID", secrets.token_hex(12))
    monkeypatch.setattr(server, "CASHFREE_SECRET_KEY", secret)
    monkeypatch.setattr(server, "CASHFREE_ENV", "TEST")

    email = f"disp_{secrets.token_hex(6)}@example.invalid"
    password = secrets.token_urlsafe(20)
    user_id = persistence.create_user(email, password)
    order_id = f"pp_disp_{secrets.token_hex(6)}"
    persistence.record_billing_event(
        order_id,
        "cashfree.order_created",
        user_id,
        {"order_id": order_id, "user_id": user_id, "tier": "student_pro", "amount": 49, "amount_inr": 49},
    )
    assert persistence.settle_billing_order(user_id, order_id, "student_pro", "upi", {"payment_status": "SUCCESS", "cf_payment_id": "cf_p1"}) is True
    assert persistence.get_user_tier(user_id) == "student_pro"

    client = TestClient(server.app)
    open_resp = _signed_cashfree_webhook(
        client,
        secret,
        {
            "type": "DISPUTE_CREATED_WEBHOOK",
            "data": {
                "order": {"order_id": order_id},
                "dispute": {"dispute_id": "d_open", "dispute_status": "OPEN"},
            },
        },
    )
    assert open_resp.status_code == 200
    assert persistence.get_user_tier(user_id) == "student_pro"
    history = persistence.get_user_billing_history(user_id)
    assert history[0]["status"] == "paid"

    lost_resp = _signed_cashfree_webhook(
        client,
        secret,
        {
            "type": "DISPUTE_CLOSED_WEBHOOK",
            "data": {
                "order": {"order_id": order_id},
                "dispute": {"dispute_id": "d_lost", "dispute_status": "MERCHANT_LOST"},
            },
        },
    )
    assert lost_resp.status_code == 200
    assert persistence.get_user_tier(user_id) == "free"


def test_id456_set_user_tier_clears_stale_expiry_on_unbounded_plan():
    email = f"id456_{secrets.token_hex(6)}@example.invalid"
    user_id = persistence.create_user(email, secrets.token_urlsafe(20))
    persistence.set_user_tier(user_id, "exam_pass", expires_at=time.time() + 3600)
    assert persistence.get_user(user_id)["subscription_expires_at"] is not None

    persistence.set_user_tier(user_id, "pro", status="active", expires_at=None)
    updated = persistence.get_user(user_id)
    assert updated["tier"] == "pro"
    assert updated["subscription_expires_at"] is None


def test_id579_partial_translation_counts_only_translated_source_chars(tmp_path, monkeypatch):
    output = tmp_path / "out.pdf"
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_has_configured_ai_key", lambda: True)

    def partial_segment_translate(segments, *_a, **_kw):
        # Deterministically translate only the short first block and omit the longer second block even on repair.
        out = {}
        for sid, stext in segments:
            if "Short block" in stext:
                out[sid] = "Bloque corto."
        return out

    monkeypatch.setattr(ai_engine, "_translate_text_batch", partial_segment_translate)
    multi_source = tmp_path / "multi.pdf"
    with fitz.open() as d2:
        p = d2.new_page(width=595, height=842)
        p.insert_text((50, 70), "Short block alpha sentence.", fontsize=11)
        p.insert_text((50, 320), "Second separated block with a much longer English sentence requiring translation work.", fontsize=11)
        d2.save(str(multi_source))

    report: dict = {}
    with pytest.raises(RuntimeError, match="24% of source characters") as exc_info:
        ai_engine.translate_pdf_layout(multi_source, output, target_lang="es", report=report)
    assert "24% of source characters" in str(exc_info.value)
    assert report.get("blocks_translated") == 1


def test_id585_ocr_groups_words_into_single_visual_line(tmp_path, monkeypatch):
    source = _make_sample_pdf(tmp_path / "scan.pdf", ["placeholder"])
    output = tmp_path / "ocr.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=595, height=842)
        img = Image.new("RGB", (200, 100), color=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        page.insert_image(fitz.Rect(50, 50, 250, 150), stream=buf.getvalue())
        doc.save(str(source))

    class FakeTextPage:
        def extractWORDS(self):
            return [
                (60.0, 98.0, 95.0, 112.0, "Alpha", 0, 0, 0),
                (100.0, 99.0, 130.0, 113.0, "Beta", 0, 0, 1),
                (135.0, 97.5, 180.0, 111.5, "Gamma", 0, 0, 2),
                (60.0, 140.0, 105.0, 154.0, "Second", 0, 1, 0),
                (110.0, 140.0, 150.0, 154.0, "Line", 0, 1, 1),
            ]

    monkeypatch.setattr(fitz.Page, "get_textpage_ocr", lambda self, **_kw: FakeTextPage())

    fake_tess = tmp_path / "tessdata"
    fake_tess.mkdir()
    (fake_tess / "eng.traineddata").write_bytes(b"fake")
    monkeypatch.setattr(converters, "TESSDATA_DIR", fake_tess)

    rep = converters.ocr_pdf(source, output, language="eng", mode="all")
    assert rep["pages_ocrd"] == 1
    with fitz.open(str(output)) as out_doc:
        extracted_lines = [line.strip() for line in out_doc[0].get_text().splitlines() if line.strip()]
    assert "Alpha Beta Gamma" in extracted_lines
    assert "Second Line" in extracted_lines


def test_id566_id563_chat_and_stream_429_retries_and_busy_copy(tmp_path, monkeypatch):
    source = _make_sample_pdf(tmp_path / "chat.pdf", ["Invoice total amount is 420 USD due next Friday."])
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_has_configured_ai_key", lambda: True)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "primary-key")
    monkeypatch.setattr(
        ai_engine,
        "_runtime_ai_config",
        lambda: {"provider": "bluesminds", "model": "nvidia/nemotron-3.5-lightning-30b-a3b", "api_key": "primary-key", "base_url": "https://integrate.api.nvidia.com/v1"},
    )
    monkeypatch.setattr(ai_engine, "complete_with_configured_fallback", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_engine.time, "sleep", lambda _s: None)

    def http_429_error():
        return urllib.error.HTTPError("https://api.example.invalid", 429, "Too Many Requests", Message(), io.BytesIO(b"rate limited"))

    class FakeStreamResponse:
        def __init__(self, lines):
            self._lines = lines
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def __iter__(self):
            return iter(self._lines)

    # 1. Stream chat: 429 twice then 200 succeeds cleanly
    stream_calls = {"n": 0}
    def fake_stream_open_two_429(_req, timeout=30):
        stream_calls["n"] += 1
        if stream_calls["n"] <= 2:
            raise http_429_error()
        return FakeStreamResponse([
            b'data: {"choices":[{"delta":{"content":"Invoice total is 420 USD [p. 1]."}}]}\n',
            b'data: [DONE]\n',
        ])

    monkeypatch.setattr(ai_engine, "_open_ai_request", fake_stream_open_two_429)
    tokens = "".join(ai_engine.stream_bluesminds("sys", "What is the total?"))
    assert "420 USD" in tokens
    assert stream_calls["n"] == 3

    # 2. Stream chat: four 429s never leak raw HTTP 429
    def fake_stream_open_all_429(_req, timeout=30):
        raise http_429_error()

    monkeypatch.setattr(ai_engine, "_open_ai_request", fake_stream_open_all_429)
    with pytest.raises(RuntimeError) as stream_exc:
        list(ai_engine.stream_bluesminds("sys", "What is the total?"))
    assert str(stream_exc.value) == ai_engine.AI_BUSY_MESSAGE
    assert "HTTP 429" not in str(stream_exc.value)

    # 3. /api/ai/chat/stream SSE endpoint with four 429s returns AI_BUSY_MESSAGE
    email = f"chat_{secrets.token_hex(6)}@example.invalid"
    pw = secrets.token_urlsafe(20)
    persistence.create_user(email, pw)
    tok = persistence.create_session(email, pw)["token"]
    client = TestClient(server.app, headers={"Authorization": f"Bearer {tok}"})

    with source.open("rb") as f:
        sse_resp = client.post(
            "/api/ai/chat/stream",
            data={"question": "What is the total?"},
            files={"file": ("chat.pdf", f, "application/pdf")},
        )
    assert sse_resp.status_code == 200
    assert ai_engine.AI_BUSY_MESSAGE in sse_resp.text
    assert "HTTP 429" not in sse_resp.text

    # 4. Non-stream /api/ai/chat: 429 twice then 200 succeeds; four 429s gives AI_BUSY_MESSAGE
    chat_attempts = {"n": 0}
    class FakeJsonResponse:
        def __init__(self, payload: dict):
            self._raw = json.dumps(payload).encode("utf-8")
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return self._raw

    def fake_urllib_retry_two(_req, timeout=30):
        chat_attempts["n"] += 1
        if chat_attempts["n"] <= 2:
            raise http_429_error()
        return FakeJsonResponse({"choices": [{"message": {"content": "The total amount is 420 USD (p. 1)."}}]})

    monkeypatch.setattr(ai_engine, "_open_ai_request", fake_urllib_retry_two)
    res_ok = ai_engine.chat_with_pdf(source, "What is the total?", "chat.pdf")
    assert "420 USD" in res_ok["answer"]
    assert chat_attempts["n"] == 3

    monkeypatch.setattr(ai_engine, "_open_ai_request", lambda *_a, **_kw: (_ for _ in ()).throw(http_429_error()))
    with source.open("rb") as f:
        chat_429 = client.post(
            "/api/ai/chat",
            data={"question": "What is the total?"},
            files={"file": ("chat.pdf", f, "application/pdf")},
        )
    assert chat_429.status_code == 429
    assert chat_429.json()["detail"] == ai_engine.AI_BUSY_MESSAGE
    assert "HTTP 429" not in chat_429.text


def test_id583_id584_id575_id544_id540_id547_id529_playwright_ui(tmp_path):
    from playwright.sync_api import sync_playwright

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    uv_config = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning")
    uv_server = uvicorn.Server(uv_config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    png_path = tmp_path / "noisy.png"
    noisy = Image.effect_noise((600, 600), 80).convert("RGB")
    noisy.save(png_path, format="PNG")
    assert png_path.stat().st_size > 100 * 1024

    form_pdf = _make_form_pdf(tmp_path / "test-form.pdf")

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # ID 529: Cold boot resolves guest quota & chip without hanging on Checking usage...
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => !document.body.classList.contains('auth-pending')", timeout=6000)
            assert page.locator("#quota-text").inner_text().strip() != "Checking usage…"
            assert "Guest Explorer" in page.locator("#user-name").inner_text()

            # ID 583: All 6 aliases work on direct load and Back/Forward
            for route in ["/login", "/signin", "/signup", "/register"]:
                page.goto(f"{base_url}{route}", wait_until="domcontentloaded")
                page.wait_for_function("() => !document.body.classList.contains('auth-pending')", timeout=6000)
                page.wait_for_selector("#auth-modal:not([hidden])", timeout=4000)

            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => !document.body.classList.contains('auth-pending')", timeout=6000)
            page.evaluate("""() => {
                history.pushState({}, '', '/convert-pdf');
                window.dispatchEvent(new PopStateEvent('popstate'));
            }""")
            assert page.locator("#view-tool-desk-directory").is_visible()
            page.evaluate("""() => {
                history.pushState({}, '', '/pdf-security');
                window.dispatchEvent(new PopStateEvent('popstate'));
            }""")
            assert page.locator("#view-tool-desk-directory").is_visible()
            page.go_back()
            assert "/convert-pdf" in page.url
            assert page.locator("#view-tool-desk-directory").is_visible()
            page.go_forward()
            assert "/pdf-security" in page.url
            assert page.locator("#view-tool-desk-directory").is_visible()

            for alias in ["/login", "/signin", "/signup", "/register"]:
                page.evaluate(f"() => {{ history.pushState({{}}, '', '{alias}'); }}")
            page.go_back()
            page.wait_for_selector("#auth-modal:not([hidden])", timeout=3000)
            page.go_forward()
            page.wait_for_selector("#auth-modal:not([hidden])", timeout=3000)

            # ID 584: Command Palette & Settings accessible dialog + focus trap/restore
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => !document.body.classList.contains('auth-pending')", timeout=6000)
            cmd_btn = page.locator("#topbar-search-btn")
            cmd_btn.focus()
            cmd_btn.click()
            page.wait_for_selector("#command-modal:not([hidden])")
            assert page.locator("#command-modal").get_attribute("role") == "dialog"
            assert page.locator("#command-modal").get_attribute("aria-modal") == "true"
            page.keyboard.press("Tab")
            assert page.evaluate("() => document.activeElement?.closest('#command-modal')?.id") == "command-modal"
            page.keyboard.press("Escape")
            assert page.locator("#command-modal").is_hidden()

            gear_btn = page.locator("#sidebar-settings-gear-btn")
            gear_btn.click()
            page.wait_for_selector("#settings-modal:not([hidden])")
            assert page.locator("#settings-modal").get_attribute("role") == "dialog"
            assert page.locator("#settings-modal").get_attribute("aria-modal") == "true"
            page.keyboard.press("Tab")
            assert page.evaluate("() => document.activeElement?.closest('#settings-modal')?.id") == "settings-modal"
            page.keyboard.press("Escape")
            assert page.locator("#settings-modal").is_hidden()

            # ID 544: Fill Form labels Checkbox field CHECKBOX (not TEXT)
            page.goto(f"{base_url}/fill-pdf-form", wait_until="domcontentloaded")
            page.wait_for_function("() => !document.body.classList.contains('auth-pending')", timeout=6000)
            page.set_input_files("#file-input", str(form_pdf))
            page.wait_for_selector(".forms-field-chip", timeout=8000)
            chip_types = page.locator(".forms-field-chip__type").all_inner_texts()
            assert "CHECKBOX" in chip_types
            assert "TEXT" in chip_types

            # ID 575: Client PNG compress honors target_kb
            page.goto(f"{base_url}/compress-image-online", wait_until="domcontentloaded")
            page.wait_for_function("() => !document.body.classList.contains('auth-pending')", timeout=6000)
            page.set_input_files("#file-input", str(png_path))
            page.fill("#target_kb", "45")
            page.click("#run-button")
            page.wait_for_selector("#result .btn-download", timeout=15000)
            dl_href = page.locator("#result .btn-download").get_attribute("href")
            blob_size = page.evaluate("""async (url) => {
                const res = await fetch(url);
                const buf = await res.arrayBuffer();
                return buf.byteLength;
            }""", dl_href)
            assert 500 < blob_size <= 46 * 1024

            # ID 547 & ID 540: Mobile 390px modal X >= 40x40 and first-click closes cleanly above toasts
            page.set_viewport_size({"width": 390, "height": 844})
            page.evaluate("() => { showToast('Quota notice', 'warning', 8000); openUpgradeModal('Upgrade'); }")
            page.wait_for_selector("#upgrade-modal:not([hidden])")
            assert page.locator(".toast-notice").count() == 0
            x_box = page.locator("#close-upgrade-modal").bounding_box()
            assert x_box is not None and x_box["width"] >= 40 and x_box["height"] >= 40
            page.click("#close-upgrade-modal")
            assert page.locator("#upgrade-modal").is_hidden()

            assert not page_errors, f"Uncaught page errors: {page_errors}"
            browser.close()
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)


def test_v38_stream_bluesminds_disables_thinking_and_rejects_empty_done_stream(monkeypatch):
    from urllib.error import HTTPError
    import ai_engine

    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "complete_with_configured_fallback", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        ai_engine,
        "_runtime_ai_config",
        lambda: {
            "provider": "bluesminds",
            "api_key": "test-key",
            "base_url": "https://api.bluesminds.com/v1",
            "model": "nvidia/nemotron-3.5-lightning-30b-a3b",
            "fallback": {},
        },
    )

    seen_payloads = []

    class EmptyDoneStream:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"reasoning_content":"thinking..."}}]}\n'
            yield b'data: [DONE]\n'

    def fake_open(req, timeout=30):
        seen_payloads.append(json.loads(req.data.decode("utf-8")))
        if len(seen_payloads) == 1:
            raise HTTPError("https://api.bluesminds.com/v1/chat/completions", 400, "Bad Request", {}, io.BytesIO(b"{}"))
        return EmptyDoneStream()

    monkeypatch.setattr(ai_engine, "_open_ai_request", fake_open)
    monkeypatch.setattr(ai_engine.time, "sleep", lambda *_a, **_kw: None)

    with pytest.raises(RuntimeError, match="empty or invalid response"):
        list(ai_engine.stream_bluesminds("sys", "summarize"))
    assert seen_payloads[0].get("chat_template_kwargs") == {"enable_thinking": False}
    assert "chat_template_kwargs" not in seen_payloads[1]


def test_v38_bluesminds_rolling_rpm_pacer_enforces_7_slot_cap_and_429_cooldown(tmp_path, monkeypatch):
    import ai_engine

    state_file = tmp_path / "bm_rpm.json"
    fake_now = {"t": 1000.0}
    slept = []

    def fake_time():
        return fake_now["t"]

    def fake_sleep(secs):
        slept.append(round(secs, 2))
        fake_now["t"] += secs

    monkeypatch.setattr(ai_engine.time, "time", fake_time)
    monkeypatch.setattr(ai_engine.time, "sleep", fake_sleep)

    for _ in range(5):
        assert ai_engine._acquire_live_bluesminds_slot("bluesminds", wait_budget_s=10.0, _state_path=state_file, _force=True) == 0.0

    with pytest.raises(TimeoutError, match="exceeds budget"):
        ai_engine._acquire_live_bluesminds_slot("bluesminds", wait_budget_s=5.0, _state_path=state_file, _force=True)

    waited = ai_engine._acquire_live_bluesminds_slot("bluesminds", wait_budget_s=70.0, _state_path=state_file, _force=True)
    assert waited >= 63.0
    assert slept and slept[0] >= 63.0

    ai_engine._record_live_bluesminds_429(64.0, _state_path=state_file, _force=True)
    with pytest.raises(TimeoutError, match="exceeds budget"):
        ai_engine._acquire_live_bluesminds_slot("bluesminds", wait_budget_s=30.0, _state_path=state_file, _force=True)


def test_v38_bluesminds_429_distinguishes_rpm_from_burst_and_script_font_css_filters(tmp_path, monkeypatch):
    from urllib.error import HTTPError
    import ai_engine

    state_file = tmp_path / "bm_429.json"
    monkeypatch.setattr(ai_engine.time, "time", lambda: 2000.0)
    # 1. Transient relay 429 with <6 local slots and no "maximum ... minute" message -> 4s retry cooldown
    burst_err = HTTPError("https://api.bluesminds.com/v1/chat/completions", 429, "Too Many Requests", {}, io.BytesIO(b'{"error":{"message":"upstream busy"}}'))
    assert ai_engine._bluesminds_429_cooldown_seconds(burst_err, _state_path=state_file) == 4.0

    # 2. Key RPM 429 message -> 64s full window cooldown
    rpm_err = HTTPError("https://api.bluesminds.com/v1/chat/completions", 429, "Too Many Requests", {}, io.BytesIO(b'{"error":{"message":"maximum 8 requests in 1 minutes"}}'))
    assert ai_engine._bluesminds_429_cooldown_seconds(rpm_err, _state_path=state_file) == 64.0

    # 3. Script detection & targeted font CSS filtering avoid loading CJK fonts on Devanagari/Latin text
    assert ai_engine._detect_translation_script_bucket("Hola mundo 123") == "default"
    assert ai_engine._detect_translation_script_bucket("مرحبا بالعالم") == "arabic"
    assert ai_engine._detect_translation_script_bucket("日本語のテスト") == "japanese"
    assert ai_engine._detect_translation_script_bucket("中文测试内容") == "cjk"
    css_default = ai_engine._translation_font_face_css("default")
    assert "PaperplaneDevanagari" in css_default
    assert "PaperplaneCJK" not in css_default
    assert "PaperplaneJapanese" not in css_default
    css_all = ai_engine._translation_font_face_css()
    assert "PaperplaneDevanagari" in css_all


def test_post_v38_raw_html_unresolvable_links_and_svg_xmlns_allowed_while_ssrf_blocked(tmp_path, monkeypatch):
    raw_html = (
        '<html><body><svg xmlns="http://www.w3.org/2000/svg"><circle cx="5" cy="5" r="4"/></svg>'
        '<a href="https://not-a-real-domain-99999.invalid/report">Report</a>'
        '<p>Reference: https://offline-example-88888.invalid</p></body></html>'
    )
    out_pdf = tmp_path / "html_links.pdf"
    captured: dict = {}

    monkeypatch.setattr(converters, "find_chrome_executable", lambda: "/usr/bin/chromium")

    def fake_chrome(_chrome, _html_text, target_pdf, **kwargs):
        captured.update(kwargs)
        _make_sample_pdf(target_pdf, ["Rendered Invoice"])
        return target_pdf

    monkeypatch.setattr(converters, "_run_chrome_html_file_to_pdf", fake_chrome)
    assert converters.html_to_pdf(raw_html, out_pdf, is_url=False) == out_pdf
    assert captured.get("disable_js") is True
    assert captured.get("host_resolver_rules") == "MAP * ~NOTFOUND"

    # Private network links anywhere in raw HTML must still be rejected before Chrome runs.
    with pytest.raises(ValueError, match="not allowed|private|internal"):
        converters.html_to_pdf('<html><body><p>http://127.0.0.1:8080/internal</p></body></html>', out_pdf, is_url=False)


def test_post_v38_scanned_pdf_translate_returns_422_ocr_guidance(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import ai_engine

    scan_pdf = tmp_path / "image_only.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.draw_rect(fitz.Rect(40, 40, 200, 200), fill=(0.5, 0.5, 0.5))
    doc.save(str(scan_pdf))
    doc.close()

    report: dict = {}
    with pytest.raises(RuntimeError, match="No selectable text was found.*OCR"):
        ai_engine.translate_pdf_layout(scan_pdf, tmp_path / "out.pdf", target_lang="es", report=report)
    assert report["translation_status"] == "failed"

    monkeypatch.setattr(server, "translation_ai_available", lambda: True)
    client = TestClient(server.app)
    with scan_pdf.open("rb") as handle:
        resp = client.post(
            "/api/ai/translate",
            data={"target_language": "es"},
            files={"file": (scan_pdf.name, handle, "application/pdf")},
        )
    assert resp.status_code == 422
    assert "OCR" in resp.json()["detail"]


def test_post_v38_ai_busy_errors_and_v1_page_limits_and_me_billing_flag(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import ai_engine
    import persistence

    one_page_pdf = tmp_path / "one_page.pdf"
    two_page_pdf = tmp_path / "two_pages.pdf"
    _make_sample_pdf(one_page_pdf, ["Page 1 invoice total $50"], pages=1)
    _make_sample_pdf(two_page_pdf, ["Page content line"], pages=2)

    client = TestClient(server.app)

    # 1. /api/ai/summarize & /api/ai/extract map busy provider errors cleanly to HTTP 503 + Retry-After
    monkeypatch.setattr(ai_engine, "summarize_pdf", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(ai_engine.AI_BUSY_MESSAGE)))
    monkeypatch.setattr(ai_engine, "extract_metadata_entities", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(ai_engine.AI_BUSY_MESSAGE)))
    with one_page_pdf.open("rb") as handle:
        sum_resp = client.post("/api/ai/summarize", files={"file": (one_page_pdf.name, handle, "application/pdf")})
    assert sum_resp.status_code == 503
    assert sum_resp.headers.get("retry-after") == "15"
    with one_page_pdf.open("rb") as handle:
        ext_resp = client.post("/api/ai/extract", files={"file": (one_page_pdf.name, handle, "application/pdf")})
    assert ext_resp.status_code == 503
    assert ext_resp.headers.get("retry-after") == "15"

    # 2. /api/auth/me exposes billing_gateway_active for signed-in users
    email = f"me_flag_{secrets.token_hex(6)}@example.invalid"
    uid = persistence.create_user(email, secrets.token_urlsafe(16))
    token = persistence.create_session_for_user(uid)["token"]
    persistence.set_user_tier(uid, "cyber_cafe", expires_at=time.time() + 30 * 86400)
    me_resp = client.get("/api/auth/me", cookies={"paperplane_token": token})
    assert me_resp.status_code == 200
    assert "billing_gateway_active" in me_resp.json()

    # 3. Developer API /api/v1/ai/* and /api/v1/jobs enforce AI document page limit before spending quota
    _, raw_key = persistence.create_api_key(uid, name="Limit Test Key")
    monkeypatch.setattr(server, "AI_DOCUMENT_PAGE_LIMIT", 1)
    monkeypatch.setattr(ai_engine, "SUMMARY_PAGE_LIMIT", 1)
    with two_page_pdf.open("rb") as handle:
        v1_ai_resp = client.post(
            "/api/v1/ai/summarize",
            headers={"Authorization": f"Bearer {raw_key}"},
            files={"file": (two_page_pdf.name, handle, "application/pdf")},
        )
    assert v1_ai_resp.status_code == 422
    assert "1 pages" in str(v1_ai_resp.json().get("detail"))

    with two_page_pdf.open("rb") as handle:
        v1_job_resp = client.post(
            "/api/v1/jobs",
            headers={"Authorization": f"Bearer {raw_key}"},
            data={"operation": "ai_extract"},
            files={"files": (two_page_pdf.name, handle, "application/pdf")},
        )
    assert v1_job_resp.status_code == 422
    assert "1 pages" in str(v1_job_resp.json().get("detail"))
    # Quota should remain 0 after rejected over-limit /api/v1 uploads, then /api/v1/ai/summarize returns 503 on busy provider
    usage = persistence.get_developer_api_usage(uid)
    assert usage["ai_used"] == 0
    assert usage["calls_used"] == 0

    with one_page_pdf.open("rb") as handle:
        v1_busy_resp = client.post(
            "/api/v1/ai/summarize",
            headers={"Authorization": f"Bearer {raw_key}"},
            files={"file": (one_page_pdf.name, handle, "application/pdf")},
        )
    assert v1_busy_resp.status_code == 503
    assert v1_busy_resp.headers.get("retry-after") == "15"


def test_post_v38_chat_stream_emits_no_empty_tokens_and_studio_convert_uses_thread(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import ai_engine

    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "configured-test-key")
    monkeypatch.setattr(ai_engine, "stream_bluesminds", lambda *_a, **_kw: iter(["Hello", " world", " from", " Paperplane."]))
    client = TestClient(server.app)

    stream_resp = client.post("/api/ai/chat/stream", data={"question": "Say hello."})
    assert stream_resp.status_code == 200
    lines = stream_resp.text.splitlines()
    tokens = [
        json.loads(lines[i + 1][6:])["text"]
        for i in range(len(lines) - 1)
        if lines[i].strip() == "event: token" and lines[i + 1].startswith("data: ")
    ]
    assert tokens and all(tok != "" for tok in tokens)

    called_in_thread: list[str] = []
    orig_to_thread = server.asyncio.to_thread

    async def spy_to_thread(fn, *args, **kwargs):
        called_in_thread.append(getattr(fn, "__name__", str(fn)))
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(server.asyncio, "to_thread", spy_to_thread)
    txt_file = tmp_path / "note.txt"
    txt_file.write_text("Paperplane Studio conversion off-loop check.", encoding="utf-8")
    with txt_file.open("rb") as handle:
        conv_resp = client.post(
            "/api/studio/convert",
            data={"target_format": "pdf"},
            files={"file": (txt_file.name, handle, "text/plain")},
        )
    assert conv_resp.status_code == 200
    assert conv_resp.content.startswith(b"%PDF")
    assert "_run_studio_conversion_sync" in called_in_thread

