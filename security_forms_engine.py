from __future__ import annotations

import base64
import datetime
import hashlib
import io
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID
import fitz
from pyasn1.codec.der import decoder, encoder
from pyasn1_modules import rfc2315


# ==============================================================================
# INTERNAL HELPERS
# ==============================================================================

def _serialize_pdf_bytes(doc: fitz.Document, *, fast_large: bool = True) -> bytes:
    """Serialize PDF bytes cleanly while bounding CPU cost on large high-xref docs."""
    fast_large_save = fast_large and (len(doc) >= 15 or doc.xref_length() >= 1500)
    return doc.tobytes(
        garbage=2 if fast_large_save else 4,
        clean=not fast_large_save,
        deflate=True,
    )


# ==============================================================================
# 1. PDF FORM ENGINE
# ==============================================================================

def analyze_pdf_forms(source: Path) -> dict[str, Any]:
    """Inspects a PDF document and extracts all interactive AcroForm widgets and field metadata."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    doc = fitz.open(str(source))
    fields: list[dict[str, Any]] = []

    try:
        for page_idx, page in enumerate(doc):
            for widget in page.widgets():
                flags = widget.field_flags
                field_info = {
                    "page": page_idx,
                    "field_name": widget.field_name or f"field_p{page_idx}_{widget.xref}",
                    "field_type": widget.field_type,
                    "field_type_string": widget.field_type_string,
                    "field_value": widget.field_value,
                    "rect": [round(coord, 2) for coord in widget.rect],
                    "read_only": bool(flags & fitz.PDF_FIELD_IS_READ_ONLY),
                    "required": bool(flags & fitz.PDF_FIELD_IS_REQUIRED),
                    "multiline": bool(flags & fitz.PDF_TX_FIELD_IS_MULTILINE) if widget.field_type == fitz.PDF_WIDGET_TYPE_TEXT else False,
                    "choice_values": list(widget.choice_values) if widget.choice_values else [],
                    "tooltip": widget.field_label or "",
                    "xref": widget.xref
                }
                fields.append(field_info)
    finally:
        doc.close()

    return {
        "has_forms": len(fields) > 0,
        "field_count": len(fields),
        "fields": fields
    }


def add_form_field(source: Path, output: Path, field_data: dict[str, Any]) -> Path:
    """Adds a new interactive AcroForm field (text, checkbox, combobox, radio, etc.) to a PDF page."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    doc = fitz.open(str(source))
    try:
        page_num = int(field_data.get("page", 0))
        if page_num < 0 or page_num >= len(doc):
            raise ValueError(f"Page number {page_num} is out of document bounds (0..{len(doc) - 1}).")

        page = doc[page_num]
        rect_coords = field_data.get("rect", [72, 72, 220, 100])
        rect = fitz.Rect(rect_coords)

        widget = fitz.Widget()
        field_type_str = str(field_data.get("type", "text")).lower()

        if field_type_str in ("text", "textbox"):
            widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
            widget.field_value = str(field_data.get("value", ""))
            if field_data.get("multiline"):
                widget.field_flags |= fitz.PDF_TX_FIELD_IS_MULTILINE
        elif field_type_str in ("checkbox", "check"):
            widget.field_type = fitz.PDF_WIDGET_TYPE_CHECKBOX
            checked = bool(field_data.get("value", False))
            widget.field_value = "Yes" if checked else "Off"
        elif field_type_str in ("combobox", "dropdown"):
            widget.field_type = fitz.PDF_WIDGET_TYPE_COMBOBOX
            choices = field_data.get("choice_values", ["Option 1", "Option 2"])
            widget.choice_values = choices
            widget.field_value = str(field_data.get("value", choices[0] if choices else ""))
        elif field_type_str in ("listbox", "list"):
            widget.field_type = fitz.PDF_WIDGET_TYPE_LISTBOX
            choices = field_data.get("choice_values", ["Item 1", "Item 2"])
            widget.choice_values = choices
            widget.field_value = str(field_data.get("value", choices[0] if choices else ""))
        elif field_type_str in ("radio", "radiobutton"):
            widget.field_type = fitz.PDF_WIDGET_TYPE_RADIOBUTTON
            widget.field_value = str(field_data.get("value", "Off"))
        elif field_type_str in ("signature", "sig"):
            widget.field_type = fitz.PDF_WIDGET_TYPE_SIGNATURE
        else:
            raise ValueError(f"Unsupported form field type '{field_type_str}'.")

        # Name sanitization
        name = str(field_data.get("name", "")).strip()
        if not name:
            name = f"field_{field_type_str}_{int(datetime.datetime.now().timestamp())}"
        name = re.sub(r"[^\w\.\-\_]", "_", name)
        widget.field_name = name

        # Flags & presentation
        if field_data.get("required"):
            widget.field_flags |= fitz.PDF_FIELD_IS_REQUIRED
        if field_data.get("read_only"):
            widget.field_flags |= fitz.PDF_FIELD_IS_READ_ONLY

        if field_data.get("tooltip"):
            widget.field_label = str(field_data["tooltip"])

        widget.rect = rect
        widget.text_fontsize = float(field_data.get("font_size", 10.0))

        # Colors
        if "text_color" in field_data:
            widget.text_color = tuple(field_data["text_color"])
        if "fill_color" in field_data:
            widget.fill_color = tuple(field_data["fill_color"])
        if "border_color" in field_data:
            widget.border_color = tuple(field_data["border_color"])
            widget.border_width = float(field_data.get("border_width", 1.0))

        page.add_widget(widget)
        out_bytes = doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()

    output.write_bytes(out_bytes)
    return output


