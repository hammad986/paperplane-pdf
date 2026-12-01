import json
import time
from pathlib import Path

import fitz
import pytest
from fastapi.testclient import TestClient

import ai_engine
import converters
import server


ROOT = Path(__file__).resolve().parents[1]


def _make_pdf(path: Path, pages: int = 3, *, prefix: str = "Paperplane v35") -> Path:
    with fitz.open() as doc:
        for page_num in range(1, pages + 1):
            page = doc.new_page()
            page.insert_text((72, 72), f"{prefix} Section {page_num}", fontsize=12)
            page.insert_text((72, 108), f"Unique details for page {page_num} revenue and operations.", fontsize=11)
        doc.save(str(path), deflate=True)
    return path


def test_id2_summarize_pdf_uses_full_single_call_timeout_and_monotonic_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "configured-test-key")
    monkeypatch.setattr(ai_engine, "_runtime_ai_config", lambda: {
        "provider": "openai_compatible",
        "base_url": "https://provider.example/v1",
        "model": "gpt-test",
        "api_key": "configured-test-key",
        "fallback": None,
    })

    calls: list[tuple[int, float]] = []

    def fake_call_llm(system, user, timeout_seconds=None, max_attempts=2, **kwargs):
        calls.append((int(max_attempts), float(timeout_seconds)))
        return "## Executive Overview\n- Synthesized summary from live upstream call."

    monkeypatch.setattr(ai_engine, "call_llm", fake_call_llm)
    pdf_4p = _make_pdf(tmp_path / "brief_4p.pdf", pages=4)
    progress: list[int] = []
    summary_text = ai_engine.summarize_pdf(pdf_4p, progress_callback=lambda pct, _msg: progress.append(int(pct)))

    assert "Synthesized summary from live upstream call" in summary_text
    assert calls and calls[0][0] == 1
    assert calls[0][1] == ai_engine.SUMMARY_CALL_TIMEOUT_SECONDS
    assert progress and progress[0] >= 15
    assert progress == sorted(progress)

    # Fast 429 gets one clean retry while slow calls do not get sub-divided upfront
    attempts: list[int] = []

    def flaky_429_then_ok(system, user, timeout_seconds=None, max_attempts=2, **kwargs):
        attempts.append(max_attempts)
        if len(attempts) == 1:
            raise RuntimeError("AI service returned HTTP 429 rate limit")
        return "Recovered after single transient 429."

    monkeypatch.setattr(ai_engine, "call_llm", flaky_429_then_ok)
    monkeypatch.setattr(time, "sleep", lambda *_a, **_kw: None)
    text = ai_engine._call_llm_single_with_fast_retry("sys", "usr", timeout_seconds=30.0)
    assert attempts == [1, 1]
    assert "Recovered after single transient 429" in text

    # Bluesminds/Nemotron requests disable excessive reasoning thinking tokens and strip safely on HTTP 400 fallback
    seen_payloads: list[dict] = []

    class _FakeResp:
        status = 200

        def __init__(self, body_dict: dict):
            self._raw = json.dumps(body_dict).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return self._raw

    def _fake_open_with_fallback(request, timeout=10):
        req_payload = json.loads(request.data.decode("utf-8"))
        seen_payloads.append(req_payload)
        if len(seen_payloads) == 1:
            import urllib.error

            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)
        return _FakeResp({"choices": [{"message": {"content": "Summary ok"}}]})

    monkeypatch.setattr(ai_engine, "_open_ai_request", _fake_open_with_fallback)
    out = ai_engine._provider_request(
        "sys",
        "usr",
        {
            "provider": "bluesminds",
            "model": "nvidia/nemotron-3.5-lightning-30b-a3b",
            "api_key": "k",
            "base_url": "https://provider.example/v1",
        },
        timeout_seconds=15.0,
        max_attempts=1,
    )
    assert out == "Summary ok"
    assert seen_payloads[0].get("chat_template_kwargs") == {"enable_thinking": False}
    assert "chat_template_kwargs" not in seen_payloads[1]


