"""Production OneBot adapter: fixed operation/action pairs, never arbitrary callables."""
from dataclasses import dataclass, replace
import time
import re
from urllib.parse import quote

from .vrc_core import VRCCore, OperationSpec, CoreRequest, ProtocolError
from .admission_types import TriggerKind
from .authorization import authorize
from .message_utils import core_error
from ..utils import get_vrc_client
from ..utils.VRC.vrc_models import (
    User, Group, Instance, GroupMember, Announcement, AuditLogEntry,
    InstanceShortName, GroupPost, GroupAnnouncement, CalendarEvent,
)

# No unsupported whole-role-list PUT and no inferred system identity.
READS = {
    "get_user": ({"whereis", "whois", "bind", "bind_force", "confirm"}, User, False),
    "get_instance": ({"instances", "whereis", "whois"}, Instance, False),
    "get_group": ({"instances", "bindgroup_manage"}, Group, True),
    "get_group_instances": ({"instances"}, [Instance], True),
    "get_group_members": ({"gmembers"}, [GroupMember], True),
    # 单人成员查询。与 group_roles.py 的成员读取是两条独立路径：那条服务于
    # "给这个成员增删角色"（读 before/after 角色集合），这条只回答"这个人在
    # 不在群里、处于什么状态"。刻意不复用，因为两者对 HTTP200+null 的解释
    # 必须一致、但各自的上层处理完全不同。
    "get_group_member": ({"gmembers"}, GroupMember, True),
    "get_group_bans": ({"gbans"}, [GroupMember], True),
    "get_group_invites": ({"ginvites"}, [GroupMember], True),
    "search_group_members": ({"gsearch"}, [GroupMember], True),
    # 角色读取由 services/group_roles.py 的 grole__roles_list 承担（走 grole_read），
    # 不在此重复注册；早先这里还有一条 get_group_roles，与它路由相同、节点却是
    # assign，属于会绕过 read 权限的死代码。
    "get_group_join_requests": ({"grequests"}, [GroupMember], True),
    "get_group_audit_logs": ({"gaudit"}, [AuditLogEntry], True),
    "get_current_user": ({"vrcCheck"}, User, False),
    "search_groups_strict": ({"group_lookup"}, [Group], False),
    "get_instance_short_name": ({"ians"}, InstanceShortName, False),
    "get_group_posts": ({"gposts"}, [GroupPost], True),
    # 读当前公告：没有公告时接口返回空对象，不是 404。
    "get_group_announcement": ({"gannounce_read"}, GroupAnnouncement, True),
    "get_group_calendar_events": ({"gcal"}, [CalendarEvent], True),
    "get_group_calendar_event": ({"gcal"}, CalendarEvent, True),
}
WRITES = {
    "invite_user_to_group": ("ginvite", "success"),
    "revoke_group_invite": ("guninvite", "success"),
    "kick_user_from_group": ("gkick", "success"),
    "ban_user_from_group": ("gban", GroupMember),
    "unban_user_from_group": ("gunban", GroupMember),
    "respond_join_request": ("gaccept", "empty"),
    "reject_join_request": ("greject", "empty"),
    "create_group_announcement": ("gannounce", Announcement),
    "delete_group_announcement": ("gdelannounce", "success"),
    # 房内公告：调用者必须人在该实例内，403 有两种成因，见 _parse 与插件层说明。
    "create_instance_announcement": ("ians", "instance_announcement"),
    "create_group_post": ("gpost", GroupPost),
    "update_group_post": ("gpost_edit", GroupPost),
    "delete_group_post": ("gpost_del", "success"),
    "create_group_calendar_event": ("gcal_add", CalendarEvent),
    "update_group_calendar_event": ("gcal_edit", CalendarEvent),
    "delete_group_calendar_event": ("gcal_del", "success"),
    "create_instance": ("gcreate", Instance),
    "close_instance": ("gclose", Instance),
}
_core = None

# 装配期注入给 Core 的触发源集合。Core 只认"这个字符串被注册过"，
# 不认识"入群申请"这类业务概念——概念下沉到 Core 会让它不再通用。
SYSTEM_TRIGGERS = frozenset(item.value for item in TriggerKind)