def fill_pdf_forms_with_count(source: Path, output: Path, field_values: dict[str, Any]) -> tuple[Path, int]:
    """Fills existing AcroForm fields in a PDF document, returning (output, filled_count)."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    doc = fitz.open(str(source))
    try:
        updated_count = 0
        total_widgets = 0
        available_fields: list[str] = []
        for page in doc:
            for widget in page.widgets():
                total_widgets += 1
                if widget.field_name:
                    available_fields.append(widget.field_name)
                if widget.field_name in field_values:
                    val = field_values[widget.field_name]
                    if widget.field_type == fitz.PDF_WIDGET_TYPE_CHECKBOX:
                        if isinstance(val, bool):
                            widget.field_value = "Yes" if val else "Off"
                        elif str(val).lower() in ("yes", "true", "1", "on"):
                            widget.field_value = "Yes"
                        else:
                            widget.field_value = "Off"
                    else:
                        widget.field_value = str(val) if val is not None else ""

                    widget.update()
                    updated_count += 1

        if total_widgets == 0:
            raise ValueError("This document contains no interactive AcroForm fields. Use Advanced Studio to add text or form fields.")
        if updated_count == 0:
            sample_fields = ", ".join(list(dict.fromkeys(available_fields))[:8])
            raise ValueError(f"None of the provided field names matched this PDF's form fields. Available field names: {sample_fields}")

        out_bytes = doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()

    output.write_bytes(out_bytes)
    return output, updated_count


def fill_pdf_forms(source: Path, output: Path, field_values: dict[str, Any]) -> Path:
    """Fills existing AcroForm fields in a PDF document and updates their visual appearances."""
    out_path, _count = fill_pdf_forms_with_count(source, output, field_values)
    return out_path


def mask_aadhaar_pdf(source: Path, output: Path) -> Path:
    """
    UIDAI Compliant Aadhaar Masking Engine.
    Detects 12-digit Aadhaar patterns and permanently redacts the first 8 digits,
    leaving only the last 4 digits visible.
    """
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")
    
    doc = fitz.open(str(source))
    total_masked = 0
    try:
        # Match variants: "1234 5678 9012", "1234-5678-9012", "123456789012"
        pattern = re.compile(r'\b(?:\d{4}[\s-]\d{4}[\s-]\d{4}|\d{12})\b')
        for page in doc:
            text_page = page.get_text("text")
            matches = list(pattern.finditer(text_page))
            page_redacted = False
            for m in matches:
                full_val = m.group(0)
                if " " in full_val or "-" in full_val:
                    first_8 = full_val[:9].strip()
                else:
                    first_8 = full_val[:8]
                rects = page.search_for(first_8)
                if rects:
                    for r in rects:
                        page.add_redact_annot(r, text="XXXX XXXX", fill=(0.1, 0.1, 0.1), fontname="helv", fontsize=9, text_color=(1, 1, 1))
                        total_masked += 1
                        page_redacted = True
                else:
                    whole_rects = page.search_for(full_val)
                    for wr in whole_rects:
                        mask_box = fitz.Rect(wr.x0, wr.y0, wr.x0 + (wr.width * 0.68), wr.y1)
                        page.add_redact_annot(mask_box, text="XXXX XXXX", fill=(0.1, 0.1, 0.1), fontname="helv", fontsize=9, text_color=(1, 1, 1))
                        total_masked += 1
                        page_redacted = True

            if page_redacted:
                page.apply_redactions()

        if total_masked == 0:
            raise ValueError("No 12-digit Aadhaar number pattern was detected in the document. Nothing was masked.")

        out_bytes = doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()

    output.write_bytes(out_bytes)
    return output


def mask_aadhaar_image(source: Path, output: Path) -> Path:
    """OCR a local image and burn the mask into pixels before exporting PNG."""
    from PIL import Image, ImageDraw, ImageOps

    with Image.open(source) as original:
        if original.width * original.height > 32_000_000:
            raise ValueError("Choose an Aadhaar image with fewer than 32 megapixels.")
        image = ImageOps.exif_transpose(original).convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    width, height = image.size
    with fitz.open() as document:
        page = document.new_page(width=width, height=height)
        page.insert_image(page.rect, stream=buffer.getvalue())
        tessdata = Path(__file__).with_name("tessdata")
        try:
            text_page = page.get_textpage_ocr(language="eng", dpi=72, full=True, tessdata=str(tessdata))
        except (RuntimeError, ValueError) as error:
            raise ValueError("Image text could not be read by OCR. Use a clearer image or a searchable PDF.") from error
        # The searchable OCR layer locates the number. The mask boundary is
        # taken from the original pixels because an OCR word's character boxes
        # can all have the same width even when the printed digits do not.
        pattern = re.compile(r"\b(?:[0-9]{4}[ -][0-9]{4}[ -][0-9]{4}|[0-9]{12})\b")
        masks = []
        for block in page.get_text("rawdict", textpage=text_page)["blocks"]:
            for line in block.get("lines", []):
                chars = [char for span in line["spans"] for char in span["chars"]]
                for match in pattern.finditer("".join(char["c"] for char in chars)):
                    digits = [char for char in chars[match.start():match.end()] if char["c"].isdigit()]
                    bounds = fitz.Rect(digits[0]["bbox"])
                    for char in digits[1:]:
                        bounds |= fitz.Rect(char["bbox"])
                    margin = max(2, round(bounds.height * 0.10))
                    crop_box = (max(0, int(bounds.x0) - margin), max(0, int(bounds.y0) - margin),
                                min(width, int(bounds.x1) + margin + 1), min(height, int(bounds.y1) + margin + 1))
                    sample = image.crop(crop_box).convert("L")
                    low, high = sample.getextrema()
                    # Invert dark print to find the horizontal ink runs.
                    ink = sample.point([255 if value < (low + high) / 2 else 0 for value in range(256)])
                    columns = ink.resize((ink.width, 1), Image.Resampling.BOX)
                    runs = [match.span() for match in re.finditer(rb"[^\x00]+", columns.tobytes())]
                    if len(runs) != 12:
                        raise ValueError("The image digits overlap or are unclear. Use a sharper image or a searchable PDF.")
                    cutoff = (runs[7][1] + runs[8][0]) // 2
                    masks.append((crop_box[0], crop_box[1], crop_box[0] + cutoff - 1, crop_box[3] - 1))
    if not masks:
        raise ValueError("No 12-digit Aadhaar number pattern was detected in the document. Nothing was masked.")
    draw = ImageDraw.Draw(image)
    for rectangle in masks:
        draw.rectangle(rectangle, fill="black")
    image.save(output, "PNG")
    return output


def flatten_pdf_forms(source: Path, output: Path) -> Path:
    """Destructively bakes form field appearances into page vector content and eliminates interactive widgets."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    doc = fitz.open(str(source))
    try:
        # Ensure widgets and annotations without an explicit appearance stream
        # synthesize their visual representation before baking into page content.
        for page in doc:
            for widget in page.widgets() or ():
                if doc.xref_get_key(widget.xref, "AP")[0] == "null":
                    try:
                        widget.update()
                    except Exception:
                        pass
            for annot in page.annots() or ():
                if doc.xref_get_key(annot.xref, "AP")[0] == "null":
                    try:
                        annot.update()
                    except Exception:
                        pass
        # Bake both AcroForm widgets and PDF annotations into page streams.
        if hasattr(doc, "bake"):
            doc.bake(annots=True, widgets=True)
        else:
            for page in doc:
                for widget in list(page.widgets()):
                    page.delete_widget(widget)
                # Older PyMuPDF builds cannot burn annotation appearances.
                # Refuse a false-success output while annotations remain.
                if list(page.annots() or []):
                    raise RuntimeError("This server build cannot safely flatten PDF annotations.")

        out_bytes = _serialize_pdf_bytes(doc)
    finally:
        doc.close()

    output.write_bytes(out_bytes)

    # Validate output has 0 active form widgets
    verify_doc = fitz.open(str(output))
    active_widgets = 0
    for page in verify_doc:
        active_widgets += len(list(page.widgets()))
    verify_doc.close()

    if active_widgets > 0:
        raise RuntimeError(f"Form flattening failed: {active_widgets} widgets still active.")

    return output


