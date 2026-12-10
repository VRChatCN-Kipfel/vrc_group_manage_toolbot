"""按序执行准入：部分失败继续、前置不满足记 skipped、每步落盘。

这里断言的都是"出错时会发生什么"，因为顺利路径本身没什么可保护的：

- 批准失败 → 后面每一步都跳过，而不是照配置去改角色
- 角色已在目标状态 → `skipped`，不是 `failed`（否则审计里全是假失败）
- 授予结果未知 → 撤销必须跳过（读回的 before/after 已不可信）
- 授予**失败** → 撤销照常执行（减一个角色不需要加成功）
- 执行途中配置被改 → 该步骤停下
"""

import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pkg_ctx as _pkg_ctx

types = _pkg_ctx.load("services/admission_types.py")
vrc_core = _pkg_ctx.load("services/vrc_core.py")
roles = _pkg_ctx.load("services/group_roles.py")
# parse 必须早于 store 加载：pkg_ctx.load 会重新 exec 并换掉 sys.modules 里的模块，
# 若在 store 之后再加载，store 里的 Parsed 就是另一个类，isinstance 直接失败。
parse = _pkg_ctx.load("services/admission_parse.py")

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-exec-", dir="D:/.cache")
_localstore = ModuleType("nonebot_plugin_localstore")
_localstore.get_data_dir = lambda name: Path(_directory.name)
config_module = _pkg_ctx.load_stubbed("services/group_config.py",
                                     {"nonebot_plugin_localstore": _localstore})
store_module = _pkg_ctx.load_stubbed("services/admission_store.py",
                                    {"nonebot_plugin_localstore": _localstore})
evidence = _pkg_ctx.load("services/admission_evidence.py")
intent_module = _pkg_ctx.load("services/admission_intent.py")
exec_module = _pkg_ctx.load("services/admission_exec.py")

StepKind = types.StepKind
StepStatus = types.StepStatus
PendingState = types.PendingState
AdmissionState = types.AdmissionState
GroupConfig = config_module.GroupConfig
PendingRequest = store_module.PendingRequest

QQ_GROUP, QQ_USER, FLAG = "200", "100", "f1"
GROUP, USER_A = "grp_g", "usr_a"
ROLE_A, ROLE_B, ROLE_C = "grol_a", "grol_b", "grol_c"


def make_config(**overrides):
    values = {"qq_group_id": QQ_GROUP, "admission_enabled": True,
              "auto_roles": {"add": [ROLE_A], "remove": [ROLE_C]}}
    values.update(overrides)
    return GroupConfig(**values)


class FakeConfigStore:
    def __init__(self, config):
        self.config = config

    def get(self, qq_group_id):
        return self.config