def _id(value, prefix):
    return isinstance(value, str) and bool(re.fullmatch(prefix + r"[A-Za-z0-9-]+", value))


# 规范里 CalendarEventCategory / CalendarEventPlatform 的固定枚举。
CALENDAR_CATEGORIES = frozenset({
    "arts", "avatars", "dance", "education", "exploration", "film_media",
    "gaming", "hangout", "music", "other", "performance", "roleplaying", "wellness",
})
CALENDAR_PLATFORMS = frozenset({"android", "ios", "standalonewindows"})


def _transport(name, p):
    group = "/groups/" + quote(p["group_id"], safe="") if "group_id" in p else ""
    if name == "search_groups_strict": return "/groups/strictsearch", {"params": {"query": p["query"], "n": p.get("n", 100), "offset": p.get("offset", 0)}}
    if name == "get_current_user": return "/auth/user", {}
    if name == "get_user": return "/users/" + quote(p["user_id"], safe=""), {}
    if name == "get_instance": return "/instances/" + quote(p["instance_id"], safe=":~()"), {}
    if name == "get_group": return group, {}
    if name == "get_group_instances": return group + "/instances", {}
    if name == "get_group_members": return group + "/members", {"params": {"n": p.get("n", 20), "offset": p.get("offset", 0), **({"sort": p["sort"]} if "sort" in p else {}), **({"roleId": p["roleId"]} if "roleId" in p else {})}}
    if name == "get_group_member": return group + "/members/" + quote(p["user_id"], safe=""), {}
    if name == "get_group_bans": return group + "/bans", {"params": {"n": p.get("n", 20), "offset": p.get("offset", 0)}}
    if name == "get_group_invites": return group + "/invites", {"params": {"n": p.get("n", 20), "offset": p.get("offset", 0)}}
    if name == "search_group_members": return group + "/members/search", {"params": {"query": p["query"]}}
    if name == "revoke_group_invite": return group + "/invites/" + quote(p["user_id"], safe=""), {}
    if name == "get_group_join_requests": return group + "/requests", {"params": {"n": p.get("n", 60), "offset": p.get("offset", 0), **({"blocked": p["blocked"]} if "blocked" in p else {})}}
    if name == "get_group_audit_logs": return group + "/auditLogs", {"params": {"n": p.get("n", 50), "offset": 0}}
    if name == "get_group_announcement": return group + "/announcement", {}
    if name == "invite_user_to_group": return group + "/invites", {"json": {"userId": p["user_id"]}}
    if name in {"kick_user_from_group", "unban_user_from_group"}:
        return group + ("/members/" if name == "kick_user_from_group" else "/bans/") + quote(p["user_id"], safe=""), {}
    if name == "ban_user_from_group": return group + "/bans", {"json": {"userId": p["user_id"]}}
    if name in {"respond_join_request", "reject_join_request"}:
        return group + "/requests/" + quote(p["user_id"], safe=""), {"json": {"action": "accept" if name == "respond_join_request" else "reject"}}
    if name == "create_group_announcement": return group + "/announcement", {"json": {"title": p["title"], "text": p["text"]}}
    if name == "delete_group_announcement": return group + "/announcement", {}
    if name in {"get_group_calendar_events", "get_group_calendar_event",
                "create_group_calendar_event", "update_group_calendar_event",
                "delete_group_calendar_event"}:
        # 日历不在 /groups/ 命名空间下，路径以 /calendar/{groupId} 开头。
        base = "/calendar/" + quote(p["group_id"], safe="")
        if name == "get_group_calendar_events":
            params = {}
            for src, dst in (("n", "n"), ("offset", "offset"), ("after", "after"),
                             ("sort", "sort"), ("month_date", "date")):
                if p.get(src) is not None:
                    params[dst] = p[src]
            return base, ({"params": params} if params else {})
        if name == "create_group_calendar_event":
            return base + "/event", {"json": _calendar_body(p)}
        event_path = base + "/" + quote(p["event_id"], safe="")
        if name == "delete_group_calendar_event":
            return event_path, {}
        if name == "update_group_calendar_event":
            return event_path + "/event", {"json": _calendar_body(p)}
        return event_path, {}
    if name in {"create_instance_announcement", "get_instance_short_name"}:
        # worldId 与 instanceId 分开编码后再以冒号连接；instanceId 自身可能含
        # ~ ( ) = - 等实例标记字符，不能整段 quote。
        base = "/instances/" + quote(p["world_id"], safe="") + ":" + quote(p["instance_id"], safe=":~()=-")
        if name == "get_instance_short_name":
            return base + "/shortName", {}
        return base + "/announce", {"json": {"title": p["title"], "message": p["message"]}}
    if name == "get_group_posts":
        return group + "/posts", {"params": {"n": p.get("n", 20), "offset": p.get("offset", 0),
                                             **({"publicOnly": p["public_only"]} if "public_only" in p else {})}}
    if name in {"create_group_post", "update_group_post"}:
        body = {"title": p["title"], "text": p["text"], "visibility": p["visibility"],
                "sendNotification": p["notify"]}
        # 空 roleIds 表示不限角色，不传；传空数组含义不明确。
        if p.get("role_ids"): body["roleIds"] = list(p["role_ids"])
        if name == "create_group_post":
            return group + "/posts", {"json": body}
        return group + "/posts/" + quote(p["post_id"], safe=""), {"json": body}
    if name == "delete_group_post":
        return group + "/posts/" + quote(p["post_id"], safe=""), {}
    if name == "create_instance":
        # 群实例：type 固定 group，ownerId 必须是 groupId。
        body = {"worldId": p["world_id"], "type": "group", "ownerId": p["group_id"],
                "region": p["region"], "groupAccessType": p["group_access_type"]}
        if p.get("role_ids"): body["roleIds"] = list(p["role_ids"])
        if p.get("age_gate") is not None: body["ageGate"] = p["age_gate"]
        if p.get("queue_enabled") is not None: body["queueEnabled"] = p["queue_enabled"]
        if p.get("display_name") is not None: body["displayName"] = p["display_name"]
        if p.get("closed_at") is not None: body["closedAt"] = p["closed_at"]
        return "/instances", {"json": body}
    if name == "close_instance":
        inst = "/instances/" + quote(p["world_id"], safe="") + ":" + quote(p["instance_id"], safe=":~()=-")
        params = {}
        # None 与“未提供”等价：hardClose=false 和省略不是一回事，不能混写。
        if p.get("hard_close") is not None: params["hardClose"] = p["hard_close"]
        if p.get("closed_at") is not None: params["closedAt"] = p["closed_at"]
        return inst, ({"params": params} if params else {})
    raise ValueError("unsupported operation")


