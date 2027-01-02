import json

import pytest
from test_semantic_wire_v3 import frozen_source
from test_wave_g_structural_index import parse

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.modules.documents.structural_index import (
    _MAX_READONLY_CONTEXT_BYTES,
    build_structural_index,
)
from semantica_agent.semantic_audit.wire import EvidencePointer


def source_at(text, first, last=None):
    doc = parse(text)
    structure = build_structural_index(doc.lines, doc.sections, doc.file_format)
    last = last or first
    source = frozen_source("\n".join(r.text for r in doc.lines[first - 1 : last]), first=first)
    source["readonly_context"] = structure.readonly_context(doc.lines, first, last)
    return source


@pytest.mark.parametrize("value", [" []", " {}", ""])
def test_split_mapping_preserves_owned_value_and_only_inherits_parents(value):
    text = f"---\ntitle: 主题甲\nrelations:\n  other: 乙\n# hidden\n  related:{value}\n---"
    source = source_at(text, 6)
    source["mentions"][0].update(business_domain="主题甲", applicable_scope="relations")
    index = wire.Stage2EvidenceIndex([source])
    primary = index.source_payload(source)
    blind = index.source_payload(source, blind=True)
    assert primary.pop("mentions") == [{"mention_id": "u1"}]
    assert primary == blind
    assert blind["rows"] == [[6, f"  related:{value}"]]
    assert blind["readonly_context"] == {"heading_path": [[3, "relations:"]]}
    assert blind["document_context"]["subject"] == "主题甲"
    assert blind["document_context"]["attribution_only"] is True
    for hint in ("主题甲", "relations"):
        assert not index.grounds_context(source["id"], hint)
    with pytest.raises(ValueError, match="INVALID_RANGE"):
        index.resolve(source["id"], EvidencePointer(lines=[3, 3]))


def test_parent_chain_is_local_to_start_and_never_crosses_delimiters():
    text = "---\na:\n  b:\n    c: []\n  d: {}\ne: []\n---\n  f: []"
    assert source_at(text, 4)["readonly_context"] == {"heading_path": [[2, "a:"], [3, "  b:"]]}
    for first, last in [(3, 4), (5, 5)]:
        assert source_at(text, first, last)["readonly_context"] == {"heading_path": [[2, "a:"]]}
    for first, last in [(2, 4), (6, 6), (4, 8), (8, 8)]:
        assert not source_at(text, first, last)["readonly_context"]


@pytest.mark.parametrize("parent", ["a: # hidden", "db_a.tbl_a:", "col_a:", "a: |", "a: >"])
def test_unsafe_parents_and_scalar_contents_are_never_paths(parent):
    text = f"---\n{parent}\n  b:\n    c: []\n---"
    assert not source_at(text, 4)["readonly_context"]


def test_utf8_budget_includes_document_subject_and_drops_oversize_path_atomically():
    text = f"---\ntitle: {'甲' * 150}\n{'乙' * 600}:\n  {'丙' * 600}:\n    c: []\n---"
    context = source_at(text, 5)["readonly_context"]
    assert set(context) == {"document_context"}
    assert len(json.dumps(context, ensure_ascii=False).encode()) <= _MAX_READONLY_CONTEXT_BYTES
    small = source_at(text.replace("甲" * 150, "甲"), 5)
    assert len(small["readonly_context"]["heading_path"]) == 2
    small["readonly_context"]["heading_path"].append([4, "丁" * 600 + ":"])
    assert "readonly_context" not in verify._wire([small], blind=True)[0]


def test_indented_sequence_item_inherits_only_its_mapping_key():
    text = "---\nitems:\n  - 甲\n  - 乙\n---"
    assert source_at(text, 4)["readonly_context"] == {"heading_path": [[2, "items:"]]}


def test_parent_without_document_subject_cannot_supply_either_missing_field():
    source = source_at("---\nowners:\n  a: 甲\n  b: 乙\n---", 4)
    source["mentions"][0].update(business_domain="owners", applicable_scope="owners")
    index = wire.Stage2EvidenceIndex([source])
    assert not index.grounds_context(source["id"], "owners")
    assert index.source_payload(source)["mentions"] == [{"mention_id": "u1"}]
    assert index.source_payload(source)["readonly_context"] == {"heading_path": [[2, "owners:"]]}


