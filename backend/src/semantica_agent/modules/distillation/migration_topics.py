"""Place process evidence in its own scope and attach it only to evidenced owners."""

import re
import unicodedata
from collections import defaultdict

from semantica_agent.modules.semantics.extensions import rule_has_expression
from semantica_agent.modules.semantics.topics import parse_topic
from semantica_agent.semantic_audit.public_text import unsafe_public_text

from .feedback import digest
from .sql_variant_plan import (
    _EXCLUSION_CUE,
    _MANDATORY_NOTE_HINT,
    source_pairs,
)
from .topic_evidence import signature


def _scope(statement):
    return (statement.applicable_scope or "").strip().casefold()


def topic_key(statement, *, target=None):
    name = statement.target if target is None else target
    return "t" + digest(name.strip().casefold(), _scope(statement))[:16]


def _source_order(claim):
    positions = sorted(
        (
            a["doc_id"],
            a["version_id"],
            a["start_line"],
            a.get("start_offset") or 0,
            a["end_line"],
            a.get("end_offset") or 0,
        )
        for a in (row.anchor for row in claim.sources)
    )
    return positions, claim.statement.assertion


def _owners(docs):
    nodes = {}
    concepts = {}
    for path, doc in docs.items():
        if path.startswith("ontology/"):
            for concept in doc["ontology"]:
                data = concept["annotations"]["semantica"]
                nodes[data["ref"]] = data
            root = doc.get("annotations", {}).get("semantica", {})
            for rule in root.get("rules", []):
                concepts[rule["ref"]] = rule.get("concept_refs", [])
            for key in ("pending_metrics", "scenarios"):
                for item in root.get(key, []):
                    nodes[item["ref"]] = item
        elif path.startswith("semantic_models/"):
            for group in [doc, *doc.get("datasets", [])]:
                for metric in group.get("metrics", []):
                    for ext in metric.get("nonportable_extensions", []):
                        if ext.get("vendor_name") == "SEMANTICA" and ext.get("data", {}).get("ref"):
                            data = ext["data"]
                            nodes[data["ref"]] = data
    return nodes, concepts


_NEGATED = re.compile(
    r"不|禁止|严禁|勿|无须|无需|并非|\b(?:never|not|don't|without|no longer)\b", re.I
)


def _explicit_cross_reference(plan, claim, candidates, target, local_pairs):
    # Document versions are independent. The plan supplies one frozen set of
    # (document, version) pairs. Reject inconsistent release or project tags.
    if not claim.sources or any(not c.sources for c in candidates):
        return False
    rows = [row for c in [claim, *candidates] for row in c.sources]
    for field in ("project_id", "release_id"):
        tags = {row.anchor.get(field, getattr(row, field, None)) for row in rows}
        if len(tags) > 1:
            return False
    versions = defaultdict(set)
    for row in rows:
        a = row.anchor
        pair = a["doc_id"], a["version_id"]
        if not plan.document_texts.get(pair):
            return False
        versions[pair[0]].add(pair[1])
    if any(len(ids) != 1 for ids in versions.values()):
        return False
    pattern = re.compile(
        r"(?:详见|参见|参考|引用|\b(?:reference|refer to|see)\b)"
        r"\s*[:：]?\s*[《「“\"]?" + re.escape(target) + r"(?=$|[》」”\"，。；、,:：;\s])",
        re.I,
    )
    for row in claim.sources:
        a = row.anchor
        pair = a["doc_id"], a["version_id"]
        if pair in local_pairs:
            continue
        lines = plan.document_texts[pair].splitlines()
        if not 1 <= a["start_line"] <= a["end_line"] <= len(lines):
            return False
        text = "\n".join(lines[a["start_line"] - 1 : a["end_line"]])
        left, right = a.get("start_offset"), a.get("end_offset")
        if left is None and right is None:
            left, right = 0, len(text)
        if type(left) is not int or type(right) is not int or not 0 <= left < right <= len(text):
            return False
        # Keep the clause prefix for negation even when the anchor starts at the verb.
        if not any(
            left <= match.start()
            and match.end() <= right
            and not _NEGATED.search(text[clause.start() : match.start()])
            for clause in re.finditer(r"[^。！？；\n]+", text)
            for match in pattern.finditer(text, clause.start(), clause.end())
        ):
            return False
    return True


