"""实例展示层与 A 档新增端点的纯离线性状测试。

不联网、不构造真实 Core：只验证模型派生值、报告字段解析边界与传输契约。
"""

from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

import httpx

import pkg_ctx as _pkg_ctx


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

models = _pkg_ctx.load("utils/VRC/vrc_models.py")


def instance(**overrides):
    payload = {"instanceId": "12345", "world": {"id": "wrld_a", "name": "Test World"}, "memberCount": 3}
    payload.update(overrides)
    return models.Instance(**payload)


class InstanceDerivedValueTests(unittest.TestCase):
    def test_link_prefers_short_name_and_falls_back_to_secure_name(self):
        self.assertEqual(instance(shortName="abc123", secureName="7eavhhng").instance_link,
                         "https://vrch.at/abc123")
        # shortName 可空而 secureName 必有，回退不是同义重复。
        self.assertEqual(instance(shortName=None, secureName="7eavhhng").instance_link,
                         "https://vrch.at/7eavhhng")
        self.assertIsNone(instance().instance_link)

    def test_access_state_never_guesses_admission(self):
        # 明确可进优先于排队与满员。
        self.assertEqual(instance(hasCapacityForYou=True, queueEnabled=True, queueSize=4).access_state, "可进")
        self.assertEqual(instance(queueEnabled=True, queueSize=4).access_state, "排队4")
        self.assertEqual(instance(hasCapacityForYou=False).access_state, "已满")
        self.assertEqual(instance(full=True).access_state, "已满")
        # 无信号时必须报未知，不能默认成可进。
        self.assertEqual(instance().access_state, "未知")
        # queueEnabled 但队列为空不算排队。
        self.assertEqual(instance(queueEnabled=True, queueSize=0).access_state, "未知")

    def test_access_notes_only_describe_restrictions(self):
        self.assertEqual(instance().access_notes, [])
        self.assertEqual(instance(ageGate=True, minimumAvatarPerformance="Medium").access_notes,
                         ["18+", "限模型 Medium"])
        self.assertEqual(instance(closedAt="2026-12-25T20:00:00Z").access_notes, ["已排定关闭"])
        self.assertEqual(instance(active=False).access_notes, ["已关闭"])

    def test_avatar_performance_none_is_not_a_restriction(self):
        """枚举里的 None 表示不限制，与字段缺失、可空一样不产出标签。"""
        for value in ("None", None, ""):
            with self.subTest(value=value):
                self.assertEqual(instance(minimumAvatarPerformance=value).access_notes, [])

    def test_role_restricted_is_never_rendered(self):
        """社区规范未定义 roleRestricted 语义，且会缺失或为 null；确认前不呈现。"""
        for value in (True, False, None):
            with self.subTest(value=value):
                self.assertEqual(instance(roleRestricted=value).access_notes, [])
        # 字段本身仍要能接住 true/false/null 三种形态，不能因难判定就丢掉。
        self.assertTrue(instance(roleRestricted=True).roleRestricted)
        self.assertIsNone(instance().roleRestricted)

    def test_instance_access_type_is_not_group_access_type(self):
        """accessType 是折叠值，groupAccessType 是群内可见性，两者互不替代。"""
        detail = instance(accessType="groupPlus", groupAccessType="plus")
        self.assertEqual(detail.accessType, "groupPlus")
        self.assertEqual(detail.groupAccessType, "plus")

    def test_unknown_fields_survive_extra_allow(self):
        detail = instance(displayName="Chill Room")
        self.assertEqual(detail.displayName, "Chill Room")
        self.assertEqual(detail.worldName, "Test World")


