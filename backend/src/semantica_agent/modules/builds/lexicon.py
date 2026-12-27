"""Shared lexical normalization. Only the release's own vocabulary is consulted."""

import re
from collections.abc import Callable

_LEGACY = "identifiers-v1"
_BOUNDARY = "mixed-v3"
_SIGNED_OR_CJK = re.compile(
    r"(?<![A-Za-z0-9_.+-])[+-]?[A-Za-z0-9_]+(?:[.+-][A-Za-z0-9_]+)*|[一-鿿]+"
)


def _is_boundary_version(version: str) -> bool:
    return version == _BOUNDARY or version.startswith(_BOUNDARY + ":")


def _is_id_char(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch in "_+-")


def _is_alnum_or_under(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _has_boundary(searchable: str, start: int, end: int) -> bool:
    if start >= end:
        return True
    if _is_id_char(searchable[start]) and start > 0:
        prev = searchable[start - 1]
        if _is_id_char(prev) or (
            prev == "." and start >= 2 and _is_alnum_or_under(searchable[start - 2])
        ):
            return False
    if _is_id_char(searchable[end - 1]) and end < len(searchable):
        nxt = searchable[end]
        if _is_id_char(nxt) or (
            nxt == "." and end + 1 < len(searchable) and _is_alnum_or_under(searchable[end + 1])
        ):
            return False
    return True


def _contains_bounded(searchable: str, needle: str) -> bool:
    if not needle:
        return False
    pos = searchable.find(needle)
    while pos != -1:
        if _has_boundary(searchable, pos, pos + len(needle)):
            return True
        pos = searchable.find(needle, pos + 1)
    return False


def terms(text: str, dictionary: list[str], version: str) -> list[str]:
    if version == _LEGACY:
        return [*re.findall(r"\w+", text), *(term for term in dictionary if term in text)]
    result = {}
    folded = text.casefold()
    boundary = _is_boundary_version(version)
    pattern = _SIGNED_OR_CJK if boundary else re.compile(
        r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*|[一-鿿]+"
    )
    for word in pattern.findall(text):
        result[word.casefold()] = None
        if word[0] >= "一":
            for i in range(len(word) - 1):
                result[word[i : i + 2]] = None
        elif not boundary or (word[0] not in "+-" and "-" not in word and "+" not in word):
            for token in re.split(r"[_\.]|(?<=[a-z0-9])(?=[A-Z])", word):
                if token:
                    result[token.casefold()] = None
    for term in dictionary:
        needle = term.casefold()
        if not needle:
            continue
        if boundary:
            if _contains_bounded(folded, needle):
                result[needle] = None
        elif needle in folded:
            result[needle] = None
    return list(result)


def compile_terms(dictionary: list[str], version: str) -> Callable[[str], list[str]]:
    """Index a single projection's vocabulary. Keep original positions for card hashing."""
    legacy = version == _LEGACY
    boundary = _is_boundary_version(version)
    vocabulary = tuple(dictionary)
    root: dict = {}
    for position, term in enumerate(vocabulary):
        if boundary and not term:
            continue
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
                hits = node.get(None)
                if hits and (not boundary or _has_boundary(searchable, start, index + 1)):
                    positions.update(hits)
        matches = [vocabulary[i] for i in sorted(positions)]
        return terms(text, matches, version)

    return tokenize