PARAMS = {
    "search_groups_strict": ("query", "n", "offset", "target_qq_group_id"),
    "get_user": ("user_id",), "get_instance": ("instance_id",), "get_current_user": (),
    "get_group": ("group_id", "target_qq_group_id"), "get_group_instances": ("group_id",),
    "get_group_members": ("group_id", "n", "offset", "sort", "roleId"),
    "get_group_member": ("group_id", "user_id"),
    "get_group_bans": ("group_id", "n", "offset"),
    "get_group_invites": ("group_id", "n", "offset"),
    "search_group_members": ("group_id", "query"),
    "revoke_group_invite": ("group_id", "user_id"),
    "get_group_join_requests": ("group_id", "n", "offset", "blocked"), "get_group_audit_logs": ("group_id", "n"),
    "invite_user_to_group": ("group_id", "user_id"), "kick_user_from_group": ("group_id", "user_id"),
    "ban_user_from_group": ("group_id", "user_id"), "unban_user_from_group": ("group_id", "user_id"),
    "respond_join_request": ("group_id", "user_id", "decision"),
    "reject_join_request": ("group_id", "user_id", "decision"),
    "create_group_announcement": ("group_id", "title", "text"),
    "delete_group_announcement": ("group_id", "announcement_id"),
    "create_instance_announcement": ("world_id", "instance_id", "title", "message"),
    "get_instance_short_name": ("world_id", "instance_id"),
    "get_group_announcement": ("group_id",),
    "get_group_calendar_events": ("group_id", "n", "offset", "after", "sort", "month_date"),
    "get_group_calendar_event": ("group_id", "event_id"),
    # update 与 create 用同一组字段：UpdateCalendarEventRequest 里它们都是可选的，
    # 但我们要求给全，避免“局部更新”把没提到的字段悄悄清空。
    "create_group_calendar_event": ("group_id", "title", "description", "category",
                                    "access_type", "starts_at", "ends_at", "notify",
                                    "role_ids", "platforms", "languages", "tags"),
    "update_group_calendar_event": ("group_id", "event_id", "title", "description", "category",
                                    "access_type", "starts_at", "ends_at", "notify",
                                    "role_ids", "platforms", "languages", "tags"),
    "delete_group_calendar_event": ("group_id", "event_id"),
    "get_group_posts": ("group_id", "n", "offset", "public_only"),
    # update 复用同一个 CreateGroupPostRequest（四个字段全必填），故与 create 同参。
    "create_group_post": ("group_id", "title", "text", "visibility", "notify", "role_ids"),
    "update_group_post": ("group_id", "post_id", "title", "text", "visibility", "notify", "role_ids"),
    "delete_group_post": ("group_id", "post_id"),
    "create_instance": ("group_id", "world_id", "group_access_type", "region",
                        "role_ids", "age_gate", "queue_enabled", "display_name", "closed_at"),
    "close_instance": ("world_id", "instance_id", "hard_close", "closed_at"),
}


