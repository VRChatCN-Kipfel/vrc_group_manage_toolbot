"""Single-role protocol and execution tests, only synthetic Core/session/HTTP."""
import asyncio
from dataclasses import replace
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
import pkg_ctx as _pkg_ctx
from unittest.mock import patch
import httpx

ROOT = Path(__file__).resolve().parents[1]
package = ModuleType("offline_roles"); package.__path__ = [str(ROOT / "services")]
sys.modules[package.__name__] = package
spec = importlib.util.spec_from_file_location("offline_roles.group_roles", ROOT / "services/group_roles.py")
roles = importlib.util.module_from_spec(spec); sys.modules[spec.name] = roles; spec.loader.exec_module(roles)
from offline_roles.vrc_core import VRCCore, Limits

# help_view 是纯模块，不依赖 NoneBot，可单独加载。
_help_spec = importlib.util.spec_from_file_location(
    "offline_help_view", ROOT / "services/help_view.py")
plugin_help = importlib.util.module_from_spec(_help_spec)
sys.modules[_help_spec.name] = plugin_help
_help_spec.loader.exec_module(plugin_help)
# GROLE_HELP 定义在插件层，用 AST 抽出它的定义与依赖常量。
_plugin_src = (ROOT / "plugins/group_roles.py").read_text(encoding="utf-8")
_plugin_tree = __import__("ast").parse(_plugin_src)
_help_node = next(n for n in _plugin_tree.body
                  if isinstance(n, __import__("ast").Assign)
                  and getattr(n.targets[0], "id", None) == "GROLE_HELP")
_plugin_help_env = {"CommandHelp": plugin_help.CommandHelp,
                    "Subcommand": plugin_help.Subcommand}
exec(compile(__import__("ast").Module(body=[_help_node], type_ignores=[]),
             "grole-help", "exec"), _plugin_help_env)
plugin_help.GROLE_HELP = _plugin_help_env["GROLE_HELP"]


class Lease:
    generation = 1
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass


class Session:
    def __init__(self): self.generation = 1
    async def ensure_restored(self): return SimpleNamespace(status="authenticated")
    def lease(self):
        lease = Lease(); lease.generation = self.generation
        return lease
    def inspect_session(self): return SimpleNamespace(state="authenticated", generation=self.generation)


class RolesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.members = ["grol_other"]
        self.sends, self.checks = [], []
        self.denied = False
        self.write_fault = False
        self.drift = False
        # 成员端点回答 HTTP200 + 字面 null，表示"这人不在群里"。
        self.member_gone = False
        self.gone_after_write = False
        async def authorize(bot, event, action, **context):
            self.checks.append((event.group_id, action, context))
            return not self.denied, ""
        async def send(lease, spec, params):
            path, kwargs = roles.role_transport(spec.key, params)
            self.sends.append((spec.method, path, kwargs))
            if path.endswith("/roles"):
                data = [{"id": "grol_target", "name": "Target"}, {"id": "grol_a", "name": "Duplicate"}, {"id": "grol_b", "name": "Duplicate"}]
            elif spec.kind == "WRITE":
                if self.write_fault:
                    raise httpx.ReadTimeout("synthetic", request=httpx.Request(spec.method, "https://example.invalid"))
                if spec.method == "PUT": self.members.append("grol_target")
                else: self.members.remove("grol_target")
                data = list(self.members)
                if self.drift: self.members.append("grol_external")
                # 写完之后人走了：之后的读回读到的是"不在群里"。
                if self.gone_after_write: self.member_gone = True
            elif self.member_gone:
                return httpx.Response(200, content=b"null")
            else:
                data = {"groupId": "grp_test", "userId": "usr_test", "roleIds": list(self.members)}
            return httpx.Response(200, json=data)
        self.core = VRCCore(Session(), send, authorize, limits=Limits(min_interval=.001))
        for spec in roles.role_operations(): self.core.register_operation(spec)
        self.core.freeze_registry()
        self.addAsyncCleanup(self.core.close)
        self.service = roles.RoleService(self.core)
        self.bot, self.event = SimpleNamespace(self_id=1), SimpleNamespace(user_id=42, group_id=7)
        self.source = self.core.source(self.bot, self.event)

    async def test_list_show_exact_and_ambiguous(self):
        self.assertEqual((await self.service.show(self.source, "grp_test", "Target"))["id"], "grol_target")
        self.assertEqual((await self.service.show(self.source, "grp_test", "grol_a"))["name"], "Duplicate")
        for name in ("Duplicate", "Tar"):
            with self.assertRaises(roles.RoleError): await self.service.show(self.source, "grp_test", name)
        self.assertTrue(all(method == "GET" and path == "/groups/grp_test/roles" for method, path, _ in self.sends))

    async def test_single_role_add_remove_preserves_others(self):
        for kind in ("add", "remove"):
            plan = await self.service.prepare(self.source, "grp_test", "usr_test", "Target", kind)
            self.assertIn("grp_test", plan.preview()); self.assertIn("非原子", plan.preview())
            result, message = await self.service.apply(self.source, plan)
            self.assertEqual(result.status, "succeeded")
            self.assertIn("读回", message)
            self.assertIn("grol_other", self.members)
        writes = [x for x in self.sends if x[0] != "GET"]
        self.assertEqual(writes, [("PUT", "/groups/grp_test/members/usr_test/roles/grol_target", {}), ("DELETE", "/groups/grp_test/members/usr_test/roles/grol_target", {})])

    async def test_prepare_refuses_user_who_is_not_a_member(self):
        """HTTP200+null 是"不在群里"，要报人话理由，而不是"协议错误"。"""
        self.member_gone = True
        with self.assertRaises(roles.RoleError) as caught:
            await self.service.prepare(self.source, "grp_test", "usr_test", "Target", "add")
        self.assertIn("不是群成员", str(caught.exception))
        self.assertFalse([s for s in self.sends if s[0] != "GET"])

    async def test_apply_refuses_when_member_left_after_prepare(self):
        plan = await self.service.prepare(self.source, "grp_test", "usr_test", "Target", "add")
        # 预览之后他退群了：确认期间的前置读取必须拦住，不能照样发写请求。
        self.member_gone = True
        with self.assertRaises(roles.RoleError) as caught:
            await self.service.apply(self.source, plan)
        self.assertIn("已不是群成员", str(caught.exception))
        self.assertFalse([s for s in self.sends if s[0] != "GET"])

    async def test_member_leaving_after_write_is_reported_not_misread(self):
        """写入之后他离群了：读回没有角色可读，不能报成"角色不一致"。"""
        plan = await self.service.prepare(self.source, "grp_test", "usr_test", "Target", "add")
        self.gone_after_write = True
        result, message = await self.service.apply(self.source, plan)
        self.assertEqual(result.status, "succeeded")
        self.assertIn("已不在群组", message)
        self.assertNotIn("不一致", message)
        # 成员归属走 assign 节点，读取走 read 节点；两者不再共用同一个 action。
        self.assertTrue(all(group == 7 and context == {"target_group_id": "grp_test", "expected_group_id": "grp_test"} for group, action, context in self.checks))
        self.assertTrue({action for _, action, _ in self.checks} <= {"grole", "grole_read"},
                        f"未预期的 action：{ {a for _, a, _ in self.checks} }")

    async def test_confirmation_drift_revocation_expiry_and_replay(self):
        plan = await self.service.prepare(self.source, "grp_test", "usr_test", "Target", "add")
        other = self.core.source(self.bot, SimpleNamespace(user_id=43, group_id=7))
        with self.assertRaises(roles.RoleError): await self.service.apply(other, plan)
        self.members.append("grol_external")
        with self.assertRaises(roles.RoleError): await self.service.apply(self.source, plan)
        self.members.remove("grol_external")
        self.denied = True
        with self.assertRaises(roles.RoleError): await self.service.apply(self.source, plan)
        self.denied = False
        expired = replace(plan, request=replace(plan.request, deadline=self.core.clock() - 1))
        with self.assertRaises(roles.RoleError): await self.service.apply(self.source, expired)
        for key, value in (("user_id", "usr_other"), ("role_id", "grol_other"), ("extra", "changed")):
            altered = replace(plan, request=replace(plan.request, params={**plan.request.params, key: value}))
            try:
                result, _ = await self.service.apply(self.source, altered)
                self.assertNotEqual(result.status, "succeeded")
            except roles.RoleError:
                pass
        self.assertFalse(any(method != "GET" for method, _, _ in self.sends))
        result, _ = await self.service.apply(self.source, plan)
        self.assertEqual(result.status, "succeeded")
        with self.assertRaises(roles.RoleError): await self.service.apply(self.source, plan)
        self.assertEqual(sum(method != "GET" for method, _, _ in self.sends), 1)

    async def test_unknown_write_no_replay_or_rollback_and_external_drift(self):
        plan = await self.service.prepare(self.source, "grp_test", "usr_test", "Target", "add")
        self.write_fault = True
        result, message = await self.service.apply(self.source, plan)
        self.assertEqual(result.status, "outcome_unknown"); self.assertIn("未知", message)
        self.assertEqual(sum(method != "GET" for method, _, _ in self.sends), 1)
        self.write_fault = False; self.drift = True
        plan = await self.service.prepare(self.source, "grp_test", "usr_test", "Target", "add")
        result, message = await self.service.apply(self.source, plan)
        self.assertEqual(result.status, "succeeded"); self.assertIn("未回滚", message)
        self.assertIn("grol_other", self.members)
        self.assertEqual(sum(method != "GET" for method, _, _ in self.sends), 2)

    async def test_generation_provenance_read_and_queue_boundaries(self):
        original_execute = self.core.execute
        for boundary in ("list_return", "member_return", "member_queue", "apply_read", "write_queue", "write_authorize"):
            with self.subTest(boundary=boundary):
                self.core.session.generation = 1
                self.members = ["grol_other"]; self.sends.clear()
                phase = ["prepare"]
                changed = [False]
                async def execute(request):
                    if ((boundary == "write_queue" and request.operation_key == roles._KEYS["add"])
                            or (boundary == "member_queue" and request.operation_key == roles._KEYS["member"])):
                        submitted = self.core.submit(request)
                        self.assertTrue(submitted.accepted)
                        self.core.session.generation = 2
                        return await submitted.handle.wait()
                    result = await original_execute(request)
                    if not changed[0] and ((boundary == "list_return" and request.operation_key == roles._KEYS["list"])
                            or (boundary == "member_return" and request.operation_key == roles._KEYS["member"])
                            or (boundary == "apply_read" and phase[0] == "apply")):
                        changed[0] = True
                        self.core.session.generation = 2
                    return result
                self.core.execute = execute
                original_auth = self.core.authorize
                async def authorizing(*args, **kwargs):
                    if boundary == "write_authorize" and phase[0] == "write" and not changed[0]:
                        changed[0] = True; self.core.session.generation = 2
                    return True, ""
                if boundary == "write_authorize":
                    async def execute_auth(request):
                        phase[0] = "write" if request.operation_key == roles._KEYS["add"] else phase[0]
                        return await execute(request)
                    self.core.execute = execute_auth
                    self.core.authorize = authorizing
                try:
                    try:
                        plan = await self.service.prepare(self.source, "grp_test", "usr_test", "Target", "add")
                        self.assertEqual(plan.request.expected_generation, 1)
                        phase[0] = "apply"
                        result, _ = await self.service.apply(self.source, plan)
                        self.assertEqual(result.status, "session_changed")
                    except roles.RoleError as error:
                        self.assertIn("重新预览", str(error))
                    self.assertFalse(any(method != "GET" for method, _, _ in self.sends))
                finally:
                    self.core.execute = original_execute
                    self.core.authorize = original_auth
        # A correctly-shaped member object carrying another target is rejected.
        original_sender = self.core.send_once
        async def wrong_target(lease, spec, params):
            if spec.key == roles._KEYS["member"]:
                return httpx.Response(200, json={"groupId": "grp_other", "userId": "usr_test", "roleIds": []})
            return await original_sender(lease, spec, params)
        self.core.session.generation = 1
        self.core.send_once = wrong_target
        with self.assertRaisesRegex(roles.RoleError, "目标不一致"):
            await self.service.prepare(self.source, "grp_test", "usr_test", "Target", "add")
        self.core.send_once = original_sender

    async def test_actual_plugin_confirmation_and_set_unsupported(self):
        import ast
        from unittest.mock import AsyncMock
        tree = ast.parse((ROOT / "plugins/group_roles.py").read_text(encoding="utf-8"))
        # 异步 handler 之外，还依赖同步的分派辅助函数。
        functions = [node for node in tree.body
                     if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
                     and node.name in {"handle_grole", "handle_grole_confirm",
                                       "_action_for", "_parse_crud_args"}]
        for function in functions:
            function.decorator_list = []
            function.args.defaults = []
            for arg in function.args.args: arg.annotation = None
        class Stop(Exception): pass
        matcher = SimpleNamespace(send=AsyncMock(), finish=AsyncMock(side_effect=Stop), target=None)
        async def resolver(bot, event, explicit):
            return "grp_test"
        async def long_message(matcher, text):
            await matcher.finish(text)
        ns = {"ProtectedMatcher": lambda *a: matcher, "grole_cmd": matcher,
              "split_target": lambda text: (text.split(maxsplit=1)[0], text.split(maxsplit=1)[1]),
              "resolve_group_target": resolver, "authorize_bounded": AsyncMock(return_value=(True, "")),
              "get_vrc_core": lambda: self.core, "RoleService": roles.RoleService, "RoleError": roles.RoleError,
              "send_long_message": long_message,
              # 模块级常量不会随函数一起被 exec，需要手工带入。
              # 子命令表与帮助共用同一份定义，直接带进来。
              "GROLE_HELP": plugin_help.GROLE_HELP,
              "_SUBCOMMANDS": frozenset(s.name for s in plugin_help.GROLE_HELP.subcommands),
              "Subcommand": plugin_help.Subcommand,
              "CommandHelp": plugin_help.CommandHelp,
              "render_help": plugin_help.render_help,
              "collect_allowed": plugin_help.collect_allowed,
              "global_config": SimpleNamespace(is_strict_help=False),
              "RoleDefinitionService": roles.RoleDefinitionService,
              "GROUP_PERMISSIONS": roles.GROUP_PERMISSIONS}
        exec(compile(ast.Module(body=functions, type_ignores=[]), "actual-role-plugin", "exec"), ns)
        for command in ("list", "show Target", "set usr_test Target"):
            with self.assertRaises(Stop):
                await ns["handle_grole"](self.bot, self.event, {}, SimpleNamespace(extract_plain_text=lambda: command))
        self.assertIn("set 未提供", matcher.finish.call_args.args[0])
        self.assertFalse(any(method != "GET" for method, _, _ in self.sends))
        state = {}
        await ns["handle_grole"](self.bot, self.event, state, SimpleNamespace(extract_plain_text=lambda: "grp_test add usr_test Target"))
        self.assertIn("role_plan", state); self.assertIn("预计角色", matcher.send.call_args.args[0])
        self.denied = True
        with self.assertRaises(Stop):
            await ns["handle_grole_confirm"](self.bot, self.event, state, "yes")
        self.assertFalse(any(method != "GET" for method, _, _ in self.sends))
        self.denied = False
        with self.assertRaises(Stop):
            await ns["handle_grole_confirm"](self.bot, self.event, state, "yes")
        self.assertEqual(sum(method != "GET" for method, _, _ in self.sends), 1)
        self.assertIn("succeeded", matcher.finish.call_args.args[0])

    async def test_actual_handler_real_final_delivery_failure_matrix(self):
        import ast
        from unittest.mock import AsyncMock
        tree = ast.parse((ROOT / "plugins/group_roles.py").read_text(encoding="utf-8"))
        # 异步 handler 之外，还依赖同步的分派辅助函数。
        functions = [node for node in tree.body
                     if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
                     and node.name in {"handle_grole", "handle_grole_confirm",
                                       "_action_for", "_parse_crud_args"}]
        for function in functions:
            function.decorator_list = []; function.args.defaults = []
            for arg in function.args.args: arg.annotation = None
        package = ModuleType("services"); package.__path__ = []
        auth = ModuleType("services.authorization")
        spec = importlib.util.spec_from_file_location("services.message_utils", ROOT / "services/message_utils.py")
        messages = importlib.util.module_from_spec(spec); spec.loader.exec_module(messages)
        with patch.dict(sys.modules, {"services": package, "services.authorization": auth}):
            for failure in ("revoked", "timeout", "closed"):
                with self.subTest(failure=failure):
                    lifecycle = messages.DeliveryLifecycle(timeout=.01)
                    matcher = SimpleNamespace(send=AsyncMock(), finish=AsyncMock())
                    async def final_auth(*args, **kwargs):
                        if failure == "timeout": await asyncio.Event().wait()
                        return False, "revoked"
                    auth.authorize = final_auth
                    async def resolve(*args): return "grp_test"
                    ns = {"ProtectedMatcher": lambda *a: messages.ProtectedMatcher(*a, lifecycle=lifecycle),
                          "grole_cmd": matcher, "resolve_group_target": resolve,
                          "authorize_bounded": AsyncMock(return_value=(True, "")),
                          "get_vrc_core": lambda: self.core, "RoleService": roles.RoleService,
                          "RoleError": roles.RoleError, "send_long_message": messages.send_long_message,
                          # 模块级常量不随函数一起 exec，需要手工带入。
                          "GROLE_HELP": plugin_help.GROLE_HELP,
                          "_SUBCOMMANDS": frozenset(s.name for s in plugin_help.GROLE_HELP.subcommands),
                          "Subcommand": plugin_help.Subcommand,
                          "CommandHelp": plugin_help.CommandHelp,
                          "render_help": plugin_help.render_help,
                          "collect_allowed": plugin_help.collect_allowed,
                          "global_config": SimpleNamespace(is_strict_help=False),
                          "RoleDefinitionService": roles.RoleDefinitionService,
                          "GROUP_PERMISSIONS": roles.GROUP_PERMISSIONS}
                    exec(compile(ast.Module(body=functions, type_ignores=[]), "real-final-role-handler", "exec"), ns)
                    if failure == "closed": await lifecycle.close()
                    # Read is authorized by Core; actual final send independently fails.
                    await ns["handle_grole"](self.bot, self.event, {}, SimpleNamespace(extract_plain_text=lambda: "show Target"))
                    self.assertNotIn("grol_target", str(matcher.finish.call_args_list))
                    self.assertNotIn("角色：Target", str(matcher.finish.call_args_list))
                    self.assertFalse(lifecycle.tasks)
                    if failure == "closed": matcher.finish.assert_not_called()
                    else: self.assertEqual(matcher.finish.call_args.args[0], messages.WITHHELD_TEXT)
                    await lifecycle.close()

    async def test_production_adapter_fixed_spec_registration(self):
        from unittest.mock import AsyncMock
        package = ModuleType("services"); package.__path__ = [str(ROOT / "services")]
        auth = ModuleType("services.authorization"); auth.authorize = AsyncMock(return_value=(True, ""))
        utils = ModuleType("utils"); utils.get_vrc_client = lambda: None
        models = ModuleType("utils.VRC.vrc_models")
        for name in ("User", "Group", "Instance", "GroupMember", "GroupRole", "Announcement",
                     "AuditLogEntry", "InstanceShortName", "GroupPost", "GroupAnnouncement",
                     "CalendarEvent"):
            setattr(models, name, object)
        # vrc_adapter 用 `from ..utils`，需要包上下文；用真实点分名加载。
        _pkg = "vrc_group_manage_toolbot"
        for _name, _sub in ((_pkg, ""), (f"{_pkg}.services", "services"),
                            (f"{_pkg}.utils", "utils"), (f"{_pkg}.utils.VRC", "utils/VRC")):
            if _name not in sys.modules:
                _m = ModuleType(_name)
                _m.__path__ = [str(ROOT / _sub) if _sub else str(ROOT)]
                _m.__package__ = _name
                sys.modules[_name] = _m
        spec = importlib.util.spec_from_file_location(
            f"{_pkg}.services.vrc_adapter", ROOT / "services/vrc_adapter.py")
        adapter = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
                f"{_pkg}.services": package, f"{_pkg}.services.authorization": auth,
                f"{_pkg}.utils": utils, f"{_pkg}.utils.VRC.vrc_models": models}):
            spec.loader.exec_module(adapter)
            seen = []
            members = ["grol_other"]
            async def send(lease, method, path, **kwargs):
                seen.append((method, path, kwargs))
                if path.endswith("/roles"):
                    data = [{"id": "grol_target", "name": "Target"}]
                elif method == "PUT":
                    members.append("grol_target"); data = list(members)
                else:
                    data = {"groupId": "grp_test", "userId": "usr_test", "roleIds": list(members)}
                return httpx.Response(200, json=data)
            facade = SimpleNamespace(auth=Session(), send_once=send)
            core = adapter.build_core(facade, auth.authorize)
            core.limits = replace(core.limits, min_interval=.001)
            try:
                module = _pkg_ctx.load("services/group_roles.py")
                service = module.RoleService(core)
                source = core.source(self.bot, self.event)
                plan = await service.prepare(source, "grp_test", "usr_test", "Target", "add")
                result, _ = await service.apply(source, plan)
                self.assertEqual(result.status, "succeeded")
                self.assertIn(("PUT", "/groups/grp_test/members/usr_test/roles/grol_target", {}), seen)
                self.assertTrue(core.frozen)
                with self.assertRaises(ValueError): core.register_operation(module.role_operations()[0])
            finally:
                await core.close()

    def test_protocol_validation_no_whole_list(self):
        for kind, data in (("add", {"roleIds": ["grol_x"]}), ("remove", ["bad"]), ("add", ["grol_x", "grol_x"]), ("add", [True]), ("member", {"groupId": "grp_x", "userId": "usr_x"}), ("member", {"groupId": "grp_x", "userId": "usr_x", "roleIds": "grol_x"}), ("list", [{"id": "grol_x", "name": 1}]), ("list", [{"id": "grol_x", "name": "x"}, {"id": "grol_x", "name": "x"}])):
            with self.assertRaises(roles.ProtocolError): roles._parse(kind, httpx.Response(200, json=data))
        self.assertFalse(roles._validate("add", {"group_id": "grp_x", "user_id": "usr_x", "roleIds": []}))
        self.assertFalse(roles._validate("remove", {"group_id": "grp_x", "user_id": "usr_x", "role_id": "grol_x/path"}))

    def test_member_not_found_is_a_fact_not_a_protocol_error(self):
        """HTTP 200 + 字面 null 表示"不是群成员"，不能当成协议违约。"""
        # 注意用 content= 而不是 json=None：httpx 把 json=None 当作"没给 body"，
        # 那样构造出来的是空响应，不是服务端真实返回的 `null`。
        self.assertIsNone(roles._parse("member", httpx.Response(200, content=b"null")))

    def test_empty_member_body_is_still_a_protocol_error(self):
        """空 body 不是 `null`：服务端没按规范说话，仍算违约。"""
        with self.assertRaises(roles.ProtocolError):
            roles._parse("member", httpx.Response(200))

    def test_member_keeps_membership_status(self):
        """状态决定这条记录属于成员/封禁/邀请/申请哪一份名单，丢了就判断不了 banned。"""
        member = roles._parse("member", httpx.Response(200, json={
            "groupId": "grp_x", "userId": "usr_x", "roleIds": ["grol_x"],
            "membershipStatus": "banned"}))
        self.assertEqual(member["membershipStatus"], "banned")
        # 没给状态时不臆造一个默认值。
        plain = roles._parse("member", httpx.Response(200, json={
            "groupId": "grp_x", "userId": "usr_x", "roleIds": []}))
        self.assertNotIn("membershipStatus", plain)

    def test_role_list_keeps_is_added_on_join(self):
        """isAddedOnJoin 是"新成员进来时该拿哪些角色"的唯一依据，必须保留。"""
        parsed = roles._parse("list", httpx.Response(200, json=[{
            "id": "grol_x", "name": "X", "groupId": "grp_x",
            "isAddedOnJoin": True, "defaultRole": False, "isManagementRole": False}]))
        self.assertIs(parsed[0]["isAddedOnJoin"], True)

    def test_resolve_role_by_id_never_falls_back_to_name(self):
        """名字回退可被改名利用：把 grol_b 改名成字面上的 "grol_a" 就能冒充。"""
        roles_list = [{"id": "grol_a", "name": "Real"}, {"id": "grol_b", "name": "grol_a"}]
        # 交互路径（按名字）会命中那个改了名的角色——这正是自动路径不能用的原因。
        self.assertEqual(roles.select_role(roles_list, "grol_a")["id"], "grol_a")
        self.assertEqual(roles.resolve_role_by_id(roles_list, "grol_a")["id"], "grol_a")
        # 配置写的是名字时，自动路径拒绝，而不是猜"他大概指的是那个"。
        with self.assertRaises(roles.RoleError):
            roles.resolve_role_by_id(roles_list, "Real")
        # 不存在的 ID 报配置失效，不返回 None 让上层继续。
        with self.assertRaises(roles.RoleError) as caught:
            roles.resolve_role_by_id(roles_list, "grol_missing")
        self.assertIn("配置可能已失效", str(caught.exception))


