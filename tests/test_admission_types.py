"""准入词表与两个轴的配置校验。

两件事在这里钉死：

1. 枚举必须是 `str` 子类。`group_config._save()` 里是 `json.dumps(model_dump())`，
   只有基类是 `str` 的枚举会被当字符串写出；换成单独的 `Enum` 会让整份群配置
   存不进去。同时值本身也不能随便改——它们会落进 JSON，改了就等于让老记录
   变成孤儿。

2. `off + B2/B3` 在**保存与加载两端**都被拒绝，而不是只在一端拦。
   这组配置自相矛盾：`off` 已经把门槛压到 B1，再要求 B3 讲不清楚是想怎样。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

import pkg_ctx as _pkg_ctx

types = _pkg_ctx.load("services/admission_types.py")


class EnumShapeTests(unittest.TestCase):
    def test_every_member_serialises_as_a_plain_string(self):
        for enum_class in (types.ParseKind, types.EvidenceKind, types.Verdict,
                           types.PendingState, types.AdmissionState, types.LinkKind):
            for member in enum_class:
                with self.subTest(enum=enum_class.__name__, member=member.name):
                    self.assertIsInstance(member, str)
                    self.assertEqual(json.loads(json.dumps(member)), member.value)

    def test_persisted_vocabularies_keep_their_values(self):
        """这些值会写进 JSON。改动等于让已经落盘的记录对不上号。"""
        self.assertEqual([m.value for m in types.ParseKind],
                         ["ok", "missing", "ambiguous", "unparsed"])
        self.assertEqual([m.value for m in types.EvidenceKind],
                         ["declaration", "membership", "ownership"])
        self.assertEqual([m.value for m in types.Verdict],
                         ["satisfied", "insufficient", "contradicted", "unknown"])
        self.assertEqual([m.value for m in types.PendingState],
                         ["pending", "approved", "rejected", "expired", "superseded"])
        self.assertEqual([m.value for m in types.AdmissionState],
                         ["awaiting_join", "active", "revoked"])
        self.assertEqual([m.value for m in types.LinkKind], ["confirmed", "unknown"])


class AdmissionConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="vrc-admission-cfg-", dir="D:/.cache")
        self.addCleanup(self.directory.cleanup)
        localstore = ModuleType("nonebot_plugin_localstore")
        localstore.get_data_dir = lambda name: Path(self.directory.name)
        self.module = _pkg_ctx.load_stubbed(
            "services/group_config.py", {"nonebot_plugin_localstore": localstore})
        self.store = self.module.group_config_store
        self.GroupConfig = self.module.GroupConfig
        self.BindingMode = self.module.BindingMode
        self.EnforceMode = self.module.EnforceMode

    def test_defaults_are_disabled_and_lowest_threshold(self):
        config = self.GroupConfig(qq_group_id="1")
        # 必须显式开启：升级之后不能立刻开始自动放人。
        self.assertFalse(config.admission_enabled)
        self.assertIs(config.enforce_mode, self.EnforceMode.STRICT)
        self.assertIs(config.binding_mode, self.BindingMode.B1)
        self.assertEqual(config.review_channel, [])
        self.assertEqual(config.auto_roles, {"add": [], "remove": []})

    def test_strength_orders_the_three_levels(self):
        self.assertEqual([self.BindingMode(v).strength for v in ("B1", "B2", "B3")], [1, 2, 3])

    def test_off_with_higher_threshold_is_rejected_when_built(self):
        for mode in (self.BindingMode.B2, self.BindingMode.B3):
            with self.subTest(mode=mode.value):
                with self.assertRaises(ValueError) as caught:
                    self.GroupConfig(qq_group_id="1", enforce_mode=self.EnforceMode.OFF,
                                     binding_mode=mode)
                self.assertIn("自相矛盾", str(caught.exception))

    def test_the_other_combinations_are_allowed(self):
        for enforce in (self.EnforceMode.STRICT, self.EnforceMode.AUDIT):
            for mode in (self.BindingMode.B1, self.BindingMode.B2, self.BindingMode.B3):
                with self.subTest(enforce=enforce.value, mode=mode.value):
                    config = self.GroupConfig(qq_group_id="1", enforce_mode=enforce,
                                              binding_mode=mode)
                    self.assertIs(config.binding_mode, mode)
        # off 配 B1 是合法的：门槛本来就是 B1。
        config = self.GroupConfig(qq_group_id="1", enforce_mode=self.EnforceMode.OFF,
                                  binding_mode=self.BindingMode.B1)
        self.assertFalse(config.admission_enabled)

    def test_save_side_rejects_the_combination_after_mutation(self):
        """#bot 可以直接改字段，构造期校验绕得过去，所以写盘前必须再过一遍。"""
        config = self.store.get("1")
        config.enforce_mode = self.EnforceMode.OFF
        config.binding_mode = self.BindingMode.B3
        with self.assertRaises(ValueError):
            self.store.set(config)
        # 坏策略没有进文件。
        self.assertFalse(self.store._file.exists())

    def test_load_side_rejects_the_combination(self):
        """文件里已经是非法组合时要炸，不许悄悄退回默认值跑一个月。"""
        payload = {"1": {"qq_group_id": "1", "enforce_mode": "off", "binding_mode": "B3"}}
        self.store._file.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.module.GroupConfigStore()
        # 原文件必须原样保留，不能被默认值覆盖。
        self.assertEqual(json.loads(self.store._file.read_text(encoding="utf-8")), payload)

    def test_config_round_trips_through_json(self):
        config = self.store.get("1")
        config.enforce_mode = self.EnforceMode.AUDIT
        config.binding_mode = self.BindingMode.B3
        config.admission_enabled = True
        config.review_channel = ["123456", "7890"]
        config.auto_roles = {"add": ["grol_aaa"], "remove": ["grol_bbb"]}
        self.store.set(config)
        loaded = self.module.GroupConfigStore().get("1")
        self.assertIs(loaded.enforce_mode, self.EnforceMode.AUDIT)
        self.assertIs(loaded.binding_mode, self.BindingMode.B3)
        self.assertTrue(loaded.admission_enabled)
        self.assertEqual(loaded.review_channel, ["123456", "7890"])
        self.assertEqual(loaded.auto_roles, {"add": ["grol_aaa"], "remove": ["grol_bbb"]})

    def test_auto_roles_only_accepts_role_ids(self):
        rejected = (
            {"add": ["管理员"], "remove": []},          # 角色名不是 ID
            {"add": ["grol_"], "remove": []},           # 空 ID
            {"add": ["grol_" + "a" * 200], "remove": []},
            {"add": ["grol_aaa", "grol_aaa"], "remove": []},   # 重复
            {"add": [], "remove": [], "grant": []},     # 多余的动作名
        )
        for value in rejected:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.GroupConfig(qq_group_id="1", auto_roles=value)
        accepted = self.GroupConfig(qq_group_id="1", auto_roles={"add": ["grol_aaa"], "remove": []})
        self.assertEqual(accepted.auto_roles["add"], ["grol_aaa"])
        # 长度下界要卡在 `grol_` 之后至少一个字符：`grol_a` 是最短的合法 ID。
        self.assertEqual(self.GroupConfig(
            qq_group_id="1", auto_roles={"add": ["grol_a"], "remove": []}
        ).auto_roles["add"], ["grol_a"])
        # 字符集必须与执行层一致。曾经这里只查前缀和长度，`grol_abc!` 能存进配置，
        # 运行到加角色那一步才被判格式无效——配置看着合法，每个申请都失败。
        for bad in ("grol_abc!", "grol_a b", "grol_a/b", "grol_中文"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.GroupConfig(qq_group_id="1", auto_roles={"add": [bad], "remove": []})

    def test_review_channel_accepts_only_group_numbers(self):
        config = self.GroupConfig(qq_group_id="1", review_channel=["123456"])
        self.assertEqual(config.review_channel, ["123456"])
        for bad in (["qq123"], [""]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.GroupConfig(qq_group_id="1", review_channel=bad)
        # 数字类型不会被悄悄转成字符串。
        with self.assertRaises(ValueError):
            self.GroupConfig(qq_group_id="1", review_channel=[123456])


if __name__ == "__main__":
    unittest.main()
