"""两张表的落盘：入群申请（PendingRequest）与准入记录（AdmissionRecord）。

**两张表装同一个文件**，不是图省事：一次状态转换可能同时改两张表（例如批准
回包既要把申请标 `approved`，又要建一条 `awaiting_join`），分两个文件就不再是
一次提交——中间断电就会只剩一半。

**两张表不共用状态。** v1 把"申请处置"和"成员状态"压进一个 `approved`，结果
入群通知到达时只能查 `pending`，而记录已经是 `approved`，于是漏记了实际入群
事实与操作人。

`insert_pending` 与 `update_claimed` 也是分开的两个方法：收件路径只能插入，
执行中的状态变更必须带认领凭据。合成一个 `set_pending` 会让重复收到的申请
把 `claim` 一起清空，另一个入口就能再次认领同一条申请。
"""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from nonebot import logger
from nonebot_plugin_localstore import get_data_dir

from . import atomic_json
from .admission_parse import Parsed
from .admission_types import AdmissionState, LinkKind, ParseKind, PendingState

# 决定是谁做的、怎么进来的。拼错会让报表静默归零，所以是封闭词表。
DISPOSITIONS = frozenset({"auto", "manual_command", "manual_client"})
# `unknown` 是诚实的取值：入群通知不告诉我们这条是老成员、离线漏收还是邀请，
# 只有 `sub_type == invite` 时才例外。不猜成 auto。
ENTRY_PATHS = frozenset({"auto", "manual", "invite", "unknown"})

# update_claimed 允许改哪些字段。白名单而不是 setattr 任意：写错字段名
# 应当当场报错，而不是"什么都没改"却返回 True。
_CLAIMED_FIELDS = frozenset({"state", "observation", "disposition", "approved_at",
                             "claim", "rejected_reason"})

# 从"我们批准"到"VRChat 侧真的入群"的合理间隔。超过这个窗口的 joined_at
# 不再关联到那条申请——关联错比不关联更糟。
LINK_WINDOW_SECONDS = 600


@dataclass
class PendingRequest:
    flag: str
    sub_type: str          # add | invite —— set_group_add_request 必需，且不在 flag 里
    qq_group_id: str
    qq_user: str
    comment_raw: str       # 原始文本，不可信
    parsed: Parsed
    received_at: float
    review_channel: List[str]   # 当时生效的推送目标（可能多个）
    state: PendingState
    approved_at: Optional[float] = None   # 关联强度的时间窗口要用到它
    observation: Optional[str] = None     # superseded / expired 时留下"我们没看到结果"
    disposition: Optional[str] = None
    claim: Optional[Dict] = None          # {token, claimed_at, claimed_by}
    # 人工拒绝的理由。只有 `#gjoinreject` 会写：拒绝之后这条申请就只剩一个状态，
    # 谁拒的、为什么拒，不记下来就彻底没有了。
    rejected_reason: Optional[str] = None

    def __post_init__(self):
        if not isinstance(self.state, PendingState):
            raise ValueError("申请状态必须是 PendingState")
        if not isinstance(self.parsed, Parsed):
            raise ValueError("parsed 必须是解析结果")
        if self.disposition is not None and self.disposition not in DISPOSITIONS:
            raise ValueError(f"未知的处置来源: {self.disposition!r}")


@dataclass
class AdmissionRecord:
    admission_id: str
    qq_group_id: str
    qq_user: str
    vrc_group_id: Optional[str]
    state: AdmissionState
    link: LinkKind
    created_at: float          # 排序与关联窗口要用；没有它无法区分"哪一条是最新的"
    entry_path: str
    vrc_user_id: Optional[str] = None
    linked_flag: Optional[str] = None     # link=unknown 时为 None
    joined_at: Optional[float] = None
    operator_id: Optional[str] = None
    granted_roles: List[dict] = field(default_factory=list)   # 本次实际执行过的增删（实测差量）
    needed_roles: List[str] = field(default_factory=list)     # 本次宣告需要的角色（补偿按它判共享）
    steps: List[dict] = field(default_factory=list)           # 逐步结果，每步结束就落盘
    revoked_at: Optional[float] = None
    end_reason: Optional[str] = None

    def __post_init__(self):
        if not isinstance(self.state, AdmissionState):
            raise ValueError("成员状态必须是 AdmissionState")
        if not isinstance(self.link, LinkKind):
            raise ValueError("关联类型必须是 LinkKind")
        if self.entry_path not in ENTRY_PATHS:
            raise ValueError(f"未知的进入方式: {self.entry_path!r}")