class GroupMemberNameTests(unittest.TestCase):
    def test_display_name_reads_nested_limited_user(self):
        member = models.GroupMember(id="gmem_1", groupId="grp_a", userId="usr_b",
                                    user={"displayName": "Rainy"})
        self.assertEqual(member.display_name, "Rainy")

    def test_display_name_absent_on_single_user_fetch(self):
        # 单查成员时 user 为 null，不能伪造显示名。
        member = models.GroupMember(id="gmem_1", groupId="grp_a", userId="usr_b", user=None)
        self.assertIsNone(member.display_name)
        self.assertIsNone(models.GroupMember(id="g", groupId="grp_a", userId="u",
                                             user={"displayName": ""}).display_name)

    def test_contains_filter_matches_display_name(self):
        members = [
            models.GroupMember(id="1", groupId="grp_a", userId="usr_1", user={"displayName": "Rainy"}),
            models.GroupMember(id="2", groupId="grp_a", userId="usr_2", user={"displayName": "Sunny"}),
        ]
        view = models.page_view(members, 1, 20, local=True, contains="rain")
        self.assertEqual([m.userId for m in view.items], ["usr_1"])


class AdapterContractTests(unittest.TestCase):
    """新增端点的传输路径与校验属于固定契约，直接对适配层断言。"""

    def setUp(self):
        # vrc_adapter 在导入期就会 require 真 OBLP，并向上拿 utils 客户端工厂。
        # 这里只验传输/校验/解析三件纯函数，用替身截断，不加载任何真实插件。
        authorization = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
        async def authorize(*args, **kwargs):
            raise AssertionError("adapter contract tests must not authorize")
        authorization.authorize = authorize
        utils = ModuleType(f"{_pkg_ctx.PKG}.utils")
        utils.get_vrc_client = lambda: None
        self.patch = patch.dict(sys.modules, {
            f"{_pkg_ctx.PKG}.services.authorization": authorization,
            f"{_pkg_ctx.PKG}.utils": utils,
        })
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.adapter = _pkg_ctx.load("services/vrc_adapter.py")

    def _transport(self, name, params):
        return self.adapter._transport(name, params)

    def test_new_read_paths(self):
        self.assertEqual(self._transport("get_group_bans", {"group_id": "grp_a"})[0],
                         "/groups/grp_a/bans")
        self.assertEqual(self._transport("get_group_invites", {"group_id": "grp_a"})[0],
                         "/groups/grp_a/invites")
        self.assertEqual(self._transport("search_group_members",
                                         {"group_id": "grp_a", "query": "rain"})[0],
                         "/groups/grp_a/members/search")
        self.assertEqual(self._transport("revoke_group_invite",
                                         {"group_id": "grp_a", "user_id": "usr_b"})[0],
                         "/groups/grp_a/invites/usr_b")

    def test_validation_rejects_out_of_contract_input(self):
        validate = self.adapter._validate
        self.assertTrue(validate("get_group_bans", {"group_id": "grp_a"}))
        self.assertTrue(validate("search_group_members", {"group_id": "grp_a", "query": "x"}))
        # query 必填且长度受限；空串与超长都不合法。
        self.assertFalse(validate("search_group_members", {"group_id": "grp_a"}))
        self.assertFalse(validate("search_group_members", {"group_id": "grp_a", "query": ""}))
        self.assertFalse(validate("search_group_members", {"group_id": "grp_a", "query": "x" * 101}))
        self.assertFalse(validate("revoke_group_invite", {"group_id": "grp_a", "user_id": "not_a_user"}))
        # 未声明的参数不能被顺带塞进请求。
        self.assertFalse(validate("get_group_bans", {"group_id": "grp_a", "sort": "joinedAt:asc"}))

    def test_search_response_wrapper_is_unwrapped(self):
        """community 规范里 searchGroupMembers 返回 {results,total}，不是裸数组。"""
        wrapped = httpx.Response(200, json={
            "results": [{"id": "gmem_1", "groupId": "grp_a", "userId": "usr_b"}],
            "total": 1,
        })
        parsed = self.adapter._parse("search_group_members", [models.GroupMember], wrapped)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].userId, "usr_b")
        for broken in ({"results": [], "total": "1"}, {"results": {}, "total": 0}, []):
            with self.subTest(broken=broken):
                with self.assertRaises(self.adapter.ProtocolError):
                    self.adapter._parse("search_group_members", [models.GroupMember],
                                        httpx.Response(200, json=broken))

    def test_absent_instance_is_null_not_protocol_error(self):
        """规范：无效 instanceId 返回 HTTP200 + null，属于“没有这个实例”。"""
        parsed = self.adapter._parse("get_instance", models.Instance,
                                     httpx.Response(200, content=b"null"))
        self.assertIsNone(parsed)
        with self.assertRaises(self.adapter.ProtocolError):
            self.adapter._parse("get_instance", models.Instance, httpx.Response(200, json=[]))
        with self.assertRaises(self.adapter.ProtocolError):
            # 非 200 仍然是失败，不因 null 分支而放宽。
            self.adapter._parse("get_instance", models.Instance,
                                httpx.Response(404, content=b"null"))

    def test_single_member_read_path_and_null(self):
        """单人成员查询：路径在成员端点下，200+null 表示“不是群成员”。

        这条与角色服务里的成员读取是两条独立路径，刻意不复用：那条服务于
        “给这个成员增删角色”，这条只回答“这个人在不在群、处于什么状态”。
        """
        self.assertEqual(self._transport("get_group_member",
                                         {"group_id": "grp_a", "user_id": "usr_b"})[0],
                         "/groups/grp_a/members/usr_b")
        self.assertTrue(self.adapter._validate("get_group_member",
                                               {"group_id": "grp_a", "user_id": "usr_b"}))
        # user_id 必填：缺了就不是一次可判定的查询，不能默认查谁。
        self.assertFalse(self.adapter._validate("get_group_member", {"group_id": "grp_a"}))
        self.assertIsNone(self.adapter._parse("get_group_member", models.GroupMember,
                                              httpx.Response(200, content=b"null")))
        parsed = self.adapter._parse("get_group_member", models.GroupMember,
                                     httpx.Response(200, json={
                                         "id": "gmem_1", "groupId": "grp_a",
                                         "userId": "usr_b", "membershipStatus": "banned"}))
        self.assertEqual(parsed.userId, "usr_b")
        self.assertEqual(parsed.membershipStatus, "banned")

    def test_single_member_read_is_registered_for_its_action(self):
        # 少一条注册要到真正调用时才炸，那时上层已经堆了别的代码；这里直接对注册表断言。
        self.assertIn("get_group_member", self.adapter.READS)
        self.assertIn("gmembers", self.adapter.READS["get_group_member"][0])
        self.assertIn("get_group_member", self.adapter.PARAMS)


