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

from nonebot import logger, on_request
from nonebot.adapters.onebot.v11 import Bot, GroupRequestEvent, Message, MessageSegment

from ..services.admission_evidence import (
    Evidence, RoleSnapshot, evaluate, membership_observation,
)
from ..services.admission_exec import AlreadyClaimed, execute
from ..services.admission_intent import build_intent, review_targets
from ..services.admission_parse import parse_identity
from ..services.admission_store import (
    PendingRequest, admission_store, apply_transition,
)
from ..services.admission_types import (
    EvidenceKind, ParseKind, PendingState, StepStatus, TriggerKind, Verdict,
)
from ..services.audit import audit_admission
from ..services.group_config import EnforceMode, group_config_store
from ..services.group_roles import RoleError, RoleService

# `..services.vrc_adapter` 与 `..services.user_binding` **刻意不做顶层导入**：
# 前者在导入期就要一个真实的 OBLP 与 VRC 客户端工厂，后者导入即注册清理任务。
# 两者都只在这条流程真的要用时才取，测试也因此不必启动完整运行时。

group_request = on_request(priority=5, block=False)


@group_request.handle()
async def handle_group_request(bot: Bot, event: GroupRequestEvent):
    await process_request(bot, event)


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