def _pending_to_dict(record):
    return {
        "flag": record.flag, "sub_type": record.sub_type,
        "qq_group_id": record.qq_group_id, "qq_user": record.qq_user,
        "comment_raw": record.comment_raw,
        "parsed": {"kind": record.parsed.kind.value,
                   "vrc_user_id": record.parsed.vrc_user_id,
                   "source_kind": record.parsed.source_kind},
        "received_at": record.received_at, "review_channel": list(record.review_channel),
        "state": record.state.value, "approved_at": record.approved_at,
        "observation": record.observation, "disposition": record.disposition,
        "claim": dict(record.claim) if record.claim else None,
        "rejected_reason": record.rejected_reason,
    }


def _pending_from_dict(raw):
    if not isinstance(raw, dict):
        raise ValueError("pending 记录必须是对象")
    parsed_raw = raw.get("parsed")
    if not isinstance(parsed_raw, dict):
        raise ValueError("pending 记录缺少解析结果")
    claim = raw.get("claim")
    if claim is not None and not isinstance(claim, dict):
        raise ValueError("pending 记录的认领必须是对象")
    return PendingRequest(
        flag=raw["flag"], sub_type=raw["sub_type"],
        qq_group_id=raw["qq_group_id"], qq_user=raw["qq_user"],
        comment_raw=raw.get("comment_raw", ""),
        parsed=Parsed(ParseKind(parsed_raw["kind"]),
                      parsed_raw.get("vrc_user_id"),
                      parsed_raw.get("source_kind", "")),
        received_at=raw["received_at"],
        review_channel=list(raw.get("review_channel") or []),
        state=PendingState(raw["state"]),
        approved_at=raw.get("approved_at"), observation=raw.get("observation"),
        disposition=raw.get("disposition"), claim=claim,
        rejected_reason=raw.get("rejected_reason"))


def _admission_to_dict(record):
    return {
        "admission_id": record.admission_id, "qq_group_id": record.qq_group_id,
        "qq_user": record.qq_user, "vrc_group_id": record.vrc_group_id,
        "vrc_user_id": record.vrc_user_id, "state": record.state.value,
        "link": record.link.value, "linked_flag": record.linked_flag,
        "created_at": record.created_at, "joined_at": record.joined_at,
        "operator_id": record.operator_id, "entry_path": record.entry_path,
        "granted_roles": [dict(item) for item in record.granted_roles],
        "needed_roles": list(record.needed_roles),
        "steps": [dict(item) for item in record.steps],
        "revoked_at": record.revoked_at, "end_reason": record.end_reason,
    }


def _admission_from_dict(raw):
    if not isinstance(raw, dict):
        raise ValueError("准入记录必须是对象")
    granted = raw.get("granted_roles") or []
    if not isinstance(granted, list) or any(not isinstance(item, dict) for item in granted):
        raise ValueError("准入记录的角色差量必须是对象数组")
    needed = raw.get("needed_roles") or []
    if not isinstance(needed, list) or any(not isinstance(item, str) for item in needed):
        raise ValueError("准入记录的宣告角色必须是字符串数组")
    steps = raw.get("steps") or []
    if not isinstance(steps, list) or any(not isinstance(item, dict) for item in steps):
        raise ValueError("准入记录的步骤结果必须是对象数组")
    return AdmissionRecord(
        admission_id=raw["admission_id"], qq_group_id=raw["qq_group_id"],
        qq_user=raw["qq_user"], vrc_group_id=raw.get("vrc_group_id"),
        vrc_user_id=raw.get("vrc_user_id"),
        state=AdmissionState(raw["state"]), link=LinkKind(raw["link"]),
        linked_flag=raw.get("linked_flag"), created_at=raw["created_at"],
        joined_at=raw.get("joined_at"), operator_id=raw.get("operator_id"),
        entry_path=raw["entry_path"], granted_roles=[dict(i) for i in granted],
        needed_roles=list(needed), steps=[dict(i) for i in steps],
        revoked_at=raw.get("revoked_at"), end_reason=raw.get("end_reason"))


