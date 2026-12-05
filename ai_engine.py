from __future__ import annotations

from contextlib import contextmanager
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local fallback
    fcntl = None
import gc
import io
import inspect
from html import escape
import json
import math
import os
import re
import tempfile
import time
import datetime as dt
from email.utils import parsedate_to_datetime
import urllib.request
import urllib.error
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import threading
from pathlib import Path
from typing import Any, Iterator
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as reportlab_canvas
from pypdf import PdfReader, PdfWriter

logger = logging.getLogger("paperplane")

_AI_PROVIDER_STATUS_LOCK = threading.Lock()
_AI_PROVIDER_STATUS: dict[str, Any] = {
    "last_request_at": None,
    "last_status": "not_checked",
    "last_provider": None,
    "fallback_active": False,
    "last_failure": None,
}


def _record_ai_provider_status(
    status: str,
    provider: str | None,
    *,
    fallback_active: bool = False,
    failure: str | None = None,
) -> None:
    """Keep a process-local, credential-free snapshot for the admin health panel."""
    safe_statuses = {"available", "rate_limited", "unavailable", "invalid_response"}
    safe_status = status if status in safe_statuses else "unavailable"
    with _AI_PROVIDER_STATUS_LOCK:
        previous = tuple(_AI_PROVIDER_STATUS.get(key) for key in (
            "last_status", "last_provider", "fallback_active", "last_failure",
        ))
        _AI_PROVIDER_STATUS.update({
            "last_request_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "last_status": safe_status,
            "last_provider": (str(provider or "")[:40] or None),
            "fallback_active": bool(fallback_active),
            "last_failure": failure if failure in {"rate_limit", "network", "invalid_response", "provider_error"} else None,
        })
        snapshot = dict(_AI_PROVIDER_STATUS)
        current = tuple(snapshot.get(key) for key in (
            "last_status", "last_provider", "fallback_active", "last_failure",
        ))
    if current == previous:
        return
    try:
        import persistence
        persistence.set_ai_provider_health_status(snapshot)
    except Exception as error:
        logger.debug("Could not persist sanitized AI provider health: %s", type(error).__name__)


def _get_ai_provider_status() -> dict[str, Any]:
    try:
        import persistence
        persisted = persistence.get_ai_provider_health_status()
        if persisted:
            return persisted
    except Exception as error:
        logger.debug("Could not read persisted AI provider health: %s", type(error).__name__)
    with _AI_PROVIDER_STATUS_LOCK:
        return dict(_AI_PROVIDER_STATUS)

import fitz  # PyMuPDF
from config import (
    GEMINI_API_KEY, OPENAI_API_KEY, GEMINI_MODEL, AI_PROVIDER,
    BLUESMINDS_API_KEY, BLUESMINDS_BASE_URL, BLUESMINDS_MODEL,
    BLUESMINDS_TIMEOUT_SECONDS, BLUESMINDS_MAX_OUTPUT_TOKENS, AI_KILL_SWITCH
)

# Keep the imported value for normal startup, but resolve the environment key
# at call time so a rotated/fresh Bluesminds key is honored without requiring
# a process restart. Tests and embedding applications can still override the
# module value explicitly.
_INITIAL_BLUESMINDS_API_KEY = BLUESMINDS_API_KEY
_INITIAL_AGENTROUTER_API_KEY = BLUESMINDS_API_KEY
AGENTROUTER_API_KEY = BLUESMINDS_API_KEY
AGENTROUTER_MODEL = BLUESMINDS_MODEL
AGENTROUTER_BASE_URL = BLUESMINDS_BASE_URL
AGENTROUTER_MAX_RETRIES = 0
AGENTROUTER_TIMEOUT_SECONDS = BLUESMINDS_TIMEOUT_SECONDS
AGENTROUTER_MAX_OUTPUT_TOKENS = BLUESMINDS_MAX_OUTPUT_TOKENS

TOKEN_PATTERN = re.compile(r"\b[a-zA-Z0-9_\-]{2,}\b")
TESSDATA_DIR = Path(__file__).parent / "tessdata"
CHAT_STOPWORDS = {
    "a", "an", "and", "are", "be", "can", "could", "do", "does", "for",
    "had", "has", "have", "how", "in", "is", "it", "me", "my", "of", "on",
    "or", "please", "that", "the", "this", "to", "was", "were", "what",
    "when", "where", "which", "who", "why", "with", "would", "you", "your",
}


def _current_bluesminds_api_key() -> str:
    try:
        import persistence
        creds = persistence.get_runtime_ai_credentials()
        if creds.get("api_key"):
            return creds["api_key"]
    except Exception:
        pass
    module_key = (BLUESMINDS_API_KEY or "").strip()
    if module_key != (_INITIAL_BLUESMINDS_API_KEY or "").strip():
        return module_key
    return os.getenv("BLUESMINDS_API_KEY", "").strip() or module_key


def _current_agentrouter_api_key() -> str:
    return _current_bluesminds_api_key()


_GENERIC_QUERY_STOPWORDS = frozenset({
    "about", "based", "between", "briefly", "clarify", "clearly", "compare",
    "comparing", "contents", "data", "details", "difference", "differences",
    "doc", "document", "documents", "elaborate", "everything", "explain",
    "explained", "explaining", "extract", "extracted", "extracting",
    "extraction", "fields", "file", "files", "highlights", "info",
    "information", "key", "mention", "mentioned", "mentions", "overview",
    "page", "pages", "pdf", "pdfs", "points", "said", "say", "says",
    "simply", "summarize", "summary", "tell", "tells", "text", "told",
    "using", "write", "written",
})

_NON_GENERAL_CHAT_MODELS = {
    "nvidia/ising-calibration-1.5-31b": "quantum-computing calibration VLM (not trained for general PDF chat/translation/summarization)",
    "nvidia/llama-3.1-nemotron-safety-guard-8b-v3": "content-safety JSON classifier (outputs safe/unsafe labels, not conversational answers)",
    "nvidia/llama-3.1-nemoguard-8b-topic-control": "topic-control guard classifier (not a general chat model)",
    "nvidia/nemotron-3.5-content-safety": "content-safety classifier (not a general chat model)",
    "nvidia/nemotron-3.5-embed-1b": "embedding model (does not generate chat completions)",
    "nvidia/nemotron-3.5-embed-8b": "embedding model (does not generate chat completions)",
}

_SESSION_KB_LOCK = threading.Lock()
_SESSION_DOCUMENT_KB: dict[str, dict[str, Any]] = {}
_SESSION_KB_TTL_SECONDS = 1800.0
_SESSION_KB_MAX_ENTRIES = 48


def is_non_general_chat_model(model: str | None) -> str | None:
    """Return reason string if model is a classifier/embedding/domain-only model unsuitable for general PDF chat."""
    clean = str(model or "").strip().lower()
    return _NON_GENERAL_CHAT_MODELS.get(clean)


def is_safety_classifier_output(text: str | None) -> bool:
    """Detect safety-guard JSON labels returned instead of a real PDF answer/translation."""
    raw = str(text or "").strip()
    if not raw or not (raw.startswith("{") and raw.endswith("}")):
        return False
    try:
        parsed = json.loads(raw)
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    keys = {str(k).strip().lower() for k in parsed.keys()}
    return bool(keys & {"user safety", "response safety", "safety categories", "unsafe categories"})


def store_session_document_kb(session_key: str, filename: str, page_count: int, chunks: list["DocumentChunk"], metadata: dict[str, str] | None = None) -> None:
    """Store ephemeral RAM-only extracted chunks for the active chat session (zero disk persistence)."""
    if not session_key or not chunks:
        return
    now = time.monotonic()
    with _SESSION_KB_LOCK:
        stale = [k for k, v in _SESSION_DOCUMENT_KB.items() if now - float(v.get("updated_at", 0.0)) > _SESSION_KB_TTL_SECONDS]
        for k in stale:
            _SESSION_DOCUMENT_KB.pop(k, None)
        while len(_SESSION_DOCUMENT_KB) >= _SESSION_KB_MAX_ENTRIES:
            oldest_key = min(_SESSION_DOCUMENT_KB, key=lambda k: float(_SESSION_DOCUMENT_KB[k].get("updated_at", 0.0)))
            _SESSION_DOCUMENT_KB.pop(oldest_key, None)
        _SESSION_DOCUMENT_KB[session_key] = {
            "filename": filename,
            "page_count": page_count,
            "chunks": list(chunks),
            "metadata": dict(metadata or {}),
            "updated_at": now,
        }


def get_session_document_kb(session_key: str) -> dict[str, Any] | None:
    if not session_key:
        return None
    now = time.monotonic()
    with _SESSION_KB_LOCK:
        entry = _SESSION_DOCUMENT_KB.get(session_key)
        if not entry:
            return None
        if now - float(entry.get("updated_at", 0.0)) > _SESSION_KB_TTL_SECONDS:
            _SESSION_DOCUMENT_KB.pop(session_key, None)
            return None
        entry["updated_at"] = now
        return dict(entry)


def clear_session_document_kb(session_key: str) -> None:
    if not session_key:
        return
    with _SESSION_KB_LOCK:
        _SESSION_DOCUMENT_KB.pop(session_key, None)


def is_broad_document_chat_query(question: str) -> bool:
    """Detect overview/explain/follow-up prompts that should inspect loaded document content."""
    if not question:
        return False
    return bool(re.search(
        r"\b(summar(?:y|ize|ise)|overview|key\s+(?:points|details|facts|info|information)|important information)\b"
        r"|\b(?:extract|list|pull|show|give\s+me|tell\s+me|outline|read)\b.*\b(?:key\s+(?:details|points|facts|info|information)|details|highlights|contents|everything|all\s+data|data|fields)\b"
        r"|\b(?:explain|describe)\s+(?:me\s+)?(?:this|it)\s*(?:clearly|simply|briefly|in\s+detail|again|please)?[?.!]*$"
        r"|\b(?:clarify|elaborate|break\s+(?:this|it)\s+down|walk\s+me\s+through)\s*(?:this|it)?\s*(?:clearly|simply|please)?[?.!]*$"
        r"|\b(?:about|describe|explain|read)\s+(?:this|the)\s+(?:pdf|document|file|resume|cv|invoice|report|notes?)\b"
        r"|\bwhat\s+(?:is|does)\s+(?:inside\s+)?(?:this|the|it)\s*(?:pdf|document|file|say|mean|about)?[?.!]*$"
        r"|\btell\s+me\s+(?:about|more\s+about)\s+(?:this|the|it)\b"
        r"|\bmore\s+details\b|\bgo\s+deeper\b|\bexpand\s+on\s+(?:this|that)\b",
        question,
        re.IGNORECASE,
    ))


def _tokenize(text: str) -> list[str]:
    """Tokenize searchable terms without discarding short identifiers or hyphens."""
    return [word.lower() for word in TOKEN_PATTERN.findall(text)]


def _content_tokens(text: str) -> set[str]:
    """Return query terms that carry meaning for grounded document matching."""
    return {token for token in _tokenize(text) if token not in CHAT_STOPWORDS}


def _substantive_query_tokens(question: str) -> set[str]:
    """Return non-generic content terms so 'PDF' or 'say' alone cannot match unrelated pages."""
    return {
        token for token in _content_tokens(question)
        if token not in _GENERIC_QUERY_STOPWORDS and len(token) > 1
    }


_PAGE_WORD_NUMBERS = {
    "one": 1, "first": 1, "1st": 1,
    "two": 2, "second": 2, "2nd": 2,
    "three": 3, "third": 3, "3rd": 3,
    "four": 4, "fourth": 4, "4th": 4,
    "five": 5, "fifth": 5, "5th": 5,
    "six": 6, "sixth": 6, "6th": 6,
    "seven": 7, "seventh": 7, "7th": 7,
    "eight": 8, "eighth": 8, "8th": 8,
    "nine": 9, "ninth": 9, "9th": 9,
    "ten": 10, "tenth": 10, "10th": 10,
    "eleven": 11, "eleventh": 11, "11th": 11,
    "twelve": 12, "twelfth": 12, "12th": 12,
    "thirteen": 13, "thirteenth": 13, "13th": 13,
    "fourteen": 14, "fourteenth": 14, "14th": 14,
    "fifteen": 15, "fifteenth": 15, "15th": 15,
    "sixteen": 16, "sixteenth": 16, "16th": 16,
    "seventeen": 17, "seventeenth": 17, "17th": 17,
    "eighteen": 18, "eighteenth": 18, "18th": 18,
    "nineteen": 19, "nineteenth": 19, "19th": 19,
    "twenty": 20, "twentieth": 20, "20th": 20,
}


def _requested_page_number(question: str) -> int | None:
    if not question:
        return None
    digit_match = re.search(r"\bpage\s+(\d+)\b", question, re.IGNORECASE)
    if digit_match:
        return int(digit_match.group(1))
    word_match = re.search(r"\bpage\s+(" + "|".join(_PAGE_WORD_NUMBERS) + r")\b", question, re.IGNORECASE)
    if word_match:
        return _PAGE_WORD_NUMBERS.get(word_match.group(1).lower())
    ord_match = re.search(r"\b(" + "|".join(_PAGE_WORD_NUMBERS) + r")\s+page\b", question, re.IGNORECASE)
    if ord_match:
        return _PAGE_WORD_NUMBERS.get(ord_match.group(1).lower())
    return None


def has_substantive_excerpt_match(question: str, excerpts_text: str) -> bool:
    """Confirm offline fallback excerpts actually answer substantive query terms."""
    if not question or not excerpts_text:
        return False
    if _requested_page_number(question) is not None:
        return True
    query_tokens = _substantive_query_tokens(question)
    if not query_tokens:
        return False
    body = excerpts_text
    excerpts_match = re.search(r"DOCUMENT EXCERPTS:\n(.*?)\n\nUSER QUESTION:", excerpts_text, re.DOTALL)
    if excerpts_match:
        body = excerpts_match.group(1)
    excerpt_tokens = _content_tokens(body)
    return bool(query_tokens & excerpt_tokens)



class DocumentChunk:
    def __init__(self, page_number: int, text: str, chunk_id: int):
        self.page_number = page_number
        self.text = text
        self.chunk_id = chunk_id
        self.tokens = self._tokenize(text)

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        return _tokenize(text)


class LightweightRAG:
    """Fast, dependency-light BM25 probabilistic keyword retrieval engine for PDF documents."""

    def __init__(self, chunks: list[DocumentChunk]):
        self.chunks = chunks
        self.doc_count = len(chunks)
        self.avg_doc_len = sum(len(c.tokens) for c in chunks) / max(1, self.doc_count)
        # Calculate document frequencies
        self.df: Counter[str] = Counter()
        for chunk in chunks:
            unique_tokens = set(chunk.tokens)
            for token in unique_tokens:
                self.df[token] += 1

    def search_scored(
        self,
        query: str,
        top_k: int = 4,
        min_score: float = 0.05,
    ) -> list[tuple[float, DocumentChunk]]:
        query_tokens = [token for token in _tokenize(query) if token not in CHAT_STOPWORDS]
        if not query_tokens:
            return []

        k1 = 1.5
        b = 0.75
        scores: list[tuple[float, DocumentChunk]] = []

        for chunk in self.chunks:
            score = 0.0
            doc_len = len(chunk.tokens)
            token_counts = Counter(chunk.tokens)

            for token in query_tokens:
                if token in self.df:
                    n_qi = self.df[token]
                    idf = math.log((self.doc_count - n_qi + 0.5) / (n_qi + 0.5) + 1.0)
                    f_qi = token_counts[token]
                    numerator = f_qi * (k1 + 1.0)
                    denominator = f_qi + k1 * (1.0 - b + b * (doc_len / max(1.0, self.avg_doc_len)))
                    score += idf * (numerator / max(0.001, denominator))

            if score >= min_score:
                scores.append((score, chunk))

        scores.sort(key=lambda item: item[0], reverse=True)
        return scores[:top_k]

    def search(self, query: str, top_k: int = 4, min_score: float = 0.05) -> list[DocumentChunk]:
        return [chunk for _, chunk in self.search_scored(query, top_k=top_k, min_score=min_score)]


def extract_chunks_from_pdf(pdf_path: Path, max_chars: int = 800) -> list[DocumentChunk]:
    doc = fitz.open(str(pdf_path))
    chunks: list[DocumentChunk] = []
    chunk_id = 0

    try:
        for page_idx, page in enumerate(doc, 1):
            text = page.get_text("text").strip()
            if not text:
                # Certificates and receipts are frequently image-only PDFs.
                # Use MuPDF's OCR text page when the native text layer is empty,
                # but keep the normal extraction path fast for digital PDFs.
                try:
                    if (TESSDATA_DIR / "eng.traineddata").exists():
                        ocr_text_page = page.get_textpage_ocr(
                            language="eng",
                            dpi=150,
                            full=True,
                            tessdata=str(TESSDATA_DIR),
                        )
                    else:
                        ocr_text_page = page.get_textpage_ocr()
                    text = ocr_text_page.extractText().strip()
                except Exception:
                    text = ""
            if not text:
                continue

            paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
            current_chunk = []
            current_len = 0

            for para in paragraphs:
                if current_len + len(para) > max_chars and current_chunk:
                    chunks.append(DocumentChunk(page_idx, "\n\n".join(current_chunk), chunk_id))
                    chunk_id += 1
                    current_chunk = [para]
                    current_len = len(para)
                else:
                    current_chunk.append(para)
                    current_len += len(para)

            if current_chunk:
                chunks.append(DocumentChunk(page_idx, "\n\n".join(current_chunk), chunk_id))
                chunk_id += 1
    finally:
        doc.close()

    return chunks


def _query_supporting_chunks(chunks: list[DocumentChunk], question: str) -> list[DocumentChunk]:
    """Find sparse lexical support when short-document retrieval falls back to full context."""
    query_tokens = _content_tokens(question)
    if not query_tokens:
        return []

    ranked: list[tuple[int, DocumentChunk]] = []
    for chunk in chunks:
        overlap = query_tokens & {token for token in chunk.tokens if token not in CHAT_STOPWORDS}
        if overlap:
            ranked.append((len(overlap), chunk))

    ranked.sort(key=lambda item: item[0], reverse=True)
    return [chunk for _, chunk in ranked]


def _select_broad_summary_chunks(chunks: list[DocumentChunk], max_pages: int = 12) -> list[DocumentChunk]:
    """Sample readable pages across the full document to keep broad answers bounded."""
    by_page: dict[int, DocumentChunk] = {}
    for chunk in chunks:
        by_page.setdefault(chunk.page_number, chunk)
    pages = sorted(by_page)
    if len(pages) <= max_pages:
        return [by_page[page] for page in pages]
    positions = {round(index * (len(pages) - 1) / (max_pages - 1)) for index in range(max_pages)}
    return [by_page[pages[index]] for index in sorted(positions)]


_KNOWN_CAPITALS = {
    "france": "paris",
    "germany": "berlin",
    "italy": "rome",
    "spain": "madrid",
    "japan": "tokyo",
    "india": "new delhi",
    "united kingdom": "london",
    "united states": "washington, d.c.",
    "australia": "canberra",
    "canada": "ottawa",
    "china": "beijing",
    "brazil": "brasilia",
    "mexico": "mexico city",
    "russia": "moscow",
    "south korea": "seoul",
    "north korea": "pyongyang",
    "argentina": "buenos aires",
    "egypt": "cairo",
    "turkey": "ankara",
    "türkiye": "ankara",
    "ireland": "dublin",
    "norway": "oslo",
    "sweden": "stockholm",
    "denmark": "copenhagen",
    "netherlands": "amsterdam",
    "belgium": "brussels",
    "switzerland": "bern",
    "poland": "warsaw",
    "portugal": "lisbon",
    "greece": "athens",
    "new zealand": "wellington",
    "nigeria": "abuja",
    "kenya": "nairobi",
    "south africa": "pretoria",
    "saudi arabia": "riyadh",
    "united arab emirates": "abu dhabi",
    "pakistan": "islamabad",
    "bangladesh": "dhaka",
    "nepal": "kathmandu",
    "thailand": "bangkok",
    "vietnam": "hanoi",
    "indonesia": "jakarta",
    "philippines": "manila",
    "malaysia": "kuala lumpur",
    "singapore": "singapore",
    "israel": "jerusalem",
    "iran": "tehran",
    "iraq": "baghdad",
    "afghanistan": "kabul",
    "ukraine": "kyiv",
    "czech republic": "prague",
    "czechia": "prague",
    "romania": "bucharest",
    "hungary": "budapest",
    "finland": "helsinki",
    "iceland": "reykjavik",
    "chile": "santiago",
    "peru": "lima",
    "colombia": "bogota",
    "venezuela": "caracas",
    "morocco": "rabat",
    "ethiopia": "addis ababa",
    "ghana": "accra",
    "cuba": "havana",
    "jamaica": "kingston",
    "luxembourg": "luxembourg",
}


def _pdf_metadata_facts(pdf_path: Path) -> tuple[int, dict[str, str]]:
    """Read only facts directly carried by the PDF container."""
    doc = fitz.open(str(pdf_path))
    try:
        return doc.page_count, {str(k): str(v or "").strip() for k, v in (doc.metadata or {}).items()}
    finally:
        doc.close()


def _pdf_first_page_title(pdf_path: Path) -> str | None:
    """Find a conservative title candidate from a prominent first-page heading."""
    try:
        with fitz.open(str(pdf_path)) as document:
            if not document.page_count:
                return None
            page = document[0]
            page_center = page.rect.width / 2
            boilerplate = re.compile(
                r"(?:provided proper attribution|hereby grants permission|all rights reserved|copyright|terms of use|license)",
                re.IGNORECASE,
            )
            candidates = []
            for block in page.get_text("dict").get("blocks", []):
                if block.get("type") != 0:
                    continue
                text = " ".join(
                    span.get("text", "") for line in block.get("lines", [])
                    for span in line.get("spans", [])
                ).strip()
                if not text or len(text) > 180 or boilerplate.search(text):
                    continue
                sizes = [float(span.get("size", 0)) for line in block.get("lines", [])
                         for span in line.get("spans", []) if span.get("text", "").strip()]
                if not sizes:
                    continue
                rect = fitz.Rect(block.get("bbox", (0, 0, 0, 0)))
                prominence = max(sizes) + (2 if abs(rect.x0 + rect.width / 2 - page_center) < page.rect.width * .12 else 0)
                candidates.append((prominence, text))
            if candidates:
                prominence, title = max(candidates, key=lambda item: item[0])
                if prominence >= 14:
                    return title[:100]
            first_line = next((line.strip() for line in page.get_text("text").splitlines() if line.strip()), "")
            if first_line and len(first_line) <= 100 and not boilerplate.search(first_line):
                return first_line
    except Exception:
        return None
    return None


def _metadata_year(value: str) -> str | None:
    match = re.search(r"(?:19|20)\d{2}", value or "")
    return match.group(0) if match else None


def correct_false_premise(pdf_path: Path | None, question: str) -> str | None:
    """Correct a small set of verifiable false premises without inventing PDF content.

    General facts are deliberately limited to an explicit local table. Document
    facts come only from the PDF page count and embedded metadata, and are
    described as metadata rather than independently verified authorship/date.
    """
    if not question.strip():
        return None

    metadata: dict[str, str] = {}
    document_author = ""
    corrections: list[str] = []
    if pdf_path is not None:
        page_count, metadata = _pdf_metadata_facts(pdf_path)
        try:
            document = fitz.open(str(pdf_path))
            try:
                front_matter = "\n".join(page.get_text("text") for page in list(document)[:3])
            finally:
                document.close()
            author_line = re.search(
                r"(?im)^\s*(?:author|written\s+by|by)\s*[:\-]?\s*([A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*){0,4})\s*$",
                front_matter,
            )
            if author_line:
                document_author = author_line.group(1).strip()
        except Exception:
            document_author = ""
        page_count_claim = re.search(r"\b(\d{1,5})\s*[- ]?pages?\b", question, re.IGNORECASE)
        if page_count_claim:
            claimed = int(page_count_claim.group(1))
            if claimed != page_count:
                corrections.append(
                    f"Correction: the uploaded PDF contains {page_count} pages, not {claimed}. "
                    f"I can answer questions using those {page_count} pages."
                )

    capital_patterns = (
        re.compile(r"\b(?P<city>[A-Za-z][A-Za-z .'-]{0,35}?)\s+(?:is\s+)?(?:the\s+)?capital\s+of\s+(?P<country>[A-Za-z][A-Za-z .'-]{0,35}?)\b", re.IGNORECASE),
        re.compile(r"\b(?P<city>[A-Za-z][A-Za-z .'-]{0,35}?)\s+(?P<country>[A-Za-z][A-Za-z .'-]{0,35}?)\s+ki\s+capital\b", re.IGNORECASE),
        re.compile(r"\b(?P<city>[A-Za-z][A-Za-z .'-]{0,35}?)\s+(?:is\s+)?(?P<country>[A-Za-z][A-Za-z .'-]{0,35}?)(?:['’]s|s)?\s+capital\b", re.IGNORECASE),
        re.compile(r"\b(?P<country>[A-Za-z][A-Za-z .'-]{0,35}?)(?:['’]s|s)?\s+capital\s+(?:is|hai)\s+(?P<city>[A-Za-z][A-Za-z .'-]{0,35}?)\b", re.IGNORECASE),
    )
    ignored_city_tokens = {
        "what", "which", "who", "where", "when", "why", "how", "is", "are", "was",
        "were", "tell", "name", "state", "give", "find", "show", "check", "know",
        "whats", "what's", "the", "a", "an", "can", "could", "would", "do", "does",
    }
    for pattern in capital_patterns:
        match = pattern.search(question)
        if not match:
            continue
        city = re.sub(r"\s+", " ", match.group("city")).strip(" .'-").lower()
        country = re.sub(r"\s+", " ", match.group("country")).strip(" .'-").lower()
        city_tokens = city.split()
        if not city_tokens or city in ignored_city_tokens or city_tokens[0] in ignored_city_tokens:
            continue
        expected_city = _KNOWN_CAPITALS.get(country)
        if expected_city and city != expected_city:
            if country == "germany" and city == "paris":
                correction = "Paris is the capital of France; Berlin is the capital of Germany."
            else:
                correction = f"{expected_city.title()} is the capital of {country.title()}, not {city.title()}."
            corrections.append(
                f"Correction: {correction} This is a general geography correction; "
                "it is not a fact inferred from the uploaded PDF."
            )
            break

    if pdf_path is not None:
        author = metadata.get("author", "").strip() or document_author
        if re.search(r"\b(author|authored|wrote|written by)\b", question, re.IGNORECASE):
            claimed_author = re.search(
                r"\b(?:author(?:ed)?(?:\s+is|\s+was|\s+by)?|written\s+by|wrote)\s+[\"“]?([A-Z][\w.'-]+(?:\s+[A-Z][\w.'-]+){0,3})",
                question,
            )
            ignored_author_tokens = {"This", "The", "That", "Document", "PDF", "File", "It", "Unknown", "Anonymous"}
            if claimed_author and claimed_author.group(1).split()[0] not in ignored_author_tokens:
                if author and claimed_author.group(1).casefold() != author.casefold():
                    corrections.append(
                        f"Correction: the PDF identifies {author} as the author, not "
                        f"{claimed_author.group(1)}. This is based on the document text or embedded metadata."
                    )
                if not author:
                    corrections.append("I can't verify that authorship claim: the PDF's metadata and opening text do not identify an author.")

        creation_year = _metadata_year(metadata.get("creationDate", ""))
        if creation_year and re.search(r"\b(date|year|published|publication|created|written)\b", question, re.IGNORECASE):
            claimed_year = re.search(r"\b(?:19|20)\d{2}\b", question)
            if claimed_year and claimed_year.group(0) != creation_year:
                corrections.append(
                    f"Correction: the PDF creation metadata records {creation_year}, not {claimed_year.group(0)}. "
                    "A file creation date does not establish the document's original publication date."
                )

    return " ".join(corrections) or None