class InstanceAnnouncementContractTests(unittest.TestCase):
    """房内公告：调用者必须在房内，403 有两种成因。"""

    def setUp(self):
        authorization = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
        async def authorize(*args, **kwargs):
            raise AssertionError("contract tests must not authorize")
        authorization.authorize = authorize
        utils = ModuleType(f"{_pkg_ctx.PKG}.utils")
        utils.get_vrc_client = lambda: None
        self.patch = patch.dict(sys.modules, {
            f"{_pkg_ctx.PKG}.services.authorization": authorization,
            f"{_pkg_ctx.PKG}.utils": utils,
        })
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.adapter = _pkg_ctx.load("services/vrc_adapter.py")

    def test_transport_keeps_instance_marker_characters(self):
        """instanceId 自带 ~ ( ) = 等标记字符，整段 quote 会打错路由。"""
        path, kwargs = self.adapter._transport("create_instance_announcement", {
            "world_id": "wrld_abc", "instance_id": "12345~group(grp_x)~region(jp)",
            "title": "T", "message": "M",
        })
        self.assertEqual(path, "/instances/wrld_abc:12345~group(grp_x)~region(jp)/announce")
        self.assertEqual(kwargs["json"], {"title": "T", "message": "M"})

    def test_short_name_transport(self):
        path, _ = self.adapter._transport("get_instance_short_name", {
            "world_id": "wrld_abc", "instance_id": "12345~region(jp)",
        })
        self.assertEqual(path, "/instances/wrld_abc:12345~region(jp)/shortName")

    def test_validation_rejects_split_format_mistakes(self):
        validate = self.adapter._validate
        self.assertTrue(validate("create_instance_announcement", {
            "world_id": "wrld_a", "instance_id": "12345", "title": "t", "message": "m"}))
        # instance_id 应是纯实例段，不能把 worldId 前缀重复带进来。
        self.assertFalse(validate("create_instance_announcement", {
            "world_id": "wrld_a", "instance_id": "wrld_a:12345", "title": "t", "message": "m"}))
        self.assertFalse(validate("create_instance_announcement", {
            "world_id": "not_wrld", "instance_id": "12345", "title": "t", "message": "m"}))
        # message 必填且非空。
        self.assertFalse(validate("create_instance_announcement", {
            "world_id": "wrld_a", "instance_id": "12345", "title": "t", "message": ""}))

    def test_unknown_schema_is_not_over_asserted(self):
        """规范把该响应标为 Unknown：只确认 200+JSON，不臆造字段。"""
        parsed = self.adapter._parse("create_instance_announcement", "instance_announcement",
                                     httpx.Response(200, json={"anything": 1}))
        self.assertEqual(parsed, {"accepted": True})
        with self.assertRaises(self.adapter.ProtocolError):
            self.adapter._parse("create_instance_announcement", "instance_announcement",
                                httpx.Response(200, content=b"not-json"))

    def test_403_is_known_rejection_not_unknown_outcome(self):
        """未在房内或非群实例时服务端不执行，必须可与“结果未知”区分。"""
        captured = {}
        def fake_register(spec):
            captured[spec.key] = spec
        class FakeCore:
            clock = staticmethod(lambda: 0.0)
            limits = type("L", (), {"max_deadline": 1})()
            def __init__(self, *a, **k): pass
            def register_operation(self, spec): captured[spec.key] = spec
            def freeze_registry(self): pass
        original = self.adapter.VRCCore
        self.adapter.VRCCore = FakeCore
        try:
            self.adapter.build_core(type("C", (), {"auth": None})(), lambda *a, **k: None)
        finally:
            self.adapter.VRCCore = original
        spec = captured["ians__create_instance_announcement"]
        self.assertEqual(spec.kind, "WRITE")
        self.assertEqual(spec.method, "POST")
        self.assertIn(403, spec.rejected_statuses)
        # 其它写操作的 403 语义没有被顺带放宽。
        self.assertEqual(captured["gkick__kick_user_from_group"].rejected_statuses, ())


