from __future__ import annotations

import ast
import base64
import csv
import hashlib
import html
import io
import ipaddress
import logging
import math
import operator
import os
import re
import signal
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF
import pypdf
from PIL import Image, ImageEnhance, ImageFilter, ImageOps
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
import pptx
from pptx.util import Inches, Pt
import docx
from docx.shared import Inches as DocxInches, Pt as DocxPt
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape, A4

logger = logging.getLogger(__name__)

MAX_WATERMARK_IMAGE_PIXELS = 20_000_000
_INTERNAL_UPLOAD_PREFIX_RE = re.compile(
    r"^(?:\d{1,4}[-_])?(?:[0-9a-fA-F]{16,32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})[_-]+"
)


def clean_display_stem(raw: str | Path | None, fallback: str = "document") -> str:
    """Strip internal storage UUID/job prefixes before exposing a filename stem."""
    if isinstance(raw, Path):
        name = raw.stem
    else:
        text = str(raw or "").strip().replace("\\", "/")
        name = Path(text).stem if text else ""
    cleaned = _INTERNAL_UPLOAD_PREFIX_RE.sub("", name).strip(" _-")
    return cleaned or fallback


def clean_display_filename(raw: str | Path | None, fallback: str = "document") -> str:
    """Strip internal storage UUID/job prefixes while preserving the file extension."""
    if raw is None or (not isinstance(raw, Path) and not str(raw).strip()):
        return fallback
    path_obj = raw if isinstance(raw, Path) else Path(str(raw).strip().replace("\\", "/"))
    stem = clean_display_stem(path_obj, Path(fallback).stem or "document")
    suffix = path_obj.suffix or Path(fallback).suffix
    return f"{stem}{suffix}"


def unicode_font_path(bold: bool = False, text: str = "") -> str:
    """Find an embeddable Unicode font so generated text has a ToUnicode map."""
    repo_font = Path(__file__).resolve().parent / "deploy" / "fonts" / "FreeSans.ttf"
    candidates = (
        [
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            Path("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"),
            Path("/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf"),
            Path(r"C:\Windows\Fonts\seguisym.ttf"),
            Path(r"C:\Windows\Fonts\arialbd.ttf"),
            Path("/Library/Fonts/Arial Bold.ttf"),
        ] if bold else [
            repo_font,
            Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf"),
            Path(r"C:\Windows\Fonts\seguisym.ttf"),
            Path(r"C:\Windows\Fonts\arial.ttf"),
            Path("/Library/Fonts/Arial.ttf"),
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            if text:
                try:
                    font = fitz.Font(fontfile=str(candidate))
                    if any(not char.isspace() and not font.has_glyph(ord(char)) for char in text):
                        continue
                except Exception:
                    continue
            return str(candidate)
    raise RuntimeError("Unicode text embedding is unavailable because no installed TrueType font supports all requested characters.")

# LibreOffice is a heavyweight process: bound the number of simultaneous
# profiles so queued requests cannot multiply CPU and resident memory usage.
MAX_CONCURRENT_OFFICE_JOBS = max(1, min(4, (os.cpu_count() or 2)))
OFFICE_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_OFFICE_JOBS)

from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage


def find_chrome_executable() -> str | None:
    """Finds Google Chrome, Chromium, or Microsoft Edge executable on Windows or Linux."""
    configured = os.environ.get("CHROME_EXECUTABLE", "").strip()
    if configured and os.path.isfile(configured):
        return configured

    candidates = [
        shutil.which("google-chrome"),
        shutil.which("chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expanduser(r"~\AppData\Local\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium-browser",
        "/usr/bin/chromium",
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def find_libreoffice_executable() -> str | None:
    """Finds LibreOffice / soffice executable on Windows, Linux, or macOS.

    LIBREOFFICE_EXECUTABLE takes precedence, for installs outside a standard path.
    """
    configured = os.environ.get("LIBREOFFICE_EXECUTABLE", "").strip()

    # Never let a Windows host path from a shared .env override Linux container
    # discovery. Docker images expose soffice through PATH and /usr/bin; those
    # locations must be checked before any configured override on POSIX hosts.
    if os.name == "posix":
        candidates = [
            shutil.which("soffice"),
            shutil.which("libreoffice"),
            "/usr/bin/soffice",
            "/usr/bin/libreoffice",
            "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        ]
        if configured and not re.match(r"^[A-Za-z]:[\\/]", configured):
            candidates.append(configured)
    else:
        candidates = [
            configured,
            shutil.which("soffice"),
            shutil.which("libreoffice"),
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
            os.path.expanduser(r"~\AppData\Local\Programs\LibreOffice\program\soffice.exe"),
        ]

    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    if configured:
        logger.warning("LIBREOFFICE_EXECUTABLE is unavailable for this runtime: %s", configured)
    return None


def _terminate_process_tree(process: subprocess.Popen[Any]) -> None:
    """Terminate soffice and its child soffice.bin process tree."""
    if process.poll() is not None:
        return

    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                check=False,
                capture_output=True,
                timeout=10,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not terminate LibreOffice process tree %s: %s", process.pid, exc)
        try:
            process.kill()
        except OSError:
            pass


def _libreoffice_export_filter(source: Path) -> str:
    """Select the explicit LibreOffice PDF export filter for the input family."""
    suffix = source.suffix.lower()
    if suffix in {".doc", ".docx"}:
        return "writer_pdf_Export"
    if suffix in {".xls", ".xlsx"}:
        return "calc_pdf_Export"
    if suffix in {".ppt", ".pptx"}:
        return "impress_pdf_Export"
    return "pdf"


def _convert_with_libreoffice(source: Path, output: Path) -> Path | None:
    """Run at most a bounded number of isolated LibreOffice conversions."""
    with OFFICE_SEMAPHORE:
        return _convert_with_libreoffice_unbounded(source, output)


def _convert_with_libreoffice_unbounded(source: Path, output: Path) -> Path | None:
    """Convert source to PDF via LibreOffice. Returns output on success, else None.

    Each call gets its own UserInstallation profile: a shared profile serializes
    concurrent jobs and can silently drop conversions.
    """
    office = find_libreoffice_executable()
    if not office:
        return None

    temp_dir = Path(tempfile.mkdtemp(prefix="paperplane-lo-"))
    process: subprocess.Popen[Any] | None = None
    try:
        command = [
            office, "--headless", "--nologo", "--nodefault", "--norestore",
            f"-env:UserInstallation={(temp_dir / 'profile').as_uri()}",
            "--convert-to", f"pdf:{_libreoffice_export_filter(source)}",
            "--outdir", str(temp_dir), str(source),
        ]
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        process = subprocess.Popen(command, **popen_kwargs)
        stdout, stderr = process.communicate(timeout=30)
        if process.returncode != 0:
            raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)

        converted = temp_dir / f"{source.stem}.pdf"
        if not converted.exists():
            alt_converted = temp_dir / f"{clean_display_stem(source)}.pdf"
            if alt_converted.exists():
                converted = alt_converted
        if converted.exists() and converted.stat().st_size > 0:
            shutil.move(str(converted), str(output))
            return output
        logger.warning("LibreOffice produced no usable PDF for %s; using fallback", source.name)
    except subprocess.TimeoutExpired:
        if process is not None:
            _terminate_process_tree(process)
            try:
                process.communicate(timeout=10)
            except subprocess.SubprocessError:
                pass
        logger.warning("LibreOffice timed out on %s; using fallback", source.name)
    except Exception as exc:
        if process is not None:
            _terminate_process_tree(process)
        logger.warning("LibreOffice failed on %s (%s); using fallback", source.name, exc)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return None


def _resolve_public_host_ips(hostname: str, port: int = 443) -> list[str]:
    """Resolve hostname and raise ValueError if any resolved address is private, loopback, or metadata."""
    normalized_host = str(hostname or "").lower().strip().rstrip(".")
    if not normalized_host:
        raise ValueError("Missing hostname in URL.")
    blocked_hosts = {
        "localhost", "127.0.0.1", "0.0.0.0", "::1",
        "metadata.google.internal", "instance-data",
        "169.254.169.254", "169.254.169.253"
    }
    if normalized_host in blocked_hosts or normalized_host.endswith(".internal") or normalized_host.endswith(".local"):
        raise ValueError(f"Access to host '{normalized_host}' is forbidden.")
    try:
        addr_info = socket.getaddrinfo(hostname, port)
    except Exception as exc:
        raise ValueError(f"Could not resolve hostname: {hostname}") from exc
    resolved_ips: list[str] = []
    for item in addr_info:
        ip_str = item[4][0]
        ip = ipaddress.ip_address(ip_str)
        # If IPv6 mapped IPv4, extract mapped IPv4
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError(f"Access to private/internal network IP ({ip_str}) is forbidden.")
        if str(ip) in ("169.254.169.254", "169.254.169.253"):
            raise ValueError("Access to cloud metadata IP is forbidden.")
        clean_ip = str(ip)
        if clean_ip not in resolved_ips:
            resolved_ips.append(clean_ip)
    if not resolved_ips:
        raise ValueError(f"Could not resolve hostname: {hostname}")
    return resolved_ips


def is_safe_url(url: str) -> tuple[bool, str]:
    """Validates URL for SSRF protection and prevents private/loopback/cloud metadata access."""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False, "Only http:// and https:// URLs are allowed."
        hostname = parsed.hostname
        if not hostname:
            return False, "Missing hostname in URL."
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        _resolve_public_host_ips(hostname, port)
        return True, ""
    except ValueError as exc:
        return False, str(exc)
    except Exception as e:
        return False, f"Invalid URL: {e}"


class SSRFRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevents HTTP redirects from pivoting into forbidden or internal addresses."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe, reason = is_safe_url(newurl)
        if not safe:
            raise ValueError(f"Redirect blocked: {reason}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class RemoteFetchHTTPError(RuntimeError):
    """Safe upstream HTTP failure metadata without retaining a signed URL."""

    def __init__(self, status_code: int, host: str, content_type: str = "") -> None:
        self.status_code = int(status_code)
        self.host = host
        self.content_type = content_type.split(";", 1)[0].strip().lower()
        super().__init__(f"Remote host returned HTTP {self.status_code}.")


def _stream_safe_url(
    url: str,
    write_chunk,
    *,
    max_size: int = 50 * 1024 * 1024,
    timeout: int = 15,
    response_metadata: dict[str, str] | None = None,
) -> tuple[str, int]:
    """Validate URL + redirects and stream response chunks into ``write_chunk``."""
    safe, reason = is_safe_url(url)
    if not safe:
        raise ValueError(reason)

    opener = urllib.request.build_opener(SSRFRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Paperplane/1.0 (SSRF-Guarded)"}
    )

    try:
        response = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as error:
        host = urllib.parse.urlsplit(url).hostname or "remote host"
        content_type = error.headers.get("Content-Type", "") if error.headers else ""
        try:
            error.close()
        except Exception:
            pass
        raise RemoteFetchHTTPError(error.code, host, content_type) from None

    with response as resp:
        final_url = resp.geturl() or url
        safe_final, final_reason = is_safe_url(final_url)
        if not safe_final:
            raise ValueError(f"Redirect blocked: {final_reason}")
        content_type = resp.headers.get("Content-Type", "application/octet-stream")
        raw_length = str(resp.headers.get("Content-Length", "") or "").strip()
        if raw_length.isdigit() and int(raw_length) > max_size:
            raise ValueError(f"Remote file exceeds maximum allowed size ({max_size // (1024 * 1024)} MB).")
        if response_metadata is not None:
            response_metadata.update({
                "content_disposition": resp.headers.get("Content-Disposition", ""),
                "content_length": raw_length,
                "final_url": final_url,
            })
        total_size = 0
        while chunk := resp.read(64 * 1024):
            total_size += len(chunk)
            if total_size > max_size:
                raise ValueError(f"Remote file exceeds maximum allowed size ({max_size // (1024 * 1024)} MB).")
            write_chunk(chunk)
        return content_type, total_size


def safe_fetch_url_to_file(
    url: str,
    dest_path: Path,
    max_size: int = 50 * 1024 * 1024,
    timeout: int = 15,
    response_metadata: dict[str, str] | None = None,
) -> tuple[Path, str, int]:
    """Stream an SSRF-validated remote response directly to disk without buffering it in RAM."""
    out_path = Path(dest_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as handle:
        content_type, total_size = _stream_safe_url(
            url,
            handle.write,
            max_size=max_size,
            timeout=timeout,
            response_metadata=response_metadata,
        )
    return out_path, content_type, total_size


def safe_fetch_url(
    url: str,
    max_size: int = 50 * 1024 * 1024,
    timeout: int = 15,
    response_metadata: dict[str, str] | None = None,
) -> tuple[bytes, str]:
    """
    Safely fetches a remote HTTP/HTTPS URL with multi-layer SSRF protection:
    - Blocks private, loopback, link-local, cloud metadata IPs
    - Inspects and validates each redirect destination before following
    - Limits response size and enforces socket timeout
    Returns: (content_bytes, content_type). Optional response metadata is limited
    to headers needed by callers; it never bypasses URL or redirect validation.
    """
    chunks: list[bytes] = []
    content_type, _ = _stream_safe_url(
        url,
        chunks.append,
        max_size=max_size,
        timeout=timeout,
        response_metadata=response_metadata,
    )
    return b"".join(chunks), content_type


_ORIGINAL_SAFE_FETCH_URL = safe_fetch_url



# ----------------------------------------------------------------------
# 1. CONVERT TO PDF
# ----------------------------------------------------------------------

def word_to_pdf(source: Path, output: Path) -> Path:
    """Converts a .docx Word document to PDF using LibreOffice or pure Python docx+reportlab."""
    if _convert_with_libreoffice(source, output):
        return output

    # Pure Python converter using python-docx and reportlab
    doc = docx.Document(str(source))
    pdf = SimpleDocTemplate(
        str(output),
        pagesize=letter,
        leftMargin=54,
        rightMargin=54,
        topMargin=54,
        bottomMargin=54,
        title="",
        author="",
        subject="",
    )
    styles = getSampleStyleSheet()
    story: list[Any] = []

    # Custom styles
    h1_style = ParagraphStyle('DocH1', parent=styles['Heading1'], fontSize=18, spaceAfter=10, textColor=colors.HexColor("#172126"))
    h2_style = ParagraphStyle('DocH2', parent=styles['Heading2'], fontSize=14, spaceAfter=8, textColor=colors.HexColor("#263437"))
    body_style = ParagraphStyle('DocBody', parent=styles['Normal'], fontSize=10, leading=14, spaceAfter=6, textColor=colors.HexColor("#333333"))

    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            story.append(Spacer(1, 6))
            continue
        # Check paragraph style
        style_name = (para.style.name or "").lower()
        if "heading 1" in style_name or "title" in style_name:
            story.append(Paragraph(text, h1_style))
        elif "heading 2" in style_name or "heading 3" in style_name:
            story.append(Paragraph(text, h2_style))
        else:
            story.append(Paragraph(text, body_style))

    for table in doc.tables:
        table_data = []
        for row in table.rows:
            row_data = [Paragraph(cell.text.strip() or "-", body_style) for cell in row.cells]
            table_data.append(row_data)
        if table_data:
            col_width = pdf.width / max(1, len(table_data[0]))
            rl_table = Table(table_data, colWidths=[col_width] * len(table_data[0]))
            rl_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#f0f4f2")),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor("#172126")),
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#dce2dc")),
            ]))
            story.append(rl_table)
            story.append(Spacer(1, 12))

    if not story:
        story.append(Paragraph(f"Document: {source.name}", h1_style))
        story.append(Paragraph("Empty document or no extractable text.", body_style))

    pdf.build(story)
    return output


_EXCEL_CELL_REF_RE = re.compile(r"(?<![A-Z0-9_])\$?([A-Z]{1,3})\$?(\d+)(?::\$?([A-Z]{1,3})\$?(\d+))?")
_EXCEL_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_EXCEL_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _excel_col_to_index(col_label: str) -> int:
    idx = 0
    for ch in col_label.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _format_evaluated_excel_number(val: float | int) -> str:
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            raise ValueError("Non-finite result")
        if abs(val - round(val)) < 1e-9:
            return str(int(round(val)))
        return f"{val:.6f}".rstrip("0").rstrip(".")
    return str(val)


def _evaluate_excel_formula(
    formula: str,
    cached_grid: list[list[Any]],
    formula_grid: list[list[str | None]],
    memo: dict[tuple[int, int], float | int | None],
    visiting: set[tuple[int, int]],
) -> str | None:
    """Safely evaluate basic arithmetic and summary formulas when openpyxl cached values are absent."""
    raw = str(formula or "").strip()
    if not raw.startswith("="):
        return None
    expr = raw[1:].strip()
    if not expr or len(expr) > 256:
        return None

    def get_cell_numeric(r_idx: int, c_idx: int) -> float | None:
        key = (r_idx, c_idx)
        if key in memo:
            cached = memo[key]
            return float(cached) if isinstance(cached, (int, float)) and not isinstance(cached, bool) else None
        if key in visiting or r_idx < 0 or c_idx < 0 or r_idx >= len(cached_grid):
            return None
        row_vals = cached_grid[r_idx]
        if c_idx >= len(row_vals):
            return None
        val = row_vals[c_idx]
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            memo[key] = val
            return float(val)
        f_text = formula_grid[r_idx][c_idx] if r_idx < len(formula_grid) and c_idx < len(formula_grid[r_idx]) else None
        if f_text and str(f_text).startswith("="):
            visiting.add(key)
            try:
                computed = _eval_node_for_expr(str(f_text)[1:].strip())
                memo[key] = computed
                return float(computed) if isinstance(computed, (int, float)) else None
            except Exception:
                memo[key] = None
                return None
            finally:
                visiting.discard(key)
        return None

    def iter_range(c1: str, r1: str, c2: str, r2: str) -> list[float]:
        col1, row1 = _excel_col_to_index(c1), int(r1) - 1
        col2, row2 = _excel_col_to_index(c2), int(r2) - 1
        r_lo, r_hi = max(0, min(row1, row2)), min(len(cached_grid) - 1, max(row1, row2))
        c_lo, c_hi = max(0, min(col1, col2)), max(col1, col2)
        if (r_hi - r_lo + 1) * (c_hi - c_lo + 1) > 5000:
            raise ValueError("Range too large")
        vals: list[float] = []
        for rr in range(r_lo, r_hi + 1):
            for cc in range(c_lo, c_hi + 1):
                num = get_cell_numeric(rr, cc)
                if num is not None:
                    vals.append(num)
        return vals

    def eval_ast(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return eval_ast(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _EXCEL_BIN_OPS:
            return float(_EXCEL_BIN_OPS[type(node.op)](eval_ast(node.left), eval_ast(node.right)))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _EXCEL_UNARY_OPS:
            return float(_EXCEL_UNARY_OPS[type(node.op)](eval_ast(node.operand)))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            fname = node.func.id.upper()
            if fname == "__CELL__":
                if len(node.args) != 2 or not all(isinstance(a, ast.Constant) and isinstance(a.value, int) for a in node.args):
                    raise ValueError("Bad cell reference")
                num = get_cell_numeric(node.args[0].value, node.args[1].value)
                return 0.0 if num is None else num
            if fname == "__RANGE__":
                raise ValueError("Range only allowed inside aggregate functions")
            flattened: list[float] = []
            for arg in node.args:
                if (
                    isinstance(arg, ast.Call)
                    and isinstance(arg.func, ast.Name)
                    and arg.func.id == "__RANGE__"
                    and len(arg.args) == 4
                    and all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in arg.args)
                ):
                    flattened.extend(iter_range(*(a.value for a in arg.args)))
                else:
                    flattened.append(eval_ast(arg))
            if fname == "SUM":
                return float(sum(flattened))
            if fname in ("AVERAGE", "AVG"):
                if not flattened:
                    raise ValueError("Empty average")
                return float(sum(flattened) / len(flattened))
            if fname == "MIN":
                if not flattened:
                    raise ValueError("Empty min")
                return float(min(flattened))
            if fname == "MAX":
                if not flattened:
                    raise ValueError("Empty max")
                return float(max(flattened))
            if fname in ("COUNT", "COUNTA"):
                return float(len(flattened))
            if fname == "ABS" and len(flattened) == 1:
                return float(abs(flattened[0]))
            if fname == "ROUND" and len(flattened) == 2:
                return float(round(flattened[0], int(flattened[1])))
        raise ValueError("Unsupported formula syntax")

    def _eval_node_for_expr(sub_expr: str) -> float:
        def replace_ref(m: re.Match[str]) -> str:
            c1, r1, c2, r2 = m.groups()
            if c2 and r2:
                return f'__RANGE__("{c1}", "{r1}", "{c2}", "{r2}")'
            return f"__CELL__({int(r1) - 1}, {_excel_col_to_index(c1)})"

        normalized = _EXCEL_CELL_REF_RE.sub(replace_ref, sub_expr)
        tree = ast.parse(normalized, mode="eval")
        return eval_ast(tree)

    try:
        computed = _eval_node_for_expr(expr)
        return _format_evaluated_excel_number(computed)
    except Exception:
        return None


def excel_to_pdf(source: Path, output: Path) -> Path:
    """Convert an Excel workbook or CSV into a readable, wrapped PDF table."""
    suffix = source.suffix.lower()
    if suffix not in {".xlsx", ".xls", ".csv"}:
        raise ValueError("Please provide a valid Excel file (.xlsx, .xls, .csv).")

    # LibreOffice's default Calc export can silently clip values when a sheet
    # has no print-area/column-width metadata. Use our bounded, wrapped table
    # renderer for modern workbooks and CSV so every cell remains readable.
    # Legacy .xls files still use LibreOffice because openpyxl cannot read them.
    if suffix == ".xls":
        try:
            if _convert_with_libreoffice(source, output):
                return output
        except Exception as lo_err:
            logger.warning(f"LibreOffice conversion failed for {source.name}: {lo_err}")
        raise ValueError("Converting legacy .xls files requires LibreOffice. Save the spreadsheet as .xlsx and retry.")

    if suffix == ".csv":
        try:
            with source.open("r", encoding="utf-8-sig", newline="") as stream:
                csv_rows = list(csv.reader(stream))
        except Exception as exc:
            raise ValueError(f"Please provide a valid UTF-8 CSV file. File parsing failed: {exc}") from exc
        sheets = [(clean_display_stem(source, "CSV"), csv_rows[:150])]
    else:
        try:
            wb = openpyxl.load_workbook(str(source), data_only=True, read_only=True)
            formula_wb = openpyxl.load_workbook(str(source), data_only=False, read_only=True)
            sheets = []
            for sheet, formula_sheet in zip(wb.worksheets, formula_wb.worksheets):
                max_row = min(sheet.max_row or 1, 150)
                max_col = min(sheet.max_column or 1, 15)
                cached_grid = [
                    list(r) for r in sheet.iter_rows(min_row=1, max_row=max_row, max_col=max_col, values_only=True)
                ]
                formula_rows = list(formula_sheet.iter_rows(min_row=1, max_row=max_row, max_col=max_col))
                formula_grid = [
                    [str(cell.value) if cell.data_type == "f" else None for cell in f_row]
                    for f_row in formula_rows
                ]
                memo: dict[tuple[int, int], float | int | None] = {}
                rows = []
                for r_idx, value_row in enumerate(cached_grid):
                    row = list(value_row)
                    f_row = formula_rows[r_idx] if r_idx < len(formula_rows) else ()
                    for index, value in enumerate(row):
                        formula_cell = f_row[index] if index < len(f_row) else None
                        if value is None and formula_cell is not None and formula_cell.data_type == "f":
                            formula = str(formula_cell.value or "")
                            computed = _evaluate_excel_formula(formula, cached_grid, formula_grid, memo, {(r_idx, index)})
                            if computed is not None:
                                row[index] = f"{computed} (Formula result unavailable in workbook; computed from {formula})"
                            else:
                                row[index] = f"Formula result unavailable (not calculated in workbook): {formula}"
                    rows.append(row)
                sheets.append((sheet.title, rows))
            wb.close()
            formula_wb.close()
        except Exception as exc:
            raise ValueError(f"Please provide a valid Excel spreadsheet (.xlsx). File parsing failed: {exc}") from exc

    pdf = SimpleDocTemplate(
        str(output),
        pagesize=landscape(A4),
        leftMargin=36,
        rightMargin=36,
        topMargin=36,
        bottomMargin=36,
        title="",
        author="",
        subject="",
    )
    styles = getSampleStyleSheet()
    story: list[Any] = []
    sheet_title_style = ParagraphStyle('SheetTitle', parent=styles['Heading2'], fontSize=14, spaceAfter=10, textColor=colors.HexColor("#172126"))
    cell_style = ParagraphStyle('Cell', parent=styles['Normal'], fontSize=8, leading=10, splitLongWords=1, wordWrap='CJK')

    for sheet_title, source_rows in sheets:
        story.append(Paragraph(f"Sheet: {html.escape(str(sheet_title))}", sheet_title_style))
        data: list[list[Any]] = []
        max_cols = min(max((len(row) for row in source_rows), default=1), 15)  # Landscape page width bound

        for row in source_rows:
            row_vals = []
            has_val = False
            for c in range(max_cols):
                val = row[c] if c < len(row) else None
                if val is not None:
                    has_val = True
                    row_vals.append(Paragraph(html.escape(str(val)), cell_style))
                else:
                    row_vals.append(Paragraph("", cell_style))
            if has_val:
                data.append(row_vals)

        if data:
            col_width = (pdf.width) / max(1, len(data[0]))
            table = Table(data, colWidths=[col_width] * len(data[0]))
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#263437")),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.HexColor("#ffffff"), colors.HexColor("#f8faf8")]),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#dce2dc")),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                ('TOPPADDING', (0, 0), (-1, -1), 4),
            ]))
            story.append(table)
            story.append(Spacer(1, 18))

    if not story:
        story.append(Paragraph("Empty Excel Workbook", sheet_title_style))

    pdf.build(story)
    return output


