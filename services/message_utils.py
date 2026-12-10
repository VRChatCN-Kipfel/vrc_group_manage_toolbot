from typing import TYPE_CHECKING
import asyncio
import math

if TYPE_CHECKING:
    from nonebot.matcher import Matcher


WITHHELD_TEXT = (
    "⚠️ 命令已执行，但发送前权限复核未通过，结果未显示。\n"
    "请确认目标是 VRChat 群组、且对应权限仍有效后重试。"
)


def core_error(result):
    if result.delivery_status == "withheld":
        return WITHHELD_TEXT
    if result.status == "outcome_unknown":
        return "⚠️ 请求可能已执行，但没拿到确定结果。请先到 VRChat 核对，不要重复提交。"
    return "❌ VRChat 操作未完成：" + (result.safe_error_code or result.status)


MAX_MESSAGE_LENGTH = 3800


async def send_long_message(matcher: "Matcher", text: str):
    for i in range(0, len(text), MAX_MESSAGE_LENGTH):
        chunk = text[i:i + MAX_MESSAGE_LENGTH]
        if i + MAX_MESSAGE_LENGTH >= len(text):
            await matcher.finish(chunk)
        else:
            await matcher.send(chunk)


def format_success(msg: str) -> str:
    return f"✅ {msg}"


def format_error(reason: str, hint: str = "") -> str:
    text = f"❌ 操作失败：{reason}"
    if hint:
        text += f"\n💡 提示：{hint}"
    return text


def format_query_result(title: str, content: str) -> str:
    return f"【{title}】\n{'─' * 20}\n{content}\n{'─' * 20}"


def extract_at_qq(message) -> str | None:
    """取消息里第 1 个被 @ 的 QQ 号；没有就返回 None。

    `@全体成员` 不算目标，返回 None。这是消息段层面的通用处理，放在这里而不是
    各插件各写一份。
    """
    for segment in message or ():
        if getattr(segment, "type", None) == "at":
            qq = segment.data.get("qq", "")
            if qq and qq != "all":
                return str(qq)
    return None


class DeliveryLifecycle:
    """Bound final authorization AND send work; stop rejects and gathers all tasks."""
    def __init__(self, max_pending=128, timeout=10):
        if type(max_pending) is not int or max_pending <= 0 or not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid delivery limits")
        self.max_pending, self.timeout = max_pending, timeout
        self.tasks = set()
        self.closed = False
        self.close_task = None

    async def authorize(self, bot, event, action, **context):
        """Pure fresh authorization, sharing send capacity and shutdown ownership.

        No matcher or transport is constructed. Context is supplied only by
        trusted handlers; the original OBLP function remains the sole judge.
        """
        if self.closed:
            return False, "authorization_closed"
        if len(self.tasks) >= self.max_pending:
            return False, "authorization_capacity"
        async def run():
            from .authorization import authorize
            try:
                decision = await asyncio.wait_for(authorize(bot, event, action, **context), self.timeout)
            except asyncio.TimeoutError:
                return False, "authorization_timeout"
            except Exception:
                return False, "authorization_unavailable"
            if self.closed:
                return False, "authorization_closed"
            if not isinstance(decision, tuple) or len(decision) != 2 or type(decision[0]) is not bool:
                return False, "authorization_unavailable"
            return decision if decision[0] else (False, "permission_denied")
        task = asyncio.create_task(run())
        self.tasks.add(task)
        try:
            decision = await task
        except asyncio.CancelledError:
            if self.closed:
                decision = False, "authorization_closed"
            else:
                raise
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.tasks.discard(task)
        # Cleanup awaits are also stop boundaries: never publish an earlier allow.
        return (False, "authorization_closed") if self.closed else decision

    async def dispatch(self, protected, method, message):
        if self.closed:
            return False  # no transport calls after stop, including withheld text
        if len(self.tasks) >= self.max_pending:
            return False
        async def run():
            try:
                allowed = await asyncio.wait_for(protected._allowed(), self.timeout)
            except asyncio.TimeoutError:
                allowed = False
            if self.closed:
                return False
            if not allowed:
                await asyncio.wait_for(protected.matcher.finish(WITHHELD_TEXT), self.timeout)
                return False
            # No intervening await between stop check and invoking the transport.
            await asyncio.wait_for(getattr(protected.matcher, method)(message), self.timeout)
            return True
        task = asyncio.create_task(run())
        self.tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self.closed:
                return False
            raise
        except asyncio.TimeoutError:
            return False
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.tasks.discard(task)

    async def _close(self):
        self.closed = True
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.difference_update(tasks)

    async def close(self):
        # Mark synchronously before scheduling so no new send wins a stop gap.
        self.closed = True
        if self.close_task is None:
            self.close_task = asyncio.create_task(self._close())
        await asyncio.shield(self.close_task)


delivery_lifecycle = DeliveryLifecycle()


async def authorize_bounded(bot, event, action, **context):
    return await delivery_lifecycle.authorize(bot, event, action, **context)


async def close_deliveries():
    await delivery_lifecycle.close()


class ProtectedMatcher:
    def __init__(self, matcher, bot, event, action, target=None, *, lifecycle=None):
        self.matcher, self.bot, self.event = matcher, bot, event
        self.action, self.target = action, target
        self.lifecycle = lifecycle if lifecycle is not None else delivery_lifecycle

    async def _allowed(self):
        from .authorization import authorize
        try:
            allowed, _ = await authorize(self.bot, self.event, self.action,
                target_group_id=self.target, expected_group_id=self.target)
            return allowed is True
        except Exception:
            return False

    async def send(self, message):
        return await self.lifecycle.dispatch(self, "send", message)

    async def finish(self, message=None):
        return await self.lifecycle.dispatch(self, "finish", message)
