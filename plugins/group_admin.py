from nonebot import on_command, logger
from nonebot.adapters.onebot.v11 import Bot, MessageEvent, Message
from nonebot.params import CommandArg, ArgPlainText
from nonebot.typing import T_State
from typing import Optional
from ..utils.VRC.vrc_models import page_view

from ..utils import get_vrc_client, ensure_vrc_auth
from ..services.vrc_adapter import call_vrc, prepare_confirmation
from ..services.authorization import authorize
from ..services.group_target import resolve_group_target, split_target
from ..services.message_utils import authorize_bounded, ProtectedMatcher, format_success, format_error, send_long_message


async def require_auth(matcher, client=None):
    c = client or get_vrc_client()
    await ensure_vrc_auth(matcher, c)


async def call_authorized(bot, event, action, group_id, api_call, *args, **kwargs):
    return await call_vrc(bot, event, action, group_id, api_call, *args, **kwargs)


async def select_target(bot, event, matcher, action, text):
    """解析后固定 canonical；默认映射不是跨群授权名单。

    首参数支持 grp_、完整短码或群链接；省略使用来源群默认目标。
    """
    try:
        explicit, remaining = split_target(text)
        target = await resolve_group_target(bot, event, explicit)
    except (ValueError, PermissionError) as error:
        await matcher.finish(str(error))
    if not target:
        await matcher.finish("请在参数开头指定 grp_ 目标，或设置当前群默认目标")
    allowed, message = await authorize_bounded(bot, event, action, target_group_id=target)
    if not allowed:
        await matcher.finish(message)
    return target, remaining


def parse_page_options(text, *, requests=False):
    """Explicit remote-supported filters; contains is CURRENT PAGE only."""
    page, contains, options = 1, "", {}
    for token in text.split():
        if token.isascii() and token.isdecimal():
            page = int(token)
        elif token.startswith("contains="):
            contains = token[9:]
        elif not requests and token in {"sort=joinedAt:asc", "sort=joinedAt:desc"}:
            options["sort"] = token[5:]
        elif not requests and token.startswith("roleId=") and token[7:]:
            options["roleId"] = token[7:]
        elif requests and token in {"blocked=true", "blocked=false"}:
            options["blocked"] = token[8:] == "true"
        else:
            raise ValueError("分页参数不支持；使用页码、contains=当前页筛选及已支持远端筛选")
    if not 1 <= page <= 10000 or len(contains) > 100:
        raise ValueError("页码或筛选长度超出范围")
    return page, contains, options


def page_footer(view, command, target, contains, options):
    remote_filters = " ".join(f"{k}={str(v).lower() if isinstance(v, bool) else v}" for k, v in options.items())
    next_command_filters = remote_filters
    if contains:
        next_command_filters += " contains=" + contains
    if view.reason == "protocol_error_partial":
        return f"\n响应超过请求页预算：抓取{view.fetched}条，未显示。protocol_error；完整性partial，不能判断尾页。"
    text = f"\n本次抓取{view.fetched}条；显示{view.shown}条。{view.scope}。\n"
    text += ("远端筛选：" + remote_filters.strip() + "。\n") if options else ""
    text += "contains只筛选当前页，不代表全量筛选。\n" if contains else ""
    text += "本页有重复ID，已去重；完整性partial。\n" if view.reason == "duplicate_ids_partial" else ""
    if view.maybe_next:
        text += f"可能有下一页：#{command} {target} {view.page+1} {next_command_filters}".rstrip()
    else:
        text += "本次遍历到当前尾页；并非全群总数或并发一致快照。"
    return text


# ── gmembers ──

gmembers_cmd = on_command("gmembers", priority=5, block=True)


