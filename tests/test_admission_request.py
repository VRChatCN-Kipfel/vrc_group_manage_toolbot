"""入群申请入口：从"收到"推到"该由谁决定"。

断言的都是会真出事的判断：哪种情况必须推人工、哪种情况可以自动、
`audit` 真的照做了没有、以及申请人自己填的那行字会不会变成 CQ 码。

依赖全部注入，所以这里不需要 QQ 连接、不需要 VRChat、也不需要 NoneBot 运行时。
"""

import sys
import tempfile
import unittest
from enum import Enum
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pkg_ctx as _pkg_ctx

types = _pkg_ctx.load("services/admission_types.py")
vrc_core = _pkg_ctx.load("services/vrc_core.py")
parse = _pkg_ctx.load("services/admission_parse.py")
roles = _pkg_ctx.load("services/group_roles.py")

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-req-", dir="D:/.cache")
_localstore = ModuleType("nonebot_plugin_localstore")
_localstore.get_data_dir = lambda name: Path(_directory.name)
config_module = _pkg_ctx.load_stubbed("services/group_config.py",
                                      {"nonebot_plugin_localstore": _localstore})
store_module = _pkg_ctx.load_stubbed("services/admission_store.py",
                                     {"nonebot_plugin_localstore": _localstore})
evidence = _pkg_ctx.load("services/admission_evidence.py")
# 这两个必须自己加载：否则插件会从 sys.modules 里拿到**别的测试文件**留下的
# 实例，枚举与 dataclass 都成了另一套类，`is` 判断与字典查找会静默失配。
intent_module = _pkg_ctx.load("services/admission_intent.py")
exec_module = _pkg_ctx.load("services/admission_exec.py")


class AuditStub:
    def __init__(self):
        self.calls = []

    def module(self):
        stub = ModuleType(f"{_pkg_ctx.PKG}.services.audit")
        stub.audit_admission = lambda decision, **fields: self.calls.append((decision, fields))
        stub.audit_system = lambda trigger, **fields: self.calls.append(("system", fields))
        return stub


class FakeMatcherGroup:
    def handle(self):
        return lambda func: func


_audit = AuditStub()
import nonebot                                                            # noqa: E402
with patch.object(nonebot, "on_command", lambda *a, **k: FakeMatcherGroup()), \
        patch.object(nonebot, "on_request", lambda **kwargs: FakeMatcherGroup()):
    plugin = _pkg_ctx.load_stubbed("plugins/group_admission.py", {
        f"{_pkg_ctx.PKG}.services.audit": _audit.module(),
        "nonebot_plugin_localstore": _localstore,
    })

StepStatus = types.StepStatus
PendingState = types.PendingState
EnforceMode = config_module.EnforceMode
BindingMode = config_module.BindingMode
GroupConfig = config_module.GroupConfig

QQ_GROUP, QQ_USER, FLAG = "200", "100", "f1"
GROUP, USER_A, USER_B = "grp_g", "usr_a", "usr_b"


def make_config(**overrides):
    values = {"qq_group_id": QQ_GROUP, "admission_enabled": True,
              "default_vrc_group": GROUP,
              "auto_roles": {"add": ["grol_a"], "remove": []}}
    values.update(overrides)
    return GroupConfig(**values)


class FakeBot:
    self_id = "12345"

    def __init__(self):
        self.sent = []
        self.admitted = []

    async def send_group_msg(self, group_id, message):
        self.sent.append((group_id, message))

    async def set_group_add_request(self, **kwargs):
        self.admitted.append(kwargs)


class FakeConfigStore:
    def __init__(self, config):
        self.config = config

    def get(self, qq_group_id):
        return self.config


class FakeBindings:
    def __init__(self, record=None):
        self.record = record

    def get_by_qq(self, qq_user):
        return self.record


class FakeCore:
    def system_source(self, trigger, correlation_id, bot, event):
        return SimpleNamespace(trigger=trigger, correlation_id=correlation_id)


class FakeRoleService:
    def __init__(self, behaviour=None, roles_list=None):
        self.behaviour = behaviour or {}
        self.roles = roles_list if roles_list is not None else [
            {"id": "grol_a", "name": "A", "isAddedOnJoin": False}]
        self.calls = []

    async def list_with_provenance(self, source, group):
        self.calls.append(("list", group))
        return list(self.roles), 1

    async def prepare(self, source, group, user, role_id, kind, *, strict_id=False):
        self.calls.append(("prepare", role_id, kind, strict_id))
        outcome = self.behaviour.get(role_id)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(role_id=role_id, kind=kind)

    async def apply(self, source, plan):
        self.calls.append(("apply", plan.role_id))
        outcome = self.behaviour.get(plan.role_id)
        if isinstance(outcome, tuple):
            return SimpleNamespace(status=outcome[0], delivery_status=outcome[1],
                                   execution_evidence=outcome[2]), outcome[3]
        return (SimpleNamespace(status="succeeded", delivery_status="allowed",
                                execution_evidence="confirmed"), "已确认并读回")