class GroupPostContractTests(unittest.TestCase):
    """群帖：官方明确说 createGroupAnnouncement 会清空原公告，正统做法是 posts。"""

    def setUp(self):
        authorization = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
        async def authorize(*args, **kwargs):
            raise AssertionError("contract tests must not authorize")
        authorization.authorize = authorize
        utils = ModuleType(f"{_pkg_ctx.PKG}.utils")
        utils.get_vrc_client = lambda: None
        self.patch = patch.dict(sys.modules, {
            f"{_pkg_ctx.PKG}.services.authorization": authorization,
            f"{_pkg_ctx.PKG}.utils": utils,
        })
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.adapter = _pkg_ctx.load("services/vrc_adapter.py")

    def test_post_transport_builds_full_body(self):
        """CreateGroupPostRequest 四字段必填；update 复用同一 schema。"""
        path, kwargs = self.adapter._transport("create_group_post", {
            "group_id": "grp_a", "title": "T", "text": "X",
            "visibility": "public", "notify": True, "role_ids": ["grol_r"],
        })
        self.assertEqual(path, "/groups/grp_a/posts")
        self.assertEqual(kwargs["json"], {
            "title": "T", "text": "X", "visibility": "public",
            "sendNotification": True, "roleIds": ["grol_r"],
        })
        # 不传 roleIds 时不应凭空补空数组。
        _, bare = self.adapter._transport("create_group_post", {
            "group_id": "grp_a", "title": "T", "text": "X",
            "visibility": "group", "notify": False, "role_ids": [],
        })
        self.assertNotIn("roleIds", bare["json"])

    def test_update_and_delete_targets_post_id(self):
        path, _ = self.adapter._transport("update_group_post", {
            "group_id": "grp_a", "post_id": "not_1", "title": "T", "text": "X",
            "visibility": "group", "notify": False, "role_ids": [],
        })
        self.assertEqual(path, "/groups/grp_a/posts/not_1")
        path, _ = self.adapter._transport("delete_group_post", {
            "group_id": "grp_a", "post_id": "not_1"})
        self.assertEqual(path, "/groups/grp_a/posts/not_1")

    def test_validation_enforces_schema_constraints(self):
        validate = self.adapter._validate
        good = {"group_id": "grp_a", "title": "T", "text": "X",
                "visibility": "public", "notify": False}
        self.assertTrue(validate("create_group_post", good))
        # visibility 只有两个取值。
        self.assertFalse(validate("create_group_post", {**good, "visibility": "friends"}))
        # title/text 有 minLength 1。
        self.assertFalse(validate("create_group_post", {**good, "title": ""}))
        self.assertFalse(validate("create_group_post", {**good, "text": ""}))
        # sendNotification 必须是布尔。
        self.assertFalse(validate("create_group_post", {**good, "notify": "true"}))
        # post_id 必须是 not_ 前缀，不能拿公告 ID 或角色 ID 混用。
        self.assertFalse(validate("delete_group_post", {"group_id": "grp_a", "post_id": "grol_x"}))
        self.assertFalse(validate("delete_group_post", {"group_id": "grp_a", "post_id": "not-1"}))

    def test_posts_response_is_paged_object_not_array(self):
        """GroupPostsResponse 是 {posts, total}，不是裸数组。"""
        wrapped = httpx.Response(200, json={
            "posts": [{"id": "not_1", "groupId": "grp_a", "title": "T", "text": "X",
                       "visibility": "public"}],
            "total": 1,
        })
        parsed = self.adapter._parse("get_group_posts", [models.GroupPost], wrapped)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].id, "not_1")
        for broken in ({"posts": [], "total": "1"}, {"posts": {}, "total": 0}, []):
            with self.subTest(broken=broken):
                with self.assertRaises(self.adapter.ProtocolError):
                    self.adapter._parse("get_group_posts", [models.GroupPost],
                                        httpx.Response(200, json=broken))


