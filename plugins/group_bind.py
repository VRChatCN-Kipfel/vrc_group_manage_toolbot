"""
群组绑定插件
提供 QQ 群与 VRChat 群组的绑定管理功能
"""

from nonebot import on_command, on_notice, logger
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, PrivateMessageEvent, Message, NoticeEvent, GroupIncreaseNoticeEvent
from nonebot.params import CommandArg
from nonebot.typing import T_State

from ..utils import get_vrc_client
from ..services.authorization import authorize
from ..services.group_target import resolve_group_target
from ..services.vrc_adapter import call_vrc
from ..services.group_config import group_config_store
from ..services.message_utils import authorize_bounded, format_success, format_error, send_long_message
from ..services.global_config import global_config


# ── bindgroup ──

bindgroup_cmd = on_command("bindgroup", priority=5, block=True)


@bindgroup_cmd.handle()
async def handle_bindgroup(bot: Bot, event: GroupMessageEvent | PrivateMessageEvent,
                           args: Message = CommandArg()):
    parts = args.extract_plain_text().strip().split()
    operation = "read" if not parts or (len(parts) == 1 and parts[0].isdigit()) else "bind"
    if parts and parts[0].lower() in {"unbind", "--unbind", "-u"}:
        operation = "unbind"
    if operation == "read":
        explicit_qq = parts[0] if parts else None
    else:
        explicit_qq = parts[1] if len(parts) == 2 else None
        if len(parts) not in {1, 2}:
            await bindgroup_cmd.finish("用法：#bindgroup <grp_标识/短码/群链接> [QQ群] / unbind [QQ群]")
    qq_group = explicit_qq or (str(event.group_id) if isinstance(event, GroupMessageEvent) else None)
    if not qq_group or not qq_group.isdecimal():
        await bindgroup_cmd.finish("请指定目标 QQ 群号；群聊中可省略以使用来源群")
    config = group_config_store.get(qq_group)
    old_target = config.default_vrc_group
    target = old_target
    if operation == "bind":
        try:
            target = await resolve_group_target(bot, event, parts[0], target_qq_group_id=qq_group)
        except (ValueError, PermissionError) as error:
            await bindgroup_cmd.finish(str(error))
    allowed, error_msg = await authorize_bounded(
        bot, event, "bindgroup_read" if operation == "read" else "bindgroup_manage",
        target_group_id=target, target_qq_group_id=qq_group,
    )
    if not allowed:
        await bindgroup_cmd.finish(error_msg)
    if operation == "bind":
        ok, group, error = await call_vrc(bot, event, "bindgroup_manage", target,
                                        "get_group", target, target_qq_group_id=qq_group)
        if not ok or not group or group.id != target:
            await bindgroup_cmd.finish(format_error(error or "群目标未确认，未修改绑定"))
        allowed, error_msg = await authorize_bounded(bot, event, "bindgroup_manage",
            target_group_id=target, expected_group_id=target, target_qq_group_id=qq_group)
        if not allowed:
            await bindgroup_cmd.finish(error_msg)
    current = group_config_store.get(qq_group)
    if current.default_vrc_group != old_target:
        await bindgroup_cmd.finish("检查期间默认目标已变化，请重新操作")
    if operation == "read":
        await bindgroup_cmd.finish(f"QQ 群 {qq_group} 的默认 VRChat 目标：{target or '未设置'}")
    current.default_vrc_group = None if operation == "unbind" else target
    group_config_store.set(current)
    await bindgroup_cmd.finish(format_success(f"QQ 群 {qq_group} 默认目标已更新为 {current.default_vrc_group or '未设置'}"))


# ── webcome ──

welcome_cmd = on_command("welcome", priority=5, block=True)