def _calendar_body(p):
    """构造活动请求体。

    规范里 isDraft 默认 true：不显式传 false，创建出来就是草稿，
    不会出现在群日历上。这里一律显式给出，避免“建了但看不到”。
    """
    body = {
        "title": p["title"],
        "description": p["description"],
        "category": p["category"],
        "accessType": p["access_type"],
        "startsAt": p["starts_at"],
        "endsAt": p["ends_at"],
        "sendCreationNotification": p["notify"],
        "isDraft": False,
    }
    if p.get("role_ids"):
        body["roleIds"] = list(p["role_ids"])
    if p.get("platforms"):
        body["platforms"] = list(p["platforms"])
    if p.get("languages"):
        body["languages"] = list(p["languages"])
    if p.get("tags"):
        body["tags"] = list(p["tags"])
    return body


def _validate(name, p):
    if set(p) - set(PARAMS[name]): return False
    required = set(PARAMS[name]) - {
        "n", "offset", "target_qq_group_id", "sort", "roleId", "blocked", "public_only",
        "role_ids", "age_gate", "queue_enabled", "display_name", "closed_at",
        "hard_close", "after", "month_date", "platforms", "languages", "tags",
    }
    if "target_qq_group_id" in p and (not isinstance(p["target_qq_group_id"], str) or not p["target_qq_group_id"].isdecimal()): return False
    if name == "search_groups_strict" and (not isinstance(p.get("query"), str) or not re.fullmatch(r"[A-Z0-9]{3,6}(?:\.[0-9]{4})?", p["query"])): return False
    if not required <= set(p): return False
    if name == "search_group_members" and (not isinstance(p.get("query"), str) or not 1 <= len(p["query"]) <= 100): return False
    if name in {"create_instance_announcement", "get_instance_short_name"}:
        # 这里 worldId 与 instanceId 分开传入；instanceId 不含 worldId 前缀。
        if not _id(p.get("world_id"), "wrld_"): return False
        if not isinstance(p.get("instance_id"), str) or not re.fullmatch(r"[A-Za-z0-9~_()=-]{1,512}", p["instance_id"]): return False
    if name in {"create_group_post", "update_group_post"}:
        # CreateGroupPostRequest: title/text 有 minLength 1，visibility 与
        # sendNotification 必填。update 复用同一 schema，故四个字段都要给。
        if not isinstance(p["title"], str) or not 1 <= len(p["title"]) <= 256: return False
        if not isinstance(p["text"], str) or not 1 <= len(p["text"]) <= 8000: return False
        if p["visibility"] not in {"group", "public"}: return False
        if type(p["notify"]) is not bool: return False
        if "role_ids" in p and (not isinstance(p["role_ids"], list) or len(p["role_ids"]) > 100
                or any(not _id(x, "grol_") for x in p["role_ids"])): return False
    if "post_id" in p and not _id(p["post_id"], "not_"): return False
    if "event_id" in p and not _id(p["event_id"], "cal_"): return False
    if name in {"create_group_calendar_event", "update_group_calendar_event"}:
        # 规范里 title 最长 64、description 至少 1 字符，category 与 accessType
        # 都是固定枚举；不校验就会在服务端吃 400。
        if not isinstance(p["title"], str) or not 1 <= len(p["title"]) <= 64: return False
        if not isinstance(p["description"], str) or not 1 <= len(p["description"]) <= 8000:
            return False
        if p["category"] not in CALENDAR_CATEGORIES: return False
        if p["access_type"] not in {"group", "public"}: return False
        for key in ("starts_at", "ends_at"):
            if not isinstance(p[key], str) or not p[key]: return False
        if type(p["notify"]) is not bool: return False
        if p.get("role_ids") and (not isinstance(p["role_ids"], list) or len(p["role_ids"]) > 100
                or any(not _id(x, "grol_") for x in p["role_ids"])): return False
        if p.get("platforms") and (not isinstance(p["platforms"], list)
                or any(x not in CALENDAR_PLATFORMS for x in p["platforms"])): return False
        if p.get("tags") and (not isinstance(p["tags"], list) or len(p["tags"]) > 5
                or any(not isinstance(x, str) or not 1 <= len(x) <= 100 for x in p["tags"])):
            return False
        if p.get("languages") and (not isinstance(p["languages"], list)
                or len(p["languages"]) > 3
                or any(not isinstance(x, str) or len(x) != 3 for x in p["languages"])):
            return False
    if "public_only" in p and type(p["public_only"]) is not bool: return False
    if name == "create_instance":
        # 只开群实例：type 由传输层固定为 group，这里校验群内可见性与区域。
        if p["group_access_type"] not in {"members", "plus", "public"}: return False
        if p["region"] not in {"us", "use", "eu", "jp"}: return False
        if not _id(p.get("world_id"), "wrld_"): return False
        if "role_ids" in p and (not isinstance(p["role_ids"], list) or len(p["role_ids"]) > 100
                or any(not _id(x, "grol_") for x in p["role_ids"])): return False
        for key in ("age_gate", "queue_enabled"):
            if key in p and type(p[key]) is not bool: return False
        # roleIds 只在 members 语义下有意义（规范原文 groupAccessType is "member"）。
        if p.get("role_ids") and p["group_access_type"] != "members": return False
        if "display_name" in p and (not isinstance(p["display_name"], str)
                or not 1 <= len(p["display_name"]) <= 256): return False
        if "closed_at" in p and (not isinstance(p["closed_at"], str) or not p["closed_at"]): return False
    if name == "close_instance":
        if not _id(p.get("world_id"), "wrld_"): return False
        if not isinstance(p.get("instance_id"), str) or not re.fullmatch(r"[A-Za-z0-9~_()=-]{1,512}", p["instance_id"]): return False
        if "hard_close" in p and type(p["hard_close"]) is not bool: return False
        if "closed_at" in p and (not isinstance(p["closed_at"], str) or not p["closed_at"]): return False
    for key in ("group_id", "user_id"):
        if key in p and not _id(p[key], "grp_" if key == "group_id" else "usr_"): return False
    if name == "get_instance" and (not isinstance(p.get("instance_id"), str)
            or not re.fullmatch(r"wrld_[A-Za-z0-9-]+:[A-Za-z0-9~_()=-]{1,512}", p["instance_id"])): return False
    if "n" in p and (type(p["n"]) is not int or not 1 <= p["n"] <= 100): return False
    if "offset" in p and (type(p["offset"]) is not int or p["offset"] < 0 or p["offset"] > 999900): return False
    if "sort" in p and p["sort"] not in {"joinedAt:asc", "joinedAt:desc"}: return False
    if "roleId" in p and not _id(p["roleId"], "grol_"): return False
    if "blocked" in p and type(p["blocked"]) is not bool: return False
    for key in ("title", "text", "announcement_id"):
        # 群帖的 title/text 由上面的 post 分支按 minLength 1 单独校验，
        # 这里只覆盖群公告与按ID删除的旧参数。
        if name in {"create_group_post", "update_group_post"} and key in ("title", "text"):
            continue
        if key in p and (not isinstance(p[key], str) or not p[key] or len(p[key]) > 8000): return False
    if "message" in p and (not isinstance(p["message"], str) or not p["message"] or len(p["message"]) > 8000): return False
    if name in {"respond_join_request", "reject_join_request"}:
        return p["decision"] == ("accept" if name == "respond_join_request" else "reject")
    return True