def reset_pdf_forms(source: Path, output: Path) -> Path:
    """Resets all form fields in the PDF document to their blank or default states."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    doc = fitz.open(str(source))
    try:
        for page in doc:
            for widget in page.widgets():
                if widget.field_type == fitz.PDF_WIDGET_TYPE_CHECKBOX:
                    doc.xref_set_key(widget.xref, "V", "/Off")
                    doc.xref_set_key(widget.xref, "AS", "/Off")
                    widget.field_value = "Off"
                else:
                    doc.xref_set_key(widget.xref, "V", "()")
                    doc.xref_set_key(widget.xref, "DV", "()")
                    widget.field_value = ""
                widget.update()

        out_bytes = doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()

    output.write_bytes(out_bytes)
    return output


def export_form_data(source: Path) -> dict[str, Any]:
    """Exports all form field values into a clean dictionary."""
    analysis = analyze_pdf_forms(source)
    data = {}
    for f in analysis.get("fields", []):
        data[f["field_name"]] = f["field_value"]
    return data


def import_form_data(source: Path, output: Path, data: dict[str, Any]) -> Path:
    """Imports key-value form field data into the target PDF."""
    return fill_pdf_forms(source, output, data)


# ==============================================================================
# 2. PDF SIGNING ENGINE (VISUAL + CRYPTOGRAPHIC DIGITAL)
# ==============================================================================

def generate_test_certificate(
    common_name: str = "Paperplane Verified Signer",
    org: str = "Paperplane Platform",
    days: int = 365
) -> tuple[bytes, bytes]:
    """Generates an in-memory 2048-bit RSA private key and self-signed X.509 certificate for testing/signing."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common_name),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, org),
        x509.NameAttribute(NameOID.COUNTRY_NAME, "US")
    ])

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=days))
        .sign(key, hashes.SHA256())
    )

    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption()
    )
    return cert_pem, key_pem


