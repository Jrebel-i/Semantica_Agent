"""Public, inert Markdown. Source evidence never enters the file projection."""

import hashlib
import html
import re

PART = r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*"
TOPIC = re.compile(rf"knowledge/({PART})/({PART})\.md")
HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.+)")
UNSAFE = re.compile(
    r"<\s*/?\s*[a-z!]|!\s*\[|\bon[a-z]+\s*=|(?<![a-z0-9_])(?:javascript|data):|\{\{\s*(?:include|knowledge:)",
    re.I | re.ASCII,
)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def parse_topic(path: str, text: str) -> dict:
    from .native import Invalid, check_scalars

    match = TOPIC.fullmatch(path)
    if not match or not isinstance(text, str):
        raise Invalid("file_path", "专题需提供合法路径和原始 Markdown")
    ref = "knowledge:" + "__".join(match.groups())
    check_scalars(ref)
    check_scalars(html.unescape(text))
    if (
        len(ref) > 192
        or re.match(r"^[\s\ufeff]*---(?:\s|$)", text)
        or UNSAFE.search(html.unescape(text))
    ):
        raise Invalid("$", "专题只接受无文档头、HTML、脚本或嵌入资源的纯 Markdown")
    headings = []
    sections = []
    title = None
    lines = text.split("\n")
    start = None
    for number, raw in enumerate([*lines, ""], 1):
        line = raw.removesuffix("\r")
        heading = HEADING.fullmatch(line)
        if not heading and line.strip():
            if start is None:
                start = number
            continue
        if start is not None:
            content = "\n".join(lines[start - 1 : number - 1]).removesuffix("\r")
            sections.append(
                dict(
                    section_anchor=f"p{len(sections) + 1}",
                    heading_path=[h for _, h in headings],
                    start_line=start,
                    end_line=number - 1,
                    content_sha256=sha(content),
                )
            )
            start = None
        if heading:
            level = len(heading[1])
            label = re.sub(r"\s+#+\s*$", "", heading[2]).strip()
            if not label:
                raise Invalid("$", "标题不能为空")
            if level == 1 and title is None:
                title = label
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, label))
    if not title or len(title) > 256 or not sections:
        raise Invalid("$", "专题须有一级标题和正文段落")
    return dict(
        ref=ref, display_name=title, markdown=text, content_sha256=sha(text), sections=sections
    )
