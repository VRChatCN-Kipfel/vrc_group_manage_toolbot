"""LuckPerms 业务授权边界，不计算角色、继承或权限节点优先级。"""

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional

from nonebot import require as require_plugin
from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent

require_plugin("nonebot_plugin_onebot_luckperms")
from nonebot_plugin_onebot_luckperms import (
    check_permission_result, register_context_provider, register_node,
)


@dataclass(frozen=True)
class Action:
    node: str
    description: str
    scope: str = "both"
    bound_group: bool = False
    category: Optional[str] = None
    enabled_key: Optional[str] = None


# 注册表是业务接口，不是授权来源；默认授权由运行时官方节点配置。
ACTIONS = {
    "vrclLogin": Action("vrc.auth.login", "管理登录会话", "private"),
    "2fa": Action("vrc.auth.verify", "验证登录会话", "private"),
    "vrcCheck": Action("vrc.auth.inspect", "检查登录会话", "private"),
    "group_lookup": Action("vrc.group.lookup", "解析公开群短码"),
    "instances": Action("vrc.instances.read", "查询群实例", "both", bound_group=True),
    "whereis": Action("vrc.users.locate", "查询用户位置", "both"),
    "whois": Action("vrc.users.locate", "查询绑定用户位置"),
    "bindinfo": Action("vrc.users.binding.read", "查询账号绑定"),
    "bind": Action("vrc.binding.create", "创建账号绑定", category="binding"),
    "confirm": Action("vrc.binding.confirm", "确认账号绑定", category="binding"),
    "unbind": Action("vrc.binding.remove", "移除账号绑定", category="binding"),
    "bind_force": Action("vrc.binding.force", "强制绑定账号", category="binding", enabled_key="bind"),
    "gmembers": Action("vrc.group.members.read", "查询群成员", bound_group=True, category="admin"),
    "gbans": Action("vrc.group.bans.read", "查询群封禁名单", bound_group=True, category="admin"),
    "ginvites": Action("vrc.group.invites.read", "查询群邀请列表", bound_group=True, category="admin"),
    "gsearch": Action("vrc.group.members.search", "按显示名搜索群成员", bound_group=True, category="admin"),
    "guninvite": Action("vrc.group.invites.revoke", "撤回群邀请", bound_group=True, category="admin"),
    "ginvite": Action("vrc.group.invite", "邀请群成员", bound_group=True, category="admin"),
    "gkick": Action("vrc.group.kick", "踢出群成员", bound_group=True, category="admin"),
    "gban": Action("vrc.group.ban", "封禁群成员", bound_group=True, category="admin"),
    "gunban": Action("vrc.group.unban", "解封群成员", bound_group=True, category="admin"),
    "grole": Action("vrc.group.roles.assign", "分配群角色", bound_group=True, category="admin"),
    # 角色命令按子命令拆成三个节点：只看、改成员归属、改角色定义本身。
    # 能列角色不等于能给成员发角色，更不等于能删角色。
    "grole_read": Action("vrc.group.roles.read", "查看群角色", bound_group=True, category="admin"),
    "grole_manage": Action("vrc.group.roles.manage", "管理角色定义", bound_group=True, category="admin"),
    "grequests": Action("vrc.group.requests.read", "查询入群申请", bound_group=True, category="admin"),
    # QQ 侧入群申请的人工放行/拒绝。与下面两个 VRChat 侧的 accept/reject 是两回事：
    # 这里处理的是 QQ 群的加群申请，节点也不在 vrc.group.requests 名下。
    # 不带 bound_group，因为它处理的目标是 flag 自带的 QQ 群，不是 VRChat 群组；
    # 目标群通过 target_qq_group_id 交给 LuckPerms 作条件。
    "gjoinpass": Action("vrc.group.qqadmission.accept", "批准 QQ 入群申请", "both"),
    "gjoinreject": Action("vrc.group.qqadmission.reject", "拒绝 QQ 入群申请", "both"),
    # 查看类。两个动作共用 1 个节点：它们回答的是同一个问题「这条申请怎么了」，
    # 拆成两个节点只会让部署者多配一条规则。
    "gjoinlist": Action("vrc.group.qqadmission.read", "查看待处理的 QQ 入群申请", "both"),
    "gjoinlog": Action("vrc.group.qqadmission.read", "查看 QQ 入群申请的处置记录", "both"),
    # 解锁卡住的申请。单独一个节点而不是复用 accept：它不批准任何东西，只把
    # 「可能已经动过」这个判断交回给人。想只让少数人能解锁时，这个节点才有用。
    "gjoinrecover": Action("vrc.group.qqadmission.recover", "解锁卡住的 QQ 入群申请", "both"),
    "gaccept": Action("vrc.group.requests.accept", "批准入群申请", bound_group=True, category="admin"),
    "greject": Action("vrc.group.requests.reject", "拒绝入群申请", bound_group=True, category="admin"),
    "gannounce": Action("vrc.group.announcements.create", "发布群公告", bound_group=True, category="admin"),
    "gannounce_read": Action("vrc.group.announcements.read", "查看群公告", bound_group=True, category="admin"),
    "ians": Action("vrc.instance.announce", "发送房内公告", bound_group=True, category="admin"),
    "gdelannounce": Action("vrc.group.announcements.delete", "删除群公告", bound_group=True, category="admin"),
    "gposts": Action("vrc.group.posts.read", "查看群帖", bound_group=True, category="admin"),
    "gcal": Action("vrc.group.calendar.read", "查看群活动", bound_group=True, category="admin"),
    "gcal_add": Action("vrc.group.calendar.create", "创建群活动", bound_group=True, category="admin"),
    "gcal_edit": Action("vrc.group.calendar.update", "修改群活动", bound_group=True, category="admin"),
    "gcal_del": Action("vrc.group.calendar.delete", "删除群活动", bound_group=True, category="admin"),
    "gpost": Action("vrc.group.posts.create", "发布群帖", bound_group=True, category="admin"),
    "gpost_edit": Action("vrc.group.posts.update", "编辑群帖", bound_group=True, category="admin"),
    "gpost_del": Action("vrc.group.posts.delete", "删除群帖", bound_group=True, category="admin"),
    "gcreate": Action("vrc.instances.create", "创建群实例", bound_group=True, category="admin"),
    "gclose": Action("vrc.instances.close", "关闭群实例", bound_group=True, category="admin"),
    "gaudit": Action("vrc.group.audit.read", "查询群审计", bound_group=True, category="admin"),
    "bindgroup_read": Action("vrc.group.binding.read", "查询群绑定", "both"),
    "bindgroup_manage": Action("vrc.group.binding.manage", "修改群绑定", "both"),
    "welcome": Action("vrc.welcome.read", "查看欢迎消息", "group"),
    "welcome_set": Action("vrc.welcome.manage", "管理欢迎消息", "group"),
    "bot": Action("vrc.config.manage", "管理业务配置", "group"),
}

