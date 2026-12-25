"""Reduce verified statements against the frozen native tree, without writing Zone C."""

import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field

from pydantic import ValidationError

from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput
from semantica_agent.modules.semantics.extensions import rule_has_expression
from semantica_agent.modules.semantics.ledger import bind_concept
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.native import (
    BusinessRule,
    Invalid,
    PendingMetric,
    _check_business_text,
    check_scalars,
)
from semantica_agent.modules.semantics.topics import parse_topic, sha
from semantica_agent.semantic_audit.grounding import physical_identifiers, validate_public_content
from semantica_agent.semantic_audit.public_text import (
    has_sensitive_content,
    has_unsafe_source_scalar,
)

from .evidence_identity import (
    Rule,
    Statement,
    _public_name,
    equivalent_formula_surfaces,
    overlaps,
    semantic_fingerprint,
)
from .feedback import digest
from .formula_syntax import aggregate_operands, looks_like_aggregate, split_top_level_assignment
from .sql_variant_admission import (
    AdmissionBlocker,
    PhysicalOutcome,
    prove_sql_variant,
    stable_variant_metric_ref,
)
from .sql_variant_plan import (
    VariantConflict,
    _equivalent_formula_groups,
    contains_abbreviated_aggregate,
    document_variants,
    mapping_context_matches,
    source_pairs,
    structured_evidence,
    supported_dimensions,
    unsafe_public_text,
    variant_dataset,
    variant_metric,
)
from .statement_identity import (
    applicable,
    formula_identity,
    rule_identity,
    same_metric,
    scenario_identity,
)
from .topic_evidence import SourceSpan, TopicBinding

_AMBIGUOUS_OWNER = AdmissionBlocker(
    code="AMBIGUOUS_SIBLING_OWNER",
    message="同篇文档包含多个 SQL 变体，筛选或维度归属不唯一",
    location="siblings",
)
_METRIC_COLLISION = AdmissionBlocker(
    code="METRIC_CONFLICT", message="同一指标标识缺少一致的物理绑定或口径", location="metrics"
)
_RESTRICTIONS = AdmissionBlocker(
    code="UNSUPPORTED_RESTRICTIONS",
    message="SQL 变体含未支持的业务条件、例外、有效期或精度约束，须人工审校",
    location="restrictions",
)
_UNBOUND_BUSINESS_FORMULA = "按业务文档所述口径计算，具体计算依据见关联专题。"
_UNBOUND_PENDING_REASON = "固定快照缺少所需物理绑定，待补充绑定后方可取数。"
_GRAIN_PENDING_REASON = "尚未取得完整的物理粒度证明，当前只能解释业务口径。"

_SAFE_MESSAGES = {
    _AMBIGUOUS_OWNER.code: _AMBIGUOUS_OWNER.message,
    _RESTRICTIONS.code: _RESTRICTIONS.message,
    "GRAIN_UNPROVEN": "物理粒度未经固定快照证明，请核实粒度字段",
    "TABLE_NOT_FOUND": "固定快照缺少可查询的来源表",
    "COLUMN_NOT_FOUND": "固定快照缺少所需的物理列",
    "FILTER_REJECTED": "筛选条件未通过校验，请核实依据后重建",
    "MULTI_SOURCE_UNSUPPORTED": "SQL 变体仅支持单一物理来源",
}


@dataclass
class Claim:
    statement: Statement
    sources: list = field(default_factory=list)
    destination: str = ""
    ref: str = ""
    reason: str = ""
    paragraph: str = ""
    paragraph_sha256: str = ""
    other: list = field(default_factory=list)
    unbound_evidence: dict = field(default_factory=dict)

    def route(self, destination, ref, reason):
        self.destination, self.ref, self.reason = destination, ref, reason

    def conflict(self, candidates, *, restricted=()):
        self.other = []
        for a in candidates:
            raw_def = a.payload.get("business_formula") or a.payload.get("description") or a.name
            safe_def = (
                "口径存在业务分歧，请回读原文核对"
                if raw_def and validate_public_content(raw_def, restricted_identifiers=restricted)
                else raw_def
            )
            safe_ref = (
                f"{a.kind}:r_{digest(a.ref)[:12]}"
                if _ref_contains_restricted(a.ref, restricted)
                else a.ref
            )
            safe_path = (
                "受限资产路径" if _ref_contains_restricted(a.file_path, restricted) else a.file_path
            )
            self.other.append(dict(ref=safe_ref, path=safe_path, definition=safe_def))
        self.route(
            "conflict",
            "",
            "业务分歧 · 同名或同义定义的对象、范围、有效期或口径不唯一，请对照双方依据",
        )

    def spans(self):
        for row in self.sources:
            yield SourceSpan(**{k: row.anchor[k] for k in SourceSpan.model_fields})


def _scope(r):
    return " · ".join(
        (
            r.business_domain,
            r.object,
            r.applicable_scope,
            r.grain,
            r.precision,
            r.effective_from or "起始不限",
            r.effective_to or "截止不限",
        )
    )


def _business_entry(rule: Rule, concept_ref: str) -> dict:
    description = rule.assertion
    if rule.statement_type == "definition" and rule.object in ("数据范围", "数据快照"):
        match = re.fullmatch(r"(数据范围|数据快照)[ \t]*=[ \t]*([^=\r\n`]+)", description)
        if match and match[1] == rule.object and match[2].strip():
            description = f"{rule.object}：{match[2].strip()}"
    entry = dict(
        ref=f"rule:{_domain(rule.business_domain)}__r{digest(rule.model_dump(exclude={'display_label'}))[:24]}",
        display_name=_public_name(rule),
        description=description,
        scope=_scope(rule),
        concept_refs=[concept_ref],
        conditions=rule.conditions,
        exceptions=rule.exceptions,
    )
    for key in ("effective_from", "effective_to"):
        if value := getattr(rule, key):
            entry[key] = value
    return entry


def _business_rule_compatible(rule: Rule, *, restricted=()) -> bool:
    entry = _business_entry(rule, "concept:domain__subject")
    if validate_public_content(
        [
            entry["description"],
            entry["scope"],
            entry["display_name"],
            rule.conditions,
            rule.exceptions,
        ],
        restricted_identifiers=restricted,
    ) or any(
        rule_has_expression(value)
        for value in (
            entry["description"],
            entry["scope"],
            entry["display_name"],
            *rule.conditions,
            *rule.exceptions,
        )
    ):
        return False
    try:
        BusinessRule.model_validate(entry)
        check_scalars(entry)
        for key, value in entry.items():
            _check_business_text(key, json.dumps(value, ensure_ascii=False))
    except (ValidationError, Invalid):
        return False
    return True


def _business_compatible(statement: Statement, *, restricted=()) -> bool:
    if isinstance(statement, Rule):
        if statement.statement_type != "formula":
            return _business_rule_compatible(statement, restricted=restricted)
        values = (
            _public_name(statement),
            statement.object,
            statement.applicable_scope,
        )
    elif statement.statement_type in ("process", "scenario"):
        values = (_public_name(statement), statement.assertion)
    else:
        return True
    return not validate_public_content(values, restricted_identifiers=restricted)


def _propagate_formula_route(primary: Claim, corroborating: list[Claim]) -> None:
    for claim in corroborating:
        claim.route(primary.destination, primary.ref, primary.reason)
        claim.other = deepcopy(primary.other)


def _extension(doc):
    return doc.setdefault("annotations", {}).setdefault("semantica", {"schema_version": 1})


def _aliases(asset):
    data = asset.payload
    return {
        s.casefold()
        for s in (asset.name, data.get("name", ""), *data.get("ai_context", {}).get("synonyms", []))
        if s
    }


def _parse_scope(raw: str) -> tuple[str, str, str, str | None, str | None] | None:
    parts = (raw or "").strip().split(" · ")
    if len(parts) < 7:
        return None
    eff_from = None if parts[-2] == "起始不限" else parts[-2]
    eff_to = None if parts[-1] == "截止不限" else parts[-1]
    return parts[0], parts[1], " · ".join(parts[2:-4]), eff_from, eff_to


def asset_applicable_scope(asset, rule=None):
    if asset.kind == "pending_metric":
        raw = (asset.payload.get("scope") or "").strip()
        if not raw:
            return None
        parsed = _parse_scope(raw)
        if parsed is not None:
            return parsed[2] if rule is None or parsed[0] == rule.business_domain else None
        return raw
    desc = asset.payload.get("description", "")
    parsed_last = _parse_scope(desc.split("\n")[-1])
    if parsed_last is not None and (rule is None or parsed_last[0] == rule.business_domain):
        return parsed_last[2]
    parts = desc.split(" · ")
    if len(parts) >= 2 and (rule is None or parts[0] == rule.object):
        return parts[1]
    return None


def _operands(formula: str) -> str | frozenset[str]:
    _, expression = split_top_level_assignment(formula)
    if not looks_like_aggregate(expression):
        return expression.casefold()
    columns = aggregate_operands(expression)
    if not columns:
        raise ValueError("无法核实聚合公式依赖")
    return columns


