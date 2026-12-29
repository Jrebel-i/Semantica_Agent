"""Suggest edits to committed mappings. A suggestion is never an online SQL proof."""

import json
import re
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass

from semantica_agent.modules.semantics.dependencies import impact_refs
from semantica_agent.modules.semantics.ledger import bind_concept, remap_field
from semantica_agent.modules.semantics.physical import (
    _TYPES,
    aggregate_fields,
    binding_value_refs,
    is_numeric,
    join_pairs,
    matches_value_type,
)
from semantica_agent.modules.semantics.physical_contracts import (
    dataset_contract,
    evaluate_physical_contract,
    read_schema,
)

from .feedback import digest
from .usecases import (
    CreateProposalRequest,
    EvidenceAnchorInput,
    FieldPairInput,
    FileChangeInput,
    PendingVerificationItemInput,
)


@dataclass(frozen=True)
class MappingEdit:
    """Keep only a reference to the source document until the target enters the batch."""

    path: str
    document: dict
    dataset: str
    field: str
    replacement: str | None = None
    binding: dict | None = None

    def fingerprint(self):
        return digest(self.path, self.dataset, self.field, self.replacement, self.binding)

    def materialize(self):
        doc = deepcopy(self.document)
        if self.binding:
            bind_concept(doc, self.binding, f"{self.dataset.split('.', 1)[1]}.{self.field}")
        else:
            remap_field(doc, self.dataset, self.field, self.replacement)
        return FileChangeInput(file_path=self.path, structured_doc=doc)


@dataclass
class Candidate:
    priority: int
    target: str
    direction: str
    reason: str
    evidence: list[str]
    basis: str
    patch: MappingEdit | None
    pair: FieldPairInput | None
    reason_codes: tuple[str, ...] = ()
    diff_kind: str = "term_to_b"
    severity: str = "diagnostic"
    expected: dict | None = None
    observed: dict | None = None

    def fingerprint(self, review):
        return digest(
            self.diff_kind,
            self.target,
            self.expected,
            self.observed,
            self.basis,
            self.patch.fingerprint() if self.patch else None,
            review.get("source_evidence_sha256"),
        )

    def draft(self, view):
        anchors = [
            EvidenceAnchorInput(
                source_type="zone_b",
                target_ref=self.target,
                version_id=view["b_version"],
                excerpt=line,
                evidence_id=digest(self.target, line),
            )
            for line in self.evidence
        ]
        anchors.append(
            EvidenceAnchorInput(
                source_type="zone_c",
                target_ref=self.target,
                version_id=view["c_commit"],
                excerpt=self.reason,
                evidence_id=digest(self.target, self.basis),
            )
        )
        return CreateProposalRequest(
            source="b_zone_alignment",
            title=f"核对 {self.target}"[:256],
            summary=self.reason,
            files=[self.patch.materialize()],
            field_pairs=[self.pair],
            evidence_items=anchors,
            evidence_refs=[self.target],
            pending_items=[
                PendingVerificationItemInput(
                    item_id=digest(self.target, "review"),
                    target_ref=self.target,
                    description=self.reason,
                )
            ],
        )


def _lineage(table, allowed):
    """B2 expressions and B3 clauses are evidence only. Never expose SQL or literals."""
    result = defaultdict(list)
    if not table.lineage_collected or not table.etl_ast_hash:
        return result
    b2 = json.loads(table.b2_lineage_json)
    if b2["table_fqn"] != table.table_fqn:
        raise ValueError
    for edge in b2["edges"]:
        if (
            edge["edge_level"] == "column"
            and edge["target_table_fqn"] == table.table_fqn
            and edge["source_table_fqn"] in allowed
            and edge["target_column"]
            and edge["source_column"]
            and edge["parse_status"] == "parsed"
            and edge["source_resolution_status"] == "resolved"
            and edge["target_resolution_status"] == "resolved"
        ):
            result[edge["target_column"]].append(
                (
                    edge["source_table_fqn"],
                    edge["source_column"],
                    digest(edge["expression_redacted"]),
                )
            )
    return result


