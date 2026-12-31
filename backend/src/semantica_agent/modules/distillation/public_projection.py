"""Project grounded Markdown links in business prose without rewriting qualifications."""

import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from urllib.parse import unquote

from semantica_agent.modules.semantics.extensions import rule_has_expression
from semantica_agent.semantic_audit.grounding import validate_public_content
from semantica_agent.semantic_audit.public_text import unsafe_public_text


@dataclass(frozen=True)
class PublicProse:
    text: str
    removed_destinations: tuple[str, ...]


def _closing(text: str, start: int, left: str, right: str) -> int | None:
    depth = 1
    escaped = False
    for index in range(start + 1, len(text)):
        char = text[index]
        if char in "\r\n":
            return None
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == left:
            depth += 1
        elif char == right:
            depth -= 1
            if not depth:
                return index
    return None


def _restricted(text: str, identifiers: Collection[str]) -> bool:
    folded = text.casefold()
    return any(
        re.search(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", folded, re.ASCII)
        for name in identifiers
        if name
    )


_DESTINATION = re.compile(
    r"(?:https?://|[./#?]|[A-Za-z0-9_~-]+[./#?])[A-Za-z0-9_~:/?#@!$&'*+,=%().-]+"
)


def project_public_prose(
    text: str, *, source_text: str, restricted_identifiers: Collection[str] = ()
) -> PublicProse | None:
    parts, removed = [], []
    offset = 0
    while (start := text.find("[", offset)) != -1:
        end = _closing(text, start, "[", "]")
        if end is None:
            return None
        parts.append(text[offset:start])
        label = text[start + 1 : end]
        if not text.startswith("(", end + 1):
            parts.append(text[start : end + 1])
            offset = end + 1
            continue
        close = _closing(text, end + 1, "(", ")")
        if (
            close is None
            or (start and text[start - 1] in "!\\")
            or not any(ch.isalnum() for ch in label)
            or "](" in label
        ):
            return None
        destination = text[end + 2 : close]
        if not _DESTINATION.fullmatch(destination):
            return None
        parts.append(label)
        removed.append(destination)
        offset = close + 1
    projected = ("".join(parts) + text[offset:]).strip()
    normalized = unicodedata.normalize("NFKC", projected)
    if (
        not any(ch.isalnum() for ch in projected)
        or (removed and text.strip() not in source_text)
        or re.search(
            r"`|~~~|\]\s*[\[(]|\[\s*\]|\.md(?![a-z0-9_])", unquote(normalized), re.I | re.ASCII
        )
        or (removed and projected.count("(") != projected.count(")"))
        or _restricted(normalized, restricted_identifiers)
        or validate_public_content(projected, restricted_identifiers=restricted_identifiers)
        or unsafe_public_text(projected)
        or rule_has_expression(projected)
    ):
        return None
    return PublicProse(projected, tuple(removed))
