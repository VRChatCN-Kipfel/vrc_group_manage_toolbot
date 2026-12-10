"""准入域的词表。依赖链最底层：只定义枚举，不导入任何本地模块。

为什么是 `class X(str, Enum)` 而不是 `StrEnum`：`requires-python` 是
`>=3.10`，而 `StrEnum` 到 3.11 才有。基类必须是 `str` 而不是单独的
`Enum`——只有这样 `json.dumps` 才会把它当字符串写出，否则
`GroupConfig._save()` 里的 `json.dumps(model_dump())` 会抛
`TypeError: Object of type ... is not JSON serializable`。

本文件按需增长：每个阶段只加它真正开始用的词。写进来却没人读的枚举
不是"预留"，是读代码的人要花时间排除的噪声。
"""

from enum import Enum


class ParseKind(str, Enum):
    """入群申请里那行自由文本的解析结果。

    四个值是四种不同的后续动作，所以必须分开记，不能合并成一个 bool：

    - `OK`        解析出一个 `usr_`，可以继续往下走
    - `MISSING`   全篇没有 `usr_`。本人没填，或者填了跟 ID 无关的话
    - `AMBIGUOUS` 出现多个**不同**的 `usr_`。不知道该信哪个——绝不"取第一个"
    - `UNPARSED`  出现了链接形状但过不了严格校验。可能是指向别处的链接
    """

    OK = "ok"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"
    UNPARSED = "unparsed"
