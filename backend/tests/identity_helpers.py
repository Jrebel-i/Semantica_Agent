"""Shared setup for independent users and projects in a migrated test database."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import AdminBootstrapResult, bootstrap_admin_user

ADMIN_PASSWORD = "ValidAdminPass!2026"


def seed_user_headers(
    settings: Settings,
    *,
    user_id: str,
    username: str,
    role_id: str = "user",
    display_name: str | None = None,
    password: str = "MemberPass!2026",
    status: str = "active",
    session_id: str | None = None,
    issued_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> dict[str, str]:
    engine = create_db_engine(settings.database_url)
    now = issued_at if issued_at is not None else datetime.now(UTC)
    deadline = expires_at if expires_at is not None else now + timedelta(hours=8)
    sid = session_id if session_id is not None else f"sess_{user_id}"
    try:
        with create_session_factory(engine)() as session:
            session.add(
                IamUser(
                    user_id=user_id,
                    username=username,
                    display_name=username if display_name is None else display_name,
                    auth_method="password",
                    status=status,
                    role_id=role_id,
                    password_hash=hash_password(password),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                AuthSession(
                    session_id=sid,
                    user_id=user_id,
                    auth_method="password",
                    issued_at=now,
                    expires_at=deadline,
                )
            )
            session.commit()
    finally:
        engine.dispose()

    tok = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=deadline,
    )
    return {"Authorization": f"Bearer {tok}"}


def seed_admin(
    settings: Settings,
    *,
    username: str = "ops-admin",
    password: str = ADMIN_PASSWORD,
    display_name: str = "平台管理员",
) -> AdminBootstrapResult:
    engine = create_db_engine(settings.database_url)
    try:
        return bootstrap_admin_user(
            engine, username=username, password=password, display_name=display_name
        )
    finally:
        engine.dispose()


def login_admin(
    client: TestClient, *, username: str = "ops-admin", password: str = ADMIN_PASSWORD
) -> dict[str, str]:
    login = client.post(
        "/api/v1/auth/admin/login",
        json={"username": username, "password": password},
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['data']['access_token']}"}


def bootstrap_admin_headers(
    client: TestClient,
    settings: Settings,
    *,
    username: str = "git-admin",
    display_name: str = "Git Admin",
) -> tuple[str, dict[str, str]]:
    password = "AdminPass!2026"
    admin = seed_admin(settings, username=username, password=password, display_name=display_name)
    return admin.user_id, login_admin(client, username=username, password=password)


def create_project(
    client: TestClient,
    headers: dict[str, str],
    *,
    project_id: str,
    admin_user_id: str,
    project_type: str = "warehouse",
    name: str | None = None,
) -> None:
    res = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "id": project_id,
            "name": f"Project {project_id}" if name is None else name,
            "type": project_type,
            "initial_members": [{"user_id": admin_user_id, "role_id": "admin"}],
        },
    )
    assert res.status_code == 201, res.text