class _Status(str, Enum):
    """与 services/user_binding 的 BindingStatus 同形状（str 混入枚举）。"""

    PENDING = "pending"
    ACTIVE = "active"
    REVOKED = "revoked"


def binding(vrc_user_id=USER_A, *, active=True, verified_at=None, bound_at=1.0,
            status=None):
    return SimpleNamespace(vrc_user_id=vrc_user_id, status=status or _Status.ACTIVE,
                           is_active=active, verified_at=verified_at, bound_at=bound_at)


def request_event(comment, flag=FLAG, sub_type="add"):
    return SimpleNamespace(group_id=int(QQ_GROUP), user_id=int(QQ_USER),
                           flag=flag, sub_type=sub_type, comment=comment)


class RequestTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.config = make_config()
        self.bot = FakeBot()
        self.core = FakeCore()
        self.role_service = FakeRoleService()
        self.bindings = FakeBindings()
        self.member = SimpleNamespace(membershipStatus="member")
        self.member_error = None
        self.audit = AuditStub()
        patcher = patch.object(plugin, "audit_admission",
                               lambda decision, **fields: self.audit.calls.append(
                                   (decision, fields)))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def handle(self, comment="我的 ID 是 usr_a", *, event=None, config=None, **kwargs):
        async def read_member(source, vrc_group_id, vrc_user_id):
            return self.member, self.member_error

        return await plugin.process_request(
            self.bot, event or request_event(comment),
            store=self.store, config_store=FakeConfigStore(config or self.config),
            bindings=self.bindings, role_service=kwargs.pop("role_service", self.role_service),
            core=self.core, read_member=read_member, clock=lambda: 10.0, **kwargs)

    def pending(self):
        return self.store.get_pending(FLAG)

    def sent_text(self):
        return "\n".join(str(item[1]) for item in self.bot.sent)


class GatingTests(RequestTestCase):
    async def test_disabled_group_does_nothing_at_all(self):
        self.config = make_config(admission_enabled=False)
        self.assertEqual(await self.handle(), [])
        self.assertIsNone(self.pending())
        self.assertEqual(self.bot.sent, [])

    async def test_bot_invitation_is_not_a_join_request(self):
        """sub_type=invite 是有人邀请本 bot 进群，不是谁在申请入群。"""
        self.assertEqual(await self.handle(event=request_event("", sub_type="invite")), [])
        self.assertIsNone(self.pending())
        self.assertEqual(self.bot.admitted, [])
        self.assertEqual(self.bot.sent, [])

    async def test_duplicate_flag_is_ignored(self):
        await self.handle()
        before = len(self.store._pending)
        self.assertEqual(await self.handle(), [])
        self.assertEqual(len(self.store._pending), before)

    async def test_unparsable_answer_without_binding_goes_to_review(self):
        """解析失败又没有绑定：任何模式都继续不了，只能推人工看原文。"""
        self.assertEqual(await self.handle("我不知道"), [])
        self.assertIs(self.pending().state, PendingState.PENDING)
        self.assertEqual(self.bot.admitted, [])
        self.assertIn("需要人看原文", self.sent_text())

    async def test_unparsable_answer_inherits_an_existing_binding(self):
        """解析失败但有绑定：直接继承它的 usr_，解析失败只记日志。"""
        self.bindings = FakeBindings(binding())
        self.config = make_config(binding_mode=BindingMode.B1)
        results = await self.handle("我忘了")
        self.assertEqual([r.status for r in results],
                         [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED])

    async def test_conflicting_declaration_is_never_automatic(self):
        self.bindings = FakeBindings(binding(USER_A))
        self.config = make_config(enforce_mode=EnforceMode.AUDIT, binding_mode=BindingMode.B1)
        self.assertEqual(await self.handle(f"我的 ID 是 {USER_B}"), [])
        self.assertEqual(self.bot.admitted, [])
        self.assertIn("不一致", self.sent_text())

    async def test_unbound_group_goes_to_review(self):
        self.config = make_config(default_vrc_group=None)
        self.assertEqual(await self.handle(), [])
        self.assertIn("未绑定 VRChat 群组", self.sent_text())