class InstanceManagementContractTests(unittest.TestCase):
    """开房与关房：群实例 ownerId 必须是 groupId，roleIds 仅 members 语义生效。"""

    def setUp(self):
        authorization = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
        async def authorize(*args, **kwargs):
            raise AssertionError("contract tests must not authorize")
        authorization.authorize = authorize
        utils = ModuleType(f"{_pkg_ctx.PKG}.utils")
        utils.get_vrc_client = lambda: None
        self.patch = patch.dict(sys.modules, {
            f"{_pkg_ctx.PKG}.services.authorization": authorization,
            f"{_pkg_ctx.PKG}.utils": utils,
        })
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.adapter = _pkg_ctx.load("services/vrc_adapter.py")

    def test_create_body_pins_group_type_and_owner(self):
        path, kwargs = self.adapter._transport("create_instance", {
            "group_id": "grp_a", "world_id": "wrld_w", "group_access_type": "members",
            "region": "jp", "role_ids": ["grol_r"], "age_gate": True,
            "queue_enabled": True, "display_name": "Chill", "closed_at": None,
        })
        self.assertEqual(path, "/instances")
        body = kwargs["json"]
        # type 与 ownerId 不来自调用方输入，不能被改成别的实例类型。
        self.assertEqual(body["type"], "group")
        self.assertEqual(body["ownerId"], "grp_a")
        self.assertEqual(body["groupAccessType"], "members")
        self.assertEqual(body["roleIds"], ["grol_r"])
        self.assertEqual(body["ageGate"], True)

    def test_close_instance_transport(self):
        path, kwargs = self.adapter._transport("close_instance", {
            "world_id": "wrld_a", "instance_id": "12345~region(jp)",
            "hard_close": True, "closed_at": None})
        self.assertEqual(path, "/instances/wrld_a:12345~region(jp)")
        self.assertEqual(kwargs["params"], {"hardClose": True})
        # 都不给时不带空 params，语义是“立即关闭”。
        _, bare = self.adapter._transport("close_instance", {
            "world_id": "wrld_a", "instance_id": "12345", "hard_close": None, "closed_at": None})
        self.assertEqual(bare, {})

    def test_validation_rejects_mismatched_role_scope(self):
        validate = self.adapter._validate
        good = {"group_id": "grp_a", "world_id": "wrld_w", "group_access_type": "members",
                "region": "jp", "role_ids": []}
        self.assertTrue(validate("create_instance", good))
        # 规范：roleIds 只在 groupAccessType 为 members 时生效。
        self.assertFalse(validate("create_instance", {
            **good, "group_access_type": "plus", "role_ids": ["grol_r"]}))
        self.assertFalse(validate("create_instance", {**good, "group_access_type": "friends"}))
        self.assertFalse(validate("create_instance", {**good, "region": "kr"}))
        self.assertFalse(validate("create_instance", {**good, "world_id": "not_world"}))
        # 关房：hard 与 at 语义互斥由插件层拦，这里只保证类型正确。
        self.assertFalse(validate("close_instance", {
            "world_id": "wrld_a", "instance_id": "12345", "hard_close": "yes"}))
        self.assertFalse(validate("close_instance", {
            "world_id": "wrld_a", "instance_id": "wrld_a:12345"}))

    def test_create_rejections_are_known_not_unknown(self):
        """缺建实例权限时服务端不创建，403/400 必须可判定为未执行。"""
        captured = {}
        class FakeCore:
            clock = staticmethod(lambda: 0.0)
            limits = type("L", (), {"max_deadline": 1})()
            def __init__(self, *a, **k): pass
            def register_operation(self, spec): captured[spec.key] = spec
            def freeze_registry(self): pass
        original = self.adapter.VRCCore
        self.adapter.VRCCore = FakeCore
        try:
            self.adapter.build_core(type("C", (), {"auth": None})(), lambda *a, **k: None)
        finally:
            self.adapter.VRCCore = original
        self.assertEqual(captured["gcreate__create_instance"].rejected_statuses, (400, 403))
        # 关房没有同样依据，保持默认，不随顺放宽。
        self.assertEqual(captured["gclose__close_instance"].rejected_statuses, ())


