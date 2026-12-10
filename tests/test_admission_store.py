"""两张表的落盘与状态机边界。

重点全是"把这些方法合成一个会出什么事"：

- 收件不能覆盖执行中的认领（`insert_pending` 与 `update_claimed` 分开）
- 已 approved 的申请永不被新申请覆盖，否则「旧申请已获批、入群通知在途」时
  新申请一到，回填就关联到错误的申请
- 过期只动未认领的
- 读坏了要炸，不许当空的从零攒
- 补偿按 `needed_roles` 判共享，不按 `granted_roles`
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

import pkg_ctx as _pkg_ctx

types = _pkg_ctx.load("services/admission_types.py")
parse = _pkg_ctx.load("services/admission_parse.py")

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-store-", dir="D:/.cache")
_localstore = ModuleType("nonebot_plugin_localstore")
_localstore.get_data_dir = lambda name: Path(_directory.name)
store_module = _pkg_ctx.load_stubbed("services/admission_store.py",
                                     {"nonebot_plugin_localstore": _localstore})

PendingState = types.PendingState
AdmissionState = types.AdmissionState
LinkKind = types.LinkKind
ParseKind = types.ParseKind
PendingRequest = store_module.PendingRequest
AdmissionRecord = store_module.AdmissionRecord


def pending(flag, *, qq_user="100", qq_group="200", received_at=1.0,
            state=PendingState.PENDING, vrc_user_id="usr_a"):
    return PendingRequest(
        flag=flag, sub_type="add", qq_group_id=qq_group, qq_user=qq_user,
        comment_raw=vrc_user_id,
        parsed=parse.Parsed(ParseKind.OK, vrc_user_id, "bare"),
        received_at=received_at, review_channel=[qq_group], state=state)


def admission(admission_id, *, qq_user="100", qq_group="200", vrc_group="grp_g",
              vrc_user="usr_a", state=AdmissionState.ACTIVE, link=LinkKind.CONFIRMED,
              created_at=1.0, entry_path="auto", needed=(), granted=()):
    return AdmissionRecord(
        admission_id=admission_id, qq_group_id=qq_group, qq_user=qq_user,
        vrc_group_id=vrc_group, vrc_user_id=vrc_user, state=state, link=link,
        created_at=created_at, entry_path=entry_path,
        needed_roles=list(needed), granted_roles=[dict(i) for i in granted])


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        # 每次用例从空文件开始，绝不带着上一条用例的记录跑。
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()


class PendingIntakeTests(StoreTestCase):
    def test_redelivery_of_the_same_flag_is_ignored(self):
        self.assertTrue(self.store.insert_pending(pending("flag-1")))
        self.assertFalse(self.store.insert_pending(pending("flag-1")))
        self.assertEqual(self.store.get_pending("flag-1").state, PendingState.PENDING)

    def test_new_request_supersedes_an_unclaimed_pending(self):
        self.store.insert_pending(pending("old", received_at=1.0))
        self.store.insert_pending(pending("new", received_at=2.0))
        old = self.store.get_pending("old")
        self.assertIs(old.state, PendingState.SUPERSEDED)
        # 被覆盖的那条，我们从未看到它的结果——这是记录下来的事实。
        self.assertEqual(old.observation, "unknown")

    def test_new_request_never_touches_an_approved_record(self):
        """旧申请已获批、入群通知在途时，新申请不能把它标掉。"""
        self.store.insert_pending(pending("old", received_at=1.0))
        self.assertTrue(self.store.claim_pending("old", "t1"))
        self.assertTrue(self.store.update_claimed("old", "t1", state=PendingState.APPROVED))
        self.store.insert_pending(pending("new", received_at=2.0))
        self.assertIs(self.store.get_pending("old").state, PendingState.APPROVED)

    def test_new_request_never_touches_a_claimed_record(self):
        """执行中的申请被覆盖，执行路径就会关联到别人的回包。"""
        self.store.insert_pending(pending("old", received_at=1.0))
        self.assertTrue(self.store.claim_pending("old", "t1"))
        self.store.insert_pending(pending("new", received_at=2.0))
        self.assertIs(self.store.get_pending("old").state, PendingState.PENDING)
        self.assertEqual(self.store.get_pending("old").claim["token"], "t1")

    def test_requests_from_another_person_do_not_supersede(self):
        self.store.insert_pending(pending("first", qq_user="100"))
        self.store.insert_pending(pending("second", qq_user="101"))
        self.assertIs(self.store.get_pending("first").state, PendingState.PENDING)


class ClaimTests(StoreTestCase):
    def test_claim_is_compare_and_swap(self):
        self.store.insert_pending(pending("flag-1"))
        self.assertTrue(self.store.claim_pending("flag-1", "t1", claimed_by="auto"))
        # 第二次认领必须失败：两个入口处理同一条申请就是灾难的开头。
        self.assertFalse(self.store.claim_pending("flag-1", "t2"))
        self.assertEqual(self.store.get_pending("flag-1").claim["token"], "t1")
        self.assertEqual(self.store.get_pending("flag-1").claim["claimed_by"], "auto")

    def test_claim_refuses_terminal_records(self):
        self.store.insert_pending(pending("flag-1", state=PendingState.EXPIRED))
        self.assertFalse(self.store.claim_pending("flag-1", "t1"))
        self.assertIsNone(self.store.get_pending("flag-1").claim)

    def test_update_requires_the_matching_token(self):
        self.store.insert_pending(pending("flag-1"))
        self.assertTrue(self.store.claim_pending("flag-1", "t1"))
        self.assertFalse(self.store.update_claimed("flag-1", "t2", state=PendingState.APPROVED))
        self.assertIs(self.store.get_pending("flag-1").state, PendingState.PENDING)
        self.assertTrue(self.store.update_claimed("flag-1", "t1", state=PendingState.APPROVED))
        self.assertIs(self.store.get_pending("flag-1").state, PendingState.APPROVED)

    def test_update_rejects_unknown_field_names(self):
        """字段名写错要当场报错，而不是"什么都没改"却返回 True。"""
        self.store.insert_pending(pending("flag-1"))
        self.store.claim_pending("flag-1", "t1")
        with self.assertRaises(ValueError):
            self.store.update_claimed("flag-1", "t1", apruved_at=1.0)


class ExpiryTests(StoreTestCase):
    def test_only_unclaimed_pending_requests_expire(self):
        # 每条用不同的申请人才不会互相 supersede——本用例要验的是过期，不是覆盖。
        self.store.insert_pending(pending("old-free", qq_user="100", received_at=0.0))
        self.store.insert_pending(pending("old-claimed", qq_user="101", received_at=0.0))
        self.store.insert_pending(pending("fresh", qq_user="102", received_at=1000.0))
        self.store.claim_pending("old-claimed", "t1")
        flipped = self.store.expire_pending(older_than=100.0, now=1000.0)
        self.assertEqual(flipped, ["old-free"])
        expired = self.store.get_pending("old-free")
        self.assertIs(expired.state, PendingState.EXPIRED)
        # "我们没看到处置结果"，不是"管理员拒绝了"。
        self.assertEqual(expired.observation, "no_observation")
        # 执行中的那条不能被标掉，否则执行路径丢掉自己的记录。
        self.assertIs(self.store.get_pending("old-claimed").state, PendingState.PENDING)
        self.assertIs(self.store.get_pending("fresh").state, PendingState.PENDING)


class PersistenceTests(StoreTestCase):
    def test_both_tables_survive_one_atomic_write(self):
        self.store.insert_pending(pending("flag-1"))
        self.store.put_admission(admission("adm-1", needed=["grol_a"],
                                           granted=[{"role_id": "grol_a", "op": "add"}]))
        reloaded = store_module.AdmissionStore()
        self.assertIs(reloaded.get_pending("flag-1").state, PendingState.PENDING)
        record = reloaded.get_admission("adm-1")
        self.assertIs(record.state, AdmissionState.ACTIVE)
        self.assertIs(record.link, LinkKind.CONFIRMED)
        self.assertEqual(record.needed_roles, ["grol_a"])
        self.assertEqual(record.granted_roles, [{"role_id": "grol_a", "op": "add"}])

    def test_enums_and_parsed_result_round_trip(self):
        self.store.insert_pending(pending("flag-1", vrc_user_id="usr_z"))
        reloaded = store_module.AdmissionStore().get_pending("flag-1")
        self.assertIs(reloaded.parsed.kind, ParseKind.OK)
        self.assertEqual(reloaded.parsed.vrc_user_id, "usr_z")
        self.assertEqual(reloaded.parsed.source_kind, "bare")
        self.assertIs(reloaded.state, PendingState.PENDING)

    def test_unreadable_file_refuses_to_load_and_is_left_alone(self):
        """两张表是"谁以什么身份进过这个群"的唯一副本，读坏了不许当空的从零攒。"""
        path = self.store._file
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            store_module.AdmissionStore()
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_structurally_wrong_records_are_refused(self):
        for payload in ({"pending": {"f": {"flag": "f"}}},
                        {"pending": {"f": {"flag": "f", "state": "someimes"}}},
                        {"admissions": {"a": {"admission_id": "a", "entry_path": "Auto"}}},
                        {"pending": []}):
            with self.subTest(payload=payload):
                self.store._file.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    store_module.AdmissionStore()


class LookupTests(StoreTestCase):
    def test_find_returns_the_most_recent_record(self):
        self.store.put_admission(admission("adm-old", created_at=1.0))
        self.store.put_admission(admission("adm-new", created_at=2.0))
        self.assertEqual(self.store.find_admission("200", "100").admission_id, "adm-new")
        self.assertIsNone(self.store.find_admission("999", "100"))

    def test_find_can_filter_by_state(self):
        self.store.put_admission(admission("adm-1", state=AdmissionState.REVOKED, created_at=1.0))
        self.store.put_admission(admission("adm-2", state=AdmissionState.ACTIVE, created_at=2.0))
        active = self.store.find_admission(
            "200", "100", state={AdmissionState.ACTIVE, AdmissionState.AWAITING_JOIN})
        self.assertEqual(active.admission_id, "adm-2")
        single = self.store.find_admission("200", "100", state=AdmissionState.REVOKED)
        self.assertEqual(single.admission_id, "adm-1")

    def test_active_admissions_span_every_group(self):
        """退掉其中一个 QQ 群不等于全局解绑：别的群还 active。"""
        self.store.put_admission(admission("adm-a", qq_group="200", created_at=1.0))
        self.store.put_admission(admission("adm-b", qq_group="201", created_at=2.0))
        self.store.put_admission(admission("adm-c", qq_group="202",
                                           state=AdmissionState.REVOKED, created_at=3.0))
        others = self.store.active_admissions("100")
        self.assertEqual([r.admission_id for r in others], ["adm-a", "adm-b"])
        self.assertEqual(self.store.active_admissions("999"), [])

    def test_compensation_shares_by_needed_roles_not_granted(self):
        """A 授予了 R，B 沿用 R 却从未写过它——按 granted 判就会把 B 还在用的撤掉。"""
        self.store.put_admission(admission(
            "adm-a", qq_user="100", created_at=1.0,
            needed=["grol_r"], granted=[{"role_id": "grol_r", "op": "add"}]))
        self.store.put_admission(admission(
            "adm-b", qq_user="101", created_at=2.0, needed=["grol_r"], granted=[]))
        self.store.put_admission(admission(
            "adm-c", qq_user="102", created_at=3.0, needed=[], granted=[]))
        self.store.put_admission(admission(
            "adm-d", qq_user="103", created_at=4.0, needed=["grol_r"],
            state=AdmissionState.REVOKED))
        self.store.put_admission(admission(
            "adm-e", qq_user="104", vrc_group="grp_other", created_at=5.0,
            needed=["grol_r"]))
        found = self.store.admissions_needing("grp_g", "usr_a", "grol_r")
        self.assertEqual([r.admission_id for r in found], ["adm-a", "adm-b"])


if __name__ == "__main__":
    unittest.main()
