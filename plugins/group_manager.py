"""
群组实例管理插件
提供查询群组实例、用户状态等功能
"""

from nonebot import on_command, logger
from nonebot.adapters.onebot.v11 import MessageEvent, GroupMessageEvent, PrivateMessageEvent, Bot, Message
from nonebot.params import CommandArg, ArgPlainText
from nonebot.typing import T_State

from ..utils import get_vrc_client, check_vrc_auth_restored
from ..services.vrc_adapter import call_vrc, prepare_confirmation
from ..services.message_utils import authorize_bounded, ProtectedMatcher, format_error, format_success, send_long_message
from ..services.authorization import authorize


async def canonical_target(bot, event, value):
    from ..services.group_target import resolve_group_target
    return await resolve_group_target(bot, event, value)


# 创建命令处理器
group_instances = on_command("instances", aliases={"list"}, priority=5)
user_location = on_command("whereis", priority=5)

# 登录命令


@group_instances.handle()
async def handle_group_instances(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    group_instances = ProtectedMatcher(globals()["group_instances"], bot, event, "instances")
    """查询显式目标或默认群；授权范围由 OBLP 上下文节点决定。"""
    text = args.extract_plain_text().strip()
    from ..services.group_target import split_target
    try:
        target_text, remaining = split_target(text)
        page, contains = 1, ""
        for token in remaining.split():
            if token.isascii() and token.isdecimal(): page = int(token)
            elif token.startswith("contains="): contains = token[9:]
            else: raise ValueError("用法：#instances <目标> [页码] [contains=本地当前页筛选]")
        if not 1 <= page <= 10000 or len(contains) > 100: raise ValueError("分页参数超出范围")
        group_id = await canonical_target(bot, event, target_text)
    except (ValueError, PermissionError) as error:
        # 参数/目标解析错误不含业务数据，直接回给用户，不经过发送前权限复核。
        await globals()["group_instances"].finish(str(error))
    if not group_id:
        await globals()["group_instances"].finish(
            "用法：#instances <群组ID/短码/群链接> [页码] [contains=关键词]\n"
            "私聊必须给出目标；群聊可省略，使用该群绑定的默认目标。"
        )
    allowed, error_msg = await authorize_bounded(bot, event, "instances", target_group_id=group_id)
    if not allowed:
        # 授权拒绝原因不含业务数据，直接回，避免它自己被发送前复核二次拦截。
        await globals()["group_instances"].finish(error_msg)

    msg = ""
    client = get_vrc_client()
    err = await check_vrc_auth_restored(client)
    if err:
        await globals()["group_instances"].finish(err)
        return

    group_instances.target = group_id
    await group_instances.send("正在查询群组实例...")

    async def checked_query(api_call, *call_args, **call_kwargs):
        return await call_vrc(bot, event, "instances", group_id, api_call, *call_args, **call_kwargs)

    try:
        success, group, err = await checked_query(client.get_group, group_id)
        if not success or not group:
            msg = format_error(err or f"无法获取群组信息: {group_id}")
        else:
            success2, instances, err2 = await checked_query(client.get_group_instances, group_id)
            if not success2:
                msg = format_error(err2 or "获取实例列表失败")
            elif not instances:
                msg = f"【{group.name}】\n当前没有可见实例。"
            else:
                msg = f"【{group.name}】\n"
                msg += f"成员 {group.memberCount or '?'} · 在线 {group.onlineMemberCount or '?'}\n"
                from ..utils.VRC.vrc_models import page_view
                view = page_view(instances, page, 10, local=True, contains=contains)
                if view.shown < view.fetched:
                    msg += f"\n实例（第 {page} 页，{view.fetched} 条中筛出 {view.shown} 条）：\n"
                elif page > 1:
                    msg += f"\n实例（第 {page} 页）：\n"
                else:
                    msg += "\n实例：\n"
                for i, inst in enumerate(view.items, (page-1)*10+1):
                    name = inst.worldName or inst.worldId or "未知"
                    msg += f"{i}. {name}\n"
                    if inst.location and ":" in inst.location:
                        inst_ok, detail, _ = await checked_query(client.get_instance, inst.location)
                        if inst_ok and detail:
                            msg += (f"   群内 {inst.userCount} 人 · 在线 {detail.userCount}"
                                    f"/{detail.capacity or '?'} 人 · {detail.access_state}\n")
                            extra = []
                            link = detail.instance_link
                            if link:
                                extra.append("链接 " + link)
                            notes = detail.access_notes
                            if notes:
                                extra.append("限制 " + " / ".join(notes))
                            if extra:
                                msg += "   " + " · ".join(extra) + "\n"
                        else:
                            msg += f"   群内 {inst.userCount} 人\n"
                        # #iannounce / #gclose 都要这个标识，必须显示出来。
                        msg += f"   实例 {inst.location}\n"
                    else:
                        msg += f"   群内 {inst.userCount} 人\n"
                if view.maybe_next:
                    msg += f"\n更多 → #instances {group_id} {page+1}" + (" contains=" + contains if contains else "")
                else:
                    msg += "\n（已到最后一页）"
                if view.reason == "duplicate_ids_partial":
                    msg += "\n（响应含重复 ID，已去重）"
    except Exception as e:
        logger.error("查询群组实例未完成")
        msg = "❌ 查询失败：VRChat 返回的数据不符合预期"

    await send_long_message(group_instances, msg)


# ── gcreate（创建群实例） ──

gcreate_cmd = on_command("gcreate", priority=5, block=True)

_REGION_LABELS = {"us": "美西", "use": "美东", "eu": "欧洲", "jp": "日本"}


@gcreate_cmd.handle()
async def handle_gcreate_pre(bot: Bot, event: MessageEvent, state: T_State,
                             args: Message = CommandArg()):
    gcreate_cmd = ProtectedMatcher(globals()["gcreate_cmd"], bot, event, "gcreate")
    from ..services.group_target import split_target
    text = args.extract_plain_text().strip()
    try:
        target_text, remaining = split_target(text)
        group_id = await canonical_target(bot, event, target_text)
    except (ValueError, PermissionError) as error:
        await gcreate_cmd.finish(str(error))
        return
    if not group_id:
        await gcreate_cmd.finish(
            "用法: #gcreate [群目标] <世界ID> [access=members|plus|public] "
            "[region=us|use|eu|jp] [18+] [queue] [role=grol_x] [name=房名]\n"
            "私聊必须给出目标；群聊可省略，使用该群绑定的默认目标。"
        )
    tokens = remaining.split()
    if not tokens:
        await gcreate_cmd.finish("请提供世界 ID（wrld_ 开头）")
    world_id = tokens[0]
    if not world_id.startswith("wrld_"):
        await gcreate_cmd.finish(format_error("世界 ID 格式无效", "应以 wrld_ 开头"))
    access, region, age_gate, queue, role_ids, display_name = "members", "us", None, None, [], None
    for token in tokens[1:]:
        if token.startswith("access="):
            access = token[7:]
        elif token.startswith("region="):
            region = token[7:]
        elif token == "18+":
            age_gate = True
        elif token == "queue":
            queue = True
        elif token.startswith("role=") and token[5:]:
            role_ids.append(token[5:])
        elif token.startswith("name=") and token[5:]:
            display_name = token[5:]
        else:
            await gcreate_cmd.finish(format_error(
                f"无法识别的参数：{token}",
                "支持 access= region= 18+ queue role= name="))
    if access not in {"members", "plus", "public"}:
        await gcreate_cmd.finish(format_error("access 只能是 members、plus 或 public"))
    if region not in _REGION_LABELS:
        await gcreate_cmd.finish(format_error("region 只能是 us、use、eu 或 jp"))
    if role_ids and access != "members":
        # 规范：roleIds 只在 groupAccessType 为 members 时生效。
        await gcreate_cmd.finish(format_error(
            "role 限定仅对 access=members 生效",
            "plus 与 public 不接受角色白名单"))
    allowed, error_msg = await authorize_bounded(bot, event, "gcreate", target_group_id=group_id)
    if not allowed:
        await gcreate_cmd.finish(error_msg)
    state.update(group_id=group_id, world_id=world_id, access=access, region=region,
                 age_gate=age_gate, queue=queue, role_ids=role_ids, display_name=display_name)
    state["confirmation_proof"] = prepare_confirmation(
        bot, event, "gcreate", group_id, "create_instance",
        group_id, world_id, access, region, role_ids, age_gate, queue, display_name, None)
    detail = [f"将为群 {group_id} 创建实例",
              f"世界：{world_id}",
              f"可见性：{access}（{'群成员/群+' if access != 'public' else '公开'}）",
              f"区域：{_REGION_LABELS[region]}"]
    if role_ids:
        detail.append("限角色：" + ", ".join(role_ids))
    if age_gate:
        detail.append("18+ 门禁")
    if queue:
        detail.append("启用排队")
    if display_name:
        detail.append(f"房名：{display_name}")
    await gcreate_cmd.send("\n".join(detail))


@gcreate_cmd.got("confirm",
                 prompt="⚠️ 将真实创建并占用一个实例名额。回复 'yes' 确认，其他任意键取消")
async def handle_gcreate_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                 confirm: str = ArgPlainText()):
    gcreate_cmd = ProtectedMatcher(globals()["gcreate_cmd"], bot, event, "gcreate")
    gcreate_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await gcreate_cmd.finish("操作已取消")
    allowed, error_msg = await authorize(bot, event, "gcreate", expected_group_id=state["group_id"])
    if not allowed:
        await gcreate_cmd.finish(error_msg)
    err = await check_vrc_auth_restored(get_vrc_client())
    if err:
        await gcreate_cmd.finish(err)
        return
    success, instance, error = await call_vrc(
        bot, event, "gcreate", state["group_id"], "create_instance",
        state["group_id"], state["world_id"], state["access"], state["region"],
        state["role_ids"], state["age_gate"], state["queue"], state["display_name"], None,
        _confirmation=state.get("confirmation_proof"))
    if not success or not instance:
        await gcreate_cmd.finish(format_error(
            error or "创建实例失败",
            "常见原因：bot 缺少 group-instance-*-create 权限，或该群未开放建实例"))
        return
    # 建好后立刻取短链，方便直接发到群里。
    world_id = instance.worldId or state["world_id"]
    instance_id = instance.id
    link = instance.instance_link
    if not link and world_id and instance_id:
        sn_ok, short, _ = await call_vrc(
            bot, event, "gcreate", state["group_id"], "get_instance_short_name",
            world_id, instance_id)
        if sn_ok and short:
            link = short.link
    lines = [format_success("实例已创建"),
             f"世界：{instance.worldName or world_id}",
             f"实例：{world_id}:{instance_id}"]
    if link:
        lines.append(f"链接：{link}")
    lines.append("")
    lines.append("发房内公告（首行即标题）：")
    lines.append(f"#iannounce {world_id}:{instance_id} 公告标题")
    await gcreate_cmd.finish("\n".join(lines))


