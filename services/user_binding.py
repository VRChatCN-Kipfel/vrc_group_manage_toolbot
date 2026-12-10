import json
import os
import time
from enum import Enum
from typing import Optional

from pydantic import BaseModel
from nonebot import logger
from nonebot_plugin_localstore import get_data_dir
from .global_config import global_config
from .scheduler_service import scheduler_service


class BindingStatus(str, Enum):
    """一条 QQ↔VRChat 绑定此刻处于什么状态。

    三个值不是"程度"，是三种不同的事实：
    - `PENDING` 有人发起了绑定，但还没拿出能证明是他本人的东西
    - `ACTIVE`  绑定成立，可以拿它当身份用
    - `REVOKED` 曾经成立，现在失效。**记录保留**——它是"他绑过什么"的唯一凭据
    """

    PENDING = "pending"
    ACTIVE = "active"
    REVOKED = "revoked"


class BindingRecord(BaseModel):
    qq_id: str
    vrc_user_id: str
    vrc_display_name: str
    bound_at: float
    status: BindingStatus = BindingStatus.PENDING
    verify_code: Optional[str] = None
    verify_code_expires: Optional[float] = None
    # Bio 验证通过的时刻。`#bind force` 不走这里，所以它永远为 None——
    # `status == ACTIVE` 只说"当前可用"，不等于"本人验证过"。
    # 所有权证据只认这个字段，不从老记录的布尔值反推。
    verified_at: Optional[float] = None
    # 失效不删除记录，所以失效时间与原因必须留在这里，否则留在库里的
    # 只是一条"不知道为什么还在这"的脏数据。
    revoked_at: Optional[float] = None
    revoked_reason: Optional[str] = None

    @property
    def is_active(self) -> bool:
        """这条绑定现在能不能当身份用。"""
        return self.status == BindingStatus.ACTIVE


def _record(raw):
    """把落盘的一条记录读成 `BindingRecord`，兼容老的布尔字段。

    老格式只有 `confirmed: bool`。迁移规则写死在这里，是因为它是一次性的
    事实：`confirmed=True` → `ACTIVE`，`False` → `PENDING`。

    注意 `confirmed=True` 当初同时涵盖"管理员强制绑定"和"本人 Bio 验证"两种
    来历，这里一律迁成 `ACTIVE`——`ACTIVE` 断言的是"当前可用"，**不是**
    "本人验证过"。所有权证据只能靠新采集的，不从老记录反推。
    """
    if not isinstance(raw, dict):
        raise ValueError("binding record must be an object")
    if "status" not in raw:
        legacy = raw.pop("confirmed", None)
        if type(legacy) is not bool:
            raise ValueError("legacy binding record without a confirmed flag")
        raw["status"] = BindingStatus.ACTIVE if legacy else BindingStatus.PENDING
    return BindingRecord(**raw)


class UserBindingStore:
    def __init__(self):
        self._file = get_data_dir("vrc_toolbot") / "bindings.json"
        self._bindings: dict[str, BindingRecord] = {}
        self._load()

    def _load(self):
        if self._file.exists():
            try:
                data = json.loads(self._file.read_text(encoding="utf-8"))
                records = {k: _record(v) for k, v in data.items()}
                if any(key != record.qq_id for key, record in records.items()):
                    raise ValueError("binding key and subject mismatch")
                self._bindings = records
            except Exception as error:
                raise RuntimeError("账号绑定读取失败，禁止清空身份状态") from error

    def _save(self):
        self._file.parent.mkdir(parents=True, exist_ok=True)
        data = {k: v.model_dump() for k, v in self._bindings.items()}
        temporary = self._file.with_suffix(".json.tmp")
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, self._file)
        finally:
            temporary.unlink(missing_ok=True)

    def get_by_qq(self, qq_id: str) -> Optional[BindingRecord]:
        return self._bindings.get(str(qq_id))

    def get_by_vrc(self, vrc_user_id: str) -> Optional[BindingRecord]:
        """谁**正在**用这个 VRChat 账号；没有就是没人用。

        只认 `ACTIVE`，两种记录刻意不算占用：

        - `REVOKED`：失效记录按设计保留不删。若这里不过滤，退过群的人
          回来重新绑定时会永远被"该账号已被绑定"挡在门外 —— 旧记录还在，
          但它早已不代表占用。
        - `PENDING`：发起的绑定不构成所有权证明，谁都能对别人的 ID 敲一次
          `/bind`。让它占位等于给了陌生人一个"先喊先得"的封堵手段，而被
          占的人无从自证。真正的确认在 Bio 验证那一步。
        """
        for binding in self._bindings.values():
            if binding.vrc_user_id == vrc_user_id and binding.is_active:
                return binding
        return None

    def set(self, binding: BindingRecord):
        self._bindings[binding.qq_id] = binding
        self._save()

    def remove(self, qq_id: str):
        self._bindings.pop(str(qq_id), None)
        self._save()

    def revoke(self, qq_id: str, *, reason: str, at=None) -> bool:
        """把一条绑定置为失效并写明原因。**记录不删除。**

        它是"这人绑过什么"的唯一凭据，删了以后既解释不了历史，也让重新绑定
        失去可比对的旧记录。失效与删除是两件事。
        """
        record = self._bindings.get(str(qq_id))
        if record is None or not record.is_active:
            return False
        record.status = BindingStatus.REVOKED
        record.revoked_at = time.time() if at is None else at
        record.revoked_reason = reason
        self._save()
        return True

    def cleanup_expired(self):
        """清理已过期的未确认绑定记录"""
        if not global_config.is_auto_cleanup_enabled:
            return
        
        now = time.time()
        expired_qqs = []
        for qq_id, binding in self._bindings.items():
            if binding.status == BindingStatus.PENDING and binding.verify_code_expires and now > binding.verify_code_expires:
                expired_qqs.append(qq_id)
        
        for qq_id in expired_qqs:
            del self._bindings[qq_id]
            logger.info(f"自动清理过期绑定记录: {qq_id}")
        
        if expired_qqs:
            self._save()
            logger.info(f"共清理 {len(expired_qqs)} 条过期绑定记录")


user_binding_store = UserBindingStore()

# --- 自动注册清理任务 ---
def _register_cleanup_task():
    if global_config.is_auto_cleanup_enabled:
        interval = global_config.cleanup_interval
        try:
            scheduler_service.add_interval_task(
                func=user_binding_store.cleanup_expired,
                seconds=interval,
                task_id="cleanup_expired_bindings",
                force_replace=True
            )
            logger.info(f"[UserBinding] 已注册定期清理任务，间隔: {interval}秒")
        except Exception as e:
            logger.error(f"[UserBinding] 注册清理任务失败: {e}")
    else:
        logger.info("[UserBinding] 自动清理功能已在配置中禁用")

_register_cleanup_task()
