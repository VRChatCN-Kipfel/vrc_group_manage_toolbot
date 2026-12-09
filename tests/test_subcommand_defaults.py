"""子命令默认行为契约。

规则：不带子命令触发时，**不得产生任何副作用**。只读的 list 可以作默认，
但会改动远端状态的动作（set / add / edit / del）绝不能被隐式触发。

这里用 AST 静态检查，而不是拉起整个插件：命令模块依赖 NoneBot 运行时，
静态约束反而更像“契约”，改坏了会立刻报出来。
"""

import ast
from pathlib import Path
import re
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


def _grole_table_names():
    """从 GROLE_HELP 结构化表里取出子命令名。

    白名单现在是这张表推导出来的，所以直接读表比正则匹配字面量可靠。
    """
    source = _module_source("group_roles")
    tree = ast.parse(source)
    node = next((n for n in tree.body
                 if isinstance(n, ast.Assign)
                 and getattr(n.targets[0], "id", None) == "GROLE_HELP"), None)
    if node is None:
        raise AssertionError("未找到 GROLE_HELP 定义")
    names = set()
    for call in ast.walk(node):
        if (isinstance(call, ast.Call)
                and getattr(call.func, "id", None) == "Subcommand"
                and call.args
                and isinstance(call.args[0], ast.Constant)):
            names.add(call.args[0].value)
    return names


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
        """grole 的子命令表必须覆盖实际实现的每个分支。

        漏一个就会把该子命令当成群目标去解析，直接报“目标格式无效”——
        new/edit/del 就曾因此不可用。白名单现在由 GROLE_HELP 推导，
        所以直接核对那张家表与实际分派是否一致。
        """
        source = _module_source("group_roles")
        tree = ast.parse(source)

        # 白名单是推导的：_SUBCOMMANDS = frozenset(s.name for s in GROLE_HELP.subcommands)
        whitelist = next((n for n in ast.walk(tree)
                          if isinstance(n, ast.Assign)
                          and getattr(n.targets[0], "id", None) == "_SUBCOMMANDS"), None)
        self.assertIsNotNone(whitelist, "未找到 _SUBCOMMANDS 定义")
        seg = ast.get_source_segment(source, whitelist)
        self.assertIn("GROLE_HELP.subcommands", seg,
                      "白名单应从子命令表推导，而不是另写字面量")

        table = _grole_table_names()
        self.assertTrue({"new", "edit", "del"} <= table)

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

        missing = {h for h in handled if h not in table}
        self.assertEqual(missing, set(),
                         f"这些子命令没进子命令表，会被当成群目标：{sorted(missing)}")
        # 表里的每一项都应有对应实现分支（set 是显式拒绝，单独判）。
        unused = table - handled - {"set"}
        self.assertEqual(unused, set(), f"子命令表里有未实现的分支：{sorted(unused)}")
        self.assertTrue({"new", "edit", "del"} <= table)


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

    def test_no_duplicate_role_read_registration(self):
        """角色读取只能有一条注册路径。

        vrc_adapter 里曾另有一条 get_group_roles，与 group_roles 的
        grole__roles_list 路由相同，但 action 是 assign——既重复又会绕过
        read 节点。删掉后加此断言防回归。
        """
        adapter = (ROOT / "services/vrc_adapter.py").read_text(encoding="utf-8")
        tree = ast.parse(adapter)
        reads = next((n for n in ast.walk(tree)
                      if isinstance(n, ast.Assign)
                      and getattr(n.targets[0], "id", None) == "READS"), None)
        self.assertIsNotNone(reads, "未找到 READS")
        keys = set()
        for node in ast.walk(reads.value):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                keys.add(node.value)
        self.assertNotIn("get_group_roles", keys,
                         "角色读取不应在 vrc_adapter 重复注册")


class NoReversePermissionNodeTests(unittest.TestCase):
    """不得再引入「授予即禁止」的反向权限节点。

    vrc.access.blocked 曾经存在：true 时拒绝全部动作。它与其他节点同处
    vrc.* 命名空间，于是 `/lp ... vrc.* true` 这种最自然的批量授权会把
    用户误拉黑，且被拉黑后连 #bot 都被拒，无法自救。

    封禁应当用 LuckPerms 的负权限（`vrc.* false`），那是引擎原生的否定
    语义，不会与正向授权混淆。
    """

    def test_no_restriction_node_constant(self):
        """不得再以常量或注册节点的形式引入该节点。

        只查代码不查注释：authorization.py 里特意保留了说明为何移除它的
        注释，那是给维护者看的，不该被当成违规。
        """
        source = (ROOT / "services/authorization.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        # 不得有名为 RESTRICTION_NODE 的赋值
        assigned = {getattr(n.targets[0], "id", None)
                    for n in ast.walk(tree) if isinstance(n, ast.Assign)}
        self.assertNotIn("RESTRICTION_NODE", assigned)
        # 不得作为 register_node 的参数出现
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "register_node":
                for arg in node.args:
                    with self.subTest(arg=getattr(arg, "value", None)):
                        self.assertNotEqual(getattr(arg, "value", None), "vrc.access.blocked")

    def test_every_registered_node_is_positive_semantics(self):
        """注册的节点全部是「授予即放行」，命名上也不该暗示反向语义。"""
        source = (ROOT / "services/authorization.py").read_text(encoding="utf-8")
        registered = re.findall(r'Action\("(vrc\.[\w.]+)"', source)
        self.assertTrue(registered, "未找到任何注册节点")
        for node in registered:
            with self.subTest(node=node):
                lowered = node.lower()
                for bad in ("block", "deny", "forbid", "restrict"):
                    self.assertNotIn(bad, lowered,
                                     f"节点 {node} 的命名暗示反向语义，容易被误授予")

    def test_authorization_queries_only_the_action_node(self):
        """授权路径只查目标节点一次，不再有前置的限制检查。"""
        source = (ROOT / "services/authorization.py").read_text(encoding="utf-8")
        calls = re.findall(r'check_permission_result\(bot, event, ([^)]+)\)', source)
        self.assertEqual(len(calls), 1, f"预期只有一次权限查询，实际：{calls}")
        self.assertIn("action.node", calls[0])


if __name__ == "__main__":
    unittest.main()
