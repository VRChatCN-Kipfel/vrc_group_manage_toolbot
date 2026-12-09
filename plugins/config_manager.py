"""业务开关管理；授权、名单与限时节点统一使用 /lp。"""

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.params import CommandArg

from ..services.authorization import ACTIONS, authorize
from ..services.group_config import COMMAND_DEFAULTS, group_config_store
from ..services.message_utils import send_long_message

config_cmd = on_command("bot", priority=5, block=True)
LEGACY_ACTIONS = {"permission", "settemppermission", "cleartemppermission", "temppermissions", "blacklist"}


@config_cmd.handle()
async def handle_config(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    allowed, error_msg = await authorize(bot, event, "bot")
    if not allowed:
        await config_cmd.finish(error_msg)
    parts = args.extract_plain_text().strip().split()
    if not parts:
        await config_cmd.finish(
            "业务配置管理\n#bot status / list\n#bot enable <命令> / disable <命令>\n"
            "#bot switch admin_ops|user_bind on|off\n#bot reset [命令]\n"
            "授权、继承、限时权限和限制名单请使用 /lp；不再使用数字等级。"
        )
    subcmd = parts[0].lower()
    if subcmd in LEGACY_ACTIONS:
        await config_cmd.finish(
            "旧数字权限、全局临权及本地黑名单入口已停用，未执行修改。\n"
            "使用 /lp 的 permission set/settemp/unset 管理业务节点；"
            "限制标记为 vrc.access.blocked。请先查阅迁移说明，旧名单不会自动导入。"
        )
    config = group_config_store.get(str(event.group_id))
    if subcmd == "status":
        await config_cmd.finish(
            f"当前群绑定：{config.default_vrc_group or '未设置'}\n"
            f"管理操作：{config.admin_ops_enabled}\n用户绑定：{config.allow_user_bind}\n"
            "授权来源：LuckPerms，本地旧 permission 字段仅保留迁移记录。"
        )
    if subcmd == "list":
        lines = ["业务命令开关与权限节点（开关开启不等于已授权）"]
        for name in COMMAND_DEFAULTS:
            action = ACTIONS.get(name)
            node = action.node if action else "自动事件策略"
            lines.append(f"#{name}: {'on' if config.is_command_enabled(name) else 'off'} → {node}")
        await send_long_message(config_cmd, "\n".join(lines))
        return
    if subcmd in {"enable", "disable"}:
        if len(parts) != 2 or parts[1] not in COMMAND_DEFAULTS:
            await config_cmd.finish("用法：#bot enable|disable <已知命令>；使用 #bot list 查看列表")
        config.set_command_enabled(parts[1], subcmd == "enable")
    elif subcmd == "switch":
        switches = {"admin_ops": "admin_ops_enabled", "user_bind": "allow_user_bind",
                    "vrc_events": "notify_vrc_events"}
        if len(parts) != 3 or parts[1] not in switches or parts[2].lower() not in {"on", "off"}:
            await config_cmd.finish("用法：#bot switch admin_ops|user_bind|vrc_events on|off")
        setattr(config, switches[parts[1]], parts[2].lower() == "on")
    elif subcmd == "reset":
        if len(parts) > 2 or (len(parts) == 2 and parts[1] not in COMMAND_DEFAULTS):
            await config_cmd.finish("用法：#bot reset [已知命令]")
        names = [parts[1]] if len(parts) == 2 else list(COMMAND_DEFAULTS)
        for name in names:
            config.set_command_enabled(name, COMMAND_DEFAULTS[name]["enabled"])
        # 只重置开关，绝不删除运行时授权或旧迁移字段。
    else:
        await config_cmd.finish("未知子命令；使用 #bot 查看帮助")
    # finish 只在保存成功后发出；保存异常不伪装成功。
    group_config_store.set(config)
    await config_cmd.finish("业务配置已保存；LuckPerms 授权未修改。")
