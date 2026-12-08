"""配置归属与回退行为。

只覆盖三条有区分度的分支：
- 首次运行（用户目录为空）从模板初始化
- 目录已存在时不再干预（尊重用户增删）
- 文件缺失 / 损坏时的取值来源不同

模块顶层会 require localstore，因此先初始化 NoneBot 并加载该库插件，
再从文件加载被测模块（不加载业务插件，避免与他人的 sys.modules 状态耦合）。
"""

import importlib.util
from contextlib import contextmanager
import shutil
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import pkg_ctx as _pkg_ctx

_TEMP_ROOT = Path("D:/.cache")

_module = None


def _load_module():
    """加载被测模块；全局只做一次。"""
    global _module
    if _module is not None:
        return _module

    import nonebot

    nonebot.init()
    nonebot.load_plugin("nonebot_plugin_localstore")

    spec = _pkg_ctx.spec_for("services/global_config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _module = module
    return module


class GlobalConfigTests(unittest.TestCase):
    def setUp(self):
        self.module = _load_module()
        self.directory = Path(tempfile.mkdtemp(prefix="cfg-", dir=_TEMP_ROOT))
        self.addCleanup(shutil.rmtree, self.directory, True)
        patcher = patch.object(self.module, "CONFIG_DIR", self.directory)
        patcher.start()
        self.addCleanup(patcher.stop)

    @contextmanager
    def _capture_logs(self, level="WARNING"):
        """捕获 nonebot.logger 输出。

        nonebot.logger 是 loguru.Logger，不是标准库 logging，
        因此用 add/remove 挂一个 sink，而不能用 assertLogs。
        """
        import nonebot

        records = []
        handler = nonebot.logger.add(
            lambda message: records.append(str(message)), level=level
        )
        try:
            yield records
        finally:
            nonebot.logger.remove(handler)

    def _files(self):
        return sorted(p.name for p in self.directory.iterdir())

    def _bare_config(self):
        config = self.module.GlobalConfig.__new__(self.module.GlobalConfig)
        config.features = {}
        config.binding_settings = {}
        return config

    def test_first_run_copies_templates(self):
        """用户目录为空时，从包内模板复制一次。"""
        self.module._ensure_user_config()
        self.assertEqual(self._files(), sorted(self.module.DEFAULT_FILES))

    def test_existing_directory_is_left_alone(self):
        """目录非空时完全跳过，不补拷贝、不覆盖。"""
        kept = self.directory / "user_note.txt"
        kept.write_text("keep", encoding="utf-8")

        self.module._ensure_user_config()

        self.assertEqual(self._files(), ["user_note.txt"])
        self.assertEqual(kept.read_text(encoding="utf-8"), "keep")

    def test_missing_file_uses_code_defaults(self):
        """文件缺失属用户主动删除：回退代码默认值，不读模板，且提示用户。"""
        with self._capture_logs("WARNING") as logs:
            loaded = self._bare_config()._load_yaml("group_features.yml")

        # 空字典 -> 调用方走代码内默认值；模板里是有内容的，说明没回退模板。
        self.assertEqual(loaded, {})
        self.assertTrue(
            any("不存在" in line for line in logs),
            f"缺失配置应提示用户，实际日志: {logs}",
        )

    def test_corrupted_file_falls_back_to_template(self):
        """文件损坏：读包内模板值，不重写用户文件，并记录错误与回退。"""
        broken = self.directory / "group_features.yml"
        broken.write_text("features:\n  bad: [unclosed\n", encoding="utf-8")

        with self._capture_logs("WARNING") as logs:
            loaded = self._bare_config()._load_yaml("group_features.yml")

        # 与「缺失」分支的区别：这里拿到了模板的真实内容。
        self.assertIn("features", loaded)
        self.assertTrue(loaded["features"]["blacklist_enabled"])
        self.assertTrue(any("失败" in line for line in logs), logs)
        self.assertTrue(any("临时改用包内模板" in line for line in logs), logs)
        # 用户文件保持原样，未被覆盖。
        self.assertIn("unclosed", broken.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
