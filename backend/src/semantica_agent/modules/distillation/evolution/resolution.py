"""Resolve identities against one release. Never choose between competing owners."""

import re
import unicodedata
from collections import defaultdict
from typing import Literal

from pydantic import BaseModel, Field

from semantica_agent.modules.semantics.mapping_types import build_assets


class TargetResolutionResult(BaseModel):
    disposition: Literal[
        "exact", "equivalent", "new_asset", "ambiguous", "unassigned", "conflicted", "blocked"
    ]
    target_ref: str | None = None
    file_path: str | None = None
    candidate_refs: list[str] = Field(default_factory=list)
    domain_key: str | None = None
    owner_user_id: str | None = None
    conflict_fields: list[str] = Field(default_factory=list)
    reason: str


FROZEN_KEYS = {
    "review_digest_version",
    "semantic_diff_facts",
    "risk_policy_version",
    "semantic_projection",
}


def freeze_diff(db, pid, files, impact):
    from semantica_agent.modules.semantics.baselines import load_baseline_file_records

    from .semantic_diff import build_semantic_diff

    docs = (
        {p: f.structured_doc for p, f in load_baseline_file_records(db, pid).items()}
        if files
        else {}
    )
    candidate = docs.copy()
    hashes = {}
    for f in files:
        path = f["file_path"]
        hashes[path] = f["content_sha256"]
        if f["operation"] == "delete":
            candidate.pop(path, None)
        else:
            candidate[path] = f["structured_doc"]
    after = build_assets(candidate, include_yaml=False)
    evidence = [
        dict(
            ref=c["entity_ref"],
            file_path=after[c["entity_ref"]].file_path,
            evidence_id=c.get("section_anchor") or c["entity_ref"],
        )
        for c in impact.get("evidence_changes", [])
    ]
    checks = impact.get("promotion_checks")
    if not checks and isinstance(impact.get("promotions"), dict):
        checks = {
            ref: old["equivalence_checks"]
            for ref, old in impact["promotions"].items()
            if isinstance(old, dict) and isinstance(old.get("equivalence_checks"), dict)
        } or None
    bundle = build_semantic_diff(
        build_assets(docs, include_yaml=False),
        after,
        file_hashes=hashes,
        promotion_checks=checks,
        promotions=impact.get("promotions"),
        baseline_docs=docs,
        candidate_docs=candidate,
        evidence_only_entries=evidence,
    )
    # Store only projection inputs, never localized labels or summaries.
    inputs = []
    for row in bundle.semantic_diffs:
        inputs.append(
            dict(
                name=row["display_name"],
                file_hash=row["file_sha256"],
                before={d["field"]: d["before"] for d in row["field_diffs"]},
                after={d["field"]: d["after"] for d in row["field_diffs"]},
                extras={
                    k: row[k]
                    for k in ("topic_sections", "equivalence_checks", "evidence_id")
                    if k in row
                },
            )
        )
    impact.update(
        review_digest_version=2,
        semantic_diff_facts=bundle.semantic_diff_facts,
        risk_policy_version=bundle.semantic_diff_facts["risk_policy_version"],
        semantic_projection=inputs,
    )