def _parse(name, model, response):
    if response.status_code != 200: raise ProtocolError()
    if model == "empty":
        return {}  # community endpoint explicitly specifies HTTP200 with no schema
    if model == "instance_announcement":
        # 规范把该响应标为 Unknown：内容未描述，不能按字段断言。只要 200 且
        # 是 JSON 就认为已受理，不臆造“公告已送达某人”这类结论。
        try:
            response.json()
        except ValueError:
            raise ProtocolError() from None
        return {"accepted": True}
    data = response.json()
    if name == "get_group_member":
        # 规范里目标不是群成员时返回 HTTP 200 + 字面 null，和 get_instance 一样
        # 是"查无此物"而不是协议违约。必须先判，不能让下面通用的
        # `not isinstance(data, dict)` 把它当违约抛掉。
        if data is None:
            return None
        if not isinstance(data, dict):
            raise ProtocolError()
        return GroupMember(**data)
    if name == "search_groups_strict":
        if not isinstance(data, list) or any(not isinstance(item, dict) or
            not isinstance(item.get("shortCode"), str) or not isinstance(item.get("discriminator"), str)
            or not _id(item.get("id"), "grp_") for item in data): raise ProtocolError()
    if model == "success":
        if not isinstance(data, dict) or not isinstance(data.get("success"), dict) or not isinstance(data["success"].get("message"), str): raise ProtocolError()
        return {"confirmed": True}
    if name == "get_instance":
        # Community spec: an invalid instanceId answers HTTP 200 with literal null.
        # That is "no such instance", not a protocol violation.
        if data is None:
            return None
        if not isinstance(data, dict):
            raise ProtocolError()
        return Instance(**data)
    if name == "get_group_audit_logs":
        if not isinstance(data, dict) or not isinstance(data.get("results"), list) or type(data.get("hasNext")) is not bool: raise ProtocolError()
        data = data["results"]  # legacy facade list; full completeness belongs to later phase
    if name == "search_group_members":
        # Community spec wraps the page in {results, total}; it is not a bare list.
        if (not isinstance(data, dict) or not isinstance(data.get("results"), list)
                or type(data.get("total")) is not int):
            raise ProtocolError()
        data = data["results"]
    if name == "get_group_posts":
        # GroupPostsResponse is {posts: [...], total: int}, not a bare list.
        if (not isinstance(data, dict) or not isinstance(data.get("posts"), list)
                or type(data.get("total")) is not int):
            raise ProtocolError()
        data = data["posts"]
    if isinstance(model, list):
        if not isinstance(data, list): raise ProtocolError()
        return [model[0](**item) for item in data]
    if not isinstance(data, dict): raise ProtocolError()
    return model(**data)


