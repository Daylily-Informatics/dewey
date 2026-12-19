"""Offline image evidence, versioned OCR receipts and private previews."""

import hashlib
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from daylily_tapdb import generic_instance
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION, SPEC_VERSION
from PIL import Image

from dewey_service import atlas_documents as documents
from dewey_service import atlas_pdf_preview as pdf
from dewey_service import atlas_scan_ocr as ocr
from dewey_service import ocr_pages, ocr_preview
from dewey_service.registry_access import principal_context
from dewey_service.storage import S3StorageClient, StoragePermissionError
from tests.support.sharing_v12_fakes import Rows
from tests.test_atlas_document_contracts import (
    HQ,
    OP,
    STAFF,
    UPLOAD,
    assert_status,
    client,
    documents_session,
)

LABEL = "label fixture"
CONTENT = {
    "text": LABEL,
    "pages": [{"page": 1, "words": [{"index": 0, "text": LABEL, "box": [0.1, 0.2, 0.3, 0.4]}]}],
}


class WorkerRows(Rows):
    def select_from(self, table):
        return self

    def with_for_update(self, *, of, skip_locked):
        assert of is generic_instance and skip_locked
        return self


class ScanRows(Rows):
    def filter(self, *expressions):
        for criterion in expressions:
            values = list(criterion.compile().params.values())
            if "engine_profile" in values and len(values) == 2:
                self.rows = [r for r in self.rows if r.json_addl["engine_profile"] == values[1]]
        return self


class Storage(S3StorageClient):
    """Keep Dewey storage authorization intact and serve the bytes in memory."""

    def __init__(self):
        self.private_session_record_location = ("fixture-source", "private-records/")
        self.body = b"registered content"
        self.reads = []
        self.streams = []
        self.request_other = False

    def object_response(self, *, bucket, key, version_id, if_match):
        target = "other" if self.request_other else key
        self._check(bucket, target, "download")
        self.reads.append((bucket, key, version_id, if_match))
        self.streams.append(io.BytesIO(self.body))
        return {"Body": self.streams[-1]}


@pytest.fixture
def h(monkeypatch):
    with documents_session() as h:
        h.storage = Storage()
        h.service._require_storage = lambda: h.storage
        h.saved = {}
        h.service._idempotency_replay = lambda *a, idempotency_key, **kw: h.saved.get(
            idempotency_key
        )
        h.service._store_idempotency = lambda *a, idempotency_key, **kw: h.saved.update(
            {idempotency_key: kw}
        )
        h.jobs = lambda: h.related(h.art, ocr.OCR_RELATION, "storage_operation")

        def query(*entities):
            if len(entities) == 2:
                return WorkerRows(
                    [(job, h.art) for job in h.jobs() if job.json_addl["status"] == "pending"]
                )
            if entities[0] is generic_instance:
                return ScanRows(h.jobs())
            return Rows(h.query_rows)

        h.session.query = query
        h.path = f"/api/v1/atlas/artifacts/{h.art.euid}/ocr"
        h.http = client(h, monkeypatch)
        h.request_scan = lambda: h.http.post(
            h.path, headers={"Idempotency-Key": h.claims["operation_id"]}
        )
        h.enqueue = lambda: ocr.enqueue(
            h.service, h.session, h.art, h.receipt.json_addl, actor=STAFF.subject
        )
        monkeypatch.setattr(ocr, "engine_version", lambda: "tesseract 5.fixture")

        # Only native OCR execution is external. Exercise all local receipt logic.
        def recognize(*args, **kwargs):
            raise AssertionError("Unexpected OCR engine invocation")

        monkeypatch.setattr(ocr, "subprocess", SimpleNamespace(run=recognize, PIPE=-1, DEVNULL=-3))
        yield h


