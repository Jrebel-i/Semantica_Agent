"""Isolated project storage provisioner enforcing resource ownership and separation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Literal, Protocol

from sqlalchemy import Engine

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.projects.models import ProjectIsolatedStore, ProjectStoreRecord

StoreKind = Literal["graph_db", "vector_collection"]


def legacy_store_names(settings: Settings, project_id: str) -> tuple[str, str]:
    """Hyphens cannot occur in project IDs, so the pilot mapping is reversible."""
    if settings.app_env == "test" and settings.legacy_test_project_id == project_id:
        return project_id.replace("_", "-"), f"{project_id}_chunks"
    return f"sda_{project_id}", f"sda_{project_id}_chunks"


class ProjectStorageProvisioner(Protocol):
    """Contract for provisioning and verifying physically isolated project stores."""

    def provision_graph_db(
        self,
        resource_name: str,
        *,
        project_id: str,
        owner_token: str,
    ) -> None: ...

    def provision_vector_collection(
        self,
        resource_name: str,
        *,
        project_id: str,
        owner_token: str,
    ) -> None: ...

    def verify_ownership(
        self,
        *,
        neo4j_db: str,
        milvus_collection: str,
        project_id: str,
        owner_token: str,
    ) -> None: ...

    def put_record(
        self,
        *,
        store_kind: StoreKind,
        resource_name: str,
        record_key: str,
        payload: dict[str, object],
    ) -> None: ...

    def get_record(
        self,
        *,
        store_kind: StoreKind,
        resource_name: str,
        record_key: str,
    ) -> dict[str, object] | None: ...


class DatabaseBackedStorageProvisioner:
    """Default modular-monolith provisioner backed by SQL isolated-store ownership tracking."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def _provision_resource(
        self,
        *,
        store_kind: StoreKind,
        resource_name: str,
        project_id: str,
        owner_token: str,
    ) -> None:
        session_factory = create_session_factory(self.engine)
        now = datetime.now(UTC)
        with session_factory() as session:
            existing = session.get(ProjectIsolatedStore, (store_kind, resource_name))
            if existing is not None:
                if existing.owner_token != owner_token or existing.owner_project_id != project_id:
                    raise AppError(
                        status_code=409,
                        code="PROJECT_RESOURCE_OWNERSHIP_CONFLICT",
                        message=(
                            f"External {store_kind} '{resource_name}' is owned by another "
                            "resource and cannot be taken over"
                        ),
                    )
                return

            session.add(
                ProjectIsolatedStore(
                    store_kind=store_kind,
                    resource_name=resource_name,
                    owner_project_id=project_id,
                    owner_token=owner_token,
                    created_at=now,
                )
            )
            session.commit()

    def provision_graph_db(
        self,
        resource_name: str,
        *,
        project_id: str,
        owner_token: str,
    ) -> None:
        self._provision_resource(
            store_kind="graph_db",
            resource_name=resource_name,
            project_id=project_id,
            owner_token=owner_token,
        )

    def provision_vector_collection(
        self,
        resource_name: str,
        *,
        project_id: str,
        owner_token: str,
    ) -> None:
        self._provision_resource(
            store_kind="vector_collection",
            resource_name=resource_name,
            project_id=project_id,
            owner_token=owner_token,
        )

    def verify_ownership(
        self,
        *,
        neo4j_db: str,
        milvus_collection: str,
        project_id: str,
        owner_token: str,
    ) -> None:
        session_factory = create_session_factory(self.engine)
        with session_factory() as session:
            for store_kind, resource_name in (
                ("graph_db", neo4j_db),
                ("vector_collection", milvus_collection),
            ):
                existing = session.get(ProjectIsolatedStore, (store_kind, resource_name))
                if (
                    existing is None
                    or existing.owner_token != owner_token
                    or existing.owner_project_id != project_id
                ):
                    raise AppError(
                        status_code=409,
                        code="PROJECT_RESTORE_CHECK_FAILED",
                        message=(
                            f"Cannot restore project '{project_id}': {store_kind} "
                            f"'{resource_name}' ownership verification failed"
                        ),
                    )

    def put_record(
        self,
        *,
        store_kind: StoreKind,
        resource_name: str,
        record_key: str,
        payload: dict[str, object],
    ) -> None:
        session_factory = create_session_factory(self.engine)
        now = datetime.now(UTC)
        with session_factory() as session:
            existing = session.get(ProjectStoreRecord, (store_kind, resource_name, record_key))
            serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            if existing is not None:
                existing.payload_json = serialized
                existing.updated_at = now
            else:
                session.add(
                    ProjectStoreRecord(
                        store_kind=store_kind,
                        resource_name=resource_name,
                        record_key=record_key,
                        payload_json=serialized,
                        updated_at=now,
                    )
                )
            session.commit()

    def get_record(
        self,
        *,
        store_kind: StoreKind,
        resource_name: str,
        record_key: str,
    ) -> dict[str, object] | None:
        session_factory = create_session_factory(self.engine)
        with session_factory() as session:
            existing = session.get(ProjectStoreRecord, (store_kind, resource_name, record_key))
            if existing is None:
                return None
            return json.loads(existing.payload_json)
