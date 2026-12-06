"""旧数字权限接口已退役；禁止调用方静默使用历史策略。"""

from .authorization import authorize


async def check_command_permission(bot, event, command_name, required_level=None):
    if required_level is not None:
        raise RuntimeError("数字权限等级已退役，请改用业务动作节点")
    return await authorize(bot, event, command_name)


def __getattr__(name):
    if name in {"PermissionLevel", "get_permission_level", "blacklist_store",
                "set_temp_permission", "clear_temp_permission", "get_all_temp_permissions",
                "check_vrc_group_role"}:
        raise RuntimeError("旧权限接口已退役；使用 LuckPerms 节点及业务上下文")
    raise AttributeError(name)