@gmembers_cmd.handle()
async def handle_gmembers(bot: Bot, event: MessageEvent, state: T_State,
                          args: Message = CommandArg()):
    gmembers_cmd = ProtectedMatcher(globals()["gmembers_cmd"], bot, event, "gmembers")
    group_id, text = await select_target(bot, event, gmembers_cmd, "gmembers", args.extract_plain_text().strip())
    gmembers_cmd.target = group_id
    try:
        page, contains, options = parse_page_options(text)
    except ValueError as error:
        await gmembers_cmd.finish(str(error))
        return
    await require_auth(gmembers_cmd)
    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "gmembers", group_id,
        client.get_group_members, group_id, n=20, offset=(page-1)*20, **options)
    if not success:
        await gmembers_cmd.finish(format_error(error or "获取成员失败"))
        return
    view = page_view(data, page, 20, contains=contains, scope="远端成员当前页；排除API调用者")
    msg = f"其他群成员（排除API调用者），第{page}页\n"
    for member in view.items:
        msg += f"• {member.userId}\n"
        if member.roleIds: msg += "  角色：" + ", ".join(member.roleIds[:3]) + "\n"
    msg += page_footer(view, "gmembers", group_id, contains, options)
    await send_long_message(gmembers_cmd, msg)


# ── ginvite ──

ginvite_cmd = on_command("ginvite", priority=5, block=True)


@ginvite_cmd.handle()
async def handle_ginvite(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    ginvite_cmd = ProtectedMatcher(globals()["ginvite_cmd"], bot, event, "ginvite")
    group_id, text = await select_target(bot, event, ginvite_cmd, "ginvite", args.extract_plain_text().strip())
    ginvite_cmd.target = group_id
    parts = text.split()

    
    if len(parts) < 1:
        await ginvite_cmd.finish(format_error(
            "参数不足",
            "用法: #ginvite <用户ID>",
        ))

    user_id = parts[0]

    await require_auth(ginvite_cmd)

    await ginvite_cmd.send(f"正在邀请 {user_id} 加入群组...")

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "ginvite", group_id,
        client.invite_user_to_group,
        group_id,
        user_id,
        _endpoint="invite_user",
    )

    if success:
        await ginvite_cmd.finish(format_success(f"已向 {user_id} 发出群组邀请"))
    else:
        await ginvite_cmd.finish(format_error(error or "邀请失败"))


# ── gkick ──

gkick_cmd = on_command("gkick", priority=5, block=True)


@gkick_cmd.handle()
async def handle_gkick_pre(bot: Bot, event: MessageEvent, state: T_State,
                           args: Message = CommandArg()):
    gkick_cmd = ProtectedMatcher(globals()["gkick_cmd"], bot, event, "gkick")
    group_id, text = await select_target(bot, event, gkick_cmd, "gkick", args.extract_plain_text().strip())
    gkick_cmd.target = group_id
    parts = text.split()

    
    if len(parts) < 1:
        await gkick_cmd.finish(format_error(
            "参数不足",
            "用法: #gkick <用户ID>",
        ))

    state["group_id"] = group_id
    state["user_id"] = parts[0]
    state["confirmation_proof"] = prepare_confirmation(bot, event, "gkick", group_id, "kick_user_from_group", group_id, state["user_id"])
    await gkick_cmd.send(f"目标 VRChat 群：{group_id}")


@gkick_cmd.got("confirm", prompt="⚠️ 确认将此用户踢出选定群组？回复 'yes' 确认，其他任意键取消")
async def handle_gkick_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                confirm: str = ArgPlainText()):
    gkick_cmd = ProtectedMatcher(globals()["gkick_cmd"], bot, event, "gkick")
    gkick_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await gkick_cmd.finish("操作已取消")

    allowed, error_msg = await authorize(bot, event, "gkick", expected_group_id=state["group_id"])
    if not allowed:
        await gkick_cmd.finish(error_msg)

    await require_auth(gkick_cmd)

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "gkick", state["group_id"],
        client.kick_user_from_group,
        state["group_id"],
        state["user_id"],
        _confirmation=state.get("confirmation_proof"),
    )

    if success:
        await gkick_cmd.finish(format_success(f"已将 {state['user_id']} 踢出群组"))
    else:
        await gkick_cmd.finish(format_error(error or "操作失败"))


# ── gban ──

gban_cmd = on_command("gban", priority=5, block=True)


