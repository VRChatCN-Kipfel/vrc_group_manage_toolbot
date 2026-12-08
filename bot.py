"""独立运行入口（开发调试用）。

本仓库同时是插件包，可被其他 NoneBot 运行时以 ``load_plugin`` 加载；
本文件用于单独启动调试。

NoneBot 用「文件路径相对于 cwd」推导插件模块名（见 path_to_module_name），
因此本文件先把 cwd 上移到父目录再初始化，否则子插件会被识别成
``plugins.xxx`` 而导致包内相对导入越界。

注意：cwd 同时决定 .env 与 localstore 的数据目录，上移后它们落在
父目录下，与「以本包为插件运行」的语义一致。
"""

import os
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent
_PARENT = _PKG_DIR.parent

# 必须早于 nonebot.init()：插件模块名与配置/数据目录都由 cwd 决定。
os.chdir(_PARENT)

import sys  # noqa: E402

if str(_PARENT) not in sys.path:
    sys.path.insert(0, str(_PARENT))

import nonebot  # noqa: E402
from nonebot.adapters.onebot.v11 import Adapter  # noqa: E402

nonebot.init()
driver = nonebot.get_driver()
driver.register_adapter(Adapter)

# 包根 __init__.py 会 require 库插件、加载子插件、登记生命周期钩子。
nonebot.load_plugin("vrc_group_manage_toolbot")

app = nonebot.get_app()

if __name__ == "__main__":
    nonebot.run()
