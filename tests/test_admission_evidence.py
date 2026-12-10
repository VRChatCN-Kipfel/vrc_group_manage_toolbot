"""证据判定：这个群认不认这份证据。

几条真正会出事的判据：

- **证据按两条不同维度过滤**：声明/所有权按身份，成员关系按 (身份, 群组)。
  A 群的在组事实不能替 B 群作证。
- **`insufficient` 与 `unknown` 分开**：前者是"知道缺什么、可以补"，后者是
  "问不出来、只能推人工"。
- **没做过 Bio 验证是缺口，不是未知**：不该让提示变成"查询失败，请重试"。
- **缺 `isAddedOnJoin` 证据时基线记未知**，不记"通过"。
"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

import pkg_ctx as _pkg_ctx

types = _pkg_ctx.load("services/admission_types.py")

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-ev-", dir="D:/.cache")
_localstore = ModuleType("nonebot_plugin_localstore")
_localstore.get_data_dir = lambda name: Path(_directory.name)
config = _pkg_ctx.load_stubbed("services/group_config.py",
                               {"nonebot_plugin_localstore": _localstore})
evidence = _pkg_ctx.load("services/admission_evidence.py")

EK = types.EvidenceKind
Verdict = types.Verdict
BindingMode = config.BindingMode

GROUP = "grp_target"
OTHER = "grp_other"
USER = "usr_a"


def declared(user=USER):
    return evidence.Evidence(kind=EK.DECLARATION, source="qq_comment", at=1.0,
                             vrc_user_id=user, observed="declared")


def membership(observed, group=GROUP, user=USER):
    return evidence.Evidence(kind=EK.MEMBERSHIP, source="vrc_api", at=1.0,
                             vrc_user_id=user, observed=observed, vrc_group_id=group)


def ownership(observed, user=USER):
    return evidence.Evidence(kind=EK.OWNERSHIP, source="bio_check", at=1.0,
                             vrc_user_id=user, observed=observed)


def judge(items, required, *, group=GROUP, user=USER):
    return evidence.evaluate(items, required, qq_group_id="200", vrc_group_id=group,
                             vrc_user_id=user, binding_version="v1", now=2.0)


class VerdictTests(unittest.TestCase):
    def test_b1_only_needs_a_parseable_declaration(self):
        result = judge([declared()], BindingMode.B1)
        self.assertIs(result.verdict, Verdict.SATISFIED)
        self.assertEqual(result.satisfied, [EK.DECLARATION])
        # 没有声明就是没有身份依据。
        self.assertIs(judge([], BindingMode.B1).verdict, Verdict.INSUFFICIENT)

    def test_b2_requires_membership_in_the_target_group(self):
        satisfied = judge([declared(), membership("member")], BindingMode.B2)
        self.assertIs(satisfied.verdict, Verdict.SATISFIED)
        absent = judge([declared(), membership("absent")], BindingMode.B2)
        self.assertIs(absent.verdict, Verdict.INSUFFICIENT)
        self.assertEqual(absent.missing, [EK.MEMBERSHIP])
        self.assertEqual(absent.unknown, [])

    def test_b2_query_failure_is_unknown_not_insufficient(self):
        result = judge([declared(), membership("unknown")], BindingMode.B2)
        self.assertIs(result.verdict, Verdict.UNKNOWN)
        self.assertEqual(result.unknown, [EK.MEMBERSHIP])
        self.assertEqual(result.missing, [])

    def test_membership_never_probed_is_unknown(self):
        """没查过就是不知道，绝不能当成"不在"（那是缺口）或者"在"。"""
        result = judge([declared()], BindingMode.B2)
        self.assertIs(result.verdict, Verdict.UNKNOWN)
        self.assertEqual(result.unknown, [EK.MEMBERSHIP])

    def test_membership_in_another_group_does_not_count(self):
        result = judge([declared(), membership("member", group=OTHER)], BindingMode.B2)
        self.assertIs(result.verdict, Verdict.UNKNOWN)
        self.assertEqual(result.satisfied, [EK.DECLARATION])

    def test_b3_never_verifying_bio_is_a_gap_not_an_error(self):
        result = judge([declared(), membership("member")], BindingMode.B3)
        self.assertIs(result.verdict, Verdict.INSUFFICIENT)
        self.assertEqual(result.missing, [EK.OWNERSHIP])
        self.assertEqual(result.unknown, [])

    def test_b3_ownership_is_reused_across_groups(self):
        """做过 B3 的人，进任何 B2/B3 的群自动满足，不用重验。"""
        result = judge([declared(), membership("member", group=OTHER), ownership("verified")],
                       BindingMode.B3, group=OTHER)
        self.assertIs(result.verdict, Verdict.SATISFIED)
        # 但成员关系仍然只对本次的目标群组作数：换成另一个群就落回未知。
        other_group = judge([declared(), membership("member", group=OTHER), ownership("verified")],
                            BindingMode.B3, group=GROUP)
        self.assertIs(other_group.verdict, Verdict.UNKNOWN)
        self.assertEqual(other_group.unknown, [EK.MEMBERSHIP])

    def test_blocked_overrides_everything(self):
        """证据里已经出现明确否定时，其他证据再齐也不该放行。"""
        result = judge([declared(), membership("blocked"), membership("member"),
                        ownership("verified")], BindingMode.B3)
        self.assertIs(result.verdict, Verdict.CONTRADICTED)

    def test_confirmed_observation_wins_over_a_later_failed_probe(self):
        result = judge([declared(), membership("unknown"), membership("member")], BindingMode.B2)
        self.assertIs(result.verdict, Verdict.SATISFIED)

    def test_evidence_of_another_user_is_ignored(self):
        result = judge([declared(user="usr_other"), membership("member", user="usr_other")],
                       BindingMode.B2)
        self.assertIsNot(result.verdict, Verdict.SATISFIED)
        self.assertEqual(result.satisfied, [])
        self.assertIn(EK.DECLARATION, result.missing)

    def test_assurance_carries_the_judged_targets(self):
        result = judge([declared()], BindingMode.B2)
        self.assertEqual((result.qq_group_id, result.vrc_group_id, result.vrc_user_id),
                         ("200", GROUP, USER))
        self.assertEqual(result.binding_version, "v1")
        self.assertIs(result.required, BindingMode.B2)


class VocabularyTests(unittest.TestCase):
    def test_required_kinds_stack_per_level(self):
        self.assertEqual(evidence.required_kinds(BindingMode.B1), (EK.DECLARATION,))
        self.assertEqual(evidence.required_kinds(BindingMode.B2), (EK.DECLARATION, EK.MEMBERSHIP))
        self.assertEqual(evidence.required_kinds(BindingMode.B3),
                         (EK.DECLARATION, EK.MEMBERSHIP, EK.OWNERSHIP))
        # 传字符串也行，非法值直接抛而不是静默降级。
        self.assertEqual(evidence.required_kinds("B3"), evidence.required_kinds(BindingMode.B3))
        with self.assertRaises(ValueError):
            evidence.required_kinds("B4")

    def test_membership_status_mapping(self):
        self.assertEqual(evidence.membership_observation("member"), "member")
        for status in ("banned", "userblocked"):
            self.assertEqual(evidence.membership_observation(status), "blocked")
        # 邀请了、申请了、离开了：都还没在组内，是可补的缺口。
        for status in ("invited", "requested", "inactive"):
            self.assertEqual(evidence.membership_observation(status), "absent")
        # 没见过的取值一律记未知，不猜。
        for status in (None, "", "member-ish", "MEMBER"):
            self.assertEqual(evidence.membership_observation(status), "unknown")

    def test_evidence_rejects_incoherent_shapes(self):
        with self.assertRaises(ValueError):   # 成员证据必须有目标群组
            evidence.Evidence(kind=EK.MEMBERSHIP, source="vrc_api", at=1.0,
                              vrc_user_id=USER, observed="member")
        with self.assertRaises(ValueError):   # 声明不该带群组：它是按身份归类的
            evidence.Evidence(kind=EK.DECLARATION, source="qq_comment", at=1.0,
                              vrc_user_id=USER, observed="declared", vrc_group_id=GROUP)
        with self.assertRaises(ValueError):   # 观察值不在词表里
            evidence.Evidence(kind=EK.MEMBERSHIP, source="vrc_api", at=1.0,
                              vrc_user_id=USER, observed="member-ish", vrc_group_id=GROUP)
        with self.assertRaises(ValueError):   # 类型必须是枚举，不能传字符串
            evidence.Evidence(kind="membership", source="vrc_api", at=1.0,
                              vrc_user_id=USER, observed="member", vrc_group_id=GROUP)
        with self.assertRaises(ValueError):
            evidence.Evidence(kind=EK.DECLARATION, source="", at=1.0,
                              vrc_user_id=USER, observed="declared")


class RoleBaselineTests(unittest.TestCase):
    """基线只认那一刻的快照，缺证据记未知。"""

    @staticmethod
    def snapshot(*roles):
        return evidence.RoleSnapshot(vrc_group_id=GROUP, roles=list(roles),
                                     taken_at=1.0, generation=1)

    def test_baseline_is_the_added_on_join_set(self):
        snapshot = self.snapshot(
            {"id": "grol_a", "name": "A", "isAddedOnJoin": True},
            {"id": "grol_b", "name": "B", "isAddedOnJoin": False},
            {"id": "grol_c", "name": "C", "isAddedOnJoin": True})
        self.assertEqual(evidence.baseline_roles(snapshot), frozenset({"grol_a", "grol_c"}))

    def test_missing_flag_evidence_is_unknown_not_empty(self):
        """一项没带布尔标志就整份记未知——不按"没写就是不自动授予"猜。"""
        snapshot = self.snapshot(
            {"id": "grol_a", "name": "A", "isAddedOnJoin": True},
            {"id": "grol_b", "name": "B"})
        self.assertIsNone(evidence.baseline_roles(snapshot))
        self.assertIsNone(evidence.unexplained_roles(snapshot, ["grol_a"]))
        # 非字典的结构也算"没有证据"，不能因此崩掉。
        self.assertIsNone(evidence.baseline_roles(self.snapshot("grol_a")))

    def test_unexplained_is_what_sits_outside_the_baseline(self):
        snapshot = self.snapshot(
            {"id": "grol_a", "name": "A", "isAddedOnJoin": True},
            {"id": "grol_b", "name": "B", "isAddedOnJoin": False})
        self.assertEqual(evidence.unexplained_roles(snapshot, ["grol_a", "grol_b"]),
                         frozenset({"grol_b"}))
        self.assertEqual(evidence.unexplained_roles(snapshot, ["grol_a"]), frozenset())


if __name__ == "__main__":
    unittest.main()
