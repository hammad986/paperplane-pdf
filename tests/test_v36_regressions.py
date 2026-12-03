from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch
import xml.etree.ElementTree as ET

import fitz
import pytest
from fastapi.testclient import TestClient

import ai_engine
import converters
import email_service
import persistence
import scripts.deploy_production as deploy_production
import security_forms_engine
import server


ROOT = Path(__file__).resolve().parents[1]


def _make_sample_pdf(path: Path, pages: int = 3, text_prefix: str = "Paperplane") -> Path:
    with fitz.open() as doc:
        for i in range(1, pages + 1):
            page = doc.new_page()
            page.insert_text((72, 90), f"{text_prefix} page {i} content for verification", fontsize=14)
        doc.set_metadata({"title": "Sample Doc", "author": "QA Suite"})
        doc.save(str(path))
    return path


def test_id543_otp_resend_keeps_prior_otp_until_delivery_succeeds_and_sets_headers(tmp_path, monkeypatch):
    test_db = tmp_path / "test_id543.db"
    monkeypatch.setattr(persistence, "DATABASE", test_db)
    monkeypatch.setenv("TESTING", "True")
    persistence.init_db()

    email = "resend-safety@example.com"
    pw = "StrongPassword!123"
    persistence.create_user(email, pw)
    user = persistence.get_user_by_email(email)
    first_otp = persistence.create_email_otp(email, "login", {"user_id": user["id"]})

    monkeypatch.setattr(persistence, "can_resend_otp", lambda *_a, **_kw: (True, 0))
    monkeypatch.setattr(server, "can_resend_otp", lambda *_a, **_kw: (True, 0))
    monkeypatch.setattr(server, "send_otp_email", lambda *_a, **_kw: False)
    monkeypatch.delenv("TESTING", raising=False)

    client = TestClient(server.app)
    failed_resend = client.post("/api/auth/resend-otp", json={"email": email, "purpose": "login"})
    assert failed_resend.status_code in (502, 503)
    # Original delivered OTP must remain valid if the resend mail fails
    assert persistence.verify_email_otp(email, "login", first_otp) is not None

    monkeypatch.setenv("TESTING", "True")
    second_otp = persistence.create_email_otp(email, "login", {"user_id": user["id"]})
    monkeypatch.setattr(server, "send_otp_email", lambda *_a, **_kw: True)
    ok_resend = client.post("/api/auth/resend-otp", json={"email": email, "purpose": "login"})
    assert ok_resend.status_code == 200
    newest_otp = ok_resend.json()["dev_otp"]
    assert newest_otp != second_otp
    assert persistence.verify_email_otp(email, "login", second_otp) is None
    assert persistence.verify_email_otp(email, "login", newest_otp) is not None

    sent_raw: list[str] = []

    class DummySMTP:
        def __init__(self, *_a, **_kw):
            pass

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, *_a):
            pass

        def sendmail(self, _sender, _recips, msg_str):
            sent_raw.append(msg_str)
            return {}

        def quit(self):
            pass

    monkeypatch.setattr(email_service, "SMTP_ENABLED", True)
    monkeypatch.setattr(email_service, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(email_service, "SMTP_USER", "noreply@paperplane.qd.je")
    monkeypatch.setattr(email_service, "SMTP_PASSWORD", "secret")
    monkeypatch.setattr(email_service, "SMTP_FROM_EMAIL", "noreply@paperplane.qd.je")
    with patch("email_service.smtplib.SMTP", DummySMTP):
        assert email_service._send_smtp("user@example.com", "Code", "<p>hi</p>", "hi") is True
    assert sent_raw and "Message-ID:" in sent_raw[0] and "Date:" in sent_raw[0] and "X-Entity-Ref-ID:" in sent_raw[0]


def test_id542_and_b2_compliance_routes_redirects_sitemap_and_self_account_deletion(tmp_path, monkeypatch):
    test_db = tmp_path / "test_id542.db"
    monkeypatch.setattr(persistence, "DATABASE", test_db)
    monkeypatch.setattr(server, "JOBS", tmp_path / "jobs")
    (tmp_path / "jobs").mkdir(parents=True, exist_ok=True)
    persistence.init_db()

    client = TestClient(server.app)
    compliance_routes = (
        "/privacy", "/terms", "/refund", "/contact",
        "/cookies", "/data-deletion", "/dmca", "/accessibility", "/grievance",
    )
    for route in compliance_routes:
        resp = client.get(route)
        assert resp.status_code == 200, route
        lowered = resp.text.lower()
        assert "draft —" not in lowered
        assert "owner review required" not in lowered
        assert "the owner must confirm" not in lowered
        assert "owner confirms mailbox" not in lowered

    for alias, target in (("/gdpr", "/privacy#gdpr-rights"), ("/disclaimer", "/terms#service-disclaimer")):
        r = client.get(alias, follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == target

    sitemap_root = ET.fromstring(client.get("/sitemap.xml").text)
    loc_paths = {elem.text.split("://", 1)[-1].split("/", 1)[-1] for elem in sitemap_root.iter() if elem.tag.endswith("loc") and elem.text}
    for slug in ("cookies", "data-deletion", "dmca", "accessibility", "grievance"):
        assert slug in loc_paths

    home_html = client.get("/").text
    for footer_href in ("/cookies", "/data-deletion", "/dmca", "/accessibility", "/grievance"):
        assert f'href="{footer_href}"' in home_html
    assert 'id="cookie-consent-banner"' in home_html
    assert 'id="settings-delete-account-btn"' in home_html

    # Guest DELETE rejected cleanly
    assert client.delete("/api/auth/account").status_code == 401

    email = "self-delete@example.com"
    uid = persistence.create_user(email, "StrongPass!987")
    job_id, _ = persistence.create_job("compress", uid, 3600)
    job_dir = tmp_path / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "sample.pdf").write_bytes(b"%PDF-1.4\n")
    persistence.update_job(job_id, status="completed")
    session = persistence.create_session_for_user(uid)
    client.cookies.set("paperplane_token", session["token"], path="/")

    bad_confirm = client.request("DELETE", "/api/auth/account", json={"confirm_email": "wrong@example.com", "password": "StrongPass!987"})
    assert bad_confirm.status_code == 400

    # Password/OTP required for deletion (ID 571)
    missing_secret = client.request("DELETE", "/api/auth/account", json={"confirm_email": email})
    assert missing_secret.status_code == 400

    bad_pw = client.request("DELETE", "/api/auth/account", json={"confirm_email": email, "password": "WrongPassword"})
    assert bad_pw.status_code == 403

    ok_del = client.request("DELETE", "/api/auth/account", json={"confirm_email": email, "password": "StrongPass!987"})
    assert ok_del.status_code == 200
    assert ok_del.json()["status"] == "deleted"
    assert persistence.get_user(uid) is None
    assert not job_dir.exists()
    me_after = client.get("/api/auth/me")
    assert me_after.status_code == 200 and me_after.json()["authenticated"] is False


def test_id478_id530_id539_id541_backend_pipelines(tmp_path, monkeypatch):
    pdf_path = _make_sample_pdf(tmp_path / "21-r23-sample_notes.pdf", pages=3)

    # ID 478 server output naming cleanup
    assert server._studio_output_name("0000111122223333_notes_input.pdf", "translated_es") == "notes_input_translated_es.pdf"
    assert "translated_{target_language}" in (ROOT / "server.py").read_text(encoding="utf-8")
    assert 'filename="translated_' not in (ROOT / "server.py").read_text(encoding="utf-8")

    # ID 530 PDF/A-1b (default) and PDF/A-2b conformance pass-through & validation
    gs_cmds: list[list[str]] = []
    fake_def = tmp_path / "PDFA_def.ps"
    fake_def.write_text("/ICCProfile (srgb.icc) def\n", encoding="latin-1")
    fake_icc = tmp_path / "srgb.icc"
    fake_icc.write_bytes(b"\x00" * 64)

    def _fake_glob(self_path, pattern):
        return [fake_def] if "PDFA_def" in pattern else []

    def _fake_gs_run(cmd, **_kw):
        gs_cmds.append(list(cmd))
        out_arg = next(arg[len("-sOutputFile="):] for arg in cmd if str(arg).startswith("-sOutputFile="))
        part = "2" if "-dPDFA=2" in cmd else "1"
        with fitz.open(str(pdf_path)) as d:
            cat = d.pdf_catalog()
            icc_xref = d.get_new_xref()
            d.update_object(icc_xref, "<< /N 3 >>")
            intent_xref = d.get_new_xref()
            d.update_object(intent_xref, f"<< /Type /OutputIntent /S /GTS_PDFA1 /DestOutputProfile {icc_xref} 0 R >>")
            d.xref_set_key(cat, "OutputIntents", f"[{intent_xref} 0 R]")
            d.set_xml_metadata(
                f'<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/" pdfaid:part="{part}" pdfaid:conformance="B"/></rdf:RDF></x:xmpmeta>'
            )
            d.save(out_arg)

    if not converters.shutil.which("gs"):
        monkeypatch.setattr(converters.shutil, "which", lambda name: "/usr/bin/gs" if name == "gs" else None)
        monkeypatch.setattr(converters, "_find_srgb_icc_profile", lambda: fake_icc)
        monkeypatch.setattr(converters.Path, "exists", lambda self: True if "ghostscript" in str(self) else Path.__dict__.get("_orig_exists", os.path.exists)(self))
        monkeypatch.setattr(converters.Path, "glob", _fake_glob)
        monkeypatch.setattr(converters.subprocess, "run", _fake_gs_run)

    out_1b = converters.pdf_to_pdfa(pdf_path, tmp_path / "out_1b.pdf", conformance="1b")
    out_2b = converters.pdf_to_pdfa(pdf_path, tmp_path / "out_2b.pdf", conformance="2b")
    if gs_cmds:
        assert "-dPDFA=1" in gs_cmds[0] and "-dPDFA=2" in gs_cmds[1]
    with fitz.open(str(out_1b)) as doc1:
        xml1 = doc1.get_xml_metadata() or ""
        assert "pdfaid:part='1'" in xml1 or 'pdfaid:part="1"' in xml1
    with fitz.open(str(out_2b)) as doc2:
        xml2 = doc2.get_xml_metadata() or ""
        assert "pdfaid:part='2'" in xml2 or 'pdfaid:part="2"' in xml2

    # ID 539 Digital Sign -> immediate Verify in Python backend
    signed_out = tmp_path / "signed_immediately.pdf"
    cert_pem, key_pem = security_forms_engine.generate_test_certificate("QA Auditor")
    security_forms_engine.sign_pdf_digitally(
        pdf_path, signed_out,
        cert_pem, key_pem,
        reason="v36 Verification",
        location="New Delhi",
    )
    verify = security_forms_engine.verify_pdf_signatures(signed_out)
    assert verify["is_signed"] is True and verify["overall_status"] == "VALID"

    # ID 541 OMP_THREAD_LIMIT & scaled Tool Desk OCR timeout present
    conv_src = (ROOT / "converters.py").read_text(encoding="utf-8")
    srv_src = (ROOT / "server.py").read_text(encoding="utf-8")
    assert 'os.environ.setdefault("OMP_THREAD_LIMIT", "1")' in conv_src
    assert "ocr_page_total" in srv_src


def test_v36_frontend_contracts_and_asset_sync():
    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    editor_js = (ROOT / "web" / "assets" / "editor.js").read_text(encoding="utf-8")
    sec_js = (ROOT / "web" / "assets" / "security_forms.js").read_text(encoding="utf-8")
    opt_js = (ROOT / "web" / "assets" / "optimization_engine.js").read_text(encoding="utf-8")
    org_js = (ROOT / "web" / "assets" / "page_organizer.js").read_text(encoding="utf-8")
    worker_js = (ROOT / "web" / "assets" / "local_pdf_worker.js").read_text(encoding="utf-8")
    runtime_js = (ROOT / "web" / "assets" / "pdf_runtime.js").read_text(encoding="utf-8")
    styles_css = (ROOT / "web" / "assets" / "styles.css").read_text(encoding="utf-8")
    index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    sw_js = (ROOT / "web" / "assets" / "service-worker.js").read_text(encoding="utf-8")

    # ID 531 double period fix
    assert "cleanErrMsg" in opt_js
    # ID 538 Studio OCR passes selected pages
    assert "getSelectedSorted" in org_js and "getSelectedArray" in org_js
    assert "orgState?.getSelectedSorted" in opt_js and "orgState.getSelectedArray" in opt_js
    # ID 537 + ID 536 Studio export clears unsaved state & clearPage redraws/clears
    assert "clearPaperplaneStudioUnsavedState" in editor_js and "clearPaperplaneStudioUnsavedState" in app_js
    assert "window.confirmAction" in app_js and "editor.js" in index_html
    # ID 539 Signature Verify receives newFile directly & awaited
    assert "await this.verifyDocumentSignatures(newFile);" in sec_js
    # ID 492 Sanitize always prompts & downloads + reveals report
    assert "Sanitize \"${target.name}\"?" in sec_js and "downloadBlob(blob, sanitizedName);" in sec_js
    # ID 540 Upgrade modal dismisses toasts & stacks above toasts
    assert "document.querySelectorAll('.toast-notice').forEach(el => el.remove())" in app_js
    assert "#upgrade-modal.modal-backdrop {\n  z-index: 3600 !important;" in styles_css
    # ID 544 Form checkbox / radio / dropdown instanceof + uppercase badges
    assert "instanceof PDFLib.PDFCheckBox" in app_js and "typeLabel = 'CHECKBOX'" in app_js
    # ID 530 PDF/A conformance values & default
    assert "{ value: '1b', label: 'PDF/A-1b (Archival standard)' }" in app_js
    # ID 524 Scroll progress card into view
    assert "card.scrollIntoView?.({ behavior: 'smooth', block: 'center' })" in app_js
    # ID 478 / ID 568 photo & worker output filenames
    assert "_compress${fmt.ext}" in app_js and "_resize${fmt.ext}" in app_js and "_merged.jpg" in app_js
    assert "outputFilenameFromSource" in worker_js
    # ID 374 full thumb-card drag + Undo shortcut
    assert "findHitThumbCard" in app_js and "triggerPaperplaneStudioPageUndo" in editor_js
    # ID 534 /developers 390px workbench wrapping
    assert ".api-docs-tabs {" in styles_css and ".api-code-workbench-header {\n  display: flex;\n  flex-wrap: wrap;" in styles_css

    # Synchronized cache-busting versions
    assert 'href="/assets/styles.css?v=112"' in index_html
    assert 'src="/assets/app.js?v=265"' in index_html
    assert 'src="/assets/conversion_engine.js?v=5.2.5"' in index_html
    assert 'src="/assets/editor.js?v=24"' in index_html
    assert 'src="/assets/page_organizer.js?v=31"' in index_html
    assert 'src="/assets/optimization_engine.js?v=4.3.0"' in index_html
    assert 'src="/assets/security_forms.js?v=6.3.0"' in index_html
    assert 'src="/assets/pdf_runtime.js?v=33"' in index_html
    assert "local_pdf_worker.js?v=37" in runtime_js
    assert "const CACHE_NAME = 'paperplane-shell-v269';" in sw_js
    assert "'/assets/app.js?v=265'" in sw_js
    assert "'/assets/conversion_engine.js?v=5.2.5'" in sw_js
    assert "'/assets/local_pdf_worker.js?v=37'" in sw_js


def test_forensic_pdfa_capability_and_copy_truthfulness(monkeypatch, tmp_path):
    """Deep-audit fixes: Studio PDF/A capability, honest sandbox copy, watermark copy, and SPA headings."""
    monkeypatch.setattr(persistence, "DATABASE", tmp_path / "forensic.db")
    monkeypatch.setattr(server, "JOBS", tmp_path / "jobs")
    persistence.init_db()
    conv_js = (ROOT / "web" / "assets" / "conversion_engine.js").read_text(encoding="utf-8")
    index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    app_js = (ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    srv_py = (ROOT / "server.py").read_text(encoding="utf-8")

    # 1. PDF/A Studio capability dynamically tracks Ghostscript presence
    monkeypatch.setattr(converters, "pdfa_dependency_issue", lambda: "PDF/A conversion is unavailable because Ghostscript is not installed.")
    caps_missing = TestClient(server.app).get("/api/studio/conversions/capabilities").json()
    assert caps_missing["engines"]["ghostscript"]["available"] is False
    assert caps_missing["conversions"]["pdf_to_pdfa"]["status"] == "UNAVAILABLE"
    assert "Ghostscript" in caps_missing["conversions"]["pdf_to_pdfa"]["reason"]

    monkeypatch.setattr(converters, "pdfa_dependency_issue", lambda: None)
    caps_ok = TestClient(server.app).get("/api/studio/conversions/capabilities").json()
    assert caps_ok["engines"]["ghostscript"]["available"] is True
    assert caps_ok["conversions"]["pdf_to_pdfa"]["status"] == "FULL"

    # 2. Honest developer sandbox & non-PNG/JPEG watermark copy
    assert "API SANDBOX QUOTA" in index_html
    assert "FREE SANDBOX TIER" not in index_html
    assert "Non-PNG/JPEG image watermarks" in index_html
    assert "Non-PNG/JPEG image watermarks" in srv_py
    assert "ai_daily_limit: 5" not in app_js

    # 3. File size error speaks accurately for paid API sandbox users
    uid = persistence.create_user("dev_copy@example.com", "StrongPass!234")
    persistence.set_user_tier(uid, "cyber_cafe", status="active")
    ok, err, _usage = persistence.check_and_consume_developer_quota(uid, file_size_bytes=12 * 1024 * 1024)
    assert ok is False
    assert "developer api sandbox limit of 10 mb" in (err or "").lower()

    # 4. Studio conversion icon & SPA heading synchronization contracts
    assert "['md', 'txt']" not in conv_js
    assert "else if (ext === 'md' || ext === 'markdown') iconEl.textContent = 'MD';" in conv_js
    assert "else if (['doc', 'docx'].includes(ext)) iconEl.textContent = 'DOC';" in conv_js
    assert 'id="ai-page-heading"' in index_html
    assert 'id="legal-page-title"' in index_html
    assert "const activeHeadings = [" in app_js


def test_id525_deploy_script_blocks_dirty_tree_on_live_run(monkeypatch):
    monkeypatch.setattr(deploy_production.subprocess, "check_output", lambda cmd, **_kw: " M server.py\n" if "status" in cmd else "abc1234\n")
    advisory = deploy_production.validate_git_cleanliness(dry_run=True)
    assert "dry-run notice" in advisory.lower()
    with pytest.raises(deploy_production.DeploymentError, match="non-clean git state"):
        deploy_production.validate_git_cleanliness(dry_run=False)


def test_job_progress_monotonic_across_run_job_and_status_polls(monkeypatch, tmp_path):
    """Polling /api/jobs/{id} must never regress from initial run_job progress to ai_engine 15%."""
    monkeypatch.setattr(persistence, "DATABASE", tmp_path / "mono_progress.db")
    monkeypatch.setattr(server, "JOBS", tmp_path / "jobs")
    persistence.init_db()

    source = _make_sample_pdf(tmp_path / "mono_src.pdf", pages=2)
    observed: list[int] = []
    job_id, guest_tok = persistence.create_job("translate", None, 3600, guest_token="tok-mono-123")
    (server.JOBS / job_id).mkdir(parents=True, exist_ok=True)
    client = TestClient(server.app)

    def _poll() -> int:
        r = client.get(f"/api/jobs/{job_id}", headers={"X-Guest-Token": guest_tok})
        assert r.status_code == 200
        return int(r.json()["progress"])

    def _fake_translate(_src, output, *, target_lang="es", report=None, progress_callback=None):
        observed.append(_poll())
        for pct in (15, 10, 55):
            if progress_callback:
                progress_callback(pct, f"step {pct}")
            observed.append(_poll())
        Path(output).write_bytes(source.read_bytes())
        if isinstance(report, dict):
            report["translation_status"] = "completed"
            report["translated_fraction"] = 1.0
            report["translated_block_fraction"] = 1.0
        return Path(output)

    monkeypatch.setattr(ai_engine, "translate_pdf_layout", _fake_translate)
    server.run_job(job_id, "translate", [source], {"target_language": "es"}, None)
    observed.append(_poll())

    assert observed == [12, 15, 15, 55, 100]
    assert observed == sorted(observed)

    # Also verify job_status never dips below DB progress if file progress lags
    job_id2, guest_tok2 = persistence.create_job("summarize", None, 3600, guest_token="tok-mono-456")
    persistence.update_job(job_id2, status="processing", progress=25)
    j2_dir = server.JOBS / job_id2
    j2_dir.mkdir(parents=True, exist_ok=True)
    (j2_dir / ".job-progress.json").write_text(json.dumps({"progress": 15, "message": "early"}), encoding="utf-8")
    r2 = client.get(f"/api/jobs/{job_id2}", headers={"X-Guest-Token": guest_tok2})
    assert r2.status_code == 200 and r2.json()["progress"] == 25


def test_long_summarize_retries_transient_final_synthesis_timeout(monkeypatch, tmp_path):
    """Multi-section Executive Brief retries a transient final-synthesis timeout instead of dropping AI sections."""
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "configured-test-key")
    monkeypatch.setattr(ai_engine, "_runtime_ai_config", lambda: {
        "provider": "openai_compatible",
        "base_url": "https://provider.example/v1",
        "model": "gpt-test",
        "api_key": "configured-test-key",
        "fallback": None,
    })
    monkeypatch.setattr(ai_engine.time, "sleep", lambda *_a, **_kw: None)

    pdf_25p = _make_sample_pdf(tmp_path / "long_brief_25p.pdf", pages=25)
    synthesis_timeouts: list[float] = []
    synthesis_attempts = 0

    def fake_call_llm(system, user, timeout_seconds=None, max_attempts=2, **kwargs):
        nonlocal synthesis_attempts
        if "Synthesize these page-grounded section notes" in user:
            synthesis_timeouts.append(float(timeout_seconds))
            synthesis_attempts += 1
            if synthesis_attempts == 1:
                raise RuntimeError("AI provider timed out (network timeout or connection error)")
            return "### Executive Summary\n\nUnified AI synthesis compiled cleanly [Pages 1-25]."
        return "- Section point [Page 1]."

    monkeypatch.setattr(ai_engine, "call_llm", fake_call_llm)
    brief = ai_engine.summarize_pdf(pdf_25p)
    assert synthesis_attempts == 2
    assert all(1 <= t <= ai_engine.SUMMARY_CALL_TIMEOUT_SECONDS for t in synthesis_timeouts)
    assert "Offline Analysis" not in brief
    assert "Unified AI synthesis compiled cleanly" in brief

    # Even if both final compilation calls time out after all sections succeeded with AI, compile AI sections directly
    def fake_all_synth_timeout(system, user, timeout_seconds=None, max_attempts=2, **kwargs):
        if "Synthesize these page-grounded" in user:
            raise RuntimeError("AI provider timed out (network timeout or connection error)")
        return "- Synthesized section takeaway [Page 1]."

    monkeypatch.setattr(ai_engine, "call_llm", fake_all_synth_timeout)
    degraded_brief = ai_engine.summarize_pdf(pdf_25p)
    assert "Offline Analysis" not in degraded_brief
    assert "Synthesized section takeaway" in degraded_brief
