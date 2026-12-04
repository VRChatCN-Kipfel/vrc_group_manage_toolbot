from nonebot import require

# 插件加载顺序不固定：在服务初始化及创建存储前声明库插件依赖。
require("nonebot_plugin_localstore")
require("nonebot_plugin_apscheduler")

from .api_guard import ApiGuard, api_guard
from .permission import PermissionLevel, get_permission_level, check_vrc_group_role, check_command_permission
from .message_utils import format_success, format_error, format_query_result, send_long_message
from .user_binding import BindingRecord, UserBindingStore, user_binding_store
from .group_config import GroupConfig, GroupConfigStore, group_config_store, CommandConfig, COMMAND_DEFAULTS
from .scheduler_service import SchedulerService, scheduler_service
from .global_config import global_config

__all__ = [
    "ApiGuard", "api_guard",
    "PermissionLevel", "get_permission_level", "check_vrc_group_role", "check_command_permission",
    "format_success", "format_error", "format_query_result", "send_long_message",
    "BindingRecord", "UserBindingStore", "user_binding_store",
    "GroupConfig", "GroupConfigStore", "group_config_store", "CommandConfig", "COMMAND_DEFAULTS",
    "SchedulerService", "scheduler_service",
    "global_config",
]