class ThresholdTests(RequestTestCase):
    async def test_b1_auto_admits_once_the_identity_parses(self):
        results = await self.handle()
        self.assertEqual([r.status for r in results],
                         [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED])
        self.assertEqual(self.bot.admitted, [{"flag": FLAG, "sub_type": "add", "approve": True}])
        # 顺利路径不往群里发消息：QQ 自己会播报入群。
        self.assertEqual(self.bot.sent, [])

    async def test_b2_without_membership_goes_to_review(self):
        self.config = make_config(binding_mode=BindingMode.B2)
        self.member = None
        self.assertEqual(await self.handle(), [])
        self.assertEqual(self.bot.admitted, [])
        self.assertIn("证据不足", self.sent_text())
        self.assertIn("membership", self.sent_text())

    async def test_b2_membership_query_failure_is_not_treated_as_absent(self):
        self.config = make_config(binding_mode=BindingMode.B2)
        self.member, self.member_error = None, "network_error"
        self.assertEqual(await self.handle(), [])
        self.assertIn("未查成", self.sent_text())

    async def test_banned_blocks_even_when_enforcement_is_off(self):
        """明确否定与"没查成"不是一回事：off 也不能把封禁放过去。"""
        self.config = make_config(enforce_mode=EnforceMode.OFF, binding_mode=BindingMode.B1)
        self.member = SimpleNamespace(membershipStatus="banned")
        self.assertEqual(await self.handle(), [])
        self.assertEqual(self.bot.admitted, [])
        self.assertIn("矛盾", self.sent_text())

    async def test_audit_mode_overrides_the_gap_and_records_it(self):
        self.config = make_config(enforce_mode=EnforceMode.AUDIT, binding_mode=BindingMode.B2)
        self.member = None
        results = await self.handle()
        self.assertEqual([r.status for r in results],
                         [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED])
        # 明知缺口还放行——这一笔必须留痕。
        self.assertEqual([call[0] for call in self.audit.calls], ["override", "auto"])
        self.assertEqual(self.audit.calls[0][1]["missing"], "membership")

    async def test_b3_reuses_ownership_verified_elsewhere(self):
        """做过 B3 的人，进任何 B2/B3 的群自动满足，不用重验。"""
        self.config = make_config(binding_mode=BindingMode.B3)
        self.assertEqual(await self.handle(), [])          # 没验证过 → 推人工
        self.assertIn("ownership", self.sent_text())

        self.bindings = FakeBindings(binding(verified_at=5.0))
        results = await self.handle(event=request_event(f"我的 ID 是 {USER_A}", flag="f2"))
        self.assertEqual([r.status for r in results],
                         [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED])


class ReviewChannelTests(RequestTestCase):
    async def test_configured_channel_receives_the_report(self):
        self.config = make_config(review_channel=["888", "888"])
        await self.handle("我不知道")
        # 重复取值只发一次，否则同一条申请会在同一个地方出现两次。
        self.assertEqual([item[0] for item in self.bot.sent], [888])

    async def test_empty_channel_falls_back_to_the_source_group(self):
        await self.handle("我不知道")
        self.assertEqual([item[0] for item in self.bot.sent], [int(QQ_GROUP)])

    async def test_applicant_text_cannot_become_a_cq_segment(self):
        """回答是申请人自己填的：里面写 CQ 码就等于让陌生人在管理处 @ 全体。"""
        await self.handle("[CQ:at,qq=all] 我不知道")
        message = self.bot.sent[0][1]
        self.assertEqual(len(message), 1)
        self.assertEqual(message[0].type, "text")
        self.assertIn("[CQ:at,qq=all]", message[0].data["text"])


class OutcomeTests(RequestTestCase):
    async def test_partial_failure_is_reported_to_the_group(self):
        self.role_service = FakeRoleService({"grol_a": roles.RoleError("角色ID未找到，配置可能已失效")})
        results = await self.handle()
        self.assertEqual([r.status for r in results],
                         [StepStatus.SUCCEEDED, StepStatus.FAILED])
        text = self.sent_text()
        self.assertIn("准入执行结果", text)
        self.assertIn("failed", text)
        self.assertIn("配置可能已失效", text)

    async def test_role_table_failure_still_allows_the_decision(self):
        """角色表读不到不影响"能不能放行"，只影响"宣告需要哪些角色"。"""
        async def broken(source, group):
            raise roles.RoleError("读取未完成")
        self.role_service.list_with_provenance = broken
        results = await self.handle()
        self.assertEqual([r.status for r in results],
                         [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED])
        record = list(self.store._admissions.values())[0]
        self.assertEqual(record.needed_roles, ["grol_a"])

    async def test_review_keeps_the_request_pending(self):
        """推到人工时申请还没有结论，不能写成任何终态。"""
        self.config = make_config(binding_mode=BindingMode.B2)
        self.member = None
        await self.handle()
        self.assertIs(self.pending().state, PendingState.PENDING)
        self.assertIsNone(self.pending().claim)


if __name__ == "__main__":
    unittest.main()