def powerpoint_to_pdf(source: Path, output: Path) -> Path:
    """Converts a PowerPoint presentation (.pptx) to PDF."""
    if _convert_with_libreoffice(source, output):
        return output

    prs = pptx.Presentation(str(source))
    pdf = SimpleDocTemplate(
        str(output),
        pagesize=landscape(letter),
        leftMargin=40,
        rightMargin=40,
        topMargin=40,
        bottomMargin=40,
        title="",
        author="",
        subject="",
    )
    styles = getSampleStyleSheet()
    story: list[Any] = []
    slide_title_style = ParagraphStyle('SlideTitle', parent=styles['Heading1'], fontSize=16, spaceAfter=12, textColor=colors.HexColor("#172126"))
    body_style = ParagraphStyle('SlideBody', parent=styles['Normal'], fontSize=11, leading=15, spaceAfter=8, textColor=colors.HexColor("#333333"))

    for idx, slide in enumerate(prs.slides, 1):
        story.append(Paragraph(f"Slide {idx}", slide_title_style))
        for shape in slide.shapes:
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    text = paragraph.text.strip()
                    if text:
                        story.append(Paragraph(text, body_style))
        story.append(Spacer(1, 24))

    if not story:
        story.append(Paragraph(f"Presentation: {source.name}", slide_title_style))

    pdf.build(story)
    return output


def _prepare_safe_html_for_chrome(html_bytes: bytes, content_type: str, final_url: str) -> str:
    """Decode fetched HTML, resolve relative links to ``final_url``, and strip scripts/redirects/private subresources."""
    charset_match = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", content_type or "", re.IGNORECASE)
    charset = charset_match.group(1) if charset_match else "utf-8"
    try:
        doc = html_bytes.decode(charset, errors="replace")
    except LookupError:
        doc = html_bytes.decode("utf-8", errors="replace")

    doc = re.sub(r"<script\b[^>]*>.*?</script>", "", doc, flags=re.IGNORECASE | re.DOTALL)
    doc = re.sub(r"<meta\b[^>]*http-equiv\s*=\s*['\"]?refresh['\"]?[^>]*>", "", doc, flags=re.IGNORECASE)
    doc = re.sub(r"\s+on[a-z0-9_]+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", "", doc, flags=re.IGNORECASE)

    def _sanitize_url_ref(raw_ref: str) -> str:
        candidate = html.unescape(raw_ref.strip())
        if not candidate or candidate.startswith(("#", "data:image/png", "data:image/jpeg", "data:image/jpg", "data:image/webp", "data:image/gif")):
            return raw_ref
        lowered = candidate.lower()
        if lowered.startswith(("javascript:", "vbscript:", "file:", "about:", "blob:", "data:")):
            return ""
        resolved = urllib.parse.urljoin(final_url, candidate)
        parsed = urllib.parse.urlsplit(resolved)
        if parsed.scheme in ("http", "https"):
            safe, _ = is_safe_url(resolved)
            return resolved if safe else ""
        return ""

    def _rewrite_attr(match: re.Match[str]) -> str:
        attr_name = match.group(1)
        quote = match.group(2)
        raw_val = match.group(3)
        rewritten = _sanitize_url_ref(raw_val)
        return f"{attr_name}={quote}{html.escape(rewritten, quote=True)}{quote}"

    doc = re.sub(
        r"\b(href|src|action|poster)\s*=\s*([\"'])(.*?)\2",
        _rewrite_attr,
        doc,
        flags=re.IGNORECASE | re.DOTALL,
    )

    def _rewrite_css_url(match: re.Match[str]) -> str:
        raw_val = match.group(1).strip().strip("\"'")
        rewritten = _sanitize_url_ref(raw_val)
        return f"url('{rewritten}')" if rewritten else "url('')"

    doc = re.sub(r"url\(\s*([^)]+?)\s*\)", _rewrite_css_url, doc, flags=re.IGNORECASE)
    if not re.search(r"<base\b", doc, re.IGNORECASE):
        base_tag = f'<base href="{html.escape(final_url, quote=True)}" />'
        if re.search(r"<head\b[^>]*>", doc, re.IGNORECASE):
            doc = re.sub(r"(<head\b[^>]*>)", lambda m: m.group(1) + base_tag, doc, count=1, flags=re.IGNORECASE)
        else:
            doc = f"<!doctype html><html><head>{base_tag}</head><body>{doc}</body></html>"
    return doc


def _run_chrome_html_file_to_pdf(
    chrome: str,
    html_text: str,
    target_output: Path,
    *,
    disable_js: bool = False,
    host_resolver_rules: str | None = None,
    html_filename: str = "page.html",
) -> None:
    """Render a local temporary HTML file to PDF inside an isolated writable Chrome profile."""
    with tempfile.TemporaryDirectory(prefix="paperplane-html-to-pdf-") as profile_dir:
        profile_path = Path(profile_dir)
        html_path = profile_path / html_filename
        html_path.write_text(html_text, encoding="utf-8")
        chrome_env = os.environ.copy()
        chrome_env.update({
            "HOME": profile_dir,
            "XDG_CONFIG_HOME": str(profile_path / "config"),
            "XDG_CACHE_HOME": str(profile_path / "cache"),
        })
        command = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-translate",
            "--disable-dev-shm-usage",
        ]
        if disable_js:
            command.append("--disable-javascript")
        if host_resolver_rules:
            command.append(f"--host-resolver-rules={host_resolver_rules}")
        command.extend([
            f"--user-data-dir={profile_dir}",
            f"--print-to-pdf={target_output}",
            html_path.as_uri(),
        ])
        subprocess.run(command, check=True, timeout=60, env=chrome_env)


_RAW_HTML_ATTR_URL_RE = re.compile(
    r"""(?ix)
    (?:
        \b(?:src|href|action|poster|data|background|formaction|cite)\s*=\s*(?:["']([^"']+)["']|([^\s>]+))
        | url\(\s*(?:["']([^"']+)["']|([^)\s]+))\s*\)
        | <meta\b[^>]*http-equiv\s*=\s*["']?refresh["']?[^>]*content\s*=\s*["'][^"']*url=([^"';\s>]+)
        | \b(?:fetch|open|assign|replace)\s*\(\s*["']([^"']+)["']
    )
    """
)
_RAW_HTML_LITERAL_NET_URL_RE = re.compile(
    r"""(?i)\b(?:https?|file|ftp|gopher|php|jar)://[^\s"'<>()]+"""
)


_INERT_XML_NAMESPACE_URLS = frozenset({
    "http://www.w3.org/2000/svg",
    "https://www.w3.org/2000/svg",
    "http://www.w3.org/1999/xhtml",
    "https://www.w3.org/1999/xhtml",
    "http://www.w3.org/1999/xlink",
    "https://www.w3.org/1999/xlink",
    "http://www.w3.org/xml/1998/namespace",
    "https://www.w3.org/xml/1998/namespace",
})


def _validate_raw_html_ssrf(raw_html: str) -> str:
    """Validate all embedded network references in raw HTML and return strict Chrome host resolver rules (ID 573)."""
    text = str(raw_html or "")
    candidates: list[tuple[str, bool]] = []
    for match in _RAW_HTML_ATTR_URL_RE.finditer(text):
        for group in match.groups():
            if group:
                candidates.append((group.strip(), True))
    for match in _RAW_HTML_LITERAL_NET_URL_RE.finditer(text):
        candidates.append((match.group(0).strip(), False))

    pinned_entries: list[str] = []
    seen_hosts: set[str] = set()
    for raw_url, from_attr in candidates:
        lowered = raw_url.lower()
        if lowered.startswith(("data:", "blob:", "mailto:", "tel:", "about:", "#")):
            continue
        if not from_attr and lowered.rstrip("/") in _INERT_XML_NAMESPACE_URLS:
            continue
        if lowered.startswith("//"):
            normalized = "https:" + raw_url
        elif re.match(r"^[a-z][a-z0-9+.-]*://", lowered):
            if not lowered.startswith(("http://", "https://")):
                raise ValueError("This address is not allowed (private or internal network). Enter a public HTTP or HTTPS URL.")
            normalized = raw_url
        else:
            continue

        safe, reason = is_safe_url(normalized)
        if not safe:
            lowered_reason = reason.lower()
            if any(k in lowered_reason for k in ("forbidden", "private/internal", "metadata")):
                raise ValueError("This address is not allowed (private or internal network). Enter a public HTTP or HTTPS URL.")
            if "could not resolve hostname" in lowered_reason:
                # Leave unresolvable references unpinned so Chrome's trailing MAP * ~NOTFOUND blocks them cleanly.
                continue
            raise ValueError(f"Security Guard: {reason}")
        parsed = urllib.parse.urlsplit(normalized)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            pinned_ips = _resolve_public_host_ips(host, port)
        except ValueError as err:
            lowered_err = str(err).lower()
            if any(k in lowered_err for k in ("forbidden", "private/internal", "metadata")):
                raise ValueError("This address is not allowed (private or internal network). Enter a public HTTP or HTTPS URL.") from err
            if "could not resolve hostname" in lowered_err:
                continue
            raise
        if host and pinned_ips and host not in seen_hosts:
            seen_hosts.add(host)
            pinned_entries.append(f"MAP {host} {pinned_ips[0]}")

    pinned_entries.append("MAP * ~NOTFOUND")
    return ", ".join(pinned_entries)


def html_to_pdf(url_or_content: str, output: Path, is_url: bool = True) -> Path:
    """Renders an HTML URL or raw HTML content into a PDF using Headless Chrome with SSRF guards."""
    chrome = find_chrome_executable()
    if is_url:
        safe, reason = is_safe_url(url_or_content)
        if not safe:
            if "forbidden" in reason.lower() or "private/internal" in reason.lower() or "metadata" in reason.lower():
                raise ValueError("This address is not allowed (private or internal network). Enter a public HTTP or HTTPS URL.")
            raise ValueError(f"Security Guard: {reason}")
        if not chrome:
            raise ValueError("Headless browser is required for rendering web URLs.")

        meta: dict[str, str] = {}
        try:
            raw_html, content_type = safe_fetch_url(
                url_or_content,
                max_size=15 * 1024 * 1024,
                timeout=20,
                response_metadata=meta,
            )
        except RemoteFetchHTTPError as err:
            raise ValueError(f"Webpage fetch failed with HTTP {err.status_code}.") from err
        except ValueError as err:
            msg = str(err)
            lowered = msg.lower()
            if "forbidden" in lowered or "private/internal" in lowered or "metadata" in lowered or "redirect blocked" in lowered:
                raise ValueError("This address is not allowed (private or internal network). Enter a public HTTP or HTTPS URL.") from err
            raise

        final_url = meta.get("final_url") or url_or_content
        safe_final, final_reason = is_safe_url(final_url)
        if not safe_final:
            raise ValueError(f"This address is not allowed (private or internal network): {final_reason}")

        parsed_final = urllib.parse.urlsplit(final_url)
        final_host = (parsed_final.hostname or "").strip().lower()
        final_port = parsed_final.port or (443 if parsed_final.scheme == "https" else 80)
        try:
            pinned_ips = _resolve_public_host_ips(final_host, final_port)
        except ValueError as err:
            raise ValueError("This address is not allowed (private or internal network). Enter a public HTTP or HTTPS URL.") from err

        ct_lower = (content_type or "").split(";", 1)[0].strip().lower()
        if ct_lower and ("html" not in ct_lower and not ct_lower.startswith("text/")):
            raise ValueError(f"Expected an HTML webpage, got {ct_lower}.")

        prepared_html = _prepare_safe_html_for_chrome(raw_html, content_type, final_url)
        resolver_rule = f"MAP {final_host} {pinned_ips[0]}, MAP * ~NOTFOUND"
        _run_chrome_html_file_to_pdf(
            chrome,
            prepared_html,
            output,
            disable_js=True,
            host_resolver_rules=resolver_rule,
            html_filename="source.html",
        )
        return output
    else:
        # Raw HTML content: validate embedded URLs against SSRF rules, disable JS, and enforce DNS pinning.
        pinned_rules = _validate_raw_html_ssrf(url_or_content)
        if chrome:
            temp_dir = Path(tempfile.mkdtemp())
            temp_pdf = temp_dir / "output.pdf"
            try:
                _run_chrome_html_file_to_pdf(
                    chrome,
                    url_or_content,
                    temp_pdf,
                    disable_js=True,
                    host_resolver_rules=pinned_rules,
                    html_filename="snippet.html",
                )
                if temp_pdf.exists() and temp_pdf.stat().st_size > 0:
                    shutil.move(str(temp_pdf), str(output))
                    return output
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)

        # Fallback to ReportLab formatted text
        clean_text = re.sub(r'<[^>]+>', ' ', url_or_content)
        return text_to_pdf(clean_text, output)


def images_to_pdf(
    inputs: list[Path],
    output: Path,
    page_size: str = "a4",
    orientation: str = "auto",
    margin_pt: float = 0.0,
    fit_mode: str = "fit"
) -> Path:
    """Converts one or more image files (JPG, PNG, WebP, TIFF, BMP) into a high-quality multi-page PDF."""
    if not inputs:
        raise ValueError("No images provided for PDF conversion.")

    doc = fitz.open()
    PAGE_SIZES = {
        "a4": (595.28, 841.89),
        "letter": (612.0, 792.0),
    }

    for path in inputs:
        if not path.exists():
            continue
        try:
            with Image.open(path) as pil_img:
                pil_img = ImageOps.exif_transpose(pil_img)
                if pil_img.mode in ("RGBA", "LA", "P"):
                    bg = Image.new("RGB", pil_img.size, (255, 255, 255))
                    if pil_img.mode == "RGBA":
                        bg.paste(pil_img, mask=pil_img.split()[3])
                    else:
                        bg.paste(pil_img.convert("RGBA"))
                    clean_img = bg
                else:
                    clean_img = pil_img.convert("RGB")

                buf = io.BytesIO()
                clean_img.save(buf, format="JPEG", quality=95)
                img_bytes = buf.getvalue()
                orig_w, orig_h = clean_img.size
        except Exception as e:
            raise ValueError(f"Could not load image '{path.name}': {e}") from e

        if page_size.lower() in PAGE_SIZES:
            pw, ph = PAGE_SIZES[page_size.lower()]
        else:
            pw, ph = float(orig_w) + 2 * margin_pt, float(orig_h) + 2 * margin_pt

        # Apply orientation
        if orientation == "auto":
            if orig_w > orig_h and ph > pw:
                pw, ph = ph, pw
            elif orig_h > orig_w and pw > ph:
                pw, ph = ph, pw
        elif orientation == "landscape" and ph > pw:
            pw, ph = ph, pw
        elif orientation == "portrait" and pw > ph:
            pw, ph = ph, pw

        page = doc.new_page(width=pw, height=ph)
        usable_w = max(10.0, pw - 2 * margin_pt)
        usable_h = max(10.0, ph - 2 * margin_pt)

        if fit_mode == "fill":
            scale = max(usable_w / orig_w, usable_h / orig_h)
            draw_w = orig_w * scale
            draw_h = orig_h * scale
            x = margin_pt + (usable_w - draw_w) / 2
            y = margin_pt + (usable_h - draw_h) / 2
        elif fit_mode == "original":
            draw_w = min(float(orig_w), usable_w)
            draw_h = min(float(orig_h), usable_h)
            x = margin_pt + (usable_w - draw_w) / 2
            y = margin_pt + (usable_h - draw_h) / 2
        else:  # "fit"
            scale = min(usable_w / orig_w, usable_h / orig_h)
            draw_w = orig_w * scale
            draw_h = orig_h * scale
            x = margin_pt + (usable_w - draw_w) / 2
            y = margin_pt + (usable_h - draw_h) / 2

        rect = fitz.Rect(x, y, x + draw_w, y + draw_h)
        page.insert_image(rect, stream=img_bytes)

    if len(doc) == 0:
        raise ValueError("No valid images could be converted.")

    temp_out = output.with_name(f"{output.stem}_img_tmp_{uuid.uuid4().hex[:6]}.pdf")
    doc.save(str(temp_out), garbage=3, deflate=True)
    doc.close()
    temp_out.replace(output)
    return output


