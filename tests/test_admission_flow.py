"""唯一的状态转换入口：四个事件源以任意顺序到达都能收敛。

这里钉的是设计里那几条"顺序反了就关联错"的判据：

- 重复的入群通知只能有一条记录
- 入群通知先到、批准回包后到时，不再建第二条，改为联上
- 没有认领凭据就不许改申请状态（那是执行路径的活）
- 没有记录就不伪造一条"退群"
- 一次转换只写一次盘
"""

import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pkg_ctx as _pkg_ctx

types = _pkg_ctx.load("services/admission_types.py")
parse = _pkg_ctx.load("services/admission_parse.py")

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-flow-", dir="D:/.cache")
_localstore = ModuleType("nonebot_plugin_localstore")
_localstore.get_data_dir = lambda name: Path(_directory.name)
store_module = _pkg_ctx.load_stubbed("services/admission_store.py",
                                     {"nonebot_plugin_localstore": _localstore})

PendingState = types.PendingState
AdmissionState = types.AdmissionState
LinkKind = types.LinkKind
ParseKind = types.ParseKind
PendingRequest = store_module.PendingRequest
apply_transition = store_module.apply_transition

BOT, QQ_GROUP, QQ_USER = "1", "200", "100"


def pending(flag, *, received_at=1.0, vrc_user_id="usr_a"):
    return PendingRequest(
        flag=flag, sub_type="add", qq_group_id=QQ_GROUP, qq_user=QQ_USER,
        comment_raw=vrc_user_id, parsed=parse.Parsed(ParseKind.OK, vrc_user_id, "bare"),
        received_at=received_at, review_channel=[QQ_GROUP],
        state=PendingState.PENDING)


class FlowTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.addCleanup(setattr, self.store, "_batchDepth", 0)

    async def step(self, kind, *, qq_user=QQ_USER, flag=None, payload=None, now=10.0, window=600):
        return await apply_transition(kind, bot_id=BOT, qq_group_id=QQ_GROUP, qq_user=qq_user,
                                      flag=flag, payload=payload, store=self.store,
                                      now=now, window=window)

    def records(self, qq_user=QQ_USER):
        return [record for record in self.store._admissions.values()
                if record.qq_user == qq_user]


class IntakeTests(FlowTestCase):
    async def test_redelivery_is_ignored(self):
        self.assertTrue(await self.step("request_received", payload=pending("f1")))
        self.assertFalse(await self.step("request_received", payload=pending("f1")))

    async def test_new_request_supersedes_an_unclaimed_one(self):
        await self.step("request_received", payload=pending("old", received_at=1.0))
        await self.step("request_received", payload=pending("new", received_at=2.0))
        old = self.store.get_pending("old")
        self.assertIs(old.state, PendingState.SUPERSEDED)
        self.assertEqual(old.observation, "unknown")

    async def test_record_must_match_the_transition_subject(self):
        from dataclasses import replace
        wrong = replace(pending("f1"), qq_user="999")
        with self.assertRaises(ValueError):
            await self.step("request_received", payload=wrong)


