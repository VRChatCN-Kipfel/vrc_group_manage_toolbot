"""把入群申请的回答解析成一个 VRChat 用户 ID。

纯函数，无 IO、无日志：解析失败是**结果**，不是异常，落盘由调用方负责。
这样解析规则可以脱离任何外部依赖单独验证。

接受的形态只有三种，其余一律失败：

1. 裸 `usr_<id>`
2. `https://vrchat.com/home/user/usr_<id>`
3. 自由文本里恰好包含一个 `usr_`

第 3 种是必须的：QQ 群里有人会写「我的 ID 是 usr_xxx」，把这种挡掉只是
为难人。但"恰好一个"是硬条件——出现两个就是不知道该信哪个。
"""

import re
from typing import NamedTuple, Optional
from urllib.parse import urlsplit

from .admission_types import ParseKind

# 与其他模块的 usr_ 判定保持同一形状（对照 services/group_roles.py 的 _id）。
_USR = r"usr_[A-Za-z0-9-]{1,128}"
_BARE = re.compile(_USR)
# 自由文本里找 ID：左右都不能紧邻 ID 允许的字符，否则 `usr_abc` 会从
# `notusr_abcd` 里被扣出来，把一段无关文字当成声明。
_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])" + _USR + r"(?![A-Za-z0-9_-])")

_USER_PATH = "/home/user/"


class Parsed(NamedTuple):
    """一次解析的全部结果。

    `kind` 是结论；`source_kind` 只在 `kind is OK` 时有意义，说明这个 ID
    是怎么拿到的（`bare` / `url` / `other`），失败时为 `""`。
    """

    kind: ParseKind
    vrc_user_id: Optional[str]
    source_kind: str


def parse_identity(text) -> Parsed:
    if not isinstance(text, str):
        return Parsed(ParseKind.UNPARSED, None, "")
    value = text.strip()
    if not value:
        return Parsed(ParseKind.MISSING, None, "")
    if _BARE.fullmatch(value):
        return Parsed(ParseKind.OK, value, "bare")
    if "://" in value:
        # 一旦出现链接形状，就只认 vrchat.com 的正确路径。别的域名里塞
        # `usr_` 不算声明，也不许退回下面的 token 扫描——那等于把"校验
        # 链接"悄悄降级成"在全文里找找看"，正是要防的那件事。
        user_id = _url_user_id(value)
        if user_id is None:
            return Parsed(ParseKind.UNPARSED, None, "")
        return Parsed(ParseKind.OK, user_id, "url")
    found = set(_TOKEN.findall(value))
    if len(found) > 1:
        return Parsed(ParseKind.AMBIGUOUS, None, "")
    if not found:
        return Parsed(ParseKind.MISSING, None, "")
    return Parsed(ParseKind.OK, found.pop(), "other")


def _url_user_id(value):
    """严格解析用户主页链接；不合格返回 None。

    纪律同 `services/group_target.py` 的 `parse_target`：正则扣在整串上会
    放过 `https://evil.com/x/usr_abc`，所以必须拆开逐项验。刻意比它多禁
    `%`——路径里的百分号编码是绕过"看起来像同一个路径"的常见手法。
    """
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return None
    if (url.scheme != "https" or url.netloc != "vrchat.com" or port is not None
            or url.username is not None or url.password is not None
            or url.query or url.fragment or "\\" in value or "%" in url.path):
        return None
    if not url.path.startswith(_USER_PATH):
        return None
    candidate = url.path[len(_USER_PATH):]
    return candidate if _BARE.fullmatch(candidate) else None
