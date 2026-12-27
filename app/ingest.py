"""Stores a manual PDF and its catalog row.

Why: a stored file is what every later fetch for that brand and model receives.
How: a scraped file is stored once; a second file for the same brand, model and type is skipped so
repeat scrapes cost nothing. A file uploaded by staff sets `replace_existing`, which overwrites the
stored row instead: staff use it to correct a manual the scraper got wrong.
"""

import gzip
import hashlib
import io
import time
from dataclasses import dataclass
from typing import Optional, Tuple

import requests
from langdetect import detect, DetectorFactory

# Switched from pdfminer due to >20 second performance difference https://github.com/microsoft/markitdown/issues/1276
from pypdf import PdfReader 

from . import db
from .storage import paths_for, publish_bytes
from .logging_config import get_logger
from .exceptions import PDFProcessingError, NetworkTimeoutError

DetectorFactory.seed = 0
logger = get_logger("ingest")


@dataclass
class IngestResult:
    id: Optional[int]
    sha256: str
    pages: int
    size_bytes: int
    english_present: bool
    # Hash of the file this upload replaced. None when nothing was stored or the bytes were the same.
    previous_sha256: Optional[str] = None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path) -> Optional[str]:
    """Hash of the file at `path`, or None when it is missing or cannot be read."""
    try:
        with open(path, "rb") as handle:
            return _sha256_bytes(handle.read())
    except OSError:
        return None


def readable_page_count(pdf_bytes: bytes) -> int:
    """Pages in a PDF whose every page opens, or 0 when the file is cut off or damaged.

    Opening means the page list reads and each page's declared content can be loaded. A page with
    no content at all is a blank page and is fine. A page that names content which is missing or
    cannot be loaded is damage: the page tree of a cut-off file often still reads.
    """
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages = len(reader.pages)
        for page in reader.pages:
            if "/Contents" not in page:
                continue
            contents = page.get_contents()
            if contents is None:
                return 0
            contents.get_data()
        return pages
    except Exception:
        return 0


def _store_files(pdf_path, text_path, pdf_bytes: bytes, sha: str, text: str) -> None:
    """Puts the PDF and its extracted text on disk, whole or not at all.

    Invariant: a file at a hash-named path holds exactly the bytes of that hash. A file there with
    other contents is the remains of an interrupted write, so it is rewritten instead of trusted.
    """
    if file_sha256(pdf_path) != sha:
        publish_bytes(pdf_path, pdf_bytes)
    if file_sha256(pdf_path) != sha:
        raise PDFProcessingError(f"Stored PDF at {pdf_path} does not match its hash")
    if text:
        publish_bytes(text_path, gzip.compress(text.encode("utf-8")))


def _extract_text_and_pages(pdf_bytes: bytes) -> Tuple[str, int]:
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages = len(reader.pages)
        text = ""
        for page in reader.pages:
            text += page.extract_text() or ""
            if len(text) > 10000:  # Limit text extraction to first ~10k chars for speed
                break
    except Exception:
        text = ""
        pages = 0
    return text, pages


def _english_present(text: str) -> bool:
    snippet = text[:10000] if text else ""
    if not snippet.strip():
        return False
    try:
        lang = detect(snippet)
        return lang == "en"
    except Exception:
        return False