# ── gclose（关闭群实例） ──

gclose_cmd = on_command("gclose", priority=5, block=True)


@gclose_cmd.handle()
async def handle_gclose_pre(bot: Bot, event: MessageEvent, state: T_State,
                            args: Message = CommandArg()):
    gclose_cmd = ProtectedMatcher(globals()["gclose_cmd"], bot, event, "gclose")
    from ..services.group_target import split_target
    text = args.extract_plain_text().strip()
    try:
        target_text, remaining = split_target(text)
        group_id = await canonical_target(bot, event, target_text)
    except (ValueError, PermissionError) as error:
        await gclose_cmd.finish(str(error))
        return
    if not group_id:
        await gclose_cmd.finish("用法: #gclose [群目标] <worldId:instanceId> [hard] [at=<ISO时间>]")
    tokens = remaining.split()
    if not tokens:
        await gclose_cmd.finish("请提供实例标识（取自 #instances 输出里的「实例 ...」一行）")
    location = tokens[0]
    if ":" not in location:
        await gclose_cmd.finish(format_error("实例标识格式无效", "需要形如 wrld_xxx:12345~region(jp)"))
    world_id, instance_id = location.split(":", 1)
    if not world_id.startswith("wrld_") or not instance_id:
        await gclose_cmd.finish(format_error("实例标识格式无效", "需要形如 wrld_xxx:12345~region(jp)"))
    hard_close, closed_at = None, None
    for token in tokens[1:]:
        if token == "hard":
            hard_close = True
        elif token.startswith("at=") and token[3:]:
            closed_at = token[3:]
        else:
            await gclose_cmd.finish(format_error(f"无法识别的参数：{token}", "支持 hard 与 at=<ISO时间>"))
    if hard_close and closed_at:
        await gclose_cmd.finish(format_error("hard 与 at= 不能同时使用",
                                             "hard 立即踢人关闭，at= 只设定关闭时间"))
    allowed, error_msg = await authorize_bounded(bot, event, "gclose", target_group_id=group_id)
    if not allowed:
        await gclose_cmd.finish(error_msg)
    state.update(group_id=group_id, world_id=world_id, instance_id=instance_id,
                 hard_close=hard_close, closed_at=closed_at)
    state["confirmation_proof"] = prepare_confirmation(
        bot, event, "gclose", group_id, "close_instance",
        world_id, instance_id, hard_close, closed_at)
    mode = "立即关闭并踢出在场用户" if hard_close else (
        f"设定于 {closed_at} 关闭" if closed_at else "立即关闭，不再允许加入")
    await gclose_cmd.send(f"目标 VRChat 群：{group_id}\n实例：{location}\n方式：{mode}")


