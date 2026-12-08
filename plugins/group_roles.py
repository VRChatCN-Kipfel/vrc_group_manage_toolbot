"""Role command isolated from group pagination handlers."""
from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, MessageEvent, Message
from nonebot.params import CommandArg, ArgPlainText
from nonebot.typing import T_State
from ..services.group_target import resolve_group_target, split_target
from ..services.message_utils import ProtectedMatcher, authorize_bounded, send_long_message
from ..services.vrc_adapter import get_vrc_core
from ..services.group_roles import RoleService, RoleError


grole_cmd = on_command("grole", priority=5, block=True)


@grole_cmd.handle()
async def handle_grole(bot: Bot, event: MessageEvent, state: T_State, args: Message = CommandArg()):
    matcher = ProtectedMatcher(globals()["grole_cmd"], bot, event, "grole")
    try:
        text = args.extract_plain_text().strip()
        head = text.split(maxsplit=1)
        if head and head[0].lower() in {"list", "show", "add", "remove", "set"}:
            explicit = None
        else:
            explicit, text = split_target(text)
        group = await resolve_group_target(bot, event, explicit)
        matcher.target = group
        allowed, error = await authorize_bounded(bot, event, "grole", target_group_id=group, expected_group_id=group)
        if not allowed:
            await matcher.finish(error)
            return
        parts = text.split(maxsplit=2)
        kind = parts[0].lower() if parts else "list"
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
        if kind not in {"add", "remove"} or len(parts) != 3:
            raise RoleError("用法：#grole [群目标] list/show/add/remove；add/remove <usr_用户ID> <角色ID或精确名称>")
        plan = await service.prepare(source, group, parts[1], parts[2], kind)
        state["role_plan"] = plan
        await matcher.send(plan.preview())
    except (ValueError, PermissionError) as error:
        await matcher.finish(str(error))


@grole_cmd.got("confirm")
async def handle_grole_confirm(bot: Bot, event: MessageEvent, state: T_State, confirm: str = ArgPlainText()):
    plan = state.get("role_plan")
    matcher = ProtectedMatcher(globals()["grole_cmd"], bot, event, "grole", plan.request.canonical_target if plan else None)
    if not plan or confirm.strip().lower() != "yes":
        await matcher.finish("角色操作已取消")
        return
    try:
        core = get_vrc_core()
        result, message = await RoleService(core).apply(core.source(bot, event), plan)
        # Final delivery separately rechecks the same canonical grole permission.
        await matcher.finish(f"群：{plan.request.canonical_target}\n请求：{result.request_id}\n状态：{result.status}\n{message}")
    except (ValueError, PermissionError) as error:
        await matcher.finish(str(error))
