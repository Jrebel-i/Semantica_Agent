"""Check S09 physical origins against S07's current, release-local Mapping evidence."""

from collections import defaultdict

from sqlglot.errors import SqlglotError

from .live_schema import (
    aggregate_error,
    blocked_reason,
    catalog_from_manifest,
    missing_message,
    numeric_fields,
)
from .metrics import Review
from .scopes import Analysis


class Mapping:
    def __init__(
        self, manifest, selected=frozenset(), dialect=None, joins=frozenset(), *, live_schema=None
    ):
        self.index = manifest.get("metric_index", {})
        self.dialect = (dialect or manifest["policy"]["dialect"]).lower()
        self.schema = live_schema or catalog_from_manifest(manifest)
        self.used = set()
        self.nodes = {node["id"]: node for node in manifest.get("graph", [])}
        if any(self.nodes.get(ref, {}).get("kind") == "pending_metric" for ref in selected):
            raise ValueError("待绑定指标不能取数")
        for ref in selected | joins:
            if reason := blocked_reason(manifest, ref):
                raise ValueError(f"{ref} 已禁用 · {reason}")
        self.items = {
            ref: item
            for ref, item in manifest["evidence"].items()
            if not blocked_reason(manifest, ref)
        }
        for ref, item in self.items.items():
            if ref not in self.nodes:
                self.nodes[ref] = dict(item, id=ref, kind=ref.partition(":")[0])
        models = {self.items[r]["payload"]["model"] for r in selected | joins}
        if len(models) > 1:
            raise ValueError("不能混用不同模型的指标、切片、角色或关联证明")
        scopes = set()
        for ref in selected:
            data = self.items[ref]["payload"]
            if ref.startswith("metric:"):
                for leaf in data.get("expression_dependencies", [ref]):
                    scopes.add(self.items[leaf]["payload"]["dataset"])
            else:
                scopes.add(data["dataset"])
        for ref in joins:
            join = self.items[ref]["payload"]
            scopes.update([join["from"], join["to"]])
        if len(scopes) != len({self.items["dataset:" + ds]["table_ref"] for ds in scopes}):
            raise ValueError("同表多个数据集无法确定扫描归属")
        self.datasets = defaultdict(set)
        self.fields = defaultdict(set)
        for ref, item in self.items.items():
            if ref.startswith("dataset:") and (
                not scopes or ref.removeprefix("dataset:") in scopes
            ):
                table = item["table_ref"]
                if self.schema.get_table(table) and not blocked_reason(manifest, "table:" + table):
                    self.datasets[table].add(ref)
            if ref.startswith("field:") and not item["payload"].get("extended_metadata", {}).get(
                "hidden"
            ):
                if self.dialect not in item["payload"].get("blocked_dialects", []):
                    self.fields[item["table_ref"], item["column"]].add(ref)

    def metric(self, ref):
        data = self.payload(ref)
        scope = "dataset" if data["scope"] == "dataset" else "model"
        key = data.get("dataset", data["model"]) + "." + data["name"]
        if self.index["by_ref"][ref] != [scope, key] or self.index[scope][key] != ref:
            raise ValueError("指标发布索引与定义不符")
        if self.dialect in data.get("blocked_dialects", []):
            raise ValueError("无法证明目标方言与标准口径等价")
        for field in sorted(numeric_fields(data, self.dialect)):
            table, column = self.origin(data["dataset"], field)
            if reason := aggregate_error(self.schema.get_table(table), column):
                raise ValueError(reason)
        return data

    def payload(self, ref):
        if ref not in self.items:
            raise ValueError(f"引用不在本版可执行映射内 · {ref}")
        self.used.add(ref)
        return self.items[ref]["payload"]

    def table(self, dataset):
        return self.payload("dataset:" + dataset)["table_ref"]

    def _physical(self, table, column=None):
        schema = self.schema.get_table(table)
        if schema is None:
            raise ValueError(missing_message(table))
        if column is not None and column not in schema.column_names:
            raise ValueError(missing_message(table, column))

    def origin(self, dataset, field, *, record=True):
        ref = f"field:{dataset}.{field}"
        key = self.items["dataset:" + dataset]["table_ref"], self.items[ref]["column"]
        if record:
            self._physical(*key)
            self.used.update({ref, "dataset:" + dataset})
        if ref not in self.fields[key]:
            raise ValueError("字段映射失效")
        return key

    def mapped_fields(self, origin):
        return {
            ref
            for ref in self.fields[origin]
            if self.datasets[origin[0]].intersection(self.items[ref]["sources"])
        }

    def check_origins(self, analysis):
        for table in analysis.tables:
            self._physical(table)
            if not self.datasets[table]:
                raise ValueError(f"物理表没有可用数据集 · {table}")
            self.used.update(self.datasets[table])
        for origin in set(analysis.columns.values()):
            self._physical(*origin)
            fields = self.mapped_fields(origin)
            if not fields:
                raise ValueError(f"物理列未映射或已隔离 · {origin[0]}.{origin[1]}")
            self.used.update(fields)


def check_mapping(
    tree,
    analysis: Analysis,
    manifest,
    selected_refs: set[str],
    *,
    dialect=None,
    joins=frozenset(),
    hits=None,
    live_schema=None,
) -> set[str]:
    try:
        mapping = Mapping(
            manifest, set(selected_refs), dialect or manifest["policy"]["dialect"], joins,
            live_schema=live_schema,
        )
        mapping.check_origins(analysis)
        if selected_refs:
            review = Review(tree, analysis, mapping, mapping.dialect)
            review.check(set(selected_refs))
            if hits is not None:
                hits.update(review.hits)
        return mapping.used
    except (SqlglotError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("映射证据不完整") from exc
