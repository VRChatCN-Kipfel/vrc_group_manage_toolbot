"""三个 store 共用的 JSON 读写。

最关键的一条是**格式钉住**：`orjson.OPT_INDENT_2` 的输出必须与
`json.dumps(..., ensure_ascii=False, indent=2)` 逐字节相同。换序列化库不是换文件
格式——一旦哪天不同了，这个用例会先失败，而不是让所有人的数据文件被悄悄重写。
"""

import json
import tempfile
import unittest
from pathlib import Path

import pkg_ctx as _pkg_ctx

atomic_json = _pkg_ctx.load("services/atomic_json.py")

# 与 admission_store._pending_to_dict 同构的一份真实记录。
SAMPLE = {
    "pending": {
        "f1": {
            "flag": "f1", "sub_type": "add", "qq_group_id": "200", "qq_user": "100",
            "comment_raw": "我的 ID 是 usr_a", "received_at": 1700000000.5,
            "review_channel": ["200"], "state": "approved", "approved_at": 1700000001.0,
            "observation": None, "disposition": "manual_client", "claim": None,
            "rejected_reason": None,
            "parsed": {"kind": "ok", "vrc_user_id": "usr_a", "source_kind": "other"},
        },
    },
    "admissions": {
        "a1": {
            "admission_id": "a1", "qq_group_id": "200", "qq_user": "100",
            "vrc_group_id": "grp_g", "vrc_user_id": "usr_a", "state": "active",
            "link": "confirmed", "linked_flag": "f1", "created_at": 1.0,
            "joined_at": 2.0, "operator_id": None, "entry_path": "unknown",
            "granted_roles": [{"role_id": "grol_a", "op": "add", "at": 10.0}],
            "needed_roles": ["grol_a"],
            "steps": [{"seq": 0, "action": "qq_admit", "status": "succeeded",
                       "reason": None, "observed": None, "at": 10.0}],
            "revoked_at": None, "end_reason": None,
        },
    },
}


class FormatTests(unittest.TestCase):
    def test_output_is_byte_identical_to_the_stdlib_layout(self):
        """换库不改文件格式：已经落盘的文件不需要迁移。"""
        expected = json.dumps(SAMPLE, ensure_ascii=False, indent=2).encode()
        self.assertEqual(atomic_json.dumps(SAMPLE), expected)

    def test_only_whitespace_differs_without_indentation(self):
        # 紧凑模式下 orjson 不写 ": " 后的空格。三个 store 都用缩进写，所以不受影响；
        # 记在这里是为了别人别把它当成 bug。
        compact = json.dumps({"a": 1}, ensure_ascii=False).encode()
        self.assertEqual(compact, b'{"a": 1}')
        self.assertEqual(atomic_json.dumps({"a": 1}),
                         b'{\n  "a": 1\n}')

    def test_enum_members_serialise_as_their_value(self):
        from enum import Enum

        class Status(str, Enum):
            ACTIVE = "active"

        self.assertEqual(atomic_json.dumps({"s": Status.ACTIVE}),
                         b'{\n  "s": "active"\n}')

    def test_nan_is_written_as_null(self):
        """与 stdlib 的真实差异：stdlib 会写出非法的 NaN。"""
        self.assertEqual(atomic_json.dumps({"x": float("nan")}),
                         b'{\n  "x": null\n}')

    def test_round_trip(self):
        self.assertEqual(atomic_json.loads(atomic_json.dumps(SAMPLE)), SAMPLE)


class FileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="atomic-json-", dir="D:/.cache")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "nested" / "data.json"

    def test_missing_file_is_none_not_an_error(self):
        self.assertIsNone(atomic_json.read(self.path))

    def test_write_creates_parents_and_round_trips(self):
        atomic_json.write(self.path, SAMPLE)
        self.assertEqual(atomic_json.read(self.path), SAMPLE)
        # 没有留下临时文件。
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["data.json"])

    def test_files_written_by_the_stdlib_are_still_readable(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(SAMPLE, ensure_ascii=False, indent=2),
                             encoding="utf-8")
        self.assertEqual(atomic_json.read(self.path), SAMPLE)

    def test_unserialisable_value_leaves_the_old_file_intact(self):
        atomic_json.write(self.path, {"keep": True})
        with self.assertRaises(TypeError):
            atomic_json.write(self.path, {"bad": {1, 2}})
        self.assertEqual(atomic_json.read(self.path), {"keep": True})

    def test_reading_a_corrupt_file_raises(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(b"{broken")
        with self.assertRaises(Exception):
            atomic_json.read(self.path)


if __name__ == "__main__":
    unittest.main()
