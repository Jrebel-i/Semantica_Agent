"""Public S06 mapping analysis and draft-preview contracts."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class MappingAsset(BaseModel):
    ref: str
    kind: str
    name: str
    file_path: str
    yaml_content: str
    payload: dict[str, Any] = Field(default_factory=dict)
    dataset: str | None = None
    field: str | None = None
    table_ref: str | None = None
    column: str | None = None
    columns: list[str] = Field(default_factory=list)
    status: str = "valid"
    sql_eligible: bool = False
    issues: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    reverse_refs: list[str] = Field(default_factory=list)
    affected_metrics: list[str] = Field(default_factory=list)
    schema_core_hash: str | None = None
    join_proof: dict[str, Any] | None = None
    join_scope: dict[str, Any] | None = None


class MappingLedger(BaseModel):
    project_id: str
    commit_sha: str
    batch_id: str | None
    read_only: bool
    items: list[MappingAsset]
    impact_refs: list[str]


class MappingChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(min_length=1, max_length=64)
    commit_sha: str = Field(min_length=1, max_length=64)
    action: Literal["bind", "remap"]
    dataset: str = Field(min_length=1, max_length=128)
    field: str = Field(min_length=1, max_length=128)
    concept_ref: str | None = Field(default=None, max_length=192)
    role_alias: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$", max_length=128)
    filter_predicate: str | None = Field(default=None, max_length=1000)
    column: str | None = Field(default=None, max_length=128)
    composite_keys: list[str] | None = None


class MappingPreview(BaseModel):
    file_path: str
    base_commit: str
    yaml_content: str
    impact_refs: list[str]


def build_assets(
    docs: dict[str, dict[str, Any]], *, include_yaml: bool = True
) -> dict[str, MappingAsset]:
    """Index one fixed tree by stable ref, including individual logical fields."""
    from .native import LAYERS, ontology_data
    from .scoped import blocked_dialects, formula
    from .validator import render_canonical_yaml

    items = {}

    def metric(path, model, obj, dataset=None, names=None):
        data = obj["nonportable_extensions"][0]["data"]
        payload = {**obj, **data, "model": model, "scope": "dataset" if dataset else "derived"}
        if dataset:
            payload["dataset"] = dataset
        else:
            leaves = sorted(formula(obj["expression"]["sql"], names, None, "expression.sql"))
            payload["expression_dependencies"] = leaves
            payload.setdefault("depends_on_metrics", leaves)
        add(path, "metric", data["ref"], payload, dataset=dataset)

    def add(path, kind, ref, obj, **context):
        if not isinstance(ref, str):
            return
        if "expression" in obj and (blocked := blocked_dialects(obj["expression"])):
            obj = {**obj, "blocked_dialects": blocked}
        items[ref] = MappingAsset(
            ref=ref,
            kind=kind,
            name=obj.get("display_name") or obj.get("name") or ref,
            file_path=path,
            yaml_content=(obj["markdown"] if kind == "knowledge" else render_canonical_yaml(obj))
            if include_yaml
            else "",
            payload=obj,
            **context,
        )

    for path, doc in sorted(docs.items()):
        layer = LAYERS[path.split("/")[0]]
        if layer == "knowledge":
            add(path, layer, doc["ref"], doc)
        elif layer == "ontology":
            root = ontology_data(doc)
            for kind in ("scenario", "pending_metric", "rule"):
                for entry in root.get(kind + "s", []):
                    add(path, kind, entry["ref"], entry)
            concepts = {c["concept"]: c["annotations"]["semantica"]["ref"] for c in doc["ontology"]}
            for c in doc["ontology"]:
                data = c["annotations"]["semantica"]
                relations = [
                    dict(
                        name=r["name"],
                        target=concepts[r["roles"][0]["concept"]],
                        type=r.get("annotations", {})
                        .get("semantica", {})
                        .get(
                            "type",
                            "identified-by"
                            if r["name"] in c.get("identify_by", [])
                            else "related-to",
                        ),
                    )
                    for r in c.get("relationships", [])
                ]
                add(
                    path,
                    "concept",
                    data["ref"],
                    {**c, **data, "ontology": doc["name"], "relations": relations},
                )
        elif layer == "semantic":
            names = {}
            for ds in doc["datasets"]:
                name = doc["name"] + "." + ds["name"]
                table = ds["source"]
                fields = {
                    f["name"]: {**f, "column": f["expression"]["sql"].strip()} for f in ds["fields"]
                }
                add(
                    path,
                    "dataset",
                    "dataset:" + name,
                    {
                        "model": doc["name"],
                        "name": ds["name"],
                        "source": table,
                        "fields": fields,
                        "table_ref": table,
                        "grain": ds["nonportable_extensions"][0]["data"]["grain"]
                        if ds.get("nonportable_extensions")
                        else [],
                    },
                    dataset=name,
                    table_ref=table,
                )
                for key, field in fields.items():
                    add(
                        path,
                        "field",
                        f"field:{name}.{key}",
                        field,
                        dataset=name,
                        field=key,
                        table_ref=table,
                        column=field["column"],
                    )
                for obj in ds.get("metrics", []):
                    metric(path, doc["name"], obj, name)
                    names[ds["name"], obj["name"]] = obj["nonportable_extensions"][0]["data"]["ref"]
            for obj in doc.get("metrics", []):
                metric(path, doc["name"], obj, names=names)
            for join in doc.get("relationships", []):
                data = join["nonportable_extensions"][0]["data"]
                payload = {
                    **data,
                    "name": join["name"],
                    "model": doc["name"],
                    "cardinality": join.get("cardinality", "ManyToOne"),
                    "join_keys": [
                        {"from": a, "to": b}
                        for a, b in zip(join["from_columns"], join["to_columns"], strict=True)
                    ],
                }
                for side in ("from", "to"):
                    payload[side] = doc["name"] + "." + join[side]
                add(path, "join", data["ref"], payload)
        else:
            model = doc["semantic_model_ref"]["name"]
            ontology = doc["ontology_ref"]["name"]
            add(
                path,
                "mapping",
                f"mapping:{ontology}.{model}",
                {key: doc[key] for key in ("name", "ontology_ref", "semantic_model_ref")},
            )
            root = doc["nonportable_extensions"][0]["data"]
            for segment in root.get("segments", []):
                name = model + "." + segment["dataset"]
                add(
                    path,
                    "segment",
                    segment["ref"],
                    {**segment, "model": model, "dataset": name},
                    dataset=name,
                )
            for binding in root.get("bindings", []):
                ds, key = binding["fields"][0].split(".")
                name = f"{model}.{ds}"
                add(
                    path,
                    "binding",
                    binding["ref"],
                    {
                        **binding,
                        "dataset": name,
                        "field": key,
                        "ontology": ontology,
                        "model": model,
                    },
                    dataset=name,
                    field=key,
                )
    return items