def test_metadata_before_first_heading_uses_only_the_frontmatter_identity():
    text = "---\nname: 主题甲\n---\n\nx: []\ny: {}\n## 主题乙\nz: 丙"
    source = source_at(text, 5, 6)
    for blind in (True, False):
        row = verify._wire([source], blind=blind)[0]
        assert row["document_context"]["subject"] == "主题甲"
        assert "readonly_context" not in row
        assert row["rows"] == [[5, "x: []"], [6, "y: {}"]]
    assert source_at(text, 8)["readonly_context"] == {"heading_path": [[7, "## 主题乙"]]}


def test_leading_metadata_stops_at_body_and_does_not_ground_title_from_h1():
    text = (
        "---\ntitle: 主题甲\nkeywords: []\nstatus: 乙\nrisk_level: 丙\n---\n"
        "# 主题甲\nx: 丁\ny: 戊\n正文\nz: 己"
    )
    for first in (3, 4, 5, 8, 9):
        source = source_at(text, first)
        index = wire.Stage2EvidenceIndex([source])
        primary = verify._wire([source])[0]
        blind = verify._wire([source], blind=True)[0]
        assert primary.pop("mentions") == [{"mention_id": "u1"}]
        assert primary == blind
        assert blind["document_context"]["subject"] == "主题甲"
        assert not index.grounds_context(source["id"], "主题甲")
        if first > 6:
            assert blind["readonly_context"] == {"heading_path": [[7, "# 主题甲"]]}
        else:
            assert "readonly_context" not in blind
    for first in (7, 10, 11):
        assert "document_context" not in source_at(text, first)["readonly_context"]


@pytest.mark.parametrize(
    "subject", ["表：db_a.tbl_a", "col_a", "`a`", "WHERE a = 1", "sk-" + "a" * 14]
)
def test_unsafe_attribution_and_headings_are_filtered_before_projection(subject):
    source = frozen_source("x: []", first=6)
    source["readonly_context"] = {
        "heading_path": [[5, f"# {subject}"]],
        "document_context": dict(kind="title", line=2, subject=subject, attribution_only=True),
    }
    for blind in (True, False):
        row = verify._wire([source], blind=blind)[0]
        assert not {"readonly_context", "document_context"} & row.keys()
    if not subject.startswith("sk-"):
        text = f'---\ntitle: "{subject}"\nx: []\n---\n# {subject}\ny: []'
        for first in (3, 6):
            assert not source_at(text, first)["readonly_context"]


@pytest.mark.parametrize("leak", ["db_a.tbl_a", "col_a", "`absent`", "WHERE a = 1", "主题甲"])
def test_leaks_are_source_local_even_with_shared_parent_and_subject(leak):
    text = "---\ntitle: 主题甲\nowners:\n  a: 甲\n  b: 乙\n---"
    bad, good = sources = [source_at(text, n) for n in (4, 5)]
    claims = []
    for source, value in [(bad, leak), (good, "主题乙")]:
        rule = dict(
            target="主题乙",
            object=value,
            statement_type="definition",
            assertion=source["text"],
            business_domain="范围甲",
            applicable_scope="范围乙",
        )
        claims.append(
            dict(
                source_id=source["id"],
                lines=source["anchor"]["start_line"],
                rule=rule,
                mention_ids=["u1"],
            )
        )
    batch = verify.materialize_stage2_extract_v3(
        "主题乙", sources, dict(claims=claims), validate_public=False
    )
    assert verify._public_leaks_by_source(
        batch, set(), {s["id"]: s for s in sources}, target="主题乙"
    ) == {bad["id"]}


@pytest.mark.parametrize(
    "heading", ["## 筛选条件（WHERE）", "## GROUP BY 维度", "## 维度（GROUP BY）"]
)
def test_descriptive_sql_words_survive_markdown_projection(heading):
    source = source_at(f"{heading}\nAlpha includes X", 2)
    for blind in (True, False):
        assert verify._wire([source], blind=blind)[0]["readonly_context"] == {
            "heading_path": [[1, heading]]
        }


@pytest.mark.parametrize("subject", ["db . tbl", '"db"."tbl"'])
def test_qualified_references_never_reach_blind_context(subject):
    source = source_at(f"---\ntitle: '{subject}'\nx: []\n---\n# {subject}\ny: []", 6)
    assert not source["readonly_context"]
    source["readonly_context"] = {
        "heading_path": [[5, f"# {subject}"]],
        "document_context": dict(kind="title", line=2, subject=subject, attribution_only=True),
    }
    row = verify._wire([source], blind=True)[0]
    assert not {"document_context", "readonly_context"} & row.keys()