def add_visual_signature(
    source: Path,
    output: Path,
    signature_data: str | bytes,
    page_num: int = 0,
    rect: tuple[float, float, float, float] | None = None,
    signer_name: str = "Signed",
    date_str: str = "",
    signature_color: str = "#243b53",
    page_background: str = "unknown"
) -> Path:
    """Places a visual/electronic signature mark (drawn strokes, typed signature, or stamp) on a PDF page."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    doc = fitz.open(str(source))
    try:
        if page_num < 0 or page_num >= len(doc):
            raise ValueError(f"Page {page_num} is out of bounds (0..{len(doc) - 1}).")

        page = doc[page_num]
        if rect:
            target_rect = fitz.Rect(rect)
        else:
            target_rect = fitz.Rect(page.rect.width - 240, page.rect.height - 110, page.rect.width - 40, page.rect.height - 30)

        # Check if signature_data is base64 or raw image bytes, or plain text
        is_image = False
        img_bytes = None
        if isinstance(signature_data, (bytes, bytearray)):
            img_bytes = bytes(signature_data)
            is_image = True
        elif isinstance(signature_data, str):
            clean_str = signature_data.strip()
            if clean_str.startswith("data:image/") or ";base64," in clean_str:
                raw_b64 = clean_str.split(",", 1)[1] if "," in clean_str else clean_str
                try:
                    img_bytes = base64.b64decode(raw_b64)
                    is_image = True
                except Exception:
                    is_image = False
            else:
                try:
                    decoded = base64.b64decode(clean_str, validate=True)
                    if len(decoded) > 16 and (decoded.startswith(b"\x89PNG") or decoded.startswith(b"\xff\xd8")):
                        img_bytes = decoded
                        is_image = True
                except Exception:
                    is_image = False

        if is_image and img_bytes:
            try:
                from PIL import Image, ImageFilter
                with Image.open(io.BytesIO(img_bytes)).convert("RGBA") as mark:
                    alpha = mark.getchannel("A")
                    outline_alpha = alpha.filter(ImageFilter.MaxFilter(9))
                    outline_rgb = (255, 255, 255) if str(page_background).lower() == "dark" else (0, 0, 0)
                    outline = Image.new("RGBA", mark.size, (*outline_rgb, 0))
                    outline.putalpha(outline_alpha)
                    outlined = Image.alpha_composite(outline, mark)
                    encoded = io.BytesIO()
                    outlined.save(encoded, format="PNG")
                    page.insert_image(target_rect, stream=encoded.getvalue())
            except Exception:
                page.insert_image(target_rect, stream=img_bytes)
        else:
            text_val = str(signature_data)
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", str(signature_color)):
                signature_color = "#243b53"
            pen = tuple(int(signature_color[index:index + 2], 16) / 255 for index in (1, 3, 5))
            edge = (1, 1, 1) if str(page_background).lower() == "dark" else (0, 0, 0)
            page.draw_rect(target_rect, color=(0.7, 0.7, 0.7), width=0.5, dashes="[2 2]")
            page.insert_text(
                fitz.Point(target_rect.x0 + 8, target_rect.y0 + target_rect.height * 0.6),
                text_val,
                fontsize=max(14.0, min(24.0, target_rect.height * 0.4)),
                color=edge,
                fill=pen,
                render_mode=2,
                border_width=0.7,
                morph=(fitz.Point(0, 0), fitz.Matrix(1, 1)),
                overlay=True
            )
            page.draw_line(
                fitz.Point(target_rect.x0 + 6, target_rect.y1 - 6),
                fitz.Point(target_rect.x1 - 6, target_rect.y1 - 6),
                color=pen if edge == (1, 1, 1) else edge,
                width=1.0
            )

        # Add optional subtle caption underneath
        if date_str or signer_name:
            caption = f"{signer_name} | {date_str or datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}"
            caption_point = fitz.Point(target_rect.x0, min(page.rect.height - 10, target_rect.y1 + 10))
            page.insert_text(caption_point, caption, fontsize=7.5, color=(0.4, 0.4, 0.4))

        out_bytes = doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()

    output.write_bytes(out_bytes)
    return output


def sign_pdf_digitally(
    source: Path,
    output: Path,
    cert_pem: bytes,
    key_pem: bytes,
    reason: str = "Document Integrity Verification",
    location: str = "Paperplane Workstation",
    contact_info: str = "security@paperplane.local",
    visual_appearance: dict[str, Any] | None = None
) -> Path:
    """Signs a PDF using standard detached PKCS#7 / CMS digital signature (ISO 32000-1 / Adobe PPKLite)."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    # 1. Parse Private Key and Certificate
    private_key = serialization.load_pem_private_key(key_pem, password=None)
    certificate = x509.load_pem_x509_certificate(cert_pem)
    common_name = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    signer_name = common_name[0].value if common_name else "Verified Signer"

    # 2. Prepare visual presentation if requested
    doc = fitz.open(str(source))
    target_page_idx = 0
    if visual_appearance:
        target_page_idx = int(visual_appearance.get("page", 0))
        page = doc[target_page_idx]
        rect_coords = visual_appearance.get("rect", [72, page.rect.height - 130, 320, page.rect.height - 60])
        box_rect = fitz.Rect(rect_coords)

        # Draw decorative signature seal box
        page.draw_rect(box_rect, color=(0.14, 0.38, 0.72), width=1.2)
        page.insert_text((box_rect.x0 + 8, box_rect.y0 + 18), f"DIGITALLY SEALED BY {signer_name.upper()}", fontsize=9, color=(0.14, 0.38, 0.72))
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        page.insert_text((box_rect.x0 + 8, box_rect.y0 + 34), f"Reason: {reason}", fontsize=8, color=(0.25, 0.25, 0.25))
        page.insert_text((box_rect.x0 + 8, box_rect.y0 + 48), f"Date: {now_str}", fontsize=8, color=(0.25, 0.25, 0.25))
        page.insert_text((box_rect.x0 + 8, box_rect.y0 + 60), "Cryptographic SHA-256 / RSA-2048 PKCS#7 Seal", fontsize=7, color=(0.4, 0.4, 0.4))

    # Add signature field widget
    page0 = doc[target_page_idx]
    sig_widget = fitz.Widget()
    sig_widget.field_type = fitz.PDF_WIDGET_TYPE_SIGNATURE
    sig_name = f"Signature_{int(datetime.datetime.now().timestamp())}"
    sig_widget.field_name = sig_name
    sig_widget.rect = fitz.Rect(72, 72, 250, 110)
    page0.add_widget(sig_widget)

    base_bytes = doc.tobytes(garbage=0, deflate=True)
    doc.close()

    # 3. Create signature dictionary object
    doc2 = fitz.open(stream=base_bytes, filetype="pdf")
    w2 = [x for x in doc2[target_page_idx].widgets() if x.field_name == sig_name][0]

    sig_xref = doc2.get_new_xref()
    placeholder_hex = "0" * 8192
    byte_range_placeholder = "/ByteRange [ 1000000000 1000000000 1000000000 1000000000 ]"
    sign_time_pdf = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%SZ")

    sig_dict = f"""<<
  /Type /Sig
  /Filter /Adobe.PPKLite
  /SubFilter /adbe.pkcs7.detached
  {byte_range_placeholder}
  /Contents <{placeholder_hex}>
  /M (D:{sign_time_pdf})
  /Name ({signer_name})
  /Reason ({reason})
  /Location ({location})
>>"""
    doc2.update_object(sig_xref, sig_dict)
    doc2.xref_set_key(w2.xref, "V", f"{sig_xref} 0 R")

    pdf_buffer = bytearray(doc2.tobytes(garbage=0, deflate=True))
    doc2.close()

    # 4. Compute byte ranges
    c_pos = pdf_buffer.find(b"/Contents<")
    if c_pos < 0:
        c_pos = pdf_buffer.find(b"/Contents <")
    if c_pos < 0:
        raise RuntimeError("Signature /Contents placeholder not found in PDF byte stream.")

    c_open_bracket = pdf_buffer.find(b"<", c_pos)
    hex_start = c_open_bracket + 1
    hex_end = pdf_buffer.find(b">", hex_start)
    if hex_end < 0:
        raise RuntimeError("Signature /Contents closing delimiter '>' not found.")

    range1_start = 0
    range1_len = hex_start - 1  # excludes '<'
    range2_start = hex_end + 1  # right after '>'
    range2_len = len(pdf_buffer) - range2_start

    br_match = re.search(rb'/ByteRange\s*\[\s*1000000000\s+1000000000\s+1000000000\s+1000000000\s*\]', pdf_buffer)
    if not br_match:
        raise RuntimeError("Signature /ByteRange placeholder not found in byte stream.")
    match_len = br_match.end() - br_match.start()
    base_str = f"/ByteRange [{range1_start:d} {range1_len:d} {range2_start:d} {range2_len:d}"
    pad_len = match_len - len(base_str) - 1
    new_byte_range = f"{base_str}{' ' * pad_len}]".encode("ascii")
    pdf_buffer[br_match.start() : br_match.end()] = new_byte_range

    # 5. Extract signed byte slices and generate detached PKCS#7 signature
    signed_data = bytes(pdf_buffer[range1_start : range1_start + range1_len] + pdf_buffer[range2_start : range2_start + range2_len])

    builder = pkcs7.PKCS7SignatureBuilder().set_data(signed_data).add_signer(certificate, private_key, hashes.SHA256())
    sig_der = builder.sign(serialization.Encoding.DER, options=[pkcs7.PKCS7Options.DetachedSignature, pkcs7.PKCS7Options.Binary])
    sig_hex = sig_der.hex().upper().encode("ascii")

    if len(sig_hex) > len(placeholder_hex):
        raise RuntimeError(f"Signature size ({len(sig_hex)} hex chars) exceeds placeholder ({len(placeholder_hex)} chars).")

    # Overwrite placeholder hex
    pdf_buffer[hex_start : hex_start + len(sig_hex)] = sig_hex

    # 6. Save atomically
    final_signed_bytes = bytes(pdf_buffer)
    output.write_bytes(final_signed_bytes)
    return output


