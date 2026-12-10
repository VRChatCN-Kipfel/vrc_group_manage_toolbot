"""入群申请的处理入口：把一次申请从"收到"推到"该由谁决定"。

四步，三种 `enforce_mode` 里 ①②④ 的代码完全相同，只有 ③ 不一样：

    ① 身份解析    读 comment → usr_，或继承已有绑定
    ② 状态读取    成员关系 + 角色表，都走系统来源
    ③ 门槛判定    证据够不够这个群的 binding_mode
    ④ 编排执行    够了就自动做，不够就推 review_channel

`enforce_mode` 只改 ③ 的阈值，不是"跳过检查"：
- `strict` 不达标 → 推人工
- `audit`  不达标 → 照做，并记一笔违规
- `off`    门槛压到 B1（配置层已保证 `off` 只能配 B1），于是解析成功即自动

①② 的**中断**不受 `enforce_mode` 影响：解析失败又没有绑定、声明与绑定冲突、
被群封禁、本群未绑定 VRChat 群组——任何模式都拦。
"""

import time
import uuid

from nonebot import logger, on_command, on_notice, on_request
from nonebot.adapters.onebot.v11 import (
    ActionFailed, Bot, GroupDecreaseNoticeEvent, GroupIncreaseNoticeEvent,
    GroupRequestEvent, Message, MessageEvent, MessageSegment, NoticeEvent,
)
from nonebot.params import CommandArg

from ..services.admission_evidence import (
    Evidence, RoleSnapshot, evaluate, membership_observation,
)
from ..services.admission_exec import (
    AlreadyClaimed, Compensation, execute, plan_compensation,
)
from ..services.admission_intent import build_intent, review_targets
from ..services.admission_parse import parse_identity
from ..services.admission_store import (
    PendingRequest, admission_store, apply_transition,
)
from ..services.admission_types import (
    AdmissionState, CompensationStatus, EvidenceKind, ParseKind, PendingState,
    StepStatus, TriggerKind, Verdict,
)
from ..services.audit import audit_admission
from ..services.group_config import EnforceMode, group_config_store
from ..services.group_roles import RoleError, RoleService
from ..services.message_utils import extract_at_qq, send_long_message

# `..services.vrc_adapter` 与 `..services.user_binding` **刻意不做顶层导入**：
# 前者在导入期就要一个真实的 OBLP 与 VRC 客户端工厂，后者导入即注册清理任务。
# 两者都只在这条流程真的要用时才取，测试也因此不必启动完整运行时。

group_request = on_request(priority=5, block=False)
group_increase = on_notice(priority=5, block=False)
group_decrease = on_notice(priority=5, block=False)
joinpass_cmd = on_command("gjoinpass", priority=5, block=True)
joinreject_cmd = on_command("gjoinreject", priority=5, block=True)
joinlist_cmd = on_command("gjoinlist", priority=5, block=True)
joinlog_cmd = on_command("gjoinlog", priority=5, block=True)
joinrecover_cmd = on_command("gjoinrecover", priority=5, block=True)


@group_request.handle()
async def handle_group_request(bot: Bot, event: GroupRequestEvent):
    await process_request(bot, event)


@group_increase.handle()
async def handle_group_increase(bot: Bot, event: NoticeEvent):
    if not isinstance(event, GroupIncreaseNoticeEvent):
        return
    await process_join(bot, event)


@group_decrease.handle()
async def handle_group_decrease(bot: Bot, event: NoticeEvent):
    if not isinstance(event, GroupDecreaseNoticeEvent):
        return
    await process_leave(bot, event)