def revision_diff(files, impact, *, corrupt_files=False):
    """Recover the preimage from frozen unified hunks, never from a newer HEAD."""
    from semantica_agent.modules.semantics.validator import StrictYamlError, load_zone_c

    from .semantic_diff import build_semantic_diff

    old, new, hashes = {}, {}, {}
    try:
        if corrupt_files:
            raise ValueError
        if "semantic_diff_facts" in impact:
            from .semantic_diff import _project

            facts = impact["semantic_diff_facts"]
            rows = [
                _project(fact, tier_zero=False, **item)
                for fact, item in zip(facts["items"], impact["semantic_projection"], strict=True)
            ]
            return dict(
                semantic_diffs=rows,
                semantic_diff_facts=facts,
                semantic_diff_status="ready" if rows else "empty",
            )
        if not files:
            return dict(semantic_diffs=[], semantic_diff_facts={}, semantic_diff_status="empty")
        for file in files:
            path = file["file_path"]
            hashes[path] = file["content_sha256"]
            if file["operation"] != "delete":
                new[path] = file["structured_doc"]
            if file["operation"] == "create":
                continue
            if not file["diff_text"].startswith(("--- ", "+ ")):
                raise ValueError
            lines = file["yaml_content"].splitlines(keepends=True)
            restored = []
            cursor = 0
            saw_hunk = False
            rem_old = rem_new = 0
            for line in file["diff_text"].splitlines(keepends=True)[2:]:
                if line.startswith("@@ "):
                    if rem_old != 0 or rem_new != 0:
                        raise ValueError
                    match = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
                    if not match:
                        raise ValueError
                    saw_hunk = True
                    rem_old = 1 if match[1] is None else int(match[1])
                    rem_new = 1 if match[3] is None else int(match[3])
                    start = int(match[2]) - (rem_new != 0)
                    if start < cursor or start > len(lines):
                        raise ValueError
                    restored.extend(lines[cursor:start])
                    cursor = start
                elif line.startswith("-"):
                    if not saw_hunk or rem_old <= 0:
                        raise ValueError
                    rem_old -= 1
                    restored.append(line[1:])
                elif line.startswith(" "):
                    if (
                        not saw_hunk
                        or rem_old <= 0
                        or rem_new <= 0
                        or cursor >= len(lines)
                        or line[1:] != lines[cursor]
                    ):
                        raise ValueError
                    rem_old -= 1
                    rem_new -= 1
                    restored.append(line[1:])
                    cursor += 1
                elif line.startswith("+"):
                    if (
                        not saw_hunk
                        or rem_new <= 0
                        or cursor >= len(lines)
                        or line[1:] != lines[cursor]
                    ):
                        raise ValueError
                    rem_new -= 1
                    cursor += 1
                elif line.startswith("\\ No newline at end of file"):
                    continue
                else:
                    raise ValueError
            if not saw_hunk or rem_old != 0 or rem_new != 0:
                raise ValueError
            restored.extend(lines[cursor:])
            old[path] = load_zone_c(path, "".join(restored))
        before = build_assets(old, include_yaml=False)
        after = build_assets(new, include_yaml=False)
        evidence = []
        for change in impact.get("evidence_changes", []):
            ref = change["entity_ref"]
            evidence.append(
                dict(
                    ref=ref,
                    file_path=after[ref].file_path,
                    evidence_id=change.get("section_anchor") or ref,
                )
            )
        bundle = build_semantic_diff(
            before, after, file_hashes=hashes, evidence_only_entries=evidence
        )
        return dict(
            semantic_diffs=bundle.semantic_diffs,
            semantic_diff_facts=bundle.semantic_diff_facts,
            semantic_diff_status="ready" if bundle.semantic_diffs else "empty",
        )
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, StrictYamlError):
        # Legacy snapshots without a reconstructible baseline remain readable.
        return dict(
            semantic_diffs=[],
            semantic_diff_facts=impact.get("semantic_diff_facts", {}),
            semantic_diff_status="unavailable",
        )


def normalize(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value or "").casefold())


def identity(data):
    fields = {
        "object": ("object", "business_object"),
        "scope": ("applicable_scope", "business_scope", "scope"),
        "grain": ("grain",),
        "unit": ("unit",),
        "window": ("window", "time_window"),
        "effective_from": ("effective_from",),
        "effective_to": ("effective_to",),
        "formula": ("formula", "business_formula", "expression"),
        "filters": ("filters", "required_filters"),
        "filter_predicate": ("filter_predicate",),
        "role": ("role", "role_alias"),
    }
    result = {}
    for key, names in fields.items():
        for name in names:
            value = data.get(name)
            if value is None or value == "":
                continue
            if key == "scope" and value in ("dataset", "derived"):
                continue
            if key == "formula" and isinstance(value, dict):
                value = value.get("sql")
            result[key] = value
            break
    return result