def _offline(table, edges):
    features = {
        "投影": r"SELECT",
        "去重": r"DISTINCT",
        "聚合": r"SUM|COUNT|AVG|MIN|MAX|GROUP",
        "过滤": r"WHERE|HAVING",
        "关联": r"JOIN",
        "键": r"ON",
    }
    # Show clause presence only. The verified AST hash binds the full offline semantics.
    sql = re.sub(r"'(?:''|[^'])*'|--[^\n]*|/\*.*?\*/", " ", table.b3_etl_sql, flags=re.S)
    found = [
        name for name, pattern in features.items() if re.search(rf"\b(?:{pattern})\b", sql, re.I)
    ]
    return [
        f"B2 {source}.{column} · {signature[:12]}" for source, column, signature in sorted(edges)
    ] + [f"B3 {'、'.join(found)} · {table.etl_ast_hash[:12]}"]


def _column_evidence(column):
    # Column order and export metadata carry no evidence of a rename or term match.
    return {k: column.get(k) for k in ("data_type", "is_nullable", "partition_status", "comment")}


def _terms(view, docs, assets, columns):
    bound = {a.payload["concept_ref"] for a in assets.values() if a.kind == "binding"}
    words = defaultdict(set)
    fields = defaultdict(list)
    for item in assets.values():
        if item.kind == "field":
            fields[item.table_ref, item.column].append(item)
    for (table, name), col in columns.items():
        for word in (name, col["comment"]):
            if word:
                words[word.strip().casefold()].add((table, name))
    for mention in view["mentions"]:
        term = mention.get("normalized_term")
        if not term or mention.get("mention_role") not in {"primary_def", "formula", "enum_dict"}:
            continue
        matches = sorted(words.get(term.strip().casefold(), ()))
        if matches:
            evidence = [
                f"A {mention['doc_id']}@{mention['version_id']}"
                f" L{mention['start_line']}-L{mention['end_line']}"
            ]
            evidence.extend(f"B1 {table}.{name}" for table, name in matches)
            yield Candidate(
                3,
                mention["mention_id"],
                "term_to_b",
                f"文档术语「{term}」需澄清业务范围并核准 C 区定义后再绑定。",
                evidence,
                digest(mention, [(k, _column_evidence(columns[k])) for k in matches]),
                None,
                None,
            )
    for concept in assets.values():
        if concept.kind != "concept" or concept.ref in bound or "deprecated" in concept.payload:
            continue
        synonyms = concept.payload.get("ai_context", {}).get("synonyms", [])
        names = [concept.name, concept.ref.split("__")[-1], *synonyms]
        matches = sorted(
            set().union(*(words.get(name.strip().casefold(), set()) for name in names))
        )
        if not matches:
            continue
        evidence = [
            f"B1 {table}.{name} · {columns[table, name]['data_type']}" for table, name in matches
        ]
        patch = pair = None
        reason = "需澄清候选列、类型与实体键，不能按名称直接绑定。"
        if len(matches) == 1 and len(fields[matches[0]]) == 1:
            key = matches[0]
            field = fields[key][0]
            kind = columns[key]["data_type"].lower().split("(")[0].strip()
            model = field.dataset.split(".", 1)[0]
            mappings = [
                (path, doc)
                for path, doc in docs.items()
                if path.startswith("mappings/")
                and doc["ontology_ref"]["name"] == concept.payload["ontology"]
                and doc["semantic_model_ref"]["name"] == model
            ]
            if (
                len(mappings) == 1
                and concept.payload["type"] == "ValueType"
                and kind in _TYPES.get(concept.payload["extends"][0], set())
                and view["evidence"].get(field.ref, {}).get("sql_eligible")
                and view["evidence"].get("dataset:" + field.dataset, {}).get("sql_eligible")
            ):
                path, document = mappings[0]
                patch = MappingEdit(
                    path, document, field.dataset, field.field, binding=concept.payload
                )
                pair = FieldPairInput(
                    old_field=concept.ref,
                    new_field=field.ref,
                    target_asset=concept.ref,
                    status="unverified",
                )
                reason = "核对术语与物理列的业务含义、粒度、实体键和适用范围。"
        basis = digest(
            concept.payload,
            reason,
            [
                (k, _column_evidence(columns[k]), [(f.ref, f.payload) for f in fields[k]])
                for k in matches
            ],
        )
        yield Candidate(
            2 if patch else 3, concept.ref, "term_to_b", reason, evidence, basis, patch, pair
        )


