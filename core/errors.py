"""把内部异常转换成可安全写入日志的简短说明。"""

from __future__ import annotations

import asyncio


def safe_error_text(exc: BaseException, *, limit: int = 300) -> str:
    """只透出插件自身生成的稳定错误，避免泄露完整 HTTP 响应或签名 URL。"""
    if isinstance(exc, asyncio.TimeoutError):
        return "请求超时"
    if isinstance(exc, (RuntimeError, ValueError)):
        text = str(exc).strip()
        return (text or type(exc).__name__)[:limit]
    return type(exc).__name__