def build_core(client, authorization=authorize, system_triggers=SYSTEM_TRIGGERS):
    from .group_roles import role_operations, role_transport
    role_specs = {spec.key: spec for spec in role_operations()}
    async def send_once(lease, spec, params):
        if spec.key in role_specs:
            if spec is not role_specs[spec.key]:
                raise ProtocolError()
            path, kwargs = role_transport(spec.key, params)
        else:
            name = spec.key.split("__", 1)[1]
            path, kwargs = _transport(name, params)
        response = await client.send_once(lease, spec.method, path, **kwargs)
        if spec.key not in role_specs and name in {"get_group_members", "get_group_join_requests"} and response.status_code == 200:
            # Use the trusted submitted parameters, not response.request headers/query.
            data = response.json()
            if not isinstance(data, list) or len(data) > kwargs["params"]["n"]:
                raise ProtocolError("page_response_exceeds_requested_limit")
        return response
    core = VRCCore(client.auth, send_once, authorization, system_triggers=system_triggers)
    for name, (actions, model, target) in READS.items():
        for action in actions:
            core.register_operation(OperationSpec(action.lower() + "__" + name, action, "GET",
                lambda p, n=name: _transport(n, p)[0], lambda p, n=name: _validate(n, p),
                lambda r, n=name, m=model: _parse(n, m, r), target_required=target,
                qq_target_param="target_qq_group_id" if action in {"group_lookup", "bindgroup_manage"} else None))
    methods = {"invite_user_to_group": "POST", "revoke_group_invite": "DELETE",
               "kick_user_from_group": "DELETE", "ban_user_from_group": "POST",
               "unban_user_from_group": "DELETE", "respond_join_request": "PUT", "reject_join_request": "PUT",
               "create_group_announcement": "POST", "delete_group_announcement": "DELETE",
               "create_instance_announcement": "POST",
               "create_group_post": "POST", "update_group_post": "PUT", "delete_group_post": "DELETE",
               "create_group_calendar_event": "POST", "update_group_calendar_event": "PUT",
               "delete_group_calendar_event": "DELETE",
               "create_instance": "POST", "close_instance": "DELETE"}
    for name, (action, model) in WRITES.items():
        # 可判定的“未执行”：服务端在查资源前就拒绝，请求不会产生副作用。
        # 房内公告 403 是未在房内/非群实例；建活动/开房 400/403 是参数被拒
        # 或缺对应权限。其余写操作保持默认，不随顺放宽。
        rejected = {
            "create_instance_announcement": (403,),
            "create_instance": (400, 403),
            "create_group_calendar_event": (400, 403),
        }.get(name, ())
        core.register_operation(OperationSpec(action.lower() + "__" + name, action, methods[name],
            lambda p, n=name: _transport(n, p)[0], lambda p, n=name: _validate(n, p),
            lambda r, n=name, m=model: _parse(n, m, r), kind="WRITE",
            rejected_statuses=rejected,
            confirmation_required=action in {"gkick", "gban"}))
    for spec in role_specs.values():
        core.register_operation(spec)
    core.freeze_registry()
    return core


