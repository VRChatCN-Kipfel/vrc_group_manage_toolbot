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
        for directory in config["plugin_dirs"]:
            self.assertTrue((ROOT / directory).is_dir())

    def test_installed_nonebot_reads_config_without_loading_plugins(self):
        from nonebot.plugin.load import load_from_toml

        with patch("nonebot.plugin.load.load_all_plugins", return_value=set()) as load:
            self.assertEqual(load_from_toml(str(ROOT / "pyproject.toml")), set())
        modules, directories = load.call_args.args
        self.assertIn("nonebot_plugin_htmlkit", modules)
        self.assertIn("nonebot.plugins.echo", modules)
        self.assertEqual(directories, ["plugins"])

    def test_library_dependencies_declared_before_direct_imports(self):
        cases = {
            "services/__init__.py": [
                ("nonebot_plugin_localstore", ".group_config"),
                ("nonebot_plugin_apscheduler", ".scheduler_service"),
            ],
            "services/html_render.py": [("nonebot_plugin_htmlkit", "nonebot_plugin_htmlkit")],
        }
        for filename, dependencies in cases.items():
            tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
            declarations = {
                node.value.args[0].value: node.lineno
                for node in tree.body
                if isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "require"
                and node.value.args
                and isinstance(node.value.args[0], ast.Constant)
            }
            for dependency, consumer in dependencies:
                with self.subTest(filename=filename, dependency=dependency):
                    self.assertIn(dependency, declarations)
                    imports = [
                        node.lineno for node in tree.body
                        if isinstance(node, ast.ImportFrom)
                        and "." * node.level + (node.module or "") == consumer
                    ]
                    self.assertTrue(imports)
                    self.assertLess(declarations[dependency], min(imports))


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.shutdown_hooks = []
        self.startup_hooks = []
        self.loaded = False
        self.missing = set()
        self.client = SimpleNamespace(close=AsyncMock())
        self.app = object()
        self.adapter = type("Adapter", (), {})
        self.nonebot = ModuleType("nonebot")
        self.nonebot.__path__ = []
        self.nonebot.init = lambda: self.events.append("init")
        self.nonebot.get_driver = self.get_driver
        self.nonebot.load_from_toml = self.load_plugins
        self.nonebot.get_app = self.get_app
        self.nonebot.run = lambda: self.events.append("run")
        self.nonebot.get_available_plugin_names = lambda: {"group_admin", "nonebot_plugin_apscheduler"}
        self.nonebot.get_plugin = lambda name: None if name in self.missing else object()
        self.nonebot.logger = SimpleNamespace()
        self.driver = SimpleNamespace(
            register_adapter=self.register_adapter,
            on_startup=lambda hook: self.startup_hooks.append(hook) or hook,
            on_shutdown=lambda hook: self.shutdown_hooks.append(hook) or hook,
        )
        self.modules = {"nonebot": self.nonebot}
        for name in ("nonebot.adapters", "nonebot.adapters.onebot", "nonebot.adapters.onebot.v11"):
            module = ModuleType(name)
            module.__path__ = []
            self.modules[name] = module
        self.modules["nonebot.adapters.onebot.v11"].Adapter = self.adapter
        utils = ModuleType("utils")
        utils.get_vrc_client = lambda: self.client
        self.modules["utils"] = utils
        # 阻止入口提前导入真实服务，避免访问任何本地业务数据。
        services = ModuleType("services")
        services.__path__ = []
        self.modules["services"] = services
        self.modules["services.scheduler_service"] = None
        core_adapter = ModuleType("services.vrc_adapter")
        self.core_close = AsyncMock()
        core_adapter.close_vrc_core = self.core_close
        core_adapter.get_vrc_core = lambda: object()
        self.modules["services.vrc_adapter"] = core_adapter
        ws_module = ModuleType("utils.VRC.vrc_ws")
        self.ws = SimpleNamespace(start=lambda: None, close=AsyncMock())
        ws_module.VRCWebSocket = lambda core: self.ws
        self.modules["utils.VRC.vrc_ws"] = ws_module
        self.patcher = patch.dict(sys.modules, self.modules)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def get_driver(self):
        if "init" not in self.events:
            raise AssertionError("driver accessed before init")
        return self.driver

    def register_adapter(self, adapter):
        self.assertIs(adapter, self.adapter)
        self.events.append("adapter")

    def load_plugins(self, filename):
        self.assertEqual(Path(filename).name, "pyproject.toml")
        self.assertEqual(self.events, ["init", "adapter"])
        self.assertEqual(len(self.shutdown_hooks), 1, "client cleanup must be registered before plugin shutdown hooks")
        self.events.append("plugins")
        self.loaded = True
        return set()

    def get_app(self):
        self.assertTrue(self.loaded, "ASGI app exposed before plugin loading")
        self.events.append("app")
        return self.app

    def import_bot(self):
        spec = importlib.util.spec_from_file_location("bot", ROOT / "bot.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["bot"] = module
        spec.loader.exec_module(module)
        return module

    def test_asgi_import_initializes_and_loads_plugins(self):
        bot = self.import_bot()
        self.assertIs(bot.app, self.app)
        self.assertEqual(self.events, ["init", "adapter", "plugins", "app"])
        self.assertEqual(len(self.shutdown_hooks), 1)
        self.assertEqual(len(self.startup_hooks), 1, "only the independent WS startup hook belongs to bot")
        asyncio.run(self.startup_hooks[0]())  # isolated fake; never connects
        asyncio.run(self.shutdown_hooks[0]())
        self.ws.close.assert_awaited_once()

    def test_bot_script_runs_only_after_bootstrap(self):
        runpy.run_path(str(ROOT / "bot.py"), run_name="__main__")
        self.assertEqual(self.events, ["init", "adapter", "plugins", "app", "run"])

    def test_run_script_cold_start_initializes_once(self):
        sys.modules.pop("bot", None)
        with patch.object(sys, "path", [str(ROOT), *sys.path]):
            runpy.run_path(str(ROOT / "run.py"), run_name="__main__")
        self.assertEqual(self.events, ["init", "adapter", "plugins", "app", "run"])
        self.assertEqual(len(self.shutdown_hooks), 1)

    def test_run_script_reuses_bot_bootstrap(self):
        self.import_bot()
        runpy.run_path(str(ROOT / "run.py"), run_name="__main__")
        self.assertEqual(self.events, ["init", "adapter", "plugins", "app", "run"])
        self.assertEqual(len(self.shutdown_hooks), 1)

    def test_importing_run_does_not_start_bot(self):
        runpy.run_path(str(ROOT / "run.py"), run_name="not_main")
        self.assertEqual(self.events, [])

    def test_failed_business_plugin_aborts_before_server(self):
        self.missing.add("group_admin")
        with self.assertRaisesRegex(RuntimeError, "group_admin"):
            runpy.run_path(str(ROOT / "bot.py"), run_name="__main__")
        self.assertNotIn("run", self.events)
        self.assertNotIn("app", self.events)

    def test_failed_scheduler_plugin_aborts_before_server(self):
        self.missing.add("nonebot_plugin_apscheduler")
        with self.assertRaisesRegex(RuntimeError, "nonebot_plugin_apscheduler"):
            self.import_bot()
        self.assertNotIn("app", self.events)

    def test_shutdown_closes_client(self):
        self.import_bot()
        asyncio.run(self.shutdown_hooks[0]())
        self.client.close.assert_awaited_once()
        self.core_close.assert_awaited_once()
        self.core_close.reset_mock()
        self.client.close.reset_mock()
        self.core_close.side_effect = RuntimeError("core close failed")
        with self.assertRaisesRegex(RuntimeError, "core close failed"):
            asyncio.run(self.shutdown_hooks[0]())
        self.client.close.assert_awaited_once()

    def test_actual_ws_cleanup_failure_propagates_after_core_http_cleanup(self):
        # Load actual WS/Core code without importing services or user stores.
        core_spec = importlib.util.spec_from_file_location("startup_offline_core", ROOT / "services/vrc_core.py")
        core_module = importlib.util.module_from_spec(core_spec)
        sys.modules[core_spec.name] = core_module
        core_spec.loader.exec_module(core_module)
        ws_spec = importlib.util.spec_from_file_location("startup_offline_ws", ROOT / "utils/VRC/vrc_ws.py")
        ws_module = importlib.util.module_from_spec(ws_spec)
        sys.modules[ws_spec.name] = ws_module
        with patch.dict(sys.modules, {"services.vrc_core":core_module}):
            ws_spec.loader.exec_module(ws_module)
        bot = self.import_bot()
        async def scenario():
            listener = ws_module.VRCWebSocket(SimpleNamespace(closed=False))
            socket = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("secret close details")))
            listener._pending_sockets[id(socket)] = socket
            bot._vrc_ws = listener
            with self.assertRaisesRegex(ws_module.SocketCleanupError, "^socket_cleanup_failed$"):
                await self.shutdown_hooks[0]()
            self.core_close.assert_awaited_once()
            self.client.close.assert_awaited_once()
            self.assertTrue(listener._pending_sockets)
            self.assertFalse(listener._closing_tasks)
            socket.close = AsyncMock()
            await listener.close()  # retry retained resource ownership
            self.assertFalse(listener._pending_sockets)
            await listener.close()  # historical failure no longer blocks shutdown
            self.assertEqual(listener.state, "closed")
        asyncio.run(scenario())

    def test_shutdown_does_not_hide_client_close_error(self):
        self.client.close.side_effect = RuntimeError("close failed")
        self.import_bot()
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            asyncio.run(self.shutdown_hooks[0]())


if __name__ == "__main__":
    unittest.main()