def test_id1_id532_translation_parser_salvages_reasoning_and_partial_json_and_recovers_many_blocks(tmp_path, monkeypatch):
    # Reasoning tags, surrounding prose, and mid-JSON truncation are safely salvaged.
    with_think = '<think>Analyzing layout blocks...\n{"noise": 1}</think>\nSure, here is the JSON:\n{"translations": [{"id": 0, "text": "Hola"}, {"id": 1, "text": "Mundo"}]}'
    assert ai_engine._parse_translation_batch(with_think, [0, 1]) == {0: "Hola", 1: "Mundo"}

    truncated = '```json\n{"translations": [{"id": 0, "text": "Uno"}, {"id": 1, "text": "Dos"}, {"id": 2, "text": "Incompl'
    assert ai_engine._parse_translation_batch(truncated, [0, 1, 2]) == {0: "Uno", 1: "Dos"}

    flat_truncated = '{"0": "Alpha", "1": "Beta", "2": "Cut'
    assert ai_engine._parse_translation_batch(flat_truncated, [0, 1, 2]) == {0: "Alpha", 1: "Beta"}

    # Recovery must exceed the old 32-request cap and recover all segments across large docs.
    source = tmp_path / "many_segments.pdf"
    output = tmp_path / "many_segments_es.pdf"
    with fitz.open() as doc:
        for p in range(10):
            page = doc.new_page()
            for row in range(6):
                page.insert_text((60, 60 + row * 40), f"Page {p + 1} row {row + 1} distinct clause.")
        doc.save(source)

    monkeypatch.setattr(ai_engine, "TRANSLATION_BATCH_SIZE", 16)
    seen_batches: list[list[int]] = []

    def fail_initial_batches_then_translate(batch, *_args, **_kwargs):
        seen_batches.append([bid for bid, _ in batch])
        if len(batch) > 5:
            raise RuntimeError("Simulated upstream batch timeout")
        return {bid: f"ES_{bid}" for bid, _ in batch}

    monkeypatch.setattr(ai_engine, "_translate_text_batch", fail_initial_batches_then_translate)
    report: dict = {}
    progress_vals: list[int] = []
    ai_engine.translate_pdf_layout(
        source,
        output,
        target_lang="es",
        report=report,
        progress_callback=lambda pct, _msg: progress_vals.append(int(pct)),
    )

    assert output.exists()
    assert report["blocks_translated"] == 60
    assert report["translated_segment_fraction"] == 1.0
    assert any(pct >= 90 for pct in progress_vals)


def test_id528_reset_password_ssr_hides_form_when_no_token():
    client = TestClient(server.app)

    bare = client.get("/reset-password")
    assert bare.status_code == 200
    assert '<h1 id="reset-password-title">Reset Account Password</h1>' in bare.text
    assert 'id="reset-password-modal"' in bare.text
    assert '<form id="reset-password-form" hidden>' in bare.text
    assert 'id="reset-password-missing-token" hidden' not in bare.text
    assert 'id="reset-password-missing-token"' in bare.text

    with_tok = client.get("/reset-password?reset_token=valid_tok_123")
    assert with_tok.status_code == 200
    assert '<form id="reset-password-form">' in with_tok.text
    assert 'id="reset-password-missing-token" hidden' in with_tok.text


def test_id527_reorder_pdf_pages_fast_and_preserves_target_order(tmp_path):
    pdf_20 = _make_pdf(tmp_path / "twenty.pdf", pages=20, prefix="OrderCheck")
    out_20 = tmp_path / "twenty_reordered.pdf"
    new_order = [1, 0, *range(2, 20)]

    t0 = time.monotonic()
    converters.reorder_pdf_pages(pdf_20, out_20, new_order)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0
    with fitz.open(out_20) as doc:
        assert doc.page_count == 20
        assert "OrderCheck Section 2" in doc[0].get_text()
        assert "OrderCheck Section 1" in doc[1].get_text()


