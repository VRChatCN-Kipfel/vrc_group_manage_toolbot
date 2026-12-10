"""Core 认系统来源，并为它补上被跳过的那条审计。

两个来源类别在这里的差别是**授权链走不走**：`SourceRef` 走（它有一个 QQ 用户
可以判定），`SystemSource` 不走（它没有用户，授权链对它没有判定对象）。

代价是 `authorize` 原本会落一条 `audit_decision`，跳过授权就连它一起跳过——
所以系统请求必须由 Core 在统一收尾点补一条审计。这条测试就是那个"否则比补
之前更糟"的看守。
"""

import sys
import unittest
from dataclasses import replace
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import httpx

import pkg_ctx as _pkg_ctx

core_module = _pkg_ctx.load("services/vrc_core.py")
VRCCore = core_module.VRCCore
Limits = core_module.Limits
CoreRequest = core_module.CoreRequest
OperationSpec = core_module.OperationSpec
SystemSource = core_module.SystemSource
ProtocolError = core_module.ProtocolError

_TRIGGER = "group_request"

_READ = OperationSpec("read_one", "gmembers", "GET",
                      lambda p: "/groups/" + p["group_id"],
                      lambda p: set(p) == {"group_id"},
                      lambda r: {"ok": True})
_WRITE = OperationSpec("write_one", "grole", "PUT",
                       lambda p: "/groups/" + p["group_id"] + "/members/" + p["user_id"],
                       lambda p: set(p) == {"group_id", "user_id"},
                       lambda r: {"ok": True},
                       kind="WRITE", confirmation_required=True)


class Lease:
    def __init__(self, generation):
        self.generation = generation

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class Session:
    def __init__(self):
        self.generation = 1

    async def ensure_restored(self):
        return SimpleNamespace(status="authenticated", retry_after=None)

    def lease(self):
        return Lease(self.generation)

    def inspect_session(self):
        return SimpleNamespace(state="authenticated", generation=self.generation)


class AuditStub:
    """替掉 services.audit，直接记账而不是往日志里写字符串。"""

    def __init__(self):
        self.calls = []

    def module(self):
        stub = ModuleType(f"{_pkg_ctx.PKG}.services.audit")
        stub.audit_system = lambda trigger, **fields: self.calls.append((trigger, fields))
        return stub


class SystemSourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sends, self.authorizations = [], []

        async def authorize(bot, event, action, **context):
            self.authorizations.append((action, context))
            return False, "denied"      # 明确拒绝：系统来源不该被它拦住

        async def send(lease, spec, params):
            self.sends.append((spec.key, dict(params)))
            return httpx.Response(200, json={"ok": True})

        self.session = Session()
        self.core = VRCCore(self.session, send, authorize,
                            limits=Limits(min_interval=.001),
                            system_triggers={_TRIGGER})
        self.core.register_operation(_READ)
        self.core.register_operation(_WRITE)
        self.core.freeze_registry()
        self.addAsyncCleanup(self.core.close)
        self.bot = SimpleNamespace(self_id="12345")
        self.event = SimpleNamespace(group_id=11111, user_id=67890, flag="f1")

    def system(self, correlation="corr-1"):
        return self.core.system_source(_TRIGGER, correlation, self.bot, self.event)

    async def test_registered_system_source_bypasses_the_authorization_port(self):
        result = await self.core.execute(
            CoreRequest(self.system(), "read_one", "grp_a", {"group_id": "grp_a"}))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.delivery_status, "allowed")
        # 授权端口一次都没被调用——这正是"跳过授权"的含义。
        self.assertEqual(self.authorizations, [])
        self.assertEqual(self.sends, [("read_one", {"group_id": "grp_a"})])

    async def test_message_source_still_goes_through_authorization(self):
        """改动不能把人的路径一起放松掉。

        Core 有两道授权（执行前、发送前），人的路径两道都要过——所以这里期望
        两次调用，而不是一次。系统来源那边是零次。
        """
        source = self.core.source(self.bot, self.event)
        result = await self.core.execute(
            CoreRequest(source, "read_one", "grp_a", {"group_id": "grp_a"}))
        self.assertEqual(result.status, "permission_denied")
        self.assertEqual(len(self.authorizations), 2)
        self.assertEqual(self.sends, [])

    async def test_unregistered_trigger_is_refused_at_the_factory(self):
        with self.assertRaises(ValueError):
            self.core.system_source("group_decrease", "corr-1", self.bot, self.event)

    async def test_factory_requires_a_real_event_and_bot(self):
        with self.assertRaises(ValueError):
            self.core.system_source(_TRIGGER, "corr-1", None, self.event)
        with self.assertRaises(ValueError):
            self.core.system_source(_TRIGGER, "", self.bot, self.event)

    async def test_source_built_for_another_core_is_refused(self):
        """来源必须属于本 Core；跨实例（例如重启后的旧对象）不算可信。"""
        other = VRCCore(self.session, self.core.send_once, self.core.authorize,
                        limits=Limits(min_interval=.001), system_triggers={_TRIGGER})
        self.addAsyncCleanup(other.close)
        foreign = other.system_source(_TRIGGER, "corr-1", self.bot, self.event)
        result = await self.core.execute(
            CoreRequest(foreign, "read_one", "grp_a", {"group_id": "grp_a"}))
        self.assertEqual(result.status, "invalid_input")
        self.assertEqual(self.sends, [])

    async def test_system_source_can_issue_its_own_write_confirmation(self):
        """角色增删带 confirmation_required，自签必须能走通。"""
        source = self.system()
        request = CoreRequest(source, "write_one", "grp_a",
                              {"group_id": "grp_a", "user_id": "usr_b"})
        token = self.core.confirm(request)
        result = await self.core.execute(replace(request, confirmation=token))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual([key for key, _ in self.sends], ["write_one"])


class SystemAuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audit = AuditStub()
        self.patch = patch.dict(sys.modules, {f"{_pkg_ctx.PKG}.services.audit": self.audit.module()})
        self.patch.start()
        self.addCleanup(self.patch.stop)

        async def authorize(bot, event, action, **context):
            return True, ""

        async def send(lease, spec, params):
            return httpx.Response(200, json={"ok": True})

        self.core = VRCCore(Session(), send, authorize,
                            limits=Limits(min_interval=.001), system_triggers={_TRIGGER})
        self.core.register_operation(_READ)
        self.core.register_operation(_WRITE)
        self.core.freeze_registry()
        self.addAsyncCleanup(self.core.close)
        self.bot = SimpleNamespace(self_id="12345")
        self.event = SimpleNamespace(group_id=11111, user_id=67890, flag="f1")

    async def test_successful_system_call_is_audited(self):
        source = self.core.system_source(_TRIGGER, "corr-7", self.bot, self.event)
        await self.core.execute(CoreRequest(source, "read_one", "grp_a", {"group_id": "grp_a"}))
        self.assertEqual(len(self.audit.calls), 1)
        trigger, fields = self.audit.calls[0]
        self.assertEqual(trigger, _TRIGGER)
        self.assertEqual(fields["correlation_id"], "corr-7")
        self.assertEqual(fields["operation"], "read_one")
        self.assertEqual(fields["target"], "grp_a")
        self.assertEqual(fields["status"], "succeeded")
        self.assertEqual(fields["evidence"], "confirmed")

    async def test_requests_refused_before_the_queue_are_audited_too(self):
        """参数形状错、操作没注册这类"内部代码写错了"必须能看见。"""
        source = self.core.system_source(_TRIGGER, "corr-8", self.bot, self.event)
        result = await self.core.execute(
            CoreRequest(source, "not_registered", "grp_a", {"group_id": "grp_a"}))
        self.assertEqual(result.status, "invalid_input")
        trigger, fields = self.audit.calls[0]
        self.assertEqual(fields["status"], "invalid_input")
        self.assertEqual(fields["operation"], "not_registered")

    async def test_message_calls_do_not_emit_system_audit_lines(self):
        source = self.core.source(self.bot, self.event)
        await self.core.execute(CoreRequest(source, "read_one", "grp_a", {"group_id": "grp_a"}))
        self.assertEqual(self.audit.calls, [])

    async def test_audit_carries_the_target_user_when_the_operation_has_one(self):
        source = self.core.system_source(_TRIGGER, "corr-9", self.bot, self.event)
        request = CoreRequest(source, "write_one", "grp_a",
                              {"group_id": "grp_a", "user_id": "usr_target"})
        await self.core.execute(replace(request, confirmation=self.core.confirm(request)))
        trigger, fields = self.audit.calls[0]
        self.assertEqual(fields["user"], "usr_target")


if __name__ == "__main__":
    unittest.main()