@gban_cmd.handle()
async def handle_gban_pre(bot: Bot, event: MessageEvent, state: T_State,
                          args: Message = CommandArg()):
    gban_cmd = ProtectedMatcher(globals()["gban_cmd"], bot, event, "gban")
    group_id, text = await select_target(bot, event, gban_cmd, "gban", args.extract_plain_text().strip())
    gban_cmd.target = group_id
    parts = text.split()

    
    if len(parts) < 1:
        await gban_cmd.finish(format_error(
            "参数不足",
            "用法: #gban <用户ID>",
        ))

    state["group_id"] = group_id
    state["user_id"] = parts[0]
    state["confirmation_proof"] = prepare_confirmation(bot, event, "gban", group_id, "ban_user_from_group", group_id, state["user_id"])
    await gban_cmd.send(f"目标 VRChat 群：{group_id}")


@gban_cmd.got("confirm", prompt="⚠️ 确认在选定群组封禁此用户？回复 'yes' 确认，其他任意键取消")
async def handle_gban_confirm(bot: Bot, event: MessageEvent, state: T_State,
                               confirm: str = ArgPlainText()):
    gban_cmd = ProtectedMatcher(globals()["gban_cmd"], bot, event, "gban")
    gban_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await gban_cmd.finish("操作已取消")

    allowed, error_msg = await authorize(bot, event, "gban", expected_group_id=state["group_id"])
    if not allowed:
        await gban_cmd.finish(error_msg)

    await require_auth(gban_cmd)

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "gban", state["group_id"],
        client.ban_user_from_group,
        state["group_id"],
        state["user_id"],
        _confirmation=state.get("confirmation_proof"),
    )

    if success:
        await gban_cmd.finish(format_success(f"已将 {state['user_id']} 封禁"))
    else:
        await gban_cmd.finish(format_error(error or "操作失败"))


# ── gunban ──

gunban_cmd = on_command("gunban", priority=5, block=True)


@gunban_cmd.handle()
async def handle_gunban(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    gunban_cmd = ProtectedMatcher(globals()["gunban_cmd"], bot, event, "gunban")
    group_id, text = await select_target(bot, event, gunban_cmd, "gunban", args.extract_plain_text().strip())
    gunban_cmd.target = group_id
    parts = text.split()

    
    if len(parts) < 1:
        await gunban_cmd.finish(format_error(
            "参数不足",
            "用法: #gunban <用户ID>",
        ))

    user_id = parts[0]

    await require_auth(gunban_cmd)

    await gunban_cmd.send(f"正在解封 {user_id}...")

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "gunban", group_id,
        client.unban_user_from_group,
        group_id,
        user_id,
        _endpoint="unban_user",
    )

    if success:
        await gunban_cmd.finish(format_success(f"已解封 {user_id}"))
    else:
        await gunban_cmd.finish(format_error(error or "操作失败"))


# ── grequests ──

grequests_cmd = on_command("grequests", priority=5, block=True)


@grequests_cmd.handle()
async def handle_grequests(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    grequests_cmd = ProtectedMatcher(globals()["grequests_cmd"], bot, event, "grequests")
    group_id, text = await select_target(bot, event, grequests_cmd, "grequests", args.extract_plain_text().strip())
    grequests_cmd.target = group_id


    try:
        page, contains, options = parse_page_options(text, requests=True)
    except ValueError as error:
        await grequests_cmd.finish(str(error))
        return
    await require_auth(grequests_cmd)
    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "grequests", group_id,
        client.get_group_join_requests, group_id, n=20, offset=(page-1)*20, **options)
    if not success:
        await grequests_cmd.finish(format_error(error or "获取申请失败"))
        return
    view = page_view(data, page, 20, contains=contains, scope="远端申请当前页")
    msg = f"入群申请，第{page}页\n" + "\n".join(f"• {item.userId}" for item in view.items)
    msg += page_footer(view, "grequests", group_id, contains, options)
    await send_long_message(grequests_cmd, msg)


# ── gaccept ──

gaccept_cmd = on_command("gaccept", priority=5, block=True)


