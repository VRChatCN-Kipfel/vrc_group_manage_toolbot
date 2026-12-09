"""Independent pipeline listener. A connection is NOT HTTP authentication renewal.

Only Core supplies a committed generation's ephemeral bootstrap token. Frames are
lossy invalidation metadata, never authorization, business commands, or notices.
"""
import asyncio
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
import json
import logging
import math
import random
import re
import time
from urllib.parse import quote

from websockets.asyncio.client import connect
from ...services.vrc_core import HandshakeError, SafeEvent


_ALLOWED = frozenset({"friend-online", "friend-offline", "friend-location", "user-update",
                      "user-location", "notification",
                      # v2 通知承载群公告/群帖等需要展示的标题与正文，
                      # 是唯一允许携带 payload 的类型。
                      "notification-v2",
                      "group-member-updated", "group-role-updated"})
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def _get_logger():
    """延迟取 logger：导入期 NoneBot 可能尚未初始化（单测会直接加载本模块）。"""
    try:
        from nonebot import logger
        return logger
    except Exception:
        return None

# notification-v2 里允许穿过监听层的字段。其余一律丢弃：
# data 是 open oneOf，顶层还有 imageUrl / responses 等无关内容。
_NOTIFICATION_FIELDS = ("type", "title", "message", "link")
_NOTIFICATION_DATA_FIELDS = (
    "groupId", "groupName", "ownerId", "ownerName",
    "announcementTitle", "title", "postTitle", "eventTitle",
    "managerUserDisplayName", "ownerUserDisplayName", "transferTargetDisplayName",
)
_GROUP_TOKEN = re.compile(r"grp_[A-Za-z0-9-]+")


def _notification_payload(content):
    """按白名单裁剪 notification-v2，并定位所属群。

    返回 None 表示没有可用的群 ID：定位不到接收方，这条通知没有意义。
    字段值只做浅层裁剪（只保留字符串），语义清洗在 event_payload 里做——
    监听层不该关心“像不像本地化 key”。
    """
    kind = content.get("type")
    if not isinstance(kind, str):
        return None

    data = content.get("data")
    trimmed_data = {}
    if isinstance(data, dict):
        for key in _NOTIFICATION_DATA_FIELDS:
            value = data.get(key)
            if isinstance(value, str):
                trimmed_data[key] = value

    trimmed = {"data": trimmed_data}
    for key in _NOTIFICATION_FIELDS:
        value = content.get(key)
        if isinstance(value, str):
            trimmed[key] = value

    # 优先取 data 里的群 ID，其次从 link 的 "group:grp_xxx" 里解析。
    group_id = None
    for key in ("groupId", "ownerId"):
        candidate = trimmed_data.get(key)
        if isinstance(candidate, str) and _GROUP_TOKEN.fullmatch(candidate):
            group_id = candidate
            break
    if group_id is None:
        link = trimmed.get("link")
        if isinstance(link, str):
            for match in _GROUP_TOKEN.finditer(link):
                group_id = match.group(0)
                break
    if group_id is None:
        return None

    trimmed["groupId"] = group_id
    return trimmed


# websockets may log request URLs even at DEBUG; isolate and disable its logger.
_WIRE_LOG = logging.Logger("vrc_ws_transport", level=logging.CRITICAL)
_WIRE_LOG.disabled = True


class _NoRedirectConnect(connect):
    def process_redirect(self, exc):
        return RuntimeError("ws_handshake_rejected")


async def _connect(url, limits):
    return await _NoRedirectConnect(
        url, proxy=None, logger=_WIRE_LOG, open_timeout=limits.handshake_timeout,
        close_timeout=limits.close_timeout, ping_interval=limits.ping_interval,
        ping_timeout=limits.ping_timeout, max_size=limits.frame_bytes,
        max_queue=limits.input_queue,
    )


@dataclass(frozen=True)
class WSLimits:
    handshake_timeout: float = 10
    close_timeout: float = 5
    ping_interval: float = 30
    ping_timeout: float = 10
    backoff_base: float = 1
    backoff_cap: float = 60
    stable_seconds: float = 60
    frame_bytes: int = 262144
    input_queue: int = 128

    def __post_init__(self):
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError("invalid WS limits")
        if self.backoff_base > self.backoff_cap:
            raise ValueError("invalid WS backoff")
        if type(self.frame_bytes) is not int or type(self.input_queue) is not int:
            raise ValueError("integer WS limit required")