class RoleDefinitionTests(unittest.IsolatedAsyncioTestCase):
    """角色定义 CRUD，与成员角色归属是两条路径。"""

    async def asyncSetUp(self):
        self.bot = SimpleNamespace(self_id="12345")
        self.event = SimpleNamespace(user_id=67890, group_id=11111)
        self.sends = []
        self.roles_state = [
            {"id": "grol_plain", "name": "Plain", "groupId": "grp_test"},
            {"id": "grol_admin", "name": "Admin", "groupId": "grp_test",
             "isManagementRole": True},
            {"id": "grol_default", "name": "Default", "groupId": "grp_test",
             "defaultRole": True},
            {"id": "grol_join", "name": "Join", "groupId": "grp_test",
             "isAddedOnJoin": True},
        ]
        async def authorize(bot, event, action, **context):
            return True, ""
        async def send(lease, spec, params):
            path, kwargs = roles.role_transport(spec.key, params)
            self.sends.append((spec.method, path, kwargs))
            if spec.method == "GET":
                return httpx.Response(200, json=[dict(r) for r in self.roles_state])
            if spec.method == "POST":
                created = {"id": "grol_new", "name": kwargs["json"]["name"],
                           "groupId": params["group_id"]}
                self.roles_state.append(created)
                return httpx.Response(200, json=created)
            if spec.method == "DELETE":
                self.roles_state = [r for r in self.roles_state
                                    if r["id"] != params["role_id"]]
                return httpx.Response(200, json=[dict(r) for r in self.roles_state])
            return httpx.Response(200, json=[dict(r) for r in self.roles_state])
        self.core = VRCCore(Session(), send, authorize, limits=Limits(min_interval=.001))
        # CRUD 的前置读取与删除读回都走 list，必须一并注册。
        for spec in roles.role_operations():
            self.core.register_operation(spec)
        self.core.freeze_registry()
        self.addAsyncCleanup(self.core.close)
        self.definition = roles.RoleDefinitionService(self.core)

    async def test_create_sends_name_and_permissions(self):
        source = self.core.source(self.bot, self.event)
        plan = await self.definition.prepare_create(
            source, "grp_test", "New", permissions=["group-audit-view"])
        # 创建不需要前置读取，预览阶段不应发出任何请求。
        self.assertEqual(self.sends, [])
        result, message = await self.definition.apply(source, plan)
        self.assertEqual(result.status, "succeeded")
        create = [s for s in self.sends if s[0] == "POST"][0]
        self.assertEqual(create[1], "/groups/grp_test/roles")
        self.assertEqual(create[2]["json"]["name"], "New")
        self.assertEqual(create[2]["json"]["permissions"], ["group-audit-view"])
        # 未提供的可选字段不应出现。
        self.assertNotIn("description", create[2]["json"])
        self.assertIn("grol_new", message)

    async def test_update_requires_name_even_when_unchanged(self):
        source = self.core.source(self.bot, self.event)
        plan = await self.definition.prepare_update(
            source, "grp_test", "grol_plain", permissions=["group-members-viewall"])
        result, _ = await self.definition.apply(source, plan)
        self.assertEqual(result.status, "succeeded")
        put = [s for s in self.sends if s[0] == "PUT"][0]
        self.assertEqual(put[1], "/groups/grp_test/roles/grol_plain")
        # UpdateGroupRoleRequest 要求 name；未改名也要带上原名。
        self.assertEqual(put[2]["json"]["name"], "Plain")

    async def test_delete_refuses_management_and_default_roles(self):
        source = self.core.source(self.bot, self.event)
        for reference, keyword in (("grol_admin", "管理角色"), ("grol_default", "默认角色"),
                                   ("grol_join", "入组自动授予")):
            with self.subTest(reference=reference):
                with self.assertRaises(roles.RoleError) as caught:
                    await self.definition.prepare_delete(source, "grp_test", reference)
                self.assertIn(keyword, str(caught.exception))
        # 拒绝发生在 prepare 阶段，不应产生任何 DELETE。
        self.assertFalse([s for s in self.sends if s[0] == "DELETE"])

    async def test_delete_plain_role_and_readback(self):
        source = self.core.source(self.bot, self.event)
        plan = await self.definition.prepare_delete(source, "grp_test", "grol_plain")
        result, message = await self.definition.apply(source, plan)
        self.assertEqual(result.status, "succeeded")
        delete = [s for s in self.sends if s[0] == "DELETE"][0]
        self.assertEqual(delete[1], "/groups/grp_test/roles/grol_plain")
        # 读回确认角色已不存在。
        self.assertIn("读回", message)
        self.assertNotIn("仍包含", message)

    def test_wildcard_permission_is_rejected(self):
        """'*' 是全权限通配，聊天命令不提供。"""
        self.assertFalse(roles._validate("create", {
            "group_id": "grp_a", "name": "R", "permissions": ["*"]}))
        self.assertFalse(roles._validate("create", {
            "group_id": "grp_a", "name": "R", "permissions": ["group-fake-node"]}))
        self.assertTrue(roles._validate("create", {
            "group_id": "grp_a", "name": "R", "permissions": ["group-audit-view"]}))
        # 重复权限也拒绝，避免无意义的重复项。
        self.assertFalse(roles._validate("create", {
            "group_id": "grp_a", "name": "R",
            "permissions": ["group-audit-view", "group-audit-view"]}))

    def test_required_fields_per_kind(self):
        self.assertTrue(roles._validate("delete", {"group_id": "grp_a", "name": "R",
                                                   "role_id": "grol_x"}))
        # delete/update 必须带 role_id；create 必须不带。
        self.assertFalse(roles._validate("delete", {"group_id": "grp_a", "name": "R"}))
        self.assertFalse(roles._validate("create", {"group_id": "grp_a", "name": "R",
                                                    "role_id": "grol_x"}))
        # 未声明的字段不能塞进来。
        self.assertFalse(roles._validate("create", {"group_id": "grp_a", "name": "R",
                                                    "isManagementRole": True}))