"""Canonical 9-permission RBAC evaluation, catalog metadata, and grant-scope guards."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from pydantic import BaseModel

from semantica_agent.core.errors import AppError
from semantica_agent.modules.iam.permissions import ALL_PERMISSIONS

if TYPE_CHECKING:
    from semantica_agent.modules.iam.usecases import SessionData

_PERM_ORDER = {perm: idx for idx, perm in enumerate(ALL_PERMISSIONS)}


class PermissionCatalogItem(BaseModel):
    """Human-readable metadata for each canonical permission code from Contracts §1.3."""

    code: str
    label: str
    module: str
    description: str


PERMISSION_CATALOG: tuple[PermissionCatalogItem, ...] = (
    PermissionCatalogItem(
        code="ask:chat",
        label="问数对话与取数",
        module="/ask · /api/v1/chat/*",
        description="发起和恢复问数对话、澄清口径及触发本人授权的只读取数",
    ),
    PermissionCatalogItem(
        code="personal:workspace",
        label="个人工作空间与凭据",
        module="/settings · /api/v1/me/*",
        description="维护个人模型凭据、DTB Dev Key、个人 Skill 与项目 SA",
    ),
    PermissionCatalogItem(
        code="knowledge:assets",
        label="知识资产工程",
        module="/knowledge · /api/v1/knowledge/*",
        description="导入 A 区文档、查看 B 区数仓血缘、编辑 C 区语义与物理映射",
    ),
    PermissionCatalogItem(
        code="builds:manage",
        label="构建与同步调度",
        module="/builds · /api/v1/builds/*",
        description="触发双轨知识构建、DTB 元数据定时拉取与发布快照回滚",
    ),
    PermissionCatalogItem(
        code="retrieval:debug",
        label="四路检索调试",
        module="/retrieval · /api/v1/retrieval/*",
        description="使用混合检索调试台核查召回分数、版本与证据引用",
    ),
    PermissionCatalogItem(
        code="distill:manage",
        label="知识蒸馏与审校",
        module="/distillation · /api/v1/distillation/*",
        description="审核纠错、知识缺口与演化草案并推进至人工批核",
    ),
    PermissionCatalogItem(
        code="eval:manage",
        label="工单与效果评测",
        module="/tickets · /evaluation · /api/v1/eval/*",
        description="管理点赞工单、审定金标题库及运行版本对比评测",
    ),
    PermissionCatalogItem(
        code="iam:grant_users",
        label="准入与项目成员授权",
        module="/governance · /api/v1/iam/* · /projects/*/members",
        description="在获授权的项目范围内审批成员准入及维护项目成员列表",
    ),
    PermissionCatalogItem(
        code="admin:platform",
        label="平台全局管理",
        module="/governance · /api/v1/admin/* · /projects · /iam/roles",
        description="创建或归档项目、编辑平台角色权限、管理运行器与平台密钥",
    ),
)


def _sort_perms(perms: set[str]) -> list[str]:
    return sorted(perms, key=lambda code: _PERM_ORDER.get(code, 999))


def compute_effective_project_permissions(
    platform_permissions: Sequence[str],
    project_role_permissions: Sequence[str],
) -> list[str]:
    """Compute project effective permissions without expanding platform role."""
    plat_set = set(platform_permissions)
    if "admin:platform" in plat_set:
        return _sort_perms(plat_set)
    proj_set = set(project_role_permissions)
    return _sort_perms(plat_set & proj_set)


def get_project_effective_permissions(
    actor: SessionData,
    project_id: str | None,
) -> list[str]:
    """Return actor's effective permissions globally or within a specific project."""
    if actor.user.status != "active":
        return []
    if "admin:platform" in actor.user.permissions:
        return _sort_perms(set(actor.user.permissions))
    if project_id is None:
        return _sort_perms(set(actor.user.permissions))
    for entry in actor.authorized_projects:
        if entry.get("project_id") == project_id:
            raw_eff = entry.get("effective_permissions")
            if isinstance(raw_eff, list):
                return [str(p) for p in raw_eff]
            return []
    return []


def require_permission(
    actor: SessionData,
    permission: str,
    *,
    project_id: str | None = None,
) -> list[str]:
    """Enforce a canonical permission check globally or scoped to `project_id`."""
    if actor.user.status != "active":
        raise AppError.forbidden("IAM_PERMISSION_DENIED", "User account is not active")
    if permission not in _PERM_ORDER:
        raise AppError.invalid("VALIDATION_ERROR", f"Unknown RBAC permission code '{permission}'")
    if "admin:platform" in actor.user.permissions:
        return _sort_perms(set(actor.user.permissions))

    if project_id is not None:
        effective = get_project_effective_permissions(actor, project_id)
        if not effective:
            raise AppError.forbidden(
                "IAM_PERMISSION_DENIED", f"User lacks access to project '{project_id}'"
            )
        if permission not in effective:
            raise AppError.forbidden(
                "IAM_PERMISSION_DENIED",
                f"Missing permission '{permission}' on project '{project_id}'",
            )
        return effective

    if permission not in actor.user.permissions:
        raise AppError.forbidden(
            "IAM_PERMISSION_DENIED", f"Missing required permission '{permission}'"
        )
    return _sort_perms(set(actor.user.permissions))


def managed_projects(actor: SessionData) -> set[str]:
    """Index one session only, using the same first membership as individual checks."""
    grants = {}
    for entry in actor.authorized_projects:
        pid = entry.get("project_id")
        if isinstance(pid, str):
            permissions = entry.get("effective_permissions")
            grants.setdefault(
                pid, isinstance(permissions, list) and "iam:grant_users" in permissions
            )
    return {pid for pid, allowed in grants.items() if allowed}


def check_grant_bounds(
    actor: SessionData,
    *,
    target_user_id: str,
    target_role_permissions: Sequence[str],
    target_project_ids: Sequence[str] | None = None,
) -> None:
    """Reject self-escalation, privilege escalation beyond grantor, or unmanaged project grants."""
    require_permission(actor, "iam:grant_users")
    if "admin:platform" in actor.user.permissions:
        return

    if target_user_id == actor.user.user_id:
        raise AppError.forbidden(
            "IAM_SELF_ESCALATION_FORBIDDEN",
            "Non-admin grantors cannot modify or escalate their own role permissions",
        )

    actor_perms = set(actor.user.permissions)
    target_perms = set(target_role_permissions)
    if "admin:platform" in target_perms or not target_perms.issubset(actor_perms):
        raise AppError.forbidden(
            "IAM_PRIVILEGE_ESCALATION_DENIED",
            "Cannot grant permissions exceeding grantor's effective platform role",
        )

    if target_project_ids:
        allowed = managed_projects(actor) if len(target_project_ids) > 1 else None
        for pid in target_project_ids:
            if not (
                pid in allowed
                if allowed is not None
                else "iam:grant_users" in get_project_effective_permissions(actor, pid)
            ):
                raise AppError.forbidden(
                    "IAM_PERMISSION_DENIED",
                    f"Grantor lacks 'iam:grant_users' authorization on project '{pid}'",
                )