# OBLP 0.2.3 rejects default=True. Public lookup access must be granted by
# the real LuckPerms default/public group policy; registration does not apply it.
# Deployment command (not run here): /lp group default permission set vrc.group.lookup true
for _action in ACTIONS.values():
    register_node(_action.node, _action.description, default=False)

# 不再提供自定义的「限制标记」节点。
# 曾经有 vrc.access.blocked，true 时拒绝全部动作。它有两个根本问题：
#   1. 语义反向：所有其他节点「授予即放行」，只有它「授予即封禁」，
#      混在同一个 vrc.* 命名空间下，`/lp ... vrc.* true` 会把用户误拉黑。
#   2. 多余：LuckPerms 的负权限已能表达同样效果——`vrc.* false` 就是
#      拒绝全部 vrc 节点，且是引擎原生的否定语义，不会与正向授权混淆。
# 需要封禁某个用户时请用：
#   /lp user <id> permission set vrc.* false [group_id=...]
# 需要解除：
#   /lp user <id> permission unset vrc.* [group_id=...]



def _group_config(group_id):
    from .group_config import group_config_store
    return group_config_store.get(str(group_id))


def _binding(user_id):
    from .user_binding import user_binding_store
    return user_binding_store.get_by_qq(str(user_id))


def _binding_state(binding):
    """绑定此刻对授权有用的事实：绑的是谁、还有没有效。

    状态语义由 `user_binding` 负责（`is_active` 只认 `ACTIVE`），这里只做
    取值，不在这里解释"什么算可用"——否则两处判断迟早会不一致。

    快照只需要这两项。授权前后比对的是**决策依据**有没有变，不是整条记录：
    记录里改个显示名不该让正在进行的操作作废，而"有效 → 失效"必须作废。
    """
    if binding is None:
        return (None, False)
    return (binding.vrc_user_id, binding.is_active)


# 仅在本次检查期间绑定已解析目标；子任务继承上下文，检查结束即恢复。
_target_context = ContextVar("vrc_authorization_target", default=None)


def resolve_target(event, explicit: Optional[str] = None) -> Optional[str]:
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.startswith("grp_") or any(c.isspace() for c in explicit):
            raise ValueError("目标必须为单个 grp_ 标识符")
        return explicit
    if isinstance(event, GroupMessageEvent):
        return _group_config(event.group_id).default_vrc_group
    return None


class VRCContextProvider:
    """来源群由 OBLP 提供；此处只提供本次目标及业务身份事实。"""

    context_keys = {"vrc_account_bound", "vrc_group_id", "target_qq_group_id"}

    async def __call__(self, bot, event, current_ctx):
        binding = _binding(event.user_id)
        result = {"vrc_account_bound": "true" if binding is not None and binding.is_active else "false"}
        selected = _target_context.get()
        if selected is not None:
            checked_bot, checked_event, target, target_qq = selected
            if checked_bot is not bot or checked_event is not event:
                raise ValueError("target context belongs to another request")
            if target is not None:
                result["vrc_group_id"] = target
            if target_qq is not None:
                result["target_qq_group_id"] = target_qq
        return result