class AdmissionStore:
    def __init__(self):
        self._file = get_data_dir("vrc_toolbot") / "admission.json"
        self._pending: Dict[str, PendingRequest] = {}
        self._admissions: Dict[str, AdmissionRecord] = {}
        self._batchDepth = 0
        self._batchDirty = False
        self._load()

    # ── 落盘 ──

    def _load(self):
        if not self._file.exists():
            return
        # 错误必须传播。这两张表是"谁在什么身份下进过这个群"的唯一副本，
        # 读坏了就当空的从头攒，等于把它们全丢了。
        try:
            data = atomic_json.loads(self._file.read_bytes())
            if not isinstance(data, dict):
                raise ValueError("准入数据根必须是对象")
            sections = (data.get("pending", {}), data.get("admissions", {}))
            if not all(isinstance(section, dict) for section in sections):
                raise ValueError("两张表都必须是对象")
            pending = [_pending_from_dict(v) for v in sections[0].values()]
            admissions = [_admission_from_dict(v) for v in sections[1].values()]
        except Exception as error:
            raise RuntimeError("准入记录读取失败，禁止清空申请与成员状态") from error
        self._pending = {record.flag: record for record in pending}
        self._admissions = {record.admission_id: record for record in admissions}

    def _save(self):
        atomic_json.write(self._file, {
            "pending": {k: _pending_to_dict(v) for k, v in self._pending.items()},
            "admissions": {k: _admission_to_dict(v) for k, v in self._admissions.items()},
        })

    def _touch(self):
        """改完数据后调用。批量块内只记脏，出块时写一次盘。"""
        if self._batchDepth:
            self._batchDirty = True
            return
        self._save()

    @contextmanager
    def batch(self):
        """一次提交：块内所有改动在退出时只写一次盘。

        两张表在同一个文件里，"一次提交"就是一替换。一次状态转换往往要同时改
        两张表（批准回包既要把申请标 approved，又要建一条 awaiting_join），
        分两次写盘就会在断电时留下半截状态。

        它同时是一条结构性约束：块内**不能 await**。先把所需状态读完，再判断、
        再写入——中间不切出让别的协程插进来改同一批记录。
        """
        self._batchDepth += 1
        try:
            yield
        finally:
            self._batchDepth -= 1
            if not self._batchDepth and self._batchDirty:
                # 内存已经改了，就必须落盘：异常也不能让内存与文件对不上。
                self._batchDirty = False
                self._save()

    # ── 申请 ──

    def get_pending(self, flag: str) -> Optional[PendingRequest]:
        return self._pending.get(str(flag))

    def insert_pending(self, record: PendingRequest) -> bool:
        """插入一条申请。同 flag 已存在 → `False`（重投，直接忽略）。

        同群同人**未认领的** `pending` 会被标 `superseded`。已 `approved` 的永不动：
        「旧申请已获批、入群通知在途」时新申请一到达就把旧记录标掉，随后回填就会
        关联到错误的申请。
        """
        if record.flag in self._pending:
            return False
        if not isinstance(record, PendingRequest):
            raise ValueError("insert_pending 只接受 PendingRequest")
        for existing in self._pending.values():
            if (existing.qq_group_id == record.qq_group_id
                    and existing.qq_user == record.qq_user
                    and existing.state is PendingState.PENDING
                    and existing.claim is None):
                existing.state = PendingState.SUPERSEDED
                # 被覆盖的那条，我们从未看到它的结果——这是事实，不是推断。
                existing.observation = "unknown"
        self._pending[record.flag] = record
        self._touch()
        return True

    def claim_pending(self, flag: str, token: str, *, claimed_by=None) -> bool:
        """原子认领。只有 `state == pending` 且尚未认领才成功。

        认领失败即"已被别人处理"，**不重试**——重试等于让两个入口处理同一条申请。
        认领必须在首笔外部写入之前完成，且立刻落盘：进程在写入后中断时，
        "认领存在但无终态"是唯一能让人事后收敛的痕迹。
        """
        record = self._pending.get(str(flag))
        if (record is None or record.state is not PendingState.PENDING
                or record.claim is not None):
            return False
        record.claim = {"token": token, "claimed_at": time.time(), "claimed_by": claimed_by}
        self._touch()
        return True

    def update_claimed(self, flag: str, token: str, **fields) -> bool:
        """带凭据的状态更新。凭据不符直接拒绝。

        这是"收件不能覆盖执行中的认领"的实现面：执行路径持 token 改状态，
        收件路径只有 `insert_pending`，没有 token。
        """
        record = self._pending.get(str(flag))
        if record is None or not record.claim or record.claim.get("token") != token:
            return False
        unknown = set(fields) - _CLAIMED_FIELDS
        if unknown:
            raise ValueError("不允许通过 update_claimed 改写字段: "
                             + ", ".join(sorted(unknown)))
        for key, value in fields.items():
            setattr(record, key, value)
        self._touch()
        return True

    def release_claim(self, flag: str, token: str) -> bool:
        """释放认领，让同一条申请能被重新处理。

        **只在确认没有任何副作用时用**——例如对面明确拒绝了请求。结果未知时保留
        认领：那是在告诉后来的人"这条可能已经动过，别重放"。
        """
        record = self._pending.get(str(flag))
        if record is None or not record.claim or record.claim.get("token") != token:
            return False
        record.claim = None
        self._touch()
        return True

    def expire_pending(self, *, older_than: float, now: Optional[float] = None) -> List[str]:
        """把长期没有结果的申请标 `expired`，返回被改动的 flag。

        这是"我们没看到处置结果"，不是"管理员拒绝了"：人在客户端点拒绝不会产生
        任何事件，与超时在我们视角完全一样。已认领的不动——那是在执行中的，
        标掉会让执行路径丢掉自己的记录。
        """
        now = time.time() if now is None else now
        flipped = []
        for record in self._pending.values():
            if (record.state is PendingState.PENDING and record.claim is None
                    and now - record.received_at >= older_than):
                record.state = PendingState.EXPIRED
                record.observation = "no_observation"
                flipped.append(record.flag)
        if flipped:
            self._touch()
            logger.info(f"[Admission] 过期申请 {len(flipped)} 条")
        return flipped

    # ── 准入记录 ──

    def get_admission(self, admission_id: str) -> Optional[AdmissionRecord]:
        return self._admissions.get(str(admission_id))

    def put_admission(self, record: AdmissionRecord):
        if not isinstance(record, AdmissionRecord):
            raise ValueError("put_admission 只接受 AdmissionRecord")
        self._admissions[record.admission_id] = record
        self._touch()

    def pending_for(self, qq_group_id: str, qq_user: str) -> List[PendingRequest]:
        """这个人在这个 QQ 群上的全部申请，按收到时间排序。

        入群通知没有 flag，只能靠 (群, 人) 缩小范围；具体联哪一条由调用方按
        时间窗口判。
        """
        matches = [record for record in self._pending.values()
                   if record.qq_group_id == str(qq_group_id)
                   and record.qq_user == str(qq_user)]
        return sorted(matches, key=lambda record: record.received_at)

    def backfill_pending(self, flag: str, *, state: PendingState, disposition: str,
                         approved_at: Optional[float] = None) -> bool:
        """从入群通知回填一条**未认领**的申请。

        与 `update_claimed` 分开，是因为它没有认领凭据：入群通知不是发起执行的
        那一方。只有未认领的才允许回填——已认领的那条正在执行，改它会让执行
        路径丢掉自己的记录。
        """
        record = self._pending.get(str(flag))
        if (record is None or record.state is not PendingState.PENDING
                or record.claim is not None):
            return False
        if disposition not in DISPOSITIONS:
            raise ValueError(f"未知的处置来源: {disposition!r}")
        record.state = state
        record.disposition = disposition
        if approved_at is not None:
            record.approved_at = approved_at
        self._touch()
        return True

    def find_admission(self, qq_group_id: str, qq_user: str, *, state=None
                       ) -> Optional[AdmissionRecord]:
        """这个人在这个 QQ 群上最近的一条准入记录。

        `state` 接受单个状态或状态集合；不传则不限状态。
        """
        wanted = None if state is None else {
            AdmissionState(item) for item in
            ([state] if isinstance(state, (str, AdmissionState)) else state)}
        matches = [record for record in self._admissions.values()
                   if record.qq_group_id == str(qq_group_id)
                   and record.qq_user == str(qq_user)
                   and (wanted is None or record.state in wanted)]
        if not matches:
            return None
        return max(matches, key=lambda record: (record.created_at, record.admission_id))

    def pending_matching(self, *, qq_group_ids=None, states=None) -> List[PendingRequest]:
        """按群和状态筛选申请，按收到时间从旧到新。

        从旧到新是有意的：最久没人处理的那条排最前面。
        """
        groups = None if qq_group_ids is None else {str(item) for item in qq_group_ids}
        wanted = None if states is None else set(states)
        matches = [record for record in self._pending.values()
                   if (groups is None or record.qq_group_id in groups)
                   and (wanted is None or record.state in wanted)]
        return sorted(matches, key=lambda record: record.received_at)

    def admissions_matching(self, *, qq_user=None, qq_group_ids=None,
                            states=None) -> List[AdmissionRecord]:
        groups = None if qq_group_ids is None else {str(item) for item in qq_group_ids}
        wanted = None if states is None else set(states)
        matches = [record for record in self._admissions.values()
                   if (qq_user is None or record.qq_user == str(qq_user))
                   and (groups is None or record.qq_group_id in groups)
                   and (wanted is None or record.state in wanted)]
        return sorted(matches, key=lambda record: record.created_at)

    def admission_for_flag(self, flag: str) -> Optional[AdmissionRecord]:
        """这条申请对应的准入记录。

        只按 `linked_flag` 找，不按「最新的那条」猜：关联强度低时 `linked_flag`
        本来就是 None，那时就没有可对应的记录。
        """
        matches = [record for record in self._admissions.values()
                   if record.linked_flag == str(flag)]
        if not matches:
            return None
        return max(matches, key=lambda record: record.created_at)

    def open_admissions(self, qq_user: str, *, states=None) -> List[AdmissionRecord]:
        """这个人仍然挂着的准入记录。

        `states` 为空表示两种都算：已批准但还没入群，以及已在群。两者都代表着
        "机器人认为自己给了这个人什么东西"，所以核对身份时都要看。
        """
        wanted = ({AdmissionState.AWAITING_JOIN, AdmissionState.ACTIVE}
                  if states is None else set(states))
        return self.admissions_matching(qq_user=qq_user, states=wanted)

    def active_admissions(self, qq_user: str) -> List[AdmissionRecord]:
        """这个人在**任意**群里仍然有效的那几条。

        两个 QQ 群绑同一个 VRChat 群组时，退掉其中一个不等于全局解绑：
        另外几条还 active，成员身份仍是事实。
        """
        return self.open_admissions(qq_user, states={AdmissionState.ACTIVE})

    def admissions_needing(self, vrc_group_id: str, vrc_user_id: str,
                           role_id: str) -> List[AdmissionRecord]:
        """还有哪些仍然有效的准入**宣告**需要这个角色。

        只按 `needed_roles` 判，不能按 `granted_roles`：A 授予了角色 R，B 后来
        沿用 R 但自己没执行过 `role_add`，B 的 `granted_roles` 就是空的——
        按它判会以为没人需要 R，于是把 B 还在用的角色撤掉。

        调用方要自己排除当前这条（它自己不一定在 `needed_roles` 里）。
        """
        matches = [record for record in self._admissions.values()
                   if record.state is AdmissionState.ACTIVE
                   and record.vrc_group_id == str(vrc_group_id)
                   and record.vrc_user_id == str(vrc_user_id)
                   and role_id in record.needed_roles]
        return sorted(matches, key=lambda record: record.created_at)


