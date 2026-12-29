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
import zlib
from copy import copy
from dataclasses import dataclass
from typing import NamedTuple, Optional, Tuple

import requests
from langdetect import detect, DetectorFactory

# Switched from pdfminer due to >20 second performance difference https://github.com/microsoft/markitdown/issues/1276
from pypdf import PdfReader
from pypdf.filters import decode_stream_data
from pypdf.generic import ArrayObject, ContentStream, NameObject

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
    # Previous owner hash, only when the owner bytes changed.
    previous_sha256: Optional[str] = None
    staff_write: Optional[db.StaffWrite] = None


class ValidatedUpload(NamedTuple):
    sha256: str
    pages: int


class StagedUploadMismatch(PDFProcessingError):
    """The temporary copy differs from the request validated by the upload endpoint."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path) -> Optional[str]:
    """Hash of the file at `path`, or None when it is missing or cannot be read."""
    try:
        with open(path, "rb") as handle:
            return _sha256_bytes(handle.read())
    except OSError:
        return None


def _check_flate(data: bytes) -> None:
    """Check compressed page data before pypdf can silently recover partial or empty output."""
    try:
        zlib.decompress(data)
    except zlib.error:
        # Some Bosch pages omit the last two bytes of the zlib checksum. Require a complete
        # DEFLATE payload and verify the header and the surviving checksum bytes on retry.
        raw = zlib.decompressobj(-zlib.MAX_WBITS)
        decoded = raw.decompress(data[2:])
        if not raw.eof or len(raw.unused_data) != 2:
            raise
        zlib.decompress(data + zlib.adler32(decoded).to_bytes(4, "big")[2:])


def _check_stream(stream) -> None:
    if "/Filter" not in stream:
        return
    filters = stream["/Filter"]
    if not isinstance(filters, ArrayObject):
        filters = [filters]
    for index, name in enumerate(filters):
        if name.get_object() in ("/FlateDecode", "/Fl"):
            # Read the encoded data, applying only filters preceding this compression step.
            if index:
                prefix = copy(stream)
                prefix[NameObject("/Filter")] = ArrayObject(filters[:index])
                _check_flate(decode_stream_data(prefix))
            else:
                _check_flate(stream._data)


def _check_pages(node, reader: PdfReader) -> int:
    # pypdf's flattened page list silently skips unresolved children. Walk the actual tree
    # and check every subtree, including when an encrypted PDF reports its declared count.
    if node["/Type"] == "/Pages":
        count = sum(_check_pages(child.get_object(), reader) for child in node["/Kids"])
        if count != node["/Count"]:
            raise ValueError("Incorrect PDF page count")
        return count
    if node["/Type"] != "/Page":
        raise ValueError("Invalid PDF page")
    if "/Contents" in node:
        contents = node["/Contents"]
        streams = contents if isinstance(contents, ArrayObject) else [contents]
        for stream in streams:
            _check_stream(stream.get_object())
        # Operations are parsed lazily. A single instruction can span several streams.
        _ = ContentStream(contents, reader).operations
    return 1


def readable_page_count(pdf_bytes: bytes) -> int:
    """Count structurally readable pages, including blank pages. Text extraction is optional."""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        return _check_pages(reader.root_object["/Pages"], reader)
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
def ingest_from_local_path(
    brand: str, model_number: str, doc_type: str, title: str, source_url: str, file_url: str,
    local_path: str, equipment_category: str = "appliance", equipment_type: str = "unknown",
    replace_existing: bool = False, *, validated_upload: Optional[ValidatedUpload] = None,
) -> IngestResult:
    # Only the authenticated upload path can make a new staff selection.
    if replace_existing != (source_url == db.STAFF_UPLOAD_SOURCE):
        raise ValueError("replace_existing and the staff upload source must be used together")
    if replace_existing and doc_type != "owner":
        raise ValueError("Staff uploads replace owner manuals only")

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
    if replace_existing:
        if validated_upload is None:
            validated_upload = ValidatedUpload(sha, readable_page_count(pdf_bytes))
        if sha != validated_upload.sha256:
            raise StagedUploadMismatch("Staged PDF does not match the upload")
        if validated_upload.pages < 1:
            raise PDFProcessingError("PDF has no readable pages")

    text, pages = _extract_text_and_pages(pdf_bytes)
    if replace_existing and validated_upload is not None:
        pages = validated_upload.pages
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
        write = db.replace_or_insert_document(doc)
        previous = write.previous
        previous_sha256 = None
        if previous is not None and previous["file_sha256"] != sha:
            previous_sha256 = previous["file_sha256"]
            logger.info(
                f"Replaced stored document {write.document_id} for {brand} {model_number} {doc_type}: "
                f"was sha256 {previous['file_sha256']} from {previous['source_url']}, now sha256 {sha}"
            )
        return IngestResult(
            id=write.document_id, sha256=sha, pages=pages, size_bytes=size_bytes,
            english_present=english, previous_sha256=previous_sha256, staff_write=write,
        )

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
