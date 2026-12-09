"""子命令默认行为契约。

规则：不带子命令触发时，**不得产生任何副作用**。只读的 list 可以作默认，
但会改动远端状态的动作（set / add / edit / del）绝不能被隐式触发。

这里用 AST 静态检查，而不是拉起整个插件：命令模块依赖 NoneBot 运行时，
静态约束反而更像“契约”，改坏了会立刻报出来。
"""

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]

# 各命令允许的默认子命令；未列出的命令表示必须显式给子命令。
READ_ONLY_DEFAULTS = {
    "gposts": "list",
    "gcal": "list",
    "grole": "list",
}

# 绝不允许成为默认值的动作：会改远端状态。
SIDE_EFFECT_SUBS = frozenset({
    "set", "add", "edit", "del", "new", "remove", "create", "update", "delete",
})


def _module_source(name):
    return (ROOT / f"plugins/{name}.py").read_text(encoding="utf-8")


class DefaultSubcommandTests(unittest.TestCase):
    def test_announce_has_no_default_action(self):
        """#gannounce 无子命令时必须只给用法，不能落到 set。"""
        source = _module_source("group_admin")
        tree = ast.parse(source)
        func = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_gannounce")
        text = ast.get_source_segment(source, func)

        # 不允许出现 `or "list"` 这种“无子命令就执行某个动作”的回落。
        self.assertNotIn('or "list"', text)
        # 必须显式拒绝空子命令。
        self.assertIn("if not sub:", text)
        # 旧的“有内容就当 set”的隐式分支不能再出现。
        self.assertNotIn('sub, tail = "set", remainder', text)

    def test_read_only_defaults_are_declared(self):
        """只读默认是允许的，但必须是我们审查过的那几个。"""
        source = _module_source("group_admin")
        for command, default in READ_ONLY_DEFAULTS.items():
            if command in {"gposts", "gcal"}:
                with self.subTest(command=command):
                    self.assertIn(
                        f'sub = (head[0].lower() if head else "") or "{default}"',
                        source)
        # 凡是给了默认值的，都不能是会改状态的动。
        for default in READ_ONLY_DEFAULTS.values():
            self.assertNotIn(default, SIDE_EFFECT_SUBS)

    def test_role_subcommands_cover_every_branch(self):
        """grole 的子命令白名单必须覆盖实际实现的每个分支。

        漏一个就会把该子命令当成群目标去解析，直接报“目标格式无效”——
        new/edit/del 就曾因此不可用。
        """
        source = _module_source("group_roles")
        tree = ast.parse(source)
        allowed = None
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign)
                    and getattr(node.targets[0], "id", None) == "_SUBCOMMANDS"):
                allowed = {
                    elt.value for elt in node.value.args[0].elts
                    if isinstance(elt, ast.Constant)
                }
        self.assertIsNotNone(allowed, "未找到 _SUBCOMMANDS 白名单")

        # 只收集对 kind 的比较，避免把 `confirm != "yes"` 之类的词也算进来。
        handled = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            left = node.left
            if not (isinstance(left, ast.Name) and left.id == "kind"):
                continue
            for comparator in node.comparators:
                if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
                    handled.add(comparator.value)
                elif isinstance(comparator, (ast.Set, ast.Tuple)):
                    for elt in comparator.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            handled.add(elt.value)

        missing = {h for h in handled if h not in allowed}
        self.assertEqual(missing, set(),
                         f"这些子命令没进白名单，会被当成群目标：{sorted(missing)}")
        # 白名单里的每一项都应有对应实现分支，否则是许了做不到的动作。
        unused = allowed - handled
        self.assertEqual(unused, set(), f"白名单里有未实现的分支：{sorted(unused)}")
        self.assertTrue({"new", "edit", "del"} <= allowed)


class RolePermissionSplitTests(unittest.TestCase):
    """角色命令按子命令拆成 read / assign / manage 三个节点。

    只拆命令层是不够的：OperationSpec 的 action 决定 Core 在“执行前”和
    “发送前”各查哪个节点。若仍写成 grole，拆分就是空转。
    """

    CRUD = {"create", "update", "delete"}
    ASSIGN = {"add", "remove"}

    def _action_map(self):
        # 注意：映射函数在 services/ 下，不在 plugins/。
        source = (ROOT / "services/group_roles.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if (isinstance(node, ast.FunctionDef)
                    and node.name == "_action_for_kind"):
                return ast.get_source_segment(source, node)
        return None

    def test_operation_spec_actions_are_per_kind(self):
        source = (ROOT / "services/group_roles.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        # role_operations 里不能再用字面量 "grole" 兜住所有 kind。
        func = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == "role_operations")
        body = ast.get_source_segment(source, func)
        self.assertNotIn('OperationSpec(_KEYS[kind], "grole"', body)
        self.assertIn("_action_for_kind(kind)", body)

    def test_kind_to_node_mapping(self):
        """读走 read、改归属走 assign、改定义走 manage，三者不能混。"""
        segment = self._action_map()
        self.assertIsNotNone(segment, "未找到 _action_for_kind")
        self.assertIn('"grole_manage"', segment)
        self.assertIn('"grole_read"', segment)
        # assign 节点沿用既有 action 名 grole。
        self.assertIn('"grole"', segment)

    def test_nodes_registered_in_authorization(self):
        source = (ROOT / "services/authorization.py").read_text(encoding="utf-8")
        for key in ('"grole_read"', '"grole"', '"grole_manage"'):
            with self.subTest(key=key):
                self.assertIn(key, source)
        # 三个节点对应的 vrc.* 名字也必须在。
        for node in ("vrc.group.roles.read", "vrc.group.roles.assign",
                     "vrc.group.roles.manage"):
            with self.subTest(node=node):
                self.assertIn(node, source)


if __name__ == "__main__":
    unittest.main()
