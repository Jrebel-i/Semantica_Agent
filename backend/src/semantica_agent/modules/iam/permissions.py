"""Canonical RBAC permission codes and built-in role definitions from Contracts §1.3."""

from typing import Final

ALL_PERMISSIONS: Final[tuple[str, ...]] = (
    "ask:chat",
    "personal:workspace",
    "knowledge:assets",
    "builds:manage",
    "retrieval:debug",
    "distill:manage",
    "eval:manage",
    "iam:grant_users",
    "admin:platform",
)

BUILTIN_ROLES: Final[dict[str, dict[str, object]]] = {
    "admin": {
        "name": "平台管理员",
        "description": "拥有全部平台治理、用户准入、知识工程与问数权限",
        "permissions": list(ALL_PERMISSIONS),
    },
    "maintainer": {
        "name": "知识与项目维护者",
        "description": "负责项目知识资产、构建发布、检索调试、蒸馏审校与准入",
        "permissions": [p for p in ALL_PERMISSIONS if p != "admin:platform"],
    },
    "user": {
        "name": "业务问数成员",
        "description": "仅限在线问数与个人工作空间配置",
        "permissions": ["ask:chat", "personal:workspace"],
    },
    "eval_auditor": {
        "name": "效果评测员",
        "description": "负责问数、个人工作空间及评测题集与工单验收",
        "permissions": ["ask:chat", "personal:workspace", "eval:manage"],
    },
}