admission_store = AdmissionStore()


# ── 唯一的状态转换入口 ──

# 每个 (bot_id, qq_group_id, qq_user) 一把锁。条目很小，且键就是真的申请人，
# 所以不做淘汰：为了省这一点内存引入"锁被换掉导致互斥失效"的竞态不值当。
_LOCKS: Dict[tuple, "asyncio.Lock"] = {}


@asynccontextmanager
async def keyed_lock(key):
    """把同一个主体上的状态转换串起来。

    单事件循环下 Python 代码段本身不切换，但"重复的入群通知"仍会建出两条记录：
    第一条查到没有 awaiting_join 就新建，第二条也一样。所以串行化不能靠原子性，
    得靠锁。
    """
    lock = _LOCKS.get(key)
    if lock is None:
        lock = _LOCKS[key] = asyncio.Lock()
    await lock.acquire()
    try:
        yield
    finally:
        lock.release()


async def apply_transition(kind, *, bot_id, qq_group_id, qq_user, flag=None, payload=None,
                           store=None, now=None, window=LINK_WINDOW_SECONDS) -> bool:
    """四个事件源都以任意顺序到达，所以只能有一个入口。

    返回值表示"这次转换是否改变了状态"。`False` 不是错误：重投的申请、
    已处理过的认领、没有记录的离群通知，都该被安静地忽略。

    `bot_id` 只参与锁的键——同一份数据目录被两个 bot 共用时，它们各自的状态
    转换不该互相阻塞，但同一主体在同一 bot 上必须串行。
    """
    target = store if store is not None else admission_store
    key = (str(bot_id), str(qq_group_id), str(qq_user))
    async with keyed_lock(key):
        # 锁内不 await 外部调用：先读完所需状态，再判断、再写入。
        return _transition(kind, store=target, flag=flag, payload=payload,
                           qq_group_id=str(qq_group_id), qq_user=str(qq_user),
                           now=time.time() if now is None else now, window=window)


