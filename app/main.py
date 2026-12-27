import hashlib
import logging
import sys
import os
import shutil
import tempfile
import threading
from queue import Queue
from typing import Optional, Tuple

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile, File
from fastapi.responses import FileResponse, PlainTextResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from starlette.responses import JSONResponse

from .db import STAFF_UPLOAD_SOURCE, find_cached_document, init_db, fetch_document, search_documents, get_db
from .ingest import file_sha256, readable_page_count
from .logging_config import setup_logging
from .storage import ensure_no_traversal, is_within_blob_root, sanitize_path_segment

# Filter out /health requests from uvicorn access logs
class EndpointFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.getMessage().find("GET /health") == -1

logging.getLogger("uvicorn.access").addFilter(EndpointFilter())

# Add path for headless scraper
sys.path.append(os.path.join(os.path.dirname(__file__), '..', 'headless-browser-scraper'))
from ge.ge_headless_scraper import scrape_ge_manual, ingest_ge_manual
from lg.lg_scraper import scrape_lg_manual, ingest_lg_manual
from kitchenaid.kitchenaid_headless_scraper import scrape_kitchenaid_manual, ingest_kitchenaid_manual
from whirlpool.whirlpool_headless_scraper import scrape_whirlpool_manual, ingest_whirlpool_manual
from samsung.samsung_headless_scraper import scrape_samsung_manual, ingest_samsung_manual
from frigidaire.frigidaire_headless_scraper import scrape_frigidaire_manual, ingest_frigidaire_manual
from aosmith.aosmith_headless_scraper import scrape_aosmith_manual, ingest_aosmith_manual
from rheem.rheem_headless_scraper import scrape_rheem_manual, ingest_rheem_manual
from utils import validate_and_ingest_manual  # type: ignore  # pylint: disable=import-error
from serpapi_scraper import (
    fetch_manual_with_serpapi,
    SerpApiError,
    SerpApiQuotaError,
)

templates = Jinja2Templates(directory="app/templates")

def normalize_model(model: str) -> str:
    return model.replace("/", "_").replace("\\", "_")

if not logging.getLogger().handlers:
    setup_logging(os.getenv("LOG_LEVEL", "INFO"))
else:
    logging.getLogger().setLevel(getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO))

app = FastAPI(title="Appliance Manuals API")
logger = logging.getLogger("serpapi.api")

# Custom header secret for API protection
SCRAPER_SECRET = os.getenv("SCRAPER_SECRET")
if SCRAPER_SECRET == None or SCRAPER_SECRET == "":
    raise ValueError("**Security Violation**: SCRAPER_SECRET is an empty string or null!")

# Separate secret for the /ingest endpoint (admin manual uploads).
# Not fatal if missing — the endpoint is simply disabled.
SCRAPER_INGEST_SECRET = os.getenv("SCRAPER_INGEST_SECRET", "")
if not SCRAPER_INGEST_SECRET:
    logging.getLogger("serpapi.api").warning("SCRAPER_INGEST_SECRET not set; /ingest endpoint is disabled")

# Max upload size for manual ingest (50MB)
MAX_INGEST_SIZE = 50 * 1024 * 1024

# Tells the Temporal worker where a served PDF came from: "admin_upload" when staff chose the file,
# "listing" when a scraper found it. The worker reads it as x-homekeepr-manual-origin
# (temporal-workers/src/manualMatch/gate.ts) and treats a staff-chosen file as a person's decision.
MANUAL_ORIGIN_HEADER = "X-Homekeepr-Manual-Origin"
MANUAL_ORIGIN_STAFF = "admin_upload"
MANUAL_ORIGIN_SCRAPED = "listing"

# Toggle to enable/disable SerpApi globally. Default to enabled.
SERPAPI_ENABLED = os.getenv("SERPAPI_ENABLED", "true").strip().lower() not in {"false", "0", "no", ""}

SUPPORTED_BRANDS = {
    "ge",
    "lg",
    "kitchenaid",
    "whirlpool",
    "samsung",
    "frigidaire",
    "aosmith",
    "rheem",
}

ScrapeResult = Tuple[str, Optional[str], Optional[Exception]]

class ScrapeJob:
    __slots__ = ("brand", "model", "normalized_model", "payload", "result_queue")

    def __init__(self, brand: str, model: str, normalized_model: str, payload: dict):
        self.brand = brand
        self.model = model
        self.normalized_model = normalized_model
        self.payload = payload
        self.result_queue: Queue[ScrapeResult] = Queue(maxsize=1)


