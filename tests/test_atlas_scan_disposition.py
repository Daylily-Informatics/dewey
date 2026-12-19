"""Atlas can remove a scan from new selections without deleting existing evidence."""

import json
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from dewey_service import atlas_custody as custody
from dewey_service.atlas_scan_ocr import OCR_RELATION
from tests.support.sharing_v12_fakes import row
from tests.test_atlas_document_contracts import (
    FIRST,
    HQ,
    OTHER,
    SECOND,
    FileRows,
    client,
    install_preview,
)
from tests.test_atlas_document_contracts import (
    h as h,
)

KEY = "fixture-retain-scan"
INSTRUCTION = "X-Atlas-Scan-Instruction"
HEADERS = {"Idempotency-Key": KEY, INSTRUCTION: "fixture-instruction"}


@pytest.fixture
def scan(h, monkeypatch):
    h.claims["operation_id"] = KEY
    h.path = f"/api/v1/atlas/artifacts/{h.art.euid}/ignore"
    h.instructions = []
    h.expected = {
        "artifact_euid": h.art.euid,
        "operation_id": KEY,
        "actor": h.actor.subject,
        "custody_tenant_id": HQ,
    }
    h.authorization = {"operation": "retain_ignored_scan", **h.expected}
    h.answer = lambda: httpx.Response(200, json=h.authorization)

    def resolve(request):
        assert request.method == "POST"
        assert str(request.url) == (
            "https://atlas.example.test/api/accessioning-v3/integrations/dewey/scan-dispositions/resolve"
        )
        assert request.headers[INSTRUCTION] == HEADERS[INSTRUCTION]
        assert not {"authorization", "cookie", "x-daylily-delegation"} & set(request.headers)
        h.instructions.append(json.loads(request.content))
        return h.answer()

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: async_client(transport=httpx.MockTransport(resolve), **kw),
    )

    def find(session, *, template_code, field, value):
        return next((record for record in h.rows if record.json_addl.get(field) == value), None)

    h.backend.find_by_json_field = find
    h.service._authorize_receipt_records = Mock()
    h.service._registry_record = Mock(wraps=h.service._registry_record)
    h.http = client(h, monkeypatch)
    return h


def test_ignore_preserves_original_registration_ocr_shares_and_preview(scan):
    h = scan
    share = h.share([h.art])
    ocr = h.add(row("storage_operation", "fixture-ocr", status="complete"))
    h.link(h.session, parent=h.art, child=ocr, relationship_type=OCR_RELATION)
    original = deepcopy([record.json_addl for record in h.rows])
    edges = list(h.edges)
    before = h.art.record_revision
    first = h.http.post(h.path, headers=HEADERS)
    assert first.status_code == 200, first.text
    h.service._registry_record.assert_called_once_with(
        h.session, h.art.euid, action="edit", lock=True
    )
    result = first.json()
    assert result["artifact_euid"] == h.art.euid
    assert result["retained"] is True and result["status"] == h.art.bstatus == "ignored"
    assert result["tenant_id"] == HQ
    assert h.art.record_revision == before + 1 and not h.art.is_deleted
    assert h.http.post(h.path, headers=HEADERS).json() == result
    assert h.instructions == [h.expected, h.expected]
    assert h.delegations == [("dewey.atlas-document.resolve", h.art.euid, "atlas")] * 2
    assert h.art.record_revision == before + 1
    assert [record.json_addl for record in h.rows[: len(original)]] == original
    assert h.edges[:-1] == edges
    file, receipt, relation = h.edges[-1]
    assert file is h.art and relation == "has_storage_operation"
    assert receipt.euid == result["receipt_euid"]
    assert (
        receipt.json_addl.items()
        >= {
            "operation": "dewey.atlas-document.ignore",
            "operation_id": KEY,
            "actor": h.actor.subject,
            "status": "complete",
            "previous_status": "active",
            "file_status": "ignored",
        }.items()
    )
    assert share.json_addl["status"] == "active" and ocr.json_addl["status"] == "complete"
    assert custody.registered_source(h.service, h.session, h.art, h.settings) is h.receipt
    install_preview(h, media="image/png")
    preview = h.http.post(f"/api/v1/records/{h.art.euid}/atlas-preview")
    assert preview.status_code == 200 and preview.json()["access_receipt_euid"] == "file-access"


def test_ignored_file_is_resolvable_but_excluded_from_search(scan):
    h = scan
    h.art.bstatus = "ignored"
    matches = FileRows([(h.art, HQ)])
    h.service._registry_query = lambda *args, **kwargs: matches
    path = f"/api/v1/atlas/artifacts/{h.art.euid}"
    assert h.http.get(path).json()["file_status"] == "ignored"
    h.art.bstatus = "deleted"
    assert h.http.get(path).status_code == 404
    matches = FileRows([])
    assert h.http.post("/api/v1/atlas/artifacts/search", json={}).json()["items"] == []
    clauses = [c.compile(dialect=postgresql.dialect()) for c in matches.criteria]
    assert any(
        "bstatus NOT IN" in str(c) and ["ignored", "deleted"] in c.params.values() for c in clauses
    )


