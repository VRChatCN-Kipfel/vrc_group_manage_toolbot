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
    def test_package_is_importable_as_plugin(self):
        """仓库根即包根，包名与目录名一致，可被 NoneBot 直接加载。"""
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("vrc_group_manage_toolbot", data["tool"]["setuptools"]["packages"])
        self.assertTrue((ROOT / "__init__.py").is_file())
        # 插件自身不声明宿主配置段。
        self.assertNotIn("nonebot", data.get("tool", {}))

    def test_library_dependencies_declared_before_direct_imports(self):
        """库插件必须在触发业务加载之前 require，否则加载顺序会出错。

        业务加载点包括：导入包内子模块（ImportFrom），以及调用 nonebot.load_plugins
        加载子插件。标准库/框架自身的导入与本约束无关。
        """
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
        business = [
            node.lineno for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.level > 0
        ]
        # load_plugins 的结果可能赋给变量，需遍历语句内部的调用。
        for node in tree.body:
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr in ("load_plugins", "load_plugin")):
                    business.append(node.lineno)
                    break
        self.assertTrue(business, "包入口应有业务加载点（子模块导入或 load_plugins）")
        first_business = min(business)
        for dependency in ("nonebot_plugin_localstore",
                           "nonebot_plugin_apscheduler",
                           "nonebot_plugin_onebot_luckperms"):
            with self.subTest(dependency=dependency):
                self.assertIn(dependency, declarations)
                self.assertLess(declarations[dependency], first_business)


