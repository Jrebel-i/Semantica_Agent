"""Shared lexical normalization. Only the release's own vocabulary is consulted."""

import re


def terms(text: str, dictionary: list[str], version: str) -> list[str]:
    if version == "identifiers-v1":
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
