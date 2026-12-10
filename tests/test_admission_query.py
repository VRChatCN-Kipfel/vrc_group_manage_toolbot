"""`#gjoinlist` 与 `#gjoinlog`：不靠翻聊天记录也能看见申请。

两个命令的授权依据故意不同：

- 列表与「按 QQ 号查」是**揭示**，必须按范围限制，只覆盖本群和被本群配成
  `review_channel` 的那些群。
- 「按申请标识查」不是揭示：标识本身就是凭据。设计里「分发即授权」，
  `#gjoinpass` 用的是同一条规矩。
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

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-query-", dir="D:/.cache")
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

PendingState = types.PendingState
AdmissionState = types.AdmissionState
LinkKind = types.LinkKind
ParseKind = types.ParseKind
GroupConfig = config_module.GroupConfig
AdmissionRecord = store_module.AdmissionRecord
PendingRequest = store_module.PendingRequest

QQ_GROUP, QQ_USER = "200", "100"
REVIEW_CHANNEL, UNRELATED = "888", "999"
GROUP, USER_A = "grp_g", "usr_a"


class FakeBot:
    self_id = "12345"

    async def send_group_msg(self, group_id, message):
        pass


class FakeConfigStore:
    def __init__(self, configs=None):
        self.configs = configs or {}

    def get(self, qq_group_id):
        return self.configs.get(str(qq_group_id),
                                GroupConfig(qq_group_id=str(qq_group_id)))

    def get_by_review_channel(self, qq_group_id):
        # 与 GroupConfigStore.get_by_review_channel 同语义。
        target = str(qq_group_id)
        return [key for key, value in self.configs.items()
                if target in value.review_channel]


def config(qq_group_id, *, channel=(), enabled=True):
    return GroupConfig(qq_group_id=str(qq_group_id), admission_enabled=enabled,
                       default_vrc_group=GROUP, review_channel=list(channel))


async def allow(*args, **kwargs):
    return True, ""


async def deny(*args, **kwargs):
    return False, "❌ 缺少权限节点：vrc.group.qqadmission.read"


def event(group_id=QQ_GROUP, message=None):
    return SimpleNamespace(group_id=int(group_id), user_id=99999,
                           get_message=lambda: message)


class QueryCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        store_module.admission_store._file.unlink(missing_ok=True)
        self.store = store_module.AdmissionStore()
        self.bot = FakeBot()
        self.configs = {QQ_GROUP: config(QQ_GROUP, channel=[REVIEW_CHANNEL])}

    def put_pending(self, flag, *, qq_group=QQ_GROUP, qq_user=QQ_USER, received_at=1.0,
                    comment="我的 ID 是 usr_a", state=PendingState.PENDING):
        self.store.insert_pending(PendingRequest(
            flag=flag, sub_type="add", qq_group_id=str(qq_group), qq_user=str(qq_user),
            comment_raw=comment, parsed=parse.parse_identity(comment),
            received_at=received_at, review_channel=[REVIEW_CHANNEL], state=state))

    def put_admission(self, admission_id="adm-1", *, qq_group=QQ_GROUP, qq_user=QQ_USER,
                      flag="f1", state=AdmissionState.ACTIVE, granted=(), steps=(),
                      created_at=1.0):
        self.store.put_admission(AdmissionRecord(
            admission_id=admission_id, qq_group_id=str(qq_group), qq_user=str(qq_user),
            vrc_group_id=GROUP, vrc_user_id=USER_A, state=state, link=LinkKind.CONFIRMED,
            created_at=created_at, entry_path="auto", linked_flag=flag,
            granted_roles=[dict(item) for item in granted],
            steps=[dict(item) for item in steps]))

    async def listing(self, *, group_id=QQ_GROUP, authorizer=allow):
        return await plugin.run_joinlist(
            self.bot, event(group_id), store=self.store,
            config_store=FakeConfigStore(self.configs), authorizer=authorizer)

    async def logging(self, text="", message=None, *, group_id=QQ_GROUP, authorizer=allow):
        return await plugin.run_joinlog(
            self.bot, event(group_id), text, message, store=self.store,
            config_store=FakeConfigStore(self.configs), authorizer=authorizer)


class ListTests(QueryCase):
    async def test_empty_when_nothing_is_waiting(self):
        self.assertIn("没有待处理", await self.listing())

    async def test_own_group_requests_are_listed(self):
        self.put_pending("f1")
        text = await self.listing()
        self.assertIn("f1", text)
        self.assertIn(QQ_USER, text)
        self.assertIn(USER_A, text)

    async def test_review_channel_sees_the_groups_that_push_to_it(self):
        """审核渠道常常不是来源群，它要能看见推给它的那些群。"""
        self.put_pending("f1")
        text = await self.listing(group_id=REVIEW_CHANNEL)
        self.assertIn("f1", text)

    async def test_unrelated_group_sees_nothing(self):
        self.put_pending("f1")
        self.assertIn("没有待处理", await self.listing(group_id=UNRELATED))

    async def test_oldest_request_comes_first(self):
        self.put_pending("later", qq_user="101", received_at=5.0)
        self.put_pending("earlier", qq_user="102", received_at=1.0)
        text = await self.listing()
        self.assertLess(text.index("earlier"), text.index("later"))

    async def test_long_lists_are_capped(self):
        for index in range(plugin._LIST_LIMIT + 3):
            self.put_pending(f"f{index}", qq_user=str(200 + index),
                             received_at=float(index))
        text = await self.listing()
        self.assertIn(f"共 {plugin._LIST_LIMIT + 3} 条", text)
        self.assertIn(f"只显示最早的 {plugin._LIST_LIMIT} 条", text)

    async def test_unparsed_answer_is_marked_as_such(self):
        self.put_pending("f1", comment="我不知道")
        text = await self.listing()
        self.assertIn("未解析", text)

    async def test_authorization_failure_returns_the_denial(self):
        self.assertIn("qqadmission", await self.listing(authorizer=deny))


class LogTests(QueryCase):
    async def test_flag_shows_pending_admission_and_steps(self):
        self.put_pending("f1")
        self.put_admission(granted=[{"role_id": "grol_a", "op": "add", "at": 1.0}],
                           steps=[{"seq": 0, "action": "qq_admit",
                                   "status": "succeeded", "reason": None}])
        text = await self.logging("f1")
        self.assertIn("f1", text)
        self.assertIn("原始回答", text)
        self.assertIn("准入记录", text)
        self.assertIn("grol_a", text)
        self.assertIn("qq_admit", text)

    async def test_flag_without_admission_record_says_so(self):
        self.put_pending("f1")
        self.assertIn("准入记录：无", await self.logging("f1"))

    async def test_unknown_flag_is_reported(self):
        self.assertIn("没有这条申请", await self.logging("nope"))

    async def test_numeric_flag_is_looked_up_as_a_flag(self):
        """标识可能就是纯数字：这条申请存在时，就不能把它当 QQ 号去查。"""
        self.put_pending("123456", qq_user="77777")
        self.assertIn("原始回答", await self.logging("123456"))

    async def test_rejected_reason_is_visible(self):
        self.put_pending("f1")
        self.store.get_pending("f1").rejected_reason = "不是社团成员"
        self.store.get_pending("f1").state = PendingState.REJECTED
        self.assertIn("不是社团成员", await self.logging("f1"))

    async def test_empty_argument_shows_usage(self):
        self.assertIn("用法", await self.logging(""))

    async def test_person_lookup_by_qq_number_is_scoped(self):
        self.put_admission("adm-a", qq_group=QQ_GROUP)
        self.put_admission("adm-b", qq_group=UNRELATED, flag="f2", created_at=2.0)
        text = await self.logging(str(QQ_USER), group_id=REVIEW_CHANNEL)
        self.assertIn("adm-a", text)
        self.assertNotIn("adm-b", text)

    async def test_person_lookup_by_at_segment(self):
        self.put_admission("adm-a")
        message = [SimpleNamespace(type="at", data={"qq": str(QQ_USER)})]
        text = await self.logging("", message=message)
        self.assertIn("adm-a", text)

    async def test_person_lookup_ignores_at_all(self):
        message = [SimpleNamespace(type="at", data={"qq": "all"})]
        self.assertIn("用法", await self.logging("", message=message))

    async def test_person_without_records_is_reported(self):
        self.assertIn("没有准入记录", await self.logging("77777"))

    async def test_authorization_failure_returns_the_denial(self):
        self.assertIn("qqadmission", await self.logging("f1", authorizer=deny))


if __name__ == "__main__":
    unittest.main()