class AnnouncementContractTests(unittest.TestCase):
    """群公告只有一个公告位，读取在“没有公告”时返回空对象而非 404。"""

    def setUp(self):
        authorization = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
        async def authorize(*args, **kwargs):
            raise AssertionError("contract tests must not authorize")
        authorization.authorize = authorize
        utils = ModuleType(f"{_pkg_ctx.PKG}.utils")
        utils.get_vrc_client = lambda: None
        self.patch = patch.dict(sys.modules, {
            f"{_pkg_ctx.PKG}.services.authorization": authorization,
            f"{_pkg_ctx.PKG}.utils": utils,
        })
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.adapter = _pkg_ctx.load("services/vrc_adapter.py")

    def test_transport_and_validation(self):
        path, kwargs = self.adapter._transport("get_group_announcement",
                                               {"group_id": "grp_a"})
        self.assertEqual(path, "/groups/grp_a/announcement")
        self.assertEqual(kwargs, {})
        self.assertTrue(self.adapter._validate("get_group_announcement",
                                               {"group_id": "grp_a"}))
        # 该端点不接受额外参数，尤其不能把公告 ID 塞进来。
        self.assertFalse(self.adapter._validate("get_group_announcement",
                                                {"group_id": "grp_a",
                                                 "announcement_id": "gpos_x"}))

    def test_empty_object_is_not_a_protocol_error(self):
        """没有公告时接口返回空对象，必须解析成 is_empty 而不是报协议错误。"""
        parsed = self.adapter._parse("get_group_announcement", models.GroupAnnouncement,
                                     httpx.Response(200, json={}))
        self.assertTrue(parsed.is_empty)
        filled = self.adapter._parse("get_group_announcement", models.GroupAnnouncement,
                                     httpx.Response(200, json={
                                         "id": "gpos_1", "title": "T", "text": "X"}))
        self.assertFalse(filled.is_empty)
        self.assertEqual(filled.id, "gpos_1")

    def test_announcement_id_prefix_differs_from_post(self):
        """公告是 gpos_，群帖是 not_，两套标识不能混用。"""
        ann = models.GroupAnnouncement(id="gpos_71a7ff59", title="T")
        post = models.GroupPost(id="not_00000", groupId="grp_a")
        self.assertTrue(ann.id.startswith("gpos_"))
        self.assertTrue(post.id.startswith("not_"))