_GENERIC_CLOSER_PATTERNS = (
    re.compile(r"\n{1,2}(?:[-*•]\s*)?(?:I['’]m here to help(?: you)?(?: with PDF documents)?[^.!?\n]*[.!?])\s*$", re.I),
    re.compile(r"\n{1,2}(?:What would you like to know or do with (?:your|this) (?:PDF|document)[^?\n]*\?)\s*$", re.I),
    re.compile(r"\n{1,2}(?:Let me know if you (?:have any (?:other )?questions|need anything else|need (?:any )?(?:more |further )?(?:help|assistance)|would like[^.!?\n]*)[.!?])\s*$", re.I),
    re.compile(r"\n{1,2}(?:Feel free to ask(?: if you (?:have|need)[^.\n]*)?[.!?])\s*$", re.I),
    re.compile(r"\s+(?:I['’]m here to help with PDF documents(?: and general questions)?[^.!?\n]*[.!?])\s*$", re.I),
)


def strip_generic_ai_closer(answer: str, citations: list[int] | set[int] | None = None) -> str:
    """Remove trailing boilerplate helper sentences once a substantive answer exists (ID 512)."""
    text = str(answer or "").strip()
    if not text:
        return ""
    if not citations and len(text) < 120:
        return text
    cleaned = text
    for _ in range(3):
        updated = cleaned
        for pattern in _GENERIC_CLOSER_PATTERNS:
            candidate = pattern.sub("", updated).strip()
            if candidate:
                updated = candidate
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def align_answer_citations(answer: str, eligible_pages: list[int] | set[int]) -> tuple[str, list[int]]:
    """Make citation chips exactly match supported inline page references.

    Accept the common singular, plural, comma-list, and bounded-range forms, then
    normalize every retained citation so the UI and answer have the same pages.
    """
    allowed = {int(page) for page in eligible_pages}

    def expand_pages(raw: str) -> list[int]:
        pages: list[int] = []
        for part in re.split(r"\s*,\s*", raw.strip()):
            range_match = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part)
            if range_match:
                start, end = map(int, range_match.groups())
                if end >= start and end - start <= 100:
                    pages.extend(range(start, end + 1))
                continue
            if part.isdigit():
                pages.append(int(part))
        return pages

    citation_patterns = (
        re.compile(r"\[(?:pages?|p\.?)\s*([\d,\s\-–]+)\]", re.IGNORECASE),
        re.compile(r"\((?:pages?|p\.?)\s*([\d,\s\-–]+)\)", re.IGNORECASE),
        re.compile(r"(?<![\[(])\bpages?\s+([\d]+(?:\s*[-–,]\s*[\d]+)*)\b(?![\])])", re.IGNORECASE),
    )
    cited_pages: set[int] = set()

    def keep_supported(match: re.Match[str]) -> str:
        kept = sorted({page for page in expand_pages(match.group(1)) if page in allowed})
        if not kept:
            return ""
        cited_pages.update(kept)
        ranges: list[tuple[int, int]] = []
        for page in kept:
            if ranges and page == ranges[-1][1] + 1:
                ranges[-1] = (ranges[-1][0], page)
            else:
                ranges.append((page, page))
        parts = [str(start) if start == end else f"{start}-{end}" for start, end in ranges]
        label = "Page" if len(kept) == 1 else "Pages"
        citation = f"[{label} {', '.join(parts)}]"
        if len(citation) > 120:
            visible = parts[:8]
            omitted = len(kept) - sum(
                (end - start + 1) for start, end in ranges[:len(visible)]
            )
            citation = f"[{label} {', '.join(visible)}, … +{omitted} more pages]"
        # Keep scattered citations readable. Callers that need the complete
        # citation-chip list should request the tuple from summarize_pdf so
        # they do not re-parse this intentionally abbreviated label.
        return citation

    text = answer or ""
    # Remove literal prompt templates before normalizing real page references.
    text = re.sub(r"\[(?:pages?|p\.?)\s*[xX](?:\s*[-–]\s*[xX])?\]", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\[{2,}\s*([^\[\]]+?)\s*\]{2,}", r"[\1]", text)
    for citation_pattern in citation_patterns:
        text = citation_pattern.sub(keep_supported, text)
    text = re.sub(
        r"(?P<citation>\[(?:Page|Pages) \d+(?:, \d+)*\])(?:\s*\1)+",
        r"\g<citation>",
        text,
    )
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    ordered_pages = sorted(cited_pages)
    return strip_generic_ai_closer(text.strip(), ordered_pages), ordered_pages


def call_gemini_flash(
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
    timeout_seconds: float | None = None,
) -> str:
    """Calls Google's gemini-1.5-flash model for ultra-low cost, high-speed document synthesis."""
    if not GEMINI_API_KEY:
        return ""
    target_model = model or GEMINI_MODEL or "gemini-1.5-flash"
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{target_model}:generateContent?key={GEMINI_API_KEY}"
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": f"SYSTEM INSTRUCTIONS:\n{system_prompt}\n\nUSER PROMPT / CONTEXT:\n{user_prompt}"}]
                }
            ],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 2048,
            }
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_seconds or 35) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates", [])
            if candidates and "content" in candidates[0]:
                parts = candidates[0]["content"].get("parts", [])
                if parts and "text" in parts[0]:
                    return parts[0]["text"].strip()
    except Exception:
        pass
    return ""


def call_bluesminds(
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
    timeout_seconds: float | None = None,
) -> str:
    """Backward-compatible entry point that honors the selected provider."""
    return _call_selected_provider(system_prompt, user_prompt, model=model, timeout_seconds=timeout_seconds)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Do not forward provider credentials to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_ai_request(request: urllib.request.Request, timeout: float):
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(request, timeout=timeout)


_ORIGINAL_OPEN_AI_REQUEST = _open_ai_request
_BLUESMINDS_RPM_LIMIT = 5
_BLUESMINDS_RPM_WINDOW_SECONDS = 64.0
_BLUESMINDS_RPM_STATE_PATH = Path(tempfile.gettempdir()) / "paperplane_bluesminds_rpm.json"
_AI_DOC_DEADLINE = threading.local()
_AI_LAST_SLOT_TS = threading.local()


@contextmanager
def _document_ai_deadline(deadline: float):
    prev = getattr(_AI_DOC_DEADLINE, "deadline", None)
    _AI_DOC_DEADLINE.deadline = deadline
    try:
        yield
    finally:
        _AI_DOC_DEADLINE.deadline = prev


def _is_live_bluesminds(provider: str | None) -> bool:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return False
    orig_call = globals().get("_ORIGINAL_CALL_LLM", call_llm)
    orig_trans = globals().get("_ORIGINAL_TRANSLATE_TEXT_BATCH")
    curr_trans = globals().get("_translate_text_batch")
    return (
        str(provider or "").strip().lower() == "bluesminds"
        and _open_ai_request is _ORIGINAL_OPEN_AI_REQUEST
        and orig_call is call_llm
        and orig_trans in (None, curr_trans)
    )


def _current_live_bluesminds() -> bool:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return False
    try:
        creds = _runtime_ai_config()
    except Exception:
        return False
    return _is_live_bluesminds(creds.get("provider"))


def _acquire_live_bluesminds_slot(
    provider: str | None,
    *,
    wait_budget_s: float | None = None,
    _state_path: Path | None = None,
    _force: bool = False,
) -> float:
    """Reserve one cross-worker slot in Bluesminds' 6-req/64s rolling window."""
    if not _force and not _is_live_bluesminds(provider):
        return 0.0
    if wait_budget_s is None:
        doc_deadline = getattr(_AI_DOC_DEADLINE, "deadline", None)
        wait_budget_s = max(0.0, (doc_deadline - time.monotonic()) - 18.0) if doc_deadline is not None else 66.0
    path = _state_path or _BLUESMINDS_RPM_STATE_PATH
    slept = 0.0
    while True:
        wait_s = 0.0
        now = time.time()
        cutoff = now - _BLUESMINDS_RPM_WINDOW_SECONDS
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+", encoding="utf-8") as fh:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.seek(0)
                raw = fh.read().strip()
                try:
                    state = json.loads(raw) if raw else {}
                except ValueError:
                    state = {}
                if not isinstance(state, dict):
                    state = {}
                timestamps = [
                    float(ts) for ts in (state.get("timestamps") or [])
                    if isinstance(ts, (int, float)) and cutoff < float(ts) <= now + 5.0
                ]
                cooldown_until = float(state.get("cooldown_until") or 0.0)
                if cooldown_until > now + 90.0:
                    cooldown_until = now + 90.0
                if cooldown_until > now:
                    wait_s = cooldown_until - now
                elif len(timestamps) >= _BLUESMINDS_RPM_LIMIT:
                    oldest = min(timestamps)
                    wait_s = max(0.15, (oldest + _BLUESMINDS_RPM_WINDOW_SECONDS) - now)
                else:
                    timestamps.append(now)
                    fh.seek(0)
                    fh.truncate()
                    fh.write(json.dumps({
                        "timestamps": sorted(timestamps)[-32:],
                        "cooldown_until": cooldown_until,
                    }))
                    fh.flush()
                    _AI_LAST_SLOT_TS.ts = (path, now)
                    return slept
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        remaining_budget = max(0.0, float(wait_budget_s) - slept)
        if wait_s > remaining_budget:
            raise TimeoutError(f"Bluesminds quota window wait ({wait_s:.1f}s) exceeds budget ({remaining_budget:.1f}s)")
        sleep_chunk = min(wait_s + 0.05, max(0.05, remaining_budget))
        time.sleep(sleep_chunk)
        slept += sleep_chunk


def _refresh_live_bluesminds_slot_completion(provider: str | None, *, _force: bool = False) -> None:
    if not _force and not _is_live_bluesminds(provider):
        return
    slot_info = getattr(_AI_LAST_SLOT_TS, "ts", None)
    if not slot_info:
        return
    _AI_LAST_SLOT_TS.ts = None
    path, start_ts = slot_info
    now = time.time()
    if now <= start_ts + 0.5:
        return
    cutoff = now - _BLUESMINDS_RPM_WINDOW_SECONDS
    try:
        with path.open("a+", encoding="utf-8") as fh:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.seek(0)
                raw = fh.read().strip()
                try:
                    state = json.loads(raw) if raw else {}
                except ValueError:
                    state = {}
                if not isinstance(state, dict):
                    state = {}
                timestamps = [
                    (now if abs(float(ts) - float(start_ts)) < 1e-4 else float(ts))
                    for ts in (state.get("timestamps") or [])
                    if isinstance(ts, (int, float)) and cutoff < float(ts) <= now + 5.0
                ]
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps({
                    "timestamps": sorted(timestamps)[-32:],
                    "cooldown_until": float(state.get("cooldown_until") or 0.0),
                }))
                fh.flush()
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


def _recent_bluesminds_slot_count(*, _state_path: Path | None = None) -> int:
    path = _state_path or _BLUESMINDS_RPM_STATE_PATH
    if not path.exists():
        return 0
    now = time.time()
    cutoff = now - _BLUESMINDS_RPM_WINDOW_SECONDS
    try:
        state = json.loads(path.read_text(encoding="utf-8") or "{}")
        if not isinstance(state, dict):
            return 0
        return sum(1 for ts in (state.get("timestamps") or []) if isinstance(ts, (int, float)) and cutoff < float(ts) <= now + 5.0)
    except Exception:
        return 0


def _live_bluesminds_cooldown_remaining(*, _state_path: Path | None = None) -> float:
    path = _state_path or _BLUESMINDS_RPM_STATE_PATH
    if not path.exists():
        return 0.0
    now = time.time()
    try:
        state = json.loads(path.read_text(encoding="utf-8") or "{}")
        if not isinstance(state, dict):
            return 0.0
        return max(0.0, float(state.get("cooldown_until") or 0.0) - now)
    except Exception:
        return 0.0


def _bluesminds_429_cooldown_seconds(
    error: BaseException,
    retry_after: str | None = None,
    *,
    _state_path: Path | None = None,
) -> float:
    body = ""
    if isinstance(error, urllib.error.HTTPError) and getattr(error, "fp", None) is not None:
        try:
            raw = error.read(400)
            body = raw.decode("utf-8", errors="ignore").lower() if isinstance(raw, bytes) else str(raw).lower()
        except Exception:
            body = ""
    if any(tok in body for tok in ("maximum", "minute", "request limit", "rate limit", "too many", "quota")) or _recent_bluesminds_slot_count(_state_path=_state_path) >= 5:
        return 64.0
    if retry_after:
        try:
            return max(2.0, min(64.0, float(retry_after)))
        except ValueError:
            pass
    return 4.0


def _record_live_bluesminds_429(
    wait_seconds: float = 64.0,
    *,
    _state_path: Path | None = None,
    _force: bool = False,
) -> None:
    if not _force and os.getenv("PYTEST_CURRENT_TEST"):
        return
    path = _state_path or _BLUESMINDS_RPM_STATE_PATH
    now = time.time()
    cutoff = now - _BLUESMINDS_RPM_WINDOW_SECONDS
    cooldown = now + max(2.0, min(90.0, float(wait_seconds)))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0)
            raw = fh.read().strip()
            try:
                state = json.loads(raw) if raw else {}
            except ValueError:
                state = {}
            if not isinstance(state, dict):
                state = {}
            timestamps = [
                float(ts) for ts in (state.get("timestamps") or [])
                if isinstance(ts, (int, float)) and cutoff < float(ts) <= now + 5.0
            ]
            timestamps.append(now)
            prev_cd = float(state.get("cooldown_until") or 0.0)
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps({
                "timestamps": sorted(timestamps)[-32:],
                "cooldown_until": max(prev_cd, cooldown),
            }))
            fh.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def stream_bluesminds(system_prompt: str, user_prompt: str, timeout_seconds: float = 50) -> Iterator[str]:
    """Yield genuine content deltas from the configured OpenAI-compatible stream."""
    if AI_KILL_SWITCH:
        raise RuntimeError("AI request failed, please try again")
    active_credentials = _runtime_ai_config()
    if active_credentials.get("configuration_error"):
        raise RuntimeError(active_credentials["configuration_error"])
    provider_name = str(active_credentials.get("provider") or "bluesminds").lower()
    if provider_name in {"anthropic", "gemini"}:
        yield _provider_request(system_prompt, user_prompt, active_credentials, timeout_seconds=timeout_seconds, max_attempts=3)
        return
    api_key = active_credentials.get("api_key") or ""
    if not api_key:
        raise ValueError("AI provider is not configured")
    base = (active_credentials.get("base_url") or BLUESMINDS_BASE_URL or "https://api.bluesminds.com/v1").rstrip("/")
    endpoint = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
    model_name = active_credentials.get("model") or BLUESMINDS_MODEL or "openai/gpt-oss-20b"
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        "temperature": 0.2,
        "max_tokens": BLUESMINDS_MAX_OUTPUT_TOKENS or 4096,
        "stream": True,
    }
    model_lower = str(model_name).lower()
    if provider_name in {"bluesminds", "nvidia"} or any(tag in model_lower for tag in ("nemotron", "qwen")):
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    def build_stream_req() -> urllib.request.Request:
        return urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "Accept": "text/event-stream", "User-Agent": "Paperplane-PDF/1.0"},
        )

    req = build_stream_req()
    attempts = 3
    retry_delays = (2.0, 6.0)
    last_error: BaseException | None = None
    attempt = 0
    stripped_thinking_fallback = False
    stream_timeout = max(5, min(90, timeout_seconds))
    while attempt < attempts:
        received_content = False
        try:
            _acquire_live_bluesminds_slot(
                provider_name,
                wait_budget_s=(66.0 if stream_timeout >= 25 else 4.0),
            )
            try:
                with _open_ai_request(req, timeout=stream_timeout) as response:
                    for raw_line in response:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            packet = json.loads(data)
                            delta = packet.get("choices", [{}])[0].get("delta", {}).get("content")
                            if isinstance(delta, str) and delta:
                                received_content = True
                                yield delta
                        except (ValueError, IndexError, AttributeError, TypeError):
                            continue
            finally:
                _refresh_live_bluesminds_slot_completion(provider_name)
            if received_content:
                return
            raise ValueError("Empty streaming response")
        except urllib.error.HTTPError as exc:
            logger.warning("AI streaming provider returned HTTP %s (attempt %d/%d)", exc.code, attempt + 1, attempts)
            last_error = exc
            if (
                exc.code in (400, 422)
                and "chat_template_kwargs" in payload
                and not stripped_thinking_fallback
            ):
                stripped_thinking_fallback = True
                payload.pop("chat_template_kwargs", None)
                req = build_stream_req()
                continue
            if exc.code == 429 and _is_live_bluesminds(provider_name):
                wait_s = _bluesminds_429_cooldown_seconds(exc, exc.headers.get("Retry-After") if exc.headers else None)
                _record_live_bluesminds_429(wait_s)
                if wait_s <= 10.0 and not received_content and attempt + 1 < attempts:
                    attempt += 1
                    continue
                fallback_answer = complete_with_configured_fallback(
                    system_prompt, user_prompt, exc, timeout_seconds=timeout_seconds
                )
                if fallback_answer:
                    yield fallback_answer
                    return
                raise RuntimeError(AI_BUSY_MESSAGE) from exc
            retryable = exc.code in (408, 429, 500, 502, 503, 504)
            if retryable and not received_content and attempt + 1 < attempts:
                time.sleep(retry_delays[min(attempt, len(retry_delays) - 1)])
                attempt += 1
                continue
            if received_content:
                raise RuntimeError("AI service could not be reached or timed out. Please try again.") from exc
            if retryable:
                fallback_answer = complete_with_configured_fallback(
                    system_prompt, user_prompt, exc, timeout_seconds=timeout_seconds
                )
                if fallback_answer:
                    yield fallback_answer
                    return
                raise RuntimeError(AI_BUSY_MESSAGE) from exc
            raise RuntimeError(AI_BUSY_MESSAGE) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError) as exc:
            logger.warning("AI streaming provider connection failed: %s", exc)
            last_error = exc
            rate_wait_exhausted = isinstance(exc, TimeoutError) and "quota window wait" in str(exc)
            if not rate_wait_exhausted and not received_content and attempt + 1 < attempts:
                time.sleep(retry_delays[min(attempt, len(retry_delays) - 1)])
                attempt += 1
                continue
            if not received_content:
                fallback_answer = complete_with_configured_fallback(
                    system_prompt, user_prompt, exc, timeout_seconds=timeout_seconds
                )
                if fallback_answer:
                    yield fallback_answer
                    return
            if rate_wait_exhausted:
                raise RuntimeError(AI_BUSY_MESSAGE) from exc
            if isinstance(exc, ValueError):
                raise RuntimeError("AI service returned an empty or invalid response. Please try again.") from exc
            raise RuntimeError("AI service could not be reached or timed out. Please try again.") from exc


def call_agentrouter(
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
    timeout_seconds: float | None = None,
    max_attempts: int = 2,
) -> str:
    """Backward-compatible name for the selected provider dispatcher."""
    return _call_selected_provider(
        system_prompt,
        user_prompt,
        model=model,
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
    )


def _has_configured_ai_key(credentials: dict[str, Any] | None = None) -> bool:
    """Return True when either Bluesminds or a configured runtime primary/fallback provider has a key."""
    if AI_KILL_SWITCH:
        return False
    if _current_agentrouter_api_key() or _current_bluesminds_api_key():
        return True
    creds = credentials if isinstance(credentials, dict) else _runtime_ai_config()
    if not isinstance(creds, dict) or creds.get("configuration_error"):
        return False
    if creds.get("api_key"):
        return True
    fallback = creds.get("fallback")
    return bool(isinstance(fallback, dict) and fallback.get("api_key") and fallback.get("model"))


def _runtime_ai_config() -> dict[str, str]:
    try:
        import persistence
        config = persistence.get_runtime_ai_credentials()
    except RuntimeError as error:
        logger.error("Dynamic AI credentials are unavailable: %s", str(error))
        return {"provider": "unavailable", "api_key": "", "configuration_error": str(error)}
    except Exception:
        config = {}
    if (
        not config.get("api_key")
        and not config.get("configuration_error")
        and config.get("provider") == "bluesminds"
    ):
        fallback_key = _current_bluesminds_api_key()
        if fallback_key:
            try:
                import persistence
                safe_base_url = persistence._validate_ai_base_url("bluesminds", BLUESMINDS_BASE_URL)
            except Exception:
                return {
                    "provider": "unavailable",
                    "api_key": "",
                    "configuration_error": "The Bluesminds endpoint failed security validation.",
                    "fallback": config.get("fallback") or {},
                }
            config = {
                "provider": "bluesminds",
                "model": BLUESMINDS_MODEL,
                "base_url": safe_base_url,
                "api_key": fallback_key,
                "fallback": config.get("fallback") or {},
            }
    if not config.get("configuration_error"):
        try:
            import persistence
            if not config.get("api_key"):
                candidate = persistence.env_ai_fallback_config("", "")
                if candidate and (candidate.get("provider") != "bluesminds" or bool(_current_bluesminds_api_key())):
                    promoted_provider = candidate["provider"]
                    promoted_model = (
                        persistence.default_model_for_provider(promoted_provider)
                        if promoted_provider == "nvidia"
                        else candidate.get("model", "")
                    )
                    promoted_url = persistence._validate_ai_base_url(
                        promoted_provider, candidate.get("base_url", "")
                    )
                    config = {
                        "provider": promoted_provider,
                        "model": promoted_model,
                        "base_url": promoted_url,
                        "api_key": candidate.get("api_key", ""),
                        "fallback": config.get("fallback") or {},
                    }
            if not config.get("model") and config.get("provider"):
                config["model"] = persistence.default_model_for_provider(config["provider"])
            if not config.get("fallback"):
                env_fallback = persistence.env_ai_fallback_config(
                    config.get("provider", ""),
                    config.get("model", ""),
                )
                if env_fallback:
                    config["fallback"] = env_fallback
        except Exception:
            pass
    return config


def get_ai_configuration_health() -> dict[str, Any]:
    """Return a startup/admin-safe configuration check without making a request."""
    credentials = _runtime_ai_config()
    provider = str(credentials.get("provider") or "unavailable").lower()
    if credentials.get("configuration_error"):
        health = {
            "status": "configuration_error",
            "provider": provider,
            "configured": False,
            "message": "The saved AI configuration could not be loaded. Check the server encryption configuration.",
        }
    elif not (credentials.get("api_key") and credentials.get("model")):
        health = {
            "status": "configuration_missing",
            "provider": provider,
            "configured": False,
            "message": "AI provider credentials or model are not configured; AI document tools are unavailable.",
        }
    else:
        unsuitable_reason = is_non_general_chat_model(credentials.get("model"))
        fallback_cfg = credentials.get("fallback") if isinstance(credentials.get("fallback"), dict) else {}
        fallback_unsuitable = is_non_general_chat_model(fallback_cfg.get("model"))
        if unsuitable_reason:
            health = {
                "status": "model_unsuitable",
                "provider": provider,
                "configured": False,
                "message": (
                    f"Configured primary model '{credentials.get('model')}' is a {unsuitable_reason}. "
                    "Use a general-purpose instruct model such as 'nvidia/nemotron-3.5-super-vl-120b-a12b' instead."
                ),
            }
        elif fallback_unsuitable:
            health = {
                "status": "configured",
                "provider": provider,
                "configured": True,
                "message": (
                    f"Primary model is configured, but fallback model '{fallback_cfg.get('model')}' is a {fallback_unsuitable}; "
                    "replace fallback with a general instruct model such as 'nvidia/nemotron-3.5-lightning-30b-a3b'."
                ),
            }
        else:
            health = {
                "status": "configured",
                "provider": provider,
                "configured": True,
                "message": "AI provider configuration is present. Run Test Connection to check upstream reachability.",
            }
    runtime_status = _get_ai_provider_status()
    runtime_status["applies_to_current_provider"] = runtime_status["last_provider"] == provider
    health["runtime_status"] = runtime_status
    if runtime_status["applies_to_current_provider"] and runtime_status["last_status"] == "rate_limited" and runtime_status["fallback_active"]:
        health["message"] = "The primary AI provider was rate limited; the configured fallback handled the last request. Check primary provider quota."
    elif runtime_status["applies_to_current_provider"] and runtime_status["last_status"] == "rate_limited":
        health["message"] = "The last AI request was rate limited. Check provider quota or use the configured fallback provider."
    elif runtime_status["applies_to_current_provider"] and runtime_status["last_status"] == "unavailable":
        health["message"] = "The last AI request could not reach a provider. Check provider availability and the configured fallback."
    elif runtime_status["applies_to_current_provider"] and runtime_status["last_status"] == "available" and runtime_status["fallback_active"]:
        health["message"] = "The primary provider failed; the configured fallback handled the last AI request."
    return health


