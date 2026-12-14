"""
Catalog upload parser (.pdf, .txt, .md, .csv).

Async-friendly: heavy parsing runs in a worker thread. Output text is cleaned of control
characters / broken whitespace and hard-capped at MAX_CHARS characters.
"""
from __future__ import annotations

import asyncio
import base64
import codecs
import csv
import io
import logging
import os
import re
from typing import Any, Dict, List, Tuple

import httpx
from pypdf import PdfReader

from backend.config import settings

logger = logging.getLogger("voxera.catalog_parser")

MAX_CHARS = 500_000  # generous safety ceiling; no 6k/12k truncation for knowledge docs
PREVIEW_CHARS = 400
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 80
SUPPORTED_EXTENSIONS = {".pdf", ".txt", ".md", ".csv"}

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200d\u2060\ufeff\u00ad]")
_FILENAME_BAD_RE = re.compile(r"[\x00-\x1f\x7f<>:\"|?*\\/]")


class CatalogParseError(ValueError):
    """Raised for unsupported / unreadable uploads. `status_code` maps to the HTTP response."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def clean_text(raw: str) -> str:
    """Strip control chars, normalise newlines, collapse broken whitespace."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = _CONTROL_RE.sub("", text)
    text = "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _safe_filename(filename: str) -> str:
    base = os.path.basename((filename or "").replace("\\", "/")) or "upload"
    base = _FILENAME_BAD_RE.sub("", base).strip() or "upload"
    return base[:120]


def _decode(data: bytes) -> str:
    if not data:
        return ""
    sample = data[:4096]
    if sample.count(b"\x00") > len(sample) * 0.05 and not data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        raise CatalogParseError("File looks binary, not text.", 415)
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    for encoding in ("utf-8", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _csv_to_text(text: str) -> str:
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    lines = []
    total = 0
    try:
        for idx, row in enumerate(csv.reader(io.StringIO(text), dialect)):
            cells = [c.strip() for c in row]
            if not any(cells):
                continue
            line = " | ".join(cells)
            lines.append(line)
            total += len(line) + 1
            if total > MAX_CHARS or idx > 20_000:
                break
    except csv.Error:
        return text
    return "\n".join(lines)


def _pdf_to_text(data: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:  # noqa: BLE001
                raise CatalogParseError("PDF is password protected.", 400) from exc
        parts = []
        total = 0
        for idx, page in enumerate(reader.pages):
            if idx >= MAX_PDF_PAGES:
                break
            try:
                page_text = page.extract_text() or ""
            except Exception:  # noqa: BLE001
                continue
            parts.append(page_text)
            total += len(page_text)
            if total >= MAX_CHARS:
                break
        return "\n\n".join(parts)
    except CatalogParseError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("PDF parse failed: %s", exc)
        raise CatalogParseError("Could not read this PDF file.", 400) from exc


async def _vision_fallback_pdf(filename: str, data: bytes) -> str:
    """Cloud multimodal vision OCR fallback for scanned/image-only PDFs when pypdf yields empty text."""
    if not settings.has_gemini:
        return ""
    b64 = base64.b64encode(data).decode("ascii")
    payload = {
        "contents": [{
            "parts": [
                {
                    "text": (
                        "Extract all readable text, catalog items, prices, variants, service slots, "
                        "and policy/FAQ rules verbatim from this PDF document. Output ONLY the extracted text."
                    )
                },
                {"inline_data": {"mime_type": "application/pdf", "data": b64}},
            ]
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 8192},
    }
    models = ("gemini-2.5-flash-lite", "gemini-2.5-flash")
    async with httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=5.0)) as client:
        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={settings.GEMINI_API_KEY}"
            try:
                resp = await client.post(url, json=payload)
                if resp.status_code != 200:
                    logger.warning("PDF vision fallback (%s) failed with status %s", model, resp.status_code)
                    continue
                body = resp.json()
                candidates = body.get("candidates") or []
                if not candidates:
                    continue
                parts = (candidates[0].get("content") or {}).get("parts") or []
                extracted = "\n".join(str(p.get("text") or "") for p in parts if p.get("text"))
                cleaned = clean_text(extracted)
                if cleaned:
                    logger.info("PDF vision fallback (%s) extracted %d chars from %s", model, len(cleaned), filename)
                    return cleaned
            except Exception as exc:  # noqa: BLE001
                logger.warning("PDF vision fallback (%s) error for %s: %s", model, filename, exc)
    return ""


def _parse_sync(filename: str, data: bytes) -> Dict[str, Any]:
    safe_name = _safe_filename(filename)
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise CatalogParseError(
            f"Unsupported file type '{ext or 'unknown'}'. Upload .pdf, .txt, .md or .csv.", 415
        )
    if not data:
        raise CatalogParseError("Uploaded file is empty.", 400)
    if len(data) > MAX_UPLOAD_BYTES:
        raise CatalogParseError("File is too large (max 10 MB).", 413)

    if ext == ".pdf":
        raw_text = _pdf_to_text(data)
    elif ext == ".csv":
        raw_text = _csv_to_text(_decode(data))
    else:
        raw_text = _decode(data)

    text = clean_text(raw_text)
    if not text and ext != ".pdf":
        raise CatalogParseError("No readable text found (scanned or image-only file?).", 422)

    truncated = len(text) > MAX_CHARS
    if truncated:
        text = text[:MAX_CHARS].rstrip()

    return {
        "filename": safe_name,
        "ext": ext,
        "size_kb": round(len(data) / 1024, 1),
        "extracted_text": text,
        "preview": text[:PREVIEW_CHARS],
        "char_count": len(text),
        "truncated": truncated,
        "vision_fallback": False,
    }


async def parse_catalog_file(filename: str, data: bytes) -> Dict[str, Any]:
    """Parse uploaded bytes. Uses cloud multimodal vision fallback ONLY when pypdf extracts empty text."""
    result = await asyncio.to_thread(_parse_sync, filename, data)
    ext = result.pop("ext", "")
    if not result["extracted_text"] and ext == ".pdf":
        vision_text = await _vision_fallback_pdf(result["filename"], data)
        if not vision_text:
            raise CatalogParseError("No readable text found (scanned or image-only file?).", 422)
        truncated = len(vision_text) > MAX_CHARS
        if truncated:
            vision_text = vision_text[:MAX_CHARS].rstrip()
        result["extracted_text"] = vision_text
        result["preview"] = vision_text[:PREVIEW_CHARS]
        result["char_count"] = len(vision_text)
        result["truncated"] = truncated
        result["vision_fallback"] = True
    return result


async def parse_multiple_catalog_files(files: List[Tuple[str, bytes]]) -> List[Dict[str, Any]]:
    """Parse multiple uploaded files concurrently."""
    return list(await asyncio.gather(*(parse_catalog_file(name, data) for name, data in files)))