def test_authenticated_run_and_read_return_geometry_without_plaintext_in_storage(h, monkeypatch):
    def worker(args, *, input, **options):
        assert args[2:] == ["dewey_service.ocr_pages", "ocr", "image/png"]
        assert options["check"] and input == h.storage.body
        return SimpleNamespace(stdout=json.dumps(CONTENT).encode())

    monkeypatch.setattr(ocr.subprocess, "run", worker)
    before = h.http.get(h.path).json()
    assert before["status"] == "not_requested" and before["receipt_euid"] is None
    queued = h.request_scan().json()
    assert queued["status"] == "pending"
    result = h.http.get(h.path).json()
    assert result["status"] == "ready" and result["text"] == LABEL
    assert result["pages"] == CONTENT["pages"] and result["highlight_url"]
    assert result["tenant_id"] == result["custody_tenant_id"] == HQ
    assert result["euid_spec_version"] == SPEC_VERSION
    assert result["receipt_euid_spec_version"] == HISTORICAL_SPEC_VERSION
    assert result["source_version"] == "version:version-one"
    assert h.request_scan().json()["receipt_euid"] == queued["receipt_euid"]
    assert len(h.jobs()) == 1 and len(h.saved) == 1
    assert h.jobs()[0].json_addl["attempts"] == 1
    assert LABEL not in json.dumps(h.jobs()[0].json_addl)
    assert h.storage.reads == [("fixture-source", "scan.png", "version-one", None)]
    assert h.storage.streams[0].closed


@pytest.mark.parametrize(
    "role,media,scheduled",
    [
        ("paperwork", "application/pdf", True),
        ("tube_scan", "image/png", True),
        ("paperwork", "text/plain", False),
        ("other", "image/jpeg", False),
    ],
)
def test_upload_automatically_schedules_only_eligible_receiving_evidence(
    h, monkeypatch, role, media, scheduled
):
    h.edges.clear()
    h.art.json_addl["content_type"] = media
    metadata = {"atlas_document_role": role}
    dispatched = []
    monkeypatch.setattr(documents, "drain", lambda service, settings: dispatched.append(service))

    def complete(**kwargs):
        provenance = documents.registration_context_value()
        documents.retain_registration(
            h.service,
            h.session,
            artifact=h.art,
            provenance=provenance,
            payload=h.art.json_addl,
            document_role=role,
        )
        return 201, {"content_type": media, "metadata": metadata, "artifact_euid": h.art.euid}

    h.service.complete_upload_session = complete
    response = h.http.post(
        UPLOAD + "/complete",
        headers={"Idempotency-Key": OP},
        json={"upload_token": "fixture", "metadata": metadata},
    )
    assert response.status_code == 200
    assert (dispatched == [h.service]) is scheduled
    assert bool(h.jobs()) is scheduled
    assert h.edges[0][2] == "has_storage_operation"


@pytest.mark.parametrize("wrong", ["archived", "version", "missing", "location", "engine"])
def test_worker_does_not_publish_replaced_or_failed_scan(h, wrong, monkeypatch, caplog):
    job = h.enqueue()
    if wrong == "archived":
        h.art.bstatus = "archived"
    elif wrong == "version":
        h.art.json_addl["version_id"] = "version-two"
    elif wrong == "location":
        h.art.json_addl["storage_uri"] = "s3://fixture-source/new.png"
    elif wrong == "missing":
        job.json_addl["source_version"] = None
    else:

        def broken(*args):
            raise RuntimeError("private receipt context")

        monkeypatch.setattr(ocr, "recognize", broken)
    assert ocr.process_next(h.service, h.settings)
    assert (
        job.json_addl["status"] == "retryable_failure" and job.json_addl["protected_text"] is None
    )
    assert job.json_addl["failure_reason"] == (
        "RuntimeError" if wrong == "engine" else "ValueError"
    )
    assert "private receipt context" not in caplog.text and not h.storage.reads


@pytest.mark.parametrize("legacy,text", [(False, ""), (True, ""), (True, "original content")])
def test_empty_results_and_historical_text_remain_distinct(h, monkeypatch, legacy, text):
    job = h.enqueue()
    if legacy:
        job.json_addl["engine_profile"] = ocr.LEGACY_PROFILE
    result = text if legacy else {"text": text, "pages": []}
    monkeypatch.setattr(ocr, "recognize", lambda *a: result)
    ocr.drain(h.service, h.settings)
    observed = h.http.get(h.path).json()
    assert observed["status"] == ("ready" if text else "no_text")
    assert observed["text"] == (text or None)
    assert observed["engine_profile"] == job.json_addl["engine_profile"]
    assert observed["pages"] == [] and observed["highlight_url"] is None


