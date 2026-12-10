"""意图组装：一个角色一步、两种前置档位、宣告角色与配置指纹。

这些判据如果写错，坏处都不响亮：步骤少一个就是漏授一个角色，前置档位写错
就是该跳的没跳，指纹漏一个字段就是执行中途改配置没人发现。所以逐条钉住。
"""

import tempfile
import unittest
from pathlib import Path
from types import ModuleType

import pkg_ctx as _pkg_ctx

types = _pkg_ctx.load("services/admission_types.py")

_directory = tempfile.TemporaryDirectory(prefix="vrc-admission-intent-", dir="D:/.cache")
_localstore = ModuleType("nonebot_plugin_localstore")
_localstore.get_data_dir = lambda name: Path(_directory.name)
config = _pkg_ctx.load_stubbed("services/group_config.py",
                               {"nonebot_plugin_localstore": _localstore})
evidence = _pkg_ctx.load("services/admission_evidence.py")
intent = _pkg_ctx.load("services/admission_intent.py")

StepKind = types.StepKind
DepLevel = types.DepLevel
EvidenceKind = types.EvidenceKind
GroupConfig = config.GroupConfig
Step = intent.Step
Need = intent.Need
Intent = intent.Intent

GROUP = "grp_g"


def make_config(**overrides):
    values = {"qq_group_id": "200"}
    values.update(overrides)
    return GroupConfig(**values)


def steps_of(cfg, flag="f1", sub_type="add"):
    return intent.build_steps(cfg, flag=flag, sub_type=sub_type)


def snapshot(roles):
    return evidence.RoleSnapshot(vrc_group_id=GROUP, roles=list(roles),
                                 taken_at=1.0, generation=1)


class StepAssemblyTests(unittest.TestCase):
    def test_one_step_per_role_in_config_order(self):
        cfg = make_config(auto_roles={"add": ["grol_a", "grol_b"], "remove": ["grol_c"]})
        steps = steps_of(cfg)
        self.assertEqual([s.kind for s in steps],
                         [StepKind.QQ_ADMIT, StepKind.ROLE_ADD, StepKind.ROLE_ADD,
                          StepKind.ROLE_REMOVE])
        # 两个授予是两个步骤，不是一个"加角色"步骤——单步失败才能分别报。
        self.assertEqual([s.params.get("role_id") for s in steps],
                         [None, "grol_a", "grol_b", "grol_c"])
        self.assertEqual(steps[0].params, {"flag": "f1", "sub_type": "add"})

    def test_only_admission_without_configured_roles(self):
        steps = steps_of(make_config())
        self.assertEqual([s.kind for s in steps], [StepKind.QQ_ADMIT])

    def test_admit_is_mandatory_for_every_role_step(self):
        steps = steps_of(make_config(auto_roles={"add": ["grol_a"], "remove": ["grol_b"]}))
        for step in steps[1:]:
            self.assertIn(Need(0, DepLevel.MUST_SUCCEED), step.needs)

    def test_remove_only_needs_the_grant_to_be_known(self):
        """授予失败可以照常撤销；授予结果未知才必须跳过。"""
        steps = steps_of(make_config(auto_roles={"add": ["grol_a"], "remove": ["grol_b"]}))
        remove = steps[2]
        self.assertEqual(remove.kind, StepKind.ROLE_REMOVE)
        self.assertEqual(remove.needs, (Need(0, DepLevel.MUST_SUCCEED),
                                        Need(1, DepLevel.MUST_BE_KNOWN)))

    def test_step_rejects_wrong_parameter_set(self):
        for kind, params in ((StepKind.ROLE_ADD, {"name": "x"}),
                             (StepKind.QQ_ADMIT, {"flag": "f1"}),
                             (StepKind.ROLE_ADD, {"role_id": "grol_a", "extra": 1})):
            with self.subTest(kind=kind, params=params):
                with self.assertRaises(ValueError):
                    Step(kind, params)

    def test_need_rejects_non_negative_and_typed_input(self):
        with self.assertRaises(ValueError):
            Need(-1, DepLevel.MUST_SUCCEED)
        with self.assertRaises(ValueError):
            Need(0, "must_succeed")     # 字符串不行：档位必须是枚举


class IntentShapeTests(unittest.TestCase):
    def build(self, steps=None):
        return Intent(flag="f1", admission_id="adm-1", sub_type="add", qq_group_id="200",
                      qq_user="100", vrc_group_id=GROUP, vrc_user_id="usr_a",
                      steps=steps or steps_of(make_config(auto_roles={"add": ["grol_a"]})),
                      shortfall=(), needed=(), cfg_digest="d")

    def test_intent_must_start_with_the_qq_admission(self):
        with self.assertRaises(ValueError):
            self.build(steps=(Step(StepKind.ROLE_ADD, {"role_id": "grol_a"}),))

    def test_forward_or_self_dependencies_are_refused(self):
        """依赖靠后的步骤会让执行器互等，而且逻辑上就是循环。"""
        self_need = Step(StepKind.QQ_ADMIT, {"flag": "f1", "sub_type": "add"},
                         (Need(0, DepLevel.MUST_SUCCEED),))
        with self.assertRaises(ValueError):
            self.build(steps=(self_need,))
        forward = (Step(StepKind.QQ_ADMIT, {"flag": "f1", "sub_type": "add"}),
                   Step(StepKind.ROLE_ADD, {"role_id": "grol_a"},
                        (Need(1, DepLevel.MUST_SUCCEED),)))
        with self.assertRaises(ValueError):
            self.build(steps=forward)

    def test_preview_names_what_will_change(self):
        cfg = make_config(auto_roles={"add": ["grol_a", "grol_b"], "remove": ["grol_c"]})
        text = self.build(steps=steps_of(cfg)).preview()
        self.assertIn("grol_a", text)
        self.assertIn("grol_c", text)
        self.assertIn("准入时撤销", text)
        # 缺口要能看见，否则"为什么不放行"没法解释给人听。
        short = Intent(flag="f1", admission_id="adm-1", sub_type="add",
                       qq_group_id="200", qq_user="100", vrc_group_id=GROUP,
                       vrc_user_id="usr_a", steps=steps_of(cfg),
                       shortfall=(EvidenceKind.OWNERSHIP,), needed=(), cfg_digest="d")
        self.assertIn("ownership", short.preview())