def extract_context(source, **fields):
    rule = dict(
        target="X",
        object="X",
        statement_type="definition",
        assertion=source["text"],
        business_domain="Beta",
        applicable_scope="Beta",
    )
    rule.update(fields)
    claim = dict(
        source_id=source["id"], lines=source["anchor"]["start_line"], rule=rule, mention_ids=["u1"]
    )
    return verify.materialize_stage2_extract_v3("X", [source], dict(claims=[claim]))


@pytest.mark.parametrize("field", ["business_domain", "applicable_scope"])
@pytest.mark.parametrize(
    "prefix", ["---\nAlpha:\n  ", "---\ntitle: Alpha\n", "---\ntitle: Alpha\n---\n# Alpha\n"]
)
def test_explicit_attribution_echo_requires_independent_support(field, prefix):
    def extract(value):
        source = source_at(f"{prefix}x: {value}\n---", prefix.count("\n") + 1)
        return extract_context(source, **{field: "Alpha"})

    batch = extract("Beta X")
    assert not batch.core_definitions
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON
    assert getattr(extract("Alpha Beta X").core_definitions[0].rule, field) == "Alpha"


@pytest.mark.parametrize(
    ("text", "first"),
    [
        ("## Not Alpha\n### col_a\nAlpha includes X", 3),
        ("---\ntitle: Not Alpha\n---\n# Not Alpha\nx: Alpha", 5),
    ],
)
def test_safe_heading_exclusion_vetoes_owned_text(text, first):
    source = source_at(text, first)
    source["mentions"][0]["business_domain"] = "Alpha"
    assert verify._wire([source])[0]["mentions"] == [{"mention_id": "u1"}]
    batch = extract_context(source, business_domain="未说明")
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON


def test_section_heading_can_independently_support_a_subject_token():
    source = frozen_source("Beta includes X")
    source["readonly_context"] = {
        "document_context": dict(
            kind="title", line=2, subject="Alpha guide", attribution_only=True
        ),
        "heading_path": [[4, "# Alpha guide"], [5, "## Alpha"]],
    }
    batch = extract_context(source, business_domain="Alpha")
    assert batch.core_definitions[0].rule.business_domain == "Alpha"


def test_unpublished_heading_path_still_vetoes_owned_context():
    source = frozen_source("Alpha includes X")
    source["readonly_context"] = {"heading_path": [[1, "## Not Alpha"], [2, "### col_a"]]}
    source["mentions"][0]["business_domain"] = "Alpha"
    row = verify._wire([source])[0]
    assert "readonly_context" not in row
    assert row["mentions"] == [{"mention_id": "u1"}]


def test_tab_separated_h1_keeps_leading_metadata_attribution_only():
    source = source_at("---\ntitle: Alpha\n---\n#\tAlpha\nx: []", 5)
    assert verify._wire([source], blind=True)[0]["document_context"]["subject"] == "Alpha"
    assert not wire.Stage2EvidenceIndex([source]).grounds_context(source["id"], "Alpha")


@pytest.mark.parametrize(
    ("key", "rows"),
    [
        ("heading_path", [[2, "a: # hidden"]]),
        ("heading_path", [[2, "other: private"]]),
        ("table_header", [[2, "| Alpha |"]]),
        ("table_header", [[2, "| Alpha |"], [3, "| private |"]]),
        ("table_header", [[2, "| Alpha |"], [3, "| --- | --- |"]]),
        ("table_header", [[2, "| Alpha |"], [4, "| --- |"]]),
    ],
)
def test_replayed_context_requires_structural_rows(key, rows):
    source = frozen_source("x: []")
    source["readonly_context"] = {key: rows}
    assert "readonly_context" not in verify._wire([source], blind=True)[0]


def test_projection_counts_usage_and_both_context_fields_in_utf8_budget():
    source = frozen_source("x: []")
    source["readonly_context"] = {
        "document_context": dict(kind="title", line=1, subject="甲" * 150, attribution_only=True),
        "heading_path": [[2, "乙" * 1150 + ":"]],
        "table_header": [[3, "| Alpha |"], [4, "| --- |"]],
    }
    row = verify._wire([source], blind=True)[0]
    assert row["readonly_context"] == {"table_header": source["readonly_context"]["table_header"]}
    context = {key: row[key] for key in ("document_context", "readonly_context")}
    assert len(json.dumps(context, ensure_ascii=False).encode()) <= _MAX_READONLY_CONTEXT_BYTES