def test_rotated_key_requires_a_new_request_and_keeps_version(h, monkeypatch):
    monkeypatch.setattr(ocr, "recognize", lambda *a: CONTENT)
    h.request_scan()
    job = h.jobs()[0]
    h.settings.session_secret_key = "rotated-test-key"
    assert h.http.get(h.path).json()["status"] == "retryable_failure"
    assert h.request_scan().json()["status"] == "retryable_failure"
    assert job.json_addl["attempts"] == 1
    h.claims["operation_id"] = "new-request"
    assert h.request_scan().json()["status"] == "pending"
    assert h.http.get(h.path).json()["text"] == LABEL
    assert job.json_addl["attempts"] == 2 and len(h.jobs()) == 1


def test_native_file_without_stable_source_remains_unavailable(h):
    h.edges.clear()
    h.art.json_addl["version_id"] = "null"
    assert h.request_scan().json()["status"] == "retryable_failure"
    assert h.jobs()[0].json_addl["failure_reason"] == "source_version_unavailable"
    assert not h.storage.reads
    h.art.tenant_id = None
    assert ocr.source_context(h.service, h.session, h.art, h.settings) == ({}, None)


def test_ineligible_content_and_mismatched_operation_are_denied(h):
    assert h.http.post(h.path, headers={"Idempotency-Key": "other"}).status_code == 403
    h.art.json_addl["content_type"] = "text/plain"
    assert_status(422, h.enqueue)
    assert h.http.get(h.path).status_code == 422
    assert not h.jobs()


@pytest.mark.parametrize("identity", ["etag", "sha256", "changed", "unauthorized"])
def test_historical_unversioned_scans_read_only_approved_content(h, identity):
    data = dict(h.art.json_addl, version_id=None)
    registration = {"source_etag": "first"} if identity == "etag" else {}
    data["checksums"] = {"sha256": hashlib.sha256(h.storage.body).hexdigest()}
    source = ocr.source_identity(data, registration)
    if identity == "changed":
        h.storage.body = b"updated"
        with pytest.raises(ValueError, match="no longer present"):
            ocr.source_bytes(h.service, data, source)
        assert h.storage.streams[-1].closed
    elif identity == "unauthorized":
        h.storage.request_other = True
        with pytest.raises(PermissionError):
            ocr.source_bytes(h.service, data, source)
    else:
        assert ocr.source_bytes(h.service, data, source) == h.storage.body
        assert h.storage.reads[-1][-1] == registration.get("source_etag")


def test_scoped_ocr_read_cannot_export_a_reserved_session_record(h):
    data = dict(h.art.json_addl, key="private-records/record.pdf")
    source = ocr.source_identity(data, h.receipt.json_addl)
    with pytest.raises(StoragePermissionError, match="private Dewey download gateway"):
        ocr.source_bytes(h.service, data, source)
    assert not h.storage.reads


def test_unconfigured_ocr_and_preview_secrets_are_rejected(h):
    h.settings.session_secret_key = "dewey-session-secret-change-me"
    with pytest.raises(RuntimeError, match="secret"):
        ocr.cipher(h.settings)
    assert_status(503, pdf.serializer, h.settings)
    assert_status(503, ocr_preview.signer, h.settings)


def signed_highlight(h):
    job = h.enqueue()
    job.json_addl.update(
        status="ready", protected_text=ocr.seal(h.settings, job, json.dumps(CONTENT))
    )
    result = h.http.get(h.path).json()
    fragment = parse_qs(urlsplit(result["highlight_url"]).fragment)
    return ocr_preview.Highlight(
        grant=fragment["ocr-grant"][0],
        receipt_euid=fragment["ocr-receipt"][0],
        page=1,
        word=0,
    )