_scrape_queue: "Queue[ScrapeJob]" = Queue()

MAX_CONCURRENT_SCRAPES = 2
_scrape_semaphore = threading.Semaphore(MAX_CONCURRENT_SCRAPES)



def _scrape_worker() -> None:
    logger.info("Scrape worker thread started")
    while True:
        job = _scrape_queue.get()
        logger.info(f"Worker processing job for {job.brand}/{job.model}")
        try:
            path = _ingest_and_get_local_path(job.brand, job.normalized_model, job.payload)
            logger.info(f"Worker finished job for {job.brand}/{job.model}")
            job.result_queue.put(("ok", path, None))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Worker error for {job.brand}/{job.model}: {exc}")
            job.result_queue.put(("error", None, exc))
        finally:
            _scrape_queue.task_done()


_worker = threading.Thread(target=_scrape_worker, daemon=True)
_worker.start()

@app.middleware("http")
async def log_request_arrival(request: Request, call_next):
    # Skip logging for health check endpoints
    if request.url.path in ["/health", "/status"]:
        return await call_next(request)
    
    req_id = os.urandom(4).hex()
    # Attach req_id to request state so it can be used in endpoints
    request.state.req_id = req_id
    
    logger.info(f"[{req_id}] REQUEST ARRIVAL: {request.method} {request.url.path} client={request.client.host if request.client else 'unknown'}")
    try:
        response = await call_next(request)
        logger.info(f"[{req_id}] REQUEST COMPLETED: {response.status_code}")
        return response
    except Exception as e:
        logger.error(f"[{req_id}] REQUEST FAILED: {e}")
        raise

@app.middleware("http")
async def check_custom_header(request: Request, call_next):
    # Bypass header check for health, status, and /ingest endpoints.
    # /ingest has its own auth (SCRAPER_INGEST_SECRET) checked in the handler.
    if request.url.path in ["/health", "/status"] or request.url.path.startswith("/ingest"):
        response = await call_next(request)
        return response
    header_value = request.headers.get("X-Homekeepr-Scraper")
    if header_value != SCRAPER_SECRET:
        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    response = await call_next(request)
    return response


