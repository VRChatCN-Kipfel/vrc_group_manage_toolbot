"""严格帮助模式的渲染与裁剪。

普通模式原样展示；严格模式按权限过滤，一条都不可见时明确告知，
且**不提示“还有更多”**——部署者的意图是让用户只知道自己能用的部分。
"""

import ast
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pkg_ctx as _pkg_ctx

help_view = _pkg_ctx.load("services/help_view.py")
Subcommand = help_view.Subcommand
CommandHelp = help_view.CommandHelp
render_help = help_view.render_help
collect_allowed = help_view.collect_allowed

SPEC = CommandHelp(
    name="gposts",
    subcommands=(
        Subcommand("list", "gposts", "list", "列出"),
        Subcommand("add", "gpost", "add", "发布"),
        Subcommand("del", "gpost_del", "del", "删除"),
    ),
    note="说明文字。",
)


class RenderTests(unittest.TestCase):
    def test_normal_mode_shows_everything(self):
        text = render_help(SPEC, None)
        for name in ("list", "add", "del"):
            self.assertIn(name, text)
        self.assertIn("说明文字。", text)

    def test_strict_mode_filters_by_permission(self):
        text = render_help(SPEC, {"gposts"})
        self.assertIn("list", text)
        self.assertNotIn("add", text)
        self.assertNotIn("del", text)

    def test_strict_mode_hides_that_something_was_removed(self):
        """不能出现“还有更多”的暗示：那等于泄露存在别的命令。"""
        text = render_help(SPEC, {"gposts"})
        for phrase in ("严格模式", "仅显示", "部分子命令", "更多"):
            with self.subTest(phrase=phrase):
                self.assertNotIn(phrase, text)

    def test_strict_mode_with_no_permission_says_so(self):
        text = render_help(SPEC, set())
        self.assertIn("请求被拒绝", text)
        self.assertIn("咨询管理员", text)
        # 空集合时不应渲染出任何子命令行。
        for name in ("list", "add", "del"):
            self.assertNotIn(f"  {name}", text)

    def test_note_is_kept_when_partially_visible(self):
        text = render_help(SPEC, {"gpost"})
        self.assertIn("add", text)
        self.assertIn("说明文字。", text)

    def test_all_actions_deduplicates(self):
        spec = CommandHelp(name="x", subcommands=(
            Subcommand("a", "same", "a", "A"),
            Subcommand("b", "same", "b", "B"),
            Subcommand("c", "other", "c", "C"),
        ))
        self.assertEqual(spec.all_actions(), ("same", "other"))


class CollectAllowedTests(unittest.IsolatedAsyncioTestCase):
    async def test_collects_only_truthy(self):
        allowed = {"gpost", "gpost_del"}

        async def checker(action):
            return action in allowed

        result = await collect_allowed(checker, ["gposts", "gpost", "gpost_del"])
        self.assertEqual(result, {"gpost", "gpost_del"})

    async def test_exception_counts_as_denied(self):
        """严格模式失败即收紧：查询异常不能当作有权限。"""
        async def checker(action):
            if action == "gpost":
                raise RuntimeError("service down")
            return True

        result = await collect_allowed(checker, ["gposts", "gpost"])
        self.assertEqual(result, {"gposts"})
        self.assertNotIn("gpost", result)


class ConfigTests(unittest.TestCase):
    """环境变量开关：默认必须关闭，不设变量时行为与之前完全一致。

    这里只抽取纯函数 _read_strict_help 来测：global_config 模块在导入期
    require 了 localstore，需要完整的 NoneBot 运行时，不适合单测。
    """

    def setUp(self):
        import ast
        source = (ROOT / "services/global_config.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        wanted = {"_read_strict_help"}
        nodes = [n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name in wanted]
        self.assertEqual(len(nodes), 1, "未找到 _read_strict_help")
        consts = [n for n in tree.body
                  if isinstance(n, ast.Assign)
                  and getattr(n.targets[0], "id", None) in {"STRICT_HELP_ENV", "_TRUTHY"}]
        env = {"os": __import__("os")}
        exec(compile(ast.Module(body=consts + nodes, type_ignores=[]),
                     "strict-help", "exec"), env)
        self.read = env["_read_strict_help"]
        self.env_name = env["STRICT_HELP_ENV"]

    def _with(self, value):
        import os
        from unittest.mock import patch
        if value is None:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(self.env_name, None)
                return self.read()
        with patch.dict(os.environ, {self.env_name: value}):
            return self.read()

    def test_default_is_off(self):
        self.assertFalse(self._with(None))
        self.assertEqual(self.env_name, "VRC_STRICT_HELP")

    def test_truthy_values_enable(self):
        for raw in ("1", "true", "TRUE", "yes", "on", " True "):
            with self.subTest(raw=raw):
                self.assertTrue(self._with(raw))

    def test_falsy_values_stay_off(self):
        for raw in ("0", "false", "no", "off", "", "garbage"):
            with self.subTest(raw=raw):
                self.assertFalse(self._with(raw))


class CommandWiringTests(unittest.TestCase):
    """确认命令层走的是同一套渲染，而不是留着硬编码帮助。"""

    def setUp(self):
        self.admin = (ROOT / "plugins/group_admin.py").read_text(encoding="utf-8")
        self.roles = (ROOT / "plugins/group_roles.py").read_text(encoding="utf-8")

    def test_help_strings_are_structured(self):
        for name in ("GPOSTS_HELP", "GANNOUNCE_HELP", "GCAL_HELP"):
            with self.subTest(name=name):
                self.assertIn(name, self.admin)
        self.assertIn("GROLE_HELP", self.roles)
        # 旧的整段硬编码用法常量不应再存在。
        for stale in ("_GPOSTS_USAGE", "_GANNOUNCE_USAGE", "_GCAL_USAGE"):
            with self.subTest(stale=stale):
                self.assertNotIn(stale, self.admin)

    def test_render_is_used_at_call_sites(self):
        self.assertIn("render_command_help(", self.admin)
        self.assertIn("_render_grole_help(", self.roles)

    def test_subcommand_tables_carry_permission_nodes(self):
        """每条子命令都要带节点，否则裁剪时无从判断。"""
        tree = ast.parse(self.admin)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and getattr(node.func, "id", None) == "Subcommand"):
                # Subcommand(name, action, usage, summary)
                self.assertGreaterEqual(len(node.args), 4)
                self.assertTrue(isinstance(node.args[1], ast.Constant))


if __name__ == "__main__":
    unittest.main()