@welcome_cmd.handle()
async def handle_welcome(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    # 仅群聊可用
    if isinstance(event, PrivateMessageEvent):
        await welcome_cmd.finish(format_error("此命令仅群聊可用"))
    
    qq_group_id = str(event.group_id)
    text = args.extract_plain_text().strip()
    parts = text.split(maxsplit=1)
    subcmd = parts[0].lower() if parts else ""
    
    # 查询欢迎语使用运行时节点授权，不按数字身份推断
    if not subcmd or subcmd == "status":
        allowed, error_msg = await authorize(bot, event, "welcome")
        if not allowed:
            await welcome_cmd.finish(error_msg)
            
        config = group_config_store.get(qq_group_id)
        if not config.welcome_message:
            await welcome_cmd.finish("当前群未设置欢迎消息")
        
        msg = f"📢 当前欢迎消息:\n{'='*20}\n{config.welcome_message}"
        await send_long_message(welcome_cmd, msg)
        return

    allowed, error_msg = await authorize(bot, event, "welcome_set")
    if not allowed:
        await welcome_cmd.finish(error_msg)

    if subcmd == "set":
        if len(parts) < 2:
            await welcome_cmd.finish(format_error(
                "请提供欢迎语内容",
                "用法: #welcome set <内容>\n支持变量: {at}, {name}, {vrc_name}"
            ))
        
        content = parts[1]
        config = group_config_store.get(qq_group_id)
        config.welcome_message = content
        group_config_store.set(config)
        
        await welcome_cmd.finish(format_success("欢迎消息已更新"))
    
    # 4. 清空欢迎语
    elif subcmd in ("clear", "delete", "remove"):
        config = group_config_store.get(qq_group_id)
        if not config.welcome_message:
            await welcome_cmd.finish("当前群未设置欢迎消息，无需清空")
        
        config.welcome_message = None
        group_config_store.set(config)
        
        await welcome_cmd.finish(format_success("欢迎消息已清空"))
    
    else:
        await welcome_cmd.finish(format_error(
            "未知子命令",
            "用法:\n#welcome - 查看当前设置\n#welcome set <内容> - 设置欢迎语\n#welcome clear - 清空欢迎语"
        ))


group_increase = on_notice(priority=5, block=False)


@group_increase.handle()
async def handle_group_increase(bot: Bot, event: NoticeEvent):
    """监听群成员增加事件并发送欢迎消息"""
    if not isinstance(event, GroupIncreaseNoticeEvent):
        return

    if not global_config.is_welcome_enabled:
        return
    
    qq_group_id = str(event.group_id)
    user_id = str(event.user_id)

    config = group_config_store.get(qq_group_id)
    welcome_msg = config.welcome_message

    if not welcome_msg:
        return

    # 自动欢迎是已授权管理员配置的群事件，不是新成员主动执行命令。
    # 不把无 sender 的 Notice 伪造为 MessageEvent 或群管理员身份。
    if not config.is_command_enabled("welcome"):
        logger.debug(f"群 {qq_group_id} 已禁用 welcome 功能，跳过发送")
        return
    
    try:
        member_info = await bot.get_group_member_info(group_id=event.group_id, user_id=event.user_id)
        nickname = member_info.get("card") or member_info.get("nickname") or "新成员"

        from ..services.user_binding import user_binding_store
        binding = user_binding_store.get_by_qq(user_id)
        # 失效绑定不能当身份用：欢迎语里报一个已经解除的名字，比报"未绑定"更容易误导。
        vrc_name = binding.vrc_display_name if binding and binding.is_active else "未绑定"

        final_msg = welcome_msg.replace("{at}", f"[CQ:at,qq={user_id}]")
        final_msg = final_msg.replace("{name}", nickname)
        final_msg = final_msg.replace("{vrc_name}", vrc_name)

        await bot.send_group_msg(group_id=event.group_id, message=final_msg)
        logger.info(f"已向群 {qq_group_id} 的新成员 {user_id} 发送欢迎消息")
        
    except Exception as e:
        logger.error(f"发送欢迎消息失败: {e}")