def _collect_signature_widgets(doc: fitz.Document) -> tuple[list[fitz.Widget], int]:
    """Scan all pages once to collect AcroForm widget count and signature widgets."""
    form_count = 0
    signature_fields: list[fitz.Widget] = []
    if not doc.is_encrypted or not doc.needs_pass:
        for page in doc:
            widgets = list(page.widgets() or ())
            form_count += len(widgets)
            for widget in widgets:
                if widget.field_type == fitz.PDF_WIDGET_TYPE_SIGNATURE:
                    signature_fields.append(widget)
    return signature_fields, form_count


def _verify_signature_widgets(
    doc: fitz.Document,
    source: Path,
    signature_fields: list[fitz.Widget],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Verify cryptographic PKCS#7 / CMS blocks only for discovered AcroForm /Sig fields."""
    signatures_report: list[dict[str, Any]] = []
    issues: list[str] = []
    if not signature_fields:
        return signatures_report, issues

    signed_widgets: list[tuple[fitz.Widget, int, str, int, int, int, int]] = []
    for widget in signature_fields:
        value_kind, value_ref = doc.xref_get_key(widget.xref, "V")
        ref_match = re.fullmatch(r"\s*(\d+)\s+\d+\s+R\s*", value_ref or "") if value_kind == "xref" else None
        if not ref_match:
            continue

        signature_xref = int(ref_match.group(1))
        type_kind, type_value = doc.xref_get_key(signature_xref, "Type")
        if type_kind != "name" or type_value != "/Sig":
            issues.append("A signature field points to an object that is not a /Sig dictionary.")
            continue

        byte_range_kind, byte_range_value = doc.xref_get_key(signature_xref, "ByteRange")
        range_match = (
            re.fullmatch(r"\s*\[\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*\]\s*", byte_range_value or "")
            if byte_range_kind == "array" else None
        )
        signature_object = doc.xref_object(signature_xref, compressed=False)
        contents_match = re.search(r"/Contents\s*<([0-9A-Fa-f\s]+)>", signature_object)
        if not range_match or not contents_match:
            issues.append("A /Sig field has no parseable ByteRange or hexadecimal Contents value.")
            continue

        r0, r1, r2, r3 = (int(value) for value in range_match.groups())
        raw_hex = re.sub(r"\s+", "", contents_match.group(1))
        signed_widgets.append((widget, signature_xref, raw_hex, r0, r1, r2, r3))

    if not signed_widgets:
        return signatures_report, issues

    pdf_bytes = source.read_bytes()
    total_len = len(pdf_bytes)
    for widget, _signature_xref, raw_hex, r0, r1, r2, r3 in signed_widgets:
        range_is_valid = (
            r0 == 0 and r1 > 0 and r2 > r1 and r3 >= 0
            and r2 + r3 <= total_len and r2 <= total_len
        )
        if range_is_valid:
            excluded = pdf_bytes[r1:r2].strip()
            range_contents = re.fullmatch(rb"<([0-9A-Fa-f\s]+)>", excluded)
            range_is_valid = bool(
                range_contents
                and re.sub(rb"\s+", b"", range_contents.group(1)).decode("ascii").upper() == raw_hex.upper()
            )
        if not range_is_valid:
            issues.append("A /Sig field has a corrupt or out-of-bounds ByteRange and was excluded.")
            continue

        sig_info: dict[str, Any] = {
            "index": len(signatures_report) + 1,
            "field_name": widget.field_name or "Signature field",
            "status": "UNKNOWN",
            "byte_range": [r0, r1, r2, r3],
            "tamper_detected": False,
            "certificate": {},
        }
        signed_content = pdf_bytes[r0:r0 + r1] + pdf_bytes[r2:r2 + r3]
        actual_digest = hashlib.sha256(signed_content).digest()

        try:
            padded_der = bytes.fromhex(raw_hex)
            content_info, remainder = decoder.decode(padded_der, asn1Spec=rfc2315.ContentInfo())
            exact_der = padded_der[: len(padded_der) - len(remainder)]
            certs = pkcs7.load_der_pkcs7_certificates(exact_der)
            if not certs:
                sig_info["status"] = "INVALID"
                sig_info["error"] = "No embedded X.509 certificate found in PKCS#7 block."
                signatures_report.append(sig_info)
                continue

            cert = certs[0]
            sig_info["certificate"] = {
                "subject": cert.subject.rfc4514_string(),
                "issuer": cert.issuer.rfc4514_string(),
                "serial_number": str(cert.serial_number),
                "not_before": cert.not_valid_before_utc.isoformat(),
                "not_after": cert.not_valid_after_utc.isoformat(),
                "self_signed": cert.subject == cert.issuer,
            }
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            if now_utc < cert.not_valid_before_utc:
                sig_info["status"] = "CERTIFICATE_NOT_YET_VALID"
            elif now_utc > cert.not_valid_after_utc:
                sig_info["status"] = "CERTIFICATE_EXPIRED"

            signed_data_obj, _ = decoder.decode(bytes(content_info["content"]), asn1Spec=rfc2315.SignedData())
            signer_info = signed_data_obj["signerInfos"][0]
            auth_attrs = signer_info["authenticatedAttributes"]
            claimed_digest = None
            for attr in auth_attrs:
                if str(attr["type"]) == "1.2.840.113549.1.9.4":
                    value, _ = decoder.decode(bytes(attr["values"][0]))
                    claimed_digest = bytes(value)
                    break

            if claimed_digest != actual_digest:
                sig_info["status"] = "TAMPERED"
                sig_info["tamper_detected"] = True
                sig_info["error"] = "Signed document byte stream was altered after signature generation."
            else:
                raw_attrs = bytes(encoder.encode(auth_attrs))
                attrs_for_sig = b"\x31" + raw_attrs[1:]
                enc_sig = bytes(signer_info["encryptedDigest"])
                cert.public_key().verify(enc_sig, attrs_for_sig, padding.PKCS1v15(), hashes.SHA256())
                if sig_info["status"] == "UNKNOWN":
                    sig_info["status"] = "VALID"
                    sig_info["intact"] = True
        except Exception:
            sig_info["status"] = "INVALID"
            sig_info["error"] = "The PKCS#7 signature could not be cryptographically verified."
        signatures_report.append(sig_info)

    return signatures_report, issues


def verify_pdf_signatures(source: Path, password: str = "") -> dict[str, Any]:
    """Verify only signature dictionaries reachable from real AcroForm /Sig fields.

    Raw-byte matches are not evidence of a signature: PDF comments, streams, or
    ordinary text can contain arbitrary /ByteRange and /Contents tokens.
    """
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    signatures_report: list[dict[str, Any]] = []
    issues: list[str] = []
    doc = None
    try:
        doc = fitz.open(str(source))
        if doc.needs_pass and (not password or not doc.authenticate(password)):
            issues.append("The encrypted PDF must be unlocked before its signature fields can be inspected.")
        else:
            signature_fields, _ = _collect_signature_widgets(doc)
            signatures_report, widget_issues = _verify_signature_widgets(doc, source, signature_fields)
            issues.extend(widget_issues)
    except Exception:
        issues.append("PDF structure could not be fully parsed during signature discovery.")
    finally:
        if doc is not None:
            doc.close()

    all_valid = all(s.get("status") == "VALID" for s in signatures_report)
    any_tampered = any(s.get("tamper_detected") for s in signatures_report)

    if not signatures_report:
        overall_status = "NO_SIGNATURES" if not issues else "UNPARSEABLE"
    else:
        overall_status = "VALID" if all_valid else ("TAMPERED" if any_tampered else "INVALID")

    return {
        "is_signed": bool(signatures_report),
        "signature_count": len(signatures_report),
        "overall_status": overall_status,
        "signatures": signatures_report,
        "issues": issues,
    }


# ==============================================================================
# 3. PDF SECURITY & SANITIZATION ENGINE
# ==============================================================================

def protect_pdf(
    source: Path,
    output: Path,
    user_password: str = "",
    owner_password: str = "",
    permissions: dict[str, bool] | None = None
) -> Path:
    """Applies modern AES-256 encryption and configurable user/owner permission constraints."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    clean_user_pw = (user_password or "").strip()
    clean_owner_pw = (owner_password or "").strip()

    if not clean_user_pw and not clean_owner_pw:
        raise ValueError("A non-empty password is required to encrypt this PDF.")

    doc = fitz.open(str(source))
    try:
        if doc.is_encrypted or doc.needs_pass:
            raise ValueError("This document is already password-protected. Please unlock it before applying new protection.")

        perms_cfg = permissions or {}
        # Start with base accessibility permitted
        perm_mask = fitz.PDF_PERM_ACCESSIBILITY

        if perms_cfg.get("allow_printing", True):
            perm_mask |= (fitz.PDF_PERM_PRINT | fitz.PDF_PERM_PRINT_HQ)
        if perms_cfg.get("allow_copying", True):
            perm_mask |= fitz.PDF_PERM_COPY
        if perms_cfg.get("allow_modifying", False):
            perm_mask |= fitz.PDF_PERM_MODIFY
        if perms_cfg.get("allow_annotating", False):
            perm_mask |= fitz.PDF_PERM_ANNOTATE
        if perms_cfg.get("allow_form_filling", True):
            perm_mask |= fitz.PDF_PERM_FORM

        out_bytes = doc.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw=clean_user_pw,
            owner_pw=clean_owner_pw or clean_user_pw,
            permissions=perm_mask,
            deflate=True
        )
    finally:
        doc.close()

    output.write_bytes(out_bytes)

    # Post-generation verification: ensure output is truly encrypted and valid
    verify_doc = fitz.open(str(output))
    try:
        if not verify_doc.is_encrypted and not verify_doc.needs_pass:
            raise ValueError("Document protection verification failed: output file is not encrypted.")
    finally:
        verify_doc.close()

    return output


def unlock_pdf(source: Path, output: Path, password: str) -> Path:
    """Authenticates against a protected PDF using the supplied password and saves an unencrypted copy."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    clean_pw = (password or "").strip()
    if not clean_pw:
        raise ValueError("Please provide the password to unlock this protected PDF.")

    doc = fitz.open(str(source))
    try:
        if not doc.is_encrypted and not doc.needs_pass:
            raise ValueError("The provided document is not password-protected.")

        auth_status = doc.authenticate(clean_pw)
        if auth_status == 0:
            raise ValueError("Incorrect password provided for document unlock.")

        out_bytes = doc.tobytes(encryption=fitz.PDF_ENCRYPT_NONE, garbage=4, clean=True, deflate=True)
    finally:
        doc.close()

    output.write_bytes(out_bytes)

    # Post-generation verification: ensure output is truly decrypted, readable, and structurally sound
    verify_doc = fitz.open(str(output))
    try:
        if verify_doc.is_encrypted or verify_doc.needs_pass:
            raise ValueError("Document unlock verification failed: output file remains encrypted.")
        if len(verify_doc) > 0:
            _ = verify_doc[0].get_text()
    finally:
        verify_doc.close()

    return output


def inspect_pdf_security(source: Path, password: str = "") -> dict[str, Any]:
    """Performs a comprehensive security inspection of encryption, permissions, active content, and attachments."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    doc = fitz.open(str(source))
    try:
        is_encrypted = doc.is_encrypted
        if is_encrypted and password:
            auth_level = doc.authenticate(password)
            locked = auth_level == 0
        else:
            locked = bool(doc.needs_pass)
        # Capture permissions before any subsequent doc.needs_pass access, which resets MuPDF owner perms.
        perms = doc.permissions

        # Single pass over pages to count form widgets and collect signature fields.
        signature_fields, form_count = ([], 0) if locked else _collect_signature_widgets(doc)

        # Check attachments (safe against locked encrypted PDFs)
        try:
            emb_count = 0 if locked else (doc.embfile_count() if hasattr(doc, "embfile_count") else 0)
            emb_names = [] if locked else (doc.embfile_names() if hasattr(doc, "embfile_names") else [])
        except Exception:
            emb_count, emb_names = 0, []

        # Verify discovered signature widgets without re-opening the PDF on disk.
        signatures_report, _sig_issues = (
            _verify_signature_widgets(doc, source, signature_fields)
            if (signature_fields and not locked) else ([], [])
        )
        sig_obj_count = 0
        if not signature_fields and not locked:
            # Bound xref scan so multi-thousand-object LaTeX/scanned PDFs inspect in <150ms.
            max_xref_scan = min(doc.xref_length(), 2000)
            for xref in range(1, max_xref_scan):
                try:
                    if doc.xref_is_stream(xref):
                        continue
                    t_kind, t_val = doc.xref_get_key(xref, "Type")
                    ft_kind, ft_val = doc.xref_get_key(xref, "FT")
                    if (t_kind == "name" and t_val == "/Sig") or (ft_kind == "name" and ft_val == "/Sig"):
                        sig_obj_count += 1
                except Exception:
                    continue
        detected_sig_count = max(len(signatures_report), len(signature_fields), sig_obj_count)
        sig_ver = {
            "is_signed": detected_sig_count > 0,
            "signature_count": detected_sig_count,
        }

        # Check JavaScript / active content cleanly via Catalog without expensive full-file scans
        js_detected = False
        try:
            cat_xref = doc.pdf_catalog()
            cat_str = doc.xref_object(cat_xref)
            if "/JavaScript" in cat_str or "/JS" in cat_str or "/AA" in cat_str or "/OpenAction" in cat_str:
                js_detected = True
            else:
                names_kind, names_val = doc.xref_get_key(cat_xref, "Names")
                if names_kind == "xref":
                    ref_m = re.match(r"\s*(\d+)\s+\d+\s+R", names_val or "")
                    if ref_m:
                        names_obj = doc.xref_object(int(ref_m.group(1)))
                        if "/JavaScript" in names_obj or "/JS" in names_obj:
                            js_detected = True
        except Exception:
            pass

        # Check metadata
        meta = doc.metadata or {}
        has_metadata = any(bool(v) for k, v in meta.items() if k not in ("format", "encryption"))

        # Permissions report (captured right after authenticate)
        permissions_report = {
            "print": bool(perms & fitz.PDF_PERM_PRINT),
            "can_print": bool(perms & fitz.PDF_PERM_PRINT),
            "modify": bool(perms & fitz.PDF_PERM_MODIFY),
            "can_modify": bool(perms & fitz.PDF_PERM_MODIFY),
            "copy": bool(perms & fitz.PDF_PERM_COPY),
            "can_copy": bool(perms & fitz.PDF_PERM_COPY),
            "annotate": bool(perms & fitz.PDF_PERM_ANNOTATE),
            "can_annotate": bool(perms & fitz.PDF_PERM_ANNOTATE),
            "forms": bool(perms & fitz.PDF_PERM_FORM),
            "can_fill_forms": bool(perms & fitz.PDF_PERM_FORM),
            "accessibility": bool(perms & fitz.PDF_PERM_ACCESSIBILITY)
        }

        enc_type = None
        if is_encrypted:
            raw_enc = str(meta.get("encryption", ""))
            if "256" in raw_enc or "AES" in raw_enc:
                enc_type = "AES-256"
            elif raw_enc:
                enc_type = raw_enc
            else:
                enc_type = "AES-256"

        return {
            "is_encrypted": is_encrypted,
            "encryption_type": enc_type,
            "page_count": len(doc),
            "open_password_required": doc.needs_pass,
            "permissions": permissions_report,
            "has_javascript": js_detected,
            "attachment_count": emb_count,
            "attachments": emb_names,
            "form_field_count": form_count,
            "is_digitally_signed": sig_ver.get("is_signed", False),
            "digital_signature_count": sig_ver.get("signature_count", 0),
            "has_metadata": has_metadata,
            "metadata_summary": {k: v for k, v in meta.items() if v and k != "encryption"}
        }
    finally:
        doc.close()


def sanitize_pdf(
    source: Path,
    output: Path,
    targets: dict[str, bool] | None = None,
    *,
    report: dict[str, Any] | None = None,
) -> Path:
    """Removes private metadata, active JavaScript, embedded file attachments, and user comments."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    cfg = targets or {
        "remove_metadata": True,
        "remove_attachments": True,
        "remove_javascript": True,
        "remove_annotations": True
    }

    doc = fitz.open(str(source))
    try:
        current_report = {
            "metadata_keys_removed": [],
            "attachments_removed": 0,
            "annotations_removed": 0,
            "javascript_actions_neutralized": False,
            "javascript_detected_before": False,
            "javascript_actions_detected": 0,
        }
        # 1. Sanitize Metadata
        if cfg.get("remove_metadata", True):
            current_report["metadata_keys_removed"] = sorted(
                key for key, value in (doc.metadata or {}).items()
                if key not in ("format", "encryption") and bool(value)
            )
            doc.set_metadata({})
            if hasattr(doc, "set_xml_metadata"):
                doc.set_xml_metadata("")

        # 2. Sanitize Attachments
        if cfg.get("remove_attachments", True) and hasattr(doc, "embfile_names"):
            attachment_names = list(doc.embfile_names())
            current_report["attachments_removed"] = len(attachment_names)
            for name in attachment_names:
                doc.embfile_del(name)

        # 3. Remove active JavaScript/action entries from every indirect object.
        # This includes catalog-level actions, field/page actions, name-tree
        # entries and referenced JavaScript action dictionaries.
        if cfg.get("remove_javascript", True):
            javascript_action_count = 0
            javascript_markers = re.compile(r"/(?:JS|JavaScript)\b|/S\s*/JavaScript\b")
            for xref in range(1, doc.xref_length()):
                try:
                    if doc.xref_is_stream(xref):
                        continue
                    keys = set(doc.xref_get_keys(xref))
                except Exception:
                    continue
                if not keys:
                    continue
                try:
                    subtype_kind, subtype_value = doc.xref_get_key(xref, "S")
                except Exception:
                    subtype_kind, subtype_value = "", ""
                if subtype_kind == "name" and subtype_value == "/JavaScript":
                    javascript_action_count += 1
                    doc.update_object(xref, "null")
                    continue

                for action_key in ("JS", "JavaScript"):
                    if action_key in keys:
                        javascript_action_count += 1
                        doc.xref_set_key(xref, action_key, "null")

                for action_key in ("AA", "OpenAction", "A"):
                    if action_key not in keys:
                        continue
                    try:
                        action_kind, action_value = doc.xref_get_key(xref, action_key)
                    except Exception:
                        action_kind, action_value = "", ""
                    if javascript_markers.search(action_value or ""):
                        javascript_action_count += 1
                    # Additional/open actions are removed wholesale. A normal
                    # primary action is removed only when it is JavaScript.
                    if action_key in {"AA", "OpenAction"} or javascript_markers.search(action_value or ""):
                        doc.xref_set_key(xref, action_key, "null")

            current_report["javascript_actions_detected"] = javascript_action_count
            current_report["javascript_detected_before"] = javascript_action_count > 0
            current_report["javascript_actions_neutralized"] = True
            doc.xref_set_key(doc.pdf_catalog(), "Names", "null")

        # 4. Sanitize User Annotations / Comments
        if cfg.get("remove_annotations", True):
            for page in doc:
                annotations = list(page.annots())
                current_report["annotations_removed"] += len(annotations)
                for annot in annotations:
                    page.delete_annot(annot)

        out_bytes = _serialize_pdf_bytes(doc)
        if report is not None:
            report.clear()
            report.update(current_report)
    finally:
        doc.close()

    output.write_bytes(out_bytes)
    return output