def process_units(path, title, blocks):
    """Parse each projected assertion independently so every section has a source."""
    for text, claims in blocks.items():
        doc = parse_topic(path, f"# {title}\n\n{text}\n")
        for section in doc["sections"]:
            yield signature(section), claims


_OBLIGATION = re.compile(
    r"仅|只|限于|限用|须|(?<!对)应|需|务必|一律|强制|禁止|严禁|不可|不许|不准|不得|请|"
    r"若|如果|当|除非|否则|例外|条件|满足|适用|生效|失效|截至|起算|默认|指定|"
    r"筛选|过滤|排除|剔除|去重|保留|计入|纳入|不含|不计|不参与|不允许|先.+再|"
    r"不在|不属|范围内|之外|统计范围|为空|非空|(?<!规)则|改用|替代|使用|采用|回退|"
    r"自\d{4}|\d{4}年|起执行|开始执行|截止|起止|"
    r"除以|相除|乘以|相乘|加上|减去|相加|相减|求和|求差|比值|比率|占比|公式|计算|"
    r"四舍五入|小数|精度|取整|进位|截断|取最大|取最小|最大值|最小值|平均值|均值|汇总|聚合|累计|按[年月日周天季时]|"
    r"排掉|排斥|剔去|舍弃|丢弃|删去|删除|移除|不取|除.+外|\d{4}[-年/]\d|"
    r"不(?:用|展示|显示|采用|考虑|选择|执行|支持|得|能|应|再|允许)|停用|作废|遵循|遵守|"
    r"\b(?:must|shall|should|required?|requires|mandatory|only|always|if|unless|when|"
    r"otherwise|include\w*|filter\w*|effective|until|before|after)\b", re.I | re.ASCII,
)


