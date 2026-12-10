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

import json
import os
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from nonebot import logger
from nonebot_plugin_localstore import get_data_dir

from .admission_parse import Parsed
from .admission_types import AdmissionState, LinkKind, ParseKind, PendingState

# 决定是谁做的、怎么进来的。拼错会让报表静默归零，所以是封闭词表。
DISPOSITIONS = frozenset({"auto", "manual_command", "manual_client"})
ENTRY_PATHS = frozenset({"auto", "manual", "invite"})

# update_claimed 允许改哪些字段。白名单而不是 setattr 任意：写错字段名
# 应当当场报错，而不是"什么都没改"却返回 True。
_CLAIMED_FIELDS = frozenset({"state", "observation", "disposition", "approved_at", "claim"})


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
        disposition=raw.get("disposition"), claim=claim)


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
    return AdmissionRecord(
        admission_id=raw["admission_id"], qq_group_id=raw["qq_group_id"],
        qq_user=raw["qq_user"], vrc_group_id=raw.get("vrc_group_id"),
        vrc_user_id=raw.get("vrc_user_id"),
        state=AdmissionState(raw["state"]), link=LinkKind(raw["link"]),
        linked_flag=raw.get("linked_flag"), created_at=raw["created_at"],
        joined_at=raw.get("joined_at"), operator_id=raw.get("operator_id"),
        entry_path=raw["entry_path"], granted_roles=[dict(i) for i in granted],
        needed_roles=list(needed),
        revoked_at=raw.get("revoked_at"), end_reason=raw.get("end_reason"))


class AdmissionStore:
    def __init__(self):
        self._file = get_data_dir("vrc_toolbot") / "admission.json"
        self._pending: Dict[str, PendingRequest] = {}
        self._admissions: Dict[str, AdmissionRecord] = {}
        self._load()

    # ── 落盘 ──

    def _load(self):
        if not self._file.exists():
            return
        # 错误必须传播。这两张表是"谁在什么身份下进过这个群"的唯一副本，
        # 读坏了就当空的从头攒，等于把它们全丢了。
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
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
        self._file.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "pending": {k: _pending_to_dict(v) for k, v in self._pending.items()},
            "admissions": {k: _admission_to_dict(v) for k, v in self._admissions.items()},
        }
        temporary = self._file.with_suffix(".json.tmp")
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
            os.replace(temporary, self._file)
        finally:
            temporary.unlink(missing_ok=True)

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
        self._save()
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
        self._save()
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
        self._save()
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
            self._save()
            logger.info(f"[Admission] 过期申请 {len(flipped)} 条")
        return flipped

    # ── 准入记录 ──

    def get_admission(self, admission_id: str) -> Optional[AdmissionRecord]:
        return self._admissions.get(str(admission_id))

    def put_admission(self, record: AdmissionRecord):
        if not isinstance(record, AdmissionRecord):
            raise ValueError("put_admission 只接受 AdmissionRecord")
        self._admissions[record.admission_id] = record
        self._save()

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

    def active_admissions(self, qq_user: str) -> List[AdmissionRecord]:
        """这个人在**任意**群里仍然有效的那几条。

        两个 QQ 群绑同一个 VRChat 群组时，退掉其中一个不等于全局解绑：
        另外几条还 active，成员身份仍是事实。
        """
        matches = [record for record in self._admissions.values()
                   if record.qq_user == str(qq_user)
                   and record.state is AdmissionState.ACTIVE]
        return sorted(matches, key=lambda record: record.created_at)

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