def test_v35_frontend_and_asset_sync_contracts():
    app_js = (ROOT / "web/assets/app.js").read_text(encoding="utf-8")
    organizer_js = (ROOT / "web/assets/page_organizer.js").read_text(encoding="utf-8")
    styles_css = (ROOT / "web/assets/styles.css").read_text(encoding="utf-8")
    index_html = (ROOT / "web/index.html").read_text(encoding="utf-8")
    sw_js = (ROOT / "web/assets/service-worker.js").read_text(encoding="utf-8")

    # ID 526 XHR upload stall watchdog + trickle cap + chunked fallback + quota dedupe
    assert "uploadStallTimeoutMs" in app_js
    assert "uploadMaxDurationMs" in app_js
    assert "lastStallResetBytes" in app_js
    assert "netErr?.uploadStalled" in app_js
    assert "retryOnStall: false" in app_js
    assert "canFallbackChunked" in app_js
    assert "_recentQuotaCheck" in app_js

    # ID 533 Fill PDF form schema inspector
    assert "prefillFormFieldsPanel" in app_js
    assert "forms-detected-panel" in app_js
    assert "forms-detected-fields" in app_js

    # ID 478 Browser markdown/word action suffixes
    assert "'_markdown.md'" in app_js
    assert "'_word.docx'" in app_js

    # ID 528 Reset password client token gating
    assert "if (resetForm) resetForm.hidden = true;" in app_js
    assert "reset-request-link-btn" in app_js and "reset-request-link-btn" in index_html

    # ID 374 / 451 / 527 Studio drag, unsaved confirm, and visible error toast
    assert "type === 'error' || type === 'warning'" in app_js
    assert "elementsFromPoint" in organizer_js
    assert "_suppressCardClickUntil" in organizer_js
    assert "This document has ${noun}. Reordering pages will rewrite page numbers" in organizer_js
    assert "Could not reorder pages. Try again." in organizer_js

    # ID 534 /developers 390px code wrapping
    assert ".api-docs-full-content .api-code-block code { display: block; max-width: 100%; white-space: pre-wrap;" in styles_css

    # Asset cache sync
    assert 'href="/assets/styles.css?v=108"' in index_html
    assert 'src="/assets/app.js?v=261"' in index_html
    assert 'src="/assets/page_organizer.js?v=30"' in index_html
    assert "const CACHE_NAME = 'paperplane-shell-v264';" in sw_js


def test_id2_summarize_pdf_retries_429_sections_and_recovers_live_synthesis(tmp_path, monkeypatch):
    pdf_30p = _make_pdf(tmp_path / "brief_30p.pdf", pages=30, prefix="RateRecover")
    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "configured-test-key")
    monkeypatch.setattr(ai_engine.time, "sleep", lambda *_a, **_kw: None)

    seen_prompts: dict[str, int] = {}

    def transient_429_on_section2(_system, prompt, timeout_seconds=None, max_attempts=2, **_kwargs):
        if prompt.startswith("DOCUMENT SECTION, pages 13-24:"):
            seen_prompts["s2"] = seen_prompts.get("s2", 0) + 1
            if seen_prompts["s2"] == 1:
                raise RuntimeError("AI service returned HTTP 429 rate limit")
        if prompt.startswith("Synthesize these page-grounded"):
            return "Executive Overview [Page 1] [Page 24] [Page 30]."
        return "Section summary [Page 1] [Page 24] [Page 30]."

    monkeypatch.setattr(ai_engine, "call_llm", transient_429_on_section2)
    summary = ai_engine.summarize_pdf(pdf_30p)

    assert "Offline Analysis" not in summary
    assert "Executive Overview" in summary
    assert seen_prompts.get("s2") == 2


def test_id1_translate_stops_sequential_repair_immediately_on_budget_timeout(tmp_path, monkeypatch):
    source = tmp_path / "timeout_stop.pdf"
    output = tmp_path / "timeout_stop_es.pdf"
    _make_pdf(source, pages=2, prefix="BudgetStop")

    monkeypatch.setattr(ai_engine, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(ai_engine, "_current_bluesminds_api_key", lambda: "configured-test-key")
    monkeypatch.setattr(ai_engine, "TRANSLATION_BATCH_SIZE", 4)
    monkeypatch.setattr(ai_engine.time, "sleep", lambda *_a, **_kw: None)

    repair_calls = {"count": 0}

    def initial_429_then_timeout(batch, *_args, **_kwargs):
        if len(batch) >= 2:
            raise RuntimeError("Translation provider failed (upstream HTTP 429).")
        repair_calls["count"] += 1
        raise RuntimeError("Translation provider failed (network timeout or connection error).")

    monkeypatch.setattr(ai_engine, "_translate_text_batch", initial_429_then_timeout)
    with pytest.raises(RuntimeError):
        ai_engine.translate_pdf_layout(source, output, target_lang="es", report={})

    assert repair_calls["count"] <= 2
