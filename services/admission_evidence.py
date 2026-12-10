"""证据与判定：这个 QQ 群认不认这份证据。

两条过滤维度**故意不同**，混起来就会张冠李戴：

- 声明与所有权按**身份**归类 —— 同一个 `usr_` 的证到哪都算数
- 成员关系按 **(身份, 目标群组)** 过滤 —— A 群的在组事实不能替 B 群作证

`RoleSnapshot` 不是证据。它回答"他现在是什么状态、该给他什么"，不回答
"凭什么相信他是他"。把角色表塞进证据会引出"角色多给了一个算不算证据更强"
这种无意义的问题。

**声明冲突（同一 QQ 在不同群声明的 `usr_` 不一致）不在这里判。** 它要按
QQ 号比对、且属于流程 ① 的中断（任何模式都拦），而 `evaluate` 拿不到 QQ 号。
放在这里判会让"证据等级"和"身份冲突"两件事纠缠在一起。
"""

from dataclasses import dataclass
from typing import List, Optional, Tuple

from .admission_types import EvidenceKind, Verdict
from .group_config import BindingMode


# 每种证据允许出现的观察值。封闭词表：拼错不会静默走错分支，而是当场报错。
OBSERVATIONS = {
    EvidenceKind.DECLARATION: frozenset({"declared"}),
    # member  = 确认在组内
    # absent  = 不在组内（含 invited / requested / inactive）→ 是可以补的缺口
    # blocked = banned / userblocked → 是明确否定，不是缺口
    # unknown = 查询失败 → 问不出来
    EvidenceKind.MEMBERSHIP: frozenset({"member", "absent", "blocked", "unknown"}),
    # verified = Bio 里的验证码对得上
    # absent   = 没有可用的验证（没做，或做了但对不上）
    # unknown  = 查询失败
    EvidenceKind.OWNERSHIP: frozenset({"verified", "absent", "unknown"}),
}

# 这一档门槛需要哪几种证据。B2 = B1 + 成员，B3 = B2 + 所有权。
_REQUIRED_KINDS = {
    BindingMode.B1: (EvidenceKind.DECLARATION,),
    BindingMode.B2: (EvidenceKind.DECLARATION, EvidenceKind.MEMBERSHIP),
    BindingMode.B3: (EvidenceKind.DECLARATION, EvidenceKind.MEMBERSHIP, EvidenceKind.OWNERSHIP),
}

# 每种证据"算数"的观察值 / "明确没有"的观察值。
_POSITIVE = {
    EvidenceKind.DECLARATION: frozenset({"declared"}),
    EvidenceKind.MEMBERSHIP: frozenset({"member"}),
    EvidenceKind.OWNERSHIP: frozenset({"verified"}),
}
_ABSENT = {
    EvidenceKind.DECLARATION: frozenset(),
    EvidenceKind.MEMBERSHIP: frozenset({"absent"}),
    EvidenceKind.OWNERSHIP: frozenset({"absent"}),
}
# 出现即视为"有矛盾"的观察值。只看 membership：Bio 里没找到验证码是"还没做"，
# 不是"他在冒充别人"，那是缺口不是矛盾。
_CONTRADICTORY = frozenset({"blocked"})

# 一条观察都没有时该怎么记。
#
# 这两类**不需要查询**就能知道"没有"：没做过 Bio 验证、没有身份声明。
# 把它们记成 `unknown` 会让提示变成"查询失败，请稍后重试"——而人需要看到的
# 是"请先做 Bio 验证"。成员关系相反：没查过就真的不知道他在不在组里，
# 只能记未知，绝不能因为"没查"就当成"不在"或者"满足"。
_ABSENT_WITHOUT_QUERY = frozenset({EvidenceKind.DECLARATION, EvidenceKind.OWNERSHIP})


@dataclass(frozen=True)
class Evidence:
    """采集到的一条事实。**只追加，不改写。**

    `observed` 是"这次采集看到了什么"，不是"结论"。同一条证据可以是
    `unknown`（查询失败）——那是很有价值的事实，不能因为没查到就丢掉。
    """

    kind: EvidenceKind
    source: str
    at: float
    vrc_user_id: str
    observed: str
    vrc_group_id: Optional[str] = None  # 成员证据必填，其余为 None

    def __post_init__(self):
        if not isinstance(self.kind, EvidenceKind):
            raise ValueError("证据类型必须是 EvidenceKind")
        if self.observed not in OBSERVATIONS[self.kind]:
            raise ValueError(f"证据类型 {self.kind.value} 不接受观察值 {self.observed!r}")
        if not isinstance(self.source, str) or not self.source:
            raise ValueError("证据必须带来源")
        if self.kind is EvidenceKind.MEMBERSHIP and not self.vrc_group_id:
            raise ValueError("成员证据必须带目标 VRChat 群组：别的群的成员事实不能替本群作证")
        if self.kind is not EvidenceKind.MEMBERSHIP and self.vrc_group_id is not None:
            raise ValueError("只有成员证据带目标群组：声明与所有权是按身份归类的")


@dataclass(frozen=True)
class RoleSnapshot:
    """某一刻的角色表。`taken_at` 与 `generation` 一起说明它是什么时候的。"""

    vrc_group_id: str
    roles: List[dict]  # 每项含 id / name / isAddedOnJoin / defaultRole / isManagementRole
    taken_at: float
    generation: int


