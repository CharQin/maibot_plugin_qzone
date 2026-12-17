import asyncio
import logging
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from ...config import PluginConfig
from ..constants import (
    HTTP_STATUS_FORBIDDEN,
    HTTP_STATUS_UNAUTHORIZED,
    QZONE_CODE_IMAGE_EXPIRED,
    QZONE_CODE_LOGIN_EXPIRED,
    QZONE_CODE_UNKNOWN,
    QZONE_INTERNAL_HTTP_STATUS_KEY,
    QZONE_INTERNAL_META_KEY,
    QZONE_MSG_PERMISSION_DENIED,
)
from ..response import normalize_code
from .parser import QzoneParser
from .session import QzoneSession

logger = logging.getLogger(__name__)


class QzoneHttpClient:
    def __init__(self, session: QzoneSession, config: PluginConfig):
        self.cfg = config
        self.session = session
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self.cfg.connection.timeout)
        )

    async def close(self):
        await self._session.close()

    @staticmethod
    def _validate_request_url(url: str) -> None:
        parsed = urlsplit(url)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise ValueError("QQ 空间接口请求必须使用 HTTPS，禁止明文 HTTP 传输凭据")

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: int | None = None,
        retry: int = 0,
        transport_retry: int = 0,
    ) -> dict[str, Any]:
        self._validate_request_url(url)
        ctx = await self.session.get_ctx()
        request_headers = {**ctx.headers(), **(headers or {})}
        request_timeout = aiohttp.ClientTimeout(
            total=timeout or self.cfg.connection.timeout
        )
        try:
            async with self._session.request(
                method,
                url,
                params=params,
                data=data,
                headers=request_headers,
                allow_redirects=False,
                cookies=ctx.cookies(),
                timeout=request_timeout,
            ) as resp:
                status = resp.status
                text = await resp.text()
        except TimeoutError:
            if method.upper() == "GET" and transport_retry < 2:
                await asyncio.sleep(0.6 * (transport_retry + 1))
                return await self.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=headers,
                    timeout=timeout,
                    retry=retry,
                    transport_retry=transport_retry + 1,
                )
            raise RuntimeError("QQ 空间请求超时，请稍后重试") from None
        except aiohttp.ClientError:
            if method.upper() == "GET" and transport_retry < 2:
                await asyncio.sleep(0.6 * (transport_retry + 1))
                return await self.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=headers,
                    timeout=timeout,
                    retry=retry,
                    transport_retry=transport_retry + 1,
                )
            raise RuntimeError("QQ 空间网络连接失败，请检查服务器网络") from None

        # GET 只做有限次重试；写操作不自动重发，避免评论或说说重复提交。
        if status == 429 or status >= 500:
            if method.upper() == "GET" and transport_retry < 2:
                await asyncio.sleep(0.8 * (transport_retry + 1))
                return await self.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=headers,
                    timeout=timeout,
                    retry=retry,
                    transport_retry=transport_retry + 1,
                )
            if status == 429:
                raise RuntimeError("QQ 空间请求过于频繁，请稍后再试")
            raise RuntimeError("QQ 空间服务暂时不可用，请稍后再试")

        parsed = QzoneParser.parse_response(text)
        meta = parsed.get(QZONE_INTERNAL_META_KEY)
        if not isinstance(meta, dict):
            meta = {}
            parsed[QZONE_INTERNAL_META_KEY] = meta
        meta[QZONE_INTERNAL_HTTP_STATUS_KEY] = status

        # 仅在明确登录失效时触发重登。
        # 不同 CGI 的 data 字段类型不一致，必须先判断类型再读取 ret。
        resp_data = parsed.get("data")
        ret_code = (
            normalize_code(resp_data.get("ret"))
            if isinstance(resp_data, dict)
            else None
        )
        if (
            status == HTTP_STATUS_UNAUTHORIZED
            or normalize_code(parsed.get("code")) == QZONE_CODE_LOGIN_EXPIRED
            or ret_code == QZONE_CODE_IMAGE_EXPIRED
        ):
            if retry >= 2:
                raise RuntimeError("登录状态失效，自动重登失败")

            logger.warning("登录失效，重新登录中")
            refreshed = await self.session.login()
            if refreshed.uin != ctx.uin:
                raise RuntimeError("重登后 QQ 账号已变化，已终止本次操作")
            if data and ("skey" in data or "p_skey" in data):
                data = {
                    **data,
                    **{
                        key: getattr(refreshed, key)
                        for key in ("skey", "p_skey")
                        if key in data
                    },
                }
            if params and "g_tk" in params:
                params = {**params, "g_tk": refreshed.gtk2}
            return await self.request(
                method,
                url,
                params=params,
                data=data,
                headers=headers,
                timeout=timeout,
                retry=retry + 1,
                transport_retry=transport_retry,
            )

        if status == HTTP_STATUS_FORBIDDEN and normalize_code(parsed.get("code")) in (
            QZONE_CODE_UNKNOWN,
            None,
        ):
            parsed["code"] = status
            parsed["message"] = QZONE_MSG_PERMISSION_DENIED

        return parsed