def _transition(kind, *, store, flag, payload, qq_group_id, qq_user, now, window):
    with store.batch():
        if kind == "request_received":
            if not isinstance(payload, PendingRequest):
                raise ValueError("request_received 需要一条申请记录")
            if (payload.qq_group_id, payload.qq_user) != (qq_group_id, qq_user):
                raise ValueError("申请记录与转换主体不一致")
            # 同 flag 已存在 = 重投，`insert_pending` 返回 False；
            # 同群同人的未认领 pending 会被它标 superseded。
            return store.insert_pending(payload)
        if kind == "approval_ack":
            return _approval_ack(store, flag, payload or {}, qq_group_id, qq_user, now)
        if kind == "join_observed":
            return _join_observed(store, payload or {}, qq_group_id, qq_user, now, window)
        if kind == "leave_observed":
            return _leave_observed(store, payload or {}, qq_group_id, qq_user, now)
        raise ValueError("未知的状态转换: " + str(kind))


def _approval_ack(store, flag, payload, qq_group_id, qq_user, now):
    """QQ 侧批准成功：申请转 approved，并建（或联上）一条 awaiting_join 记录。"""
    pending = store.get_pending(flag) if flag else None
    if pending is None or pending.state is not PendingState.PENDING:
        return False
    token = payload.get("token")
    if not token:
        # 没有认领凭据就不该改这条申请——那是执行路径的活。
        return False
    entry_path = payload.get("entry_path") or "auto"
    if str(pending.qq_group_id) != qq_group_id or str(pending.qq_user) != qq_user:
        return False

    # 先算完"要不要联已有记录"再动手：中间不留半截状态。
    existing = store.find_admission(
        qq_group_id, qq_user, state={AdmissionState.AWAITING_JOIN, AdmissionState.ACTIVE})
    link_to_existing = (existing is not None
                        and existing.link is LinkKind.UNKNOWN
                        and existing.joined_at is not None
                        and existing.joined_at >= pending.received_at)

    if not store.update_claimed(flag, token, state=PendingState.APPROVED, approved_at=now,
                                disposition=payload.get("disposition") or "auto"):
        return False

    if link_to_existing:
        # 入群通知先到、批准回包后到时，不要再建一条：那是同一次入群。
        existing.link = LinkKind.CONFIRMED
        existing.linked_flag = flag
        store.put_admission(existing)
        return True

    store.put_admission(AdmissionRecord(
        admission_id=uuid.uuid4().hex,
        qq_group_id=qq_group_id, qq_user=qq_user,
        vrc_group_id=payload.get("vrc_group_id"),
        # 用调用方解析出来的身份，而不是申请文本里的那一个：解析失败、身份是从
        # 已有绑定继承来的时候，角色的确是写给那个身份的，记录必须与之一致。
        vrc_user_id=payload.get("vrc_user_id") or pending.parsed.vrc_user_id,
        state=AdmissionState.AWAITING_JOIN,
        link=LinkKind.CONFIRMED,
        linked_flag=flag,
        created_at=now,
        entry_path=entry_path))
    return True


