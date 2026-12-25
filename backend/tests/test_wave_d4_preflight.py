from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb

from semantica_agent.modules.documents.models import ZoneADocumentVersion, ZoneAMigrationTask
from semantica_agent.modules.documents.preflight import lint_zone_a_document

ZONE = "/api/v1/knowledge/proj_kb/zone-a"


def test_preflight_reports_generic_advisories_and_fingerprints_are_sensitive():
    lines = [
        {"line_no": 1, "text": "有效陈述", "section_id": "s1"},
        {"line_no": 2, "text": "TODO []() 参见外部上下文", "section_id": "s1"},
    ]
    sections = [{"section_id": "s1", "start_line": 1, "end_line": 2}]
    original = [dict(line) for line in lines]
    notices = lint_zone_a_document(lines, sections)
    assert [notice.code for notice in notices] == [
        "EMPTY_REFERENCE",
        "EXPLICIT_PLACEHOLDER",
        "MISSING_CONTEXT",
    ]
    assert all(notice.severity == "advisory" for notice in notices)
    assert len({notice.message for notice in notices}) == 3
    assert lines == original

    changed_text = lint_zone_a_document(
        [{"line_no": 2, "text": "TODO changed []() 参见外部上下文", "section_id": "s1"}],
        sections,
    )
    changed_line = lint_zone_a_document(
        [{"line_no": 3, "text": "TODO []() 参见外部上下文", "section_id": "s1"}],
        [{"section_id": "s1", "start_line": 1, "end_line": 3}],
    )
    assert changed_text[0].source_fingerprint != notices[0].source_fingerprint
    assert changed_line[0].source_fingerprint != notices[0].source_fingerprint


def test_preflight_stops_consuming_generator_at_64_notices():
    def line_stream():
        for n in range(1, 65):
            yield {"line_no": n, "text": "TBD", "section_id": "s"}
        raise RuntimeError("read past 64")

    notices = lint_zone_a_document(
        line_stream(), [{"section_id": "s", "start_line": 1, "end_line": 64}]
    )
    assert len(notices) == 64
    assert notices[0].start_line == 1 and notices[-1].start_line == 64


def test_document_detail_merges_advisory_preflight_without_mutating_persisted_state(kb):
    client, _ = kb
    content = (
        "# Section A\nValid statement.\nPending detail (待确认) []() 参见外部上下文\n".encode()
    )
    uploaded = client.post(
        ZONE + "/documents",
        files=[("files", ("sample.md", content, "text/markdown"))],
    )
    assert uploaded.status_code == 200, uploaded.text
    item = uploaded.json()["data"]["items"][0]
    doc_id = item["doc_id"]
    task_id = item["task_id"]

    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        version = db.query(ZoneADocumentVersion).filter_by(doc_id=doc_id).one()
        task = db.get(ZoneAMigrationTask, task_id)
        before_warnings = version.parser_warnings_json
        before_text = version.normalized_text
        before_sha = version.content_sha256
        task.verification_payload_json = (
            '{"review_notices":[{"code":"EXISTING","severity":"advisory","message":"kept"}]}'
        )

    response = client.get(f"{ZONE}/documents/{doc_id}")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    notice_codes = [entry["code"] for entry in data["review_notices"]]
    assert "EXISTING" in notice_codes
    assert {"EMPTY_REFERENCE", "EXPLICIT_PLACEHOLDER", "MISSING_CONTEXT"} <= set(notice_codes)
    assert all(
        entry["severity"] == "advisory"
        for entry in data["review_notices"]
        if entry["code"] in {"EMPTY_REFERENCE", "EXPLICIT_PLACEHOLDER", "MISSING_CONTEXT"}
    )

    with Session(engine) as db:
        version = db.query(ZoneADocumentVersion).filter_by(doc_id=doc_id).one()
        assert version.parser_warnings_json == before_warnings
        assert version.normalized_text == before_text
        assert version.content_sha256 == before_sha