@pytest.mark.parametrize(
    "change,code",
    [
        ("corrupt", 403),
        ("service", 403),
        ("external", 403),
        ("viewer", 403),
        ("artifact", 403),
        ("receipt", 403),
        ("replaced", 409),
        ("missing", 409),
        ("page", 404),
        ("word", 404),
        ("moved", 403),
        ("render", 422),
    ],
)
def test_highlight_denies_unauthorized_or_stale_evidence(h, monkeypatch, change, code):
    body = signed_highlight(h)
    viewer, artifact = STAFF, h.art.euid
    if change == "corrupt":
        body.grant = "invalid"
    elif change == "service":
        viewer = replace(viewer, service=True)
    elif change == "external":
        viewer = replace(viewer, internal=False)
    elif change == "viewer":
        viewer = replace(viewer, subject="another")
    elif change == "artifact":
        artifact = "another-file"
    elif change == "receipt":
        body.receipt_euid = "another-receipt"
    elif change == "replaced":
        h.jobs()[0].euid = "new-ocr"
    elif change == "missing":
        h.edges = [e for e in h.edges if e[2] != ocr.OCR_RELATION]
    elif change == "page":
        body.page = 2
    elif change == "word":
        body.word = 2
    elif change == "moved":
        h.art.json_addl["atlas_custody_tenant_id"] = str(UUID(int=4))
    elif change == "render":
        monkeypatch.setattr(
            ocr_preview,
            "subprocess",
            SimpleNamespace(
                run=lambda *a, **kw: SimpleNamespace(returncode=1), PIPE=-1, DEVNULL=-3
            ),
        )
    with principal_context(viewer):
        assert_status(code, ocr_preview.highlighted_page, h.service, h.settings, artifact, body)
    if change != "render":
        assert not h.storage.reads


def test_highlight_uses_exact_page_and_normalized_word_box(h, monkeypatch):
    body = signed_highlight(h)

    def render(args, **kw):
        assert args[2:] == [
            "dewey_service.ocr_pages",
            "render",
            "image/png",
            "1",
            "0.1",
            "0.2",
            "0.3",
            "0.4",
        ]
        assert kw["input"] == h.storage.body
        return SimpleNamespace(stdout=b"page", returncode=0)

    monkeypatch.setattr(ocr_preview, "subprocess", SimpleNamespace(run=render, PIPE=-1, DEVNULL=-3))
    response = h.http.post(f"/api/v1/records/{h.art.euid}/ocr-highlight", json=body.model_dump())
    assert response.content == b"page" and response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-type"] == "image/png"


def sample_document(fmt):
    stream = io.BytesIO()
    with (
        Image.new("RGB", (100, 50), "white") as first,
        Image.new("RGB", (100, 50), "red") as second,
    ):
        first.save(stream, format=fmt, save_all=True, append_images=[second])
    return stream.getvalue()


@pytest.mark.parametrize("fmt,media", [("PDF", "application/pdf"), ("TIFF", "image/tiff")])
def test_document_pages_in_order_and_exact_page_selection(fmt, media):
    data = sample_document(fmt)
    pages = [(index, page.size) for index, page in ocr_pages.document_pages(data, media)]
    assert [number for number, _ in pages] == [1, 2]
    assert [(i, p.size) for i, p in ocr_pages.document_pages(data, media, 2)] == [pages[1]]
    with pytest.raises(ValueError, match="Page is unavailable"):
        list(ocr_pages.document_pages(data, media, 3))


def test_word_geometry_and_multiframe_ocr_preserve_page_and_line_order(monkeypatch):
    tsv = (
        "level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "1\t1\t1\t1\t0\t0\t1\t1\t0\theading\n"
        "5\t1\t1\t1\t10\t10\t30\t20\t91\tLabel\n"
        "5\t1\t1\t1\t41\t10\t10\t20\t81.5\tnumber\n"
        "5\t1\t1\t2\t10\t35\t10\t12\t99\t42\n"
        "5\t1\t1\t2\t0\t0\t1\t1\t0\t  \n"
    )
    output = io.StringIO()
    monkeypatch.setattr(
        ocr_pages,
        "sys",
        SimpleNamespace(
            argv=["ocr_pages", "ocr", "image/tiff"],
            stdin=SimpleNamespace(buffer=io.BytesIO(sample_document("TIFF"))),
            stdout=output,
        ),
    )
    monkeypatch.setenv("DEWEY_TESSERACT_EXECUTABLE", "/fixture/tesseract")

    def recognize(args, **kwargs):
        assert args[-1] == "tsv" and kwargs["input"].startswith(b"\x89PNG")
        return SimpleNamespace(stdout=tsv.encode())

    monkeypatch.setattr(
        ocr_pages, "subprocess", SimpleNamespace(run=recognize, PIPE=-1, DEVNULL=-3)
    )
    ocr_pages.main()
    payload = json.loads(output.getvalue())
    assert payload["text"] == "Label number\n42\n\nLabel number\n42"
    for number, page in enumerate(payload["pages"], 1):
        assert page["page"] == number and len(page["words"]) == 3
        assert page["words"][0]["box"] == [0.1, 0.2, 0.3, 0.4]
        assert page["words"][1]["confidence"] == 81.5


