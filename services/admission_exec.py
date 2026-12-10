"""按序执行一次准入。任务是"如实记录发生了什么"，不是"保证全部成功"。

三条判据落在这一层：

- **单步失败不中止、不重放、不回滚。** `group_roles` 自己就写明了"仅执行一次
  单角色变更；非原子操作"。在这套 API 上承诺"全有或全无"等于承诺做不到的事。
- **前置不满足记 `skipped`，不是 `failed`。** 角色已在目标状态、配置中途被改、
  批准没成功——这些都是"没做"，不是"做坏了"。写成失败会让人去找一个不存在的故障。
- **每一步结束立即持久化。** 进程在角色写入之后、下一步之前中断时，
  "已写入内存但未落盘"等于那段事实丢了。

本模块是唯一接触 `RoleService` 与 `bot.set_group_add_request` 的地方。准入代码
不自己拼 `CoreRequest`：那既绕过固定入口，也让"配置即授权"的论证落空。
"""

import time
import uuid
from dataclasses import dataclass
from typing import List, Optional

from nonebot import logger
from nonebot.adapters.onebot.v11 import ActionFailed

from .admission_intent import Intent, cfg_digest
from .admission_store import AdmissionStore, admission_store, apply_transition
from .admission_types import (
    AdmissionState, CompensationStatus, DepLevel, StepKind, StepStatus,
)
from .group_roles import RoleError, RoleUnchanged

_ROLE_OP = {StepKind.ROLE_ADD: "add", StepKind.ROLE_REMOVE: "remove"}


@dataclass(frozen=True)
class Compensation:
    role_id: str
    status: CompensationStatus
    reason: Optional[str] = None


def plan_compensation(admission, *, current_roles, shared) -> List[Compensation]:
    """离群之后，哪些角色该被提议撤掉。

    **只看本次准入授予过的（`op == add`）。** 被本次准入撤销过的角色一个都不
    恢复：当初撤它是有原因的，那个原因很可能与这个人退不退群无关，恢复它不是
    补偿，是越权复权。

    `current_roles` 为 `None` 表示读不到，此时一律记 `OUTCOME_UNKNOWN`——
    拿"读不到"当"已经不在"会让我们跳过本该处理的角色。

    `shared(role_id)` 回答"除了这一条之外，还有没有仍然有效的准入宣告需要它"。
    这个判断必须按**宣告**而不是按实测差量：B 群沿用了 A 群授的角色但自己没写过
    `role_add` 时，B 的差量是空的，按差量判就会把 B 还在用的角色撤掉。
    """
    result: List[Compensation] = []
    for item in getattr(admission, "granted_roles", ()) or ():
        if item.get("op") != "add":
            continue                      # 撤销过的绝不恢复
        role_id = item.get("role_id")
        if not role_id:
            continue
        if current_roles is None:
            result.append(Compensation(role_id, CompensationStatus.OUTCOME_UNKNOWN,
                                       "读不到当前角色集合"))
        elif role_id not in current_roles:
            result.append(Compensation(role_id, CompensationStatus.ALREADY_ABSENT,
                                       "已不在角色集合"))
        elif shared(role_id):
            result.append(Compensation(role_id, CompensationStatus.NEEDS_REVIEW,
                                       "另有仍在有效的准入宣告需要它"))
        else:
            result.append(Compensation(role_id, CompensationStatus.PROPOSED))
    return result


class AlreadyClaimed(RuntimeError):
    """这条申请已经被别人认领。

    不重试：两个入口同时处理同一次准入，就会各自写一半角色。
    """


@dataclass(frozen=True)
class StepResult:
    seq: int
    action: StepKind
    status: StepStatus
    reason: Optional[str] = None
    observed: Optional[dict] = None
    at: float = 0.0

    def as_dict(self) -> dict:
        return {"seq": self.seq, "action": self.action.value,
                "status": self.status.value, "reason": self.reason,
                "observed": dict(self.observed) if self.observed else None,
                "at": self.at}


def _halt_reason(config) -> Optional[str]:
    """整族停用的条件：命中就中止剩余**全部**步骤。

    只放"这个群不做了"这一类。"某个角色被移出配置"不是这种——它只该让那一步
    停下，后面的撤销没理由跟着停。
    """
    if not config.admission_enabled:
        return "本群已关闭准入"
    return None


