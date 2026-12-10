"""权限节点与命令的对应关系。

教训：这四个命令曾只写了权限节点、adapter 端点和 README，plugin 层漏了，
于是文档写着能用、实际敲出来没反应。这类「缺一半」的改动很难在单测里
暴露——节点能注册、端点能通、README 也更新了，唯独少一个 handler。

本文件把「节点 → 命令」的对应关系钉死。
"""

import ast
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]

# 这些 action 由其它命令复用或属于内部行为，不需要同名命令。
# 任何新增的例外都必须在这里显式登记，并写清理由。
NOT_A_COMMAND = {
    "bind_force": "由 #bind 的强制流程触发，没有独立命令",
    "gdelannounce": "已并入 #gannounce del",
    "groups_lookup": "由 #bindgroup 内部使用",
    "group_lookup": "#bindgroup 内部解析公开群短码",
}

# 命令名与 action 名不同的映射（命令 → 它主要使用的 action）。
COMMAND_ACTIONS = {
    "iannounce": "ians",
    "instances": "instances",
    "whereis": "whereis",
    "whois": "whois",
    "vrcCheck": "vrcCheck",
    "vrclLogin": "vrclLogin",
    "2fa": "2fa",
    "bindinfo": "bindinfo",
    "bind": "bind",
    "confirm": "confirm",
    "unbind": "unbind",
    "bindgroup": "bindgroup_manage",
    "welcome": "welcome",
    "bot": "bot",
    "gmembers": "gmembers",
    "ginvite": "ginvite",
    "gkick": "gkick",
    "gban": "gban",
    "gunban": "gunban",
    "gbans": "gbans",
    "ginvites": "ginvites",
    "gsearch": "gsearch",
    "guninvite": "guninvite",
    "grequests": "grequests",
    "gaccept": "gaccept",
    "greject": "greject",
    "gjoinpass": "gjoinpass",
    "gjoinreject": "gjoinreject",
    "gjoinlist": "gjoinlist",
    "gjoinlog": "gjoinlog",
    "gjoinrecover": "gjoinrecover",
    "gannounce": "gannounce",
    "gaudit": "gaudit",
    "gposts": "gposts",
    "gcal": "gcal",
    "grole": "grole",
    "gcreate": "gcreate",
    "gclose": "gclose",
}

# 早于 CommandHelp 机制实现的子命令，动作名不体现在表里。
# 它们确实有实现（见 plugins/group_bind.py），登记在此以免被误判为遗漏。
LEGACY_SUBCOMMAND_ACTIONS = {
    "bindgroup_read": "#bindgroup read 分支",
    "welcome_set": "#welcome set 分支",
}


def _actions():
    source = (ROOT / "services/authorization.py").read_text(encoding="utf-8")
    return set(re.findall(r'^\s*"(\w+)": Action\(', source, re.M))


def _subcommand_actions():
    """从 CommandHelp 的表里收集所有子命令 action。

    多子命令命令的每个分支都有自己的节点（如 #gcal add 用 gcal_add），
    它们不会出现在 COMMAND_ACTIONS 里，但同样是有实现的。
    """
    found = set()
    for f in (ROOT / "plugins").glob("*.py"):
        found.update(re.findall(r'Subcommand\("\w+", "(\w+)"',
                                f.read_text(encoding="utf-8")))
    return found


def _commands():
    names = set()
    for f in (ROOT / "plugins").glob("*.py"):
        for m in re.finditer(r'on_command\("(\w+)"',
                             f.read_text(encoding="utf-8")):
            names.add(m.group(1))
    return names


class CommandCoverageTests(unittest.TestCase):
    def test_every_action_has_a_command_or_a_documented_exception(self):
        """每个 action 要么有命令（含子命令），要么在例外表里写明理由。"""
        actions = _actions()
        reachable = (set(COMMAND_ACTIONS.values()) | _subcommand_actions()
                     | set(LEGACY_SUBCOMMAND_ACTIONS))
        orphans = []
        for action in sorted(actions):
            if action in reachable or action in NOT_A_COMMAND:
                continue
            orphans.append(action)
        self.assertEqual(
            orphans, [],
            "这些 action 既没有命令也不在例外表里："
            f"{orphans}\n如果确实是内部行为，请加入 NOT_A_COMMAND 并写明理由；"
            "否则就是漏了 plugin 层实现。")

    def test_subcommand_actions_are_real_actions(self):
        """子命令表里的节点必须真的存在于授权表。"""
        actions = _actions()
        for action in sorted(_subcommand_actions()):
            with self.subTest(action=action):
                self.assertIn(action, actions)

    def test_mapped_commands_actually_exist(self):
        commands = _commands()
        for command, action in COMMAND_ACTIONS.items():
            with self.subTest(command=command):
                self.assertIn(command, commands, f"映射表里有 #{command}，但代码中不存在")
                self.assertIn(action, _actions(), f"#{command} 映射到不存在的 action {action}")

    def test_not_a_command_reasons_are_written(self):
        for action, reason in NOT_A_COMMAND.items():
            with self.subTest(action=action):
                self.assertTrue(reason.strip(), f"{action} 的例外理由为空")


class TheFourFormerlyMissingTests(unittest.TestCase):
    """这四个曾漏掉 handler，单独钉死。"""

    EXPECTED = {
        "gbans": "gbans",
        "ginvites": "ginvites",
        "gsearch": "gsearch",
        "guninvite": "guninvite",
    }

    def test_each_has_registration_and_handler(self):
        source = (ROOT / "plugins/group_admin.py").read_text(encoding="utf-8")
        for command in self.EXPECTED:
            with self.subTest(command=command):
                self.assertIn(f'on_command("{command}"', source)
                self.assertIn(f"@{command}_cmd.handle()", source)

    def test_guninvite_has_confirmation(self):
        """撤回邀请不可撤销，必须走二次确认。"""
        source = (ROOT / "plugins/group_admin.py").read_text(encoding="utf-8")
        self.assertIn('@guninvite_cmd.got("confirm")', source)
        self.assertIn("prepare_confirmation", source)

    def test_read_only_ones_make_no_write_calls(self):
        """三个只读命令不得调用任何写端点。"""
        source = (ROOT / "plugins/group_admin.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for name in ("handle_gbans", "handle_ginvites", "handle_gsearch"):
            func = next((n for n in ast.walk(tree)
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == name), None)
            self.assertIsNotNone(func, f"未找到 {name}")
            body = ast.get_source_segment(source, func)
            for write in ("prepare_confirmation", "revoke_", "create_", "update_", "delete_"):
                with self.subTest(command=name, write=write):
                    self.assertNotIn(write, body)


class SearchSemanticsTests(unittest.TestCase):
    """#gsearch 的接口不带 offset，必须在单次响应内本地分页。"""

    def test_search_does_not_claim_remote_pagination(self):
        source = (ROOT / "plugins/group_admin.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        func = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_gsearch")
        body = ast.get_source_segment(source, func)
        self.assertIn("offset", body)
        self.assertIn("本地分页", body)
        # 不能把 offset/页码传给搜索接口。
        self.assertNotIn("offset=", body)


if __name__ == "__main__":
    unittest.main()
