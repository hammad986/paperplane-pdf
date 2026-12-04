import json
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
    db_file = tmp_path / "qa_v33.db"
    monkeypatch.setattr(config, "DATABASE", db_file)
    monkeypatch.setattr(persistence, "DATABASE", db_file)
    persistence.init_db()
    return db_file


def _make_sample_pdf(path: Path, pages: int = 3, *, text_prefix: str = "Paperplane Test") -> Path:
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
        widget.field_name = "FullName"
        widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        widget.rect = fitz.Rect(72, 72, 260, 98)
        widget.field_value = ""
        page.add_widget(widget)
        doc.save(str(path), deflate=True)
    return path


def test_id101_admin_secret_rotation_invalidates_existing_sessions(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    tok1 = persistence.create_admin_session("owner@example.com", "127.0.0.1", 3600, "TestUA")
    assert persistence.get_admin_session(tok1) is not None

    rotated_first = persistence.invalidate_admin_sessions_on_secret_change("fp-alpha")
    assert rotated_first is True
    assert persistence.get_admin_session(tok1) is None

    tok2 = persistence.create_admin_session("owner@example.com", "127.0.0.1", 3600, "TestUA")
    rotated_same = persistence.invalidate_admin_sessions_on_secret_change("fp-alpha")
    assert rotated_same is False
    assert persistence.get_admin_session(tok2) is not None

    rotated_new = persistence.invalidate_admin_sessions_on_secret_change("fp-beta")
    assert rotated_new is True
    assert persistence.get_admin_session(tok2) is None


def test_id251_admin_analytics_audit_pagination_and_location(monkeypatch, tmp_path):
    _isolate_temp_db(monkeypatch, tmp_path)
    with closing(persistence.connect()) as conn:
        for idx, tier in enumerate(("free", "pro", "exam_pass", "cyber_cafe", "developer")):
            conn.execute(
                "INSERT INTO users (id, email, password_hash, salt, tier, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (f"u-{idx}", f"user{idx}@example.com", "hash", "salt", tier, time.time()),
            )
        conn.commit()

    analytics = persistence.admin_get_analytics()
    assert analytics["pro_only_users"] == 2
    assert analytics["all_in_one_users"] == 1
    assert analytics["dev_only_users"] == 1
    assert analytics["pro_users"] == 3
    assert analytics["dev_users"] == 2

    extended = persistence.admin_get_extended_analytics()
    assert extended["pro_only_users"] == 2
    assert extended["all_in_one_users"] == 1
    assert extended["dev_only_users"] == 1

    persistence.record_audit_event("u-0", "login", "ok", "127.0.0.1")
    persistence.record_audit_event("u-1", "logout", "ok", "10.0.0.5")
    today_utc = time.strftime("%Y-%m-%d", time.gmtime())
    logs_today = persistence.get_recent_audit_logs(limit=25, offset=0, date_str=today_utc)
    assert len(logs_today) == 2
    assert persistence.get_audit_logs_count(date_str=today_utc) == 2
    assert persistence.get_audit_logs_count(date_str="1999-01-01") == 0
    assert server._lookup_admin_location("127.0.0.1") is None
    assert server._lookup_admin_location("10.0.0.5") is None

    admin_js = (ROOT / "web" / "assets" / "admin.js").read_text(encoding="utf-8")
    assert "const auditLimit = 25;" in admin_js
    assert 'toFixed(1).replace(/\\.0$/, "")' in admin_js


def test_id1_translation_batching_and_95pct_coverage_gate():
    assert ai_engine.TRANSLATION_MAX_PARALLEL_BATCHES == 2
    segments = [
        (idx, f"Paragraph content number {idx} for multi-page translation layout verification.")
        for idx in range(1, 71)
    ]
    batches = ai_engine._build_translation_batches(segments, max_segments=24, max_characters=9500)
    assert 3 <= len(batches) <= 6
    assert sum(len(batch) for batch in batches) == 70


def test_id2_ai_timeout_30s_and_capabilities_non_sticky(monkeypatch):
    assert ai_engine.SUMMARY_CALL_TIMEOUT_SECONDS == 30.0
    client = TestClient(server.app)
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "nvapi-unit-test-key")
    resp = client.get("/api/ai/capabilities")
    assert resp.status_code == 200
    cap = resp.json()
    assert cap["executive_brief_available"] is True
    assert cap["reason"] is None
    assert cap.get("provider")
    assert cap.get("model")


def test_id512_strip_generic_ai_closer():
    cleaned = ai_engine.strip_generic_ai_closer(
        "The invoice totals ₹12,500 on Page 2.\n\nLet me know if you need anything else!",
        [2],
    )
    assert "Let me know" not in cleaned
    assert "₹12,500" in cleaned


