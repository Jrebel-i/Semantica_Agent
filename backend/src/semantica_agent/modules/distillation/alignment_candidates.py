"""Suggest edits to committed mappings. A suggestion is never an online SQL proof."""

import json
import re
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass

from sqlalchemy import select

from semantica_agent.modules.semantics.dependencies import impact_refs, index_dependencies
from semantica_agent.modules.semantics.ledger import (
    _current_files,
    _review_baselines,
    bind_concept,
    remap_field,
)
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.physical import _TYPES
from semantica_agent.modules.semantics.validator import load_zone_c
from semantica_agent.modules.warehouse.models import DtbPullBatch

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


def _drift(before, table, features):
    codes = []
    if before and (
        before.etl_ast_hash != table.etl_ast_hash
        or (not table.etl_ast_hash and before.b3_etl_sql != table.b3_etl_sql)
    ):
        codes.append("b3_transform_changed")
    if features.is_pre_aggregated:
        codes.append("b3_pre_aggregated")
    return codes


def repairs(docs, assets, tables, previous, lineage, features):
    by_table = {
        name: {c["column_name"]: c for c in json.loads(t.columns_json)}
        for name, t in tables.items()
    }
    by_old = {
        ref: {c["column_name"]: c for c in json.loads(t.columns_json)}
        for ref, t in previous.items()
    }
    for item in assets.values():
        if item.kind != "field" or item.table_ref not in tables:
            continue
        table = tables[item.table_ref]
        current = by_table[item.table_ref]
        if item.column in current:
            continue
        dataset_ref = f"dataset:{item.dataset}"
        before = previous.get(dataset_ref)
        original = by_old.get(dataset_ref, {})
        prior = original.get(item.column)
        matches = []
        if (
            prior
            and before.partition_columns_json == table.partition_columns_json
            and before.grain_candidates_json == table.grain_candidates_json
        ):
            matches = [
                name
                for name, c in current.items()
                if name not in original
                and c["data_type"].lower() not in ("", "unknown")
                and c["partition_status"] == "non_partition"
                and all(c[k] == prior[k] for k in ("data_type", "partition_status", "is_nullable"))
            ]
        patch = pair = None
        evidence = [
            f"B1 {item.table_ref} 缺少 {item.column}，兼容新增列 "
            f"{'、'.join(sorted(matches)) or '无'}"
        ]
        reason = "缺少唯一兼容列，请核对类型、粒度、实体键与分区后手工修复。"
        prior_edges = _lineage(before, tables).get(item.column, []) if before else []
        supported = [
            name
            for name in matches
            if prior_edges and sorted(prior_edges) == sorted(lineage[item.table_ref].get(name, []))
        ]
        if len(matches) == 1:
            new = matches[0]
            patch = MappingEdit(
                item.file_path, docs[item.file_path], item.dataset, item.field, replacement=new
            )
            pair = FieldPairInput(
                old_field=item.column, new_field=new, target_asset=item.ref, status="unverified"
            )
            reason = "仅为候选列，请核对上游、投影、类型、粒度与业务定义，旧绑定保持隔离。"
            edges = lineage[item.table_ref].get(new, [])
            if edges:
                evidence.extend(_offline(table, edges))
            if supported:
                reason = "疑似改名，上游、投影和列类型相符。请核对粒度、业务含义与适用范围。"
        feature = features[item.table_ref]
        codes = ["b1_missing_column", *_drift(before, table, feature)]
        reason += "".join(feature.anti_double_agg_warnings)
        evidence.extend(codes)
        yield Candidate(
            0,
            item.ref,
            "b_to_c",
            reason,
            evidence,
            digest(
                prior,
                [
                    (name, current[name], lineage[item.table_ref].get(name))
                    for name in sorted(matches)
                ],
                item.payload,
                [assets[ref].payload for ref in impact_refs(assets, item.ref)],
                evidence,
                reason,
                table.grain_candidates_json,
                table.partition_columns_json,
            ),
            patch,
            pair,
            tuple(codes),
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
                digest(mention, [(k, columns[k]) for k in matches]),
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
            [(k, columns[k], [(f.ref, f.payload) for f in fields[k]]) for k in matches],
        )
        yield Candidate(
            2 if patch else 3, concept.ref, "term_to_b", reason, evidence, basis, patch, pair
        )


def candidates(db, view, tables):
    pid = view["project_id"]
    docs = {
        path: load_zone_c(path, row.yaml_content) for path, row in _current_files(db, pid).items()
    }
    assets = build_assets(docs, include_yaml=False)
    index_dependencies(assets)
    previous = _review_baselines(db, pid, tables, assets, current_tree=True)
    allowed = set(
        db.scalars(
            select(DtbPullBatch.batch_id).where(
                DtbPullBatch.project_id == pid,
                DtbPullBatch.scope_hash == view["scope_hash"],
                DtbPullBatch.status == "succeeded",
                DtbPullBatch.snapshot_status == "imported",
            )
        )
    )
    previous = {ref: t for ref, t in previous.items() if t.batch_id in allowed}
    columns = {
        (name, c["column_name"]): c
        for name, t in tables.items()
        for c in json.loads(t.columns_json)
    }
    lineage = {name: _lineage(t, tables) for name, t in tables.items()}
    from ..warehouse.lineage_features import snapshot_features

    previous_types = {
        (ref, col["column_name"]): col["data_type"]
        for ref, t in previous.items()
        for col in json.loads(t.columns_json)
    }
    requested = {a.table_ref for a in assets.values() if a.kind == "field"}
    features = {name: snapshot_features(t) for name, t in tables.items() if name in requested}
    yield from repairs(docs, assets, tables, previous, lineage, features)
    for item in assets.values():
        if item.kind != "field" or (item.table_ref, item.column) not in columns:
            continue
        table = tables[item.table_ref]
        edges = lineage[item.table_ref].get(item.column)
        feature = features[item.table_ref]
        before = previous.get(f"dataset:{item.dataset}")
        codes = _drift(before, table, feature)
        prior_type = previous_types.get((f"dataset:{item.dataset}", item.column))
        current_type = columns[item.table_ref, item.column]["data_type"]
        if prior_type and prior_type != current_type:
            codes.append("b1_type_drift")
        if not edges and not codes:
            continue
        impacts = impact_refs(assets, item.ref)
        evidence = [
            f"B1 {item.table_ref}.{item.column}",
            *(_offline(table, edges) if edges else []),
            *codes,
            *([f"B1 类型 {prior_type} → {current_type}"] if "b1_type_drift" in codes else []),
            *feature.anti_double_agg_warnings,
            "C 影响 " + "、".join(impacts),
        ]
        yield Candidate(
            1,
            item.ref,
            "b_to_c",
            ("、".join(codes) + " · " if codes else "")
            + "核对已有绑定和受影响指标。离线关联与过滤不能直接用作在线规则。"
            + "".join(feature.anti_double_agg_warnings),
            evidence,
            digest(
                codes,
                item.payload,
                columns[item.table_ref, item.column]
                if edges
                else columns[item.table_ref, item.column]["data_type"],
                edges,
                table.etl_ast_hash,
                [assets[ref].payload for ref in impacts],
            ),
            None,
            None,
            tuple(codes),
        )
    yield from _terms(view, docs, assets, columns)
