"""实例展示层的纯离线性状测试。

不联网、不构造真实 Core：只验证模型派生值与 getInstance 的 null 响应边界。
"""

from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

import httpx

import pkg_ctx as _pkg_ctx


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

models = _pkg_ctx.load("utils/VRC/vrc_models.py")


def instance(**overrides):
    payload = {"instanceId": "12345", "world": {"id": "wrld_a", "name": "Test World"}, "memberCount": 3}
    payload.update(overrides)
    return models.Instance(**payload)


class InstanceDerivedValueTests(unittest.TestCase):
    def test_link_prefers_short_name_and_falls_back_to_secure_name(self):
        self.assertEqual(instance(shortName="abc123", secureName="7eavhhng").instance_link,
                         "https://vrch.at/abc123")
        # shortName 可空而 secureName 必有，回退不是同义重复。
        self.assertEqual(instance(shortName=None, secureName="7eavhhng").instance_link,
                         "https://vrch.at/7eavhhng")
        self.assertIsNone(instance().instance_link)

    def test_access_state_never_guesses_admission(self):
        # 明确可进优先于排队与满员。
        self.assertEqual(instance(hasCapacityForYou=True, queueEnabled=True, queueSize=4).access_state, "可进")
        self.assertEqual(instance(queueEnabled=True, queueSize=4).access_state, "排队4")
        self.assertEqual(instance(hasCapacityForYou=False).access_state, "已满")
        self.assertEqual(instance(full=True).access_state, "已满")
        # 无信号时必须报未知，不能默认成可进。
        self.assertEqual(instance().access_state, "未知")
        # queueEnabled 但队列为空不算排队。
        self.assertEqual(instance(queueEnabled=True, queueSize=0).access_state, "未知")

    def test_access_notes_only_describe_restrictions(self):
        self.assertEqual(instance().access_notes, [])
        self.assertEqual(instance(ageGate=True, minimumAvatarPerformance="Medium").access_notes,
                         ["18+", "限模型 Medium"])
        self.assertEqual(instance(closedAt="2026-12-25T20:00:00Z").access_notes, ["已排定关闭"])
        self.assertEqual(instance(active=False).access_notes, ["已关闭"])

    def test_avatar_performance_none_is_not_a_restriction(self):
        """枚举里的 None 表示不限制，与字段缺失、可空一样不产出标签。"""
        for value in ("None", None, ""):
            with self.subTest(value=value):
                self.assertEqual(instance(minimumAvatarPerformance=value).access_notes, [])

    def test_role_restricted_is_never_rendered(self):
        """社区规范未定义 roleRestricted 语义，且会缺失或为 null；确认前不呈现。"""
        for value in (True, False, None):
            with self.subTest(value=value):
                self.assertEqual(instance(roleRestricted=value).access_notes, [])
        # 字段本身仍要能接住 true/false/null 三种形态，不能因难判定就丢掉。
        self.assertTrue(instance(roleRestricted=True).roleRestricted)
        self.assertIsNone(instance().roleRestricted)

    def test_instance_access_type_is_not_group_access_type(self):
        """accessType 是折叠值，groupAccessType 是群内可见性，两者互不替代。"""
        detail = instance(accessType="groupPlus", groupAccessType="plus")
        self.assertEqual(detail.accessType, "groupPlus")
        self.assertEqual(detail.groupAccessType, "plus")

    def test_unknown_fields_survive_extra_allow(self):
        detail = instance(displayName="Chill Room")
        self.assertEqual(detail.displayName, "Chill Room")
        self.assertEqual(detail.worldName, "Test World")


class AdapterContractTests(unittest.TestCase):
    """适配层的固定契约，直接对纯函数断言。"""

    def setUp(self):
        # vrc_adapter 在导入期就会 require 真 OBLP，并向上拿 utils 客户端工厂。
        # 这里只验传输/校验/解析三件纯函数，用替身截断，不加载任何真实插件。
        authorization = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
        async def authorize(*args, **kwargs):
            raise AssertionError("adapter contract tests must not authorize")
        authorization.authorize = authorize
        utils = ModuleType(f"{_pkg_ctx.PKG}.utils")
        utils.get_vrc_client = lambda: None
        self.patch = patch.dict(sys.modules, {
            f"{_pkg_ctx.PKG}.services.authorization": authorization,
            f"{_pkg_ctx.PKG}.utils": utils,
        })
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.adapter = _pkg_ctx.load("services/vrc_adapter.py")

    def test_absent_instance_is_null_not_protocol_error(self):
        """规范：无效 instanceId 返回 HTTP200 + null，属于“没有这个实例”。"""
        parsed = self.adapter._parse("get_instance", models.Instance,
                                     httpx.Response(200, content=b"null"))
        self.assertIsNone(parsed)
        with self.assertRaises(self.adapter.ProtocolError):
            self.adapter._parse("get_instance", models.Instance, httpx.Response(200, json=[]))
        with self.assertRaises(self.adapter.ProtocolError):
            # 非 200 仍然是失败，不因 null 分支而放宽。
            self.adapter._parse("get_instance", models.Instance,
                                httpx.Response(404, content=b"null"))


if __name__ == "__main__":
    unittest.main()
