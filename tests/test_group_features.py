"""Pure offline target fact matrix; production lookup policy is not simulated."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("offline_group_target", ROOT / "services/group_target.py")
targets = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = targets
spec.loader.exec_module(targets)


class GroupTargetTests(unittest.IsolatedAsyncioTestCase):
    def test_syntax_and_url_allowlist(self):
        for value, kind, normalized in (
            ("grp_test-123", "id", "grp_test-123"),
            ("https://vrchat.com/home/group/grp_test-123", "id", "grp_test-123"),
            ("https://vrc.group/abc.1234", "short", "ABC.1234"),
            ("abc.1234", "short", "ABC.1234"),
            ("abc", "short", "ABC"),
        ):
            with self.subTest(value=value):
                self.assertEqual(targets.parse_target(value), targets.TargetInput(kind, normalized))
        for value in ("http://vrc.group/ABC.1234", "https://vrc.group.evil/ABC.1234",
                      "https://u@vrc.group/ABC.1234", "https://vrc.group:443/ABC.1234",
                      "https://vrc.group/ABC.1234/more", "https://vrc.group/ABC%2f.1234",
                      "https://vrc.group/ABC.1234?q=1", "https://vrc.group/ABC.1234#f",
                      "https://vrc.group/ABC", "grp_x/other", "grp_x x", "ABC.1"):
            with self.subTest(value=value), self.assertRaises(targets.TargetError):
                targets.parse_target(value)
        self.assertEqual(targets.split_target("ABC.1234 usr_test"), ("ABC.1234", "usr_test"))
        self.assertEqual(targets.split_target("usr_test"), (None, "usr_test"))

    async def test_bounded_unique_cache_and_expiry(self):
        now = [1.0]
        resolver = targets.GroupTargetResolver(cache_entries=1, ttl=5, page_size=2, clock=lambda: now[0])
        calls = []
        async def lookup(query, n, offset):
            calls.append((query, n, offset))
            return [{"id": "grp_exact", "shortCode": "ABC", "discriminator": "1234"}]
        self.assertEqual(await resolver.resolve("abc.1234", lookup), "grp_exact")
        self.assertEqual(await resolver.resolve("https://vrc.group/ABC.1234", lookup), "grp_exact")
        self.assertEqual(calls, [("ABC.1234", 2, 0)])
        now[0] = 6
        await resolver.resolve("ABC.1234", lookup)
        self.assertEqual(len(calls), 2)
        self.assertEqual(await resolver.resolve("grp_local", lookup), "grp_local")
        self.assertEqual(len(calls), 2)

    async def test_real_entrypoints_cache_revocation_and_binding_context(self):
        import ast
        from types import ModuleType, SimpleNamespace
        from unittest.mock import AsyncMock, patch
        package = ModuleType("services"); package.__path__ = []
        auth = ModuleType("services.authorization")
        auth.authorize = AsyncMock(return_value=(True, ""))
        auth.resolve_target = lambda event: "grp_default"
        adapter = ModuleType("services.vrc_adapter")
        adapter.call_vrc = AsyncMock(return_value=(True, [{"id": "grp_resolved", "shortCode": "ABC", "discriminator": "1234"}], None))
        live_spec = importlib.util.spec_from_file_location("services.group_target", ROOT / "services/group_target.py")
        live = importlib.util.module_from_spec(live_spec)
        messages_spec = importlib.util.spec_from_file_location("services.message_utils", ROOT / "services/message_utils.py")
        messages = importlib.util.module_from_spec(messages_spec)
        messages_spec.loader.exec_module(messages)
        self.addAsyncCleanup(messages.close_deliveries)
        with patch.dict(sys.modules, {"services": package, "services.authorization": auth, "services.vrc_adapter": adapter, "services.group_target": live, "services.message_utils": messages}):
            live_spec.loader.exec_module(live)
            bot, event = object(), SimpleNamespace(user_id=42, group_id=7)
            tree = ast.parse((ROOT / "plugins/group_admin.py").read_text(encoding="utf-8"))
            function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "select_target")
            ns = {"resolve_group_target": live.resolve_group_target, "split_target": live.split_target, "authorize_bounded": messages.authorize_bounded}
            exec(compile(ast.Module(body=[function], type_ignores=[]), "target-entry", "exec"), ns)
            selector = ns["select_target"]
            matcher = SimpleNamespace(finish=AsyncMock(side_effect=RuntimeError("finished")))
            self.assertEqual(await ns["select_target"](bot, event, matcher, "gkick", "ABC.1234 usr_x"), ("grp_resolved", "usr_x"))
            self.assertEqual(adapter.call_vrc.call_args.args[:5], (bot, event, "group_lookup", None, "search_groups_strict"))
            self.assertEqual(auth.authorize.call_args.args, (bot, event, "gkick"))
            self.assertEqual(auth.authorize.call_args.kwargs, {"target_group_id": "grp_resolved"})
            manager_tree = ast.parse((ROOT / "plugins/group_manager.py").read_text(encoding="utf-8"))
            manager_function = next(n for n in manager_tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "canonical_target")
            manager_ns = {}
            exec(compile(ast.Module(body=[manager_function], type_ignores=[]), "instances-target", "exec"), manager_ns)
            self.assertEqual(await manager_ns["canonical_target"](bot, event, "https://vrc.group/ABC.1234"), "grp_resolved")
            adapter.call_vrc.reset_mock()
            auth.authorize.return_value = (False, "revoked")
            with self.assertRaises(PermissionError):
                await live.resolve_group_target(bot, event, "ABC.1234")
            adapter.call_vrc.assert_not_awaited()
            auth.authorize.return_value = (True, "")
            self.assertEqual(await live.resolve_group_target(bot, event), "grp_default")
            # Execute the actual binding handler against only an in-memory store.
            tree = ast.parse((ROOT / "plugins/group_bind.py").read_text(encoding="utf-8"))
            function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_bindgroup")
            function.decorator_list = []
            for arg in function.args.args:
                arg.annotation = None
            function.args.defaults = []
            config = SimpleNamespace(default_vrc_group="grp_old")
            store = SimpleNamespace(get=lambda qq: config, set=__import__("unittest.mock").mock.Mock())
            class Stop(Exception): pass
            matcher = SimpleNamespace(finish=AsyncMock(side_effect=Stop))
            async def bind_call(*args, **kwargs):
                return True, SimpleNamespace(id="grp_resolved"), None
            auth.authorize.reset_mock()
            ns = {"resolve_group_target": live.resolve_group_target, "authorize_bounded": messages.authorize_bounded,
                  "call_vrc": AsyncMock(side_effect=bind_call), "group_config_store": store,
                  "GroupMessageEvent": type(event), "bindgroup_cmd": matcher,
                  "format_success": lambda x: x, "format_error": lambda x: x}
            exec(compile(ast.Module(body=[function], type_ignores=[]), "binding-entry", "exec"), ns)
            with self.assertRaises(Stop):
                await ns["handle_bindgroup"](bot, event, SimpleNamespace(extract_plain_text=lambda: "ABC.1234 987"))
            self.assertEqual(config.default_vrc_group, "grp_resolved")
            store.set.assert_called_once_with(config)
            ns["call_vrc"].assert_awaited_once_with(bot, event, "bindgroup_manage", "grp_resolved", "get_group", "grp_resolved", target_qq_group_id="987")
            self.assertTrue(all(c.args[1] is event for c in auth.authorize.call_args_list))
            self.assertEqual(auth.authorize.call_args.kwargs, {"target_group_id": "grp_resolved", "expected_group_id": "grp_resolved", "target_qq_group_id": "987"})
            store.set.reset_mock()
            auth.authorize.side_effect = [(True, ""), (True, ""), (False, "revoked")]
            with self.assertRaises(Stop):
                await ns["handle_bindgroup"](bot, event, SimpleNamespace(extract_plain_text=lambda: "ABC.1234 987"))
            store.set.assert_not_called()
            # Hang each actual binding authorization boundary, not the Core fake.
            import asyncio
            for boundary in ("group_lookup", "first", "commit"):
                messages.delivery_lifecycle = messages.DeliveryLifecycle(timeout=.01)
                exited = asyncio.Event()
                manage_calls = [0]
                async def hangs(b, e, action, **context):
                    if action == "bindgroup_manage":
                        manage_calls[0] += 1
                    if (action == boundary or (boundary == "first" and manage_calls[0] == 1)
                            or (boundary == "commit" and manage_calls[0] == 2)):
                        try:
                            await asyncio.Event().wait()
                        finally:
                            exited.set()
                    return True, ""
                auth.authorize.side_effect = hangs
                store.set.reset_mock(); ns["call_vrc"].reset_mock()
                with self.assertRaises(Stop):
                    await ns["handle_bindgroup"](bot, event, SimpleNamespace(extract_plain_text=lambda: "ABC.1234 987"))
                self.assertTrue(exited.is_set())
                self.assertFalse(messages.delivery_lifecycle.tasks)
                store.set.assert_not_called()
                self.assertEqual(ns["call_vrc"].await_count, 1 if boundary == "commit" else 0)
                await messages.close_deliveries()
            # Actual selector cannot continue from a hanging canonical check.
            messages.delivery_lifecycle = messages.DeliveryLifecycle(timeout=.01)
            async def canonical_hang(b, e, action, **context):
                if action == "gkick":
                    await asyncio.Event().wait()
                return True, ""
            auth.authorize.side_effect = canonical_hang
            with self.assertRaises(RuntimeError):
                await selector(bot, event, SimpleNamespace(finish=AsyncMock(side_effect=RuntimeError("finished"))), "gkick", "ABC.1234 usr_x")
            self.assertFalse(messages.delivery_lifecycle.tasks)
            await messages.close_deliveries()
            # Actual instances boundary: no session restoration or Core query on timeout.
            function = next(n for n in manager_tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_group_instances")
            function.decorator_list = []
            for arg in function.args.args:
                arg.annotation = None
            function.args.defaults = []
            messages.delivery_lifecycle = messages.DeliveryLifecycle(timeout=.01)
            raw_matcher = SimpleNamespace(finish=AsyncMock(side_effect=Stop))
            client_factory = __import__("unittest.mock").mock.Mock()
            async def instance_hang(*a, **k):
                await asyncio.Event().wait()
            auth.authorize.side_effect = instance_hang
            instance_ns = {"group_instances": raw_matcher, "ProtectedMatcher": lambda *a: raw_matcher,
                "canonical_target": AsyncMock(return_value="grp_resolved"),
                "authorize_bounded": messages.authorize_bounded, "get_vrc_client": client_factory}
            exec(compile(ast.Module(body=[function], type_ignores=[]), "instances-entry", "exec"), instance_ns)
            with self.assertRaises(Stop):
                await instance_ns["handle_group_instances"](bot, event, SimpleNamespace(extract_plain_text=lambda: "grp_resolved"))
            client_factory.assert_not_called()
            self.assertFalse(messages.delivery_lifecycle.tasks)
            await messages.close_deliveries()
            # Shutdown at the actual commit check cancels it and prevents storage.
            messages.delivery_lifecycle = messages.DeliveryLifecycle(timeout=1)
            commit_entered, commit_exited = asyncio.Event(), asyncio.Event()
            manage_calls = [0]
            async def stop_commit(b, e, action, **context):
                if action == "bindgroup_manage":
                    manage_calls[0] += 1
                    if manage_calls[0] == 2:
                        commit_entered.set()
                        try:
                            await asyncio.Event().wait()
                        finally:
                            commit_exited.set()
                return True, ""
            auth.authorize.side_effect = stop_commit
            store.set.reset_mock()
            work = asyncio.create_task(ns["handle_bindgroup"](bot, event, SimpleNamespace(extract_plain_text=lambda: "ABC.1234 987")))
            await commit_entered.wait()
            await messages.close_deliveries()
            with self.assertRaises(Stop):
                await work
            self.assertTrue(commit_exited.is_set())
            self.assertFalse(messages.delivery_lifecycle.tasks)
            store.set.assert_not_called()

    async def test_lookup_authorization_capacity_timeout_and_stop(self):
        import asyncio
        from types import ModuleType, SimpleNamespace
        from unittest.mock import AsyncMock, patch
        package = ModuleType("services"); package.__path__ = []
        auth = ModuleType("services.authorization")
        auth.resolve_target = lambda event: None
        adapter = ModuleType("services.vrc_adapter")
        adapter.call_vrc = AsyncMock(return_value=(True, [], None))
        spec = importlib.util.spec_from_file_location("services.message_utils", ROOT / "services/message_utils.py")
        messages = importlib.util.module_from_spec(spec); spec.loader.exec_module(messages)
        spec = importlib.util.spec_from_file_location("services.group_target", ROOT / "services/group_target.py")
        live = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"services": package, "services.authorization": auth,
            "services.vrc_adapter": adapter, "services.message_utils": messages, "services.group_target": live}):
            spec.loader.exec_module(live)
            bot, event = object(), SimpleNamespace(user_id=42, group_id=7)
            for hot in (False, True):
                for stop in (False, True):
                    with self.subTest(hot=hot, stop=stop):
                        live.group_target_resolver.cache.clear()
                        if hot:
                            live.group_target_resolver.cache["ABC.1234"] = (live.group_target_resolver.clock() + 300, "grp_cached")
                        lifecycle = messages.delivery_lifecycle = messages.DeliveryLifecycle(max_pending=1, timeout=.03)
                        entered, exited = asyncio.Event(), asyncio.Event()
                        calls = []
                        async def hang(b, e, action, **context):
                            calls.append((b, e, action, context))
                            entered.set()
                            try:
                                await asyncio.Event().wait()
                            finally:
                                exited.set()
                        auth.authorize = hang
                        adapter.call_vrc.reset_mock()
                        first = asyncio.create_task(live.resolve_group_target(bot, event, "ABC.1234", target_qq_group_id="987"))
                        await entered.wait()
                        self.assertEqual(len(lifecycle.tasks), 1)
                        # Both cold and hot lookups share the same capacity, no queued waiter.
                        for value in ("ABC.1234", "DEF.1234"):
                            with self.assertRaisesRegex(PermissionError, "^authorization_capacity$"):
                                await live.resolve_group_target(bot, event, value)
                        matcher = SimpleNamespace(finish=AsyncMock())
                        self.assertFalse(await lifecycle.dispatch(SimpleNamespace(matcher=matcher), "finish", "sentinel"))
                        matcher.finish.assert_not_called()
                        if stop:
                            await messages.close_deliveries()
                        with self.assertRaisesRegex(PermissionError, "^authorization_closed$" if stop else "^authorization_timeout$"):
                            await asyncio.wait_for(first, .2)
                        self.assertTrue(exited.is_set())
                        self.assertFalse(lifecycle.tasks)
                        self.assertEqual(calls, [(bot, event, "group_lookup", {"target_qq_group_id": "987"})])
                        adapter.call_vrc.assert_not_awaited()
                        await messages.close_deliveries()
                        with self.assertRaisesRegex(PermissionError, "^authorization_closed$"):
                            await live.resolve_group_target(bot, event, "ABC.1234")
                        self.assertEqual(len(calls), 1)
            # Caller cancellation and unexpected authorization faults are also safe.
            messages.delivery_lifecycle = messages.DeliveryLifecycle(timeout=.1)
            entered, exited = asyncio.Event(), asyncio.Event()
            auth.authorize = hang
            work = asyncio.create_task(live.resolve_group_target(bot, event, "ABC.1234"))
            await entered.wait(); work.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await work
            self.assertTrue(exited.is_set()); self.assertFalse(messages.delivery_lifecycle.tasks)
            auth.authorize = AsyncMock(side_effect=RuntimeError("secret backend detail"))
            with self.assertRaisesRegex(PermissionError, "^authorization_unavailable$"):
                await live.resolve_group_target(bot, event, "ABC.1234")
            adapter.call_vrc.assert_not_awaited()
            await messages.close_deliveries()

    async def test_no_first_match_or_budget_guess(self):
        def row(group="grp_a", discriminator="1234"):
            return {"id": group, "shortCode": "ABC", "discriminator": discriminator}
        cases = [
            ([], "not_found"),
            ([row(), row("grp_b", "5678")], "ambiguous"),
            ([row(), row()], "incomplete"),
            ([{"id": "grp_x", "shortCode": "OTHER", "discriminator": "1234"}], "protocol_error"),
        ]
        for rows, code in cases:
            with self.subTest(code=code):
                resolver = targets.GroupTargetResolver(page_size=2, max_pages=1)
                async def lookup(*args):
                    return rows
                with self.assertRaises(targets.TargetError) as caught:
                    await resolver.resolve("ABC", lookup)
                self.assertEqual(caught.exception.code, code)
                self.assertFalse(resolver.cache)
        resolver = targets.GroupTargetResolver(page_size=1)
        calls = []
        async def later_ambiguity(query, n, offset):
            calls.append(offset)
            return [row()] if offset == 0 else [row("grp_b", "5678")]
        with self.assertRaises(targets.TargetError) as caught:
            await resolver.resolve("ABC", later_ambiguity)
        self.assertEqual(caught.exception.code, "ambiguous")
        self.assertEqual(calls, [0, 1])
        async def repeated(*args):
            return [row()]
        with self.assertRaises(targets.TargetError) as caught:
            await resolver.resolve("ABC.1234", repeated)
        self.assertEqual(caught.exception.code, "incomplete")
        async def wrong_discriminator(*args):
            return [row(discriminator="5678")]
        with self.assertRaises(targets.TargetError) as caught:
            await resolver.resolve("ABC.1234", wrong_discriminator)
        self.assertEqual(caught.exception.code, "protocol_error")
