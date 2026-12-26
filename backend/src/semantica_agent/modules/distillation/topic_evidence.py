"""S11 paragraph bindings. Never accept source excerpts or derived coordinates from a client."""

from collections import Counter

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.snapshots import (
    _active,
    prepared_payload,
    require_current_evidence,
)
from semantica_agent.modules.semantics.models import ZoneCCommit
from semantica_agent.modules.semantics.topics import parse_topic, sha

from .models import DistillationDecision, DistillationRevision


class SourceSpan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    doc_id: str = Field(min_length=1, max_length=64)
    version_id: str = Field(min_length=1, max_length=64)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)


class SourceExcerpt(SourceSpan):
    parser_version: str
    section_id: str
    content_sha256: str
    snapshot_sha256: str
    excerpt: str


class TopicComparison(BaseModel):
    knowledge_ref: str
    section_anchor: str
    heading_path: list[str]
    content_sha256: str
    start_line: int
    end_line: int
    source_evidence_refs: list[SourceExcerpt]
    review_revision: int
    needs_rebind: bool


class TopicBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    knowledge_ref: str
    section_anchor: str
    content_sha256: str
    source_evidence_refs: list[SourceSpan] = Field(min_length=1)


def invalid():
    return AppError.conflict("TOPIC_REBIND_REQUIRED", "专题段落或来源不匹配，请重绑证据并复核")


class Originals:
    def __init__(self, db, pid):
        self.db, self.pid = db, pid
        self.active = {(d, v): digest for d, v, digest in _active(db, pid)}
        self.cache = {}

    def read(self, span):
        key = span.doc_id, span.version_id
        if key not in self.active:
            raise invalid()
        if key not in self.cache:
            self.cache[key] = prepared_payload(self.db, self.pid, *key, self.active[key])
        data = self.cache[key]
        first, last = span.start_line, span.end_line
        lines = data["lines"][first - 1 : last]
        if (
            not lines
            or last > len(data["lines"])
            or any(
                line["line_no"] != n or line["section_id"] != lines[0]["section_id"]
                for n, line in enumerate(lines, first)
            )
        ):
            raise invalid()
        text = "\n".join(line["text"] for line in lines)
        if not text.strip():
            raise invalid()
        return dict(
            **span.model_dump(),
            parser_version=data["parser_version"],
            section_id=lines[0]["section_id"],
            content_sha256=sha(text),
            snapshot_sha256=self.active[key],
        ), text


def previous_revision(db, pid, file):
    if not file.get("base_commit"):
        return None
    r, c, d = DistillationRevision, ZoneCCommit, DistillationDecision
    from .approved_evidence import latest

    rev = db.scalar(
        select(r)
        .join(c, (c.proposal_id == r.proposal_id) & (c.revision == r.revision))
        .join(d, (d.proposal_id == r.proposal_id) & (d.revision == r.revision))
        .where(
            c.project_id == pid,
            r.project_id == pid,
            d.project_id == pid,
            c.file_path == file["file_path"],
            c.commit_sha == file["base_commit"],
            d.action == "approve",
            d.evidence_sha256 == r.evidence_sha256,
            d.manifest_sha256 == r.manifest_sha256,
        )
    )
    return latest(db, pid, file, rev)


def signature(section):
    return tuple(section["heading_path"]), section["content_sha256"]


def freeze_topics(db, pid, files, impact, bindings, revision, prior=None):
    from .usecases import verify_review_evidence

    supplied = {(b.knowledge_ref, b.section_anchor): b for b in bindings}
    if len(supplied) != len(bindings):
        raise invalid()
    originals = Originals(db, pid) if bindings else None
    rows = []
    for file in files:
        if file["layer"] != "knowledge" or file["operation"] == "delete":
            continue
        doc = parse_topic(file["file_path"], file["yaml_content"])
        ref = doc["ref"]
        old = prior or previous_revision(db, pid, file)
        before = verify_review_evidence(old).get("topic_evidence", []) if old else []
        before = [row for row in before if row["knowledge_ref"] == ref]
        # A repeated paragraph has no reliable positional identity after editing.
        old_counts = Counter(map(signature, before))
        counts = Counter(map(signature, doc["sections"]))
        unique = {
            signature(row): row["source_evidence_refs"]
            for row in before
            if old_counts[signature(row)] == counts[signature(row)] == 1
        }
        for section in doc["sections"]:
            sources = unique.get(signature(section), [])
            binding = supplied.pop((ref, section["section_anchor"]), None)
            if binding:
                if binding.content_sha256 != section["content_sha256"]:
                    raise invalid()
                sources = [originals.read(span)[0] for span in binding.source_evidence_refs]
                keys = [
                    (s["doc_id"], s["version_id"], s["start_line"], s["end_line"]) for s in sources
                ]
                if len(set(keys)) != len(keys):
                    raise invalid()
            rows.append(
                dict(
                    **section,
                    knowledge_ref=ref,
                    source_evidence_refs=sources,
                    review_revision=revision,
                    needs_rebind=not sources,
                )
            )
    if supplied:
        raise invalid()
    if rows:
        impact["topic_evidence"] = rows


def verify_topics(db, rev, files, impact, *, fresh=False, comparison=False, active_paths=None):
    expected = []
    active_refs = set()
    for file in files:
        if file["file_path"].endswith(".md") and file["operation"] != "delete":
            doc = parse_topic(file["file_path"], file["yaml_content"])
            if active_paths is None or file["file_path"] in active_paths:
                active_refs.add(doc["ref"])
            expected.extend(dict(**s, knowledge_ref=doc["ref"]) for s in doc["sections"])
    rows = impact.get("topic_evidence", [])
    if len(rows) != len(expected):
        raise invalid()
    if not rows:
        return []
    originals = Originals(db, rev.project_id)
    docs = set()
    result = []
    for row, section in zip(rows, expected, strict=True):
        # Python's dict equality treats True, 1 and 1.0 as interchangeable.
        if type(row.get("needs_rebind")) is not bool or any(
            type(row.get(k)) is not int for k in ("review_revision", "start_line", "end_line")
        ):
            raise invalid()
        sources = row["source_evidence_refs"]
        if row != dict(
            **section,
            source_evidence_refs=sources,
            review_revision=rev.revision,
            needs_rebind=not sources,
        ) or (not comparison and not sources):
            raise invalid()
        if section["knowledge_ref"] not in active_refs:
            continue
        excerpts = []
        for source in sources:
            span = SourceSpan(**{k: source[k] for k in SourceSpan.model_fields})
            current, text = originals.read(span)
            if current != source:
                raise invalid()
            docs.add(span.doc_id)
            if comparison:
                excerpts.append(dict(**source, excerpt=text))
        if comparison:
            result.append({**row, "source_evidence_refs": excerpts})
    if fresh:
        require_current_evidence(db, rev.project_id, rev.a_snapshot_ref, docs)
    return result
