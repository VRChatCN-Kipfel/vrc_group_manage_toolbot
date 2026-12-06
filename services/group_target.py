"""Group target syntax and bounded fact resolution; never an authorization cache.

URLs are parsed locally, never fetched or redirected. The 3-6 alphanumeric code
and four-digit discriminator are local input restrictions, not API guarantees.
The injected page lookup must be a protected Core READ, not a direct HTTP call.
"""
from collections import OrderedDict
from dataclasses import dataclass
import re
import time
from urllib.parse import urlsplit


_GROUP = re.compile(r"grp_[A-Za-z0-9-]+\Z")
_SHORT = re.compile(r"([A-Za-z0-9]{3,6})(?:\.([0-9]{4}))?\Z")


class TargetError(ValueError):
    MESSAGES = {
        "invalid_target": "目标格式无效，请提供 grp_ 标识、短码或允许的群链接",
        "not_found": "未找到匹配的群目标",
        "ambiguous": "短码对应多个群，请提供完整 shortCode.discriminator 或 grp_ 标识",
        "incomplete": "查找未能确认唯一目标，请提供 grp_ 标识或稍后重试",
        "protocol_error": "群查找响应不符合协议",
    }

    def __init__(self, code):
        self.code = code
        super().__init__(self.MESSAGES.get(code, "群目标查找未完成"))


@dataclass(frozen=True)
class TargetInput:
    kind: str
    value: str


def parse_target(value):
    if not isinstance(value, str) or not value or len(value) > 512 or any(c.isspace() for c in value):
        raise TargetError("invalid_target")
    if "://" in value:
        try:
            url = urlsplit(value)
            if (url.scheme != "https" or url.username is not None or url.password is not None
                    or url.port is not None or url.query or url.fragment or "%" in url.path
                    or "\\" in value):
                raise TargetError("invalid_target")
            if url.netloc == "vrchat.com" and url.path.startswith("/home/group/"):
                value = url.path[len("/home/group/"):]
                if not _GROUP.fullmatch(value):
                    raise TargetError("invalid_target")
            elif url.netloc == "vrc.group" and url.path.count("/") == 1:
                value = url.path[1:]
                if not _SHORT.fullmatch(value) or "." not in value:
                    raise TargetError("invalid_target")
            else:
                raise TargetError("invalid_target")
        except ValueError:
            raise TargetError("invalid_target") from None
    if _GROUP.fullmatch(value):
        return TargetInput("id", value)
    match = _SHORT.fullmatch(value)
    if match:
        code, discriminator = match.groups()
        return TargetInput("short", code.upper() + ("." + discriminator if discriminator else ""))
    raise TargetError("invalid_target")


def split_target(text):
    """Recognize an optional leading target without consuming a user ID or page.

    Target-shaped invalid tokens are explicit errors, not silently defaults.
    Free text remains command arguments. Bare short codes use the local syntax.
    """
    parts = text.split(maxsplit=1)
    if not parts:
        return None, text
    head = parts[0]
    if head.startswith("grp_") or "://" in head or "." in head or (not head.isdecimal() and _SHORT.fullmatch(head)):
        parse_target(head)
        return head, parts[1] if len(parts) > 1 else ""
    return None, text


async def resolve_group_target(bot, event, value=None, *, target_qq_group_id=None):
    """Resolve facts under lookup permission, including every cache hit.

    This does not grant permission to execute any business operation. Callers
    must authorize the returned canonical ID under their original action.
    """
    from .authorization import resolve_target
    from .message_utils import authorize_bounded
    from .vrc_adapter import call_vrc
    if value is None:
        value = resolve_target(event)
    if value is None:
        raise TargetError("invalid_target")
    parsed = parse_target(value)
    if parsed.kind == "id":
        return parsed.value
    allowed, message = await authorize_bounded(bot, event, "group_lookup", target_qq_group_id=target_qq_group_id)
    if not allowed:
        raise PermissionError(message)
    async def lookup(query, n, offset):
        kwargs = {"target_qq_group_id": target_qq_group_id} if target_qq_group_id is not None else {}
        ok, data, error = await call_vrc(bot, event, "group_lookup", None,
                                      "search_groups_strict", query, n, offset, **kwargs)
        if not ok:
            raise TargetError("incomplete")
        return data
    return await group_target_resolver.resolve(value, lookup)


class GroupTargetResolver:
    def __init__(self, *, cache_entries=128, ttl=300, page_size=100, max_pages=3, clock=time.monotonic):
        for value in (cache_entries, page_size, max_pages):
            if type(value) is not int or value <= 0:
                raise ValueError("finite positive resolution budgets required")
        if page_size > 100 or not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or not 0 < ttl <= 3600:
            raise ValueError("invalid resolution budget")
        self.cache_entries, self.ttl = cache_entries, ttl
        self.page_size, self.max_pages, self.clock = page_size, max_pages, clock
        self.cache = OrderedDict()

    async def resolve(self, value, lookup):
        parsed = parse_target(value)
        if parsed.kind == "id":
            return parsed.value
        now = self.clock()
        for key, (expires, _) in list(self.cache.items()):
            if expires <= now:
                self.cache.pop(key)
        if parsed.value in self.cache:
            self.cache.move_to_end(parsed.value)
            return self.cache[parsed.value][1]
        query_code, _, query_discriminator = parsed.value.partition(".")
        found = set()
        observed = set()
        for page in range(self.max_pages):
            rows = await lookup(parsed.value, self.page_size, page * self.page_size)
            if not isinstance(rows, list) or len(rows) > self.page_size:
                raise TargetError("protocol_error")
            page_ids = set()
            for row in rows:
                if hasattr(row, "model_dump"):
                    row = row.model_dump()
                if not isinstance(row, dict):
                    raise TargetError("protocol_error")
                group_id, code, discriminator = row.get("id"), row.get("shortCode"), row.get("discriminator")
                if (not isinstance(group_id, str) or not _GROUP.fullmatch(group_id)
                        or not isinstance(code, str) or not isinstance(discriminator, str)
                        or not _SHORT.fullmatch(code + "." + discriminator)
                        or code.upper() != query_code
                        or (query_discriminator and discriminator != query_discriminator)):
                    raise TargetError("protocol_error")
                page_ids.add(group_id)
                found.add(group_id)
            if len(found) > 1:
                raise TargetError("ambiguous")
            if rows and not page_ids - observed:
                raise TargetError("incomplete")
            observed.update(page_ids)
            if len(rows) < self.page_size:
                if not found:
                    raise TargetError("not_found")
                target = next(iter(found))
                if len(self.cache) >= self.cache_entries:
                    self.cache.popitem(last=False)
                self.cache[parsed.value] = (self.clock() + self.ttl, target)
                return target
        raise TargetError("incomplete")


group_target_resolver = GroupTargetResolver()
