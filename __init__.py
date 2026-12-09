"""VRChat 群组管理插件。

包根即插件本体：命令注册、子插件加载与生命周期都在这里完成。
宿主只需 ``nonebot.load_plugin("vrc_group_manage_toolbot")``，
NoneBot 会处理重复加载保护、父子插件关系与数据目录推导。
"""

from pathlib import Path

import nonebot
from nonebot import get_driver, require

# 服务层在导入期即用这些插件，必须先声明依赖。
require("nonebot_plugin_localstore")
require("nonebot_plugin_apscheduler")
require("nonebot_plugin_onebot_luckperms")

# ── 子插件 ──────────────────────────────────────────────────────────────
# 按官方嵌套插件写法加载，NoneBot 会记录父子关系；
# 子插件的数据目录也会落在本插件目录下。
sub_plugins = nonebot.load_plugins(
    str(Path(__file__).parent.joinpath("plugins").resolve())
)

# ── 生命周期 ────────────────────────────────────────────────────────────
driver = get_driver()

_vrc_ws = None
_pusher = None


@driver.on_startup
async def start_vrc_ws():
    """启动 VRChat WebSocket 监听与通知推送。

    WS 独立任务，不等待握手；推送器消费核心的事件队列，只处理
    notification-v2（群公告/群帖/群活动等）。
    """
    global _vrc_ws, _pusher
    from .services.vrc_adapter import get_vrc_core
    from .services.notification_pusher import NotificationPusher
    from .utils.VRC.vrc_ws import VRCWebSocket

    core = get_vrc_core()
    if _vrc_ws is None:
        _vrc_ws = VRCWebSocket(core)
    _vrc_ws.start()
    if _pusher is None:
        _pusher = NotificationPusher(core)
    _pusher.start()


@driver.on_shutdown
async def shutdown_all():
    """按依赖顺序释放本插件持有的资源。

    顺序不可调换：先停推送器（它在等 Core 的事件队列），再停 WS，
    再停 Core（含在途最终发送收齐），最后 HTTP 客户端。
    NoneBot 关闭钩子按注册逆序执行，这里手动串联以固定顺序。
    """
    global _vrc_ws, _pusher
    from .services.vrc_adapter import close_vrc_core
    from .utils import get_vrc_client

    try:
        try:
            try:
                if _pusher is not None:
                    await _pusher.close()
                    _pusher = None
            finally:
                if _vrc_ws is not None:
                    await _vrc_ws.close()
                    _vrc_ws = None
        finally:
            await close_vrc_core()
    finally:
        await get_vrc_client().close()
