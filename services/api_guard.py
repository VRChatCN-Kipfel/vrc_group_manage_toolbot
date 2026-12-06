"""Legacy signature adapter. No arbitrary callable dispatch, cache or double limiter."""


class ApiGuard:
    def __init__(self, min_interval=1.5, max_retries=3):
        # Values are legacy labels only; authoritative limits belong to Core.
        self.min_interval, self.max_retries = min_interval, max_retries

    async def wait_if_needed(self):
        return None

    def cache_get(self, key):
        return None

    def cache_set(self, key, value, ttl=60):
        return None

    async def call_with_retry(self, api_call, *args, **kwargs):
        context = kwargs.pop("_context", None)
        if not isinstance(context, tuple) or len(context) != 4:
            return False, None, "可信来源上下文缺失，操作未执行"
        from .vrc_adapter import call_vrc
        bot, event, action, target = context
        return await call_vrc(bot, event, action, target, api_call, *args, **kwargs)

    def get_stats(self):
        return {"cache_enabled": False}

    def clear_cache(self):
        return None


api_guard = ApiGuard()
