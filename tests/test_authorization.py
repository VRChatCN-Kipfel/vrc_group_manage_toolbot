"""授权适配离线矩阵：不导入真实 services 包、不连接 LuckPerms。"""

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]


class GroupEvent:
    user_id = 42
    group_id = 7
    sender = SimpleNamespace(role="member")


class PrivateEvent:
    user_id = 42


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        fake_nb = ModuleType("nonebot")
        fake_nb.require = lambda name: None
        adapter = ModuleType("nonebot.adapters.onebot.v11")
        adapter.GroupMessageEvent = GroupEvent
        adapter.PrivateMessageEvent = PrivateEvent
        lp = ModuleType("nonebot_plugin_onebot_luckperms")
        self.query = AsyncMock(side_effect=[self.result(False), self.result(True)])
        lp.check_permission_result = self.query
        self.nodes = []
        self.providers = []
        lp.register_node = lambda key, desc, default: self.nodes.append(key)
        lp.register_context_provider = self.providers.append
        package = ModuleType("services")
        package.__path__ = []
        modules = {"nonebot": fake_nb, "nonebot.adapters.onebot.v11": adapter,
                   "nonebot_plugin_onebot_luckperms": lp, "services": package}
        self.patch = patch.dict(sys.modules, modules)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        spec = importlib.util.spec_from_file_location("services.authorization", ROOT / "services/authorization.py")
        self.auth = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.auth
        spec.loader.exec_module(self.auth)
        self.config = SimpleNamespace(default_vrc_group="grp_test", admin_ops_enabled=True,
                                      allow_user_bind=True, is_command_enabled=lambda key: True)
        self.auth._group_config = lambda group_id: self.config
        self.auth._binding = lambda user_id: SimpleNamespace(confirmed=True)
        self.bot = SimpleNamespace(config=SimpleNamespace(superusers=set()))

    @staticmethod
    def result(allowed, fault=None):
        return SimpleNamespace(allowed=allowed, fault=fault)

    def check(self, action="gkick", event=None, **kwargs):
        return asyncio.run(self.auth.authorize(self.bot, event or GroupEvent(), action, **kwargs))

    def test_allowed_group_action_uses_two_fresh_checks(self):
        self.assertTrue(self.check()[0])
        self.assertEqual([call.args[2] for call in self.query.call_args_list],
                         ["vrc.access.blocked", "vrc.group.kick"])

    def test_restriction_and_faults_deny(self):
        cases = [
            [self.result(True)],
            [self.result(False, fault=object())],
            [self.result(False), self.result(False)],
            [self.result(False), self.result(False, fault=object())],
        ]
        for decisions in cases:
            with self.subTest(decisions=decisions):
                self.query.side_effect = decisions
                self.assertFalse(self.check()[0])

    def test_identity_scope_and_unknown_actions(self):
        for action, event in [("unknown", GroupEvent()), ("vrclLogin", GroupEvent())]:
            self.assertFalse(self.check(action, event)[0])
        self.query.assert_not_awaited()
        self.assertTrue(self.check("vrclLogin", PrivateEvent())[0])
        self.query.side_effect = [self.result(False), self.result(True)]
        self.assertTrue(self.check("gkick", PrivateEvent(), target_group_id="grp_other")[0])

    def test_missing_and_changed_binding_reject(self):
        import ast
        tree = ast.parse((ROOT / "plugins/group_admin.py").read_text(encoding="utf-8"))
        function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "select_target")
        namespace = {"resolve_target": self.auth.resolve_target, "authorize": self.auth.authorize}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "select-target", "exec"), namespace)
        async def parse():
            matcher = SimpleNamespace(finish=AsyncMock(side_effect=AssertionError("unexpected rejection")))
            target, remaining = await namespace["select_target"](self.bot, GroupEvent(), matcher, "gkick", "grp_other usr_test")
            self.assertEqual((target, remaining), ("grp_other", "usr_test"))
        asyncio.run(parse())
        self.query.reset_mock()
        self.query.side_effect = [self.result(False), self.result(True)]
        self.config.default_vrc_group = None
        self.assertFalse(self.check()[0])
        self.query.assert_not_awaited()
        self.config.default_vrc_group = "grp_source_default"
        self.assertTrue(self.check(target_group_id="grp_other")[0])
        self.query.side_effect = [self.result(False), self.result(True)]
        self.assertFalse(self.check(target_group_id="grp_other", expected_group_id="grp_different")[0])

    def test_command_and_category_switches(self):
        self.config.is_command_enabled = lambda key: False
        self.assertFalse(self.check()[0])
        self.config.is_command_enabled = lambda key: True
        self.config.admin_ops_enabled = False
        self.assertFalse(self.check()[0])
        self.config.allow_user_bind = False
        self.assertFalse(self.check("bind")[0])
        self.query.assert_not_awaited()

    def test_store_exception_denies(self):
        import tempfile

        # 只使用隔离测试目录，绝不接触真实群配置。
        with tempfile.TemporaryDirectory(prefix="vrc-config-test-", dir="D:/.cache") as directory:
            localstore = ModuleType("nonebot_plugin_localstore")
            localstore.get_data_dir = lambda name: Path(directory)
            with patch.dict(sys.modules, {"nonebot_plugin_localstore": localstore}):
                spec = importlib.util.spec_from_file_location("services.group_config", ROOT / "services/group_config.py")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                store = module.group_config_store
                config = store.get("7")
                self.assertFalse(store._file.exists())
                config.commands["instances"].permission = -1
                config.default_vrc_group = "grp_test"
                store.set(config)
                loaded = module.GroupConfigStore().get("7")
                self.assertEqual(loaded.commands["instances"].permission, -1)
                self.assertEqual(loaded.default_vrc_group, "grp_test")
                store._file.write_text("{broken", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    module.GroupConfigStore()
                self.assertEqual(store._file.read_text(encoding="utf-8"), "{broken")
        def broken(group_id):
            raise ValueError("bad storage")
        self.auth._group_config = broken
        self.assertFalse(self.check()[0])
        self.query.assert_not_awaited()

    def test_revocation_rechecks_each_invocation(self):
        self.query.side_effect = [self.result(False), self.result(True), self.result(False), self.result(False)]
        self.assertTrue(self.check()[0])
        self.assertFalse(self.check()[0])
        self.assertEqual(self.query.await_count, 4)
        async def changed_during_check(*args):
            self.config.default_vrc_group = "grp_changed"
            return self.result(args[2] != "vrc.access.blocked")
        self.query.side_effect = changed_during_check
        self.assertTrue(self.check(target_group_id="grp_test")[0])

    def test_context_provider_uses_trusted_business_state(self):
        async def scenario():
            event = GroupEvent()
            seen = []
            async def checked(bot, checked_event, node):
                seen.append(await self.providers[0](bot, checked_event, None))
                return self.result(node != "vrc.access.blocked")
            self.query.side_effect = checked
            self.assertTrue((await self.auth.authorize(self.bot, event, "gkick", target_group_id="grp_other"))[0])
            self.assertEqual(seen, [{"vrc_account_bound": "true", "vrc_group_id": "grp_other"}] * 2)
            seen.clear()
            self.assertTrue((await self.auth.authorize(self.bot, event, "bindgroup_manage", target_group_id="grp_other", target_qq_group_id="987654"))[0])
            self.assertEqual(seen, [{"vrc_account_bound": "true", "vrc_group_id": "grp_other", "target_qq_group_id": "987654"}] * 2)
            self.assertIsNone(self.auth._target_context.get())
            # 并发调用使用不同目标，提供者在子任务中也不得串用请求上下文。
            seen_by_event = {}
            async def concurrent_check(bot, checked_event, node):
                await asyncio.sleep(0)
                context = await self.providers[0](bot, checked_event, None)
                seen_by_event.setdefault(id(checked_event), []).append(context["vrc_group_id"])
                return self.result(node != "vrc.access.blocked")
            self.query.side_effect = concurrent_check
            first, second = GroupEvent(), GroupEvent()
            results = await asyncio.gather(
                self.auth.authorize(self.bot, first, "gkick", target_group_id="grp_alpha"),
                self.auth.authorize(self.bot, second, "gkick", target_group_id="grp_beta"),
            )
            self.assertTrue(all(result[0] for result in results))
            self.assertEqual(seen_by_event[id(first)], ["grp_alpha", "grp_alpha"])
            self.assertEqual(seen_by_event[id(second)], ["grp_beta", "grp_beta"])
            self.assertIsNone(self.auth._target_context.get())
            self.auth._binding = lambda user_id: None
            self.assertEqual(await self.providers[0](self.bot, PrivateEvent(), None), {"vrc_account_bound": "false"})
        asyncio.run(scenario())


class CookieSessionTests(unittest.TestCase):
    def test_candidate_failure_and_success_preserve_transition_boundary(self):
        import ast
        import copy

        source = ast.parse((ROOT / "utils/VRC/vrc_client.py").read_text(encoding="utf-8"))
        method = next(n for c in source.body if isinstance(c, ast.ClassDef) for n in c.body
                      if isinstance(n, ast.AsyncFunctionDef) and n.name == "login_with_cookie")
        candidates = []
        outcome = [None]
        save_failure = [False]
        class Config(SimpleNamespace):
            def model_copy(self, deep=False):
                return copy.deepcopy(self)
        class Candidate:
            def __init__(self, config):
                self.config = config
                self.client = SimpleNamespace(aclose=AsyncMock())
                self.close = AsyncMock()
                candidates.append(self)
            def _save_cookie(self):
                if save_failure[0]:
                    raise OSError("test persistence failure")
            async def get_current_user(self):
                if isinstance(outcome[0], Exception):
                    raise outcome[0]
                return outcome[0]
        namespace = {"VRCClient": Candidate, "logger": SimpleNamespace(warning=lambda msg: None)}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "candidate-method", "exec"), namespace)
        old = SimpleNamespace(aclose=AsyncMock())
        shared = SimpleNamespace(config=Config(auth_cookie="test-original"), client=old,
                                 _authenticated=True, _session_lock=asyncio.Lock(),
                                 _cookie_file=Path("unused-test-path"))
        async def scenario():
            for result in (None, RuntimeError("test failure")):
                outcome[0] = result
                if isinstance(result, Exception):
                    with self.assertRaises(RuntimeError):
                        await namespace["login_with_cookie"](shared, "test-candidate")
                else:
                    self.assertIsNone(await namespace["login_with_cookie"](shared, "test-candidate"))
                self.assertIs(shared.client, old)
                self.assertEqual(shared.config.auth_cookie, "test-original")
                candidates[-1].close.assert_awaited_once()
            outcome[0] = SimpleNamespace(id="test-user")
            save_failure[0] = True
            with self.assertRaises(OSError):
                await namespace["login_with_cookie"](shared, "test-candidate")
            self.assertIs(shared.client, old)
            self.assertEqual(shared.config.auth_cookie, "test-original")
            save_failure[0] = False
            async def revoked():
                raise PermissionError("test revoked")
            with self.assertRaises(PermissionError):
                await namespace["login_with_cookie"](shared, "test-candidate", before_commit=revoked)
            self.assertIs(shared.client, old)
            candidates[-1].close.assert_awaited_once()
            user = await namespace["login_with_cookie"](shared, "test-candidate")
            self.assertEqual(user.id, "test-user")
            self.assertEqual(shared.config.auth_cookie, "test-candidate")
            self.assertIsNot(shared.client, old)
            self.assertIsNone(candidates[-1].client)
            old.aclose.assert_awaited_once()
        asyncio.run(scenario())

        # 同一集中回归核对密码/2FA只把候选凭据交给提交接口，不改共享状态。
        methods = [n for c in source.body if isinstance(c, ast.ClassDef) for n in c.body
                   if isinstance(n, ast.AsyncFunctionDef) and n.name in {"login", "verify_2fa"}]
        responses = []
        class HTTPClient:
            def __init__(self, **kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            async def get(self, *args, **kwargs):
                return responses.pop(0)
            async def post(self, *args, **kwargs):
                return responses.pop(0)
        env = {"Optional": __import__("typing").Optional,
               "httpx": SimpleNamespace(AsyncClient=HTTPClient, BasicAuth=lambda *args: args),
               "logger": SimpleNamespace(error=lambda message: None)}
        exec(compile(ast.Module(body=methods, type_ignores=[]), "auth-methods", "exec"), env)
        auth = SimpleNamespace(config=SimpleNamespace(username="test-user", password="test-password", auth_cookie="test-original", base_url="https://example.invalid", timeout=1),
                               _pending_2fa_cookies={}, login_with_cookie=AsyncMock(return_value=object()))
        def response(cookie=None, twofa=None, needs=False, status=200):
            return SimpleNamespace(status_code=status, cookies={"auth": cookie, "twoFactorAuth": twofa},
                                   json=lambda: {"requiresTwoFactorAuth": needs})
        async def auth_flows():
            check = AsyncMock()
            responses[:] = [response(cookie="test-new")]
            self.assertTrue(await env["login"](auth, user_id="42", before_commit=check))
            auth.login_with_cookie.assert_awaited_with("test-new", before_commit=check)
            responses[:] = [response(twofa="test-pending", needs=True)]
            self.assertEqual(await env["login"](auth, user_id="42", before_commit=check), "need_2fa")
            responses[:] = [response(twofa="test-verified"), response(cookie="test-final")]
            self.assertTrue(await env["verify_2fa"](auth, "000000", user_id="42", before_commit=check))
            self.assertNotIn("42", auth._pending_2fa_cookies)
            self.assertEqual(auth.config.auth_cookie, "test-original")
            responses[:] = [response(status=401)]
            self.assertFalse(await env["login"](auth, before_commit=check))
        asyncio.run(auth_flows())


if __name__ == "__main__":
    unittest.main()
