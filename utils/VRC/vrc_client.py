"""
VRChat API 客户端
提供与 VRChat API 交互的核心功能
这是一个工具类，供插件调用使用
"""

from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime

import httpx
from nonebot import logger

from .auth_session import AuthSession, AuthResult, parse_user
from .cookie_store import CookieStore
from .vrc_config import VRCConfig
from .vrc_models import (
    User, Instance, Group, World,
    GroupMember, GroupRole, Announcement, JoinRequest, AuditLogEntry, GroupPost,
    GroupAnnouncement, CalendarEvent,
)


class VRCClient:
    """VRChat API 客户端 - 工具类"""
    
    def __init__(self, config: Optional[VRCConfig] = None, *, cookie_file=None, client_factory=None):
        self.config = config or VRCConfig.from_env()
        self._cookie_file = Path(cookie_file) if cookie_file is not None else Path("data/auth_cookie.txt")
        self.auth = AuthSession(self.config, CookieStore(self._cookie_file, self.config.base_url),
                                client_factory=client_factory)

    async def login_with_cookie(self, cookie: str, *, user_id="_default", before_commit=None):
        return await self.auth.begin_cookie_login(str(user_id), cookie, before_commit)

    async def login(self, username=None, password=None, user_id="_default", *, before_commit=None):
        return await self.auth.begin_login(str(user_id), before_commit, username, password)

    async def verify_2fa(self, tfa_code, user_id="_default", *, request_id=None, method=None, before_commit=None):
        view = self.auth.pending(str(user_id))
        if request_id is None:
            request_id = view.request_id if view else None
        return await self.auth.verify(str(user_id), request_id, method, tfa_code, before_commit)

    def pending(self, owner):
        return self.auth.pending(owner)

    async def cancel(self, owner, request_id):
        return await self.auth.cancel(owner, request_id)

    async def ensure_restored(self):
        return await self.auth.ensure_restored()

    def inspect(self):
        return self.auth.inspect()

    async def _request(self, method: str, path: str, **kwargs):
        return await self.auth.request(method, path, **kwargs)

    async def send_once(self, lease, method, path, **kwargs):
        return await self.auth.send_once(lease, method, path, **kwargs)

    async def close(self):
        await self.auth.close()

    async def get_current_user(self) -> Optional[User]:
        result = await self.auth.ensure_restored()
        if result.status != "authenticated":
            return None
        try:
            data = await self._request("GET", "/auth/user")
            parsed = parse_user(data)
            return parsed.user if parsed.status == "authenticated" else None
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 401:
                return None
            raise

    async def get_instance(self, instance_id: str) -> Optional[Instance]:
        try:
            r = await self._request("GET", f"/instances/{instance_id}")
            return Instance(**r)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise
    
    async def get_group(self, group_id: str) -> Optional[Group]:
        try:
            r = await self._request("GET", f"/groups/{group_id}")
            return Group(**r)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise
    
    async def search_groups_strict(self, query: str, n: int = 100, offset: int = 0) -> List[Group]:
        """Compatibility facade; OneBot callers use the fixed Core lookup operation."""
        response = await self._request("GET", "/groups/strictsearch",
                                       params={"query": query, "n": n, "offset": offset})
        return [Group(**item) for item in response]

    async def get_group_instances(self, group_id: str) -> List[Instance]:
        r = await self._request("GET", f"/groups/{group_id}/instances")
        return [Instance(**data) for data in r]
    
    async def get_world(self, world_id: str) -> Optional[World]:
        try:
            r = await self._request("GET", f"/worlds/{world_id}")
            return World(**r)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise
    
    async def get_user(self, user_id: str) -> Optional[User]:
        try:
            r = await self._request("GET", f"/users/{user_id}")
            return User(**r)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise
    
    async def join_instance(self, instance_id: str) -> bool:
        await self._request("PUT", f"/instances/{instance_id}/join")
        return True
    
    async def leave_instance(self, instance_id: str) -> bool:
        await self._request("DELETE", f"/instances/{instance_id}/leave")
        return True
    
    async def refresh_auth(self) -> bool:
        return await self.get_current_user() is not None

    async def get_group_members(self, group_id: str, n: int = 60, offset: int = 0, *, sort=None, roleId=None) -> List[GroupMember]:
        response = await self._request(
            "GET", f"/groups/{group_id}/members",
            params={"n": n, "offset": offset, **({"sort": sort} if sort else {}), **({"roleId": roleId} if roleId else {})},
        )
        return [GroupMember(**item) for item in response]

    async def get_group_bans(self, group_id: str, n: int = 60, offset: int = 0) -> List[GroupMember]:
        response = await self._request(
            "GET", f"/groups/{group_id}/bans", params={"n": n, "offset": offset},
        )
        return [GroupMember(**item) for item in response]

    async def get_group_invites(self, group_id: str, n: int = 60, offset: int = 0) -> List[GroupMember]:
        response = await self._request(
            "GET", f"/groups/{group_id}/invites", params={"n": n, "offset": offset},
        )
        return [GroupMember(**item) for item in response]

    async def search_group_members(self, group_id: str, query: str) -> List[GroupMember]:
        # Community response wraps the page in {results, total}; not a bare list.
        response = await self._request(
            "GET", f"/groups/{group_id}/members/search", params={"query": query},
        )
        return [GroupMember(**item) for item in response["results"]]

    async def revoke_group_invite(self, group_id: str, user_id: str) -> dict:
        return await self._request(
            "DELETE", f"/groups/{group_id}/invites/{user_id}",
        )

    async def create_instance_announcement(self, world_id: str, instance_id: str,
                                           title: str, message: str) -> dict:
        # 规范要求调用者本人必须在该实例内；不在房或非群实例时服务端返回 403。
        return await self._request(
            "POST", f"/instances/{world_id}:{instance_id}/announce",
            json={"title": title, "message": message},
        )

    async def get_instance_short_name(self, world_id: str, instance_id: str) -> dict:
        return await self._request(
            "GET", f"/instances/{world_id}:{instance_id}/shortName",
        )

    async def get_group_posts(self, group_id: str, n: int = 20, offset: int = 0,
                              *, public_only=None) -> List["GroupPost"]:
        # GroupPostsResponse wraps the page in {posts, total}; not a bare list.
        response = await self._request(
            "GET", f"/groups/{group_id}/posts",
            params={"n": n, "offset": offset,
                    **({"publicOnly": public_only} if public_only is not None else {})},
        )
        return [GroupPost(**item) for item in response["posts"]]

    async def create_group_post(self, group_id: str, title: str, text: str,
                                visibility: str, send_notification: bool = False,
                                role_ids=None) -> "GroupPost":
        body = {"title": title, "text": text, "visibility": visibility,
                "sendNotification": send_notification}
        if role_ids:
            body["roleIds"] = list(role_ids)
        response = await self._request("POST", f"/groups/{group_id}/posts", json=body)
        return GroupPost(**response)

    async def update_group_post(self, group_id: str, post_id: str, title: str, text: str,
                                visibility: str, send_notification: bool = False,
                                role_ids=None) -> "GroupPost":
        # update 复用 CreateGroupPostRequest，四个字段都必须给全。
        body = {"title": title, "text": text, "visibility": visibility,
                "sendNotification": send_notification}
        if role_ids:
            body["roleIds"] = list(role_ids)
        response = await self._request(
            "PUT", f"/groups/{group_id}/posts/{post_id}", json=body)
        return GroupPost(**response)

    async def delete_group_post(self, group_id: str, post_id: str) -> dict:
        return await self._request(
            "DELETE", f"/groups/{group_id}/posts/{post_id}",
        )

    async def get_group_announcement(self, group_id: str) -> "GroupAnnouncement":
        # 没有公告时返回空对象，不是 404；空对象的 is_empty 为 True。
        response = await self._request("GET", f"/groups/{group_id}/announcement")
        return GroupAnnouncement(**response)

    async def get_group_calendar_events(self, group_id: str, n: int = 20, offset: int = 0,
                                        *, after=None, sort=None,
                                        month_date=None) -> List["CalendarEvent"]:
        params = {"n": n, "offset": offset}
        if after is not None:
            params["after"] = after
        if sort is not None:
            params["sort"] = sort
        if month_date is not None:
            params["date"] = month_date
        response = await self._request("GET", f"/calendar/{group_id}", params=params)
        return [CalendarEvent(**item) for item in response]

    async def get_group_calendar_event(self, group_id: str, event_id: str) -> "CalendarEvent":
        response = await self._request("GET", f"/calendar/{group_id}/{event_id}")
        return CalendarEvent(**response)

    async def create_group_calendar_event(self, group_id: str, title: str, description: str,
                                          category: str, access_type: str, starts_at: str,
                                          ends_at: str, *, send_notification=False,
                                          role_ids=None, platforms=None,
                                          languages=None, tags=None) -> "CalendarEvent":
        # isDraft 默认 true，不显式传 false 就会建出草稿，群日历上看不到。
        body = {"title": title, "description": description, "category": category,
                "accessType": access_type, "startsAt": starts_at, "endsAt": ends_at,
                "sendCreationNotification": send_notification, "isDraft": False}
        if role_ids:
            body["roleIds"] = list(role_ids)
        if platforms:
            body["platforms"] = list(platforms)
        if languages:
            body["languages"] = list(languages)
        if tags:
            body["tags"] = list(tags)
        response = await self._request("POST", f"/calendar/{group_id}/event", json=body)
        return CalendarEvent(**response)

    async def update_group_calendar_event(self, group_id: str, event_id: str, title: str,
                                          description: str, category: str, access_type: str,
                                          starts_at: str, ends_at: str, *,
                                          send_notification=False, role_ids=None,
                                          platforms=None, languages=None,
                                          tags=None) -> "CalendarEvent":
        body = {"title": title, "description": description, "category": category,
                "accessType": access_type, "startsAt": starts_at, "endsAt": ends_at,
                "sendCreationNotification": send_notification, "isDraft": False}
        if role_ids:
            body["roleIds"] = list(role_ids)
        if platforms:
            body["platforms"] = list(platforms)
        if languages:
            body["languages"] = list(languages)
        if tags:
            body["tags"] = list(tags)
        response = await self._request(
            "PUT", f"/calendar/{group_id}/{event_id}/event", json=body)
        return CalendarEvent(**response)

    async def delete_group_calendar_event(self, group_id: str, event_id: str) -> dict:
        return await self._request("DELETE", f"/calendar/{group_id}/{event_id}")

    async def create_instance(self, group_id: str, world_id: str, group_access_type: str,
                              region: str, *, role_ids=None, age_gate=None,
                              queue_enabled=None, display_name=None,
                              closed_at=None) -> "Instance":
        # 群实例：type 固定 group，ownerId 即 groupId。
        body = {"worldId": world_id, "type": "group", "ownerId": group_id,
                "region": region, "groupAccessType": group_access_type}
        if role_ids:
            body["roleIds"] = list(role_ids)
        if age_gate is not None:
            body["ageGate"] = age_gate
        if queue_enabled is not None:
            body["queueEnabled"] = queue_enabled
        if display_name is not None:
            body["displayName"] = display_name
        if closed_at is not None:
            body["closedAt"] = closed_at
        response = await self._request("POST", "/instances", json=body)
        return Instance(**response)

    async def close_instance(self, world_id: str, instance_id: str, *,
                             hard_close=None, closed_at=None) -> "Instance":
        # 不带 closedAt 为立即关闭；带则只设定关闭时间。
        params = {}
        if hard_close is not None:
            params["hardClose"] = hard_close
        if closed_at is not None:
            params["closedAt"] = closed_at
        response = await self._request(
            "DELETE", f"/instances/{world_id}:{instance_id}",
            **({"params": params} if params else {}))
        return Instance(**response)

    async def get_group_member(self, group_id: str, user_id: str) -> Optional[GroupMember]:
        try:
            response = await self._request(
                "GET", f"/groups/{group_id}/members/{user_id}",
            )
            return GroupMember(**response)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise

    async def invite_user_to_group(self, group_id: str, user_id: str) -> dict:
        return await self._request(
            "POST", f"/groups/{group_id}/invite",
            json={"userId": user_id},
        )

    async def kick_user_from_group(self, group_id: str, user_id: str) -> dict:
        return await self._request(
            "DELETE", f"/groups/{group_id}/members/{user_id}",
        )

    async def ban_user_from_group(self, group_id: str, user_id: str) -> dict:
        return await self._request(
            "POST", f"/groups/{group_id}/bans",
            json={"userId": user_id},
        )

    async def unban_user_from_group(self, group_id: str, user_id: str) -> dict:
        return await self._request(
            "DELETE", f"/groups/{group_id}/bans/{user_id}",
        )

    async def get_group_roles(self, group_id: str) -> List[GroupRole]:
        response = await self._request(
            "GET", f"/groups/{group_id}/roles",
        )
        return [GroupRole(**item) for item in response]

    async def update_member_role(self, group_id: str, user_id: str, role_ids: List[str]) -> dict:
        return await self._request(
            "PUT", f"/groups/{group_id}/members/{user_id}/roles",
            json={"roleIds": role_ids},
        )

    async def get_group_announcements(self, group_id: str) -> List[Announcement]:
        response = await self._request(
            "GET", f"/groups/{group_id}/announcement",
        )
        return [Announcement(**item) for item in response]

    async def create_group_announcement(self, group_id: str, title: str, text: str) -> dict:
        return await self._request(
            "POST", f"/groups/{group_id}/announcement",
            json={"title": title, "text": text},
        )

    async def delete_group_announcement(self, group_id: str, announcement_id: str) -> dict:
        return await self._request(
            "DELETE", f"/groups/{group_id}/announcement/{announcement_id}",
        )

    async def get_group_join_requests(self, group_id: str, n: int = 60, offset: int = 0, *, blocked=None) -> List[GroupMember]:
        response = await self._request(
            "GET", f"/groups/{group_id}/requests", params={"n": n, "offset": offset, **({"blocked": blocked} if blocked is not None else {})},
        )
        return [GroupMember(**item) for item in response]

    async def respond_join_request(self, group_id: str, user_id: str, action: str) -> dict:
        return await self._request(
            "PUT", f"/groups/{group_id}/requests/{user_id}",
            json={"action": action},
        )

    async def get_group_audit_logs(self, group_id: str, n: int = 50) -> List[AuditLogEntry]:
        response = await self._request(
            "GET", f"/groups/{group_id}/auditLogs",
            params={"n": n},
        )
        return [AuditLogEntry(**item) for item in response["results"]]

    async def get_friends(self) -> list:
        response = await self._request(
            "GET", "/auth/user/friends",
        )
        return response if isinstance(response, list) else []

    async def send_friend_request(self, user_id: str) -> dict:
        return await self._request(
            "POST", f"/user/{user_id}/friendRequest",
        )

    async def check_friend_status(self, user_id: str) -> dict:
        return await self._request(
            "GET", f"/user/{user_id}/friendStatus",
        )

    @property
    def is_authenticated(self) -> bool:
        """检查是否已认证"""
        return self.auth.inspect() == "authenticated"
