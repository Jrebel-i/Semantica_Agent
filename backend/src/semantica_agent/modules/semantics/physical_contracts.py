"""Pure B1 checks shared by the semantic ledger and reconciliation."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def _columns(meta, *, strict=False):
    if isinstance(meta, Mapping):
        return {k: {"data_type": v} if isinstance(v, str) else v for k, v in meta.items()}
    result = {}
    for column in meta:
        if not isinstance(column, Mapping):
            raise ValueError("invalid column")
        name = column.get("column_name", None if strict else column.get("name"))
        if not isinstance(name, str) or not name or name in result:
            raise ValueError("invalid or duplicate column")
        result[name] = column
    return result


def _constraints(column):
    return {
        "data_type": column.get("data_type", "unknown").strip().lower(),
        "is_nullable": column.get("is_nullable", column.get("nullable")),
    }


def compute_grain_contract_hash(grain_columns, columns_meta, partition_columns):
    """Only the ordered grain and partition contract are portable across deliveries."""
    columns = _columns(columns_meta, strict=True)
    for group in (grain_columns, partition_columns):
        if (
            not isinstance(group, (list, tuple))
            or any(not isinstance(k, str) or not k.strip() or k not in columns for k in group)
            or len(set(group)) != len(group)
        ):
            raise ValueError("invalid physical keys")
    if not grain_columns:
        raise ValueError("missing grain")
    partitions = set(partition_columns)
    for name, column in columns.items():
        expected = "partition" if name in partitions else "non_partition"
        if column.get("partition_status") != expected:
            raise ValueError("unknown or inconsistent partition status")
    for name in partitions.union(grain_columns):
        kind = columns[name].get("data_type")
        if not isinstance(kind, str) or kind.strip().lower() in {"", "unknown"}:
            raise ValueError("unknown key type")
        if not isinstance(_constraints(columns[name])["is_nullable"], bool):
            raise ValueError("unknown key nullability")
    keys = [
        [name, _constraints(columns[name]), columns[name]["partition_status"]]
        for name in grain_columns
    ]
    contract = [keys, [[name, _constraints(columns[name])] for name in sorted(partitions)]]
    return sha256(json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def integral_widening(before: str, after: str) -> bool:
    """Only lossless widening of signed integral types has a portable range proof."""
    widths = {"tinyint": 8, "smallint": 16, "int": 32, "integer": 32, "bigint": 64}
    return widths.get(before.strip().lower(), 65) < widths.get(after.strip().lower(), 0)


@dataclass(frozen=True)
class PhysicalFinding:
    diff_kind: str
    severity: Literal["soft", "hard", "unknown", "diagnostic", "policy", "proof"]
    execution_effect: Literal["allow", "block"]
    message: str
    column: str | None = None


@dataclass(frozen=True)
class PhysicalSchema:
    types: dict[str, str]
    partitions: set[str]
    grain: list[str]
    unknown: set[str]
    columns: dict[str, dict]


@dataclass(frozen=True)
class PhysicalAssessment:
    findings: tuple[PhysicalFinding, ...]
    schema: PhysicalSchema | None = None

    @property
    def execution_effect(self):
        return "block" if any(f.execution_effect == "block" for f in self.findings) else "allow"

    @property
    def sql_eligible(self):
        return self.execution_effect == "allow"


def _list(table, key):
    value = _get(table, key)
    if value is None:
        value = json.loads(_get(table, key + "_json"))
    if not isinstance(value, list):
        raise ValueError(key)
    return value


def read_schema(table):
    columns = _columns(_list(table, "columns"), strict=_get(table, "columns_json") is not None)
    partitions = _list(table, "partition_columns")
    grain = _list(table, "grain_candidates")
    types, unknown, actual = {}, set(), set()
    for name, column in columns.items():
        types[name] = column["data_type"].strip().lower()
        if column.get("partition_status") == "partition":
            actual.add(name)
        elif column.get("partition_status") != "non_partition":
            unknown.add(name)
    if (
        not types
        or actual != set(partitions)
        or len(actual) != len(partitions)
        or len(set(grain)) != len(grain)
    ):
        raise ValueError("invalid B1 schema")
    return PhysicalSchema(types, actual, grain, unknown, columns)


_DIGESTS = {
    "observed_schema_meta_digest": "schema_meta_hash",
    "observed_lineage_digest": "lineage_hash",
    "observed_transform_digest": "etl_ast_hash",
}


def dataset_contract(dataset, previous=None):
    payload = _get(dataset, "payload", dataset)
    fields = {key: field["column"] for key, field in payload["fields"].items()}
    return dict(
        table_fqn=_get(dataset, "table_ref") or payload.get("table_ref"),
        expected_columns={
            name: _constraints(previous.columns[name])
            if previous and name in previous.columns
            else {}
            for name in fields.values()
        },
        grain=[fields.get(key) for key in payload["grain"]],
        partition_columns=sorted(previous.partitions) if previous else None,
        native_grain=list(previous.grain) if previous else None,
    )


def build_dataset_contract_projection(dataset, current_table):
    """Return detached JSON data for a reviewed dataset, without changing the asset or B1."""
    schema = read_schema(current_table)
    result = dataset_contract(dataset, schema)
    if (
        result["table_fqn"] != _get(current_table, "table_fqn")
        or not result["expected_columns"].keys() <= schema.columns.keys()
    ):
        raise ValueError("reviewed dataset does not match B1")
    return dict(
        result,
        contract_version=1,
        **{key: _get(current_table, attr) for key, attr in _DIGESTS.items()},
    )


def evaluate_physical_contract(
    declared_contract, current_table, grain_proof=None, join_proofs=None, dialect=None
):
    """Use portable type rules across dialects. Only required join proofs affect this dataset."""
    findings = []

    def add(kind, severity, message, column=None):
        effect = "allow" if severity in {"soft", "diagnostic"} else "block"
        findings.append(PhysicalFinding(kind, severity, effect, message, column))

    if current_table is None or _get(current_table, "table_fqn") != declared_contract.get(
        "table_fqn"
    ):
        add("table_missing", "hard", "当前 B1 快照未找到完整表名")
        return PhysicalAssessment(tuple(findings))
    if _get(current_table, "query_policy") != "queryable":
        add("query_policy", "policy", "当前 B1 策略不允许查询")
        return PhysicalAssessment(tuple(findings))
    try:
        schema = read_schema(current_table)
    except (ValueError, TypeError, AttributeError, KeyError):
        add("invalid_schema", "unknown", "B1 结构不完整，无法核验")
        return PhysicalAssessment(tuple(findings))
    if schema.unknown:
        add("partition_unknown", "unknown", "B1 存在未确定的分区列")
    expected = declared_contract["expected_columns"]
    partitions = declared_contract.get("partition_columns")
    native = declared_contract.get("native_grain")
    first_b1 = native == [] and schema.grain and _get(grain_proof, "source") == "verified_b1"
    if (partitions is not None and schema.partitions != set(partitions)) or (
        native is not None and set(native) != set(schema.grain) and not first_b1
    ):
        add("key_changed", "hard", "B1 分区或候选粒度键已变更")
    if not schema.partitions.issubset(expected):
        add("partition_unmapped", "hard", "未映射 B1 分区列")
    for name, meta in expected.items():
        current = schema.types.get(name)
        before = meta.get("data_type")
        if current is None:
            add("column_missing", "hard", "B1 未找到原物理列，请核对映射", name)
        elif current in {"", "unknown"}:
            add("type_unknown", "unknown", "B1 列类型未知", name)
        elif before and current != before:
            severity = "soft" if integral_widening(before, current) else "hard"
            add("type_changed", severity, "B1 列类型发生变化", name)
    grain = declared_contract["grain"]
    effective = schema.grain
    if not effective and _get(grain_proof, "source") == "verified_declaration":
        effective = _get(grain_proof, "columns")
    if not grain or not effective:
        add("grain_unverified", "proof", "数据集缺少经证明的物理粒度")
    elif len(set(grain)) != len(grain) or set(grain) != set(effective):
        add("grain_mismatch", "hard", "数据集粒度与 B1 键不一致")
    for ref in declared_contract.get("required_joins", ()):
        if not isinstance(join_proofs, Mapping) or join_proofs.get(ref) is not True:
            add("join_unverified", "proof", f"{ref} 缺少关联证明")
    for key, attr in _DIGESTS.items():
        if key in declared_contract and declared_contract[key] != _get(current_table, attr):
            add(attr + "_changed", "diagnostic", f"{attr} 已变化")
    return PhysicalAssessment(tuple(findings), schema)
