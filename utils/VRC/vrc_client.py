"""
VRChat API 客户端
提供与 VRChat API 交互的核心功能
这是一个工具类，供插件调用使用
"""

import asyncio
import json
import os
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime

import httpx
from nonebot import logger

from .vrc_config import VRCConfig
from .vrc_models import (
    User, Instance, Group, World,
    GroupMember, GroupRole, Announcement, JoinRequest, AuditLogEntry,
)


class VRCClient:
    """VRChat API 客户端 - 工具类"""
    
    def __init__(self, config: Optional[VRCConfig] = None):
        """
        初始化 VRChat API 客户端
        
        Args:
            config: VRChat API 配置，如果为 None 则从环境变量加载
        """
        self.config = config or VRCConfig.from_env()
        self.client: Optional[httpx.AsyncClient] = None
        self._authenticated = False
        self._cookie_file = Path("data/auth_cookie.txt")
        self._pending_2fa_cookies: dict[str, str] = {}
        self._session_lock = asyncio.Lock()

    async def login_with_cookie(self, cookie: str, *, before_commit=None):
        """验证独立候选会话；验证及持久化成功前不修改共享客户端。"""
        if not cookie or cookie != cookie.strip():
            return None
        candidate_config = self.config.model_copy(deep=True)
        candidate_config.auth_cookie = cookie
        candidate = VRCClient(candidate_config)
        try:
            user = await candidate.get_current_user()
            if user is None:
                return None
            async with self._session_lock:
                if before_commit is not None:
                    await before_commit()
                # 候选 Cookie 非空，不会读旧磁盘 Cookie。保存失败也不切换。
                candidate._cookie_file = self._cookie_file
                candidate._save_cookie()
                old_client = self.client
                self.config.auth_cookie = cookie
                self.client = candidate.client
                candidate.client = None
                self._authenticated = True
                if old_client is not None:
                    try:
                        await old_client.aclose()
                    except Exception:
                        logger.warning("旧认证客户端关闭失败；新会话已生效")
            return user
        finally:
            await candidate.close()
    
    def _save_cookie(self):
        if self.config.auth_cookie:
            self._cookie_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._cookie_file.with_suffix(".txt.tmp")
            try:
                temporary.write_text(self.config.auth_cookie, encoding="utf-8")
                os.replace(temporary, self._cookie_file)
            finally:
                temporary.unlink(missing_ok=True)
            logger.debug("Auth cookie persisted")
    
    def _load_cookie(self):
        if not self.config.auth_cookie and self._cookie_file.exists():
            saved = self._cookie_file.read_text().strip()
            if saved:
                self.config.auth_cookie = saved
                logger.info("Loaded saved auth cookie")
        
    async def _get_client(self) -> httpx.AsyncClient:
        """获取 HTTP 客户端"""
        if self.client is None:
            self._load_cookie()
            headers = {
                "User-Agent": "VRChat-Group-Manage-ToolBot/1.0",
                "Accept": "application/json",
            }
            
            # 如果有认证 cookie，添加到请求头
            if self.config.auth_cookie:
                headers["Cookie"] = f"auth={self.config.auth_cookie}"
                logger.info(f"Auth cookie loaded (len={len(self.config.auth_cookie)})")
            else:
                logger.debug("No auth cookie set")
            
            self.client = httpx.AsyncClient(
                base_url=self.config.base_url,
                headers=headers,
                timeout=self.config.timeout,
            )
        
        return self.client
    
    async def _request(self, method: str, path: str, **kwargs) -> dict:
        client = await self._get_client()
        response = await client.request(method, path, **kwargs)
        response.raise_for_status()
        if response.status_code == 204:
            return {}
        return response.json()
    
    async def close(self):
        """关闭客户端"""
        if self.client:
            await self.client.aclose()
            self.client = None
            self._authenticated = False
    
    async def verify_2fa(self, tfa_code: str, user_id: str = None, *, before_commit=None):
        """两步验证使用独立客户端，只有已验证 Cookie 可进入提交边界。"""
        user, password = self.config.username, self.config.password
        key = str(user_id) if user_id else "_default"
        pending = self._pending_2fa_cookies.get(key)
        if not user or not password or not pending:
            return False
        try:
            async with httpx.AsyncClient(base_url=self.config.base_url,
                                         headers={"User-Agent": "VRChat-Group-Manage-ToolBot/1.0"},
                                         timeout=self.config.timeout) as client:
                if before_commit is not None:
                    await before_commit()
                response = await client.post(
                    "/auth/twofactorauth/totp/verify",
                    json={"code": tfa_code}, headers={"Cookie": f"twoFactorAuth={pending}"},
                )
                if response.status_code != 200:
                    return False
                verified = response.cookies.get("twoFactorAuth")
                if not verified:
                    return False
                if before_commit is not None:
                    await before_commit()
                final = await client.get("/auth/user", auth=httpx.BasicAuth(user, password),
                                         headers={"Cookie": f"twoFactorAuth={verified}"})
                if final.status_code != 200:
                    return False
                cookie = final.cookies.get("auth")
                if not cookie:
                    return False
            result = await self.login_with_cookie(cookie, before_commit=before_commit)
            if result is not None:
                self._pending_2fa_cookies.pop(key, None)
                return True
            return False
        except Exception:
            logger.error("2FA verification did not complete; active session preserved")
            return False

    async def login(self, username: Optional[str] = None, password: Optional[str] = None,
                    user_id: str = None, *, before_commit=None):
        """密码登录不复用现有会话；成功后进入同一候选 Cookie 提交边界。"""
        user = username or self.config.username
        password = password or self.config.password
        if not user or not password:
            return False
        try:
            async with httpx.AsyncClient(base_url=self.config.base_url,
                                         headers={"User-Agent": "VRChat-Group-Manage-ToolBot/1.0"},
                                         timeout=self.config.timeout) as client:
                if before_commit is not None:
                    await before_commit()
                response = await client.get("/auth/user", auth=httpx.BasicAuth(user, password))
                if response.status_code != 200:
                    return False
                if response.json().get("requiresTwoFactorAuth"):
                    pending = response.cookies.get("twoFactorAuth")
                    if not pending:
                        return False
                    if before_commit is not None:
                        await before_commit()
                    key = str(user_id) if user_id else "_default"
                    self._pending_2fa_cookies[key] = pending
                    return "need_2fa"
                cookie = response.cookies.get("auth")
                if not cookie:
                    return False
            return await self.login_with_cookie(cookie, before_commit=before_commit) is not None
        except Exception:
            logger.error("Password login did not complete; active session preserved")
            return False

    async def get_current_user(self) -> Optional[User]:
        try:
            r = await self._request("GET", "/auth/user")
            return User(**r)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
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
    
    async def get_group_instances(self, group_id: str) -> List[Instance]:
        r = await self._request("GET", f"/groups/{group_id}/instances",
                                params={"offset": 0, "n": 50})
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
        try:
            await self._request("GET", "/auth/user")
            self._authenticated = True
            return True
        except httpx.HTTPStatusError:
            self._authenticated = False
            return False
                
        except Exception as e:
            logger.error(f"刷新认证异常: {e}")
            return False
    
    async def get_group_members(self, group_id: str, n: int = 100, offset: int = 0) -> List[GroupMember]:
        response = await self._request(
            "GET", f"/groups/{group_id}/members",
            params={"n": n, "offset": offset},
        )
        return [GroupMember(**item) for item in response]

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

    async def get_group_join_requests(self, group_id: str) -> List[JoinRequest]:
        response = await self._request(
            "GET", f"/groups/{group_id}/requests",
        )
        return [JoinRequest(**item) for item in response]

    async def respond_join_request(self, group_id: str, user_id: str, action: str) -> dict:
        return await self._request(
            "PUT", f"/groups/{group_id}/requests/{user_id}",
            json={"action": action},
        )

    async def get_group_audit_logs(self, group_id: str, n: int = 50) -> List[AuditLogEntry]:
        response = await self._request(
            "GET", f"/groups/{group_id}/auditlog",
            params={"n": n},
        )
        return [AuditLogEntry(**item) for item in response]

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
        return self._authenticated
