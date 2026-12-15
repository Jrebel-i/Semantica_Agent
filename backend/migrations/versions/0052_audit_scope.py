"""Keep audit scope independent of mutable and deletable source objects."""

import hashlib
import re

import sqlalchemy as sa
from alembic import op

revision = "0052_audit_scope"
down_revision = "0051_query_analysis"


def upgrade():
    op.add_column(
        "auth_audit_logs",
        sa.Column("category", sa.String(8), nullable=False, server_default="other"),
    )
    # Keep the original audit append-only. Older rows do not record whether
    # their correlation ID came from the client.
    op.add_column("auth_audit_logs", sa.Column("legacy_key", sa.String(64)))
    connection = op.get_bind()
    cursor = ""
    while True:
        batch = connection.execute(
            sa.text(
                "SELECT audit_id,request_id FROM auth_audit_logs "
                "WHERE audit_id>:cursor ORDER BY audit_id LIMIT 1000"
            ),
            dict(cursor=cursor),
        ).all()
        if not batch:
            break
        updates = [
            dict(key="req_h_" + hashlib.sha256(rid.encode()).hexdigest()[:32], aid=aid)
            for aid, rid in batch
            if not re.fullmatch("req_[a-f0-9]{12}", rid)
        ]
        if updates:
            connection.execute(
                sa.text("UPDATE auth_audit_logs SET legacy_key=:key WHERE audit_id=:aid"), updates
            )
        cursor = batch[-1][0]
    logs = sa.table("auth_audit_logs", sa.column("action"), sa.column("category"))
    prefixes = (
        "admin_",
        "role_",
        "dingtalk_",
        "session_",
        "sessions_",
        "credential_",
        "mcp_sa_",
        "project_member",
        "user_grant_",
        "audit_",
        "login",
    )
    op.execute(
        logs.update()
        .where(sa.or_(*(logs.c.action.startswith(item, autoescape=True) for item in prefixes)))
        .values(category="iam")
    )
    for name in ("project_id", "target_id", "release_id"):
        op.add_column("auth_audit_logs", sa.Column(name, sa.String(64)))
    for name in ("origin_request_id", "release_id"):
        op.add_column("query_executions", sa.Column(name, sa.String(64)))
    op.execute("""UPDATE query_executions SET release_id=(
        SELECT release_id FROM query_plans WHERE query_plans.slot=query_executions.slot)""")
    op.execute("""UPDATE auth_audit_logs SET category='query',project_id=reason_code,
        target_id=session_id,release_id=(SELECT release_id FROM query_executions
        WHERE query_exec_id=auth_audit_logs.session_id) WHERE substr(action,1,6)='query_'""")
    op.execute("""UPDATE auth_audit_logs SET category='query',target_id=reason_code
        WHERE substr(action,1,7)='sample_'""")
    op.execute("""UPDATE auth_audit_logs SET category='query',project_id=reason_code,
        target_id=request_id WHERE action='cli_query_confirm'""")
    op.execute("""UPDATE auth_audit_logs SET target_id=reason_code
        WHERE action in ('role_updated','role_created')""")
    prefix = (
        "split_part(reason_code, ':', 1)"
        if op.get_bind().dialect.name == "postgresql"
        else "substr(reason_code,1,instr(reason_code || ':',':')-1)"
    )
    op.execute(f"""UPDATE auth_audit_logs SET target_id={prefix}
        WHERE action='user_grant_updated'""")
    op.execute(f"""UPDATE auth_audit_logs SET project_id={prefix},target_id={prefix}
        WHERE substr(action,1,8)='project_'""")
    for name in ("request_id", "target_id", "project_id", "legacy_key"):
        op.create_index("ix_audit_" + name, "auth_audit_logs", [name])


def downgrade():
    for name in ("request_id", "target_id", "project_id", "legacy_key"):
        op.drop_index("ix_audit_" + name, table_name="auth_audit_logs")
    for name in ("project_id", "target_id", "release_id", "category", "legacy_key"):
        op.drop_column("auth_audit_logs", name)
    for name in ("origin_request_id", "release_id"):
        op.drop_column("query_executions", name)