def _join_observed(store, payload, qq_group_id, qq_user, now, window):
    """观察到入群。先存事实，后与回包对账——顺序反了就会关联错。"""
    joined_at = payload.get("joined_at")
    joined_at = now if joined_at is None else joined_at

    latest = store.find_admission(qq_group_id, qq_user)
    if latest is not None and latest.state in {AdmissionState.AWAITING_JOIN,
                                               AdmissionState.ACTIVE}:
        # 重复通知：晋升已有的那条，绝不再建第二条。
        if latest.state is AdmissionState.AWAITING_JOIN:
            latest.state = AdmissionState.ACTIVE
        latest.joined_at = joined_at
        if payload.get("operator_id") is not None:
            latest.operator_id = payload["operator_id"]
        if payload.get("entry_path") in ENTRY_PATHS:
            latest.entry_path = payload["entry_path"]
        store.put_admission(latest)
        pending = store.get_pending(latest.linked_flag) if latest.linked_flag else None
        if pending is not None:
            _backfill(store, pending, now)
        return True

    link, linked_flag, pending = _link_for(store, qq_group_id, qq_user, joined_at, window)
    store.put_admission(AdmissionRecord(
        admission_id=uuid.uuid4().hex,
        qq_group_id=qq_group_id, qq_user=qq_user,
        vrc_group_id=payload.get("vrc_group_id"),
        vrc_user_id=payload.get("vrc_user_id"),
        state=AdmissionState.ACTIVE,
        link=link, linked_flag=linked_flag,
        created_at=now, joined_at=joined_at,
        operator_id=payload.get("operator_id"),
        entry_path=payload.get("entry_path") if payload.get("entry_path") in ENTRY_PATHS
        else "unknown"))
    if pending is not None:
        _backfill(store, pending, now)
    return True


