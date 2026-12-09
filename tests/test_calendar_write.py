"""活动时间解析与写操作契约。

时间错一小时比报错严重得多，所以解析规则要钉死：无时区输入一律按宿主
本地时区补全，含义不清就拒绝。
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pkg_ctx as _pkg_ctx

event_time = _pkg_ctx.load("services/event_time.py")
parse_local_time = event_time.parse_local_time
describe_span = event_time.describe_span
TimeParseError = event_time.TimeParseError

# 固定用 +08:00，避免测试机时区影响断言。
CST = timezone(timedelta(hours=8))


class ParseTimeTests(unittest.TestCase):
    def test_full_date_is_treated_as_local(self):
        self.assertEqual(parse_local_time("2026-12-25 20:00", tz=CST),
                         "2026-12-25T20:00:00+08:00")

    def test_t_separator_and_seconds(self):
        self.assertEqual(parse_local_time("2026-12-25T20:00", tz=CST),
                         "2026-12-25T20:00:00+08:00")
        self.assertEqual(parse_local_time("2026-12-25 20:00:30", tz=CST),
                         "2026-12-25T20:00:30+08:00")

    def test_explicit_timezone_is_respected(self):
        """已经带时区的不再套本地时区，否则会把 UTC 12:00 当成本地 12:00。"""
        self.assertEqual(parse_local_time("2026-12-25T12:00:00Z"),
                         "2026-12-25T12:00:00+00:00")
        self.assertEqual(parse_local_time("2026-12-25T20:00:00+08:00"),
                         "2026-12-25T20:00:00+08:00")

    def test_year_omitted_rolls_to_next_year_when_past(self):
        """只写 12-25，而当年该日已过，应落到明年而不是过去的日期。"""
        now = datetime(2026, 12, 26, 10, 0, tzinfo=CST)
        self.assertEqual(parse_local_time("12-25 20:00", now=now, tz=CST),
                         "2027-12-25T20:00:00+08:00")

    def test_year_omitted_stays_this_year_when_future(self):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=CST)
        self.assertEqual(parse_local_time("12-25 20:00", now=now, tz=CST),
                         "2026-12-25T20:00:00+08:00")

    def test_garbage_is_rejected(self):
        for raw in ("", "   ", "abc", "2026-13-45 99:99", "明天晚上"):
            with self.subTest(raw=raw):
                with self.assertRaises(TimeParseError):
                    parse_local_time(raw)


class DescribeSpanTests(unittest.TestCase):
    def test_normal_span(self):
        text = describe_span("2026-12-25T20:00:00+08:00", "2026-12-25T22:30:00+08:00")
        self.assertIn("2小时30分", text)

    def test_reversed_span_is_flagged(self):
        text = describe_span("2026-12-25T22:00:00+08:00", "2026-12-25T20:00:00+08:00")
        self.assertIn("不晚于", text)

    def test_broken_input_does_not_crash(self):
        self.assertIsInstance(describe_span("x", "y"), str)


class CalendarWriteContractTests(unittest.TestCase):
    """请求体必须显式 isDraft=false，否则建出来是草稿。"""

    def setUp(self):
        from types import ModuleType
        from unittest.mock import patch
        self.patch_mod = ModuleType
        authorization = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
        async def authorize(*a, **k):
            raise AssertionError("contract tests must not authorize")
        authorization.authorize = authorize
        utils = ModuleType(f"{_pkg_ctx.PKG}.utils")
        utils.get_vrc_client = lambda: None
        self._patch = patch.dict(sys.modules, {
            f"{_pkg_ctx.PKG}.services.authorization": authorization,
            f"{_pkg_ctx.PKG}.utils": utils,
        })
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.adapter = _pkg_ctx.load("services/vrc_adapter.py")

    def _params(self, **over):
        base = {
            "group_id": "grp_a", "title": "Party", "description": "Come in",
            "category": "music", "access_type": "group",
            "starts_at": "2026-12-25T20:00:00+08:00",
            "ends_at": "2026-12-25T22:00:00+08:00",
            "notify": False, "role_ids": [], "platforms": [], "languages": [], "tags": [],
        }
        base.update(over)
        return base

    def test_create_always_sets_is_draft_false(self):
        path, kwargs = self.adapter._transport(
            "create_group_calendar_event", self._params())
        self.assertEqual(path, "/calendar/grp_a/event")
        self.assertIs(kwargs["json"]["isDraft"], False)

    def test_update_uses_event_path(self):
        path, kwargs = self.adapter._transport(
            "update_group_calendar_event", self._params(event_id="cal_1"))
        self.assertEqual(path, "/calendar/grp_a/cal_1/event")
        self.assertIs(kwargs["json"]["isDraft"], False)

    def test_delete_uses_bare_event_path(self):
        path, kwargs = self.adapter._transport(
            "delete_group_calendar_event", {"group_id": "grp_a", "event_id": "cal_1"})
        self.assertEqual(path, "/calendar/grp_a/cal_1")
        self.assertEqual(kwargs, {})

    def test_empty_lists_are_omitted(self):
        _, kwargs = self.adapter._transport(
            "create_group_calendar_event", self._params())
        for key in ("roleIds", "platforms", "languages", "tags"):
            self.assertNotIn(key, kwargs["json"])

    def test_validation_enforces_enums_and_lengths(self):
        validate = self.adapter._validate
        self.assertTrue(validate("create_group_calendar_event", self._params()))
        # title 上限 64
        self.assertFalse(validate("create_group_calendar_event",
                                  self._params(title="x" * 65)))
        self.assertFalse(validate("create_group_calendar_event", self._params(title="")))
        # category / accessType 是固定枚举
        self.assertFalse(validate("create_group_calendar_event",
                                  self._params(category="party")))
        self.assertFalse(validate("create_group_calendar_event",
                                  self._params(access_type="friends")))
        # platforms 枚举、tags 上限 5、languages 上限 3
        self.assertFalse(validate("create_group_calendar_event",
                                  self._params(platforms=["windows"])))
        self.assertFalse(validate("create_group_calendar_event",
                                  self._params(tags=["t"] * 6)))
        self.assertFalse(validate("create_group_calendar_event",
                                  self._params(languages=["eng", "jpn", "kor", "fra"])))
        # event_id 必须是 cal_
        self.assertFalse(validate("delete_group_calendar_event",
                                  {"group_id": "grp_a", "event_id": "not_x"}))


if __name__ == "__main__":
    unittest.main()