@dataclass(frozen=True)
class Assurance:
    """这个群里这份证据够不够。可以随证据增加重算，不是一次定终身。

    `missing` 与 `unknown` 分开，因为它们对应两种完全不同的处置：

    - `missing`  知道缺什么 → 可以让他去补（补 Bio、先进组）
    - `unknown`  根本问不出来 → 补不了，只能推人工

    只有 `missing` 会让 `verdict` 落在 `INSUFFICIENT`，只有 `unknown` 会让它落在
    `UNKNOWN`；两者都为空的缺口才可能 `SATISFIED`。

    `UNKNOWN` 在实践中主要出现在成员关系上：没查过，或者查失败了。没做过 Bio
    验证不算未知——那是"还没补"，记在 `missing` 里，提示会变成"请先做验证"。
    """

    qq_group_id: str
    vrc_group_id: str
    vrc_user_id: str
    binding_version: str
    required: BindingMode
    verdict: Verdict
    satisfied: List[EvidenceKind]
    missing: List[EvidenceKind]
    unknown: List[EvidenceKind]
    at: float


def required_kinds(mode) -> Tuple[EvidenceKind, ...]:
    """某一档门槛要求哪几种证据。传入字符串也行，非法值直接抛。"""
    return _REQUIRED_KINDS[BindingMode(mode)]


def membership_observation(status) -> str:
    """把 VRChat 的 `membershipStatus` 映射成本域观察值。

    这一步是**判断**不是转换（`invited` 算没进组而不是被拦），所以放在这里
    有测试，而不是塞进插件的事件处理器里。注意：接口返回字面 `null`（根本查
    无此人）应由调用方直接记 `absent`，不要走这个函数——那是"不在"，不是"不知道"。
    """
    if status == "member":
        return "member"
    if status in {"banned", "userblocked"}:
        return "blocked"
    # 被邀请但还没接受、已申请未批准、已离开：都还没在组内。
    if status in {"invited", "requested", "inactive"}:
        return "absent"
    # None 或没见过的取值：问不出来，绝不猜。
    return "unknown"


def evaluate(evidence, required, *, qq_group_id: str, vrc_group_id: str,
             vrc_user_id: str, binding_version: str, now: float) -> Assurance:
    required = BindingMode(required)
    relevant = [e for e in evidence
                if e.vrc_user_id == vrc_user_id
                and (e.kind is not EvidenceKind.MEMBERSHIP or e.vrc_group_id == vrc_group_id)]

    # 先看矛盾：已经出现明确否定时，再讨论"够不够"没有意义。
    contradicted = any(e.observed in _CONTRADICTORY for e in relevant)

    satisfied, missing, unknown = [], [], []
    for kind in required_kinds(required):
        observations = {e.observed for e in relevant if e.kind is kind}
        # 同一个问题上既有"确认满足"又有"没查到"时，以确认满足为准——
        # 查到过就是查到过，另一次查询失败不推翻它。
        if observations & _POSITIVE[kind]:
            satisfied.append(kind)
        elif observations & _ABSENT[kind]:
            missing.append(kind)
        elif observations or kind not in _ABSENT_WITHOUT_QUERY:
            # 只看到 unknown，或者该查而根本没查：都是"不知道"。
            unknown.append(kind)
        else:
            missing.append(kind)

    if contradicted:
        verdict = Verdict.CONTRADICTED
    elif missing:
        verdict = Verdict.INSUFFICIENT
    elif unknown:
        verdict = Verdict.UNKNOWN
    else:
        verdict = Verdict.SATISFIED

    return Assurance(qq_group_id=qq_group_id, vrc_group_id=vrc_group_id,
                     vrc_user_id=vrc_user_id, binding_version=binding_version,
                     required=required, verdict=verdict,
                     satisfied=satisfied, missing=missing, unknown=unknown, at=now)


def baseline_roles(snapshot) -> Optional[frozenset]:
    """进入这一刻本应持有的角色 = `isAddedOnJoin` 那批。

    管理员随时能改这个标志，所以只能拿**那一刻的快照**算，不能事后用当前
    角色表反推——那是用现在的规则解释过去的事实。

    只要有任意一项没带布尔 `isAddedOnJoin`，返回 `None`（未知），
    不按"没写就是不自动授予"猜：**缺证据记 unknown，不记「通过」**。
    """
    if not all(isinstance(role, dict) for role in snapshot.roles):
        return None
    if any(not isinstance(role.get("isAddedOnJoin"), bool) for role in snapshot.roles):
        return None
    return frozenset(role["id"] for role in snapshot.roles if role["isAddedOnJoin"])


def unexplained_roles(snapshot, held) -> Optional[frozenset]:
    """进入这一刻手上这些角色里，哪些不是"自动授予"来的。

    `held` 是**进入那一刻观察到的角色集合**。基线之外的角色只能来自别处：
    另一条准入、管理员手动给的、或邀请路径。返回 `None` 表示基线本身就未知。

    这个函数不判断"合不合理"——它只把"基线之外"标出来。调用方拿它和本次
    `granted_roles` / `needed_roles` 对照，剩下的才是真正来历不明的。
    """
    baseline = baseline_roles(snapshot)
    if baseline is None:
        return None
    return frozenset(held) - baseline
