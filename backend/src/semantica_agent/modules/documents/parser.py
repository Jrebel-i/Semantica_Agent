"""Deterministic parsers, path validation, and sensitive content scanner for Zone A docs."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Literal

from semantica_agent.core.errors import AppError

PARSER_VERSION = "zone_a_parser_v2"

DocumentFormat = Literal["markdown", "pdf", "docx"]

_MAX_DOCX_ENTRIES = 500
_MAX_COMPRESSION_RATIO = 100
_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

_SENSITIVE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("API_KEY_PATTERN", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}")),
    ("AWS_ACCESS_KEY_PATTERN", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("PRIVATE_KEY_PATTERN", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "JWT_TOKEN_PATTERN",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "SECRET_ASSIGNMENT_PATTERN",
        re.compile(
            r"(?i)\b(?:api_key|secret_key|password|dtb_dev_key|client_secret|access_token)"
            r"\s*[:=]\s*['\"]?[A-Za-z0-9_!@#$%^&*.-]{8,}"
        ),
    ),
)

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_MD_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_MD_LINK_RE = re.compile(r"(?<!!)\[([^\[\]]+)\]\(([^)\s]+)\)")
_MD_DOC_CITE_RE = re.compile(r"《([^《》\n]{1,120})》")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{0,}:?\s*$")
_MD_SOFT_ANCHOR_RE = re.compile(r"^\s*(?:\*\*[^*\n]{2,80}\*\*|\d+\.\s+\S+)")
_DOCX_HEADING_RE = re.compile(r"^(?:heading\s*|标题\s*)([1-6])$", re.IGNORECASE)
_PDF_HEADING_RE = re.compile(
    r"^(?:#{1,6}\s+|第[一二三四五六七八九十0-9]+[章节条]\s*|[0-9]+(?:\.[0-9]+)*\s+\S+)"
)


@dataclass(frozen=True)
class ParsedLine:
    """Single indexed line in a normalized Zone A document version."""

    line_no: int
    text: str
    section_id: str
    page_number: int | None = None
    paragraph_index: int | None = None


@dataclass(frozen=True)
class ParsedSection:
    """Section heading / anchor spanning `[start_line, end_line]`."""

    section_id: str
    title: str
    level: int
    start_line: int
    end_line: int
    page_number: int | None = None
    paragraph_index: int | None = None
    occurrence: int = 1


@dataclass(frozen=True)
class ParsedDocument:
    """Normalized Zone A document text alongside section and location indexes."""

    title: str
    file_format: DocumentFormat
    normalized_text: str
    lines: list[ParsedLine]
    sections: list[ParsedSection]
    outbound_hints: list[dict[str, Any]] = field(default_factory=list)
    parser_warnings: list[dict[str, Any]] = field(default_factory=list)
    table_blocks: list[dict[str, Any]] = field(default_factory=list)


def normalize_folder_path(raw: str) -> str:
    """Validate and normalize a relative Zone A multi-level folder path."""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if "\x00" in cleaned or "\\" in cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise AppError(
            status_code=422,
            code="DOC_INVALID_PATH",
            message="Folder path contains illegal control or separator characters",
        )
    trimmed = cleaned.strip("/")
    if not trimmed:
        return ""
    if "//" in trimmed or len(trimmed) > 240:
        raise AppError(
            status_code=422,
            code="DOC_INVALID_PATH",
            message="Folder path syntax or length is invalid",
        )
    segments = trimmed.split("/")
    if len(segments) > 8:
        raise AppError(
            status_code=422,
            code="DOC_INVALID_PATH",
            message="Folder nesting exceeds maximum depth of 8 levels",
        )
    for seg in segments:
        if not seg or seg in {".", ".."} or len(seg) > 80:
            raise AppError(
                status_code=422,
                code="DOC_INVALID_PATH",
                message=f"Illegal folder segment '{seg}'",
            )
    return "/".join(segments)


def validate_filename(raw_name: str) -> tuple[str, DocumentFormat]:
    """Validate uploaded filename without directory traversal and infer allowed format."""
    cleaned = raw_name.strip()
    if (
        not cleaned
        or len(cleaned) > 180
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or ".." in cleaned
        or cleaned.startswith(".")
        or any(ord(ch) < 32 for ch in cleaned)
    ):
        raise AppError(
            status_code=422,
            code="DOC_INVALID_PATH",
            message="Filename contains illegal characters or directory traversal",
        )
    lower = cleaned.lower()
    if lower.endswith(".md") or lower.endswith(".markdown"):
        return cleaned, "markdown"
    if lower.endswith(".pdf"):
        return cleaned, "pdf"
    if lower.endswith(".docx"):
        return cleaned, "docx"
    raise AppError(
        status_code=422,
        code="DOC_UNSUPPORTED_FORMAT",
        message="Only Markdown (.md/.markdown), PDF (.pdf), and Word (.docx) files are supported",
    )


def scan_sensitive_content(lines: list[ParsedLine]) -> tuple[str, int] | None:
    """Detect unredacted credentials or tokens, returning only rule name and line number."""
    for line in lines:
        for rule_name, pattern in _SENSITIVE_RULES:
            if pattern.search(line.text):
                return rule_name, line.line_no
    return None


def _finalize_sections(
    raw_sections: list[tuple[str, int, int, int | None, int | None]],
    total_lines: int,
) -> list[ParsedSection]:
    if total_lines == 0:
        return []
    if not raw_sections:
        return [
            ParsedSection(
                section_id="sec_1",
                title="正文",
                level=1,
                start_line=1,
                end_line=total_lines,
                occurrence=1,
            )
        ]

    title_counts: dict[str, int] = {}
    sections: list[ParsedSection] = []
    for idx, (title, level, start_line, page_no, para_idx) in enumerate(raw_sections):
        next_start = raw_sections[idx + 1][2] if idx + 1 < len(raw_sections) else total_lines + 1
        end_line = max(start_line, next_start - 1)
        occ = title_counts.get(title, 0) + 1
        title_counts[title] = occ
        sections.append(
            ParsedSection(
                section_id=f"sec_{idx + 1}",
                title=title,
                level=level,
                start_line=start_line,
                end_line=end_line,
                page_number=page_no,
                paragraph_index=para_idx,
                occurrence=occ,
            )
        )
    return sections


def _parse_markdown(filename: str, raw: bytes) -> ParsedDocument:
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise AppError(
            status_code=422,
            code="DOC_PARSE_ERROR",
            message="Markdown file is not valid UTF-8 text",
        ) from exc

    raw_lines = decoded.splitlines()
    if not any(line.strip() for line in raw_lines):
        raise AppError(
            status_code=422,
            code="DOC_NO_READABLE_TEXT",
            message="Markdown file contains no readable text",
        )

    raw_sections: list[tuple[str, int, int, int | None, int | None]] = []
    temp_lines: list[tuple[int, str, str]] = []
    outbound_hints: list[dict[str, Any]] = []
    parser_warnings: list[dict[str, Any]] = []
    table_blocks: list[dict[str, Any]] = []
    current_sec = "sec_1"
    last_sec_start = 1

    fence_char: str | None = None
    fence_len = 0
    fence_open_line = 0

    for idx, line in enumerate(raw_lines, start=1):
        if fence_char is not None:
            stripped = line.strip()
            if len(stripped) >= fence_len and set(stripped) == {fence_char}:
                fence_char = None
                fence_len = 0
                fence_open_line = 0
            temp_lines.append((idx, line, current_sec))
            continue

        fence_match = _MD_FENCE_OPEN_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            fence_open_line = idx
            temp_lines.append((idx, line, current_sec))
            continue

        match = _MD_HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            heading_title = match.group(2).strip()
            sec_id = f"sec_{len(raw_sections) + 1}"
            raw_sections.append((heading_title, level, idx, None, None))
            current_sec = sec_id
            last_sec_start = idx
        elif idx - last_sec_start >= 120 and _MD_SOFT_ANCHOR_RE.match(line):
            soft_title = line.strip().strip("*").strip()[:80]
            sec_id = f"sec_{len(raw_sections) + 1}"
            raw_sections.append((soft_title, 2, idx, None, None))
            current_sec = sec_id
            last_sec_start = idx

        # Extract outbound hints only outside code fences
        for link_m in _MD_LINK_RE.finditer(line):
            label = link_m.group(1).strip()
            target = link_m.group(2).strip()
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part, _, frag = target.partition("#")
            norm_check = path_part.replace("\\", "/")
            status = "unresolved_unsafe" if ".." in norm_check.split("/") else "candidate"
            outbound_hints.append(
                {
                    "kind": "relative_link",
                    "label": label,
                    "raw_target": path_part,
                    "fragment": frag or None,
                    "line_no": idx,
                    "section_id": current_sec,
                    "status": status,
                }
            )
        for cite_m in _MD_DOC_CITE_RE.finditer(line):
            ref_title = cite_m.group(1).strip()
            if ref_title:
                outbound_hints.append(
                    {
                        "kind": "doc_citation",
                        "label": ref_title,
                        "raw_target": ref_title,
                        "fragment": None,
                        "line_no": idx,
                        "section_id": current_sec,
                        "status": "candidate",
                    }
                )

        # Preserve Markdown table header names & original header line number
        if idx >= 2 and "|" in line and _MD_TABLE_SEP_RE.match(line):
            header_line = raw_lines[idx - 2]
            if "|" in header_line:
                headers = [cell.strip() for cell in header_line.strip().strip("|").split("|")]
                if any(headers):
                    table_blocks.append(
                        {
                            "header_line_no": idx - 1,
                            "section_id": current_sec,
                            "headers": headers,
                        }
                    )

        temp_lines.append((idx, line, current_sec))

    if fence_char is not None:
        parser_warnings.append(
            {
                "code": "UNCLOSED_CODE_FENCE",
                "severity": "warning",
                "line_no": fence_open_line,
                "message": (
                    f"Code fence opened at line {fence_open_line} was never closed before EOF"
                ),
            }
        )

    sections = _finalize_sections(raw_sections, len(temp_lines))
    first_h1 = next((s.title for s in sections if s.level == 1 and raw_sections), None)
    doc_title = first_h1 or (raw_sections[0][0] if raw_sections else filename.rsplit(".", 1)[0])
    parsed_lines = [ParsedLine(line_no=ln, text=txt, section_id=sid) for ln, txt, sid in temp_lines]
    return ParsedDocument(
        title=doc_title[:256],
        file_format="markdown",
        normalized_text="\n".join(raw_lines),
        lines=parsed_lines,
        sections=sections,
        outbound_hints=outbound_hints,
        parser_warnings=parser_warnings,
        table_blocks=table_blocks,
    )


def _parse_docx(filename: str, raw: bytes, *, max_uncompressed_bytes: int) -> ParsedDocument:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise AppError(
            status_code=422,
            code="DOC_PARSE_ERROR",
            message="Word (.docx) file is corrupted or not a valid OOXML archive",
        ) from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > _MAX_DOCX_ENTRIES:
            raise AppError(
                status_code=422,
                code="DOC_ARCHIVE_UNSAFE",
                message="Word archive exceeds maximum entry limit",
            )
        total_uncompressed = 0
        for info in infos:
            entry_name = info.filename
            if (
                entry_name.startswith("/")
                or "\\" in entry_name
                or ".." in entry_name.split("/")
                or info.file_size < 0
            ):
                raise AppError(
                    status_code=422,
                    code="DOC_ARCHIVE_UNSAFE",
                    message="Word archive contains illegal entry path",
                )
            total_uncompressed += info.file_size
            if total_uncompressed > max_uncompressed_bytes:
                raise AppError(
                    status_code=422,
                    code="DOC_ARCHIVE_UNSAFE",
                    message="Word uncompressed size exceeds safety limit",
                )
            if (
                info.compress_size > 0
                and (info.file_size / info.compress_size) > _MAX_COMPRESSION_RATIO
            ):
                raise AppError(
                    status_code=422,
                    code="DOC_ARCHIVE_UNSAFE",
                    message="Word archive compression ratio exceeds safety threshold",
                )

        if "word/document.xml" not in zf.namelist():
            raise AppError(
                status_code=422,
                code="DOC_PARSE_ERROR",
                message="Word (.docx) archive is missing word/document.xml",
            )
        xml_bytes = zf.read("word/document.xml")

    if len(xml_bytes) > max_uncompressed_bytes:
        raise AppError(
            status_code=422,
            code="DOC_ARCHIVE_UNSAFE",
            message="Word XML payload exceeds maximum limit",
        )
    if b"<!DOCTYPE" in xml_bytes or b"<!ENTITY" in xml_bytes:
        raise AppError(
            status_code=422,
            code="DOC_UNSAFE_XML",
            message="Word XML contains forbidden DOCTYPE or ENTITY declarations",
        )

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise AppError(
            status_code=422,
            code="DOC_PARSE_ERROR",
            message="Word XML structure could not be parsed",
        ) from exc

    body = root.find(f"{{{_WORD_NS}}}body")
    if body is None:
        raise AppError(
            status_code=422,
            code="DOC_NO_READABLE_TEXT",
            message="Word document contains no body paragraphs",
        )

    raw_sections: list[tuple[str, int, int, int | None, int | None]] = []
    parsed_entries: list[tuple[int, str, str, int]] = []
    para_idx = 0

    def extract_p_text(p_elem: ET.Element) -> str:
        chunks = [node.text for node in p_elem.iter(f"{{{_WORD_NS}}}t") if node.text]
        return "".join(chunks).strip()

    def extract_heading_level(p_elem: ET.Element) -> int | None:
        pstyle = p_elem.find(f"./{{{_WORD_NS}}}pPr/{{{_WORD_NS}}}pStyle")
        if pstyle is not None:
            val = pstyle.attrib.get(f"{{{_WORD_NS}}}val") or pstyle.attrib.get("val") or ""
            m = _DOCX_HEADING_RE.match(val.strip())
            if m:
                return int(m.group(1))
        return None

    for child in body:
        tag = child.tag
        if tag == f"{{{_WORD_NS}}}p":
            txt = extract_p_text(child)
            if not txt:
                continue
            para_idx += 1
            line_no = len(parsed_entries) + 1
            h_level = extract_heading_level(child)
            if h_level is not None:
                sec_id = f"sec_{len(raw_sections) + 1}"
                raw_sections.append((txt, h_level, line_no, None, para_idx))
            else:
                sec_id = f"sec_{len(raw_sections)}" if raw_sections else "sec_1"
            parsed_entries.append((line_no, txt, sec_id, para_idx))
        elif tag == f"{{{_WORD_NS}}}tbl":
            for tr in child.findall(f"./{{{_WORD_NS}}}tr"):
                cells: list[str] = []
                for tc in tr.findall(f"./{{{_WORD_NS}}}tc"):
                    cell_parts = [extract_p_text(p) for p in tc.findall(f"./{{{_WORD_NS}}}p")]
                    joined = " ".join(part for part in cell_parts if part)
                    if joined:
                        cells.append(joined)
                row_txt = " | ".join(cells)
                if row_txt:
                    para_idx += 1
                    line_no = len(parsed_entries) + 1
                    sec_id = f"sec_{len(raw_sections)}" if raw_sections else "sec_1"
                    parsed_entries.append((line_no, row_txt, sec_id, para_idx))

    if not parsed_entries:
        raise AppError(
            status_code=422,
            code="DOC_NO_READABLE_TEXT",
            message="Word document contains no readable paragraphs",
        )

    sections = _finalize_sections(raw_sections, len(parsed_entries))
    doc_title = raw_sections[0][0] if raw_sections else filename.rsplit(".", 1)[0]
    lines = [
        ParsedLine(line_no=ln, text=txt, section_id=sid, paragraph_index=pidx)
        for ln, txt, sid, pidx in parsed_entries
    ]
    return ParsedDocument(
        title=doc_title[:256],
        file_format="docx",
        normalized_text="\n".join(line.text for line in lines),
        lines=lines,
        sections=sections,
    )


def _decode_pdf_literal(raw_bytes: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw_bytes)
    while i < n:
        b = raw_bytes[i]
        if b == 0x5C and i + 1 < n:  # backslash escape
            nxt = raw_bytes[i + 1]
            if nxt in (0x6E,):  # n
                out.append(0x0A)
                i += 2
            elif nxt in (0x72,):  # r
                out.append(0x0D)
                i += 2
            elif nxt in (0x74,):  # t
                out.append(0x09)
                i += 2
            elif nxt in (0x5C, 0x28, 0x29):
                out.append(nxt)
                i += 2
            elif 0x30 <= nxt <= 0x37:
                oct_digits = bytes([nxt])
                j = i + 2
                while j < n and len(oct_digits) < 3 and 0x30 <= raw_bytes[j] <= 0x37:
                    oct_digits += bytes([raw_bytes[j]])
                    j += 1
                out.append(int(oct_digits, 8) & 0xFF)
                i = j
            elif nxt in (0x0A, 0x0D):
                i += 2
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(b)
            i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin-1", errors="ignore")


def _decode_pdf_hex(hex_bytes: bytes) -> str:
    cleaned = re.sub(rb"\s+", b"", hex_bytes)
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        raw = bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return ""
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="ignore")


def _extract_pdf_text_from_stream(stream_bytes: bytes) -> list[str]:
    extracted_lines: list[str] = []
    for bt_match in re.finditer(rb"BT(.*?)ET", stream_bytes, re.DOTALL):
        block = bt_match.group(1)
        tokens: list[str] = []
        i = 0
        n = len(block)
        while i < n:
            b = block[i]
            if b == 0x28:  # '(' literal string
                depth = 1
                start = i + 1
                i += 1
                while i < n and depth > 0:
                    if block[i] == 0x5C:
                        i += 2
                        continue
                    if block[i] == 0x28:
                        depth += 1
                    elif block[i] == 0x29:
                        depth -= 1
                        if depth == 0:
                            break
                    i += 1
                tokens.append(_decode_pdf_literal(block[start:i]))
                i += 1
            elif b == 0x3C and i + 1 < n and block[i + 1] != 0x3C:  # '<' hex string
                end = block.find(b">", i + 1)
                if end == -1:
                    break
                tokens.append(_decode_pdf_hex(block[i + 1 : end]))
                i = end + 1
            else:
                i += 1
        joined = "".join(tokens).strip()
        if joined:
            for sub in joined.splitlines():
                s = sub.strip()
                if s:
                    extracted_lines.append(s)
    return extracted_lines


def _parse_pdf(filename: str, raw: bytes, *, max_uncompressed_bytes: int) -> ParsedDocument:
    if not raw.startswith(b"%PDF-"):
        raise AppError(
            status_code=422,
            code="DOC_PARSE_ERROR",
            message="File is not a valid PDF header",
        )

    # Collect indirect objects so we can respect /Page -> /Contents order when present.
    obj_pattern = re.compile(rb"(\d+)\s+\d+\s+obj\b(.*?)endobj", re.DOTALL)
    objects: dict[int, bytes] = {int(m.group(1)): m.group(2) for m in obj_pattern.finditer(raw)}

    def extract_stream_payload(obj_body: bytes) -> bytes:
        sm = re.search(rb"(<<.*?>>)\s*stream\r?\n(.*?)\r?\n?endstream", obj_body, re.DOTALL)
        if not sm:
            return b""
        dict_part, payload = sm.group(1), sm.group(2)
        if b"/FlateDecode" in dict_part:
            decompressor = zlib.decompressobj()
            try:
                decompressed = decompressor.decompress(payload, max_uncompressed_bytes + 1)
            except zlib.error as exc:
                raise AppError(
                    status_code=422,
                    code="DOC_PARSE_ERROR",
                    message="PDF compressed stream could not be decoded",
                ) from exc
            if len(decompressed) > max_uncompressed_bytes:
                raise AppError(
                    status_code=422,
                    code="DOC_ARCHIVE_UNSAFE",
                    message="PDF decompressed stream exceeds safety limit",
                )
            return decompressed
        return payload

    page_streams: list[list[bytes]] = []
    for obj_body in objects.values():
        if re.search(rb"/Type\s*/Page\b(?!s)", obj_body):
            c_arr = re.search(rb"/Contents\s*\[(.*?)\]", obj_body, re.DOTALL)
            c_single = re.search(rb"/Contents\s+(\d+)\s+\d+\s+R", obj_body)
            ref_ids: list[int] = []
            if c_arr:
                ref_ids = [int(r) for r in re.findall(rb"(\d+)\s+\d+\s+R", c_arr.group(1))]
            elif c_single:
                ref_ids = [int(c_single.group(1))]
            streams = [extract_stream_payload(objects[rid]) for rid in ref_ids if rid in objects]
            page_streams.append([s for s in streams if s])

    if not page_streams:
        fallback_streams = [extract_stream_payload(body) for body in objects.values()]
        non_empty = [s for s in fallback_streams if s]
        page_streams = [[s] for s in non_empty] if non_empty else []

    raw_sections: list[tuple[str, int, int, int | None, int | None]] = []
    parsed_entries: list[tuple[int, str, str, int]] = []

    for page_no, streams in enumerate(page_streams, start=1):
        page_lines: list[str] = []
        for s in streams:
            page_lines.extend(_extract_pdf_text_from_stream(s))
        if not page_lines:
            continue
        page_has_section = False
        for txt in page_lines:
            line_no = len(parsed_entries) + 1
            if _PDF_HEADING_RE.match(txt) or not page_has_section:
                title_clean = txt.lstrip("#").strip() or f"第 {page_no} 页"
                sec_id = f"sec_{len(raw_sections) + 1}"
                raw_sections.append((title_clean, 1, line_no, page_no, None))
                page_has_section = True
            else:
                sec_id = f"sec_{len(raw_sections)}"
            parsed_entries.append((line_no, txt, sec_id, page_no))

    if not parsed_entries:
        raise AppError(
            status_code=422,
            code="DOC_NO_READABLE_TEXT",
            message=(
                "PDF contains no readable text (possibly scanned image-only); "
                "published originals remain unchanged"
            ),
        )

    sections = _finalize_sections(raw_sections, len(parsed_entries))
    doc_title = raw_sections[0][0] if raw_sections else filename.rsplit(".", 1)[0]
    lines = [
        ParsedLine(line_no=ln, text=txt, section_id=sid, page_number=pno)
        for ln, txt, sid, pno in parsed_entries
    ]
    return ParsedDocument(
        title=doc_title[:256],
        file_format="pdf",
        normalized_text="\n".join(line.text for line in lines),
        lines=lines,
        sections=sections,
    )


def parse_document_bytes(
    *,
    filename: str,
    raw_bytes: bytes,
    max_upload_bytes: int,
    max_uncompressed_bytes: int,
) -> ParsedDocument:
    """Validate format, size, and extract normalized line/section structure for Zone A docs."""
    cleaned_name, fmt = validate_filename(filename)
    if len(raw_bytes) == 0:
        raise AppError(
            status_code=422,
            code="DOC_NO_READABLE_TEXT",
            message="Uploaded file is empty",
        )
    if len(raw_bytes) > max_upload_bytes:
        raise AppError(
            status_code=413,
            code="DOC_TOO_LARGE",
            message=f"File size exceeds {max_upload_bytes} bytes limit",
        )
    if fmt == "markdown":
        parsed = _parse_markdown(cleaned_name, raw_bytes)
    elif fmt == "docx":
        parsed = _parse_docx(cleaned_name, raw_bytes, max_uncompressed_bytes=max_uncompressed_bytes)
    else:
        parsed = _parse_pdf(cleaned_name, raw_bytes, max_uncompressed_bytes=max_uncompressed_bytes)

    sensitive = scan_sensitive_content(parsed.lines)
    if sensitive is not None:
        rule_name, line_no = sensitive
        raise AppError(
            status_code=422,
            code="DOC_SENSITIVE_CONTENT",
            message=f"Rejected unredacted sensitive field ({rule_name}) at line {line_no}",
        )
    return parsed