@app.on_event("startup")
def _startup() -> None:
    init_db()


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/ingest/{brand}/{model:path}")
async def ingest_manual_upload(brand: str, model: str, request: Request, file: UploadFile = File(...)):
    """Accept a PDF upload from the admin portal and store it as the file for this
    brand and model. The next GET /scrape/{brand}/{model} call returns it from the
    cache — no web scraping needed.

    A staff upload replaces a file already stored for the brand and model. Staff use
    it to correct a manual the scraper got wrong, so keeping the old file and
    answering "ok" (the behaviour before) left the wrong manual in service.

    200 means this upload is the file being served when the request finished. A later
    upload for the same model replaces it in turn. Two uploads racing for one model:
    the one that lost gets 409, never 200.

    Auth: requires X-Homekeepr-Ingest header with the SCRAPER_INGEST_SECRET.
    This is separate from the general X-Homekeepr-Scraper secret.
    """
    # Auth — disabled if SCRAPER_INGEST_SECRET is not configured
    if not SCRAPER_INGEST_SECRET:
        raise HTTPException(status_code=404, detail="Not found")
    ingest_header = request.headers.get("X-Homekeepr-Ingest") or ""
    if ingest_header != SCRAPER_INGEST_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Sanitize brand and model to prevent path traversal (A03)
    try:
        brand = sanitize_path_segment(brand.lower(), allow_spaces=False)
        ensure_no_traversal(model)
        normalized_model = sanitize_path_segment(normalize_model(model), allow_spaces=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid brand or model")

    # Validate file presence
    if not file or not file.filename:
        raise HTTPException(status_code=400, detail="file is required")

    # Reject early if Content-Length is over the limit, then verify during read
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_INGEST_SIZE:
                raise HTTPException(status_code=413, detail="File too large (max 50MB)")
        except ValueError:
            pass

    # Read file with size limit enforcement (trust but verify)
    contents = await file.read(MAX_INGEST_SIZE + 1)
    if len(contents) > MAX_INGEST_SIZE:
        raise HTTPException(status_code=413, detail="File too large (max 50MB)")

    # Validate PDF magic bytes
    if not contents[:5].startswith(b'%PDF-'):
        raise HTTPException(status_code=400, detail="Invalid PDF file")

    # Business rule: a replacement can displace a working manual, so it must open as a PDF with
    # at least one page. A cut-off or damaged file is refused before anything is stored.
    if readable_page_count(contents) < 1:
        raise HTTPException(status_code=400, detail="PDF has no readable pages")

    # Write to temp file for the existing ingestion pipeline
    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp(prefix="ingest_upload_")
        temp_pdf_path = os.path.join(temp_dir, f"{brand}_{normalized_model}_manual.pdf")
        with open(temp_pdf_path, 'wb') as f:
            f.write(contents)

        result_dict = {
            "brand": brand,
            "model_number": normalized_model,
            "doc_type": "owner",
            "title": f"{brand} {normalized_model} Owner's Manual (admin upload)",
            "source_url": STAFF_UPLOAD_SOURCE,
            "file_url": STAFF_UPLOAD_SOURCE,
            "local_path": temp_pdf_path,
        }

        ingest_result = validate_and_ingest_manual(result_dict, replace_existing=True)
        if not ingest_result or not ingest_result.id:
            raise HTTPException(status_code=500, detail="Failed to ingest document")

        # Invariant: "ok" means the uploaded bytes are what the next fetch serves. Fail closed
        # otherwise, so the admin portal never resumes a job against another file.
        uploaded_sha256 = hashlib.sha256(contents).hexdigest()
        if ingest_result.sha256 != uploaded_sha256:
            logger.error("Admin ingest stored a different file for %s %s", brand, normalized_model)
            raise HTTPException(status_code=500, detail="Stored file does not match the upload")

        # Read back what a fetch would be served now, not what this request believes it wrote.
        served = find_cached_document(brand, normalized_model)
        if served is None:
            logger.error("Admin ingest left nothing to serve for %s %s", brand, normalized_model)
            raise HTTPException(status_code=500, detail="Upload stored but not served for this model")

        # Verify the resolved storage path is under BLOB_ROOT (A03 defense in depth)
        if not is_within_blob_root(served["local_path"]):
            logger.error("Path traversal detected: %s is outside BLOB_ROOT", served["local_path"])
            raise HTTPException(status_code=400, detail="Invalid path")

        # Another staff upload for this model committed after ours. It won; say so.
        if served["id"] != ingest_result.id or served["file_sha256"] != uploaded_sha256:
            logger.warning("Admin ingest for %s %s was replaced by another upload", brand, normalized_model)
            raise HTTPException(status_code=409, detail="Another upload for this model replaced this one")

        # The row names our hash; make sure the bytes on disk are those bytes.
        if file_sha256(served["local_path"]) != uploaded_sha256:
            logger.error("Admin ingest file on disk is not the upload for %s %s", brand, normalized_model)
            raise HTTPException(status_code=500, detail="Stored file does not match the upload")

        replaced_existing = ingest_result.previous_sha256 is not None
        logger.info(
            f"Admin ingest: brand={brand} model={normalized_model} doc_id={ingest_result.id} "
            f"replaced_existing={replaced_existing}"
        )

        return JSONResponse(content={
            "id": ingest_result.id,
            "sha256": ingest_result.sha256,
            "pages": ingest_result.pages,
            "size_bytes": ingest_result.size_bytes,
            "english_present": ingest_result.english_present,
            "replaced_existing": replaced_existing,
            "previous_sha256": ingest_result.previous_sha256,
        })

    finally:
        # Clean up temp directory
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


@app.get("/status")
def status():
    pending = _scrape_queue.qsize()
    if pending:
        return Response(status_code=503, content=f"busy ({pending} pending)")
    return {"status": "idle"}


@app.get("/", response_class=HTMLResponse)
def browse_ui(request: Request, query: Optional[str] = None, brand: Optional[str] = None, doc_type: Optional[str] = None, equipment_category: Optional[str] = None, limit: int = 50):
    documents = search_documents(query=query, brand=brand, doc_type=doc_type, limit=limit)
    # Get unique values for filters
    all_docs = search_documents(limit=1000)
    brands = sorted(set(d['brand'] for d in all_docs if d['brand']))
    doc_types = sorted(set(d['doc_type'] for d in all_docs if d['doc_type']))
    categories = sorted(set(d.get('equipment_category') for d in all_docs if d.get('equipment_category')))
    
    return templates.TemplateResponse("browse.html", {
        "request": request,
        "documents": documents,
        "query": query or "",
        "brand": brand or "",
        "doc_type": doc_type or "",
        "equipment_category": equipment_category or "",
        "brands": brands,
        "doc_types": doc_types,
        "categories": categories,
        "total": len(documents)
    })


@app.get("/documents")
def list_documents(query: Optional[str] = None, brand: Optional[str] = None, doc_type: Optional[str] = None, model: Optional[str] = None, equipment_category: Optional[str] = None, limit: int = 50, offset: int = 0, include_text: bool = False):
    results = search_documents(query=query, brand=brand, doc_type=doc_type, model=model, equipment_category=equipment_category, limit=limit, offset=offset)
    if not include_text:
        for r in results:
            r.pop("text", None)
            r.pop("text_path", None)
    return results


@app.get("/documents/{doc_id}")
def get_document(doc_id: int):
    doc = fetch_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Not found")
    return doc


@app.get("/documents/{doc_id}/download")
def download_document(doc_id: int):
    doc = fetch_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Not found")
    path = doc.get("local_path")
    if not path:
        raise HTTPException(status_code=404, detail="File not stored locally")
    if not is_within_blob_root(path):
        logger.error("Refusing to serve local_path outside BLOB_ROOT: %s", path)
        raise HTTPException(status_code=404, detail="File not stored locally")
    return FileResponse(path, media_type="application/pdf")


@app.get("/documents/{doc_id}/text")
def get_document_text(doc_id: int):
    import gzip
    import os

    doc = fetch_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Not found")

    text_path = doc.get("text_path")
    if text_path and is_within_blob_root(text_path) and os.path.exists(text_path):
        with gzip.open(text_path, "rt", encoding="utf-8") as f:
            text = f.read()
        return PlainTextResponse(text)

    text = doc.get("text")
    if text:
        return PlainTextResponse(text)

    raise HTTPException(status_code=404, detail="Text not available")


def _get_cached_document(brand: str, normalized_model: str) -> Optional[dict]:
    doc = find_cached_document(brand, normalized_model)
    if doc:
        if is_within_blob_root(doc["local_path"]):
            return doc
        logger.error("Refusing cached path outside BLOB_ROOT: %s", doc["local_path"])
    return None


def _manual_origin(doc: Optional[dict]) -> str:
    if doc and doc["source_url"] == STAFF_UPLOAD_SOURCE:
        return MANUAL_ORIGIN_STAFF
    return MANUAL_ORIGIN_SCRAPED


def _scrape_manual(brand: str, model: str):
    """Fetches manual metadata without ingesting. Returns result dict or raises HTTPException."""
    brand = brand.lower()
    brand_supported = brand in SUPPORTED_BRANDS
    result = None

    if SERPAPI_ENABLED:
        try:
            serpapi_result = fetch_manual_with_serpapi(brand, model)
            if serpapi_result:
                result = serpapi_result
        except SerpApiQuotaError as exc:
            logger.warning(
                "SerpApi quota exceeded for brand=%s model=%s: %s",
                brand,
                model,
                exc,
            )
        except SerpApiError as exc:
            logger.warning(
                "SerpApi error for brand=%s model=%s: %s",
                brand,
                model,
                exc,
            )

    if result is None and brand_supported:
        if brand == "ge":
            result = scrape_ge_manual(model)
        elif brand == "lg":
            result = scrape_lg_manual(model)
        elif brand == "kitchenaid":
            result = scrape_kitchenaid_manual(model)
        elif brand == "whirlpool":
            result = scrape_whirlpool_manual(model)
        elif brand == "samsung":
            result = scrape_samsung_manual(model)
        elif brand == "frigidaire":
            result = scrape_frigidaire_manual(model)
        elif brand == "aosmith":
            result = scrape_aosmith_manual(model)
        elif brand == "rheem":
            result = scrape_rheem_manual(model)

    if not result:
        raise HTTPException(status_code=404, detail="No manual found")

    if isinstance(result, list):
        result = result[0]

    return {"data": result, "brand_supported": brand_supported}


def _ingest_and_get_local_path(brand: str, normalized_model: str, scrape_payload: dict) -> str:
    """Ingests the scraped manual and returns the local PDF path."""
    cached = _get_cached_document(brand, normalized_model)
    if cached:
        return cached["local_path"]

    result = scrape_payload["data"]
    brand_supported = scrape_payload["brand_supported"]
    if isinstance(result, dict):
        result["brand"] = brand
        result["model_number"] = normalized_model

    if brand_supported:
        if brand == "ge":
            ingest_func = ingest_ge_manual
        elif brand == "lg":
            ingest_func = ingest_lg_manual
        elif brand == "kitchenaid":
            ingest_func = ingest_kitchenaid_manual
        elif brand == "whirlpool":
            ingest_func = ingest_whirlpool_manual
        elif brand == "samsung":
            ingest_func = ingest_samsung_manual
        elif brand == "frigidaire":
            ingest_func = ingest_frigidaire_manual
        elif brand == "aosmith":
            ingest_func = ingest_aosmith_manual
        elif brand == "rheem":
            ingest_func = ingest_rheem_manual

        ingest_result = ingest_func(result)
    else:
        ingest_result = validate_and_ingest_manual(result)

    if not ingest_result or not ingest_result.id:
        doc = (
            get_db()
            .execute("SELECT id FROM documents WHERE file_url = ?", (result["file_url"],))
            .fetchone()
        )
        if doc:
            doc_id = doc[0]
        else:
            raise HTTPException(status_code=500, detail="Failed to ingest")
    else:
        doc_id = ingest_result.id

    if result and result.get("local_path"):
        temp_dir = os.path.dirname(result["local_path"])
        scraper_temp_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "headless-browser-scraper", "temp")
        )
        temp_dir = os.path.abspath(temp_dir)
        if temp_dir and os.path.exists(temp_dir):
            try:
                common = os.path.commonpath([scraper_temp_dir, temp_dir])
                if common == scraper_temp_dir:
                    shutil.rmtree(temp_dir)
                    print(f"Cleaned up temp dir: {temp_dir}")
            except (ValueError, OSError) as e:
                print(f"Error cleaning temp dir {temp_dir}: {e}")

    doc = fetch_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    path = doc.get("local_path")
    if not path:
        raise HTTPException(status_code=404, detail="File not stored locally")
    return path


