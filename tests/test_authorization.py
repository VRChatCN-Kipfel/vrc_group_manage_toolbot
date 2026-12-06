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
        for action, event in [("unknown", GroupEvent()), ("gkick", PrivateEvent()), ("vrclLogin", GroupEvent()), ("vrclLogin", PrivateEvent())]:
            with self.subTest(action=action, event=event):
                self.assertFalse(self.check(action, event)[0])
        self.query.assert_not_awaited()
        self.bot.config.superusers = {"onebot:42"}
        self.assertFalse(self.check("vrclLogin", GroupEvent())[0])
        self.assertTrue(self.check("vrclLogin", PrivateEvent())[0])

    def test_missing_and_changed_binding_reject(self):
        self.config.default_vrc_group = None
        self.assertFalse(self.check()[0])
        self.config.default_vrc_group = "grp_new"
        self.assertFalse(self.check(expected_group_id="grp_old")[0])
        self.query.assert_not_awaited()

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

    def test_context_provider_uses_trusted_business_state(self):
        contexts = asyncio.run(self.providers[0](self.bot, GroupEvent(), None))
        self.assertEqual(contexts, {"vrc_account_bound": "true", "vrc_group_id": "grp_test"})
        self.auth._binding = lambda user_id: None
        contexts = asyncio.run(self.providers[0](self.bot, PrivateEvent(), None))
        self.assertEqual(contexts, {"vrc_account_bound": "false"})

if __name__ == "__main__":
    unittest.main()
