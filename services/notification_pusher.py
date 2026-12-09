"""把 VRChat 的群相关通知推送到绑定的 QQ 群。

数据源是 notification-v2，不是 group-* 事件：
后者只说明“某事变了”（`group-member-updated` 甚至是“你自己”的成员身份
变化），既没有内容也推不出价值。v2 通知带群公告/群帖/群活动的标题与正文。

边界（重要）：
- 推送**不是命令响应**，没有可信的 QQ 事件上下文，因此**不走授权链**。
  它只读取已缓存的「VRC 群 → QQ 群」绑定关系，不构造 SourceRef，
  也不调用 call_vrc。任何改远端状态的动作都必须由人在 QQ 侧发起。
- 内容由 services/event_payload.py 清洗：优先用 data 里的结构化字段，
  顶层 title/message 仅在看起来不是本地化 key 时补充。宁可少展示，
  也不把 `notification.group.post.title` 这种东西发到群里。
- 推送失败不影响 VRChat 侧任何状态，也不排队重放——避免旧通知在重连
  后突然涌出。
"""

import asyncio


def _log_error(message):
    """延迟取 logger：导入期 NoneBot 可能尚未初始化。"""
    from nonebot import logger
    logger.error(message)


def _default_store():
    """延迟导入 group_config：它导入期依赖 localstore，会要求 NoneBot 已初始化。"""
    from .group_config import group_config_store
    return group_config_store


class NotificationPusher:
    """消费 Core 的 WS 事件队列，只处理 notification-v2。"""

    def __init__(self, core, *, store=None, bot_provider=None, extractor=None):
        self.core = core
        self._store = store
        self.bot_provider = bot_provider or _default_bot_provider
        if extractor is None:
            from .event_payload import extract as extractor
        self.extract = extractor
        self.pushed = 0
        self.skipped = 0
        self.failed = 0
        self._task = None
        self._closed = False

    @property
    def store(self):
        if self._store is None:
            self._store = _default_store()
        return self._store

    def start(self):
        if not self._closed and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._run(), name="vrc-notification-pusher")
        return self._task

    async def _run(self):
        while not self._closed:
            event = await self.core.next_ws_event()
            if event is None:
                # Core 已关闭，正常退出。
                return
            await self._dispatch(event)

    async def _dispatch(self, event):
        if getattr(event, "type", None) != "notification-v2":
            self.skipped += 1
            return
        payload = self.extract(getattr(event, "payload", None))
        if payload is None:
            self.skipped += 1
            return
        try:
            targets = self.store.get_by_vrc_group(payload.group_id)
        except Exception:
            _log_error("推送：读取群绑定失败，本条通知已跳过")
            self.skipped += 1
            return
        if not targets:
            self.skipped += 1
            return

        bot = self.bot_provider()
        if bot is None:
            # 没有在线 bot 就跳过，不排队。
            self.skipped += 1
            return

        message = payload.text
        for qq_group in targets:
            config = self.store.get(qq_group)
            if not getattr(config, "notify_vrc_events", False):
                continue
            if not config.is_command_enabled("vrc_events"):
                continue
            try:
                await bot.send_group_msg(group_id=int(qq_group), message=message)
                self.pushed += 1
            except Exception:
                _log_error("推送：向 QQ 群发送失败，本条已跳过")
                self.failed += 1

    async def close(self):
        self._closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None


def _default_bot_provider():
    """取一个在线的 bot 实例；启动时可能还没有连接，因此惰性获取。"""
    import nonebot
    bots = nonebot.get_bots()
    return next(iter(bots.values()), None)
