import io
import json
import sqlite3
import time
from pathlib import Path

import fitz
import pytest
from fastapi.testclient import TestClient

import ai_engine
import config
import persistence
import security_forms_engine
import server


def _make_sample_pdf(path: Path, text: str = "Paperplane Invoice #2026 Total Rs 500", title: str = "Orig Title") -> Path:
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), text, fontsize=12)
        pdf.set_metadata({
            "title": title,
            "author": "Original Author",
            "subject": "Original Subject",
            "creator": "Canon Scan Utility",
            "producer": "Adobe PDF Library 15.0",
            "creationDate": "D:20250101120000Z",
        })
        pdf.save(path)
    return path


def test_nvidia_provider_config_and_non_chat_classifier_guards():
    assert config.NVIDIA_BASE_URL == "https://integrate.api.nvidia.com/v1"
    assert "nvidia" in persistence.AI_PROVIDER_DEFAULTS
    assert "nvidia" in persistence.AI_PROVIDER_HOSTS

    assert ai_engine.is_non_general_chat_model("nvidia/ising-calibration-1.5-31b")
    assert ai_engine.is_non_general_chat_model("nvidia/llama-3.1-nemotron-safety-guard-8b-v3")
    assert ai_engine.is_non_general_chat_model("nvidia/nemotron-3.5-super-vl-120b-a12b") is None
    assert ai_engine.is_non_general_chat_model("nvidia/nemotron-3.5-lightning-30b-a3b") is None

    assert ai_engine.is_safety_classifier_output('{"User Safety": "safe"}') is True
    assert ai_engine.is_safety_classifier_output('{"User Safety": "unsafe", "Response Safety": "safe"}') is True
    assert ai_engine.is_safety_classifier_output("Summary of page 1 [Page 1].") is False


def test_id333_server_metadata_edit_preserves_original_provenance(tmp_path):
    source = _make_sample_pdf(tmp_path / "source_prov.pdf", title="Original Title")
    client = TestClient(server.app)

    with open(source, "rb") as fh:
        create = client.post(
            "/api/jobs/create",
            data={
                "operation": "metadata",
                "options": json.dumps({"title": "Renamed Title"}),
            },
            files={"files": ("source_prov.pdf", fh, "application/pdf")},
        )
    assert create.status_code == 202
    job_id = create.json()["job_id"]
    for _ in range(100):
        status_resp = client.get(f"/api/jobs/{job_id}").json()
        if status_resp["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert status_resp["status"] == "completed"
    dl = client.get(f"/api/jobs/{job_id}/download")
    assert dl.status_code == 200

    with fitz.open(stream=io.BytesIO(dl.content), filetype="pdf") as updated:
        meta = updated.metadata or {}
        assert meta.get("title") == "Renamed Title"
        assert meta.get("creator") == "Canon Scan Utility"
        assert meta.get("producer") == "Adobe PDF Library 15.0"
        assert meta.get("creationDate") == "D:20250101120000Z"


def test_id490_ephemeral_session_kb_and_explain_followup(tmp_path):
    pdf_path = _make_sample_pdf(
        tmp_path / "resume_v31.pdf",
        text="Muhammed Hammad S - Senior Backend Engineer - FastAPI, Python, PostgreSQL, AWS EC2",
    )
    session_key = "test-session-v31-kb"
    chunks = [ai_engine.DocumentChunk(page_number=1, text="Muhammed Hammad S - Senior Backend Engineer - FastAPI, Python, PostgreSQL, AWS EC2", chunk_id=0)]
    ai_engine.store_session_document_kb(session_key, "resume_v31.pdf", 1, chunks, {"creator": "Canva"})

    try:
        stored = ai_engine.get_session_document_kb(session_key)
        assert stored is not None
        assert stored["filename"] == "resume_v31.pdf"
        assert ai_engine.is_broad_document_chat_query("explain me this clearly") is True

        answer = ai_engine.chat_with_pdf(pdf_path, "explain me this clearly")
        assert answer["fallback_used"] is True
        assert answer["citations"] == [1]
        assert "Muhammed Hammad" in answer["answer"]

        def _collect_sse_text(raw: str) -> str:
            out = []
            for line in raw.splitlines():
                if line.startswith("data: "):
                    try:
                        payload = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
                    if "text" in payload:
                        out.append(str(payload["text"]))
            return "".join(out)

        client = TestClient(server.app)
        with pdf_path.open("rb") as fh:
            first_turn = client.post(
                "/api/ai/chat/stream",
                data={"question": "Extract key details", "doc_key": "resume_v31.pdf"},
                files={"file": ("resume_v31.pdf", fh, "application/pdf")},
            )
        assert first_turn.status_code == 200
        assert "Muhammed Hammad" in _collect_sse_text(first_turn.text)
        assert '"citations": [1]' in first_turn.text

        followup = client.post(
            "/api/ai/chat/stream",
            data={
                "question": "explain me this clearly",
                "doc_key": "resume_v31.pdf",
                "history": json.dumps([{"role": "user", "text": "Extract key details"}]),
            },
        )
        assert followup.status_code == 200
        followup_body = _collect_sse_text(followup.text)
        assert "Muhammed Hammad" in followup_body
        assert "Upload a document" not in followup_body
        assert '"citations": [1]' in followup.text

        clear_resp = client.post("/api/ai/session-kb/clear")
        assert clear_resp.status_code == 200
    finally:
        ai_engine.clear_session_document_kb(session_key)


def test_id479_capabilities_reports_unavailable_without_leaking_model_or_provider(monkeypatch):
    client = TestClient(server.app)
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "")

    resp = client.get("/api/ai/capabilities")
    assert resp.status_code == 200
    raw = json.dumps(resp.json()).lower()
    assert "provider" not in raw
    assert "model" not in raw
    assert resp.json()["executive_brief_available"] is False