@gclose_cmd.got("confirm",
                prompt="⚠️ 关闭后该实例不再接受加入。回复 'yes' 确认，其他任意键取消")
async def handle_gclose_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                confirm: str = ArgPlainText()):
    gclose_cmd = ProtectedMatcher(globals()["gclose_cmd"], bot, event, "gclose")
    gclose_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await gclose_cmd.finish("操作已取消")
    allowed, error_msg = await authorize(bot, event, "gclose", expected_group_id=state["group_id"])
    if not allowed:
        await gclose_cmd.finish(error_msg)
    err = await check_vrc_auth_restored(get_vrc_client())
    if err:
        await gclose_cmd.finish(err)
        return
    success, instance, error = await call_vrc(
        bot, event, "gclose", state["group_id"], "close_instance",
        state["world_id"], state["instance_id"],
        state["hard_close"], state["closed_at"],
        _confirmation=state.get("confirmation_proof"))
    if success:
        await gclose_cmd.finish(format_success(
            f"实例已关闭：{state['world_id']}:{state['instance_id']}"))
    else:
        await gclose_cmd.finish(format_error(
            error or "关闭实例失败",
            "需要 group-instance-manage 权限，或实例不属于本群"))


@user_location.handle()
async def handle_user_location(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    user_location = ProtectedMatcher(globals()["user_location"], bot, event, "whereis")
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
    err = await check_vrc_auth_restored(client)
    if err:
        await user_location.finish(err)
        return

    await user_location.send("正在查询用户位置...")

    try:
        success, user, err = await call_vrc(bot, event, "whereis", None, client.get_user, user_id)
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
                        inst_ok, instance, _ = await call_vrc(bot, event, "whereis", None, client.get_instance, instance_id)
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

def auth_message(result):
    if result.status == "authenticated":
        return f"登录成功！欢迎, {result.user.displayName}"
    if result.status == "needs_2fa":
        methods = ", ".join(result.methods)
        return (f"需要两步验证，可用方式：{methods}。本地交互期限为30秒，不因重试延长。\n"
                f"#2fa {result.request_id} <方式> <验证码或恢复码>\n"
                f"取消：#2fa cancel {result.request_id}")
    errors = {
        "busy": "此请求正在验证，请勿重复提交", "invalid_input": "输入格式不正确",
        "invalid_credentials": "认证凭据无效或已过期", "invalid_code": "验证码不正确，可在原期限内重试",
        "unsupported_method": "请明确选择服务端提供的可用验证方式",
        "expired": "本地验证请求已到期，请重新登录", "cancelled": "本地验证请求已取消",
        "superseded": "请求ID已失效，请使用当前登录请求", "session_changed": "共享会话已换代，请重新登录",
        "permission_denied": "提交前授权未通过", "rate_limited": "服务端限速，请稍后在原期限内重试",
        "network_error": "网络请求未完成，可在原期限内重试", "protocol_error": "认证响应不符合协议",
        "persistence_error": "认证状态保存失败，未替换会话", "closed": "客户端已关闭",
    }
    message = errors.get(result.status, "认证未完成")
    if result.methods:
        message += "；可用方式：" + ", ".join(result.methods)
    return message + "。原会话未被此失败请求替换。"


@vrc_login.handle()
async def handle_vrc_login(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    allowed, error_msg = await authorize(bot, event, "vrclLogin")
    if not allowed:
        await vrc_login.finish(error_msg)
        return
    text = args.extract_plain_text().strip()
    client = get_vrc_client()
    owner = str(event.user_id)
    async def recheck():
        allowed, message = await authorize(bot, event, "vrclLogin")
        if not allowed:
            raise PermissionError(message)
    if text.startswith("cancel "):
        result = await client.cancel(owner, text.split(maxsplit=1)[1])
    elif text.startswith("cookie="):
        cookie = text[7:]
        if cookie.startswith("auth="):
            cookie = cookie[5:]
        result = await client.login_with_cookie(cookie, user_id=owner, before_commit=recheck)
    elif text:
        await vrc_login.finish("用法：#vrclLogin 或 #vrclLogin cookie=<auth值>")
        return
    else:
        result = await client.login(user_id=owner, before_commit=recheck)
    if result.status == "authenticated":
        await ProtectedMatcher(vrc_login, bot, event, "vrclLogin").finish(auth_message(result))
    else:
        await vrc_login.finish(auth_message(result))


@vrc_2fa.handle()
async def handle_vrc_2fa(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    allowed, error_msg = await authorize(bot, event, "2fa")
    if not allowed:
        await vrc_2fa.finish(error_msg)
        return
    owner = str(event.user_id)
    client = get_vrc_client()
    view = client.pending(owner)  # Freeze ID at handler entry; never reacquire in callback.
    parts = args.extract_plain_text().strip().split()
    if len(parts) == 2 and parts[0] == "cancel":
        result = await client.cancel(owner, parts[1])
        await vrc_2fa.finish(auth_message(result))
        return
    if len(parts) == 3:
        request_id, method, code = parts
    elif len(parts) == 1 and view and len(view.methods) == 1:
        request_id, method, code = view.request_id, view.methods[0], parts[0]
    else:
        await vrc_2fa.finish("用法：#2fa <请求ID> <方式> <验证码或恢复码>；取消：#2fa cancel <请求ID>")
        return
    async def recheck():
        allowed, message = await authorize(bot, event, "2fa")
        if not allowed:
            raise PermissionError(message)
    result = await client.verify_2fa(code, user_id=owner, request_id=request_id,
                                     method=method, before_commit=recheck)
    if result.status == "authenticated":
        await ProtectedMatcher(vrc_2fa, bot, event, "2fa").finish(auth_message(result))
    else:
        await vrc_2fa.finish(auth_message(result))


# 登录状态检查
vrc_check = on_command("vrcCheck", priority=5)


@vrc_check.handle()
async def handle_vrc_check(bot: Bot, event: MessageEvent):
    vrc_check = ProtectedMatcher(globals()["vrc_check"], bot, event, "vrcCheck")
    allowed, error_msg = await authorize(bot, event, "vrcCheck")
    if not allowed:
        await vrc_check.finish(error_msg)

    client = get_vrc_client()
    restored = await client.ensure_restored()
    if restored.status != "authenticated":
        await vrc_check.finish(auth_message(restored))
        return

    await vrc_check.send("正在检查登录状态...")
    msg: str
    try:
        success, user, error = await call_vrc(bot, event, "vrcCheck", None, client.get_current_user)
        if success and user:
            msg = f"✅ 已登录 | 用户: {user.displayName}"
        else:
            msg = "❌ " + (error or "认证状态未确认，请稍后重试")
    except Exception as e:
        msg = "❌ 检查未完成，请稍后重试"

    await vrc_check.finish(msg)
