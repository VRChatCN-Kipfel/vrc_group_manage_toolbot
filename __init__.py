"""VRChat 群组管理插件。

包根即插件本体：命令注册与生命周期都在这里定义，宿主只需加载本包。

宿主用法（本仓库 bot.py 与外部运行时一致）：

    plugin = load_package(path)     # 或 nonebot.load_plugin("包名")
    plugin.install_lifecycle(driver)

`install_lifecycle` 幂等，重复调用不会重复登记钩子。
"""

from nonebot import require

# 服务层在导入期即 require 这些插件，必须先声明，避免加载顺序问题。
require("nonebot_plugin_localstore")
require("nonebot_plugin_apscheduler")
require("nonebot_plugin_onebot_luckperms")

# ── 命令注册 ────────────────────────────────────────────────────────────
# 各命令模块在顶层调用 on_command，导入即完成注册（NoneBot 惯例）。
from .plugins import (  # noqa: E402,F401
    config_manager,
    group_admin,
    group_bind,
    group_manager,
    group_roles,
    user_bind,
)

# ── 生命周期 ────────────────────────────────────────────────────────────
_vrc_ws = None


async def start_vrc_ws():
    """启动 VRChat WebSocket 监听。

    独立任务，不等待握手，不发送业务通知。
    """
    global _vrc_ws
    from .services.vrc_adapter import get_vrc_core
    from .utils.VRC.vrc_ws import VRCWebSocket

    if _vrc_ws is None:
        _vrc_ws = VRCWebSocket(get_vrc_core())
    _vrc_ws.start()


async def shutdown_all():
    """按依赖顺序释放本插件持有的资源。

    顺序不可调换：先停 WS，再停 Core（含在途最终发送收齐），最后 HTTP 客户端。
    NoneBot 关闭钩子按注册逆序执行，这里手动串联以固定顺序。
    """
    global _vrc_ws
    from .services.vrc_adapter import close_vrc_core
    from .utils import get_vrc_client

    try:
        try:
            if _vrc_ws is not None:
                await _vrc_ws.close()
                _vrc_ws = None
        finally:
            await close_vrc_core()
    finally:
        await get_vrc_client().close()


def install_lifecycle(driver) -> bool:
    """把本插件的启动/关闭钩子登记到给定 driver。

    幂等：同一 driver 重复调用只登记一次，返回 False 表示已安装。
    标记挂在 driver 实例上，不与全局状态耦合，便于测试与多实例场景。
    """
    if getattr(driver, "_vrc_toolbot_lifecycle_installed", False):
        return False
    driver._vrc_toolbot_lifecycle_installed = True
    driver.on_startup(start_vrc_ws)
    driver.on_shutdown(shutdown_all)
    return True


__all__ = ["install_lifecycle", "start_vrc_ws", "shutdown_all"]
