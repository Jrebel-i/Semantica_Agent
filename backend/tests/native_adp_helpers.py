"""Shared native files and local warehouse workflow, through the same APIs as the UI."""

import json
from pathlib import Path

import yaml
from sqlalchemy import select
from test_zone_b_publication import BASE

from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.snapshot_store import publish

ROOT = Path(__file__).resolve().parents[2] / "web/src/components/adp"
ONTOLOGY = "ontology/air.ontology.yaml"
MODEL = "semantic_models/air_order.semantic_model.yaml"
MAPPING = "mappings/air_order.mapping.yaml"


ZONE = "/api/v1/knowledge/proj_dw/zone-c"
REVIEW = "/api/v1/distillation/proj_dw"
JOBS = "/api/v1/builds/proj_dw/jobs"


def data(response):
    assert response.is_success, response.text
    return response.json()["data"]


def prepare(warehouse, amount_type="BIGINT", *, project="proj_dw"):
    client, gateway, factory, root = warehouse
    gateway.tables_rows = [
        {
            **gateway.tables_rows[0],
            "table_name": "eligible_orders",
            "column_name": column,
            "grain": ["order_no"],
            "data_type": amount_type if i == 2 else "STRING",
            "seq_no": i,
        }
        for i, column in enumerate(("order_no", "paid_cny", "client_os"), 1)
    ]
    base = BASE.replace("proj_dw", project)
    batch = data(client.post(base + "/trigger"))
    with factory() as session:
        row = session.get(DtbPullBatch, batch["batch_id"])
        tables = list(
            session.scalars(
                select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == row.batch_id)
            )
        )
        publish(root, json.loads(row.manifest_json), tables)
    data(client.post(base + "/batches/" + batch["batch_id"] + "/confirm-import"))
    return batch


def with_order_grain(text):
    model = yaml.safe_load(text)
    dataset = model["datasets"][0]
    extension = dataset["metrics"][0]["nonportable_extensions"][0]
    dataset["nonportable_extensions"] = [
        dict(extension, data=dict(schema_version=1, grain=["order_code"]))
    ]
    return yaml.safe_dump(model, allow_unicode=True, sort_keys=False)


def native_files():
    return [
        dict(
            operation="create",
            file_path=path,
            yaml_content=(
                with_order_grain((ROOT / path).read_text())
                if path == MODEL
                else (ROOT / path).read_text()
            ).replace("demo.air.", "hive.air_dw."),
        )
        for path in (ONTOLOGY, MODEL, MAPPING)
    ]


def approve(client, proposal, *, project):
    return client.post(
        f"/api/v1/distillation/{project}/items/{proposal['proposal_id']}/decide",
        json={
            "action": "approve",
            "expected_revision": proposal["current_revision"],
            "expected_evidence_sha256": proposal["evidence_sha256"],
            "expected_manifest_sha256": proposal["manifest_sha256"],
        },
    )


def commit_adp(client, files, *, project="proj_dw"):
    review = REVIEW.replace("proj_dw", project)
    zone = ZONE.replace("proj_dw", project)
    proposal = data(client.post(review + "/proposals", json={"title": "机票交易", "files": files}))
    pid = proposal["proposal_id"]
    revision = proposal["current_revision"]
    data(approve(client, proposal, project=project))
    return data(client.post(zone + "/commits", json={"proposal_id": pid, "revision": revision}))


def build_release(client, *, project="proj_dw"):
    jobs = JOBS.replace("proj_dw", project)
    state = client.app.state
    job = data(client.post(jobs, json={"mode": "full", "trigger_reason": "发布核对"}))["job_id"]
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    return data(client.get(jobs))["current"]["release_id"]
