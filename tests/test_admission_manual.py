"""人工放行 / 拒绝的 QQ 入群申请。

这两条命令存在的理由只有一个：**分发即授权**。申请被推到 review_channel，谁能
看见谁就该有能力处理——而管理处的人往往不是来源群的 QQ 管理员，连在客户端点
「同意」的资格都没有。所以 `#gjoinpass` 必须自己写 `set_group_add_request`。

另一条判据是 source：人工路径写角色时用的是**发起命令的人**，不是系统来源，
那些写操作要过他自己的 LuckPerms 节点。
"""

import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pkg_ctx as _pkg_ctx

types = _pkg_ctx.load("services/admission_types.py")
vrc_core = _pkg_ctx.load("services/vrc_core.py")
parse = _pkg_ctx.load("services/admission_parse.py")
roles = _pkg_ctx.load("services/group_roles.py")

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-manual-", dir="D:/.cache")
_localstore = ModuleType("nonebot_plugin_localstore")
_localstore.get_data_dir = lambda name: Path(_directory.name)
config_module = _pkg_ctx.load_stubbed("services/group_config.py",
                                      {"nonebot_plugin_localstore": _localstore})
store_module = _pkg_ctx.load_stubbed("services/admission_store.py",
                                     {"nonebot_plugin_localstore": _localstore})
evidence = _pkg_ctx.load("services/admission_evidence.py")
intent_module = _pkg_ctx.load("services/admission_intent.py")
exec_module = _pkg_ctx.load("services/admission_exec.py")


class AuditStub:
    def module(self):
        stub = ModuleType(f"{_pkg_ctx.PKG}.services.audit")
        stub.audit_admission = lambda *a, **k: None
        stub.audit_system = lambda *a, **k: None
        return stub


class FakeMatcherGroup:
    def handle(self):
        return lambda func: func

    async def finish(self, message=None):
        raise Finished(message)


class Finished(Exception):
    def __init__(self, message):
        self.message = message


import nonebot                                                            # noqa: E402
with patch.object(nonebot, "on_command", lambda *a, **k: FakeMatcherGroup()), \
        patch.object(nonebot, "on_notice", lambda **k: FakeMatcherGroup()), \
        patch.object(nonebot, "on_request", lambda **k: FakeMatcherGroup()):
    plugin = _pkg_ctx.load_stubbed("plugins/group_admission.py", {
        f"{_pkg_ctx.PKG}.services.audit": AuditStub().module(),
        "nonebot_plugin_localstore": _localstore,
    })

StepStatus = types.StepStatus
PendingState = types.PendingState
AdmissionState = types.AdmissionState
GroupConfig = config_module.GroupConfig

QQ_GROUP, QQ_USER, FLAG = "200", "100", "f1"
GROUP, USER_A, ROLE_A = "grp_g", "usr_a", "grol_a"


def make_config(**overrides):
    values = {"qq_group_id": QQ_GROUP, "admission_enabled": True,
              "default_vrc_group": GROUP,
              "auto_roles": {"add": [ROLE_A], "remove": []}}
    values.update(overrides)
    return GroupConfig(**values)


