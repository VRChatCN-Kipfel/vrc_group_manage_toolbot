"""业务开关管理；授权、名单与限时节点统一使用 /lp。"""

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.params import CommandArg

from ..services.authorization import ACTIONS, authorize
from ..services.group_config import COMMAND_DEFAULTS, group_config_store
from ..services.message_utils import send_long_message
from ..services.event_payload import (
    ALL_KEY, PUSHABLE_TYPES, TYPE_ALIASES, expand_selector, resolve_type,
)

config_cmd = on_command("bot", priority=5, block=True)
LEGACY_ACTIONS = {"permission", "settemppermission", "cleartemppermission", "temppermissions", "blacklist"}

# 类型别名 → 完整类型名的反查，供帮助展示。
_ALIAS_OF = {kind: alias for alias, kind in TYPE_ALIASES.items()}


def _notify_help():
    lines = ["通知订阅（默认全部关闭）",
             "#bot notify            查看当前订阅",
             f"#bot notify {ALL_KEY} on|off   全部类型",
             "#bot notify <类型> on|off"]
    lines.append("可用类型：")
    for kind, label in PUSHABLE_TYPES.items():
        alias = _ALIAS_OF.get(kind, kind)
        lines.append(f"  {alias}（{kind}）— {label}")
    return "\n".join(lines)


def _notify_status(config):
    enabled = [k for k in PUSHABLE_TYPES if config.is_notification_enabled(k)]
    lines = ["通知订阅状态"]
    for kind, label in PUSHABLE_TYPES.items():
        mark = "开" if config.is_notification_enabled(kind) else "关"
        alias = _ALIAS_OF.get(kind, kind)
        lines.append(f"[{mark}] {alias} — {label}")
    if not enabled:
        lines.append("（当前没有订阅任何类型）")
    lines.append("")
    lines.append(f"订阅不生效时请检查群绑定：#bindgroup")
    lines.append(f"查看参数说明：#bot notify help")
    return "\n".join(lines)


@config_cmd.handle()
async def handle_config(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    allowed, error_msg = await authorize(bot, event, "bot")
    if not allowed:
        await config_cmd.finish(error_msg)
    parts = args.extract_plain_text().strip().split()
    if not parts:
        await config_cmd.finish(
            "业务配置管理\n#bot status / list\n#bot enable <命令> / disable <命令>\n"
            "#bot switch admin_ops|user_bind on|off\n#bot notify [类型|all] [on|off]\n"
            "#bot reset [命令]\n"
            "授权、继承、限时权限和限制名单请使用 /lp；不再使用数字等级。"
        )
    subcmd = parts[0].lower()
    if subcmd in LEGACY_ACTIONS:
        await config_cmd.finish(
            "旧数字权限、全局临权及本地黑名单入口已停用，未执行修改。\n"
            "使用 /lp 的 permission set/settemp/unset 管理业务节点。\n"
            "需要封禁某个用户时用负权限：/lp user <id> permission set vrc.* false\n"
            "（不再有独立的限制标记节点，详见配置指南）"
        )
    config = group_config_store.get(str(event.group_id))

    # ── notify：按通知类型订阅 ──
    if subcmd == "notify":
        if len(parts) == 1:
            await send_long_message(config_cmd, _notify_status(config))
            return
        # help 必须真正可用：状态页会提示用户来看它。
        if parts[1].lower() in {"help", "?"}:
            await send_long_message(config_cmd, _notify_help())
            return
        if len(parts) != 3:
            await config_cmd.finish(_notify_help())
        selector, state = parts[1], parts[2].lower()
        if state not in {"on", "off"}:
            await config_cmd.finish(_notify_help())
        affected = expand_selector(selector)
        if not affected:
            # 未知类型直接拒绝，不做模糊匹配——猜错等于悄悄改错订阅。
            await config_cmd.finish(f"未知通知类型：{selector}\n\n" + _notify_help())
        config.set_notifications(affected, state == "on")
        group_config_store.set(config)
        scope = "全部类型" if selector.strip().lower() == ALL_KEY else PUSHABLE_TYPES[affected[0]]
        await config_cmd.finish(
            f"已将「{scope}」共 {len(affected)} 类通知设为 {state}。\n"
            "推送仍需群已绑定 VRChat 群组（#bindgroup）。")

    if subcmd == "status":
        subscribed = [k for k in PUSHABLE_TYPES if config.is_notification_enabled(k)]
        summary = f"已订阅 {len(subscribed)}/{len(PUSHABLE_TYPES)} 类" if subscribed else "未订阅任何通知"
        await config_cmd.finish(
            f"当前群绑定：{config.default_vrc_group or '未设置'}\n"
            f"管理操作：{config.admin_ops_enabled}\n用户绑定：{config.allow_user_bind}\n"
            f"通知订阅：{summary}（#bot notify 查看明细）\n"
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
        switches = {"admin_ops": "admin_ops_enabled", "user_bind": "allow_user_bind"}
        if len(parts) != 3 or parts[1] not in switches or parts[2].lower() not in {"on", "off"}:
            await config_cmd.finish(
                "用法：#bot switch admin_ops|user_bind on|off\n"
                "通知订阅请用 #bot notify")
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
