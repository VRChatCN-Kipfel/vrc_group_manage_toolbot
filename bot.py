"""统一启动入口，同时供命令行和 ASGI 的 bot:app 使用。

本文件只是启动器：初始化 NoneBot、注册适配器、加载库插件，
然后把生命周期交给插件包的 `install_lifecycle`。

命令注册与 VRC WebSocket 启停的权威都在包根 `__init__.py`，
此处不重复定义，避免两套实现漂移。
"""

import importlib.util
import sys
from pathlib import Path

import nonebot
from nonebot.adapters.onebot.v11 import Adapter

# 服务和插件依赖全局 Driver，必须先完成初始化。
nonebot.init()
driver = nonebot.get_driver()
driver.register_adapter(Adapter)


def load_toolbot_package():
    """把仓库根作为插件包加载。

    目录名含连字符，不能直接 import，因此用 spec 指定合法模块名。
    包内使用相对导入，加载后 `services`/`utils` 均按子包解析。
    """
    root = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(
        "vrc_group_manage_toolbot",
        root / "__init__.py",
        submodule_search_locations=[str(root)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("无法构造插件包 spec")
    module = importlib.util.module_from_spec(spec)
    sys.modules["vrc_group_manage_toolbot"] = module
    spec.loader.exec_module(module)
    return module


# 库插件先于业务包：业务包在导入期即 require 它们。
nonebot.load_plugin("nonebot_plugin_localstore")
nonebot.load_plugin("nonebot_plugin_apscheduler")
nonebot.load_plugin("nonebot_plugin_htmlkit")
nonebot.load_plugin("nonebot_plugin_onebot_luckperms")

# 业务包：命令注册在导入时完成，生命周期由 install_lifecycle 登记。
toolbot = load_toolbot_package()
toolbot.install_lifecycle(driver)

# 调度器启停由 nonebot-plugin-apscheduler 管理，不再重复注册钩子。
app = nonebot.get_app()

if __name__ == "__main__":
    nonebot.run()
