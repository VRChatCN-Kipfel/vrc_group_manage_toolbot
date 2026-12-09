"""活动时间解析。

用户在 QQ 里只会写 `2026-12-25 20:00` 这类本地时间，而规范要求 ISO8601
带时区。这里统一按**宿主本地时区**补全，并明确拒绝含义不清的输入——
时间错一小时比报错严重得多。
"""

from datetime import datetime, timezone
from typing import Optional


class TimeParseError(ValueError):
    pass


_FORMATS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%m-%d %H:%M",
    "%m-%d %H:%M:%S",
)


def parse_local_time(text: str, *, now: Optional[datetime] = None,
                     tz=None) -> str:
    """把用户输入解析成带时区的 ISO8601 字符串。

    可接受的写法：
      2026-12-25 20:00        完整日期时间
      2026-12-25 20:00:00     带秒
      2026-12-25T20:00        同上，T 分隔
      12-25 20:00             省略年份，取最近一次未过去的同月日

    已带时区（含 Z 或 +hh:mm）的输入原样规范化，不再套本地时区。
    """
    raw = (text or "").strip()
    if not raw:
        raise TimeParseError("时间不能为空")

    # 已带时区：交给 fromisoformat 判断，但只在明确有时区信息时接受。
    if raw.endswith("Z") or "+" in raw[10:] or raw.count("-") > 2:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise TimeParseError(f"无法解析时间：{raw}") from None
        if parsed.tzinfo is None:
            raise TimeParseError(f"时间缺少时区：{raw}")
        return parsed.isoformat()

    tz = tz or datetime.now().astimezone().tzinfo
    base = now or datetime.now(tz)
    for fmt in _FORMATS:
        raw_to_parse = raw
        no_year = fmt.startswith("%m")
        if no_year:
            # 无年份的月日解析在 Python 3.15 会改变默认行为，并有闰日缺陷。
            # 先补一个固定闰年再解析，年份随后由下面按“最近一次未过去”替换。
            raw_to_parse = "2000-" + raw
        try:
            parsed = datetime.strptime(raw_to_parse, "%Y-" + fmt if no_year else fmt)
        except ValueError:
            continue
        if no_year:  # 省略年份：取今年，若已过则取明年
            parsed = parsed.replace(year=base.year)
            if parsed.replace(tzinfo=tz) < base:
                parsed = parsed.replace(year=base.year + 1)
        return parsed.replace(tzinfo=tz).isoformat()
    raise TimeParseError(
        f"无法解析时间：{raw}\n可用格式：2026-12-25 20:00 或 12-25 20:00")


def describe_span(starts_at: str, ends_at: str) -> str:
    """给确认预览用的一句话描述，出错时原样回显而不是崩溃。"""
    try:
        start = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return f"{starts_at} → {ends_at}"
    minutes = int((end - start).total_seconds() // 60)
    if minutes <= 0:
        return f"{starts_at} → {ends_at}（结束时间不晚于开始）"
    hours, mins = divmod(minutes, 60)
    span = f"{hours}小时{mins}分" if hours else f"{mins}分"
    return f"{start:%Y-%m-%d %H:%M} → {end:%H:%M}（{span}）"
