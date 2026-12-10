"""准入域的词表。依赖链最底层：只定义枚举，不导入任何本地模块。

为什么是 `class X(str, Enum)` 而不是 `StrEnum`：`requires-python` 是
`>=3.10`，而 `StrEnum` 到 3.11 才有。基类必须是 `str` 而不是单独的
`Enum`——只有这样 `json.dumps` 才会把它当字符串写出，否则
`GroupConfig._save()` 里的 `json.dumps(model_dump())` 会抛
`TypeError: Object of type ... is not JSON serializable`。

这些词表之所以要来，是因为它们要**跨模块比较**：`if assurance.verdict ==
"satified"` 这种拼错不会报错，只会静默走错分支。字符串字面量做不到。

本文件按需增长：每个阶段只加它真正开始用的词。写进来却没人读的枚举
不是"预留"，是读代码的人要花时间排除的噪声。
"""

from enum import Enum


class ParseKind(str, Enum):
    """入群申请里那行自由文本的解析结果。

    四个值是四种不同的后续动作，所以必须分开记，不能合并成一个 bool：

    - `OK`        解析出一个 `usr_`，可以继续往下走
    - `MISSING`   全篇没有 `usr_`。本人没填，或者填了跟 ID 无关的话
    - `AMBIGUOUS` 出现多个**不同**的 `usr_`。不知道该信哪个——绝不"取第一个"
    - `UNPARSED`  出现了链接形状但过不了严格校验。可能是指向别处的链接
    """

    OK = "ok"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"
    UNPARSED = "unparsed"


class EvidenceKind(str, Enum):
    """一条证据回答哪个问题。三档门槛就是这三个的逐层叠加。

    - `DECLARATION` "他声称自己是这个 `usr_`" —— B1 的全部要求
    - `MEMBERSHIP`  "这个 `usr_` 确实在目标 VRChat 群组里" —— B2 加的
    - `OWNERSHIP`   "这个 `usr_` 确实是本人在用"（Bio 验证码）—— B3 加的
    """

    DECLARATION = "declaration"
    MEMBERSHIP = "membership"
    OWNERSHIP = "ownership"


class Verdict(str, Enum):
    """这个 QQ 群认不认这份证据。

    `INSUFFICIENT` 与 `UNKNOWN` **必须分开**：前者是"知道还差什么"（可以让他
    去补），后者是"根本问不出来"（补不了，只能推人工）。合成一个会让"证据
    不足可补"和"无人可查"混为一谈，而它们的处置方式完全不同。
    """

    SATISFIED = "satisfied"
    INSUFFICIENT = "insufficient"
    CONTRADICTED = "contradicted"
    UNKNOWN = "unknown"


class PendingState(str, Enum):
    """一条入群申请的处置进度。**与成员状态是两张表，绝不共用。**

    `EXPIRED` 不是"管理员拒绝了"，是"我们没看到处置结果"：人在客户端点了
    拒绝不会产生任何事件，与超时在我们视角完全一样。
    """

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"


class AdmissionState(str, Enum):
    """一次准入的成员状态。

    `AWAITING_JOIN` 必须有：只给 `ACTIVE`/`REVOKED` 都表示"已经知道在不在"，
    而"已批准但还没看到入群事件"是第三种客观事实。缺了它，入群通知到达时
    就没有地方可以写。
    """

    AWAITING_JOIN = "awaiting_join"
    ACTIVE = "active"
    REVOKED = "revoked"


class LinkKind(str, Enum):
    """这次入群能不能关联到某条申请。

    `UNKNOWN` 不是失败：可能是老成员、bot 曾离线漏收、或 `invite` 路径。
    但 `UNKNOWN` 的记录**不得套用任何旧准入的角色差量**——那是猜。
    """

    CONFIRMED = "confirmed"
    UNKNOWN = "unknown"


class TriggerKind(str, Enum):
    """会引出系统来源调用的三件事。

    这个词表同时是 `build_core` 注入给 Core 的触发源集合——Core 不认识
    "入群申请"这种业务词，只认"有一个被注入的触发源集合"，运行期改不了。
    """

    GROUP_REQUEST = "group_request"
    GROUP_INCREASE = "group_increase"
    GROUP_DECREASE = "group_decrease"


class StepKind(str, Enum):
    """一次准入要执行的步骤类型。一个角色一步，不是整个列表一步。"""

    QQ_ADMIT = "qq_admit"
    ROLE_ADD = "role_add"
    ROLE_REMOVE = "role_remove"


class DepLevel(str, Enum):
    """前置步骤要满足到哪一档。

    两档必须分开：合成一档会让"加角色失败"连带把"减角色"也跳过，而减一个角色
    根本不需要加成功；反过来，加的结果**未知**时读回的 before/after 已不可信，
    必须跳过减。
    """

    MUST_SUCCEED = "must_succeed"
    MUST_BE_KNOWN = "must_be_known"


class StepStatus(str, Enum):
    """这一步**做成了没有**。注意它与补偿流程的词汇不是一套，别合并。

    `SKIPPED` 必须存在：前置条件不满足、角色已在目标状态、配置中途被改，这些都是
    "没做"，不是"失败"。写成 `FAILED` 会在审计里堆出一片假失败，也会让人去找
    一个根本不存在的故障。

    `OUTCOME_UNKNOWN` 也不等于失败：请求可能已经生效了。它禁止自动重放。
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    OUTCOME_UNKNOWN = "outcome_unknown"


class CompensationStatus(str, Enum):
    """这个角色**现在该不该存在** —— 回答的问题与 `StepStatus` 不同，别合并。

    `ALREADY_ABSENT` 不是失败：本来就没有，不需要动。写成失败会在审计里堆出
    一片假失败。同理 `NEEDS_REVIEW` 也不是失败，是"需要人判断"。

    `PROPOSED` 是这套实现里的"待确认移除"：补偿只提议、不自动执行。设计文档里
    对应的词是 `applied`，那要等人工确认之后才成立；这里没有那条路径，所以不
    假装它已经发生。
    """

    PROPOSED = "proposed"
    ALREADY_ABSENT = "already_absent"
    NEEDS_REVIEW = "needs_review"
    OUTCOME_UNKNOWN = "outcome_unknown"