def text_to_pdf(
    source: Path | str,
    output: Path,
    font_size: float = 10,
    line_spacing: float = 14,
    margin_pt: float = 54
) -> Path:
    """Converts plain text (.txt) into a cleanly formatted, paginated PDF document."""
    if isinstance(source, Path):
        text = source.read_text(encoding="utf-8", errors="replace")
        title = clean_display_stem(source, "Text Document")
    else:
        text = str(source)
        title = "Text Document"

    styles = getSampleStyleSheet()
    story: list[Any] = []

    h_style = ParagraphStyle(
        'TextTitle', parent=styles['Heading1'],
        fontSize=16, spaceAfter=14, textColor=colors.HexColor("#172126")
    )
    b_style = ParagraphStyle(
        'TextBody', parent=styles['Normal'],
        fontSize=font_size, leading=line_spacing, spaceAfter=6,
        textColor=colors.HexColor("#222222")
    )

    story.append(Paragraph(title, h_style))
    story.append(Spacer(1, 10))

    for para in text.split("\n\n"):
        para = para.strip()
        if not para:
            story.append(Spacer(1, 6))
            continue
        clean_para = (
            para.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\n", "<br/>")
        )
        story.append(Paragraph(clean_para, b_style))

    pdf = SimpleDocTemplate(
        str(output),
        pagesize=A4,
        leftMargin=margin_pt,
        rightMargin=margin_pt,
        topMargin=margin_pt,
        bottomMargin=margin_pt,
        title="",
        author="",
        subject="",
    )
    pdf.build(story)
    return output


def markdown_to_pdf(source: Path | str, output: Path) -> Path:
    """Converts a Markdown (.md) document or text into a professional PDF with styled tables and headers."""
    if isinstance(source, Path):
        md_text = source.read_text(encoding="utf-8", errors="replace")
        title = clean_display_stem(source, "Markdown Document")
    else:
        md_text = str(source)
        title = "Markdown Document"

    import markdown_it
    md = markdown_it.MarkdownIt("gfm-like").enable("table").enable("strikethrough")
    body_html = md.render(md_text)

    full_html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
