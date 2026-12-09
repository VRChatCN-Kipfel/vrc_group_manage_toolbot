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
from ..services.help_view import CommandHelp, Subcommand, render_help, collect_allowed
from ..services.global_config import global_config
from ..services.event_time import parse_local_time, describe_span, TimeParseError


async def render_command_help(spec, bot, event, target=None):
    """按当前模式渲染命令帮助。

    普通模式原样展示；严格模式先逐个子命令查权限，只保留有权限的行。
    查询异常一律按无权限处理（失败即收紧），不因服务故障暴露全量能力。
    """
    if not global_config.is_strict_help:
        return render_help(spec, None)

    async def checker(action):
        allowed, _ = await authorize(bot, event, action,
                                     target_group_id=target, expected_group_id=target)
        return allowed is True

    allowed = await collect_allowed(checker, spec.all_actions())
    return render_help(spec, allowed)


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


# ── gbans / ginvites（名单类，语义与 gmembers 一致）──

gbans_cmd = on_command("gbans", priority=5, block=True)
ginvites_cmd = on_command("ginvites", priority=5, block=True)


def _member_line(member):
    """成员的显示行：显示名优先，缺失时回退 userId。

    显示名只存在于列表接口的 user.displayName；单查用户时为 null。
    不伪造，取不到就只给 ID。
    """
    name = member.display_name
    if name and name != member.userId:
        return f"• {name}（{member.userId}）"
    return f"• {member.userId}"


async def _render_member_list(bot, event, matcher, command, action, fetch,
                              title, scope, raw_text):
    """名单类命令的公共实现：分页 + 当前页 contains。

    只读，无副作用；调用方各自决定 action 以便独立鉴权。
    """
    group_id, text = await select_target(
        bot, event, matcher, action, raw_text.strip())
    matcher.target = group_id
    try:
        page, contains, options = parse_page_options(text)
    except ValueError as error:
        await matcher.finish(str(error))
    await require_auth(matcher)
    success, data, error = await call_authorized(bot, event, action, group_id,
        fetch, group_id, n=20, offset=(page - 1) * 20, **options)
    if not success:
        await matcher.finish(format_error(error or f"获取{title}失败"))
    view = page_view(data, page, 20, contains=contains, scope=scope)
    msg = f"{title}，第{page}页\n"
    if view.items:
        for member in view.items:
            msg += _member_line(member) + "\n"
    else:
        msg += "（没有记录）\n"
    msg += page_footer(view, command, group_id, contains, options)
    await send_long_message(matcher, msg)


@gbans_cmd.handle()
async def handle_gbans(bot: Bot, event: MessageEvent, state: T_State,
                       args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["gbans_cmd"], bot, event, "gbans")
    await _render_member_list(bot, event, matcher, "gbans", "gbans",
                              get_vrc_client().get_group_bans,
                              "群封禁名单", "远端封禁列表当前页",
                              args.extract_plain_text())


@ginvites_cmd.handle()
async def handle_ginvites(bot: Bot, event: MessageEvent, state: T_State,
                          args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["ginvites_cmd"], bot, event, "ginvites")
    await _render_member_list(bot, event, matcher, "ginvites", "ginvites",
                              get_vrc_client().get_group_invites,
                              "已发出的邀请（未被接受）", "远端邀请列表当前页",
                              args.extract_plain_text())


# ── gsearch ──

gsearch_cmd = on_command("gsearch", priority=5, block=True)


@gsearch_cmd.handle()
async def handle_gsearch(bot: Bot, event: MessageEvent, state: T_State,
                         args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["gsearch_cmd"], bot, event, "gsearch")
    group_id, text = await select_target(bot, event, matcher, "gsearch",
                                         args.extract_plain_text().strip())
    matcher.target = group_id
    keyword = text.strip()
    if not 1 <= len(keyword) <= 100:
        await matcher.finish(format_error(
            "请提供 1–100 字符的关键词", "用法：#gsearch [群目标] <关键词>"))
    await require_auth(matcher)
    success, data, error = await call_authorized(bot, event, "gsearch", group_id,
        get_vrc_client().search_group_members, group_id, keyword)
    if not success:
        await matcher.finish(format_error(error or "搜索成员失败"))
    # 该接口不提供 offset：只能在单次响应内本地分页。
    view = page_view(data, 1, 20, scope="单次响应本地分页；接口不提供 offset")
    msg = f"群 {group_id} 中匹配「{keyword}」的成员（本次{len(data or [])}条）\n"
    if view.items:
        for member in view.items:
            msg += _member_line(member) + "\n"
    else:
        msg += "（没有匹配的成员）\n"
    if len(data or []) > 20:
        msg += (f"\n单次响应共 {len(data)} 条，仅显示前 {len(view.items)} 条。"
                "该接口不支持翻页，请缩小关键词。")
    await send_long_message(matcher, msg)


# ── guninvite ──

guninvite_cmd = on_command("guninvite", priority=5, block=True)


@guninvite_cmd.handle()
async def handle_guninvite(bot: Bot, event: MessageEvent, state: T_State,
                           args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["guninvite_cmd"], bot, event, "guninvite")
    group_id, text = await select_target(bot, event, matcher, "guninvite",
                                         args.extract_plain_text().strip())
    matcher.target = group_id
    parts = text.split()
    if not parts:
        await matcher.finish(format_error(
            "请提供用户 ID", "用法：#guninvite [群目标] <用户ID>"))
    user_id = parts[0]
    if not user_id.startswith("usr_"):
        await matcher.finish(format_error(
            "用户 ID 应以 usr_ 开头", "取自 #ginvites 列表"))
    state.update(group_id=group_id, user_id=user_id)
    state["confirmation_proof"] = prepare_confirmation(
        bot, event, "guninvite", group_id, "revoke_group_invite", group_id, user_id)
    await matcher.send(
        f"目标 VRChat 群：{group_id}\n将撤回发给该用户的入群邀请：{user_id}\n"
        "撤回后需重新邀请，确认请回复 yes")


