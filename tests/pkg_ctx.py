"""测试辅助：为包内模块提供加载上下文。

仓库根即包根，包内模块使用相对导入（`from ..utils import ...`）。
测试若用 `spec_from_file_location` 直接加载单文件，必须给它正确的
`__package__` 与父包链，否则相对导入无法解析。
"""

import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = "vrc_group_manage_toolbot"

_SUBDIRS = ("", "services", "utils", "utils/VRC", "plugins")


def ensure_packages() -> None:
    """补齐包骨架，使相对导入可解析。"""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    for sub in _SUBDIRS:
        name = PKG if not sub else f"{PKG}.{sub.replace('/', '.')}"
        if name in sys.modules:
            continue
        module = types.ModuleType(name)
        module.__path__ = [str(ROOT / sub) if sub else str(ROOT)]
        module.__package__ = name
        sys.modules[name] = module


def load(relative: str):
    """按包内相对路径加载模块，返回模块对象。"""
    ensure_packages()
    path = ROOT / relative
    if path.suffix != ".py":
        path = path.with_suffix(".py")
    if not path.exists():
        raise FileNotFoundError(f"模块文件不存在: {path}")

    dotted = f"{PKG}." + ".".join(path.relative_to(ROOT).with_suffix("").parts)
    spec = importlib.util.spec_from_file_location(dotted, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为 {path} 构造 spec")
    module = importlib.util.module_from_spec(spec)
    sys.modules[dotted] = module
    spec.loader.exec_module(module)
    return module


def load_stubbed(relative: str, stubs: dict):
    """加载模块，加载期间替换掉外部依赖，**加载后仍登记在 sys.modules**。

    `patch.dict` 退出时会把期间新登记的点分名一并移除。若后续模块需要相对
    导入这个文件，就会重新执行它——而那时替身已经没了，导入直接失败。所以这里
    补一次登记，让"加载时用替身、之后复用同一份模块"成立。
    """
    from unittest.mock import patch

    with patch.dict(sys.modules, dict(stubs)):
        module = load(relative)
    path = ROOT / relative
    if path.suffix != ".py":
        path = path.with_suffix(".py")
    sys.modules[f"{PKG}." + ".".join(path.relative_to(ROOT).with_suffix("").parts)] = module
    return module

def spec_for(relative: str):
    """返回带正确点分名的 spec，供测试自行 module_from_spec。

    relative 形如 "services/group_target.py"。
    """
    ensure_packages()
    path = ROOT / relative
    if not path.exists():
        raise FileNotFoundError(f"模块文件不存在: {path}")
    dotted = f"{PKG}." + ".".join(path.relative_to(ROOT).with_suffix("").parts)
    spec = importlib.util.spec_from_file_location(dotted, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为 {path} 构造 spec")
    return spec

def alias(mapping: dict) -> dict:
    """把短包名（services.* / utils.*）同时登记到真实点分名下。

    包内模块用相对导入，延迟导入时按真实点分名查找；测试若只注册短名，
    会绕过替身加载真实模块。此函数补齐长名键，短名保留兼容原断言。
    """
    out = dict(mapping)
    for key, value in mapping.items():
        if key == "services" or key.startswith("services.") \
                or key == "utils" or key.startswith("utils."):
            out[f"{PKG}.{key}"] = value
    return out