def _ref_contains_restricted(value: str, restricted) -> bool:
    if not value:
        return False
    if validate_public_content(value, restricted_identifiers=restricted):
        return True
    if not restricted:
        return False
    folded = unicodedata.normalize("NFKC", value).casefold()
    _, _, body = folded.partition(":")
    parts = [p for p in (body or folded).split("__") if p]
    no_v = [re.sub(r"_(?:v[0-9a-f]{4,}|s[0-9a-f]{16,})$", "", p) for p in parts]
    cleaned = [re.sub(r"_[0-9a-f]{12}$", "", p) for p in no_v]
    for name in restricted:
        if not name:
            continue
        raw = str(name)
        token = unicodedata.normalize("NFKC", raw).casefold()
        slug = re.sub(r"[^a-z0-9]+", "_", token).strip("_")
        name_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        for seg in (*parts, *no_v, *cleaned):
            if (token and token in seg) or (slug and len(slug) >= 2 and slug in seg):
                return True
        for seg in no_v:
            match = re.fullmatch(r"(.+)_([0-9a-f]{12})", seg)
            if match and (
                match[2] == name_hash or (slug and len(match[1]) >= 4 and slug.startswith(match[1]))
            ):
                return True
    return False


def _topic_sections_match(prior_topic, topic) -> bool:
    return [s["content_sha256"] for s in prior_topic["sections"]] == [
        s["content_sha256"] for s in topic["sections"]
    ]


def _contains_restricted_or_sensitive(text: str, restricted) -> bool:
    if not text:
        return False
    normalized = unicodedata.normalize("NFKC", text)
    if has_sensitive_content(normalized) or has_unsafe_source_scalar(normalized):
        return True
    folded = normalized.casefold()
    tokens = (unicodedata.normalize("NFKC", name).casefold() for name in restricted if name)
    return any(
        re.search(rf"(?<![a-z0-9_]){re.escape(token)}(?![a-z0-9_])", folded) for token in tokens
    )


def _variant_semantic_equal(existing_metric, incoming_metric) -> bool:
    left = {k: v for k, v in existing_metric.items() if k not in ("display_name", "description")}
    right = {k: v for k, v in incoming_metric.items() if k not in ("display_name", "description")}
    if left != right:
        return False
    left_desc = existing_metric.get("description") or ""
    right_desc = incoming_metric.get("description") or ""
    if left_desc == right_desc:
        return True
    return left_desc == existing_metric.get("display_name") and right_desc == incoming_metric.get(
        "display_name"
    )


def _domain(domain):
    return "d" + digest(domain)[:16]


def native_concept(name, ref, label, description):
    return dict(
        concept=name,
        type="ValueType",
        extends=["String"],
        description=description,
        annotations=dict(semantica=dict(schema_version=1, ref=ref, display_name=label)),
    )


