"""SQLite store for the manuals the scraper has collected.

Why: every fetch for a brand and model is answered from this table when a file is already stored,
so what is stored here decides which PDF Homekeepr receives for an appliance.
How: one row per (brand, model_number, doc_type). Scraped files are inserted once and never
overwritten. A file uploaded by staff is the exception: it replaces the stored row of its type and
is the file served for that brand and model from then on.
"""

import sqlite3
import time
import random
from contextlib import closing
from typing import Any, Dict, List, NamedTuple, Optional
from uuid import uuid4

from .config import DB_PATH
from .logging_config import get_logger

logger = get_logger("database")

# Historical uploads also have this source. Only new, validated uploads get priority.
STAFF_UPLOAD_SOURCE = "admin_upload"
DOCUMENT_FIELDS = {
    "brand", "model_number", "doc_type", "equipment_category", "equipment_type",
    "title", "language", "published_at", "source_url", "file_url", "file_sha256",
    "size_bytes", "pages", "ocr_applied", "english_present", "status", "http_status",
    "local_path", "text_path", "text", "ingested_at", "last_seen_at",
}


def _retry_on_busy(func, max_retries=5, base_delay=0.1):
    """Retry a database operation on SQLITE_BUSY errors with exponential backoff."""
    for attempt in range(max_retries):
        try:
            return func()
        except sqlite3.OperationalError as e:
            if "database is locked" in str(e) or "SQLITE_BUSY" in str(e):
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt) + random.uniform(0, 0.1)
                    logger.warning(f"Database busy, retrying in {delay:.2f}s (attempt {attempt + 1}/{max_retries})")
                    time.sleep(delay)
                else:
                    logger.error(f"Database operation failed after {max_retries} retries: {e}")
                    raise
            else:
                raise


def _ensure_data_dir() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)


def get_db() -> sqlite3.Connection:
    _ensure_data_dir()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    _ensure_data_dir()
    conn = get_db()
    cur = conn.cursor()

    # file_sha256 is no longer UNIQUE as we can have multiple models that share the same
    # PDF. If we left it as UNIQUE, we would not be able to cache previously fetched PDFs
    # if they end up being assigned to multiple models.
    # If you change file_sha256 TEXT to file_sha256 TEXT UNIQUE it will break the scraper 
    # and every document will be scraped, even it its in the database.
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY,
            brand TEXT,
            model_number TEXT,
            doc_type TEXT,
            equipment_category TEXT DEFAULT 'appliance',
            equipment_type TEXT DEFAULT 'unknown',
            title TEXT,
            language TEXT,
            published_at TEXT,
            source_url TEXT,
            file_url TEXT,
            file_sha256 TEXT,
            size_bytes INTEGER,
            pages INTEGER,
            ocr_applied INTEGER DEFAULT 0,
            english_present INTEGER DEFAULT 0,
            status TEXT,
            http_status INTEGER,
            local_path TEXT,
            text_path TEXT,
            text TEXT,
            ingested_at TEXT,
            last_seen_at TEXT,
            -- Ensures that for a given brand and model, we only have one of each document type.
            -- This is the primary guard against duplicate entries.
            UNIQUE(brand, model_number, doc_type)
        );
        """
    )

    # No backfill. Upgrading must not change the choice for any existing model.
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_uploads (
            document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
            upload_id TEXT NOT NULL
        )
        """
    )

    # Basic indexes
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_brand ON documents(brand);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_doc_type ON documents(doc_type);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_model ON documents(model_number);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_equipment_category ON documents(equipment_category);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_equipment_type ON documents(equipment_type);")

    # Performance indexes for common queries
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_composite ON documents(brand, equipment_category, doc_type);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_english ON documents(english_present) WHERE english_present = 1;")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_size ON documents(size_bytes);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_ingested ON documents(ingested_at);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_documents_sha256 ON documents(file_sha256);")

    cur.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
            text,
            content='documents',
            content_rowid='id'
        );
        """
    )

    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
            INSERT INTO documents_fts(rowid, text) VALUES (new.id, new.text);
        END;
        """
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
            INSERT INTO documents_fts(documents_fts, rowid, text) VALUES('delete', old.id, old.text);
        END;
        """
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
            INSERT INTO documents_fts(documents_fts, rowid, text) VALUES('delete', old.id, old.text);
            INSERT INTO documents_fts(rowid, text) VALUES (new.id, new.text);
        END;
        """
    )

    conn.commit()
    conn.close()


def _check_fields(fields: Dict[str, Any], *, staff: bool = False) -> None:
    # SQLite folds identifier case, but Python dictionary lookups do not.
    if not fields.keys() <= DOCUMENT_FIELDS:
        raise ValueError("Expected canonical document column names")
    if not staff and fields.get("source_url") == STAFF_UPLOAD_SOURCE:
        raise ValueError("source_url 'admin_upload' is reserved for staff uploads")


def insert_or_ignore_document(doc: Dict[str, Any]) -> Optional[int]:
    _check_fields(doc)

    def _insert():
        conn = get_db()
        cur = conn.cursor()
        columns = ",".join(doc.keys())
        placeholders = ":" + ",:".join(doc.keys())
        try:
            cur.execute(f"INSERT OR IGNORE INTO documents ({columns}) VALUES ({placeholders})", doc)
            conn.commit()
            if cur.lastrowid:
                return int(cur.lastrowid)
            return None
        finally:
            conn.close()

    return _retry_on_busy(_insert)


