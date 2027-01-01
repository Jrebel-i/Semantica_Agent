"""Stage 1 replay for sentence, section and table ownership."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item

INVERSION = "NEGATION_INVERSION"
DRIFT = "FORMULA_OR_UNIT_DRIFT"


def _check(source, summary, kind="NEGATION", *, line=1, sibling=None, **fields):
    claims = [_claim(summary, line, **fields)]
    if sibling:
        claims.append(_claim(sibling, line))
    item = _item(line, kind, None, *range(1, len(claims) + 1))
    return _codes((span("s", source), claims, [item]))


@pytest.mark.parametrize("source", ["只取甲。乙不得取丙。", "仅用于甲，乙取丁。不能把丙移到戊。"])
def test_scope_stays_with_its_sentence(source):
    assert not _check(source, source)
    assert INVERSION in _check(source, source.replace("甲", "己"))


@pytest.mark.parametrize("change", ["乙取丙", "丙不得取乙", "丁不得取丙", "仅甲时，乙不得取丙"])
def test_sibling_cannot_authorize_a_changed_negative(change):
    source = "只取甲。乙不得取丙。"
    assert INVERSION in _check(source, "只取甲。" + change)


@pytest.mark.parametrize(
    "change", ["乙取丙", "丙不得取乙", "丁不得取丙", "乙取丙和丁", "乙可取丙或丁", "乙可取丁或丙"]
)
def test_each_linked_assertion_must_preserve_the_relation(change):
    source = "只取甲。乙不得取丙。"
    assert INVERSION in _check(source, source, sibling=change)
    assert INVERSION in _check(source, source + change + "。")


def test_faithful_siblings_can_repeat_the_same_relation():
    source = "只取甲。乙不得取丙。"
    assert not _check(source, source, sibling="乙不能取丙")


def test_sibling_scope_cannot_replace_a_dropped_condition():
    source = "只取甲。仅乙时，丙不得取丁。"
    assert not _check(source, source)
    assert INVERSION in _check(source, "只取甲。丙不得取丁。")
    assert INVERSION in _check(source, "仅乙时，只取甲。丙不得取丁。")
    assert INVERSION in _check(source, "只取甲。丙不得取丁，且仅乙时，甲取己。")
    assert INVERSION in _check(source, "只取甲。仅乙时，甲取己，丙不得取丁。")
    assert INVERSION in _check(source, source, sibling="丙不得取丁。")
    assert INVERSION in _check(source, source + "丙不得取丁。")
    assert not _check(source, source, sibling="仅乙时，丙不得取丁。")
    assert not _check(source, "只取甲。丙不得取丁。", conditions=["仅乙时"])


def test_sibling_scope_on_another_owned_line():
    source = "只取甲。\n乙不得取丙。"
    item = _item(2, "NEGATION", None, start=1)
    assert not _codes((span("s", source), [_claim(source, 1, 2)], [item]))


@pytest.mark.parametrize("operator", ["&", "|", "^", "~", "="])
def test_code_cannot_fuse_operators(operator):
    source = f"甲不得取x{operator}`{operator}y`"
    assert INVERSION in _check(source, source.replace("`", ""))
    assert not _check(source, source)


@pytest.mark.parametrize("raw,changed", [("Ａ", "A"), ("不能", "不得"), ("计入", "纳入")])
def test_quoted_payload_is_verbatim(raw, changed):
    source = f"只取甲。乙不得取`x = '{raw}'`。"
    assert not _check(source, source.replace("`", ""))
    assert INVERSION in _check(source, source.replace(raw, changed))


def test_code_punctuation_and_delimiter_width():
    assert INVERSION in _check("甲不得取`x.`", "甲不得取x")
    assert not _check("甲不得取`x.`", "甲不得取x.")
    assert not _check("甲不得取```x```。", "甲不得取x。")
    assert INVERSION in _check("甲不得取```x``。", "甲不得取x。")


def test_code_boundaries_and_quoted_payloads():
    source = "甲不得取`x`和`f('A B')`。"
    assert not _check(source, "甲不得取x和`f('A B')`。")
    assert INVERSION in _check(source, "甲不得取x和f('AB')。")
    assert INVERSION in _check("甲不得取a`b`", "甲不得取ab")
    assert INVERSION in _check("甲不得取x<`=y`", "甲不得取x<=y")
    assert INVERSION in _check("甲不得取'`x`'", "甲不得取'x'")


@pytest.mark.parametrize("body", ["a_b", "SUM(DISTINCT x)", "f(x - y, 'A B')", "x = '甲'"])
def test_inline_code_presentation(body):
    source = f"甲不得取`{body}`。"
    assert not _check(source, source.replace("`", ""))
    assert INVERSION in _check(source, source, sibling=f"甲取{body}")


@pytest.mark.parametrize(
    "changed",
    [
        "SUM(x - y, 'A')",
        "SUM(DISTINCT x y, 'A')",
        "SUM(DISTINCT x + y, 'A')",
        "SUM(DISTINCT x - y, 'B')",
        "SUM(DISTINCT x - y, A)",
    ],
)
def test_inline_code_tokens_are_required(changed):
    assert INVERSION in _check("甲不得取`SUM(DISTINCT x - y, 'A')`", "甲不得取" + changed)


@pytest.mark.parametrize("table", [False, True])
def test_enclosing_sections(table):
    prefix = "# 旧\n## 前\n# 外\n## 内\n说明\n~~~\n# 假\n~~~\n| 甲 | 乙 |\n|---|---|\n"
    row = "| x = 'A' | 丙 |" if table else "甲不得取乙"
    source = prefix + row + "\n## 后"
    kind = "FACT" if table else "NEGATION"
    for scope in ["内", "外", "## 内"]:
        assert not _check(source, row, kind, line=11, scope=scope)
    for scope in ["旧", "前", "假", "后", "说明"]:
        assert (DRIFT if table else INVERSION) in _check(source, row, kind, line=11, scope=scope)


def test_peer_heading_closes_scope():
    source = "## 甲节\n## 乙节\n正文\n甲不得取乙"
    assert INVERSION in _check(source, "甲不得取乙", line=4, scope="甲节")


@pytest.mark.parametrize("marker", ["#", "##"])
def test_heading_on_evidence_line_closes_previous_section(marker):
    source = f"## 甲节\n正文\n{marker} 甲不得取乙"
    assert INVERSION in _check(source, "甲不得取乙", line=3, scope="甲节")
    assert not _check(source, "甲不得取乙", line=3, scope="甲不得取乙")


@pytest.mark.parametrize("underline", ["---", "==="])
@pytest.mark.parametrize("table", [False, True])
def test_setext_section_owns_following_evidence(underline, table):
    row = "| x = 'A' | 丙 |" if table else "甲不得取乙"
    prefix = f"## 甲节\n乙节\n{underline}\n~~~\n假节\n---\n~~~\n"
    if table:
        prefix += "| 甲 | 乙 |\n|---|---|\n"
    kind = "FACT" if table else "NEGATION"
    line = prefix.count("\n") + 1
    assert not _check(prefix + row, row, kind, line=line, scope="乙节")
    for scope in ("甲节", "假节", "乙"):
        codes = _check(prefix + row, row, kind, line=line, scope=scope)
        assert (DRIFT if table else INVERSION) in codes


EXAMPLE = "甲为 `a - b ≈ c`，例如 -7、+4、3。"


@pytest.mark.parametrize("changed", ["y = -7，x = +4", "x > -7，y = +4", "x = -7，y = -4"])
def test_example_operands_stay_with_their_values(changed):
    source = "甲 `a ≈ b`；例如 x = -7，y = +4。"
    assert DRIFT in _check(source, "甲 a ≈ b；例如 " + changed + "。", "FORMULA")


@pytest.mark.parametrize(
    "source,changed",
    [
        ("甲 `a ≈ +4`。", "甲 a ≈ 4。"),
        ("甲 `a ≈ b`，乙 `x`。", "甲 a ≈ b，乙 y。"),
        ("甲 `a ≈ b`；例如 x = -7，y = +4。", "甲 a ≈ b；例如 x = -7。"),
    ],
)
def test_approximation_allows_only_delimiter_removal(source, changed):
    assert not _check(source, source.replace("`", ""), "FORMULA")
    assert DRIFT in _check(source, changed, "FORMULA")


def test_approximation_order_and_incomplete_spans():
    assert DRIFT in _check("`a ≈ b`，`c ≈ d`", "c ≈ d，a ≈ b", "FORMULA")
    assert DRIFT in _check("甲 `a - ≈ c`。", "甲 a - ≈ c。", "FORMULA")
    assert DRIFT in _check("甲 `a - b` ≈ c。", "甲 a - b ≈ c。", "FORMULA")


def test_embedded_approximation():
    assert not _check(EXAMPLE, EXAMPLE.replace("`", ""), "FORMULA")
    assert not _check("甲 `a - b ≈ -c`。", "甲 a - b ≈ -c。", "FORMULA")
    source = "甲 `a - b ≈ c`，乙 `b - a ≈ d`。"
    assert not _check(source, source.replace("`", ""), "FORMULA")


@pytest.mark.parametrize(
    "old,new", [("≈", "="), ("a - b", "b - a"), ("c", "-c"), ("-7", "7"), ("+4", "+5")]
)
def test_approximation_preserves_order_and_examples(old, new):
    assert DRIFT in _check(EXAMPLE, EXAMPLE.replace("`", "").replace(old, new), "FORMULA")


TABLE = "| 甲 | 乙 | 丙 | 丁 |\n|---|---|---|---|\n| x_y | x_y = 'A' | 4 | 100.0% |"
PROSE = "甲x_y，乙x_y = 'A'，丙4，丁100.0%"


def test_adjacent_exact_cells():
    assert not _check(TABLE, PROSE, "FACT", line=3)


@pytest.mark.parametrize(
    "old,new", [("100.0%", "100%"), ("丙4，", ""), ("'A'", "'B'"), ("甲x_y", "甲x_z")]
)
def test_adjacent_cells_require_exact_coverage(old, new):
    assert DRIFT in _check(TABLE, PROSE.replace(old, new), "FACT", line=3)


def test_ambiguous_label_separator():
    source = "| 甲 | : | 丙 |\n|---|---|---|\n| x = 'A' | y | z |"
    assert DRIFT in _check(source, "甲x = 'A' : : y 丙z", "FACT", line=3)


def test_r1_heading_derived_structured_condition_remains_valid():
    source = "## 当甲状态生效时\n乙不得执行丙。"
    assert not _check(source, "乙不得执行丙。", "NEGATION", line=2, conditions=["当甲状态生效时"])


def test_r2_distinct_conditions_sharing_identical_prohibition_pass():
    line1 = "当甲状态生效时，乙不得执行丙。"
    line2 = "当丁校验未通过时，乙不得执行丙。"
    source = f"{line1}\n{line2}"
    c1 = _claim(line1, 1)
    c2 = _claim(line2, 2)
    item = (
        {
            "kind": "NEGATION",
            "polarity": "NEUTRAL",
            "evidence": {"lines": [1, 2]},
            "value_or_operator": None,
        },
        ["m1", "m2"],
    )
    assert not _codes((span("s", source, 1), [c1, c2], [item]))
