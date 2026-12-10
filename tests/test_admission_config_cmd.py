"""`#bot admission` 的解析与状态展示。

命令解析比处理器本身更容易写错，所以把它抽成 `admit_command` 直接测：
参数写错时**什么都没改**，这一点比提示文案重要得多。
"""

import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pkg_ctx as _pkg_ctx

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-cmd-", dir="D:/.cache")
_localstore = ModuleType("nonebot_plugin_localstore")
_localstore.get_data_dir = lambda name: Path(_directory.name)
config_module = _pkg_ctx.load_stubbed("services/group_config.py",
                                      {"nonebot_plugin_localstore": _localstore})


class FakeMatcherGroup:
    def handle(self):
        return lambda func: func


def _authorization_stub():
    stub = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
    stub.ACTIONS = {}

    async def authorize(*args, **kwargs):
        raise AssertionError("配置命令的解析不该触发授权检查")

    stub.authorize = authorize
    return stub


import nonebot                                                            # noqa: E402
with patch.object(nonebot, "on_command", lambda *a, **k: FakeMatcherGroup()):
    plugin = _pkg_ctx.load_stubbed("plugins/config_manager.py", {
        f"{_pkg_ctx.PKG}.services.authorization": _authorization_stub(),
        "nonebot_plugin_localstore": _localstore,
    })

GroupConfig = config_module.GroupConfig
EnforceMode = config_module.EnforceMode
BindingMode = config_module.BindingMode


def make_config(**overrides):
    values = {"qq_group_id": "200"}
    values.update(overrides)
    return GroupConfig(**values)


def run(config, *parts):
    return plugin.admit_command(config, list(parts))


class AdmissionCommandTests(unittest.TestCase):
    def test_switch_and_modes_are_applied(self):
        config = make_config()
        self.assertIsNone(run(config, "admission", "on"))
        self.assertTrue(config.admission_enabled)
        self.assertIsNone(run(config, "admission", "off"))
        self.assertFalse(config.admission_enabled)
        self.assertIsNone(run(config, "admission", "enforce", "AUDIT"))
        self.assertIs(config.enforce_mode, EnforceMode.AUDIT)
        # 等级大小写都认，存进去的永远是枚举。
        self.assertIsNone(run(config, "admission", "binding", "b2"))
        self.assertIs(config.binding_mode, BindingMode.B2)

    def test_missing_action_is_an_error_not_a_crash(self):
        """查看动作由处理器先拦下；这里只是不让漏了前置判断时 IndexError。"""
        self.assertIsNotNone(run(make_config(), "admission"))

    def test_channels_replace_and_clear(self):
        config = make_config()
        self.assertIsNone(run(config, "admission", "channel", "888", "999"))
        self.assertEqual(config.review_channel, ["888", "999"])
        self.assertIsNone(run(config, "admission", "channel", "clear"))
        self.assertEqual(config.review_channel, [])

    def test_roles_accumulate_and_dedupe(self):
        config = make_config()
        self.assertIsNone(run(config, "admission", "roles", "add", "grol_a", "grol_b"))
        self.assertEqual(config.auto_roles["add"], ["grol_a", "grol_b"])
        self.assertIsNone(run(config, "admission", "roles", "add", "grol_b", "grol_c"))
        self.assertEqual(config.auto_roles["add"], ["grol_a", "grol_b", "grol_c"])
        self.assertIsNone(run(config, "admission", "roles", "remove", "grol_x"))
        self.assertEqual(config.auto_roles["remove"], ["grol_x"])
        # 清空只清空那一组，另一组不动。
        self.assertIsNone(run(config, "admission", "roles", "clear", "add"))
        self.assertEqual(config.auto_roles, {"add": [], "remove": ["grol_x"]})

    def test_bad_arguments_change_nothing(self):
        config = make_config(auto_roles={"add": ["grol_a"], "remove": []},
                             review_channel=["888"])
        cases = (
            (("admission", "enforce", "sometimes"), "未知的处置模式"),
            (("admission", "binding", "B9"), "未知的证据等级"),
            (("admission", "nonsense"), "未知的准入子命令"),
            (("admission", "roles", "grant", "grol_a"), "未知的准入子命令"),
        )
        for parts, title in cases:
            with self.subTest(parts=parts):
                error = run(config, *parts)
                self.assertIsNotNone(error)
                self.assertEqual(error[0], title)
        # 一次都没落地。
        self.assertEqual(config.auto_roles["add"], ["grol_a"])
        self.assertEqual(config.review_channel, ["888"])

    def test_role_names_are_rejected_by_the_config_check(self):
        """解析放行、校验拦住：角色名不是 ID 这个判断只在 validate 里有一份。"""
        config = make_config()
        self.assertIsNone(run(config, "admission", "roles", "add", "管理员"))
        with self.assertRaises(ValueError) as caught:
            config.validate()
        self.assertIn("grol_", str(caught.exception))

    def test_off_with_a_higher_level_is_refused_by_the_same_check_the_save_uses(self):
        """`#bot admission enforce off` 之后如果等级还是 B3，保存就会失败并说明原因。"""
        config = make_config(binding_mode=BindingMode.B3)
        self.assertIsNone(run(config, "admission", "enforce", "off"))
        self.assertIs(config.enforce_mode, EnforceMode.OFF)
        with self.assertRaises(ValueError) as caught:
            config.validate()
        self.assertIn("自相矛盾", str(caught.exception))

    def test_status_shows_every_field_an_admin_needs(self):
        config = make_config(admission_enabled=True, enforce_mode=EnforceMode.AUDIT,
                             binding_mode=BindingMode.B2, review_channel=["888"],
                             auto_roles={"add": ["grol_a"], "remove": ["grol_b"]})
        text = plugin._admission_status(config)
        for needle in ("on", "audit", "B2", "888", "grol_a", "grol_b", "自相矛盾"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