def get_vrc_core():
    global _core
    if _core is None:
        _core = build_core(get_vrc_client())
    return _core


@dataclass(frozen=True, repr=False)
class InteractionProof:
    source: object
    request: object
    token: str


def prepare_confirmation(bot, event, action, target, operation, *args):
    core = get_vrc_core()
    from types import MappingProxyType
    params = MappingProxyType(dict(zip(PARAMS[operation], args)))
    request = CoreRequest(core.source(bot, event), action.lower() + "__" + operation,
                          target, params, deadline=core.clock() + core.limits.max_deadline)
    return InteractionProof(request.source, request, core.confirm(request))


async def call_vrc(bot, event, action, target, operation, *args, **kwargs):
    """Bound facade method is a compatibility label only; it is never invoked."""
    core = get_vrc_core()
    client = get_vrc_client()
    if callable(operation):
        if getattr(operation, "__self__", None) is not client:
            _log_rejected(action, action, target, "invalid_input", "operation 不属于当前 client", _source_label(event))
            return False, None, "invalid_input"
        name = operation.__name__
    else:
        name = operation
    if name == "respond_join_request" and action == "greject": name = "reject_join_request"
    if name == "delete_group_announcement":
        # Legacy ID-specific DELETE route is not in community specification;
        # never silently turn it into deletion of a different current announcement.
        _log_rejected(action, name, target, "unsupported_endpoint",
                      "旧按ID删除公告接口未获协议支持", _source_label(event))
        return False, None, "旧按ID删除公告接口未获协议支持，未执行删除"
    if name not in PARAMS or len(args) > len(PARAMS[name]):
        _log_rejected(action, name, target, "invalid_input", "参数数量不匹配", _source_label(event))
        return False, None, "invalid_input"
    params = dict(zip(PARAMS[name], args))
    params.update({k: v for k, v in kwargs.items() if not k.startswith("_")})
    request = CoreRequest(core.source(bot, event), action.lower() + "__" + name, target, params)
    if action in {"gkick", "gban"}:
        proof = kwargs.get("_confirmation")
        if (not isinstance(proof, InteractionProof) or not core._trusted(proof.source) or
                proof.source.identity != request.source.identity or
                proof.request.operation_key != request.operation_key or
                proof.request.canonical_target != target or
                core._digest(proof.request) != core._digest(request) or
                proof.request.deadline <= core.clock()):
            # 写操作被拦：要么没确认，要么确认后目标变了/过期了。
            # 这是审计重点——需要区分「用户没确认」与「确认后被篡改」。
            _log_rejected(action, name, target, "confirmation_invalid",
                          "交互确认缺失、变化或过期", _source_label(event))
            return False, None, "交互确认缺失、变化或过期，操作未执行"
        request = replace(request, deadline=proof.request.deadline, confirmation=proof.token)
    result = await core.execute(request)
    source = _source_label(event)
    if result.status == "succeeded" and result.delivery_status == "allowed":
        _log_operation(action, name, target, result, ok=True, source=source)
        return True, result.data, None
    _log_operation(action, name, target, result, ok=False, source=source)
    return False, None, core_error(result)


