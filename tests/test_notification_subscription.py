"""通知类型的逐项订阅与 `all` 特殊键。

`all` 不是一个独立的总开关字段，而是展开成逐个类型写入 —— 否则会出现
两层开关叠加、用户关了某一个类型却仍收不到、又判断不出是哪层拦住的
局面。
"""

from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pkg_ctx as _pkg_ctx

payload_mod = _pkg_ctx.load("services/event_payload.py")
ALL_KEY = payload_mod.ALL_KEY
PUSHABLE_TYPES = payload_mod.PUSHABLE_TYPES
TYPE_ALIASES = payload_mod.TYPE_ALIASES
expand_selector = payload_mod.expand_selector
resolve_type = payload_mod.resolve_type


class ExpandSelectorTests(unittest.TestCase):
    def test_all_expands_to_every_type(self):
        self.assertEqual(set(expand_selector("all")), set(PUSHABLE_TYPES))
        # 大小写与空白都不影响。
        self.assertEqual(set(expand_selector(" ALL ")), set(PUSHABLE_TYPES))
        self.assertEqual(ALL_KEY, "all")

    def test_alias_resolves_to_single_type(self):
        self.assertEqual(expand_selector("announcement"), ("group.announcement",))
        self.assertEqual(expand_selector("post"), ("group.post",))
        self.assertEqual(expand_selector("invite"), ("group.invite",))

    def test_full_type_name_also_works(self):
        self.assertEqual(expand_selector("group.announcement"), ("group.announcement",))
        self.assertEqual(expand_selector("event.announcement"), ("event.announcement",))

    def test_alias_lookup_is_case_insensitive(self):
        self.assertEqual(expand_selector("JoinRequest"), ("group.joinRequest",))

    def test_unknown_returns_empty(self):
        """未知名字返回空集合，调用方据此拒绝；绝不模糊匹配。"""
        for bad in ("", "  ", "nope", "group.nope", None, 123):
            with self.subTest(bad=bad):
                self.assertEqual(expand_selector(bad), ())

    def test_every_pushable_type_is_reachable(self):
        """每种可推送类型都要有可用的开关写法，否则用户开不了。"""
        for kind in PUSHABLE_TYPES:
            with self.subTest(kind=kind):
                self.assertEqual(resolve_type(kind), kind)

    def test_aliases_all_point_to_real_types(self):
        for alias, kind in TYPE_ALIASES.items():
            with self.subTest(alias=alias):
                self.assertIn(kind, PUSHABLE_TYPES)

    def test_all_is_not_a_type(self):
        """`all` 只是操作选择器，不能当成真实通知类型。"""
        self.assertNotIn(ALL_KEY, PUSHABLE_TYPES)
        self.assertIsNone(resolve_type(ALL_KEY))


