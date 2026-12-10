"""把"该做什么"从"怎么做"里分出来。纯函数：不读盘、不碰网络、不碰 NoneBot。

这里的产物是 `Intent`——一次准入打算执行哪些步骤、缺口是什么、依据的配置是
哪一版。执行由 `admission_exec` 负责，本模块不执行任何东西。

两条设计判据落在这一层：

- **一个角色一步，不是整个列表一步。** `auto_roles.add = [A, B]` 展开成两个
  `role_add` 步骤，单步失败时才能精确说出"A 成了、B 没成"，而不是笼统的
  "加角色失败"。
- **前置条件分两档。** 早期设计给每个步骤一个 `requires` 字段，但 `role_remove`
  同时依赖 `qq_admit`（**必须成功**）和各个 `role_add`（**只需结果已知**）——
  一个字段表达不了两种档位。所以前置条件改成逐条带档位。
"""

from dataclasses import dataclass, field
import hashlib
import json
from typing import Optional, Tuple

from .admission_evidence import baseline_roles
from .admission_types import DepLevel, EvidenceKind, StepKind
from .group_config import GroupConfig

# 每种步骤必须带的参数。缺了或多了都当场报错，不留到执行时才发现。
_STEP_PARAMS = {
    StepKind.QQ_ADMIT: frozenset({"flag", "sub_type"}),
    StepKind.ROLE_ADD: frozenset({"role_id"}),
    StepKind.ROLE_REMOVE: frozenset({"role_id"}),
}


@dataclass(frozen=True)
class Need:
    """一条前置条件：第几步、要满足到哪一档。"""

    seq: int
    level: DepLevel

    def __post_init__(self):
        if not isinstance(self.level, DepLevel):
            raise ValueError("前置条件的档位必须是 DepLevel")
        if type(self.seq) is not int or self.seq < 0:
            raise ValueError("前置步骤序号必须是非负整数")


@dataclass(frozen=True)
class Step:
    kind: StepKind
    params: dict
    needs: Tuple[Need, ...] = ()

    def __post_init__(self):
        if not isinstance(self.kind, StepKind):
            raise ValueError("步骤类型必须是 StepKind")
        if set(self.params) != _STEP_PARAMS[self.kind]:
            raise ValueError(f"{self.kind.value} 步骤的参数必须是 "
                             + ", ".join(sorted(_STEP_PARAMS[self.kind])))

    def preview(self) -> str:
        if self.kind is StepKind.QQ_ADMIT:
            return "批准 QQ 入群申请"
        role_id = self.params["role_id"]
        return ("授予角色 " if self.kind is StepKind.ROLE_ADD else "撤销角色 ") + role_id


@dataclass(frozen=True)
class Intent:
    """一次准入的完整意图。`admission_id` 在首笔写入前生成，不是执行完才补。"""

    flag: str
    admission_id: str
    sub_type: str
    qq_group_id: str
    qq_user: str
    vrc_group_id: Optional[str]
    vrc_user_id: Optional[str]
    steps: Tuple[Step, ...]
    shortfall: Tuple[EvidenceKind, ...]      # 证据缺口，用于文案与审计
    needed: Tuple[str, ...]                  # 宣告需要的角色（补偿按它判共享）
    cfg_digest: str                          # 执行前比对配置有没有变

    def __post_init__(self):
        if not self.steps:
            raise ValueError("意图不能没有步骤")
        if self.steps[0].kind is not StepKind.QQ_ADMIT:
            raise ValueError("第一步必须是批准 QQ 申请：其余步骤都依赖它")
        for index, step in enumerate(self.steps):
            for need in step.needs:
                # 依赖靠后的步骤会让执行器互相等待，而且逻辑上就是循环。
                if need.seq >= index:
                    raise ValueError("前置步骤必须在当前步骤之前")

    def add_roles(self) -> Tuple[str, ...]:
        return tuple(s.params["role_id"] for s in self.steps if s.kind is StepKind.ROLE_ADD)

    def remove_roles(self) -> Tuple[str, ...]:
        return tuple(s.params["role_id"] for s in self.steps if s.kind is StepKind.ROLE_REMOVE)

    def preview(self) -> str:
        """给人看的说明。不含任何凭据，也不下结论。"""
        lines = [f"申请标识：{self.flag}",
                 f"来源 QQ 群：{self.qq_group_id}",
                 f"申请人：{self.qq_user}",
                 f"目标 VRChat 群组：{self.vrc_group_id or '未绑定'}",
                 f"VRChat 用户：{self.vrc_user_id or '未解析'}"]
        add, remove = self.add_roles(), self.remove_roles()
        if add:
            lines.append("准入时授予：" + "、".join(add))
        if remove:
            lines.append("准入时撤销：" + "、".join(remove))
        if self.shortfall:
            lines.append("证据缺口：" + "、".join(item.value for item in self.shortfall))
        return "\n".join(lines)


