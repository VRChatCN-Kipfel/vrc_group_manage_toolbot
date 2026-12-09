"""全局配置加载服务。

配置分两类：
- 包内 `config/` 是**默认模板**，随包分发，只读。
- localstore 配置目录是**用户配置**。首次运行时把模板整体复制过去，
  之后只读用户目录——用户改动不会被包升级覆盖。
"""

from pathlib import Path
import os

import yaml
from nonebot import logger, require

require("nonebot_plugin_localstore")
import nonebot_plugin_localstore as localstore

# 包内默认模板目录（只读）
TEMPLATE_DIR = Path(__file__).parent.parent / "config"

DEFAULT_FILES = ("group_features.yml", "binding_settings.yml")


def _resolve_config_dir() -> Path:
    """取本插件的用户配置目录；不可用时退回模板目录。"""
    try:
        return localstore.get_plugin_config_dir()
    except Exception:
        # 非插件上下文（如测试直接导入）时无法探测调用者，退回模板。
        return TEMPLATE_DIR


CONFIG_DIR = _resolve_config_dir()

# 严格帮助模式：帮助文本按调用者权限裁剪。
# 用环境变量而非配置文件，理由与 OBLP_* 一致——这是部署侧的策略，
# 属于“这个实例怎么运营”，不是业务数据，改它应当重启而非热加载。
STRICT_HELP_ENV = "VRC_STRICT_HELP"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _read_strict_help() -> bool:
    raw = os.environ.get(STRICT_HELP_ENV, "")
    return raw.strip().lower() in _TRUTHY


def _ensure_user_config() -> None:
    """首次运行时把包内模板复制到用户配置目录。

    只在用户配置目录为空（首次运行）时执行一次；已存在则完全跳过，
    不做逐文件补拷贝，避免覆盖或干扰用户对配置的增删。
    """
    if CONFIG_DIR == TEMPLATE_DIR:
        return
    if not CONFIG_DIR.exists():
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            logger.warning(f"无法创建配置目录 {CONFIG_DIR}: {error}")
            return
    if any(CONFIG_DIR.iterdir()):
        return
    for name in DEFAULT_FILES:
        source = TEMPLATE_DIR / name
        if not source.exists():
            continue
        try:
            (CONFIG_DIR / name).write_text(
                source.read_text(encoding="utf-8"), encoding="utf-8"
            )
        except OSError as error:
            logger.warning(f"无法生成默认配置 {name}: {error}")
            return
    logger.info(f"已从模板初始化用户配置: {CONFIG_DIR}")


class GlobalConfig:
    def __init__(self):
        self.features = {}
        self.binding_settings = {}
        self._load_all()

    def _load_yaml(self, filename: str) -> dict:
        file_path = CONFIG_DIR / filename
        if not file_path.exists():
            # 用户主动删掉：尊重其选择，回退代码内默认值，只提示不干预。
            logger.warning(f"配置文件不存在: {file_path}，使用代码内默认值")
            return {}
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                return yaml.safe_load(f) or {}
        except Exception as e:
            # 损坏或无权限：用户并非有意删除，临时读包内模板保证功能可用，
            # 不覆盖、不重写用户文件。
            logger.error(f"加载配置文件 {filename} 失败: {e}")
            template = TEMPLATE_DIR / filename
            if template.exists() and template != file_path:
                try:
                    with open(template, 'r', encoding='utf-8') as f:
                        data = yaml.safe_load(f) or {}
                    logger.warning(f"已临时改用包内模板值: {template}")
                    return data
                except Exception as template_error:
                    logger.error(f"读取包内模板 {filename} 也失败: {template_error}")
            return {}

    def _load_all(self):
        _ensure_user_config()

        # 加载功能开关
        features_data = self._load_yaml("group_features.yml")
        self.features = features_data.get("features", {})

        # 加载绑定设置
        binding_data = self._load_yaml("binding_settings.yml")
        self.binding_settings = binding_data.get("binding", {})

        logger.info(f"全局配置加载完成（目录: {CONFIG_DIR}）")

    @property
    def is_strict_help(self) -> bool:
        """帮助是否按权限裁剪。每次读取环境变量，测试可即时覆盖。"""
        return _read_strict_help()

    @property
    def is_blacklist_enabled(self) -> bool:
        return self.features.get("blacklist_enabled", True)

    @property
    def is_welcome_enabled(self) -> bool:
        return self.features.get("welcome_enabled", True)

    @property
    def verify_code_ttl(self) -> int:
        return self.binding_settings.get("verify_code_ttl", 180)

    @property
    def is_auto_cleanup_enabled(self) -> bool:
        return self.binding_settings.get("auto_cleanup_enabled", True)

    @property
    def cleanup_interval(self) -> int:
        return self.binding_settings.get("cleanup_interval", 3600)


# 实例化全局配置对象
global_config = GlobalConfig()