@app.get("/scrape/{brand}/{model:path}")
def scrape_brand_model(brand: str, model: str, request: Request):
    # Use existing req_id from middleware if available, or generate new one
    req_id = getattr(request.state, "req_id", os.urandom(4).hex())
    logger.info(f"[{req_id}] Processing scrape endpoint for {brand}/{model}")
    
    try:
        brand = sanitize_path_segment(brand.lower(), allow_spaces=False)
        ensure_no_traversal(model)
        normalized_model = sanitize_path_segment(normalize_model(model), allow_spaces=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid brand or model")
    cached = _get_cached_document(brand, normalized_model)
    if cached:
        logger.info(f"[{req_id}] Found cached document")
        return FileResponse(cached["local_path"], media_type="application/pdf", headers={MANUAL_ORIGIN_HEADER: _manual_origin(cached)})

    logger.info(f"[{req_id}] Attempting to acquire semaphore (active={MAX_CONCURRENT_SCRAPES - _scrape_semaphore._value})")
    if not _scrape_semaphore.acquire(blocking=True, timeout=60):
        logger.error(f"[{req_id}] Semaphore timeout - Server busy")
        raise HTTPException(status_code=503, detail="Server busy: too many concurrent scrapes")
    
    try:
        logger.info(f"[{req_id}] Semaphore acquired. Starting _scrape_manual")
        scrape_payload = _scrape_manual(brand, model)
        logger.info(f"[{req_id}] _scrape_manual completed")
    except Exception as e:
        logger.error(f"[{req_id}] Error in _scrape_manual: {e}")
        raise
    finally:
        _scrape_semaphore.release()
        logger.info(f"[{req_id}] Semaphore released")

    job = ScrapeJob(brand, model, normalized_model, scrape_payload)
    logger.info(f"[{req_id}] Enqueuing ingestion job")
    _scrape_queue.put(job)
    
    logger.info(f"[{req_id}] Waiting for ingestion result")
    status, path, exc = job.result_queue.get()
    logger.info(f"[{req_id}] Ingestion result received: {status}")
    
    if status == "ok" and path:
        # Usually the file a scraper just found. A staff upload can land while the scrape runs and be
        # the path returned, so the origin is read from the stored row rather than assumed.
        served = _get_cached_document(brand, normalized_model)
        origin = _manual_origin(served if served and served["local_path"] == path else None)
        return FileResponse(path, media_type="application/pdf", headers={MANUAL_ORIGIN_HEADER: origin})

    if isinstance(exc, HTTPException):
        raise exc
    raise HTTPException(status_code=500, detail=str(exc) if exc else "Failed to scrape")


@app.get("/health")
def health_check():
    return {"status": "healthy"}


@app.get("/status")
def status_check():
    pending = _scrape_queue.qsize()
    if pending:
        raise HTTPException(status_code=503, detail=f"Busy ({pending} pending)")
    return {"status": "idle"}