class ApprovalTests(FlowTestCase):
    async def test_ack_without_a_claim_changes_nothing(self):
        """没有认领凭据就不该改申请状态——那是执行路径的活。"""
        await self.step("request_received", payload=pending("f1"))
        self.assertFalse(await self.step("approval_ack", flag="f1",
                                         payload={"token": "t1", "vrc_group_id": "grp_g"}))
        self.assertIs(self.store.get_pending("f1").state, PendingState.PENDING)
        self.assertEqual(self.records(), [])

    async def test_ack_approves_the_request_and_opens_an_awaiting_join_record(self):
        await self.step("request_received", payload=pending("f1"))
        self.store.claim_pending("f1", "t1")
        self.assertTrue(await self.step("approval_ack", flag="f1",
                                        payload={"token": "t1", "vrc_group_id": "grp_g"}))
        request = self.store.get_pending("f1")
        self.assertIs(request.state, PendingState.APPROVED)
        self.assertEqual(request.approved_at, 10.0)
        record = self.records()[0]
        # 已批准但还没看到入群，是第三种客观事实，不能压成 active。
        self.assertIs(record.state, AdmissionState.AWAITING_JOIN)
        self.assertIs(record.link, LinkKind.CONFIRMED)
        self.assertEqual(record.linked_flag, "f1")
        self.assertEqual(record.vrc_user_id, "usr_a")

    async def test_ack_links_an_earlier_join_instead_of_creating_a_second_record(self):
        """入群通知先到、批准回包后到：那是同一次入群，不能再建一条。

        这确实是会发生的：bot 在入群那一刻没收到申请（离线、重投），事后才补收
        进来。此时已有记录是 `active/unknown`，回包到达后应当联上它，而不是给
        同一次入群建第二条记录。
        """
        await self.step("join_observed", payload={"joined_at": 5.0, "vrc_user_id": "usr_a"},
                        now=5.0)
        self.assertEqual(len(self.records()), 1)
        self.assertIs(self.records()[0].link, LinkKind.UNKNOWN)

        await self.step("request_received", payload=pending("f1", received_at=1.0))
        self.store.claim_pending("f1", "t1")
        self.assertTrue(await self.step("approval_ack", flag="f1",
                                        payload={"token": "t1", "vrc_group_id": "grp_g"}))
        self.assertEqual(len(self.records()), 1)
        self.assertIs(self.records()[0].link, LinkKind.CONFIRMED)
        self.assertEqual(self.records()[0].linked_flag, "f1")

    async def test_second_ack_for_the_same_request_is_refused(self):
        await self.step("request_received", payload=pending("f1"))
        self.store.claim_pending("f1", "t1")
        await self.step("approval_ack", flag="f1", payload={"token": "t1"})
        self.assertFalse(await self.step("approval_ack", flag="f1", payload={"token": "t1"}))
        self.assertEqual(len(self.records()), 1)


class JoinTests(FlowTestCase):
    async def test_duplicate_notice_does_not_create_a_second_record(self):
        await self.step("join_observed", payload={"joined_at": 2.0, "vrc_user_id": "usr_a"},
                        now=2.0)
        await self.step("join_observed", payload={"joined_at": 2.0, "vrc_user_id": "usr_a"},
                        now=3.0)
        self.assertEqual(len(self.records()), 1)

    async def test_notice_promotes_the_awaiting_record(self):
        await self.step("request_received", payload=pending("f1", received_at=1.0))
        self.store.claim_pending("f1", "t1")
        await self.step("approval_ack", flag="f1", payload={"token": "t1", "vrc_group_id": "grp_g"})
        await self.step("join_observed", payload={"joined_at": 3.0, "operator_id": "999"},
                        now=3.0)
        record = self.records()[0]
        self.assertIs(record.state, AdmissionState.ACTIVE)
        self.assertEqual(record.joined_at, 3.0)
        self.assertEqual(record.operator_id, "999")
        self.assertEqual(len(self.records()), 1)

    async def test_notice_backfills_a_pending_request_as_manual_client(self):
        """人在客户端点的同意没有回包；入群通知就是那个结果。"""
        await self.step("request_received", payload=pending("f1", received_at=1.0))
        await self.step("join_observed", payload={"joined_at": 2.0, "vrc_user_id": "usr_a"},
                        now=2.0)
        request = self.store.get_pending("f1")
        self.assertIs(request.state, PendingState.APPROVED)
        self.assertEqual(request.disposition, "manual_client")
        self.assertIs(self.records()[0].link, LinkKind.CONFIRMED)
        self.assertEqual(self.records()[0].linked_flag, "f1")

    async def test_acknowledged_request_is_not_backfilled_again(self):
        """已认领/已批准的申请不能被入群通知再改一遍。"""
        await self.step("request_received", payload=pending("f1", received_at=1.0))
        self.store.claim_pending("f1", "t1")
        await self.step("approval_ack", flag="f1", payload={"token": "t1", "vrc_group_id": "grp_g"})
        await self.step("join_observed", payload={"joined_at": 2.0}, now=2.0)
        self.assertEqual(self.store.get_pending("f1").disposition, "auto")

    async def test_stale_request_outside_the_window_is_not_linked(self):
        """关联错比不关联更糟。"""
        await self.step("request_received", payload=pending("f1", received_at=1.0))
        await self.step("join_observed", payload={"joined_at": 5000.0}, now=5000.0, window=600)
        record = self.records()[0]
        self.assertIs(record.link, LinkKind.UNKNOWN)
        self.assertIsNone(record.linked_flag)
        # 窗口外的申请不因这次入群被回填。
        self.assertIs(self.store.get_pending("f1").state, PendingState.PENDING)

    async def test_claimed_request_is_never_linked_by_a_join_notice(self):
        """已认领的申请不参与关联，否则会多建一条记录并让绑定永不失效。

        入群通知可以抢在 `set_group_add_request` 与 `approval_ack` 之间到达。
        那时申请已被认领——如果它参与关联，join 会建一条 `CONFIRMED` 记录，
        随后 ack 因为 link 不是 `UNKNOWN` 再建第二条。后建的那条成为最新，
        离群时只失效它，先建的 `ACTIVE` 永远留存，于是「这人还在别的准入里」。
        """
        await self.step("request_received", payload=pending("f1", received_at=1.0))
        self.store.claim_pending("f1", "t1")
        await self.step("join_observed", payload={"joined_at": 2.0, "vrc_user_id": "usr_a"},
                        now=2.0)
        self.assertEqual(len(self.records()), 1)
        self.assertIs(self.records()[0].link, LinkKind.UNKNOWN)
        self.assertIs(self.store.get_pending("f1").state, PendingState.PENDING)

        self.assertTrue(await self.step("approval_ack", flag="f1",
                                        payload={"token": "t1", "vrc_group_id": "grp_g"}))
        self.assertEqual(len(self.records()), 1)
        self.assertIs(self.records()[0].link, LinkKind.CONFIRMED)
        self.assertEqual(self.records()[0].linked_flag, "f1")

    async def test_rejoin_after_leave_creates_a_new_admission(self):
        """同一人二次进群是新的 admission，差量完全不同。"""
        await self.step("join_observed", payload={"joined_at": 2.0}, now=2.0)
        await self.step("leave_observed", payload={"left_at": 5.0}, now=5.0)
        self.assertEqual(len(self.records()), 1)
        self.assertIs(self.records()[0].state, AdmissionState.REVOKED)
        await self.step("join_observed", payload={"joined_at": 9.0}, now=9.0)
        self.assertEqual(len(self.records()), 2)
        current = [record for record in self.records()
                   if record.state is AdmissionState.ACTIVE]
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0].joined_at, 9.0)