class ConfigModelTests(unittest.TestCase):
    """GroupConfig 的订阅存储：逐类型 bool，无单独总开关字段。"""

    def _config(self):
        import importlib.util
        from unittest.mock import patch
        from types import ModuleType
        # group_config 导入期依赖 localstore，用桩替换掉。
        pkg = ModuleType(f"{_pkg_ctx.PKG}.services")
        pkg.__path__ = [str(ROOT / "services")]
        sys.modules.setdefault(f"{_pkg_ctx.PKG}.services", pkg)
        stubs = {
            "nonebot_plugin_localstore": ModuleType("nonebot_plugin_localstore"),
            f"{_pkg_ctx.PKG}.services.event_payload": payload_mod,
        }
        stubs["nonebot_plugin_localstore"].get_data_dir = lambda *a, **k: ROOT
        spec = _pkg_ctx.spec_for("services/group_config.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, stubs):
            spec.loader.exec_module(module)
        return module

    def test_default_is_all_off(self):
        module = self._config()
        config = module.GroupConfig(qq_group_id="111")
        for kind in PUSHABLE_TYPES:
            self.assertFalse(config.is_notification_enabled(kind))

    def test_set_single_type(self):
        module = self._config()
        config = module.GroupConfig(qq_group_id="111")
        config.set_notification("group.announcement", True)
        self.assertTrue(config.is_notification_enabled("group.announcement"))
        # 其它类型不受影响。
        self.assertFalse(config.is_notification_enabled("group.post"))

    def test_set_all_via_expansion(self):
        """`all` 由命令层展开后逐个写入，模型层只认具体类型。"""
        module = self._config()
        config = module.GroupConfig(qq_group_id="111")
        config.set_notifications(expand_selector("all"), True)
        for kind in PUSHABLE_TYPES:
            self.assertTrue(config.is_notification_enabled(kind))
        config.set_notifications(expand_selector("all"), False)
        for kind in PUSHABLE_TYPES:
            self.assertFalse(config.is_notification_enabled(kind))

    def test_unknown_type_is_rejected(self):
        module = self._config()
        config = module.GroupConfig(qq_group_id="111")
        with self.assertRaises(ValueError):
            config.set_notification("boop", True)
        with self.assertRaises(ValueError):
            config.set_notification("all", True)

    def test_no_separate_master_switch_field(self):
        """不允许再出现 notify_vrc_events 这种总开关：会与逐类型叠加。"""
        source = (ROOT / "services/group_config.py").read_text(encoding="utf-8")
        self.assertNotIn("notify_vrc_events", source)
        self.assertIn("notifications:", source)


class PusherWiringTests(unittest.TestCase):
    def test_pusher_reads_per_type_subscription(self):
        source = (ROOT / "services/notification_pusher.py").read_text(encoding="utf-8")
        self.assertIn("is_notification_enabled(payload.kind)", source)
        self.assertNotIn("notify_vrc_events", source)


class NotifyCommandTextTests(unittest.TestCase):
    """状态页必须告诉用户下一步怎么改，否则看完只知道现状。"""

    def setUp(self):
        source = (ROOT / "plugins/config_manager.py").read_text(encoding="utf-8")
        import ast
        tree = ast.parse(source)
        nodes = [n for n in tree.body
                 if isinstance(n, ast.FunctionDef)
                 and n.name in {"_notify_status", "_notify_help"}]
        consts = [n for n in tree.body if isinstance(n, ast.Assign)
                  and getattr(n.targets[0], "id", None) in {"_ALIAS_OF"}]
        env = {"PUSHABLE_TYPES": PUSHABLE_TYPES,
               "ALL_KEY": ALL_KEY,
               "TYPE_ALIASES": TYPE_ALIASES}
        exec(compile(ast.Module(body=consts + nodes, type_ignores=[]),
                     "notify-text", "exec"), env)
        self.status_fn = env["_notify_status"]
        self.help_fn = env["_notify_help"]

    def _config(self, enabled=()):
        return type("C", (), {
            "is_notification_enabled": lambda self_kind, kind: kind in enabled,
        })()

    def test_status_points_to_help(self):
        text = self.status_fn(self._config())
        self.assertIn("#bot notify help", text)

    def test_status_points_to_binding_check(self):
        """订阅了却不生效，常见原因是群没绑定。"""
        text = self.status_fn(self._config())
        self.assertIn("#bindgroup", text)

    def test_status_still_lists_every_type(self):
        text = self.status_fn(self._config(enabled=("group.post",)))
        for alias in TYPE_ALIASES:
            with self.subTest(alias=alias):
                self.assertIn(alias, text)

    def test_help_documents_all_and_single_type(self):
        text = self.help_fn()
        self.assertIn(f"#bot notify {ALL_KEY}", text)
        self.assertIn("#bot notify <类型> on|off", text)

    def test_help_lists_every_alias(self):
        text = self.help_fn()
        for alias in TYPE_ALIASES:
            with self.subTest(alias=alias):
                self.assertIn(alias, text)

    def test_help_subcommand_is_actually_handled(self):
        """状态页让用户用 #bot notify help，那它就必须真能执行。"""
        source = (ROOT / "plugins/config_manager.py").read_text(encoding="utf-8")
        self.assertIn('parts[1].lower() in {"help", "?"}', source)


if __name__ == "__main__":
    unittest.main()
