"""入群 / 离群通知与离群补偿提议。

补偿这里最容易写错的两件事：

- **只看本次授予过的角色。** 被本次准入撤销过的角色一个都不恢复——恢复它不是
  补偿，是越权复权。
- **按"宣告"而不是"实测差量"判共享。** 别的准入宣告需要它，就不自动撤。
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

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-leave-", dir="D:/.cache")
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
        patch.object(nonebot, "on_notice", lambda **kwargs: FakeMatcherGroup()), \
        patch.object(nonebot, "on_request", lambda **kwargs: FakeMatcherGroup()):
    plugin = _pkg_ctx.load_stubbed("plugins/group_admission.py", {
        f"{_pkg_ctx.PKG}.services.audit": _audit.module(),
        "nonebot_plugin_localstore": _localstore,
    })

CompensationStatus = types.CompensationStatus
AdmissionState = types.AdmissionState
LinkKind = types.LinkKind
GroupConfig = config_module.GroupConfig
AdmissionRecord = store_module.AdmissionRecord

QQ_GROUP, QQ_USER = "200", "100"
GROUP, USER_A = "grp_g", "usr_a"
ROLE_A, ROLE_B = "grol_a", "grol_b"


def make_config(**overrides):
    values = {"qq_group_id": QQ_GROUP, "admission_enabled": True,
              "default_vrc_group": GROUP}
    values.update(overrides)
    return GroupConfig(**values)


def admission(admission_id="adm-1", *, qq_group=QQ_GROUP, state=AdmissionState.ACTIVE,
              granted=(), needed=(), created_at=1.0):
    return AdmissionRecord(
        admission_id=admission_id, qq_group_id=qq_group, qq_user=QQ_USER,
        vrc_group_id=GROUP, vrc_user_id=USER_A, state=state,
        link=LinkKind.CONFIRMED, created_at=created_at, entry_path="auto",
        granted_roles=[dict(item) for item in granted], needed_roles=list(needed))


class FakeBot:
    self_id = "12345"

    def __init__(self):
        self.sent = []

    async def send_group_msg(self, group_id, message):
        self.sent.append((group_id, message))


class FakeBindings:
    def __init__(self, record=None):
        self.record = record
        self.revoked = []

    def get_by_qq(self, qq_user):
        return self.record

    def revoke(self, qq_user, *, reason, at=None):
        if self.record is None or not self.record.is_active:
            return False
        self.record.is_active = False
        self.record.revoked_reason = reason
        self.revoked.append((qq_user, reason))
        return True


class FakeConfigStore:
    def __init__(self, config):
        self.config = config

    def get(self, qq_group_id):
        return self.config


class FakeCore:
    def system_source(self, trigger, correlation_id, bot, event):
        return SimpleNamespace(trigger=trigger, correlation_id=correlation_id)


def binding(verified_at=5.0):
    return SimpleNamespace(vrc_user_id=USER_A, is_active=True, verified_at=verified_at,
                           status="active", bound_at=1.0, revoked_reason=None)


def increase_event(sub_type="add", time=20, operator_id=None):
    return SimpleNamespace(group_id=int(QQ_GROUP), user_id=int(QQ_USER), time=time,
                           sub_type=sub_type, operator_id=operator_id)


def decrease_event(sub_type="leave", time=30):
    return SimpleNamespace(group_id=int(QQ_GROUP), user_id=int(QQ_USER), time=time,
                           sub_type=sub_type, operator_id=None)


class CompensationPlanTests(unittest.TestCase):
    """纯判定：这个角色现在该不该存在。"""

    def plan(self, granted, *, current, shared=lambda role_id: False):
        return exec_module.plan_compensation(
            admission(granted=granted), current_roles=current, shared=shared)

    def test_only_roles_this_admission_granted_are_considered(self):
        proposals = self.plan(
            [{"role_id": ROLE_A, "op": "add"},
             {"role_id": ROLE_B, "op": "remove"}],
            current=frozenset({ROLE_A, ROLE_B}))
        self.assertEqual([item.role_id for item in proposals], [ROLE_A])

    def test_unreadable_current_roles_is_unknown_not_absent(self):
        """拿"读不到"当"已经不在"会让我们跳过本该处理的角色。"""
        proposals = self.plan([{"role_id": ROLE_A, "op": "add"}], current=None)
        self.assertIs(proposals[0].status, CompensationStatus.OUTCOME_UNKNOWN)

    def test_role_already_gone_needs_no_action(self):
        proposals = self.plan([{"role_id": ROLE_A, "op": "add"}], current=frozenset({ROLE_B}))
        self.assertIs(proposals[0].status, CompensationStatus.ALREADY_ABSENT)

    def test_role_still_needed_elsewhere_needs_review(self):
        proposals = self.plan([{"role_id": ROLE_A, "op": "add"}],
                              current=frozenset({ROLE_A}),
                              shared=lambda role_id: True)
        self.assertIs(proposals[0].status, CompensationStatus.NEEDS_REVIEW)

    def test_role_only_this_admission_needs_is_proposed(self):
        proposals = self.plan([{"role_id": ROLE_A, "op": "add"}],
                              current=frozenset({ROLE_A}))
        self.assertIs(proposals[0].status, CompensationStatus.PROPOSED)


class JoinTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.config = make_config()
        self.bot = FakeBot()
        self.bindings = FakeBindings(binding())

    async def join(self, event=None, *, config=None):
        return await plugin.process_join(
            self.bot, event or increase_event(), store=self.store,
            config_store=FakeConfigStore(config or self.config),
            bindings=self.bindings, clock=lambda: 25.0)

    def records(self):
        return list(self.store._admissions.values())

    def sent_text(self):
        return "\n".join(str(item[1]) for item in self.bot.sent)

    def put_pending(self, flag="f9"):
        self.store.insert_pending(store_module.PendingRequest(
            flag=flag, sub_type="add", qq_group_id=QQ_GROUP, qq_user=QQ_USER,
            comment_raw=USER_A, parsed=parse.Parsed(types.ParseKind.OK, USER_A, "bare"),
            received_at=1.0, review_channel=[QQ_GROUP], state=types.PendingState.PENDING))

    async def test_plain_join_is_recorded_without_a_channel(self):
        self.assertTrue(await self.join())
        record = self.records()[0]
        self.assertIs(record.state, AdmissionState.ACTIVE)
        self.assertEqual(record.joined_at, 20.0)
        self.assertEqual(record.vrc_user_id, USER_A)
        # 入群通知不告诉我们这条是老成员还是漏收，不猜成 auto。
        self.assertEqual(record.entry_path, "unknown")
        self.assertEqual(self.bot.sent, [])

    async def test_out_of_band_approval_is_reported_to_the_review_channel(self):
        """群管理员未必都是工作人员：外部合作方点一下同意，我们既没判证据也没给角色。"""
        self.put_pending()
        await self.join(increase_event(sub_type="approve", operator_id=777))
        text = self.sent_text()
        self.assertIn("绕过", text)
        self.assertIn("777", text)                    # 处理人
        self.assertIn("一步都没有执行", text)          # 状态
        self.assertIn("#grole", text)                 # 能怎么补
        self.assertEqual(self.store.get_pending("f9").disposition, "manual_client")

    async def test_our_own_approval_is_not_reported_as_a_bypass(self):
        self.put_pending()
        self.store.claim_pending("f9", "t1")
        await store_module.apply_transition(
            "approval_ack", bot_id="1", qq_group_id=QQ_GROUP, qq_user=QQ_USER,
            flag="f9", payload={"token": "t1", "vrc_group_id": GROUP}, store=self.store,
            now=2.0)
        await self.join(increase_event(sub_type="approve", operator_id=777))
        self.assertEqual(self.bot.sent, [])

    async def test_approval_without_any_matching_request_is_reported(self):
        await self.join(increase_event(sub_type="approve", operator_id=777))
        self.assertIn("没匹配到任何申请", self.sent_text())

    async def test_invite_join_is_flagged(self):
        """邀请路径的入群不是我们判断过的，值得让人看见。"""
        await self.join(increase_event(sub_type="invite"))
        self.assertEqual(self.records()[0].entry_path, "invite")
        self.assertIn("邀请", str(self.bot.sent[0][1]))

    async def test_groups_without_admission_do_not_accumulate_records(self):
        self.config = make_config(admission_enabled=False)
        self.assertFalse(await self.join())
        self.assertEqual(self.records(), [])

    async def test_an_awaiting_record_still_converges_after_admission_is_turned_off(self):
        self.store.put_admission(admission(state=AdmissionState.AWAITING_JOIN))
        self.config = make_config(admission_enabled=False)
        self.assertTrue(await self.join())
        self.assertIs(self.records()[0].state, AdmissionState.ACTIVE)

    async def test_duplicate_notice_does_not_create_a_second_record(self):
        await self.join()
        await self.join()
        self.assertEqual(len(self.records()), 1)


class LeaveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.config = make_config()
        self.bot = FakeBot()
        self.bindings = FakeBindings(binding())
        self.member = SimpleNamespace(roleIds=[ROLE_A])
        self.member_error = None
        patcher = patch.object(plugin, "audit_admission", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def leave(self, event=None, *, config=None):
        async def read_member(source, vrc_group_id, vrc_user_id):
            return self.member, self.member_error
        return await plugin.process_leave(
            self.bot, event or decrease_event(), store=self.store,
            config_store=FakeConfigStore(config or self.config), bindings=self.bindings,
            core=FakeCore(), read_member=read_member, clock=lambda: 35.0)

    def sent_text(self):
        return "\n".join(str(item[1]) for item in self.bot.sent)

    async def test_leave_without_a_record_does_nothing(self):
        self.assertEqual(await self.leave(), [])
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(self.bindings.revoked, [])

    async def test_leave_revokes_the_record_and_the_last_binding(self):
        self.store.put_admission(admission(granted=[{"role_id": ROLE_A, "op": "add"}]))
        proposals = await self.leave()
        record = self.store.get_admission("adm-1")
        self.assertIs(record.state, AdmissionState.REVOKED)
        self.assertEqual(record.end_reason, "leave")
        self.assertEqual([item.status for item in proposals],
                         [CompensationStatus.PROPOSED])
        self.assertEqual(len(self.bindings.revoked), 1)
        self.assertIn("离开 QQ 群", self.bindings.revoked[0][1])

    async def test_another_group_still_active_keeps_the_binding(self):
        """四个群绑同一个 VRChat 组时，退掉其中一个不等于全局解绑。"""
        self.store.put_admission(admission("adm-1", qq_group=QQ_GROUP,
                                           granted=[{"role_id": ROLE_A, "op": "add"}]))
        self.store.put_admission(admission("adm-other", qq_group="201", created_at=2.0))
        await self.leave()
        self.assertEqual(self.bindings.revoked, [])
        self.assertTrue(self.bindings.record.is_active)

    async def test_compensation_proposal_is_pushed_with_the_boundary(self):
        self.store.put_admission(admission(granted=[{"role_id": ROLE_A, "op": "add"}]))
        await self.leave()
        text = self.sent_text()
        self.assertIn(ROLE_A, text)
        self.assertIn("一律不恢复", text)
        self.assertIn("不自动执行", text)

    async def test_nothing_is_pushed_when_every_role_is_already_gone(self):
        self.store.put_admission(admission(granted=[{"role_id": ROLE_A, "op": "add"}]))
        self.member = SimpleNamespace(roleIds=[])
        await self.leave()
        self.assertEqual(self.bot.sent, [])

    async def test_role_shared_with_another_admission_needs_review(self):
        self.store.put_admission(admission("adm-1", granted=[{"role_id": ROLE_A, "op": "add"}]))
        # 另一条准入宣告需要同一个角色，但它自己没执行过 role_add。
        self.store.put_admission(admission("adm-b", qq_group="201", created_at=2.0,
                                          granted=[], needed=[ROLE_A]))
        proposals = await self.leave()
        self.assertIs(proposals[0].status, CompensationStatus.NEEDS_REVIEW)
        self.assertIn("needs_review", self.sent_text())

    async def test_unreadable_roles_are_reported_as_unknown(self):
        self.store.put_admission(admission(granted=[{"role_id": ROLE_A, "op": "add"}]))
        self.member, self.member_error = None, "network_error"
        proposals = await self.leave()
        self.assertIs(proposals[0].status, CompensationStatus.OUTCOME_UNKNOWN)

    async def test_removed_roles_are_never_proposed_for_restore(self):
        """恢复一个当初被人为撤掉的角色不是补偿，是越权复权。"""
        self.store.put_admission(admission(granted=[{"role_id": ROLE_B, "op": "remove"},
                                                    {"role_id": ROLE_A, "op": "add"}]))
        proposals = await self.leave()
        self.assertEqual([item.role_id for item in proposals], [ROLE_A])
        self.assertNotIn(ROLE_B, self.sent_text())


class SweepTests(unittest.IsolatedAsyncioTestCase):
    """拒绝在 OneBot 侧没有事件：唯一留下的痕迹就是申请一直停在 pending。"""

    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.config = make_config(review_channel=["888"])
        self.bot = FakeBot()
        patcher = patch.object(plugin, "audit_admission", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def put_pending(self, flag="stale", received_at=1.0):
        self.store.insert_pending(store_module.PendingRequest(
            flag=flag, sub_type="add", qq_group_id=QQ_GROUP, qq_user=QQ_USER,
            comment_raw="我不知道",
            parsed=parse.Parsed(types.ParseKind.MISSING, None, ""),
            received_at=received_at, review_channel=[QQ_GROUP],
            state=types.PendingState.PENDING))

    async def sweep(self, *, ttl=100, now=1000.0, bot="hold"):
        return await plugin.admission_sweep(
            store=self.store, config_store=FakeConfigStore(self.config),
            bot=self.bot if bot == "hold" else bot, ttl=ttl, clock=lambda: now)

    def sent_text(self):
        return "\n".join(str(item[1]) for item in self.bot.sent)

    async def test_stale_request_is_expired_and_reported(self):
        self.put_pending()
        self.assertEqual(await self.sweep(), ["stale"])
        self.assertIs(self.store.get_pending("stale").state, types.PendingState.EXPIRED)
        text = self.sent_text()
        self.assertIn("没有结论", text)
        self.assertIn("stale", text)
        self.assertIn("拒绝", text)                 # 说明可能是被拒了
        self.assertIn("也可能一直没人处理", text)     # 不假装能分辨
        self.assertIn("#gjoinpass 不会再处理它", text)
        # 走 review_channel，不是来源群。
        self.assertEqual([item[0] for item in self.bot.sent], [888])

    async def test_fresh_request_is_left_alone(self):
        self.put_pending(received_at=990.0)
        self.assertEqual(await self.sweep(), [])
        self.assertEqual(self.bot.sent, [])

    async def test_no_online_bot_still_expires_the_record(self):
        """没有在线 bot 时记录照样要正确，否则下次扫描会重复推送。"""
        self.put_pending()
        with patch.object(plugin, "_default_bot", lambda: None):
            flipped = await self.sweep(bot=None)
        self.assertEqual(flipped, ["stale"])
        self.assertIs(self.store.get_pending("stale").state, types.PendingState.EXPIRED)
        self.assertEqual(self.bot.sent, [])


if __name__ == "__main__":
    unittest.main()