class FakeBot:
    self_id = "12345"

    def __init__(self, error=None, on_admit=None):
        self.error = error
        self.on_admit = on_admit
        self.admitted = []

    async def set_group_add_request(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.admitted.append(kwargs)
        if self.on_admit is not None:
            self.on_admit()


class FakeRoleService:
    """按 role_id 给出预设结果，同时记录调用参数。"""

    def __init__(self, behaviour=None):
        self.behaviour = behaviour or {}
        self.calls = []

    async def prepare(self, source, group, user, role_id, kind, *, strict_id=False):
        self.calls.append(("prepare", role_id, kind, strict_id))
        plan = SimpleNamespace(role_id=role_id, kind=kind, group=group, user=user)
        outcome = self.behaviour.get(role_id)
        if isinstance(outcome, Exception):
            raise outcome
        return plan

    async def apply(self, source, plan):
        self.calls.append(("apply", plan.role_id))
        outcome = self.behaviour.get(plan.role_id)
        if isinstance(outcome, tuple):
            return SimpleNamespace(status=outcome[0], delivery_status=outcome[1],
                                   execution_evidence=outcome[2]), outcome[3]
        return (SimpleNamespace(status="succeeded", delivery_status="allowed",
                                execution_evidence="confirmed"),
                "单角色变更已确认并读回；外部并发仍可能随后改变角色")


class ExecTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.config = make_config()
        self.config_store = FakeConfigStore(self.config)
        self.bot = FakeBot()
        self.roles = FakeRoleService()
        self.source = SimpleNamespace(identity=("system", "group_request", "corr-1"))
        self.store.insert_pending(PendingRequest(
            flag=FLAG, sub_type="add", qq_group_id=QQ_GROUP, qq_user=QQ_USER,
            comment_raw=USER_A, parsed=parse.Parsed(types.ParseKind.OK, USER_A, "bare"),
            received_at=1.0, review_channel=[QQ_GROUP], state=PendingState.PENDING))

    def make_intent(self, config=None):
        cfg = config or self.config
        return intent_module.build_intent(
            flag=FLAG, admission_id="adm-1", sub_type="add", qq_group_id=QQ_GROUP,
            qq_user=QQ_USER, vrc_group_id=GROUP, vrc_user_id=USER_A, cfg=cfg)

    async def run_exec(self, intent=None, **kwargs):
        return await exec_module.execute(
            intent or self.make_intent(), bot=kwargs.pop("bot", self.bot),
            source=self.source, role_service=kwargs.pop("role_service", self.roles),
            store=self.store, config_store=self.config_store,
            clock=kwargs.pop("clock", lambda: 10.0), **kwargs)

    def admission(self):
        values = list(self.store._admissions.values())
        return values[0] if values else None


class HappyPathTests(ExecTestCase):
    async def test_admit_then_change_roles_and_record_every_step(self):
        results = await self.run_exec()
        self.assertEqual([r.status for r in results],
                         [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED, StepStatus.SUCCEEDED])
        self.assertEqual(self.bot.admitted, [{"flag": FLAG, "sub_type": "add", "approve": True}])
        record = self.admission()
        self.assertIs(record.state, AdmissionState.AWAITING_JOIN)
        self.assertEqual(record.linked_flag, FLAG)
        # 实测差量只记真正执行过的角色，宣告角色另外记。
        self.assertEqual([item["role_id"] for item in record.granted_roles], [ROLE_A, ROLE_C])
        self.assertEqual(record.needed_roles, [ROLE_A])

    async def test_steps_are_persisted_as_they_happen(self):
        await self.run_exec()
        reloaded = store_module.AdmissionStore().get_admission(self.admission().admission_id)
        self.assertEqual([item["action"] for item in reloaded.steps],
                         ["qq_admit", "role_add", "role_remove"])

    async def test_role_steps_use_strict_id_resolution(self):
        """自动路径只按 ID 解析：名字回退可以被人改名冒充。"""
        await self.run_exec()
        prepares = [call for call in self.roles.calls if call[0] == "prepare"]
        self.assertEqual([call[3] for call in prepares], [True, True])

    async def test_the_request_gets_approved_with_the_claim_credential(self):
        await self.run_exec()
        request = self.store.get_pending(FLAG)
        self.assertIs(request.state, PendingState.APPROVED)
        self.assertEqual(request.disposition, "auto")


class AdmissionFailureTests(ExecTestCase):
    async def test_definite_rejection_stops_every_role_step(self):
        from nonebot.adapters.onebot.v11 import ActionFailed
        self.bot = FakeBot(error=ActionFailed(retcode=100, data=None))
        results = await self.run_exec()
        self.assertIs(results[0].status, StepStatus.FAILED)
        self.assertTrue(all(r.status is StepStatus.SKIPPED for r in results[1:]))
        self.assertEqual(self.roles.calls, [])
        self.assertIsNone(self.admission())

    async def test_ambiguous_failure_must_not_be_treated_as_rejected(self):
        self.bot = FakeBot(error=RuntimeError("socket closed"))
        results = await self.run_exec()
        self.assertIs(results[0].status, StepStatus.OUTCOME_UNKNOWN)
        self.assertTrue(all(r.status is StepStatus.SKIPPED for r in results[1:]))

    async def test_superseded_request_cannot_be_executed(self):
        """组装意图之后这条申请被新申请覆盖：认领就失败，绝不重试。"""
        self.store.insert_pending(PendingRequest(
            flag="newer", sub_type="add", qq_group_id=QQ_GROUP, qq_user=QQ_USER,
            comment_raw=USER_A, parsed=parse.Parsed(types.ParseKind.OK, USER_A, "bare"),
            received_at=2.0, review_channel=[QQ_GROUP], state=PendingState.PENDING))
        self.assertIs(self.store.get_pending(FLAG).state, PendingState.SUPERSEDED)
        with self.assertRaises(exec_module.AlreadyClaimed):
            await self.run_exec()
        self.assertEqual(self.bot.admitted, [])

    async def test_definite_rejection_releases_the_claim(self):
        """对面明确拒绝等于没有副作用，认领要放回去，否则这条申请就锁死了。"""
        from nonebot.adapters.onebot.v11 import ActionFailed
        self.bot = FakeBot(error=ActionFailed(retcode=100, data=None))
        await self.run_exec()
        self.assertIsNone(self.store.get_pending(FLAG).claim)

    async def test_unknown_outcome_keeps_the_claim(self):
        """结果未知：批准可能已经生效，认领留着，那是「别重放」的信号。"""
        self.bot = FakeBot(error=RuntimeError("socket closed"))
        await self.run_exec()
        self.assertIsNotNone(self.store.get_pending(FLAG).claim)

    async def test_record_failure_after_approval_keeps_the_claim(self):
        """批准已经发出去了：写准入记录时出错，认领不能放回去——放回去就是允许重放。"""
        original = exec_module.apply_transition

        async def broken(action, **kwargs):
            if action == "approval_ack":
                raise RuntimeError("disk full")
            return await original(action, **kwargs)

        with patch.object(exec_module, "apply_transition", broken):
            results = await self.run_exec()
        self.assertIs(results[0].status, StepStatus.OUTCOME_UNKNOWN)
        self.assertIn("准入记录", results[0].reason)
        self.assertIsNotNone(self.store.get_pending(FLAG).claim)

    async def test_config_change_before_any_step_releases_the_claim(self):
        built = self.make_intent()
        self.config = make_config(review_channel=["999"])
        self.config_store.config = self.config
        await self.run_exec(built)
        self.assertIsNone(self.store.get_pending(FLAG).claim)

    async def test_exception_after_the_admission_was_recorded_keeps_the_claim(self):
        """批准已经成功、准入记录已经建起来，后面出错就不是「什么都没做成」。"""
        self.roles = FakeRoleService({ROLE_A: RuntimeError("boom")})
        with self.assertRaises(RuntimeError):
            await self.run_exec()
        self.assertIsNotNone(self.admission())
        self.assertIsNotNone(self.store.get_pending(FLAG).claim)

    async def test_claim_twice_is_refused(self):
        self.store.claim_pending(FLAG, "someone-else")
        with self.assertRaises(exec_module.AlreadyClaimed):
            await self.run_exec()


class RoleOutcomeTests(ExecTestCase):
    async def test_role_already_in_target_state_is_skipped_not_failed(self):
        self.roles = FakeRoleService({ROLE_A: roles.RoleUnchanged("角色已处于目标状态")})
        results = await self.run_exec()
        self.assertIs(results[1].status, StepStatus.SKIPPED)
        # 跳过不影响后面的撤销：减一个角色不需要加成功。
        self.assertIs(results[2].status, StepStatus.SUCCEEDED)

    async def test_role_error_is_a_definite_failure(self):
        self.roles = FakeRoleService({ROLE_A: roles.RoleError("角色ID未找到，配置可能已失效")})
        results = await self.run_exec()
        self.assertIs(results[1].status, StepStatus.FAILED)
        self.assertIn("配置可能已失效", results[1].reason)
        self.assertIs(results[2].status, StepStatus.SUCCEEDED)

    async def test_unknown_grant_blocks_the_revocation(self):
        """授予结果未知时读回的 before/after 已不可信，撤销必须跳过。"""
        self.roles = FakeRoleService({
            ROLE_A: ("outcome_unknown", "allowed", "unknown", "结果未知，请核对且勿重放")})
        results = await self.run_exec()
        self.assertIs(results[1].status, StepStatus.OUTCOME_UNKNOWN)
        self.assertIs(results[2].status, StepStatus.SKIPPED)
        self.assertEqual(results[2].reason, "前置步骤 1 结果未知")

    async def test_readback_mismatch_is_carried_into_the_reason(self):
        """apply 的读回不一致必须透传，不能吞。"""
        self.roles = FakeRoleService({
            ROLE_A: ("succeeded", "allowed", "confirmed",
                     "请求已确认，但角色读回与预览不一致；可能有外部并发，未回滚")})
        results = await self.run_exec()
        self.assertIs(results[1].status, StepStatus.SUCCEEDED)
        self.assertIn("外部并发", results[1].reason)

    async def test_failed_write_keeps_going(self):
        """单步失败不中止——减角色仍然会尝试。"""
        self.roles = FakeRoleService({
            ROLE_A: ("failed_known", "allowed", "rejected", "变更未确认完成")})
        results = await self.run_exec()
        self.assertIs(results[1].status, StepStatus.FAILED)
        self.assertIs(results[2].status, StepStatus.SUCCEEDED)


class ConfigurationDriftTests(ExecTestCase):
    async def test_config_changed_after_the_intent_was_built_runs_nothing(self):
        built = self.make_intent()
        self.config = make_config(review_channel=["999"])
        self.config_store.config = self.config
        results = await self.run_exec(built)
        self.assertTrue(all(r.status is StepStatus.SKIPPED for r in results))
        self.assertEqual(self.bot.admitted, [])
        # 一步都没执行，所以也不该把申请认领掉。
        self.assertIsNone(self.store.get_pending(FLAG).claim)

    async def test_role_removed_midway_stops_that_step(self):
        def drop_role():
            self.config.auto_roles = {"add": [], "remove": [ROLE_C]}
        self.bot = FakeBot(on_admit=drop_role)
        results = await self.run_exec()
        self.assertIs(results[0].status, StepStatus.SUCCEEDED)
        self.assertIs(results[1].status, StepStatus.SKIPPED)
        self.assertEqual(results[1].reason, "角色已不在 auto_roles.add 里")
        # 撤销那一步不受影响：它自己的角色还在配置里。
        self.assertIs(results[2].status, StepStatus.SUCCEEDED)

    async def test_admission_disabled_midway_stops_the_rest(self):
        def disable():
            self.config.admission_enabled = False
        self.bot = FakeBot(on_admit=disable)
        results = await self.run_exec()
        self.assertIs(results[0].status, StepStatus.SUCCEEDED)
        self.assertTrue(all(r.status is StepStatus.SKIPPED for r in results[1:]))
        self.assertEqual(results[1].reason, "本群已关闭准入")

    async def test_missing_identity_skips_role_steps(self):
        built = intent_module.build_intent(
            flag=FLAG, admission_id="adm-1", sub_type="add", qq_group_id=QQ_GROUP,
            qq_user=QQ_USER, vrc_group_id=None, vrc_user_id=None, cfg=self.config)
        results = await self.run_exec(built)
        self.assertIs(results[0].status, StepStatus.SUCCEEDED)
        self.assertTrue(all(r.status is StepStatus.SKIPPED for r in results[1:]))


if __name__ == "__main__":
    unittest.main()
