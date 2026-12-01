import logging
import time
from functools import wraps

import httpx
import requests

from notes_sync.config.settings import RetryConfig

logger = logging.getLogger(__name__)


def retry_on_exception(func):
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        limit = getattr(self, "limit", None)
        delay = getattr(self, "delay", None)

        defaults = RetryConfig()
        if limit is None:
            limit = defaults.limit
        if delay is None:
            delay = defaults.delay

        for i in range(limit + 1):
            try:
                return func(self, *args, **kwargs)
            except Exception as e:
                transient = isinstance(
                    e,
                    (requests.ConnectionError, requests.Timeout, httpx.TransportError),
                )
                if isinstance(e, requests.exceptions.SSLError):
                    transient = False
                response = getattr(e, "response", None)
                status = getattr(response, "status_code", None)
                if status is not None:
                    transient = status in (429, 500, 502, 503, 504, 529)
                if not transient or i >= limit:
                    raise
                logger.warning(f"Retrying {i + 1}...")
                retry_after = response.headers.get("Retry-After") if response is not None else None
                wait = float(delay)
                if retry_after is not None:
                    try:
                        wait = max(wait, float(retry_after))
                    except ValueError:
                        raise RuntimeError("Invalid Retry-After; request deferred") from e
                    if not 0 <= wait <= 60:
                        raise RuntimeError("Retry-After exceeds this run's wait budget") from e
                time.sleep(wait)

    return wrapper


def login_required(func):  # 第一层：直接拿函数
    @wraps(func)
    def wrapper(*args, **kwargs):
        # 👉 假设 args[0] 是 self, 且 self.user 存在
        # 或者从全局上下文拿到 current_user
        user = getattr(args[0], "user", None)

        if not user or not user.is_authenticated:
            raise PermissionError("请先登录！")  # 🚫 拦截！不执行原函数

        return func(*args, **kwargs)  # ✅ 放行

    return wrapper


def requires_role(role_name):  # 🏭 第一层：收参数 (admin)
    def decorator(func):  # 🎁 第二层：收函数
        @wraps(func)
        def wrapper(*args, **kwargs):
            # 👉 拿到用户
            user = getattr(args[0], "user", None)

            # 👉 核心校验逻辑
            if user.role != role_name:
                raise PermissionError(f"你不是 {role_name}，走开！")

            return func(*args, **kwargs)

        return wrapper

    return decorator