@page {{
    size: A4;
    margin: 20mm;
}}
body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    color: #172126;
    line-height: 1.6;
    font-size: 11pt;
    margin: 0;
    padding: 0;
}}
h1, h2, h3, h4 {{
    color: #0f171b;
    margin-top: 1.5em;
    margin-bottom: 0.5em;
    font-weight: 600;
}}
h1 {{ font-size: 20pt; border-bottom: 2px solid #e1e8e5; padding-bottom: 6px; }}
h2 {{ font-size: 15pt; border-bottom: 1px solid #e1e8e5; padding-bottom: 4px; }}
h3 {{ font-size: 13pt; }}
p {{ margin: 0.8em 0; }}
code {{
    background: #f1f5f3;
    padding: 2px 6px;
    border-radius: 4px;
    font-family: Consolas, "Courier New", monospace;
    font-size: 9.5pt;
}}
pre {{
    background: #f1f5f3;
    padding: 12px;
    border-radius: 6px;
    overflow-x: auto;
    font-size: 9pt;
    line-height: 1.4;
}}
pre code {{ background: none; padding: 0; }}
blockquote {{
    border-left: 4px solid #37b27d;
    margin: 1em 0;
    padding: 8px 16px;
    color: #445551;
    background: #f7faf8;
}}
table {{
    border-collapse: collapse;
    width: 100%;
    margin: 1.5em 0;
    font-size: 10pt;
}}
th, td {{
    border: 1px solid #dce4e0;
    padding: 8px 12px;
    text-align: left;
}}
th {{
    background: #f0f4f2;
    font-weight: 600;
}}
tr:nth-child(even) {{ background: #fafcfb; }}
ul, ol {{ padding-left: 24px; margin: 0.8em 0; }}
li {{ margin-bottom: 4px; }}
</style>
</head>
<body>
{body_html}
</body>
</html>"""

    chrome = find_chrome_executable()
    if chrome:
        temp_dir = Path(tempfile.mkdtemp())
        temp_html = temp_dir / "index.html"
        temp_pdf = temp_dir / "output.pdf"
        temp_html.write_text(full_html, encoding="utf-8")
        try:
            subprocess.run(
                [
                    chrome,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-sync",
                    "--disable-translate",
                    f"--print-to-pdf={temp_pdf}",
                    str(temp_html),
                ],
                check=True, timeout=60
            )
            if temp_pdf.exists() and temp_pdf.stat().st_size > 0:
                shutil.move(str(temp_pdf), str(output))
                return output
        except Exception:
            pass
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    # Fallback to text_to_pdf
    return text_to_pdf(md_text, output)


# ----------------------------------------------------------------------
# 2. CONVERT FROM PDF (PHASE 5 ENGINE)
# ----------------------------------------------------------------------

def _sanitize_xml_text(value: Any) -> str:
    """Remove code points forbidden by XML 1.0 while preserving valid Unicode."""
    text = str(value or "")
    return "".join(
        char for char in text
        if char in "\t\n\r"
        or 0x20 <= ord(char) <= 0xD7FF
        or 0xE000 <= ord(char) <= 0xFFFD
        or 0x10000 <= ord(char) <= 0x10FFFF
    )


def pdf_to_word(source: Path, output: Path, pages: str = "all", document_name: str | None = None) -> Path:
    """Converts a PDF into an editable Microsoft Word (.docx) document."""
    # Prefer real editable text. pdf2docx may rasterize complex pages into huge
    # images, so use images only for pages without an extractable text layer.
    doc = fitz.open(str(source))
    out_docx = docx.Document()
    for page in doc:
        text = page.get_text("text").strip()
        raw_blocks = page.get_text("dict").get("blocks", [])
        image_blocks = [b for b in raw_blocks if b.get("type") == 1]
        if text:
            tables = page.find_tables().tables
            table_boxes = [fitz.Rect(table.bbox) for table in tables]
            section = out_docx.sections[-1]
            max_width = section.page_width - section.left_margin - section.right_margin
            elements: list[tuple[float, float, str, Any]] = []
            for block in page.get_text("blocks", sort=True):
                if block[6] != 0:
                    continue
                b_rect = fitz.Rect(block[:4])
                if any(box.contains(b_rect) or (b_rect.intersect(box).get_area() > 0.6 * max(1.0, b_rect.get_area())) for box in table_boxes):
                    continue
                if block[4].strip():
                    elements.append((float(block[1]), float(block[0]), "text", block[4].strip()))
            for table in tables:
                rows = table.extract()
                if rows:
                    elements.append((float(table.bbox[1]), float(table.bbox[0]), "table", rows))
            for img_block in image_blocks:
                bbox = img_block.get("bbox", [0, 0, 0, 0])
                if (bbox[2] - bbox[0]) < 8 or (bbox[3] - bbox[1]) < 8:
                    continue
                elements.append((float(bbox[1]), float(bbox[0]), "image", img_block))

            elements.sort(key=lambda item: (round(item[0], 1), round(item[1], 1)))
            for _y0, _x0, kind, payload in elements:
                if kind == "text":
                    out_docx.add_paragraph(_sanitize_xml_text(payload))
                elif kind == "table":
                    target = out_docx.add_table(rows=len(payload), cols=max(map(len, payload)))
                    target.style = "Table Grid"
                    for row_index, row in enumerate(payload):
                        for column_index, value in enumerate(row):
                            target.cell(row_index, column_index).text = _sanitize_xml_text(value)
                elif kind == "image":
                    try:
                        image = Image.open(io.BytesIO(payload["image"])).convert("RGB")
                        image.thumbnail((1600, 2000), Image.Resampling.LANCZOS)
                        buffer = io.BytesIO()
                        image.save(buffer, format="JPEG", quality=85)
                        buffer.seek(0)
                        width_pt = max(24.0, float(payload["bbox"][2] - payload["bbox"][0]))
                        out_docx.add_picture(buffer, width=min(max_width, docx.shared.Pt(width_pt)))
                    except Exception:
                        continue
        else:
            pixmap = page.get_pixmap(matrix=fitz.Matrix(150 / 72, 150 / 72), alpha=False)
            image = io.BytesIO(pixmap.tobytes("png"))
            section = out_docx.sections[-1]
            max_width = section.page_width - section.left_margin - section.right_margin
            out_docx.add_picture(image, width=max_width)
        if page.number < doc.page_count - 1:
            out_docx.add_page_break()
    properties = out_docx.core_properties
    raw_meta_title = str((doc.metadata or {}).get("title") or "").strip()
    internal_prefix_re = r"^(?:[a-f0-9]{20,}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})(?:[_-]|$)"
    clean_meta_title = (
        raw_meta_title
        if raw_meta_title
        and raw_meta_title.lower() != "untitled"
        and not re.match(internal_prefix_re, raw_meta_title, re.I)
        else ""
    )
    if document_name:
        clean_stem_title = clean_display_stem(document_name, "")
    else:
        stem_title = clean_display_stem(source, "")
        clean_stem_title = (
            stem_title
            if stem_title
            and stem_title.lower() != "untitled"
            and not re.match(internal_prefix_re, stem_title, re.I)
            else ""
        )
    chosen_title = clean_meta_title or clean_stem_title
    properties.title = _sanitize_xml_text(chosen_title) if chosen_title else ""
    for field_name in ("author", "subject", "keywords", "comments", "category", "identifier", "language", "last_modified_by"):
        value = getattr(properties, field_name, None)
        if isinstance(value, str):
            setattr(properties, field_name, _sanitize_xml_text(value))
    out_docx.save(str(output))
    doc.close()
    return output


def pdf_to_excel(source: Path, output: Path, pages: str = "all") -> Path:
    """Extracts tables and tabular data from PDF into an Excel (.xlsx) workbook."""
    doc = fitz.open(str(source))
    wb = openpyxl.Workbook()
    wb.remove(wb.active)  # Remove default sheet

    header_fill = PatternFill(start_color="172126", end_color="172126", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    cell_border = Border(
        left=Side(style='thin', color='DCE2DC'),
        right=Side(style='thin', color='DCE2DC'),
        top=Side(style='thin', color='DCE2DC'),
        bottom=Side(style='thin', color='DCE2DC')
    )

    tables_found = 0
    for page_idx, page in enumerate(doc, 1):
        tabs = page.find_tables()
        if tabs.tables:
            for tab_idx, tab in enumerate(tabs, 1):
                tables_found += 1
                sheet = wb.create_sheet(title=f"P{page_idx}_T{tab_idx}")
                data = tab.extract()
                for r_idx, row in enumerate(data, 1):
                    for c_idx, val in enumerate(row, 1):
                        cell = sheet.cell(row=r_idx, column=c_idx, value=str(val) if val is not None else "")
                        cell.border = cell_border
                        if r_idx == 1:
                            cell.fill = header_fill
                            cell.font = header_font
                        cell.alignment = Alignment(vertical="center", wrap_text=True)

    # If no explicit tables were detected, extract lines and columnar text
    if tables_found == 0:
        sheet = wb.create_sheet(title="Extracted Data")
        current_row = 1
        for page_idx, page in enumerate(doc, 1):
            words = page.get_text("words", sort=True)
            rows: list[list[tuple]] = []
            for word in sorted(words, key=lambda item: (item[1], item[0])):
                matching_row = next((row for row in rows if abs(row[0][1] - word[1]) <= 3), None)
                if matching_row is None:
                    rows.append([word])
                else:
                    matching_row.append(word)
            for row_words in rows:
                row_words.sort(key=lambda word: word[0])
                cells: list[str] = []
                current_cell: list[str] = []
                previous_end = None
                for word in row_words:
                    if previous_end is not None and word[0] - previous_end >= 28 and current_cell:
                        cells.append(" ".join(current_cell))
                        current_cell = []
                    current_cell.append(word[4])
                    previous_end = word[2]
                if current_cell:
                    cells.append(" ".join(current_cell))
                for column_idx, value in enumerate(cells, 1):
                    sheet.cell(row=current_row, column=column_idx, value=value)
                current_row += 1
            current_row += 1

    wb.save(str(output))
    doc.close()
    return output


def pdf_to_powerpoint(source: Path, output: Path, pages: str = "all", mode: str = "visual") -> Path:
    """Converts PDF pages into 16:9 presentation slides (.pptx)."""
    doc = fitz.open(str(source))
    prs = pptx.Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_slide_layout = prs.slide_layouts[6]

    for page in doc:
        slide = prs.slides.add_slide(blank_slide_layout)
        pix = page.get_pixmap(dpi=200)
        img_bytes = io.BytesIO(pix.tobytes("png"))

        img_ratio = pix.width / pix.height
        slide_ratio = prs.slide_width / prs.slide_height

        if img_ratio > slide_ratio:
            width = prs.slide_width
            height = width / img_ratio
            left = 0
            top = (prs.slide_height - height) / 2
        else:
            height = prs.slide_height
            width = height * img_ratio
            top = 0
            left = (prs.slide_width - width) / 2

        slide.shapes.add_picture(img_bytes, left, top, width, height)

        if mode == "editable":
            for block in page.get_text("blocks"):
                if block[6] == 0:  # text block
                    bx0, by0, bx1, by1, btext, _, _ = block
                    scale_x = float(width / page.rect.width)
                    scale_y = float(height / page.rect.height)
                    tb_left = left + Inches(bx0 * scale_x / 72.0)
                    tb_top = top + Inches(by0 * scale_y / 72.0)
                    tb_w = max(Inches(0.5), Inches((bx1 - bx0) * scale_x / 72.0))
                    tb_h = max(Inches(0.3), Inches((by1 - by0) * scale_y / 72.0))
                    tx_box = slide.shapes.add_textbox(tb_left, tb_top, tb_w, tb_h)
                    tf = tx_box.text_frame
                    tf.word_wrap = True
                    tf.text = btext.strip()

    prs.save(str(output))
    doc.close()
    return output


def pdf_to_images(
    source: Path,
    output: Path,
    fmt: str = "jpg",
    dpi: int = 150,
    pages: str = "all",
    quality: int = 85
) -> Path:
    """Exports PDF pages as JPG, PNG, or WebP images, bundled in a ZIP archive or single image."""
    fmt = fmt.lower()
    if fmt in ("jpeg", "jpg"):
        fmt = "jpg"
    elif fmt == "png":
        fmt = "png"
    elif fmt == "webp":
        fmt = "webp"
    else:
        fmt = "jpg"

    doc = fitz.open(str(source))
    total_pages = len(doc)

    if pages == "all" or not str(pages or "").strip():
        target_indices = list(range(total_pages))
    else:
        target_indices = []
        page_spec = str(pages).strip()
        if not re.fullmatch(r"\d+(?:\s*-\s*\d+)?(?:\s*,\s*\d+(?:\s*-\s*\d+)?)*", page_spec):
            doc.close()
            raise ValueError("Enter page numbers or ranges such as 1, 3-5, or leave blank for all pages.")
        for part in page_spec.split(","):
            part = part.strip()
            if "-" in part:
                s, e = part.split("-", 1)
                start, end = int(s.strip()), int(e.strip())
                if start > end:
                    doc.close()
                    raise ValueError("Page ranges must be written from the smaller page number to the larger one.")
                if start < 1 or end > total_pages:
                    doc.close()
                    raise ValueError(f"Choose pages from 1 to {total_pages}.")
                target_indices.extend(range(start - 1, end))
            else:
                page_number = int(part)
                if page_number < 1 or page_number > total_pages:
                    doc.close()
                    raise ValueError(f"Choose pages from 1 to {total_pages}.")
                target_indices.append(page_number - 1)
        if not target_indices:
            doc.close()
            raise ValueError("Select at least one page to export.")
        target_indices = list(dict.fromkeys(target_indices))

    if len(target_indices) == 1 and output.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        page = doc[target_indices[0]]
        pix = page.get_pixmap(dpi=dpi)
        if fmt == "jpg":
            pix.save(str(output), jpg_quality=quality)
        elif fmt == "png":
            pix.save(str(output))
        elif fmt == "webp":
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            img.save(str(output), format="WEBP", quality=quality)
        doc.close()
        return output

    zip_path = output.with_suffix(".zip") if output.suffix.lower() != ".zip" else output
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx in target_indices:
            page = doc[idx]
            pix = page.get_pixmap(dpi=dpi)
            img_name = f"page_{idx + 1:03d}.{fmt}"
            if fmt == "jpg":
                img_bytes = pix.tobytes("jpeg", jpg_quality=quality)
            elif fmt == "png":
                img_bytes = pix.tobytes("png")
            elif fmt == "webp":
                buf = io.BytesIO()
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                img.save(buf, format="WEBP", quality=quality)
                img_bytes = buf.getvalue()
            zf.writestr(img_name, img_bytes)

    doc.close()
    return zip_path


def pdf_to_text(source: Path, output: Path, pages: str = "all") -> Path:
    """Extracts clean Unicode text from PDF with reading order and page headers."""
    doc = fitz.open(str(source))
    total_pages = len(doc)
    target_indices = list(range(total_pages)) if pages == "all" else []
    if not target_indices:
        for part in pages.split(","):
            part = part.strip()
            if "-" in part:
                s, e = part.split("-", 1)
                try:
                    for p in range(int(s), int(e) + 1):
                        if 1 <= p <= total_pages:
                            target_indices.append(p - 1)
                except ValueError:
                    pass
            else:
                try:
                    p = int(part)
                    if 1 <= p <= total_pages:
                        target_indices.append(p - 1)
                except ValueError:
                    pass
        if not target_indices:
            target_indices = list(range(total_pages))

    extracted_parts = []
    for idx in target_indices:
        page = doc[idx]
        text = page.get_text("text").strip()
        # Fallback to OCR if page has little/no text and contains images
        if len(text) < 30 and len(page.get_images(full=True)) > 0:
            lang_file = TESSDATA_DIR / "eng.traineddata"
            if lang_file.exists():
                try:
                    tp = page.get_textpage_ocr(language="eng", dpi=150, full=True, tessdata=str(TESSDATA_DIR))
                    ocr_text = tp.extractText().strip()
                    if len(ocr_text) > len(text):
                        text = ocr_text
                except Exception:
                    pass
        extracted_parts.append(f"--- Page {idx + 1} ---\n{text}")

    full_text = "\n\n".join(extracted_parts) + "\n"
    output.write_text(full_text, encoding="utf-8")
    doc.close()
    return output


def pdf_to_markdown(
    source: Path,
    output: Path,
    pages: str = "all",
    document_name: str | None = None,
) -> Path:
    """Converts PDF document into structured Markdown preserving headings, lists, and tables."""
    doc = fitz.open(str(source))
    total_pages = len(doc)
    target_indices = list(range(total_pages)) if pages == "all" else []
    if not target_indices:
        for part in pages.split(","):
            part = part.strip()
            if "-" in part:
                s, e = part.split("-", 1)
                try:
                    for p in range(int(s), int(e) + 1):
                        if 1 <= p <= total_pages:
                            target_indices.append(p - 1)
                except ValueError:
                    pass
            else:
                try:
                    p = int(part)
                    if 1 <= p <= total_pages:
                        target_indices.append(p - 1)
                except ValueError:
                    pass
        if not target_indices:
            target_indices = list(range(total_pages))

    md_sections = []
    for idx in target_indices:
        page = doc[idx]
        page_num = idx + 1
        page_md = [f"## Page {page_num}\n"]

        # Extract tables
        tabs = page.find_tables()
        table_rects = []
        table_md_list = []
        if tabs.tables:
            for tab in tabs.tables:
                table_rects.append(fitz.Rect(tab.bbox))
                rows = tab.extract()
                if rows and len(rows) > 0:
                    valid_cols = [
                        col_idx for col_idx in range(len(rows[0]))
                        if any(str(r[col_idx] or "").strip() for r in rows if col_idx < len(r))
                    ]
                    if valid_cols:
                        cleaned_rows = [
                            [r[col_idx] if col_idx < len(r) else "" for col_idx in valid_cols]
                            for r in rows
                        ]
                    else:
                        cleaned_rows = rows
                    lines = []
                    header = [str(c or "").strip().replace("|", "\\|") for c in cleaned_rows[0]]
                    lines.append("| " + " | ".join(header) + " |")
                    lines.append("| " + " | ".join(["---"] * len(header)) + " |")
                    for r in cleaned_rows[1:]:
                        r_data = [str(c or "").strip().replace("|", "\\|") for c in r]
                        lines.append("| " + " | ".join(r_data) + " |")
                    table_md_list.append("\n".join(lines))

        # Extract structured blocks outside tables
        # Keep raw glyph geometry so word gaps can be recovered even when the
        # PDF stores adjacent words in one span with no explicit space glyph.
        # Space-only spans must still be retained; dropping them concatenates
        # words in PDFs whose text layer stores spaces as separate runs.
        d = page.get_text("rawdict", sort=True)
        body_sizes: list[float] = []
        for b in d.get("blocks", []):
            if b.get("type") != 0:
                continue
            if any(fitz.Rect(b.get("bbox")).intersects(tr) for tr in table_rects):
                continue
            for l in b.get("lines", []):
                for s in l.get("spans", []):
                    body_sizes.append(float(s.get("size", 10.0)))
        body_font_size = sorted(body_sizes)[len(body_sizes) // 2] if body_sizes else 10.0

        for b in d.get("blocks", []):
            if b.get("type") == 0:
                bbox = fitz.Rect(b.get("bbox"))
                if any(bbox.intersects(tr) for tr in table_rects):
                    continue
                block_lines = []
                for l in b.get("lines", []):
                    span_texts = []
                    max_size = 0.0
                    nonspace_chars = 0
                    bold_chars = 0
                    weighted_size = 0.0
                    previous_char = None
                    for s in l.get("spans", []):
                        chars = s.get("chars") or []
                        t = s.get("text", "") or "".join(char.get("c", "") for char in chars)
                        if not t:
                            continue
                        sz = float(s.get("size", 10.0))
                        span_is_bold = bool(s.get("flags", 0) & 16)
                        if chars:
                            for char in chars:
                                char_text = char.get("c", "")
                                if not char_text:
                                    continue
                                if previous_char is not None and not char_text.isspace():
                                    prev_end = float(previous_char.get("bbox", [0, 0, 0, 0])[2])
                                    this_start = float(char.get("bbox", [0, 0, 0, 0])[0])
                                    threshold = max(0.25, sz * 0.05)
                                    if (this_start - prev_end > threshold
                                            and not "".join(span_texts).endswith((" ", "-", "\u2010"))):
                                        span_texts.append(" ")
                                span_texts.append(char_text)
                                previous_char = char
                        else:
                            span_bbox = s.get("bbox", [0, 0, 0, 0])
                            if previous_char is not None and not t[0].isspace():
                                prev_end = float(previous_char.get("bbox", [0, 0, 0, 0])[2])
                                this_start = float(span_bbox[0])
                                threshold = max(0.25, sz * 0.05)
                                if (this_start - prev_end > threshold
                                        and not "".join(span_texts).endswith((" ", "-", "\u2010"))):
                                    span_texts.append(" ")
                            span_texts.append(t)
                            previous_char = {"bbox": span_bbox}
                        visible_count = sum(1 for ch in t if not ch.isspace())
                        nonspace_chars += visible_count
                        if span_is_bold:
                            bold_chars += visible_count
                        weighted_size += sz * max(1, visible_count)
                        if sz > max_size:
                            max_size = sz
                    line_str = "".join(span_texts).strip()
                    if line_str:
                        avg_size = weighted_size / max(1, nonspace_chars) if nonspace_chars else max_size
                        is_majority_bold = nonspace_chars > 0 and (bold_chars / nonspace_chars) >= 0.75
                        if max_size >= 18 or (avg_size >= 15 and is_majority_bold):
                            line_str = f"# {line_str}"
                        elif (avg_size >= 14 and avg_size >= body_font_size + 2) or (
                            is_majority_bold
                            and avg_size >= max(12.0, body_font_size + 1.0)
                            and len(line_str) <= 100
                            and not line_str.endswith((",", ";"))
                        ):
                            line_str = f"## {line_str}"
                        elif line_str.startswith(("- ", "* ", "• ")):
                            line_str = "- " + line_str.lstrip("-*• ")
                        block_lines.append(line_str)
                if block_lines:
                    page_md.append("\n".join(block_lines))

        for t_md in table_md_list:
            page_md.append(t_md)

        md_sections.append("\n\n".join(page_md))

    metadata_title = (doc.metadata or {}).get("title", "").strip()
    if metadata_title.lower() == "untitled":
        metadata_title = ""
    # Storage/job identifiers are not document titles. Leave the heading absent
    # when neither PDF metadata nor the original filename has a trustworthy title.
    internal_title_prefix = r"^(?:[a-f0-9]{20,}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})(?:[_-]|$)"
    safe_title = metadata_title if metadata_title and not re.match(internal_title_prefix, metadata_title, re.I) else ""
    if not safe_title and document_name:
        filename_title = clean_display_stem(document_name, "")
        if filename_title and not re.match(internal_title_prefix, filename_title, re.I):
            safe_title = filename_title
    heading = f"# {safe_title}\n\n" if safe_title else ""
    final_md = heading + "\n\n---\n\n".join(md_sections) + "\n"
    output.write_text(final_md, encoding="utf-8")
    doc.close()
    return output


def pdf_to_html(source: Path, output: Path, pages: str = "all", document_name: str | None = None) -> Path:
    """Converts a PDF into a clean, standalone, sanitized HTML document with page sections and tables."""
    doc = fitz.open(str(source))
    total_pages = len(doc)
    target_indices = list(range(total_pages)) if pages == "all" else []
    if not target_indices:
        for part in pages.split(","):
            part = part.strip()
            if "-" in part:
                s, e = part.split("-", 1)
                try:
                    for p in range(int(s), int(e) + 1):
                        if 1 <= p <= total_pages:
                            target_indices.append(p - 1)
                except ValueError:
                    pass
            else:
                try:
                    p = int(part)
                    if 1 <= p <= total_pages:
                        target_indices.append(p - 1)
                except ValueError:
                    pass
        if not target_indices:
            target_indices = list(range(total_pages))

    sections = []
    for idx in target_indices:
        page = doc[idx]
        p_num = idx + 1
        page_html = [f'<section class="pdf-page" id="page-{p_num}">', f'<div class="page-header">Page {p_num}</div>']

        tabs = page.find_tables()
        table_rects = []
        if tabs.tables:
            for tab in tabs.tables:
                table_rects.append(fitz.Rect(tab.bbox))
                rows = tab.extract()
                if rows:
                    t_lines = ['<div class="table-container"><table><thead><tr>']
                    for h_cell in rows[0]:
                        cell_txt = str(h_cell or "").strip().replace("<", "&lt;").replace(">", "&gt;")
                        t_lines.append(f'<th>{cell_txt}</th>')
                    t_lines.append('</tr></thead><tbody>')
                    for r in rows[1:]:
                        t_lines.append('<tr>')
                        for c_cell in r:
                            cell_txt = str(c_cell or "").strip().replace("<", "&lt;").replace(">", "&gt;")
                            t_lines.append(f'<td>{cell_txt}</td>')
                        t_lines.append('</tr>')
                    t_lines.append('</tbody></table></div>')
                    page_html.append("".join(t_lines))

        d = page.get_text("dict")
        for b in d.get("blocks", []):
            if b.get("type") == 0:
                bbox = fitz.Rect(b.get("bbox"))
                if any(bbox.intersects(tr) for tr in table_rects):
                    continue
                for l in b.get("lines", []):
                    span_texts = []
                    max_size = 0.0
                    for s in l.get("spans", []):
                        t = s.get("text", "")
                        if t.strip():
                            span_texts.append(t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
                            sz = float(s.get("size", 10.0))
                            if sz > max_size:
                                max_size = sz
                    line_txt = "".join(span_texts).strip()
                    if line_txt:
                        if max_size >= 18:
                            page_html.append(f'<h1>{line_txt}</h1>')
                        elif max_size >= 14:
                            page_html.append(f'<h2>{line_txt}</h2>')
                        elif max_size >= 12:
                            page_html.append(f'<h3>{line_txt}</h3>')
                        else:
                            page_html.append(f'<p>{line_txt}</p>')

        page_html.append('</section>')
        sections.append("\n".join(page_html))

    doc.close()
    body_content = "\n".join(sections)
    html_title = html.escape(clean_display_stem(document_name or source, "document"))
    full_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html_title}</title>
<style>
body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: #f4f7f5;
    color: #172126;
    margin: 0;
    padding: 24px;
}}
.pdf-page {{
    background: #ffffff;
    max-width: 800px;
    margin: 0 auto 24px auto;
    padding: 40px;
    border-radius: 8px;
    box-shadow: 0 4px 12px rgba(0,0,0,0.06);
}}
.page-header {{
    font-size: 11px;
    color: #6c7c77;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    border-bottom: 1px solid #e1e8e5;
    padding-bottom: 8px;
    margin-bottom: 24px;
}}
h1 {{ font-size: 22px; color: #0f171b; margin-top: 1.2em; }}
h2 {{ font-size: 17px; color: #172126; margin-top: 1em; }}
h3 {{ font-size: 14px; color: #263437; }}
p {{ line-height: 1.6; font-size: 14px; margin: 0.6em 0; }}
.table-container {{ overflow-x: auto; margin: 16px 0; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
th, td {{ border: 1px solid #dce4e0; padding: 8px 12px; text-align: left; }}
th {{ background: #f0f4f2; font-weight: 600; color: #172126; }}
tr:nth-child(even) {{ background: #fafcfb; }}
</style>
</head>
<body>
{body_content}
</body>
</html>"""

    output.write_text(full_html, encoding="utf-8")
    return output


def _find_srgb_icc_profile() -> Path | None:
    """Resolve the distro ICC package's real sRGB path, including container variants."""
    configured = os.environ.get("PAPERPLANE_SRGB_ICC")
    candidates = [Path(configured)] if configured else [
        Path("/usr/share/color/icc/sRGB.icc"),
        Path("/usr/share/color/icc/colord/sRGB.icc"),
        Path("/usr/share/ghostscript/iccprofiles/default_rgb.icc"),
    ]
    if not configured:
        for root in (Path("/usr/share/color/icc"), Path("/usr/share/ghostscript")):
            if root.is_dir():
                candidates.extend(root.rglob("sRGB.icc"))
                candidates.extend(root.rglob("default_rgb.icc"))
    for candidate in candidates:
        try:
            with candidate.open("rb") as profile:
                header = profile.read(128)
            if len(header) == 128 and header[36:40] == b"acsp":
                return candidate.resolve()
        except OSError:
            continue
    return None


def pdfa_dependency_issue() -> str | None:
    """Return a user-facing prerequisite when PDF/A conversion cannot run here."""
    gs = shutil.which("gs") or shutil.which("gswin64c") or shutil.which("gswin32c")
    if not gs:
        return "Requires Ghostscript to create PDF/A-1b output"
    if _find_srgb_icc_profile() is None:
        return "Requires an sRGB ICC profile for PDF/A-1b output"

    gs_path = Path(gs).resolve()
    roots = [Path("/usr/share/ghostscript")]
    if gs_path.parent.name.lower() == "bin":
        roots.insert(0, gs_path.parent.parent / "share" / "ghostscript")
    definition = next(
        (candidate for root in roots if root.exists() for candidate in root.glob("*/lib/PDFA_def.ps")),
        None,
    )
    if definition is None:
        return "Requires Ghostscript's PDF/A definition file"
    return None


def pdf_to_pdfa(source: Path, output: Path, conformance: str = "1b") -> Path:
    """Convert to PDF/A-1b (or PDF/A-2b when requested) with Ghostscript; never relabel an ordinary PDF."""
    level = "2" if "2b" in str(conformance or "").lower() else "1"
    gs = shutil.which("gs") or shutil.which("gswin64c") or shutil.which("gswin32c")
    if not gs:
        raise RuntimeError("PDF/A conversion is unavailable because Ghostscript is not installed.")

    icc_profile = _find_srgb_icc_profile()
    if icc_profile is None:
        raise RuntimeError("PDF/A conversion is unavailable because the required sRGB ICC profile is missing.")

    gs_path = Path(gs).resolve()
    gs_roots = [Path("/usr/share/ghostscript")]
    if gs_path.parent.name.lower() == "bin":
        gs_roots.insert(0, gs_path.parent.parent / "share" / "ghostscript")
    definition = next(
        (candidate for root in gs_roots if root.exists() for candidate in root.glob("*/lib/PDFA_def.ps")),
        None,
    )
    if definition is None:
        raise RuntimeError("PDF/A conversion is unavailable because Ghostscript's PDFA_def.ps is missing.")

    import tempfile
    with tempfile.TemporaryDirectory(prefix="paperplane-pdfa-") as temp_dir:
        definition_copy = Path(temp_dir) / "PDFA_def.ps"
        definition_text = definition.read_text(encoding="latin-1")
        # Distro templates put a comment and newline before `def`.
        # Replace only the string operand so both template forms remain valid.
        profile_declaration = re.compile(r"(?m)^[ \t]*/ICCProfile[ \t]*\([^\r\n]*?\)")
        profile_path = icc_profile.resolve().as_posix().replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        replacement = f"/ICCProfile ({profile_path})"
        if not profile_declaration.search(definition_text):
            raise RuntimeError("Ghostscript's PDF/A definition does not declare an ICC profile.")
        definition_copy.write_text(profile_declaration.sub(lambda match: replacement, definition_text, count=1), encoding="latin-1")
        try:
            subprocess.run(
                [gs, f"-dPDFA={level}", "-dBATCH", "-dNOPAUSE", "-dNOOUTERSAVE",
                 "-sProcessColorModel=DeviceRGB", "-sColorConversionStrategy=RGB",
                 "-sDEVICE=pdfwrite", "-dPDFACompatibilityPolicy=2",
                 f"--permit-file-read={icc_profile.resolve()}",
                 f"-sOutputFile={output}", str(definition_copy), str(source)],
                check=True, timeout=180, capture_output=True, text=True,
            )
        except subprocess.CalledProcessError as error:
            output.unlink(missing_ok=True)
            raise RuntimeError(f"Ghostscript could not create a conforming PDF/A-{level}b file.") from error
        except subprocess.TimeoutExpired as error:
            output.unlink(missing_ok=True)
            raise RuntimeError("PDF/A conversion timed out before a validated output was created.") from error

    try:
        with fitz.open(str(output)) as converted:
            metadata = converted.metadata or {}
            xmp = converted.get_xml_metadata() or ""
            pdfa_claimed = bool(re.search(rf"pdfaid:part\s*=\s*['\"]{level}['\"]", xmp))
            catalog = converted.pdf_catalog()
            intent_kind, intent_array = converted.xref_get_key(catalog, "OutputIntents")
            intent_ref = re.search(r"\b(\d+)\s+0\s+R", intent_array or "")
            intent_object = converted.xref_object(int(intent_ref.group(1)), compressed=False) if intent_ref else ""
            if (not converted.page_count or not pdfa_claimed or intent_kind != "array"
                    or "/Type /OutputIntent" not in intent_object
                    or "/DestOutputProfile" not in intent_object):
                raise RuntimeError("The converted PDF is missing required PDF/A identification or output intent.")
            if metadata.get("producer", "").lower().find("ghostscript") < 0:
                logger.warning("PDF/A output was generated but its producer metadata is unexpected")
    except Exception as error:
        output.unlink(missing_ok=True)
        if isinstance(error, RuntimeError):
            raise
        raise RuntimeError("The PDF/A output failed structural conformance checks.") from error
    return output


def validate_conversion_output(output_path: Path, expected_format: str) -> dict:
    """Validates conversion output existence, magic bytes signature, and structural integrity."""
    if not output_path.exists():
        raise ValueError(f"Conversion failed: output file '{output_path.name}' was not created.")
    size = output_path.stat().st_size
    if size == 0:
        raise ValueError(f"Conversion failed: output file '{output_path.name}' is empty (0 bytes).")

    fmt = expected_format.lower().lstrip(".")
    metrics: dict[str, Any] = {"size_bytes": size}

    if fmt == "pdf":
        sig = output_path.read_bytes()[:1024]
        if b"%PDF-" not in sig:
            raise ValueError(f"Output '{output_path.name}' lacks valid PDF magic bytes signature.")
        doc = fitz.open(str(output_path))
        metrics["pages"] = len(doc)
        if len(doc) == 0:
            doc.close()
            raise ValueError("Generated PDF has 0 pages.")
        doc.close()
    elif fmt == "docx":
        sig = output_path.read_bytes()[:4]
        if sig != b"PK\x03\x04":
            raise ValueError("Output lacks valid DOCX (ZIP) container signature.")
        doc_x = docx.Document(str(output_path))
        metrics["paragraphs"] = len(doc_x.paragraphs)
        metrics["tables"] = len(doc_x.tables)
    elif fmt == "xlsx":
        sig = output_path.read_bytes()[:4]
        if sig != b"PK\x03\x04":
            raise ValueError("Output lacks valid XLSX (ZIP) container signature.")
        wb = openpyxl.load_workbook(str(output_path), data_only=True)
        metrics["sheets"] = wb.sheetnames
        wb.close()
    elif fmt == "pptx":
        sig = output_path.read_bytes()[:4]
        if sig != b"PK\x03\x04":
            raise ValueError("Output lacks valid PPTX (ZIP) container signature.")
        prs = pptx.Presentation(str(output_path))
        metrics["slides"] = len(prs.slides)
    elif fmt in ("jpg", "jpeg", "png", "webp"):
        with Image.open(output_path) as img:
            metrics["dimensions"] = img.size
            metrics["mode"] = img.mode
    elif fmt == "zip":
        sig = output_path.read_bytes()[:4]
        if sig != b"PK\x03\x04":
            raise ValueError("Output lacks valid ZIP archive signature.")
        with zipfile.ZipFile(output_path) as zf:
            files = zf.namelist()
            metrics["file_count"] = len(files)
            if not files:
                raise ValueError("Generated ZIP archive contains no files.")
    elif fmt in ("txt", "md", "html"):
        content = output_path.read_text(encoding="utf-8", errors="replace")
        metrics["characters"] = len(content)
        metrics["lines"] = len(content.splitlines())
        if len(content.strip()) == 0:
            raise ValueError(f"Generated text file '{output_path.name}' is empty.")

    return {
        "valid": True,
        "format": fmt,
        "size_bytes": size,
        "metrics": metrics
    }


def get_conversion_capabilities() -> dict:
    """Returns dynamic capabilities report for installed conversion engines and supported formats."""
    chrome_exe = find_chrome_executable()
    office_exe = find_libreoffice_executable()
    pdfa_issue = pdfa_dependency_issue()

    engines = {
        "chrome": {
            "available": bool(chrome_exe),
            "path": chrome_exe or None,
            "version": "Google Chrome Headless" if chrome_exe else None
        },
        "libreoffice": {
            "available": bool(office_exe),
            "path": office_exe or None,
            "reason": None if office_exe else "LibreOffice executable (soffice) not found via LIBREOFFICE_EXECUTABLE, PATH, or standard locations."
        },
        "ghostscript": {
            "available": pdfa_issue is None,
            "reason": pdfa_issue,
        },
        "pdf2docx": {"available": True, "provider": "Pure Python pdf2docx"},
        "openpyxl": {"available": True, "provider": "Pure Python openpyxl"},
        "python_docx": {"available": True, "provider": "Pure Python python-docx"},
        "python_pptx": {"available": True, "provider": "Pure Python python-pptx"},
        "reportlab": {"available": True, "provider": "Pure Python ReportLab"},
        "pillow": {"available": True, "provider": "Pure Python Pillow (PIL)"},
        "pymupdf": {"available": True, "version": getattr(fitz, "__version__", "1.27")}
    }

    conversions = {
        # TO PDF
        "jpg_to_pdf": {"from": "jpg", "to": "pdf", "status": "FULL", "category": "to_pdf", "description": "Convert JPG, PNG, WebP, TIFF, BMP to high-quality PDF with page sizing & margins"},
        "png_to_pdf": {"from": "png", "to": "pdf", "status": "FULL", "category": "to_pdf", "description": "Convert PNG images to PDF"},
        "images_to_pdf": {"from": "images", "to": "pdf", "status": "FULL", "category": "to_pdf", "description": "Batch convert multiple images into multi-page PDF"},
        "txt_to_pdf": {"from": "txt", "to": "pdf", "status": "FULL", "category": "to_pdf", "description": "Clean typography, line wrapping, and margins"},
        "markdown_to_pdf": {"from": "md", "to": "pdf", "status": "FULL", "category": "to_pdf", "description": "Markdown AST to styled PDF with tables and syntax formatting"},
        "html_to_pdf": {"from": "html", "to": "pdf", "status": "FULL" if chrome_exe else "LIMITED", "category": "to_pdf", "description": "Print-quality headless Chrome HTML rendering with SSRF guards"},
        "docx_to_pdf": {"from": "docx", "to": "pdf", "status": "FULL", "category": "to_pdf", "description": "Convert Microsoft Word (.docx) to PDF via LibreOffice or docx+reportlab"},
        "xlsx_to_pdf": {"from": "xlsx", "to": "pdf", "status": "FULL", "category": "to_pdf", "description": "Convert Excel (.xlsx) to formatted landscape PDF with cell grids"},
        "pptx_to_pdf": {"from": "pptx", "to": "pdf", "status": "FULL", "category": "to_pdf", "description": "Convert PowerPoint (.pptx) slides to PDF"},
        "doc_to_pdf": {"from": "doc", "to": "pdf", "status": "FULL" if office_exe else "UNAVAILABLE", "category": "to_pdf", "reason": None if office_exe else "Requires LibreOffice for legacy binary .doc format."},
        "xls_to_pdf": {"from": "xls", "to": "pdf", "status": "FULL" if office_exe else "UNAVAILABLE", "category": "to_pdf", "reason": None if office_exe else "Requires LibreOffice for legacy binary .xls format."},
        "ppt_to_pdf": {"from": "ppt", "to": "pdf", "status": "FULL" if office_exe else "UNAVAILABLE", "category": "to_pdf", "reason": None if office_exe else "Requires LibreOffice for legacy binary .ppt format."},

        # FROM PDF
        "pdf_to_jpg": {"from": "pdf", "to": "jpg", "status": "FULL", "category": "from_pdf", "description": "Render PDF pages to high-resolution JPEG images (ZIP or single page)"},
        "pdf_to_png": {"from": "pdf", "to": "png", "status": "FULL", "category": "from_pdf", "description": "Render PDF pages to lossless PNG images"},
        "pdf_to_webp": {"from": "pdf", "to": "webp", "status": "FULL", "category": "from_pdf", "description": "Render PDF pages to modern WebP format"},
        "pdf_to_txt": {"from": "pdf", "to": "txt", "status": "FULL", "category": "from_pdf", "description": "Extract structured Unicode text in reading order with OCR fallback"},
        "pdf_to_markdown": {"from": "pdf", "to": "md", "status": "FULL", "category": "from_pdf", "description": "Extract semantic Markdown with headings, tables, and lists"},
        "pdf_to_html": {"from": "pdf", "to": "html", "status": "FULL", "category": "from_pdf", "description": "Convert PDF to standalone sanitized HTML document"},
        "pdf_to_docx": {"from": "pdf", "to": "docx", "status": "FULL", "category": "from_pdf", "description": "Convert PDF to editable Word document via pdf2docx layout reconstruction"},
        "pdf_to_excel": {"from": "pdf", "to": "xlsx", "status": "FULL", "category": "from_pdf", "description": "Extract tabular data to Excel worksheets using PyMuPDF table detection"},
        "pdf_to_powerpoint": {"from": "pdf", "to": "pptx", "status": "FULL", "category": "from_pdf", "description": "Convert PDF pages to 16:9 PowerPoint slides with visual/editable modes"},
        "pdf_to_pdfa": {
            "from": "pdf",
            "to": "pdfa",
            "status": "FULL" if pdfa_issue is None else "UNAVAILABLE",
            "reason": pdfa_issue,
            "category": "from_pdf",
            "description": "ISO PDF/A-1b archival standardization",
        }
    }

    return {
        "engines": engines,
        "conversions": conversions
    }


# ----------------------------------------------------------------------
# 3. OPTIMIZE, COMPRESS, REPAIR & OCR ENGINE (PHASE 4)
# ----------------------------------------------------------------------

TESSDATA_DIR = Path(__file__).parent / "tessdata"

LANGUAGE_NAMES = {
    "eng": "English",
    "fra": "French",
    "deu": "German",
    "spa": "Spanish",
    "ita": "Italian",
    "por": "Portuguese",
    "hin": "Hindi",
    "ara": "Arabic",
    "chi_sim": "Chinese (Simplified)",
    "chi_tra": "Chinese (Traditional)",
    "jpn": "Japanese",
    "rus": "Russian",
}


def get_installed_ocr_languages() -> list[dict]:
    """Returns list of genuinely installed OCR language models found in tessdata/."""
    installed = []
    if TESSDATA_DIR.exists():
        for file in sorted(TESSDATA_DIR.glob("*.traineddata")):
            code = file.stem
            name = LANGUAGE_NAMES.get(code, code.upper())
            installed.append({
                "code": code,
                "name": name,
                "size_bytes": file.stat().st_size,
                "installed": True
            })
    return installed


def classify_pdf_page(page: fitz.Page) -> dict:
    """
    Classifies a PDF page as:
    - 'scanned': image-heavy or pure image with little/no native text (< 30 chars).
    - 'text': contains native searchable text and no dominant background scans.
    - 'hybrid': contains both native text and embedded images.
    """
    text = page.get_text().strip()
    images = page.get_images(full=True)
    text_len = len(text)

    if text_len < 30 and len(images) > 0:
        cat = "scanned"
    elif text_len >= 30 and len(images) > 0:
        cat = "hybrid"
    elif text_len >= 30 and len(images) == 0:
        cat = "text"
    else:
        cat = "scanned" if len(images) > 0 else "empty"

    return {
        "page_number": page.number + 1,
        "classification": cat,
        "native_text_length": text_len,
        "image_count": len(images),
        "already_searchable": text_len >= 30
    }


def _ocr_single_page_worker(args: tuple[str, int, int, str, str]) -> tuple[int, list[tuple], str | None]:
    """Run Tesseract OCR on one PDF page in an isolated worker process."""
    source_path, page_idx, safe_dpi, language, tessdata_str = args
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    try:
        with fitz.open(source_path) as worker_doc:
            page = worker_doc[page_idx]
            tp = page.get_textpage_ocr(
                language=language,
                dpi=safe_dpi,
                full=True,
                tessdata=tessdata_str,
            )
            words = list(tp.extractWORDS() or [])
            return page_idx, words, None
    except Exception as exc:
        return page_idx, [], str(exc)


def _insert_grouped_ocr_words(page: fitz.Page, words: list[tuple]) -> int:
    """Group OCR word boxes into visual reading lines and insert invisible text."""
    grouped_lines: dict[tuple[int, int], list[tuple]] = {}
    for w in words:
        # w: (x0, y0, x1, y1, word, block_no, line_no, word_no)
        if str(w[4] or "").strip():
            grouped_lines.setdefault((int(w[5]), int(w[6])), []).append(w)

    ordered_groups = sorted(
        grouped_lines.items(),
        key=lambda item: (min(float(w[1]) for w in item[1]), item[0][0], item[0][1]),
    )
    chars_added = 0
    for _key, line_words in ordered_groups:
        ordered_words = sorted(line_words, key=lambda w: (int(w[7]), float(w[0])))
        word_tokens = [str(w[4]).strip() for w in ordered_words if str(w[4] or "").strip()]
        if not word_tokens:
            continue
        line_text = " ".join(word_tokens)
        chars_added += sum(len(tok) for tok in word_tokens)
        line_x0 = min(float(w[0]) for w in ordered_words)
        line_x1 = max(float(w[2]) for w in ordered_words)
        y1_values = sorted(float(w[3]) for w in ordered_words)
        baseline_y = y1_values[len(y1_values) // 2]
        heights = sorted(max(1.0, float(w[3]) - float(w[1])) for w in ordered_words)
        fontsize = max(5.0, heights[len(heights) // 2] * 0.85)
        box_w = max(8.0, line_x1 - line_x0)
        rendered_w = fitz.get_text_length(line_text, fontname="helv", fontsize=fontsize)
        if rendered_w > box_w * 1.15 and rendered_w > 0:
            fontsize = max(4.0, fontsize * (box_w / rendered_w))
        # render_mode=3 is PDF standard for invisible text (neither stroke nor fill)
        page.insert_text(
            fitz.Point(line_x0, baseline_y),
            line_text,
            fontsize=fontsize,
            render_mode=3,
        )
    return chars_added


def ocr_pdf(
    source: Path,
    output: Path,
    language: str = "eng",
    pages: list[int] | str = "all",
    mode: str = "scanned_only",  # 'scanned_only' | 'all' | 'selected'
    dpi: int = 150,
    preprocess: bool = True
) -> dict:
    """
    Performs genuine optical character recognition (OCR) and constructs a searchable text layer.
    - Preserves visible scanned page content 100%.
    - Injects invisible text (render_mode=3) at accurate word coordinates.
    - Honors installed language models in tessdata/.
    - Detects and handles scanned, text, and hybrid pages.
    """
    lang_file = TESSDATA_DIR / f"{language}.traineddata"
    if not lang_file.exists():
        raise ValueError(f"Required OCR language data for '{language}' is not installed.")

    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    chk = fitz.open(str(source))
    try:
        if chk.needs_pass and not chk.authenticate(""):
            raise ValueError("This document is password-protected. Please unlock it before running OCR.")
    finally:
        chk.close()

    doc = fitz.open(str(source))
    total_pages = len(doc)
    original_size = source.stat().st_size
    start_time = time.time()

    # Determine target page numbers (1-based)
    if pages == "all":
        target_pages = set(range(1, total_pages + 1))
    elif isinstance(pages, list):
        target_pages = set(int(p) for p in pages if 1 <= int(p) <= total_pages)
    else:
        target_pages = set(range(1, total_pages + 1))

    pages_processed = 0
    pages_ocrd = 0
    pages_already_searchable = 0
    pages_failed = 0
    total_extracted_chars = 0

    ocr_tasks: list[tuple[int, int, dict]] = []
    for page_idx in range(total_pages):
        page_num = page_idx + 1
        if page_num not in target_pages:
            continue

        pages_processed += 1
        page = doc[page_idx]
        classification = classify_pdf_page(page)

        # In 'scanned_only' mode, if page is already searchable text with no images, skip OCR
        if mode == "scanned_only" and classification["classification"] == "text":
            pages_already_searchable += 1
            continue

        max_pt = max(float(page.rect.width or 0), float(page.rect.height or 0), 1.0)
        safe_dpi = max(72, min(int(dpi or 150), 300))
        if (max_pt * safe_dpi / 72.0) > 2600.0:
            safe_dpi = max(72, int(2600.0 * 72.0 / max_pt))
        ocr_tasks.append((page_idx, safe_dpi, classification))

    parallel_results: dict[int, tuple[list[tuple], str | None]] = {}
    is_native_ocr_method = getattr(fitz.Page.get_textpage_ocr, "__module__", "").startswith(("fitz", "pymupdf"))
    if len(ocr_tasks) >= 8 and is_native_ocr_method and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            import concurrent.futures
            import multiprocessing

            mp_ctx = multiprocessing.get_context("spawn")
            worker_args = [
                (str(source), p_idx, p_dpi, language, str(TESSDATA_DIR))
                for p_idx, p_dpi, _ in ocr_tasks
            ]
            max_workers = min(2, max(1, os.cpu_count() or 1))
            with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers, mp_context=mp_ctx) as pool:
                for p_idx, words, err_msg in pool.map(_ocr_single_page_worker, worker_args):
                    parallel_results[p_idx] = (words, err_msg)
        except Exception as parallel_err:
            logger.warning("Parallel OCR pool unavailable, falling back to sequential mode: %s", parallel_err)
            parallel_results.clear()

    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    for page_idx, safe_dpi, classification in ocr_tasks:
        page = doc[page_idx]
        try:
            if page_idx in parallel_results:
                words, err_msg = parallel_results[page_idx]
                if err_msg:
                    raise RuntimeError(err_msg)
            else:
                tp = page.get_textpage_ocr(
                    language=language,
                    dpi=safe_dpi,
                    full=True,
                    tessdata=str(TESSDATA_DIR),
                )
                words = tp.extractWORDS()

            if words:
                pages_ocrd += 1
                total_extracted_chars += _insert_grouped_ocr_words(page, words)
            elif classification["already_searchable"]:
                pages_already_searchable += 1
        except Exception:
            pages_failed += 1

    if pages_processed == 0:
        doc.close()
        raise ValueError("No valid pages were selected for OCR.")
    if pages_ocrd == 0 and pages_already_searchable == 0:
        doc.close()
        detail = f"OCR could not add searchable text to any of the {pages_processed} selected page(s)."
        if pages_failed:
            detail += f" {pages_failed} page(s) failed OCR. Check that the requested language data is installed and the pages are readable."
        raise RuntimeError(detail)

    temp_out = output.with_name(f"{output.stem}_ocr_tmp_{os.getpid()}_{uuid.uuid4().hex[:6]}.pdf")
    doc.save(str(temp_out), garbage=3, deflate=True)
    doc.close()

    if not temp_out.exists() or temp_out.stat().st_size < 50:
        if temp_out.exists():
            temp_out.unlink(missing_ok=True)
        raise RuntimeError("OCR produced an invalid or empty output file.")
    temp_out.replace(output)

    # Verification
    verify = fitz.open(str(output))
    try:
        _ = len(verify)
    finally:
        verify.close()

    elapsed = round(time.time() - start_time, 2)
    output_size = output.stat().st_size

    return {
        "pages_processed": pages_processed,
        "pages_ocrd": pages_ocrd,
        "pages_already_searchable": pages_already_searchable,
        "pages_failed": pages_failed,
        "language": language,
        "elapsed_seconds": elapsed,
        "extracted_chars": total_extracted_chars,
        "original_size": original_size,
        "output_size": output_size,
        "success": True
    }


def analyze_pdf_compression(source: Path) -> dict:
    """Analyzes PDF structure and estimates potential compression savings."""
    doc = fitz.open(str(source))
    total_pages = len(doc)
    total_images = 0
    image_bytes = 0
    high_res_images = 0
    seen_xrefs: set[int] = set()

    for page in doc:
        imgs = page.get_images(full=True)
        total_images += len(imgs)
        for img in imgs:
            xref = img[0]
            if xref in seen_xrefs:
                continue
            seen_xrefs.add(xref)
            try:
                base = doc.extract_image(xref)
                if base:
                    b_len = len(base.get("image", b""))
                    image_bytes += b_len
                    w = base.get("width", 0)
                    h = base.get("height", 0)
                    if w > 1200 or h > 1600:
                        high_res_images += 1
            except Exception:
                pass
    doc.close()

    total_size = source.stat().st_size
    raster_pct = round((image_bytes / total_size) * 100, 1) if total_size > 0 else 0

    if raster_pct > 60 and high_res_images > 0:
        opp = "High savings potential: document contains high-resolution raster images."
        est_reduction = "50% - 80%"
    elif raster_pct > 30:
        opp = "Moderate savings potential: mix of vector text and embedded images."
        est_reduction = "20% - 50%"
    else:
        opp = "Modest savings potential: document is primarily vector text and paths."
        est_reduction = "5% - 20%"

    return {
        "file_size": total_size,
        "page_count": total_pages,
        "total_images": total_images,
        "unique_images": len(seen_xrefs),
        "high_res_images": high_res_images,
        "raster_percentage": min(100.0, raster_pct),
        "opportunity": opp,
        "estimated_reduction": est_reduction
    }


def _prefer_smaller_compression_source(source: Path, candidate: Path, preserved_path: Path) -> Path:
    """Keep the original PDF when an optimized candidate would increase bytes."""
    if candidate.stat().st_size <= source.stat().st_size:
        return candidate
    candidate.unlink(missing_ok=True)
    shutil.copyfile(source, preserved_path)
    return preserved_path


def compress_pdf(
    source: Path,
    output: Path,
    quality: int = 65,
    max_dpi: int = 150,
    preset: str | None = None,
    target_size_bytes: int | None = None
) -> dict:
    """
    Performs true lossy and lossless PDF compression.
    Backward-compatible with quality and max_dpi arguments, with support for Phase 4 presets.
    """
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    chk = fitz.open(str(source))
    try:
        if chk.needs_pass and not chk.authenticate(""):
            raise ValueError("This document is password-protected. Please unlock it before compressing.")
    finally:
        chk.close()
    PRESET_CONFIGS = {
        "100kb": {"max_w": 650, "max_h": 900, "quality": 45, "downsample": True, "garbage": 4},
        "200kb": {"max_w": 850, "max_h": 1200, "quality": 55, "downsample": True, "garbage": 4},
        "500kb": {"max_w": 1200, "max_h": 1600, "quality": 70, "downsample": True, "garbage": 4},
        "extreme": {"max_w": 800, "max_h": 1000, "quality": 45, "downsample": True, "garbage": 4},
        "high": {"max_w": 1100, "max_h": 1400, "quality": 60, "downsample": True, "garbage": 4},
        "balanced": {"max_w": 1400, "max_h": 1800, "quality": 75, "downsample": True, "garbage": 3},
        "high_quality": {"max_w": 2000, "max_h": 2600, "quality": 85, "downsample": True, "garbage": 3},
        "lossless": {"max_w": 99999, "max_h": 99999, "quality": 100, "downsample": False, "garbage": 4},
    }

    if preset and preset.lower() in ("100kb", "compress_to_100kb"):
        target_size_bytes = target_size_bytes or (98 * 1024)
        selected_preset = "100kb"
    elif preset and preset.lower() in ("200kb", "compress_to_200kb"):
        target_size_bytes = target_size_bytes or (195 * 1024)
        selected_preset = "200kb"
    elif preset and preset.lower() in ("500kb", "compress_to_500kb"):
        target_size_bytes = target_size_bytes or (490 * 1024)
        selected_preset = "500kb"
    elif preset and preset.lower() in PRESET_CONFIGS:
        selected_preset = preset.lower()
    else:
        selected_preset = "custom"

    if selected_preset in PRESET_CONFIGS:
        cfg = PRESET_CONFIGS[selected_preset]
    else:
        cfg = {
            "max_w": max(600, int(max_dpi * 8)),
            "max_h": max(800, int(max_dpi * 11)),
            "quality": quality,
            "downsample": True,
            "garbage": 4
        }

    original_size = source.stat().st_size

    def _execute_compression_pass(active_cfg: dict) -> Path:
        doc = fitz.open(str(source))
        if active_cfg["downsample"]:
            processed_xrefs = set()
            image_masks: dict[int, int] = {}
            conflicting_mask_refs: set[int] = set()
            for scan_page in doc:
                for image_info in scan_page.get_images(full=True):
                    image_xref, mask_xref = image_info[0], image_info[1]
                    previous_mask = image_masks.setdefault(image_xref, mask_xref)
                    if previous_mask != mask_xref:
                        conflicting_mask_refs.add(image_xref)
            for page in doc:
                for img_info in page.get_images(full=True):
                    xref = img_info[0]
                    if xref in processed_xrefs:
                        continue
                    processed_xrefs.add(xref)
                    if xref in conflicting_mask_refs:
                        continue
                    try:
                        base_image = doc.extract_image(xref)
                        if not base_image:
                            continue
                        image_bytes = base_image["image"]
                        smask_xref = img_info[1]
                        if smask_xref:
                            # PDF soft masks store transparency in a separate
                            # image stream. Recombine them before downsampling,
                            # then write PNG so transparent pixels remain
                            # transparent instead of turning black or opaque.
                            mask_image = doc.extract_image(smask_xref)
                            if not mask_image:
                                continue
                            pixmap = fitz.Pixmap(fitz.Pixmap(doc, xref), fitz.Pixmap(doc, smask_xref))
                            with Image.open(io.BytesIO(pixmap.tobytes("png"))) as masked_image:
                                pil_img = masked_image.convert("RGBA")
                                w, h = pil_img.size
                                if w > active_cfg["max_w"] or h > active_cfg["max_h"]:
                                    scale = min(active_cfg["max_w"] / w, active_cfg["max_h"] / h)
                                    pil_img = pil_img.resize(
                                        (max(1, int(w * scale)), max(1, int(h * scale))),
                                        Image.Resampling.LANCZOS,
                                    )
                                buf = io.BytesIO()
                                pil_img.save(buf, format="PNG", optimize=True)
                            compressed = buf.getvalue()
                            original_payload_size = len(image_bytes) + len(mask_image["image"])
                            if len(compressed) < original_payload_size:
                                page.replace_image(xref, stream=compressed)
                            continue
                        with Image.open(io.BytesIO(image_bytes)) as pil_img:
                            if pil_img.mode == "CMYK":
                                continue
                            if pil_img.mode in ("RGBA", "LA", "P") or "transparency" in pil_img.info:
                                # Preserve inline alpha/palette transparency by
                                # recompressing as PNG rather than flattening it
                                # into an opaque JPEG.
                                pil_img = pil_img.convert("RGBA")
                                w, h = pil_img.size
                                if w > active_cfg["max_w"] or h > active_cfg["max_h"]:
                                    scale = min(active_cfg["max_w"] / w, active_cfg["max_h"] / h)
                                    pil_img = pil_img.resize(
                                        (max(1, int(w * scale)), max(1, int(h * scale))),
                                        Image.Resampling.LANCZOS,
                                    )
                                buf = io.BytesIO()
                                pil_img.save(buf, format="PNG", optimize=True)
                                compressed = buf.getvalue()
                                if len(compressed) < len(image_bytes):
                                    page.replace_image(xref, stream=compressed)
                                continue
                            w, h = pil_img.size
                            if w > active_cfg["max_w"] or h > active_cfg["max_h"]:
                                scale = min(active_cfg["max_w"] / w, active_cfg["max_h"] / h)
                                pil_img = pil_img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
                            buf = io.BytesIO()
                            pil_img.save(buf, format="JPEG", quality=active_cfg["quality"], optimize=True)
                            compressed = buf.getvalue()
                            if len(compressed) < len(image_bytes):
                                page.replace_image(xref, stream=compressed)
                    except Exception:
                        continue

        temp_pass = output.with_name(f"{output.stem}_pass_{os.getpid()}_{uuid.uuid4().hex[:6]}.pdf")
        doc.save(
            str(temp_pass),
            garbage=active_cfg["garbage"],
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
            clean=True
        )
        doc.close()
        return temp_pass

    temp_res = _execute_compression_pass(cfg)

    target_achieved = True
    reason = "Target size achieved."
    if target_size_bytes and target_size_bytes > 0:
        current_size = temp_res.stat().st_size
        if current_size > target_size_bytes:
            # Progressive aggressive passes — each tries from source (original)
            # sorted from most aggressive to least (we stop when target met)
            aggressive_passes = []  # Keep the selected quality rather than degrading further to meet a size.
            best_size = current_size
            best_tmp = temp_res
            for pass_cfg in aggressive_passes:
                temp_next = _execute_compression_pass(pass_cfg)
                next_size = temp_next.stat().st_size
                if next_size < best_size:
                    if best_tmp is not temp_res:
                        best_tmp.unlink(missing_ok=True)
                    best_tmp = temp_next
                    best_size = next_size
                else:
                    temp_next.unlink(missing_ok=True)
                if best_size <= target_size_bytes:
                    target_achieved = True
                    break
            # Keep best result
            if best_tmp is not temp_res:
                temp_res.unlink(missing_ok=True)
                temp_res = best_tmp
            current_size = best_size
            if current_size > target_size_bytes:
                target_achieved = False
                reason = (f"Compressed to {round(current_size / 1024, 1)} KB; "
                          "the requested target could not be reached while preserving document content.")

    if not temp_res.exists() or temp_res.stat().st_size < 50:
        if temp_res.exists():
            temp_res.unlink(missing_ok=True)
        raise RuntimeError("Compression produced an invalid or empty output file.")

    # Guard against codecs or unusual color spaces producing a syntactically valid
    # PDF whose rendered pages have acquired large black regions. In that case keep
    # the original readable PDF as the best-effort result instead of shipping damage.
    def _black_pixel_ratio(document: fitz.Document, page_index: int) -> float:
        pix = document[page_index].get_pixmap(colorspace=fitz.csRGB, alpha=False, matrix=fitz.Matrix(0.35, 0.35))
        samples = memoryview(pix.samples)
        # Sampling every tenth pixel keeps validation cheap for large documents.
        total = (pix.width * pix.height + 9) // 10
        black = sum(1 for i in range(0, len(samples), 30)
                    if samples[i] < 18 and samples[i + 1] < 18 and samples[i + 2] < 18)
        return black / total if total else 0.0

    visual_regression = False
    with fitz.open(str(source)) as original_doc, fitz.open(str(temp_res)) as compressed_doc:
        if len(original_doc) != len(compressed_doc):
            visual_regression = True
        else:
            for page_index in range(len(original_doc)):
                before_black = _black_pixel_ratio(original_doc, page_index)
                after_black = _black_pixel_ratio(compressed_doc, page_index)
                if after_black >= 0.25 and after_black - before_black >= 0.18:
                    visual_regression = True
                    break
    if visual_regression:
        temp_res.unlink(missing_ok=True)
        temp_res = output.with_name(f"{output.stem}_preserved_{uuid.uuid4().hex[:6]}.pdf")
        shutil.copyfile(source, temp_res)
        reason = "Compression would have damaged rendered page content; the readable original was preserved."
        target_achieved = False

    smaller_original_preserved = False
    if not visual_regression and temp_res.stat().st_size > original_size:
        temp_res = _prefer_smaller_compression_source(
            source,
            temp_res,
            output.with_name(f"{output.stem}_original_smaller_{uuid.uuid4().hex[:6]}.pdf"),
        )
        smaller_original_preserved = True
        target_achieved = not target_size_bytes or original_size <= target_size_bytes
        reason = (
            "The original PDF is smaller than the optimized candidate, so it was kept."
            if target_achieved else
            "The requested target was not reached; the optimized candidate was larger, so the smaller original was kept."
        )

    temp_res.replace(output)
    output_size = output.stat().st_size
    saved_bytes = max(0, original_size - output_size)
    percent_saved = round((saved_bytes / original_size) * 100, 1) if original_size > 0 else 0.0

    val_doc = fitz.open(str(output))
    out_pages = len(val_doc)
    val_doc.close()

    return {
        "original_size": original_size,
        "output_size": output_size,
        "saved_bytes": saved_bytes,
        "percent_saved": percent_saved,
        "preset_used": selected_preset,
        "page_count": out_pages,
        "target_size_requested": target_size_bytes,
        "target_achieved": target_achieved,
        "note": reason if target_size_bytes or visual_regression or smaller_original_preserved else None,
        "content_preserved_original": visual_regression,
        "smaller_original_preserved": smaller_original_preserved,
        "validation_passed": True
    }


def repair_pdf(source: Path, output: Path, mode: str = "automatic") -> Path:
    """
    Repairs broken, corrupted, or truncated PDF documents by rebuilding XREF and object streams.
    Returns the repaired Path.
    """
    res = repair_pdf_advanced(source, output, mode=mode)
    if not res.get("valid") and not res.get("repaired"):
        raise ValueError(f"Unable to repair corrupted PDF: {res.get('message')}")
    if mode == "validate_only" and res.get("valid"):
        shutil.copyfile(source, output)
    if not output.exists() or output.stat().st_size == 0:
        raise ValueError("Repair failed: No salvageable pages could be recovered.")
    try:
        val = fitz.open(str(output))
        if len(val) == 0:
            val.close()
            output.unlink(missing_ok=True)
            raise ValueError("Document is severely corrupted: zero readable pages could be recovered.")
        _ = val[0].get_pixmap()
        val.close()
    except Exception as e:
        output.unlink(missing_ok=True)
        if "severely corrupted" in str(e):
            raise
        logger.warning("PDF repair validation failed for %s: %s", source.name, e)
        raise ValueError("Document is severely corrupted and could not be reconstructed into readable pages.")
    return output


def repair_pdf_advanced(source: Path, output: Path, mode: str = "automatic") -> dict:
    """
    Production-grade PDF repair engine.
    - 'validate_only': Checks xref, trailer, and page readability without altering file.
    - 'automatic': Rebuilds XREF table, sanitizes object streams, cleans garbage.
    - 'advanced': Deep recovery using multiple fallback parsers to salvage all surviving pages.
    """
    detected_issues: list[str] = []
    input_valid = False
    original_page_count = 0

    try:
        doc = fitz.open(str(source))
        is_repaired = getattr(doc, "is_repaired", False)
        input_valid = not is_repaired
        original_page_count = len(doc)
        if is_repaired:
            detected_issues.append("Document had damaged XREF table; repaired during initial open.")
        doc.close()
    except Exception as e:
        detected_issues.append(f"Standard parser rejected document: {e}")

    if mode == "validate_only":
        return {
            "valid": len(detected_issues) == 0,
            "repaired": False,
            "detected_issues": detected_issues,
            "recovered_pages": original_page_count,
            "unrecoverable_pages": 0,
            "output_size": source.stat().st_size,
            "message": "PDF is healthy and well-formed." if len(detected_issues) == 0 else "PDF has structural issues."
        }

    recovered_pages = 0
    unrecoverable_pages = 0
    repaired_doc = None

    # Attempt PyMuPDF recovery
    try:
        repaired_doc = fitz.open(str(source))
        recovered_pages = len(repaired_doc)
    except Exception:
        repaired_doc = None

    # Fallback to pypdf if PyMuPDF failed or recovered 0 pages
    if repaired_doc is None or recovered_pages == 0:
        try:
            reader = pypdf.PdfReader(str(source), strict=False)
            writer = pypdf.PdfWriter()
            for i, p in enumerate(reader.pages):
                try:
                    writer.add_page(p)
                    recovered_pages += 1
                except Exception:
                    unrecoverable_pages += 1
            if recovered_pages > 0:
                temp_pypdf = output.with_name(f"{output.stem}_rep_{os.getpid()}_{uuid.uuid4().hex[:6]}.pdf")
                with open(temp_pypdf, "wb") as f_out:
                    writer.write(f_out)
                # Validate that output is truly readable
                try:
                    val_doc = fitz.open(str(temp_pypdf))
                    if len(val_doc) == 0:
                        val_doc.close()
                        temp_pypdf.unlink(missing_ok=True)
                        raise ValueError("Reconstructed file contains zero readable pages.")
                    _ = val_doc[0].get_pixmap()
                    val_doc.close()
                except Exception as vp_err:
                    temp_pypdf.unlink(missing_ok=True)
                    raise ValueError(f"Document is severely corrupted and could not be reconstructed into readable pages ({vp_err}).")

                temp_pypdf.replace(output)
                return {
                    "valid": True,
                    "repaired": True,
                    "detected_issues": detected_issues,
                    "recovered_pages": recovered_pages,
                    "unrecoverable_pages": unrecoverable_pages,
                    "output_size": output.stat().st_size,
                    "message": f"Successfully salvaged {recovered_pages} page(s)."
                }
        except Exception as e_pypdf:
            detected_issues.append(f"Secondary parser failure: {e_pypdf}")

    if repaired_doc is not None and recovered_pages > 0:
        temp_out = output.with_name(f"{output.stem}_rep_{os.getpid()}_{uuid.uuid4().hex[:6]}.pdf")
        repaired_doc.save(
            str(temp_out),
            garbage=4,
            clean=True,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True
        )
        repaired_doc.close()

        # Validate that the output PDF actually has at least 1 readable, renderable page
        try:
            val_doc = fitz.open(str(temp_out))
            if len(val_doc) == 0:
                val_doc.close()
                temp_out.unlink(missing_ok=True)
                raise ValueError("Reconstructed file contains zero readable pages.")
            _ = val_doc[0].get_pixmap()
            val_doc.close()
            # Verify pypdf can parse pages and catalog
            val_reader = pypdf.PdfReader(str(temp_out))
            if len(val_reader.pages) == 0:
                temp_out.unlink(missing_ok=True)
                raise ValueError("Reconstructed file contains zero readable pages.")
        except Exception as v_err:
            temp_out.unlink(missing_ok=True)
            raise ValueError(f"Document is severely corrupted and could not be reconstructed into readable pages ({v_err}).")

        temp_out.replace(output)

        return {
            "valid": True,
            "repaired": True,
            "detected_issues": detected_issues,
            "recovered_pages": recovered_pages,
            "unrecoverable_pages": unrecoverable_pages,
            "output_size": output.stat().st_size,
            "message": "PDF structure successfully rebuilt and sanitized."
        }

    logger.warning("Unable to recover PDF %s: %s", source.name, "; ".join(detected_issues))
    raise ValueError("Unable to repair this corrupted PDF: no readable pages could be salvaged from the damaged file.")


def scan_to_pdf(images: list[Path], output: Path, enhance: bool = True, page_size: str = "a4") -> Path:
    """Enhance scanned images and place them on selected physical-size PDF pages."""
    processed_images: list[Image.Image] = []

    for img_path in images:
        with Image.open(img_path) as img:
            oriented = ImageOps.exif_transpose(img)
            if "A" in oriented.getbands() or "transparency" in oriented.info:
                rgba = oriented.convert("RGBA")
                background = Image.new("RGBA", rgba.size, "white")
                rgb_img = Image.alpha_composite(background, rgba).convert("RGB")
            else:
                rgb_img = oriented.convert("RGB")
            if enhance:
                # Auto contrast and sharpness boost
                rgb_img = ImageOps.autocontrast(rgb_img, cutoff=2)
                enhancer = ImageEnhance.Sharpness(rgb_img)
                rgb_img = enhancer.enhance(1.4)
            processed_images.append(rgb_img.copy())

    if not processed_images:
        raise ValueError("No images provided for Scan to PDF.")

    sizes = {"a4": (595.28, 841.89), "letter": (612.0, 792.0)}
    selected_size = str(page_size or "a4").strip().lower()
    if selected_size not in {*sizes, "original"}:
        raise ValueError("Choose A4, Letter, or original image size for the PDF pages.")

    document = fitz.open()
    try:
        for image in processed_images:
            if selected_size == "original":
                # Interpret source pixels at 200 DPI so the printed size is useful;
                # raw pixel dimensions must never become PDF points.
                page_width, page_height = image.width * 72 / 200, image.height * 72 / 200
            else:
                page_width, page_height = sizes[selected_size]
                if image.width > image.height:
                    page_width, page_height = page_height, page_width
            page = document.new_page(width=page_width, height=page_height)
            scale = min(page_width / image.width, page_height / image.height)
            image_width, image_height = image.width * scale, image.height * scale
            left, top = (page_width - image_width) / 2, (page_height - image_height) / 2
            image_rect = fitz.Rect(left, top, left + image_width, top + image_height)
            encoded = io.BytesIO()
            image.save(encoded, format="JPEG", quality=95)
            page.insert_image(image_rect, stream=encoded.getvalue())
        document.save(str(output), garbage=3, deflate=True)
    finally:
        document.close()
    return output


def resize_exam_image(
    source: Path,
    output: Path,
    preset: str = "ssc_photo",
    target_kb: int = 50,
    width_px: int | None = None,
    height_px: int | None = None,
    as_pdf: bool = False
) -> Path:
    """
    Resizes and optimizes images (photos & signatures) to exact dimensions and KB limits
    for Indian government and competitive exams (SSC, UPSC, IBPS, State PSC, NTA).
    Enforces exam upload size bands with a conservative byte interpretation:
    the minimum clears the listed KiB threshold and the maximum stays below
    the listed decimal KB threshold. This keeps outputs inside either reading
    when a portal labels its byte limit simply as "KB".
    """
    EXAM_PRESETS = {
        "ssc_photo": {"w": 350, "h": 450, "max_kb": 50, "min_kb": 20},
        "ssc_sign": {"w": 400, "h": 200, "max_kb": 20, "min_kb": 10},
        "ssc_signature": {"w": 400, "h": 200, "max_kb": 20, "min_kb": 10},
        "upsc_photo": {"w": 350, "h": 350, "max_kb": 300, "min_kb": 20},
        "upsc_sign": {"w": 350, "h": 350, "max_kb": 300, "min_kb": 20},
        "upsc_signature": {"w": 350, "h": 350, "max_kb": 300, "min_kb": 20},
        "ibps_photo": {"w": 200, "h": 230, "max_kb": 50, "min_kb": 20},
        "ibps_sign": {"w": 140, "h": 60, "max_kb": 20, "min_kb": 10},
        "ibps_signature": {"w": 140, "h": 60, "max_kb": 20, "min_kb": 10},
    }
    cfg = EXAM_PRESETS.get(preset, {"w": width_px or 350, "h": height_px or 450, "max_kb": target_kb or 50, "min_kb": 10})
    w = width_px or cfg["w"]
    h = height_px or cfg["h"]
    min_bytes = int(cfg["min_kb"] * 1024)
    max_bytes = int(cfg["max_kb"] * 1000)
    jpeg_max_bytes = max_bytes - (2048 if as_pdf else 0)
    if jpeg_max_bytes < min_bytes:
        raise ValueError("The selected exam size range is too small to fit this output format.")
    target_bytes = (min_bytes + max_bytes) // 2

    out_p = Path(output)

    with Image.open(str(source)) as img:
        rgb_img = img.convert("RGB")
        resized = rgb_img.resize((w, h), Image.Resampling.LANCZOS)
        
        # Search quality between 20 and 95
        best_data = None
        low_q, high_q = 20, 95
        while low_q <= high_q:
            mid_q = (low_q + high_q) // 2
            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=mid_q, optimize=True)
            data = buf.getvalue()
            cur_len = len(data)
            if cur_len > jpeg_max_bytes:
                high_q = mid_q - 1
            elif cur_len < min_bytes:
                best_data = data
                low_q = mid_q + 1
            else:
                best_data = data
                break

        if best_data is None:
            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=20, optimize=True)
            best_data = buf.getvalue()
            if len(best_data) > jpeg_max_bytes:
                raise ValueError("This image cannot fit the selected exam file-size limit. Try another photo or output format.")

        if len(best_data) > jpeg_max_bytes:
            raise ValueError("This image cannot fit the selected exam file-size limit. Try another photo or output format.")

        # Keep JPEG-only outputs inside the strict byte range. For PDFs, pad
        # the final document instead so image metadata cannot push it over cap.
        if not as_pdf and len(best_data) < min_bytes:
            needed = target_bytes - len(best_data)
            com_segments = bytearray()
            while needed > 4:
                payload_len = min(65531, needed - 4)
                com_segments.extend(b"\xff\xfe" + (payload_len + 2).to_bytes(2, "big") + (b"P" * payload_len))
                needed -= (payload_len + 4)
            best_data = best_data[:2] + bytes(com_segments) + best_data[2:]

        if as_pdf:
            def make_pdf(jpeg_data: bytes) -> bytes:
                pdf_doc = fitz.open()
                try:
                    page = pdf_doc.new_page(width=w, height=h)
                    page.insert_image(page.rect, stream=jpeg_data)
                    return pdf_doc.tobytes(deflate=True, garbage=3)
                finally:
                    pdf_doc.close()

            pdf_bytes = make_pdf(best_data)
            if len(pdf_bytes) > max_bytes:
                bounded_pdf = None
                for candidate_quality in range(95, 19, -1):
                    candidate_buffer = io.BytesIO()
                    resized.save(candidate_buffer, format="JPEG", quality=candidate_quality, optimize=True)
                    candidate_jpeg = candidate_buffer.getvalue()
                    if len(candidate_jpeg) > jpeg_max_bytes:
                        continue
                    candidate_pdf = make_pdf(candidate_jpeg)
                    if len(candidate_pdf) <= max_bytes:
                        bounded_pdf = candidate_pdf
                        break
                if bounded_pdf is None:
                    raise ValueError("This image cannot fit the selected exam PDF size limit. Try the JPG format or another photo.")
                pdf_bytes = bounded_pdf

            if len(pdf_bytes) < min_bytes:
                pad_needed = target_bytes - len(pdf_bytes)
                if pad_needed > 0:
                    pdf_bytes = pdf_bytes + b"\n% Pad " + (b"0" * max(0, pad_needed - 8)) + b"\n"

            if not min_bytes <= len(pdf_bytes) <= max_bytes:
                raise ValueError("The generated PDF did not fit the selected exam size range. Try the JPG format or another photo.")

            out_file = out_p.with_suffix(".pdf")
            out_file.write_bytes(pdf_bytes)
            return out_file
        else:
            if not min_bytes <= len(best_data) <= max_bytes:
                raise ValueError("The generated image did not fit the selected exam size range. Try another photo.")
            out_file = out_p.with_suffix(".jpg")
            out_file.write_bytes(best_data)
            return out_file


def compress_photo(
    source: Path,
    output: Path,
    target_kb: int | None = None,
    quality: int = 75,
) -> Path:
    """Compresses an image file (JPG, PNG, WebP) to target KB or quality percentage while preserving requested extension."""
    out_p = Path(output)
    req_ext = out_p.suffix.lower()
    src_ext = Path(source).suffix.lower()
    allowed_exts = {".jpg", ".jpeg", ".png", ".webp"}
    chosen_ext = req_ext if req_ext in allowed_exts else (src_ext if src_ext in allowed_exts else ".jpg")
    out_file = out_p.with_suffix(chosen_ext)
    fmt = "PNG" if chosen_ext == ".png" else ("WEBP" if chosen_ext == ".webp" else "JPEG")

    with Image.open(str(source)) as img:
        base_img = img if (fmt in ("PNG", "WEBP") and img.mode in ("RGB", "RGBA")) else img.convert("RGB")
        if target_kb and int(target_kb) > 0:
            target_bytes = int(target_kb) * 1024
            candidate = base_img
            best_data = None
            for _ in range(32):
                scale_best = None
                smallest_bytes = None
                if fmt == "PNG":
                    for colors in (None, 256, 128, 64, 32):
                        buf = io.BytesIO()
                        sample = candidate if colors is None else candidate.convert("RGB").quantize(colors=colors, method=Image.Quantize.MEDIANCUT)
                        sample.save(buf, format="PNG", optimize=True)
                        data = buf.getvalue()
                        smallest_bytes = data
                        if len(data) <= target_bytes:
                            scale_best = data
                            break
                else:
                    low_q, high_q = 10, 95
                    while low_q <= high_q:
                        mid_q = (low_q + high_q) // 2
                        buf = io.BytesIO()
                        candidate.save(buf, format=fmt, quality=mid_q, optimize=True)
                        data = buf.getvalue()
                        if mid_q == 10:
                            smallest_bytes = data
                        if len(data) > target_bytes:
                            high_q = mid_q - 1
                        else:
                            scale_best = data
                            low_q = mid_q + 1
                if scale_best is not None:
                    best_data = scale_best
                    break

                # A quality/palette search cannot meet the requested size. Reduce
                # dimensions proportionally and retry instead of silently exceeding target.
                if candidate.width <= 1 and candidate.height <= 1:
                    break
                min_quality_bytes = len(smallest_bytes or b"")
                scale = min(0.85, (target_bytes / max(min_quality_bytes, 1)) ** 0.5 * 0.9)
                scale = max(0.25, scale)
                next_size = (max(1, int(candidate.width * scale)), max(1, int(candidate.height * scale)))
                if next_size == candidate.size:
                    next_size = (max(1, candidate.width - 1), max(1, candidate.height - 1))
                candidate = candidate.resize(next_size, Image.Resampling.LANCZOS)

            if best_data is None:
                raise ValueError(f"The image cannot be reduced to the requested {int(target_kb)} KB target. Choose a larger target size.")
            out_file.write_bytes(best_data)
        else:
            q = max(10, min(100, int(quality or 75)))
            save_img = base_img if fmt != "PNG" or q >= 75 else base_img.convert("RGB").quantize(colors=128)
            save_img.save(str(out_file), format=fmt, quality=q, optimize=True)
        return out_file


def resize_photo(
    source: Path,
    output: Path,
    width: int | None = None,
    height: int | None = None,
    scale_percent: int | None = None,
) -> Path:
    """Resizes photo dimensions (width x height) or scale percentage."""
    if not any(value and int(value) > 0 for value in (width, height, scale_percent)):
        raise ValueError("Enter a width, height, or scale percentage.")
    out_p = Path(output)
    req_ext = out_p.suffix.lower()
    src_ext = Path(source).suffix.lower()
    with Image.open(str(source)) as img:
        orig_w, orig_h = img.size

        if scale_percent and int(scale_percent) > 0:
            new_w = max(1, int(orig_w * (int(scale_percent) / 100.0)))
            new_h = max(1, int(orig_h * (int(scale_percent) / 100.0)))
        elif width and height:
            new_w = max(1, int(width))
            new_h = max(1, int(height))
        elif width:
            new_w = max(1, int(width))
            new_h = max(1, int(orig_h * (new_w / orig_w)))
        elif height:
            new_h = max(1, int(height))
            new_w = max(1, int(orig_w * (new_h / orig_h)))
        else:
            new_w, new_h = orig_w, orig_h

        allowed_exts = {".jpg", ".jpeg", ".png", ".webp"}
        if req_ext in allowed_exts:
            suffix = req_ext
        elif src_ext in allowed_exts:
            suffix = src_ext
        else:
            src_fmt = img.format if img.format in ("PNG", "WEBP") else "JPEG"
            suffix = f".{src_fmt.lower()}"
        fmt = "PNG" if suffix == ".png" else ("WEBP" if suffix == ".webp" else "JPEG")
        out_file = out_p.with_suffix(suffix)

        if fmt == "JPEG" and img.mode in ("RGBA", "P"):
            rgb_img = img.convert("RGB")
        else:
            rgb_img = img

        if width and height and not scale_percent:
            # Keep the full image visible at the requested canvas size. Stretching
            # both axes independently distorts faces and documents.
            canvas_mode = "RGBA" if rgb_img.mode == "RGBA" else "RGB"
            background = (255, 255, 255, 0) if canvas_mode == "RGBA" else (255, 255, 255)
            canvas = Image.new(canvas_mode, (new_w, new_h), background)
            fitted = min(new_w / orig_w, new_h / orig_h)
            fit_size = (max(1, round(orig_w * fitted)), max(1, round(orig_h * fitted)))
            fit_source = rgb_img.convert("RGBA" if canvas_mode == "RGBA" else "RGB")
            resized = fit_source.resize(fit_size, Image.Resampling.LANCZOS)
            canvas.paste(resized, ((new_w - fit_size[0]) // 2, (new_h - fit_size[1]) // 2), resized if canvas_mode == "RGBA" else None)
            resized = canvas
        else:
            resized = rgb_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        resized.save(str(out_file), format=fmt, quality=90, optimize=True)
        return out_file


def merge_photos(
    sources: list[Path],
    output: Path,
    layout: str = "vertical",
) -> Path:
    """Combines multiple photos into a single merged image (vertical, horizontal, or 2x2 grid)."""
    if not sources:
        raise ValueError("No images provided for photo merge.")
    
    images = []
    for s in sources:
        try:
            im = Image.open(str(s)).convert("RGB")
            images.append(im)
        except Exception as e:
            logger.warning(f"Failed to open image {s}: {e}")
            
    if not images:
        raise ValueError("Could not read any valid images to merge.")

    out_p = Path(output)
    out_file = out_p.with_suffix(".jpg")

    if layout == "horizontal":
        total_w = sum(im.width for im in images)
        max_h = max(im.height for im in images)
        merged = Image.new("RGB", (total_w, max_h), (255, 255, 255))
        cur_x = 0
        for im in images:
            merged.paste(im, (cur_x, 0))
            cur_x += im.width
    elif layout == "grid":
        columns = math.ceil(math.sqrt(len(images)))
        widths = [max((image.width for image in images[column::columns]), default=0)
                  for column in range(columns)]
        heights = [max(image.height for image in images[start:start + columns])
                   for start in range(0, len(images), columns)]
        merged = Image.new("RGB", (sum(widths), sum(heights)), (255, 255, 255))
        for index, image in enumerate(images):
            row, column = divmod(index, columns)
            merged.paste(image, (sum(widths[:column]), sum(heights[:row])))
    else:
        max_w = max(im.width for im in images)
        total_h = sum(im.height for im in images)
        merged = Image.new("RGB", (max_w, total_h), (255, 255, 255))
        cur_y = 0
        for im in images:
            merged.paste(im, (0, cur_y))
            cur_y += im.height

    merged.save(str(out_file), format="JPEG", quality=90, optimize=True)
    return out_file


def apply_image_watermark(source: Path, output: Path, watermark_img_path: Path | None = None, opacity: float = 0.25, scale: float = 0.5) -> Path:
    """Stamps a transparent image watermark (logo/seal) centered on every page of the PDF."""
    if watermark_img_path and str(output).lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
        actual_output = watermark_img_path
        actual_wm_path = output
    else:
        actual_output = output
        actual_wm_path = watermark_img_path

    opacity = float(opacity)
    if not math.isfinite(opacity) or not 0 <= opacity <= 1:
        raise ValueError("Watermark opacity must be between 0 and 1.")
    scale = float(scale)
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("Watermark image scale must be greater than 0.")

    try:
        with Image.open(actual_wm_path) as wm_pil:
            wm_w, wm_h = wm_pil.size
            if wm_w <= 0 or wm_h <= 0 or wm_w * wm_h > MAX_WATERMARK_IMAGE_PIXELS:
                raise ValueError(
                    "Watermark image exceeds the 20-megapixel processing limit. Choose a smaller image."
                )
            wm_rgba = wm_pil.convert("RGBA")
            if opacity < 1.0:
                alpha = wm_rgba.getchannel("A")
                alpha = alpha.point(lambda p: int(p * opacity))
                wm_rgba.putalpha(alpha)

            buffer = io.BytesIO()
            wm_rgba.save(buffer, format="PNG")
            wm_bytes = buffer.getvalue()
    except ValueError:
        raise
    except Exception as error:
        raise ValueError("Watermark image could not be decoded. Choose a supported image file.") from error

    doc = fitz.open(str(source))
    try:
        for page in doc:
            rect = page.rect
            target_w = rect.width * scale
            aspect = wm_w / max(1, wm_h)
            target_h = target_w / max(0.1, aspect)

            x0 = (rect.width - target_w) / 2
            y0 = (rect.height - target_h) / 2
            wm_rect = fitz.Rect(x0, y0, x0 + target_w, y0 + target_h)
            page.insert_image(wm_rect, stream=wm_bytes)

        doc.save(str(actual_output), garbage=4, deflate=True)
        return actual_output
    finally:
        doc.close()


def search_page_rects(page, term: str) -> list[fitz.Rect]:
    """Search a page for ``term``, falling back to cross-line dehyphenated word matching."""
    search_text = str(term or "").strip()
    if not search_text:
        return []
    flags = getattr(fitz, "TEXT_DEHYPHENATE", 0)
    rectangles = page.search_for(search_text, flags=flags)
    if rectangles:
        return list(rectangles)
    normalized = re.sub(r"\s+", " ", search_text).strip()
    if normalized != search_text:
        rectangles = page.search_for(normalized, flags=flags)
        if rectangles:
            return list(rectangles)

    words = page.get_text("words") or []
    if not words:
        return []

    units: list[tuple[str, list[fitz.Rect]]] = []
    idx = 0
    total_words = len(words)
    while idx < total_words:
        w = words[idx]
        text = str(w[4] or "")
        rects = [fitz.Rect(w[:4])]
        blk, ln = w[5], w[6]
        while (
            text.endswith("-")
            and len(text) > 1
            and not text.endswith("--")
            and idx + 1 < total_words
        ):
            nxt = words[idx + 1]
            if (nxt[5], nxt[6]) == (blk, ln):
                break
            nxt_text = str(nxt[4] or "")
            if not nxt_text or nxt_text.startswith("-"):
                break
            text = text[:-1] + nxt_text
            rects.append(fitz.Rect(nxt[:4]))
            blk, ln = nxt[5], nxt[6]
            idx += 1
        units.append((text, rects))
        idx += 1

    stream_parts: list[str] = []
    span_rects: list[tuple[int, int, list[fitz.Rect]]] = []
    cursor = 0
    for unit_text, unit_rects in units:
        if cursor > 0:
            stream_parts.append(" ")
            cursor += 1
        lowered = unit_text.lower()
        start = cursor
        cursor += len(lowered)
        stream_parts.append(lowered)
        span_rects.append((start, cursor, unit_rects))
    joined = "".join(stream_parts)
    query_lower = normalized.lower()
    matched: list[fitz.Rect] = []
    search_pos = 0
    while query_lower:
        hit = joined.find(query_lower, search_pos)
        if hit == -1:
            break
        hit_end = hit + len(query_lower)
        for u_start, u_end, u_rects in span_rects:
            if u_end > hit and u_start < hit_end:
                matched.extend(u_rects)
        search_pos = hit + 1
    return matched


def annotate_pdf(source: Path, output: Path | list[dict], annotations: list[dict] | Path | None = None) -> Path:
    """
    Applies standard PDF annotations (Highlight, Underline, StrikeOut, Rect, Circle, Text Box, Sticky Note).
    Supports either (source, output, annotations=...) or (source, annotations, output).
    """
    if isinstance(output, list) and isinstance(annotations, (Path, str)):
        actual_output = Path(annotations)
        actual_annotations = output
    else:
        actual_output = Path(output)
        actual_annotations = annotations or []

    with fitz.open(str(source)) as doc:
        for ann in actual_annotations:
            try:
                # The public API accepts one-based page numbers; preserve the
                # original page-zero alias used by legacy converter callers.
                page_num = max(0, int(ann.get("page", 1)) - 1)
            except (TypeError, ValueError) as error:
                raise ValueError("Annotation page must be a valid page number.") from error
            if page_num < 0 or page_num >= len(doc):
                raise ValueError(f"Annotation page {page_num + 1} is outside this document.")
            page = doc[page_num]
            atype = ann.get("type", "").lower()
            if atype == "note":
                atype = "sticky_note"
            color = ann.get("color", [1, 0.8, 0])
            color_tuple = tuple(color[:3]) if isinstance(color, list) else (1, 0.8, 0)

            if atype in {"highlight", "underline", "strikeout"}:
                search_text = str(ann.get("text", "")).strip()
                if search_text:
                    rectangles = search_page_rects(page, search_text)
                    if not rectangles:
                        raise ValueError(f'The text "{search_text}" was not found on page {page_num + 1}.')
                else:
                    rectangles = [fitz.Rect(*ann.get("rect", [72, 72, 200, 90]))]
                for rect in rectangles:
                    if atype == "highlight":
                        annot = page.add_highlight_annot(rect)
                    elif atype == "underline":
                        annot = page.add_underline_annot(rect)
                    else:
                        annot = page.add_strikeout_annot(rect)
                    annot.set_colors(stroke=color_tuple)
                    comment = str(ann.get("content", ann.get("comment", ""))).strip()
                    if comment:
                        annot.set_info(title=str(ann.get("author", "User")), content=comment)
                    annot.update()
            elif atype in {"rect", "rectangle"}:
                rect = fitz.Rect(*ann.get("rect", [72, 72, 200, 150]))
                fill = ann.get("fill")
                fill_tuple = tuple(fill[:3]) if fill and isinstance(fill, list) else None
                page.draw_rect(rect, color=color_tuple, fill=fill_tuple, width=float(ann.get("width", 1.5)))
            elif atype in {"circle", "oval"}:
                rect = fitz.Rect(*ann.get("rect", [72, 72, 200, 150]))
                page.draw_oval(rect, color=color_tuple, width=float(ann.get("width", 1.5)))
            elif atype == "text":
                pt = ann.get("point", [72, 72])
                text = str(ann.get("text", "")).strip()
                if not text:
                    raise ValueError("Text annotations need content.")
                fontsize = float(ann.get("fontsize", 12))
                page.insert_text(fitz.Point(pt[0], pt[1]), text, fontsize=fontsize, color=color_tuple,
                                 fontname="paperplane-unicode", fontfile=unicode_font_path())
            elif atype in {"sticky_note", "comment"}:
                pt = ann.get("point", [72, 72])
                text = str(ann.get("content", ann.get("text", ""))).strip()
                if not text:
                    raise ValueError("Sticky note annotations need comment text.")
                annot = page.add_text_annot(fitz.Point(pt[0], pt[1]), text)
                annot.set_info(title=str(ann.get("author", "User")), content=text)
                annot.update()
            else:
                raise ValueError(f"Unsupported annotation type: {atype or 'empty'}.")

        doc.save(str(actual_output), garbage=4, deflate=True)
    return actual_output


# -----------------------------------------------------------------------
# Phase 2: Professional Editor Annotation Bake
# -----------------------------------------------------------------------

def _hex_to_rgb(hexcol: str) -> tuple[float, float, float]:
    """Convert '#rrggbb' or 'rgb(r,g,b)' or a colour name to a (0..1, 0..1, 0..1) tuple."""
    hexcol = str(hexcol).strip()
    # Named colours – minimal set
    _NAMES: dict[str, tuple[float, float, float]] = {
        'black': (0, 0, 0), 'white': (1, 1, 1),
        'red': (1, 0, 0), 'green': (0, 0.5, 0), 'blue': (0, 0, 1),
        'yellow': (1, 1, 0), 'orange': (1, 0.65, 0),
        'purple': (0.5, 0, 0.5), 'pink': (1, 0.75, 0.8),
        'cyan': (0, 1, 1), 'magenta': (1, 0, 1),
        'gray': (0.5, 0.5, 0.5), 'grey': (0.5, 0.5, 0.5),
        'transparent': (1, 1, 1),
    }
    if hexcol.lower() in _NAMES:
        return _NAMES[hexcol.lower()]
    if hexcol.startswith('rgb'):
        nums = [int(n.strip()) for n in hexcol.strip('rgba()').split(',')[:3]]
        return tuple(n / 255.0 for n in nums)  # type: ignore[return-value]
    hexcol = hexcol.lstrip('#')
    if len(hexcol) == 3:
        hexcol = ''.join(c * 2 for c in hexcol)
    if len(hexcol) < 6:
        return (0.0, 0.0, 0.0)
    r = int(hexcol[0:2], 16) / 255.0
    g = int(hexcol[2:4], 16) / 255.0
    b = int(hexcol[4:6], 16) / 255.0
    return (r, g, b)


def _alpha_from_colour(hexcol: str) -> float:
    """Extract alpha channel from rgba(r,g,b,a) string, else return 1.0."""
    if 'rgba' in str(hexcol).lower():
        parts = str(hexcol).strip('rgba()').split(',')
        if len(parts) == 4:
            try:
                return float(parts[3].strip())
            except ValueError:
                pass
    return 1.0


def apply_editor_annotations(
    source: Path,
    output: Path,
    edit_objects: list[dict],
) -> Path:
    """
    Bake Phase 2 editor objects into a PDF.

    Each element in edit_objects must contain:
      - type:    'text' | 'image' | 'shape' | 'drawing' | 'signature' |
                 'highlight' | 'redact' | 'stamp' | 'note'
      - page:    1-based page number
      - docX, docY, docW, docH: position and size in PDF user-space points
                                (with Y measured from the TOP of the page,
                                 as the client-side canvas uses)
      Type-specific fields are described inline below.

    Coordinate convention
    ---------------------
    The client stores coordinates with Y increasing downward (canvas convention).
    PyMuPDF uses Y increasing downward as well when origin is top-left (the
    default for fitz.Rect when using (x0, y0, x1, y1) with y0 < y1).
    However, ``insert_text`` / ``insert_image`` use PDF user-space where Y
    increases upward from the bottom-left.  We handle the conversion per
    operation below.
    """
    doc = fitz.open(str(source))

    for obj in edit_objects:
        obj_type = str(obj.get('type', '')).lower().strip()
        page_num = int(obj.get('page', 1)) - 1  # convert to 0-based
        if page_num < 0 or page_num >= len(doc):
            continue  # skip out-of-range

        page = doc[page_num]
        pw = page.rect.width
        ph = page.rect.height

        # Canvas-space coordinates (Y from top)
        cx = float(obj.get('docX', 0))
        cy = float(obj.get('docY', 0))
        cw = float(obj.get('docW', 100))
        ch = float(obj.get('docH', 30))

        # Fitz Rect (x0,y0,x1,y1) with y0 at top
        rect = fitz.Rect(cx, cy, cx + cw, cy + ch)

        colour = obj.get('color', obj.get('colour', '#142023'))
        rgb = _hex_to_rgb(colour)
        opacity = float(obj.get('opacity', 1.0))

        # ----------------------------------------------------------------
        if obj_type == 'text':
            # Text overlay – clearly labelled as overlay in the UI
            text = str(obj.get('text', '')).strip()
            if not text:
                continue
            fontsize = float(obj.get('fontSize', 14))
            bold = bool(obj.get('bold', False))
            italic = bool(obj.get('italic', False))
            fontname = 'helv'  # PyMuPDF built-in
            if bold and italic:
                fontname = 'hebo'
            elif bold:
                fontname = 'hebo'
            elif italic:
                fontname = 'heit'
            # insert_text uses bottom-left anchor in PDF space (Y up)
            # Convert: pdf_y = ph - (cy + ch)  (bottom of box)
            text_y_pdf = ph - (cy + ch)
            page.insert_text(
                fitz.Point(cx, text_y_pdf + ch - 2),
                text,
                fontname="paperplane-unicode-bold" if bold else "paperplane-unicode",
                fontfile=unicode_font_path(bold=bold),
                fontsize=fontsize,
                color=rgb,
            )

        # ----------------------------------------------------------------
        elif obj_type == 'image':
            # Image stamp
            img_data = str(obj.get('imageData', ''))
            if not img_data:
                continue
            # Strip data-URI prefix
            if ',' in img_data:
                img_data = img_data.split(',', 1)[1]
            try:
                img_bytes = base64.b64decode(img_data)
                page.insert_image(rect, stream=img_bytes, keep_proportion=True)
            except Exception:
                pass  # skip invalid image data – never crash the whole bake

        # ----------------------------------------------------------------
        elif obj_type in {'shape', 'rectangle', 'rect'}:
            fill_col = obj.get('fillColor', obj.get('fill'))
            fill_rgb = _hex_to_rgb(fill_col) if fill_col else None
            stroke_w = float(obj.get('strokeWidth', obj.get('lineWidth', 1.5)))
            page.draw_rect(rect, color=rgb, fill=fill_rgb, width=stroke_w)

        # ----------------------------------------------------------------
        elif obj_type in {'ellipse', 'circle', 'oval'}:
            fill_col = obj.get('fillColor', obj.get('fill'))
            fill_rgb = _hex_to_rgb(fill_col) if fill_col else None
            stroke_w = float(obj.get('strokeWidth', 1.5))
            page.draw_oval(rect, color=rgb, fill=fill_rgb, width=stroke_w)

        # ----------------------------------------------------------------
        elif obj_type == 'line':
            pts = obj.get('points', [])
            if len(pts) >= 4:
                p1 = fitz.Point(float(pts[0]), float(pts[1]))
                p2 = fitz.Point(float(pts[2]), float(pts[3]))
                stroke_w = float(obj.get('strokeWidth', 1.5))
                page.draw_line(p1, p2, color=rgb, width=stroke_w)

        # ----------------------------------------------------------------
        elif obj_type == 'arrow':
            pts = obj.get('points', [])
            if len(pts) >= 4:
                p1 = fitz.Point(float(pts[0]), float(pts[1]))
                p2 = fitz.Point(float(pts[2]), float(pts[3]))
                stroke_w = float(obj.get('strokeWidth', 1.5))
                page.draw_line(p1, p2, color=rgb, width=stroke_w)
                # Draw a small arrowhead triangle at p2
                dx = p2.x - p1.x
                dy = p2.y - p1.y
                length = math.sqrt(dx * dx + dy * dy) or 1
                ux, uy = dx / length, dy / length
                head_len = min(15.0, length * 0.25)
                perp_x, perp_y = -uy * head_len * 0.4, ux * head_len * 0.4
                ax = p2.x - ux * head_len + perp_x
                ay = p2.y - uy * head_len + perp_y
                bx = p2.x - ux * head_len - perp_x
                by = p2.y - uy * head_len - perp_y
                page.draw_polyline(
                    [p2, fitz.Point(ax, ay), fitz.Point(bx, by), p2],
                    color=rgb, fill=rgb, width=1
                )

        # ----------------------------------------------------------------
        elif obj_type in {'drawing', 'freehand', 'pen'}:
            # Freehand stroke – serialised as an array of {x, y} points
            points = obj.get('points', [])
            if len(points) < 2:
                continue
            stroke_w = float(obj.get('strokeWidth', 3.0))
            pts_fitz = [fitz.Point(float(p['x']), float(p['y'])) for p in points]
            page.draw_polyline(pts_fitz, color=rgb, width=stroke_w)

        # ----------------------------------------------------------------
        elif obj_type in {'signature', 'sig', 'signaturemark'}:
            # Signature image mark (hand-drawn or typed, NOT cryptographic)
            img_data = str(obj.get('imageData', ''))
            if img_data and ',' in img_data:
                img_data = img_data.split(',', 1)[1]
            if img_data:
                try:
                    sig_bytes = base64.b64decode(img_data)
                    page.insert_image(rect, stream=sig_bytes, keep_proportion=True)
                except Exception:
                    pass
            else:
                # Fallback: draw typed signature text
                sig_text = str(obj.get('text', 'Signed')).strip()
                if sig_text:
                    text_y_pdf = ph - cy - ch + 2
                    page.insert_text(
                        fitz.Point(cx, text_y_pdf),
                        sig_text,
                        fontname='paperplane-unicode',
                        fontfile=unicode_font_path(),
                        fontsize=float(obj.get('fontSize', 20)),
                        color=rgb,
                    )

        # ----------------------------------------------------------------
        elif obj_type == 'highlight':
            annot = page.add_highlight_annot(rect)
            highlight_col = obj.get('color', '#FFFF00')
            annot.set_colors(stroke=_hex_to_rgb(highlight_col))
            annot.update()

        # ----------------------------------------------------------------
        elif obj_type in {'redact', 'blackout'}:
            page.add_redact_annot(rect, fill=(0, 0, 0))
            page.apply_redactions()

        # ----------------------------------------------------------------
        elif obj_type == 'stamp':
            # Text stamp (Approved, Draft, Confidential, etc.)
            label = str(obj.get('label', obj.get('text', 'DRAFT'))).strip()
            if not label:
                continue
            fontsize = float(obj.get('fontSize', 36))
            stamp_rgb = _hex_to_rgb(obj.get('color', '#ef4444'))
            # Draw a bounding rect and label
            page.draw_rect(rect, color=stamp_rgb, width=2.5)
            text_y_pdf = ph - (cy + ch / 2)
            page.insert_text(
                fitz.Point(cx + 4, text_y_pdf + fontsize / 2),
                label,
                fontname='paperplane-unicode-bold',
                fontfile=unicode_font_path(bold=True),
                fontsize=fontsize,
                color=stamp_rgb,
            )

        # ----------------------------------------------------------------
        elif obj_type in {'note', 'sticky_note', 'comment'}:
            text = str(obj.get('text', '')).strip()
            if text:
                annot = page.add_text_annot(fitz.Point(cx, cy), text)
                annot.set_info(content=text, title=str(obj.get('author', 'User')))
                annot.update()

    doc.save(str(output), garbage=4, deflate=True)
    doc.close()
    return output


# ----------------------------------------------------------------------
# PHASE 3: PROFESSIONAL PAGE MANAGEMENT ENGINE FUNCTIONS
# ----------------------------------------------------------------------

def reorder_pdf_pages(source: Path, output: Path, new_order: list[int]) -> Path:
    """
    Reorder pages of a PDF in-place according to a new index list.
    new_order: 0-based list of page numbers (e.g. [2, 0, 1]).
    Preserves all page contents, annotations, dimensions, and structural integrity.
    """
    doc = fitz.open(str(source))
    total = len(doc)
    if total == 0:
        doc.close()
        raise ValueError("Cannot reorder an empty document.")

    # Validate that all page indices in new_order are valid
    for idx in new_order:
        if not isinstance(idx, int) or idx < 0 or idx >= total:
            doc.close()
            raise ValueError(f"Invalid page index {idx}. Must be 0 <= idx < {total}.")

    doc.select(new_order)
    if Path(source).resolve() == Path(output).resolve():
        temp_out = output.with_name(f"{output.stem}_tmp_{os.getpid()}.pdf")
        doc.save(str(temp_out), garbage=0, deflate=False)
        doc.close()
        temp_out.replace(output)
    else:
        doc.save(str(output), garbage=0, deflate=False)
        doc.close()
    return output


def rotate_pdf_pages(source: Path, output: Path, pages: list[int] | str, degrees: int) -> Path:
    """
    Rotate specified pages by `degrees` (+90, -90, 180, 270).
    pages: list of 1-based page numbers or "all".
    Persists rotation directly to PDF page geometry (p.set_rotation).
    """
    doc = fitz.open(str(source))
    if doc.needs_pass and not doc.authenticate(""):
        doc.close()
        raise ValueError("This document is password-protected. Please unlock it first.")
    if doc.is_encrypted:
        doc.authenticate("")
    total = len(doc)
    if total == 0:
        doc.close()
        raise ValueError("Cannot rotate an empty document.")

    target_set = set(range(1, total + 1)) if pages == "all" else set(pages)
    norm_deg = degrees % 360

    for i in range(total):
        p_num = i + 1
        if p_num in target_set:
            page = doc[i]
            cur_rot = page.rotation
            page.set_rotation((cur_rot + norm_deg) % 360)

    if Path(source).resolve() == Path(output).resolve():
        temp_out = output.with_name(f"{output.stem}_tmp_{os.getpid()}.pdf")
        doc.save(str(temp_out), garbage=4, deflate=True, encryption=fitz.PDF_ENCRYPT_NONE)
        doc.close()
        temp_out.replace(output)
    else:
        doc.save(str(output), garbage=4, deflate=True, encryption=fitz.PDF_ENCRYPT_NONE)
        doc.close()
    return output


def crop_pdf_pages(
    source: Path,
    output: Path,
    pages: list[int] | str,
    crop_rect: tuple[float, float, float, float] | dict
) -> Path:
    """
    Apply a crop box in 72 DPI PDF user points to specified pages.
    crop_rect: (x0, y0, x1, y1) or {'x': x, 'y': y, 'width': w, 'height': h}.
    Persists to PDF page geometry (set_cropbox).
    """
    if isinstance(crop_rect, dict):
        x0 = float(crop_rect.get('x', 0))
        y0 = float(crop_rect.get('y', 0))
        w = float(crop_rect.get('width', 0))
        h = float(crop_rect.get('height', 0))
        x1 = x0 + w
        y1 = y0 + h
    elif isinstance(crop_rect, (list, tuple)) and len(crop_rect) == 4:
        x0, y0, x1, y1 = [float(v) for v in crop_rect]
    else:
        raise ValueError(f"Invalid crop_rect format: {crop_rect}")

    if x1 <= x0 or y1 <= y0:
        raise ValueError(f"Invalid crop bounds: width ({x1 - x0}) and height ({y1 - y0}) must be > 0.")

    doc = fitz.open(str(source))
    total = len(doc)
    if total == 0:
        doc.close()
        raise ValueError("Cannot crop an empty document.")

    target_set = set(range(1, total + 1)) if pages == "all" else set(pages)

    for i in range(total):
        p_num = i + 1
        if p_num in target_set:
            page = doc[i]
            # Ensure crop rect stays within original mediabox boundaries
            mb = page.mediabox
            clamped_x0 = max(mb.x0, min(x0, mb.x1))
            clamped_y0 = max(mb.y0, min(y0, mb.y1))
            clamped_x1 = max(clamped_x0, min(x1, mb.x1))
            clamped_y1 = max(clamped_y0, min(y1, mb.y1))
            if clamped_x1 > clamped_x0 and clamped_y1 > clamped_y0:
                page.set_cropbox(fitz.Rect(clamped_x0, clamped_y0, clamped_x1, clamped_y1))

    if Path(source).resolve() == Path(output).resolve():
        temp_out = output.with_name(f"{output.stem}_tmp_{os.getpid()}.pdf")
        doc.save(str(temp_out), garbage=4, deflate=True)
        doc.close()
        temp_out.replace(output)
    else:
        doc.save(str(output), garbage=4, deflate=True)
        doc.close()
    return output


def resize_pdf_pages(
    source: Path,
    output: Path,
    pages: list[int] | str,
    target_w: float,
    target_h: float,
    mode: str = "scale"
) -> Path:
    """
    Resize specified pages to (target_w, target_h) in points.
    mode:
      - 'scale': proportionally scales vector content to fit inside new dimensions.
      - 'center': centers original page vector content inside the target dimensions.
      - 'crop': adjusts page mediabox and cropbox directly.
    """
    if target_w <= 0 or target_h <= 0:
        raise ValueError(f"Target dimensions must be > 0 (got {target_w}x{target_h}).")

    src_doc = fitz.open(str(source))
    total = len(src_doc)
    if total == 0:
        src_doc.close()
        raise ValueError("Cannot resize an empty document.")

    target_set = set(range(1, total + 1)) if pages == "all" else set(pages)

    if mode in ("scale", "center"):
        new_doc = fitz.open()
        for i in range(total):
            p_num = i + 1
            if p_num in target_set:
                new_page = new_doc.new_page(width=target_w, height=target_h)
                orig_rect = src_doc[i].rect
                if mode == "scale":
                    # Fit original page into target page rectangle keeping proportion
                    target_rect = fitz.Rect(0, 0, target_w, target_h)
                    new_page.show_pdf_page(target_rect, src_doc, pno=i, keep_proportion=True)
                else:  # center
                    orig_w = orig_rect.width
                    orig_h = orig_rect.height
                    # Scale down if larger than target, otherwise preserve 1:1 and center
                    if orig_w > target_w or orig_h > target_h:
                        target_rect = fitz.Rect(0, 0, target_w, target_h)
                        new_page.show_pdf_page(target_rect, src_doc, pno=i, keep_proportion=True)
                    else:
                        dx = max(0.0, (target_w - orig_w) / 2.0)
                        dy = max(0.0, (target_h - orig_h) / 2.0)
                        target_rect = fitz.Rect(dx, dy, dx + orig_w, dy + orig_h)
                        new_page.show_pdf_page(target_rect, src_doc, pno=i, keep_proportion=False)
            else:
                new_doc.insert_pdf(src_doc, from_page=i, to_page=i)

        if Path(source).resolve() == Path(output).resolve():
            temp_out = output.with_name(f"{output.stem}_tmp_{os.getpid()}.pdf")
            new_doc.save(str(temp_out), garbage=4, deflate=True)
            new_doc.close()
            src_doc.close()
            temp_out.replace(output)
        else:
            new_doc.save(str(output), garbage=4, deflate=True)
            new_doc.close()
            src_doc.close()
    else:  # 'crop' or 'fit_margins'
        for i in range(total):
            p_num = i + 1
            if p_num in target_set:
                p = src_doc[i]
                p.set_mediabox(fitz.Rect(0, 0, target_w, target_h))
                p.set_cropbox(fitz.Rect(0, 0, target_w, target_h))
        if Path(source).resolve() == Path(output).resolve():
            temp_out = output.with_name(f"{output.stem}_tmp_{os.getpid()}.pdf")
            src_doc.save(str(temp_out), garbage=4, deflate=True)
            src_doc.close()
            temp_out.replace(output)
        else:
            src_doc.save(str(output), garbage=4, deflate=True)
            src_doc.close()

    return output


def extract_pdf_pages(source: Path, output: Path, pages: list[int]) -> Path:
    """
    Extract a subset of pages into a new PDF document in the specified order.
    pages: 1-based page numbers (e.g. [2, 4, 1]).
    Preserves all fonts, vectors, annotations, and rotation.
    """
    if not pages:
        raise ValueError("No pages specified for extraction.")

    src_doc = fitz.open(str(source))
    total = len(src_doc)
    if total == 0:
        src_doc.close()
        raise ValueError("Input PDF has no pages.")

    new_doc = fitz.open()
    for p in pages:
        if p < 1 or p > total:
            src_doc.close()
            new_doc.close()
            raise ValueError(f"Page {p} is out of range (1..{total}).")
        new_doc.insert_pdf(src_doc, from_page=p - 1, to_page=p - 1)

    new_doc.save(str(output), garbage=4, deflate=True)
    new_doc.close()
    src_doc.close()
    return output


def import_pdf_pages(
    base_pdf: Path,
    import_pdf: Path,
    output: Path,
    pages: list[int] | None = None,
    insert_after_page: int = 0
) -> Path:
    """
    Import selected pages from `import_pdf` into `base_pdf` at position `insert_after_page`.
    pages: 1-based page numbers from import_pdf (or None for all pages).
    insert_after_page: 0 = prepend at start, N = insert after page N.
    """
    base_doc = fitz.open(str(base_pdf))
    imp_doc = fitz.open(str(import_pdf))
    base_total = len(base_doc)
    imp_total = len(imp_doc)

    if imp_total == 0:
        base_doc.close()
        imp_doc.close()
        raise ValueError("Import document has no pages.")

    insert_at = max(0, min(insert_after_page, base_total))

    if pages is None:
        target_pages = list(range(1, imp_total + 1))
    else:
        target_pages = pages

    # Create temporary doc with only the requested imported pages
    temp_imp = fitz.open()
    for p in target_pages:
        if 1 <= p <= imp_total:
            temp_imp.insert_pdf(imp_doc, from_page=p - 1, to_page=p - 1)
        else:
            base_doc.close()
            imp_doc.close()
            temp_imp.close()
            raise ValueError(f"Import page {p} out of range (1..{imp_total}).")

    base_doc.insert_pdf(temp_imp, start_at=insert_at)
    temp_imp.close()
    imp_doc.close()

    base_doc.save(str(output), garbage=4, deflate=True)
    base_doc.close()
    return output


def merge_pdf_documents(sources: list[Path], output: Path) -> Path:
    """
    Merge multiple PDF files into one output document in the given order.
    """
    if not sources:
        raise ValueError("No source PDF documents provided for merge.")

    merged = fitz.open()
    for src in sources:
        doc = fitz.open(str(src))
        merged.insert_pdf(doc)
        doc.close()

    merged.save(str(output), garbage=4, deflate=True)
    merged.close()
    return output


def split_pdf_document(source: Path, output_dir: Path, mode: str, param: str) -> list[Path]:
    """
    Split a PDF into multiple documents.
    mode:
      - 'ranges': comma-separated ranges e.g. "1-2, 3-5"
      - 'every_n': int string e.g. "2"
    Returns list of paths to the split PDF files.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    src_doc = fitz.open(str(source))
    total = len(src_doc)
    if total == 0:
        src_doc.close()
        raise ValueError("Cannot split an empty document.")

    out_paths: list[Path] = []

    def save_verified_part(part_doc: fitz.Document, expected_pages: list[int], out_file: Path) -> None:
        if len(part_doc) != len(expected_pages):
            part_doc.close()
            raise RuntimeError("Split output page count did not match the requested pages.")
        for output_index, source_index in enumerate(expected_pages):
            actual_text = " ".join(part_doc[output_index].get_text("text").split())
            expected_text = " ".join(src_doc[source_index].get_text("text").split())
            if actual_text != expected_text:
                part_doc.close()
                raise RuntimeError("Split output page content did not match the requested pages.")
            if not expected_text:
                actual_pixels = part_doc[output_index].get_pixmap(matrix=fitz.Matrix(0.25, 0.25), annots=True).samples
                expected_pixels = src_doc[source_index].get_pixmap(matrix=fitz.Matrix(0.25, 0.25), annots=True).samples
                if hashlib.sha256(actual_pixels).digest() != hashlib.sha256(expected_pixels).digest():
                    part_doc.close()
                    raise RuntimeError("Split output visual content did not match the requested pages.")
        part_doc.save(str(out_file), garbage=4, deflate=True)
        part_doc.close()
        check = fitz.open(str(out_file))
        try:
            if len(check) != len(expected_pages):
                raise RuntimeError("Saved split output did not contain the requested number of pages.")
            for output_index, source_index in enumerate(expected_pages):
                actual_text = " ".join(check[output_index].get_text("text").split())
                expected_text = " ".join(src_doc[source_index].get_text("text").split())
                if actual_text != expected_text:
                    raise RuntimeError("Saved split output content did not match the requested pages.")
                if not expected_text:
                    actual_pixels = check[output_index].get_pixmap(matrix=fitz.Matrix(0.25, 0.25), annots=True).samples
                    expected_pixels = src_doc[source_index].get_pixmap(matrix=fitz.Matrix(0.25, 0.25), annots=True).samples
                    if hashlib.sha256(actual_pixels).digest() != hashlib.sha256(expected_pixels).digest():
                        raise RuntimeError("Saved split output visual content did not match the requested pages.")
        finally:
            check.close()

    if mode == "every_n":
        try:
            n = int(param)
        except ValueError:
            src_doc.close()
            raise ValueError(f"Invalid integer for every_n: {param}")
        if n <= 0:
            src_doc.close()
            raise ValueError("Split frequency must be at least 1.")

        part_idx = 1
        for start_idx in range(0, total, n):
            end_idx = min(start_idx + n, total)
            part_doc = fitz.open()
            part_doc.insert_pdf(src_doc, from_page=start_idx, to_page=end_idx - 1)
            out_file = output_dir / f"{clean_display_stem(source)}_part{part_idx}_p{start_idx + 1}-{end_idx}.pdf"
            save_verified_part(part_doc, list(range(start_idx, end_idx)), out_file)
            out_paths.append(out_file)
            part_idx += 1

    elif mode == "ranges":
        raw_items = [x.strip() for x in param.split(",") if x.strip()]
        if not raw_items:
            src_doc.close()
            raise ValueError("No ranges specified.")

        part_idx = 1
        for item in raw_items:
            if "-" in item:
                parts = item.split("-", 1)
                try:
                    s_page, e_page = int(parts[0]), int(parts[1])
                except ValueError:
                    src_doc.close()
                    raise ValueError(f"Invalid range syntax: '{item}'")
                if s_page > e_page:
                    src_doc.close()
                    raise ValueError(f"Start page {s_page} > end page {e_page} in '{item}'.")
            else:
                try:
                    s_page = e_page = int(item)
                except ValueError:
                    src_doc.close()
                    raise ValueError(f"Invalid page number: '{item}'")

            if s_page < 1 or e_page > total:
                src_doc.close()
                raise ValueError(f"Range '{item}' is outside document boundaries (1..{total}).")

            part_doc = fitz.open()
            part_doc.insert_pdf(src_doc, from_page=s_page - 1, to_page=e_page - 1)
            out_file = output_dir / f"{clean_display_stem(source)}_part{part_idx}_p{s_page}-{e_page}.pdf"
            save_verified_part(part_doc, list(range(s_page - 1, e_page)), out_file)
            out_paths.append(out_file)
            part_idx += 1
    else:
        src_doc.close()
        raise ValueError(f"Unsupported split mode: '{mode}'. Use 'ranges' or 'every_n'.")

    src_doc.close()
    return out_paths


def get_pdf_metadata_pages(source: Path) -> dict:
    """
    Extract page geometry, orientation, rotation, and logical labels for all pages.
    """
    doc = fitz.open(str(source))
    total = len(doc)
    pages_info = []

    # Get page labels if defined
    labels = []
    try:
        if hasattr(doc, "get_page_labels"):
            labels = doc.get_page_labels()
    except Exception:
        labels = []

    for i in range(total):
        p = doc[i]
        w = round(p.rect.width, 2)
        h = round(p.rect.height, 2)
        rot = p.rotation
        label = labels[i] if i < len(labels) else str(i + 1)
        orientation = "portrait" if h >= w else "landscape"

        pages_info.append({
            "page": i + 1,
            "width": w,
            "height": h,
            "rotation": rot,
            "orientation": orientation,
            "label": label,
        })

    meta = dict(doc.metadata or {})
    doc.close()
    return {
        "totalPages": total,
        "pages": pages_info,
        "metadata": meta,
    }


def convert_pdf_to_grayscale(source: Path, output: Path) -> dict:
    """Convert colored pages to grayscale; preserve already-grayscale PDFs losslessly."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    chk = fitz.open(str(source))
    try:
        if chk.needs_pass and not chk.authenticate(""):
            raise ValueError("This document is password-protected. Please unlock it before converting to grayscale.")
        if len(chk) == 0:
            raise ValueError("Cannot convert an empty PDF document.")
    finally:
        chk.close()

    original_size = source.stat().st_size
    doc = fitz.open(str(source))
    new_doc = fitz.open()
    page_count = len(doc)
    already_grayscale = True
    try:
        temp_out = output.with_name(f"{output.stem}_gray_tmp_{os.getpid()}_{uuid.uuid4().hex[:6]}.pdf")
        for page in doc:
            # Sampling at 72 DPI catches ordinary colored text, drawings, and images
            # while avoiding a full-resolution extra render for documents that are
            # already suitable for monochrome printing.
            sample = page.get_pixmap(colorspace=fitz.csRGB, dpi=72, alpha=False)
            pixels = sample.samples
            if any(pixels[i] != pixels[i + 1] or pixels[i] != pixels[i + 2]
                   for i in range(0, len(pixels), sample.n)):
                already_grayscale = False
                break

        if already_grayscale:
            # Re-rendering grayscale notes enlarged the sample PDF and destroyed
            # its text layer. Keep an already-gray source byte-for-byte intact.
            shutil.copyfile(source, temp_out)
        else:
            for page in doc:
                pix = page.get_pixmap(colorspace=fitz.csGRAY, dpi=150)
                img_bytes = pix.tobytes("png")
                with fitz.open("png", img_bytes) as img_doc:
                    pdf_bytes = img_doc.convert_to_pdf()
                with fitz.open("pdf", pdf_bytes) as page_pdf:
                    new_doc.insert_pdf(page_pdf)
            new_doc.save(str(temp_out), garbage=4, deflate=True, deflate_images=True)
    finally:
        new_doc.close()
        doc.close()

    if not temp_out.exists() or temp_out.stat().st_size < 50:
        if temp_out.exists():
            temp_out.unlink(missing_ok=True)
        raise RuntimeError("Grayscale conversion produced an invalid or empty output file.")
    temp_out.replace(output)

    # Verification
    verify = fitz.open(str(output))
    try:
        _ = len(verify)
    finally:
        verify.close()

    output_size = output.stat().st_size
    return {
        "page_count": page_count,
        "original_size": original_size,
        "output_size": output_size,
        "saved_bytes": max(0, original_size - output_size),
        "size_delta_bytes": output_size - original_size,
        "already_grayscale": already_grayscale,
    }
