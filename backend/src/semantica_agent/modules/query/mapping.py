"""Check S09 physical origins against S07's current, release-local Mapping evidence."""

from collections import defaultdict

from sqlglot.errors import SqlglotError

from .metrics import Review
from .scopes import Analysis


class Mapping:
    def __init__(self, manifest, selected=frozenset(), dialect=None, joins=frozenset()):
        self.index = manifest.get("metric_index", {})
        self.dialect = (dialect or manifest["policy"]["dialect"]).lower()
        if not manifest["b_version"]:
            raise ValueError("缺少物理映射版本")
        self.used = set()
        self.nodes = {node["id"]: node for node in manifest["graph"]}
        if any(self.nodes.get(ref, {}).get("kind") == "pending_metric" for ref in selected):
            raise ValueError("待绑定指标不能取数")
        self.items = {
            ref: item
            for ref, item in manifest["evidence"].items()
            if item["sql_eligible"] is True
            and item["status"] == "valid"
            and item["batch_id"] == manifest["b_version"]
            and ref not in manifest["quarantine"]
            and ref in self.nodes
            and self.nodes[ref]["sql_eligible"] is True
            and self.nodes[ref]["payload"] == item["payload"]
        }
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
                if (
                    f"table:{table}" not in manifest["quarantine"]
                    and self.nodes[f"table:{table}"]["payload"]["query_policy"] == "queryable"
                ):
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
        return data

    def payload(self, ref):
        if ref not in self.items:
            raise ValueError(f"引用不在本版可执行映射内 · {ref}")
        self.used.add(ref)
        return self.items[ref]["payload"]

    def table(self, dataset):
        return self.payload("dataset:" + dataset)["table_ref"]

    def origin(self, dataset, field, *, record=True):
        ref = f"field:{dataset}.{field}"
        if record:
            self.used.update({ref, "dataset:" + dataset})
        key = self.items["dataset:" + dataset]["table_ref"], self.items[ref]["column"]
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
            if not self.datasets[table]:
                raise ValueError(f"物理表没有可用数据集 · {table}")
            self.used.update(self.datasets[table])
        for origin in set(analysis.columns.values()):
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
) -> set[str]:
    try:
        mapping = Mapping(
            manifest, set(selected_refs), dialect or manifest["policy"]["dialect"], joins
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