# Added to distinguish between ingesting from a web url and from disk as they are different workflows.
def ingest_from_local_path(brand: str, model_number: str, doc_type: str, title: str, source_url: str, file_url: str, local_path: str, equipment_category: str = "appliance", equipment_type: str = "unknown", replace_existing: bool = False) -> IngestResult:
    # Security boundary: replacing and the staff marker go together. The marker decides which file a
    # model is served, so nothing but the authenticated upload path may store it, and a replacement
    # is always recorded as a staff choice.
    if replace_existing != (source_url == db.STAFF_UPLOAD_SOURCE):
        raise ValueError("replace_existing and the staff upload source must be used together")

    # Check if we already have this document (by brand, model, doc_type)
    existing = db.get_db().execute("SELECT id, file_sha256, pages, size_bytes, english_present FROM documents WHERE brand = ? AND model_number = ? AND doc_type = ?", (brand.lower(), model_number, doc_type)).fetchone()
    # Business rule: a scraped file never overwrites a stored one. Only a staff upload
    # (replace_existing) goes on to replace it.
    if existing and not replace_existing:
        logger.info(f"Skipping duplicate document: {brand} {model_number} {doc_type}")
        return IngestResult(id=existing[0], sha256=existing[1], pages=existing[2], size_bytes=existing[3], english_present=bool(existing[4]))
    
    logger.info(f"Ingesting PDF from local path: {local_path}")
    with open(local_path, 'rb') as f:
        pdf_bytes = f.read()
    
    size_bytes = len(pdf_bytes)
    sha = _sha256_bytes(pdf_bytes)
    
    text, pages = _extract_text_and_pages(pdf_bytes)
    english = _english_present(text)

    pdf_path, text_path = paths_for(brand, model_number, doc_type, sha, equipment_category)
    _store_files(pdf_path, text_path, pdf_bytes, sha, text)

    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    doc = {
        "brand": brand.lower(),
        "model_number": model_number,
        "doc_type": doc_type,
        "equipment_category": equipment_category,
        "equipment_type": equipment_type,
        "title": title,
        "language": "en" if english else None,
        "published_at": None,
        "source_url": source_url,
        "file_url": file_url,
        "file_sha256": sha,
        "size_bytes": size_bytes,
        "pages": pages,
        "ocr_applied": 0,
        "english_present": 1 if english else 0,
        "status": "ok",
        "http_status": 200,
        "local_path": str(pdf_path),
        "text_path": str(text_path),
        "text": text,
        "ingested_at": now,
        "last_seen_at": now,
    }

    if replace_existing:
        doc_id, previous = db.replace_or_insert_document(doc)
        previous_sha256 = None
        if previous is not None and previous["file_sha256"] != sha:
            previous_sha256 = previous["file_sha256"]
            logger.info(
                f"Replaced stored document {doc_id} for {brand} {model_number} {doc_type}: "
                f"was sha256 {previous['file_sha256']} from {previous['source_url']}, now sha256 {sha}"
            )
        return IngestResult(id=doc_id, sha256=sha, pages=pages, size_bytes=size_bytes, english_present=english, previous_sha256=previous_sha256)

    doc_id = db.insert_or_ignore_document(doc)
    return IngestResult(id=doc_id, sha256=sha, pages=pages, size_bytes=size_bytes, english_present=english)


def ingest_from_url(brand: str, model_number: str, doc_type: str, title: str, source_url: str, file_url: str, equipment_category: str = "appliance", equipment_type: str = "unknown") -> IngestResult:
    # Security boundary: a fetched file is never a staff choice (see ingest_from_local_path).
    if source_url == db.STAFF_UPLOAD_SOURCE:
        raise ValueError("the staff upload source is reserved for staff uploads")

    # Check if we already have this document (by brand, model, doc_type)
    existing = db.get_db().execute("SELECT id, file_sha256, pages, size_bytes, english_present FROM documents WHERE brand = ? AND model_number = ? AND doc_type = ?", (brand.lower(), model_number, doc_type)).fetchone()
    if existing:
        logger.info(f"Skipping duplicate document: {brand} {model_number} {doc_type}")
        return IngestResult(id=existing[0], sha256=existing[1], pages=existing[2], size_bytes=existing[3], english_present=bool(existing[4]))
    
    logger.info(f"Downloading PDF: {file_url}")
    http_status = 200  # Default for local files
    if file_url.startswith('/'):
        with open(file_url, 'rb') as f:
            pdf_bytes = f.read()
    else:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/pdf,*/*',
            'Accept-Language': 'en-US,en;q=0.9',
            'Referer': source_url,
        }
        resp = requests.get(file_url, headers=headers, timeout=20, stream=True)  # Increased timeout and stream
        resp.raise_for_status()
        http_status = resp.status_code
        pdf_bytes = resp.content
    size_bytes = len(pdf_bytes)
    sha = _sha256_bytes(pdf_bytes)
    

    text, pages = _extract_text_and_pages(pdf_bytes)
    english = _english_present(text)

    pdf_path, text_path = paths_for(brand, model_number, doc_type, sha, equipment_category)
    _store_files(pdf_path, text_path, pdf_bytes, sha, text)

    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    doc = {
        "brand": brand.lower(),
        "model_number": model_number,
        "doc_type": doc_type,
        "equipment_category": equipment_category,
        "equipment_type": equipment_type,
        "title": title,
        "language": "en" if english else None,
        "published_at": None,
        "source_url": source_url,
        "file_url": file_url,
        "file_sha256": sha,
        "size_bytes": size_bytes,
        "pages": pages,
        "ocr_applied": 0,
        "english_present": 1 if english else 0,
        "status": "ok",
        "http_status": http_status,
        "local_path": str(pdf_path),
        "text_path": str(text_path),
        "text": text,
        "ingested_at": now,
        "last_seen_at": now,
    }

    doc_id = db.insert_or_ignore_document(doc)
    return IngestResult(id=doc_id, sha256=sha, pages=pages, size_bytes=size_bytes, english_present=english)