@joinpass_cmd.handle()
async def handle_joinpass(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    await joinpass_cmd.finish(await run_joinpass(bot, event, args.extract_plain_text().strip()))


@joinreject_cmd.handle()
async def handle_joinreject(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    await joinreject_cmd.finish(await run_joinreject(bot, event, args.extract_plain_text().strip()))


@joinlist_cmd.handle()
async def handle_joinlist(bot: Bot, event: MessageEvent):
    await send_long_message(joinlist_cmd, await run_joinlist(bot, event))


@joinlog_cmd.handle()
async def handle_joinlog(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    await send_long_message(joinlog_cmd, await run_joinlog(
        bot, event, args.extract_plain_text().strip(), event.get_message()))


@joinrecover_cmd.handle()
async def handle_joinrecover(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    await joinrecover_cmd.finish(
        await run_joinrecover(bot, event, args.extract_plain_text().strip()))


def _bindings():
    from ..services.user_binding import user_binding_store
    return user_binding_store


def _core():
    from ..services.vrc_adapter import get_vrc_core
    return get_vrc_core()


async def _read_member(source, vrc_group_id, vrc_user_id):
    from ..services.vrc_adapter import read_group_member
    return await read_group_member(source, vrc_group_id, vrc_user_id)


async def process_request(bot, event, *, store=None, config_store=None, bindings=None,
                          role_service=None, core=None, read_member=None, clock=time.time):
    """一次入群申请的全部处理。返回执行结果（没走到执行时为空列表）。

    依赖全部可注入，测试直接调这个函数即可，不必起 Matcher，也不必连 QQ 或 VRChat。
    """
    target = store if store is not None else admission_store
    configs = config_store if config_store is not None else group_config_store
    people = bindings if bindings is not None else _bindings()
    reader = read_member if read_member is not None else _read_member

    qq_group_id, qq_user = str(event.group_id), str(event.user_id)
    if str(getattr(event, "sub_type", "add")) != "add":
        # 只有 sub_type=add 是"有人申请入群"。"invite" 是有人邀请本 bot 进群，
        # 批准它等于让 bot 自己进群，不是准入。这里不建申请记录，也不答复。
        return []
    config = configs.get(qq_group_id)
    if not config.admission_enabled:
        return []

    flag = str(event.flag)
    comment = getattr(event, "comment", "") or ""
    parsed = parse_identity(comment)
    record = PendingRequest(
        flag=flag, sub_type=str(getattr(event, "sub_type", "add")),
        qq_group_id=qq_group_id, qq_user=qq_user, comment_raw=comment,
        parsed=parsed, received_at=clock(), review_channel=list(config.review_channel),
        state=PendingState.PENDING)

    # 统一入口：插入，并覆盖同群同人**未认领**的旧申请。重投时返回 False。
    if not await apply_transition("request_received", bot_id=str(bot.self_id),
                                  qq_group_id=qq_group_id, qq_user=qq_user,
                                  payload=record, store=target, now=clock()):
        return []

    # ── ① 身份解析（跨群继承见下） ──
    binding = people.get_by_qq(qq_user)
    bound = binding is not None and binding.is_active
    declared = parsed.vrc_user_id if parsed.kind is ParseKind.OK else None
    if bound and declared and declared != binding.vrc_user_id:
        # 同一人在不同群声明了不同 usr_：换号、误填，或者两个人在共用一个 QQ。
        return await _review(bot, config, record,
                             note="声明与已有绑定不一致，需要人看")
    vrc_user_id = declared or (binding.vrc_user_id if bound else None)
    if vrc_user_id is None:
        return await _review(bot, config, record,
                             note="回答里没有可用的 VRChat ID，也没有已有绑定，需要人看原文")

    vrc_group_id = config.default_vrc_group
    if not vrc_group_id:
        return await _review(bot, config, record,
                             note="本群未绑定 VRChat 群组，无法核验身份")

    # ── ② 状态读取（两次读，走系统来源） ──
    core = core if core is not None else _core()
    service = role_service if role_service is not None else RoleService(core)
    source = core.system_source(TriggerKind.GROUP_REQUEST.value, "admit:" + flag, bot, event)

    evidence = [Evidence(kind=EvidenceKind.DECLARATION,
                         source="qq_comment" if declared else "binding",
                         at=clock(), vrc_user_id=vrc_user_id, observed="declared")]
    if bound and getattr(binding, "verified_at", None):
        # 做过 B3 的人进任何 B2/B3 的群自动满足：所有权证据按身份归类，不分群。
        evidence.append(Evidence(kind=EvidenceKind.OWNERSHIP, source="bio_check",
                                 at=binding.verified_at, vrc_user_id=vrc_user_id,
                                 observed="verified"))

    member, member_error = await reader(source, vrc_group_id, vrc_user_id)
    if member_error is not None:
        observed = "unknown"          # 查不成 ≠ 不在群里
    elif member is None:
        observed = "absent"           # 规范用 200 + null 表达"不在此群组"
    else:
        observed = membership_observation(getattr(member, "membershipStatus", None))
    evidence.append(Evidence(kind=EvidenceKind.MEMBERSHIP, source="vrc_api",
                             at=clock(), vrc_user_id=vrc_user_id,
                             observed=observed, vrc_group_id=vrc_group_id))

    snapshot = None
    try:
        roles_list, generation = await service.list_with_provenance(source, vrc_group_id)
        snapshot = RoleSnapshot(vrc_group_id=vrc_group_id, roles=roles_list,
                                taken_at=clock(), generation=generation)
    except RoleError as error:
        # 角色表读不到不影响"能不能放行"，只影响"宣告需要哪些角色"。
        # 缺 isAddedOnJoin 证据时基线记未知，不记"通过"。
        logger.warning(f"[Admission] {flag} 角色表读取失败：{error}")

    # ── ③ 门槛判定 ──
    assurance = evaluate(evidence, config.binding_mode, qq_group_id=qq_group_id,
                         vrc_group_id=vrc_group_id, vrc_user_id=vrc_user_id,
                         binding_version=_binding_version(binding), now=clock())
    intent = build_intent(
        flag=flag, admission_id=_admission_id(), sub_type=record.sub_type,
        qq_group_id=qq_group_id, qq_user=qq_user, vrc_group_id=vrc_group_id,
        vrc_user_id=vrc_user_id, cfg=config, snapshot=snapshot,
        shortfall=list(assurance.missing) + list(assurance.unknown))

    if assurance.verdict is Verdict.CONTRADICTED:
        # 明确否定（被封禁）：任何模式都拦，`off` 也不例外。
        return await _review(bot, config, record, assurance=assurance,
                             note="证据出现矛盾，禁止自动放行")
    if assurance.verdict is not Verdict.SATISFIED:
        if config.enforce_mode is not EnforceMode.AUDIT:
            return await _review(bot, config, record, assurance=assurance,
                                 note="证据不足，等待人工处理")
        # audit：照做，但这一笔必须留痕——它是"明知缺口还放行"。
        audit_admission("override", flag=flag, qq_group=qq_group_id, qq_user=qq_user,
                        vrc_group=vrc_group_id, vrc_user=vrc_user_id,
                        mode=config.enforce_mode.value,
                        verdict=assurance.verdict.value,
                        missing=",".join(item.value for item in assurance.missing
                                         + assurance.unknown))

    # ── ④ 编排执行 ──
    audit_admission("auto", flag=flag, qq_group=qq_group_id, qq_user=qq_user,
                    vrc_group=vrc_group_id, vrc_user=vrc_user_id,
                    mode=config.enforce_mode.value, verdict=assurance.verdict.value)
    try:
        results = await execute(intent, bot=bot, source=source, role_service=service,
                                store=target, config_store=configs, clock=clock)
    except AlreadyClaimed:
        return await _review(bot, config, record, note="这条申请已被处理过，不重试")
    except Exception as error:
        logger.warning(f"[Admission] {flag} 自动准入失败：{error}")
        return await _review(bot, config, record,
                             note=f"自动准入中途出错：{error}")
    if any(result.status is not StepStatus.SUCCEEDED for result in results):
        await _send(bot, record.qq_group_id, _outcome_text(results))
    return results


def _binding_version(binding):
    """绑定此刻的版本号。拿它防止"用旧结论套在新绑定上"。"""
    if binding is None:
        return "none"
    return f"{binding.vrc_user_id}|{binding.status.value}|{binding.bound_at}"


def _admission_id() -> str:
    return uuid.uuid4().hex


def _outcome_text(results):
    lines = ["准入执行结果"]
    for result in results:
        lines.append(f"{result.seq}. {result.action.value} → {result.status.value}"
                     + (f"（{result.reason}）" if result.reason else ""))
    return "\n".join(lines)


def _review_text(config, record, *, note, assurance=None):
    lines = [f"入群申请待处理（{config.enforce_mode.value}）",
             f"本群：{record.qq_group_id}",
             f"申请人：{record.qq_user}",
             f"申请标识：{record.flag}",
             f"原始回答：{record.comment_raw.strip()[:200] or '（空）'}"]
    if record.parsed.kind is not ParseKind.OK:
        lines.append(f"解析结果：{record.parsed.kind.value}")
    if assurance is not None:
        lines.append(f"证据判定：{assurance.verdict.value}（要求 {assurance.required.value}）")
        for label, items in (("缺口", assurance.missing), ("未查成", assurance.unknown)):
            if items:
                lines.append(label + "：" + "、".join(item.value for item in items))
    lines.append(f"说明：{note}")
    # 把两条命令写出来：被推送渠道的配置本身就是信任锚点——能看见这条推送的人
    # 就是该由他处理的人；能不能执行由 OBLP 决定，不由 QQ 的管理员额度决定。
    lines.append(f"批准：#gjoinpass {record.flag}")
    lines.append(f"拒绝：#gjoinreject {record.flag} [理由]")
    # 推送会滚走。告诉人还有列表入口，否则"现在还有几条卡着"只能靠翻聊天记录。
    lines.append("查看待处理：#gjoinlist　查看详情：#gjoinlog " + record.flag)
    return "\n".join(lines)


async def _review(bot, config, record, *, note, assurance=None):
    """推到 review_channel。申请记录保持 pending——它还没有结论。"""
    text = _review_text(config, record, note=note, assurance=assurance)
    for target in review_targets(config, record.qq_group_id):
        await _send(bot, target, text)
    audit_admission("review", flag=record.flag, qq_group=record.qq_group_id,
                    qq_user=record.qq_user,
                    verdict=assurance.verdict.value if assurance is not None else None,
                    mode=config.enforce_mode.value, detail=note)
    return []


async def process_join(bot, event, *, store=None, config_store=None, bindings=None,
                       clock=time.time):
    """观察到入群。只记事实，不撤不改。"""
    target = store if store is not None else admission_store
    configs = config_store if config_store is not None else group_config_store
    people = bindings if bindings is not None else _bindings()
    qq_group_id, qq_user = str(event.group_id), str(event.user_id)
    config = configs.get(qq_group_id)
    if (not config.admission_enabled
            and target.find_admission(qq_group_id, qq_user,
                                      state=AdmissionState.AWAITING_JOIN) is None):
        # 关掉准入之后，已经批准但还没见到入群的那条仍要收敛，否则它会永远挂着；
        # 至于从没用过准入的群，不该因为一次普通入群就攒下记录。
        return False

    binding = people.get_by_qq(qq_user)
    bound = binding is not None and binding.is_active
    sub_type = str(getattr(event, "sub_type", ""))
    changed = await apply_transition(
        "join_observed", bot_id=str(bot.self_id), qq_group_id=qq_group_id,
        qq_user=qq_user,
        payload={"joined_at": float(event.time),
                 "vrc_user_id": binding.vrc_user_id if bound else None,
                 "operator_id": (str(event.operator_id)
                                 if getattr(event, "operator_id", None) else None),
                 "entry_path": "invite" if sub_type == "invite" else "unknown"},
        store=target, now=clock())

    admission = target.find_admission(
        qq_group_id, qq_user, state={AdmissionState.AWAITING_JOIN, AdmissionState.ACTIVE})
    if admission is not None and _needs_attention(target, admission, sub_type):
        text = _out_of_band_text(config, admission, event, sub_type)
        for channel in review_targets(config, qq_group_id):
            await _send(bot, channel, text)
        audit_admission("review", flag=admission.linked_flag, qq_group=qq_group_id,
                        qq_user=qq_user, vrc_group=admission.vrc_group_id,
                        vrc_user=admission.vrc_user_id, detail="入群绕过了准入流程")
    return changed


async def process_leave(bot, event, *, store=None, config_store=None, bindings=None,
                        role_service=None, core=None, read_member=None, clock=time.time):
    """观察到离群。失效这一条记录，然后**只生成**补偿提议。

    注意这里的"离群"是 QQ 群，不是 VRChat 群组——他在 VRChat 侧的身份与角色都
    还在，所以我们读得到他的角色集合，补偿才有意义。
    """
    target = store if store is not None else admission_store
    configs = config_store if config_store is not None else group_config_store
    people = bindings if bindings is not None else _bindings()
    reader = read_member if read_member is not None else _read_member
    qq_group_id, qq_user = str(event.group_id), str(event.user_id)
    config = configs.get(qq_group_id)
    existing = target.find_admission(
        qq_group_id, qq_user, state={AdmissionState.AWAITING_JOIN, AdmissionState.ACTIVE})
    if existing is None:
        # 没有记录就没有该撤销的东西，也不收权、不伪造一条"退群"。
        return []
    end_reason = str(getattr(event, "sub_type", "leave"))
    if not await apply_transition(
            "leave_observed", bot_id=str(bot.self_id), qq_group_id=qq_group_id,
            qq_user=qq_user,
            payload={"left_at": float(event.time), "end_reason": end_reason},
            store=target, now=clock()):
        return []
    admission = target.find_admission(qq_group_id, qq_user,
                                      state=AdmissionState.REVOKED)

    # 全局绑定只在这人已经不在任何群里时才失效。四个群绑同一个 VRChat 组时，
    # 退掉其中一个不等于全局解绑——另外几条 admission 仍然有效。
    _revoke_binding_if_last(people, qq_user, target,
                            reason=f"离开 QQ 群 {qq_group_id}（{end_reason}）",
                            at=clock())

    current_roles = None
    if admission.vrc_group_id and admission.vrc_user_id:
        core = core if core is not None else _core()
        source = core.system_source(TriggerKind.GROUP_DECREASE.value,
                                    f"leave:{qq_group_id}:{qq_user}", bot, event)
        member, error = await reader(source, admission.vrc_group_id, admission.vrc_user_id)
        if error is None and member is not None:
            current_roles = frozenset(getattr(member, "roleIds", []) or [])

    def shared(role_id):
        others = [item for item in target.admissions_needing(
            admission.vrc_group_id, admission.vrc_user_id, role_id)
            if item.admission_id != admission.admission_id]
        return bool(others)

    proposals = plan_compensation(admission, current_roles=current_roles, shared=shared)
    if any(item.status is not CompensationStatus.ALREADY_ABSENT for item in proposals):
        text = _compensation_text(admission, end_reason, proposals)
        for channel in review_targets(config, qq_group_id):
            await _send(bot, channel, text)
        audit_admission("review", flag=admission.linked_flag, qq_group=qq_group_id,
                        qq_user=qq_user, vrc_group=admission.vrc_group_id,
                        vrc_user=admission.vrc_user_id, detail="离群补偿提议")
    return proposals


def _revoke_binding_if_last(bindings, qq_user, store, *, reason, at):
    """除这个 QQ 群之外没有别的有效准入时，全局绑定才失效。

    判"还有没有别的群"只信自己的准入记录，不实时扫四个群的成员列表：那要四次
    API、隐私面更大，而且对我们没记录过的老成员会给出错误答案。
    """
    if store.active_admissions(qq_user):
        return False
    return bindings.revoke(qq_user, reason=reason, at=at)


def _compensation_text(admission, end_reason, proposals):
    lines = [f"离群补偿建议（{end_reason}）",
             f"本群：{admission.qq_group_id}",
             f"VRChat：{admission.vrc_user_id or '未知'} / "
             f"{admission.vrc_group_id or '未知'}"]
    for item in proposals:
        lines.append(f"- {item.role_id}：{item.status.value}"
                     + (f"（{item.reason}）" if item.reason else ""))
    lines.append("只撤本次准入授予的角色；本次准入撤销过的角色一律不恢复。")
    lines.append("补偿只提议、不自动执行：撤销与授予方向相反，误撤的代价不同。")
    return "\n".join(lines)


def _authorizer():
    from ..services.authorization import authorize
    return authorize


async def run_joinpass(bot, event, flag, *, store=None, config_store=None, bindings=None,
                       role_service=None, core=None, authorizer=None, clock=time.time) -> str:
    """人工放行一条 QQ 入群申请，并执行这条申请该有的角色变更。

    **信任锚点是配置，不是 QQ 群管理员身份。** 申请被推到 `review_channel`，就说明
    该渠道已由本群管理员认定为受信任的人工锚点；能看见的人就是该由他处理的人。
    至于他有没有资格真的执行，那是 LuckPerms（OBLP）的事，与 QQ 平台的管理员额度
    无关——五十人的工作团队，四个群各十个管理员名额根本装不下，而 OBLP 可以把节点
    发给任何一位工作人员。这两件事从头到尾都不相干。

    也正因为如此，这条命令必须自己写 `set_group_add_request`：是 **bot 的身份**在
    替那位工作人员批准，而他本人可能根本不在来源群的管理员名单里。多群共享审核
    渠道的全部意义就在这里。

    一个前置条件与谁敲命令无关：`set_group_add_request` 是 bot 自己在调，所以
    bot 账号必须是来源 QQ 群的群主或管理员。

    写角色的 `source` 是**发起命令的人**，不是系统来源：那些写操作要过他自己的
    LuckPerms 节点，不能借"系统"的名义绕过。

    目标 VRChat 群组取**当前**配置的 `default_vrc_group`，不是申请当时的那一份。
    这是有意的：配置即授权，操作者按今天的配置办事。人工放行也不再重新核验证据
    ——那是人的决定，不是程序的决定。
    """
    target = store if store is not None else admission_store
    configs = config_store if config_store is not None else group_config_store
    people = bindings if bindings is not None else _bindings()
    check = authorizer if authorizer is not None else _authorizer()
    flag = str(flag or "").strip()
    if not flag:
        return "用法：#gjoinpass <申请标识>（推送文案里那串）"
    record = target.get_pending(flag)
    if record is None:
        return "没有这条申请，或已被清理"
    config = configs.get(record.qq_group_id)
    if not config.admission_enabled:
        return (f"群 {record.qq_group_id} 的准入已关闭，未执行；"
                "如需批准请直接在 QQ 客户端操作")
    if record.state is not PendingState.PENDING:
        return f"这条申请已被处理（{record.state.value}）"

    allowed, message = await check(bot, event, "gjoinpass",
                                   target_qq_group_id=record.qq_group_id)
    if not allowed:
        return message

    binding = people.get_by_qq(record.qq_user)
    bound = binding is not None and binding.is_active
    vrc_user_id = record.parsed.vrc_user_id or (binding.vrc_user_id if bound else None)
    core_object = core if core is not None else _core()
    service = role_service if role_service is not None else RoleService(core_object)
    source = core_object.source(bot, event)
    intent = build_intent(
        flag=record.flag, admission_id=uuid.uuid4().hex, sub_type=record.sub_type,
        qq_group_id=record.qq_group_id, qq_user=record.qq_user,
        vrc_group_id=config.default_vrc_group, vrc_user_id=vrc_user_id,
        cfg=config, snapshot=None, shortfall=())

    try:
        results = await execute(intent, bot=bot, source=source, role_service=service,
                                store=target, config_store=configs, clock=clock)
    except AlreadyClaimed:
        return "这条申请已被处理过，未重试"
    except Exception as error:
        logger.warning(f"[Admission] {flag} 人工放行失败：{error}")
        return f"执行出错，未重试：{error}"

    # 批准这一步**明确失败**（对面拒绝了请求）等于没有任何副作用，认领由
    # `admission_exec` 自己放回去——那里才知道整条链有没有落下任何东西。

    audit_admission("auto", flag=record.flag, qq_group=record.qq_group_id,
                    qq_user=record.qq_user, vrc_group=config.default_vrc_group,
                    vrc_user=vrc_user_id, mode=config.enforce_mode.value,
                    verdict="manual", detail="人工放行")
    return _outcome_text(results)


async def run_joinreject(bot, event, text, *, store=None, authorizer=None) -> str:
    """人工拒绝一条 QQ 入群申请。不碰 VRChat。

    `text` 是 `<申请标识> [理由]`。理由可选，但**记下来比不记有用**：拒绝之后这条
    申请就只剩一个状态，谁拒的、为什么拒，不写就彻底没有了。理由原样存进申请记录，
    也进审计。
    """
    target = store if store is not None else admission_store
    check = authorizer if authorizer is not None else _authorizer()
    parts = str(text or "").split(maxsplit=1)
    flag = parts[0] if parts else ""
    # 换行会把推送与审计行打断，统一折成单行。
    reason = " ".join(parts[1].split()) if len(parts) > 1 else ""
    if not flag:
        return "用法：#gjoinreject <申请标识> [理由]（申请标识是推送文案里那串）"
    record = target.get_pending(flag)
    if record is None:
        return "没有这条申请，或已被清理"
    allowed, message = await check(bot, event, "gjoinreject",
                                   target_qq_group_id=record.qq_group_id)
    if not allowed:
        return message
    if record.state is not PendingState.PENDING:
        return f"这条申请已被处理（{record.state.value}）"

    token = uuid.uuid4().hex
    if not target.claim_pending(flag, token, claimed_by="manual"):
        return "这条申请已被处理，未重试"
    try:
        await bot.set_group_add_request(flag=record.flag, sub_type=record.sub_type,
                                        approve=False)
    except ActionFailed as error:
        # 对面明确拒绝：请求到过对面，没有副作用，放回认领让人能重试。
        target.release_claim(flag, token)
        return f"拒绝失败：{error}"
    except Exception as error:
        # 分不清有没有生效：保留认领，禁止重放。
        target.update_claimed(flag, token, observation="reject_outcome_unknown",
                              rejected_reason=reason or None)
        return f"拒绝结果未知，未重试：{error}"
    target.update_claimed(flag, token, state=PendingState.REJECTED,
                          disposition="manual_command",
                          rejected_reason=reason or None)
    audit_admission("review", flag=record.flag, qq_group=record.qq_group_id,
                    qq_user=record.qq_user,
                    detail="人工拒绝" + (f"：{reason}" if reason else ""))
    return (f"已拒绝 QQ {record.qq_user}（群 {record.qq_group_id}）"
            + (f"\n理由：{reason}" if reason else ""))


def _needs_attention(store, admission, sub_type):
    """这次入群是不是绕过了我们的流程，值得在审核渠道里说一声。

    会绕过的不止"手滑"：群管理员未必都是工作人员——对外合作时会给外部人员管理权限，
    他们不在工作人员的群里，也不会去看准入配置。活动需要、顺手、或者纯误点，都会
    让他们直接在客户端点同意。那一次入群我们既没有判断证据，也没有执行角色步骤，
    而且**整个过程对审核渠道完全不可见**。所以必须让它可见。

    判"是不是我们自己批的"只看申请上的处置来源：自动路径与 `#gjoinpass` 都会写，
    两者之外就是别人在客户端点的。
    """
    if sub_type not in {"approve", "invite"}:
        return False
    if not admission.linked_flag:
        return True      # 连申请都没匹配上，肯定不是我们批的
    pending = store.get_pending(admission.linked_flag)
    return getattr(pending, "disposition", None) not in {"auto", "manual_command"}


def _out_of_band_text(config, admission, event, sub_type):
    operator = getattr(event, "operator_id", None)
    how = {"approve": "QQ 管理员直接在客户端同意",
           "invite": "被邀请入群"}.get(sub_type, f"未经本 bot 的入群（{sub_type or '未知'}）")
    executed = bool(admission.granted_roles) or bool(admission.steps)
    lines = [f"⚠️ 入群绕过了准入流程：{how}",
             f"本群：{admission.qq_group_id}",
             f"成员：{admission.qq_user}",
             f"处理人：{operator or '未知'}",
             f"关联申请：{admission.linked_flag or '无（没匹配到任何申请）'}",
             f"本群模式：{config.enforce_mode.value} / {config.binding_mode.value}",
             f"角色变更：{'已记录过执行' if executed else '一步都没有执行'}"]
    if not executed:
        # 直说"这条申请已经用掉了"，别让人再敲一遍 #gjoinpass 白等。
        lines.append("这条申请已记为 approved，#gjoinpass 不会再处理它；"
                     "补角色请用 #grole，或与处理人确认是否本意。")
    return "\n".join(lines)


# 一条申请过了多久还没有结果，就认定"我们没看到结论"。
#
# 这个值没有权威来源：设计文档明说 flag 的有效期由 OneBot 实现决定、适配器不做
# 假设，要靠攒几次 expired 数据反推。24 小时是保守的初值——太短会误报，还会让
# 后来真的入群时匹配不到申请；太长则通知来得太晚，起不到提醒作用。
PENDING_TTL_SECONDS = 24 * 3600


def _default_bot():
    """取一个在线 bot。启动时可能还没有连接，所以惰性获取。"""
    import nonebot
    return next(iter(nonebot.get_bots().values()), None)


def _stamp(value):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(value)))
    except (TypeError, ValueError, OSError):
        return "未知"


def _expired_text(record):
    return "\n".join([
        "⚠️ 入群申请没有结论，已置为过期",
        f"本群：{record.qq_group_id}",
        f"申请人：{record.qq_user}",
        f"申请标识：{record.flag}",
        f"原始回答：{record.comment_raw.strip()[:200] or '（空）'}",
        f"收到时间：{_stamp(record.received_at)}",
        "我们这一侧从未看到它的结果：可能有人在客户端直接拒绝了，也可能一直没人处理。"
        "这两件事在我们视角完全一样，分不出来。",
        "若是被拒绝，那人没有进群、也没有任何角色变更；若只是没人处理，这条申请还需要一次判断。",
        "它在我们这边已过期，#gjoinpass 不会再处理它；若仍要放行，请让申请人重新申请。",
    ])


async def admission_sweep(*, store=None, config_store=None, bot=None,
                          ttl=PENDING_TTL_SECONDS, clock=time.time):
    """把长期没有结论的申请标成过期，并逐条报到审核渠道。

    **拒绝在 OneBot 侧没有任何事件。** 群管理员在客户端点了拒绝，我们这一侧什么
    也收不到——那不是漏接，是那个信号在协议里根本不存在。所以"这条被拒了"永远
    不可知，它唯一留下的痕迹就是申请一直停在 `pending`。把它扫出来并说一句，
    是唯一可行的做法，而不是可以省略的收尾。

    绕过同意与绕过拒绝都是绕过，差别只在影响：同意是一个人带着零角色进了群，
    拒绝是他从没进来、什么都没变。前者在 `process_join` 里当场就报，后者只能
    靠这里。
    """
    target = store if store is not None else admission_store
    configs = config_store if config_store is not None else group_config_store
    flipped = target.expire_pending(older_than=ttl, now=clock())
    if not flipped:
        return []
    sender = bot if bot is not None else _default_bot()
    if sender is None:
        logger.warning(f"[Admission] {len(flipped)} 条申请过期，但当前没有在线 bot，未推送")
        return flipped
    for flag in flipped:
        record = target.get_pending(flag)
        if record is None:
            continue
        config = configs.get(record.qq_group_id)
        text = _expired_text(record)
        for channel in review_targets(config, record.qq_group_id):
            await _send(sender, channel, text)
        audit_admission("review", flag=flag, qq_group=record.qq_group_id,
                        qq_user=record.qq_user, detail="申请没有结论，已过期")
    return flipped


# 列表最多显示这么多条：再多就没人看了，QQ 消息也有长度上限。
_LIST_LIMIT = 20


def _scope_groups(event, configs):
    """这次查询覆盖哪些 QQ 群：本群，加上把本群配成 `review_channel` 的群。

    审核渠道常常不是来源群。渠道里的人要能看见「我该处理哪些群的申请」，
    只能反查配置。
    """
    group_id = getattr(event, "group_id", None)
    if group_id is None:
        return []
    groups = [str(group_id)]
    for extra in configs.get_by_review_channel(str(group_id)):
        if extra not in groups:
            groups.append(extra)
    return groups


def _pending_line(record):
    declared = record.parsed.vrc_user_id or f"未解析（{record.parsed.kind.value}）"
    return (f"{record.flag}｜群 {record.qq_group_id}｜QQ {record.qq_user}"
            f"｜{declared}｜{_stamp(record.received_at)}")


def _admission_lines(record):
    lines = [f"准入记录：{record.admission_id}",
             f"状态：{record.state.value}｜关联强度：{record.link.value}"
             f"｜关联申请：{record.linked_flag or '无'}",
             f"VRChat：{record.vrc_user_id or '未知'} / {record.vrc_group_id or '未知'}"
             f"｜进入方式：{record.entry_path}"]
    if record.joined_at:
        lines.append(f"入群时刻：{_stamp(record.joined_at)}")
    if record.revoked_at:
        lines.append(f"失效时刻：{_stamp(record.revoked_at)}"
                     f"｜原因：{record.end_reason or '未记录'}")
    granted = "、".join(f"{item.get('op')} {item.get('role_id')}"
                        for item in record.granted_roles) or "无"
    lines.append(f"实际执行过的角色变更：{granted}")
    lines.append(f"宣告需要的角色：{'、'.join(record.needed_roles) or '无'}")
    if record.steps:
        lines.append("步骤：")
        for step in record.steps:
            reason = step.get("reason")
            lines.append(f"  {step.get('seq')}. {step.get('action')}"
                         f" → {step.get('status')}" + (f"（{reason}）" if reason else ""))
    return lines


def _flag_lines(target, flag):
    pending = target.get_pending(flag)
    if pending is None:
        return ["没有这条申请，或已被清理"]
    lines = [f"申请 {pending.flag}",
             f"来自群 {pending.qq_group_id}，申请人 {pending.qq_user}",
             f"收到时间：{_stamp(pending.received_at)}",
             f"原始回答：{pending.comment_raw.strip()[:200] or '（空）'}",
             f"解析结果：{pending.parsed.kind.value}"
             f"（{pending.parsed.vrc_user_id or '无标识'}"
             f"，来源 {pending.parsed.source_kind or '无'}）",
             f"状态：{pending.state.value}｜处置：{pending.disposition or '未记录'}",
             f"推送去向：{'、'.join(pending.review_channel) or '回退本群'}"]
    if pending.observation:
        lines.append(f"备注：{pending.observation}")
    if pending.rejected_reason:
        lines.append(f"拒绝理由：{pending.rejected_reason}")
    record = target.admission_for_flag(flag)
    lines.extend(_admission_lines(record) if record is not None
                 else ["准入记录：无（还没建立，或关联强度不足）"])
    return lines


def _person_lines(target, configs, event, qq_user):
    groups = _scope_groups(event, configs)
    if not groups:
        return ["请在群里执行这条命令"]
    scope = "、".join(groups)
    records = target.admissions_matching(qq_user=qq_user, qq_group_ids=groups)
    mine = [item for item in target.pending_matching(qq_group_ids=groups,
                                                     states={PendingState.PENDING})
            if item.qq_user == qq_user]
    if not records and not mine:
        return [f"QQ {qq_user} 在这些群里没有准入记录（范围：{scope}）"]
    lines = [f"QQ {qq_user} 的记录（范围：{scope}）"]
    if mine:
        lines.append("待处理的申请：")
        lines.extend(_pending_line(item) for item in mine)
    if records:
        lines.append("准入记录：")
        for record in records:
            lines.append(f"群 {record.qq_group_id}｜{record.admission_id}"
                         f"｜{record.state.value}｜{_stamp(record.created_at)}")
    lines.append("明细：#gjoinlog <申请标识>")
    return lines


async def run_joinlist(bot, event, *, store=None, config_store=None, authorizer=None):
    """列出待处理的入群申请。

    推送滚走以后，这条命令是唯一能回答「现在还有几条卡着」的地方。
    """
    target = store if store is not None else admission_store
    configs = config_store if config_store is not None else group_config_store
    check = authorizer if authorizer is not None else _authorizer()
    allowed, denial = await check(bot, event, "gjoinlist")
    if not allowed:
        return denial
    groups = _scope_groups(event, configs)
    if not groups:
        return "请在群里执行这条命令"
    pending = target.pending_matching(qq_group_ids=groups, states={PendingState.PENDING})
    if not pending:
        return f"没有待处理的入群申请（范围：{'、'.join(groups)}）"
    lines = [f"待处理的入群申请共 {len(pending)} 条，最久的排在最前"]
    lines.extend(_pending_line(record) for record in pending[:_LIST_LIMIT])
    if len(pending) > _LIST_LIMIT:
        lines.append(f"只显示最早的 {_LIST_LIMIT} 条")
    lines.append("查看详情：#gjoinlog <申请标识>")
    return "\n".join(lines)


async def run_joinlog(bot, event, text, message=None, *, store=None, config_store=None,
                      authorizer=None):
    """查一条申请，或者查一个人的准入记录。

    两种查法的授权依据不同：

    - 按申请标识查：标识本身就是凭据。设计里「分发即授权」——谁能拿到这串，
      谁就能处理。`#gjoinpass` 用的是同一条规矩。
    - 按 QQ 号查：QQ 号可以枚举，所以必须按范围限制。只查本群，以及把本群配成
      `review_channel` 的那些群。
    - 标识优先：标识可能本身就是纯数字，所以先按标识查，查不到才当 QQ 号。
    """
    target = store if store is not None else admission_store
    configs = config_store if config_store is not None else group_config_store
    check = authorizer if authorizer is not None else _authorizer()
    allowed, denial = await check(bot, event, "gjoinlog")
    if not allowed:
        return denial
    token = str(text or "").strip()
    at_qq = extract_at_qq(message) if message is not None else None
    if at_qq:
        return "\n".join(_person_lines(target, configs, event, at_qq))
    if not token:
        return "用法：#gjoinlog <申请标识>，或 #gjoinlog @某人"
    # 申请标识常常就是一串纯数字。它本身就是凭据，不能因为"看起来像 QQ 号"
    # 就被挤到按人查询那条路上。先按标识查一次：真的存在就按标识答。
    if target.get_pending(token) is not None:
        return "\n".join(_flag_lines(target, token))
    if token.isdecimal():
        return "\n".join(_person_lines(target, configs, event, token))
    return "\n".join(_flag_lines(target, token))


def _mismatch_text(record, confirmed_vrc_user_id):
    return "\n".join([
        "⚠️ 账号验证通过的身份与准入记录不一致",
        f"本群：{record.qq_group_id}",
        f"申请人：{record.qq_user}",
        f"准入时的身份：{record.vrc_user_id}",
        f"刚验证通过的身份：{confirmed_vrc_user_id}",
        f"关联申请：{record.linked_flag or '无'}",
        f"准入状态：{record.state.value}",
        "机器人按准入时的身份授予了角色。这次验证证明的是另 1 个账号。",
        "不自动修正。猜哪个身份才对，代价是把角色加到或撤到错的人身上。请人工核对。",
    ])


async def report_identity_mismatch(bot, *, qq_user, vrc_user_id, store=None,
                                   config_store=None):
    """`#confirm` 验证通过的身份与准入记录里的身份不一致时，报到审核渠道。

    两条身份来自不同时刻。准入记录记的是申请时声明（或从旧绑定继承）的那 1 个。
    绑定记的是刚刚用 Bio 验证码证明过的那 1 个。

    两者不同，意味着 B2 那条已知弱点被用上了：有人拿别人的 `usr_` 进了群，
    角色加在那个账号上，事后验证的是自己的真账号。系统此刻同时握着这 2 个事实，
    之前却没有地方把它们并排看一眼。

    **只报告，不修正。** 自动修正等于猜哪个身份才是对的。猜错的代价是把角色从
    无关的人身上撤掉，或者给错的人加角色。

    逐条发给各自的审核渠道，不合并成 1 条：不同 QQ 群的审核渠道不该看到别的群的
    申请人信息。
    """
    target = store if store is not None else admission_store
    configs = config_store if config_store is not None else group_config_store
    mismatched = [record for record in target.open_admissions(qq_user)
                  if record.vrc_user_id and record.vrc_user_id != vrc_user_id]
    if not mismatched:
        return []
    for record in mismatched:
        config = configs.get(record.qq_group_id)
        text = _mismatch_text(record, vrc_user_id)
        for channel in review_targets(config, record.qq_group_id):
            await _send(bot, channel, text)
        audit_admission("review", flag=record.linked_flag, qq_group=record.qq_group_id,
                        qq_user=qq_user, vrc_group=record.vrc_group_id,
                        vrc_user=vrc_user_id,
                        detail=f"绑定身份 {vrc_user_id} 与准入身份 {record.vrc_user_id} 不一致")
    return mismatched


async def run_joinrecover(bot, event, flag, *, store=None, authorizer=None) -> str:
    """把一条卡住的申请解锁，让它回到可处理状态。

    只清认领，不推断结果。认领是在说「这条可能已经动过，别重放」，这个判断只有
    人能下——调用它的人必须先去核对现实：这人到底进没进来。
    """
    target = store if store is not None else admission_store
    check = authorizer if authorizer is not None else _authorizer()
    flag = str(flag or "").strip()
    if not flag:
        return "用法：#gjoinrecover <申请标识>"
    pending = target.get_pending(flag)
    if pending is None:
        return "没有这条申请，或已被清理"
    allowed, denial = await check(bot, event, "gjoinrecover",
                                  target_qq_group_id=pending.qq_group_id)
    if not allowed:
        return denial
    if pending.state is not PendingState.PENDING:
        return f"这条申请已是终态（{pending.state.value}），不需要解锁"
    if not pending.claim:
        return "这条申请没有卡住，直接用 #gjoinpass 或 #gjoinreject 处理"
    if not target.release_claim(flag, pending.claim.get("token")):
        return "解锁失败，请重试"
    audit_admission("review", flag=flag, qq_group=pending.qq_group_id,
                    qq_user=pending.qq_user, detail="人工解锁卡住的认领")
    return "\n".join([
        f"已解锁 {flag}（来自群 {pending.qq_group_id}，申请人 {pending.qq_user}）",
        "按你核对的结果选下一步：",
        "1. 这人已在 VRChat 群组里：用 #grole 补角色，不要重复批准。",
        "2. 这人不在：用 #gjoinpass 重新批准，或用 #gjoinreject 拒绝。",
    ])


async def _send(bot, target, text):
    """发纯文本。

    刻意不直接把字符串交给 `send_group_msg`：NoneBot 会把它当 CQ 码解析，而
    申请回答是**申请人自己填的**。里面写一句 `[CQ:at,qq=all]` 就等于让陌生人
    在管理处里 @ 全体。这里强制成纯文本段。
    """
    try:
        await bot.send_group_msg(group_id=int(target),
                                 message=Message(MessageSegment.text(text)))
    except Exception as error:
        logger.warning(f"[Admission] 推送失败 group={target}: {error}")


def _register_sweep():
    """过期扫描必须真的跑起来。

    `expire_pending` 之前没有任何调用者——申请永远不会过期，"拒绝"这条完全不可
    观测的路径也就永远不留痕迹。注册失败要吵，不能静默：那意味着绕过拒绝的通知
    彻底不会出现。
    """
    try:
        from nonebot import get_driver
        get_driver()      # 没有初始化的 NoneBot 就没有调度器，这是前置条件不是异常
    except Exception:
        # 单测直接加载插件时走这里：那里既没有调度器也没有在线 bot，注册没有意义。
        # 生产路径上 driver 一定已经起来了（宿主先 init 再 load_plugin）。
        logger.debug("[Admission] NoneBot 未初始化，跳过过期扫描任务注册")
        return
    try:
        from ..services.scheduler_service import scheduler_service
        scheduler_service.add_interval_task(func=admission_sweep, minutes=30,
                                            task_id="admission_expire_sweep",
                                            force_replace=True)
        logger.info("[Admission] 已注册过期扫描任务（每 30 分钟）")
    except Exception as error:
        logger.error(f"[Admission] 过期扫描任务注册失败，绕过拒绝的通知不会出现：{error}")


_register_sweep()
