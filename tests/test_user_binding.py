"""QQ↔VRChat 绑定的三态记录。

关注两件真实发生过的事：
1. 老的 `confirmed: bool` 记录要能读出来，且读不懂的时候宁可失败也不猜；
2. 失效/待验证的记录不再占用 VRChat 账号 —— 否则退过群的人回来会被
   "该账号已被绑定"永久挡住，而那条旧记录其实早已不代表任何东西。

外部依赖（localstore / global_config / scheduler / NoneBot logger）全部换成桩，
每个用例一个独立临时目录，绝不接触真实数据。
"""

import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_user_binding(directory):
    """按真实模块的导入形状加载 user_binding，把外部依赖替换掉。"""
    package = ModuleType("offline_binding")
    package.__path__ = [str(ROOT / "services")]

    localstore = ModuleType("nonebot_plugin_localstore")
    localstore.get_data_dir = lambda name: Path(directory)

    nonebot = ModuleType("nonebot")
    nonebot.logger = SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None)

    config = ModuleType("offline_binding.global_config")
    config.global_config = SimpleNamespace(is_auto_cleanup_enabled=False)
    scheduler = ModuleType("offline_binding.scheduler_service")
    scheduler.scheduler_service = SimpleNamespace(add_interval_task=lambda **kw: None)

    stubs = {"nonebot_plugin_localstore": localstore, "nonebot": nonebot,
             "offline_binding": package,
             "offline_binding.global_config": config,
             "offline_binding.scheduler_service": scheduler}
    with patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "offline_binding.user_binding", ROOT / "services/user_binding.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module


class BindingStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="vrc-binding-", dir="D:/.cache")
        self.addCleanup(self.directory.cleanup)
        self.module = load_user_binding(self.directory.name)
        self.store = self.module.user_binding_store
        self.record = self.module.BindingRecord
        self.status = self.module.BindingStatus

    def write_raw(self, payload):
        self.store._file.write_text(json.dumps(payload), encoding="utf-8")

    def make(self, qq_id, vrc_user_id, **fields):
        return self.record(qq_id=qq_id, vrc_user_id=vrc_user_id,
                           vrc_display_name=vrc_user_id, bound_at=1.0, **fields)

    def test_legacy_boolean_is_migrated(self):
        self.write_raw({
            "1": {"qq_id": "1", "vrc_user_id": "usr_a", "vrc_display_name": "A",
                  "bound_at": 1.0, "confirmed": True},
            "2": {"qq_id": "2", "vrc_user_id": "usr_b", "vrc_display_name": "B",
                  "bound_at": 1.0, "confirmed": False},
        })
        reloaded = self.module.UserBindingStore()
        self.assertIs(reloaded.get_by_qq("1").status, self.status.ACTIVE)
        self.assertIs(reloaded.get_by_qq("2").status, self.status.PENDING)

    def test_unreadable_records_refuse_to_load(self):
        """读不懂就报错，绝不退回默认值继续跑。

        绑定表是身份状态的唯一副本：把一条读不懂的记录当成"pending"或
        "active"继续用，等于凭空造出一个身份的判定。失败必须响亮。
        """
        for payload in (
                # 老格式缺 confirmed，也没有新格式的 status。
                {"1": {"qq_id": "1", "vrc_user_id": "usr_a", "vrc_display_name": "A",
                       "bound_at": 1.0}},
                # confirmed 不是布尔（例如手改成字符串）。
                {"1": {"qq_id": "1", "vrc_user_id": "usr_a", "vrc_display_name": "A",
                       "bound_at": 1.0, "confirmed": "yes"}},
                # 状态值拼错。
                {"1": {"qq_id": "1", "vrc_user_id": "usr_a", "vrc_display_name": "A",
                       "bound_at": 1.0, "status": "somtimes"}},
        ):
            with self.subTest(payload=payload):
                self.write_raw(payload)
                with self.assertRaises(RuntimeError):
                    self.module.UserBindingStore()

    def test_active_record_occupies_the_account(self):
        self.store.set(self.make("1", "usr_a", status=self.status.ACTIVE))
        self.assertEqual(self.store.get_by_vrc("usr_a").qq_id, "1")

    def test_revoked_record_is_kept_but_does_not_occupy(self):
        """退过群的人回来要能重新绑定。"""
        self.store.set(self.make("1", "usr_a", status=self.status.REVOKED,
                                 revoked_at=2.0, revoked_reason="退群"))
        # 记录必须还在——它是"他绑过什么"的唯一凭据，删了就再也查不到。
        self.assertEqual(self.store.get_by_qq("1").revoked_reason, "退群")
        # 但不再算占用。
        self.assertIsNone(self.store.get_by_vrc("usr_a"))

    def test_pending_claim_does_not_lock_the_account(self):
        """未确认的 /bind 不是所有权证明。

        如果占位，任何人都能对别人的 ID 敲一次 /bind 把真号主永久堵住，
        而真号主无从自证。所有权只在 Bio 验证那一步成立。
        """
        self.store.set(self.make("1", "usr_a", status=self.status.PENDING,
                                 verify_code="ABC123", verify_code_expires=time.time() + 600))
        self.assertIsNone(self.store.get_by_vrc("usr_a"))

    def test_status_and_reason_survive_a_round_trip(self):
        self.store.set(self.make("1", "usr_a", status=self.status.REVOKED,
                                 revoked_at=2.0, revoked_reason="退群"))
        reloaded = self.module.UserBindingStore().get_by_qq("1")
        self.assertIs(reloaded.status, self.status.REVOKED)
        self.assertEqual(reloaded.revoked_at, 2.0)
        self.assertEqual(reloaded.revoked_reason, "退群")

    def test_cleanup_only_removes_expired_pending(self):
        now = time.time()
        self.store.set(self.make("1", "usr_a", status=self.status.PENDING,
                                 verify_code="X", verify_code_expires=now - 10))
        self.store.set(self.make("2", "usr_b", status=self.status.PENDING,
                                 verify_code="Y", verify_code_expires=now + 600))
        # 失效记录同样"过期"（还带着老的验证码期限），但它必须留着：
        # 清理条件看的是状态，不是时间。
        self.store.set(self.make("3", "usr_c", status=self.status.REVOKED,
                                 revoked_at=now, revoked_reason="退群",
                                 verify_code_expires=now - 10))
        self.store.set(self.make("4", "usr_d", status=self.status.ACTIVE))
        self.module.global_config.is_auto_cleanup_enabled = True
        self.store.cleanup_expired()
        self.assertIsNone(self.store.get_by_qq("1"))
        for qq_id in ("2", "3", "4"):
            self.assertIsNotNone(self.store.get_by_qq(qq_id))


if __name__ == "__main__":
    unittest.main()