class TargetResolution:
    def __init__(self, baseline_docs, domain_assignments=()):
        self.assets = build_assets(baseline_docs, include_yaml=False)
        self.domains = defaultdict(set)
        self.assignments = defaultdict(dict)
        self.index = defaultdict(set)
        self.ontologies = {}
        from types import SimpleNamespace

        if isinstance(domain_assignments, dict):
            domain_assignments = [
                dict(domain_key=key, **value) if isinstance(value, dict) else value
                for key, value in domain_assignments.items()
            ]
        for row in domain_assignments:
            if isinstance(row, dict):
                row = SimpleNamespace(**{"owner_user_id": None, **row})
            self.assignments[normalize(row.domain_key)][row.ontology_file_path] = row
        for path, doc in baseline_docs.items():
            if path.startswith("ontology/"):
                self.ontologies[path] = doc["name"]
                desc = doc.get("description") or ""
                keys = [doc["name"], desc, path.split("/")[-1].split(".")[0]]
                if desc.endswith("业务") and len(desc) > 2:
                    keys.append(desc[:-2])
                for key in keys:
                    if key:
                        self.domains[normalize(key)].add(path)
        for ref, a in self.assets.items():
            p = a.payload
            names = [
                a.name,
                p.get("name"),
                p.get("concept"),
                p.get("display_name"),
                *((p.get("ai_context") or {}).get("synonyms") or []),
                *(p.get("aliases") or []),
                *(p.get("synonyms") or []),
            ]
            if a.kind not in ("field", "binding", "dataset"):
                for name in names:
                    if isinstance(name, str) and normalize(name):
                        self.index["name", normalize(name)].add(ref)
            if a.kind == "metric":
                for name in (a.name, p["name"]):
                    self.index["metric", p["model"], a.dataset, normalize(name)].add(ref)
            if a.kind == "field":
                self.index["field", a.table_ref, a.column].add(ref)
            if a.kind == "binding":
                self.index[
                    "binding", p["concept_ref"], a.dataset, p.get("role_alias", "default")
                ].add(ref)
            if a.kind == "knowledge":
                self.index["topic", a.file_path, None].add(ref)
                for section in p.get("sections", []):
                    for key in ("anchor", "section_anchor", "section_id", "content_sha256"):
                        if section.get(key):
                            self.index["topic", a.file_path, section[key]].add(ref)

    def resolve(
        self, *, ref=None, target_ref=None, domain_key=None, name=None, kind=None, **attributes
    ) -> TargetResolutionResult:
        from ..native_plan import _domain

        if ref and target_ref and ref != target_ref:
            return TargetResolutionResult(disposition="blocked", reason="显式引用不一致")
        if (
            attributes.get("effective_from")
            and attributes.get("effective_to")
            and attributes["effective_from"] > attributes["effective_to"]
        ):
            return TargetResolutionResult(disposition="blocked", reason="生效日期晚于失效日期")
        ref = ref or target_ref
        name = name or attributes.get("display_name") or attributes.get("normalized_term")
        domain = domain_key or attributes.get("business_domain") or attributes.get("domain")
        assigned = self.assignments.get(normalize(domain), {})
        paths = set(assigned) or set(self.domains.get(normalize(domain), ()))
        if domain and not assigned:
            paths.update(self.domains.get(_domain(domain), ()))
        path = next(iter(paths)) if len(paths) == 1 else None
        owner = assigned.get(path)
        candidates = set()

        def result(state, reason, asset=None, conflicts=()):
            return TargetResolutionResult(
                disposition=state,
                reason=reason,
                domain_key=owner.domain_key if owner else domain,
                owner_user_id=owner.owner_user_id if owner else None,
                file_path=asset.file_path if asset else path,
                target_ref=asset.ref if asset else None,
                candidate_refs=sorted(candidates),
                conflict_fields=sorted(conflicts),
            )

        if ref and ref not in self.assets:
            return result("blocked", "显式引用不在固定发布中")
        if assigned and not paths.issubset(self.ontologies):
            return result("blocked", "业务域台账引用的本体不存在")
        if len(paths) > 1 and not ref:
            return result("ambiguous", "业务域对应多个本体")
        model = attributes.get("model")
        dataset = attributes.get("dataset")
        if model and dataset and "." not in dataset:
            dataset = f"{model}.{dataset}"
        table = attributes.get("table") or attributes.get("table_fqn")
        if ref:
            candidates = {ref}
        else:
            if attributes.get("metric"):
                key = ("metric", model, dataset, normalize(attributes["metric"]))
            elif table:
                key = ("field", table, attributes.get("column"))
            elif attributes.get("concept_ref"):
                key = (
                    "binding",
                    attributes["concept_ref"],
                    dataset,
                    attributes.get("role") or attributes.get("role_alias", "default"),
                )
            elif attributes.get("file_path"):
                key = ("topic", attributes["file_path"], attributes.get("section_anchor"))
            else:
                key = ("name", normalize(name))
            candidates = set(self.index.get(key, ()))
            if kind:
                candidates = {r for r in candidates if self.assets[r].kind == kind}
            if path:
                candidates = {
                    r
                    for r in candidates
                    if self.assets[r].file_path == path
                    or (
                        not self.assets[r].file_path.startswith("ontology/")
                        and self.assets[r].payload.get("ontology") == self.ontologies[path]
                    )
                }
        if not candidates:
            if path and name:
                return result("new_asset", "已确定归属本体")
            return result("unassigned", "缺少可核对的归属或业务目标")
        requested = identity(attributes)
        differences = {}
        for r in candidates:
            a = self.assets[r]
            from ..native_plan import _parse_scope, asset_applicable_scope

            known = identity(a.payload)
            scope = asset_applicable_scope(a)
            if scope:
                known["scope"] = scope
            raw = (
                a.payload.get("scope")
                if a.kind == "pending_metric"
                else (a.payload.get("description") or "").split("\n")[-1]
            )
            parsed = _parse_scope(raw)
            if parsed:
                known.update(object=parsed[1], effective_from=parsed[3], effective_to=parsed[4])
                parts = raw.split(" · ")
                known.update(grain=parts[-4], unit=parts[-3])
            diff = {k for k in requested if requested[k] != known.get(k)}
            if (
                path
                and not a.file_path.startswith("ontology/")
                and a.payload.get("ontology") != self.ontologies[path]
            ):
                diff.add("domain_key")
            if attributes.get("file_path") and attributes["file_path"] != a.file_path:
                diff.add("file_path")
            if attributes.get("section_anchor") and r not in self.index.get(
                ("topic", a.file_path, attributes["section_anchor"]), ()
            ):
                diff.add("section_anchor")
            if domain and not paths:
                if not ref and a.file_path.startswith("ontology/"):
                    return result("unassigned", "该业务域未关联本体")
                diff.add("domain_key")
            if kind and kind != a.kind:
                diff.add("kind")
            for field, value in [
                ("model", model),
                ("dataset", dataset),
                ("table", table),
                ("column", attributes.get("column")),
                ("concept_ref", attributes.get("concept_ref")),
            ]:
                actual = {"dataset": a.dataset, "table": a.table_ref, "column": a.column}.get(
                    field, a.payload.get(field)
                )
                if value and actual != value:
                    diff.add(field)
            if paths and a.file_path.startswith("ontology/") and a.file_path not in paths:
                diff.add("domain_key")
            differences[r] = diff
        compatible = {r for r in candidates if not differences[r]}
        if len(compatible) == 1:
            candidates = compatible
        if len(candidates) > 1:
            return result("ambiguous", "多个业务目标，需要人工选择")
        asset = self.assets[next(iter(candidates))]
        if not domain:
            matches = [
                rows[asset.file_path]
                for rows in self.assignments.values()
                if asset.file_path in rows
            ]
            if len(matches) == 1:
                owner = matches[0]
        if differences[asset.ref]:
            return result("conflicted", "语义身份不一致", asset, differences[asset.ref])
        return result("exact" if ref else "equivalent", "命中固定发布资产", asset)
