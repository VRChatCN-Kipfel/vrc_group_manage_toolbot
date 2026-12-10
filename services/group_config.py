"""业务配置只保存开关和群绑定；授权由 LuckPerms 节点计算。"""

from enum import Enum
from typing import Optional, Dict, List

from pydantic import BaseModel, Field
from nonebot_plugin_localstore import get_data_dir

from . import atomic_json


class BindingMode(str, Enum):
    """这个群要求的**最低证据等级**。

    - `B1` 只要 `usr_` 能解析出来（拦住完全乱填）
    - `B2` 再加"这个 `usr_` 确实在群组里"（拦住填别人的 ID）
    - `B3` 再加"Bio 里的验证码对得上"（拦住冒用他人）

    数值越大要求越高，`strength` 就是那个序——`off` 与它的非法组合校验要用到。
    """

    B1 = "B1"
    B2 = "B2"
    B3 = "B3"

    @property
    def strength(self) -> int:
        return {"B1": 1, "B2": 2, "B3": 3}[self.value]


class EnforceMode(str, Enum):
    """证据不达标时怎么办。**它只改判定阈值，不改读取与执行代码。**

    - `STRICT` 拦下，推到 review_channel 等人
    - `AUDIT`  照做，但记一笔违规
    - `OFF`    门槛压到 B1。注意不是"不检查"——成员状态与角色表照样要读，
                否则不知道该给他加什么角色
    """

    STRICT = "strict"
    AUDIT = "audit"
    OFF = "off"


_EMPTY_ROLES = {"add": [], "remove": []}


def _is_role_id(value) -> bool:
    """配置里的角色引用只认 ID，不认名字。

    精确的字符集校验在请求那一层（`services/group_roles.py` 的 `_id`）还会再做
    一遍，这里只挡"把角色名当成 `grol_…` 写进配置"这一种错，不重复抄那份正则
    ——两处各写一份迟早会不一致。
    """
    return (isinstance(value, str) and value.startswith("grol_")
            and 5 < len(value) <= 133 and not any(c.isspace() for c in value))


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
        # QQ 侧入群申请的人工放行/拒绝：只在准入开启的群里才有意义，
        # 所以默认开即可——是否真的会被用到由 admission_enabled 决定。
        "gjoinpass": True, "gjoinreject": True,
        # 只读的查看入口：默认开着，因为它不改变任何状态。
        "gjoinlist": True, "gjoinlog": True,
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
    # ── 入群准入（逐群配置，不是开工前拍板的常量） ──
    # 默认关：这个能力必须显式开启，避免升级后立刻开始自动放人。
    admission_enabled: bool = False
    enforce_mode: EnforceMode = EnforceMode.STRICT
    binding_mode: BindingMode = BindingMode.B1
    # 空列表 = 回退到本群；可以配多个推送锚点（同一条申请可能既要管理处也要本群）。
    review_channel: List[str] = Field(default_factory=list)
    # 一个动作可能多个值，所以是列表：准入不是"加一个角色"，是"加这几个、减那几个"。
    auto_roles: Dict[str, List[str]] = Field(
        default_factory=lambda: {k: list(v) for k, v in _EMPTY_ROLES.items()})

    def model_post_init(self, __context):
        for name, defaults in COMMAND_DEFAULTS.items():
            self.commands.setdefault(name, CommandConfig(enabled=defaults["enabled"]))
        self.validate()

    def validate(self):
        """保存与加载两端都要过这一遍。

        写错的策略必须当场失败，而不是悄悄用默认值跑一个月——这个文件自己就写着
        "群配置读取失败，禁止回退或覆盖原策略"。
        """
        if (self.enforce_mode is EnforceMode.OFF
                and self.binding_mode.strength > BindingMode.B1.strength):
            raise ValueError(
                f"off 把门槛压到 B1，再要求 {self.binding_mode.value} 是自相矛盾："
                "到底是要这个证据等级，还是不要任何门槛，讲不清楚。"
                f"要 {self.binding_mode.value} 就把 enforce_mode 设成 strict 或 audit")
        extra = set(self.auto_roles) - set(_EMPTY_ROLES)
        if extra:
            raise ValueError("auto_roles 只接受 add / remove 两个键，收到: "
                             + ", ".join(sorted(map(str, extra))))
        for op in _EMPTY_ROLES:
            values = self.auto_roles.get(op, [])
            if not isinstance(values, list) or any(not _is_role_id(v) for v in values):
                raise ValueError(f"auto_roles.{op} 只接受 grol_ 角色ID（不接受角色名）")
            if len(set(values)) != len(values):
                raise ValueError(f"auto_roles.{op} 有重复角色")
        if any(not isinstance(c, str) or not c.isdecimal() for c in self.review_channel):
            raise ValueError("review_channel 只接受 QQ 群号（纯数字字符串）")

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
            data = atomic_json.loads(self._file.read_bytes())
            if not isinstance(data, dict):
                raise ValueError("group config root must be an object")
            configs = {key: GroupConfig(**value) for key, value in data.items()}
            if any(key != value.qq_group_id for key, value in configs.items()):
                raise ValueError("group config key and identity mismatch")
        except Exception as error:
            raise RuntimeError("群配置读取失败，禁止回退或覆盖原策略") from error
        self._configs = configs

    def _save(self):
        atomic_json.write(self._file, {key: value.model_dump() for key, value in self._configs.items()})

    def get(self, qq_group_id: str) -> GroupConfig:
        key = str(qq_group_id)
        # 查询不写文件；只有显式业务修改才持久化。
        if key not in self._configs:
            self._configs[key] = GroupConfig(qq_group_id=key)
        return self._configs[key]

    def set(self, config: GroupConfig):
        # 构造时 model_post_init 已经校验过一次，但配置对象会被 #bot 直接改字段，
        # 所以写盘前必须再过一遍：坏策略不能进文件。
        config.validate()
        self._configs[config.qq_group_id] = config
        self._save()

    def get_by_vrc_group(self, vrc_group_id: str) -> list[str]:
        return [key for key, config in self._configs.items() if config.default_vrc_group == vrc_group_id]

    def get_by_review_channel(self, qq_group_id: str) -> list[str]:
        """哪些群把 `qq_group_id` 配成了审核渠道。

        审核渠道常常不是来源群。一个渠道要知道自己该处理哪些群的申请，只能反查。
        """
        target = str(qq_group_id)
        return [key for key, config in self._configs.items() if target in config.review_channel]


group_config_store = GroupConfigStore()
