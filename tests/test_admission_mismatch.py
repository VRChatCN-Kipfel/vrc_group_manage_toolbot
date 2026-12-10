"""`#confirm` 通过的身份与准入记录里的身份不一致。

这条路径值得盯住，因为它把 B2 那条已知弱点变得更难看出来：有人用别人的 `usr_`
进了群，角色加在那个账号上，事后验证的是自己的真账号。验证成功看起来像"这人
通过了检查"，而系统同时握着两条互相矛盾的身份，之前没地方把她们并排看一眼。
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

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-mismatch-", dir="D:/.cache")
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


import nonebot                                                            # noqa: E402
with patch.object(nonebot, "on_command", lambda *a, **k: FakeMatcherGroup()), \
        patch.object(nonebot, "on_notice", lambda **k: FakeMatcherGroup()), \
        patch.object(nonebot, "on_request", lambda **k: FakeMatcherGroup()):
    plugin = _pkg_ctx.load_stubbed("plugins/group_admission.py", {
        f"{_pkg_ctx.PKG}.services.audit": AuditStub().module(),
        "nonebot_plugin_localstore": _localstore,
    })

AdmissionState = types.AdmissionState
LinkKind = types.LinkKind
GroupConfig = config_module.GroupConfig
AdmissionRecord = store_module.AdmissionRecord

QQ_GROUP, QQ_USER = "200", "100"
QQ_GROUP_B = "201"
GROUP, DECLARED, VERIFIED = "grp_g", "usr_declared", "usr_verified"


class FakeBot:
    self_id = "12345"

    def __init__(self):
        self.sent = []

    async def send_group_msg(self, group_id, message):
        self.sent.append((group_id, message))


class FakeConfigStore:
    def __init__(self, configs):
        self.configs = configs

    def get(self, qq_group_id):
        return self.configs[str(qq_group_id)]


def make_config(qq_group_id=QQ_GROUP, channel=()):
    return GroupConfig(qq_group_id=qq_group_id, admission_enabled=True,
                       default_vrc_group=GROUP, review_channel=list(channel))


def record(admission_id="adm-1", *, qq_group=QQ_GROUP, state=AdmissionState.ACTIVE,
           vrc_user_id=DECLARED, created_at=1.0):
    return AdmissionRecord(
        admission_id=admission_id, qq_group_id=qq_group, qq_user=QQ_USER,
        vrc_group_id=GROUP, vrc_user_id=vrc_user_id, state=state,
        link=LinkKind.CONFIRMED, created_at=created_at, entry_path="auto",
        linked_flag="f1")


class StoreQueryTests(unittest.TestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()

    def test_open_admissions_covers_both_live_states(self):
        self.store.put_admission(record("a-await", state=AdmissionState.AWAITING_JOIN))
        self.store.put_admission(record("a-active", state=AdmissionState.ACTIVE, created_at=2.0))
        self.store.put_admission(record("a-revoked", state=AdmissionState.REVOKED, created_at=3.0))
        self.assertEqual([item.admission_id for item in self.store.open_admissions(QQ_USER)],
                         ["a-await", "a-active"])

    def test_active_admissions_still_means_active_only(self):
        """重构之后这个语义不能走样：补保留策略时按它判"还有没有别的群"。"""
        self.store.put_admission(record("a-await", state=AdmissionState.AWAITING_JOIN))
        self.store.put_admission(record("a-active", state=AdmissionState.ACTIVE))
        self.assertEqual([item.admission_id for item in self.store.active_admissions(QQ_USER)],
                         ["a-active"])


class MismatchReportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.bot = FakeBot()
        patcher = patch.object(plugin, "audit_admission", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def report(self, verified=VERIFIED, *, configs=None, qq_user=QQ_USER):
        return await plugin.report_identity_mismatch(
            self.bot, qq_user=qq_user, vrc_user_id=verified, store=self.store,
            config_store=FakeConfigStore(configs or {QQ_GROUP: make_config()}))

    def sent_text(self):
        return "\n".join(str(item[1]) for item in self.bot.sent)

    async def test_matching_identity_reports_nothing(self):
        self.store.put_admission(record(vrc_user_id=VERIFIED))
        self.assertEqual(await self.report(), [])
        self.assertEqual(self.bot.sent, [])

    async def test_different_identity_is_reported_with_both_sides(self):
        self.store.put_admission(record())
        mismatched = await self.report()
        self.assertEqual(len(mismatched), 1)
        text = self.sent_text()
        self.assertIn(DECLARED, text)          # 准入时的身份
        self.assertIn(VERIFIED, text)          # 刚验证的身份
        self.assertIn("f1", text)              # 关联申请
        self.assertIn("不自动修正", text)       # 只报告，不猜

    async def test_record_without_identity_cannot_be_compared(self):
        self.store.put_admission(record(vrc_user_id=None))
        self.assertEqual(await self.report(), [])
        self.assertEqual(self.bot.sent, [])

    async def test_awaiting_join_record_is_also_checked(self):
        """已批准未入群的那条同样握着身份，同样该核对。"""
        self.store.put_admission(record(state=AdmissionState.AWAITING_JOIN))
        self.assertEqual(len(await self.report()), 1)
        self.assertIn("awaiting_join", self.sent_text())

    async def test_revoked_record_is_not_brought_up(self):
        self.store.put_admission(record(state=AdmissionState.REVOKED))
        self.assertEqual(await self.report(), [])
        self.assertEqual(self.bot.sent, [])

    async def test_each_group_only_hears_about_its_own_application(self):
        """不同 QQ 群的审核渠道不该看到别的群的申请人信息。"""
        self.store.put_admission(record("adm-a", qq_group=QQ_GROUP))
        self.store.put_admission(record("adm-b", qq_group=QQ_GROUP_B, created_at=2.0))
        configs = {QQ_GROUP: make_config(QQ_GROUP, channel=["888"]),
                   QQ_GROUP_B: make_config(QQ_GROUP_B, channel=["999"])}
        self.assertEqual(len(await self.report(configs=configs)), 2)
        self.assertEqual([item[0] for item in self.bot.sent], [888, 999])

    async def test_other_people_are_not_affected(self):
        self.store.put_admission(record())
        self.assertEqual(await self.report(qq_user="999"), [])


class ConfirmWiringTests(unittest.TestCase):
    """`#confirm` 必须真的调用这条检查。"""

    def setUp(self):
        self.source = (Path(__file__).resolve().parents[1]
                       / "plugins" / "user_bind.py").read_text(encoding="utf-8")

    def test_confirm_handler_reports_after_a_successful_verification(self):
        marker = "await _report_identity_mismatch(bot, qq_id, pending.vrc_user_id)"
        self.assertIn(marker, self.source)
        # 必须排在"写入绑定之后"，否则会拿旧记录比对。
        self.assertGreater(self.source.index(marker),
                           self.source.index("user_binding_store.set(pending)"))

    def test_reporting_failure_cannot_break_a_successful_binding(self):
        """绑定已经成立。报告失败不能让用户看到一条错误。"""
        self.assertIn("[Admission] 身份不一致检查失败", self.source)
        self.assertIn("except Exception as error:", self.source)


if __name__ == "__main__":
    unittest.main()
