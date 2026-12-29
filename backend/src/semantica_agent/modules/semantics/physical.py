"""Check logical fields against a pinned S05 snapshot, without reading any rows."""

import re
from collections import Counter
from collections.abc import Callable

from semantica_agent.modules.warehouse.grain import GrainProof
from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot

from .mapping_types import MappingAsset
from .physical_contracts import PhysicalSchema as _Schema
from .physical_contracts import (
    dataset_contract,
    evaluate_physical_contract,
    read_schema,
)
from .physical_contracts import integral_widening as integral_widening
from .validator import (
    active_default_join,
    identifier_fields,
    logical_fields,
    numeric_aggregate_fields,
)

Assets = dict[str, MappingAsset]
_INTEGER = {"tinyint", "smallint", "int", "integer", "bigint", "long"}
_NUMERIC = _INTEGER | {"decimal", "numeric", "float", "double", "real"}
_TYPES = {
    "String": {"char", "varchar", "string", "text"},
    "Integer": _INTEGER,
    "Decimal": _NUMERIC,
    "Date": {"date"},
    "Timestamp": {"timestamp"},
    "Boolean": {"bool", "boolean"},
}


def matches_value_type(physical: str, value_type: str) -> bool:
    base = physical.split("(")[0].strip()
    if base == "timestamp" and not re.fullmatch(r"timestamp(?:\s*\([0-9]+\))?", physical):
        return False
    return base in _TYPES.get(value_type, set())


def is_numeric(physical: str) -> bool:
    return physical.split("(")[0].strip() in _NUMERIC


def binding_value_refs(data, concept):
    if concept["type"] != "EntityType":
        return [data["concept_ref"]]
    targets = {
        r["name"]: r["target"] for r in concept["relations"] if r["type"] == "identified-by"
    }
    return [targets.get(key) for key in concept["identify_by"]]


def join_pairs(data):
    pairs = list(data["join_keys"])
    if alignment := data.get("partition_alignment"):
        pairs.append(alignment)
    return pairs


def aggregate_fields(payload):
    expressions = [payload["expression"], *payload.get("metric_variants", [])]
    return {key for expr in expressions for key in numeric_aggregate_fields(expr["sql"])}
def _block(asset: MappingAsset, status: str, message: str) -> None:
    asset.sql_eligible = False
    if asset.status in {"valid", "unverified"} or status == "dangling":
        asset.status = status
    if message not in asset.issues:
        asset.issues.append(message)


def _require(asset: MappingAsset, source: MappingAsset | None) -> None:
    if source is None:
        _block(asset, "dangling", "缺少逻辑引用")
    elif source.status != "valid":
        _block(asset, source.status, f"{source.ref} 未通过校验")


def _check_dataset(
    ds: MappingAsset,
    items: Assets,
    table: ZoneBTableSnapshot | None,
    previous: ZoneBTableSnapshot | None,
    proof: GrainProof | None,
) -> _Schema | None:
    fields = {name: items[f"field:{ds.dataset}.{name}"] for name in ds.payload["fields"]}
    before = None
    if previous is not None:
        try:
            before = read_schema(previous)
        except (ValueError, TypeError, AttributeError, KeyError):
            _block(ds, "unverified", "B1 结构不完整，无法核验")
    assessment = evaluate_physical_contract(dataset_contract(ds, before), table, proof)
    current = assessment.schema
    if current:
        ds.schema_core_hash = table.schema_core_hash
        ds.columns = list(current.types)
    for field in fields.values():
        field.schema_core_hash = ds.schema_core_hash
        field.columns = ds.columns
    for finding in assessment.findings:
        if finding.execution_effect != "block":
            continue
        status = "unverified"
        if finding.severity == "hard":
            status = (
                "dangling"
                if finding.diff_kind in {"table_missing", "column_missing"}
                else "incompatible"
            )
        if finding.column is None:
            _block(ds, status, finding.message)
        else:
            for field in fields.values():
                if field.column == finding.column:
                    _block(field, status, finding.message)
    for key in ds.payload["grain"]:
        _require(ds, fields.get(key))
    ds.sql_eligible = ds.status == "valid"
    for field in fields.values():
        _require(field, ds)
        field.sql_eligible = field.status == "valid"
    return current