@gaccept_cmd.handle()
async def handle_gaccept(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    gaccept_cmd = ProtectedMatcher(globals()["gaccept_cmd"], bot, event, "gaccept")
    group_id, text = await select_target(bot, event, gaccept_cmd, "gaccept", args.extract_plain_text().strip())
    gaccept_cmd.target = group_id
    parts = text.split()

    
    if len(parts) < 1:
        await gaccept_cmd.finish(format_error(
            "参数不足",
            "用法: #gaccept <用户ID>",
        ))

    user_id = parts[0]

    await require_auth(gaccept_cmd)

    await gaccept_cmd.send(f"正在批准 {user_id} 的入群申请...")

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "gaccept", group_id,
        client.respond_join_request,
        group_id,
        user_id,
        "accept",
        _endpoint="accept_join_request",
    )

    if success:
        await gaccept_cmd.finish(format_success(f"已批准 {user_id} 加入群组"))
    else:
        await gaccept_cmd.finish(format_error(error or "操作失败"))


# ── greject ──

greject_cmd = on_command("greject", priority=5, block=True)


@greject_cmd.handle()
async def handle_greject(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    greject_cmd = ProtectedMatcher(globals()["greject_cmd"], bot, event, "greject")
    group_id, text = await select_target(bot, event, greject_cmd, "greject", args.extract_plain_text().strip())
    greject_cmd.target = group_id
    parts = text.split()

    
    if len(parts) < 1:
        await greject_cmd.finish(format_error(
            "参数不足",
            "用法: #greject <用户ID>",
        ))

    user_id = parts[0]

    await require_auth(greject_cmd)

    await greject_cmd.send(f"正在拒绝 {user_id} 的入群申请...")

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "greject", group_id,
        client.respond_join_request,
        group_id,
        user_id,
        "reject",
        _endpoint="reject_join_request",
    )

    if success:
        await greject_cmd.finish(format_success(f"已拒绝 {user_id} 的入群申请"))
    else:
        await greject_cmd.finish(format_error(error or "操作失败"))


# ── gannounce ──

gannounce_cmd = on_command("gannounce", priority=5, block=True)


@gannounce_cmd.handle()
async def handle_gannounce_pre(bot: Bot, event: MessageEvent, state: T_State,
                               args: Message = CommandArg()):
    gannounce_cmd = ProtectedMatcher(globals()["gannounce_cmd"], bot, event, "gannounce")
    group_id, text = await select_target(bot, event, gannounce_cmd, "gannounce", args.extract_plain_text().strip())
    gannounce_cmd.target = group_id
    lines = text.split("\n", 1)


    title = lines[0].strip()
    content = lines[1].strip() if len(lines) > 1 else ""

    if not title:
        await gannounce_cmd.finish(format_error("请提供公告标题"))

    state["group_id"] = group_id
    state["title"] = title
    state["content"] = content
    await gannounce_cmd.send(f"⚠️ 此旧公告接口会替换当前公告，不是新增帖子。确认发布？\n目标群: {group_id}\n标题: {title}\n内容: {content}\n\n回复 'yes' 确认，其他任意键取消")


@gannounce_cmd.got("confirm")
async def handle_gannounce_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                   confirm: str = ArgPlainText()):
    gannounce_cmd = ProtectedMatcher(globals()["gannounce_cmd"], bot, event, "gannounce")
    gannounce_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await gannounce_cmd.finish("操作已取消")

    allowed, error_msg = await authorize(bot, event, "gannounce", expected_group_id=state["group_id"])
    if not allowed:
        await gannounce_cmd.finish(error_msg)

    await require_auth(gannounce_cmd)

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "gannounce", state["group_id"],
        client.create_group_announcement,
        state["group_id"],
        state["title"],
        state["content"],
        _endpoint="create_announcement",
    )

    if success:
        await gannounce_cmd.finish(format_success("公告已发布"))
    else:
        await gannounce_cmd.finish(format_error(error or "发布公告失败"))


# ── gdelannounce ──

gdelannounce_cmd = on_command("gdelannounce", priority=5, block=True)


