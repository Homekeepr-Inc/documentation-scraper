"""Tests for replacing a stored manual with a file uploaded by staff.

Why: the scraper answers every fetch for a brand and model from its store. Before this change a
staff upload for a model that already had a stored file was skipped and still answered "ok", so
the wrong manual stayed in service and Homekeepr stored it again.
What: a staff upload replaces the stored file and is the file the next fetch serves; a scrape still
never overwrites anything; the endpoint fails closed when it cannot guarantee that (a half-written
file, a damaged PDF, a second upload that got in first); and only the upload path can mark a file
as chosen by staff.
How: real ingest, database and endpoint code against a throwaway store (see conftest.py). PDFs are
blank pages built with pypdf, so no network and no real manuals are involved.
"""

import hashlib
import io

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, IndirectObject, NameObject

import utils  # headless-browser-scraper/utils.py, on the path via conftest
from app import db, ingest, storage
from app import main as scraper_app

INGEST_HEADERS = {"X-Homekeepr-Ingest": "fixture-ingest-header"}
SCRAPER_HEADERS = {"X-Homekeepr-Scraper": "fixture-scraper-header"}


def make_pdf(width: int) -> bytes:
    """A valid one-page PDF; the page width makes each file's bytes different."""
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def make_pdf_with_content() -> bytes:
    """A one-page PDF whose page has a real content stream."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=200)
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 100 Td (manual) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def make_pdf_with_missing_content() -> bytes:
    """A page tree that reads, with a page naming content that is not in the file."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=200)
    page[NameObject("/Contents")] = IndirectObject(999, 0, writer)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(tmp_path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def scrape_in(tmp_path, data: bytes, doc_type: str = "owner", model: str = "RX-100", **classification):
    """Stores a file the way a scrape does: no replacement allowed."""
    return ingest.ingest_from_local_path(
        "acme", model, doc_type, "scraped", "https://example.com/page", "https://example.com/file.pdf",
        write(tmp_path, f"scraped-{doc_type}.pdf", data), **classification,
    )


def staff_upload(tmp_path, data: bytes, model: str = "RX-100"):
    return ingest.ingest_from_local_path(
        "acme", model, "owner", "staff upload", db.STAFF_UPLOAD_SOURCE, db.STAFF_UPLOAD_SOURCE,
        write(tmp_path, "upload.pdf", data), replace_existing=True,
    )


def row_count() -> int:
    conn = db.get_db()
    try:
        return conn.execute("SELECT count(*) FROM documents").fetchone()[0]
    finally:
        conn.close()


def served_bytes(model: str = "RX-100") -> bytes:
    served = db.find_cached_document("acme", model)
    assert served is not None
    with open(served["local_path"], "rb") as handle:
        return handle.read()


class TestIngest:
    def test_a_second_scrape_never_overwrites_the_stored_file(self, tmp_path):
        first, second = make_pdf(300), make_pdf(400)
        scrape_in(tmp_path, first)

        result = scrape_in(tmp_path, second)

        assert result.sha256 == sha256(first)
        assert result.previous_sha256 is None
        assert served_bytes() == first
        assert row_count() == 1

    def test_a_staff_upload_replaces_the_stored_file(self, tmp_path):
        wrong, right = make_pdf(300), make_pdf(400)
        stored = scrape_in(tmp_path, wrong)

        result = staff_upload(tmp_path, right)

        assert result.sha256 == sha256(right)
        assert result.previous_sha256 == sha256(wrong)
        assert result.id == stored.id
        assert served_bytes() == right
        assert row_count() == 1
        row = db.fetch_document(result.id)
        assert row["source_url"] == db.STAFF_UPLOAD_SOURCE
        assert row["file_sha256"] == sha256(right)

    def test_a_staff_upload_for_a_model_with_nothing_stored_is_stored(self, tmp_path):
        right = make_pdf(400)

        result = staff_upload(tmp_path, right)

        assert result.id is not None
        assert result.previous_sha256 is None
        assert served_bytes() == right

    def test_uploading_the_same_file_again_reports_no_replacement(self, tmp_path):
        right = make_pdf(400)
        first = staff_upload(tmp_path, right)

        again = staff_upload(tmp_path, right)

        assert again.id == first.id
        assert again.previous_sha256 is None
        assert row_count() == 1

    def test_a_staff_upload_only_touches_its_own_model(self, tmp_path):
        other, wrong, right = make_pdf(250), make_pdf(300), make_pdf(400)
        scrape_in(tmp_path, other, model="RX-200")
        scrape_in(tmp_path, wrong)

        staff_upload(tmp_path, right)

        assert served_bytes("RX-200") == other
        assert row_count() == 2

    def test_a_staff_upload_is_served_ahead_of_other_document_types(self, tmp_path):
        installation, right = make_pdf(300), make_pdf(400)
        scrape_in(tmp_path, installation, doc_type="installation")
        assert served_bytes() == installation

        staff_upload(tmp_path, right)

        assert served_bytes() == right
        # The installation sheet is kept; only the choice of file served changes.
        assert row_count() == 2

    def test_search_text_follows_the_replacement(self, tmp_path, monkeypatch):
        wrong, right = make_pdf(300), make_pdf(400)
        texts = {sha256(wrong): "snowthrower auger", sha256(right): "humidifier water panel"}
        monkeypatch.setattr(ingest, "_extract_text_and_pages", lambda data: (texts[sha256(data)], 1))
        scrape_in(tmp_path, wrong)

        staff_upload(tmp_path, right)

        assert db.search_documents(query="snowthrower") == []
        assert [row["file_sha256"] for row in db.search_documents(query="humidifier")] == [sha256(right)]

    def test_a_half_written_file_from_an_earlier_attempt_is_rewritten_not_trusted(self, tmp_path):
        wrong, right = make_pdf(300), make_pdf(400)
        scrape_in(tmp_path, wrong)
        pdf_path, _ = storage.paths_for("acme", "RX-100", "owner", sha256(right))
        pdf_path.write_bytes(right[:20])

        result = staff_upload(tmp_path, right)

        assert result.sha256 == sha256(right)
        assert served_bytes() == right

    def test_bytes_that_do_not_land_whole_are_refused_and_the_old_manual_stays(self, tmp_path, monkeypatch):
        wrong, right = make_pdf(300), make_pdf(400)
        scrape_in(tmp_path, wrong)
        # Stand in for a disk that stores something other than what it was given.
        monkeypatch.setattr(ingest, "publish_bytes", lambda path, data: path.write_bytes(data[:20]))

        with pytest.raises(ingest.PDFProcessingError):
            staff_upload(tmp_path, right)

        assert served_bytes() == wrong
        assert db.find_cached_document("acme", "RX-100")["file_sha256"] == sha256(wrong)

    def test_a_write_that_fails_leaves_the_existing_file_as_it_was(self, tmp_path, monkeypatch):
        target = tmp_path / "stored.pdf"
        target.write_bytes(b"complete file")

        def refuse(source, destination):
            raise OSError("disk full")

        monkeypatch.setattr(storage.os, "replace", refuse)

        with pytest.raises(OSError):
            storage.publish_bytes(target, b"new")

        assert target.read_bytes() == b"complete file"
        assert [path.name for path in tmp_path.iterdir()] == ["stored.pdf"]

    def test_a_replacement_keeps_the_equipment_classification_already_stored(self, tmp_path):
        wrong, right = make_pdf(300), make_pdf(400)
        stored = scrape_in(tmp_path, wrong, equipment_category="hvac", equipment_type="furnace")

        staff_upload(tmp_path, right)
        staff_upload(tmp_path, right)

        row = db.fetch_document(stored.id)
        assert (row["equipment_category"], row["equipment_type"]) == ("hvac", "furnace")
        assert row["file_sha256"] == sha256(right)
        assert [found["id"] for found in db.search_documents(equipment_category="hvac")] == [stored.id]

    def test_a_scrape_cannot_mark_its_file_as_chosen_by_staff(self, tmp_path):
        staff_choice = make_pdf(400)
        staff_upload(tmp_path, staff_choice)
        imposter = write(tmp_path, "imposter.pdf", make_pdf(300))

        with pytest.raises(ValueError):
            ingest.ingest_from_local_path(
                "acme", "RX-100", "service", "scraped", db.STAFF_UPLOAD_SOURCE, "https://example.com/file.pdf", imposter,
            )
        with pytest.raises(ValueError):
            ingest.ingest_from_url("acme", "RX-100", "service", "crawled", db.STAFF_UPLOAD_SOURCE, imposter)
        with pytest.raises(ValueError):
            db.insert_or_ignore_document({"brand": "acme", "model_number": "RX-100", "doc_type": "service", "source_url": db.STAFF_UPLOAD_SOURCE})

        assert row_count() == 1
        assert served_bytes() == staff_choice

    def test_a_replacement_is_always_recorded_as_a_staff_upload(self, tmp_path):
        with pytest.raises(ValueError):
            ingest.ingest_from_local_path(
                "acme", "RX-100", "owner", "scraped", "https://example.com/page", "https://example.com/file.pdf",
                write(tmp_path, "upload.pdf", make_pdf(400)), replace_existing=True,
            )
        assert row_count() == 0

    def test_a_page_with_no_content_is_a_blank_page_and_a_page_with_content_reads(self):
        assert ingest.readable_page_count(make_pdf(400)) == 1
        assert ingest.readable_page_count(make_pdf_with_content()) == 1

    def test_a_replacement_needs_the_file_in_hand(self):
        with pytest.raises(ValueError):
            utils.validate_and_ingest_manual(
                {
                    "brand": "acme", "model_number": "RX-100", "doc_type": "owner", "title": "t",
                    "source_url": "https://example.com/page", "file_url": "https://example.com/file.pdf",
                },
                replace_existing=True,
            )


class TestUploadEndpoint:
    @pytest.fixture()
    def client(self):
        with TestClient(scraper_app.app) as test_client:
            yield test_client

    def upload(self, client, data: bytes, headers=None, model: str = "RX-100"):
        return client.post(
            f"/ingest/acme/{model}",
            headers=INGEST_HEADERS if headers is None else headers,
            files={"file": ("manual.pdf", data, "application/pdf")},
        )

    def test_an_upload_replaces_the_stored_file_and_the_next_fetch_serves_it(self, client, tmp_path):
        wrong, right = make_pdf(300), make_pdf(400)
        scrape_in(tmp_path, wrong)

        response = self.upload(client, right)

        assert response.status_code == 200
        body = response.json()
        assert body["sha256"] == sha256(right)
        assert body["replaced_existing"] is True
        assert body["previous_sha256"] == sha256(wrong)
        fetched = client.get("/scrape/acme/RX-100", headers=SCRAPER_HEADERS)
        assert fetched.status_code == 200
        assert fetched.content == right

    def test_an_upload_with_nothing_stored_reports_no_replacement(self, client):
        right = make_pdf(400)

        response = self.upload(client, right)

        assert response.status_code == 200
        assert response.json()["replaced_existing"] is False
        assert response.json()["previous_sha256"] is None
        assert client.get("/scrape/acme/RX-100", headers=SCRAPER_HEADERS).content == right

    def test_an_upload_without_the_ingest_header_is_refused_and_changes_nothing(self, client, tmp_path):
        wrong = make_pdf(300)
        scrape_in(tmp_path, wrong)

        response = self.upload(client, make_pdf(400), headers={"X-Homekeepr-Ingest": "fixture-wrong-header"})

        assert response.status_code == 401
        assert served_bytes() == wrong

    def test_a_file_that_is_not_a_pdf_is_refused_and_changes_nothing(self, client, tmp_path):
        wrong = make_pdf(300)
        scrape_in(tmp_path, wrong)

        response = self.upload(client, b"<html>not a manual</html>")

        assert response.status_code == 400
        assert served_bytes() == wrong

    def test_a_cut_off_pdf_is_refused_and_changes_nothing(self, client, tmp_path):
        wrong = make_pdf(300)
        scrape_in(tmp_path, wrong)

        response = self.upload(client, make_pdf(400)[:25])

        assert response.status_code == 400
        assert response.json()["detail"] == "PDF has no readable pages"
        assert served_bytes() == wrong

    @pytest.mark.parametrize(
        "damaged",
        [make_pdf_with_missing_content(), make_pdf_with_content().replace(b"endstream", b"endstrea", 1)],
        ids=["content named but missing", "content stream cut short"],
    )
    def test_a_pdf_whose_pages_do_not_open_is_refused_and_changes_nothing(self, client, tmp_path, damaged):
        wrong = make_pdf(300)
        scrape_in(tmp_path, wrong)

        response = self.upload(client, damaged)

        assert response.status_code == 400
        assert response.json()["detail"] == "PDF has no readable pages"
        assert served_bytes() == wrong

    def test_an_upload_that_loses_a_race_is_told_so(self, client, tmp_path, monkeypatch):
        wrong, ours, theirs = make_pdf(300), make_pdf(400), make_pdf(500)
        scrape_in(tmp_path, wrong)
        real_ingest = scraper_app.validate_and_ingest_manual

        def ingest_then_a_second_upload_lands(result, replace_existing=False):
            ingested = real_ingest(result, replace_existing=replace_existing)
            staff_upload(tmp_path, theirs)
            return ingested

        monkeypatch.setattr(scraper_app, "validate_and_ingest_manual", ingest_then_a_second_upload_lands)

        response = self.upload(client, ours)

        assert response.status_code == 409
        assert served_bytes() == theirs

    def test_an_upload_whose_bytes_do_not_land_whole_fails_and_the_old_manual_stays(self, client, tmp_path, monkeypatch):
        wrong, right = make_pdf(300), make_pdf(400)
        scrape_in(tmp_path, wrong)
        monkeypatch.setattr(ingest, "publish_bytes", lambda path, data: path.write_bytes(data[:20]))

        with pytest.raises(ingest.PDFProcessingError):
            self.upload(client, right)

        assert client.get("/scrape/acme/RX-100", headers=SCRAPER_HEADERS).content == wrong

    def test_the_endpoint_fails_when_the_stored_file_is_not_the_upload(self, client, tmp_path, monkeypatch):
        wrong, right = make_pdf(300), make_pdf(400)
        stored = scrape_in(tmp_path, wrong)
        # Stand in for the old behaviour: ingest keeps the stored file and returns it.
        monkeypatch.setattr(scraper_app, "validate_and_ingest_manual", lambda result, replace_existing=False: stored)

        response = self.upload(client, right)

        assert response.status_code == 500
        assert response.json()["detail"] == "Stored file does not match the upload"