class NativePlan:
    def __init__(
        self,
        docs,
        claims,
        warehouse,
        *,
        zone_b_catalog=None,
        document_texts=None,
        document_lines=None,
        sql_variant_evidence=None,
        excluded_spans=None,
        restricted_identifiers=None,
    ):
        self.zone_b_catalog = zone_b_catalog
        self.document_texts = document_texts or {}
        self.document_lines = document_lines or {}
        self.excluded_spans = excluded_spans or {}
        self.restricted_identifiers = set(restricted_identifiers or ())
        self.variant_domains = {}
        self.sql_variant_evidence = sql_variant_evidence or {}
        self.review_blockers: list[dict] = []
        self.blocked_targets: set[str] = set()
        self.field_pairs: list[dict] = []
        self.sql_variant_refs: set[str] = set()
        self.unbound_variant_refs: set[str] = set()
        self.before = docs
        self.docs = deepcopy(docs)
        self.claims = claims
        self.warehouse = warehouse
        self.bindings = []
        self.unassigned = {}
        self.topics = {}
        self.physical = set()
        self.draft_concepts = defaultdict(list)
        self.augmented = set()
        self._concept_targets = {}
        self.names = defaultdict(list)
        self.owners = {}
        for path, doc in self.docs.items():
            if path.startswith("ontology/"):
                self.owners[path] = doc
        self.assets = build_assets(docs, include_yaml=False)
        for asset in self.assets.values():
            for name in _aliases(asset):
                self.names[name].append(asset)

    def owner(self, domain):
        matches = [
            (path, doc)
            for path, doc in self.owners.items()
            if domain
            and (
                doc["name"].casefold() in (domain.casefold(), _domain(domain))
                or doc.get("description") in (domain, domain + "业务")
            )
        ]
        if len(matches) > 1:
            raise ValueError("业务域命中多个本体，需核实归属")
        return matches[0] if matches else (None, None)

    def _domain_prefixes(self, domain: str) -> set[str]:
        if not domain:
            return set()
        return {
            _domain(domain),
            stable_variant_metric_ref(domain, "x").split(":")[1].split("__")[0],
            stable_variant_metric_ref(domain, "x", opaque=True).split(":")[1].split("__")[0],
        }

    def _metric_matches_frozen_target(self, asset, target: str, domain: str | None) -> bool:
        if asset.kind not in ("metric", "pending_metric"):
            return False
        if domain:
            prefix = asset.ref.split(":")[1].split("__")[0]
            if (
                prefix not in self._domain_prefixes(domain)
                and self.variant_domains.get(asset.ref) != domain
            ):
                return False
        metric_part = asset.ref.split("__", 1)[-1]
        no_v = re.sub(r"_(?:v[0-9a-f]{4,}|s[0-9a-f]{16,})$", "", metric_part)
        target_hash12 = hashlib.sha256(target.encode("utf-8")).hexdigest()[:12]
        key = target.casefold()
        undated = digest(key)
        expected_parts = {f"m{undated[:20]}"}
        scope_raw = (
            asset.payload.get("scope")
            if asset.kind == "pending_metric"
            else (asset.payload.get("description") or "").splitlines()[-1]
            if (asset.payload.get("description") or "").strip()
            else ""
        )
        parsed = _parse_scope(scope_raw or "")
        if parsed is not None:
            _, _, app_scope, eff_from, eff_to = parsed
            expected_parts.add(f"m{digest(undated, app_scope)[:20]}")
            if eff_from or eff_to:
                dated = digest(key, eff_from, eff_to)
                expected_parts.add(f"m{dated[:20]}")
                expected_parts.add(f"m{digest(dated, app_scope)[:20]}")
        return (
            metric_part in expected_parts
            or no_v.endswith("_" + target_hash12)
            or no_v == f"m_{target_hash12}"
        )

    def _concept_belongs_to_target(self, asset, target_text: str) -> bool:
        if not re.fullmatch(r"concept:[^:]+__c[0-9a-f]{20}", asset.ref):
            return True
        known = self._concept_targets.get(asset.ref)
        if known is not None:
            return known == target_text.casefold()
        if asset.ref.endswith(f"__c{digest(target_text)[:20]}"):
            return True
        linked_scopes = []
        for item in self.assets.values():
            if item.kind == "rule" and asset.ref in item.payload.get("concept_refs", ()):
                parsed = _parse_scope(item.payload.get("scope") or "")
                if parsed is not None:
                    linked_scopes.append((parsed[0], parsed[1], parsed[2]))
        if linked_scopes:
            return any(
                asset.ref
                == f"concept:{_domain(dom)}__c{digest(dom, target_text.casefold(), obj, scp)[:20]}"
                for dom, obj, scp in linked_scopes
            )
        return False

    def matches(self, r, kinds, *, ignore_window=False):
        _, owner = self.owner(r.business_domain)
        refs = (
            {
                c["annotations"]["semantica"]["ref"].split(":")[1].split("__")[0]
                for c in owner["ontology"]
            }
            if owner
            else set()
        )
        refs.add(_domain(r.business_domain))
        refs.update(self._domain_prefixes(r.business_domain))
        return list(
            {
                a.ref: a
                for name in {r.target.casefold(), _public_name(r).casefold()}
                for a in self.names.get(name, [])
                if a.kind in kinds
                and (ignore_window or not isinstance(r, Rule) or applicable(r, a))
                and (
                    self.variant_domains.get(a.ref) == r.business_domain
                    or a.ref.split(":")[1].split("__")[0] in refs
                    or (owner and a.file_path in self.owners and self.owners[a.file_path] is owner)
                )
            }.values()
        )

    def topic(self, domain, group):
        flows = [c for c in group if c.statement.statement_type == "process"]
        if not flows:
            return
        paragraphs = defaultdict(list)
        for claim in group:
            s = claim.statement
            if s.statement_type in ("skip", "reference"):
                continue
            text = s.assertion.strip()
            if s.statement_type == "formula":
                if not self.owner(domain)[1] and not any(
                    v.statement.statement_type == "definition" for v in group
                ):
                    continue
                name = _public_name(s)
                text = f"{name} 的适用范围为{s.applicable_scope}，具体口径见指标定义。"
            paragraphs[text].append(claim)
        flow = flows[0].statement
        title = _public_name(flow)
        path = f"knowledge/{_domain(domain)}/t{digest(flow.target)[:16]}.md"
        body = f"# {title}\n\n" + "\n\n".join(paragraphs) + "\n"
        if validate_public_content(
            [title, *paragraphs], restricted_identifiers=self.restricted_identifiers
        ):
            raise ValueError("专题包含受限内容")
        doc = parse_topic(path, body)
        is_labeled = bool(
            flow.display_label
            and flow.display_label.strip().casefold() != flow.target.strip().casefold()
        )
        domain_prefixes = self._domain_prefixes(domain)
        matches = [
            d
            for p, d in self.before.items()
            if p.startswith("knowledge/")
            and d["content_sha256"] == doc["content_sha256"]
            and (
                not domain
                or not (len(p.split("/")) >= 3 and re.fullmatch(r"d[0-9a-f]{16}", p.split("/")[1]))
                or p.split("/")[1] in domain_prefixes
            )
            and (
                p == path
                or (not is_labeled and not re.fullmatch(r"knowledge/[^/]+/t[0-9a-f]{16}\.md", p))
            )
        ]
        if len(matches) > 1:
            raise ValueError("专题内容命中多解")
        if matches:
            doc = matches[0]
        elif path in self.before:
            # Never replace a manually edited paragraph by regenerating its file.
            old = self.before[path]
            lines = old["markdown"].split("\n")
            prior = ["\n".join(lines[p["start_line"] - 1 : p["end_line"]]) for p in old["sections"]]
            if not set(prior) <= paragraphs.keys():
                raise ValueError("专题段落或原文已改变，需重新绑定证据")
            extra = [p for p in paragraphs if p not in prior]
            doc = (
                parse_topic(path, old["markdown"].rstrip() + "\n\n" + "\n\n".join(extra) + "\n")
                if extra
                else old
            )
        if not matches:
            self.docs[path] = doc
        ref = doc["ref"]
        self.topics[domain] = [dict(ref=ref, purpose="background")]
        by_hash = {sha(p): cs for p, cs in paragraphs.items()}
        if len(doc["sections"]) != len(by_hash):
            raise ValueError("段落无法唯一绑定")
        for section in doc["sections"]:
            cs = by_hash[section["content_sha256"]]
            anchor = section["section_anchor"]
            spans = {tuple(span.model_dump().values()): span for c in cs for span in c.spans()}
            if not matches and self.before.get(path) != doc:
                self.bindings.append(
                    TopicBinding(
                        knowledge_ref=ref,
                        section_anchor=anchor,
                        content_sha256=section["content_sha256"],
                        source_evidence_refs=list(spans.values()),
                    )
                )
            for c in cs:
                c.paragraph = ref + "#" + anchor
                c.paragraph_sha256 = section["content_sha256"]
                if c.statement.statement_type == "process":
                    c.route("reuse" if matches else "topic", ref, "按原文段落绑定流程依据")

    def mapping(self, r, owner, concept):
        # Only an explicit logical-field declaration can request a new binding.
        names = re.findall(r"逻辑字段[ ：:]*([A-Za-z][A-Za-z0-9_]*)", r.assertion)
        if not names or not self.warehouse:
            return
        candidates = []
        for path, mapping in self.docs.items():
            if not path.startswith("mappings/") or mapping["ontology_ref"]["name"] != owner["name"]:
                continue
            for file, model in self.docs.items():
                if (
                    not file.startswith("semantic_models/")
                    or model["name"] != mapping["semantic_model_ref"]["name"]
                ):
                    continue
                for dataset in model["datasets"]:
                    if names[0] in {f["name"] for f in dataset["fields"]}:
                        candidates.append((mapping, dataset["name"] + "." + names[0]))
        if not candidates:
            return
        if len(candidates) != 1 or len(names) != 1:
            raise ValueError("逻辑字段或映射归属有歧义")
        mapping, logical = candidates[0]
        self.physical.add(bind_concept(mapping, concept, logical))

    def include_draft(self, path, doc):
        # Index uncommitted draft concepts only; drafts are never proof of a published definition.
        committed = {
            c["annotations"]["semantica"]["ref"]
            for c in self.before.get(path, {}).get("ontology", [])
        }
        for concept in doc["ontology"]:
            data = concept["annotations"]["semantica"]
            if data["ref"] in committed:
                continue
            self.draft_concepts[data["display_name"].strip().casefold()].append(
                (path, doc, data["ref"])
            )

    def _public_formula_text(self, r, *, allow_business_equation=False):
        if validate_public_content(
            r.assertion,
            allow_business_equation=allow_business_equation,
            restricted_identifiers=self.restricted_identifiers,
        ):
            return _UNBOUND_BUSINESS_FORMULA
        return r.assertion

    def _expected_metric_refs(self, r):
        key = r.target.casefold()
        suffix = (
            digest(key, r.effective_from, r.effective_to)
            if r.effective_from or r.effective_to
            else digest(key)
        )
        domain = _domain(r.business_domain)
        return {
            f"metric:{domain}__m{suffix[:20]}",
            f"metric:{domain}__m{digest(suffix, r.applicable_scope)[:20]}",
        }

    def _metric_identity_compatible(self, asset, r):
        expected = self._expected_metric_refs(r)
        if asset.ref in expected:
            return True
        if re.fullmatch(r"metric:[^:]+__m[0-9a-f]{20}", asset.ref):
            return False
        is_labeled = bool(
            r.display_label and r.display_label.strip().casefold() != r.target.strip().casefold()
        )
        return (asset.name.casefold() == r.target.casefold()) if is_labeled else True

    def _pending_formula_matches(self, stored, r, *, allow_business_equation):
        pub_formula = self._public_formula_text(r, allow_business_equation=allow_business_equation)
        if pub_formula == _UNBOUND_BUSINESS_FORMULA or stored != pub_formula:
            return False
        formula = (r.formula or "").strip()
        if not formula:
            return False
        stored_text = stored.strip()
        stored_lhs, stored_rhs = split_top_level_assignment(stored_text)
        _, rule_rhs = split_top_level_assignment(formula)
        if validate_public_content(
            rule_rhs,
            allow_business_equation=True,
            restricted_identifiers=self.restricted_identifiers,
        ):
            return False
        if stored_text == formula:
            return True
        return bool(stored_lhs) and stored_rhs.strip() == rule_rhs.strip()

    def _draft_definition(self, r, concepts, concept_ref):
        keys = {r.target.strip().casefold(), _public_name(r).strip().casefold()}
        candidates = list(
            {
                (path, ref): (path, original, ref)
                for key in keys
                for path, original, ref in self.draft_concepts.get(key, [])
                if not (re.fullmatch(r"concept:[^:]+__c[0-9a-f]{20}", ref) and ref != concept_ref)
            }.values()
        )
        if not candidates:
            return None
        if len(candidates) != 1 or concepts:
            raise ValueError("业务分歧 · 人工稿与已发布概念的归属不唯一，请核对定义")
        path, original, ref = candidates[0]
        if path in self.docs and path not in self.augmented:
            base = self.before.get(path)
            if base is not None:
                committed = {c["annotations"]["semantica"]["ref"] for c in base.get("ontology", [])}
                stripped = deepcopy(original)
                stripped["ontology"] = [
                    c
                    for c in stripped.get("ontology", [])
                    if c["annotations"]["semantica"]["ref"] in committed
                ]
                if stripped != base or self.docs[path] != base:
                    raise ValueError(f"{path} 与人工稿存在差异，请核对文件后重新分析")
            self.docs[path] = deepcopy(original)
            if path.startswith("ontology/"):
                self.owners[path] = self.docs[path]
        owner = self.docs.setdefault(path, deepcopy(original))
        if path.startswith("ontology/"):
            self.owners[path] = owner
        (concept,) = [c for c in owner["ontology"] if c["annotations"]["semantica"]["ref"] == ref]
        if (
            r.statement_type != "definition"
            or concept["description"].strip() != r.assertion.strip()
            or concept["type"] != "ValueType"
            or concept.get("extends") != ["String"]
        ):
            raise ValueError("业务分歧 · 人工稿与跨篇定义不一致，请核对原文后重新分析")
        if r.business_domain in self.topics:
            refs = concept["annotations"]["semantica"].setdefault("knowledge_refs", [])
            for link in self.topics[r.business_domain]:
                if link not in refs:
                    refs.append(deepcopy(link))
        self.augmented.add(path)
        return owner, ref

    def business(self, claim):
        r = claim.statement
        domain = r.business_domain
        path, owner = self.owner(domain)
        key = digest(domain, r.target.casefold(), r.object, r.applicable_scope)[:20]
        concept_ref = f"concept:{_domain(domain)}__c{key}"
        is_labeled = bool(
            r.display_label and r.display_label.strip().casefold() != r.target.strip().casefold()
        )
        concepts = self.matches(r, {"concept"})
        if r.statement_type != "definition":
            concepts = [c for c in concepts if self._concept_belongs_to_target(c, r.target)]
        if not concepts:
            if concept_ref in self.assets and self.assets[concept_ref].kind == "concept":
                concepts = [self.assets[concept_ref]]
            elif r.statement_type != "definition":
                dom_prefix = _domain(domain)
                concepts = [
                    a
                    for a in self.assets.values()
                    if a.kind == "concept"
                    and a.ref.startswith(f"concept:{dom_prefix}__c")
                    and self._concept_belongs_to_target(a, r.target)
                ]
        if len(concepts) > 1:
            return claim.conflict(concepts, restricted=self.restricted_identifiers)
        if concepts and (
            (
                r.statement_type == "definition"
                and re.fullmatch(r"concept:[^:]+__c[0-9a-f]{20}", concepts[0].ref)
                and concepts[0].ref != concept_ref
            )
            or (
                is_labeled
                and concepts[0].ref != concept_ref
                and (
                    (
                        re.fullmatch(r"concept:[^:]+__c[0-9a-f]{20}", concepts[0].ref)
                        and not (
                            r.statement_type != "definition"
                            and self._concept_belongs_to_target(concepts[0], r.target)
                        )
                    )
                    or (
                        not re.fullmatch(r"concept:[^:]+__c[0-9a-f]{20}", concepts[0].ref)
                        and concepts[0].name.casefold() != r.target.casefold()
                    )
                )
            )
        ):
            return claim.conflict(concepts, restricted=self.restricted_identifiers)
        draft = self._draft_definition(r, concepts, concept_ref)
        if draft:
            owner, concept_ref = draft
        if concepts:
            concept_ref = concepts[0].ref
        entry = _business_entry(r, concept_ref)
        rules = self.matches(r, {"rule"})
        if not rules and entry["ref"] in self.assets and self.assets[entry["ref"]].kind == "rule":
            rules = [self.assets[entry["ref"]]]
        if rules:
            expected = [rule_identity(entry)]
            if r.object in r.assertion and r.grain == r.precision == "不适用":
                expected.append(rule_identity(dict(entry, scope=r.applicable_scope)))
            exact = [
                a
                for a in rules
                if rule_identity(a.payload) in expected
                and (
                    a.ref == entry["ref"]
                    if re.fullmatch(r"rule:[^:]+__r[0-9a-f]{24}", a.ref)
                    else (
                        not is_labeled
                        or a.ref == entry["ref"]
                        or a.name.casefold() == r.target.casefold()
                    )
                )
            ]
            if len(exact) == 1:
                return claim.route("reuse", exact[0].ref, "已发布规则的范围、条件及口径一致")
            return claim.conflict(rules, restricted=self.restricted_identifiers)
        if concepts and r.statement_type == "definition":
            if (
                concepts[0].payload["description"] == r.assertion
                and not (r.conditions or r.exceptions or r.effective_from or r.effective_to)
                and r.object in r.assertion
                and r.applicable_scope in r.assertion
            ):
                return claim.route("reuse", concept_ref, "已发布概念及适用对象一致")
            if not (
                (r.effective_from or r.effective_to)
                and self.matches(r, {"rule"}, ignore_window=True)
            ):
                return claim.conflict(concepts, restricted=self.restricted_identifiers)
        if not owner:
            name = _domain(domain)
            path = f"ontology/{name}.ontology.yaml"
            owner = self.docs[path] = self.owners[path] = dict(
                version="0.3.0.dev0", name=name, description=domain, ontology=[]
            )
        target_names = {r.target.casefold(), _public_name(r).casefold()}
        if not any(c["annotations"]["semantica"]["ref"] == concept_ref for c in owner["ontology"]):
            same_target = [
                c
                for c in owner["ontology"]
                if (
                    self._concept_targets.get(
                        c.get("annotations", {}).get("semantica", {}).get("ref")
                    )
                    == r.target.casefold()
                )
                or (
                    c.get("annotations", {}).get("semantica", {}).get("display_name", "").casefold()
                    in target_names
                    and self._concept_targets.get(
                        c.get("annotations", {}).get("semantica", {}).get("ref"),
                        r.target.casefold(),
                    )
                    == r.target.casefold()
                    and (
                        c.get("annotations", {}).get("semantica", {}).get("ref") not in self.assets
                        or self._concept_belongs_to_target(
                            self.assets[c["annotations"]["semantica"]["ref"]], r.target
                        )
                    )
                )
            ]
            if r.statement_type != "definition" and len(same_target) > 1:
                raise ValueError("目标归属概念不唯一，请核对定义与适用范围")
            if r.statement_type != "definition" and len(same_target) == 1:
                concept_ref = same_target[0]["annotations"]["semantica"]["ref"]
                entry = _business_entry(r, concept_ref)
            else:
                concept = native_concept("C" + key, concept_ref, _public_name(r), r.assertion)
                if domain in self.topics:
                    concept["annotations"]["semantica"]["knowledge_refs"] = deepcopy(
                        self.topics[domain]
                    )
                owner["ontology"].append(concept)
                self._concept_targets[concept_ref] = r.target.casefold()
                self.mapping(r, owner, owner["ontology"][-1])
        rules = _extension(owner).setdefault("rules", [])
        if draft:
            matching = [rule for rule in rules if rule["display_name"].casefold() in target_names]
            if matching:
                if len(matching) != 1 or rule_identity(matching[0]) != rule_identity(entry):
                    raise ValueError("业务分歧 · 人工稿规则与跨篇口径不一致，请核对原文")
                return claim.route("rule", matching[0]["ref"], "沿用同一草稿的概念和规则")
        same_ref_rules = [rule for rule in rules if rule["ref"] == entry["ref"]]
        if same_ref_rules:
            if len(same_ref_rules) == 1 and rule_identity(same_ref_rules[0]) == rule_identity(
                entry
            ):
                return claim.route("rule", same_ref_rules[0]["ref"], "沿用同批一致业务规则")
            raise ValueError("业务分歧 · 同批规则口径不一致，请核对原文")
        rules.append(entry)
        claim.route("rule", entry["ref"], "本体概念与结构化业务规则，保留条件及例外")

    def _resolve_metric_refs(self, name: str, rule, metrics: dict[str, str]) -> set[str]:
        frozen_refs = {
            asset.ref
            for asset in self.assets.values()
            if self._metric_matches_frozen_target(asset, name, rule.business_domain)
            and (not isinstance(rule, Rule) or applicable(rule, asset))
        }
        if name.casefold() in metrics:
            frozen_refs.add(metrics[name.casefold()])
        matched_assets = self.matches(
            rule.model_copy(update={"target": name, "display_label": None}),
            {"metric", "pending_metric"},
        )
        refs = set(frozen_refs)
        for asset in matched_assets:
            if (
                frozen_refs
                and re.search(
                    r"__(?:m[0-9a-f]{20}|.*_[0-9a-f]{12}(?:_(?:v[0-9a-f]{4,}|s[0-9a-f]{16,}))?)$",
                    asset.ref,
                )
                and not self._metric_matches_frozen_target(asset, name, rule.business_domain)
            ):
                continue
            refs.add(asset.ref)
        return refs

    def dependencies(self, rule, metrics):
        # Match only operands. A name on the left of '=' is never a dependency.
        operands = _operands(rule.formula)
        candidate_names = set(metrics)
        for name, assets in self.names.items():
            if name in operands and any(a.kind in ("metric", "pending_metric") for a in assets):
                candidate_names.add(name)
        if isinstance(operands, str):
            for token in re.findall(r"[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]*", operands):
                if token.casefold() not in candidate_names:
                    candidate_names.add(token.casefold())
        names = {}
        for name in candidate_names:
            if name not in operands:
                continue
            resolved = self._resolve_metric_refs(name, rule, metrics)
            if resolved:
                names[name] = resolved
        found = set()
        for name in sorted(names, key=len, reverse=True):
            if name not in operands:
                continue
            if len(names[name]) != 1:
                raise ValueError("依赖指标存在多个同义定义，需人工核实")
            found.update(names[name])
            if isinstance(operands, str):
                operands = operands.replace(name, "\x00")
        if metrics[rule.target.casefold()] in found:
            raise ValueError("公式不能引用自身")
        return sorted(found)

    def _asset_applicable_scope(self, asset, rule):
        return asset_applicable_scope(asset, rule)

    def _metric_matches(self, rule):
        candidates = {a.ref: a for a in self.matches(rule, {"metric", "pending_metric"})}
        for ref in self._expected_metric_refs(rule):
            asset = self.assets.get(ref)
            if asset and asset.kind in ("metric", "pending_metric") and applicable(rule, asset):
                candidates.setdefault(asset.ref, asset)
        result = []
        for asset in candidates.values():
            asset_scope = self._asset_applicable_scope(asset, rule)
            if asset_scope is None or asset_scope == rule.applicable_scope:
                result.append(asset)
        return result

    def metric(self, claim, metrics):
        r = claim.statement
        if (
            not self.warehouse
            or not r.formula
            or (structured_evidence(claim) is None and r.formula not in r.assertion)
        ):
            raise ValueError("公式缺少数仓项目或原文依据")
        is_structured = bool(structured_evidence(claim))
        domain = r.business_domain
        _, owner = self.owner(domain)
        existing = self._metric_matches(r)
        deps = self.dependencies(r, metrics)
        if existing:
            if len(existing) == 1:
                a = existing[0]
                p = a.payload
                same = (
                    self._metric_identity_compatible(a, r)
                    and p.get("scope") == _scope(r)
                    and (p.get("unit") or "不适用") == r.unit
                )
                if a.kind == "pending_metric":
                    same = (
                        same
                        and self._pending_formula_matches(
                            p["business_formula"],
                            r,
                            allow_business_equation=not is_structured,
                        )
                        and sorted(p.get("depends_on_metrics", [])) == deps
                    )
                if a.kind == "metric":
                    same = (
                        not deps
                        and self._metric_identity_compatible(a, r)
                        and (p.get("description") or "").split("\n")[0] != _UNBOUND_BUSINESS_FORMULA
                        and same_metric(r, a, _scope(r), self.assets)
                    )
                if same:
                    if a.kind == "metric" and not self._mapping_context_ok(claim):
                        self._block_claims([claim], a.ref, [_METRIC_COLLISION])
                        return
                    metrics[r.target.casefold()] = a.ref
                    return claim.route("reuse", a.ref, "已发布指标及口径一致")
            return claim.conflict(existing, restricted=self.restricted_identifiers)
        ref = metrics[r.target.casefold()]
        if not deps and owner and self._formal_dataset(r, owner) is not None:
            if not self._mapping_context_ok(claim):
                self._block_claims([claim], ref, [_METRIC_COLLISION])
                return
            if self.formal(r, owner, ref):
                return claim.route("metric", ref, "已核对逻辑字段与 B 区来源，正式指标候选仍须审批")
        candidate_formula = self._public_formula_text(r, allow_business_equation=not is_structured)
        business_formula = (
            candidate_formula
            if self._pending_formula_matches(
                candidate_formula, r, allow_business_equation=not is_structured
            )
            else _UNBOUND_BUSINESS_FORMULA
        )
        entry = dict(
            ref=ref,
            display_name=_public_name(r),
            business_formula=business_formula,
            pending_reason="缺少可核验的物理绑定或执行条件",
            scope=_scope(r),
            depends_on_metrics=deps,
        )
        if r.unit != "不适用":
            entry["unit"] = r.unit
        public = [entry["display_name"], entry["scope"], r.unit, entry["pending_reason"]]
        try:
            PendingMetric.model_validate(entry)
            if validate_public_content(
                public, restricted_identifiers=self.restricted_identifiers
            ) or validate_public_content(
                [entry["business_formula"]],
                allow_business_equation=not is_structured,
                restricted_identifiers=self.restricted_identifiers,
            ):
                raise ValueError("物理字段或执行条件未核实，须补充合法业务公式或核实绑定")
        except ValidationError:
            raise ValueError("物理字段或执行条件未核实，须补充合法业务公式或核实绑定") from None
        if owner is None:
            self.unassigned[ref] = entry
            return claim.route("unassigned", ref, "待归属本体，保留原公式和拟用标识")
        if domain in self.topics:
            entry["knowledge_refs"] = deepcopy(self.topics[domain])
        _extension(owner).setdefault("pending_metrics", []).append(entry)
        claim.route("pending_metrics", ref, "待绑定，不能取数")

    def _formal_dataset(self, r, owner):
        target, expression = split_top_level_assignment(r.formula)
        match = re.fullmatch(r"(SUM|COUNT|AVG|MIN|MAX)\(([A-Za-z][A-Za-z0-9_]*)\)", expression)
        if (
            owner is None
            or target != r.target
            or not match
            or r.conditions
            or r.exceptions
            or r.effective_from
            or r.effective_to
            or "不适用" in (r.unit, r.grain, r.precision)
        ):
            return None
        if r.target.casefold() in expression.casefold() or not r.object or not r.applicable_scope:
            return None
        models = {
            d["semantic_model_ref"]["name"]
            for p, d in self.docs.items()
            if p.startswith("mappings/") and d["ontology_ref"]["name"] == owner["name"]
        }
        datasets = [
            ds
            for p, d in self.docs.items()
            if p.startswith("semantic_models/") and d["name"] in models
            for ds in d["datasets"]
            if match[2] in {f["name"] for f in ds["fields"]}
            and [r.grain]
            == (ds.get("nonportable_extensions") or [{"data": {}}])[0]["data"].get("grain")
        ]
        return datasets[0] if len(datasets) == 1 else None

    def formal(self, r, owner, ref):
        dataset = self._formal_dataset(r, owner)
        if dataset is None:
            return False
        _, expression = split_top_level_assignment(r.formula)
        if validate_public_content(
            [_public_name(r), _scope(r), r.unit],
            restricted_identifiers=self.restricted_identifiers,
        ):
            return False
        assertion_masked = re.sub(
            rf"`?{re.escape(expression)}`?", _public_name(r), r.assertion, count=1
        )
        if validate_public_content(
            assertion_masked,
            allow_business_equation=True,
            restricted_identifiers=self.restricted_identifiers,
        ) or _contains_restricted_or_sensitive(
            r.assertion.replace(expression, "", 1), self.restricted_identifiers
        ):
            pub_name = _public_name(r)
            tail = r.assertion.partition("，")[2]
            if not validate_public_content(
                pub_name, restricted_identifiers=self.restricted_identifiers
            ) and (
                not tail
                or not validate_public_content(
                    tail, restricted_identifiers=self.restricted_identifiers
                )
            ):
                desc_head = f"{pub_name} = {expression}" + (f"，{tail}" if tail else "")
            else:
                desc_head = _UNBOUND_BUSINESS_FORMULA
        else:
            desc_head = r.assertion
        data = dict(schema_version=1, ref=ref, unit=r.unit)
        if r.business_domain in self.topics:
            data["knowledge_refs"] = deepcopy(self.topics[r.business_domain])
        dataset.setdefault("metrics", []).append(
            dict(
                name=ref.split("__")[1],
                display_name=_public_name(r),
                description=desc_head + "\n" + _scope(r),
                expression={"sql": expression},
                nonportable_extensions=[dict(vendor_name="SEMANTICA", data=data)],
            )
        )
        self.physical.add(ref)
        return True

    def scenario(self, claim, metrics):
        r = claim.statement
        _, owner = self.owner(r.business_domain)
        if not owner:
            raise ValueError("场景须有真实归属本体")
        members = []
        for name in r.metric_names:
            refs = self._resolve_metric_refs(name, r, metrics)
            if len(refs) != 1 or refs & self.unassigned.keys():
                raise ValueError("场景指标缺失、歧义或尚未归属本体")
            members.extend(refs)
        ref = f"scenario:{_domain(r.business_domain)}__s{digest(r.target)[:20]}"
        entry = dict(
            ref=ref,
            display_name=_public_name(r),
            description=r.assertion,
            metric_groups=[dict(name="业务指标", metrics=list(dict.fromkeys(members)))],
        )
        if r.business_domain in self.topics:
            entry["knowledge_refs"] = deepcopy(self.topics[r.business_domain])
        is_labeled = bool(
            r.display_label and r.display_label.strip().casefold() != r.target.strip().casefold()
        )
        existing = self.matches(r, {"scenario"})
        if not existing and ref in self.assets and self.assets[ref].kind == "scenario":
            existing = [self.assets[ref]]
        if existing:
            if (
                len(existing) == 1
                and scenario_identity(existing[0].payload) == scenario_identity(entry)
                and (
                    existing[0].ref == ref
                    or (
                        existing[0].name.casefold() == r.target.casefold()
                        and not re.fullmatch(r"scenario:[^:]+__s[0-9a-f]{20}", existing[0].ref)
                    )
                    if is_labeled
                    else (
                        existing[0].ref == ref
                        or not re.fullmatch(r"scenario:[^:]+__s[0-9a-f]{20}", existing[0].ref)
                    )
                )
            ):
                return claim.route("reuse", existing[0].ref, "复用已发布场景")
            return claim.conflict(existing, restricted=self.restricted_identifiers)
        scenarios = _extension(owner).setdefault("scenarios", [])
        same_ref = [item for item in scenarios if item["ref"] == ref]
        if same_ref:
            if len(same_ref) == 1 and scenario_identity(same_ref[0]) == scenario_identity(entry):
                return claim.route("scenario", ref, "沿用同批一致场景")
            raise ValueError("业务分歧 · 同批场景口径不一致，请核对原文")
        scenarios.append(entry)
        claim.route("scenario", ref, "场景按稳定标识引用同一指标")

    def _mapping_context_ok(self, claim):
        if structured_evidence(claim) is not None:
            return False
        grain = claim.statement.grain
        return all(
            mapping_context_matches(self.document_texts[pair], grain)
            for pair in source_pairs(claim)
            if pair in self.document_texts
        )

    def _same_mapped_formula(self, first, second):
        left, right = first.statement, second.statement
        if not equivalent_formula_surfaces(left, right):
            return False
        owner = self.owner(left.business_domain)[1]
        dataset = self._formal_dataset(left, owner)
        if dataset is None or dataset is not self._formal_dataset(right, owner):
            return False
        return self._mapping_context_ok(first) and self._mapping_context_ok(second)

    def plan_metrics(self, domain, group, formulas):
        versions = defaultdict(list)
        corroborating = {}
        by_ref = {}
        rhs = {}
        for key, claims in formulas.items():
            scopes = {c.statement.applicable_scope for c in claims}
            for c, *others in _equivalent_formula_groups(claims):
                corroborating[id(c)] = others
                r = c.statement
                matches = self._metric_matches(r)
                suffix = (
                    digest(key, r.effective_from, r.effective_to)
                    if r.effective_from or r.effective_to
                    else digest(key)
                )
                legacy = f"metric:{_domain(domain)}__m{suffix[:20]}"
                if len(matches) == 1 and self._metric_identity_compatible(matches[0], r):
                    ref = matches[0].ref
                elif len(scopes) > 1 or legacy in self.assets:
                    ref = f"metric:{_domain(domain)}__m{digest(suffix, r.applicable_scope)[:20]}"
                else:
                    ref = legacy
                rhs[id(c)] = split_top_level_assignment(r.formula or "")[1]
                previous = by_ref.get(ref)
                if previous is not None:
                    if rhs[id(previous)] == rhs[id(c)] and self._same_mapped_formula(previous, c):
                        corroborating[id(previous)].extend([c, *others])
                        continue
                    if (
                        looks_like_aggregate(rhs[id(c)])
                        or looks_like_aggregate(rhs[id(previous)])
                        or formula_identity(previous.statement) == formula_identity(r)
                    ):
                        self._block_claims([previous, c], ref, [_METRIC_COLLISION])
                        return
                by_ref[ref] = c
                versions[key].append((c, ref))
        for key, items in versions.items():
            for c, ref in items:
                r = c.statement
                peers = [
                    (other, other_ref)
                    for other, other_ref in items
                    if other is not c
                    and r.applicable_scope == other.statement.applicable_scope
                    and formula_identity(other.statement) != formula_identity(r)
                    and (
                        rhs[id(other)] != rhs[id(c)]
                        or not equivalent_formula_surfaces(other.statement, r)
                    )
                    and overlaps(
                        r.effective_from,
                        r.effective_to,
                        other.statement.effective_from,
                        other.statement.effective_to,
                    )
                ]
                if peers:
                    c.route(
                        "conflict",
                        "",
                        "业务分歧 · 同名指标有效期交叠且业务口径不同，请核对双方依据",
                    )
                    c.other = [
                        dict(
                            ref=other_ref,
                            path="同批原文",
                            definition=(
                                "公式口径存在业务分歧，请回读原文核对"
                                if validate_public_content(
                                    other.statement.assertion,
                                    restricted_identifiers=self.restricted_identifiers,
                                )
                                else other.statement.assertion
                            ),
                        )
                        for other, other_ref in peers
                    ]
                    continue
                metrics = {key: ref}
                operands = _operands(r.formula)
                for name, candidates in versions.items():
                    if name == key or name not in operands:
                        continue
                    active_peers = [
                        (peer, v)
                        for peer, v in candidates
                        if overlaps(
                            r.effective_from,
                            r.effective_to,
                            peer.statement.effective_from,
                            peer.statement.effective_to,
                        )
                    ]
                    if len(active_peers) != 1:
                        raise ValueError("指标依赖的有效期缺失或有歧义")
                    if active_peers[0][0].destination == "conflict":
                        raise ValueError("依赖指标存在分歧，须先解决冲突")
                    metrics[name] = active_peers[0][1]
                self.metric(c, metrics)
                if self.review_blockers:
                    return
        for items in versions.values():
            for c, _ in items:
                _propagate_formula_route(c, corroborating[id(c)])
        for c in group:
            if c.statement.statement_type == "scenario":
                if any(
                    len(versions.get(name.casefold(), [])) > 1 for name in c.statement.metric_names
                ):
                    raise ValueError("场景引用多个时期的同名指标，须明确有效期")
                if any(
                    versions[name.casefold()][0][0].destination == "conflict"
                    for name in c.statement.metric_names
                    if name.casefold() in versions
                ):
                    raise ValueError("场景引用的指标存在分歧，须先解决冲突")
                self.scenario(
                    c,
                    {
                        key: values[0][1]
                        for key, values in versions.items()
                        if values[0][0].destination in ("metric", "pending_metrics", "reuse")
                    },
                )

    def _is_missing_physical_only(self, proof):
        return proof.outcome is PhysicalOutcome.MISSING_METADATA

    def _ensure_unbound_owner(self, rule):
        path, owner = self.owner(rule.business_domain)
        if owner is not None:
            return owner
        name = _domain(rule.business_domain)
        path = f"ontology/{name}.ontology.yaml"
        if path in self.docs or rule.object in ("", "不适用"):
            raise VariantConflict("OWNER_CONFLICT", "缺少唯一业务概念", "ontology")
        for value in (rule.object, rule.business_domain):
            try:
                check_scalars(value)
                _check_business_text("ontology", value)
            except Invalid as exc:
                raise VariantConflict("OWNER_CONFLICT", str(exc), "ontology") from exc
        key = digest(rule.object)[:20]
        concept_ref = f"concept:{name}__c{key}"
        concept = native_concept("C" + key, concept_ref, rule.object, rule.object)
        self._concept_targets[concept_ref] = rule.object.casefold()
        self.docs[path] = self.owners[path] = dict(
            version="0.3.0.dev0", name=name, description=rule.business_domain, ontology=[concept]
        )
        return self.docs[path]

    def _mount_unbound_variant(self, candidate, ref, filters, blockers):
        rule = candidate.claim.statement
        evidence = candidate.evidence
        formula_claims = [candidate.claim, *candidate.corroborating, *candidate.metadata]
        group = candidate.claims
        definition = dict(
            formula_fingerprint=semantic_fingerprint(
                rule.model_copy(update={"display_label": None})
            ),
            formula=evidence.formula,
            filters=sorted(filters),
            sources=sorted(evidence.source_tables),
            grain=evidence.grain_columns,
            raw_filters=evidence.filter_predicates,
        )
        topic_path = f"knowledge/{_domain(rule.business_domain)}/t{digest(ref, definition)[:20]}.md"
        reason = (
            _GRAIN_PENDING_REASON
            if any(b.location == "grain" for b in blockers)
            else "固定快照缺少来源表，待补充绑定后方可取数。"
            if any(b.code == "TABLE_NOT_FOUND" for b in blockers)
            else _UNBOUND_PENDING_REASON
        )
        paragraphs = {"formula": reason}
        spans = defaultdict(list)
        roles = {}
        for claim in formula_claims:
            spans["formula"].extend(claim.spans())
            roles[id(claim)] = "formula"
        explanations = {
            "required": "计算时须应用业务文档规定的固定筛选条件。",
            "exploratory": "探索性筛选仅供分析参考，不作为固定条件。",
            "dimension": "文档列出的拆解维度尚待核验。",
            "note_only": "筛选范围另有业务说明，详见原文依据。",
            "example": "示例条件不作为固定筛选。",
        }
        rows = []
        for row, origins, peer in candidate.rows:
            role = "dimension" if row.dimension else row.filter_kind
            rows.append(dict(kind=role, cells=row.cells, spans=[s.model_dump() for s in origins]))
            if peer:
                roles[id(peer)] = role
                spans[role].extend(peer.spans())
            spans[role].extend(origins)
        for role, text in explanations.items():
            if spans[role]:
                paragraphs[role] = text
        topic = parse_topic(
            topic_path,
            f"# {_public_name(rule)}\n\n" + "\n\n".join(paragraphs.values()) + "\n",
        )
        sections = dict(zip(paragraphs, topic["sections"], strict=True))
        entry = dict(
            ref=ref,
            display_name=_public_name(rule),
            business_formula=_UNBOUND_BUSINESS_FORMULA,
            pending_reason=reason,
            knowledge_refs=[dict(ref=topic["ref"], purpose="explanation")],
            depends_on_metrics=[],
        )
        scope_candidates = [_scope(rule)]
        if rule.grain != "不适用":
            scope_candidates.append(_scope(rule.model_copy(update={"grain": "不适用"})))
        for candidate_scope in scope_candidates:
            try:
                check_scalars(candidate_scope)
                _check_business_text("scope", candidate_scope)
            except Invalid:
                continue
            entry["scope"] = candidate_scope
            break
        if rule.unit and rule.unit != "不适用":
            try:
                check_scalars(rule.unit)
                _check_business_text("unit", rule.unit)
            except Invalid:
                pass
            else:
                entry["unit"] = rule.unit
        try:
            if validate_public_content(
                [
                    entry.get(k)
                    for k in ("display_name", "business_formula", "pending_reason", "scope", "unit")
                ],
                restricted_identifiers=self.restricted_identifiers,
            ):
                raise VariantConflict(
                    "PENDING_REJECTED", "待绑定指标包含受限内容", "pending_metrics"
                )
            validated = PendingMetric.model_validate(entry)
            check_scalars(entry)
            for key, value in validated.model_dump(exclude_none=True).items():
                _check_business_text(key, json.dumps(value, ensure_ascii=False))
        except (Invalid, ValidationError) as exc:
            raise VariantConflict("PENDING_REJECTED", str(exc), "pending_metrics") from exc
        if ref in self.sql_variant_refs or (
            ref in self.assets and self.assets[ref].kind != "pending_metric"
        ):
            raise VariantConflict("METRIC_CONFLICT", "指标标识已占用", "metrics")
        owner = self._ensure_unbound_owner(rule)
        pending = _extension(owner).setdefault("pending_metrics", [])
        existing = next((item for item in pending if item["ref"] == ref), None)
        existing_same = existing is not None and (
            existing == entry
            or (
                (ref in self.assets or ref in self.unbound_variant_refs)
                and {k: v for k, v in existing.items() if k != "display_name"}
                == {k: v for k, v in entry.items() if k != "display_name"}
            )
        )
        if (existing is not None and not existing_same) or (ref in self.assets and not existing):
            raise VariantConflict(
                "METRIC_CONFLICT", "同一业务变体待绑定定义不一致", "pending_metrics"
            )
        prior_topic = self.docs.get(topic_path)
        topic_same = (
            prior_topic is None
            or prior_topic == topic
            or (existing_same and _topic_sections_match(prior_topic, topic))
        )
        if not topic_same or (existing and topic_path not in self.docs):
            raise VariantConflict("TOPIC_CONFLICT", "已有专题与说明不一致", "knowledge_refs")
        if prior_topic is not None:
            topic = prior_topic
            sections = dict(zip(paragraphs, topic["sections"], strict=True))
        if not existing:
            pending.append(entry)
        if topic_path not in self.before:
            self.docs[topic_path] = topic
        for role, section in sections.items():
            anchor = section["section_anchor"]
            previous = next(
                (
                    b
                    for b in self.bindings
                    if b.knowledge_ref == topic["ref"] and b.section_anchor == anchor
                ),
                None,
            )
            if previous:
                self.bindings.remove(previous)
                spans[role].extend(previous.source_evidence_refs)
            unique = {tuple(s.model_dump().values()): s for s in spans[role]}
            self.bindings.append(
                TopicBinding(
                    knowledge_ref=topic["ref"],
                    section_anchor=anchor,
                    content_sha256=section["content_sha256"],
                    source_evidence_refs=[unique[k] for k in sorted(unique)],
                )
            )
        for claim in group:
            role = roles[id(claim)]
            section = sections[role]
            claim.unbound_evidence = dict(definition=definition, rows=rows, role=role)
            claim.paragraph = topic["ref"] + "#" + section["section_anchor"]
            claim.paragraph_sha256 = section["content_sha256"]
            claim.route(
                "reuse" if ref in self.assets else "pending_metrics",
                ref,
                "固定快照缺少物理绑定，保留业务证据待后续绑定",
            )
        self.unbound_variant_refs.add(ref)
        self.variant_domains[ref] = rule.business_domain

    def _review_variant(self, group, evidence, blockers):
        opaque = bool(
            validate_public_content(
                [evidence.domain, evidence.metric_name],
                restricted_identifiers=self.restricted_identifiers,
            )
        )
        ref = stable_variant_metric_ref(
            evidence.domain, evidence.metric_name, evidence.filter_predicates, opaque=opaque
        )
        self._block_claims(group, ref, blockers)

    def _block_claims(self, group, ref, blockers):
        diagnostics = [
            dict(
                code=b.code,
                location=b.location,
                target_ref=ref,
                message=_SAFE_MESSAGES.get(
                    b.code, "SQL 变体未通过物理或语义校验，请核实依据后重建"
                ),
            )
            for b in blockers
        ]
        self.review_blockers.extend(diagnostics)
        self.blocked_targets.update(c.statement.target for c in group)
        first = diagnostics[0]
        for c in group:
            c.route("review_blocker", "", f"[{first['code']}] {first['message']}")

    def _mount_variant(self, group, admitted, note_spans):
        path, model, dataset = variant_dataset(self.docs, self.before, admitted)
        dimensions = supported_dimensions(
            self.assets, model["name"], dataset["name"], admitted.proven_dimensions
        )
        spans = {
            tuple(s.model_dump().values()): s for sources in note_spans.values() for s in sources
        }
        rule = group[0].statement
        public_rule = rule.model_copy(update={"target": _public_name(rule)})
        metric, topic = variant_metric(public_rule, admitted, dimensions, note_spans)
        ref = admitted.metric_ref
        existing = [
            m for m in dataset["metrics"] if m["nonportable_extensions"][0]["data"]["ref"] == ref
        ]
        reused_existing = (
            len(existing) == 1
            and (ref in self.assets or ref in self.sql_variant_refs)
            and _variant_semantic_equal(existing[0], metric)
        )
        if existing != [metric] and not reused_existing:
            if ref in self.assets:
                for c in group:
                    c.conflict([self.assets[ref]], restricted=self.restricted_identifiers)
                return
            if ref in self.sql_variant_refs or any(
                obj["name"].casefold() == metric["name"].casefold()
                for obj in dataset["fields"] + dataset["metrics"]
            ):
                raise VariantConflict("METRIC_CONFLICT", "同名或同标识指标口径不同", "metrics")
            dataset["metrics"].append(metric)
        if topic:
            topic_path, doc = topic
            prior_topic = self.docs.get(topic_path)
            topic_compatible = (
                prior_topic is None
                or prior_topic == doc
                or (reused_existing and _topic_sections_match(prior_topic, doc))
            )
            if not topic_compatible:
                raise VariantConflict("TOPIC_CONFLICT", "已有专题与说明不一致", "knowledge_refs")
            if prior_topic is not None:
                doc = prior_topic
            section = doc["sections"][0]
            if spans:
                previous = next((b for b in self.bindings if b.knowledge_ref == doc["ref"]), None)
                if previous:
                    spans.update(
                        {tuple(s.model_dump().values()): s for s in previous.source_evidence_refs}
                    )
                    self.bindings.remove(previous)
                self.bindings.append(
                    TopicBinding(
                        knowledge_ref=doc["ref"],
                        section_anchor=section["section_anchor"],
                        content_sha256=section["content_sha256"],
                        source_evidence_refs=[spans[k] for k in sorted(spans)],
                    )
                )
            if topic_path not in self.before:
                self.docs[topic_path] = doc
            for c in group[1:]:
                if c.statement.statement_type != "filter" or not any(
                    tuple(s.model_dump().values()) in spans for s in c.spans()
                ):
                    continue
                c.paragraph = doc["ref"] + "#" + section["section_anchor"]
                c.paragraph_sha256 = section["content_sha256"]
        if not model["datasets"]:
            model["datasets"].append(dataset)
            self.docs[path] = model
        else:
            for index, ds in enumerate(model["datasets"]):
                if ds["name"] == dataset["name"]:
                    model["datasets"][index] = dataset
                    break
        if ref not in self.sql_variant_refs:
            self.field_pairs.extend(
                dict(
                    old_field=admitted.physical_column_casing[key],
                    new_field=value,
                    target_asset=ref,
                    status="matched",
                )
                for key, value in (admitted.logical_fields | admitted.partition_fields).items()
            )
        self.physical.add(ref)
        self.sql_variant_refs.add(ref)
        self.variant_domains[ref] = group[0].statement.business_domain
        for c in group:
            c.route(
                "reuse" if ref in self.assets else "metric",
                ref,
                "已核实冻结快照的物理来源、粒度和逻辑字段，待人工审校",
            )

    def _has_unsupported_restrictions(self, candidate):
        rule, peers, evidence = candidate.claim.statement, candidate.peers, candidate.evidence
        if (
            candidate.unrecoverable_filter
            or rule.conditions
            or rule.exceptions
            or rule.effective_from
            or rule.effective_to
            or rule.precision != "不适用"
            or validate_public_content(
                [
                    _public_name(rule),
                    rule.object,
                    rule.applicable_scope,
                    rule.business_domain,
                    rule.grain,
                    rule.unit,
                    evidence.explanatory_notes,
                ],
                restricted_identifiers=self.restricted_identifiers
                | {
                    name
                    for item in structured_evidence(candidate.claim) or ()
                    for name in physical_identifiers(item)
                },
            )
            or any(unsafe_public_text(note) for row, _, _ in candidate.rows for note in row.notes)
        ):
            return True
        accounted = {
            re.sub(r"\s+", " ", value.strip().strip("`")).casefold()
            for value in (*evidence.filter_predicates, *evidence.explanatory_notes)
        }
        for peer in peers:
            s = peer.statement
            if s.exceptions or s.effective_from or s.effective_to or s.precision != "不适用":
                return True
            if s.statement_type == "filter":
                excluded = {
                    value.strip().strip("`")
                    for row, _, owner in candidate.rows
                    if owner is peer and row.filter_kind in ("exploratory", "example")
                    for value in (row.predicate, *row.notes)
                }
                for cond in s.conditions:
                    if cond.strip().strip("`") in excluded:
                        continue
                    normalized = re.sub(r"\s+", " ", cond.strip().strip("`")).casefold()
                    if normalized and normalized not in accounted:
                        return True
            elif s.conditions:
                return True
        return False

    def _plan_variants(self):
        all_targets = {
            c.statement.target.casefold()
            for c in self.claims
            if c.statement.statement_type == "formula"
        }
        documents = defaultdict(list)
        for claim in self.claims:
            for pair in source_pairs(claim) or {None}:
                documents[pair].append(claim)
        candidates = []
        routed = set()
        for pair, claims in documents.items():
            variants, ambiguous = document_variants(
                claims,
                self.document_texts.get(pair, ""),
                self.document_lines.get(pair, {}),
                self.sql_variant_evidence,
                all_targets=all_targets,
                excluded_spans=self.excluded_spans,
            )
            candidates.extend(variants)
            for peer in ambiguous:
                peer.route(
                    "review_blocker", "", f"[{_AMBIGUOUS_OWNER.code}] {_AMBIGUOUS_OWNER.message}"
                )
                routed.add(id(peer))
        verified = []
        for candidate in candidates:
            rule = candidate.claim.statement
            evidence = candidate.evidence
            group = candidate.claims
            if any(id(c) in routed for c in group):
                raise ValueError("同一陈述存在多个 SQL 变体归属")
            routed.update(id(c) for c in group)
            blockers = [_AMBIGUOUS_OWNER] if candidate.ambiguous else []
            if candidate.explicit_grain_invalid:
                blockers.append(
                    AdmissionBlocker(
                        code="GRAIN_UNPROVEN",
                        message="explicit physical grain section is empty or invalid",
                        location="grain",
                    )
                )
            if self._has_unsupported_restrictions(candidate):
                blockers.append(_RESTRICTIONS)
            if blockers:
                self._review_variant(group, evidence, blockers)
                continue
            proof = prove_sql_variant(evidence, self.zone_b_catalog)
            if proof.is_admitted or self._is_missing_physical_only(proof):
                verified.append((candidate, proof))
            else:
                self._review_variant(group, evidence, proof.blockers)
        by_legacy_ref = defaultdict(list)
        contexts = {}
        for candidate, proof in verified:
            ev = candidate.evidence
            filters = proof.admitted.required_filters if proof.admitted else proof.rewritten_filters
            opaque = bool(
                validate_public_content(
                    [ev.domain, ev.metric_name],
                    restricted_identifiers=self.restricted_identifiers,
                )
            )
            legacy = stable_variant_metric_ref(ev.domain, ev.metric_name, filters, opaque=opaque)
            by_legacy_ref[legacy].append((candidate, proof, filters))
        for legacy, items in sorted(by_legacy_ref.items()):
            scopes = {c.claim.statement.applicable_scope for c, _, _ in items}
            for candidate, proof, filters in sorted(
                items, key=lambda v: v[0].claim.statement.applicable_scope
            ):
                rule = candidate.claim.statement
                group = candidate.claims
                opaque = bool(
                    validate_public_content(
                        [rule.business_domain, rule.target],
                        restricted_identifiers=self.restricted_identifiers,
                    )
                )
                scoped = stable_variant_metric_ref(
                    rule.business_domain,
                    rule.target,
                    filters,
                    variant_scope=rule.applicable_scope,
                    opaque=opaque,
                )
                prior = self.assets.get(legacy)
                ref = legacy
                if scoped in self.assets or len(scopes) > 1:
                    ref = scoped
                if prior:
                    prior_scope = self._asset_applicable_scope(prior, rule)
                    ref = scoped if prior_scope and prior_scope != rule.applicable_scope else legacy
                binding = proof.admitted
                if binding is None and structured_evidence(candidate.claim):
                    binding = candidate.evidence
                context = (
                    binding,
                    rule.model_dump(exclude={"assertion", "formula", "display_label"}),
                    candidate.evidence.formula,
                    split_top_level_assignment(rule.formula or "")[1],
                )
                if ref in contexts and (binding is None or contexts[ref] != context):
                    self._block_claims(group, ref, [_METRIC_COLLISION])
                    continue
                contexts[ref] = context
                try:
                    if proof.admitted:
                        if ref in self.unbound_variant_refs:
                            raise VariantConflict("METRIC_CONFLICT", "指标标识已占用", "metrics")
                        self._mount_variant(
                            group,
                            proof.admitted.model_copy(update={"metric_ref": ref}),
                            candidate.note_spans,
                        )
                    else:
                        self._mount_unbound_variant(
                            candidate,
                            ref,
                            filters,
                            proof.blockers,
                        )
                except VariantConflict as exc:
                    blocker = AdmissionBlocker(
                        code=exc.code, message=str(exc), location=exc.location
                    )
                    self._block_claims(group, ref, [blocker])
        self.assets = build_assets(self.docs, include_yaml=False)
        for ref in sorted(self.sql_variant_refs | self.unbound_variant_refs):
            asset = self.assets[ref]
            for name in _aliases(asset):
                if not any(existing.ref == ref for existing in self.names[name]):
                    self.names[name].append(asset)
        return routed

    def build(self):
        variants = (
            self._plan_variants() if self.warehouse and self.zone_b_catalog is not None else set()
        )
        for claim in self.claims:
            rule = claim.statement
            if id(claim) in variants:
                continue
            if contains_abbreviated_aggregate(rule.assertion):
                code, message = "AGGREGATE_OWNER_UNPROVEN", "请核对同篇文档中唯一的完整聚合公式依据"
            elif not _business_compatible(rule, restricted=self.restricted_identifiers):
                code, message = (
                    "BUSINESS_RULE_UNSUPPORTED",
                    "业务规则含未核实的公式或物理条件，请核对指标归属",
                )
            else:
                continue
            claim.route("review_blocker", "", f"[{code}] {message}")
            opaque_target = bool(
                validate_public_content(
                    [rule.business_domain or "unassigned", rule.target],
                    restricted_identifiers=self.restricted_identifiers,
                )
            )
            self.blocked_targets.add(rule.target)
            self.review_blockers.append(
                dict(
                    code=code,
                    location="assertion",
                    message=message,
                    target_ref=stable_variant_metric_ref(
                        rule.business_domain or "unassigned",
                        rule.target,
                        opaque=opaque_target,
                    ),
                )
            )
        if not self.review_blockers:
            self._plan_business(variants)
        if self.review_blockers:
            first = self.review_blockers[0]
            for c in self.claims:
                if c.destination != "review_blocker":
                    c.route(
                        "review_blocker",
                        "",
                        f"[{first['code']}] 同批存在阻断项：{first['message']}",
                    )
                    c.paragraph = c.paragraph_sha256 = ""
            self.docs = deepcopy(self.before)
            self.bindings.clear()
            self.unassigned.clear()
            self.physical.clear()
            self.sql_variant_refs.clear()
            self.unbound_variant_refs.clear()
            self.variant_domains.clear()
            self.owners = {
                path: doc for path, doc in self.docs.items() if path.startswith("ontology/")
            }
            self.assets = build_assets(self.docs, include_yaml=False)
            self.field_pairs.clear()
            return []
        return self._changes()

    def _plan_business(self, variants):
        groups = defaultdict(list)
        for c in self.claims:
            if id(c) in variants:
                continue
            s = c.statement
            if s.statement_type == "skip":
                c.route("skip", "", "已确认跳过，无需生成资产")
            elif s.statement_type == "reference":
                topic_suffix = f"__t{digest(s.target)[:16]}"
                domain_prefixes = self._domain_prefixes(s.business_domain)

                def _topic_domain_ok(asset, domain=s.business_domain, prefixes=domain_prefixes):
                    if not domain:
                        return True
                    path_parts = (asset.file_path or "").split("/")
                    if (
                        len(path_parts) >= 3
                        and path_parts[0] == "knowledge"
                        and re.fullmatch(r"d[0-9a-f]{16}", path_parts[1])
                    ):
                        return path_parts[1] in prefixes
                    if re.fullmatch(r"knowledge:[^:]+__t[0-9a-f]{16,20}", asset.ref):
                        return asset.ref.split(":")[1].split("__")[0] in prefixes
                    return True

                hits_by_ref = {
                    a.ref: a
                    for a in self.names.get(s.target.casefold(), [])
                    if a.kind == "knowledge"
                    and _topic_domain_ok(a)
                    and (
                        a.ref.endswith(topic_suffix)
                        or not re.fullmatch(r"knowledge:[^:]+__t[0-9a-f]{16,20}", a.ref)
                    )
                }
                for a in self.assets.values():
                    if (
                        a.kind == "knowledge"
                        and a.ref.endswith(topic_suffix)
                        and _topic_domain_ok(a)
                    ):
                        hits_by_ref[a.ref] = a
                for a in self.assets.values():
                    if not self._metric_matches_frozen_target(a, s.target, s.business_domain):
                        continue
                    for kref in a.payload.get("knowledge_refs", ()):
                        k = self.assets.get(kref.get("ref")) if isinstance(kref, dict) else None
                        if k and k.kind == "knowledge" and _topic_domain_ok(k):
                            hits_by_ref[k.ref] = k
                hits = list(hits_by_ref.values())
                if len(hits) != 1:
                    raise ValueError("引用专题不存在或不唯一")
                c.route("reference", hits[0].ref, "仅引用已审专题，保留原文依据")
            else:
                groups[s.business_domain].append(c)
        for domain, group in groups.items():
            group.sort(
                key=lambda c: (
                    c.statement.statement_type != "process",
                    c.statement.statement_type != "definition",
                    c.statement.target,
                    c.statement.assertion,
                )
            )
            if self.warehouse:
                self.topic(domain, group)
            formulas = defaultdict(list)
            for c in group:
                r = c.statement
                if isinstance(r, Rule) and r.statement_type != "formula":
                    self.business(c)
                elif r.statement_type == "formula":
                    key = r.target.casefold()
                    formulas[key].append(c)
            self.plan_metrics(domain, group, formulas)
            if self.review_blockers:
                return

    def _changes(self):
        if any(not c.destination for c in self.claims):
            raise ValueError("必要陈述未完成分流")
        return [
            BatchFileChangeInput(
                path,
                "update" if path in self.before else "create",
                **(
                    {"yaml_content": doc["markdown"]}
                    if path.endswith(".md")
                    else {"structured_doc": doc}
                ),
            )
            for path, doc in self.docs.items()
            if self.before.get(path) != doc
        ]