def _requirements(assets, columns):
    """Collect independent constraints on each logical field, including both JOIN ends."""
    requirements = defaultdict(set)
    for item in assets.values():
        data = item.payload
        if item.kind == "binding":
            concept = assets.get(data["concept_ref"])
            if not concept:
                continue
            values = binding_value_refs(data, concept.payload)
            for key, ref in zip(data.get("composite_keys") or [item.field], values, strict=True):
                if ref in assets:
                    requirements[f"field:{item.dataset}.{key}"].add(
                        assets[ref].payload["extends"][0]
                    )
        elif item.kind == "metric" and item.dataset:
            for key in aggregate_fields(data):
                requirements[f"field:{item.dataset}.{key}"].add("numeric")
        elif item.kind == "join":
            for pair in join_pairs(data):
                refs = [f"field:{data[side]}.{pair[side]}" for side in ("from", "to")]
                for ref, peer in (refs, refs[::-1]):
                    other = assets.get(peer)
                    if other and (column := columns.get((other.table_ref, other.column))):
                        requirements[ref].add("join:" + column["data_type"].strip().lower())
    return requirements


def _compatible(kind, requirements):
    if kind in ("", "unknown"):
        return False
    for requirement in requirements:
        if requirement == "numeric":
            valid = is_numeric(kind)
        elif requirement.startswith("join:"):
            valid = kind == requirement[5:]
        else:
            valid = matches_value_type(kind, requirement)
        if not valid:
            return False
    return True


def _repair(item, docs, schema, contract, requirements):
    meta = contract["expected_columns"][item.column]
    matches = []
    if (
        not schema.unknown
        and schema.partitions.issubset(contract["expected_columns"])
        and set(schema.grain) == set(contract["grain"])
        and schema.grain
        and (meta or requirements)
    ):
        for name in sorted(schema.types.keys() - contract["expected_columns"].keys()):
            kind = schema.types[name]
            if (
                name not in schema.partitions
                and _compatible(kind, requirements)
                and meta.get("data_type", kind) == kind
                and (
                    "is_nullable" not in meta
                    or meta["is_nullable"] == schema.columns[name].get("is_nullable")
                )
            ):
                matches.append(name)
    evidence = [
        f"B1 {item.table_ref} 缺少 {item.column}，兼容未映射列 {'、'.join(matches) or '无'}"
    ]
    reason = "缺少唯一兼容列，请核对类型、粒度、实体键与分区后手工修复。"
    patch = pair = None
    if len(matches) == 1:
        new = matches[0]
        patch = MappingEdit(
            item.file_path, docs[item.file_path], item.dataset, item.field, replacement=new
        )
        pair = FieldPairInput(
            old_field=item.column, new_field=new, target_asset=item.ref, status="unverified"
        )
        reason = "疑似改名，仅为候选列。请核对上游、投影、类型、粒度与业务定义。"
    return matches, reason, evidence, patch, pair


