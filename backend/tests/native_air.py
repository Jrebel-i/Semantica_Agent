"""Native sales, ticket and terminal model shared by integration tests."""

from pathlib import Path

import yaml

ONTOLOGY = "ontology/air.ontology.yaml"
MODEL = "semantic_models/air.semantic_model.yaml"
MAPPING = "mappings/air.mapping.yaml"


def air_docs():
    root = Path(__file__).with_name("air")
    return {path: (root / Path(path).name).read_text() for path in (ONTOLOGY, MODEL, MAPPING)}


def air_tree():
    return {path: yaml.safe_load(text) for path, text in air_docs().items()}


def reviewed(client, project, docs, operation="create"):
    from native_adp_helpers import commit_adp

    files = [dict(file_path=p, operation=operation, yaml_content=t) for p, t in docs.items()]
    return commit_adp(client, files, project=project)