@gdelannounce_cmd.handle()
async def handle_gdelannounce_pre(bot: Bot, event: MessageEvent, state: T_State,
                                  args: Message = CommandArg()):
    gdelannounce_cmd = ProtectedMatcher(globals()["gdelannounce_cmd"], bot, event, "gdelannounce")
    group_id, text = await select_target(bot, event, gdelannounce_cmd, "gdelannounce", args.extract_plain_text().strip())
    gdelannounce_cmd.target = group_id
    parts = text.split()

    
    if len(parts) < 1:
        await gdelannounce_cmd.finish(format_error(
            "参数不足",
            "用法: #gdelannounce <公告ID>",
        ))

    state["group_id"] = group_id
    state["announcement_id"] = parts[0]
    await gdelannounce_cmd.send(f"目标 VRChat 群：{group_id}")


@gdelannounce_cmd.got("confirm",
                      prompt="⚠️ 确认删除此公告？回复 'yes' 确认，其他任意键取消")
async def handle_gdelannounce_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                      confirm: str = ArgPlainText()):
    gdelannounce_cmd = ProtectedMatcher(globals()["gdelannounce_cmd"], bot, event, "gdelannounce")
    gdelannounce_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await gdelannounce_cmd.finish("操作已取消")

    allowed, error_msg = await authorize(bot, event, "gdelannounce", expected_group_id=state["group_id"])
    if not allowed:
        await gdelannounce_cmd.finish(error_msg)

    await require_auth(gdelannounce_cmd)

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "gdelannounce", state["group_id"],
        client.delete_group_announcement,
        state["group_id"],
        state["announcement_id"],
        _endpoint="delete_announcement",
    )

    if success:
        await gdelannounce_cmd.finish(format_success("公告已删除"))
    else:
        await gdelannounce_cmd.finish(format_error(error or "删除公告失败"))


# ── gaudit ──

gaudit_cmd = on_command("gaudit", priority=5, block=True)


