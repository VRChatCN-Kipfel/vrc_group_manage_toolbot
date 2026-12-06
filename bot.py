"""统一启动入口，同时供命令行和 ASGI 的 bot:app 使用。"""

import nonebot
from nonebot.adapters.onebot.v11 import Adapter

# 服务和插件依赖全局 Driver，必须先完成初始化。
nonebot.init()
driver = nonebot.get_driver()
driver.register_adapter(Adapter)


_vrc_ws = None


@driver.on_startup
async def _start_vrc_ws():
    global _vrc_ws
    from services.vrc_adapter import get_vrc_core
    from utils.VRC.vrc_ws import VRCWebSocket

    if _vrc_ws is None:
        _vrc_ws = VRCWebSocket(get_vrc_core())
    _vrc_ws.start()  # 独立任务，不等待握手，不发送业务通知。


# NoneBot 关闭钩子逆序执行：先注册客户端清理，让插件先停止调度。
@driver.on_shutdown
async def _shutdown():
    from utils import get_vrc_client

    from services.vrc_adapter import close_vrc_core

    try:
        try:
            if _vrc_ws is not None:
                await _vrc_ws.close()
        finally:
            await close_vrc_core()
    finally:
        await get_vrc_client().close()


nonebot.load_from_toml("pyproject.toml")

# NoneBot 批量加载会记录并过滤失败插件，不能让缺功能的 Bot 继续启动。
failed_plugins = sorted(
    name for name in nonebot.get_available_plugin_names()
    if nonebot.get_plugin(name) is None
)
if failed_plugins:
    raise RuntimeError("插件加载失败，停止启动：" + ", ".join(failed_plugins))

# 调度器启停由 nonebot-plugin-apscheduler 管理，不再重复注册钩子。
app = nonebot.get_app()

if __name__ == "__main__":
    nonebot.run()