class CalendarContractTests(unittest.TestCase):
    """活动是可单查的集合，list + show <id> 直接成立（不同于群帖）。"""

    def setUp(self):
        authorization = ModuleType(f"{_pkg_ctx.PKG}.services.authorization")
        async def authorize(*args, **kwargs):
            raise AssertionError("contract tests must not authorize")
        authorization.authorize = authorize
        utils = ModuleType(f"{_pkg_ctx.PKG}.utils")
        utils.get_vrc_client = lambda: None
        self.patch = patch.dict(sys.modules, {
            f"{_pkg_ctx.PKG}.services.authorization": authorization,
            f"{_pkg_ctx.PKG}.utils": utils,
        })
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.adapter = _pkg_ctx.load("services/vrc_adapter.py")

    def test_calendar_paths_are_not_under_groups(self):
        """日历在 /calendar/{groupId} 下，不在 /groups/ 命名空间。"""
        path, _ = self.adapter._transport("get_group_calendar_events",
                                          {"group_id": "grp_a", "n": 20, "offset": 0})
        self.assertEqual(path, "/calendar/grp_a")
        path, _ = self.adapter._transport("get_group_calendar_event",
                                          {"group_id": "grp_a", "event_id": "cal_1"})
        self.assertEqual(path, "/calendar/grp_a/cal_1")

    def test_optional_params_are_omitted_when_absent(self):
        """None 与“未提供”等价，不能把 null 塞进查询串。"""
        _, kwargs = self.adapter._transport("get_group_calendar_events",
                                            {"group_id": "grp_a", "n": 20, "offset": 0,
                                             "after": None, "sort": None, "month_date": None})
        self.assertEqual(kwargs["params"], {"n": 20, "offset": 0})
        _, kwargs = self.adapter._transport("get_group_calendar_events",
                                            {"group_id": "grp_a", "n": 20, "offset": 40,
                                             "after": "2026-12-01T00:00:00Z",
                                             "sort": "startTime_ascending", "month_date": None})
        self.assertEqual(kwargs["params"]["after"], "2026-12-01T00:00:00Z")
        self.assertEqual(kwargs["params"]["sort"], "startTime_ascending")
        self.assertNotIn("date", kwargs["params"])

    def test_event_id_prefix_is_cal(self):
        validate = self.adapter._validate
        self.assertTrue(validate("get_group_calendar_event",
                                 {"group_id": "grp_a", "event_id": "cal_abc-1"}))
        # 不能拿帖子 ID 或角色 ID 混用。
        self.assertFalse(validate("get_group_calendar_event",
                                  {"group_id": "grp_a", "event_id": "not_abc"}))
        self.assertFalse(validate("get_group_calendar_event",
                                  {"group_id": "grp_a", "event_id": "grol_x"}))

    def test_calendar_event_fields_parsed(self):
        event = models.CalendarEvent(
            id="cal_1", title="Party", category="music", accessType="group",
            startsAt="2026-12-25T12:00:00.000Z", endsAt="2026-12-25T14:00:00.000Z",
            isDraft=False, roleIds=["grol_r"], platforms=["standalonewindows"])
        self.assertEqual(event.id, "cal_1")
        self.assertEqual(event.category, "music")
        self.assertEqual(event.accessType, "group")
        self.assertEqual(event.roleIds, ["grol_r"])
        self.assertFalse(event.isDraft)


if __name__ == "__main__":
    unittest.main()