def test_render_overlay_uses_requested_page_only(monkeypatch):
    output = io.BytesIO()
    monkeypatch.setattr(
        ocr_pages,
        "sys",
        SimpleNamespace(
            argv=["ocr_pages", "render", "image/tiff", "2", "0.1", "0.2", "0.3", "0.4"],
            stdin=SimpleNamespace(buffer=io.BytesIO(sample_document("TIFF"))),
            stdout=SimpleNamespace(buffer=output),
        ),
    )
    ocr_pages.main()
    with Image.open(output) as image:
        assert image.format == "PNG" and image.size == (100, 50)
        assert image.getpixel((0, 0)) == (255, 0, 0, 255)
        assert image.getpixel((20, 20)) != image.getpixel((0, 0))


def capability(h, **overrides):
    return pdf.serializer(h.settings).dumps(
        {
            "origin": h.settings.atlas_preview_origin,
            "bucket": "fixture-source",
            "key": "document.pdf",
            "version_id": "registered",
            "etag": "object-tag",
            "artifact_euid": h.art.euid,
            "access_receipt_euid": "access",
            **overrides,
        }
    )


@pytest.mark.parametrize(
    "change",
    [
        {"origin": "https://another.example.test"},
        {"artifact_euid": "another-file"},
        {"access_receipt_euid": ""},
        {"tampered": True},
        {"storage_scope": "other"},
    ],
)
def test_pdf_capability_scopes_exact_artifact_origin_and_read(h, change):
    h.storage.request_other = "storage_scope" in change
    token = "corrupt" if "tampered" in change else capability(h, **change)
    assert_status(403, pdf.raster, h.service, h.settings, h.art.euid, token)
    assert not h.storage.reads


@pytest.mark.parametrize(
    "variant,code",
    [
        ("private", 200),
        ("untrusted", 403),
        ("other", 403),
        ("unset", 503),
    ],
)
def test_signed_pdf_preview_private_application_origin_and_version(h, variant, code):
    @h.app.middleware("http")
    async def current_viewer(request, call_next):
        request.state.registry_principal = STAFF
        return await call_next(request)

    h.storage.body = sample_document("PDF")
    headers = {"origin": h.settings.atlas_preview_origin, "X-Private": "private"}
    token = capability(h)
    if variant == "untrusted":
        headers.pop("X-Private")
    if variant == "other":
        headers["origin"] = "https://foreign.example.test"
    if variant == "unset":
        h.settings.atlas_preview_origin = None
    response = h.http.post(
        f"/api/v1/records/{h.art.euid}/atlas-preview-image",
        json={"capability": token},
        headers=headers,
    )
    assert response.status_code == code
    if code == 200:
        assert (
            response.content.startswith(b"\x89PNG")
            and response.headers["referrer-policy"] == "no-referrer"
        )
        assert response.headers["cache-control"] == "private, no-store"
        assert h.storage.reads == [("fixture-source", "document.pdf", "registered", "object-tag")]
        assert h.storage.streams[0].closed
    else:
        assert not h.storage.reads


@pytest.mark.parametrize("max_size,status", [(3, 413), (2048, 422)])
def test_unrenderable_or_oversize_document_closes_original(monkeypatch, max_size, status):
    monkeypatch.setattr(documents, "MAX_PREVIEW_BYTES", max_size)
    stream = io.BytesIO(b"invalid document")
    assert_status(status, pdf.render_first_page, stream)
    assert stream.closed
