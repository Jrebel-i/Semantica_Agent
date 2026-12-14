"""Idempotent diff-only importer converting legacy dual templates into Zone C v3/v1/v2 drafts."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from semantica_agent.core.errors import AppError
from semantica_agent.modules.semantics.validator import (
    StrictYamlError,
    load_strict_yaml,
    render_canonical_yaml,
)

LEGACY_STATE_KEYS = (
    "approved",
    "verified",
    "is_verified",
    "validation_status",
    "certification",
    "status",
    "approval_status",
)
_THREE_PART_RE = re.compile(r"^[a-zA-Z_]\w*(\.[a-zA-Z_]\w*){2}$")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
_IDENT_TOKEN_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9_]*\b")


@dataclass(frozen=True)
class LegacyReviewItem:
    """Ambiguous or unverifiable legacy item flagged for human verification."""

    target_ref: str
    category: str
    reason: str


@dataclass(frozen=True)
class LegacyDraftCandidate:
    """Single diff-only Zone C file candidate generated from legacy dual templates."""

    file_path: str
    operation: str
    layer: str
    template_version: int
    yaml_content: str
    content_sha256: str
    diff_text: str


@dataclass
class LegacyImportPlan:
    """Full diff-only import plan ready to persist as pending-review drafts."""

    drafts: list[LegacyDraftCandidate] = field(default_factory=list)
    unchanged_paths: list[str] = field(default_factory=list)
    review_items: list[LegacyReviewItem] = field(default_factory=list)
    stripped_legacy_states: list[str] = field(default_factory=list)
    batch_manifest_sha256: str = ""


def _slug(raw: str, fallback: str = "item") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("_", raw.strip().lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}_{cleaned}" if cleaned else fallback
    return cleaned


def _stable_ref(prefix: str, raw_ref: Any, raw_name: str, domain: str) -> str:
    if isinstance(raw_ref, str) and re.match(
        rf"^{prefix}:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", raw_ref.strip()
    ):
        return raw_ref.strip()
    short = raw_ref.strip().split(":", 1)[-1] if isinstance(raw_ref, str) else raw_name
    short_clean = _slug(short.replace(".", "__"))
    if "__" in short_clean:
        d_part, s_part = short_clean.split("__", 1)
        return f"{prefix}:{_slug(d_part, domain)}__{_slug(s_part)}"
    return f"{prefix}:{domain}__{short_clean}"


def _parse_legacy_payload(yaml_text: str | None, key: str) -> list[dict[str, Any]]:
    if not yaml_text or not yaml_text.strip():
        return []
    try:
        loaded = load_strict_yaml(yaml_text)
    except StrictYamlError as exc:
        raise AppError(
            status_code=422,
            code=exc.code,
            message=exc.message,
        ) from exc
    items = loaded.get(key)
    if items is None:
        return []
    if not isinstance(items, list):
        raise AppError(
            status_code=422,
            code="SEMANTIC_SCHEMA_VIOLATION",
            message=f"Legacy payload field '{key}' must be a YAML list",
        )
    return [item for item in items if isinstance(item, dict)]


def _collect_stripped_states(
    raw_item: dict[str, Any],
    ref: str,
    stripped_out: list[str],
) -> None:
    for key in LEGACY_STATE_KEYS:
        if key in raw_item:
            val = raw_item[key]
            summary = "certification" if isinstance(val, dict) else str(val)
            stripped_out.append(f"{ref}.{key}={summary}")


def _extract_dialect_overrides(raw_metric: dict[str, Any]) -> list[dict[str, str]]:
    raw_dialects = raw_metric.get("dialect_expressions")
    out: list[dict[str, str]] = []
    if isinstance(raw_dialects, dict):
        for d_name, d_expr in raw_dialects.items():
            if not isinstance(d_expr, str) or not d_expr.strip():
                continue
            norm_dialect = "Presto" if str(d_name).strip().lower() == "presto" else "Doris"
            out.append({"dialect": norm_dialect, "expression": d_expr.strip()})
    elif isinstance(raw_dialects, list):
        for item in raw_dialects:
            if isinstance(item, dict) and isinstance(item.get("expression"), str):
                d_name = str(item.get("dialect") or "Doris").strip().lower()
                norm_dialect = "Presto" if d_name == "presto" else "Doris"
                out.append({"dialect": norm_dialect, "expression": item["expression"].strip()})
    return out


def build_legacy_import_plan(
    *,
    domain: str,
    project_type: str,
    legacy_concepts_yaml: str | None,
    legacy_metrics_yaml: str | None,
    existing_files: dict[str, str],
) -> LegacyImportPlan:
    """Convert legacy dual templates (`concepts` + `metrics`) into diff-only v3/v1/v2 drafts."""
    norm_domain = _slug(domain, "core")
    legacy_concepts = _parse_legacy_payload(legacy_concepts_yaml, "concepts")
    legacy_metrics = _parse_legacy_payload(legacy_metrics_yaml, "metrics")
    if not legacy_concepts and not legacy_metrics:
        raise AppError(
            status_code=422,
            code="SEMANTIC_EMPTY_LEGACY_INPUT",
            message="Provide legacy concepts or metrics YAML containing at least one item",
        )

    review_items: list[LegacyReviewItem] = []
    stripped_states: list[str] = []

    ontology_concepts: list[dict[str, Any]] = []
    datasets_map: dict[str, dict[str, Any]] = {}
    concept_mappings: list[dict[str, Any]] = []
    semantic_metrics: list[dict[str, Any]] = []

    def _ensure_dataset(table_fqn: str, raw_ds_name: str | None = None) -> str:
        tbl_parts = table_fqn.split(".")
        ds_name = _slug(raw_ds_name or tbl_parts[-1], "dataset")
        if ds_name not in datasets_map:
            datasets_map[ds_name] = {
                "name": ds_name,
                "table_ref": table_fqn,
                "grain": [],
                "fields": {},
            }
        return ds_name

    # 1. Convert legacy concepts -> ontology v3 + candidate mapping v1 bindings
    for idx, raw_c in enumerate(legacy_concepts):
        disp = str(raw_c.get("display_name") or raw_c.get("name") or f"concept_{idx + 1}").strip()
        desc = str(raw_c.get("description") or disp).strip()
        c_ref = _stable_ref("concept", raw_c.get("ref") or raw_c.get("id"), disp, norm_domain)
        _collect_stripped_states(raw_c, c_ref, stripped_states)

        evidence = [str(e).strip() for e in (raw_c.get("evidence_refs") or []) if str(e).strip()]
        raw_synonyms = raw_c.get("synonyms") or []
        ai_ctx = raw_c.get("ai_context") if isinstance(raw_c.get("ai_context"), dict) else {}
        merged_synonyms = list(
            dict.fromkeys(
                str(s).strip()
                for s in [*raw_synonyms, *(ai_ctx.get("synonyms") or [])]
                if str(s).strip()
            )
        )

        # Distinguish EntityType vs ValueType without fabricating missing identify_by/relations
        raw_ctype = str(raw_c.get("concept_type") or "").strip()
        raw_identify = [_slug(str(x)) for x in (raw_c.get("identify_by") or []) if str(x).strip()]
        raw_relations = [r for r in (raw_c.get("relations") or []) if isinstance(r, dict)]

        if raw_ctype == "EntityType" and (not raw_identify or not raw_relations):
            review_items.append(
                LegacyReviewItem(
                    target_ref=c_ref,
                    category="missing_identify_by",
                    reason=(
                        "Legacy EntityType lacks identify_by or identified-by relations; "
                        "cannot fabricate identifying keys automatically"
                    ),
                )
            )
            concept_type = "ValueType"
        elif raw_ctype == "EntityType" and raw_identify and raw_relations:
            concept_type = "EntityType"
        else:
            concept_type = "ValueType"

        concept_obj: dict[str, Any] = {
            "ref": c_ref,
            "concept_type": concept_type,
            "display_name": disp,
            "description": desc,
            "origin": "migration",
        }
        if concept_type == "EntityType":
            concept_obj["identify_by"] = raw_identify
            concept_obj["relations"] = raw_relations
        else:
            ext = raw_c.get("extends")
            concept_obj["extends"] = (
                ext if ext in {"String", "Integer", "Decimal", "Date", "Boolean"} else "String"
            )
            if isinstance(raw_c.get("requires"), dict) and raw_c["requires"]:
                concept_obj["requires"] = raw_c["requires"]

        if evidence:
            concept_obj["evidence_refs"] = list(dict.fromkeys(evidence))
        out_ai_ctx: dict[str, Any] = {}
        if isinstance(ai_ctx.get("instructions"), str) and ai_ctx["instructions"].strip():
            out_ai_ctx["instructions"] = ai_ctx["instructions"].strip()
        if merged_synonyms:
            out_ai_ctx["synonyms"] = merged_synonyms
        if isinstance(ai_ctx.get("examples"), list) and ai_ctx["examples"]:
            out_ai_ctx["examples"] = list(dict.fromkeys(str(x) for x in ai_ctx["examples"]))
        if out_ai_ctx:
            concept_obj["ai_context"] = out_ai_ctx
        if isinstance(raw_c.get("boundary_notes"), list) and raw_c["boundary_notes"]:
            concept_obj["boundary_notes"] = list(
                dict.fromkeys(str(x).strip() for x in raw_c["boundary_notes"] if str(x).strip())
            )
        ontology_concepts.append(concept_obj)

        # Extract legacy physical binding (`maps_to_b_zone` or `certification.binding`)
        cert = raw_c.get("certification") if isinstance(raw_c.get("certification"), dict) else {}
        legacy_binding = raw_c.get("maps_to_b_zone") or cert.get("binding")
        if isinstance(legacy_binding, dict):
            if project_type == "knowledge_only":
                review_items.append(
                    LegacyReviewItem(
                        target_ref=c_ref,
                        category="pure_knowledge_dropped_binding",
                        reason="Pure-knowledge project omits legacy physical B-zone mappings (L03)",
                    )
                )
                continue
            tbl_fqn = str(
                legacy_binding.get("table_ref") or legacy_binding.get("table") or ""
            ).strip()
            col_name = _slug(str(legacy_binding.get("column") or ""), "")
            if not _THREE_PART_RE.match(tbl_fqn) or not col_name:
                review_items.append(
                    LegacyReviewItem(
                        target_ref=c_ref,
                        category="unmatched_column",
                        reason=(
                            f"Legacy binding missing valid 3-part table_ref or column: "
                            f"table='{tbl_fqn}', column='{col_name}'"
                        ),
                    )
                )
                continue

            ds_name = _ensure_dataset(tbl_fqn, legacy_binding.get("dataset"))
            field_name = _slug(str(legacy_binding.get("field") or col_name))
            ds_obj = datasets_map[ds_name]
            ds_obj["fields"][field_name] = {"column": col_name}
            if field_name not in ds_obj["grain"]:
                ds_obj["grain"].append(field_name)

            b_ref = _stable_ref("binding", None, f"{ds_name}_{field_name}", norm_domain)
            binding_obj: dict[str, Any] = {
                "ref": b_ref,
                "concept_ref": c_ref,
                "dataset": ds_name,
                "field": field_name,
            }
            nl_cond = legacy_binding.get("natural_language_condition") or raw_c.get(
                "natural_language_condition"
            )
            if isinstance(nl_cond, str) and nl_cond.strip():
                review_items.append(
                    LegacyReviewItem(
                        target_ref=b_ref,
                        category="unreconstructed_condition",
                        reason=f"Natural-language condition requires review: '{nl_cond.strip()}'",
                    )
                )
            elif (
                isinstance(legacy_binding.get("filter_predicate"), str)
                and legacy_binding["filter_predicate"].strip()
            ):
                binding_obj["filter_predicate"] = legacy_binding["filter_predicate"].strip()

            raw_comp = legacy_binding.get("composite_keys")
            if raw_ctype == "EntityType":
                if isinstance(raw_comp, list) and raw_comp:
                    binding_obj["composite_keys"] = [_slug(str(k)) for k in raw_comp]
                else:
                    review_items.append(
                        LegacyReviewItem(
                            target_ref=b_ref,
                            category="missing_composite_keys",
                            reason=(
                                f"Entity binding '{b_ref}' has no reconstructable composite_keys; "
                                "flagged for review without fabricating keys"
                            ),
                        )
                    )
            concept_mappings.append(binding_obj)

    # 2. Convert legacy metrics -> semantic v2 + infer missing dataset stubs
    for idx, raw_m in enumerate(legacy_metrics):
        disp = str(raw_m.get("display_name") or raw_m.get("name") or f"metric_{idx + 1}").strip()
        desc = str(raw_m.get("description") or disp).strip()
        m_ref = _stable_ref("metric", raw_m.get("ref") or raw_m.get("id"), disp, norm_domain)
        _collect_stripped_states(raw_m, m_ref, stripped_states)

        evidence = [str(e).strip() for e in (raw_m.get("evidence_refs") or []) if str(e).strip()]
        base_tables = [
            str(t).strip() for t in (raw_m.get("base_table_refs") or []) if str(t).strip()
        ]
        sql_expr = str(
            raw_m.get("sql")
            or (raw_m["expression"].get("sql") if isinstance(raw_m.get("expression"), dict) else "")
            or "COUNT(1)"
        ).strip()

        if len(base_tables) > 1 or " join " in sql_expr.lower():
            review_items.append(
                LegacyReviewItem(
                    target_ref=m_ref,
                    category="multi_table_formula",
                    reason=(
                        "Legacy metric spans multiple base_table_refs or JOIN SQL; "
                        "flagged for manual derived/mapping alignment"
                    ),
                )
            )

        ds_name = _slug(str(raw_m.get("dataset") or norm_domain), "dataset")
        if (
            project_type == "warehouse"
            and len(base_tables) == 1
            and _THREE_PART_RE.match(base_tables[0])
        ):
            ds_name = _ensure_dataset(base_tables[0], raw_m.get("dataset"))

        expr_obj: dict[str, Any] = {"sql": sql_expr}
        dialects = _extract_dialect_overrides(raw_m)
        if dialects:
            expr_obj["nonportable_dialects"] = dialects

        metric_obj: dict[str, Any] = {
            "ref": m_ref,
            "display_name": disp,
            "description": desc,
            "origin": "migration",
            "approval_policy": "manual_required",
            "scope": "derived" if raw_m.get("scope") == "derived" else "dataset",
            "expression": expr_obj,
        }
        if metric_obj["scope"] == "dataset":
            metric_obj["dataset"] = ds_name
        elif isinstance(raw_m.get("depends_on_metrics"), list):
            metric_obj["depends_on_metrics"] = list(raw_m["depends_on_metrics"])

        if evidence:
            metric_obj["evidence_refs"] = list(dict.fromkeys(evidence))
        if isinstance(raw_m.get("required_filters"), list) and raw_m["required_filters"]:
            metric_obj["required_filters"] = [
                str(f).strip() for f in raw_m["required_filters"] if str(f).strip()
            ]
        if isinstance(raw_m.get("metric_variants"), list) and raw_m["metric_variants"]:
            metric_obj["metric_variants"] = raw_m["metric_variants"]
        excl = raw_m.get("unsupported_dimensions") or raw_m.get("excluded_dimensions")
        if isinstance(excl, list) and excl:
            metric_obj["unsupported_dimensions"] = [str(d).strip() for d in excl if str(d).strip()]
        if isinstance(raw_m.get("supported_dimensions"), list) and raw_m["supported_dimensions"]:
            metric_obj["supported_dimensions"] = [
                str(d).strip() for d in raw_m["supported_dimensions"] if str(d).strip()
            ]
        semantic_metrics.append(metric_obj)

    # Assemble candidate files
    target_docs: list[tuple[str, str, int, dict[str, Any]]] = []
    if ontology_concepts:
        target_docs.append(
            (
                f"ontology/{norm_domain}.yaml",
                "ontology",
                3,
                {"layer": "ontology", "template_version": 3, "concepts": ontology_concepts},
            )
        )
    if project_type == "warehouse" and datasets_map and concept_mappings:
        target_docs.append(
            (
                f"mappings/{norm_domain}.mapping.yaml",
                "mapping",
                1,
                {
                    "layer": "mapping",
                    "template_version": 1,
                    "ref": f"mapping:{norm_domain}__warehouse",
                    "approval_policy": "manual_required",
                    "datasets": list(datasets_map.values()),
                    "concept_mappings": concept_mappings,
                },
            )
        )
    if semantic_metrics:
        target_docs.append(
            (
                f"semantic/{norm_domain}.yaml",
                "semantic",
                2,
                {"layer": "semantic", "template_version": 2, "metrics": semantic_metrics},
            )
        )

    plan = LegacyImportPlan(
        review_items=review_items,
        stripped_legacy_states=stripped_states,
    )
    manifest_entries: list[dict[str, str]] = []
    for fpath, layer, tpl_ver, doc in target_docs:
        new_yaml = render_canonical_yaml(doc)
        new_sha = hashlib.sha256(new_yaml.encode("utf-8")).hexdigest()
        manifest_entries.append({"file_path": fpath, "content_sha256": new_sha})

        old_yaml = existing_files.get(fpath)
        if old_yaml is not None and old_yaml == new_yaml:
            plan.unchanged_paths.append(fpath)
            continue

        op = "update" if old_yaml is not None else "create"
        diff_lines = list(
            difflib.unified_diff(
                (old_yaml or "").splitlines(keepends=True),
                new_yaml.splitlines(keepends=True),
                fromfile=f"a/{fpath}",
                tofile=f"b/{fpath}",
            )
        )
        plan.drafts.append(
            LegacyDraftCandidate(
                file_path=fpath,
                operation=op,
                layer=layer,
                template_version=tpl_ver,
                yaml_content=new_yaml,
                content_sha256=new_sha,
                diff_text="".join(diff_lines) or f"+ created {fpath}\n",
            )
        )

    plan.batch_manifest_sha256 = hashlib.sha256(
        json.dumps(manifest_entries, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return plan
