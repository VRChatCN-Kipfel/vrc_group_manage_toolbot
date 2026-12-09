"""日志行为与脱敏。

两条硬约束：
1. WS 的 URL 里带 auth token，任何日志都不得包含它——底层库日志就是因此
   被禁用的（vrc_ws._WIRE_LOG）。
2. 完整事件体含 receiverUserId / senderUserId / imageUrl / responses。
   我们既然做了两道字段裁剪，日志就不该把原始帧再吐出来。
"""

from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pkg_ctx as _pkg_ctx

payload_mod = _pkg_ctx.load("services/event_payload.py")


class NoSecretLeakTests(unittest.TestCase):
    """静态检查：日志语句里不能出现敏感字段。"""

    SENSITIVE = ("auth=", "token", "password", "cookie", "senderUserId",
                 "receiverUserId", "imageUrl", "responses")

    def _log_lines(self):
        lines = []
        for path in list((ROOT / "services").glob("*.py")) + \
                    list((ROOT / "plugins").glob("*.py")) + \
                    list((ROOT / "utils/VRC").glob("*.py")):
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "logger." in line or "_log_info(" in line or "_log_debug(" in line:
                    lines.append((path.name, i, line))
        return lines

    def test_no_sensitive_field_in_log_statements(self):
        for name, lineno, line in self._log_lines():
            for secret in self.SENSITIVE:
                with self.subTest(file=name, line=lineno, secret=secret):
                    self.assertNotIn(secret, line,
                                     f"{name}:{lineno} 的日志语句包含敏感字段 {secret}")

    def test_ws_url_never_logged(self):
        """WS 的 url 变量带 auth token，任何日志都不能引用它。"""
        source = (ROOT / "utils/VRC/vrc_ws.py").read_text(encoding="utf-8")
        for i, line in enumerate(source.splitlines(), 1):
            if "logger." in line and "url" in line:
                self.fail(f"vrc_ws.py:{i} 的日志引用了 url")


class WsLoggingTests(unittest.TestCase):
    def test_connect_log_exists_without_token(self):
        source = (ROOT / "utils/VRC/vrc_ws.py").read_text(encoding="utf-8")
        self.assertIn("VRChat WS 已连接", source)

    def test_logger_is_lazy(self):
        """导入期 NoneBot 可能未初始化，模块必须能单独加载。"""
        source = (ROOT / "utils/VRC/vrc_ws.py").read_text(encoding="utf-8")
        self.assertIn("def _get_logger()", source)
        # 不能在模块顶层直接 from nonebot import logger
        top = source.split("\n\n")[0]
        self.assertNotIn("from nonebot import logger", top)


class PusherLoggingTests(unittest.TestCase):
    def setUp(self):
        self.source = (ROOT / "services/notification_pusher.py").read_text(encoding="utf-8")

    def test_info_summary_has_type_group_title(self):
        self.assertIn("收到通知", self.source)
        self.assertIn("payload.label", self.source)
        self.assertIn("payload.group_id", self.source)

    def test_debug_logs_trimmed_payload_not_raw_frame(self):
        """DEBUG 打的是监听层裁剪后的结构，不是原始帧。"""
        self.assertIn("载荷 {raw_payload}", self.source)
        self.assertNotIn('json.loads(raw)', self.source)

    def test_push_success_and_skip_are_logged(self):
        self.assertIn("已推送", self.source)
        self.assertIn("未订阅", self.source)

    def test_logger_helpers_are_lazy(self):
        for helper in ("_log_error", "_log_info", "_log_debug"):
            with self.subTest(helper=helper):
                self.assertIn(f"def {helper}(", self.source)


class OperationLoggingTests(unittest.TestCase):
    """所有改远端状态的路径都经过 call_vrc，一处埋点覆盖全部命令。

    这是**审计**日志：目标 ID 与来源用户完整记录，否则无法追查到人。
    """

    def setUp(self):
        self.source = (ROOT / "services/vrc_adapter.py").read_text(encoding="utf-8")

    def test_call_vrc_logs_both_outcomes(self):
        self.assertIn("_log_operation(action, name, target, result, ok=True", self.source)
        self.assertIn("_log_operation(action, name, target, result, ok=False", self.source)

    def test_rejected_before_send_also_logged(self):
        """不经过 Core 的拒绝（确认失效、参数错误）同样要留痕。"""
        self.assertIn("def _log_rejected(", self.source)
        self.assertIn('"confirmation_invalid"', self.source)
        self.assertIn('"invalid_input"', self.source)

    def test_failure_log_carries_evidence_and_code(self):
        self.assertIn("result.delivery_status", self.source)
        self.assertIn("result.execution_evidence", self.source)
        self.assertIn("result.safe_error_code", self.source)

    def test_target_and_source_are_full_not_masked(self):
        """审计需要能追查到底，ID 不截断。"""
        self.assertIn("target={target or '-'}", self.source)
        self.assertIn("source={source}", self.source)
        self.assertNotIn("_mask(target)", self.source)


class AuthDecisionAuditTests(unittest.TestCase):
    """授权判定通过与拒绝都要记录。

    只记拒绝是错误假设——它假设攻击者一定被拦下，而真正造成影响的是
    授权**通过**之后那一步。
    """

    def setUp(self):
        self.source = (ROOT / "services/authorization.py").read_text(encoding="utf-8")
        self.audit = (ROOT / "services/audit.py").read_text(encoding="utf-8")

    def test_authorize_audits_unconditionally(self):
        # audit_decision 必须在 if 之外被调用，不能只包在 if not allowed 里。
        self.assertIn("audit_decision(action_name, allowed=allowed", self.source)
        self.assertNotIn("if not allowed:\n        from .audit import", self.source)

    def test_decision_logs_both_verdicts(self):
        self.assertIn('verdict = "ALLOW" if allowed else "DENY"', self.audit)

    def test_deny_uses_warning_allow_uses_info(self):
        self.assertIn("logger.info if allowed else logger.warning", self.audit)

    def test_decision_carries_source_and_target(self):
        for field in ("action=", "source=", "target=", "qq_group="):
            with self.subTest(field=field):
                self.assertIn(field, self.audit)


class SessionAuditTests(unittest.TestCase):
    def test_session_changes_are_logged(self):
        source = (ROOT / "utils/VRC/vrc_ws.py").read_text(encoding="utf-8")
        self.assertIn("ws_auth_blocked", source)
        self.assertIn("ws_rate_paused", source)

    def test_drop_reasons_are_specific(self):
        """丢弃原因要能区分是哪一步丢的，不能只记一个笼统计数。"""
        source = (ROOT / "utils/VRC/vrc_ws.py").read_text(encoding="utf-8")
        for reason in ("frame_too_large_or_not_text", "type_not_allowed",
                       "content_not_object", "notification_without_group",
                       "core_rejected"):
            with self.subTest(reason=reason):
                self.assertIn(f'"{reason}"', source)


if __name__ == "__main__":
    unittest.main()
