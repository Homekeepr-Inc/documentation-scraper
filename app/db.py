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
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .config import DB_PATH
from .logging_config import get_logger

logger = get_logger("database")

# source_url of a row written by the admin upload endpoint. The lookup below keys on it.
STAFF_UPLOAD_SOURCE = "admin_upload"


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


def insert_or_ignore_document(doc: Dict[str, Any]) -> Optional[int]:
    # Security boundary: the staff marker decides which file is served for a model, so only the
    # authenticated upload path (replace_or_insert_document) may write it. A scraped or crawled
    # item that carries it is refused rather than stored as a staff choice.
    if doc.get("source_url") == STAFF_UPLOAD_SOURCE:
        raise ValueError("source_url 'admin_upload' is reserved for staff uploads")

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

    def _update():
        conn = get_db()
        cur = conn.cursor()
        sets = ", ".join([f"{k} = :{k}" for k in fields.keys()])
        fields["id"] = doc_id
        cur.execute(f"UPDATE documents SET {sets} WHERE id = :id", fields)
        conn.commit()
        conn.close()

    _retry_on_busy(_update)


# A staff upload says which file is right, not what kind of equipment it is. The classification a
# scraper or crawler recorded for the model survives a replacement.
KEPT_ON_REPLACE = ("equipment_category", "equipment_type")


def replace_or_insert_document(doc: Dict[str, Any]) -> Tuple[int, Optional[Dict[str, Any]]]:
    """Stores `doc` as the row for its brand, model and doc_type, overwriting a row already there.

    Used only for staff uploads. Returns the row id and, when a row was overwritten, the id, file
    hash, source and title it held before. The previous PDF stays on disk; only the row changes,
    and the columns in KEPT_ON_REPLACE keep their stored values.
    """
    columns = list(doc.keys())

    def _replace():
        conn = get_db()
        try:
            # Invariant: one writer at a time. BEGIN IMMEDIATE takes the write lock before the read,
            # so two uploads for one model cannot both see "no row" and then collide on the insert.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id, file_sha256, source_url, title FROM documents "
                "WHERE brand = :brand AND model_number = :model_number AND doc_type = :doc_type",
                doc,
            ).fetchone()
            if row is None:
                placeholders = ",".join(f":{column}" for column in columns)
                cur = conn.execute(
                    f"INSERT INTO documents ({','.join(columns)}) VALUES ({placeholders})", doc
                )
                doc_id = int(cur.lastrowid)
                previous = None
            else:
                doc_id = int(row["id"])
                previous = dict(row)
                assignments = ", ".join(
                    f"{column} = :{column}" for column in columns if column not in KEPT_ON_REPLACE
                )
                conn.execute(
                    f"UPDATE documents SET {assignments} WHERE id = :_row_id",
                    {**doc, "_row_id": doc_id},
                )
            conn.commit()
            return doc_id, previous
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    return _retry_on_busy(_replace)


def find_cached_document(brand: str, model_number: str) -> Optional[Dict[str, Any]]:
    """Returns the stored document served for a brand and model, or None when nothing is stored.

    The row carries id, local_path, file_sha256 and source_url.
    Business rule: a file uploaded by staff wins over anything scraped. Without one, the choice is
    the same single-row lookup as before, so models with no staff upload are served as they were.
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id, local_path, file_sha256, source_url FROM documents WHERE brand = ? AND model_number = ? "
            "AND source_url = ? AND local_path IS NOT NULL ORDER BY id DESC LIMIT 1",
            (brand, model_number, STAFF_UPLOAD_SOURCE),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT id, local_path, file_sha256, source_url FROM documents WHERE brand = ? AND model_number = ? "
                "AND local_path IS NOT NULL LIMIT 1",
                (brand, model_number),
            ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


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
