"""Place process evidence in its own scope and attach it only to evidenced owners."""

import re
from collections import defaultdict

from .feedback import digest
from .sql_variant_plan import source_pairs


def _scope(statement):
    return (statement.applicable_scope or "").strip().casefold()


def topic_key(statement):
    return "t" + digest(statement.target.strip().casefold(), _scope(statement))[:16]


def _source_order(claim):
    return min((s.doc_id, s.version_id, s.start_line, s.end_line) for s in claim.spans())


def _owners(docs):
    """Return actual writable extension nodes, not the read-only asset projection."""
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


def route_processes(plan):
    groups = defaultdict(list)
    for claim in plan.claims:
        rule = claim.statement
        if rule.statement_type == "process" and not claim.destination:
            groups[rule.business_domain, topic_key(rule)].append(claim)
    if not groups:
        return
    nodes, concepts = _owners(plan.docs)
    targets = defaultdict(set)
    for claim in plan.claims:
        rule = claim.statement
        if (
            claim.destination in ("conflict", "review_blocker")
            or rule.statement_type not in ("definition", "scenario", "formula")
            or not _scope(rule)
            or not rule.business_domain
        ):
            continue
        refs = concepts.get(claim.ref, [claim.ref])
        for pair in source_pairs(claim):
            key = (rule.business_domain, _scope(rule), pair, rule.target.strip().casefold())
            targets[key].update(
                r for r in refs if r in nodes and r not in plan.unbound_variant_refs
            )

    for (domain, key), group in groups.items():
        # Consecutive steps are ordered by source location, never by the wording of the step.
        group.sort(key=_source_order)
        ref = plan.topic(domain, group, key)
        rule = group[0].statement
        name = rule.target.strip().casefold()
        subject = re.sub(r"\s*流程$", "", name).strip()
        documents = set().union(*(source_pairs(c) for c in group))
        owners = set()
        for pair in documents:
            prefix = (domain, _scope(rule), pair)
            # An explicit name wins. A suffix alone cannot connect different documents.
            owners.update(targets.get((*prefix, name)) or targets.get((*prefix, subject), ()))
        for owner in sorted(owners):
            refs = nodes[owner].setdefault("knowledge_refs", [])
            if not any(r["ref"] == ref for r in refs):
                refs.append(dict(ref=ref, purpose="background"))
        for claim in group:
            claim.topic_owners = sorted(owners)
            claim.reason = (
                "流程按原文顺序入专题，已关联同一范围的业务对象"
                if owners
                else "独立流程专题，未发现可确认的同对象、同范围引用"
            )