def has_obligation(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    compact = re.sub(r"\s+", "", normalized)
    return any(
        pattern.search(normalized) or pattern.search(compact)
        for pattern in (_EXCLUSION_CUE, _MANDATORY_NOTE_HINT, _OBLIGATION)
    )


def is_explanatory_note_rule(rule) -> bool:
    """Rule-level classifier for explicit non-normative explanatory notes."""
    if (
        rule.statement_type != "boundary"
        or rule.conditions
        or rule.exceptions
        or rule.formula
        or rule.effective_from
        or rule.effective_to
        or rule.precision != "不适用"
        or rule.grain != "不适用"
        or unsafe_public_text(rule.assertion)
        or rule_has_expression(rule.assertion)
    ):
        return False
    caption = re.fullmatch(
        r"(?:治理|变体|口径|命名|背景|使用|解读|展示|补充)说明[：:][ \t]*"
        r"(?=[^。\r\n]*[a-zA-Z\u3400-\u9fff])([^。\r\n；;`_=<>+*/]+)。?",
        rule.assertion,
    )
    return caption is not None and not has_obligation(caption[1])


def explanatory_note(plan, claim):
    """Only explicit, non-normative captions may leave the ordinary rule path."""
    rule = claim.statement
    if claim.mapping_evidence or not claim.sources or not is_explanatory_note_rule(rule):
        return False
    excerpts = plan._equivalent_excerpts(claim)
    return bool(excerpts) and all(text == rule.assertion for text in excerpts)


def _compatible_origin(claim, candidate):
    rows = [*claim.sources, *candidate.sources]
    process = claim.statement.statement_type == "process"
    for key in ("project_id", "release_id"):
        tags = {row.anchor.get(key, getattr(row, key, None)) for row in rows}
        if process:
            tags.discard(None)
        if len(tags) > 1:
            return False
    return process or not any(
        getattr(candidate.statement, key, None) for key in ("effective_from", "effective_to")
    )


def route_processes(plan, notes=()):
    groups = defaultdict(list)
    for claim in plan.claims:
        rule = claim.statement
        if rule.statement_type == "process" and not claim.destination:
            groups[rule.business_domain, topic_key(rule)].append(claim)
    for note in notes:
        rule = note.statement
        key = "t" + digest("explanation", topic_key(rule))[:16]
        groups[rule.business_domain, key].append(note)
    if not groups:
        return
    nodes, concepts = _owners(plan.docs)
    targets = defaultdict(set)
    target_claims = defaultdict(list)
    for claim in plan.claims:
        rule = claim.statement
        if (
            claim.destination in ("conflict", "review_blocker", "skip")
            or rule.statement_type not in ("definition", "scenario", "formula")
            or not _scope(rule)
            or not rule.business_domain
        ):
            continue
        refs = concepts.get(claim.ref, [claim.ref])
        target_claims[rule.business_domain, rule.target.strip().casefold()].append(claim)
        for pair in source_pairs(claim):
            key = (rule.business_domain, _scope(rule), pair, rule.target.strip().casefold())
            targets[key].update(
                r for r in refs if r in nodes and r not in plan.unbound_variant_refs
            )

    for (domain, key), group in sorted(
        groups.items(), key=lambda pair: (pair[0][0] or "", pair[0][1])
    ):
        group.sort(key=_source_order)
        rule = group[0].statement
        name = rule.target.strip().casefold()
        subject = re.sub(r"\s*流程$", "", name).strip()
        target = name if (domain, name) in target_claims else subject
        candidates = target_claims.get((domain, target), [])
        explicit = {
            r for candidate in candidates for r in concepts.get(candidate.ref, [candidate.ref])
        }
        unique_target = (
            len(explicit) == 1
            and explicit <= nodes.keys()
            and not explicit.intersection(plan.unbound_variant_refs)
            and all(_scope(c.statement) == _scope(rule) for c in candidates)
        )
        partitions = defaultdict(list)
        cross = set()
        for claim in group:
            local = {}
            explanatory = claim.statement.statement_type != "process"
            for pair in source_pairs(claim):
                prefix = domain, _scope(rule), pair
                matching = targets.get((*prefix, name)) or targets.get((*prefix, subject), set())
                local[pair] = {
                    ref for candidate in candidates
                    if pair in source_pairs(candidate) and _compatible_origin(claim, candidate)
                    and (not explanatory or (
                        getattr(candidate.statement, "object", None) == claim.statement.object
                        and _scope(candidate.statement) == _scope(claim.statement)
                        and all(plan._source_excerpts(candidate))
                    ))
                    for ref in concepts.get(candidate.ref, [candidate.ref]) if ref in matching
                }
            owners = set.intersection(*local.values()) if local else set()
            if explanatory and (len(owners) != 1 or name != target):
                # A note without a unique local owner stays a structured rule.
                continue
            if not owners and unique_target and all(
                _compatible_origin(claim, candidate) for candidate in candidates
            ):
                local_pairs = {pair for pair, refs in local.items() if explicit <= refs}
                if _explicit_cross_reference(plan, claim, candidates, target, local_pairs):
                    owners = explicit
                    cross.add(id(claim))
            claim.topic_owners = sorted(owners)
            partitions[tuple(claim.topic_owners)].append(claim)

        # Preserve the original path for the sole proven owner group.
        primary = next((owners for owners in sorted(partitions) if owners), ())
        for owners, claims in partitions.items():
            topic = key if owners == primary else "t" + digest(key, owners)[:16]
            ref = plan.topic(domain, claims, topic)
            for owner in owners:
                refs = nodes[owner].setdefault("knowledge_refs", [])
                if not any(r["ref"] == ref for r in refs):
                    refs.append(dict(ref=ref, purpose="background"))
            for claim in claims:
                if claim.statement.statement_type != "process":
                    claim.reason = "说明段落已关联同一文档版本和适用范围的唯一业务对象"
                elif id(claim) in cross:
                    claim.reason = (
                        "流程按原文顺序入专题，已通过同一冻结发布内的跨文档显式引用关联唯一业务对象"
                    )
                elif owners:
                    claim.reason = "流程按原文顺序入专题，已关联同文档版本、同一范围的业务对象"
                else:
                    claim.reason = "独立流程专题，未发现可确认的同对象、同范围引用"
