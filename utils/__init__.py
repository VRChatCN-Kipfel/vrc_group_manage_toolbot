"""
工具模块包
"""

from .VRC import (
    VRCClient, VRCConfig, get_vrc_client,
)
from .VRC.vrc_models import (
    User, Instance, Group, World,
    GroupMember, GroupRole, Announcement, JoinRequest, AuditLogEntry,
)


def check_vrc_auth(client: VRCClient) -> str | None:
    """Legacy guard: unknown state reaches lease restoration, not authorization."""
    if client.inspect() in {"unauthenticated", "closed"}:
        return "⚠️ 尚未登录 VRChat API，请先使用 #vrclLogin"
    return None


async def check_vrc_auth_restored(client: VRCClient) -> str | None:
    result = await client.ensure_restored()
    if result.status != "authenticated":
        if result.status in {"invalid_credentials", "needs_2fa"}:
            return "⚠️ 尚未登录 VRChat API\n请先使用 #vrclLogin 或 #vrclLogin cookie=xxx"
        return "VRChat 认证未确认：" + result.status
    return None


async def ensure_vrc_auth(matcher, client: VRCClient):
    err = await check_vrc_auth_restored(client)
    if err:
        await matcher.finish(err)


__all__ = [
    "VRCClient", "VRCConfig",
    "User", "Instance", "Group", "World",
    "GroupMember", "GroupRole", "Announcement", "JoinRequest", "AuditLogEntry",
    "get_vrc_client",
    "check_vrc_auth", "check_vrc_auth_restored", "ensure_vrc_auth",
]