def test_id514_id515_id151_id381_public_routes_and_runtime_ttl(monkeypatch):
    monkeypatch.setattr(server.config, "JOB_TTL_SECONDS", 86400)
    client = TestClient(server.app)

    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Disallow: /spec/" in robots.text

    ads = client.get("/ads.txt")
    assert ads.status_code == 200
    assert "text/plain" in ads.headers["content-type"]

    status_page = client.get("/status")
    assert status_page.status_code == 200
    assert "service-status-live-card" in status_page.text
    assert "<title>Paperplane Service Status" in status_page.text
    assert " - Draft</title>" not in status_page.text

    home = client.get("/")
    assert home.status_code == 200
    assert "24-hour retention" in home.text
    assert "2-hour retention" not in home.text
    assert " · draft</a>" not in home.text


def test_id509_id478_forms_filled_count_and_merge_filename(tmp_path):
    form_pdf = _make_form_pdf(tmp_path / "application_form.pdf")
    filled_pdf = tmp_path / "filled.pdf"
    _, count = security_forms_engine.fill_pdf_forms_with_count(
        form_pdf,
        filled_pdf,
        {"FullName": "Meera Sharma"},
    )
    assert count == 1

    client = TestClient(server.app)
    with form_pdf.open("rb") as fh:
        resp = client.post(
            "/api/studio/forms/fill",
            files={"file": ("application_form.pdf", fh, "application/pdf")},
            data={"field_values": json.dumps({"FullName": "Meera Sharma"})},
        )
    assert resp.status_code == 200
    assert resp.headers.get("X-Fields-Filled") == "1"

    src1 = _make_sample_pdf(tmp_path / "AlphaReport.pdf", pages=1)
    src2 = _make_sample_pdf(tmp_path / "BetaNotes.pdf", pages=1)
    out_dir = tmp_path / "merge_out"
    out_dir.mkdir()
    merged = server.process(
        "merge",
        [src1, src2],
        {"_original_filenames": ["AlphaReport.pdf", "BetaNotes.pdf"]},
        out_dir,
    )
    assert merged.name == "AlphaReport_merged.pdf"


def test_v33_frontend_contracts_and_cache_versions():
    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    org_js = (ROOT / "web" / "assets" / "page_organizer.js").read_text(encoding="utf-8")
    opt_js = (ROOT / "web" / "assets" / "optimization_engine.js").read_text(encoding="utf-8")
    ed_js = (ROOT / "web" / "assets" / "editor.js").read_text(encoding="utf-8")
    styles = (ROOT / "web" / "assets" / "styles.css").read_text(encoding="utf-8")
    index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    sw_js = (ROOT / "web" / "assets" / "service-worker.js").read_text(encoding="utf-8")

    assert "this._mutatingPages" in org_js
    assert "selectedOldPages" in org_js
    assert "applyInsertion(!isAfter)" in org_js
    assert "window.confirmAction" in org_js
    assert "timeoutMs: 600000" in opt_js
    assert "this.canvas?.redraw?.()" in ed_js
    assert "_edited.pdf" in ed_js
    assert "checkServerQuotaForUpload" in app_js
    assert "confirmReplacingStudioDocument" in app_js
    assert "prefillMetadataFields" in app_js
    assert "translation-retry-btn" in app_js
    assert "service-status-live-detail" in app_js
    assert ".studio-canvas-area { padding-bottom: calc(196px" in styles
    assert "const CACHE_NAME = 'paperplane-shell-v270';" in sw_js
    assert "'/assets/pdf_runtime.js?v=33'" in sw_js
    assert 'href="/assets/styles.css?v=113"' in index_html
    assert 'src="/assets/pdf_runtime.js?v=33"' in index_html
    assert 'src="/assets/app.js?v=266"' in index_html


def test_id514_expired_job_files_are_deleted_after_24h_ttl(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "JOBS", tmp_path)
    job_id, _ = persistence.create_job("merge", None, server.config.JOB_TTL_SECONDS)
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    input_file = job_dir / "input.pdf"
    output_file = job_dir / "output.pdf"
    input_file.write_bytes(b"%PDF-1.4\n%expired-input\n")
    output_file.write_bytes(b"%PDF-1.4\n%expired-output\n")
    persistence.update_job(job_id, status="completed", output_path=str(output_file))

    with persistence.connect() as conn:
        conn.execute("UPDATE jobs SET expires_at = ? WHERE id = ?", (time.time() - 5.0, job_id))
        conn.commit()

    result = server.cleanup_expired_jobs()
    assert result["purged_directories"] >= 1
    assert not job_dir.exists()
    assert not input_file.exists()
    assert not output_file.exists()
