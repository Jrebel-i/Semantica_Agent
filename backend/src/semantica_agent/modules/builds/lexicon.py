"""Shared lexical normalization. Only the release's own vocabulary is consulted."""

import re
from collections.abc import Callable

_LEGACY = "identifiers-v1"


def terms(text: str, dictionary: list[str], version: str) -> list[str]:
    if version == _LEGACY:
        return [*re.findall(r"\w+", text), *(term for term in dictionary if term in text)]
    result = {}
    folded = text.casefold()
    for word in re.findall(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*|[一-鿿]+", text):
        result[word.casefold()] = None
        if word[0] >= "一":
            for i in range(len(word) - 1):
                result[word[i : i + 2]] = None
        else:
            for token in re.split(r"[_\.]|(?<=[a-z0-9])(?=[A-Z])", word):
                if token:
                    result[token.casefold()] = None
    for term in dictionary:
        if term and term.casefold() in folded:
            result[term.casefold()] = None
    return list(result)


def compile_terms(dictionary: list[str], version: str) -> Callable[[str], list[str]]:
    """Index a single projection's vocabulary. Keep original positions for card hashing."""
    legacy = version == _LEGACY
    vocabulary = tuple(dictionary)
    root: dict = {}
    for position, term in enumerate(vocabulary):
        node = root
        for char in term if legacy else term.casefold():
            node = node.setdefault(char, {})
        node.setdefault(None, []).append(position)

    def tokenize(text: str) -> list[str]:
        searchable = text if legacy else text.casefold()
        # Empty entries match even the empty string in the legacy tokenizer.
        positions = set(root.get(None, ()))
        for start in range(len(searchable)):
            node = root
            for index in range(start, len(searchable)):
                node = node.get(searchable[index])
                if node is None:
                    break
                positions.update(node.get(None, ()))
        matches = [vocabulary[i] for i in sorted(positions)]
        return terms(text, matches, version)

    return tokenize
