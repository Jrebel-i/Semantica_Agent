"""Local metadata snapshots shared by catalog and lineage API tests."""

import hashlib
import json
from contextlib import contextmanager
from typing import Any

from fastapi.testclient import TestClient
from identity_helpers import login_admin, seed_admin, seed_user_headers

from semantica_agent.app import create_app
from semantica_agent.modules.warehouse.gateway import (
    DownloadedArtifact,
    PollQueryResult,
    SubmitQueryResult,
    assert_approved_metadata_template,
)

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


class MetadataGateway:
    """Fake DTB gateway supporting multiple pull snapshots and corrupted batch simulation."""

    def __init__(self) -> None:
        self.seq = 0
        self.submitted_sqls: list[str] = []
        self.corrupt_tables = False
        self.tables_rows: list[dict[str, Any]] = []
        self.tasks_rows: list[dict[str, Any]] = []

    def submit_async_query(
        self,
        *,
        agent_key: str,
        template_id: str,
        sql: str,
        env_id: int,
        data_source: str,
        default_limit: int = 0,
    ) -> SubmitQueryResult:
        assert_approved_metadata_template(template_id, sql)
        self.submitted_sqls.append(sql)
        self.seq += 1
        return SubmitQueryResult(query_key=f"q_{template_id}_{self.seq}")

    def poll_query_result(self, *, agent_key: str, query_key: str) -> PollQueryResult:
        rows = self.tables_rows if "tables" in query_key else self.tasks_rows
        return PollQueryResult(
            completed=True,
            progress=1.0,
            rows=rows,
            total_count=len(rows),
            pages_received=[1],
            pages_expected=1,
            truncated=self.corrupt_tables and "tables" in query_key,
        )

    def download_query_artifact(
        self, *, agent_key: str, query_key: str, fmt: str = "json"
    ) -> DownloadedArtifact:
        rows = self.tables_rows if "tables" in query_key else self.tasks_rows
        body = json.dumps({"rows": rows}).encode("utf-8")
        return DownloadedArtifact(
            content_bytes=body,
            sha256=hashlib.sha256(body).hexdigest(),
            content_disposition="attachment; filename=meta.json",
            content_type="application/json",
            rows=rows,
            total_count=len(rows),
            pages_received=[1],
            pages_expected=1,
            truncated=self.corrupt_tables and "tables" in query_key,
        )


def metadata_column(fqn, column, data_type="DOUBLE", *, seq_no=1, qualified=False, **extra):
    catalog, database, name = fqn.split(".")
    return dict(
        catalog_name=catalog,
        database_name=database,
        table_name=fqn if qualified else name,
        column_name=column,
        data_type=data_type,
        seq_no=seq_no,
        **extra,
    )


def configure_metadata(client, headers, **overrides):
    config = dict(
        enabled=True,
        cron_expr="0 2 * * *",
        timezone="UTC",
        catalog_whitelist=["hive", "doris"],
        include_lineage=True,
        sync_dim_index=False,
    )
    result = client.put(
        "/api/v1/builds/proj_dw/dtb-pull/config", headers=headers, json=config | overrides
    )
    assert result.status_code == 200, result.text


def bind_metadata_source(client, admin, maintainer, pull_key):
    result = client.put(
        "/api/v1/projects/proj_dw/credentials/dtb-pull-key",
        headers=admin,
        json={"pull_key": pull_key},
    )
    assert result.status_code == 200, result.text
    configure_metadata(client, maintainer)


def pull_metadata(client, headers, **options):
    result = client.post("/api/v1/builds/proj_dw/dtb-pull/trigger", headers=headers, **options)
    assert result.status_code == 201, result.text
    return sync_delivery(client, result.json()["data"], "/api/v1/builds/proj_dw/dtb-pull", headers)


def sync_delivery(client, batch, base, headers=None):
    from semantica_agent.modules.warehouse.snapshot_store import deliver_pending
    from semantica_agent.modules.warehouse.usecases import reconcile_delivered_batches

    if batch["snapshot_status"] != "staged_readonly" or batch["error_code"]:
        return batch
    state = client.app.state
    if not deliver_pending(state.engine, state.settings):
        return batch
    assert reconcile_delivered_batches(state.engine, state.settings) == 1
    page = client.get(base, headers=headers).json()["data"]
    return next(item for item in page["items"] if item["batch_id"] == batch["batch_id"])


@contextmanager
def metadata_clients(migrated_settings_factory, fake_gw, **overrides):
    base_settings, db_path = migrated_settings_factory()
    settings = base_settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "credential_active_key_version": "v1",
            "dtb_pull_poll_interval_seconds": 0.0,
            "dtb_pull_max_sync_polls": 1,
            **overrides,
        }
    )
    seed_admin(settings)

    app = create_app(settings)
    app.state.dtb_gateway_client = fake_gw

    with TestClient(app) as client:
        admin_h = login_admin(client)

        # Member WITHOUT personal DTB Dev Key can still read structure via knowledge:assets
        maint_h = seed_user_headers(
            settings, user_id="usr_maint", username="maint", role_id="maintainer"
        )
        viewer_h = seed_user_headers(
            settings, user_id="usr_user", username="plain_user", role_id="user"
        )

        for pid, pname, ptype in (
            ("proj_dw", "数仓甲", "warehouse"),
            ("proj_kb", "纯知识乙", "knowledge_only"),
        ):
            payload_proj: dict[str, Any] = {
                "id": pid,
                "name": pname,
                "type": ptype,
                "initial_members": [{"user_id": "usr_maint", "role_id": "maintainer"}],
            }
            if ptype == "warehouse":
                payload_proj["default_dialect"] = "Doris"
            assert (
                client.post(
                    "/api/v1/projects",
                    headers=admin_h,
                    json=payload_proj,
                ).status_code
                == 201
            )
        yield client, settings, admin_h, maint_h, viewer_h, db_path
