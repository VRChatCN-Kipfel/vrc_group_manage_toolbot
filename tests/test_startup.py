"""启动配置与入口回归测试；不加载业务插件、不读取 .env、不启动服务器。"""

import ast
import asyncio
import importlib.util
from pathlib import Path
import runpy
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]

# 测试可能从 tests/ 目录运行，需要项目根在 sys.path 才能导入 bot 模块。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class StartupConfigTests(unittest.TestCase):
    def test_toml_uses_only_plugin_mapping(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        config = data["tool"]["nonebot"]
        self.assertIsInstance(config["plugins"], dict)
        self.assertNotIn("builtin_plugins", config)
        modules = [name for names in config["plugins"].values() for name in names]
        self.assertEqual(len(modules), len(set(modules)))
        self.assertTrue({
            "nonebot_plugin_localstore", "nonebot_plugin_htmlkit",
            "nonebot_plugin_apscheduler", "nonebot.plugins.echo",
            "nonebot.plugins.single_session",
        }.issubset(modules))
        # 包化后 plugins/ 是包内子包，业务包由 bot.py 显式加载。
        self.assertIsInstance(config.get("plugin_dirs", []), list)
        for directory in config.get("plugin_dirs", []):
            self.assertTrue((ROOT / directory).is_dir())

    def test_installed_nonebot_reads_config_without_loading_plugins(self):
        from nonebot.plugin.load import load_from_toml

        with patch("nonebot.plugin.load.load_all_plugins", return_value=set()) as load:
            self.assertEqual(load_from_toml(str(ROOT / "pyproject.toml")), set())
        modules, directories = load.call_args.args
        self.assertIn("nonebot_plugin_htmlkit", modules)
        self.assertIn("nonebot.plugins.echo", modules)
        # 包化后 plugins/ 是包内子包，业务包由 bot.py 显式加载。
        self.assertEqual(directories, [])

    def test_library_dependencies_declared_before_direct_imports(self):
        """库插件必须在直接导入之前 require，否则加载顺序会出错。"""
        tree = ast.parse((ROOT / "__init__.py").read_text(encoding="utf-8"))
        declarations = {
            node.value.args[0].value: node.lineno
            for node in tree.body
            if isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", None) == "require"
            and node.value.args
            and isinstance(node.value.args[0], ast.Constant)
        }
        imports = [
            n.lineno for n in tree.body
            if isinstance(n, ast.ImportFrom)
            and not (n.module or "").startswith("nonebot")
        ]
        self.assertTrue(imports, "包入口应有对命令模块的导入")
        first_import = min(imports)
        for dependency in ("nonebot_plugin_localstore",
                           "nonebot_plugin_apscheduler",
                           "nonebot_plugin_onebot_luckperms"):
            with self.subTest(dependency=dependency):
                self.assertIn(dependency, declarations)
                self.assertLess(declarations[dependency], first_import)


