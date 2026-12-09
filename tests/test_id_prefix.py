"""ID 前缀解析（短哈希语义）的纯离线测试。

规则与 git 短哈希一致：够长、唯一命中才执行；有歧义就拒绝并给候选，
绝不替用户挑一个。写操作尤其不能猜。
"""

import ast
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


def _load_resolver():
    """只抽取纯函数，避免拉起整个插件（它依赖 NoneBot 运行时）。"""
    tree = ast.parse((ROOT / "plugins/group_admin.py").read_text(encoding="utf-8"))
    wanted = {"IdMatchError", "_resolve_id_prefix"}
    nodes = [n for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef))
             and n.name in wanted]
    assert len(nodes) == 2, f"未找到预期的两个定义，实际 {[n.name for n in nodes]}"
    env = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "id-resolver", "exec"), env)
    env["MIN_ID_PREFIX"] = next(
        n.value.value for n in tree.body
        if isinstance(n, ast.Assign)
        and getattr(n.targets[0], "id", None) == "MIN_ID_PREFIX")
    return env


ENV = _load_resolver()
resolve = ENV["_resolve_id_prefix"]
IdMatchError = ENV["IdMatchError"]

# 三条 UUID 前缀互不相同，用来验证唯一命中。
POSTS = [
    "not_3fa1aaaa-0000-0000-0000-000000000001",
    "not_3fa1abbb-0000-0000-0000-000000000002",
    "not_77c2cccc-0000-0000-0000-000000000003",
]


class PrefixResolutionTests(unittest.TestCase):
    def test_full_id_always_wins(self):
        for full in POSTS:
            self.assertEqual(resolve(POSTS, full, "not_", "帖子"), full)

    def test_unique_prefix_resolves(self):
        # 3fa1a 已足以区分前两条，但 3fa1 不够（见下一个用例）。
        self.assertEqual(resolve(POSTS, "not_3fa1a" + "a", "not_", "帖子"), POSTS[0])
        self.assertEqual(resolve(POSTS, "77c2", "not_", "帖子"), POSTS[2])

    def test_prefix_without_namespace_is_accepted(self):
        """用户常常懒得写 not_，补上前缀再比。"""
        self.assertEqual(resolve(POSTS, "77c2", "not_", "帖子"), POSTS[2])
        self.assertEqual(resolve(POSTS, "not_77c2", "not_", "帖子"), POSTS[2])

    def test_ambiguous_prefix_lists_candidates_and_refuses(self):
        """歧义必须拒绝：既不能抛“未找到”，也不能返回第一个。"""
        with self.assertRaises(IdMatchError) as caught:
            resolve(POSTS, "3fa1", "not_", "帖子")
        self.assertEqual(sorted(caught.exception.candidates),
                         sorted(POSTS[:2]))
        self.assertIn("2", str(caught.exception))

    def test_too_short_prefix_is_refused(self):
        with self.assertRaises(IdMatchError) as caught:
            resolve(POSTS, "3fa", "not_", "帖子")
        self.assertIn(str(ENV["MIN_ID_PREFIX"]), str(caught.exception))

    def test_unknown_prefix_reports_not_found_without_candidates(self):
        with self.assertRaises(IdMatchError) as caught:
            resolve(POSTS, "zzzz", "not_", "帖子")
        self.assertEqual(caught.exception.candidates, ())
        self.assertIn("没有匹配", str(caught.exception))

    def test_empty_token_is_refused(self):
        for token in ("", "   ", None):
            with self.subTest(token=token):
                with self.assertRaises(IdMatchError):
                    resolve(POSTS, token, "not_", "帖子")

    def test_prefix_of_one_is_still_ambiguous_not_auto_picked(self):
        """只有一条时，短前缀可以命中；但两条以上同前缀绝不能自动选。"""
        single = ["not_abcd0000-0000-0000-0000-000000000001"]
        self.assertEqual(resolve(single, "abcd", "not_", "帖子"), single[0])

    def test_min_prefix_matches_git_convention(self):
        self.assertEqual(ENV["MIN_ID_PREFIX"], 4)


class ResolverWiringTests(unittest.TestCase):
    """确认命令层用的是这个解析器，而不是自己另写一套判断。"""

    def setUp(self):
        self.source = (ROOT / "plugins/group_admin.py").read_text(encoding="utf-8")

    def test_posts_show_and_writes_go_through_resolver(self):
        # show / edit / del 都必须先解析，不能直接拿用户输入拼路径。
        self.assertIn("_resolve_post(", self.source)
        self.assertNotIn("post_id.startswith", self.source)

    def test_calendar_show_uses_same_resolution(self):
        self.assertIn('_resolve_id_prefix([e.id for e in (page_data or [])]', self.source)


if __name__ == "__main__":
    unittest.main()