async def read_group_member(source, vrc_group_id, vrc_user_id):
    """单人成员查询，只回答"这个 `usr_` 在不在这个群组、处于什么状态"。

    `source` 可以是人的消息来源，也可以是系统来源——这条读同时服务命令与准入。

    **操作键固定在适配层**：调用方只给目标，不能自己拼 operation key。准入模块
    一旦能拼键，`_transport` 的固定分支与 `_validate` 就都不再是它的约束了。

    返回 `(成员或 None, 错误码或 None)`。两个都是 `None` 时含义是"不在此群组"
    （规范用 HTTP200 + 字面 null 表达这件事），**不是**查询失败。
    """
    core = get_vrc_core()
    result = await core.execute(CoreRequest(
        source, "gmembers__get_group_member", vrc_group_id,
        {"group_id": vrc_group_id, "user_id": vrc_user_id}))
    if result.status != "succeeded" or result.delivery_status != "allowed":
        return None, result.safe_error_code or result.status
    return result.data, None


def _log_rejected(action, operation_name, target, code, reason, source=None):
    """记录一次「根本没发出去」的拒绝。

    这类拒绝不经过 Core，因此不会出现在 _log_operation 里。它们恰恰是
    审计最关心的：确认失效、参数错误、调用非法——都意味着有请求被拦下。
    """
    from nonebot import logger
    logger.warning(
        f"AUDIT REJECTED action={action} operation={operation_name} "
        f"target={target or '-'} source={source or '-'} code={code} reason={reason}")


def _log_operation(action, operation_name, target, result, *, ok, source=None):
    """统一记录一次操作的结果。

    所有改变远端状态的路径都经过 call_vrc，因此这里一处埋点即可覆盖全部
    命令，不必在 17 个 handler 里各写一遍。

    这是**审计**日志，不是调试日志：目标 ID 与来源用户都完整记录，
    否则出事时无法追查到具体对象和人。token/cookie 一类凭据永不出现。
    """
    from nonebot import logger
    who = f" source={source}" if source else ""
    detail = (f"action={action} operation={operation_name} "
              f"target={target or '-'}{who} status={result.status}")
    if ok:
        logger.info(f"AUDIT OK {detail}")
        return
    # 失败要能看出卡在哪一步：执行态、投递态、错误码。
    logger.warning(
        f"AUDIT FAILED {detail} delivery={result.delivery_status} "
        f"evidence={result.execution_evidence} code={result.safe_error_code or '-'}")


def _source_label(event):
    """来源标识：QQ 群/私聊 + 用户 ID，审计需要知道是谁发起的。"""
    try:
        group = getattr(event, "group_id", None)
        user = getattr(event, "user_id", None)
        return f"qq_group:{group}/user:{user}" if group is not None else f"private:user:{user}"
    except Exception:
        return None


async def close_vrc_core():
    from .message_utils import close_deliveries
    await close_deliveries()
    # Never instantiate the Core or credentials just to shut it down.
    if _core is None: return None
    report = await _core.close()
    if report.safe_close_error:
        raise RuntimeError(report.safe_close_error)
    return report