@guninvite_cmd.got("confirm")
async def handle_guninvite_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                   confirm: str = ArgPlainText()):
    matcher = ProtectedMatcher(globals()["guninvite_cmd"], bot, event, "guninvite",
                               state.get("group_id"))
    if confirm.strip().lower() != "yes":
        await matcher.finish("已取消")
    await require_auth(matcher)
    success, _, error = await call_authorized(bot, event, "guninvite",
        state["group_id"], get_vrc_client().revoke_group_invite,
        state["group_id"], state["user_id"],
        _confirmation=state.get("confirmation_proof"))
    if not success:
        await matcher.finish(format_error(error or "撤回邀请失败"))
    await matcher.finish(format_success(f"已撤回发给 {state['user_id']} 的入群邀请"))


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


# ── gannounce（群公告） ──
# 群公告天然只有一条，所以不需要按 ID 选择：list 看当前这条，set 替换，del 清空。
# 每个子命令独立鉴权（list→read，set→create，del→delete），不做跨消息的选中态。

gannounce_cmd = on_command("gannounce", priority=5, block=True)

GANNOUNCE_HELP = CommandHelp(
    name="gannounce",
    subcommands=(
        Subcommand("list", "gannounce_read", "list", "查看当前公告"),
        Subcommand("set", "gannounce", "set <标题>\\n<正文>", "发布或替换当前公告"),
        Subcommand("del", "gdelannounce", "del", "删除当前公告"),
    ),
    note="说明：该接口只有一个公告位，set 会整体替换，不是新增。多条内容请用 #gposts。",
)


@gannounce_cmd.handle()
async def handle_gannounce(bot: Bot, event: MessageEvent, state: T_State,
                           args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["gannounce_cmd"], bot, event, "gannounce")
    text = args.extract_plain_text().strip()
    selector, remainder = split_target(text)
    head = remainder.split(maxsplit=1)
    sub = head[0].lower() if head else ""
    tail = head[1] if len(head) > 1 else ""

    # 没有子命令就只给用法，不做任何动作。
    # 曾经把“无子命令但写了内容”当作 set，结果拼错一个词就会弹出替换确认。
    if not sub:
        await matcher.finish(await render_command_help(GANNOUNCE_HELP, bot, event, selector or None))
    if sub not in {s.name for s in GANNOUNCE_HELP.subcommands}:
        await matcher.finish(format_error(
            f"未知子命令：{sub}",
            await render_command_help(GANNOUNCE_HELP, bot, event, selector or None)))

    if sub == "list":
        group_id, _ = await select_target(bot, event, matcher, "gannounce_read", selector or "")
        matcher.target = group_id
        success, ann, error = await call_authorized(bot, event, "gannounce_read", group_id,
            get_vrc_client().get_group_announcement, group_id)
        if not success or ann is None:
            await matcher.finish(format_error(error or "读取公告失败"))
        lines = [f"群 {group_id} 当前公告"]
        if getattr(ann, "is_empty", True):
            lines.append("（没有公告）")
        else:
            lines.append(f"标题：{ann.title or '（空）'}")
            if ann.text and ann.text != ann.title:
                lines.append(f"正文：{ann.text}")
            if ann.updatedAt:
                lines.append(f"更新：{ann.updatedAt}")
        lines += ["", "替换：#gannounce set <标题>\\n<正文>", "删除：#gannounce del"]
        await send_long_message(matcher, "\n".join(lines))
        return

    group_id, rest = await select_target(bot, event, matcher,
        "gannounce" if sub == "set" else "gdelannounce",
        ((selector + " ") if selector else "") + tail)
    matcher.target = group_id
    state["group_id"] = group_id
    state["sub"] = sub

    if sub == "set":
        parts = rest.split("\n", 1)
        title = parts[0].strip()
        content = parts[1].strip() if len(parts) > 1 else ""
        if not title:
            await matcher.finish(format_error(
                "请提供公告标题",
                await render_command_help(GANNOUNCE_HELP, bot, event, group_id)))
        if not content:
            content = title
        state["title"] = title
        state["content"] = content
        await matcher.send(
            f"⚠️ 该接口只有一个公告位，此操作会**替换**当前公告。\n"
            f"目标群: {group_id}\n标题: {title}\n内容: {content}\n\n"
            "回复 'yes' 确认，其他任意键取消")
        return

    # del：先读出来展示，让用户确认删的是哪一条。
    success, ann, error = await call_authorized(bot, event, "gannounce_read", group_id,
        get_vrc_client().get_group_announcement, group_id)
    if not success or ann is None:
        await matcher.finish(format_error(error or "读取公告失败"))
    if getattr(ann, "is_empty", True):
        await matcher.finish(f"群 {group_id} 当前没有公告，无需删除。")
    preview = [f"目标 VRChat 群：{group_id}", "将要删除的当前公告：",
               f"标题：{ann.title or '（空）'}"]
    if ann.text and ann.text != ann.title:
        preview.append(f"正文：{ann.text}")
    await matcher.send("\n".join(preview))


@gannounce_cmd.got("confirm")
async def handle_gannounce_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                   confirm: str = ArgPlainText()):
    sub = state.get("sub")
    action = {"set": "gannounce", "del": "gdelannounce"}.get(sub)
    matcher = ProtectedMatcher(globals()["gannounce_cmd"], bot, event, action or "gannounce_read")
    matcher.target = state.get("group_id")
    if confirm.strip().lower() != "yes":
        await matcher.finish("操作已取消")
    if action is None:
        await matcher.finish("操作已失效，请重新发起")

    allowed, error_msg = await authorize(bot, event, action,
                                         expected_group_id=state["group_id"])
    if not allowed:
        await matcher.finish(error_msg)
    await require_auth(matcher)
    client = get_vrc_client()

    if sub == "set":
        success, _, error = await call_authorized(bot, event, action, state["group_id"],
            client.create_group_announcement,
            state["group_id"], state["title"], state["content"])
        msg = format_success("公告已替换") if success else format_error(error or "发布公告失败")
    else:
        success, _, error = await call_authorized(bot, event, action, state["group_id"],
            client.delete_group_announcement, state["group_id"])
        msg = format_success("公告已删除") if success else format_error(error or "删除公告失败")
    await matcher.finish(msg)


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

_IANNOUNCE_USAGE = (
    "用法: #iannounce [群目标] <实例标识> <内容>\n"
    "  实例标识取自 #instances 输出里的「实例 ...」一行，形如\n"
    "  wrld_xxx:12345~region(jp)\n"
    "  内容整段作为公告，首行即标题；需要正文换行时直接换行继续写。"
)


@iannounce_cmd.handle()
async def handle_iannounce(bot: Bot, event: MessageEvent, state: T_State,
                           args: Message = CommandArg()):
    iannounce_cmd = ProtectedMatcher(globals()["iannounce_cmd"], bot, event, "ians")
    group_id, text = await select_target(bot, event, iannounce_cmd, "ians", args.extract_plain_text().strip())
    iannounce_cmd.target = group_id
    parts = text.split(maxsplit=1)
    if len(parts) < 2:
        await iannounce_cmd.finish(format_error("参数不足", _IANNOUNCE_USAGE))
    location, body = parts[0], parts[1]
    # 只接受已经拼好的 worldId:instanceId；不猜分隔符位置。
    if ":" not in location:
        await iannounce_cmd.finish(format_error("实例标识格式无效", _IANNOUNCE_USAGE))
    world_id, instance_id = location.split(":", 1)
    if not world_id.startswith("wrld_") or not instance_id:
        await iannounce_cmd.finish(format_error("实例标识格式无效", _IANNOUNCE_USAGE))
    lines = body.split("\n", 1)
    title = lines[0].strip()
    # 规范的 message 是必填；未写正文时与标题同文，不必强迫用户抄两遍。
    message = lines[1].strip() if len(lines) > 1 else ""
    if not title:
        await iannounce_cmd.finish(format_error("公告内容为空", _IANNOUNCE_USAGE))
    if not message:
        message = title
    if len(title) > 8000 or len(message) > 8000:
        await iannounce_cmd.finish(format_error("公告内容过长"))
    state["world_id"] = world_id
    state["instance_id"] = instance_id
    state["title"] = title
    state["message"] = message
    preview = f"目标 VRChat 群：{group_id}\n实例：{location}\n标题：{title}"
    if message != title:
        preview += f"\n内容：{message}"
    await iannounce_cmd.send(preview)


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


# ── gposts（群帖） ──
# 官方规范明确指出 createGroupAnnouncement 会清空原有公告，正统做法是用 posts。
# 群帖有多条，所以按 not_ 前缀的通知 ID 定位；每个子命令独立鉴权。

gposts_cmd = on_command("gposts", priority=5, block=True)

# 子命令、权限节点、帮助行绑在一处，避免三者各写一遍后漂移。
GPOSTS_HELP = CommandHelp(
    name="gposts",
    subcommands=(
        Subcommand("list", "gposts", "list [页] [public_only=true] [contains=...]",
                   "列出群帖（ID/标题/摘要/长度/时间）"),
        Subcommand("show", "gposts", "show <帖子ID>", "查看单帖全文"),
        Subcommand("add", "gpost", "add [public] [notify] [role=grol_x] <标题>\\n<正文>",
                   "发布群帖"),
        Subcommand("edit", "gpost_edit", "edit <帖子ID> [public] [notify] [role=] <标题>\\n<正文>",
                   "整篇覆盖"),
        Subcommand("del", "gpost_del", "del <帖子ID>", "删除群帖"),
    ),
    note=("说明：帖子 ID 可用开头几位（至少 4 位，如 show 3fa1），"
          "唯一命中才执行；有歧义会列出候选让你补全。"
          "edit 要求标题与正文都给全（接口 schema 如此），无法只改其一。"),
)

# 列表里每条正文最多铺这么多字，避免长帖把聊天刷屏。
POST_SUMMARY_CHARS = 60

_POST_LIST_FETCH = 20

# 前缀匹配至少要这么多位（不含 not_ 前缀），否则太容易撞车。
MIN_ID_PREFIX = 4


class IdMatchError(ValueError):
    """前缀解析失败：既可能没命中，也可能一次命中多条。"""

    def __init__(self, message, candidates=()):
        self.candidates = tuple(candidates)
        super().__init__(message)


def _resolve_id_prefix(candidates, text, prefix, label):
    """把用户输入的 ID 或 ID 前缀解析成唯一 ID。

    只接受“唯一命中”：命中多条时拒绝并列出候选，绝不取第一个。写操作（edit/del）
    尤其不能靠猜，否则就是删错东西。
    """
    token = (text or "").strip()
    if not token:
        raise IdMatchError(f"请提供{label} ID，或它的开头几位")
    ids = [c for c in candidates if isinstance(c, str) and c.startswith(prefix)]
    # 1) 完整 ID 直接命中
    if token in ids:
        return token
    # 2) 前缀匹配（用户可能省略了前缀，补上再比）
    probe = token if token.startswith(prefix) else prefix + token
    bare = probe[len(prefix):]
    if len(bare) < MIN_ID_PREFIX and probe.startswith(prefix):
        # 完整 ID 已在上面处理；这里只剩过短的前缀。
        raise IdMatchError(
            f"{label} ID 前缀至少 {MIN_ID_PREFIX} 位（不含 {prefix}）",
            [i for i in ids if i.startswith(probe)])
    hits = [i for i in ids if i.startswith(probe)]
    if not hits:
        raise IdMatchError(f"没有匹配 {probe} 的{label}")
    if len(hits) > 1:
        raise IdMatchError(
            f"{probe} 匹配到 {len(hits)} 个{label}，请再输入几位",
            sorted(hits))
    return hits[0]


def _post_scope(visibility):
    return "公开可见" if visibility == "public" else "仅群内"


def _one_line(text, limit=POST_SUMMARY_CHARS):
    """压成单行摘要；换行会破坏列表排版，先折叠成空格。"""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _post_detail(post, group_id):
    """单帖全文。列表只给摘要，正文靠 show 看。"""
    lines = [f"群 {group_id} 的帖子",
             f"ID：{post.id}",
             f"标题：{post.title or '（空）'}",
             f"可见范围：{_post_scope(post.visibility)}"]
    if post.roleIds:
        lines.append("限定角色：" + ", ".join(post.roleIds))
    if post.authorId:
        lines.append(f"作者：{post.authorId}")
    if post.createdAt:
        lines.append(f"创建：{post.createdAt}")
    if post.updatedAt and post.updatedAt != post.createdAt:
        lines.append(f"更新：{post.updatedAt}")
    if post.imageUrl:
        lines.append(f"配图：{post.imageUrl}")
    lines.append(f"正文（{len(post.text or '')} 字）：")
    lines.append(post.text or "（空）")
    return "\n".join(lines)


async def _scan_posts(bot, event, action, group_id):
    """扫最近若干页帖子，返回 (posts, scanned, error)。

    上限 5 页 × 20 条，避免无界抓取；足够覆盖日常可操作范围。
    """
    client = get_vrc_client()
    offset, collected = 0, []
    for _ in range(5):
        ok, data, err = await call_authorized(bot, event, action, group_id,
            client.get_group_posts, group_id, n=_POST_LIST_FETCH, offset=offset)
        if not ok:
            return [], len(collected), err or "获取群帖失败"
        if not data:
            break
        collected.extend(data)
        if len(data) < _POST_LIST_FETCH:
            break
        offset += _POST_LIST_FETCH
    return collected, len(collected), None


async def _resolve_post(bot, event, action, group_id, token):
    """把 ID 或 ID 前缀解析成 (post, error)。

    没有单帖 GET 端点，只能翻列表。前缀命中多条时返回错误并附候选，
    调用方必须让用户补全，不能自行挑一个——edit/del 尤其不能猜。
    """
    posts, scanned, error = await _scan_posts(bot, event, action, group_id)
    if error:
        return None, error
    try:
        resolved = _resolve_id_prefix([p.id for p in posts], token, "not_", "帖子")
    except IdMatchError as exc:
        message = str(exc)
        if exc.candidates:
            message += "\n候选：\n" + "\n".join(exc.candidates[:10])
        return None, f"{message}（已扫描 {scanned} 条）"
    for post in posts:
        if post.id == resolved:
            return post, None
    return None, f"帖子 {resolved} 已不在列表中"


def _take_post_options(text, *, allow_page):
    """摘出 public / notify / role= / 页码，剩下的是正文。"""
    visibility, notify, role_ids, page, rest = "group", False, [], 1, []
    for token in text.split():
        if token == "public":
            visibility = "public"
        elif token == "notify":
            notify = True
        elif token.startswith("role=") and token[5:]:
            role_ids.append(token[5:])
        elif allow_page and token.isascii() and token.isdecimal():
            page = int(token)
        else:
            rest.append(token)
    return visibility, notify, role_ids, page, " ".join(rest)


@gposts_cmd.handle()
async def handle_gposts(bot: Bot, event: MessageEvent, state: T_State,
                        args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["gposts_cmd"], bot, event, "gposts")
    text = args.extract_plain_text().strip()
    selector, remainder = split_target(text)
    head = remainder.split(maxsplit=1)
    sub = (head[0].lower() if head else "") or "list"
    tail = head[1] if len(head) > 1 else ""
    # 子命令表与帮助共用一份，不再另写字面量集合。
    spec_by_name = {s.name: s for s in GPOSTS_HELP.subcommands}
    if sub not in spec_by_name:
        await matcher.finish(format_error(
            "未知子命令", await render_command_help(GPOSTS_HELP, bot, event)))

    action = spec_by_name[sub].action
    matcher.action = action
    prefix = (selector + " ") if selector else ""

    # ── list ──
    if sub == "list":
        group_id, _ = await select_target(bot, event, matcher, "gposts", selector or "")
        matcher.target = group_id
        try:
            page, contains, options = parse_page_options(tail)
        except ValueError as error:
            await matcher.finish(str(error))
        public_only = None
        if "public_only=" in tail:
            public_only = "public_only=true" in tail
            options["public_only"] = public_only
        success, data, error = await call_authorized(bot, event, "gposts", group_id,
            get_vrc_client().get_group_posts, group_id, n=_POST_LIST_FETCH,
            offset=(page-1)*_POST_LIST_FETCH,
            **({"public_only": public_only} if public_only is not None else {}))
        if not success:
            await matcher.finish(format_error(error or "获取群帖失败"))
        if not data:
            await matcher.finish(f"群 {group_id} 当前没有帖子。\n发布：#gposts add <标题>\\n<正文>")
        view = page_view(data, page, _POST_LIST_FETCH, contains=contains, scope="远端帖子当前页")
        msg = f"群 {group_id} 的帖子，第{page}页\n"
        for post in view.items:
            msg += (f"• {post.title or '（无标题）'}（{_post_scope(post.visibility)}"
                    f"·{len(post.text or '')}字）\n"
                    f"  {post.id}\n")
            summary = _one_line(post.text)
            if summary:
                msg += f"  {summary}\n"
            when = post.updatedAt or post.createdAt
            if when:
                msg += f"  {when}\n"
        msg += page_footer(view, "gposts", group_id, contains, options)
        msg += ("\n看全文：#gposts show <帖子ID>"
                "\n改：#gposts edit <帖子ID> <标题>\\n<正文>"
                "　删：#gposts del <帖子ID>")
        await send_long_message(matcher, msg)
        return

    # ── show ──
    if sub == "show":
        group_id, _ = await select_target(bot, event, matcher, "gposts", selector or "")
        matcher.target = group_id
        post, error = await _resolve_post(bot, event, "gposts", group_id, tail)
        if post is None:
            await matcher.finish(format_error(error or "帖子未找到"))
        await send_long_message(matcher, _post_detail(post, group_id))
        return

    # ── add ──
    if sub == "add":
        visibility, notify, role_ids, _, body = _take_post_options(tail, allow_page=False)
        group_id, _ = await select_target(bot, event, matcher, "gpost", selector or "")
        matcher.target = group_id
        parts = body.split("\n", 1)
        title = parts[0].strip()
        content = parts[1].strip() if len(parts) > 1 else ""
        if not title:
            await matcher.finish(format_error(
                "请提供帖子标题", await render_command_help(GPOSTS_HELP, bot, event, group_id)))
        if not content:
            await matcher.finish(format_error(
                "请提供帖子正文（标题后换行）",
                await render_command_help(GPOSTS_HELP, bot, event, group_id)))
        state.update(group_id=group_id, sub=sub, title=title, text=content,
                     visibility=visibility, notify=notify, role_ids=role_ids)
        state["confirmation_proof"] = prepare_confirmation(
            bot, event, "gpost", group_id, "create_group_post",
            group_id, title, content, visibility, notify, role_ids)
        await matcher.send(
            f"目标 VRChat 群：{group_id}\n可见范围：{_post_scope(visibility)}\n"
            f"{'发送成员通知' if notify else '不发送通知'}\n标题：{title}\n内容：{content}")
        return

    # ── edit / del ──
    parts = tail.split(maxsplit=1)
    if not parts:
        await matcher.finish(format_error(
            "请提供帖子 ID 或它的开头几位",
            await render_command_help(GPOSTS_HELP, bot, event, selector or None)))
    group_id, _ = await select_target(bot, event, matcher, action, selector or "")
    matcher.target = group_id
    # edit/del 是写操作：前缀必须唯一命中，歧义一律拒绝，绝不取第一个。
    target_post, error = await _resolve_post(bot, event, action, group_id, parts[0])
    if target_post is None:
        await matcher.finish(format_error(error or "帖子未找到"))
    post_id = target_post.id
    state.update(group_id=group_id, sub=sub, post_id=post_id)

    if sub == "del":
        state["confirmation_proof"] = prepare_confirmation(
            bot, event, "gpost_del", group_id, "delete_group_post", group_id, post_id)
        await matcher.send(
            f"目标 VRChat 群：{group_id}\n"
            f"将要删除：{target_post.title or '（无标题）'}\n"
            f"ID：{post_id}")
        return

    visibility, notify, role_ids, _, body = _take_post_options(
        parts[1] if len(parts) > 1 else "", allow_page=False)
    lines = body.split("\n", 1)
    title = lines[0].strip()
    content = lines[1].strip() if len(lines) > 1 else ""
    if not title or not content:
        await matcher.finish(format_error(
            "标题与正文都不能为空",
            "update 接口复用创建 schema，四个字段必填，无法只改其一。"))
    state.update(title=title, text=content, visibility=visibility,
                 notify=notify, role_ids=role_ids)
    state["confirmation_proof"] = prepare_confirmation(
        bot, event, "gpost_edit", group_id, "update_group_post",
        group_id, post_id, title, content, visibility, notify, role_ids)
    await matcher.send(
        f"目标 VRChat 群：{group_id}\n"
        f"将覆盖：{target_post.title or '（无标题）'}（{post_id}）\n"
        f"可见范围：{_post_scope(visibility)}\n标题：{title}\n内容：{content}")


@gposts_cmd.got("confirm")
async def handle_gposts_confirm(bot: Bot, event: MessageEvent, state: T_State,
                                confirm: str = ArgPlainText()):
    sub = state.get("sub")
    action = {"add": "gpost", "edit": "gpost_edit", "del": "gpost_del"}.get(sub)
    matcher = ProtectedMatcher(globals()["gposts_cmd"], bot, event, action or "gposts")
    matcher.target = state.get("group_id")
    if confirm.strip().lower() != "yes":
        await matcher.finish("操作已取消")
    if action is None:
        await matcher.finish("操作已失效，请重新发起")

    allowed, error_msg = await authorize(bot, event, action,
                                         expected_group_id=state["group_id"])
    if not allowed:
        await matcher.finish(error_msg)
    await require_auth(matcher)
    client, proof = get_vrc_client(), state.get("confirmation_proof")

    if sub == "add":
        success, post, error = await call_authorized(bot, event, action, state["group_id"],
            client.create_group_post,
            state["group_id"], state["title"], state["text"], state["visibility"],
            state["notify"], state["role_ids"], _confirmation=proof)
        msg = (format_success(f"帖子已发布：{post.title}\n{post.id}")
               if success and post else format_error(error or "发帖失败"))
    elif sub == "edit":
        success, post, error = await call_authorized(bot, event, action, state["group_id"],
            client.update_group_post,
            state["group_id"], state["post_id"], state["title"], state["text"],
            state["visibility"], state["notify"], state["role_ids"], _confirmation=proof)
        msg = (format_success(f"帖子已更新：{post.title}")
               if success and post else format_error(error or "编辑失败"))
    else:
        success, _, error = await call_authorized(bot, event, action, state["group_id"],
            client.delete_group_post,
            state["group_id"], state["post_id"], _confirmation=proof)
        msg = (format_success(f"帖子已删除：{state['post_id']}")
               if success else format_error(error or "删除失败"))
    await matcher.finish(msg)


# ── gcal（群活动） ──
# 活动是真正的集合：有列表端点，也有按 cal_ ID 单查的端点，所以 list + show <id>
# 直接成立，不需要像群帖那样在列表里翻找。

gcal_cmd = on_command("gcal", priority=5, block=True)

GCAL_HELP = CommandHelp(
    name="gcal",
    subcommands=(
        Subcommand("list", "gcal", "list [页] [after=<ISO时间>] [sort=startTime_ascending]",
                   "列出活动"),
        Subcommand("show", "gcal", "show <活动ID>", "查看单场活动详情"),
        Subcommand("add", "gcal_add",
                   "add <开始时间> <结束时间> [public] [notify] <标题>\\n<简介>",
                   "创建活动"),
        Subcommand("edit", "gcal_edit",
                   "edit <活动ID> [public] [notify] <标题>\\n<简介>",
                   "修改活动（时间不变）"),
        Subcommand("del", "gcal_del", "del <活动ID>", "删除活动"),
    ),
    note=("说明：活动 ID 可用开头几位（至少 4 位），唯一命中才执行；"
          "有歧义会列出候选让你补全。\n"
          "时间按宿主本地时区解释，可写 2026-12-25 20:00 或 12-25 20:00。"
          "创建的活动不是草稿，会直接出现在群日历上。"),
)

_GCAL_FETCH = 20


def _cal_when(event):
    """把 ISO 时间压成 MM-DD HH:MM（UTC），不带年份与毫秒。"""
    for key in ("startsAt", "endsAt"):
        raw = getattr(event, key, None)
        if not isinstance(raw, str) or len(raw) < 16:
            continue
        return f"{raw[5:10]} {raw[11:16]}"
    return "时间未定"


def _cal_draft(event):
    return "（草稿）" if event.isDraft else ""


def _cal_detail(event, group_id):
    lines = [f"群 {group_id} 的活动",
             f"ID：{event.id}",
             f"标题：{event.title or '（无标题）'}{_cal_draft(event)}",
             f"时间：{_cal_when(event)} UTC"]
    if event.endsAt and event.startsAt:
        lines.append(f"结束：{event.endsAt[5:16].replace('T', ' ')} UTC")
    if event.category:
        lines.append(f"分类：{event.category}")
    if event.accessType:
        lines.append(f"可见范围：{'公开' if event.accessType == 'public' else '仅群内'}")
    if event.roleIds:
        lines.append("限定角色：" + ", ".join(event.roleIds))
    if event.platforms:
        lines.append("平台：" + ", ".join(event.platforms))
    if event.languages:
        lines.append("语言：" + ", ".join(event.languages))
    if event.tags:
        lines.append("标签：" + " ".join(event.tags))
    if event.interestedUserCount is not None:
        lines.append(f"感兴趣：{event.interestedUserCount} 人")
    if event.linkedInstanceCount:
        lines.append(f"关联实例：{event.linkedInstanceCount} 个")
    if event.imageUrl:
        lines.append(f"配图：{event.imageUrl}")
    if event.description:
        lines.append(f"简介（{len(event.description)} 字）：")
        lines.append(event.description)
    return "\n".join(lines)


@gcal_cmd.handle()
async def handle_gcal(bot: Bot, event: MessageEvent, state: T_State,
                      args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["gcal_cmd"], bot, event, "gcal")
    text = args.extract_plain_text().strip()
    selector, remainder = split_target(text)
    head = remainder.split(maxsplit=1)
    sub = (head[0].lower() if head else "") or "list"
    tail = head[1] if len(head) > 1 else ""
    if sub not in {s.name for s in GCAL_HELP.subcommands}:
        await matcher.finish(format_error(
            "未知子命令",
            await render_command_help(GCAL_HELP, bot, event, selector or None)))

    action = {s.name: s.action for s in GCAL_HELP.subcommands}[sub]
    matcher.action = action

    # ── add / edit / del ──
    if sub in {"add", "edit", "del"}:
        await _handle_gcal_write(bot, event, state, matcher, sub, action,
                                 selector or "", tail)
        return

    if sub == "list":
        group_id, _ = await select_target(bot, event, matcher, "gcal", selector or "")
        matcher.target = group_id
        page, after, sort = 1, None, None
        for token in tail.split():
            if token.isascii() and token.isdecimal():
                page = int(token)
            elif token.startswith("after=") and token[6:]:
                after = token[6:]
            elif token.startswith("sort=") and token[5:]:
                sort = token[5:]
            else:
                await matcher.finish(format_error(
                    f"无法识别的参数：{token}",
                    await render_command_help(GCAL_HELP, bot, event, group_id)))
        if not 1 <= page <= 1000:
            await matcher.finish(format_error("页码超出范围"))
        kwargs = {"n": _GCAL_FETCH, "offset": (page-1)*_GCAL_FETCH}
        if after is not None:
            kwargs["after"] = after
        if sort is not None:
            kwargs["sort"] = sort
        success, data, error = await call_authorized(bot, event, "gcal", group_id,
            get_vrc_client().get_group_calendar_events, group_id, **kwargs)
        if not success:
            await matcher.finish(format_error(error or "获取活动列表失败"))
        if not data:
            await matcher.finish(f"群 {group_id} 当前没有活动。")
        view = page_view(data, page, _GCAL_FETCH, local=True, scope="单次响应本地分页")
        msg = f"群 {group_id} 的活动，第{page}页\n"
        for item in view.items:
            parts = [f"• {item.title or '（无标题）'}{_cal_draft(item)}"]
            parts.append(_cal_when(item))
            if item.category:
                parts.append(item.category)
            msg += " · ".join(parts) + f"\n  {item.id}\n"
            summary = _one_line(item.description)
            if summary:
                msg += f"  {summary}\n"
        msg += "\n看详情：#gcal show <活动ID>"
        await send_long_message(matcher, msg)
        return

    # ── show ──
    group_id, _ = await select_target(bot, event, matcher, "gcal", selector or "")
    matcher.target = group_id
    token = tail.strip().split()[0] if tail.strip() else ""
    detail, error = await _resolve_calendar_event(bot, event, "gcal", group_id, token)
    if detail is None:
        await matcher.finish(format_error(error or "活动未找到"))
    await send_long_message(matcher, _cal_detail(detail, group_id))


def _take_cal_options(text):
    """摘出 public / notify，其余原样返回。"""
    access, notify, rest = "group", False, []
    for token in text.split():
        if token == "public":
            access = "public"
        elif token == "notify":
            notify = True
        else:
            rest.append(token)
    return access, notify, " ".join(rest)


async def _resolve_calendar_event(bot, event, action, group_id, token):
    """活动有单查端点，但仍要先取一页候选做前缀消歧。"""
    success, page_data, error = await call_authorized(bot, event, "gcal", group_id,
        get_vrc_client().get_group_calendar_events, group_id, n=_GCAL_FETCH, offset=0)
    if not success:
        return None, error or "获取活动列表失败"
    try:
        event_id = _resolve_id_prefix([e.id for e in (page_data or [])], token, "cal_", "活动")
    except IdMatchError as exc:
        message = str(exc)
        if exc.candidates:
            message += "\n候选：\n" + "\n".join(exc.candidates[:10])
        return None, message
    success, detail, error = await call_authorized(bot, event, action, group_id,
        get_vrc_client().get_group_calendar_event, group_id, event_id)
    if not success or detail is None:
        return None, error or f"活动 {event_id} 未找到"
    return detail, None


async def _handle_gcal_write(bot, event, state, matcher, sub, action, selector, tail):
    """add / edit / del 的准备阶段：解析参数并给出预览，等 yes 再提交。"""
    group_id, _ = await select_target(bot, event, matcher, action, selector)
    matcher.target = group_id
    help_text = await render_command_help(GCAL_HELP, bot, event, group_id)

    # ── del ──
    if sub == "del":
        token = tail.strip().split()[0] if tail.strip() else ""
        detail, error = await _resolve_calendar_event(bot, event, action, group_id, token)
        if detail is None:
            await matcher.finish(format_error(error or "活动未找到"))
        state.update(group_id=group_id, sub=sub, event_id=detail.id)
        state["confirmation_proof"] = prepare_confirmation(
            bot, event, action, group_id, "delete_group_calendar_event",
            group_id, detail.id)
        await matcher.send(
            f"目标 VRChat 群：{group_id}\n"
            f"将要删除：{detail.title or '（无标题）'}\n"
            f"时间：{_cal_when(detail)}\nID：{detail.id}")
        return

    # ── edit：时间沿用原活动，只改标题/简介/可见性 ──
    if sub == "edit":
        parts = tail.split(maxsplit=1)
        if not parts:
            await matcher.finish(format_error("请提供活动 ID", help_text))
        token = parts[0]
        access, notify, rest = _take_cal_options(parts[1] if len(parts) > 1 else "")
        detail, error = await _resolve_calendar_event(bot, event, action, group_id, token)
        if detail is None:
            await matcher.finish(format_error(error or "活动未找到"))
        lines = rest.split("\n", 1)
        title = lines[0].strip()
        description = lines[1].strip() if len(lines) > 1 else ""
        if not title:
            await matcher.finish(format_error("请提供活动标题", help_text))
        if not description:
            await matcher.finish(format_error("请提供活动简介（标题后换行）", help_text))
        # 时间保持不变：UpdateCalendarEventRequest 里时间是可选的，
        # 但省略时服务端行为不明确，因此显式回填原值。
        starts_at, ends_at = detail.startsAt, detail.endsAt
        if not starts_at or not ends_at:
            await matcher.finish(format_error(
                "原活动缺少时间字段，无法安全修改",
                "请用 #gcal del 后重建"))
        state.update(group_id=group_id, sub=sub, event_id=detail.id,
                     title=title, description=description, category=detail.category or "other",
                     access_type=access, starts_at=starts_at, ends_at=ends_at,
                     notify=notify, role_ids=list(detail.roleIds or []),
                     platforms=list(detail.platforms or []),
                     languages=list(detail.languages or []),
                     tags=list(detail.tags or []))
        state["confirmation_proof"] = prepare_confirmation(
            bot, event, action, group_id, "update_group_calendar_event",
            group_id, detail.id, title, description, detail.category or "other",
            access, starts_at, ends_at, notify,
            list(detail.roleIds or []), list(detail.platforms or []),
            list(detail.languages or []), list(detail.tags or []))
        await matcher.send(
            f"目标 VRChat 群：{group_id}\n活动：{detail.id}\n"
            f"时间：{describe_span(starts_at, ends_at)}（不变）\n"
            f"可见范围：{'公开' if access == 'public' else '仅群内'}\n"
            f"标题：{title}\n简介：{description}")
        return

    # ── add：<开始时间> <结束时间> [public] [notify] <标题>\n<简介> ──
    access, notify, rest = _take_cal_options(tail)
    tokens = rest.split(maxsplit=2)
    if len(tokens) < 3:
        await matcher.finish(format_error(
            "参数不足", help_text))
    start_raw, end_raw, body = tokens[0], tokens[1], tokens[2]
    try:
        starts_at = parse_local_time(start_raw)
        ends_at = parse_local_time(end_raw)
    except TimeParseError as error:
        await matcher.finish(format_error(str(error), help_text))
    span = describe_span(starts_at, ends_at)
    if "不晚于" in span:
        await matcher.finish(format_error("结束时间必须晚于开始时间", span))
    lines = body.split("\n", 1)
    title = lines[0].strip()
    description = lines[1].strip() if len(lines) > 1 else ""
    if not title:
        await matcher.finish(format_error("请提供活动标题", help_text))
    if not description:
        await matcher.finish(format_error("请提供活动简介（标题后换行）", help_text))
    if len(title) > 64:
        await matcher.finish(format_error("标题最多 64 字", help_text))
    state.update(group_id=group_id, sub=sub, title=title, description=description,
                 category="other", access_type=access, starts_at=starts_at,
                 ends_at=ends_at, notify=notify, role_ids=[],
                 platforms=[], languages=[], tags=[])
    state["confirmation_proof"] = prepare_confirmation(
        bot, event, action, group_id, "create_group_calendar_event",
        group_id, title, description, "other", access, starts_at, ends_at, notify,
        [], [], [], [])
    await matcher.send(
        f"目标 VRChat 群：{group_id}\n"
        f"时间：{span}\n"
        f"可见范围：{'公开' if access == 'public' else '仅群内'}\n"
        f"分类：other（当前命令不提供分类选项）\n"
        f"{'发送成员通知' if notify else '不发送通知'}\n"
        f"标题：{title}\n简介：{description}\n"
        "注意：创建的活动不是草稿，会直接出现在群日历上。")


@gcal_cmd.got("confirm")
async def handle_gcal_confirm(bot: Bot, event: MessageEvent, state: T_State,
                              confirm: str = ArgPlainText()):
    sub = state.get("sub")
    action = {"add": "gcal_add", "edit": "gcal_edit", "del": "gcal_del"}.get(sub)
    matcher = ProtectedMatcher(globals()["gcal_cmd"], bot, event, action or "gcal")
    matcher.target = state.get("group_id")
    if confirm.strip().lower() != "yes":
        await matcher.finish("操作已取消")
    if action is None:
        await matcher.finish("操作已失效，请重新发起")

    allowed, error_msg = await authorize(bot, event, action,
                                         expected_group_id=state["group_id"])
    if not allowed:
        await matcher.finish(error_msg)
    await require_auth(matcher)
    client, proof = get_vrc_client(), state.get("confirmation_proof")

    if sub == "add":
        success, created, error = await call_authorized(bot, event, action, state["group_id"],
            client.create_group_calendar_event,
            state["group_id"], state["title"], state["description"], state["category"],
            state["access_type"], state["starts_at"], state["ends_at"],
            state["notify"], state["role_ids"], state["platforms"],
            state["languages"], state["tags"], _confirmation=proof)
        msg = (format_success(f"活动已创建：{created.title}\n{created.id}\n"
                              f"时间：{_cal_when(created)}")
               if success and created else format_error(error or "创建活动失败"))
    elif sub == "edit":
        success, updated, error = await call_authorized(bot, event, action, state["group_id"],
            client.update_group_calendar_event,
            state["group_id"], state["event_id"], state["title"], state["description"],
            state["category"], state["access_type"], state["starts_at"], state["ends_at"],
            state["notify"], state["role_ids"], state["platforms"],
            state["languages"], state["tags"], _confirmation=proof)
        msg = (format_success(f"活动已更新：{updated.title}")
               if success and updated else format_error(error or "修改活动失败"))
    else:
        success, _, error = await call_authorized(bot, event, action, state["group_id"],
            client.delete_group_calendar_event,
            state["group_id"], state["event_id"], _confirmation=proof)
        msg = (format_success(f"活动已删除：{state['event_id']}")
               if success else format_error(error or "删除活动失败"))
    await matcher.finish(msg)