def _physical(view, assets, docs, tables, schemas, requirements):
    from ..warehouse.lineage_features import snapshot_features

    allowed = set(schemas)
    features = {}
    for ds in assets.values():
        if ds.kind != "dataset":
            continue
        name = ds.table_ref
        table = tables.get(name)
        contract = dataset_contract(ds)
        projection = view["contracts"].get(ds.ref)
        if projection:
            # Whole-table digests are audit data, not causes of a field-level issue.
            if (
                projection["table_fqn"] != name
                or projection["expected_columns"].keys() != contract["expected_columns"].keys()
            ):
                raise ValueError("Invalid reviewed projection")
            contract.update(
                {
                    k: projection[k]
                    for k in ("expected_columns", "partition_columns", "native_grain")
                }
            )
        else:
            yield Candidate(
                1,
                ds.ref,
                "b_to_c",
                "无法核验已审 B1 物理契约，请复核字段类型。",
                [f"B1 {name}", ds.file_path],
                digest(contract),
                None,
                None,
                ("contract_unverified",),
                "contract_unverified",
                "unknown",
                {"table_fqn": name, "columns": sorted(contract["expected_columns"])},
                {"verified": False},
            )
        assessment = evaluate_physical_contract(contract, table, view["grain_proofs"].get(name))
        schema = assessment.schema
        by_column = defaultdict(list)
        for finding in assessment.findings:
            if finding.column:
                by_column[finding.column].append(finding)
                continue
            expected = {"table_fqn": name}
            observed = {"query_policy": table.query_policy if table else None}
            if schema:
                expected.update(
                    grain=contract["grain"], partition_columns=contract["partition_columns"]
                )
                observed.update(
                    grain=sorted(schema.grain),
                    partition_columns=sorted(schema.partitions),
                    unknown=sorted(schema.unknown),
                )
            if finding.diff_kind == "invalid_schema":
                raise ValueError("Invalid B1")
            yield Candidate(
                1,
                ds.ref,
                "b_to_c",
                finding.message,
                [f"B1 {name}", finding.message],
                digest(expected, observed),
                None,
                None,
                (finding.diff_kind,),
                finding.diff_kind,
                finding.severity,
                expected,
                observed,
            )
        if not schema:
            continue
        if name not in features:
            features[name] = snapshot_features(table), _lineage(table, allowed)
        feature, lineage = features[name]
        for key in ds.payload["fields"]:
            item = assets[f"field:{ds.dataset}.{key}"]
            col = item.column
            kind = schema.types.get(col)
            required = sorted(requirements[item.ref])
            expected = dict(
                table_fqn=name,
                column=col,
                requirements=required,
                **contract["expected_columns"][col],
            )
            observed = dict(table_fqn=name, column=col if kind else None, data_type=kind)
            codes = []
            evidence = [f"B1 {name}.{col}"]
            patch = pair = None
            basis = None
            edges = lineage.get(col)
            if by_column[col]:
                finding = by_column[col][0]
                diff, severity, reason = finding.diff_kind, finding.severity, finding.message
                if diff == "column_missing":
                    matches, reason, evidence, patch, pair = _repair(
                        item, docs, schema, contract, required
                    )
                    if patch:
                        # Display and hash the very same replacement edges and B3 AST.
                        edges = lineage.get(patch.replacement)
                    observed["candidates"] = matches
                    basis = [
                        (k, _column_evidence(schema.columns[k]), sorted(lineage.get(k, [])))
                        for k in matches
                    ]
                    codes.append("b1_missing_column")
                else:
                    codes.append("b1_type_drift")
            elif not _compatible(kind, required):
                diff, severity, reason = (
                    "type_incompatible",
                    "hard",
                    "B1 类型不满足概念、数值聚合或关联键约束。",
                )
                codes.append("b1_type_drift")
            elif edges or feature.is_pre_aggregated:
                diff = "b3_pre_aggregated" if feature.is_pre_aggregated else "b2_lineage"
                severity, reason = (
                    "diagnostic",
                    "核对已有绑定和受影响指标。离线关联与过滤不能直接用作在线规则。",
                )
            else:
                continue
            if kind and kind != "unknown" and not _compatible(kind, required):
                diff, severity = "type_incompatible", "hard"
            if edges:
                evidence.extend(_offline(table, edges))
            if feature.is_pre_aggregated:
                codes.append("b3_pre_aggregated")
                observed["pre_aggregated"] = True
                reason += "".join(feature.anti_double_agg_warnings)
            if "b1_type_drift" in codes:
                evidence.append(f"B1 类型 {expected.get('data_type') or required} → {kind}")
            impacts = impact_refs(assets, item.ref)
            observed["affected_refs"] = impacts
            evidence.extend([*codes, "C 影响 " + "、".join(impacts)])
            yield Candidate(
                0 if diff == "column_missing" else 1,
                item.ref,
                "b_to_c",
                reason,
                evidence,
                digest(
                    basis,
                    sorted(edges or []),
                    table.etl_ast_hash if edges or feature.is_pre_aggregated else None,
                    item.payload,
                    [assets[ref].payload for ref in impacts],
                ),
                patch,
                pair,
                tuple(codes),
                diff,
                severity,
                expected,
                observed,
            )


def candidates(db, view, tables):
    docs = view["docs"]
    assets = view["assets"]
    schemas = {name: read_schema(t) for name, t in tables.items() if t.query_policy == "queryable"}
    columns = {
        (name, k): col for name, schema in schemas.items() for k, col in schema.columns.items()
    }
    yield from _physical(view, assets, docs, tables, schemas, _requirements(assets, columns))
    for ref, reason in view["join_failures"].items():
        info = view["joins"][ref]
        # Delivery IDs change on replay. Bind only the directed mapping and proof failure.
        expected = {
            k: v for k, v in info["scope"].items() if k not in {"batch_id", "source_sha256"}
        }
        observed = dict(report_sha256=info["report_sha256"], error=reason, issues=info["issues"])
        yield Candidate(
            1,
            ref,
            "b_to_c",
            reason,
            [ref, *expected["tables"], reason],
            digest(expected, observed),
            None,
            None,
            ("join_proof",),
            "join_proof",
            "proof",
            expected,
            observed,
        )
    for term in _terms(view, docs, assets, columns):
        term.expected = {"term": term.target}
        term.observed = {"matches": [line for line in term.evidence if line.startswith("B1 ")]}
        term.reason_codes = ("term_to_b",)
        yield term
