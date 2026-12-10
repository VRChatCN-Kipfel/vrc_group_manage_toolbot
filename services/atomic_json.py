"""原子写入的 JSON 读写，供三个运行时 store 共用。

三处各写一遍「tmp 文件 + os.replace」本来就是三份会各自走样的代码，再加上序列化
库的选择，集中到一处才不会出现「这个 store 用 A、那个用 B」。顺带把「先序列化再
动文件」这个次序固定下来：坏数据要在碰到文件之前就抛。

**对外格式与 stdlib 逐字节相同。** 有测试钉住
`orjson.OPT_INDENT_2` == `json.dumps(ensure_ascii=False, indent=2)`，
所以换库不会改动任何已经落盘的文件，回退也只是改回来，不需要数据迁移。

一处行为差异必须记住：**NaN / Infinity 会被静默写成 `null`**，而 stdlib 会写成
非法的 `NaN`（读不回来）。我们的记录里只有来自 `time.time()` 的时间戳、字符串、
整数与 None，理论上不会出现这种情况；真要出现也是"早一点坏"而不是"悄悄坏"。
"""

import os
from pathlib import Path

import orjson

_OPTIONS = orjson.OPT_INDENT_2


def loads(raw):
    """bytes 或 str → Python 对象。"""
    return orjson.loads(raw)


def dumps(value) -> bytes:
    return orjson.dumps(value, option=_OPTIONS)


def read(path):
    """读一个 JSON 文件；不存在返回 None。

    其余错误照常抛出：调用方一律要求"读坏了就失败"，不能退化成空数据。
    """
    path = Path(path)
    if not path.exists():
        return None
    return loads(path.read_bytes())


def write(path, value):
    """原子替换写。中途失败时原文件仍是完整的旧内容。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先序列化：不可序列化的值在这里就抛，文件还没被碰过。
    payload = dumps(value)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_bytes(payload)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
