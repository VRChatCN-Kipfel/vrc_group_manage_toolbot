"""业务配置只保存开关和群绑定；授权由 LuckPerms 节点计算。"""

import json
import os
from typing import Optional, Dict

from pydantic import BaseModel, Field
from nonebot_plugin_localstore import get_data_dir


# 保留历史功能启用默认值，不把历史 permission 等级翻译成授权。
COMMAND_DEFAULTS = {
    name: {"enabled": enabled}
    for name, enabled in {
        "vrclLogin": True, "2fa": True, "vrcCheck": True,
        "whereis": False, "instances": True, "whois": False,
        "bind": False, "confirm": False, "unbind": False, "bindinfo": True,
        "gmembers": False, "ginvite": False, "gkick": False, "gban": False,
        "gbans": False, "ginvites": False, "gsearch": False, "guninvite": False,
        "gunban": False, "grole": True, "grequests": True, "gaccept": True,
        # 角色三个子权限的开关随 grole 一起：关掉 grole 即整族停用。
        "grole_read": True, "grole_manage": True,
        "greject": True, "gannounce": False, "gannounce_read": True,
        "gdelannounce": False, "gaudit": False,
        "ians": False,
        "gposts": True, "gpost": False, "gpost_edit": False, "gpost_del": False,
        "gcal": True, "gcal_add": False, "gcal_edit": False, "gcal_del": False,
        # 通知订阅按类型分别存储（GroupConfig.notifications），不在此设总开关。
        "gcreate": False, "gclose": False,
        "welcome": True, "welcome_set": True,
    }.items()
}


class CommandConfig(BaseModel):
    enabled: bool = True
    # 仅兼容并保留旧数据；不参与任何授权决策，也不再提供写入接口。
    permission: Optional[int] = Field(default=None, ge=-1, le=5)


class GroupConfig(BaseModel):
    qq_group_id: str
    default_vrc_group: Optional[str] = None
    notify_enabled: bool = False  # 旧通知字段保留，不作为欢迎发送总闸
    # 各类 VRChat 通知的订阅状态：{notification_type: bool}。
    # 不设单独的“总开关”字段 —— 那会与这里的逐类型开关叠加成两层，
    # 用户关掉某个类型却仍收不到时无法判断是哪层拦住了。
    # 批量开/关由命令层的 `all` 展开成逐项写入（见 event_payload.expand_selector）。
    notifications: Dict[str, bool] = Field(default_factory=dict)
    admin_ops_enabled: bool = True
    allow_user_bind: bool = True
    welcome_message: Optional[str] = None
    commands: Dict[str, CommandConfig] = Field(default_factory=dict)

    def model_post_init(self, __context):
        for name, defaults in COMMAND_DEFAULTS.items():
            self.commands.setdefault(name, CommandConfig(enabled=defaults["enabled"]))

    def is_notification_enabled(self, notification_type: str) -> bool:
        """未显式设置的类型默认关闭：推送是主动行为，需明确订阅。"""
        return self.notifications.get(notification_type, False)

    def set_notification(self, notification_type: str, enabled: bool):
        from .event_payload import PUSHABLE_TYPES
        if notification_type not in PUSHABLE_TYPES:
            raise ValueError("unknown notification type")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        self.notifications[notification_type] = enabled

    def set_notifications(self, types, enabled: bool):
        """批量设置；`all` 已由调用方展开成具体类型。"""
        for kind in types:
            self.set_notification(kind, enabled)

    def is_command_enabled(self, command_name: str) -> bool:
        if command_name in self.commands:
            return self.commands[command_name].enabled
        return COMMAND_DEFAULTS.get(command_name, {}).get("enabled", False)

    def set_command_enabled(self, command_name: str, enabled: bool):
        if command_name not in COMMAND_DEFAULTS:
            raise ValueError("unknown business command")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        self.commands.setdefault(command_name, CommandConfig()).enabled = enabled


class GroupConfigStore:
    def __init__(self):
        self._file = get_data_dir("vrc_toolbot") / "group_configs.json"
        self._configs: dict[str, GroupConfig] = {}
        self._load()

    def _load(self):
        if not self._file.exists():
            return
        # 错误必须传播，不能清空策略并覆盖原文件。
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("group config root must be an object")
            configs = {key: GroupConfig(**value) for key, value in data.items()}
            if any(key != value.qq_group_id for key, value in configs.items()):
                raise ValueError("group config key and identity mismatch")
        except Exception as error:
            raise RuntimeError("群配置读取失败，禁止回退或覆盖原策略") from error
        self._configs = configs

    def _save(self):
        self._file.parent.mkdir(parents=True, exist_ok=True)
        data = {key: value.model_dump() for key, value in self._configs.items()}
        temporary = self._file.with_suffix(".json.tmp")
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, self._file)
        finally:
            temporary.unlink(missing_ok=True)

    def get(self, qq_group_id: str) -> GroupConfig:
        key = str(qq_group_id)
        # 查询不写文件；只有显式业务修改才持久化。
        if key not in self._configs:
            self._configs[key] = GroupConfig(qq_group_id=key)
        return self._configs[key]

    def set(self, config: GroupConfig):
        self._configs[config.qq_group_id] = config
        self._save()

    def get_by_vrc_group(self, vrc_group_id: str) -> list[str]:
        return [key for key, config in self._configs.items() if config.default_vrc_group == vrc_group_id]


group_config_store = GroupConfigStore()
