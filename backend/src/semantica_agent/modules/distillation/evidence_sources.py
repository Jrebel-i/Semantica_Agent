"""Read each S04 mention in a pinned S07 release before S11 classification."""

import json
import posixpath
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import islice

from sqlalchemy import select
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.delivery_identity import matches_snapshot
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.documents import notices, references
from semantica_agent.modules.documents.models import ZoneADocument, ZoneASnapshotEvent
from semantica_agent.modules.documents.parser import (
    ParsedLine,
    scan_sensitive_content,
    validate_filename,
)
from semantica_agent.modules.documents.review import (
    is_clean_overview_boilerplate,
    is_clean_variant_boilerplate,
)
from semantica_agent.modules.documents.snapshots import (
    _last_event,
    current_snapshot_ref,
    resolve_snapshot_ref,
    verified_payload,
)
from semantica_agent.modules.documents.statements import (
    MarkdownTables,
    corroborated_metric_titles,
    is_anti_pattern_row,
    is_clean_field_source_row,
    is_clean_navigation_preview_row,
    is_clean_table_source_line,
    provenance_section_lines,
    two_column_headers,
    unfenced_rows,
    variant_header_titles,
)
from semantica_agent.modules.documents.structural_index import (
    build_structural_index,
    is_physical_document_subject,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig
from semantica_agent.modules.warehouse.publication import (
    BATCH_SUMMARY,
    latest_success,
    scope_reset_since,
)
from semantica_agent.modules.warehouse.usecases import _scope
from semantica_agent.semantic_audit.grounding import validate_public_content

from . import frozen_sources
from .mapping_evidence import CandidateIndex

_FIELDS = (
    "project_id",
    "doc_id",
    "version_id",
    "parser_version",
    "section_id",
    "start_line",
    "end_line",
    "start_offset",
    "end_offset",
)


def _stale():
    return AppError.conflict("A_EVIDENCE_STALE", "冻结版本已过期，请重新取证")


def _authorized_project(db, user_id, frozen, settings, *, metadata_only=False):
    pid = frozen["project_id"]
    actor = resolve_job_actor(db, user_id=user_id, job_id="synthesis_evidence", project_id=pid)
    for permission in ("distill:manage", "knowledge:assets", "ask:chat"):
        require_permission(actor, permission, project_id=pid)
    project = db.get(Project, pid, populate_existing=True)
    seal = db.execute(
        select(Build.published_digest, Build.storage_backend, Build.online_recall).where(
            Build.project_id == pid,
            Build.release_id == frozen["release_id"],
            Build.stage == "published",
            Build.a_version == frozen["a_snapshot_ref"],
            Build.b_version == frozen["b_snapshot_ref"],
            Build.c_commit == frozen.get("published_c_commit", frozen["base_c_commit"]),
        )
    ).one_or_none()
    current = db.get(CurrentRelease, pid, populate_existing=True)
    if (
        not project
        or not current
        or project.status != "active"
        or project.project_type != frozen["project_type"]
        or not seal
        or seal.published_digest != frozen["manifest_digest"]
        or seal.storage_backend != frozen["backend"]
        or seal.online_recall is False
    ):
        raise _stale()
    stale = (
        current.release_id != frozen["release_id"]
        or (project.git_head or "empty_tree") != frozen["base_c_commit"]
    )
    if project.project_type == "warehouse":
        if settings is None or not frozen["b_snapshot_ref"]:
            raise _stale()
        frozen_batch = db.get(
            DtbPullBatch, frozen["b_snapshot_ref"], options=BATCH_SUMMARY, populate_existing=True
        )
        batch = latest_success(db, pid)
        cfg = db.get(DtbPullConfig, pid, populate_existing=True)
        if (
            not batch
            or not frozen_batch
            or frozen_batch.project_id != pid
            or frozen_batch.snapshot_status != "imported"
            or batch.snapshot_status != "imported"
            or not cfg
            or cfg.baseline_pending
            or cfg.scope_hash != batch.scope_hash
            or frozen_batch.scope_hash != cfg.scope_hash
            or scope_reset_since(db, frozen_batch)
            or cfg.approved_scope_hash != cfg.scope_hash
            or not _scope(cfg, settings)[1]
        ):
            raise _stale()
        stale |= not matches_snapshot(
            db, pid, frozen["b_snapshot_ref"], batch.batch_id, release_id=frozen["release_id"]
        )
    elif frozen["b_snapshot_ref"] is not None:
        raise _stale()
    if stale and not metadata_only:
        raise _stale()
    return stale


def _require_additions_only(db, pid, previous, current):
    # Replay both cutoffs to detect missing events or unrecorded changes to live documents.
    if not previous or not isinstance(previous, str):
        raise _stale()
    try:
        resolve_snapshot_ref(db, pid, previous)
        resolve_snapshot_ref(db, pid, current)
    except AppError as exc:
        raise _stale() from exc
    cutoff = 0 if previous == "a_snap_empty" else int(previous.split("_")[2])
    event = ZoneASnapshotEvent
    if _last_event(db, pid) <= cutoff or db.scalar(
        select(event.event_id)
        .where(event.project_id == pid, event.event_id > cutoff, event.kind != "added")
        .limit(1)
    ):
        raise _stale()
    # Freezing changes document flags without emitting a snapshot event.
    if db.scalar(select(ZoneADocument.doc_id).filter_by(project_id=pid, is_frozen=True).limit(1)):
        raise _stale()
    flags = select(AuthAuditLog.audit_id).where(
        AuthAuditLog.action == "zone_a_document_flags_updated",
        # IAM keeps only the first 47 characters of long compound audit reasons.
        AuthAuditLog.reason_code.startswith((pid + ":")[:47], autoescape=True),
    )
    if cutoff:
        flags = flags.where(
            AuthAuditLog.created_at
            >= select(event.created_at)
            .where(event.project_id == pid, event.event_id == cutoff)
            .scalar_subquery()
        )
    if db.scalar(flags.limit(1)):
        raise _stale()


def reauthorize(db, *, user_id, frozen, settings=None, metadata_only=False):
    """Never relax live grants, sealed source integrity or withdrawal checks."""
    stale = _authorized_project(db, user_id, frozen, settings, metadata_only=metadata_only)
    pid = frozen["project_id"]
    current = current_snapshot_ref(db, pid)
    if current != frozen["a_snapshot_ref"]:
        if not metadata_only:
            raise _stale()
        _require_additions_only(db, pid, frozen["a_snapshot_ref"], current)
        return True
    return stale


def _original(mention, meta, data):
    anchor = {key: mention.get(key) for key in _FIELDS}
    first, last = anchor["start_line"], anchor["end_line"]
    if (
        type(first) is not int
        or type(last) is not int
        or not 1 <= first <= last <= len(data["lines"])
        or anchor["parser_version"] != meta["parser_version"]
        or data["parser_version"] != meta["parser_version"]
        or data["content_sha256"] != meta["content_sha256"]
    ):
        raise frozen_sources._unavailable()
    lines = data["lines"][first - 1 : last]
    if any(
        line["line_no"] != index or line["section_id"] != anchor["section_id"]
        for index, line in enumerate(lines, first)
    ):
        raise frozen_sources._unavailable()
    text = "\n".join(line["text"] for line in lines)
    left, right = anchor["start_offset"], anchor["end_offset"]
    if left is not None or right is not None:
        if (
            first != last
            or type(left) is not int
            or type(right) is not int
            or not 0 <= left < right <= len(text)
        ):
            raise frozen_sources._unavailable()
        text = text[left:right]
    if scan_sensitive_content(
        [
            ParsedLine(first, text, "evidence"),
            ParsedLine(first, json.dumps(mention, ensure_ascii=False), "evidence"),
        ]
    ):
        raise frozen_sources._unavailable()
    return anchor, text


_pinned = ContextVar("synthesis_pinned_view", default=None)


@contextmanager
def pin_sources(engine, user_id, frozen, *, pinned_view):
    token = _pinned.set((engine, user_id, frozen, pinned_view))
    try:
        yield
    finally:
        _pinned.reset(token)


def _iter_sources(
    engine,
    settings,
    *,
    cutoff,
    user_id,
    frozen,
    target,
    mention_ids=None,
    rank=None,
    semantic_annotations: bool = False,
    include_readonly_context: bool = False,
    pinned_view=None,
):
    """Keep repeated anchors and all triage categories. Never hold a session over a yield."""
    pid = frozen["project_id"]
    pin = _pinned.get()
    if pinned_view is None and pin and pin[0] is engine and pin[1] == user_id and pin[2] is frozen:
        pinned_view = pin[3]
    actual, view = (
        (frozen, pinned_view)
        if pinned_view is not None
        else frozen_sources._read(
            engine, settings, pid, user_id, frozen["release_id"], frozen["backend"]
        )
    )
    terms = {t.strip().casefold() for t in ([target] if isinstance(target, str) else target)}
    # Reanalysis can pin a newer Git head while S07 still serves the sealed A/B inputs.
    binding = frozen.copy()
    if "published_c_commit" in binding:
        binding["base_c_commit"] = binding.pop("published_c_commit")
    if actual != binding or not view.a_recall_enabled or not terms or "" in terms:
        raise frozen_sources._unavailable()
    items = (
        m
        for m in view.manifest["mentions"]
        if (not rank or (m["doc_id"], m["mention_id"]) in rank)
        and (mention_ids is None or m["mention_id"] in mention_ids)
        and m["normalized_term"].strip().casefold() in terms
    )
    frozen_by_path: dict[str, tuple[str, dict]] = {}
    if semantic_annotations:
        for fdoc_id, fmeta in view.manifest["documents"].items():
            fpath = (fmeta.get("file_path") or "").removeprefix("quick_base/")
            if fpath:
                frozen_by_path[fpath] = (fdoc_id, fmeta)
    frozen_texts: dict[str, str] = {}
    originals = {}
    candidates = (
        CandidateIndex(
            view.manifest,
            project_id=frozen["project_id"],
            release_id=frozen["release_id"],
            manifest_digest=frozen["manifest_digest"],
        )
        if frozen["project_type"] == "warehouse"
        else None
    )
    section_titles: dict[str, str] = {}
    data = None
    preview_lines: set[int] = set()
    prov_lines: set[int] = set()
    corroborated_titles: list[str] = []
    structural_index = None
    for mention in sorted(
        items,
        key=lambda m: (
            rank[m["doc_id"], m["mention_id"]] if rank else 0,
            m["doc_id"],
            m["start_line"],
            m.get("start_offset") or 0,
            m["end_line"],
            m["mention_id"],
        ),
    ):
        doc_id = mention["doc_id"]
        meta = view.manifest["documents"].get(doc_id)
        if mention["project_id"] != pid or not meta or meta["version_id"] != mention["version_id"]:
            raise frozen_sources._unavailable()
        if data is None or data["doc_id"] != doc_id:
            with Session(engine) as db:
                _authorized_project(db, user_id, frozen, settings)
                if _last_event(db, pid) != cutoff:
                    raise _stale()
                data = verified_payload(
                    db, pid, doc_id, meta["version_id"], meta["snapshot_sha256"]
                )
                originals = {m["mention_id"]: m for m in data["mentions"]}
                if candidates:
                    candidates.load_document(data)
                if include_readonly_context:
                    # Frozen v1 snapshots carry the upload format only in the manifest path.
                    try:
                        _, file_format = validate_filename(posixpath.basename(meta["file_path"]))
                        headings = [
                            s
                            for s in data["sections"]
                            if isinstance(s, dict) and "start_line" in s and "level" in s
                        ]
                        structural_index = build_structural_index(
                            data["lines"], headings, file_format
                        )
                    except (AppError, KeyError, TypeError, AttributeError, ValueError):
                        structural_index = None
                if semantic_annotations:
                    section_titles = {
                        s["section_id"]: s.get("title", "")
                        for s in (data.get("sections") or [])
                        if isinstance(s, dict) and s.get("section_id")
                    }
                    prov_lines = provenance_section_lines(data["lines"])
                    titles = corroborated_metric_titles(data["lines"])
                    corroborated_titles = sorted(titles)
                    variants = variant_header_titles(data["lines"], titles)
                    visible = {n for n, _ in unfenced_rows(data["lines"])}
                    headers = two_column_headers(data["lines"])
                    tables = MarkdownTables(data["lines"])
                    doc_path = (meta.get("file_path") or "").removeprefix("quick_base/")
                    folder = posixpath.dirname(doc_path) if doc_path else ""
                    link_paths: dict[str, int] = {}
                    for row in data["lines"]:
                        for link in references.LINK.findall(row["text"]):
                            resolved = posixpath.normpath(posixpath.join(folder, link))
                            if resolved.startswith(("/", "../")) or "%" in resolved:
                                continue
                            link_paths.setdefault(resolved, row["line_no"])
                            if len(link_paths) >= 16:
                                break
                        if len(link_paths) >= 16:
                            break
                    link_facts = []
                    for resolved, number in link_paths.items():
                        target_entry = frozen_by_path.get(resolved)
                        if (
                            not target_entry
                            or target_entry[0] == doc_id
                            or not 1 <= number <= len(data["lines"])
                        ):
                            continue
                        target_doc_id, target_meta = target_entry
                        target_text = frozen_texts.get(target_doc_id)
                        if target_text is None:
                            target_payload = verified_payload(
                                db,
                                pid,
                                target_doc_id,
                                target_meta["version_id"],
                                target_meta["snapshot_sha256"],
                            )
                            target_text = target_payload["normalized_text"]
                            frozen_texts[target_doc_id] = target_text
                        link_facts.append(
                            dict(
                                reason="link_exists",
                                line=number,
                                path=resolved,
                                version=target_meta["version_id"],
                                **references._extension(
                                    data["lines"][number - 1]["text"], target_text
                                ),
                            )
                        )
                    preview_lines = {
                        note["start_line"]
                        for note in notices.collect(data["lines"], link_facts, [])
                        if note.get("code") == "NAVIGATION_PREVIEW"
                    }
        original = originals.get(mention["mention_id"])
        if (
            not original
            or {k: v for k, v in original.items() if k != "matched_entity_ref"} != mention
        ):
            raise frozen_sources._unavailable()
        anchor, text = _original(mention, meta, data)
        if structural_index is not None:
            context = structural_index.readonly_context(
                data["lines"], anchor["start_line"], anchor["end_line"]
            )
            subject = context.get("document_context")
            if subject and (
                is_physical_document_subject(subject.get("subject", ""))
                or validate_public_content([subject.get("subject", "")])
                or scan_sensitive_content(
                    [ParsedLine(subject["line"], subject["subject"], anchor["section_id"])]
                )
            ):
                context.pop("document_context")
            if context:
                mention = dict(mention, _readonly_context=context)
        if candidates:
            mention = candidates.enrich(mention, text, full_lines=data["lines"])
        if not semantic_annotations:
            yield mention, anchor, text
            continue
        source_kind = None
        header_text = None
        next_line = None
        section_title = section_titles.get(anchor["section_id"])
        if anchor.get("start_offset") is None and anchor.get("end_offset") is None:
            header_text = tables.headers.get(anchor["start_line"])
            span_rows = data["lines"][anchor["start_line"] - 1 : anchor["end_line"]]
            if anchor["start_line"] == anchor["end_line"] and anchor["start_line"] < len(
                data["lines"]
            ):
                next_line = data["lines"][anchor["start_line"]]["text"]
            nonempty_span = [
                line
                for line in range(anchor["start_line"], anchor["end_line"] + 1)
                if data["lines"][line - 1]["text"].strip()
            ]
            if anchor.get("start_line") == anchor.get(
                "end_line"
            ) in preview_lines and is_clean_navigation_preview_row(text, header_text):
                source_kind = "NAVIGATION_PREVIEW"
            elif anchor["start_line"] == anchor["end_line"] and is_anti_pattern_row(
                text, header_text
            ):
                header_text = headers.get(anchor["start_line"])
                source_kind = None
            elif nonempty_span and all(line in prov_lines for line in nonempty_span):
                source_kind = "PROVENANCE"
            elif anchor["start_line"] == anchor["end_line"] and (
                is_clean_field_source_row(text, header_text)
                or is_clean_table_source_line(text, section_title)
            ):
                source_kind = "FIELD_SOURCE"
            elif is_clean_overview_boilerplate(span_rows, text):
                source_kind = "OVERVIEW_BOILERPLATE"
            elif anchor["start_line"] == anchor[
                "end_line"
            ] in visible and is_clean_variant_boilerplate(
                span_rows,
                text,
                next_line=next_line,
                variant_title=variants.get(anchor["start_line"]),
            ):
                source_kind = "VARIANT_BOILERPLATE"
            elif tables.observed(anchor["start_line"], anchor["end_line"])[0]:
                source_kind = "OBSERVED_DISTRIBUTION"
                if header_text is None and len(span_rows) <= 2:
                    start = anchor["start_line"] - 1
                    header_text = "\n".join(r["text"] for r in data["lines"][start : start + 2])
        if source_kind:
            mention = dict(
                mention,
                _source_kind=source_kind,
                _table_header=(
                    header_text
                    if source_kind
                    in ("NAVIGATION_PREVIEW", "OBSERVED_DISTRIBUTION", "FIELD_SOURCE")
                    else None
                ),
                _section_title=section_title if source_kind == "FIELD_SOURCE" else None,
                _next_line=next_line if source_kind == "VARIANT_BOILERPLATE" else None,
                _variant_title=(
                    variants.get(anchor["start_line"])
                    if source_kind == "VARIANT_BOILERPLATE"
                    else None
                ),
                _source_titles=(
                    corroborated_titles
                    if source_kind
                    in ("FIELD_SOURCE", "VARIANT_BOILERPLATE", "OVERVIEW_BOILERPLATE")
                    and anchor["start_line"] == anchor["end_line"] in visible
                    and corroborated_titles
                    else None
                ),
            )
        elif anchor["start_line"] == anchor["end_line"]:
            extra: dict = {}
            if header_text:
                extra["_table_header"] = header_text
            if (
                corroborated_titles
                and anchor["start_line"] in visible
                and anchor.get("start_offset") is None
                and anchor.get("end_offset") is None
                and (
                    mention.get("statement_type"),
                    mention.get("mention_role"),
                    mention.get("triage_category"),
                )
                == ("reference", "context", "SCENARIO_CONTEXT")
            ):
                extra["_source_titles"] = corroborated_titles
            if extra:
                mention = dict(mention, **extra)
        yield mention, anchor, text


def iter_sources(
    engine,
    settings,
    *,
    user_id,
    frozen,
    target,
    mention_ids=None,
    rank=None,
    semantic_annotations: bool = False,
    include_readonly_context: bool = False,
    pinned_view=None,
    _limit=None,
):
    pid = frozen["project_id"]
    with Session(engine) as db:
        cutoff = _last_event(db, pid)
        reauthorize(db, user_id=user_id, frozen=frozen, settings=settings)
    completed = False
    try:
        sources = _iter_sources(
            engine,
            settings,
            cutoff=cutoff,
            user_id=user_id,
            frozen=frozen,
            target=target,
            mention_ids=mention_ids,
            rank=rank,
            semantic_annotations=semantic_annotations,
            include_readonly_context=include_readonly_context,
            pinned_view=pinned_view,
        )
        yield from islice(sources, _limit)
        completed = True
    except GeneratorExit:
        completed = True
        raise
    finally:
        try:
            with Session(engine) as db:
                reauthorize(db, user_id=user_id, frozen=frozen, settings=settings)
                if _last_event(db, pid) != cutoff:
                    raise _stale()
        except Exception:
            if completed:
                raise


def read_one_source(engine, settings, **kwargs):
    rows = list(iter_sources(engine, settings, _limit=1, **kwargs))
    return rows[0] if rows else None


def enrich_authorized_occurrences(engine, settings, *, user_id, frozen, terms, pinned_view=None):
    authorized = []
    for mention, anchor, text in iter_sources(
        engine,
        settings,
        user_id=user_id,
        frozen=frozen,
        target=terms,
        semantic_annotations=True,
        pinned_view=pinned_view,
    ):
        authorized.append(
            dict(
                mention,
                text=text,
                _anchor=anchor,
                _source_kind=mention.get("_source_kind"),
            )
        )
    return authorized
