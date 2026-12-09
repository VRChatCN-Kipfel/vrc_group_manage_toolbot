"""从 notification-v2 事件里提取可推送的内容。

为什么需要单独的提取层：v2 通知同时带两类信息，

- `data`：按 type 区分的结构化字段（groupName / announcementTitle …），
  是确定的真实值，可以直接展示。
- 顶层 `title` / `message`：所有 v2 通知都必填，但规范里还有
  `titleKey` / `messageKey` / `linkTextKey` 这几个字段，暗示它们可能是
  **本地化模板 key** 而不是最终文案。

所以策略是：优先用 data 里的结构化字段拼句子；顶层 title/message 只有在
“看起来不是 key”时才作为补充。判断不了就宁可不展示，不把
`notification.group.announcement.title` 这种东西发到群里。
"""

from dataclasses import dataclass


# 只在这些类型上做推送。未列出的 group.* 或非群类型一律忽略。
# 新增类型时必须同时确认 data 的字段名，见 PUSHABLE_DATA。
PUSHABLE_TYPES = {
    "group.announcement": "群公告",
    "group.post": "群帖",
    "group.event.created": "新建群活动",
    "group.event.starting": "群活动即将开始",
    "group.invite": "群邀请",
    "group.joinRequest": "入群申请",
    "group.transfer": "群转让",
    "group.informative": "群通知",
    "event.announcement": "活动公告",
}

# 各类型在 data 里可信的字段，按展示优先级排列。
# 只取这些键：data 是 open oneOf，直接遍历会把无关内容也带出去。
PUSHABLE_DATA = {
    "group.announcement": ("groupName", "announcementTitle"),
    "group.post": ("groupName", "postTitle"),
    "group.event.created": ("groupName", "eventTitle"),
    "group.event.starting": ("groupName", "eventTitle"),
    "group.invite": ("groupName", "managerUserDisplayName"),
    "group.joinRequest": ("groupName", "managerUserDisplayName"),
    "group.transfer": ("groupName", "ownerUserDisplayName"),
    "group.informative": ("groupName", "transferTargetDisplayName"),
    # 活动公告用 ownerId/ownerName 表示所属群，字段名不同。
    "event.announcement": ("ownerName", "title"),
}

# data 里可能承载群 ID 的键名。
GROUP_ID_KEYS = ("groupId", "ownerId")

# 订阅特殊键：对它操作等同于对所有类型操作。
# 但 `all` 不是一个独立的总开关——展开成逐个类型写入，避免出现“两层总开关
# 叠在一起、关了某一个却仍收不到”这种难以诊断的状态。
ALL_KEY = "all"

# 用户可用的开关别名（短名 → 规范里的完整类型）。
# 完整类型名带点，在 QQ 命令里输入不便，故提供短别名。
TYPE_ALIASES = {
    "announcement": "group.announcement",
    "post": "group.post",
    "event": "group.event.created",
    "event-starting": "group.event.starting",
    "invite": "group.invite",
    "joinrequest": "group.joinRequest",
    "transfer": "group.transfer",
    "informative": "group.informative",
    "event-announcement": "event.announcement",
}


def resolve_type(name):
    """把用户写的开关名解析成规范类型；未知返回 None。

    先试别名，再直接比对完整类型名——两种写法都接受，避免用户必须记住
    是 `joinrequest` 还是 `group.joinRequest`。
    """
    if not isinstance(name, str):
        return None
    token = name.strip()
    if not token:
        return None
    lowered = token.lower()
    if lowered in TYPE_ALIASES:
        return TYPE_ALIASES[lowered]
    for kind in PUSHABLE_TYPES:
        if token == kind or lowered == kind.lower():
            return kind
    return None


def expand_selector(name):
    """把开关名展开成受影响的类型集合。

    `all` 展开为全部类型；别名或完整名解析为单个类型；未知返回空集合。
    这条规则只在一处实现，命令层与推送层都调它，避免两边理解不一致。
    """
    if isinstance(name, str) and name.strip().lower() == ALL_KEY:
        return tuple(PUSHABLE_TYPES)
    kind = resolve_type(name)
    return (kind,) if kind else ()


# 单个字段的长度上限：超出说明不是正常文案，直接丢弃。
MAX_FIELD = 500
# 整条推送的硬上限，防止服务端塞进异常长的内容。
MAX_MESSAGE = 1500


def looks_like_key(value: str) -> bool:
    """判断一个字符串像不像本地化模板 key。

    例：`notification.group.announcement.title`、`group_announcement_title`。
    正常文案通常含空格或中文，不会长成一串点分隔的小写标识符。
    """
    if not isinstance(value, str) or not value:
        return True
    if " " in value or any("\u4e00" <= c <= "\u9fff" for c in value):
        return False
    # 全小写、点/下划线分隔、无空格 —— 典型的 key 形态。
    core = value.replace(".", "").replace("_", "").replace("-", "")
    return core.isalnum() and core.islower()


def clean(value) -> str:
    """取一个可展示的字符串；不像文案就返回空串。"""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if not text or len(text) > MAX_FIELD or looks_like_key(text):
        return ""
    return text


@dataclass(frozen=True)
class PushPayload:
    kind: str            # notification-v2 的 type
    label: str           # 中文标签
    lines: tuple         # 已清洗的展示行
    group_id: str | None  # 用于定位绑定的 VRC 群

    @property
    def text(self) -> str:
        head = f"【VRChat {self.label}】"
        body = "\n".join(self.lines) if self.lines else "（无可用内容）"
        text = f"{head}\n{body}"
        return text[:MAX_MESSAGE]


def extract(content) -> PushPayload | None:
    """把监听层裁剪过的 notification-v2 content 转成可推送载荷。

    输入形状来自 vrc_ws._notification_payload：
        {"type": ..., "title": ..., "message": ..., "link": ...,
         "data": {...白名单字段...}, "groupId": "grp_..."}

    content 缺失、类型不在白名单、拿不到群 ID 时返回 None。
    """
    if not isinstance(content, dict):
        return None
    kind = content.get("type")
    if kind not in PUSHABLE_TYPES:
        return None

    data = content.get("data")
    if not isinstance(data, dict):
        data = {}

    # 监听层已经把定位结果放在 content["groupId"]，这里只做校验。
    group_id = content.get("groupId")
    if not isinstance(group_id, str) or not group_id.startswith("grp_"):
        return None

    lines = []
    for key in PUSHABLE_DATA.get(kind, ()):
        text = clean(data.get(key))
        if text:
            lines.append(text)

    # 顶层 title / message 作为补充：只有看起来是正常文案才用。
    for key in ("title", "message"):
        text = clean(content.get(key))
        if text and text not in lines:
            lines.append(text)

    return PushPayload(kind=kind, label=PUSHABLE_TYPES[kind],
                       lines=tuple(lines), group_id=group_id)