def test_id477_failed_async_annotate_refunds_daily_quota(tmp_path):
    pdf_path = _make_sample_pdf(tmp_path / "no_match.pdf", text="Hello Paperplane World")
    client = TestClient(server.app)

    before = client.get("/api/billing/status").json()
    before_used = int(before.get("usage_today") or 0)

    with open(pdf_path, "rb") as fh:
        create = client.post(
            "/api/jobs/create",
            data={
                "operation": "annotate",
                "options": json.dumps({"annot_type": "highlight", "page": 1, "text": "MISSING_PHRASE_477"}),
            },
            files={"files": ("no_match.pdf", fh, "application/pdf")},
        )
    assert create.status_code == 202
    job_id = create.json()["job_id"]
    status_resp = {}
    for _ in range(100):
        status_resp = client.get(f"/api/jobs/{job_id}").json()
        if status_resp["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert status_resp["status"] == "failed"

    after = client.get("/api/billing/status").json()
    assert int(after.get("usage_today") or 0) == before_used


def test_id462_456_481_484_489_466_469_contracts(tmp_path):
    client = TestClient(server.app)

    quota = client.get("/api/quota/check")
    assert quota.status_code == 200
    assert quota.json()["allowed"] is True
    assert "daily_limit" in quota.json()

    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert "paperplane-shell-v" in sw.text

    not_found = client.get("/nonexistent-v31-route-check")
    assert not_found.status_code == 404
    assert "text/html" in not_found.headers.get("content-type", "")
    assert "/tool-desk" in not_found.text and "/studio" in not_found.text and "/pricing" in not_found.text

    assert server._studio_output_name("my-report.pdf", "compress") == "my-report_compress.pdf"
    assert server._studio_output_name("2-my-report.pdf", "ocr") == "2-my-report_ocr.pdf"

    user_id = persistence.create_user("legacy_v31@example.com", "StrongPass!234")
    persistence.set_user_tier(user_id, "pro", status="active", expires_at=None)
    sess = persistence.create_session_for_user(user_id)
    billing = client.get(
        "/api/billing/status",
        headers={"Authorization": f"Bearer {sess['token']}"},
    )
    assert billing.status_code == 200
    assert billing.json()["subscription_validity_label"].startswith("Legacy Pro")

    for i in range(4):
        persistence.record_audit_event("v31_audit_test", email=f"audit_{i}@example.com", details=f"ev-{i}")
    total = persistence.get_audit_logs_count()
    assert total >= 4
    page1 = persistence.get_recent_audit_logs(limit=2, offset=0)
    page2 = persistence.get_recent_audit_logs(limit=2, offset=2)
    assert len(page1) == 2 and len(page2) == 2
    assert page1[0]["id"] != page2[0]["id"]

    # ID 469: Sig widget detection
    unsigned_pdf = _make_sample_pdf(tmp_path / "sig_test.pdf")
    signed_mock = tmp_path / "sig_mock.pdf"
    with fitz.open(unsigned_pdf) as doc:
        page = doc[0]
        sig_xref = doc.get_new_xref()
        doc.update_object(
            sig_xref,
            "<< /Type /Sig /Filter /Adobe.PPKLite /SubFilter /adbe.pkcs7.detached /ByteRange [0 100 200 300] >>",
        )
        annot_xref = doc.get_new_xref()
        doc.update_object(
            annot_xref,
            f"<< /Type /Annot /Subtype /Widget /FT /Sig /T (Sig1) /Rect [50 50 200 100] /V {sig_xref} 0 R >>",
        )
        doc.xref_set_key(page.xref, "Annots", f"[{annot_xref} 0 R]")
        doc.save(signed_mock)

    report = security_forms_engine.inspect_pdf_security(signed_mock)
    assert report["is_digitally_signed"] is True
    assert report["digital_signature_count"] >= 1


def test_id452_authenticate_retries_on_transient_sqlite_lock(monkeypatch):
    real_connect = persistence.connect
    calls = {"count": 0}

    class EmptyCursor:
        def fetchone(self):
            return None

    class FlakyConnection:
        def execute(self, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] < 3:
                raise sqlite3.OperationalError("database is locked")
            return EmptyCursor()

        def close(self):
            pass

    monkeypatch.setattr(persistence, "connect", lambda: FlakyConnection())
    assert persistence.authenticate("invalid-token") is None
    assert calls["count"] == 3
    monkeypatch.setattr(persistence, "connect", real_connect)


def test_id452_http_503_on_locked_auth_and_audit_summary_contract(monkeypatch):
    client = TestClient(server.app, raise_server_exceptions=False)
    monkeypatch.setattr(server, "authenticate", lambda _tok: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    me_503 = client.get("/api/auth/me", headers={"Authorization": "Bearer fake-token"})
    assert me_503.status_code == 503
    studio_503 = client.post("/api/studio/compress", headers={"Authorization": "Bearer fake-token", "X-Paperplane-Expected-User": "u1"})
    assert studio_503.status_code == 503

    server.app.dependency_overrides[server._require_admin] = lambda: None
    try:
        audit_resp = client.get("/api/admin/audit-summary?limit=2&offset=0")
        assert audit_resp.status_code == 200
        payload = audit_resp.json()
        assert "recent_activity" in payload and "total_count" in payload
    finally:
        server.app.dependency_overrides.pop(server._require_admin, None)

    admin_js = (Path(__file__).resolve().parents[1] / "web" / "assets" / "admin.js").read_text(encoding="utf-8")
    assert "data.recent_activity || data.audits" in admin_js


def test_v31_frontend_e2e_regression_contracts():
    root = Path(__file__).resolve().parents[1]
    opt_js = (root / "web" / "assets" / "optimization_engine.js").read_text(encoding="utf-8")
    app_js = (root / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    styles_css = (root / "web" / "assets" / "styles.css").read_text(encoding="utf-8")
    index_html = (root / "web" / "index.html").read_text(encoding="utf-8")

    # ID 468 / 376: _snapshotUnsavedEdits must read serialize(), not non-existent .objects
    snap_fn = opt_js.split("_snapshotUnsavedEdits()", 1)[1].split("_restoreUnsavedEdits", 1)[0]
    assert "ed?.editorState?.serialize" in snap_fn
    assert "ed?.editorState?.objects" not in snap_fn

    # ID 456 / E2E TDZ guard: updateBillingUI must use already-initialized tier instead of TDZ currentPlanTier
    billing_fn = app_js.split("function updateBillingUI(data)", 1)[1].split("const currentPlanTier =", 1)[0]
    assert "currentPlanTier" not in billing_fn

    # ID 480: document dispatches paperplane:auth-changed so listener must attach on document
    assert "document.addEventListener('paperplane:auth-changed', showDashboardRedirectNotice);" in app_js

    # ID 488: No '44+' or 'Unlimited Cloud & AI Access' in pricing cards
    assert "All 44+ Tools" not in index_html
    assert "Unlimited Cloud &amp; AI Access" not in index_html
    assert "All %%TOOL_COUNT%% Tools" in index_html

    # ID 465 / 470 / 474 / 475 / 486 layout CSS hooks present
    assert ".auth-pending .topbar-right::before" in styles_css
    assert "@media (min-width: 901px) and (max-width: 1240px)" in styles_css
    assert ".download-hero-banner" in styles_css and "#0f172a" in styles_css
    assert ".mobile-brand" in styles_css
    assert "await organizer.reorderPages(order);" in app_js
    assert "rotatePages?.([i], 90)" in app_js

