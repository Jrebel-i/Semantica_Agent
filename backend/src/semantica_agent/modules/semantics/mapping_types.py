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
    from .native import LAYERS
    from .validator import render_canonical_yaml

    items = {}

    def add(path, kind, ref, obj, **context):
        if not isinstance(ref, str):
            return
        items[ref] = MappingAsset(
            ref=ref,
            kind=kind,
            name=obj.get("display_name") or obj.get("name") or ref,
            file_path=path,
            yaml_content=render_canonical_yaml(obj) if include_yaml else "",
            payload=obj,
            **context,
        )

    for path, doc in sorted(docs.items()):
        layer = LAYERS[path.split("/")[0]]
        if layer == "ontology":
            for c in doc["ontology"]:
                data = c["annotations"]["semantica"]
                add(path, "concept", data["ref"], {**c, **data, "ontology": doc["name"]})
        elif layer == "semantic":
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
                        "grain": [],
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
                for metric in ds["metrics"]:
                    ref = metric["nonportable_extensions"][0]["data"]["ref"]
                    add(
                        path,
                        "metric",
                        ref,
                        {
                            **metric,
                            "ref": ref,
                            "model": doc["name"],
                            "dataset": name,
                            "scope": "dataset",
                        },
                        dataset=name,
                    )
        else:
            model = doc["semantic_model_ref"]["name"]
            ontology = doc["ontology_ref"]["name"]
            add(
                path,
                "mapping",
                f"mapping:{ontology}.{model}",
                {key: doc[key] for key in ("name", "ontology_ref", "semantic_model_ref")},
            )
            for binding in doc["nonportable_extensions"][0]["data"]["bindings"]:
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
