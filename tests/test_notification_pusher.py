"""通知推送器：只处理 notification-v2，按绑定关系投递。

与命令响应的根本区别：推送没有可信 QQ 事件上下文，因此不走授权链，
只读已缓存的绑定关系。
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pkg_ctx as _pkg_ctx

pusher_mod = _pkg_ctx.load("services/notification_pusher.py")
NotificationPusher = pusher_mod.NotificationPusher
payload_mod = _pkg_ctx.load("services/event_payload.py")


def event(kind, payload=None):
    return SimpleNamespace(type=kind, payload=payload, resource_id=None)


def ann(**over):
    base = {
        "type": "group.announcement",
        "groupId": "grp_target",
        "title": "周末活动公告",
        "message": "周六晚八点",
        "data": {"groupName": "Kipfel", "announcementTitle": "周末活动"},
    }
    base.update(over)
    return base


class FakeStore:
    """最小绑定存储：vrc 群 → qq 群列表 + 逐类型订阅。"""

    def __init__(self, mapping, *, subscribed=None, switch_on=True):
        self.mapping = mapping
        # None 表示“全部类型都订阅”，便于默认用例。
        self.subscribed = subscribed
        self.switch_on = switch_on
        self.cache = {}

    def get_by_vrc_group(self, vrc_group):
        return list(self.mapping.get(vrc_group, []))

    def get(self, qq_group):
        if qq_group not in self.cache:
            self.cache[qq_group] = SimpleNamespace(
                is_notification_enabled=self._enabled,
                is_command_enabled=lambda key: self.switch_on,
            )
        return self.cache[qq_group]

    def _enabled(self, kind):
        if self.subscribed is None:
            return True
        return kind in self.subscribed


class FakeBot:
    def __init__(self, *, fail=False):
        self.sent = []
        self.fail = fail

    async def send_group_msg(self, group_id, message):
        if self.fail:
            raise RuntimeError("down")
        self.sent.append((group_id, message))


class FakeCore:
    async def next_ws_event(self):
        await asyncio.Event().wait()


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = FakeStore({"grp_target": ["111", "222"]})
        self.bot = FakeBot()
        self.pusher = NotificationPusher(FakeCore(), store=self.store,
                                         bot_provider=lambda: self.bot,
                                         extractor=payload_mod.extract)

    async def test_pushes_announcement_with_content(self):
        await self.pusher._dispatch(event("notification-v2", ann()))
        self.assertEqual([g for g, _ in self.bot.sent], [111, 222])
        _, text = self.bot.sent[0]
        self.assertIn("群公告", text)
        self.assertIn("Kipfel", text)
        self.assertIn("周末活动", text)

    async def test_non_v2_events_are_ignored(self):
        for kind in ("notification", "group-member-updated", "friend-online"):
            with self.subTest(kind=kind):
                await self.pusher._dispatch(event(kind, ann()))
        self.assertEqual(self.bot.sent, [])

    async def test_unpushable_notification_type_is_skipped(self):
        await self.pusher._dispatch(event("notification-v2", ann(type="boop")))
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(self.pusher.skipped, 1)

    async def test_unsubscribed_type_is_skipped(self):
        """只订阅了群公告时，群帖不该发出去。"""
        self.store.subscribed = {"group.announcement"}
        await self.pusher._dispatch(event("notification-v2", ann(type="group.post")))
        self.assertEqual(self.bot.sent, [])
        # 而公告仍然会发。
        await self.pusher._dispatch(event("notification-v2", ann()))
        self.assertEqual(len(self.bot.sent), 2)

    async def test_nothing_subscribed_sends_nothing(self):
        self.store.subscribed = set()
        await self.pusher._dispatch(event("notification-v2", ann()))
        self.assertEqual(self.bot.sent, [])

    async def test_unbound_group_produces_nothing(self):
        await self.pusher._dispatch(event("notification-v2", ann(groupId="grp_other")))
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(self.pusher.skipped, 1)

    async def test_missing_payload_is_skipped(self):
        await self.pusher._dispatch(event("notification-v2", None))
        self.assertEqual(self.bot.sent, [])

    async def test_no_bot_means_skip_not_queue(self):
        pusher = NotificationPusher(FakeCore(), store=self.store,
                                    bot_provider=lambda: None,
                                    extractor=payload_mod.extract)
        await pusher._dispatch(event("notification-v2", ann()))
        self.assertEqual(pusher.skipped, 1)

    async def test_send_failure_is_counted(self):
        bot = FakeBot(fail=True)
        pusher = NotificationPusher(FakeCore(), store=self.store,
                                    bot_provider=lambda: bot,
                                    extractor=payload_mod.extract)
        await pusher._dispatch(event("notification-v2", ann()))
        self.assertEqual(pusher.failed, 2)
        self.assertEqual(pusher.pushed, 0)


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_stops_when_core_returns_none(self):
        class NoneCore:
            async def next_ws_event(self):
                return None

        pusher = NotificationPusher(NoneCore(), store=FakeStore({}),
                                    bot_provider=lambda: None,
                                    extractor=payload_mod.extract)
        task = pusher.start()
        await asyncio.wait_for(task, timeout=2)
        self.assertTrue(task.done())

    async def test_close_cancels_task(self):
        pusher = NotificationPusher(FakeCore(), store=FakeStore({}),
                                    bot_provider=lambda: None,
                                    extractor=payload_mod.extract)
        pusher.start()
        await asyncio.sleep(0)
        await pusher.close()
        self.assertIsNone(pusher._task)


if __name__ == "__main__":
    unittest.main()