class LeaveTests(FlowTestCase):
    async def test_leave_revokes_the_record_with_a_reason(self):
        await self.step("join_observed", payload={"joined_at": 2.0}, now=2.0)
        self.assertTrue(await self.step("leave_observed",
                                        payload={"left_at": 7.0, "end_reason": "kick"}, now=7.0))
        record = self.records()[0]
        self.assertIs(record.state, AdmissionState.REVOKED)
        self.assertEqual(record.revoked_at, 7.0)
        self.assertEqual(record.end_reason, "kick")

    async def test_leave_without_a_record_invents_nothing(self):
        self.assertFalse(await self.step("leave_observed", payload={"left_at": 7.0}, now=7.0))
        self.assertEqual(len(list(self.store._admissions.values())), 0)


class CommitTests(FlowTestCase):
    async def test_a_transition_that_touches_both_tables_writes_once(self):
        """两张表在同一个文件里，"一次提交"就是一替换。"""
        await self.step("request_received", payload=pending("f1"))
        self.store.claim_pending("f1", "t1")
        with patch.object(self.store, "_save", wraps=self.store._save) as save:
            self.assertTrue(await self.step("approval_ack", flag="f1",
                                            payload={"token": "t1", "vrc_group_id": "grp_g"}))
        self.assertEqual(save.call_count, 1)

    async def test_acknowledged_state_survives_a_reload(self):
        await self.step("request_received", payload=pending("f1"))
        self.store.claim_pending("f1", "t1")
        await self.step("approval_ack", flag="f1", payload={"token": "t1", "vrc_group_id": "grp_g"})
        reloaded = store_module.AdmissionStore()
        self.assertIs(reloaded.get_pending("f1").state, PendingState.APPROVED)
        record = list(reloaded._admissions.values())[0]
        self.assertIs(record.state, AdmissionState.AWAITING_JOIN)
        self.assertEqual(record.linked_flag, "f1")


if __name__ == "__main__":
    unittest.main()