def apply_hardened_redaction(
    source: Path,
    output: Path,
    redactions: list[dict[str, Any]],
    *,
    require_match: bool = False,
) -> Path:
    """Applies irreversible visual and stream redaction, permanently destroying character glyphs and vectors."""
    if not source.exists():
        raise ValueError(f"File '{source.name}' does not exist.")

    doc = fitz.open(str(source))
    matched_count = 0
    requested_text = False
    try:
        for item in redactions:
            raw_page = item.get("page", 0)
            if isinstance(raw_page, str) and raw_page.strip().lower() == "all":
                target_pages = range(len(doc))
            else:
                page_idx = int(raw_page)
                if page_idx < 0 or page_idx >= len(doc):
                    continue
                target_pages = (page_idx,)

            rect_coords = item.get("rect")
            text_target = item.get("text") or item.get("word")
            if text_target:
                requested_text = True

            for page_idx in target_pages:
                page = doc[page_idx]
                rects_to_redact: list[fitz.Rect] = []
                if rect_coords:
                    rects_to_redact.append(fitz.Rect(rect_coords))
                elif text_target:
                    clean_target = " ".join(str(text_target).split())
                    found_rects = page.search_for(str(text_target))
                    if not found_rects and clean_target and clean_target != str(text_target):
                        found_rects = page.search_for(clean_target)
                    rects_to_redact.extend(found_rects)

                for r in rects_to_redact:
                    page.add_redact_annot(r, fill=(0, 0, 0))
                    matched_count += 1

                if rects_to_redact:
                    page.apply_redactions()

        if require_match and requested_text and matched_count == 0:
            raise ValueError("The specified keyword or phrase was not found in this PDF, so no redaction was made.")

        out_bytes = _serialize_pdf_bytes(doc)
    finally:
        doc.close()

    output.write_bytes(out_bytes)
    return output
