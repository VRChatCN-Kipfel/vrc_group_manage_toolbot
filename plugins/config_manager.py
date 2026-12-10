"""业务开关管理；授权、名单与限时节点统一使用 /lp。"""

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.params import CommandArg

from ..services.authorization import ACTIONS, authorize
from ..services.group_config import (
    COMMAND_DEFAULTS, BindingMode, EnforceMode, group_config_store,
)
from ..services.message_utils import format_error, send_long_message
from ..services.event_payload import (
    ALL_KEY, PUSHABLE_TYPES, TYPE_ALIASES, expand_selector, resolve_type,
)

config_cmd = on_command("bot", priority=5, block=True)

_ADMISSION_HELP = (
    "入群准入（逐群配置，由本群受 LuckPerms 授权的管理员调整）\n"
    "#bot admission — 查看当前配置\n"
    "#bot admission on|off — 开关准入（默认关）\n"
    "#bot admission enforce strict|audit|off — 证据不达标时怎么办\n"
    "#bot admission binding B1|B2|B3 — 要求的最低证据等级\n"
    "#bot admission channel <群号> [<群号>…] — 推送去向（多个就逐项发）\n"
    "#bot admission channel clear — 回退到本群\n"
    "#bot admission roles add <grol_…> [<grol_…>…] — 准入时授予\n"
    "#bot admission roles remove <grol_…> [<grol_…>…] — 准入时撤销\n"
    "#bot admission roles clear add|remove — 清空该组\n"
    "角色只接受 ID（grol_…），不接受角色名：名字可以被改名冒充。"
)


def _admission_status(config):
    channel = "、".join(config.review_channel) or "（回退本群）"
    return "\n".join([
        "入群准入（改完立即生效）",
        f"开关：{'on' if config.admission_enabled else 'off'}",
        f"证据不达标：{config.enforce_mode.value}",
        f"要求等级：{config.binding_mode.value}",
        f"推送去向：{channel}",
        f"准入时授予：{'、'.join(config.auto_roles.get('add', [])) or '无'}",
        f"准入时撤销：{'、'.join(config.auto_roles.get('remove', [])) or '无'}",
        "off 只能配 B1：它把门槛压到 B1，再要求更高就是自相矛盾。",
    ])


def admit_command(config, parts):
    """把 `#bot admission …` 的参数作用到 `config` 上（只改内存，不保存、不发消息）。

    返回 `None` 表示已生效；返回 `(标题, 用法)` 表示参数不合法，此时**什么都没改**。
    抽成独立函数是为了能直接测：命令的解析规则比处理器本身更容易写错。
    """
    if len(parts) < 2:
        # 查看动作由调用方先处理掉；这里兜住"只有 #bot admission 一个词"的情况，
        # 免得漏了前置判断就 IndexError。
        return ("未知的准入子命令", None)
    action = parts[1].lower()
    if action in {"on", "off"} and len(parts) == 2:
        config.admission_enabled = action == "on"
        return None
    if action == "enforce" and len(parts) == 3:
        try:
            config.enforce_mode = EnforceMode(parts[2].lower())
        except ValueError:
            return ("未知的处置模式", "用法：#bot admission enforce strict|audit|off")
        return None
    if action == "binding" and len(parts) == 3:
        try:
            config.binding_mode = BindingMode(parts[2].upper())
        except ValueError:
            return ("未知的证据等级", "用法：#bot admission binding B1|B2|B3")
        return None
    if action in {"channel", "channels", "review"} and len(parts) >= 3:
        tail = parts[2:]
        config.review_channel = [] if tail[0].lower() in {"clear", "none"} else tail
        return None
    if action == "roles" and len(parts) == 4 and parts[2].lower() in {"clear", "none"}:
        name = parts[3].lower()
        if name not in {"add", "remove"}:
            return ("未知的角色组", "角色组只有 add 与 remove")
        config.auto_roles = {key: list(config.auto_roles.get(key, []))
                             for key in ("add", "remove")}
        config.auto_roles[name] = []
        return None
    if action == "roles" and len(parts) >= 4 and parts[2].lower() in {"add", "remove"}:
        name = parts[2].lower()
        tail = parts[3:]
        current = list(config.auto_roles.get(name, []))
        values = [] if tail[0].lower() in {"clear", "none"} else (
            current + [item for item in tail if item not in current])
        # 先规整成两个键，再写这一个：别让 `auto_roles` 变成别的形状。
        config.auto_roles = {key: list(config.auto_roles.get(key, []))
                             for key in ("add", "remove")}
        config.auto_roles[name] = values
        return None
    return ("未知的准入子命令", None)


async def _save(config, message="业务配置已保存；LuckPerms 授权未修改。"):
    """保存并**如实报错**。

    配置的校验在 `GroupConfig.validate()` 里（`off + B2/B3` 就在这里被拒）。
    不吞掉那条信息：告诉管理员哪里矛盾，比让他以为已保存要重要得多。
    """
    try:
        group_config_store.set(config)
    except ValueError as error:
        await config_cmd.finish(format_error("配置未保存", str(error)))
    await config_cmd.finish(message)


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
            "#bot admission — 入群准入（on/off、enforce、binding、channel、roles）\n"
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
    # 在**副本**上改。`get()` 返回的是存储里同一个对象，直接改它的话，校验失败时
    # 非法值已经进了运行中的配置——管理员看到「配置未保存」，实际配置却变了。
    config = group_config_store.get(str(event.group_id)).model_copy(deep=True)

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

    # ── admission：入群准入（逐群配置） ──
    if subcmd in {"admission", "admit"}:
        if len(parts) == 1 or parts[1].lower() in {"show", "status"}:
            await config_cmd.finish(_admission_status(config))
        error = admit_command(config, parts)
        if error is not None:
            title, hint = error
            if hint is None:
                await config_cmd.finish(f"{title}\n{_ADMISSION_HELP}")
            await config_cmd.finish(format_error(title, hint))
        await _save(config, "准入配置已保存；LuckPerms 授权未修改。")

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
    await _save(config)