class SocketCleanupError(RuntimeError):
    def __init__(self):
        super().__init__("socket_cleanup_failed")


class VRCWebSocket:
    def __init__(self, core, *, connector=_connect, limits=None, jitter=random.random,
                 clock=time.monotonic):
        self.core, self.connector = core, connector
        self.limits = limits or WSLimits()
        self.jitter, self.clock = jitter, clock
        self.state = "stopped"
        self.error_code = None
        self.dropped = 0
        self._task = None
        self._children = set()
        self._socket = None
        self._pending_sockets = {}
        self._closing_tasks = {}
        self.cleanup_error = None
        self._closed = False
        self._close_lock = asyncio.Lock()

    def start(self):
        if not self._closed and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._run(), name="vrc-ws-supervisor")
        return self._task

    def _current(self, snapshot):
        current = self.core.inspect_session()
        return (not self._closed and not self.core.closed and current == snapshot
                and current.state == "authenticated")

    async def _race(self, work, snapshot):
        """Full snapshot revision catches same-generation state changes; collect losers."""
        task = asyncio.create_task(work)
        change = asyncio.create_task(self.core.wait_session_changed(snapshot))
        self._children.update((task, change))
        try:
            done, _ = await asyncio.wait((task, change), return_when=asyncio.FIRST_COMPLETED)
            if change in done or not self._current(snapshot):
                # A completed connection must still be closed if the change wins.
                if task.done() and not task.cancelled():
                    result = task.result()
                    if hasattr(result, "close"):
                        await self._close_socket(result)
                raise HandshakeError("session_changed", generation=snapshot.generation)
            return await task
        finally:
            for child in (task, change):
                if not child.done():
                    child.cancel()
            await asyncio.gather(task, change, return_exceptions=True)
            self._children.difference_update((task, change))

    async def _finish_socket_close(self, socket):
        key = id(socket)
        try:
            await asyncio.wait_for(socket.close(), self.limits.close_timeout)
        except Exception:
            # Real websockets ClientConnection owns an asyncio transport. Abort is
            # the safe local fallback; never expose close reasons or exceptions.
            try:
                transport = getattr(socket, "transport", None)
                if transport is None or not callable(getattr(transport, "abort", None)):
                    raise RuntimeError("no transport abort")
                transport.abort()
            except Exception:
                self.cleanup_error = "socket_cleanup_failed"
                return False  # retain socket ownership for explicit retry/report
            self.cleanup_error = "socket_close_aborted"
        self._pending_sockets.pop(key, None)
        return True

    async def _close_socket(self, socket):
        key = id(socket)
        self._pending_sockets[key] = socket
        task = self._closing_tasks.get(key)
        if task is None:
            task = asyncio.create_task(self._finish_socket_close(socket), name="vrc-ws-socket-close")
            self._closing_tasks[key] = task
        # Supervisor cancellation must not cancel the resource's close task.
        result = await asyncio.shield(task)
        if self._closing_tasks.get(key) is task:
            self._closing_tasks.pop(key, None)
        return result

    async def _wait_generation(self, snapshot):
        blocked_generation = snapshot.generation
        observed = snapshot
        while not self._closed and not self.core.closed:
            current = self.core.inspect_session()
            if current.generation != blocked_generation or current.state == "closed":
                return
            observed = await self.core.wait_session_changed(current)

    def _parse(self, raw, generation):
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > self.limits.frame_bytes:
            self._drop("frame_too_large_or_not_text")
            return None
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                self._drop("frame_not_object")
                return None
            event_type = data.get("type")
            if event_type not in _ALLOWED:
                # 未登记类型：不记录内容，只记类型名，避免把未知载荷写进日志。
                self._drop("type_not_allowed", event_type=event_type)
                return None
            content = data.get("content")
            if isinstance(content, str):
                content = json.loads(content)
            if not isinstance(content, dict):
                self._drop("content_not_object", event_type=event_type)
                return None
            # group-member-updated / group-role-updated 把标识嵌在 member / role 里，
            # 只在顶层找会永远取不到。
            probe = content
            for nested in ("member", "role"):
                inner = content.get(nested)
                if isinstance(inner, dict):
                    probe = inner
                    break
            resource = next((probe[k] for k in ("groupId", "userId", "id")
                             if isinstance(probe.get(k), str) and _ID.fullmatch(probe[k])), None)
            payload = None
            if event_type == "notification-v2":
                # 仅此类型携带展示内容，且只取白名单字段。
                payload = _notification_payload(content)
                if payload is None:
                    # 拿不到群 ID 的通知对我们没有用途（定位不到接收群）。
                    self._drop("notification_without_group", event_type=event_type)
                    return None
                resource = payload.get("groupId") or resource
            return SafeEvent(event_type, generation, resource_id=resource, payload=payload)
        except (ValueError, TypeError, RecursionError):
            self._drop("parse_error")
            return None

    def _audit_session(self, change, generation, detail):
        try:
            from ...services.audit import audit_session
        except ImportError:
            return
        audit_session(change, generation=generation, detail=detail)

    def _drop(self, reason, *, event_type=None):
        """记录一次丢弃。

        丢弃意味着「事件到了但我们没处理」，公开部署时必须能统计与追查，
        否则出问题时无法判断是没收到还是被自己丢掉了。
        """
        self.dropped += 1
        try:
            from ...services.audit import audit_ws_drop
        except ImportError:
            # 测试中本模块可能被当作顶层模块加载，没有父包。
            return
        audit_ws_drop(reason, event_type=event_type)

    def _delay(self, attempt, retry_after=None):
        cap = min(self.limits.backoff_cap, self.limits.backoff_base * 2 ** min(attempt, 20))
        try:
            value = float(self.jitter())
            if not math.isfinite(value):
                value = 0.5
        except Exception:
            value = 0.5
        delay = cap * max(0.0, min(1.0, value))
        # Nonzero local floor avoids a deterministic zero-jitter busy loop.
        delay = max(min(0.05, cap), delay)
        if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) and math.isfinite(retry_after):
            # A server not-before bound is never capped to an earlier retry.
            delay = max(delay, max(0, retry_after))
        return delay

    def _transport_error(self, exc, generation):
        # Read typed status/headers only, never parse or log exception text/URL.
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if status in (401, 403):
            return HandshakeError("auth_blocked", generation=generation, http_status=status)
        delay = None
        if status == 429:
            headers = getattr(response, "headers", {})
            raw = headers.get("Retry-After")
            try:
                delay = float(raw)
            except (TypeError, ValueError):
                try:
                    date = parsedate_to_datetime(raw)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=timezone.utc)
                    delay = (date - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    pass
        return HandshakeError("rate_limited" if status == 429 else "network_error",
                              generation=generation, http_status=status, retry_after=delay)

    async def _wait_not_before(self, snapshot, delay):
        """Keep this generation's monotonic deadline across same-generation revisions."""
        generation, deadline = snapshot.generation, self.clock() + delay
        observed = snapshot
        while not self._closed and not self.core.closed:
            current = self.core.inspect_session()
            if current.generation != generation or current.state == "closed":
                return
            observed = current
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            sleep = asyncio.create_task(asyncio.sleep(remaining))
            change = asyncio.create_task(self.core.wait_session_changed(observed))
            self._children.update((sleep, change))
            try:
                await asyncio.wait((sleep, change), return_when=asyncio.FIRST_COMPLETED)
                # Always recheck generation and the original deadline. A revision
                # notification is not permission to retry, nor a new deadline.
                if change.done():
                    await change
            finally:
                for child in (sleep, change):
                    if not child.done():
                        child.cancel()
                await asyncio.gather(sleep, change, return_exceptions=True)
                self._children.difference_update((sleep, change))

    async def _run(self):
        attempt = 0
        try:
            while not self._closed and not self.core.closed:
                snapshot = self.core.inspect_session()
                if snapshot.state != "authenticated":
                    self.state = "waiting_session"
                    await self.core.wait_session_changed(snapshot)
                    continue
                connected_at = None
                error = None
                try:
                    self.state = "connecting"
                    token = await self._race(self.core.open_ws_handshake(snapshot.generation), snapshot)
                    if token.generation != snapshot.generation or not self._current(snapshot):
                        raise HandshakeError("session_changed", generation=snapshot.generation)
                    if not isinstance(token.token, str) or not token.token or len(token.token) > 4096:
                        raise HandshakeError("protocol_error", generation=snapshot.generation)
                    url = "wss://pipeline.vrchat.cloud/?auth=" + quote(token.token, safe="")
                    # The only URL copy is local to this attempt; never stored or logged.
                    del token
                    async def acquire():
                        socket = await asyncio.wait_for(self.connector(url, self.limits), self.limits.handshake_timeout)
                        self._socket = socket  # own it before the race can cancel its caller
                        return socket
                    try:
                        await self._race(acquire(), snapshot)
                    finally:
                        del url
                    self.state, self.error_code = "connected", None
                    connected_at = self.clock()
                    # 只报“连上了”，绝不输出 url —— 它带 auth token。
                    logger = _get_logger()
                    if logger:
                        logger.info(f"VRChat WS 已连接（会话 {snapshot.generation}）")
                    while self._current(snapshot):
                        raw = await self._race(self._socket.recv(), snapshot)
                        event = self._parse(raw, snapshot.generation)
                        if event is not None and self._current(snapshot):
                            if not self.core.publish_ws_event(event):
                                # Core 拒收：可能是会话已换代、邮箱已满。
                                self._drop("core_rejected", event_type=event.type)
                except HandshakeError as exc:
                    error = exc
                except Exception as exc:
                    error = self._transport_error(exc, snapshot.generation)
                finally:
                    socket, self._socket = self._socket, None
                    if socket is not None:
                        await self._close_socket(socket)
                if self._pending_sockets:
                    self.error_code = "socket_cleanup_failed"
                    break  # do not accumulate failed resources on reconnect
                if self._closed or self.core.closed:
                    break
                if not self._current(snapshot):
                    attempt = 0
                    continue
                if error is not None and error.error_code == "auth_blocked":
                    self.state, self.error_code = "auth_blocked", "auth_blocked"
                    self._audit_session("ws_auth_blocked", snapshot.generation,
                                        "凭证被服务端拒绝，等待会话换代")
                    await self._wait_generation(snapshot)
                    attempt = 0
                    continue
                if connected_at is not None and self.clock() - connected_at >= self.limits.stable_seconds:
                    attempt = 0
                retry_after = error.retry_after if error else None
                delay = self._delay(attempt, retry_after)
                if delay > self.limits.backoff_cap:
                    # Do not wait beyond local budget OR shorten the server bound.
                    # Pause this observed session until explicit session change/stop.
                    self.state, self.error_code = "rate_paused", "rate_limited"
                    self._audit_session("ws_rate_paused", snapshot.generation,
                                        f"退避 {delay:.0f}s 超出本地预算，暂停至换代")
                    observed = snapshot
                    while not self._closed and not self.core.closed:
                        observed = await self.core.wait_session_changed(observed)
                        if observed.generation != snapshot.generation or observed.state == "closed":
                            break
                    attempt = 0
                    continue
                self.state = "backoff"
                self.error_code = "rate_limited" if error and error.error_code == "rate_limited" else "temporary_error"
                valid_bound = (isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool)
                               and math.isfinite(retry_after) and retry_after >= 0)
                if valid_bound:
                    await self._wait_not_before(snapshot, delay)
                    if self.core.inspect_session().generation != snapshot.generation:
                        attempt = 0
                        continue
                else:
                    try:
                        await self._race(asyncio.sleep(delay), snapshot)
                    except HandshakeError:
                        attempt = 0
                        continue
                attempt = min(attempt + 1, 20)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Port faults must not crash the HTTP/OneBot process or leak details.
            self.error_code = "listener_error"
        finally:
            self.state = "closed" if self._closed else "stopped"

    async def close(self):
        self._closed = True
        async with self._close_lock:
            task = self._task
            if task is not None and not task.done():
                task.cancel()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            for child in tuple(self._children):
                child.cancel()
            await asyncio.gather(*self._children, return_exceptions=True)
            self._children.clear()
            socket, self._socket = self._socket, None
            if socket is not None:
                await self._close_socket(socket)
            # Take over independently owned closes left by supervisor cancellation.
            for key, closing in tuple(self._closing_tasks.items()):
                await asyncio.shield(closing)
                self._closing_tasks.pop(key, None)
            for pending in tuple(self._pending_sockets.values()):
                await self._close_socket(pending)
            self.state = "closed" if not self._pending_sockets else "cleanup_failed"
            if self._pending_sockets:
                raise SocketCleanupError() from None
            # Historical abort warnings don't turn completed resource cleanup
            # into failure; only currently retained resources block shutdown.
            return self.cleanup_error