@pytest.mark.parametrize(
    "variant", ["missing", "blank", "multiple", "cookie", "key", "scope", "issuer"]
)
def test_instruction_requires_one_credential_and_delegated_staff_scope(scan, variant):
    h = scan
    headers = dict(HEADERS)
    status = 401
    if variant == "missing":
        headers.pop(INSTRUCTION)
    elif variant == "blank":
        headers[INSTRUCTION] = ""
    elif variant == "multiple":
        headers = [*headers.items(), (INSTRUCTION, "duplicate")]
    elif variant == "cookie":
        headers["cookie"] = "fixture=value"
    elif variant == "key":
        headers["Idempotency-Key"] = "unrelated"
        status = 403
    elif variant == "scope":
        h.claims.pop("accession_staff_scope")
        status = 403
    else:
        h.settings.atlas_preview_origin = ""
        status = 503
    assert h.http.post(h.path, headers=headers).status_code == status
    assert not h.instructions and not h.locks and not h.commits


@pytest.mark.parametrize(
    "field", ["actor", "custody_tenant_id", "artifact_euid", "operation_id", "operation"]
)
def test_resolved_instruction_is_bound_to_the_exact_request(scan, field):
    scan.authorization[field] = "another"
    assert scan.http.post(scan.path, headers=HEADERS).status_code == 403
    assert scan.instructions == [scan.expected] and not scan.locks


@pytest.mark.parametrize(
    "answer,expected", [(401, 403), (403, 403), (302, 503), (500, 503), (200, 503)]
)
def test_refused_or_unavailable_instruction_never_changes_the_file(scan, answer, expected):
    scan.answer = lambda: httpx.Response(answer, content=b"invalid")
    assert scan.http.post(scan.path, headers=HEADERS).status_code == expected
    assert not scan.locks and scan.art.bstatus == "active"


@pytest.mark.parametrize(
    "variant,status",
    [
        ("readonly", 403),
        ("edit", 403),
        ("download", 403),
        ("outside", 403),
        ("partial", 403),
        ("prefix", 422),
        ("pdf", 422),
        ("metadata", 422),
        ("missing", 409),
        ("malformed", 409),
        ("provenance", 409),
        ("archived", 404),
        ("deleted", 404),
        ("soft_deleted", 404),
    ],
)
def test_ignore_requires_both_file_permissions_and_complete_current_custody(scan, variant, status):
    h = scan
    if variant == "readonly":
        h.actor = replace(h.actor, roles=("READ_ONLY",))
    elif variant == "edit":
        h.service._registry_record.side_effect = HTTPException(403, "No edit permission")
    elif variant == "download":
        h.query_rows = []
    elif variant == "outside":
        h.art.json_addl["atlas_custody_tenant_id"] = OTHER
    elif variant == "partial":
        h.art.json_addl["atlas_shared_customer_tenant_ids"] = [FIRST, SECOND]
        h.claims["accession_staff_scope"]["customer_tenant_ids"] = [FIRST]
    elif variant == "prefix":
        h.art.json_addl["storage_kind"] = "prefix"
    elif variant == "pdf":
        h.art.json_addl["content_type"] = "application/pdf"
    elif variant == "metadata":
        h.art.json_addl["content_type"] = []
    elif variant in {"missing", "malformed"}:
        h.art.json_addl["producer_system"] = "dewey"
        if variant == "missing":
            h.art.tenant_id = None
        else:
            h.art.json_addl["atlas_custody_tenant_id"] = ""
    elif variant == "provenance":
        h.art.json_addl["version_id"] = "replacement"
    elif variant == "soft_deleted":
        h.art.is_deleted = True
    else:
        h.art.bstatus = variant
    before = deepcopy(vars(h.art))
    assert h.http.post(h.path, headers=HEADERS).status_code == status
    assert vars(h.art) == before and not h.commits
    assert len(h.edges) == 1


def test_replay_requires_current_file_access_and_an_available_scan(scan):
    h = scan
    h.art.json_addl["producer_system"] = "dewey"
    h.art.tenant_id = UUID(FIRST)
    h.art.bstatus = "ignored"
    before = h.art.record_revision
    assert h.http.post(h.path, headers=HEADERS).status_code == 200
    assert h.art.record_revision == before
    h.query_rows = []
    assert h.http.post(h.path, headers=HEADERS).status_code == 403
    h.query_rows = [h.art]
    h.art.bstatus = "deleted"
    assert h.http.post(h.path, headers=HEADERS).status_code == 404
    assert h.commits == 1