@gaudit_cmd.handle()
async def handle_gaudit(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    gaudit_cmd = ProtectedMatcher(globals()["gaudit_cmd"], bot, event, "gaudit")
    group_id, text = await select_target(bot, event, gaudit_cmd, "gaudit", args.extract_plain_text().strip())
    gaudit_cmd.target = group_id


    await gaudit_cmd.send("正在查询审核日志...")

    await require_auth(gaudit_cmd)

    client = get_vrc_client()
    success, data, error = await call_authorized(bot, event, "gaudit", group_id,
        client.get_group_audit_logs,
        group_id,
        n=50,
        _endpoint="get_audit_logs",
    )

    if not success:
        await gaudit_cmd.finish(format_error(error or "获取审核日志失败"))

    logs = data
    if not logs:
        await gaudit_cmd.finish("暂无审核日志")

    msg = "📋 审核日志 (最近50条)\n"
    msg += "=" * 24 + "\n"
    for log_entry in logs[:20]:
        desc = log_entry.description or "无描述"
        created = log_entry.created_at or ""
        msg += f"• {desc}\n"
        if created:
            msg += f"  时间: {created}\n"
        msg += "\n"

    if len(logs) > 20:
        msg += f"... 还有 {len(logs) - 20} 条日志"

    await send_long_message(gaudit_cmd, msg)


# ── iannounce（房内公告） ──

iannounce_cmd = on_command("iannounce", priority=5, block=True)

# 服务端 403 的两种成因，用于把失败原因说清楚，而不是笼统报“失败”。
_INSTANCE_403_HINT = (
    "⚠️ 房内公告未能发送。VRChat 要求调用者本人必须在该实例内，"
    "且目标必须是群实例。\n"
    "请确认 bot 账号已在房内、且该实例由本群创建。"
)


@iannounce_cmd.handle()
async def handle_iannounce(bot: Bot, event: MessageEvent, state: T_State,
                           args: Message = CommandArg()):
    iannounce_cmd = ProtectedMatcher(globals()["iannounce_cmd"], bot, event, "ians")
    group_id, text = await select_target(bot, event, iannounce_cmd, "ians", args.extract_plain_text().strip())
    iannounce_cmd.target = group_id
    parts = text.split(maxsplit=1)
    if len(parts) < 2:
        await iannounce_cmd.finish(format_error(
            "参数不足",
            "用法: #iannounce <worldId:instanceId> <标题>\n<内容>\n"
            "目标实例取自 #instances 输出里的 location 字段",
        ))
    location, body = parts[0], parts[1]
    # 只接受已经拼好的 worldId:instanceId；不猜分隔符位置。
    if ":" not in location:
        await iannounce_cmd.finish(format_error(
            "实例标识格式无效", "需要形如 wrld_xxx:12345~region(jp)"))
    world_id, instance_id = location.split(":", 1)
    if not world_id.startswith("wrld_") or not instance_id:
        await iannounce_cmd.finish(format_error(
            "实例标识格式无效", "需要形如 wrld_xxx:12345~region(jp)"))
    lines = body.split("\n", 1)
    title = lines[0].strip()
    message = lines[1].strip() if len(lines) > 1 else ""
    if not title:
        await iannounce_cmd.finish(format_error("请提供公告标题"))
    if not message:
        # 规范里 message 是必填，但允许与标题同屏，不强制换行。
        message = title
    if len(title) > 8000 or len(message) > 8000:
        await iannounce_cmd.finish(format_error("标题或内容过长"))
    state["world_id"] = world_id
    state["instance_id"] = instance_id
    state["title"] = title
    state["message"] = message
    await iannounce_cmd.send(
        f"目标 VRChat 群：{group_id}\n实例：{location}\n标题：{title}\n内容：{message}"
    )


@iannounce_cmd.got("confirm",
                   prompt="⚠️ 将向该实例内所有在场用户广播此公告。回复 'yes' 确认，其他任意键取消")
async def handle_iannounce_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                   confirm: str = ArgPlainText()):
    iannounce_cmd = ProtectedMatcher(globals()["iannounce_cmd"], bot, event, "ians")
    iannounce_cmd.target = None
    if confirm.strip().lower() != "yes":
        await iannounce_cmd.finish("操作已取消")
    # 房内公告不绑定 grp_ 目标，授权按来源群上下文判定。
    allowed, error_msg = await authorize(bot, event, "ians")
    if not allowed:
        await iannounce_cmd.finish(error_msg)
    await require_auth(iannounce_cmd)
    success, data, error = await call_authorized(bot, event, "ians", None,
        get_vrc_client().create_instance_announcement,
        state["world_id"], state["instance_id"], state["title"], state["message"],
    )
    if success:
        await iannounce_cmd.finish(format_success(
            f"房内公告已提交：{state['title']}\n"
            f"实例：{state['world_id']}:{state['instance_id']}"))
    elif error and "403" in str(error):
        await iannounce_cmd.finish(_INSTANCE_403_HINT)
    else:
        await iannounce_cmd.finish(format_error(error or "房内公告未发送"))


# ── 群帖（posts） ──
# 官方规范明确指出 createGroupAnnouncement 会清空原有公告，正统做法是用 posts。
# 群帖的 id 是 notificationId（not_ 前缀），与群公告不是同一套标识。

gposts_cmd = on_command("gposts", priority=5, block=True)


