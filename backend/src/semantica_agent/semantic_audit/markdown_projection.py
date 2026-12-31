"""Mask Markdown syntax for semantic checks, preserving frozen character offsets."""

import re
import string
import unicodedata

_BREAKS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_NON_BREAK = re.compile(f"[^{_BREAKS}]")
_SENTENCE_END = tuple(":：.。;；!?！？")
_HINT = re.compile(r"[*_`\[#]|~~|[+-][ \t]|[0-9]{1,9}[.)][ \t]")
_PREFIX = re.compile(r"[ \t]*(?:>[ \t]*)*")
_LIST = re.compile(r"(?:[-*+]|[0-9]{1,9}[.)])[ \t]+")
_HEADING = re.compile(r"#{1,6}[ \t]+")
_CLOSER = re.compile(r"(?<=[ \t])#+[ \t]*$")
_FENCE = re.compile(r"`{3,}|~{3,}")
_TOKEN = re.compile(
    rf"(?:\A|(?<=[{_BREAKS}]))(?P<marker>{_PREFIX.pattern}(?:{_LIST.pattern}|{_HEADING.pattern}))|"
    r"\\[!-/:-@\[-`{-~]|`+|\[|\]|\*+|_+|~{2,}"
)
_TITLE = re.compile(r"""[ \t]+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\([^()]*\))""")
_ANGLE = re.compile(r"<(?:\\[^\r\n]|[^<>\\\r\n])*>")


def _destination_stops(text: str, start: int, end: int) -> list[int]:
    """Index bare destination ends backwards, skipping each balanced group in O(1)."""
    stops = [end] * (end - start + 1)
    for i in range(end - 1, start - 1, -1):
        char = text[i]
        k = i - start
        if char == "\\" and i + 1 < end and text[i + 1] in string.punctuation:
            stops[k] = stops[k + 2]
        elif char == "(":
            close = stops[k + 1]
            stops[k] = stops[close + 1 - start] if close < end and text[close] == ")" else i
        elif char.isspace() or char in ")<":
            stops[k] = i
        else:
            stops[k] = stops[k + 1]
    return stops


def _link_end(text: str, pos: int, start: int, end: int, stops: list[int]) -> int | None:
    while pos < end and text[pos] in " \t":
        pos += 1
    if text.startswith("<", pos):
        angle = _ANGLE.match(text, pos, end)
        if not angle:
            return None
        pos = angle.end()
    else:
        pos = stops[pos - start]
        if pos < end and text[pos] == "(":
            return None
    if title := _TITLE.match(text, pos, end):
        pos = title.end()
    while pos < end and text[pos] in " \t":
        pos += 1
    return pos + 1 if pos < end and text[pos] == ")" else None


def _punctuation(char: str) -> bool:
    return char in string.punctuation or unicodedata.category(char)[0] in "PS"


def _possible_product(text: str, start: int, opening: int, pos: int, end: int) -> bool:
    left = opening - 1
    while left >= start and text[left].isspace():
        left -= 1
    while pos < end and text[pos].isspace():
        pos += 1
    return (
        left >= start
        and pos < end
        and (text[left].isalnum() or text[left] in "_)]}）］】%.")
        and (text[pos].isalnum() or text[pos] in "_([{（［【.+-")
    )


