"""安全审计日志。

这个 bot 会被公开部署，出问题时需要能回答：**谁、何时、对哪个群、
做了什么、结果如何**。因此这里的记录不追求简洁，追求可追溯。

一条核心原则：**通过和拒绝都记。**

只记拒绝等于假设攻击者一定会被拦下，但渗透最危险的情形恰恰是授权
**通过了**——那才是真正造成影响的一步。若只有拒绝日志，事后无法区分
「没人来过」与「有人来了并且成功了」。同理，操作成功也必须留痕，
否则无法重建「谁在什么时候改了什么」。

与普通运行日志的分工：
- 这里：授权判定、操作结果、会话状态变化、事件丢弃（安全相关）。
- 普通 debug：为什么跳过某条、载荷长什么样（调试相关）。

脱敏（不可让步）：
- auth token / cookie / 密码：任何级别都不记录。
- 用户 ID、群 ID：**完整记录**。审计的意义就是定位到具体对象，截断后
  无法追查。这与调试日志里的 `_mask` 处理不同——那是为了降噪。
- 通知正文：只记标题，正文与安全无关且可能很长。

这些记录只进宿主日志，不发送到 QQ 群，也不进入对用户可见的响应。
"""


def _logger():
    """延迟取 logger：导入期 NoneBot 可能尚未初始化。"""
    try:
        from nonebot import logger
        return logger
    except Exception:
        return None


def audit(event, **fields):
    """记录一条安全审计事件。fields 拼成 key=value，便于 grep 与解析。"""
    logger = _logger()
    if logger is None:
        return
    detail = " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
    logger.info(f"AUDIT {event} {detail}".rstrip())


def audit_decision(action, *, allowed, source=None, target=None,
                   qq_group=None, reason=None):
    """记录一次授权判定——**通过与拒绝都记**。

    通过用 INFO，拒绝用 WARNING。两者都带完整来源与目标，这样一份日志
    就能重建完整的访问轨迹：谁试图做什么、是否被允许、被允许后做了什么。
    """
    logger = _logger()
    if logger is None:
        return
    verdict = "ALLOW" if allowed else "DENY"
    detail = (f"action={action} source={source or '-'} target={target or '-'} "
              f"qq_group={qq_group or '-'}")
    if not allowed and reason:
        detail += f" reason={reason}"
    log = logger.info if allowed else logger.warning
    log(f"AUDIT AUTH {verdict} {detail}")


def audit_system(trigger, *, correlation_id=None, operation=None, target=None,
                 user=None, status=None, evidence=None):
    """系统来源（不是人发命令）产生的一次调用。

    这条是为了**替代被跳过的那条授权审计**：系统来源没有 QQ 用户，走不了
    授权链，而授权链原本会落一条 `audit_decision`。不补的话，"给系统来源
    跳过授权"这个动作反而让审计比补之前更少。

    `correlation_id` 把同一次准入产生的多条调用串在一起，`trigger` 说明是
    哪类事件引发的。失败用 WARNING，成功用 INFO——和授权判定同样的口径。
    """
    logger = _logger()
    if logger is None:
        return
    detail = " ".join([
        f"trigger={trigger}",
        f"correlation={correlation_id or '-'}",
        f"operation={operation or '-'}",
        f"target={target or '-'}",
        f"user={user or '-'}",
        f"status={status or '-'}",
        f"evidence={evidence or '-'}",
    ])
    log = logger.info if status == "succeeded" else logger.warning
    log(f"AUDIT SYSTEM {detail}")


def audit_admission(decision, *, flag=None, qq_group=None, qq_user=None,
                    vrc_group=None, vrc_user=None, mode=None, verdict=None,
                    missing=None, detail=None):
    """准入的一次判断或处置。

    `decision` 取 `auto`（自动放行）/ `review`（推人工）/ `blocked`（硬拦）/
    `override`（证据不达标但按 audit 模式照做）。最后一种是**最需要留痕**的：
    它是"明知缺口还放行"，事后必须能数出来有多少次、是谁开的这个模式。
    """
    logger = _logger()
    if logger is None:
        return
    detail_text = " ".join([
        f"flag={flag or '-'}",
        f"qq_group={qq_group or '-'}",
        f"qq_user={qq_user or '-'}",
        f"vrc_group={vrc_group or '-'}",
        f"vrc_user={vrc_user or '-'}",
        f"mode={mode or '-'}",
        f"verdict={verdict or '-'}",
        f"missing={missing or '-'}",
        f"detail={detail or '-'}",
    ])
    log = logger.info if decision == "auto" else logger.warning
    log(f"AUDIT ADMISSION {decision} {detail_text}")


def audit_ws_drop(reason, *, event_type=None, detail=None):
    """WS 事件被丢弃。丢弃意味着「事件到了但我们没处理」，必须能统计。"""
    logger = _logger()
    if logger is None:
        return
    logger.warning(
        f"AUDIT WS_DROP type={event_type or '-'} reason={reason} "
        f"detail={detail or '-'}")


def audit_session(change, *, generation=None, detail=None):
    """会话状态变化：登录、换代、失效、被限流。会话是权限的载体，
    它的变化必须留痕，否则无法解释「为什么某段时间操作全失败了」。"""
    logger = _logger()
    if logger is None:
        return
    logger.warning(
        f"AUDIT SESSION change={change} generation={generation if generation is not None else '-'} "
        f"detail={detail or '-'}")