def _step_gate(config, step) -> Optional[str]:
    """这一步现在还该不该做。

    整体配置是否被改过由 `execute` 在动手之前比一次 `cfg_digest` 判定，不在这里
    重复。这里要挡的是执行途中被改：管理员把某个角色从 `auto_roles` 里删掉，
    那一刻这条步骤就该停，而不是照配置的老样子执行。
    """
    if step.kind is StepKind.ROLE_ADD:
        if step.params["role_id"] not in config.auto_roles.get("add", []):
            return "角色已不在 auto_roles.add 里"
    if step.kind is StepKind.ROLE_REMOVE:
        if step.params["role_id"] not in config.auto_roles.get("remove", []):
            return "角色已不在 auto_roles.remove 里"
    return None


def _prerequisite(step, results: List[StepResult]) -> Optional[str]:
    for need in step.needs:
        if need.seq >= len(results):
            return "前置步骤未执行"
        prior = results[need.seq]
        if need.level is DepLevel.MUST_SUCCEED and prior.status is not StepStatus.SUCCEEDED:
            return f"前置步骤 {need.seq} 未成功（{prior.status.value}）"
        if need.level is DepLevel.MUST_BE_KNOWN and prior.status is StepStatus.OUTCOME_UNKNOWN:
            # 前置结果未知时，读回的 before/after 已不可信，必须跳过。
            return f"前置步骤 {need.seq} 结果未知"
    return None


def _persist(store, admission, result: StepResult, step, intent: Intent):
    """每一步结束就落盘。还没有准入记录时（批准之前或批准失败）无处可写。"""
    if admission is None:
        return
    admission.steps.append(result.as_dict())
    if result.status is StepStatus.SUCCEEDED and step.kind in _ROLE_OP:
        admission.granted_roles.append({"role_id": step.params["role_id"],
                                        "op": _ROLE_OP[step.kind], "at": result.at})
    admission.needed_roles = list(intent.needed)
    store.put_admission(admission)


async def _admit(index, step, intent, bot, store, token, clock):
    """批准 QQ 入群申请。走 OneBot API，不经 Core。"""
    try:
        await bot.set_group_add_request(flag=step.params["flag"],
                                        sub_type=step.params["sub_type"], approve=True)
    except ActionFailed as error:
        # OneBot 实现明确拒绝：请求到过对面，没有产生副作用。
        return StepResult(index, step.kind, StepStatus.FAILED,
                          f"批准被拒绝：{error}", None, clock()), None
    except Exception as error:
        # 分不清"没发出去"还是"发出去了没回音"。记未知，禁止重放。
        return StepResult(index, step.kind, StepStatus.OUTCOME_UNKNOWN,
                          f"批准结果未知：{error}", None, clock()), None
    try:
        recorded = await apply_transition(
            "approval_ack", bot_id=str(getattr(bot, "self_id", "")),
            qq_group_id=intent.qq_group_id, qq_user=intent.qq_user,
            flag=intent.flag,
            payload={"token": token, "vrc_group_id": intent.vrc_group_id,
                     "vrc_user_id": intent.vrc_user_id,
                     "entry_path": "auto", "disposition": "auto"},
            store=store, now=clock())
    except Exception as error:
        # 批准已经发出去了。从这一刻起任何异常都不能演成"什么都没做成"——
        # 那会让 execute 释放认领，允许重放一次可能已经生效的批准。
        logger.warning(f"[Admission] {intent.flag} 批准后写记录失败：{error}")
        return StepResult(index, step.kind, StepStatus.OUTCOME_UNKNOWN,
                          f"批准已生效，但准入记录没写成（{error}），请核对；勿重放",
                          None, clock()), None
    if not recorded:
        # 批准这一步已经成功了，只是记录没建起来。所以这里是"结果未知"而不是
        # "失败"：QQ 那边人可能已经进来了。
        return StepResult(index, step.kind, StepStatus.OUTCOME_UNKNOWN,
                          "批准已生效，但准入记录没建立，请核对；勿重放", None, clock()), None
    try:
        admission = store.find_admission(
            intent.qq_group_id, intent.qq_user,
            state={AdmissionState.AWAITING_JOIN, AdmissionState.ACTIVE})
    except Exception as error:
        # 记录可能已经写进去了（甚至已经落盘），只是没读回来。同样不许重放。
        logger.warning(f"[Admission] {intent.flag} 批准后读记录失败：{error}")
        return StepResult(index, step.kind, StepStatus.OUTCOME_UNKNOWN,
                          f"批准已生效，但准入记录没读到（{error}），请核对；勿重放",
                          None, clock()), None
    return StepResult(index, step.kind, StepStatus.SUCCEEDED, None, None, clock()), admission