def _inline(text: str, out: list[str], start: int, end: int, markers: dict[int, int]) -> None:
    # A code span ends only at a run of exactly the opening width.
    ticks = {}
    next_tick = {}
    for run in reversed(list(re.finditer(r"`+", text[start:end]))):
        width = len(run[0])
        if width in ticks:
            next_tick[start + run.start()] = ticks[width]
        ticks[width] = start + run.end()

    stops = None
    brackets = []
    delimiters: list[tuple[str, int]] = []
    content_start = pos = start
    while token := _TOKEN.search(text, pos, end):
        left, pos = token.span()
        mark = token[0]
        if token.lastgroup == "marker":
            if left not in markers:
                continue
            out[left:pos] = " " * len(mark)
            closer = markers[left]
            if closer:
                while closer < end and text[closer] == "#":
                    out[closer] = " "
                    closer += 1
            content_start = pos
            brackets.clear()
            delimiters.clear()
        elif mark[0] == "`":
            pos = next_tick.get(left, pos)
        elif mark == "[":
            brackets.append((left, len(delimiters)))
        elif mark == "]" and brackets:
            opening, level = brackets.pop()
            if pos >= end or text[pos] != "(":
                continue
            if stops is None:
                stops = _destination_stops(text, start, end)
            stop = _link_end(text, pos + 1, start, end, stops)
            if stop:
                out[opening] = " "
                out[left:stop] = _NON_BREAK.sub(" ", text[left:stop])
                pos = stop
                del delimiters[level:]
        elif mark[0] in "*_~":
            if mark[0] == "~" and mark != "~~":
                continue
            before = text[left - 1] if left > start else " "
            after = text[pos] if pos < end else " "
            opens = not after.isspace() and (before.isspace() or _punctuation(before))
            closes = not before.isspace() and (after.isspace() or _punctuation(after))
            if mark[0] in "*_":
                opens &= before not in ")]}）］】"
                closes &= after not in "([{（［【"
            if closes and delimiters and delimiters[-1][0] == mark:
                _, opening = delimiters.pop()
                if mark == "*" and _possible_product(text, content_start, opening, pos, end):
                    continue
                out[opening : opening + len(mark)] = " " * len(mark)
                out[left:pos] = " " * len(mark)
            elif opens:
                delimiters.append((mark, left))


def project_markdown(text: str, *, line_start: bool = True) -> str:
    """Return a same-length comparison view. Keep evidence and code verbatim."""
    if not _HINT.search(text):
        return text
    out = list(text)
    fence = None
    markers: dict[int, int] = {}
    start = offset = 0
    allow_bullet = True
    for raw in text.splitlines(keepends=True):
        end = offset + len(raw)
        line = raw.rstrip(_BREAKS)
        prefix = _PREFIX.match(line)[0]
        depth = prefix.count(">")
        after_gt = prefix.rfind(">") + 1 if depth else 0
        indent_str = prefix[after_gt:]
        if depth and indent_str.startswith(" "):
            indent_str = indent_str[1:]
        indent = len(indent_str.expandtabs(4))
        run = _FENCE.match(line, len(prefix))
        if fence:
            container, max_indent, delimiter = fence
            if (
                depth == container
                and indent <= max_indent
                and run
                and run[0].startswith(delimiter)
                and not line[run.end() :].strip()
            ):
                fence = None
                allow_bullet = True
            start = end
        elif not line.strip():
            _inline(text, out, start, offset, markers)
            start = end
            allow_bullet = True
        elif offset or line_start:
            item = _LIST.match(line, len(prefix))
            heading = _HEADING.match(line, len(prefix))
            if item:
                run = _FENCE.match(line, item.end())
            if (
                run
                and (item or indent <= 3)
                and (run[0][0] == "~" or "`" not in line[run.end() :])
            ):
                _inline(text, out, start, offset, markers)
                base_indent = (
                    len(
                        line[after_gt : item.end()]
                        .removeprefix(" " if depth else "")
                        .expandtabs(4)
                    )
                    if item
                    else 0
                )
                fence = depth, base_indent + 3, run[0]
                start = end
            else:
                if item and not (allow_bullet or depth or item[0][0].isdigit()):
                    item = None
                if item or heading:
                    closer = heading and _CLOSER.search(line, heading.end())
                    markers[offset] = offset + closer.start() if closer else 0
                allow_bullet = bool(item or heading or line.rstrip().endswith(_SENTENCE_END))
        else:
            allow_bullet = line.rstrip().endswith(_SENTENCE_END)
        offset = end
    _inline(text, out, start, len(text), markers)
    return "".join(out)
