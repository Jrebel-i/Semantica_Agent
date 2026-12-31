import pytest

from semantica_agent.modules.distillation.public_projection import PublicProse, project_public_prose


@pytest.mark.parametrize(
    "text", ["不含[乙](b.md)，仅限[甲](a.md)", "不含[甲](a.md)，仅限[甲](a.md)"]
)
def test_link_order_and_multiplicity_are_grounded(text):
    assert project_public_prose(text, source_text="不含[甲](a.md)，仅限[乙](b.md)") is None


@pytest.mark.parametrize(
    "path", ["./说明.md", "../../dir/中文文档.md", "./résumé.md", "資料/例.md"]
)
def test_unicode_destinations(path):
    text = f"[Label]({path})"
    assert project_public_prose(text, source_text=text) == PublicProse("Label", (path,))


@pytest.mark.parametrize("path", ["./说明.md 不含乙", "资料/文[注].md", "./例(文.md"])
def test_invalid_unicode_destinations(path):
    text = f"[Label]({path})"
    assert project_public_prose(text, source_text=text) is None


def test_only_destinations_are_removed():
    text = "  不包括[甲类](../a/(v(1)).md)，仅限[乙类](private/b.md#x)！  "
    assert project_public_prose(text, source_text="前文\n" + text) == PublicProse(
        "不包括甲类，仅限乙类！", ("../a/(v(1)).md", "private/b.md#x")
    )


@pytest.mark.parametrize("source", ["", "[Other](a.md)", "[Visible](b.md)"])
def test_link_needs_verbatim_source(source):
    assert project_public_prose("[Visible](a.md)", source_text=source) is None


@pytest.mark.parametrize(
    "text",
    [
        " ",
        "—",
        "[]()",
        "[甲][注]",
        "[正文][]",
        "见[甲](a.md 不含乙)",
        "见[甲](不含乙)",
        "见[甲](a[注].md)",
        "前文[...](a.md)",
        "[x](a(b)",
        "[x](a))",
        "bad](a)",
        "[x](a) and [y](b",
        "[[x](a)](b)",
        "see ../内部.md#y",
        "`code`",
        "```sql\nx\n```",
        "x > 3",
        "SUM(x)",
        "select x",
        "a.b",
        "https://internal",
        "[Secret](a)",
        "值为SECRET。",
        "only secret here",
        "[visible](a) secret",
        "doc_private",
    ],
)
def test_unsafe_or_ambiguous_text_is_refused(text):
    assert project_public_prose(text, source_text=text, restricted_identifiers={"secret"}) is None


def test_link_grounding_requires_a_single_excerpt():
    lines = ["See [Value](a.md)", "Only approved values"]
    text = "\n".join(lines)
    assert project_public_prose(text, source_text=lines) is None
    assert project_public_prose(text, source_text=[text]) == PublicProse(
        "See Value\nOnly approved values", ("a.md",)
    )


@pytest.mark.parametrize("text", ["Hidden", "`code`", "[Value][Ref]", "[Value] (a.md)", "a.md"])
def test_narrative_expression_permission_keeps_public_guards(text):
    assert project_public_prose(
        text, source_text=text, restricted_identifiers={"Hidden"}, allow_expression=True
    ) is None


def test_whole_token_only_and_no_link_needs_no_source():
    assert project_public_prose(
        "secretary", source_text="", restricted_identifiers={"secret"}
    ) == PublicProse("secretary", ())