def update_document(doc_id: int, fields: Dict[str, Any]) -> None:
    if not fields:
        return
    _check_fields(fields)

    def _update():
        with closing(get_db()) as conn, conn:
            _update_fields(conn, doc_id, fields)

    _retry_on_busy(_update)


def _update_fields(conn: sqlite3.Connection, doc_id: int, fields: Dict[str, Any]) -> None:
    sets = ", ".join(f"{key} = :{key}" for key in fields)
    conn.execute(f"UPDATE documents SET {sets} WHERE id = :id", {**fields, "id": doc_id})


# A staff upload says which file is right, not what kind of equipment it is. The classification a
# scraper or crawler recorded for the model survives a replacement.
KEPT_ON_REPLACE = ("equipment_category", "equipment_type")


class StaffWrite(NamedTuple):
    document_id: int
    upload_id: str
    local_path: str
    previous: Optional[Dict[str, Any]]


def replace_or_insert_document(doc: Dict[str, Any]) -> StaffWrite:
    """Select a validated owner manual and retain the prior row for conditional recovery."""
    _check_fields(doc, staff=True)
    if doc["source_url"] != STAFF_UPLOAD_SOURCE or doc["doc_type"] != "owner":
        raise ValueError("Only a staff owner manual can replace a document")
    upload_id = uuid4().hex

    def _replace():
        with closing(get_db()) as conn, conn:
            # Lock before reading so the snapshot includes the last writer's complete selection.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT documents.*, staff_uploads.upload_id FROM documents "
                "LEFT JOIN staff_uploads ON document_id = documents.id "
                "WHERE brand = :brand AND model_number = :model_number AND doc_type = :doc_type",
                doc,
            ).fetchone()
            if row is None:
                placeholders = ",".join(f":{column}" for column in doc)
                cur = conn.execute(
                    f"INSERT INTO documents ({','.join(doc)}) VALUES ({placeholders})", doc
                )
                doc_id = int(cur.lastrowid)
            else:
                doc_id = int(row["id"])
                _update_fields(conn, doc_id, {k: v for k, v in doc.items() if k not in KEPT_ON_REPLACE})
            conn.execute(
                "INSERT OR REPLACE INTO staff_uploads (document_id, upload_id) VALUES (?, ?)",
                (doc_id, upload_id),
            )
            return StaffWrite(doc_id, upload_id, doc["local_path"], dict(row) if row else None)

    return _retry_on_busy(_replace)


def restore_previous_document(write: StaffWrite) -> bool:
    """Undo just this write. A newer upload can have the same row, hash and path."""
    def _restore():
        with closing(get_db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            deleted = conn.execute(
                "DELETE FROM staff_uploads WHERE document_id = ? AND upload_id = ?",
                (write.document_id, write.upload_id),
            )
            if not deleted.rowcount:
                return False
            if write.previous is None:
                conn.execute("DELETE FROM documents WHERE id = ?", (write.document_id,))
            else:
                fields = {key: write.previous[key] for key in DOCUMENT_FIELDS}
                _update_fields(conn, write.document_id, fields)
                if write.previous["upload_id"] is not None:
                    conn.execute(
                        "INSERT INTO staff_uploads (document_id, upload_id) VALUES (?, ?)",
                        (write.document_id, write.previous["upload_id"]),
                    )
            return True

    return _retry_on_busy(_restore)


def find_cached_document(brand: str, model_number: str) -> Optional[Dict[str, Any]]:
    """Prefer a new correction. Preserve the original lookup for every other model."""
    with closing(get_db()) as conn:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT id, local_path, file_sha256, source_url, upload_id FROM documents "
            "JOIN staff_uploads ON document_id = documents.id "
            "WHERE brand = ? AND model_number = ? AND doc_type = 'owner' "
            "AND source_url = ? AND local_path IS NOT NULL",
            (brand, model_number, STAFF_UPLOAD_SOURCE),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT id, local_path, file_sha256, source_url FROM documents WHERE brand = ? AND model_number = ? "
                "AND local_path IS NOT NULL LIMIT 1",
                (brand, model_number),
            ).fetchone()
        return dict(row) if row else None


def fetch_document(doc_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM documents WHERE id = ?", (doc_id,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def search_documents(query: Optional[str] = None, brand: Optional[str] = None, doc_type: Optional[str] = None, model: Optional[str] = None, equipment_category: Optional[str] = None, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    conn = get_db()
    cur = conn.cursor()
    where = []
    params: Dict[str, Any] = {}

    if query:
        where.append("id IN (SELECT rowid FROM documents_fts WHERE documents_fts MATCH :q)")
        params["q"] = query
    if brand:
        where.append("brand = :brand")
        params["brand"] = brand
    if doc_type:
        where.append("doc_type = :doc_type")
        params["doc_type"] = doc_type
    if model:
        where.append("model_number = :model")
        params["model"] = model
    if equipment_category:
        where.append("equipment_category = :equipment_category")
        params["equipment_category"] = equipment_category

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    params["limit"] = limit
    params["offset"] = offset

    cur.execute(
        f"SELECT * FROM documents{where_sql} ORDER BY id DESC LIMIT :limit OFFSET :offset",
        params,
    )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows
