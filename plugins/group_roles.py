"""Role command isolated from group pagination handlers."""
from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, MessageEvent, Message
from nonebot.params import CommandArg, ArgPlainText
from nonebot.typing import T_State
from ..services.group_target import resolve_group_target, split_target
from ..services.message_utils import ProtectedMatcher, authorize_bounded, send_long_message
from ..services.vrc_adapter import get_vrc_core
from ..services.group_roles import RoleService, RoleDefinitionService, RoleError, GROUP_PERMISSIONS
from ..services.help_view import CommandHelp, Subcommand, render_help, collect_allowed
from ..services.global_config import global_config


grole_cmd = on_command("grole", priority=5, block=True)


# 子命令表同时承担三件事：白名单、权限节点映射、帮助文本。
# 上一版把三者分开写，结果白名单漏了 new/edit/del，新子命令实际不可用。
GROLE_HELP = CommandHelp(
    name="grole",
    subcommands=(
        Subcommand("list", "grole_read", "list", "列出群角色"),
        Subcommand("show", "grole_read", "show <角色ID或精确名称>", "查看单个角色"),
        Subcommand("add", "grole", "add <usr_用户ID> <角色ID或精确名称>",
                   "给成员增加角色"),
        Subcommand("remove", "grole", "remove <usr_用户ID> <角色ID或精确名称>",
                   "给成员移除角色"),
        Subcommand("new", "grole_manage", "new <名称> [perm=a,b] [desc=说明]", "创建角色"),
        Subcommand("edit", "grole_manage", "edit <角色> [name=新名] [perm=a,b] [desc=说明]",
                   "修改角色定义"),
        Subcommand("del", "grole_manage", "del <角色>", "删除角色定义"),
        Subcommand("set", "grole", "set", "（不支持：无原子整表替换端点）", runnable=False),
    ),
    note=("说明：add/remove 改成员归属，new/edit/del 改角色定义本身，"
          "两者权限不同。perm= 不支持 \"*\" 通配。"),
)

_SUBCOMMANDS = frozenset(s.name for s in GROLE_HELP.subcommands)


def _action_for(kind):
    """未知子命令回落 read：只读是最小权限，不能因拼错而越权。"""
    for sub in GROLE_HELP.subcommands:
        if sub.name == kind:
            return sub.action
    return "grole_read"


async def _render_grole_help(bot, event, target=None):
    """按当前模式渲染帮助；严格模式逐个子命令查权限。"""
    if not global_config.is_strict_help:
        return render_help(GROLE_HELP, None)

    async def checker(action):
        allowed, _ = await authorize_bounded(bot, event, action,
                                             target_group_id=target, expected_group_id=target)
        return allowed is True

    allowed = await collect_allowed(checker, GROLE_HELP.all_actions())
    return render_help(GROLE_HELP, allowed)


@grole_cmd.handle()
async def handle_grole(bot: Bot, event: MessageEvent, state: T_State, args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["grole_cmd"], bot, event, "grole")
    try:
        text = args.extract_plain_text().strip()
        # 子命令白名单必须与下面实际支持的分支保持一致；
        # 漏一个就会把子命令当成群目标去解析，直接报“目标格式无效”。
        head = text.split(maxsplit=1)
        if head and head[0].lower() in _SUBCOMMANDS:
            explicit = None
        else:
            explicit, text = split_target(text)
        group = await resolve_group_target(bot, event, explicit)
        matcher.target = group
        # 先确定子命令，才能知道该用哪个节点授权。
        kind = text.split(maxsplit=1)[0].lower() if text.strip() else "list"
        action = _action_for(kind)
        matcher.action = action
        allowed, error = await authorize_bounded(bot, event, action,
                                                 target_group_id=group, expected_group_id=group)
        if not allowed:
            await matcher.finish(error)
            return
        parts = text.split(maxsplit=2)
        if kind == "set":
            await matcher.finish("set 未提供：没有已查证的原子整表替换/CAS端点；请分别使用 add/remove，不能保证批量事务")
            return
        core = get_vrc_core()
        service, source = RoleService(core), core.source(bot, event)
        if kind == "list":
            if len(parts) != 1 and parts:
                raise RoleError("用法：#grole [群目标] list")
            roles = await service.list(source, group)
            await send_long_message(matcher, f"群：{group}\n角色（本次{len(roles)}项）：\n" + "\n".join(f"{r['id']} — {r['name']}" for r in roles))
            return
        if kind == "show":
            reference = text.split(maxsplit=1)
            if len(reference) != 2:
                raise RoleError("用法：#grole [群目标] show <角色ID或精确名称>")
            role = await service.show(source, group, reference[1])
            await matcher.finish(f"群：{group}\n角色：{role['name']}\nID：{role['id']}")
            return
        if kind in {"new", "edit", "del"}:
            definition = RoleDefinitionService(core)
            if kind == "new":
                # #grole [目标] new <名称> [perm=a,b] [desc=说明]
                if len(parts) < 2:
                    raise RoleError("用法：#grole [群目标] new <名称> [perm=权限1,权限2] [desc=说明]")
                name, perms, desc = _parse_crud_args(parts[1], parts[2] if len(parts) > 2 else "")
                plan = await definition.prepare_create(source, group, name,
                                                       permissions=perms, description=desc)
            elif kind == "del":
                if len(parts) != 2:
                    raise RoleError("用法：#grole [群目标] del <角色ID或精确名称>")
                plan = await definition.prepare_delete(source, group, parts[1])
            else:
                if len(parts) < 2:
                    raise RoleError("用法：#grole [群目标] edit <角色ID或精确名称> [name=新名] "
                                    "[perm=权限1,权限2] [desc=说明]")
                reference, tail = parts[1], parts[2] if len(parts) > 2 else ""
                new_name, perms, desc = _parse_crud_args(tail, "", name_only=True)
                plan = await definition.prepare_update(source, group, reference,
                                                       name=new_name, permissions=perms,
                                                       description=desc)
            state["role_plan"] = plan
            state["role_crud"] = True
            # 确认阶段必须沿用本次子命令的节点，不能回落成 grole。
            state["role_action"] = action
            await matcher.send(plan.preview())
            return
        if kind not in {"add", "remove"} or len(parts) != 3:
            raise RoleError(await _render_grole_help(bot, event, group))
        plan = await service.prepare(source, group, parts[1], parts[2], kind)
        state["role_plan"] = plan
        state["role_action"] = action
        await matcher.send(plan.preview())
    except (ValueError, PermissionError) as error:
        await matcher.finish(str(error))


def _parse_crud_args(head, tail, name_only=False):
    """解析 perm=/desc=/name= 修饰；未知权限直接拒绝而不是静默丢弃。"""
    name, perms, desc = (None if name_only else head.strip()), None, None
    unknown = []
    for token in (head if name_only else tail).split():
        if token.startswith("perm="):
            perms = [p for p in token[5:].split(",") if p]
            unknown.extend(p for p in perms if p not in GROUP_PERMISSIONS)
        elif token.startswith("desc="):
            desc = token[5:]
        elif token.startswith("name="):
            name = token[5:]
    if unknown:
        # "*" 与拼错的值都会落在这里；不猜测用户意图。
        raise RoleError("不支持的权限：" + ", ".join(sorted(set(unknown)))
                        + "\n可授予权限见规范 group-* 列表；不支持 \"*\" 通配")
    return name, perms, desc


@grole_cmd.got("confirm")
async def handle_grole_confirm(bot: Bot, event: MessageEvent, state: T_State, confirm: str = ArgPlainText()):
    plan = state.get("role_plan")
    # 确认阶段沿用同一个节点：apply 会再做一次新鲜授权，不能换成更宽的节点。
    action = state.get("role_action", "grole")
    matcher = ProtectedMatcher(globals()["grole_cmd"], bot, event, action,
                               plan.request.canonical_target if plan else None)
    if not plan or confirm.strip().lower() != "yes":
        await matcher.finish("角色操作已取消")
        return
    try:
        core = get_vrc_core()
        # 成员归属与角色定义是两条路径，各自有自己的 apply 语义。
        service = RoleDefinitionService(core) if state.get("role_crud") else RoleService(core)
        result, message = await service.apply(core.source(bot, event), plan)
        # 最终发送前用同一节点复核，节点随子命令而非命令名固定。
        await matcher.finish(f"群：{plan.request.canonical_target}\n请求：{result.request_id}\n状态：{result.status}\n{message}")
    except (ValueError, PermissionError) as error:
        await matcher.finish(str(error))