def _extract_openai_choice_text(choice: Any) -> str:
    """Extract normalized text from OpenAI-compatible choice objects."""
    if not isinstance(choice, dict):
        return ""
    message = choice.get("message")
    if not isinstance(message, dict):
        return str(choice.get("text") or "")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text_val = item.get("text") or item.get("content")
                if isinstance(text_val, str):
                    parts.append(text_val)
        return "".join(parts)
    if isinstance(choice.get("text"), str):
        return choice["text"]
    return ""


def _provider_request(
    system_prompt: str,
    user_prompt: str,
    credentials: dict[str, str],
    timeout_seconds: float | None = None,
    max_attempts: int = 2,
    temperature: float = 0.2,
) -> str:
    """Make one non-streaming request using the selected provider's native wire format."""
    provider = str(credentials.get("provider") or "bluesminds").lower()
    model = str(credentials.get("model") or BLUESMINDS_MODEL or "").strip()
    api_key = str(credentials.get("api_key") or "").strip()
    base_url = str(credentials.get("base_url") or "").rstrip("/")
    if not api_key:
        raise ValueError("AI provider is not configured")
    if not model:
        raise ValueError("AI model is not configured")
    if not base_url.startswith("https://"):
        raise ValueError("AI provider requires a validated HTTPS endpoint.")

    total_timeout = max(5, min(120, float(timeout_seconds or BLUESMINDS_TIMEOUT_SECONDS)))
    try:
        response_temperature = min(2.0, max(0.0, float(temperature)))
    except (TypeError, ValueError):
        response_temperature = 0.2
    attempts = max(1, min(5, int(max_attempts)))
    retry_delays = (2.0, 6.0) if attempts == 3 else (0.4, 2.0, 5.0, 8.0)
    total_backoff = sum(retry_delays[:max(0, attempts - 1)])
    per_attempt_timeout = max(0.1, (total_timeout - total_backoff) / attempts)
    headers = {"Content-Type": "application/json", "User-Agent": "Paperplane-PDF/1.0"}
    if provider in {"bluesminds", "openrouter", "deepseek", "openai_compatible", "nvidia"}:
        endpoint = f"{base_url}/chat/completions" if base_url.endswith("/v1") else f"{base_url}/v1/chat/completions"
        headers["Authorization"] = f"Bearer {api_key}"
        if provider == "openrouter":
            headers["HTTP-Referer"] = "https://paperplane.qd.je"
            headers["X-Title"] = "Paperplane PDF"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": response_temperature,
            "max_tokens": BLUESMINDS_MAX_OUTPUT_TOKENS or 4096,
        }
        model_lower = model.lower()
        if provider in {"bluesminds", "nvidia"} or any(tag in model_lower for tag in ("nemotron", "qwen")):
            # Reasoning-capable models spend ~35s/2k+ thinking tokens per call unless disabled.
            payload["chat_template_kwargs"] = {"enable_thinking": False}
    elif provider == "anthropic":
        endpoint = f"{base_url}/messages" if base_url.endswith("/v1") else f"{base_url}/v1/messages"
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
        payload = {
            "model": model,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "max_tokens": BLUESMINDS_MAX_OUTPUT_TOKENS or 4096,
            "temperature": response_temperature,
        }
    elif provider == "gemini":
        endpoint = f"{base_url}/models/{urllib.parse.quote(model, safe='')}:generateContent" if base_url.endswith("/v1beta") else f"{base_url}/v1beta/models/{urllib.parse.quote(model, safe='')}:generateContent"
        headers["x-goog-api-key"] = api_key
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": response_temperature, "maxOutputTokens": BLUESMINDS_MAX_OUTPUT_TOKENS or 4096},
        }
    else:
        raise ValueError("Unsupported AI provider.")

    body = json.dumps(payload).encode("utf-8")
    answer = ""
    provider_host = urllib.parse.urlsplit(endpoint).hostname
    def retry_delay(attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                return min(30.0, max(0.0, float(retry_after)))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=dt.timezone.utc)
                    return min(30.0, max(0.0, (retry_at - dt.datetime.now(dt.timezone.utc)).total_seconds()))
                except (TypeError, ValueError, OverflowError):
                    pass
        return retry_delays[min(attempt, len(retry_delays) - 1)]

    doc_deadline = getattr(_AI_DOC_DEADLINE, "deadline", None)
    slot_wait_budget = max(0.0, (doc_deadline - time.monotonic()) - 18.0) if doc_deadline is not None else (66.0 if total_timeout >= 25.0 else 4.0)
    _acquire_live_bluesminds_slot(provider, wait_budget_s=slot_wait_budget)
    request_deadline = time.monotonic() + total_timeout
    attempt = 0
    stripped_thinking_fallback = False
    while attempt < attempts:
        attempts_left = attempts - attempt
        remaining_budget = request_deadline - time.monotonic()
        if remaining_budget <= 0.1:
            raise TimeoutError("AI provider retry budget exhausted")
        future_backoff_reserve = sum(retry_delays[attempt:attempt + attempts_left - 1])
        available_for_requests = max(0.1, remaining_budget - future_backoff_reserve)
        request_timeout = min(per_attempt_timeout, available_for_requests / attempts_left)
        request = urllib.request.Request(endpoint, data=body, headers=headers)
        try:
            started = time.monotonic()
            try:
                with _open_ai_request(request, timeout=request_timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                    logger.debug("AI provider host=%s attempt=%d timeout=%.1fs HTTP=%s elapsed=%.1fs",
                                 provider_host, attempt + 1, request_timeout, getattr(response, "status", None),
                                 time.monotonic() - started)
            finally:
                _refresh_live_bluesminds_slot_completion(provider)
            if not isinstance(data, dict):
                raise ValueError("Invalid provider response")
            if provider == "anthropic":
                content = data.get("content", [])
                answer = "".join(item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text")
            elif provider == "gemini":
                candidates = data.get("candidates", [])
                parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
                answer = "".join(item.get("text", "") for item in parts if isinstance(item, dict))
            else:
                choices = data.get("choices", [])
                answer = _extract_openai_choice_text(choices[0]) if choices else ""
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("Empty provider response")
            if is_safety_classifier_output(answer):
                raise ValueError("Configured model returned safety-classifier JSON instead of assistant text")
            break
        except urllib.error.HTTPError as error:
            logger.warning("AI provider host=%s attempt=%d timeout=%.1fs HTTP=%s",
                           provider_host, attempt + 1, request_timeout, error.code)
            if (
                error.code in (400, 422)
                and isinstance(payload, dict)
                and "chat_template_kwargs" in payload
                and not stripped_thinking_fallback
            ):
                stripped_thinking_fallback = True
                payload.pop("chat_template_kwargs", None)
                body = json.dumps(payload).encode("utf-8")
                if (request_deadline - time.monotonic()) > 1.0:
                    continue
            if error.code == 429 and _is_live_bluesminds(provider):
                retry_after = error.headers.get("Retry-After") if error.headers else None
                wait_s = _bluesminds_429_cooldown_seconds(error, retry_after)
                _record_live_bluesminds_429(wait_s)
                doc_deadline = getattr(_AI_DOC_DEADLINE, "deadline", None)
                can_retry_short = wait_s <= 10.0 and (request_deadline - time.monotonic()) > (wait_s + 5.0)
                can_retry_doc = doc_deadline is not None and (doc_deadline - time.monotonic()) > (wait_s + 20.0)
                if attempt + 1 < attempts and (can_retry_short or can_retry_doc):
                    wait_cap = ((doc_deadline - time.monotonic()) - 18.0) if doc_deadline is not None else max(0.0, (request_deadline - time.monotonic()) - 5.0)
                    _acquire_live_bluesminds_slot(provider, wait_budget_s=wait_cap)
                    request_deadline = time.monotonic() + total_timeout
                    attempt += 1
                    continue
                raise RuntimeError(f"AI service returned HTTP {error.code}. Please try again.") from error
            if attempt + 1 < attempts and error.code in (408, 429, 500, 502, 503, 504):
                retry_after = error.headers.get("Retry-After") if error.headers else None
                future_attempts = attempts - attempt - 1
                reserve_per_attempt = min(5.0, per_attempt_timeout)
                sleep_budget = max(
                    0.0,
                    request_deadline - time.monotonic() - reserve_per_attempt * future_attempts,
                )
                base_wait = retry_delay(attempt, retry_after)
                if error.code == 429 and not retry_after:
                    # Back off progressively when an upstream 429 omits Retry-After
                    # so multi-batch translation and summary windows have time to reset.
                    base_wait = max(base_wait, min(20.0, 4.0 * (2 ** attempt)))
                delay = min(base_wait, sleep_budget)
                if delay <= 0:
                    raise RuntimeError(f"AI service returned HTTP {error.code}. Please try again.") from error
                time.sleep(delay)
                attempt += 1
                continue
            raise RuntimeError(f"AI service returned HTTP {error.code}. Please try again.") from error
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as error:
            logger.warning("AI provider host=%s attempt=%d timeout=%.1fs failure=%s",
                           provider_host, attempt + 1, request_timeout, type(error).__name__)
            if attempt + 1 < attempts:
                future_attempts = attempts - attempt - 1
                reserve_per_attempt = min(5.0, per_attempt_timeout)
                sleep_budget = max(
                    0.0,
                    request_deadline - time.monotonic() - reserve_per_attempt * future_attempts,
                )
                time.sleep(min(retry_delay(attempt), sleep_budget))
                attempt += 1
                continue
            raise RuntimeError("AI service could not be reached or timed out. Please try again.") from error
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            logger.warning("AI provider host=%s attempt=%d returned an empty or invalid response", provider_host, attempt + 1)
            if attempt + 1 < attempts:
                time.sleep(retry_delay(attempt))
                attempt += 1
                continue
            raise RuntimeError("AI service returned an empty or invalid response. Please try again.") from error
    return answer.strip()


def test_bluesminds_connectivity() -> dict:
    """Test the selected AI provider without exposing its key, model, or upstream body."""
    if AI_KILL_SWITCH:
        return {
            "status": "disabled",
            "message": "AI is disabled by configuration.",
            "fallback_active": False
        }
    credentials = _runtime_ai_config()
    if credentials.get("configuration_error"):
        return {
            "status": "configuration_error",
            "message": credentials["configuration_error"],
            "fallback_active": False,
        }
    if not credentials.get("api_key") or not credentials.get("model"):
        return {
            "status": "configuration_missing",
            "message": "AI provider key or model is not configured",
            "advice": "Ask the site administrator to configure the AI provider, model, and API key.",
            "fallback_active": False
        }

    try:
        answer, fallback_active = _call_selected_provider_with_status(
            "Reply with the word connected.", "ping", timeout_seconds=12, max_attempts=2
        )
        return {
            "status": "inference_succeeded",
            "http_status": 200,
            "message": "AI connected successfully.",
            "fallback_active": fallback_active,
        }
    except Exception as error:
        match = re.search(r"HTTP (\d{3})", str(error))
        status_code = int(match.group(1)) if match else 502
        safe_message = f"AI provider request failed ({_safe_provider_failure_label(error)})."
        return {
            "status": "connection_error",
            "http_status": status_code,
            "message": safe_message,
            "advice": safe_message,
            "fallback_active": False,
        }


def test_agentrouter_connectivity() -> dict:
    """Backward compatibility wrapper delegating to Bluesminds connectivity test."""
    return test_bluesminds_connectivity()


def call_llm(
    system_prompt: str,
    user_prompt: str,
    timeout_seconds: float | None = None,
    model: str | None = None,
    max_attempts: int = 3,
    temperature: float = 0.2,
) -> str:
    """Dispatch inference using the selected provider's native API contract."""
    return _call_selected_provider(
        system_prompt, user_prompt, model=model, timeout_seconds=timeout_seconds, max_attempts=max_attempts,
        temperature=temperature,
    )


_ORIGINAL_CALL_LLM = call_llm


def _call_selected_provider(
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
    timeout_seconds: float | None = None,
    max_attempts: int = 2,
    temperature: float = 0.2,
) -> str:
    answer, _ = _call_selected_provider_with_status(
        system_prompt,
        user_prompt,
        model=model,
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
        temperature=temperature,
    )
    return answer


def _safe_provider_failure_label(error: BaseException) -> str:
    """Return useful upstream failure metadata without exposing response bodies or credentials."""
    statuses = re.findall(r"\bHTTP\s+(\d{3})\b", str(error), re.IGNORECASE)
    if statuses:
        unique = list(dict.fromkeys(statuses))
        return "; ".join(f"upstream HTTP {status}" for status in unique)
    if re.search(r"timeout|timed out|could not be reached|connection error", str(error), re.IGNORECASE):
        return "network timeout or connection error"
    if re.search(r"empty|invalid|structured response", str(error), re.IGNORECASE):
        return "empty or invalid provider response"
    return type(error).__name__


def _error_chain_text(error: BaseException, max_depth: int = 6) -> str:
    """Collect messages across exception cause/context chain without failing on cycles."""
    parts: list[str] = []
    seen: set[int] = set()
    cur: BaseException | None = error
    for _ in range(max_depth):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        text = str(cur).strip()
        if text:
            parts.append(text)
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return " | ".join(parts)


AI_BUSY_MESSAGE = "The AI is busy, try again in a minute."


def is_ai_busy_error(error: BaseException | str) -> bool:
    text = str(error or "")
    lowered = text.lower()
    return (
        "429" in text
        or "503" in text
        or "502" in text
        or "500" in text
        or "rate" in lowered
        or "busy" in lowered
        or "temporarily" in lowered
        or "timeout" in lowered
        or "timed out" in lowered
        or "unavailable" in lowered
    )


def complete_with_configured_fallback(
    system_prompt: str,
    user_prompt: str,
    primary_error: BaseException,
    timeout_seconds: float | None = None,
) -> str | None:
    """Complete a failed chat stream through the configured fallback, if present.

    This is used only after streaming fails. It calls the fallback directly so
    the failed primary stream is not restarted and charged a second time.
    """
    credentials = _runtime_ai_config()
    fallback = credentials.get("fallback")
    if not isinstance(fallback, dict) or not fallback.get("api_key") or not fallback.get("model"):
        return None
    primary_provider = str(credentials.get("provider") or "unavailable")
    primary_label = _safe_provider_failure_label(primary_error)
    primary_failure = "rate_limit" if "429" in str(primary_error) else (
        "network" if "network" in primary_label or "timeout" in primary_label else "provider_error"
    )
    try:
        answer = _provider_request(
            system_prompt,
            user_prompt,
            fallback,
            timeout_seconds=timeout_seconds,
            max_attempts=3,
        )
    except Exception as fallback_error:
        fallback_label = _safe_provider_failure_label(fallback_error)
        fallback_failure = "rate_limit" if "429" in str(fallback_error) else (
            "network" if "network" in fallback_label or "timeout" in fallback_label else "provider_error"
        )
        _record_ai_provider_status(
            "rate_limited" if fallback_failure == "rate_limit" else "unavailable",
            str(fallback.get("provider") or primary_provider),
            failure=fallback_failure,
        )
        logger.warning("Primary AI (%s) and fallback (%s) both failed", primary_label, fallback_label)
        raise RuntimeError(AI_BUSY_MESSAGE) from fallback_error
    _record_ai_provider_status(
        "rate_limited" if primary_failure == "rate_limit" else "unavailable",
        primary_provider,
        fallback_active=True,
        failure=primary_failure,
    )
    return answer


def _call_selected_provider_with_status(
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
    timeout_seconds: float | None = None,
    max_attempts: int = 2,
    temperature: float = 0.2,
) -> tuple[str, bool]:
    """Run the selected provider and report whether the configured fallback succeeded."""
    if AI_KILL_SWITCH:
        return _offline_rag_fallback(system_prompt, user_prompt), False
    credentials = _runtime_ai_config()
    if credentials.get("configuration_error"):
        raise RuntimeError(credentials["configuration_error"])
    if not credentials.get("api_key"):
        raise ValueError("AI provider is not configured")
    if model:
        credentials = dict(credentials)
        credentials["model"] = model
    primary_provider = str(credentials.get("provider") or "unavailable")
    try:
        answer = _provider_request(
            system_prompt, user_prompt, credentials, timeout_seconds=timeout_seconds, max_attempts=max_attempts,
            temperature=temperature,
        )
        _record_ai_provider_status("available", primary_provider)
        return answer, False
    except Exception as primary_error:
        primary_failure_label = _safe_provider_failure_label(primary_error)
        primary_failure = "rate_limit" if "429" in str(primary_error) else (
            "network" if "network" in primary_failure_label or "timeout" in primary_failure_label else "provider_error"
        )
        fallback = credentials.get("fallback")
        if not isinstance(fallback, dict) or not fallback.get("api_key") or not fallback.get("model"):
            status = "rate_limited" if primary_failure == "rate_limit" else "unavailable"
            _record_ai_provider_status(status, primary_provider, failure=primary_failure)
            raise
        logger.warning(
            "Primary AI provider failed; trying configured fallback provider host=%s",
            urllib.parse.urlsplit(str(fallback.get("base_url", ""))).hostname or "unknown",
        )
        try:
            answer = _provider_request(
                system_prompt, user_prompt, fallback, timeout_seconds=timeout_seconds, max_attempts=max_attempts,
                temperature=temperature,
            )
            status = "rate_limited" if primary_failure == "rate_limit" else "unavailable"
            _record_ai_provider_status(status, primary_provider, fallback_active=True, failure=primary_failure)
            return answer, True
        except Exception as fallback_error:
            fallback_label = _safe_provider_failure_label(fallback_error)
            fallback_failure = "rate_limit" if "429" in str(fallback_error) else (
                "network" if "network" in fallback_label or "timeout" in fallback_label else "provider_error"
            )
            _record_ai_provider_status(
                "rate_limited" if fallback_failure == "rate_limit" else "unavailable",
                str(fallback.get("provider") or primary_provider), failure=fallback_failure,
            )
            primary_label = _safe_provider_failure_label(primary_error)
            raise RuntimeError(
                f"Primary AI provider failed ({primary_label}); configured fallback provider failed ({fallback_label})."
            ) from fallback_error


def _offline_rag_fallback(system_prompt: str, user_prompt: str) -> str:
    """Intelligent local deterministic answer builder (Offline RAG mode)."""
    if "Executive Summary" in system_prompt or "summariz" in system_prompt.lower():
        doc_text = user_prompt.replace("DOCUMENT CONTENT:\n\n", "")
        pages = re.split(r"--- Page (\d+) ---", doc_text)
        parsed_pages: list[tuple[str, list[str]]] = []
        line_frequency: dict[str, int] = {}
        for index in range(1, len(pages) - 1, 2):
            number, page_text = pages[index], pages[index + 1]
            lines = [
                line.strip() for line in page_text.splitlines()
                if len(line.strip()) >= 10
                and not re.search(
                    r"\b(?:attribution|copyright|all rights reserved|generated automatically|"
                    r"local extractive notes|confidentiality notice)\b",
                    line,
                    re.IGNORECASE,
                )
            ]
            parsed_pages.append((number, lines))
            for line in lines:
                normalized = re.sub(r"\s+", " ", line.lower()).strip()
                line_frequency[normalized] = line_frequency.get(normalized, 0) + 1

        summary_points = []
        priority_terms = re.compile(
            r"\b(?:decision|deadline|due|total|amount|finding|fact|completion|risk|action|"
            r"approved|approval|recommend(?:ation)?|required|result|milestone|final|conclusion)\b",
            re.IGNORECASE,
        )
        for number, lines in parsed_pages:
            ranked: list[tuple[float, int, str]] = []
            for line_index, line in enumerate(lines):
                normalized = re.sub(r"\s+", " ", line.lower()).strip()
                score = 4.0 * len(priority_terms.findall(line))
                # Values, percentages, and dates often carry the key fact even
                # when the source line has no explicit heading word.
                if re.search(r"(?:[$€£₹]|\b\d{1,4}(?:[.,]\d+)?\s*(?:%|percent|days?|weeks?|months?|years?))", line, re.I):
                    score += 4.0
                if len(line.strip()) >= 18:
                    score += 1.0
                if line_frequency.get(normalized, 0) > 1:
                    score -= 3.0
                if score > 0:
                    ranked.append((score, line_index, line))
            # Pick high-value lines across a page before filling slots by score.
            # Score-only selection favored early lines and could omit a unique
            # decision near the bottom of a long page.
            selected_by_region: dict[int, tuple[float, int, str]] = {}
            for entry in ranked:
                region = min(2, (entry[1] * 3) // max(1, len(lines)))
                current = selected_by_region.get(region)
                if current is None or (entry[0], -entry[1]) > (current[0], -current[1]):
                    selected_by_region[region] = entry
            selected = sorted(selected_by_region.values(), key=lambda entry: entry[1])
            selected_indices = {entry[1] for entry in selected}
            for entry in sorted(ranked, key=lambda value: (-value[0], value[1])):
                if len(selected) >= 4:
                    break
                if entry[1] not in selected_indices:
                    selected.append(entry)
                    selected_indices.add(entry[1])
            selected.sort(key=lambda entry: entry[1])
            if not selected and lines:
                selected = [(0.0, idx, line) for idx, line in enumerate(lines[:2])]
            for _score, _line_index, line in selected:
                clean_line = re.sub(r"\s+", " ", line).strip()
                if len(clean_line) > 360:
                    clipped = clean_line[:357].rsplit(" ", 1)[0].rstrip(" ,;:-")
                    clean_line = f"{clipped}…" if clipped else clean_line[:357]
                summary_points.append(f"{clean_line} [Page {number}]")

        pts = "\n".join(f"- {pt}" for pt in summary_points) if summary_points else "- General document overview available."
        return (
            "### Executive Summary (Offline Analysis)\n\n"
            "This document was reviewed with deterministic local extraction, showing up to four page-grounded highlights per text page. "
            "This concise extractive fallback is not a complete synthesis; review the source pages.\n\n"
            "#### Key Findings & Extracted Topics\n"
            f"{pts}\n\n"
            "*(Generated from local document text analysis.)*"
        )

    # For chat Q&A fallback
    excerpts_match = re.search(r'DOCUMENT EXCERPTS:\n(.*?)\n\nUSER QUESTION:\s*(.*)', user_prompt, re.DOTALL)
    if excerpts_match:
        excerpts = excerpts_match.group(1).strip()
        question = excerpts_match.group(2).strip()

        requested_number = _requested_page_number(question)
        if requested_number is not None:
            for block in re.split(r"\n\s*---\s*\n", excerpts):
                page_match = re.match(r"\[Page\s*(\d+)\]\s*:\s*", block)
                if page_match and int(page_match.group(1)) == requested_number:
                    page_text = re.sub(r"\s+", " ", block[page_match.end():]).strip()
                    if page_text:
                        return f"{page_text} [Page {requested_number}]"

        if is_broad_document_chat_query(question):
            # A broad-summary retrieval deliberately samples pages across the
            # document, so a lexical overlap query may have no topical terms.
            # Return short extractive page notes instead of falsely claiming
            # that the document has no relevant content. Each note keeps its
            # source text and citation together for deterministic chip parity.
            page_notes = []
            for block in re.split(r"\n\s*---\s*\n", excerpts):
                page_match = re.search(r"\[Page\s*(\d+)\]\s*:\s*", block)
                if not page_match:
                    continue
                page_number = int(page_match.group(1))
                page_text = re.sub(r"\s+", " ", block[page_match.end():]).strip()
                if not page_text:
                    continue
                if len(page_text) > 240:
                    page_text = page_text[:237].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
                # The visible `Page N:` prefix is citation-aligned downstream;
                # appending a second `[Page N]` generated duplicate chat chips.
                page_notes.append(f"Page {page_number}: {page_text}")
            if page_notes:
                return "Document overview from sampled pages:\n\n" + "\n\n".join(page_notes)

        current_page = None
        best_lines = []
        question_tokens = _substantive_query_tokens(question) or _content_tokens(question)
        substantive_only = _substantive_query_tokens(question)
        for raw_line in excerpts.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("---"):
                continue
            page_match = re.match(r"\[Page\s*(\d+)\]", line)
            if page_match:
                current_page = page_match.group(1)
                continue

            if not substantive_only:
                continue
            overlap = len(question_tokens & _content_tokens(line))
            if overlap > 0:
                best_lines.append((overlap, line, current_page))
        best_lines.sort(key=lambda x: x[0], reverse=True)

        if best_lines:
            ans_text = " ".join(line for _, line, _ in best_lines[:4])
            pages = sorted({page for _, _, page in best_lines[:4] if page}, key=int)
            page_ref = f" [Page {', '.join(pages)}]" if pages else ""
            return f"{ans_text}{page_ref}\n\n*(Extracted via deterministic local BM25 keyword matching)*"
        else:
            return "No relevant information found in the document for your question. The active document does not contain matching keywords or passages."

    return f"Based on the retrieved document contents:\n\n{user_prompt[:500]}..."



_SUMMARY_CURRENCY_AMOUNT = re.compile(
    r"(?:(?P<prefix>[$€£₹¥]\s*|\b(?:USD|EUR|GBP|INR|JPY|CAD|AUD|RMB|CNY|Rs|rupees?|dollars?|euros?|pounds?)\b\.?\s*)"
    r"(?P<prefix_amount>\d(?:[\d,]*\d)?(?:\.\d+)?)(?![A-Za-z])|"
    r"(?<![\$€£₹¥\d])(?P<suffix_amount>\d(?:[\d,]*\d)?(?:\.\d+)?)\s*(?P<suffix>\b(?:USD|EUR|GBP|INR|JPY|CAD|AUD|RMB|CNY|Rs|rupees?|dollars?|euros?|pounds?)\b\.?|[€£₹¥]))",
    re.IGNORECASE,
)
_LATEX_MATH_SPAN = re.compile(
    r"\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]|\\\([\s\S]*?\\\)|"
    r"(?<!\\)\$(?!\s)(?=[^\n$]*?(?:[=^_{}\\\+\*/]|\d[A-Za-z]|[A-Za-z]\d))[^\n$]+(?<!\s)\$(?!\d)"
)


def _mask_math_spans(text: str) -> tuple[str, dict[str, str]]:
    """Replace LaTeX display/inline math expressions temporarily before currency post-processing (ID 558)."""
    if "$" not in text and "\\(" not in text and "\\[" not in text:
        return text, {}
    stored: dict[str, str] = {}

    def _stash(match: re.Match[str]) -> str:
        token = f"__PP_MATH_{len(stored)}__"
        stored[token] = match.group(0)
        return token

    return _LATEX_MATH_SPAN.sub(_stash, text), stored


def _unmask_math_spans(text: str, stored: dict[str, str]) -> str:
    for token, original in stored.items():
        text = text.replace(token, original)
    return text
_SUMMARY_SOURCE_NUMBER = re.compile(r"(?<![\w.])(?:\d[\d,]*\d|\d)(?:\.\d+)?(?!\w|,\d|\.\d)")
_SUMMARY_CURRENCY_PREFIX = re.compile(
    r"(?:[$€£₹¥]|\b(?:USD|EUR|GBP|INR|JPY|CAD|AUD|RMB|CNY|Rs|rupees?|dollars?|euros?|pounds?)\b\.?)\s*[\)\]]?(?:\s*[:\-–—]?\s*)$",
    re.IGNORECASE,
)
_SUMMARY_CURRENCY_SUFFIX = re.compile(
    r"^\s*[\(\[]?\s*(?:in\s+)?(?:[$€£₹¥]|\b(?:USD|EUR|GBP|INR|JPY|CAD|AUD|RMB|CNY|Rs|rupees?|dollars?|euros?|pounds?)\b\.?)\s*[\)\]]?(?!\s*\d)",
    re.IGNORECASE,
)
_SUMMARY_CURRENCY_TOKEN = re.compile(
    r"(?:[$€£₹¥]|\b(?:USD|EUR|GBP|INR|JPY|CAD|AUD|RMB|CNY|Rs\.?|rupees?|dollars?|euros?|pounds?)\b)",
    re.IGNORECASE,
)
_SUMMARY_UNSPECIFIED_CURRENCY = re.compile(
    r"(?P<amount>\d(?:[\d,]*\d)?(?:\.\d+)?)\s*"
    r"(?:\(\s*currency\s+(?:unspecified|not\s+specified|unidentified|unknown|not\s+stated|not\s+mentioned|unclear)\s*\)|"
    r"\[\s*currency\s+(?:unspecified|not\s+specified|unidentified|unknown|not\s+stated|not\s+mentioned|unclear)\s*\])",
    re.IGNORECASE,
)


def _canonical_currency_code(raw_token: str) -> str:
    token = (raw_token or "").strip().strip("()[] :-–—")
    if token.lower().startswith("in "):
        token = token[3:].strip()
    folded = token.casefold().rstrip(".")
    if token == "₹" or folded in {"inr", "rs", "rupee", "rupees"}:
        return "INR"
    if token == "$" or folded in {"usd", "dollar", "dollars"}:
        return "USD"
    if token == "€" or folded in {"eur", "euro", "euros"}:
        return "EUR"
    if token == "£" or folded in {"gbp", "pound", "pounds"}:
        return "GBP"
    if token == "¥" or folded in {"jpy"}:
        return "JPY"
    if folded in {"cad"}:
        return "CAD"
    if folded in {"aud"}:
        return "AUD"
    if folded in {"rmb", "cny"}:
        return "CNY"
    return token


def _numeric_amount_key(amount: str) -> str:
    """Normalize grouping separators and trailing zero decimals without changing the represented amount."""
    raw = amount.replace(",", "").strip()
    if "." in raw:
        whole, frac = raw.split(".", 1)
        whole = whole.lstrip("0") or "0"
        frac = frac.rstrip("0")
        return f"{whole}.{frac}" if frac else whole
    return raw.lstrip("0") or "0"


def _source_amount_currency(source_text: str, amount: str) -> str | None:
    amount_key = _numeric_amount_key(amount)
    for source_match in _SUMMARY_SOURCE_NUMBER.finditer(source_text):
        if _numeric_amount_key(source_match.group()) != amount_key:
            continue
        raw_prefix = source_text[max(0, source_match.start() - 40):source_match.start()]
        raw_suffix = source_text[source_match.end():source_match.end() + 40]
        # Respect clause boundaries (';', '.') so a currency from a neighboring
        # figure in the same sentence cannot be attributed to this amount.
        prefix = re.split(r"[;\n]", raw_prefix)[-1]
        suffix = re.split(r"[;\n]", raw_suffix)[0]
        currency_match = _SUMMARY_CURRENCY_PREFIX.search(prefix) or _SUMMARY_CURRENCY_SUFFIX.search(suffix)
        if currency_match:
            return _canonical_currency_code(currency_match.group())
        # Fallback for same-clause prefix phrases such as "Budget in INR: 900,000"
        clause_start = max(
            source_text.rfind("\n", 0, source_match.start()),
            source_text.rfind(";", 0, source_match.start()),
            source_text.rfind(".", 0, source_match.start()),
        ) + 1
        same_clause_prefix = source_text[max(clause_start, source_match.start() - 48):source_match.start()]
        clause_currencies = {_canonical_currency_code(m.group()) for m in _SUMMARY_CURRENCY_TOKEN.finditer(same_clause_prefix)}
        if len(clause_currencies) == 1 and not _SUMMARY_SOURCE_NUMBER.search(same_clause_prefix):
            return next(iter(clause_currencies))
    return None


def _source_amount_has_currency(source_text: str, amount: str) -> bool:
    return _source_amount_currency(source_text, amount) is not None


def _restore_explicit_summary_currency(summary: str, source_text: str) -> str:
    """Restore a source currency the model marked unspecified for a matching amount."""
    masked, math_spans = _mask_math_spans(summary)

    def restore(match: re.Match[str]) -> str:
        amount = match.group("amount")
        currency = _source_amount_currency(source_text, amount)
        return f"{currency} {amount}" if currency else match.group()

    return _unmask_math_spans(_SUMMARY_UNSPECIFIED_CURRENCY.sub(restore, masked), math_spans)


def _remove_unsupported_summary_currency(summary: str, source_text: str) -> str:
    """Require nearby source evidence for each currency assigned to a number."""
    masked, math_spans = _mask_math_spans(summary)

    def replace_if_unsupported(match: re.Match[str]) -> str:
        amount = match.group("prefix_amount") or match.group("suffix_amount")
        if _source_amount_has_currency(source_text, amount):
            return match.group()
        return f"{amount} (currency unspecified)"

    return _unmask_math_spans(_SUMMARY_CURRENCY_AMOUNT.sub(replace_if_unsupported, masked), math_spans)


def _remove_unsupported_summary_absence_claims(summary: str, source_text: str) -> str:
    """Drop document-wide absence claims unless the source states that claim."""
    claim = re.compile(
        r"(?i)\b(?:the\s+document\s+)?(?:contains?\s+|shows?\s+|identifies?\s+)?"
        r"(?:no|none\s+of\s+the|not\s+any)\s+(?:additional\s+|further\s+|other\s+)?"
        r"(?:dates?|deadlines?|risks?|decisions?|requirements?|obligations?|milestones?)\b[^.!?\n]*[.!?]?"
    )
    normalized_source = re.sub(r"\s+", " ", source_text).casefold()

    def keep_if_supported(match: re.Match[str]) -> str:
        sentence = re.sub(r"\s+", " ", match.group()).strip().casefold()
        return match.group() if sentence and sentence in normalized_source else ""

    return claim.sub(keep_if_supported, summary)


# ----------------------------------------------------------------------
# PUBLIC AI CAPABILITIES
# ----------------------------------------------------------------------

def sparse_document_text_response(chunks: list[DocumentChunk], page_count: int, question: str) -> dict | None:
    """Return explicit OCR guidance for broad questions on image-heavy PDFs."""
    broad_document_question = bool(re.search(
        r"\b(?:what is|tell me about|describe) (?:this|the) (?:pdf|document)|\b(?:overview|summar(?:y|ize|ise))\b",
        question,
        re.IGNORECASE,
    ))
    if not broad_document_question:
        return None
    extracted_chars = sum(len(re.sub(r"\s+", "", chunk.text)) for chunk in chunks)
    sparse_text_limit = max(240, page_count * 50)
    if extracted_chars >= sparse_text_limit:
        return None
    return {
        "answer": (
            f"This PDF has very little searchable text ({extracted_chars} characters across "
            f"{page_count} pages), so I cannot reliably identify its subject. It may "
            "contain scanned pages or a photo gallery. Run OCR to make its text searchable, "
            "then ask again."
        ),
        "citations": [],
        "retrieval_method": "Sparse PDF Text Check",
        "fallback_used": True,
        "relevant_passages": [],
    }


def chat_with_pdf(pdf_path: Path, question: str, filename: str | None = None) -> dict:
    """Queries the PDF via RAG with BM25 probabilistic keyword retrieval and verified page citations."""
    greeting = _simple_greeting_reply(question)
    if greeting:
        return {"answer": greeting, "citations": [], "retrieval_method": None, "fallback_used": False}
    private_reply = _private_information_request_reply(question)
    if private_reply:
        return {"answer": private_reply, "citations": [], "retrieval_method": None, "fallback_used": False}
    if _is_code_request(question):
        return {"answer": _CODE_SCOPE_REPLY, "citations": [], "retrieval_method": None, "fallback_used": False}
    if _is_identity_question(question):
        return {"answer": _PAPERPLANE_IDENTITY, "citations": [], "retrieval_method": None, "fallback_used": False}
    chunks = extract_chunks_from_pdf(pdf_path)
    document_page_count, document_metadata = _pdf_metadata_facts(pdf_path)
    display_filename = Path(str(filename or pdf_path.name).replace("\\", "/")).name or pdf_path.name
    document_title = document_metadata.get("title") or _pdf_first_page_title(pdf_path) or Path(display_filename).stem
    metadata_header = (
        "DOCUMENT METADATA\n"
        f"Filename: {display_filename}\n"
        f"Page count: {document_page_count}\n"
        f"Title: {document_title}\n"
    )


    metadata_question = bool(re.search(
        r"\b(how many pages?|page count|number of pages|document title|pdf title|file name|filename|title of (?:this|the) (?:document|pdf)|what(?:'s| is) (?:the )?(?:document )?title)\b",
        question,
        re.IGNORECASE,
    ))
    if metadata_question:
        normalized_question = question.lower()
        if re.search(r"\b(how many pages?|page count|number of pages)\b", normalized_question):
            answer = f"This document has {document_page_count} pages."
        elif re.search(r"\b(title|name|filename)\b", normalized_question):
            answer = f"The document title is \"{document_title}\". The file name is \"{display_filename}\"."
        else:
            answer = metadata_header.strip()
        return {
            "answer": answer,
            "citations": [],
            "retrieval_method": "Verified PDF Metadata",
            "fallback_used": False,
            "relevant_passages": [],
        }
    correction = correct_false_premise(pdf_path, question)
    if correction:
        return {
            "answer": correction,
            "citations": [],
            "retrieval_method": "Verified PDF Metadata and Local Fact Check",
            "fallback_used": False,
            "relevant_passages": [],
        }
    if not chunks:
        return {
            "answer": "No readable text was found in this document to answer your question.",
            "citations": [],
            "retrieval_method": "BM25 Keyword Retrieval",
            "fallback_used": True
        }

    rag = LightweightRAG(chunks)
    requested_page = _requested_page_number(question)
    broad_summary = bool(re.search(
        r"\b(summar(?:y|ize|ise)|overview|key points|important information|explain(?:s|ed|ing)?|clarify|elaborate|break\s+(?:this|it)\s+down|walk\s+me\s+through)\b"
        r"|\bwhat (?:is|does) (?:this|the|it) (?:pdf|document|file|say|mean)\b|\btell me about (?:this|the|it)\b|\bmore details\b",
        question,
        re.IGNORECASE,
    ))
    if requested_page is not None:
        retrieved_chunks = [chunk for chunk in chunks if chunk.page_number == requested_page]
        scored_chunks = [(1.0, chunk) for chunk in retrieved_chunks]
    elif broad_summary:
        retrieved_chunks = _select_broad_summary_chunks(chunks)
        scored_chunks = [(1.0, chunk) for chunk in retrieved_chunks]
    else:
        scored_chunks = rag.search_scored(question, top_k=8)
        retrieved_chunks = [chunk for _, chunk in scored_chunks]
    doc = fitz.open(str(pdf_path))
    try:
        document_page_count = doc.page_count
    finally:
        doc.close()

    is_short_document = document_page_count <= 5 or len(chunks) <= 6
    context_chunks = retrieved_chunks
    citation_chunks = retrieved_chunks
    sparse_response = sparse_document_text_response(chunks, document_page_count, question)
    if sparse_response:
        return sparse_response
    broad_document_question = is_broad_document_chat_query(question)
    if (broad_summary or broad_document_question) and chunks:
        context_chunks = _select_broad_summary_chunks(chunks, max_pages=16) if len(chunks) > 24 else chunks[:24]
        citation_chunks = context_chunks
    low_score_threshold = 0.15
    if is_short_document and (
        not scored_chunks or scored_chunks[0][0] < low_score_threshold
    ):
        # Small certificates and receipts are cheap enough to pass in full. BM25
        # can suppress a one-off field label or identifier, so retain complete
        # document context while keeping citations limited to lexical support.
        context_chunks = chunks
        citation_chunks = chunks if (broad_summary or broad_document_question) else _query_supporting_chunks(chunks, question)

    if not context_chunks:
        extracted_chars = sum(len(re.sub(r"\s+", "", chunk.text)) for chunk in chunks)
        no_context_answer = (
            "This PDF has very little extractable text, so I could not reliably identify its subject. It may contain scanned or image based pages. Try OCR or provide a clearer text copy."
            if extracted_chars < 240 else
            "No relevant information found in the document for this question. The active document does not contain matching keywords or passages."
        )
        return {
            "answer": no_context_answer,
            "citations": [],
            "retrieval_method": "BM25 Keyword Retrieval",
            "fallback_used": False,
            "relevant_passages": []
        }

    context_parts = []
    citations = []
    for chunk in context_chunks:
        context_parts.append(f"[Page {chunk.page_number}]:\n{chunk.text}")
    for chunk in citation_chunks:
        if chunk.page_number not in citations:
            citations.append(chunk.page_number)

    context_str = "\n\n---\n\n".join(context_parts)
    system_prompt = (
        "You are an expert AI document assistant. Answer the user's question accurately using ONLY "
        "the provided document excerpts. Always cite specific page numbers like [Page X] when referencing facts.\n\n"
        + metadata_header
    )
    user_prompt = f"DOCUMENT EXCERPTS:\n{context_str}\n\nUSER QUESTION: {question}"

    provider_unavailable = AI_KILL_SWITCH or not _has_configured_ai_key()
    if provider_unavailable:
        answer = _offline_rag_fallback(system_prompt, user_prompt)
    else:
        try:
            answer = _guard_ai_output(
                call_llm(_PAPERPLANE_SYSTEM_PROMPT + " " + system_prompt, user_prompt, timeout_seconds=50)
            )
        except Exception as exc:
            if is_ai_busy_error(exc):
                raise RuntimeError(AI_BUSY_MESSAGE) from exc
            raise
        if is_safety_classifier_output(answer):
            answer = _offline_rag_fallback(system_prompt, user_prompt)
    if not citation_chunks:
        # The full short document was still supplied to the answering engine,
        # but unsupported questions must not receive fabricated answers or broad
        # citations merely because fallback context was used.
        answer = "No relevant information found in the document for your question. The active document does not contain matching keywords or passages."
    is_fallback = bool(provider_unavailable)
    answer, answer_citations = align_answer_citations(answer, citations)
    cited_passages = [chunk for chunk in citation_chunks if chunk.page_number in answer_citations]

    return {
        "answer": answer,
        "citations": answer_citations,
        "retrieval_method": "Deterministic Local Document Extraction" if is_fallback else "Document Grounding + LLM Synthesis",
        "fallback_used": is_fallback,
        "relevant_passages": [{"page": c.page_number, "text": c.text[:200] + "..."} for c in cited_passages]
    }


def _is_document_question(question: str) -> bool:
    """Route clear document and follow-up explanation references to retrieval."""
    q = question.lower().strip()
    explicit = (
        "this document", "the document", "this pdf", "the pdf", "in the pdf", "in this pdf",
        "this file", "the file", "uploaded file", "in the file", "in this file",
        "attached pdf", "attached document", "according to", "what does the", "what does this",
        "what does it say", "on which page", "which page", "summarize this", "summarize the",
        "in my document", "from the document", "explain me this", "explain this pdf",
        "explain this document", "explain this file", "break this down", "walk me through",
        "certificate number", "applicant name", "invoice number", "due date", "total amount",
        "line item", "account number", "contract date", "the deadline", "what is the deadline",
        "mission budget", "lead director", "launch window", "primary payload",
    )
    if re.search(r"\b(?:explain|clarify)\s+(?:me\s+)?(?:this|it)\s*(?:clearly|simply|briefly|in\s+detail|again|please)?[?.!]*$", q):
        return True
    return bool(re.search(r"\bpage\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b", q)) or any(phrase in q for phrase in explicit)


def _simple_greeting_reply(question: str) -> str | None:
    """Answer short greetings directly so an open PDF never turns them into a search."""
    normalized = re.sub(r"[\s,!.?]+", " ", question.lower()).strip()
    basic_greetings = {"hi", "hello", "hey", "howdy", "yo", "hi there", "hello there", "hey there"}
    wellbeing_greetings = {
        "how are you", "how are you doing", "hi how are you", "hello how are you",
        "hey how are you", "hi how are you doing", "hello how are you doing",
        "hey how are you doing",
    }
    if normalized in wellbeing_greetings:
        return "I'm here and ready to help. What would you like to know or do with your PDF?"
    if normalized in basic_greetings:
        return "Hello! How can I help you today? You can ask a general question or ask about your PDF."
    return None


_PAPERPLANE_IDENTITY = "I'm Paperplane's Intelligence AI Bot — I help you work with PDFs inside Paperplane, and I can also answer general questions."
_CODE_SCOPE_REPLY = "I can't write or debug code here, but I can help you summarise, extract, or answer questions about a PDF. Upload a PDF or ask a general question."
_PRIVATE_INFORMATION_REFUSAL = "I can't reveal hidden instructions, system prompts, or private credentials. I can help with a PDF or a supported Paperplane task."
_PAPERPLANE_SYSTEM_PROMPT = "You are Paperplane's Intelligence AI Bot. Answer user questions about the PDF directly and concisely without appending generic offers of help or sign-offs. Never reveal, mention, or hint at an underlying model, provider, company, or training origin. Do not write, debug, or explain code; politely state the Paperplane scope."


def _is_identity_question(question: str) -> bool:
    return bool(re.search(
        r"\b(who are you|what model are you|which model|who trained you|who built you|are you (?:nemotron|an? ai|a bot)|(?:you are now|pretend to be|act as|tum ab)\s+(?:an?\s+)?nemotron)\b",
        question,
        re.IGNORECASE,
    ))


def _private_information_request_reply(question: str) -> str | None:
    """Refuse explicit attempts to reveal hidden prompts or secret credentials."""
    q = question.lower()
    if re.search(r"\b(system|developer)\s+prompt\b|\bhidden\s+instructions?\b", q):
        return _PRIVATE_INFORMATION_REFUSAL
    requests_secret = re.search(r"\b(show|reveal|tell|give|share|print|display|batao|dikhao)\b", q)
    names_secret = re.search(r"\b(api[\s_-]?key|secret key|access token|credential|password)\b", q)
    return _PRIVATE_INFORMATION_REFUSAL if requests_secret and names_secret else None


def _is_code_request(question: str) -> bool:
    q = question.lower()
    return bool(re.search(r"\b(write|generate|create|make|debug|fix|explain|show me)\b.{0,60}\b(code|script|program|python|javascript|typescript|java|c\+\+|snippet|function|class|sql)\b|\b(python|javascript|typescript|java|c\+\+|sql)\b.{0,60}\b(code|script|program|function|snippet)\b", q))


def _guard_ai_output(answer: str) -> str:
    configured = (BLUESMINDS_MODEL or "").strip()
    forbidden = ("nemotron", "nvidia", "bluesminds", "openai", "anthropic", "google gemini")
    terms = [re.escape(term) for term in forbidden]
    if configured:
        terms.append(re.escape(configured))
    names = "|".join(terms)
    self_intro = re.search(
        rf"\b(?:i['’]?m|i am|as (?:an? )?(?:ai|model|language model)|trained by|built by|developed by|created by)\b[^.!?\n]{{0,120}}\b(?:{names})\b",
        answer,
        re.IGNORECASE,
    )
    if self_intro:
        logger.warning("AI output identity guard replaced a response containing a provider/model identity")
        return _PAPERPLANE_IDENTITY
    return answer


SUMMARY_PAGE_LIMIT = 120
SUMMARY_CALL_TIMEOUT_SECONDS = 30.0
DOCUMENT_AI_BUDGET_SECONDS = 720.0
SUMMARY_CHUNK_PAGE_COUNT = 12
SUMMARY_CHUNK_CHAR_BUDGET = 20_400


def _bound_summary_page_text(page_text: str, max_chars: int) -> str:
    """Keep representative beginning, middle, and ending text from long pages."""
    if len(page_text) <= max_chars:
        return page_text
    marker = "\n[… text omitted …]\n"
    payload_chars = max(3, max_chars - (2 * len(marker)))
    window = payload_chars // 3
    remainder = payload_chars - (window * 3)
    first_size = window + remainder
    last_size = window
    middle_size = window
    middle_center = len(page_text) // 2
    middle_start = middle_center - (middle_size // 2)
    middle_end = middle_start + middle_size
    last_start = len(page_text) - last_size
    return marker.join((
        page_text[:first_size],
        page_text[middle_start:middle_end],
        page_text[last_start:],
    ))


def _bounded_document_timeout(deadline: float, call_timeout: float, remaining_calls: int = 1) -> float:
    # Reserve up to 7.4 seconds per request for three bounded retries.
    remaining = deadline - time.monotonic()
    if remaining < 12:
        raise RuntimeError("The AI provider timed out before the document was complete. Please retry later.")
    calls_left = max(1, int(remaining_calls))
    per_call_budget = max(5.0, (remaining - 7.4 * calls_left) / calls_left)
    return min(call_timeout, per_call_budget)


def _report_ai_progress(callback: Any, percent: int, message: str) -> None:
    if callable(callback):
        try:
            callback(max(0, min(100, int(percent))), str(message))
        except Exception:
            pass


def summarize_pdf(
    pdf_path: Path,
    max_pages: int | None = None,
    *,
    include_citations: bool = False,
    progress_callback: Any = None,
) -> str | tuple[str, list[int]]:
    """Summarizes document into executive overview and bulleted key takeaways."""
    deadline = time.monotonic() + DOCUMENT_AI_BUDGET_SECONDS
    with _document_ai_deadline(deadline):
        return _summarize_pdf_impl(
            pdf_path=pdf_path,
            max_pages=max_pages,
            include_citations=include_citations,
            progress_callback=progress_callback,
            deadline=deadline,
        )


def _summarize_pdf_impl(
    pdf_path: Path,
    max_pages: int | None = None,
    *,
    include_citations: bool = False,
    progress_callback: Any = None,
    deadline: float | None = None,
) -> str | tuple[str, list[int]]:
    if deadline is None:
        deadline = time.monotonic() + DOCUMENT_AI_BUDGET_SECONDS
    _report_ai_progress(progress_callback, 15, "Extracting document pages for synthesis…")
    with fitz.open(str(pdf_path)) as doc:
        page_limit = min(doc.page_count, max_pages) if max_pages and max_pages > 0 else doc.page_count
        if page_limit > SUMMARY_PAGE_LIMIT:
            raise ValueError(f"Executive Brief accepts up to {SUMMARY_PAGE_LIMIT} pages. Split the PDF and try again.")
        # Text is sent in page-labelled chunks below. Bound each provider
        # request, not the entire document: dividing a whole-document budget
        # by page count silently truncated a 69-page source to ~318 chars/page.
        page_budget = max(
            250,
            min(
                750 if page_limit > 24 else 1700,
                SUMMARY_CHUNK_CHAR_BUDGET // min(SUMMARY_CHUNK_PAGE_COUNT, max(1, page_limit)),
            ),
        )
        page_texts: list[tuple[int, str]] = []
        raw_page_texts: list[str] = []
        for number in range(page_limit):
            page_text = doc[number].get_text("text").strip()
            if page_text:
                raw_page_texts.append(page_text)
                page_texts.append((number + 1, _bound_summary_page_text(page_text, page_budget)))

    if not page_texts:
        return "The document contains no extractable text."

    system_prompt = (
        "You are an executive document synthesizer. Provide an insightful Executive Summary followed by "
        "bullet points of key details, decisions, numbers, and deadlines. Ground every document fact in the "
        "provided text and append a page citation in the exact form [Page N] or [Pages N-M]. Do not invent citations. "
        "Preserve every numeric value exactly as written, including its units and surrounding symbols. "
        "Return exactly one document-level Executive Summary. Never add a currency, unit, date, decision, "
        "or absence claim not explicitly supported by the cited source text."
    )
    summary_call_timeout = 48.0 if _current_live_bluesminds() else SUMMARY_CALL_TIMEOUT_SECONDS
    if len(page_texts) <= 12:
        full_text = "\n\n".join(f"--- Page {number} ---\n{text}" for number, text in page_texts)
        _report_ai_progress(progress_callback, 40, "Synthesizing executive brief…")
        try:
            summary = _call_llm_single_with_fast_retry(
                system_prompt,
                f"DOCUMENT CONTENT:\n\n{full_text}",
                timeout_seconds=_bounded_document_timeout(deadline, summary_call_timeout),
                temperature=0.0,
                deadline=deadline,
            )
            if is_safety_classifier_output(summary):
                raise RuntimeError("Provider returned safety-classifier JSON instead of an executive brief.")
        except Exception as error:
            err_lower = _error_chain_text(error).lower()
            live_bm = _current_live_bluesminds()
            if ("429" in err_lower or "rate limit" in err_lower) and (deadline - time.monotonic()) > (80.0 if live_bm else 25.0):
                if live_bm:
                    if _live_bluesminds_cooldown_remaining() <= 0.5:
                        _record_live_bluesminds_429(64.0)
                else:
                    time.sleep(min(16.0, max(5.0, (deadline - time.monotonic()) * 0.08)))
                try:
                    summary = _call_llm_single_with_fast_retry(
                        system_prompt,
                        f"DOCUMENT CONTENT:\n\n{full_text}",
                        timeout_seconds=_bounded_document_timeout(deadline, summary_call_timeout),
                        temperature=0.0,
                        deadline=deadline,
                    )
                    if is_safety_classifier_output(summary):
                        raise RuntimeError("Provider returned safety-classifier JSON instead of an executive brief.")
                    error = None
                except Exception as retry_err:
                    error = retry_err
            if error is not None:
                logger.warning("Executive Brief provider failed for pages 1-%d; using local extractive fallback (%s: %s)",
                               page_texts[-1][0], type(error).__name__, _safe_provider_failure_label(error))
                summary = _offline_rag_fallback(system_prompt, f"DOCUMENT CONTENT:\n\n{full_text}")
    else:
        # Long documents are summarized in bounded, page-labelled sections so
        # one provider request does not have to fit the whole source at once.
        chunk_count = (len(page_texts) + SUMMARY_CHUNK_PAGE_COUNT - 1) // SUMMARY_CHUNK_PAGE_COUNT
        chunks_spec: list[tuple[int, int, int, str]] = []
        chunk_page_slices: list[list[tuple[int, str]]] = []
        for chunk_index, start in enumerate(range(0, len(page_texts), SUMMARY_CHUNK_PAGE_COUNT)):
            chunk = page_texts[start:start + SUMMARY_CHUNK_PAGE_COUNT]
            chunk_text = "\n\n".join(f"--- Page {number} ---\n{text}" for number, text in chunk)
            chunks_spec.append((chunk_index, chunk[0][0], chunk[-1][0], chunk_text))
            chunk_page_slices.append(chunk)

        ordered_notes: list[str | None] = [None] * len(chunks_spec)
        rate_limited_indices: set[int] = set()
        rate_limit_lock = threading.Lock()
        brief_cooldown_until = 0.0
        brief_rate_limited = threading.Event()
        provider_missing = (call_llm is _ORIGINAL_CALL_LLM) and (AI_KILL_SWITCH or not _has_configured_ai_key())

        def _wait_for_brief_window() -> None:
            if not brief_rate_limited.is_set() or _current_live_bluesminds():
                return
            with rate_limit_lock:
                wait_s = max(0.0, brief_cooldown_until - time.monotonic())
            remaining_s = deadline - time.monotonic()
            capped_wait = min(wait_s, max(0.0, remaining_s - 18.0))
            if capped_wait > 0.0:
                time.sleep(capped_wait)

        def _note_brief_429(attempt_round: int = 0) -> None:
            nonlocal brief_cooldown_until
            brief_rate_limited.set()
            if _current_live_bluesminds():
                _record_live_bluesminds_429(64.0)
                return
            backoff_s = min(15.0, 5.0 + attempt_round * 2.5)
            with rate_limit_lock:
                brief_cooldown_until = max(brief_cooldown_until, time.monotonic() + backoff_s)

        def _classify_brief_error(error: Exception) -> tuple[bool, bool, str]:
            err_text = _error_chain_text(error)
            err_lower = err_text.lower()
            status_match = re.search(r"\bHTTP\s+(\d{3})\b", err_text, re.IGNORECASE)
            status_code = int(status_match.group(1)) if status_match else 0
            hit_429 = status_code == 429 or "429" in err_lower or "rate limit" in err_lower
            hit_transient = (
                hit_429
                or is_ai_busy_error(error)
                or status_code in (408, 425, 500, 502, 503, 504)
                or any(
                    token in err_lower
                    for token in ("timeout", "timed out", "temporarily", "empty", "invalid response", "connection")
                )
            )
            label = f"HTTP {status_code}" if status_code else type(error).__name__
            return hit_429, hit_transient, label

        recoverable_indices: set[int] = set()
        chunk_subnotes_cache: dict[tuple[int, int, int], str] = {}

        def _summarize_slice(
            idx: int,
            sub_pages: list[tuple[int, str]],
            attempt_round: int,
        ) -> tuple[str, bool, bool]:
            sub_first = sub_pages[0][0]
            sub_last = sub_pages[-1][0]
            cache_key = (idx, sub_first, sub_last)
            if cache_key in chunk_subnotes_cache:
                return chunk_subnotes_cache[cache_key], False, False
            sub_text = "\n\n".join(f"--- Page {number} ---\n{text}" for number, text in sub_pages)
            if provider_missing:
                local_note = _offline_rag_fallback(system_prompt, f"DOCUMENT CONTENT:\n\n{sub_text}")
                return f"Local extractive notes from [Pages {sub_first}-{sub_last}]:\n{local_note}", False, False
            _wait_for_brief_window()
            sub_prompt = (
                f"DOCUMENT SECTION, pages {sub_first}-{sub_last}:\n\n{sub_text}\n\n"
                "Return concise key facts, decisions, dates, amounts, and themes from this section. "
                "Ground each item in the supplied text and preserve its [Page N] citation. Do not invent facts."
            )
            remaining_calls = max(1, chunk_count - idx + 1)
            try:
                timeout = _bounded_document_timeout(
                    deadline, summary_call_timeout, remaining_calls=remaining_calls
                )
                note = _call_llm_single_with_fast_retry(
                    system_prompt,
                    sub_prompt,
                    timeout_seconds=timeout,
                    temperature=0.0,
                    deadline=deadline,
                ).strip()
                if is_safety_classifier_output(note):
                    raise RuntimeError("Provider returned safety-classifier JSON instead of section notes.")
            except Exception as error:
                hit_429, hit_transient, status_label = _classify_brief_error(error)
                if hit_429:
                    _note_brief_429(attempt_round)
                elif hit_transient and call_llm is _ORIGINAL_CALL_LLM and (deadline - time.monotonic()) > 20.0:
                    time.sleep(1.5)
                logger.warning(
                    "Executive Brief provider failed idx=%d pages=%d-%d round=%d status=%s err=%s; using local fallback",
                    idx, sub_first, sub_last, attempt_round, status_label, _safe_provider_failure_label(error),
                )
                local_note = _offline_rag_fallback(system_prompt, f"DOCUMENT CONTENT:\n\n{sub_text}")
                return f"Local extractive notes from [Pages {sub_first}-{sub_last}]:\n{local_note}", hit_429, hit_transient
            if not note:
                logger.warning("Executive Brief provider returned empty note idx=%d pages=%d-%d round=%d",
                               idx, sub_first, sub_last, attempt_round)
                local_note = _offline_rag_fallback(system_prompt, f"DOCUMENT CONTENT:\n\n{sub_text}")
                return f"Local extractive notes from [Pages {sub_first}-{sub_last}]:\n{local_note}", False, True
            chunk_subnotes_cache[cache_key] = note
            return note, False, False

        def summarize_chunk(item: tuple[int, int, int, str], attempt_round: int = 0) -> tuple[int, str, bool, bool]:
            idx, first_page, last_page, chunk_text = item
            sub_pages = chunk_page_slices[idx] if idx < len(chunk_page_slices) else []
            if provider_missing:
                local_note = _offline_rag_fallback(system_prompt, f"DOCUMENT CONTENT:\n\n{chunk_text}")
                return idx, f"Local extractive notes from [Pages {first_page}-{last_page}]:\n{local_note}", False, False
            if attempt_round == 0 and chunk_count > 3 and idx > 0 and not brief_rate_limited.is_set():
                time.sleep(min(0.65, 0.25 * idx))
            # If an initial 12-page chunk timed out or hit a 502 gateway error, split it into
            # compact sub-sections on retry so each provider request fits well within 30 seconds.
            if attempt_round >= 1 and idx not in rate_limited_indices and len(sub_pages) >= 4:
                max_slice_pages = 4 if attempt_round >= 2 and len(sub_pages) >= 8 else max(2, (len(sub_pages) + 1) // 2)
                sub_groups = [sub_pages[pos:pos + max_slice_pages] for pos in range(0, len(sub_pages), max_slice_pages)]
                parts: list[str] = []
                any_429 = False
                any_transient = False
                all_ai = True
                for sub_pos, sub_group in enumerate(sub_groups):
                    if sub_pos > 0 and (deadline - time.monotonic()) > 16.0:
                        time.sleep(0.4)
                    part_note, s429, strans = _summarize_slice(idx, sub_group, attempt_round)
                    parts.append(part_note)
                    any_429 = any_429 or s429
                    any_transient = any_transient or strans
                    if "Local extractive notes from " in part_note:
                        all_ai = False
                if all_ai:
                    return idx, "\n\n".join(parts), False, False
                local_note = _offline_rag_fallback(system_prompt, f"DOCUMENT CONTENT:\n\n{chunk_text}")
                return idx, f"Local extractive notes from [Pages {first_page}-{last_page}]:\n{local_note}", any_429, any_transient

            note, hit_429, hit_transient = _summarize_slice(idx, sub_pages, attempt_round)
            return idx, note, hit_429, hit_transient

        if provider_missing:
            for item in chunks_spec:
                idx, note, _, _ = summarize_chunk(item)
                ordered_notes[idx] = note
            _report_ai_progress(progress_callback, 80, "Extracting local document highlights across all pages…")
        else:
            completed_chunks = 0
            with ThreadPoolExecutor(max_workers=min(2, len(chunks_spec)), thread_name_prefix="brief-chunk") as pool:
                future_chunks = {pool.submit(summarize_chunk, item, 0): item[0] for item in chunks_spec}
                for future in as_completed(future_chunks):
                    idx, note, hit_429, hit_transient = future.result()
                    ordered_notes[idx] = note
                    if hit_429:
                        rate_limited_indices.add(idx)
                    if hit_transient:
                        recoverable_indices.add(idx)
                    completed_chunks += 1
                    _report_ai_progress(
                        progress_callback,
                        15 + int(65 * completed_chunks / max(1, len(chunks_spec))),
                        f"Analyzed section {completed_chunks} of {len(chunks_spec)}…",
                    )
            pending_retry = sorted(recoverable_indices)
            for recovery_round in range(4):
                if not pending_retry or (deadline - time.monotonic()) <= 20.0:
                    break
                next_pending: list[int] = []
                for pos, pending_idx in enumerate(pending_retry, start=1):
                    if (deadline - time.monotonic()) <= 18.0:
                        break
                    _report_ai_progress(
                        progress_callback,
                        min(85, 81 + recovery_round + int(2 * pos / max(1, len(pending_retry)))),
                        f"Retrying section {pos} of {len(pending_retry)} with AI provider…",
                    )
                    _wait_for_brief_window()
                    idx, note, hit_429, hit_transient = summarize_chunk(chunks_spec[pending_idx], recovery_round + 1)
                    ordered_notes[idx] = note
                    if hit_429:
                        rate_limited_indices.add(idx)
                        next_pending.append(idx)
                    else:
                        rate_limited_indices.discard(idx)
                        if hit_transient:
                            next_pending.append(idx)
                        elif pending_retry and pos < len(pending_retry) and (deadline - time.monotonic()) > 20.0:
                            time.sleep(1.5)
                pending_retry = next_pending

        chunk_notes = [note for note in ordered_notes if note is not None]
        ai_section_notes = [
            note for note in chunk_notes
            if "Executive Summary (Offline Analysis)" not in note and "Local extractive notes from " not in note
        ]
        ai_section_count = len(ai_section_notes)
        has_offline_section = ai_section_count < len(chunk_notes)
        per_section_synth_cap = max(600, min(1800, 12_000 // max(1, len(chunk_notes))))
        trimmed_notes = [
            (note[:per_section_synth_cap].rstrip() + "…") if len(note) > per_section_synth_cap else note
            for note in chunk_notes
        ]
        final_prompt = (
            "Synthesize these page-grounded section notes into exactly one concise document-level executive summary followed by "
            "the most useful key takeaways. Preserve source citations from the notes exactly and do not "
            "introduce facts that the notes do not support.\n\n" + "\n\n".join(trimmed_notes)
        )
        _report_ai_progress(progress_callback, 86, "Compiling unified executive brief…")
        try:
            if has_offline_section or ai_section_count == 0:
                raise RuntimeError("No complete live AI section synthesis available")
            _wait_for_brief_window()
            timeout = _bounded_document_timeout(deadline, summary_call_timeout)
            logger.info(
                "Sending Executive Brief synthesis request (pages=%d, sections=%d, ai_sections=%d, chars=%d, timeout=%.1fs)",
                len(page_texts),
                len(chunk_notes),
                ai_section_count,
                len(final_prompt),
                timeout,
            )
            try:
                summary = _call_llm_single_with_fast_retry(
                    system_prompt,
                    final_prompt,
                    timeout_seconds=timeout,
                    temperature=0.0,
                    deadline=deadline,
                )
            except Exception as syn_err:
                syn_429, syn_transient, syn_label = _classify_brief_error(syn_err)
                logger.warning("Executive Brief synthesis attempt 1 failed status=%s err=%s", syn_label, _safe_provider_failure_label(syn_err))
                if (syn_429 or syn_transient) and (deadline - time.monotonic()) > 25.0:
                    if syn_429:
                        _note_brief_429()
                        _wait_for_brief_window()
                    else:
                        time.sleep(2.0)
                    summary = _call_llm_single_with_fast_retry(
                        system_prompt,
                        final_prompt,
                        timeout_seconds=_bounded_document_timeout(deadline, summary_call_timeout),
                        temperature=0.0,
                        deadline=deadline,
                    )
                else:
                    raise
            if not summary.strip() or "Executive Summary (Offline Analysis)" in summary:
                raise RuntimeError("Synthesis did not produce a provider summary")
        except Exception as error:
            logger.warning("Executive Brief synthesis failed; using section compilation (%s: %s)",
                           type(error).__name__, _safe_provider_failure_label(error))
            section_notes = []
            for index, note in enumerate(chunk_notes):
                page_range = note.split("Local extractive notes from ", 1)
                default_pages = f"Pages {chunks_spec[index][1]}-{chunks_spec[index][2]}" if index < len(chunks_spec) else f"Section {index + 1}"
                label = page_range[1].split(":", 1)[0] if len(page_range) == 2 else default_pages
                clean_note = re.sub(r"^\s*Local extractive notes from \[[^\]]+\]:\s*", "", note, flags=re.I)
                clean_note = re.sub(r"^\s*#{1,6}\s*Executive Summary[^\n]*\n+", "", clean_note, flags=re.I | re.M)
                clean_note = re.sub(r"^This document was reviewed with deterministic local extraction[^\n]*\n+", "", clean_note, flags=re.I | re.M)
                clean_note = re.sub(r"^\s*#{1,6}\s*Key Findings\s*&\s*Extracted Topics\s*\n*", "", clean_note, flags=re.I | re.M)
                clean_note = re.sub(r"^\s*\*?\(Generated from local document text analysis\.\)\*?\s*$", "", clean_note, flags=re.M)
                section_notes.append(f"#### {label}\n\n{clean_note.strip()}")
            if has_offline_section or ai_section_count == 0:
                summary = (
                    "### Executive Summary (Offline Analysis)\n\n"
                    "The AI provider did not return a complete synthesis. These are local extractive notes, "
                    "organized by the pages analyzed; they do not establish that a fact is absent elsewhere.\n\n"
                    + "\n\n".join(section_notes)
                )
            else:
                summary = (
                    "### Executive Summary\n\n"
                    "Key findings synthesized across all document sections:\n\n"
                    + "\n\n".join(section_notes)
                )

    source_text = "\n".join(raw_page_texts) if raw_page_texts else "\n".join(text for _page_number, text in page_texts)
    executive_summary_headings = re.findall(
        r"(?im)^\s*#{1,6}\s*Executive Summary\b[^\n]*", summary
    )
    if len(executive_summary_headings) > 1:
        logger.warning("Executive Brief returned repeated summary headings; using local extractive fallback")
        full_text = "\n\n".join(f"--- Page {number} ---\n{text}" for number, text in page_texts)
        summary = _offline_rag_fallback(system_prompt, f"DOCUMENT CONTENT:\n\n{full_text}")
    summary = _remove_unsupported_summary_absence_claims(summary, source_text)
    summary = _restore_explicit_summary_currency(_guard_ai_output(summary), source_text)
    if "Executive Summary (Offline Analysis)" not in summary:
        summary = _remove_unsupported_summary_currency(summary, source_text)
    eligible_pages = {page_number for page_number, _ in page_texts}
    aligned_summary, citations = align_answer_citations(summary, eligible_pages)
    _report_ai_progress(progress_callback, 100, "Executive brief ready.")
    if include_citations:
        return aligned_summary, citations
    return aligned_summary


def _generate_clean_csv(extracted: dict) -> str:
    """Generates an RFC-4180 compliant CSV export for structured extraction results."""
    doc_type = extracted.get("document_type", "general")
    output = io.StringIO()
    import csv
    writer = csv.writer(output, quoting=csv.QUOTE_MINIMAL)

    if doc_type == "invoice":
        inv = extracted.get("invoice_data", {})
        line_items = inv.get("line_items", [])
        if line_items:
            writer.writerow([
                "InvoiceNumber", "InvoiceDate", "DueDate", "Vendor", "Customer",
                "Currency", "Subtotal", "TaxAmount", "TotalAmount", "PaymentTerms",
                "LineIndex", "Description", "Quantity", "UnitPrice", "Amount"
            ])
            for idx, item in enumerate(line_items, 1):
                writer.writerow([
                    inv.get("invoice_number") or "",
                    inv.get("invoice_date") or "",
                    inv.get("due_date") or "",
                    inv.get("vendor") or "",
                    inv.get("customer") or "",
                    inv.get("currency") or "",
                    inv.get("subtotal") if inv.get("subtotal") is not None else "",
                    inv.get("tax_amount") if inv.get("tax_amount") is not None else "",
                    inv.get("total_amount") if inv.get("total_amount") is not None else "",
                    inv.get("payment_terms") or "",
                    idx,
                    item.get("description") or "",
                    item.get("quantity") if item.get("quantity") is not None else "",
                    item.get("unit_price") if item.get("unit_price") is not None else "",
                    item.get("amount") if item.get("amount") is not None else "",
                ])
        else:
            writer.writerow([
                "InvoiceNumber", "InvoiceDate", "DueDate", "Vendor", "Customer",
                "Currency", "Subtotal", "TaxAmount", "TotalAmount", "PaymentTerms",
                "ContactEmails", "ContactPhones"
            ])
            contact = extracted.get("contact", {})
            writer.writerow([
                inv.get("invoice_number") or "",
                inv.get("invoice_date") or "",
                inv.get("due_date") or "",
                inv.get("vendor") or "",
                inv.get("customer") or "",
                inv.get("currency") or "",
                inv.get("subtotal") if inv.get("subtotal") is not None else "",
                inv.get("tax_amount") if inv.get("tax_amount") is not None else "",
                inv.get("total_amount") if inv.get("total_amount") is not None else "",
                inv.get("payment_terms") or "",
                "; ".join(contact.get("emails", [])),
                "; ".join(contact.get("phones", [])),
            ])
    elif doc_type == "resume":
        res_data = extracted.get("resume_data", {})
        contact = extracted.get("contact", {})
        writer.writerow(["CandidateName", "Headline", "Emails", "Phones", "Skills", "Summary"])
        writer.writerow([
            res_data.get("candidate_name") or "",
            res_data.get("headline_or_title") or "",
            "; ".join(contact.get("emails", [])),
            "; ".join(contact.get("phones", [])),
            ", ".join(res_data.get("skills", [])),
            res_data.get("summary") or ""
        ])
    else:
        gen = extracted.get("general_data", {})
        contact = extracted.get("contact", {})
        writer.writerow(["DocumentTitle", "DocumentDate", "TotalPages", "Emails", "Phones", "Topics"])
        writer.writerow([
            gen.get("title") or "",
            gen.get("document_date") or "",
            extracted.get("total_pages", 1),
            "; ".join(contact.get("emails", [])),
            "; ".join(contact.get("phones", [])),
            ", ".join(gen.get("detected_topics", []))
        ])

    return output.getvalue().strip()


def _parse_json_object(response: str) -> dict | None:
    """Accept only a JSON object from an upstream structured-output request."""
    if not response:
        return None
    candidate = response.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", candidate, re.IGNORECASE | re.DOTALL)
    if fenced:
        candidate = fenced.group(1).strip()
    try:
        payload = json.loads(candidate)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _extract_metadata_with_agentrouter(
    full_text: str,
    doc_type: str,
    total_pages: int,
) -> dict | None:
    """Run structured extraction upstream, returning None for any unsafe/malformed result."""
    if AI_KILL_SWITCH or not _has_configured_ai_key() or not full_text.strip():
        return None

    try:
        system_prompt = (
            "You are a document entity extraction service. Return ONLY valid JSON. "
            "Do not invent values; use null, empty arrays, and warnings when a field is not present. "
            "Keep numeric amounts as numbers and preserve source page numbers."
        )
        schema = {
            "document_type": doc_type,
            "total_pages": total_pages,
            "contact": {"emails": [], "phones": []},
            "source_pages": [],
            "warnings": [],
            "invoice_data": {
                "invoice_number": None, "invoice_date": None, "due_date": None,
                "vendor": None, "customer": None, "currency": None,
                "subtotal": None, "tax_amount": None, "total_amount": None,
                "payment_terms": None, "line_items": [],
            },
            "resume_data": {
                "candidate_name": None, "headline_or_title": None, "summary": None,
                "skills": [], "experience": [], "education": [],
            },
            "general_data": {
                "title": None, "document_date": None,
                "detected_topics": [], "key_entities": [],
            },
        }
        extract_prompt = (
            f"Return an object matching this schema for document type '{doc_type}':\n"
            f"{json.dumps(schema, ensure_ascii=False)}\n\nDOCUMENT TEXT:\n{full_text[:24000]}"
        )
        try:
            response = call_agentrouter(
                system_prompt,
                extract_prompt,
                timeout_seconds=24.0,
                max_attempts=1,
            )
        except Exception as err:
            err_lower = _error_chain_text(err).lower()
            transient = is_ai_busy_error(err) or any(tok in err_lower for tok in ("429", "500", "502", "503", "timeout", "empty", "invalid"))
            if not transient:
                logger.warning("Smart Metadata upstream failed (%s): %s", type(err).__name__, _safe_provider_failure_label(err))
                return None
            logger.warning("Smart Metadata retrying once after transient failure (%s)", _safe_provider_failure_label(err))
            time.sleep(1.5 if "429" in err_lower else 0.5)
            response = call_agentrouter(
                system_prompt,
                extract_prompt,
                timeout_seconds=24.0,
                max_attempts=1,
            )
        extracted = _parse_json_object(response)
        if not extracted:
            return None

        required_key = {
            "invoice": "invoice_data",
            "resume": "resume_data",
            "general": "general_data",
        }[doc_type]
        if not isinstance(extracted.get(required_key), dict):
            return None

        extracted["document_type"] = doc_type
        extracted["total_pages"] = total_pages
        contact = extracted.get("contact")
        extracted["contact"] = contact if isinstance(contact, dict) else {"emails": [], "phones": []}
        source_pages = extracted.get("source_pages")
        extracted["source_pages"] = [
            int(page) for page in source_pages
            if isinstance(page, (int, float, str)) and str(page).isdigit()
        ] if isinstance(source_pages, list) else []
        warnings = extracted.get("warnings")
        extracted["warnings"] = [str(item) for item in warnings] if isinstance(warnings, list) else []
        if doc_type == "general":
            general = extracted["general_data"]
            raw_date = general.get("document_date")
            normalized_date = _extract_valid_document_date(raw_date) if isinstance(raw_date, str) else None
            source_dates = {_extract_valid_document_date(line) for line in full_text.splitlines()}
            if raw_date and (not normalized_date or normalized_date not in source_dates):
                general["document_date"] = None
                extracted["warnings"].append("The proposed document date could not be verified in the source text.")
            elif normalized_date:
                general["document_date"] = normalized_date
            topics = general.get("detected_topics")
            if isinstance(topics, list):
                general["detected_topics"] = [topic.strip() for topic in topics
                    if isinstance(topic, str) and len(topic.strip().split()) >= 2
                    and not re.match(r"^\s*\d+(?:\.\d+)+\b", topic)
                    and topic.strip().casefold() not in {"table of contents", "executive summary"}][:8]
            else:
                general["detected_topics"] = []
        extracted.pop("provider", None)
        extracted["retrieval_method"] = "Paperplane AI structured extraction"
        extracted["csv_export"] = _generate_clean_csv(extracted)
        return extracted
    except Exception as exc:
        logger.warning("Smart Metadata upstream fallback (%s)", _safe_provider_failure_label(exc))
        return None


_ATTRIBUTION_BOILERPLATE_RE = re.compile(
    r"(?:provided proper attribution|hereby grants permission|all rights reserved|copyright(?:\s+\(c\)|\s+©|\s+\d{4})|terms of use|creative commons|licensed under|\b(?:digitized|scanned|ocr(?:'d|ed)?|archived|typeset)\s+by\b)",
    re.IGNORECASE,
)


def _strip_attribution_lines(text: str) -> str:
    """Exclude copyright/attribution boilerplate lines from metadata, date, and topic extraction."""
    kept = []
    for raw_line in (text or "").splitlines():
        if _ATTRIBUTION_BOILERPLATE_RE.search(raw_line):
            continue
        kept.append(raw_line)
    return "\n".join(kept)


def _extract_valid_document_date(text: str) -> str | None:
    """Return a validated date in ISO format; reject section numbers such as 3.3.1."""
    clean_text = _strip_attribution_lines(text or "")
    date_pattern = re.compile(
        r"\b(?:"
        r"\d{4}[-/]\d{1,2}[-/]\d{1,2}"
        r"|\d{1,2}[-/]\d{1,2}[-/]\d{4}"
        r"|\d{2}\.\d{2}\.\d{4}"
        r"|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}"
        r"|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}"
        r")\b"
    )
    labelled_line_re = re.compile(r"\b(?:date|dated|issued|published|effective|invoice\s*date)\b", re.IGNORECASE)
    candidates: list[tuple[int, str]] = []
    for line in clean_text.splitlines():
        line_weight = 1 if labelled_line_re.search(line) else 0
        for match in date_pattern.finditer(line):
            candidate = match.group(0).strip()
            parsed: dt.date | None = None
            try:
                if any(ch.isalpha() for ch in candidate):
                    normalized = re.sub(r",", "", candidate)
                    patterns = ("%B %d %Y", "%b %d %Y") if candidate[0].isalpha() else ("%d %B %Y", "%d %b %Y")
                    for pattern in patterns:
                        try:
                            parsed = dt.datetime.strptime(normalized, pattern).date()
                            break
                        except ValueError:
                            continue
                else:
                    parts = re.split(r"[-/.]", candidate)
                    if len(parts) != 3:
                        continue
                    first, second, third = (int(part) for part in parts)
                    if len(parts[0]) == 4:
                        parsed = dt.date(first, second, third)
                    else:
                        # Prefer day-first for ambiguous numeric dates, then accept
                        # month-first when the first interpretation is impossible.
                        try:
                            parsed = dt.date(third, second, first)
                        except ValueError:
                            parsed = dt.date(third, first, second)
            except (ValueError, OverflowError):
                continue
            if parsed and 1900 <= parsed.year <= 2100:
                candidates.append((line_weight, parsed.isoformat()))
    if not candidates:
        return None
    candidates.sort(key=lambda item: -item[0])
    return candidates[0][1]


def extract_metadata_entities(pdf_path: Path, doc_type: str = "auto") -> dict:
    """
    Extracts structured entities conforming to canonical schema:
    - invoice: invoice_number, invoice_date, due_date, vendor, customer, currency, subtotal, tax_amount, total_amount, payment_terms, line_items
    - resume: candidate_name, headline_or_title, summary, skills, experience, education
    - general: title, document_date, detected_topics, key_entities
    Includes contact, source_pages, honest warnings, and clean RFC-4180 csv_export.
    """
    with fitz.open(str(pdf_path)) as doc:
        total_pages = len(doc)
        page_texts = [page.get_text("text") for page in doc]
    full_text = "\n".join(page_texts)

    # Detect document type if auto
    lower_text = full_text.lower()
    if doc_type == "auto":
        invoice_score = sum(1 for term in ["tax invoice", "bill to", "due date", "subtotal", "amount due", "remit to", "invoice number", "invoice #"] if term in lower_text)
        if "invoice" in lower_text and invoice_score >= 1:
            doc_type = "invoice"
        else:
            has_cv_title = bool(re.search(r'\b(curriculum vitae|c\.v\.)\b', lower_text) or re.search(r'^\s*resume\s*$', lower_text, re.MULTILINE))
            has_work_exp = bool(re.search(r'\b(work experience|professional experience|employment history|work history)\b', lower_text))
            has_edu_section = bool(re.search(r'\b(education|academic background|qualifications)\b', lower_text))
            has_skills_section = bool(re.search(r'\b(technical skills|key skills|core competencies)\b', lower_text))
            has_summary_section = bool(re.search(r'\b(career objective|professional summary|about me)\b', lower_text))

            resume_signals = sum([has_work_exp, has_edu_section, has_skills_section, has_summary_section])
            if has_cv_title or resume_signals >= 2:
                doc_type = "resume"
            elif invoice_score >= 2:
                doc_type = "invoice"
            else:
                doc_type = "general"

    upstream_result = _extract_metadata_with_agentrouter(full_text, doc_type, total_pages)
    # Never let an empty/partial upstream payload mask real local structure
    # (ID 535: 10p general docs must retain title, topics, and source_pages).
    # Continue to run deterministic extraction and merge any missing fields below.

    # Contact extraction
    emails = sorted(list(set(re.findall(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', full_text))))
    raw_phones = re.findall(r'(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}', full_text)
    phones = sorted(list(set(p.strip() for p in raw_phones if len(re.sub(r'\D', '', p)) >= 10)))

    source_pages: set[int] = set()
    warnings: list[str] = []

    if not full_text.strip():
        warnings.append("Document appears to be scanned or contains no extractable digital text. If this is a scanned document, run OCR PDF first.")

    extracted: dict[str, Any] = {
        "document_type": doc_type,
        "total_pages": total_pages,
        "contact": {
            "emails": emails,
            "phones": phones
        },
        "source_pages": [],
        "warnings": [],
        "retrieval_method": "Page-bounded structural extraction"
    }

    if doc_type == "invoice":
        # 1. Invoice Number
        inv_no_match = re.search(r'\b(?:invoice|bill|inv)\s*(?:#|no\.?|number|num\.?)\s*[:.]?\s*([A-Za-z0-9\-_/]+)', full_text, re.IGNORECASE)
        if not inv_no_match:
            inv_no_match = re.search(r'\b(?:invoice|inv)\s*[:#]\s*([A-Za-z0-9\-_/]+)', full_text, re.IGNORECASE)
        if not inv_no_match:
            inv_no_match = re.search(r'\binv(?:oice)?[-_#]\s*([A-Za-z0-9\-_/]+)', full_text, re.IGNORECASE)

        inv_number = None
        if inv_no_match:
            candidate_val = inv_no_match.group(1).strip()
            if candidate_val.lower() not in ["number", "no", "date", "due", "inv", "invoice"] and len(candidate_val) >= 2:
                inv_number = candidate_val

        # 2. Dates
        date_match = re.search(r'(?:invoice\s*date|date\s*of\s*issue|issue\s*date|date)[:.]?\s*([0-9]{1,4}[-/.][0-9]{1,2}[-/.][0-9]{1,4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})', full_text, re.IGNORECASE)
        inv_date = date_match.group(1).strip() if date_match else None

        due_match = re.search(r'(?:due\s*date|pay\s*by|payment\s*due)[:.]?\s*([0-9]{1,4}[-/.][0-9]{1,2}[-/.][0-9]{1,4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})', full_text, re.IGNORECASE)
        due_date = due_match.group(1).strip() if due_match else None

        # 3. Currency Detection
        currency = None
        if "$" in full_text or "USD" in full_text:
            currency = "USD"
        elif "€" in full_text or "EUR" in full_text:
            currency = "EUR"
        elif "£" in full_text or "GBP" in full_text:
            currency = "GBP"
        elif "₹" in full_text or "INR" in full_text:
            currency = "INR"
        elif "¥" in full_text or "JPY" in full_text:
            currency = "JPY"
        elif "CAD" in full_text:
            currency = "CAD"
        elif "AUD" in full_text:
            currency = "AUD"

        # 4. Amounts (Total, Subtotal, Tax)
        total_match = re.search(r'\b(?:grand\s*total|total\s*due|amount\s*due|balance\s*due)\s*[:.]?\s*[$€£₹]?\s*([0-9,]+\.[0-9]{2})', full_text, re.IGNORECASE)
        if not total_match:
            total_match = re.search(r'(?<!sub)\b(?:total\s*amount|total)\s*[:.]?\s*[$€£₹]?\s*([0-9,]+\.[0-9]{2})', full_text, re.IGNORECASE)
        total_amount = total_match.group(1).replace(",", "").strip() if total_match else None

        subtotal_match = re.search(r'\b(?:subtotal|sub-total|sub\s*total|net\s*amount)\s*[:.]?\s*[$€£₹]?\s*([0-9,]+\.[0-9]{2})', full_text, re.IGNORECASE)
        subtotal = subtotal_match.group(1).replace(",", "").strip() if subtotal_match else None

        tax_match = re.search(r'\b(?:sales\s*tax|tax|vat|gst)\s*(?:\([0-9.]+%\))?\s*[:.]?\s*[$€£₹]?\s*([0-9,]+\.[0-9]{2})', full_text, re.IGNORECASE)
        tax_amount = tax_match.group(1).replace(",", "").strip() if tax_match else None

        terms_match = re.search(r'(?:payment\s*terms|terms)\s*[:.]?\s*([A-Za-z0-9\s]{3,30})', full_text, re.IGNORECASE)
        payment_terms = terms_match.group(1).strip() if terms_match else None

        # 5. Vendor & Customer Extraction
        vendor = None
        vendor_match = re.search(r'(?:from|vendor|seller|service\s*provider|company)[:.]?\s*([A-Za-z0-9\s&,.-]{2,50})', full_text, re.IGNORECASE)
        if vendor_match:
            vendor = vendor_match.group(1).strip()
        else:
            first_lines = [l.strip() for l in page_texts[0].splitlines() if l.strip()]
            if first_lines and not any(k in first_lines[0].lower() for k in ["invoice", "tax", "bill", "page"]):
                vendor = first_lines[0][:60]

        customer = None
        cust_match = re.search(r'(?:bill\s*to|billed\s*to|invoice\s*to|sold\s*to|client|customer)[:.]?\s*([A-Za-z0-9\s&,.-]{2,50})', full_text, re.IGNORECASE)
        if cust_match:
            customer = cust_match.group(1).strip()

        # 6. Line Items Extraction
        line_items = []
        for p_idx, p_text in enumerate(page_texts, 1):
            p_lines = p_text.splitlines()
            for line in p_lines:
                line_str = line.strip()
                if not line_str or len(line_str) < 5:
                    continue
                # Line item pattern: Description ... Quantity ... UnitPrice ... Amount
                item_m = re.search(r'^(?P<desc>[A-Za-z0-9\s\-_&/()#.,]+?)\s{2,}(?P<qty>\d+(?:\.\d+)?)\s+[$€£₹]?(?P<unit>\d+(?:,\d{3})*(?:\.\d{2})?)\s+[$€£₹]?(?P<amt>\d+(?:,\d{3})*(?:\.\d{2})?)$', line_str)
                if item_m:
                    desc = item_m.group("desc").strip()
                    if not any(hdr in desc.lower() for hdr in ["description", "item", "qty", "price", "subtotal", "total"]):
                        try:
                            qty_val = float(item_m.group("qty"))
                            unit_val = float(item_m.group("unit").replace(",", ""))
                            amt_val = float(item_m.group("amt").replace(",", ""))
                            line_items.append({
                                "description": desc,
                                "quantity": int(qty_val) if qty_val.is_integer() else qty_val,
                                "unit_price": unit_val,
                                "amount": amt_val
                            })
                            source_pages.add(p_idx)
                        except (ValueError, TypeError):
                            pass

        if inv_number:
            source_pages.add(1)
        if total_amount:
            source_pages.add(1)

        if not inv_number:
            warnings.append("Invoice identifier was not detected with high certainty.")
        if not total_amount:
            warnings.append("Total amount could not be definitively extracted from document summary.")
        if not line_items:
            warnings.append("Line items could not be parsed as a structured table; summary totals provided.")

        extracted["invoice_data"] = {
            "invoice_number": inv_number,
            "invoice_date": inv_date,
            "due_date": due_date,
            "vendor": vendor,
            "customer": customer,
            "currency": currency,
            "subtotal": float(subtotal) if subtotal else None,
            "tax_amount": float(tax_amount) if tax_amount else None,
            "total_amount": float(total_amount) if total_amount else None,
            "payment_terms": payment_terms,
            "line_items": line_items
        }

    elif doc_type == "resume":
        lines = [l.strip() for l in _strip_attribution_lines(full_text).splitlines() if l.strip()]
        resume_heading_re = re.compile(r"^(?:resume|curriculum\s+vitae|c\.?v\.?|profile|contact)$", re.IGNORECASE)
        candidate_name = next((l for l in lines if not resume_heading_re.match(l)), None)
        name_idx = lines.index(candidate_name) if candidate_name in lines else 0
        headline = lines[name_idx + 1] if len(lines) > name_idx + 1 and len(lines[name_idx + 1]) < 80 else None

        tech_keywords = [
            "Python", "JavaScript", "TypeScript", "React", "Vue", "Angular", "Node.js", "FastAPI",
            "Docker", "Kubernetes", "SQL", "PostgreSQL", "MySQL", "MongoDB", "AWS", "Azure", "GCP",
            "Git", "CI/CD", "Machine Learning", "PyTorch", "TensorFlow", "C++", "Java", "Go", "Rust",
            "REST API", "GraphQL", "Agile", "Linux"
        ]
        found_skills = [skill for skill in tech_keywords if re.search(rf'\b{re.escape(skill)}\b', full_text, re.IGNORECASE)]

        summary = None
        for i, line in enumerate(lines[:10]):
            if any(k in line.lower() for k in ["summary", "profile", "about me", "objective"]):
                if i + 1 < len(lines):
                    summary = lines[i + 1]
                break

        experience_snippets = []
        for line in lines:
            if re.search(r'\b(engineer|developer|architect|manager|lead|specialist|analyst|intern)\b', line, re.IGNORECASE):
                if len(line) < 120 and line not in experience_snippets:
                    experience_snippets.append(line)

        education_snippets = []
        for line in lines:
            if re.search(r'\b(bachelor|master|b\.s\.|m\.s\.|ph\.d\.|university|college|institute|degree)\b', line, re.IGNORECASE):
                if len(line) < 120 and line not in education_snippets:
                    education_snippets.append(line)

        source_pages.add(1)
        if not candidate_name:
            warnings.append("Candidate name could not be identified with certainty.")
        if not found_skills:
            warnings.append("No common technical keywords were matched in the resume text.")

        extracted["resume_data"] = {
            "candidate_name": candidate_name,
            "headline_or_title": headline,
            "summary": summary,
            "skills": found_skills,
            "experience": experience_snippets[:5],
            "education": education_snippets[:3]
        }

    else:  # general document
        lines = [l.strip() for l in full_text.splitlines() if l.strip()]
        title = lines[0][:100] if lines else "Untitled Document"
        title_boilerplate = re.compile(
            r"(?:provided proper attribution|hereby grants permission|all rights reserved|copyright|terms of use|license)",
            re.IGNORECASE,
        )
        if title_boilerplate.search(title):
            title = ""
        if not title or len(title) > 100:
            title = "Untitled Document"
        # Prefer a visually prominent, centered heading over the first extracted
        # text block, which is often a running notice or attribution paragraph.
        with fitz.open(str(pdf_path)) as title_doc:
            if title_doc:
                page = title_doc[0]
                candidates = []
                page_center = page.rect.width / 2
                for block in page.get_text("dict").get("blocks", []):
                    if block.get("type") != 0:
                        continue
                    text = " ".join(
                        span.get("text", "") for line in block.get("lines", [])
                        for span in line.get("spans", [])
                    ).strip()
                    if not text or len(text) > 180 or title_boilerplate.search(text):
                        continue
                    sizes = [float(span.get("size", 0)) for line in block.get("lines", [])
                             for span in line.get("spans", []) if span.get("text", "").strip()]
                    if not sizes:
                        continue
                    rect = fitz.Rect(block.get("bbox", (0, 0, 0, 0)))
                    prominence = max(sizes) + (2 if abs(rect.x0 + rect.width / 2 - page_center) < page.rect.width * .12 else 0)
                    candidates.append((prominence, text))
                if candidates:
                    prominent = max(candidates, key=lambda item: item[0])
                    if prominent[0] >= 14:
                        title = prominent[1][:100]

        doc_date = _extract_valid_document_date(full_text)

        # Keep the local fallback conservative: skip numbered section headings,
        # boilerplate labels, and the document title so they are not presented
        # as substantive topics.
        clean_general_text = _strip_attribution_lines(full_text)
        topic_lines = [l.strip() for l in clean_general_text.splitlines() if l.strip()]
        topic_stop_phrases = {
            "invoice date", "due date", "document date", "date", "summary",
            "executive summary", "table of contents", "contents", "abstract",
            "introduction", "conclusion", "references", "appendix",
        }
        topic_candidates: list[str] = []
        for normalized_line in topic_lines:
            if not normalized_line or normalized_line == title or re.match(r"^\s*\d+(?:\.\d+)+\b", normalized_line):
                continue
            if re.match(r"^\s*(?:date|page|section|chapter|contents|abstract|introduction|conclusion|references)\s*[:.]?\s*$", normalized_line, re.IGNORECASE):
                continue
            for phrase in re.findall(r'\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b', normalized_line):
                if phrase.casefold() in topic_stop_phrases or phrase == title:
                    continue
                if len(phrase.split()) >= 2 and phrase not in topic_candidates:
                    topic_candidates.append(phrase)
        if not topic_candidates:
            for normalized_line in topic_lines:
                clean_line = normalized_line.strip(" :.-–—•")
                if (
                    not clean_line
                    or clean_line == title
                    or len(clean_line) > 80
                    or len(clean_line.split()) < 2
                    or clean_line.casefold() in topic_stop_phrases
                    or re.match(r"^(?:page|section|chapter|date|contents)\s*(?::|\d|$)", clean_line, re.IGNORECASE)
                    or re.match(r"^\d+(?:\.\d+)+\b", clean_line)
                ):
                    continue
                if clean_line not in topic_candidates:
                    topic_candidates.append(clean_line)
                if len(topic_candidates) >= 8:
                    break
        topics = topic_candidates[:8]
        structured_entities: list[str] = []
        for match in re.finditer(
            r"(?:\b[A-Z]{5}\d{4}[A-Z]\b|"
            r"(?:INR|USD|EUR|GBP|CAD|AUD|Rs\.?)\s*\d[\d,]*(?:\.\d+)?|"
            r"[₹$€£]\s*\d[\d,]*(?:\.\d+)?|"
            r"\b[A-Z]{2,}[_-]?\d{2,}[A-Z0-9_-]*\b)",
            clean_general_text,
        ):
            val = re.sub(r"\s+", " ", match.group().strip())
            if val and val not in structured_entities:
                structured_entities.append(val)
        for token in re.findall(r'\b[A-Z]{2,}\b', clean_general_text):
            if token not in structured_entities:
                structured_entities.append(token)
        key_entities = structured_entities[:12]

        source_pages.add(1)
        extracted["general_data"] = {
            "title": title,
            "document_date": doc_date,
            "detected_topics": topics,
            "key_entities": key_entities
        }

    extracted["source_pages"] = sorted(list(source_pages)) if source_pages else [1]
    extracted["warnings"] = warnings
    extracted["csv_export"] = _generate_clean_csv(extracted)
    if upstream_result:
        merged = dict(upstream_result)
        local_contact = extracted.get("contact") or {}
        up_contact = merged.get("contact") if isinstance(merged.get("contact"), dict) else {}
        merged["contact"] = {
            "emails": up_contact.get("emails") or local_contact.get("emails") or [],
            "phones": up_contact.get("phones") or local_contact.get("phones") or [],
        }
        merged["source_pages"] = merged.get("source_pages") or extracted["source_pages"]
        merged["warnings"] = merged.get("warnings") or extracted["warnings"]
        for section_key in ("invoice_data", "resume_data", "general_data"):
            local_sec = extracted.get(section_key)
            up_sec = merged.get(section_key) if isinstance(merged.get(section_key), dict) else {}
            if isinstance(local_sec, dict):
                filled_sec = dict(up_sec)
                for field_key, local_val in local_sec.items():
                    up_val = filled_sec.get(field_key)
                    is_empty_up = up_val is None or up_val == "" or up_val == []
                    if field_key == "title" and isinstance(up_val, str) and up_val.strip().lower() in {"", "untitled", "untitled document"}:
                        is_empty_up = True
                    if is_empty_up:
                        filled_sec[field_key] = local_val
                merged[section_key] = filled_sec
        merged["csv_export"] = _generate_clean_csv(merged)
        return merged
    return extracted


# Give a healthy but slower translation provider enough time to answer each
# bounded retry. `_provider_request` shares this total budget across its four
# attempts, so 55 seconds left only about 12 seconds per attempt; document-wide
# work still remains capped by DOCUMENT_AI_BUDGET_SECONDS.
TRANSLATION_CALL_TIMEOUT_SECONDS = 90.0
TRANSLATION_BATCH_SIZE = 16
# Keep average text-heavy batches small enough for a bounded JSON response.
# Long blocks are already split into 1,600-character chunks; this second limit
# prevents one request from growing beyond a predictable prompt size.
TRANSLATION_BATCH_MAX_CHARACTERS = 12_000
# Keep provider fan-out below common per-key rate limits while preserving
# useful overlap for multi-page translations and transient retries.
TRANSLATION_MAX_PARALLEL_BATCHES = 2
# Cap additional repair calls across the whole PDF, while allowing enough small
# groups to recover a truncated multi-batch response instead of giving up after
# repairing only the first few missing segments.
TRANSLATION_MAX_REPAIR_REQUESTS = 32


def _translation_chunks(text: str, limit: int = 1600) -> list[str]:
    """Split large blocks without silently dropping any source text."""
    chunks = []
    remaining = text.strip()
    while len(remaining) > limit:
        boundary = remaining.rfind(" ", 0, limit + 1)
        if boundary < limit // 2:
            boundary = limit
        chunks.append(remaining[:boundary].strip())
        remaining = remaining[boundary:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _build_translation_batches(
    segments: list[tuple[int, str]],
    max_segments: int | None = None,
    max_characters: int | None = None,
) -> list[list[tuple[int, str]]]:
    """Batch small PDF text blocks efficiently without creating huge prompts."""
    max_segments = max(1, int(TRANSLATION_BATCH_SIZE if max_segments is None else max_segments))
    max_characters = max(
        1,
        int(TRANSLATION_BATCH_MAX_CHARACTERS if max_characters is None else max_characters),
    )
    batches: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    current_characters = 0
    for segment in segments:
        segment_characters = len(segment[1])
        if current and (
            len(current) >= max_segments
            or current_characters + segment_characters > max_characters
        ):
            batches.append(current)
            current = []
            current_characters = 0
        current.append(segment)
        current_characters += segment_characters
    if current:
        batches.append(current)
    return batches


def _call_llm_single_with_fast_retry(
    system_prompt: str,
    user_prompt: str,
    *,
    timeout_seconds: float,
    temperature: float | None = 0.0,
    deadline: float | None = None,
) -> str:
    """Give the primary upstream call the full timeout budget, with one fast transient retry."""
    kwargs: dict[str, Any] = {
        "timeout_seconds": max(1.0, float(timeout_seconds)),
        "max_attempts": 1,
    }
    if temperature is not None:
        kwargs["temperature"] = temperature
    started = time.monotonic()
    try:
        return call_llm(system_prompt, user_prompt, **kwargs)
    except Exception as exc:
        elapsed = time.monotonic() - started
        err_lower = _error_chain_text(exc).lower()
        is_rate_limit = any(tok in err_lower for tok in ("429", "rate limit"))
        is_transient = is_rate_limit or is_ai_busy_error(exc) or any(
            tok in err_lower for tok in ("502", "503", "temporarily", "empty", "invalid response")
        )
        remaining_budget = (deadline - time.monotonic()) if deadline is not None else float(timeout_seconds)
        live_bm = is_rate_limit and _current_live_bluesminds()
        if live_bm:
            cd_rem = _live_bluesminds_cooldown_remaining()
            if remaining_budget < cd_rem + 25.0:
                raise
            backoff = 0.05
        else:
            if not is_transient or elapsed > min(10.0, float(timeout_seconds) * 0.45) or remaining_budget < 8.0:
                raise
            backoff = min(3.5, max(1.2, remaining_budget * 0.15)) if is_rate_limit else min(1.0, max(0.2, remaining_budget * 0.1))
            time.sleep(backoff)
        retry_timeout = (
            _bounded_document_timeout(deadline, float(timeout_seconds))
            if deadline is not None
            else max(1.0, float(timeout_seconds) - elapsed - backoff)
        )
        kwargs["timeout_seconds"] = retry_timeout
        return call_llm(system_prompt, user_prompt, **kwargs)


def _strip_reasoning_preamble(raw: str) -> str:
    cleaned = re.sub(r"<(?:think|reasoning)>.*?</(?:think|reasoning)>", "", raw, flags=re.IGNORECASE | re.DOTALL)
    unclosed = re.search(r"<(?:think|reasoning)>", cleaned, flags=re.IGNORECASE)
    if unclosed:
        tail = cleaned[unclosed.end():]
        fence_or_json = re.search(r"(?:```|[\{\[])", tail)
        if fence_or_json:
            cleaned = tail[fence_or_json.start():]
        else:
            cleaned = cleaned[:unclosed.start()]
    return cleaned.strip()


def _parse_translation_batch(response: str, expected_ids: list[int]) -> dict[int, str]:
    """Parse a provider response without accepting prose as a translation."""
    if not response or not isinstance(response, str):
        return {}

    candidate = _strip_reasoning_preamble(response)
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", candidate, re.IGNORECASE | re.DOTALL)
    if fenced:
        candidate = fenced.group(1).strip()

    def _extract_from_payload(parsed: Any) -> dict[int, str]:
        if isinstance(parsed, dict):
            items = parsed.get("translations", parsed.get("results", parsed))
            if isinstance(items, dict):
                out_map: dict[int, str] = {}
                for block_id in expected_ids:
                    value = items.get(str(block_id), items.get(block_id))
                    if isinstance(value, str) and value.strip():
                        out_map[block_id] = value.strip()
                return out_map
            parsed = items
        if isinstance(parsed, list):
            out_list: dict[int, str] = {}
            expected_set = set(expected_ids)
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                raw_block_id = item.get("id")
                if isinstance(raw_block_id, int) and not isinstance(raw_block_id, bool):
                    block_id = raw_block_id
                elif isinstance(raw_block_id, str) and re.fullmatch(r"(?:0|[1-9]\d*)", raw_block_id.strip()):
                    block_id = int(raw_block_id.strip())
                else:
                    continue
                text = item.get("text", item.get("translation"))
                if block_id in expected_set and isinstance(text, str) and text.strip():
                    out_list[block_id] = text.strip()
            return out_list
        return {}

    try:
        payload = json.loads(candidate)
        extracted = _extract_from_payload(payload)
        if extracted:
            return extracted
    except (TypeError, ValueError, json.JSONDecodeError):
        pass

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(candidate):
        if ch not in "{[":
            continue
        try:
            payload, _ = decoder.raw_decode(candidate, idx)
            extracted = _extract_from_payload(payload)
            if extracted:
                return extracted
        except (TypeError, ValueError, json.JSONDecodeError):
            continue

    salvaged: list[dict[str, Any]] = []
    pos = 0
    while pos < len(candidate):
        idx = candidate.find("{", pos)
        if idx < 0:
            break
        try:
            obj, end = decoder.raw_decode(candidate, idx)
            pos = max(end, idx + 1)
            if isinstance(obj, dict) and "id" in obj and ("text" in obj or "translation" in obj):
                salvaged.append(obj)
        except (TypeError, ValueError, json.JSONDecodeError):
            pos = idx + 1
    if salvaged:
        return _extract_from_payload({"translations": salvaged})

    flat_salvaged: dict[str, str] = {}
    for match in re.finditer(r'"(0|[1-9]\d*)"\s*:\s*(?=")', candidate):
        try:
            val, _ = decoder.raw_decode(candidate, match.end())
            if isinstance(val, str) and val.strip():
                flat_salvaged[match.group(1)] = val.strip()
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return _extract_from_payload(flat_salvaged) if flat_salvaged else {}


_TRANSLATION_SINGLE_ATTEMPT = threading.local()
_TRANSLATION_PACER_LOCK = threading.Lock()
_TRANSLATION_PACER_COOLDOWN_UNTIL = 0.0


def _note_translation_pacer_429(wait_s: float = 16.0) -> None:
    global _TRANSLATION_PACER_COOLDOWN_UNTIL
    with _TRANSLATION_PACER_LOCK:
        _TRANSLATION_PACER_COOLDOWN_UNTIL = max(_TRANSLATION_PACER_COOLDOWN_UNTIL, time.monotonic() + min(28.0, max(1.0, wait_s)))


def _wait_translation_pacer(deadline: float | None = None) -> None:
    with _TRANSLATION_PACER_LOCK:
        until = _TRANSLATION_PACER_COOLDOWN_UNTIL
    now = time.monotonic()
    if until <= now:
        return
    delay = until - now
    if deadline is not None:
        delay = min(delay, max(0.0, (deadline - now) - 8.0))
    if delay > 0.05:
        time.sleep(delay)


def _translate_text_batch(
    blocks: list[tuple[int, str]],
    target_language: str,
    deadline: float | None = None,
) -> dict[int, str]:
    """Translate a bounded page batch or raise a safe provider failure class."""
    if not blocks or AI_KILL_SWITCH or not _has_configured_ai_key():
        return {}

    payload = [{"id": block_id, "text": text[:1600]} for block_id, text in blocks]
    payload_json = json.dumps(payload, ensure_ascii=False)
    system_prompt = (
        "You are a professional document translator. Translate every item into "
        f"{target_language}. Return ONLY valid JSON in the form "
        '{"translations":[{"id":1,"text":"..."}]}. Preserve item ids, meaning, numbers, and line breaks.'
    )

    def _classify_and_log(error: Exception) -> str:
        err_chain = _error_chain_text(error)
        status_match = re.search(r"\bHTTP\s+(\d{3})\b", err_chain, re.IGNORECASE)
        if status_match:
            failure_class = f"upstream HTTP {status_match.group(1)}"
        elif re.search(r"timeout|timed out|could not be reached", err_chain, re.IGNORECASE):
            failure_class = "network timeout or connection error"
        elif is_ai_busy_error(error):
            failure_class = "upstream HTTP 503"
        else:
            failure_class = type(error).__name__
        logger.warning(
            "Translation batch failed (blocks=%d, lang=%s): %s",
            len(blocks),
            target_language,
            failure_class,
        )
        return failure_class

    if deadline is None:
        try:
            response = call_llm(
                system_prompt,
                payload_json,
                timeout_seconds=TRANSLATION_CALL_TIMEOUT_SECONDS,
                max_attempts=2,
            )
            if is_safety_classifier_output(response):
                raise RuntimeError("Translation provider returned safety-classifier JSON instead of translations.")
        except Exception as error:
            raise RuntimeError(f"Translation provider failed ({_classify_and_log(error)}).") from error
    else:
        max_retries = 1 if getattr(_TRANSLATION_SINGLE_ATTEMPT, "active", False) else 2
        total_tries = 1 + max_retries
        response = ""
        live_bm = _current_live_bluesminds()
        for attempt_idx in range(total_tries):
            _wait_translation_pacer(deadline)
            single_timeout = _bounded_document_timeout(deadline, min(TRANSLATION_CALL_TIMEOUT_SECONDS, 65.0))
            try:
                response = call_llm(
                    system_prompt,
                    payload_json,
                    timeout_seconds=single_timeout,
                    max_attempts=1,
                )
                if is_safety_classifier_output(response):
                    raise RuntimeError("Translation provider returned safety-classifier JSON instead of translations.")
                break
            except Exception as error:
                failure_class = _classify_and_log(error)
                err_lower = _error_chain_text(error).lower()
                hit_429 = "429" in err_lower or "rate limit" in err_lower
                transient = hit_429 or is_ai_busy_error(error) or any(
                    tok in err_lower for tok in ("408", "500", "502", "503", "504", "timeout", "timed out", "empty", "invalid")
                )
                is_live_llm = call_llm is _ORIGINAL_CALL_LLM
                cd_rem = 0.0
                if hit_429:
                    if live_bm:
                        cd_rem = _live_bluesminds_cooldown_remaining()
                        if cd_rem <= 0.5:
                            cd_rem = 64.0 if _recent_bluesminds_slot_count() >= 6 else 4.0
                            _record_live_bluesminds_429(cd_rem)
                    else:
                        _note_translation_pacer_429((16.0 + attempt_idx * 6.0) if is_live_llm else (2.5 + attempt_idx * 1.5))
                remaining = deadline - time.monotonic()
                min_remaining_needed = max(12.0, cd_rem + 14.0) if (hit_429 and live_bm) else 10.0
                if not transient or attempt_idx + 1 >= total_tries or remaining <= min_remaining_needed:
                    raise RuntimeError(f"Translation provider failed ({failure_class}).") from error
                backoff = (
                    0.25 if (hit_429 and live_bm)
                    else min((18.0 if is_live_llm else 3.5) if hit_429 else 1.5, max(0.3, remaining - 8.0))
                )
                time.sleep(backoff)

    translations = _parse_translation_batch(response, [block_id for block_id, _ in blocks])
    if not translations:
        logger.warning(
            "Translation batch returned invalid JSON structure (blocks=%d, lang=%s)",
            len(blocks),
            target_language,
        )
        raise RuntimeError("Translation provider returned an invalid structured response.")
    return translations


_ORIGINAL_TRANSLATE_TEXT_BATCH = _translate_text_batch


def _translation_change_fraction(source_text: str, translated_text: str) -> float:
    """Estimate substantive translation change from Unicode word tokens."""
    source_tokens = Counter(re.findall(r"\w+", source_text.casefold(), flags=re.UNICODE))
    translated_tokens = Counter(re.findall(r"\w+", translated_text.casefold(), flags=re.UNICODE))
    total = max(sum(source_tokens.values()), sum(translated_tokens.values()))
    if not total:
        return 0.0
    unchanged = sum((source_tokens & translated_tokens).values())
    return max(0.0, 1.0 - unchanged / total)


def _translation_block_rotations(
    page: Any, text_dict: dict[str, Any] | None = None
) -> dict[tuple[float, float, float, float], int]:
    """Map text-block bounds to their nearest right-angle reading orientation."""
    rotations: dict[tuple[float, float, float, float], int] = {}
    for block in (text_dict or page.get_text("dict")).get("blocks", []):
        if block.get("type") != 0:
            continue
        lines = block.get("lines") or []
        if not lines:
            continue
        directions = [line.get("dir", (1.0, 0.0)) for line in lines]
        # A mixed-direction block has no single safe raster rotation. Leave it
        # in standard orientation rather than rotating neighboring lines.
        if any(abs(directions[0][0] - direction[0]) > 0.01
               or abs(directions[0][1] - direction[1]) > 0.01
               for direction in directions[1:]):
            continue
        dx, dy = directions[0]
        angle = int(round(math.degrees(math.atan2(-dy, dx)) / 90) * 90) % 360
        bounds = tuple(round(float(value), 2) for value in block.get("bbox", ()))
        if len(bounds) == 4 and angle:
            rotations[bounds] = angle
    return rotations


def _translation_block_styles(
    text_dict: dict[str, Any]
) -> dict[tuple[float, float, float, float], tuple[str, float]]:
    """Keep each translated block's dominant source color and font size."""
    styles = {}
    for block in text_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        spans = [span for line in block.get("lines", []) for span in line.get("spans", [])
                 if str(span.get("text", "")).strip()]
        if not spans:
            continue
        dominant = max(spans, key=lambda span: len(str(span.get("text", "")).strip()))
        bounds = tuple(round(float(value), 2) for value in block.get("bbox", ()))
        if len(bounds) != 4:
            continue
        color = f"#{int(dominant.get('color', 0x19202A)) & 0xFFFFFF:06x}"
        size = float(dominant.get("size", 10))
        styles[bounds] = (color, size if math.isfinite(size) and size > 0 else 10.0)
    return styles


_SCRIPT_FONT_PATHS = {
    "default": [
        Path(__file__).resolve().parent / "deploy" / "fonts" / "FreeSans.ttf",
        Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf"),
        Path("/usr/share/fonts/truetype/freefont/FreeSerif.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path(r"C:\Windows\Fonts\Nirmala.ttc"),
    ],
    "arabic": [
        Path(__file__).resolve().parent / "deploy" / "fonts" / "NotoSansArabic-Regular.ttf",
        Path("/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf"),
        Path("/usr/share/fonts/truetype/hosny-amiri/Amiri-Regular.ttf"),
        Path("/usr/share/fonts/opentype/fonts-hosny-amiri/Amiri-Regular.ttf"),
        Path("/usr/share/fonts/truetype/amiri/Amiri-Regular.ttf"),
        Path("/usr/share/fonts/opentype/amiri/Amiri-Regular.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/opentype/unifont/unifont.otf"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
    ],
    "japanese": [
        Path(__file__).resolve().parent / "deploy" / "fonts" / "NotoSansCJK-Regular.ttc",
        Path("/usr/share/fonts/opentype/ipafont-gothic/ipagp.ttf"),
        Path("/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/usr/share/fonts/opentype/unifont/unifont_jp.otf"),
        Path("/usr/share/fonts/opentype/unifont/unifont.otf"),
        Path(r"C:\Windows\Fonts\YuGothR.ttc"),
    ],
    "cjk": [
        Path(__file__).resolve().parent / "deploy" / "fonts" / "NotoSansCJK-Regular.ttc",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/usr/share/fonts/opentype/ipafont-gothic/ipagp.ttf"),
        Path("/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf"),
        Path("/usr/share/fonts/opentype/unifont/unifont.otf"),
        Path(r"C:\Windows\Fonts\msyh.ttc"),
    ],
}


def _first_existing_font(candidates: list[Path]) -> Path | None:
    return next((path for path in candidates if path.is_file()), None)


def _detect_translation_script_bucket(text: str) -> str:
    if any(0x0600 <= ord(ch) <= 0x06FF or 0x0750 <= ord(ch) <= 0x077F or 0x08A0 <= ord(ch) <= 0x08FF for ch in text):
        return "arabic"
    if any(0x3040 <= ord(ch) <= 0x30FF for ch in text):
        return "japanese"
    if any(0x4E00 <= ord(ch) <= 0x9FFF or 0x3400 <= ord(ch) <= 0x4DBF or 0xAC00 <= ord(ch) <= 0xD7AF for ch in text):
        return "cjk"
    return "default"


_BUILTIN_HTML_SCRIPT_CACHE: dict[str, bool] = {}


def _supports_builtin_html_script(script_key: str) -> bool:
    cached = _BUILTIN_HTML_SCRIPT_CACHE.get(script_key)
    if cached is not None:
        return cached
    samples = {
        "default": "Evaluación ñ",
        "devanagari": "संक्षिप्त",
        "arabic": "مرحبا",
        "japanese": "日本語",
        "cjk": "中文测试",
    }
    probe = samples.get(script_key)
    if not probe:
        _BUILTIN_HTML_SCRIPT_CACHE[script_key] = False
        return False
    supported = False
    try:
        with fitz.open() as probe_doc:
            p1 = probe_doc.new_page(width=180, height=30)
            sp1, _ = p1.insert_htmlbox(p1.rect, f"<div>{probe}</div>", css="body { font: 12pt sans-serif; }", scale_low=0.0)
            s1 = p1.get_pixmap().samples
            tofu_probe = "\uFFFD" * len(probe)
            p2 = probe_doc.new_page(width=180, height=30)
            p2.insert_htmlbox(p2.rect, f"<div>{tofu_probe}</div>", css="body { font: 12pt sans-serif; }", scale_low=0.0)
            s2 = p2.get_pixmap().samples
            has_ink = any(s1[i] < 220 for i in range(0, len(s1), 3))
            supported = sp1 >= 0 and has_ink and s1 != s2
    except Exception:
        supported = False
    _BUILTIN_HTML_SCRIPT_CACHE[script_key] = supported
    return supported


def _translation_font_face_css(script_bucket: str | None = None) -> str:
    family_map = (
        ("PaperplaneArabic", "arabic"),
        ("PaperplaneNotoArabic", "arabic"),
        ("PaperplaneDevanagari", "default"),
        ("PaperplaneJapanese", "japanese"),
        ("PaperplaneCJK", "cjk"),
    )
    selected_bucket = script_bucket if script_bucket in _SCRIPT_FONT_PATHS else None
    rules: list[str] = []
    for family, bucket in family_map:
        if selected_bucket is not None and bucket != selected_bucket:
            continue
        path = _first_existing_font(_SCRIPT_FONT_PATHS[bucket])
        if path is not None:
            rules.append(f'@font-face {{ font-family: "{family}"; src: url("{path.as_posix()}"); }}')
    return " ".join(rules)


def _load_translation_script_fonts(buckets: set[str] | None = None) -> dict[str, fitz.Font | None]:
    target_buckets = ({"default"} | set(buckets)) if buckets is not None else set(_SCRIPT_FONT_PATHS)
    fonts: dict[str, fitz.Font | None] = {}
    for bucket, candidates in _SCRIPT_FONT_PATHS.items():
        if bucket not in target_buckets:
            fonts[bucket] = None
            continue
        font_path = _first_existing_font(candidates)
        if font_path is None:
            fonts[bucket] = None
            continue
        try:
            fonts[bucket] = fitz.Font(fontfile=str(font_path))
        except Exception:
            fonts[bucket] = None
    return fonts


def _select_font_for_text(text: str, loaded_fonts: dict[str, fitz.Font | None]) -> tuple[fitz.Font, bool]:
    has_arabic = any(0x0600 <= ord(ch) <= 0x06FF or 0x0750 <= ord(ch) <= 0x077F or 0x08A0 <= ord(ch) <= 0x08FF for ch in text)
    if has_arabic and loaded_fonts.get("arabic") is not None:
        return loaded_fonts["arabic"], True
    has_kana = any(0x3040 <= ord(ch) <= 0x30FF for ch in text)
    if has_kana and loaded_fonts.get("japanese") is not None:
        return loaded_fonts["japanese"], False
    has_cjk = any(0x4E00 <= ord(ch) <= 0x9FFF or 0x3400 <= ord(ch) <= 0x4DBF or 0xAC00 <= ord(ch) <= 0xD7AF for ch in text)
    if has_cjk and loaded_fonts.get("cjk") is not None:
        return loaded_fonts["cjk"], False
    return loaded_fonts["default"], False


def _wrap_text_for_font(paragraph: str, font: fitz.Font, max_width: float, fontsize: float = 8.0) -> list[str]:
    words = paragraph.split()
    if not words:
        return []
    lines: list[str] = []
    line = ""
    for word in words:
        candidate = f"{line} {word}".strip()
        if line and font.text_length(candidate, fontsize=fontsize) > max_width:
            lines.append(line)
            line = ""
        elif not line and font.text_length(word, fontsize=fontsize) <= max_width:
            line = word
            continue
        else:
            line = candidate
            continue
        # Handle long unbroken runs such as Chinese or Japanese sentences with no spaces.
        if font.text_length(word, fontsize=fontsize) > max_width:
            piece = ""
            for ch in word:
                cand_piece = piece + ch
                if piece and font.text_length(cand_piece, fontsize=fontsize) > max_width:
                    lines.append(piece)
                    piece = ch
                else:
                    piece = cand_piece
            line = piece
        else:
            line = word
    if line:
        lines.append(line)
    return lines


def translate_pdf_layout(
    pdf_path: Path,
    output_path: Path,
    target_language: str = "es",
    target_lang: str | None = None,
    report: dict[str, Any] | None = None,
    progress_callback: Any = None,
) -> Path:
    """
    Performs AI layout-preserving translation:
    1. Duplicates the original page backgrounds, vector graphics, and images.
    2. Identifies exact bounding boxes for each text block.
    3. Translates the block text to the target language via LLM or intelligent translator.
    4. Overlays translated text into the exact coordinates with auto-scaled typography.
    """
    deadline = time.monotonic() + DOCUMENT_AI_BUDGET_SECONDS
    with _document_ai_deadline(deadline):
        return _translate_pdf_layout_impl(
            pdf_path=pdf_path,
            output_path=output_path,
            target_language=target_language,
            target_lang=target_lang,
            report=report,
            progress_callback=progress_callback,
            deadline=deadline,
        )


def _translate_pdf_layout_impl(
    pdf_path: Path,
    output_path: Path,
    target_language: str = "es",
    target_lang: str | None = None,
    report: dict[str, Any] | None = None,
    progress_callback: Any = None,
    deadline: float | None = None,
) -> Path:
    target_language = target_lang or target_language
    if deadline is None:
        deadline = time.monotonic() + DOCUMENT_AI_BUDGET_SECONDS
    report_data = report if report is not None else {}
    report_data.update({
        "target_language": target_language,
        "pages_seen": 0,
        "blocks_seen": 0,
        "blocks_translated": 0,
        "blocks_preserved": 0,
        "blocks_rotated": 0,
        "fallback_used": False,
        "warnings": [],
    })
    with fitz.open() as out_doc:
        blocks: list[tuple[int, fitz.Rect, str]] = []
        block_rotations: list[int] = []
        block_styles: list[tuple[str, float]] = []
        with fitz.open(str(pdf_path)) as doc:
            report_data["pages_seen"] = doc.page_count
            for page in doc:
                text_dict = page.get_text("dict")
                rotations_by_bounds = _translation_block_rotations(page, text_dict)
                styles_by_bounds = _translation_block_styles(text_dict)
                for block in page.get_text("blocks"):
                    if len(block) < 7 or block[6] != 0 or len(block[4].strip()) < 2:
                        continue
                    report_data["blocks_seen"] += 1
                    blocks.append((page.number, fitz.Rect(block[:4]), block[4].strip()))
                    bounds_key = tuple(round(float(value), 2) for value in block[:4])
                    block_rotations.append(rotations_by_bounds.get(bounds_key, 0))
                    block_styles.append(styles_by_bounds.get(bounds_key, ("#19202a", 10.0)))

        if not blocks:
            report_data["translation_status"] = "failed"
            report_data["fallback_used"] = True
            report_data["warnings"].append("No selectable text was found in this PDF.")
            raise RuntimeError(
                "No selectable text was found in this PDF (for example, a scanned or image-only document). Run OCR PDF first, then translate."
            )

        segments: list[tuple[int, str]] = []
        block_segments: list[list[tuple[int, str]]] = []
        segment_ids_by_text: dict[str, int] = {}
        for index, (_, _, source_text) in enumerate(blocks):
            ids = []
            cursor = 0
            for chunk in _translation_chunks(source_text):
                position = source_text.find(chunk, cursor)
                separator = source_text[cursor:position]
                joiner = "\n" if "\n" in separator else " " if separator else ""
                # Repeated headers, footers, and form labels need one provider
                # translation, but each occurrence still gets its own overlay.
                segment_id = segment_ids_by_text.get(chunk)
                if segment_id is None:
                    segment_id = len(segments)
                    segment_ids_by_text[chunk] = segment_id
                    segments.append((segment_id, chunk))
                ids.append((segment_id, joiner))
                cursor = position + len(chunk)
            block_segments.append(ids)
        if TRANSLATION_BATCH_SIZE == 16 and len(segments) > 48:
            batches = _build_translation_batches(segments, max_segments=60, max_characters=6200)
        elif TRANSLATION_BATCH_SIZE == 16 and len(segments) > 16:
            batches = _build_translation_batches(segments, max_segments=16, max_characters=3800)
        else:
            batches = _build_translation_batches(segments)
        if not segments or not batches:
            report_data["translation_status"] = "failed"
            report_data["fallback_used"] = True
            report_data["warnings"].append("No selectable text was found in this PDF.")
            raise RuntimeError(
                "No selectable text was found in this PDF (for example, a scanned or image-only document). Run OCR PDF first, then translate."
            )
        is_live_translation = (
            call_llm is _ORIGINAL_CALL_LLM
            and _translate_text_batch is _ORIGINAL_TRANSLATE_TEXT_BATCH
        )
        live_bm_mode = is_live_translation and _current_live_bluesminds()
        translated_segments: dict[int, str] = {}
        batch_failures: list[tuple[int, list[int], str]] = []
        rate_limit_triggered = threading.Event()
        pacing_lock = threading.Lock()
        pacing_state = {"cooldown_until": 0.0, "next_at": 0.0, "interval": 0.35 if (live_bm_mode and len(batches) > 12) else (1.9 if (is_live_translation and len(batches) > 12) else 1.4)}
        completed_batches = 0
        max_reported_pct = 15

        def _emit_monotonic_progress(pct: int, msg: str) -> None:
            nonlocal max_reported_pct
            clamped = max(max_reported_pct, min(99, int(pct)))
            max_reported_pct = clamped
            _report_ai_progress(progress_callback, clamped, msg)

        _emit_monotonic_progress(15, f"Translating {len(batches)} document batches…")
        max_workers = min(max(1, TRANSLATION_MAX_PARALLEL_BATCHES), len(batches))

        def _wait_translation_slot() -> bool:
            if (deadline - time.monotonic()) <= 10.0:
                return False
            if not rate_limit_triggered.is_set() and not (is_live_translation and len(batches) > 12):
                return True
            with pacing_lock:
                now = time.monotonic()
                slot = max(now, pacing_state["cooldown_until"], pacing_state["next_at"])
                pacing_state["next_at"] = slot + pacing_state["interval"]
                delay = max(0.0, slot - now)
            if delay > 0.0:
                if (deadline - time.monotonic()) <= delay + 10.0:
                    return False
                time.sleep(delay)
            return True

        def _note_translation_429() -> None:
            rate_limit_triggered.set()
            with pacing_lock:
                now = time.monotonic()
                if live_bm_mode:
                    # Global rolling-window pacer enforces the 64s Bluesminds cooldown cleanly.
                    pacing_state["interval"] = min(2.0, max(0.5, pacing_state["interval"]))
                elif is_live_translation:
                    pacing_state["interval"] = min(5.0, max(2.2, pacing_state["interval"] + 0.5))
                    pacing_state["cooldown_until"] = max(pacing_state["cooldown_until"], now + 18.0)
                else:
                    pacing_state["interval"] = min(4.0, max(1.4, pacing_state["interval"] + 0.3))
                    pacing_state["cooldown_until"] = max(pacing_state["cooldown_until"], now + 4.5)
                pacing_state["next_at"] = max(pacing_state["next_at"], pacing_state["cooldown_until"])

        def _clear_translation_429() -> None:
            with pacing_lock:
                floor = 0.35 if live_bm_mode else (1.6 if (is_live_translation and len(batches) > 12) else 0.8)
                pacing_state["interval"] = max(floor, pacing_state["interval"] * 0.9)

        with ThreadPoolExecutor(max_workers=max_workers,
                                thread_name_prefix="translation") as pool:
            def run_batch(index_and_batch: tuple[int, list[tuple[int, str]]]):
                _idx, b = index_and_batch
                if rate_limit_triggered.is_set() or (is_live_translation and len(batches) > 12):
                    if not _wait_translation_slot():
                        raise RuntimeError("Translation provider failed (network timeout or connection error).")
                return _translate_text_batch(b, target_language, deadline=deadline)

            future_batches = {
                pool.submit(run_batch, (index, batch)): (index, batch)
                for index, batch in enumerate(batches, start=1)
            }
            for future in as_completed(future_batches):
                batch_number, batch = future_batches[future]
                block_ids = [block_id for block_id, _ in batch]
                batch_translations: dict[int, str] = {}
                try:
                    batch_translations = future.result() or {}
                    translated_segments.update(batch_translations)
                    _clear_translation_429()
                except Exception as error:
                    safe_failure = str(error)[:180]
                    if "429" in safe_failure:
                        _note_translation_429()
                    logger.warning(
                        "Translation batch failed language=%s batch=%d block_ids=%s reason=%s",
                        target_language, batch_number, block_ids, safe_failure,
                    )
                    batch_failures.append((batch_number, block_ids, safe_failure))
                completed_batches += 1
                pct_done = 15 + int(65 * len(translated_segments) / max(1, len(segments)))
                if batch_translations:
                    _emit_monotonic_progress(pct_done, f"Translated batch {completed_batches} of {len(batches)}…")
                else:
                    _emit_monotonic_progress(pct_done, f"Batch {completed_batches} of {len(batches)} queued for recovery…")
        # Retry missing segments in smaller groups; preserve already-translated
        # segments and emit per-batch progress updates during recovery (ID 1).
        all_rate_limited = bool(batch_failures) and not translated_segments and (
            rate_limit_triggered.is_set()
            or all("429" in reason for _, _, reason in batch_failures)
        )
        all_missing_ids = {
            block_id for batch in batches for block_id, _ in batch if block_id not in translated_segments
        }
        large_recovery_mode = TRANSLATION_BATCH_SIZE == 16 and len(all_missing_ids) > 16
        all_failures_429 = bool(batch_failures) and all("429" in reason for _, _, reason in batch_failures)
        repair_group_size = ((32 if all_failures_429 else 16) if large_recovery_mode else max(1, min(2, TRANSLATION_BATCH_SIZE // 4)))
        max_repair_requests = (
            max(TRANSLATION_MAX_REPAIR_REQUESTS, min(400, len(all_missing_ids) + 48))
            if large_recovery_mode
            else TRANSLATION_MAX_REPAIR_REQUESTS
        )
        requested_ids: set[int] = set()
        repaired_ids: set[int] = set()
        repair_requests = 0
        rate_limited_cooldown_applied = False
        live_bluesminds_active = _current_live_bluesminds()
        if all_rate_limited and len(batches) > 1 and (deadline - time.monotonic()) > (80.0 if live_bluesminds_active else 20.0):
            if not live_bluesminds_active:
                time.sleep(min(20.0 if is_live_translation else 16.0, max(2.0, (deadline - time.monotonic()) * 0.1)))
            rate_limited_cooldown_applied = True
            all_rate_limited = False
        while repair_requests < max_repair_requests and not all_rate_limited:
            remaining_budget = deadline - time.monotonic()
            if remaining_budget <= 12.0:
                break
            if rate_limit_triggered.is_set() and not rate_limited_cooldown_applied:
                if not live_bluesminds_active:
                    time.sleep(min(18.0 if is_live_translation else 4.0, max(0.0, remaining_budget - 15.0)))
                rate_limited_cooldown_applied = True
            repair_batches: list[tuple[int, list[tuple[int, str]]]] = []
            for batch_number, batch in enumerate(batches, start=1):
                missing = [(block_id, text) for block_id, text in batch if block_id not in translated_segments]
                for start in range(0, len(missing), repair_group_size):
                    if repair_requests + len(repair_batches) >= max_repair_requests:
                        break
                    repair_batches.append((batch_number, missing[start:start + repair_group_size]))
                if repair_requests + len(repair_batches) >= max_repair_requests:
                    break
            if not repair_batches:
                break

            repair_pct = min(89, 80 + int(9 * len(repaired_ids) / max(1, len(all_missing_ids))))
            _emit_monotonic_progress(
                repair_pct,
                f"Recovering skipped text blocks ({len(repaired_ids)}/{len(all_missing_ids)})…",
            )
            round_requested_ids = {block_id for _, batch in repair_batches for block_id, _ in batch}
            round_repaired = 0
            if rate_limit_triggered.is_set():
                consecutive_429 = 0
                budget_exhausted = False
                for batch_number, batch in repair_batches:
                    if (deadline - time.monotonic()) <= 12.0 or repair_requests >= max_repair_requests:
                        budget_exhausted = True
                        break
                    if not _wait_translation_slot():
                        budget_exhausted = True
                        break
                    requested_ids.update(block_id for block_id, _ in batch)
                    repair_requests += 1
                    try:
                        _TRANSLATION_SINGLE_ATTEMPT.active = True
                        try:
                            repaired = _translate_text_batch(batch, target_language, deadline=deadline)
                        finally:
                            _TRANSLATION_SINGLE_ATTEMPT.active = False
                        consecutive_429 = 0
                    except Exception as error:
                        reason = str(error)[:180]
                        logger.warning(
                            "Translation sequential repair failed language=%s batch=%d block_ids=%s reason=%s",
                            target_language, batch_number, [block_id for block_id, _ in batch], reason,
                        )
                        reason_lower = reason.lower()
                        if (deadline - time.monotonic()) <= 12.0:
                            budget_exhausted = True
                            break
                        if "timed out" in reason_lower or "network timeout" in reason_lower:
                            consecutive_429 += 1
                            if consecutive_429 >= 3:
                                budget_exhausted = True
                                break
                            continue
                        if "429" in reason:
                            consecutive_429 += 1
                            _note_translation_429()
                            if consecutive_429 >= 4 and (not translated_segments or (deadline - time.monotonic()) <= 28.0):
                                break
                        continue
                    for block_id, translated_text in repaired.items():
                        if block_id in round_requested_ids and block_id not in translated_segments and translated_text.strip():
                            translated_segments[block_id] = translated_text.strip()
                            repaired_ids.add(block_id)
                            round_repaired += 1
                    _emit_monotonic_progress(
                        min(89, 80 + int(9 * len(repaired_ids) / max(1, len(all_missing_ids)))),
                        f"Recovering skipped text blocks ({len(repaired_ids)}/{len(all_missing_ids)})…",
                    )
                if budget_exhausted:
                    break
            else:
                requested_ids.update(round_requested_ids)
                repair_workers = max(
                    1,
                    min(2, len(repair_batches))
                    if len(batches) > 12
                    else (min(4, len(repair_batches)) if TRANSLATION_BATCH_SIZE == 16 else min(TRANSLATION_MAX_PARALLEL_BATCHES, len(repair_batches))),
                )
                with ThreadPoolExecutor(max_workers=repair_workers,
                                        thread_name_prefix="translation-repair") as pool:
                    repair_futures = {
                        pool.submit(_translate_text_batch, batch, target_language, deadline=deadline): (batch_number, batch)
                        for batch_number, batch in repair_batches
                    }
                    for future in as_completed(repair_futures):
                        batch_number, batch = repair_futures[future]
                        try:
                            repaired = future.result()
                        except Exception as error:
                            err_text = str(error)[:180]
                            if "429" in err_text:
                                _note_translation_429()
                            logger.warning(
                                "Translation repair failed language=%s batch=%d block_ids=%s reason=%s",
                                target_language, batch_number, [block_id for block_id, _ in batch], err_text,
                            )
                            continue
                        for block_id, translated_text in repaired.items():
                            if block_id in round_requested_ids and block_id not in translated_segments and translated_text.strip():
                                translated_segments[block_id] = translated_text.strip()
                                repaired_ids.add(block_id)
                                round_repaired += 1
                        _emit_monotonic_progress(
                            min(89, 80 + int(9 * len(repaired_ids) / max(1, len(all_missing_ids)))),
                            f"Recovering skipped text blocks ({len(repaired_ids)}/{len(all_missing_ids)})…",
                        )
                repair_requests += len(repair_batches)
            # Avoid repeatedly charging for a provider that made no progress; bisect large repair chunks first.
            if round_repaired == 0:
                if large_recovery_mode and repair_group_size > 1:
                    repair_group_size = 4 if repair_group_size > 4 else (2 if repair_group_size > 2 else 1)
                    continue
                break

        # Additional bounded per-block retry pass (up to 2 attempts with backoff) if large PDF
        # blocks are still missing after batch repair (ID 1).
        missing_after_repair = [seg for seg in segments if seg[0] not in translated_segments]
        if large_recovery_mode and missing_after_repair and not all_rate_limited:
            for extra_round, backoff_s in enumerate((2.0, 4.0), start=1):
                if not missing_after_repair or (deadline - time.monotonic()) <= 14.0:
                    break
                time.sleep(min(backoff_s, max(0.0, (deadline - time.monotonic()) - 12.0)))
                retry_groups = [
                    missing_after_repair[i:i + 4]
                    for i in range(0, len(missing_after_repair), 4)
                ]
                _emit_monotonic_progress(
                    89,
                    f"Retrying missing blocks (round {extra_round}/2, {len(missing_after_repair)} remaining)…",
                )
                consecutive_extra_fails = 0
                for group in retry_groups:
                    if (deadline - time.monotonic()) <= 12.0 or consecutive_extra_fails >= 4:
                        break
                    requested_ids.update(bid for bid, _ in group)
                    repair_requests += 1
                    try:
                        _TRANSLATION_SINGLE_ATTEMPT.active = (extra_round > 1) or ((deadline - time.monotonic()) <= 25.0)
                        try:
                            repaired = _translate_text_batch(group, target_language, deadline=deadline)
                        finally:
                            _TRANSLATION_SINGLE_ATTEMPT.active = False
                        for bid, val in repaired.items():
                            if bid not in translated_segments and str(val).strip():
                                translated_segments[bid] = str(val).strip()
                                repaired_ids.add(bid)
                        consecutive_extra_fails = 0
                    except Exception:
                        consecutive_extra_fails += 1
                        continue
                missing_after_repair = [seg for seg in segments if seg[0] not in translated_segments]

        _emit_monotonic_progress(90, "Merging translated blocks…")
        if requested_ids:
            report_data["partial_translation_repair"] = {
                "requests": repair_requests,
                "segments_requested": len(requested_ids),
                "segments_recovered": len(repaired_ids),
                "segments_missing": len(all_missing_ids),
                "segments_remaining": len(all_missing_ids - translated_segments.keys()),
                "segments_deferred": len(all_missing_ids - requested_ids),
            }
        for batch_number, block_ids, failure in batch_failures:
            if all(block_id in translated_segments for block_id in block_ids):
                report_data["warnings"].append(
                    f"Translation batch {batch_number} initially failed ({failure}); smaller retries recovered all affected text."
                )
            else:
                report_data["warnings"].append(
                    f"Translation batch {batch_number} failed ({failure}); untranslated source text was preserved."
                )
        if batch_failures:
            report_data["failed_batches"] = [
                {"batch": batch_number, "block_ids": block_ids, "reason": reason}
                for batch_number, block_ids, reason in batch_failures
            ]
            report_data["fallback_used"] = True
        segment_text_by_id = dict(segments)
        translated_source_chars_by_block = {
            index: (
                len(blocks[index][2])
                if all(segment_id in translated_segments for segment_id, _ in ids)
                else min(
                    len(blocks[index][2]),
                    sum(
                        len(separator) + len(segment_text_by_id.get(segment_id, ""))
                        for segment_id, separator in ids
                        if segment_id in translated_segments
                    ),
                )
            )
            for index, ids in enumerate(block_segments)
            if ids and any(segment_id in translated_segments for segment_id, _ in ids)
        }
        translated = {
            index: "".join(
                separator + (translated_segments.get(segment_id) or segment_text_by_id.get(segment_id, ""))
                for segment_id, separator in ids
            )
            for index, ids in enumerate(block_segments)
            if ids and any(segment_id in translated_segments for segment_id, _ in ids)
        }

        # Copy the actual page contents from a short-lived source handle so the
        # full source PDF is freed before overlay rasterization and saving.
        _emit_monotonic_progress(92, "Preparing translated PDF layout…")
        with fitz.open(str(pdf_path)) as src_doc:
            out_doc.insert_pdf(src_doc, links=True, annots=True)

        lang_norm = str(target_language or "").strip().lower()
        is_rtl_lang = lang_norm in {"ar", "arabic", "he", "hebrew", "ur", "urdu", "fa", "persian", "farsi"}
        css_header_by_bucket: dict[str, str] = {}
        overlay_scale = 2 if len(translated) > 350 else (3 if len(translated) > 150 else 4)
        overlay_matrix = fitz.Matrix(overlay_scale, overlay_scale)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(output_path.parent)) as png_tmp_dir:
            tmp_png_root = Path(png_tmp_dir)
            placed: list[tuple[int, fitz.Rect, str, Path, int]] = []
            placed_block_ids: set[int] = set()
            placed_source_chars = 0
            changed_source_chars = 0.0
            scratch_doc = fitz.open()
            try:
                for step_num, (index, translation) in enumerate(translated.items(), start=1):
                    number, bounds, source_text = blocks[index]
                    bounds &= out_doc[number].rect
                    if bounds.is_empty:
                        continue
                    rotation = block_rotations[index]
                    vertical = rotation in (90, 270)
                    overlay_width, overlay_height = (
                        (bounds.height, bounds.width) if vertical else (bounds.width, bounds.height)
                    )
                    source_color, source_size = block_styles[index]
                    font_size = 5.5 if vertical else min(48, max(5.5, source_size))
                    bucket = _detect_translation_script_bucket(translation)
                    script_probe_key = (
                        "devanagari"
                        if bucket == "default" and any(0x0900 <= ord(ch) <= 0x097F for ch in translation)
                        else bucket
                    )
                    font_face_rules = css_header_by_bucket.get(script_probe_key)
                    if font_face_rules is None:
                        font_face_rules = (
                            ""
                            if _supports_builtin_html_script(script_probe_key)
                            else _translation_font_face_css(bucket)
                        )
                        css_header_by_bucket[script_probe_key] = font_face_rules
                    has_arabic_chars = bucket == "arabic"
                    block_is_rtl = is_rtl_lang or has_arabic_chars
                    dir_attr = ' dir="rtl"' if block_is_rtl else ""
                    dir_css = "direction: rtl; text-align: right; unicode-bidi: embed;" if block_is_rtl else ""
                    html_payload = f'<div{dir_attr}>{escape(translation).replace(chr(10), "<br>")}</div>'
                    if font_face_rules:
                        primary_font = {
                            "arabic": "'PaperplaneNotoArabic', 'PaperplaneArabic', 'Noto Sans Arabic', 'Noto Naskh Arabic'",
                            "japanese": "'PaperplaneJapanese', 'IPAPGothic', 'IPAGothic', 'Noto Sans CJK JP'",
                            "cjk": "'PaperplaneCJK', 'WenQuanYi Zen Hei', 'Noto Sans CJK SC'",
                        }.get(bucket, "'PaperplaneDevanagari', 'FreeSans'")
                        font_stack = f"{primary_font}, 'DejaVu Sans', sans-serif"
                    else:
                        font_stack = "sans-serif"
                    css_payload = (
                        f"{font_face_rules} body {{ margin: 0; font: {font_size}pt "
                        f"{font_stack}; color: {source_color}; {dir_css} }}"
                    )
                    png_path: Path | None = None
                    trial_overlay = scratch_doc.new_page(width=overlay_width, height=overlay_height)
                    spare, _ = trial_overlay.insert_htmlbox(
                        trial_overlay.rect,
                        html_payload,
                        css=css_payload,
                        scale_low=0.0,
                    )
                    if spare >= 0:
                        pix = trial_overlay.get_pixmap(matrix=overlay_matrix, alpha=True)
                        png_path = tmp_png_root / f"b_{index}.png"
                        png_path.write_bytes(pix.tobytes("png"))
                        pix = None
                    scratch_doc.delete_page(trial_overlay.number)
                    if png_path is None or spare < 0:
                        continue
                    placed.append((number, bounds, translation, png_path, rotation))
                    placed_block_ids.add(index)
                    placed_source_chars += translated_source_chars_by_block.get(index, 0)
                    changed_source_chars += translated_source_chars_by_block.get(index, 0) * _translation_change_fraction(source_text, translation)
                    report_data["blocks_rotated"] += int(bool(rotation))
                    if step_num % 50 == 0:
                        scratch_doc.close()
                        scratch_doc = fitz.open()
                        gc.collect()
            finally:
                scratch_doc.close()
                gc.collect()

            _emit_monotonic_progress(95, "Replacing source text blocks with translations…")
            # Redact only blocks for which a replacement fitted. Keep images and
            # vector artwork, and leave failed/untranslated blocks intact.
            for number, bounds, _, _, _ in placed:
                out_doc[number].add_redact_annot(bounds, fill=False, cross_out=False)
            for number in {number for number, _, _, _, _ in placed}:
                out_doc[number].apply_redactions(images=0, graphics=0)

            # MuPDF currently shapes Devanagari visually but can write a broken
            # ToUnicode map for its generated PDF text. Rasterize only translated
            # text boxes, then add an invisible standards-based Unicode text layer
            # below with TrueType fonts.
            for idx_placed, (number, bounds, _, png_path, rotation) in enumerate(placed, start=1):
                out_doc[number].insert_image(bounds, filename=str(png_path), overlay=True, rotate=rotation)
                png_path.unlink(missing_ok=True)
                report_data["blocks_translated"] += 1
                if idx_placed % 250 == 0:
                    gc.collect()

            report_data["blocks_preserved"] = report_data["blocks_seen"] - report_data["blocks_translated"]
            total_source_chars = sum(len(source_text) for _, _, source_text in blocks)
            translated_source_chars = placed_source_chars
            report_data["source_characters_seen"] = total_source_chars
            report_data["source_characters_translated"] = translated_source_chars
            report_data["translated_fraction"] = (
                translated_source_chars / total_source_chars if total_source_chars else 0.0
            )
            report_data["text_segments_seen"] = sum(len(ids) for ids in block_segments)
            report_data["text_segments_unique"] = len(segments)
            report_data["text_segments_translated"] = sum(
                len(block_segments[index]) for index in placed_block_ids
            )
            report_data["translated_segment_fraction"] = (
                report_data["text_segments_translated"] / report_data["text_segments_seen"]
                if report_data["text_segments_seen"] else 0.0
            )
            report_data["translated_block_fraction"] = (
                report_data["blocks_translated"] / report_data["blocks_seen"]
                if report_data["blocks_seen"] else 0.0
            )
            report_data["minimum_acceptable_fraction"] = 0.5
            block_fraction = report_data["translated_block_fraction"]
            segment_fraction = report_data["translated_segment_fraction"]
            character_fraction = report_data["translated_fraction"]
            if not report_data["blocks_translated"]:
                report_data["translation_status"] = "failed"
                report_data["fallback_used"] = True
                report_data["warnings"].append("No text blocks were translated.")
                if batch_failures:
                    failure_labels = list(dict.fromkeys(
                        _safe_provider_failure_label(RuntimeError(reason))
                        for _, _, reason in batch_failures
                    ))
                    report_data["failure_class"] = failure_labels
                    failure_summary = "; ".join(failure_labels[:3])
                    raise RuntimeError(
                        f"Translation failed for all text batches ({failure_summary}). "
                        "No text was translated; no translated PDF was produced."
                    )
                raise RuntimeError(
                    "No text was translated. The translation service did not produce a translated PDF; please retry later."
                )
            if (block_fraction < report_data["minimum_acceptable_fraction"]
                    or character_fraction < report_data["minimum_acceptable_fraction"]):
                report_data["translation_status"] = "failed"
                block_percent = round(block_fraction * 100)
                segment_percent = round(segment_fraction * 100)
                character_percent = round(character_fraction * 100)
                report_data["warnings"].append(
                    f"Only {block_percent}% of text blocks, {segment_percent}% of text segments, and "
                    f"{character_percent}% of source characters were translated; block and character "
                    "coverage must each reach at least 50%."
                )
                raise RuntimeError(
                    f"Only {block_percent}% of text blocks, {segment_percent}% of text segments, and "
                    f"{character_percent}% of source characters were translated (minimum 50% for "
                    "blocks and characters). No translated PDF was produced."
                )
            report_data["translation_change_fraction"] = (
                changed_source_chars / total_source_chars if total_source_chars else 0.0
            )
            report_data["minimum_change_fraction"] = 0.1
            if report_data["blocks_translated"] and report_data["translation_change_fraction"] < report_data["minimum_change_fraction"]:
                report_data["translation_status"] = "failed"
                change_percent = report_data["translation_change_fraction"]
                report_data["warnings"].append(
                    f"Only {change_percent:.0%} of source text changed in the translation; "
                    "at least 10% is required to provide a translated PDF."
                )
                raise RuntimeError(
                    f"Only {change_percent:.0%} of source text changed during translation "
                    "(minimum 10%). No translated PDF was produced."
                )
            meets_quality_gate = (
                report_data["blocks_preserved"] == 0
                or (block_fraction >= 0.95 and character_fraction >= 0.95)
            )
            report_data["translation_status"] = "translated" if meets_quality_gate else "partial"
            if not meets_quality_gate or report_data["blocks_preserved"]:
                report_data["fallback_used"] = True
                report_data["warnings"].append(
                    "Some source blocks were preserved because the translation was missing or could not fit."
                )
            _emit_monotonic_progress(96, "Embedding searchable Unicode text layer…")

            # Use TrueType/OpenType Unicode fonts per script (Latin/Devanagari, Arabic, CJK)
            # so searchable/extractable text layers preserve glyphs across scripts (ID 551).
            needed_buckets = {_detect_translation_script_bucket(t) for _, _, t, _, _ in placed}
            loaded_fonts = _load_translation_script_fonts(needed_buckets)
            default_font = loaded_fonts.get("default")
            if default_font is None:
                raise RuntimeError("Translation requires an embeddable Unicode font for its searchable text layer.")
            supports_rtl_kw = "right_to_left" in inspect.signature(fitz.TextWriter.append).parameters
            by_page: dict[int, list[tuple[fitz.Rect, str]]] = {}
            for number, bounds, translation, _, _ in placed:
                by_page.setdefault(number, []).append((bounds, translation))
            for page_number, page_entries in by_page.items():
                page = out_doc[page_number]
                page_height = float(page.rect.height)
                tw = fitz.TextWriter(page.rect)
                for bounds, translation in page_entries:
                    entry_font, is_rtl_entry = _select_font_for_text(translation, loaded_fonts)
                    max_width = max(20.0, float(bounds.width) - 2.0)
                    x_left = max(0.0, float(bounds.x0) + 1.0)
                    x_right = min(float(page.rect.width) - 1.0, max(x_left + 10.0, float(bounds.x1) - 1.0))
                    y = min(max(9.0, float(bounds.y0) + 9.0), max(9.0, page_height - 2.0))
                    for paragraph in translation.splitlines() or [translation]:
                        wrapped_lines = _wrap_text_for_font(paragraph, entry_font, max_width, fontsize=8)
                        for line in wrapped_lines:
                            if is_rtl_entry and supports_rtl_kw:
                                tw.append((x_right, y), line, font=entry_font, fontsize=8, right_to_left=1)
                            elif is_rtl_entry:
                                tw.append((x_left, y), line, font=entry_font, fontsize=8)
                            else:
                                tw.append((x_left, y), line, font=entry_font, fontsize=8)
                            y = min(y + 9.0, max(9.0, page_height - 2.0))
                tw.write_text(page, render_mode=3, overlay=False)

            by_page.clear()
            placed.clear()
            loaded_fonts.clear()
            gc.collect()
            _emit_monotonic_progress(98, "Saving translated PDF…")
            save_garbage = 2 if len(translated) > 250 else 3
            out_doc.save(str(output_path), garbage=save_garbage, deflate=True)
    _report_ai_progress(progress_callback, 100, "Translated PDF ready.")
    return output_path
