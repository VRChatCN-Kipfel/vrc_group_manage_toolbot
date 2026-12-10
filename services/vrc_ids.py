"""VRChat 对象 ID 的形状。配置层、执行层、适配层共用这一份。

三处各写一份正则已经出过一次事故：配置接受 `grol_abc!`（只查了前缀、长度、空白），
执行时被 `[A-Za-z0-9-]{1,128}` 判为「角色ID格式无效」。结果是配置看着合法，而每个
申请都在加角色那一步失败。

形状：前缀 + 1 至 128 个字母、数字或连字符。
"""

import re

_BODY = r"[A-Za-z0-9-]{1,128}"


def is_id(value, prefix: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(prefix + _BODY, value))


def role_id(value) -> bool:
    return is_id(value, "grol_")