register_context_provider(VRCContextProvider())


async def authorize(bot, event, action_name: str, *, target_group_id: Optional[str] = None,
                    expected_group_id: Optional[str] = None,
                    target_qq_group_id: Optional[str] = None) -> tuple[bool, str]:
    """授权检查的公开入口，负责审计留痕。

    **通过和拒绝都记录。** 只记拒绝是个错误假设——它假设攻击者一定会被
    拦下。真正的风险恰恰是授权通过了：那才是造成影响的一步。只有拒绝
    日志，事后无法区分「没人来过」和「有人来了并且成功了」。

    记录内容：谁（QQ 用户/群）、对哪个 VRC 群、做了什么动作、判定结果、
    若是拒绝则附原因。不含任何凭据。
    """
    allowed, message = await _authorize(bot, event, action_name,
                                        target_group_id=target_group_id,
                                        expected_group_id=expected_group_id,
                                        target_qq_group_id=target_qq_group_id)
    from .audit import audit_decision
    target = target_group_id or expected_group_id
    if target is None:
        try:
            target = resolve_target(event, None)
        except Exception:
            target = None
    audit_decision(action_name, allowed=allowed,
                   source=_source_label(event),
                   target=target,
                   qq_group=getattr(event, "group_id", None),
                   reason=None if allowed else message)
    return allowed, message


def _source_label(event):
    """把来源整理成 QQ 群/私聊 + 用户 ID，便于追查。"""
    try:
        group = getattr(event, "group_id", None)
        user = getattr(event, "user_id", None)
        if group is not None:
            return f"qq_group:{group}/user:{user}"
        return f"private:user:{user}"
    except Exception:
        return None


async def _authorize(bot, event, action_name: str, *, target_group_id: Optional[str] = None,
                     expected_group_id: Optional[str] = None,
                     target_qq_group_id: Optional[str] = None) -> tuple[bool, str]:
    """目标先解析，再交给 OBLP；不按本地名单或默认绑定裁决跨群授权。

    expected_group_id 保留旧调用参数兼容，含义是固定执行目标，不是当前绑定限制。
    """
    action = ACTIONS.get(action_name)
    if action is None:
        return False, "❌ 未注册的业务动作"
    group = isinstance(event, GroupMessageEvent)
    private = isinstance(event, PrivateMessageEvent)
    if not (group or private):
        return False, "❌ 不支持的授权事件"
    if action.scope == "group" and not group:
        return False, "❌ 此操作仅群聊可用"
    if action.scope == "private" and not private:
        return False, "❌ 登录会话操作仅私聊可用，请勿在群聊发送凭据"
    token = None
    try:
        if target_group_id is not None and expected_group_id is not None and target_group_id != expected_group_id:
            return False, "❌ 检查目标与执行目标不一致"
        explicit = target_group_id if target_group_id is not None else expected_group_id
        target = resolve_target(event, explicit) if action.bound_group or explicit is not None else None
        if action.bound_group and target is None:
            return False, "❌ 请指定 VRChat 群组，或配置默认目标"
        if target_qq_group_id is not None and (not isinstance(target_qq_group_id, str) or not target_qq_group_id.isdecimal()):
            return False, "❌ 目标 QQ 群号格式无效"
        token = _target_context.set((bot, event, target, target_qq_group_id))
        binding = _binding(event.user_id)
        binding_snapshot = _binding_state(binding)
        if group:
            config = _group_config(event.group_id)
            key = action.enabled_key or action_name
            if action_name not in {"bot", "bindgroup_read", "bindgroup_manage", "group_lookup"} and not config.is_command_enabled(key):
                return False, f"❌ 命令 #{key} 在此群已被禁用"
            if action.category == "admin" and not config.admin_ops_enabled:
                return False, "❌ 此群已关闭管理功能"
            if action.category == "binding" and not config.allow_user_bind:
                return False, "❌ 此群已关闭绑定功能"
            # 开关用于停用来源群功能，不根据角色或目标映射授予权限。
            snapshot = (config.is_command_enabled(key), config.admin_ops_enabled, config.allow_user_bind)
        allowed = await check_permission_result(bot, event, action.node)
        if allowed.fault is not None:
            return False, "❌ 权限服务暂不可用，操作未执行"
        if not allowed.allowed:
            return False, f"❌ 缺少权限节点：{action.node}"
        current_binding = _binding(event.user_id)
        if _binding_state(current_binding) != binding_snapshot:
            return False, "❌ 检查期间账号绑定已变化，请重新操作"
        if group:
            current = _group_config(event.group_id)
            if (current.is_command_enabled(key), current.admin_ops_enabled, current.allow_user_bind) != snapshot:
                return False, "❌ 检查期间功能开关已变化，请重新操作"
        return True, ""
    except Exception:
        return False, "❌ 授权检查未可靠完成，操作未执行"
    finally:
        if token is not None:
            _target_context.reset(token)
