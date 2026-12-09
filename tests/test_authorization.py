"""授权适配离线矩阵：不导入真实 services 包、不连接 LuckPerms。"""

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
import pkg_ctx as _pkg_ctx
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
        # audit 是纯函数模块，但授权层在运行时导入它；桩包下必须存在，
        # 否则 ModuleNotFoundError。
        audit = ModuleType("services.audit")
        audit.audit = lambda *a, **k: None
        audit.audit_decision = lambda *a, **k: None
        audit.audit_ws_drop = lambda *a, **k: None
        audit.audit_session = lambda *a, **k: None
        modules = {"nonebot": fake_nb, "nonebot.adapters.onebot.v11": adapter,
                   "nonebot_plugin_onebot_luckperms": lp, "services": package,
                   "services.audit": audit}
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

    def test_lookup_node_private_and_no_local_public_allow(self):
        self.assertIn("vrc.group.lookup", self.nodes)
        self.assertTrue(self.check("group_lookup", PrivateEvent())[0])
        self.assertEqual([c.args[2] for c in self.query.call_args_list], ["vrc.access.blocked", "vrc.group.lookup"])
        self.query.reset_mock()
        self.query.side_effect = [self.result(False), self.result(False)]
        self.assertFalse(self.check("group_lookup", PrivateEvent())[0])
        self.query.side_effect = [self.result(True)]
        self.assertFalse(self.check("group_lookup", PrivateEvent())[0])
        async def bounded_checks():
            spec = importlib.util.spec_from_file_location("services.offline_bounded_lookup", ROOT / "services/message_utils.py")
            messages = importlib.util.module_from_spec(spec); spec.loader.exec_module(messages)
            lifecycle = messages.DeliveryLifecycle(timeout=.1)
            with patch.dict(sys.modules, {"services.authorization": self.auth}):
                for decisions, expected in (([self.result(False), self.result(True)], True),
                                            ([self.result(True)], False),
                                            ([self.result(False), self.result(False)], False)):
                    self.query.side_effect = decisions
                    self.assertEqual((await lifecycle.authorize(self.bot, PrivateEvent(), "group_lookup", target_qq_group_id="987"))[0], expected)
            await lifecycle.close()
            self.assertFalse(lifecycle.tasks)
        asyncio.run(bounded_checks())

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
        async def resolve_group_target(bot, event, explicit):
            return self.auth.resolve_target(event, explicit)
        namespace = {"resolve_group_target": resolve_group_target, "authorize_bounded": self.auth.authorize,
                     "split_target": lambda text: (text.split(maxsplit=1)[0], text.split(maxsplit=1)[1])}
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


class CookieSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import importlib
        import tempfile
        package = ModuleType("offline_vrc")
        package.__path__ = [str(ROOT / "utils/VRC")]
        self.modules = patch.dict(sys.modules, {"offline_vrc": package})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.auth_module = importlib.import_module("offline_vrc.auth_session")
        self.cookies = importlib.import_module("offline_vrc.cookie_store")
        self.directory = tempfile.TemporaryDirectory(prefix="auth-session-", dir="D:/.cache")
        self.addCleanup(self.directory.cleanup)
        self.sessions = []
        self.clients = []
        self.now = [100.0]

    async def asyncTearDown(self):
        for session in self.sessions:
            await session.close()

    def make(self, handler, cookie=None, store=None):
        import httpx
        config = SimpleNamespace(base_url="https://example.invalid/api/1", timeout=1,
                                 username="用户 :+/", password="密 码:+/", auth_cookie=cookie)
        store = store or self.cookies.CookieStore(Path(self.directory.name) / (str(len(self.sessions)) + ".txt"), config.base_url)
        def factory(**kwargs):
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)
            self.clients.append(client)
            return client
        session = self.auth_module.AuthSession(config, store, client_factory=factory, clock=lambda: self.now[0])
        self.sessions.append(session)
        return session

    @staticmethod
    def response(data=None, status=200, cookie=None):
        import httpx
        return httpx.Response(status, json=data or {}, headers={"set-cookie": cookie} if cookie else {})

    def user(self, name="test"):
        return {"id": "usr_test-123", "displayName": name}

    async def challenge(self, methods=("totp",), verification=True, final_fail=None, device=True):
        self.seen = []
        self.posts = 0
        async def handler(request):
            self.seen.append(request)
            if request.method == "POST":
                self.posts += 1
                return self.response({"verified": verification}, cookie="twoFactorAuth=device; Path=/; Secure" if device else None)
            if request.headers.get("authorization"):
                return self.response({"requiresTwoFactorAuth": list(methods)}, cookie="auth=candidate; Path=/; Secure")
            if "auth=candidate" in request.headers.get("cookie", ""):
                if final_fail and final_fail[0]:
                    final_fail[0] = False
                    import httpx
                    raise httpx.ConnectError("synthetic", request=request)
                if self.posts:
                    return self.response(self.user())
                return self.response({"requiresTwoFactorAuth": list(methods)})
            return self.response(status=401)
        auth = self.make(handler)
        result = await auth.begin_login("42")
        self.assertEqual(result.status, "needs_2fa")
        return auth, result

    async def test_precise_methods_basic_and_same_jar_final_confirmation(self):
        import base64
        from urllib.parse import quote
        endpoints = {"totp": "/api/1/auth/twofactorauth/totp/verify",
                     "emailOtp": "/api/1/auth/twofactorauth/emailotp/verify",
                     "otp": "/api/1/auth/twofactorauth/otp/verify"}
        for method, device in (("totp", True), ("emailOtp", False), ("otp", False)):
            with self.subTest(method=method):
                auth, pending = await self.challenge((method,), device=device)
                check = AsyncMock()
                result = await auth.verify("42", pending.request_id, method,
                                           "AbC-def9" if method == "otp" else "123456", check)
                self.assertEqual(result.status, "authenticated")
                check.assert_awaited_once()
                post = next(r for r in self.seen if r.method == "POST")
                self.assertEqual(post.url.path, endpoints[method])
                import json
                self.assertEqual(json.loads(post.content), {"code": "AbC-def9" if method == "otp" else "123456"})
                self.assertIn("auth=candidate", post.headers["cookie"])
                final = self.seen[-1]
                self.assertNotIn("authorization", final.headers)
                if device:
                    self.assertIn("twoFactorAuth=device", final.headers["cookie"])
                else:
                    self.assertNotIn("twoFactorAuth", final.headers["cookie"])
                self.assertEqual(auth.config.auth_cookie, "candidate")
                basic = next(r.headers["authorization"] for r in self.seen if "authorization" in r.headers)
                expected = base64.b64encode((quote(auth.config.username, safe="") + ":" + quote(auth.config.password, safe="")).encode()).decode()
                self.assertEqual(basic, "Basic " + expected)

    async def test_protocol_union_verified_and_cookie_requirements(self):
        for data in ({"requiresTwoFactorAuth": True}, {"requiresTwoFactorAuth": []},
                     {"requiresTwoFactorAuth": ["totp", 1]},
                     {"requiresTwoFactorAuth": ["totp"], **self.user()},
                     {"id": "usr_test", "displayName": ""}):
            self.assertEqual(self.auth_module.parse_user(data).status, "protocol_error")
        self.assertEqual(self.auth_module.parse_user({"requiresTwoFactorAuth": ["unknown"]}).status, "unsupported_method")
        for verified in (False, None, "true", 1):
            auth, pending = await self.challenge(verification=verified)
            result = await auth.verify("42", pending.request_id, None, "123456")
            self.assertEqual(result.status, "invalid_code" if verified is False else "protocol_error")
            self.assertEqual(self.posts, 1)
            if verified is False:
                self.assertIsNotNone(auth.pending("42"))
            else:
                self.assertIsNone(auth.pending("42"))
        auth = self.make(lambda req: self.response({"requiresTwoFactorAuth": ["totp"]}, cookie="twoFactorAuth=not-auth; Path=/"))
        result = await auth.begin_login("42")
        self.assertEqual(result.status, "protocol_error")

    async def test_explicit_method_retry_final_only_and_no_deadline_extension(self):
        failure = [True]
        auth, pending = await self.challenge(("totp", "emailOtp", "otp"), final_fail=failure)
        self.assertEqual((await auth.verify("42", pending.request_id, None, "123456")).status, "unsupported_method")
        self.assertEqual((await auth.verify("42", pending.request_id, "totp", "１２３４５６")).status, "invalid_input")
        result = await auth.verify("42", pending.request_id, "totp", "123456")
        self.assertEqual(result.status, "network_error")
        self.assertEqual(auth.pending("42").expires_at, pending.expires_at)
        result = await auth.verify("42", pending.request_id, "totp", "123456")
        self.assertEqual(result.status, "authenticated")
        self.assertEqual(self.posts, 1)

    async def test_cancel_expiry_busy_and_stale_owner_id(self):
        auth, pending = await self.challenge()
        entered, release = asyncio.Event(), asyncio.Event()
        async def authorize():
            entered.set()
            await release.wait()
        first = asyncio.create_task(auth.verify("42", pending.request_id, "totp", "123456", authorize))
        await entered.wait()
        self.assertEqual((await auth.verify("42", pending.request_id, "totp", "123456")).status, "busy")
        self.now[0] = pending.expires_at
        release.set()
        self.assertEqual((await first).status, "expired")
        self.assertIsNone(auth.active)
        self.now[0] = 100
        auth2, old = await self.challenge()
        new = await auth2.begin_login("42")
        self.assertEqual((await auth2.cancel("42", old.request_id)).status, "superseded")
        self.assertEqual(auth2.pending("42").request_id, new.request_id)
        self.assertEqual((await auth2.cancel("42", new.request_id)).status, "cancelled")
        self.assertIsNone(auth2.pending("42"))

    async def test_superseded_network_and_cross_owner_generation_cas(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(req):
            cookie = req.headers.get("cookie", "")
            if "auth=slow" in cookie:
                entered.set()
                await release.wait()
            if cookie:
                return self.response(self.user(cookie))
            return self.response(status=401)
        auth = self.make(handler)
        await auth.ensure_restored()
        first = asyncio.create_task(auth.begin_cookie_login("42", "slow"))
        await entered.wait()
        new = await auth.begin_cookie_login("42", "fast")
        self.assertEqual(new.status, "authenticated")
        release.set()
        self.assertEqual((await first).status, "superseded")
        self.assertEqual(auth.config.auth_cookie, "fast")
        entered.clear(); release.clear()
        first = asyncio.create_task(auth.begin_cookie_login("other", "slow"))
        await entered.wait()
        self.assertEqual((await auth.begin_cookie_login("42", "newer")).status, "authenticated")
        release.set()
        self.assertEqual((await first).status, "session_changed")
        self.assertEqual(auth.config.auth_cookie, "newer")

    async def test_authorization_and_persistence_failure_preserve_disk_and_memory(self):
        auth = self.make(lambda req: self.response(self.user()) if req.headers.get("cookie") else self.response(status=401))
        self.assertEqual((await auth.begin_cookie_login("42", "old")).status, "authenticated")
        old, generation = auth.active, auth.generation
        disk = auth.store.path.read_bytes()
        for failure in (PermissionError("revoked"), RuntimeError("fault")):
            check = AsyncMock(side_effect=failure)
            result = await auth.begin_cookie_login("42", "candidate", check)
            self.assertEqual(result.status, "permission_denied")
            self.assertIs(auth.active, old)
        with patch.object(auth.store, "save", side_effect=OSError("synthetic")):
            self.assertEqual((await auth.begin_cookie_login("42", "candidate")).status, "persistence_error")
        self.assertIs(auth.active, old)
        self.assertEqual(auth.generation, generation)
        self.assertEqual(auth.store.path.read_bytes(), disk)

    async def test_leased_old_client_and_old_401_cannot_poison_new_generation(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(req):
            if req.url.path.endswith("/business"):
                entered.set(); await release.wait()
                return self.response(status=401, cookie="auth=; Max-Age=0; Path=/")
            return self.response(self.user()) if req.headers.get("cookie") else self.response(status=401)
        auth = self.make(handler)
        await auth.begin_cookie_login("42", "old")
        old = auth.active.client
        task = asyncio.create_task(auth.request("GET", "/business"))
        await entered.wait()
        await auth.begin_cookie_login("42", "new")
        self.assertFalse(old.is_closed)
        release.set()
        import httpx
        with self.assertRaises(httpx.HTTPStatusError):
            await task
        retirement = next(t for t in auth.tasks if getattr(t, "_vrc_retirement", False))
        await retirement
        self.assertTrue(old.is_closed)
        self.assertEqual(auth.inspect(), "authenticated")
        await auth.close()
        self.assertEqual(auth.config.auth_cookie, "new")
        self.assertIn("new", auth.store.path.read_text())

    async def test_restore_legacy_json_explicit_priority_and_no_basic_on_failure(self):
        for status in (429, 500):
            seen = []
            def handler(req):
                seen.append(req)
                return self.response(status=status)
            auth = self.make(handler)
            result = await auth.begin_login("42")
            self.assertEqual(result.status, "rate_limited" if status == 429 else "protocol_error")
            self.assertTrue(all("authorization" not in r.headers for r in seen))
        auth = self.make(lambda req: self.response(self.user()))
        auth.store.path.write_text("legacy", encoding="utf-8")
        self.assertEqual((await auth.ensure_restored()).status, "authenticated")
        self.assertEqual(auth.config.auth_cookie, "legacy")
        self.assertTrue(auth.store.path.read_text().startswith("{"))
        jar = self.cookies.deserialize(auth.store.path.read_text(), auth.config.base_url)
        self.assertEqual(self.cookies.auth_value(jar, auth.user_url), "legacy")
        auth2 = self.make(lambda req: self.response(self.user()), cookie="explicit")
        auth2.store.path.write_text("disk", encoding="utf-8")
        self.assertEqual((await auth2.ensure_restored()).status, "authenticated")
        self.assertEqual(auth2.config.auth_cookie, "explicit")
        auth3 = self.make(lambda req: self.response(self.user()))
        auth3.store.path.write_text("{broken", encoding="utf-8")
        self.assertEqual((await auth3.ensure_restored()).status, "persistence_error")
        self.assertEqual(auth3.store.path.read_text(), "{broken")

    async def test_cookie_scope_rotation_deletion_and_closed_resource_ownership(self):
        jar = self.cookies.scoped_cookie("test", "https://example.invalid/api/1")
        self.assertIsNone(self.cookies.auth_value(jar, "https://other.invalid/api/1/auth/user"))
        self.assertIsNone(self.cookies.auth_value(jar, "http://example.invalid/api/1/auth/user"))
        calls = []
        def handler(req):
            calls.append(req)
            if req.url.path.endswith("/rotate"):
                return self.response(self.user(), cookie="auth=rotated; Path=/; Secure")
            if req.url.path.endswith("/delete"):
                return self.response(self.user(), cookie="auth=; Max-Age=0; Path=/")
            return self.response(self.user()) if req.headers.get("cookie") else self.response(status=401)
        auth = self.make(handler, cookie="original")
        await auth.ensure_restored()
        await auth.request("GET", "/rotate")
        self.assertEqual(auth.config.auth_cookie, "rotated")
        await auth.request("GET", "/delete")
        self.assertIsNone(auth.config.auth_cookie)
        self.assertEqual(auth.inspect(), "unauthenticated")
        with self.assertRaises(self.auth_module.SessionUnavailable):
            await auth.request("POST", "/business")
        await auth.close(); await auth.close()
        self.assertTrue(all(client.is_closed for client in self.clients))
        self.assertEqual((await auth.begin_login("42")).status, "closed")
        self.assertFalse(any("logout" in str(r.url) or r.method == "DELETE" for r in calls))

    async def test_legacy_guard_restoration_and_handler_safe_message(self):
        import ast
        tree = ast.parse((ROOT / "utils/__init__.py").read_text(encoding="utf-8"))
        nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        namespace = {"VRCClient": object}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "guards", "exec"), namespace)
        seen = []
        auth = self.make(lambda req: seen.append(req) or self.response(status=401))
        facade = SimpleNamespace(inspect=auth.inspect, ensure_restored=auth.ensure_restored)
        self.assertIsNone(namespace["check_vrc_auth"](facade))
        self.assertIsNotNone(await namespace["check_vrc_auth_restored"](facade))
        self.assertIsNotNone(namespace["check_vrc_auth"](facade))
        with self.assertRaises(self.auth_module.SessionUnavailable):
            await auth.request("POST", "/write")
        self.assertTrue(all(req.method == "GET" for req in seen))
        tree = ast.parse((ROOT / "plugins/group_manager.py").read_text(encoding="utf-8"))
        message = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "auth_message")
        env = {}
        exec(compile(ast.Module(body=[message], type_ignores=[]), "safe-message", "exec"), env)
        result = self.auth_module.AuthResult("needs_2fa", request_id="opaque", methods=("emailOtp", "otp"))
        text = env["auth_message"](result)
        self.assertIn("emailOtp", text); self.assertIn("opaque", text)
        self.assertNotIn("_pending_2fa_users", (ROOT / "plugins/group_manager.py").read_text(encoding="utf-8"))

    async def test_cancel_final_get_and_shutdown_superseded_inflight(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(req):
            cookie = req.headers.get("cookie", "")
            if "auth=slow" in cookie:
                entered.set()
                await release.wait()
            return self.response(self.user()) if cookie else self.response(status=401)
        auth = self.make(handler)
        await auth.ensure_restored()
        slow = asyncio.create_task(auth.begin_cookie_login("42", "slow"))
        await entered.wait()
        await auth.begin_cookie_login("42", "fast")
        await auth.close()
        self.assertTrue(slow.cancelled())
        self.assertTrue(all(client.is_closed for client in self.clients))
        self.assertEqual(auth.config.auth_cookie, "fast")
        auth2, pending = await self.challenge()
        entered2 = asyncio.Event()
        original = auth2._user
        async def blocked(client, **kwargs):
            entered2.set()
            await asyncio.Event().wait()
        auth2._user = blocked
        verify = asyncio.create_task(auth2.verify("42", pending.request_id, "totp", "123456"))
        await entered2.wait()
        self.assertEqual((await auth2.cancel("42", pending.request_id)).status, "cancelled")
        self.assertTrue(verify.cancelled())
        self.assertIsNone(auth2.active)
        auth2._user = original

    async def test_active_reuse_and_restore_network_retry_never_blind_basic(self):
        import httpx
        seen, fail = [], [True]
        def handler(req):
            seen.append(req)
            if fail[0]:
                fail[0] = False
                raise httpx.ConnectError("synthetic", request=req)
            return self.response(self.user())
        auth = self.make(handler, cookie="saved")
        self.assertEqual((await auth.ensure_restored()).status, "network_error")
        self.assertEqual((await auth.begin_login("42")).status, "authenticated")
        generation = auth.generation
        count = len(seen)
        self.assertEqual((await auth.begin_login("42")).status, "authenticated")
        self.assertEqual(auth.generation, generation)
        self.assertEqual(len(seen), count + 1)
        self.assertTrue(all("authorization" not in r.headers for r in seen))

    async def test_atomic_replace_failure_and_path_scope(self):
        auth = self.make(lambda req: self.response(self.user()))
        auth.store.path.write_text("old", encoding="utf-8")
        jar = self.cookies.scoped_cookie("new", auth.config.base_url)
        with patch.object(self.cookies.os, "replace", side_effect=OSError("synthetic")):
            with self.assertRaises(OSError):
                auth.store.save(jar)
        self.assertEqual(auth.store.path.read_text(), "old")
        self.assertEqual(list(auth.store.path.parent.glob("*.tmp")), [])
        cookie = next(iter(jar.jar))
        jar.jar.clear()
        cookie.path = "/different"
        jar.jar.set_cookie(cookie)
        self.assertIsNone(self.cookies.auth_value(jar, auth.user_url))
        payload = self.cookies.serialize(jar, auth.config.base_url)
        changed = payload.replace("example.invalid", "foreign.invalid")
        with self.assertRaises(ValueError):
            self.cookies.deserialize(changed, auth.config.base_url)

    async def test_cold_restore_baseline_and_invalid_user_observation(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(req):
            if not req.headers.get("cookie"):
                entered.set()
                await release.wait()
                return self.response(status=401)
            return self.response(self.user())
        auth = self.make(handler)
        first = asyncio.create_task(auth.begin_cookie_login("first", "first"))
        await entered.wait()
        second = asyncio.create_task(auth.begin_cookie_login("second", "second"))
        # Establish the second waiter without sleeping for arbitrary wall time.
        while "second" not in auth.attempts:
            await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, second)
        self.assertEqual([r.status for r in results], ["authenticated", "session_changed"])
        self.assertEqual(auth.restore_generation, 0)
        self.assertEqual(auth.config.auth_cookie, "first")
        self.assertIn("first", auth.store.path.read_text())
        for data, status in (({"requiresTwoFactorAuth": ["totp"]}, "needs_2fa"),
                             ({"id": "usr_test", "displayName": ""}, "protocol_error")):
            for probe in ("request", "login"):
                with self.subTest(data=data, probe=probe):
                    changed = [False]
                    def handler(req):
                        return self.response(data if changed[0] else self.user())
                    other = self.make(handler, cookie="saved")
                    await other.ensure_restored()
                    disk = other.store.path.read_bytes()
                    changed[0] = True
                    if probe == "request":
                        with self.assertRaisesRegex(self.auth_module.SessionUnavailable, status):
                            await other.request("GET", "/auth/user")
                    else:
                        self.assertEqual((await other.begin_login("42")).status, status)
                    self.assertEqual(other.inspect(), "unauthenticated")
                    with self.assertRaises(self.auth_module.SessionUnavailable):
                        await other.request("POST", "/business")
                    self.assertEqual(other.store.path.read_bytes(), disk)

    async def test_cleanup_failure_aggregation_and_post_cancellation(self):
        auth, pending = await self.challenge()
        candidate = auth.attempts["42"]
        client, timer = candidate.client, candidate.timer
        track = auth._track
        cleanup = []
        def cancel_before_first_step(coroutine):
            # Queue cancellation first; verify still registers run synchronously.
            cleanup.append(asyncio.create_task(auth.cancel("42", pending.request_id)))
            return track(coroutine)
        auth._track = cancel_before_first_step
        with self.assertRaises(asyncio.CancelledError):
            await auth.verify("42", pending.request_id, "totp", "123456")
        result = await cleanup[0]
        auth._track = track
        self.assertEqual(result.status, "cancelled")
        self.assertNotIn("42", auth.attempts)
        self.assertFalse(candidate.busy)
        self.assertIsNone(candidate.task)
        self.assertIsNone(candidate.client)
        self.assertTrue(client.is_closed)
        self.assertTrue(timer.done())
        self.assertEqual(self.posts, 0)
        self.assertFalse(auth.tasks)
        for action in ("cancel", "close"):
            auth, pending = await self.challenge()
            entered, exiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            client = auth.attempts["42"].client
            original = client.request
            async def blocked(method, path, **kwargs):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    exiting.set()
                    await release.wait()
                    raise
            client.request = blocked
            task = asyncio.create_task(auth.verify("42", pending.request_id, "totp", "123456"))
            await entered.wait()
            cleanup = asyncio.create_task(auth.cancel("42", pending.request_id) if action == "cancel" else auth.close())
            await exiting.wait()
            self.assertFalse(client.is_closed)
            self.assertFalse(cleanup.done())
            release.set()
            await cleanup
            self.assertTrue(task.cancelled())
            self.assertTrue(client.is_closed)
            client.request = original
        auth = self.make(lambda req: self.response(self.user()) if req.headers.get("cookie") else self.response(status=401))
        await auth.begin_cookie_login("42", "old")
        old = auth.active.client
        original = old.aclose
        close_calls = []
        async def fails_once():
            close_calls.append(1)
            if len(close_calls) == 1:
                raise RuntimeError("sensitive synthetic exception")
            await original()
        old.aclose = fails_once
        await auth.begin_cookie_login("42", "new")
        retired = next(t for t in auth.tasks if getattr(t, "_vrc_retirement", False))
        await retired
        self.assertIn(old, auth.owned_clients)
        with self.assertRaisesRegex(self.auth_module.SessionUnavailable, "^client_cleanup_failed$"):
            await auth.close()
        self.assertTrue(all(c.is_closed for c in self.clients))
        self.assertFalse(auth.owned_clients)
        self.sessions.remove(auth)  # expected stable close failure already asserted

    async def test_natural_timer_and_full_handler_fresh_authorization(self):
        auth, pending = await self.challenge()
        candidate = auth.attempts["42"]
        candidate.timer.cancel()
        await asyncio.gather(candidate.timer, return_exceptions=True)
        import time
        auth.clock = time.monotonic
        candidate.deadline = auth.clock() + 0.01
        candidate.timer = auth._track(auth._expire(candidate))
        client = candidate.client
        await candidate.timer
        self.assertIsNone(auth.pending("42"))
        self.assertTrue(client.is_closed)
        auth, pending = await self.challenge()
        import importlib.util
        class Matcher:
            def handle(self):
                return lambda f: f
            def got(self, *a, **k):
                return lambda f: f
            send = AsyncMock()
            finish = AsyncMock()
        matcher = Matcher()
        nb = ModuleType("nonebot")
        nb.on_command = lambda *a, **k: matcher
        nb.logger = SimpleNamespace()
        adapter = ModuleType("nonebot.adapters.onebot.v11")
        for name in ("MessageEvent", "GroupMessageEvent", "PrivateMessageEvent", "Bot", "Message"):
            setattr(adapter, name, object)
        params = ModuleType("nonebot.params")
        params.CommandArg = lambda: None
        params.ArgPlainText = lambda *a, **k: None
        typing_mod = ModuleType("nonebot.typing")
        typing_mod.T_State = dict
        utils = ModuleType("utils")
        utils.__path__ = []
        vrc_package = ModuleType("utils.VRC")
        vrc_package.__path__ = []
        async def verify(code, user_id, request_id, method, before_commit):
            return await auth.verify(user_id, request_id, method, code, before_commit)
        utils.get_vrc_client = lambda: SimpleNamespace(pending=auth.pending, verify_2fa=verify)
        utils.check_vrc_auth_restored = AsyncMock()
        services = ModuleType("services"); services.__path__ = []
        guard = ModuleType("services.vrc_adapter"); guard.call_vrc = AsyncMock()
        guard.prepare_confirmation = lambda *a, **k: None
        messages = ModuleType("services.message_utils")
        messages.authorize_bounded = AsyncMock(return_value=(True, ""))
        messages.format_error = lambda x: x
        messages.format_success = lambda x: x
        messages.send_long_message = AsyncMock()
        messages.ProtectedMatcher = lambda matcher, *a, **k: matcher
        authorization = ModuleType("services.authorization")
        authorization.authorize = AsyncMock(side_effect=[(True, ""), (False, "revoked"), (True, ""), (False, "revoked")])
        authorization.resolve_target = lambda *a: None
        with patch.dict(sys.modules, _pkg_ctx.alias({"nonebot": nb, "nonebot.adapters.onebot.v11": adapter,
                        "nonebot.params": params, "nonebot.typing": typing_mod,
                        "utils": utils, "utils.VRC": vrc_package,
                        "utils.VRC.vrc_models": sys.modules["offline_vrc.vrc_models"], "services": services,
                        "services.vrc_adapter": guard, "services.message_utils": messages,
                        "services.authorization": authorization})):
            spec = _pkg_ctx.spec_for("plugins/group_manager.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            await module.handle_vrc_2fa(object(), SimpleNamespace(user_id=42),
                    SimpleNamespace(extract_plain_text=lambda: pending.request_id + " totp 123456"))
            # vrcCheck must preserve non-authentication failures and withheld results.
            status_client = SimpleNamespace(ensure_restored=AsyncMock(return_value=self.auth_module.AuthResult("authenticated")),
                                            get_current_user=AsyncMock())
            module.get_vrc_client = lambda: status_client
            for failure in ("network_error", "rate_limited", "protocol_error", "结果发送前授权未通过，业务结果未公开"):
                authorization.authorize = AsyncMock(return_value=(True, ""))
                module.authorize = authorization.authorize
                guard.call_vrc = AsyncMock(return_value=(False, None, failure))
                module.call_vrc = guard.call_vrc
                await module.handle_vrc_check(object(), SimpleNamespace(user_id=42))
                self.assertIn(failure, matcher.finish.call_args.args[0])
                self.assertNotIn("已过期", matcher.finish.call_args.args[0])
            module.authorize = checked_authorization = AsyncMock(side_effect=[(True, ""), (False, "revoked")])
            module.get_vrc_client = lambda: SimpleNamespace(pending=auth.pending, verify_2fa=verify)
            # Same full handler must safely render a candidate cleanup failure.
            auth2, pending2 = await self.challenge()
            failed_client = auth2.attempts["42"].client
            original_close = failed_client.aclose
            fail = [True]
            async def fail_once():
                if fail[0]:
                    fail[0] = False
                    raise RuntimeError("secret cleanup exception")
                await original_close()
            failed_client.aclose = fail_once
            auth = auth2
            await module.handle_vrc_2fa(object(), SimpleNamespace(user_id=42),
                    SimpleNamespace(extract_plain_text=lambda: pending2.request_id + " totp 123456"))
            self.assertNotIn("secret", matcher.finish.call_args.args[0])
            self.assertIn(failed_client, auth.owned_clients)
            with self.assertRaisesRegex(self.auth_module.SessionUnavailable, "^client_cleanup_failed$"):
                await auth.close()
            self.sessions.remove(auth)
        self.assertEqual(checked_authorization.await_count, 2)
        self.assertIn("提交前授权未通过", matcher.finish.call_args_list[0].args[0])
        self.assertNotIn("123456", matcher.finish.call_args.args[0])
        self.assertIsNone(auth.active)

    async def test_production_core_adapter_single_lease_registry_and_no_bypass(self):
        import importlib.util
        package = ModuleType("services"); package.__path__ = [str(ROOT / "services")]
        utils = ModuleType("utils"); utils.__path__ = []
        vrc = ModuleType("utils.VRC"); vrc.__path__ = []
        models = sys.modules["offline_vrc.vrc_models"]
        authorization = ModuleType("services.authorization")
        checks = []
        async def checked(bot, event, action, **kwargs):
            checks.append((event.group_id, action, kwargs))
            return True, ""
        authorization.authorize = checked
        seen = []
        route_response = [None]
        inflight = [False]
        entered, release = asyncio.Event(), asyncio.Event()
        async def transport(req):
            seen.append(req)
            if inflight[0] and req.method == "POST":
                entered.set()
                await release.wait()
            if route_response[0] is not None and not req.url.path.endswith("/auth/user"):
                import httpx
                return httpx.Response(200, json=route_response[0])
            if req.url.path.endswith("/auth/user"):
                return self.response(self.user())
            if req.method == "DELETE":
                return self.response({"success": {"message": "deleted", "status_code": 200}})
            if req.url.path.endswith("/invites"):
                return self.response({"success": {"message": "invited", "status_code": 200}})
            return self.response(self.user())
        auth = self.make(transport, cookie="synthetic")
        facade = SimpleNamespace(auth=auth, send_once=auth.send_once)
        # The compatibility label must belong to this exact facade, but is not run.
        class Label:
            __self__ = facade
            __name__ = "get_user"
            async def __call__(self, *args):
                raise AssertionError("arbitrary callable dispatched")
        utils.get_vrc_client = lambda: facade
        with patch.dict(sys.modules, _pkg_ctx.alias({"services": package, "services.authorization": authorization,
                        "utils": utils, "utils.VRC": vrc, "utils.VRC.vrc_models": models})):
            spec = _pkg_ctx.spec_for("services/vrc_adapter.py")
            adapter = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = adapter
            spec.loader.exec_module(adapter)
            adapter._core = adapter.build_core(facade, checked)
            adapter._core.limits = __import__("dataclasses").replace(adapter._core.limits, min_interval=.001)
            bot, event = SimpleNamespace(self_id=1), SimpleNamespace(user_id=42, group_id=7)
            ok, user, error = await adapter.call_vrc(bot, event, "bind", None, Label(), "usr_test-123")
            self.assertTrue(ok); self.assertEqual(user.id, "usr_test-123")
            self.assertEqual(auth.active.refs, 0)
            self.assertTrue(all(group == 7 for group, _, _ in checks))
            self.assertEqual(len(checks), 2)  # execution and delivery are fresh
            result = await adapter.call_vrc(bot, event, "grole", "grp_test", "update_member_role", "grp_test", "usr_test", [])
            self.assertFalse(result[0])
            proof = adapter.prepare_confirmation(bot, event, "gkick", "grp_test", "kick_user_from_group", "grp_test", "usr_test")
            self.assertFalse((await adapter.call_vrc(bot, event, "gkick", "grp_test", "kick_user_from_group", "grp_test", "usr_test"))[0])
            ok, _, error = await adapter.call_vrc(bot, event, "gkick", "grp_test", "kick_user_from_group", "grp_test", "usr_test", _confirmation=proof)
            self.assertTrue(ok)
            self.assertEqual(seen[-1].url.path, "/api/1/groups/grp_test/members/usr_test")
            self.assertEqual(seen[-1].method, "DELETE")
            ok, _, error = await adapter.call_vrc(bot, event, "ginvite", "grp_test", "invite_user_to_group", "grp_test", "usr_test")
            self.assertTrue(ok)
            self.assertEqual(seen[-1].url.path, "/api/1/groups/grp_test/invites")
            self.assertFalse((await adapter.call_vrc(bot, event, "gdelannounce", "grp_test", "delete_group_announcement", "grp_test", "id"))[0])
            import json
            for action, decision in (("gaccept", "accept"), ("greject", "reject")):
                checks_before = len(checks)
                ok, _, error = await adapter.call_vrc(bot, event, action, "grp_test", "respond_join_request", "grp_test", "usr_test", decision)
                self.assertTrue(ok, error)
                self.assertEqual(seen[-1].method, "PUT")
                self.assertEqual(seen[-1].url.path, "/api/1/groups/grp_test/requests/usr_test")
                self.assertEqual(json.loads(seen[-1].content), {"action": decision})
                self.assertEqual([entry[1] for entry in checks[checks_before:]], [action, action])
                denied = adapter._core.submit(adapter.CoreRequest(adapter._core.source(bot, event),
                    action + "__" + ("respond_join_request" if decision == "accept" else "reject_join_request"),
                    "grp_test", {"group_id": "grp_test", "user_id": "usr_test", "decision": decision, "action": "gkick"}))
                self.assertFalse(denied.accepted)
            route_response[0] = [{"id": "grp_resolved", "name": "Public", "shortCode": "ABC", "discriminator": "1234"}]
            before = len(checks)
            ok, groups, error = await adapter.call_vrc(bot, event, "group_lookup", None,
                "search_groups_strict", "ABC.1234", 100, 0, target_qq_group_id="987")
            self.assertTrue(ok, error)
            self.assertEqual(groups[0].id, "grp_resolved")
            self.assertEqual(seen[-1].url.path, "/api/1/groups/strictsearch")
            self.assertEqual(dict(seen[-1].url.params), {"query": "ABC.1234", "n": "100", "offset": "0"})
            self.assertEqual([c[1] for c in checks[before:]], ["group_lookup", "group_lookup"])
            self.assertTrue(all(c[2] == {"target_group_id": None, "expected_group_id": None, "target_qq_group_id": "987"} for c in checks[before:]))
            route_response[0] = {"id": "grp_resolved", "name": "Public"}
            ok, group, error = await adapter.call_vrc(bot, event, "bindgroup_manage", "grp_resolved", "get_group", "grp_resolved", target_qq_group_id="987")
            self.assertTrue(ok, error)
            self.assertEqual(checks[-1][2]["target_qq_group_id"], "987")
            self.assertEqual(checks[-1][2]["target_group_id"], "grp_resolved")
            matrix = [
                ("gban", "ban_user_from_group", ("grp_test", "usr_test"), "/bans", {"id": "member", "groupId": "grp_test", "userId": "usr_test"}),
                ("gunban", "unban_user_from_group", ("grp_test", "usr_test"), "/bans/usr_test", {"id": "member", "groupId": "grp_test", "userId": "usr_test"}),
                ("gannounce", "create_group_announcement", ("grp_test", "title", "body"), "/announcement", {"id": "ann", "title": "title", "text": "body"}),
                ("gaudit", "get_group_audit_logs", ("grp_test", 20), "/auditLogs", {"results": [], "hasNext": False, "totalCount": 0}),
                ("instances", "get_group_instances", ("grp_test",), "/instances", []),
                ("gmembers", "get_group_members", ("grp_test", 20, 0), "/members", []),
            ]
            for action, operation, args, suffix, data in matrix:
                route_response[0] = data
                proof = adapter.prepare_confirmation(bot, event, action, "grp_test", operation, *args) if action == "gban" else None
                ok, _, error = await adapter.call_vrc(bot, event, action, "grp_test", operation, *args, _confirmation=proof)
                self.assertTrue(ok, (operation, error))
                self.assertEqual(seen[-1].url.path, "/api/1/groups/grp_test" + suffix)
                if operation == "get_group_instances": self.assertFalse(seen[-1].url.query)
            route_response[0] = None
            # Run the actual pre/got bodies against production adapter and proof store.
            import ast
            tree = ast.parse((ROOT / "plugins/group_admin.py").read_text(encoding="utf-8"))
            functions = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name in {"handle_gkick_pre", "handle_gkick_confirm"}]
            for f in functions: f.decorator_list = []
            class Finished(Exception): pass
            async def finish(message=None): raise Finished(message)
            matcher = SimpleNamespace(send=AsyncMock(), finish=AsyncMock(side_effect=finish))
            async def target(*a): return "grp_test", "usr_test"
            async def authorized(b, e, action, g, operation, *args, **kwargs):
                return await adapter.call_vrc(b, e, action, g, operation, *args, **kwargs)
            facade.kick_user_from_group = "kick_user_from_group"
            message_module = _pkg_ctx.load("services/message_utils.py")
            env = {"Bot": object, "MessageEvent": object, "T_State": dict, "Message": object,
                   "CommandArg": lambda: None, "ArgPlainText": lambda: None,
                   "ProtectedMatcher": message_module.ProtectedMatcher, "gkick_cmd": matcher,
                   "select_target": target, "prepare_confirmation": adapter.prepare_confirmation,
                   "authorize": checked, "require_auth": AsyncMock(), "get_vrc_client": lambda: facade,
                   "call_authorized": authorized, "format_success": lambda x: x, "format_error": lambda x, *a: x}
            exec(compile(ast.Module(body=functions, type_ignores=[]), "pre-got", "exec"), env)
            for change in ("expired", "actor", "params", "none"):
                state = {}
                await env["handle_gkick_pre"](bot, event, state, SimpleNamespace(extract_plain_text=lambda: "grp_test usr_test"))
                proof = state["confirmation_proof"]
                other_event = event
                if change == "expired":
                    state["confirmation_proof"] = __import__("dataclasses").replace(proof, request=__import__("dataclasses").replace(proof.request, deadline=adapter._core.clock()-1))
                if change == "actor": other_event = SimpleNamespace(user_id=99, group_id=7)
                if change == "params": state["user_id"] = "usr_changed"
                if change == "none": state.pop("confirmation_proof")
                count = len(seen)
                with self.assertRaises(Finished):
                    await env["handle_gkick_confirm"](bot, other_event, state, "yes")
                self.assertEqual(len(seen), count)
            guard_spec = importlib.util.spec_from_file_location("services.api_guard", ROOT / "services/api_guard.py")
            guard = importlib.util.module_from_spec(guard_spec); guard_spec.loader.exec_module(guard)
            before = len(seen)
            self.assertFalse((await guard.api_guard.call_with_retry(Label(), "usr_test", _cache_key="secret"))[0])
            self.assertEqual(len(seen), before)
            # Full real Session -> adapter/Core classification, no exception text parsing.
            import httpx
            for response, expected in ((httpx.Response(429, headers={"retry-after": "10"}), "rate_limited"),
                                       (httpx.Response(401), "auth_required"),
                                       (httpx.Response(200, json={"id": "bad"}), "protocol_error")):
                async def single(method, path, **kwargs): return response
                with patch.object(auth.active.client, "request", side_effect=single):
                    ok, _, error = await adapter.call_vrc(bot, event, "vrcCheck", None, "get_current_user")
                self.assertFalse(ok)
                self.assertIn(expected, error)
                await auth.begin_cookie_login("repair", "saved-again")
            old = auth.active.client
            inflight[0] = True
            write = asyncio.create_task(adapter.call_vrc(bot, event, "ginvite", "grp_test", "invite_user_to_group", "grp_test", "usr_test"))
            await entered.wait()
            switched = await auth.begin_cookie_login("other", "new-synthetic")
            self.assertEqual(switched.status, "authenticated")
            self.assertFalse(old.is_closed)
            closing = asyncio.create_task(adapter.close_vrc_core())
            await asyncio.sleep(0)
            self.assertFalse(closing.done())
            release.set()
            self.assertFalse((await write)[0])  # shutdown withholds, but execution remains confirmed
            self.assertEqual(next(reversed(adapter._core.receipts.values()))[2]["status"], "succeeded")
            await closing
            self.assertEqual(auth.active.refs, 0)
            self.assertFalse(auth.active.client.is_closed)
            await auth.close()
            self.assertTrue(old.is_closed)
        for filename in ("group_admin.py", "group_manager.py", "user_bind.py"):
            source = (ROOT / "plugins" / filename).read_text(encoding="utf-8")
            self.assertNotIn("api_guard.call_with_retry", source)
            self.assertIn("call_vrc", source)

    async def test_protected_handler_payload_and_multichunk_revocation(self):
        import importlib.util
        services = ModuleType("services"); services.__path__ = []
        authorization = ModuleType("services.authorization")
        authorization.authorize = AsyncMock(side_effect=[(True, ""), (False, "revoked")])
        with patch.dict(sys.modules, {"services": services, "services.authorization": authorization}):
            spec = importlib.util.spec_from_file_location("services.message_utils", ROOT / "services/message_utils.py")
            messages = importlib.util.module_from_spec(spec); spec.loader.exec_module(messages)
            matcher = SimpleNamespace(send=AsyncMock(), finish=AsyncMock())
            protected = messages.ProtectedMatcher(matcher, object(), SimpleNamespace(user_id=42, group_id=7), "whereis")
            await messages.send_long_message(protected, "FIRST-SENTINEL" + "x" * 3800 + "SECOND-PRIVATE-SENTINEL")
            self.assertEqual(matcher.send.await_count, 1)
            self.assertEqual(matcher.finish.call_args.args[0], messages.WITHHELD_TEXT)
            self.assertNotIn("SECOND-PRIVATE", matcher.finish.call_args.args[0])
            for stop in (False, True):
                lifecycle = messages.DeliveryLifecycle(max_pending=1, timeout=.01)
                entered = asyncio.Event()
                async def hang(*a, **k):
                    entered.set()
                    await asyncio.Event().wait()
                authorization.authorize = hang
                target = SimpleNamespace(send=AsyncMock(), finish=AsyncMock())
                guarded = messages.ProtectedMatcher(target, object(), SimpleNamespace(user_id=42), "whereis", lifecycle=lifecycle)
                sending = asyncio.create_task(guarded.finish("PRIVATE-SENTINEL"))
                await entered.wait()
                self.assertEqual(len(lifecycle.tasks), 1)
                if stop:
                    await lifecycle.close()
                await asyncio.wait_for(sending, .2)
                self.assertFalse(lifecycle.tasks)
                self.assertNotIn("PRIVATE-SENTINEL", str(target.finish.call_args_list))
                if stop:
                    target.finish.assert_not_awaited()
                    await guarded.finish("POST-STOP-SENTINEL")
                    target.finish.assert_not_awaited()
                else:
                    self.assertEqual(target.finish.call_args.args[0], messages.WITHHELD_TEXT)
                    await lifecycle.close()
            import ast
            tree = ast.parse((ROOT / "plugins/group_manager.py").read_text(encoding="utf-8"))
            function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_user_location")
            function.decorator_list = []
            matcher = SimpleNamespace(send=AsyncMock(), finish=AsyncMock())
            user = SimpleNamespace(displayName="PRIVATE-NAME-SENTINEL", status="online", location="wrld_test:1")
            calls = [0]
            async def call(*a, **k):
                calls[0] += 1
                if calls[0] == 1: return True, user, None
                authorization.authorize = AsyncMock(return_value=(False, "revoked"))
                return False, None, "withheld"
            env = {"ProtectedMatcher": messages.ProtectedMatcher, "user_location": matcher,
                   "Bot": object, "MessageEvent": object, "Message": object, "CommandArg": lambda: None,
                   "authorize": AsyncMock(return_value=(True, "")), "get_vrc_client": lambda: SimpleNamespace(get_user=object(), get_instance=object()),
                   "check_vrc_auth_restored": AsyncMock(return_value=None), "call_vrc": call,
                   "send_long_message": messages.send_long_message, "format_error": lambda x: x,
                   "logger": SimpleNamespace(error=lambda x: None)}
            exec(compile(ast.Module(body=[function], type_ignores=[]), "actual-handler", "exec"), env)
            authorization.authorize = AsyncMock(return_value=(True, ""))
            await env["handle_user_location"](object(), SimpleNamespace(user_id=42, group_id=7),
                       SimpleNamespace(extract_plain_text=lambda: "usr_test"))
            self.assertNotIn("PRIVATE-NAME", str(matcher.finish.call_args))
            self.assertEqual(matcher.finish.call_args.args[0], messages.WITHHELD_TEXT)

    async def test_session_revision_wait_and_typed_single_send_faults(self):
        def handler(req):
            return self.response(self.user()) if req.headers.get("cookie") else self.response(status=401)
        auth = self.make(handler)
        snapshot = auth.inspect_session()
        waits = [asyncio.create_task(auth.wait_session_changed(snapshot)) for _ in range(2)]
        await asyncio.sleep(0)
        self.assertTrue(all(not task.done() for task in waits))
        await auth.ensure_restored()
        results = await asyncio.gather(*waits)
        self.assertTrue(all(result.revision > snapshot.revision for result in results))
        snapshot = auth.inspect_session()
        wait = asyncio.create_task(auth.wait_session_changed(snapshot))
        await asyncio.sleep(0); self.assertFalse(wait.done())
        await auth.begin_cookie_login("42", "saved")
        self.assertEqual((await wait).state, "authenticated")
        old = snapshot
        self.assertNotEqual(await auth.wait_session_changed(old), old)  # prior change not lost
        snapshot = auth.inspect_session()
        wait = asyncio.create_task(auth.wait_session_changed(snapshot))
        await auth.close()
        self.assertEqual((await wait).state, "closed")
        for status, code, data in ((429, "rate_limited", self.user()), (401, "invalid_credentials", self.user()),
                                   (200, "protocol_error", {"id": "bad", "displayName": ""})):
            changed = [False]
            def transport(req):
                return self.response(data if changed[0] else self.user(), status=status if changed[0] else 200)
            other = self.make(transport, cookie="saved")
            await other.ensure_restored(); changed[0] = True
            async with other.lease() as lease:
                with self.assertRaises(self.auth_module.SessionUnavailable) as caught:
                    await other.send_once(lease, "GET", "/auth/user")
            self.assertEqual(caught.exception.error_code, code)
            self.assertEqual(caught.exception.http_status, status)
            self.assertNotIn("saved", repr(caught.exception))


if __name__ == "__main__":
    unittest.main()