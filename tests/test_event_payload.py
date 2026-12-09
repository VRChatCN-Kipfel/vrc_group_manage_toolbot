"""notification-v2 的载荷提取与推送。

设计要点：
- 数据源是 notification-v2，不是 group-* 事件（后者没有内容）
- 优先用 data 里的结构化字段，顶层 title/message 仅作补充
- 顶层字段可能是本地化 key（规范里有 titleKey/messageKey 暗示），
  看起来像 key 就丢弃，宁可少展示
"""

from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pkg_ctx as _pkg_ctx

payload_mod = _pkg_ctx.load("services/event_payload.py")
extract = payload_mod.extract
clean = payload_mod.clean
looks_like_key = payload_mod.looks_like_key
PUSHABLE_TYPES = payload_mod.PUSHABLE_TYPES


def content(kind, **over):
    base = {
        "type": kind,
        "groupId": "grp_target",
        "data": {},
    }
    base.update(over)
    return base


class KeyHeuristicTests(unittest.TestCase):
    def test_template_keys_are_detected(self):
        for value in ("notification.group.announcement.title",
                      "group_post_title",
                      "notification-v2-message"):
            with self.subTest(value=value):
                self.assertTrue(looks_like_key(value))

    def test_real_text_is_not_a_key(self):
        for value in ("周末活动公告", "Weekend party", "圣诞 活动"):
            with self.subTest(value=value):
                self.assertFalse(looks_like_key(value))

    def test_clean_drops_keys_and_blanks(self):
        self.assertEqual(clean("notification.group.post.title"), "")
        self.assertEqual(clean("   "), "")
        self.assertEqual(clean(None), "")
        self.assertEqual(clean("x" * 501), "")
        self.assertEqual(clean("正常标题"), "正常标题")


class ExtractTests(unittest.TestCase):
    def test_group_announcement(self):
        payload = extract(content(
            "group.announcement",
            data={"groupName": "Kipfel", "announcementTitle": "周末活动"},
            title="周末活动公告", message="周六晚八点",
        ))
        self.assertIsNotNone(payload)
        self.assertEqual(payload.group_id, "grp_target")
        self.assertIn("Kipfel", payload.text)
        self.assertIn("周末活动", payload.text)

    def test_unpushable_type_returns_none(self):
        for kind in ("boop", "badge.earned", "economy.alert", "moderation.notice"):
            with self.subTest(kind=kind):
                self.assertIsNone(extract(content(kind)))

    def test_missing_group_id_returns_none(self):
        """定位不到接收群就没有推送意义。"""
        self.assertIsNone(extract({"type": "group.post", "title": "T", "data": {}}))

    def test_all_group_types_are_pushable(self):
        group_types = [k for k in PUSHABLE_TYPES if k.startswith("group.")]
        self.assertGreaterEqual(len(group_types), 8)
        for kind in group_types:
            with self.subTest(kind=kind):
                self.assertIsNotNone(extract(content(kind)))

    def test_event_announcement_is_pushable(self):
        """活动公告不属于 group.* 前缀，但同样与群相关。"""
        payload = extract(content(
            "event.announcement",
            data={"ownerName": "Kipfel", "title": "冬季音乐节"},
            title="活动公告", message="欢迎参加",
        ))
        self.assertIsNotNone(payload)
        self.assertIn("冬季音乐节", payload.text)

    def test_key_like_title_is_dropped_but_data_survives(self):
        """标题是 key 时不展示它，但 data 里的真实字段仍然可用。"""
        payload = extract(content(
            "group.announcement",
            data={"groupName": "Kipfel", "announcementTitle": "真实标题"},
            title="notification.group.announcement.title",
            message="notification.group.announcement.message",
        ))
        self.assertNotIn("notification.", payload.text)
        self.assertIn("真实标题", payload.text)

    def test_no_content_at_all_says_so(self):
        payload = extract(content("group.post"))
        self.assertIsNotNone(payload)
        self.assertIn("无可用内容", payload.text)

    def test_message_is_capped(self):
        long_text = "很长的内容" * 400
        payload = extract(content("group.post", title=long_text[:400], message=long_text))
        self.assertLessEqual(len(payload.text), payload_mod.MAX_MESSAGE)


class WhitelistSyncTests(unittest.TestCase):
    """监听层的字段白名单必须覆盖 payload 层要读的字段。"""

    def test_ws_whitelist_covers_payload_fields(self):
        ws_source = (ROOT / "utils/VRC/vrc_ws.py").read_text(encoding="utf-8")
        needed = set()
        for keys in payload_mod.PUSHABLE_DATA.values():
            needed.update(keys)
        for key in needed:
            with self.subTest(key=key):
                self.assertIn(f'"{key}"', ws_source)

    def test_two_gates_allow_notification_v2(self):
        """两道门都要放行 notification-v2，否则事件到不了推送器。"""
        for path in ("utils/VRC/vrc_ws.py", "services/vrc_core.py"):
            source = (ROOT / path).read_text(encoding="utf-8")
            with self.subTest(path=path):
                self.assertIn('"notification-v2"', source)

    def test_payload_only_allowed_for_notification_v2(self):
        core_source = (ROOT / "services/vrc_core.py").read_text(encoding="utf-8")
        self.assertIn('event.type != "notification-v2"', core_source)


class ParseGateTests(unittest.TestCase):
    """监听层裁剪：只留白名单字段，拿不到群 ID 就整条丢弃。"""

    def setUp(self):
        # _notification_payload 是模块级纯函数，可单独抽出验证。
        import ast
        source = (ROOT / "utils/VRC/vrc_ws.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        nodes = [n for n in tree.body
                 if isinstance(n, (ast.FunctionDef, ast.ClassDef))
                 and n.name in {"_notification_payload"}]
        consts = [n for n in tree.body if isinstance(n, ast.Assign)
                  and getattr(n.targets[0], "id", None) in
                  {"_NOTIFICATION_FIELDS", "_NOTIFICATION_DATA_FIELDS", "_GROUP_TOKEN"}]
        env = {"re": __import__("re")}
        exec(compile(ast.Module(body=consts + nodes, type_ignores=[]),
                     "notif", "exec"), env)
        self.trim = env["_notification_payload"]

    def test_keeps_only_whitelisted_fields(self):
        out = self.trim({
            "type": "group.announcement",
            "title": "T", "message": "M", "imageUrl": "https://secret",
            "receiverUserId": "usr_x",
            "data": {"groupId": "grp_a", "groupName": "G", "unexpected": "drop me"},
        })
        self.assertIsNotNone(out)
        self.assertNotIn("imageUrl", out)
        self.assertNotIn("receiverUserId", out)
        self.assertNotIn("unexpected", out["data"])
        self.assertEqual(out["groupId"], "grp_a")

    def test_group_id_from_link_when_data_missing(self):
        out = self.trim({
            "type": "group.post", "title": "T",
            "link": "group:grp_fromlink,cal_abc",
            "data": {},
        })
        self.assertEqual(out["groupId"], "grp_fromlink")

    def test_no_group_id_returns_none(self):
        self.assertIsNone(self.trim({"type": "group.post", "data": {}}))

    def test_non_string_values_are_dropped(self):
        out = self.trim({
            "type": "group.post",
            "data": {"groupId": "grp_a", "groupName": {"nested": "obj"}},
        })
        self.assertNotIn("groupName", out["data"])


if __name__ == "__main__":
    unittest.main()