class NeededRolesTests(unittest.TestCase):
    """宣告需要的角色 = 配置要加的 + 入组自动授予的基线。"""

    def test_config_and_baseline_are_both_declared(self):
        cfg = make_config(auto_roles={"add": ["grol_a"], "remove": []})
        snap = snapshot([{"id": "grol_base", "name": "B", "isAddedOnJoin": True},
                         {"id": "grol_plain", "name": "P", "isAddedOnJoin": False}])
        self.assertEqual(intent.needed_roles(cfg, snap), ("grol_a", "grol_base"))

    def test_unknown_baseline_does_not_claim_extra_roles(self):
        """基线未知时只取配置，不按"没写就是不自动授予"猜。"""
        cfg = make_config(auto_roles={"add": ["grol_a"], "remove": []})
        snap = snapshot([{"id": "grol_a", "name": "A"},
                         {"id": "grol_base", "name": "B", "isAddedOnJoin": True}])
        self.assertEqual(intent.needed_roles(cfg, snap), ("grol_a",))

    def test_no_snapshot_at_all_still_declares_the_config(self):
        cfg = make_config(auto_roles={"add": ["grol_a"], "remove": ["grol_b"]})
        # 撤销的角色不需要"宣告需要"，它只出现在步骤里。
        self.assertEqual(intent.needed_roles(cfg), ("grol_a",))


class DigestTests(unittest.TestCase):
    def test_each_decision_input_changes_the_digest(self):
        base = make_config(auto_roles={"add": ["grol_a"], "remove": []})
        digest = intent.cfg_digest(base)
        self.assertEqual(digest, intent.cfg_digest(make_config(
            auto_roles={"add": ["grol_a"], "remove": []})))
        changes = (
            {"enforce_mode": "audit"},
            {"binding_mode": "B2"},
            {"review_channel": ["999"]},
            {"auto_roles": {"add": ["grol_a", "grol_b"], "remove": []}},
        )
        for change in changes:
            values = {"auto_roles": {"add": ["grol_a"], "remove": []}}
            values.update(change)
            with self.subTest(change=change):
                self.assertNotEqual(intent.cfg_digest(make_config(**values)), digest)


class ReviewTargetTests(unittest.TestCase):
    def test_empty_channel_falls_back_to_the_source_group(self):
        self.assertEqual(intent.review_targets(make_config(), "200"), ("200",))

    def test_configured_channels_are_all_used(self):
        cfg = make_config(review_channel=["888", "999"])
        self.assertEqual(intent.review_targets(cfg, "200"), ("888", "999"))


class BuildIntentTests(unittest.TestCase):
    def test_intent_carries_identity_steps_and_digest(self):
        cfg = make_config(auto_roles={"add": ["grol_a"], "remove": ["grol_b"]})
        snap = snapshot([{"id": "grol_base", "name": "B", "isAddedOnJoin": True}])
        built = intent.build_intent(
            flag="f1", admission_id="adm-1", sub_type="add", qq_group_id="200",
            qq_user="100", vrc_group_id=GROUP, vrc_user_id="usr_a", cfg=cfg, snapshot=snap,
            shortfall=[EvidenceKind.MEMBERSHIP])
        self.assertEqual((built.flag, built.admission_id, built.sub_type),
                         ("f1", "adm-1", "add"))
        self.assertEqual(built.qq_user, "100")
        self.assertEqual(built.needed, ("grol_a", "grol_base"))
        self.assertEqual(built.shortfall, (EvidenceKind.MEMBERSHIP,))
        self.assertEqual(built.cfg_digest, intent.cfg_digest(cfg))
        self.assertEqual(built.steps[0].params, {"flag": "f1", "sub_type": "add"})

    def test_unresolved_identity_is_allowed_inside_the_intent(self):
        """解析失败也要能组装意图——否则"推到人工"那一步没有东西可推。"""
        built = intent.build_intent(
            flag="f1", admission_id="adm-1", sub_type="add", qq_group_id="200",
            qq_user="100", vrc_group_id=None, vrc_user_id=None, cfg=make_config())
        self.assertIsNone(built.vrc_user_id)
        self.assertIsNone(built.vrc_group_id)
        self.assertIn("未解析", built.preview())


if __name__ == "__main__":
    unittest.main()