def _check_binding(
    binding: MappingAsset,
    items: Assets,
    types: dict[str, str],
    bound_fields: dict[tuple[str, str, str], str],
) -> None:
    data = binding.payload
    name = binding.dataset
    ds = items.get(f"dataset:{name}")
    concept = items.get(data["concept_ref"])
    field = items.get(f"field:{name}.{binding.field}")
    if ds:
        binding.table_ref = ds.table_ref
        binding.schema_core_hash = ds.schema_core_hash
    if field:
        binding.column = field.column
    _require(binding, ds)
    _require(binding, field)
    for key in sorted(logical_fields(data.get("filter_predicate", ""))):
        _require(binding, items.get(f"field:{name}.{key}"))
    if not ds or not concept or not field:
        _block(binding, "dangling", "缺少绑定目标")
        return
    keys = data.get("composite_keys", [])
    if concept.payload["type"] == "EntityType":
        ordered = identifier_fields(
            concept.payload,
            dict(ds.payload, name=name),
            bound_fields,
            data.get("role_alias", "default"),
        )
        # S06 checked each native referent against identify_by in order.
        keys = keys or [binding.field]
        declared = [field.split(".", 1)[1] for field in data["fields"]]
        if (
            keys != declared
            or len(keys) != len(ordered)
            or any(k and k != v for k, v in zip(ordered, keys, strict=False))
        ):
            _block(binding, "incompatible", "复合键必须按标识关系顺序完整绑定")
            return
    else:
        keys = [binding.field]
    values = [items.get(ref) for ref in binding_value_refs(data, concept.payload)]
    if len(keys) > 1:
        columns = [
            items[f"field:{name}.{key}"].column for key in keys if f"field:{name}.{key}" in items
        ]
        if len(columns) == len(keys) and len(set(columns)) != len(keys):
            _block(binding, "incompatible", "复合键物理列不能重复")
    for key, value in zip(keys, values, strict=True):
        source = items.get(f"field:{name}.{key}")
        _require(binding, source)
        if not value:
            _block(binding, "dangling", "未找到标识关系对应的值类型")
        elif source and source.sql_eligible:
            if not matches_value_type(types[source.ref], value.payload["extends"][0]):
                _block(binding, "incompatible", f"{key} 的 B1 类型与概念值类型不匹配")
    binding.sql_eligible = binding.status == "valid"


def _check_join(
    join: MappingAsset,
    items: Assets,
    types: dict[str, str],
    schemas: dict[str, _Schema],
    defaults: Counter,
) -> None:
    data = join.payload
    direction = data["from"], data["to"]
    if direction[0] == direction[1] or data["cardinality"] not in {"ManyToOne", "OneToOne"}:
        _block(join, "incompatible", "不支持该关联方向或基数")
    if defaults[direction] != 1 or not data["is_default_join"]:
        _block(join, "unverified", "该路径不是唯一默认关联")
    pairs = join_pairs(data)
    alignment = data.get("partition_alignment")
    for side in ("from", "to"):
        name = data[side]
        ds = items.get(f"dataset:{name}")
        _require(join, ds)
        if not ds or name not in schemas:
            continue
        if not ds.payload["grain"]:
            _block(join, "unverified", f"{name} 缺少粒度声明")
        fields = [items.get(f"field:{name}.{p[side]}") for p in pairs]
        for field in fields:
            _require(join, field)
        columns = {field.column for field in fields if field}
        if len(columns) != len(pairs):
            _block(join, "incompatible", "关联键对重复或不完整")
        partitions = schemas[name].partitions
        aligned = {fields[-1].column} if alignment and fields[-1] else set()
        if aligned != partitions:
            _block(join, "incompatible", f"{name} 快照分区未对齐")
        if side == "to" or data["cardinality"] == "OneToOne":
            grain = {
                ds.payload["fields"][key]["column"]
                for key in ds.payload["grain"]
                if key in ds.payload["fields"]
            }
            if not grain or not grain.issubset(columns):
                _block(join, "incompatible", f"{name} 关联键未覆盖声明的唯一侧粒度")
    for pair in pairs:
        left = types.get(f"field:{data['from']}.{pair['from']}")
        right = types.get(f"field:{data['to']}.{pair['to']}")
        if left and right and left != right:
            _block(join, "incompatible", "关联键对的 B1 列类型不一致")


def _check_aggregates(metric: MappingAsset, types: dict[str, str]) -> None:
    for key in sorted(aggregate_fields(metric.payload)):
        raw = types.get(f"field:{metric.dataset}.{key}")
        if raw and not is_numeric(raw):
            _block(metric, "incompatible", f"{key} 的 B1 类型不支持数值聚合")


def check_physical(
    items: Assets,
    tables: dict[str, ZoneBTableSnapshot],
    previous: dict[str, ZoneBTableSnapshot],
    *,
    grain_proofs: dict[str, GrainProof] | None = None,
    verify_join: Callable[[MappingAsset], None] | None = None,
) -> None:
    """Populate physical statuses before propagating failures through logical dependencies."""
    schemas = {}
    types = {}
    bindings = {}
    defaults = Counter()
    for item in items.values():
        if item.kind == "dataset":
            schema = _check_dataset(
                item,
                items,
                tables.get(item.table_ref),
                previous.get(item.ref),
                (grain_proofs or {}).get(item.table_ref),
            )
            if schema:
                schemas[item.dataset] = schema
                for key, field in item.payload["fields"].items():
                    if field["column"] in schema.types:
                        types[f"field:{item.dataset}.{key}"] = schema.types[field["column"]]
        elif item.kind == "binding":
            bindings[
                item.dataset, item.payload["concept_ref"], item.payload.get("role_alias", "default")
            ] = item.field
        elif item.kind == "join" and active_default_join(item.payload):
            defaults[item.payload["from"], item.payload["to"]] += 1
    for item in items.values():
        if item.kind == "binding":
            _check_binding(item, items, types, bindings)
        elif item.kind == "join":
            _check_join(item, items, types, schemas, defaults)
            if item.status == "valid":
                if verify_join:
                    verify_join(item)
                else:
                    _block(item, "unverified", "未提供关联键唯一性证明，待核验")
        elif item.kind == "metric" and item.dataset:
            _check_aggregates(item, types)
