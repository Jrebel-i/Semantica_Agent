"""Release-local batch tokenization must reproduce the original card bytes."""

import pytest

from semantica_agent.modules.builds.lexicon import terms


@pytest.mark.parametrize("version", ["identifiers-v1", "v2"])
def test_batch_matches_single_card_order_case_duplicates_and_overlaps(version):
    from semantica_agent.modules.builds.lexicon import compile_terms

    words = ["X ß", "票量", "SS", "退票量", "退票", "票量", "", "ß", "gross.revenue", "a a", "aa"]
    batch = compile_terms(words, version)
    for text in ["退票量退票量 gross.Revenue ß", "X SS", "aaa a a", "", "SS", "票量", "无关"]:
        assert batch(text) == terms(text, words, version)
    assert compile_terms([], version)("退票量") == terms("退票量", [], version)


def test_many_cards_share_one_dictionary_pass():
    from semantica_agent.modules.builds.lexicon import compile_terms

    class Vocabulary(list):
        passes = 0

        def __iter__(self):
            self.passes += 1
            return super().__iter__()

    words = Vocabulary(f"项目{i}名称" for i in range(5000))
    batch = compile_terms(words, "v2")
    for i in range(100):
        assert f"项目{i}名称" in batch(f"核对项目{i}名称。")
    assert words.passes == 1
