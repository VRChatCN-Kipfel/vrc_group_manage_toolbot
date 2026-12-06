"""
群组实例管理插件
提供查询群组实例、用户状态等功能
"""

import asyncio

from nonebot import on_command, logger
from nonebot.adapters.onebot.v11 import MessageEvent, GroupMessageEvent, PrivateMessageEvent, Bot, Message
from nonebot.params import CommandArg

from utils import get_vrc_client, check_vrc_auth
from services.api_guard import api_guard
from services.message_utils import format_error, send_long_message
from services.authorization import authorize


# 创建命令处理器
group_instances = on_command("instances", aliases={"list"}, priority=5)
user_location = on_command("whereis", priority=5)

# 登录命令


@group_instances.handle()
async def handle_group_instances(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    """
    查询群组的活跃实例
    - 群聊中：显示当前群绑定的 VRChat 群组的实例
    - 私聊中：仅超管可用，需要指定 grp_xxx
    """
    allowed, error_msg = await authorize(bot, event, "instances")
    if not allowed:
        await group_instances.finish(error_msg)
    if isinstance(event, PrivateMessageEvent):
        # 私聊中需要指定群组 ID
        group_id = args.extract_plain_text().strip()
        if not group_id or not group_id.startswith("grp_"):
            await group_instances.finish("私聊中用法: #instances <grp_xxx>")
    else:
        # 群聊中使用已绑定的群组
        from services.group_config import group_config_store
        config = group_config_store.get(str(event.group_id))
        group_id = config.default_vrc_group
        
        if not group_id:
            await group_instances.finish(format_error(
                "当前群聊尚未绑定 VRChat 群组",
                "请联系超级管理员使用 #bindgroup <grp_xxx> 进行绑定"
            ))
    
    msg = ""
    client = get_vrc_client()
    err = check_vrc_auth(client)
    if err:
        await group_instances.finish(err)
        return

    await group_instances.send("正在查询群组实例...")

    try:
        success, group, err = await api_guard.call_with_retry(
            client.get_group, group_id, _endpoint="get_group")
        if not success or not group:
            msg = format_error(err or f"无法获取群组信息: {group_id}")
        else:
            success2, instances, err2 = await api_guard.call_with_retry(
                client.get_group_instances, group_id, _endpoint="get_group_instances")
            if not success2:
                msg = format_error(err2 or "获取实例列表失败")
            elif not instances:
                msg = f"群组: {group.name}\n当前没有活跃实例"
            else:
                msg = f"群组: {group.name}\n"
                msg += f"成员数: {group.memberCount or 'N/A'}\n"
                msg += f"在线成员: {group.onlineMemberCount or 'N/A'}\n\n"
                msg += f"活跃实例 ({len(instances)}个):\n\n"
                for i, inst in enumerate(instances[:10], 1):
                    name = inst.worldName or inst.worldId or "未知"
                    msg += f"{i}. {name}\n"
                    msg += f"   群组内: {inst.userCount} 人\n"
                    if inst.location and ":" in inst.location:
                        inst_ok, detail, _ = await api_guard.call_with_retry(
                            client.get_instance, inst.location,
                            _endpoint="get_instance")
                        if inst_ok and detail:
                            cap = f"/{detail.capacity}" if detail.capacity else ""
                            msg += f"   在线: {detail.userCount}{cap} 人\n"
                if len(instances) > 10:
                    msg += f"... 还有 {len(instances) - 10} 个实例"
    except Exception as e:
        logger.error(f"查询群组实例失败: {e}")
        msg = f"查询失败: {str(e)}"

    await send_long_message(group_instances, msg)


@user_location.handle()
async def handle_user_location(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    """
    查询用户当前位置
    用法: /whereis <user_id>
    """
    allowed, error_msg = await authorize(bot, event, "whereis")
    if not allowed:
        await user_location.finish(error_msg)

    user_id = args.extract_plain_text().strip()
    
    if not user_id:
        await user_location.finish("请提供用户 ID\n用法: /whereis usr_xxx")
    
    msg = ""
    client = get_vrc_client()
    err = check_vrc_auth(client)
    if err:
        await user_location.finish(err)
        return

    await user_location.send("正在查询用户位置...")

    try:
        success, user, err = await api_guard.call_with_retry(
            client.get_user, user_id, _endpoint="get_user")
        if not success or not user:
            msg = format_error(err or f"无法获取用户信息: {user_id}")
        else:
            msg = f"用户: {user.displayName}\n"
            msg += f"状态: {user.status or '离线'}\n"
            if user.location and user.location != "offline":
                msg += f"位置: {user.location}\n"
                if ":" in user.location:
                    location_parts = user.location.split(":")
                    if len(location_parts) >= 2:
                        world_id = location_parts[0]
                        instance_tag = location_parts[1].split("~")[0]
                        instance_id = f"{world_id}:{instance_tag}"
                        inst_ok, instance, _ = await api_guard.call_with_retry(
                            client.get_instance, instance_id, _endpoint="get_instance")
                        if inst_ok and instance:
                            msg += f"世界: {instance.worldName or '未知'}\n"
                            msg += f"人数: {instance.userCount}/{instance.capacity}\n"
            else:
                msg += "位置: 离线或隐藏"
    except Exception as e:
        logger.error(f"查询用户位置失败: {e}")
        msg = f"查询失败: {str(e)}"

    await send_long_message(user_location, msg)


# 登录命令
vrc_login = on_command("vrclLogin", priority=5)

# 两步验证命令
vrc_2fa = on_command("2fa", priority=5)

_pending_2fa_users: set[str] = set()
_pending_2fa_tasks: dict[str, asyncio.Task] = {}


async def _clear_2fa_after(user_id: str, seconds: int):
    await asyncio.sleep(seconds)
    _pending_2fa_users.discard(user_id)
    _pending_2fa_tasks.pop(user_id, None)
    get_vrc_client()._pending_2fa_cookies.pop(user_id, None)


@vrc_login.handle()
async def handle_vrc_login(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    allowed, error_msg = await authorize(bot, event, "vrclLogin")
    if not allowed:
        await vrc_login.finish(error_msg)

    text = args.extract_plain_text().strip()

    # Cookie 直登
    if text.startswith("cookie="):
        cookie = text[7:].strip()
        if not cookie:
            await vrc_login.finish("用法: #vrclLogin cookie=authcookie_xxxx")
            return
        if cookie.startswith("auth="):
            cookie = cookie[5:]

        await vrc_login.send("正在验证 Cookie...")
        client = get_vrc_client()
        async def recheck_login():
            allowed, error_msg = await authorize(bot, event, "vrclLogin")
            if not allowed:
                raise PermissionError(error_msg)
        try:
            user = await client.login_with_cookie(cookie, before_commit=recheck_login)
        except Exception:
            logger.warning("候选 Cookie 验证失败，原会话未替换")
            await vrc_login.finish("Cookie 验证未完成，原登录会话保留。")
            return
        if user:
            await vrc_login.finish(f"登录成功！欢迎, {user.displayName}")
        else:
            await vrc_login.finish("Cookie 无效或已过期，原登录会话保留。")
        return

    # 正常登录
    await vrc_login.send("正在登录 VRChat API...")

    try:
        client = get_vrc_client()
        async def recheck_password_login():
            allowed, error_msg = await authorize(bot, event, "vrclLogin")
            if not allowed:
                raise PermissionError(error_msg)
        result = await client.login(user_id=str(event.user_id), before_commit=recheck_password_login)
    except Exception as e:
        logger.error("VRChat 登录异常")
        await vrc_login.finish("登录未完成，请检查服务状态。")
        return

    if result == "need_2fa":
        user_key = str(event.user_id)
        existing = _pending_2fa_tasks.pop(user_key, None)
        if existing:
            existing.cancel()
        _pending_2fa_users.add(user_key)
        _pending_2fa_tasks[user_key] = asyncio.create_task(_clear_2fa_after(user_key, 30))
        await vrc_login.send("⚠️ 需要两步验证 (TOTP)，请在 30 秒内使用 #2fa <6位验证码>")
        await vrc_login.finish()
        return

    await _finish_login(vrc_login, get_vrc_client(), result)


@vrc_2fa.handle()
async def handle_vrc_2fa(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    allowed, error_msg = await authorize(bot, event, "2fa")
    if not allowed:
        await vrc_2fa.finish(error_msg)

    user_key = str(event.user_id)
    if user_key not in _pending_2fa_users:
        await vrc_2fa.finish("当前没有待处理的两步验证，请先使用 #vrclLogin")
        return

    code = args.extract_plain_text().strip()
    if len(code) != 6 or not code.isdigit():
        await vrc_2fa.finish("验证码应为 6 位数字（如 #2fa 123456）")
        return

    await vrc_2fa.send("正在验证两步验证码...")

    try:
        client = get_vrc_client()
        async def recheck_2fa():
            allowed, error_msg = await authorize(bot, event, "2fa")
            if not allowed or user_key not in _pending_2fa_users:
                raise PermissionError(error_msg or "两步验证请求已过期")
        result = await client.verify_2fa(code, user_id=str(event.user_id), before_commit=recheck_2fa)
    except Exception as e:
        logger.error("VRChat 两步验证异常")
        _pending_2fa_users.discard(user_key)
        await vrc_2fa.finish("验证未完成，请重新发起登录。")
        return

    _pending_2fa_users.discard(user_key)
    task = _pending_2fa_tasks.pop(user_key, None)
    if task:
        task.cancel()
    if result is True:
        await _finish_login(vrc_2fa, get_vrc_client(), True)
    else:
        await vrc_2fa.send("❌ 验证码错误或已过期，请重新 #vrclLogin 获取新验证码")


async def _finish_login(matcher, client, result):
    if result is True:
        try:
            user = await client.get_current_user()
        except Exception as e:
            logger.error(f"获取用户信息失败: {e}")
            await matcher.finish("登录成功但无法获取用户信息")
            return
        if user:
            await matcher.finish(f"登录成功！欢迎, {user.displayName}")
        else:
            await matcher.finish("登录成功但无法获取用户信息")
    else:
        await matcher.finish("登录失败，请检查 .env 中的配置")


# 登录状态检查
vrc_check = on_command("vrcCheck", priority=5)


@vrc_check.handle()
async def handle_vrc_check(bot: Bot, event: MessageEvent):
    allowed, error_msg = await authorize(bot, event, "vrcCheck")
    if not allowed:
        await vrc_check.finish(error_msg)

    client = get_vrc_client()
    if not client.config.auth_cookie:
        await vrc_check.finish("❌ 未登录，请使用 #vrclLogin")
        return

    await vrc_check.send("正在检查登录状态...")
    msg: str
    try:
        user = await client.get_current_user()
        if user:
            msg = f"✅ 已登录 | 用户: {user.displayName}"
        else:
            msg = "❌ 认证已过期，请使用 #vrclLogin 重新登录"
    except Exception as e:
        msg = f"❌ 检查失败: {str(e)[:50]}"

    await vrc_check.finish(msg)
