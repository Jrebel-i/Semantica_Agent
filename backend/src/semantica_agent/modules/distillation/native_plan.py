"""Reduce verified statements against the frozen native tree, without writing Zone C."""

import json
import re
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

from .evidence_identity import (
    Rule,
    Statement,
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

    def conflict(self, candidates):
        self.other = [
            dict(
                ref=a.ref,
                path=a.file_path,
                definition=a.payload.get("business_formula")
                or a.payload.get("description")
                or a.name,
            )
            for a in candidates
        ]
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
        ref=f"rule:{_domain(rule.business_domain)}__r{digest(rule.model_dump())[:24]}",
        display_name=rule.target,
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


def _business_rule_compatible(rule: Rule) -> bool:
    entry = _business_entry(rule, "concept:domain__subject")
    if validate_public_content(
        [entry["description"], entry["scope"], rule.target, rule.conditions, rule.exceptions]
    ) or any(
        rule_has_expression(value)
        for value in (
            entry["description"],
            entry["scope"],
            rule.target,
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


def _business_compatible(statement: Statement) -> bool:
    if isinstance(statement, Rule):
        if statement.statement_type != "formula":
            return _business_rule_compatible(statement)
        values = (statement.target, statement.object, statement.applicable_scope)
    elif statement.statement_type in ("process", "scenario"):
        values = (statement.target, statement.assertion)
    else:
        return True
    return not validate_public_content(values)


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


def asset_applicable_scope(asset, rule=None):
    if asset.kind == "pending_metric":
        raw = (asset.payload.get("scope") or "").strip()
        if not raw:
            return None
        parts = raw.split(" · ")
        if len(parts) == 7:
            return parts[2] if rule is None or parts[0] == rule.business_domain else None
        return raw
    desc = asset.payload.get("description", "")
    last_parts = desc.split("\n")[-1].split(" · ")
    if len(last_parts) == 7 and (rule is None or last_parts[0] == rule.business_domain):
        return last_parts[2]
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
    ):
        self.zone_b_catalog = zone_b_catalog
        self.document_texts = document_texts or {}
        self.document_lines = document_lines or {}
        self.excluded_spans = excluded_spans or {}
        self.variant_domains = {}
        self.sql_variant_evidence = sql_variant_evidence or {}
        self.review_blockers: list[dict] = []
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
        if r.business_domain:
            refs.add(stable_variant_metric_ref(r.business_domain, "x").split(":")[1].split("__")[0])
        return [
            a
            for a in self.names[r.target.casefold()]
            if a.kind in kinds
            and (ignore_window or not isinstance(r, Rule) or applicable(r, a))
            and (
                self.variant_domains.get(a.ref) == r.business_domain
                or a.ref.split(":")[1].split("__")[0] in refs
                or (owner and a.file_path in self.owners and self.owners[a.file_path] is owner)
            )
        ]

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
                text = f"{s.target} 的适用范围为{s.applicable_scope}，具体口径见指标定义。"
            paragraphs[text].append(claim)
        title = flows[0].statement.target
        path = f"knowledge/{_domain(domain)}/t{digest(title)[:16]}.md"
        body = f"# {title}\n\n" + "\n\n".join(paragraphs) + "\n"
        if validate_public_content([title, *paragraphs]):
            raise ValueError("专题包含受限内容")
        doc = parse_topic(path, body)
        matches = [
            d
            for p, d in self.before.items()
            if p.startswith("knowledge/") and d["content_sha256"] == doc["content_sha256"]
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

    def _draft_definition(self, r, concepts):
        candidates = self.draft_concepts.get(r.target.strip().casefold(), [])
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
        concepts = self.matches(r, {"concept"})
        if len(concepts) > 1:
            return claim.conflict(concepts)
        draft = self._draft_definition(r, concepts)
        if draft:
            owner, concept_ref = draft
        if concepts:
            concept_ref = concepts[0].ref
        entry = _business_entry(r, concept_ref)
        rules = self.matches(r, {"rule"})
        if rules:
            expected = [rule_identity(entry)]
            if r.object in r.assertion and r.grain == r.precision == "不适用":
                expected.append(rule_identity(dict(entry, scope=r.applicable_scope)))
            exact = [a for a in rules if rule_identity(a.payload) in expected]
            if len(exact) == 1:
                return claim.route("reuse", exact[0].ref, "已发布规则的范围、条件及口径一致")
            return claim.conflict(rules)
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
                return claim.conflict(concepts)
        if not owner:
            name = _domain(domain)
            path = f"ontology/{name}.ontology.yaml"
            owner = self.docs[path] = self.owners[path] = dict(
                version="0.3.0.dev0", name=name, description=domain, ontology=[]
            )
        if not any(c["annotations"]["semantica"]["ref"] == concept_ref for c in owner["ontology"]):
            same_target = [
                c
                for c in owner["ontology"]
                if c.get("annotations", {}).get("semantica", {}).get("display_name", "").casefold()
                == r.target.casefold()
            ]
            if r.statement_type != "definition" and len(same_target) > 1:
                raise ValueError("目标归属概念不唯一，请核对定义与适用范围")
            if r.statement_type != "definition" and len(same_target) == 1:
                concept_ref = same_target[0]["annotations"]["semantica"]["ref"]
                entry = _business_entry(r, concept_ref)
            else:
                concept = native_concept("C" + key, concept_ref, r.target, r.assertion)
                if domain in self.topics:
                    concept["annotations"]["semantica"]["knowledge_refs"] = deepcopy(
                        self.topics[domain]
                    )
                owner["ontology"].append(concept)
                self.mapping(r, owner, owner["ontology"][-1])
        rules = _extension(owner).setdefault("rules", [])
        if draft:
            matching = [
                rule for rule in rules if rule["display_name"].casefold() == r.target.casefold()
            ]
            if matching:
                if len(matching) != 1 or rule_identity(matching[0]) != rule_identity(entry):
                    raise ValueError("业务分歧 · 人工稿规则与跨篇口径不一致，请核对原文")
                return claim.route("rule", matching[0]["ref"], "沿用同一草稿的概念和规则")
        rules.append(entry)
        claim.route("rule", entry["ref"], "本体概念与结构化业务规则，保留条件及例外")

    def dependencies(self, rule, metrics):
        # Match only operands. A name on the left of '=' is never a dependency.
        operands = _operands(rule.formula)
        names = {name: {ref} for name, ref in metrics.items()}
        for name, assets in self.names.items():
            if name not in operands or not any(
                a.kind in ("metric", "pending_metric") for a in assets
            ):
                continue
            candidates = self.matches(
                rule.model_copy(update={"target": name}), {"metric", "pending_metric"}
            )
            if candidates:
                names.setdefault(name, set()).update(a.ref for a in candidates)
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
        candidates = self.matches(rule, {"metric", "pending_metric"})
        result = []
        for asset in candidates:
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
        domain = r.business_domain
        _, owner = self.owner(domain)
        existing = self._metric_matches(r)
        deps = self.dependencies(r, metrics)
        if existing:
            if len(existing) == 1:
                a = existing[0]
                p = a.payload
                same = p.get("scope") == _scope(r) and (p.get("unit") or "不适用") == r.unit
                if a.kind == "pending_metric":
                    same = (
                        same
                        and p["business_formula"] == r.assertion
                        and sorted(p.get("depends_on_metrics", [])) == deps
                    )
                if a.kind == "metric":
                    same = not deps and same_metric(r, a, _scope(r), self.assets)
                if same:
                    if a.kind == "metric" and not self._mapping_context_ok(claim):
                        self._block_claims([claim], a.ref, [_METRIC_COLLISION])
                        return
                    metrics[r.target.casefold()] = a.ref
                    return claim.route("reuse", a.ref, "已发布指标及口径一致")
            return claim.conflict(existing)
        ref = metrics[r.target.casefold()]
        if not deps and owner and self._formal_dataset(r, owner) is not None:
            if not self._mapping_context_ok(claim):
                self._block_claims([claim], ref, [_METRIC_COLLISION])
                return
            if self.formal(r, owner, ref):
                return claim.route("metric", ref, "已核对逻辑字段与 B 区来源，正式指标候选仍须审批")
        entry = dict(
            ref=ref,
            display_name=r.target,
            business_formula=r.assertion,
            pending_reason="缺少可核验的物理绑定或执行条件",
            scope=_scope(r),
            depends_on_metrics=deps,
        )
        if r.unit != "不适用":
            entry["unit"] = r.unit
        public = [r.target, entry["scope"], r.unit, entry["pending_reason"]]
        is_structured = structured_evidence(claim) is not None
        try:
            PendingMetric.model_validate(entry)
            if validate_public_content(public) or validate_public_content(
                [entry["business_formula"]], allow_business_equation=not is_structured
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
        data = dict(schema_version=1, ref=ref, unit=r.unit)
        if r.business_domain in self.topics:
            data["knowledge_refs"] = deepcopy(self.topics[r.business_domain])
        dataset.setdefault("metrics", []).append(
            dict(
                name=ref.split("__")[1],
                display_name=r.target,
                description=r.assertion + "\n" + _scope(r),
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
            refs = {
                a.ref
                for a in self.matches(
                    r.model_copy(update={"target": name}), {"metric", "pending_metric"}
                )
            }
            if name.casefold() in metrics:
                refs.add(metrics[name.casefold()])
            if len(refs) != 1 or refs & self.unassigned.keys():
                raise ValueError("场景指标缺失、歧义或尚未归属本体")
            members.extend(refs)
        ref = f"scenario:{_domain(r.business_domain)}__s{digest(r.target)[:20]}"
        entry = dict(
            ref=ref,
            display_name=r.target,
            description=r.assertion,
            metric_groups=[dict(name="业务指标", metrics=list(dict.fromkeys(members)))],
        )
        if r.business_domain in self.topics:
            entry["knowledge_refs"] = deepcopy(self.topics[r.business_domain])
        existing = self.matches(r, {"scenario"})
        if existing:
            if len(existing) == 1 and scenario_identity(existing[0].payload) == scenario_identity(
                entry
            ):
                return claim.route("reuse", existing[0].ref, "复用已发布场景")
            return claim.conflict(existing)
        _extension(owner).setdefault("scenarios", []).append(entry)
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
                if len(matches) == 1:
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
                        dict(ref=other_ref, path="同批原文", definition=other.statement.assertion)
                        for other, other_ref in peers
                    ]
                    continue
                metrics = {key: ref}
                operands = _operands(r.formula)
                for name, candidates in versions.items():
                    if name == key or name not in operands:
                        continue
                    active = [
                        v
                        for peer, v in candidates
                        if overlaps(
                            r.effective_from,
                            r.effective_to,
                            peer.statement.effective_from,
                            peer.statement.effective_to,
                        )
                    ]
                    if len(active) != 1:
                        raise ValueError("指标依赖的有效期缺失或有歧义")
                    metrics[name] = active[0]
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
                self.scenario(c, {key: values[0][1] for key, values in versions.items()})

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
        concept = native_concept("C" + key, f"concept:{name}__c{key}", rule.object, rule.object)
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
            formula_fingerprint=semantic_fingerprint(rule),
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
            topic_path, f"# {rule.target}\n\n" + "\n\n".join(paragraphs.values()) + "\n"
        )
        sections = dict(zip(paragraphs, topic["sections"], strict=True))
        entry = dict(
            ref=ref,
            display_name=rule.target,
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
                ]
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
        if (existing is not None and existing != entry) or (ref in self.assets and not existing):
            raise VariantConflict(
                "METRIC_CONFLICT", "同一业务变体待绑定定义不一致", "pending_metrics"
            )
        if self.docs.get(topic_path, topic) != topic or (existing and topic_path not in self.docs):
            raise VariantConflict("TOPIC_CONFLICT", "已有专题与说明不一致", "knowledge_refs")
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
        ref = stable_variant_metric_ref(
            evidence.domain, evidence.metric_name, evidence.filter_predicates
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
        metric, topic = variant_metric(group[0].statement, admitted, dimensions, note_spans)
        ref = admitted.metric_ref
        existing = [
            m for m in dataset["metrics"] if m["nonportable_extensions"][0]["data"]["ref"] == ref
        ]
        if existing != [metric]:
            if ref in self.assets:
                for c in group:
                    c.conflict([self.assets[ref]])
                return
            if ref in self.sql_variant_refs or any(
                obj["name"].casefold() == metric["name"].casefold()
                for obj in dataset["fields"] + dataset["metrics"]
            ):
                raise VariantConflict("METRIC_CONFLICT", "同名或同标识指标口径不同", "metrics")
            dataset["metrics"].append(metric)
        if topic:
            topic_path, doc = topic
            if self.docs.get(topic_path, doc) != doc:
                raise VariantConflict("TOPIC_CONFLICT", "已有专题与说明不一致", "knowledge_refs")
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
                    rule.target,
                    rule.object,
                    rule.applicable_scope,
                    rule.business_domain,
                    rule.grain,
                    rule.unit,
                    evidence.explanatory_notes,
                ],
                restricted_identifiers={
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
            legacy = stable_variant_metric_ref(ev.domain, ev.metric_name, filters)
            by_legacy_ref[legacy].append((candidate, proof, filters))
        for legacy, items in sorted(by_legacy_ref.items()):
            scopes = {c.claim.statement.applicable_scope for c, _, _ in items}
            for candidate, proof, filters in sorted(
                items, key=lambda v: v[0].claim.statement.applicable_scope
            ):
                rule = candidate.claim.statement
                group = candidate.claims
                scoped = stable_variant_metric_ref(
                    rule.business_domain, rule.target, filters, variant_scope=rule.applicable_scope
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
                    rule.model_dump(exclude={"assertion", "formula"}),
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
            elif not _business_compatible(rule):
                code, message = (
                    "BUSINESS_RULE_UNSUPPORTED",
                    "业务规则含未核实的公式或物理条件，请核对指标归属",
                )
            else:
                continue
            claim.route("review_blocker", "", f"[{code}] {message}")
            self.review_blockers.append(
                dict(
                    code=code,
                    location="assertion",
                    message=message,
                    target_ref=stable_variant_metric_ref(
                        rule.business_domain or rule.target, rule.target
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
                hits = [a for a in self.names[s.target.casefold()] if a.kind == "knowledge"]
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