def _link_for(store, qq_group_id, qq_user, joined_at, window):
    """能不能把这次入群关联到某条申请。

    只有「存在待处理的申请，且它是在这次入群之前收到的」才谈得上关联；我们批准
    过的用它自己的 `approved_at` 作锚点，人工在客户端点的没有 `approved_at`，
    退回它自己的 `received_at`。超出窗口一律记 `unknown`——关联错比不关联更糟。
    """
    # 已认领的申请不参与关联：认领意味着这条正在被处理，而处理完会自己写
    # approval_ack。让它参与关联会造出第 2 条准入记录（见 _approval_ack 的复用）。
    candidates = [record for record in store.pending_for(qq_group_id, qq_user)
                  if record.state is PendingState.PENDING and record.claim is None
                  and record.received_at <= joined_at]
    if not candidates:
        return LinkKind.UNKNOWN, None, None
    picked = max(candidates, key=lambda record: record.received_at)
    anchor = picked.approved_at if picked.approved_at is not None else picked.received_at
    if joined_at > anchor + window:
        return LinkKind.UNKNOWN, None, None
    return LinkKind.CONFIRMED, picked.flag, picked


def _backfill(store, pending, now):
    """把仍是 pending 的申请回填成 approved(manual_client)。

    只有未认领的能回填：已认领的那条正在执行，改它会让执行路径丢掉自己的记录。
    """
    return store.backfill_pending(pending.flag, state=PendingState.APPROVED,
                                  disposition="manual_client", approved_at=now)


def _leave_observed(store, payload, qq_group_id, qq_user, now):
    """观察到离群。只失效这一条记录，不收权、不伪造。"""
    latest = store.find_admission(
        qq_group_id, qq_user, state={AdmissionState.ACTIVE, AdmissionState.AWAITING_JOIN})
    if latest is None:
        # 没有记录就没有该撤销的东西。`False` 让调用方自己决定要不要报警。
        return False
    latest.state = AdmissionState.REVOKED
    latest.revoked_at = payload.get("left_at") if payload.get("left_at") is not None else now
    latest.end_reason = payload.get("end_reason") or "leave"
    store.put_admission(latest)
    return True