@gposts_cmd.handle()
async def handle_gposts(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    gposts_cmd = ProtectedMatcher(globals()["gposts_cmd"], bot, event, "gposts")
    group_id, text = await select_target(bot, event, gposts_cmd, "gposts", args.extract_plain_text().strip())
    gposts_cmd.target = group_id
    try:
        page, contains, options = parse_page_options(text)
    except ValueError as error:
        await gposts_cmd.finish(str(error))
        return
    public_only = None
    if "public_only=" in text:
        public_only = "public_only=true" in text
        options["public_only"] = public_only
    await require_auth(gposts_cmd)
    success, data, error = await call_authorized(bot, event, "gposts", group_id,
        get_vrc_client().get_group_posts, group_id, n=20, offset=(page-1)*20,
        **({"public_only": public_only} if public_only is not None else {}))
    if not success:
        await gposts_cmd.finish(format_error(error or "获取群帖失败"))
        return
    if not data:
        await gposts_cmd.finish("该群当前没有帖子。")
        return
    view = page_view(data, page, 20, contains=contains, scope="远端帖子当前页")
    msg = f"群帖，第{page}页\n"
    for post in view.items:
        visibility = "公开" if post.visibility == "public" else "群内"
        msg += f"• {post.title}（{visibility}）\n  {post.id}\n"
        if post.createdAt:
            msg += f"  {post.createdAt}\n"
    msg += page_footer(view, "gposts", group_id, contains, options)
    await send_long_message(gposts_cmd, msg)


gpost_cmd = on_command("gpost", priority=5, block=True)


@gpost_cmd.handle()
async def handle_gpost_pre(bot: Bot, event: MessageEvent, state: T_State,
                           args: Message = CommandArg()):
    gpost_cmd = ProtectedMatcher(globals()["gpost_cmd"], bot, event, "gpost")
    group_id, text = await select_target(bot, event, gpost_cmd, "gpost", args.extract_plain_text().strip())
    gpost_cmd.target = group_id
    # 可选修饰：public / notify / role=grol_xxx
    visibility, notify, role_ids, rest = "group", False, [], []
    for token in text.split():
        if token == "public":
            visibility = "public"
        elif token == "notify":
            notify = True
        elif token.startswith("role=") and token[5:]:
            role_ids.append(token[5:])
        else:
            rest.append(token)
    lines = "\n".join(rest).split("\n", 1)
    title = lines[0].strip()
    body = lines[1].strip() if len(lines) > 1 else ""
    if not title:
        await gpost_cmd.finish(format_error(
            "请提供帖子标题",
            "用法: #gpost [群目标] [public] [notify] [role=grol_x] <标题>\n<内容>"))
    if not body:
        await gpost_cmd.finish(format_error("请提供帖子正文（标题后换行）"))
    state.update(group_id=group_id, title=title, text=body,
                 visibility=visibility, notify=notify, role_ids=role_ids)
    state["confirmation_proof"] = prepare_confirmation(
        bot, event, "gpost", group_id, "create_group_post",
        group_id, title, body, visibility, notify, role_ids)
    scope = "全群成员" if visibility == "group" else "公开可见"
    await gpost_cmd.send(
        f"目标 VRChat 群：{group_id}\n可见范围：{scope}\n"
        f"{'发送成员通知' if notify else '不发送通知'}\n标题：{title}\n内容：{body}"
    )


@gpost_cmd.got("confirm",
               prompt="⚠️ 将在群组主页发布此帖子。回复 'yes' 确认，其他任意键取消")
async def handle_gpost_confirm(bot: Bot, event: MessageEvent, state: T_State,
                               confirm: str = ArgPlainText()):
    gpost_cmd = ProtectedMatcher(globals()["gpost_cmd"], bot, event, "gpost")
    gpost_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await gpost_cmd.finish("操作已取消")
    allowed, error_msg = await authorize(bot, event, "gpost", expected_group_id=state["group_id"])
    if not allowed:
        await gpost_cmd.finish(error_msg)
    await require_auth(gpost_cmd)
    success, post, error = await call_authorized(bot, event, "gpost", state["group_id"],
        get_vrc_client().create_group_post,
        state["group_id"], state["title"], state["text"], state["visibility"],
        state["notify"], state["role_ids"],
        _confirmation=state.get("confirmation_proof"))
    if success and post:
        await gpost_cmd.finish(format_success(f"帖子已发布：{post.title}\n{post.id}"))
    else:
        await gpost_cmd.finish(format_error(error or "发帖失败"))


geditpost_cmd = on_command("geditpost", priority=5, block=True)


@geditpost_cmd.handle()
async def handle_geditpost_pre(bot: Bot, event: MessageEvent, state: T_State,
                               args: Message = CommandArg()):
    geditpost_cmd = ProtectedMatcher(globals()["geditpost_cmd"], bot, event, "gpost_edit")
    group_id, text = await select_target(bot, event, geditpost_cmd, "gpost_edit", args.extract_plain_text().strip())
    geditpost_cmd.target = group_id
    parts = text.split(maxsplit=1)
    if len(parts) < 2:
        await geditpost_cmd.finish(format_error(
            "参数不足", "用法: #geditpost [群目标] <帖子ID> <标题>\n<内容>"))
    post_id, rest = parts[0], parts[1]
    if not post_id.startswith("not_"):
        await geditpost_cmd.finish(format_error("帖子 ID 格式无效", "应以 not_ 开头，取自 #gposts"))
    lines = rest.split("\n", 1)
    title = lines[0].strip()
    body = lines[1].strip() if len(lines) > 1 else ""
    if not title or not body:
        await geditpost_cmd.finish(format_error("标题与正文都不能为空",
                                                "update 接口要求四个字段齐全，无法只改其一"))
    state.update(group_id=group_id, post_id=post_id, title=title, text=body)
    state["confirmation_proof"] = prepare_confirmation(
        bot, event, "gpost_edit", group_id, "update_group_post",
        group_id, post_id, title, body, "group", False, [])
    await geditpost_cmd.send(
        f"目标 VRChat 群：{group_id}\n帖子：{post_id}\n标题：{title}\n内容：{body}")


@geditpost_cmd.got("confirm",
                   prompt="⚠️ 将覆盖该帖子内容。回复 'yes' 确认，其他任意键取消")
async def handle_geditpost_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                   confirm: str = ArgPlainText()):
    geditpost_cmd = ProtectedMatcher(globals()["geditpost_cmd"], bot, event, "gpost_edit")
    geditpost_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await geditpost_cmd.finish("操作已取消")
    allowed, error_msg = await authorize(bot, event, "gpost_edit", expected_group_id=state["group_id"])
    if not allowed:
        await geditpost_cmd.finish(error_msg)
    await require_auth(geditpost_cmd)
    success, post, error = await call_authorized(bot, event, "gpost_edit", state["group_id"],
        get_vrc_client().update_group_post,
        state["group_id"], state["post_id"], state["title"], state["text"],
        "group", False, [],
        _confirmation=state.get("confirmation_proof"))
    if success and post:
        await geditpost_cmd.finish(format_success(f"帖子已更新：{post.title}"))
    else:
        await geditpost_cmd.finish(format_error(error or "编辑失败"))