async def _change_role(index, step, intent, source, role_service, clock):
    if not intent.vrc_group_id or not intent.vrc_user_id:
        return StepResult(index, step.kind, StepStatus.SKIPPED,
                          "没有目标群组或身份，无法改角色", None, clock())
    op = _ROLE_OP[step.kind]
    role_id = step.params["role_id"]
    try:
        # 自动路径只按 ID 解析：名字回退可以被人改名冒充。
        plan = await role_service.prepare(source, intent.vrc_group_id, intent.vrc_user_id,
                                          role_id, op, strict_id=True)
    except RoleUnchanged as error:
        # 已经在目标状态：没做，但什么都没坏。
        return StepResult(index, step.kind, StepStatus.SKIPPED, str(error), None, clock())
    except RoleError as error:
        # 配置失效、角色不存在、不是群成员：原因确知，这一步确实没做。
        return StepResult(index, step.kind, StepStatus.FAILED, str(error), None, clock())
    try:
        result, note = await role_service.apply(source, plan)
    except Exception as error:
        return StepResult(index, step.kind, StepStatus.OUTCOME_UNKNOWN,
                          f"执行后无法判定：{error}", None, clock())
    if result.status == "succeeded" and result.delivery_status == "allowed":
        status = StepStatus.SUCCEEDED
    elif result.execution_evidence == "unknown":
        status = StepStatus.OUTCOME_UNKNOWN
    else:
        status = StepStatus.FAILED
    # 读回不一致（"可能有外部并发"）必须透传进 reason，不能吞。
    return StepResult(index, step.kind, status, note,
                      {"status": result.status, "evidence": result.execution_evidence,
                       "delivery": result.delivery_status}, clock())


def _release_if_harmless(store, intent, results, admission, token) -> bool:
    """只有「确定什么都没做成」才把认领放回去。

    两条都成立才放：没有建立准入记录，且没有任何步骤落到「结果未知」。

    结果未知意味着请求可能已经生效，那时保留认领就是在说「这条可能已经动过，
    别重放」。这个判断不能由代码替人做——所以保留下来，交给 `#gjoinrecover`。
    """
    if admission is not None:
        return False
    if any(item.status is StepStatus.OUTCOME_UNKNOWN for item in results):
        return False
    return store.release_claim(intent.flag, token)


async def execute(intent: Intent, *, bot, source, role_service, store: AdmissionStore = None,
                  config_store=None, clock=time.time) -> List[StepResult]:
    """认领 → 按序执行 → 逐步持久化。

    `role_service` 是 `services/group_roles.RoleService` 的实例；`source` 必须是
    系统来源（`SystemSource`），它决定这次写是谁发起的，并进审计。
    """
    if not isinstance(intent, Intent):
        raise ValueError("execute 只接受 Intent")
    target = store if store is not None else admission_store
    if config_store is None:
        from .group_config import group_config_store
        config_store = group_config_store

    # 执行前比一次配置指纹：已经变了就一步都不做，连认领都不做。
    # 认领之后再发现"配置早就不一样了"，只会留下一条永远没人收尾的记录。
    if intent.cfg_digest != cfg_digest(config_store.get(intent.qq_group_id)):
        reason = "配置在组装意图之后已变更，未执行任何步骤"
        return [StepResult(index, step.kind, StepStatus.SKIPPED, reason, None, clock())
                for index, step in enumerate(intent.steps)]

    # 首笔外部写入之前原子认领：失败即"已被别人处理"，不重试。
    token = uuid.uuid4().hex
    if not target.claim_pending(intent.flag, token, claimed_by="admission"):
        raise AlreadyClaimed(intent.flag)

    results: List[StepResult] = []
    admission = None
    halt = None
    try:
        for index, step in enumerate(intent.steps):
            config = config_store.get(intent.qq_group_id)
            if halt is None:
                halt = _halt_reason(config)
            # 角色被移出配置只影响这一步；整族停用才影响后面全部。
            reason = halt if halt is not None else _step_gate(config, step)
            if reason is None:
                reason = _prerequisite(step, results)
            if reason is not None:
                result = StepResult(index, step.kind, StepStatus.SKIPPED, reason, None, clock())
            elif step.kind is StepKind.QQ_ADMIT:
                result, admission = await _admit(index, step, intent, bot, target, token, clock)
            elif step.kind in _ROLE_OP:
                result = await _change_role(index, step, intent, source, role_service, clock)
            else:
                raise ValueError("未知的步骤类型: " + str(step.kind))
            results.append(result)
            _persist(target, admission, result, step, intent)
            logger.info(f"[Admission] {intent.flag} 步骤 {index} {step.kind.value} "
                        f"→ {result.status.value}")
    except Exception:
        # 异常可能落在任何一步：只要没有「结果未知」，就等于什么都没做成。
        _release_if_harmless(target, intent, results, admission, token)
        raise
    _release_if_harmless(target, intent, results, admission, token)
    return results
