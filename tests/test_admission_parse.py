"""入群申请自由文本的解析规则。

只测纯函数：不涉及 IO、Core、NoneBot。这里断言的每一条都对应用户会真的
填出来的东西，或者设计里明确要挡的攻击形状。
"""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType


ROOT = Path(__file__).resolve().parents[1]

# 相对导入需要一个包上下文：把 services/ 挂成一个临时包。
_package = ModuleType("offline_admission")
_package.__path__ = [str(ROOT / "services")]
sys.modules[_package.__name__] = _package
for _name in ("admission_types", "admission_parse"):
    _spec = importlib.util.spec_from_file_location(
        f"offline_admission.{_name}", ROOT / "services" / f"{_name}.py")
    _module = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = _module
    _spec.loader.exec_module(_module)

parse = sys.modules["offline_admission.admission_parse"]
ParseKind = sys.modules["offline_admission.admission_types"].ParseKind

_UID = "usr_" + "0f5e2c1a-9b7d-4c33-8a1e-5d6f7b8c9a01"


class ParseIdentityTests(unittest.TestCase):
    def test_accepted_shapes(self):
        cases = (
            (_UID, "bare"),
            (f"https://vrchat.com/home/user/{_UID}", "url"),
            # 真人会写的话：ID 混在句子里。恰好一个就是没有歧义。
            (f"我的 ID 是 {_UID}", "other"),
            (f"{_UID} 这是我的主页", "other"),
            # 同一个 ID 写两遍不是歧义——只有**不同**的值才算。
            (f"{_UID}（{_UID}）", "other"),
            (f"  \n{_UID}\n  ", "bare"),
        )
        for text, source_kind in cases:
            with self.subTest(text=text):
                parsed = parse.parse_identity(text)
                self.assertIs(parsed.kind, ParseKind.OK)
                self.assertEqual(parsed.vrc_user_id, _UID)
                self.assertEqual(parsed.source_kind, source_kind)

    def test_missing_when_no_id_at_all(self):
        # 注意：任何带 `://` 的文本都走链接校验，所以"没填 ID"的判定只覆盖
        # 非链接形状的文本。链接但路径不对属于 UNPARSED，见下一个用例。
        for text in ("", "   ", "不知道", "我还没注册", "纯文字 12345"):
            with self.subTest(text=text):
                parsed = parse.parse_identity(text)
                self.assertIs(parsed.kind, ParseKind.MISSING)
                self.assertIsNone(parsed.vrc_user_id)

    def test_ambiguous_when_two_different_ids(self):
        other = "usr_" + "11111111-2222-3333-4444-555555555555"
        parsed = parse.parse_identity(f"{_UID} 或者 {other}")
        self.assertIs(parsed.kind, ParseKind.AMBIGUOUS)
        self.assertIsNone(parsed.vrc_user_id)

    def test_id_is_not_carved_out_of_a_longer_word(self):
        # `usr_` 出现在别的标识符中间时不算声明，否则一段无关文字也能"解析成功"。
        for text in ("notusr_abcd", "vusr_abcd", "usr_abcd_efgh"):
            with self.subTest(text=text):
                parsed = parse.parse_identity(text)
                self.assertIs(parsed.kind, ParseKind.MISSING)

    def test_link_shape_must_pass_strict_validation(self):
        """链接形状只认 https://vrchat.com/home/user/<usr_...>，别的都不算。

        这是设计里点名的攻击面：正则扣在整串上会放过 `https://evil.com/x/usr_abc`，
        而那种情况下"谁填的链接"与"链接指向谁"已经不是一回事。
        """
        rejected = (
            f"https://evil.com/x/{_UID}",
            f"http://vrchat.com/home/user/{_UID}",
            f"https://www.vrchat.com/home/user/{_UID}",
            f"https://vrchat.com:8443/home/user/{_UID}",
            f"https://vrchat.com/home/user/{_UID}?from=qq",
            f"https://vrchat.com/home/user/{_UID}#top",
            f"https://user:pass@vrchat.com/home/user/{_UID}",
            f"https://vrchat.com/home/user/{_UID}%00",
            f"https://vrchat.com\\home\\user\\{_UID}",
            f"https://vrchat.com/home/group/{_UID}",
            f"https://vrchat.com/home/user/notusrid",
            # 两个链接并存：不知道该信哪个，仍是失败。
            f"https://vrchat.com/home/user/{_UID} https://vrchat.com/home/user/usr_ffffffff",
        )
        for text in rejected:
            with self.subTest(text=text):
                parsed = parse.parse_identity(text)
                self.assertIs(parsed.kind, ParseKind.UNPARSED)
                self.assertIsNone(parsed.vrc_user_id)

    def test_non_string_input_is_unparsed(self):
        for value in (None, 123, ["usr_a"], b"usr_a"):
            with self.subTest(value=value):
                parsed = parse.parse_identity(value)
                self.assertIs(parsed.kind, ParseKind.UNPARSED)


if __name__ == "__main__":
    unittest.main()
