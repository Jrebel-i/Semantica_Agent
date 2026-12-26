"""Release-local batch tokenization must reproduce the original card bytes."""

import pytest

from semantica_agent.modules.builds.lexicon import terms


@pytest.mark.parametrize("version", ["identifiers-v1", "v2", "mixed-v3"])
def test_batch_matches_single_card_order_case_duplicates_and_overlaps(version):
    from semantica_agent.modules.builds.lexicon import compile_terms

    words = ["X ß", "票量", "SS", "退票量", "退票", "票量", "", "ß", "gross.revenue", "a a", "aa"]
    batch = compile_terms(words, version)
    for text in ["退票量退票量 gross.Revenue ß", "X SS", "aaa a a", "", "SS", "票量", "无关"]:
        assert batch(text) == terms(text, words, version)
    assert compile_terms([], version)("退票量") == terms("退票量", [], version)


@pytest.mark.parametrize("count", [0, 1, 100])
def test_many_cards_share_one_dictionary_pass(count):
    from semantica_agent.modules.builds.pg_store import _project

    class Vocabulary(list):
        passes = 0

        def __iter__(self):
            self.passes += 1
            return super().__iter__()

    words = [f"项目{i}名称" for i in range(5000)]
    vocabulary = Vocabulary(words)
    chunks = [
        dict(id=str(i), source="doc", heading_path=["汇总"], text=f"核对项目{i}名称。")
        for i in range(count)
    ]
    projection = _project(
        dict(
            index_config=dict(
                backend="postgresql",
                model="test",
                model_version="1",
                dim=2,
                preprocessing_version="1",
                tokenizer_version="v2",
                card_version="1",
            ),
            policy=dict(project_type="knowledge_only"),
            graph=[dict(id="doc", kind="knowledge", name="目录")],
            dictionary=vocabulary,
            chunks=chunks,
        )
    )
    # #115. Going back to per-card compilation produces the same tokens but N scans.
    assert vocabulary.passes == (1 if count else 0)
    assert len(projection.cards) == count
    by_body = {card["body"]: card["tokens"] for card in projection.cards.values()}
    for i, chunk in enumerate(chunks):
        tokens = by_body[chunk["text"]]
        assert f"项目{i}名称" in tokens.split()
        assert tokens == " ".join(terms("目录 doc 汇总 " + chunk["text"], words, "v2"))


def test_mixed_v3_preserves_identifier_and_sign_boundaries():
    from semantica_agent.modules.builds.lexicon import compile_terms

    dictionary = ["GMV", "-1", "+1", "1", "ORD-2026-01", "安卓端"]
    batch = compile_terms(dictionary, "mixed-v3")
    for text, must_have, must_not in (
        ("统计安卓端GMV2", {"gmv2", "安卓端"}, {"gmv"}),
        ("统计GMV", {"gmv"}, {"gmv2"}),
        ("状态为-1", {"-1"}, {"1", "+1"}),
        ("状态为+1", {"+1"}, {"1", "-1"}),
        ("状态为1", {"1"}, {"-1", "+1"}),
        ("查询ORD-2026-01", {"ord-2026-01"}, {"2026", "01"}),
    ):
        tokens = set(terms(text, dictionary, "mixed-v3"))
        assert batch(text) == terms(text, dictionary, "mixed-v3")
        assert must_have <= tokens
        assert not (must_not & tokens)