class FakeBot:
    self_id = "12345"

    def __init__(self, error=None):
        self.error = error
        self.admitted = []

    async def set_group_add_request(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.admitted.append(kwargs)

    async def send_group_msg(self, group_id, message):
        pass


class FakeCore:
    def __init__(self):
        self.system_calls = []

    def source(self, bot, event):
        return SimpleNamespace(kind="human")

    def system_source(self, trigger, correlation_id, bot, event):
        self.system_calls.append(trigger)
        return SimpleNamespace(kind="system")


class FakeRoleService:
    def __init__(self):
        self.sources = []

    async def prepare(self, source, group, user, role_id, kind, *, strict_id=False):
        self.sources.append(source)
        return SimpleNamespace(role_id=role_id, kind=kind)

    async def apply(self, source, plan):
        return (SimpleNamespace(status="succeeded", delivery_status="allowed",
                                execution_evidence="confirmed"), "已确认并读回")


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


def binding():
    return SimpleNamespace(vrc_user_id=USER_A, is_active=True, verified_at=5.0,
                           status="active", bound_at=1.0)


async def allow(*args, **kwargs):
    return True, ""


async def deny(*args, **kwargs):
    return False, "❌ 缺少权限节点：vrc.group.qqadmission.accept"


class ManualCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.store.insert_pending(store_module.PendingRequest(
            flag=FLAG, sub_type="add", qq_group_id=QQ_GROUP, qq_user=QQ_USER,
            comment_raw=USER_A,
            parsed=parse.Parsed(types.ParseKind.OK, USER_A, "bare"),
            received_at=1.0, review_channel=[QQ_GROUP], state=PendingState.PENDING))
        self.config = make_config()
        self.bot = FakeBot()
        self.core = FakeCore()
        self.roles = FakeRoleService()
        self.bindings = FakeBindings()
        self.event = SimpleNamespace(group_id=8888, user_id=99999)

    async def pass_it(self, flag=FLAG, *, authorizer=allow, **kwargs):
        return await plugin.run_joinpass(
            self.bot, self.event, flag, store=self.store,
            config_store=FakeConfigStore(kwargs.pop("config", self.config)),
            bindings=kwargs.pop("bindings", self.bindings),
            role_service=kwargs.pop("role_service", self.roles), core=self.core,
            authorizer=authorizer, clock=lambda: 10.0, **kwargs)

    async def reject_it(self, text=FLAG, *, authorizer=allow):
        return await plugin.run_joinreject(self.bot, self.event, text,
                                           store=self.store, authorizer=authorizer)

    def pending(self):
        return self.store.get_pending(FLAG)


class JoinPassTests(ManualCase):
    async def test_missing_flag_is_told_not_to_guess(self):
        self.assertIn("没有这条申请", await self.pass_it("nope"))
        self.assertIsNone(self.pending().claim)

    async def test_disabled_admission_does_not_approve(self):
        self.config = make_config(admission_enabled=False)
        text = await self.pass_it()
        self.assertIn("已关闭", text)
        self.assertEqual(self.bot.admitted, [])
        self.assertIsNone(self.pending().claim)

    async def test_already_handled_request_is_reported(self):
        self.store.claim_pending(FLAG, "someone")
        self.assertIn("已被处理", await self.pass_it())

    async def test_authorization_failure_changes_nothing(self):
        self.assertIn("qqadmission", await self.pass_it(authorizer=deny))
        self.assertEqual(self.bot.admitted, [])
        self.assertIsNone(self.pending().claim)

    async def test_pass_approves_and_runs_the_role_steps(self):
        text = await self.pass_it()
        self.assertEqual(self.bot.admitted,
                         [{"flag": FLAG, "sub_type": "add", "approve": True}])
        self.assertIs(self.pending().state, PendingState.APPROVED)
        self.assertEqual(self.pending().disposition, "auto")
        record = list(self.store._admissions.values())[0]
        self.assertEqual([item["role_id"] for item in record.granted_roles], [ROLE_A])
        self.assertIn("准入执行结果", text)

    async def test_role_writes_use_the_human_source_not_a_system_one(self):
        """要过他自己的 LuckPerms 节点，不能借"系统"的名义绕过。"""
        await self.pass_it()
        self.assertEqual(self.core.system_calls, [])
        self.assertEqual([item.kind for item in self.roles.sources], ["human"])

    async def test_unparsed_request_falls_back_to_the_binding(self):
        self.bindings = FakeBindings(binding())
        self.store.get_pending(FLAG).parsed = parse.Parsed(
            types.ParseKind.MISSING, None, "")
        await self.pass_it()
        record = list(self.store._admissions.values())[0]
        self.assertEqual(record.vrc_user_id, USER_A)
        self.assertEqual([item["role_id"] for item in record.granted_roles], [ROLE_A])

    async def test_definite_rejection_releases_the_claim_for_a_retry(self):
        from nonebot.adapters.onebot.v11 import ActionFailed
        self.bot = FakeBot(error=ActionFailed(retcode=100, data=None))
        text = await self.pass_it()
        self.assertIn("failed", text)
        # 明确失败没有副作用，认领放回去，人才能再试一次。
        self.assertIsNone(self.pending().claim)
        self.assertIs(self.pending().state, PendingState.PENDING)


class JoinRecoverTests(ManualCase):
    """卡住的申请只能靠人解锁：代码不知道 QQ 那边到底批没批。"""

    async def recover(self, flag=FLAG, *, authorizer=allow):
        return await plugin.run_joinrecover(self.bot, self.event, flag,
                                            store=self.store, authorizer=authorizer)

    async def test_stuck_request_can_be_released_by_a_human(self):
        self.store.claim_pending(FLAG, "t1")
        text = await self.recover()
        self.assertIn("已解锁", text)
        self.assertIsNone(self.pending().claim)
        # 解锁之后两条人工命令才重新可用。
        self.assertIn("#gjoinpass", text)

    async def test_request_that_is_not_stuck_is_left_alone(self):
        self.assertIn("没有卡住", await self.recover())

    async def test_terminal_request_is_not_reopened(self):
        self.store.claim_pending(FLAG, "t1")
        self.store.update_claimed(FLAG, "t1", state=PendingState.APPROVED)
        self.assertIn("已是终态", await self.recover())

    async def test_authorization_is_required_to_release(self):
        self.store.claim_pending(FLAG, "t1")
        self.assertIn("qqadmission", await self.recover(authorizer=deny))
        self.assertIsNotNone(self.pending().claim)

    async def test_unknown_flag_is_reported(self):
        self.assertIn("没有这条申请", await self.recover("nope"))


class JoinRejectTests(ManualCase):
    async def test_reject_without_a_reason_still_works(self):
        text = await self.reject_it()
        self.assertIs(self.pending().state, PendingState.REJECTED)
        self.assertIsNone(self.pending().rejected_reason)
        self.assertNotIn("理由：", text)

    async def test_reject_reason_is_kept_on_the_record(self):
        """拒绝之后这条申请只剩一个状态，理由不写就彻底没有了。"""
        text = await self.reject_it(f"{FLAG} 不是社团成员")
        self.assertIn("不是社团成员", text)
        self.assertEqual(self.pending().rejected_reason, "不是社团成员")
        # 落盘：换个实例读回来仍在。
        reloaded = store_module.AdmissionStore().get_pending(FLAG)
        self.assertEqual(reloaded.rejected_reason, "不是社团成员")

    async def test_reason_may_contain_spaces_and_newlines(self):
        await self.reject_it(f"{FLAG} 填的 ID 是\n另一个人的")
        # 换行会被折成单行，免得打断推送与审计。
        self.assertEqual(self.pending().rejected_reason, "填的 ID 是 另一个人的")

    async def test_reason_is_not_recorded_when_the_reject_never_landed(self):
        from nonebot.adapters.onebot.v11 import ActionFailed
        self.bot = FakeBot(error=ActionFailed(retcode=100, data=None))
        await self.reject_it(f"{FLAG} 理由")
        self.assertIs(self.pending().state, PendingState.PENDING)
        self.assertIsNone(self.pending().rejected_reason)

    async def test_reject_sends_a_definite_no_and_records_it(self):
        text = await self.reject_it()
        self.assertEqual(self.bot.admitted,
                         [{"flag": FLAG, "sub_type": "add", "approve": False}])
        self.assertIs(self.pending().state, PendingState.REJECTED)
        self.assertEqual(self.pending().disposition, "manual_command")
        self.assertIn("已拒绝", text)

    async def test_reject_is_refused_by_authorization_before_anything_happens(self):
        self.assertIn("qqadmission", await self.reject_it(authorizer=deny))
        self.assertEqual(self.bot.admitted, [])

    async def test_unclear_outcome_keeps_the_claim(self):
        self.bot = FakeBot(error=RuntimeError("socket closed"))
        text = await self.reject_it()
        self.assertIn("结果未知", text)
        # 分不清有没有生效，认领必须留着，否则会被重放。
        self.assertIsNotNone(self.pending().claim)
        self.assertEqual(self.pending().observation, "reject_outcome_unknown")

    async def test_already_rejected_request_is_not_rejected_twice(self):
        await self.reject_it()
        self.assertIn("已被处理", await self.reject_it())


if __name__ == "__main__":
    unittest.main()
