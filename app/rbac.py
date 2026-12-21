"""角色与权限（RBAC）。

- 主管（supervisor）：拥有全部权限（算税申报、发票管理、审批决定）。
- 会计（tax_accountant）：可以发起算税/生成申报表、上传/管理发票、查看任务；
  但**没有审批权限**（`approval:decide`），不能同意或驳回申报。
"""
from __future__ import annotations

from typing import Any

ROLE_SUPERVISOR = "supervisor"
ROLE_ACCOUNTANT = "tax_accountant"

ROLE_LABELS = {
    ROLE_SUPERVISOR: "主管",
    ROLE_ACCOUNTANT: "会计",
}

PERMISSION_LABELS = {
    "tax:operate": "算税与申报",
    "invoice:manage": "发票上传与管理",
    "thread:view": "查看任务与通知",
    "approval:decide": "审批申报（同意 / 驳回）",
}

ROLE_PERMISSIONS: dict[str, list[str]] = {
    ROLE_SUPERVISOR: ["tax:operate", "invoice:manage", "thread:view", "approval:decide"],
    ROLE_ACCOUNTANT: ["tax:operate", "invoice:manage", "thread:view"],
}


def normalize_role(role: str | None) -> str:
    value = (role or "").strip()
    if value in ROLE_PERMISSIONS:
        return value
    # 兼容旧数据中的别名；未知角色一律降级为会计（最小权限）
    if value in ("admin", "manager", "boss", "supervisor"):
        return ROLE_SUPERVISOR
    return ROLE_ACCOUNTANT


def role_label(role: str | None) -> str:
    return ROLE_LABELS.get(normalize_role(role), "会计")


def permissions_for(role: str | None) -> list[str]:
    return list(ROLE_PERMISSIONS.get(normalize_role(role), ROLE_PERMISSIONS[ROLE_ACCOUNTANT]))


def has_permission(role: str | None, permission: str) -> bool:
    return permission in permissions_for(role)


def role_catalog() -> dict[str, Any]:
    return {
        role: {"label": ROLE_LABELS[role], "permissions": perms, "permission_labels": {p: PERMISSION_LABELS.get(p, p) for p in perms}}
        for role, perms in ROLE_PERMISSIONS.items()
    }