def build_steps(cfg: GroupConfig, *, flag: str, sub_type: str) -> Tuple[Step, ...]:
    """顺序固定：先 `qq_admit`，再所有 `add`，最后所有 `remove`。

    **不用当前角色快照做预过滤。** 快照只说明"此刻"的状态，而这一步之后状态
    还会变；"该跳过哪个步骤"要由执行器每次读回后判，不能拿旧快照提前决定。
    所以本函数只看配置，`snapshot` 只参与 `needed_roles`。
    """
    steps = [Step(StepKind.QQ_ADMIT, {"flag": flag, "sub_type": sub_type})]
    admit = Need(0, DepLevel.MUST_SUCCEED)
    added = []
    for role_id in cfg.auto_roles.get("add", []):
        added.append(len(steps))
        steps.append(Step(StepKind.ROLE_ADD, {"role_id": role_id}, (admit,)))
    # 撤销只要求前面的授予"结果已知"：授予失败可以照常撤销，但授予结果未知时
    # 读回的 before/after 已不可信，必须跳过。
    known = tuple(Need(seq, DepLevel.MUST_BE_KNOWN) for seq in added)
    for role_id in cfg.auto_roles.get("remove", []):
        steps.append(Step(StepKind.ROLE_REMOVE, {"role_id": role_id}, (admit,) + known))
    return tuple(steps)


def needed_roles(cfg: GroupConfig, snapshot=None) -> Tuple[str, ...]:
    """本次准入**宣告**需要哪些角色：配置里要加的 + 入组自动授予的基线。

    补偿判定必须用这个，不能用"实际执行过哪些"：B 群沿用了 A 群授予的角色但
    自己从未写过 `role_add` 时，B 的实测差量是空的——按差量判会以为没人需要
    这个角色，于是把 B 还在用的角色撤掉。

    基线未知（缺 `isAddedOnJoin` 证据）时只取配置里的那几个，并把"未知"留给
    调用方记档，不按"没写就是不自动授予"猜。
    """
    declared = set(cfg.auto_roles.get("add", []))
    baseline = baseline_roles(snapshot) if snapshot is not None else None
    if baseline is not None:
        declared |= set(baseline)
    return tuple(sorted(declared))


def cfg_digest(cfg: GroupConfig) -> str:
    """执行前比对配置有没有变。

    包含 `binding_mode` 与 `review_channel`，不只是设计文档列的那三个：门槛和
    推送目标也是决策依据的一部分，执行中途被改掉同样要中止。
    """
    payload = json.dumps({
        "enforce_mode": cfg.enforce_mode.value,
        "binding_mode": cfg.binding_mode.value,
        "auto_roles": {key: list(cfg.auto_roles.get(key, [])) for key in ("add", "remove")},
        "review_channel": list(cfg.review_channel),
    }, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def review_targets(cfg: GroupConfig, qq_group_id) -> Tuple[str, ...]:
    """这条申请推到哪。

    `review_channel` 为空才回退到本群；配了多个就逐项发——一条申请可能既该进
    管理处也该留在本群。重复的取值要去掉，否则同一条申请会在同一个地方出现两次。
    四个群都指向同一个管理处时不算重复：那是四个不同的人。
    """
    configured = tuple(dict.fromkeys(str(item) for item in cfg.review_channel))
    return configured or (str(qq_group_id),)


def build_intent(*, flag: str, admission_id: str, sub_type: str, qq_group_id: str,
                 qq_user: str, vrc_group_id: Optional[str], vrc_user_id: Optional[str],
                 cfg: GroupConfig, snapshot=None,
                 shortfall=()) -> Intent:
    return Intent(
        flag=flag, admission_id=admission_id, sub_type=sub_type,
        qq_group_id=str(qq_group_id), qq_user=str(qq_user), vrc_group_id=vrc_group_id,
        vrc_user_id=vrc_user_id,
        steps=build_steps(cfg, flag=flag, sub_type=sub_type),
        shortfall=tuple(shortfall),
        needed=needed_roles(cfg, snapshot),
        cfg_digest=cfg_digest(cfg))