gdelpost_cmd = on_command("gdelpost", priority=5, block=True)


@gdelpost_cmd.handle()
async def handle_gdelpost_pre(bot: Bot, event: MessageEvent, state: T_State,
                              args: Message = CommandArg()):
    gdelpost_cmd = ProtectedMatcher(globals()["gdelpost_cmd"], bot, event, "gpost_del")
    group_id, text = await select_target(bot, event, gdelpost_cmd, "gpost_del", args.extract_plain_text().strip())
    gdelpost_cmd.target = group_id
    post_id = text.strip()
    if not post_id.startswith("not_"):
        await gdelpost_cmd.finish(format_error("帖子 ID 格式无效", "应以 not_ 开头，取自 #gposts"))
    state.update(group_id=group_id, post_id=post_id)
    state["confirmation_proof"] = prepare_confirmation(
        bot, event, "gpost_del", group_id, "delete_group_post", group_id, post_id)
    await gdelpost_cmd.send(f"目标 VRChat 群：{group_id}\n将删除帖子：{post_id}")


@gdelpost_cmd.got("confirm",
                  prompt="⚠️ 删除不可恢复。回复 'yes' 确认，其他任意键取消")
async def handle_gdelpost_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                  confirm: str = ArgPlainText()):
    gdelpost_cmd = ProtectedMatcher(globals()["gdelpost_cmd"], bot, event, "gpost_del")
    gdelpost_cmd.target = state["group_id"]
    if confirm.strip().lower() != "yes":
        await gdelpost_cmd.finish("操作已取消")
    allowed, error_msg = await authorize(bot, event, "gpost_del", expected_group_id=state["group_id"])
    if not allowed:
        await gdelpost_cmd.finish(error_msg)
    await require_auth(gdelpost_cmd)
    success, data, error = await call_authorized(bot, event, "gpost_del", state["group_id"],
        get_vrc_client().delete_group_post,
        state["group_id"], state["post_id"],
        _confirmation=state.get("confirmation_proof"))
    if success:
        await gdelpost_cmd.finish(format_success(f"帖子已删除：{state['post_id']}"))
    else:
        await gdelpost_cmd.finish(format_error(error or "删除失败"))
