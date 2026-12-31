import pytest

from semantica_agent.modules.distillation.public_projection import PublicProse, project_public_prose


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


def test_whole_token_only_and_no_link_needs_no_source():
    assert project_public_prose(
        "secretary", source_text="", restricted_identifiers={"secret"}
    ) == PublicProse("secretary", ())
