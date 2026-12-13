from __future__ import annotations

import asyncio
import hashlib
import logging
import socket
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiofiles
import aiohttp

from ..config import PluginConfig

logger = logging.getLogger(__name__)


class ResourceFetcher:
    _RETRY_DELAYS = (0.5, 1.0)
    _CACHE_TTL = 86400  # 1 天过期

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.resource_dir = self.cfg.data_dir / "cache" / "builtin_renderer"
        self.resource_dir.mkdir(parents=True, exist_ok=True)
        self._headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/136.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
        }
        self._cleanup_expired_cache()

    def _cleanup_expired_cache(self) -> None:
        """清理已过期的本地缓存文件"""
        now = time.time()
        try:
            for item in self.resource_dir.iterdir():
                if item.is_file() and now - item.stat().st_mtime > self._CACHE_TTL:
                    try:
                        item.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.debug("删除过期资源失败: %s", exc)
        except Exception as exc:  # noqa: BLE001 - filesystem cleanup boundary
            logger.debug(f"清理过期资源缓存异常: {exc}")

    def _is_cache_valid(self, path: Path) -> bool:
        if not path.exists():
            return False
        return (time.time() - path.stat().st_mtime) <= self._CACHE_TTL

    async def fetch_url_to_cache(
        self,
        url: str | None,
        *,
        prefix: str,
        suffix: str = ".bin",
        cache_key: str | None = None,
    ) -> Path | None:
        """Cache a resource locally.

        Args:
            url: Local path or HTTP(S) URL to read.
            prefix: Cache filename prefix.
            suffix: Cache filename suffix.
            cache_key: Stable resource identifier, defaulting to the URL or path.

        Returns:
            The cached path, or None if the resource could not be read.
        """
        if not url:
            return None

        cache_path = self._cache_path(
            prefix=prefix, key=cache_key or url, suffix=suffix
        )
        if self._is_cache_valid(cache_path):
            return cache_path

        content = await self._download_bytes(url)
        if content is None:
            return None

        async with aiofiles.open(cache_path, "wb") as file:
            await file.write(content)
        return cache_path

    async def fetch_avatar_to_cache(self, user_id: int | str) -> Path | None:
        """Fetch a QQ avatar using the user's QQ number as its cache key.

        Args:
            user_id: QQ number of the avatar owner.

        Returns:
            The cached avatar path, or None if the avatar could not be downloaded.
        """
        return await self.fetch_url_to_cache(
            f"https://q4.qlogo.cn/headimg_dl?dst_uin={user_id}&spec=640",
            prefix="avatar",
            suffix=".jpg",
            cache_key=str(user_id),
        )

    def _cache_path(self, *, prefix: str, key: str, suffix: str) -> Path:
        digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).hexdigest()
        return self.resource_dir / f"{prefix}_{digest}{suffix}"

    @staticmethod
    def _is_allowed_media_url(url: str) -> bool:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme in ("http", "https") and any(
            host == domain or host.endswith("." + domain)
            for domain in ("qq.com", "qpic.cn", "qlogo.cn", "gtimg.cn", "gtimg.com")
        )

    async def _download_bytes(self, url: str) -> bytes | None:
        """Only render network resources from QQ's media domains."""
        if not self._is_allowed_media_url(url):
            return None

        errors: list[str] = []

        for delay in (0.0, *self._RETRY_DELAYS):
            if delay > 0:
                await asyncio.sleep(delay)

            try:
                return await self._download_with_aiohttp(url)
            except Exception as exc:  # noqa: BLE001 - media retry boundary
                errors.append(type(exc).__name__)

        logger.error(f"下载资源失败: {url} -> {' | '.join(errors)}")
        return None

    async def _download_with_aiohttp(self, url: str) -> bytes:
        request_timeout = self.cfg.connection.timeout
        timeout = aiohttp.ClientTimeout(
            total=max(request_timeout, 25),
            connect=min(max(request_timeout, 10), 15),
            sock_connect=min(max(request_timeout, 10), 15),
            sock_read=max(request_timeout, 20),
        )
        connector = aiohttp.TCPConnector(family=socket.AF_INET, ttl_dns_cache=300)
        async with aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
            headers=self._headers,
            trust_env=True,
        ) as session:
            current_url = url
            for _ in range(4):
                async with session.get(current_url, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location")
                        if not location:
                            raise ValueError("redirect missing location")
                        next_url = urljoin(current_url, location)
                        if not self._is_allowed_media_url(next_url):
                            raise ValueError("redirect host not allowed")
                        current_url = next_url
                        continue
                    response.raise_for_status()
                    if response.status != 200:
                        raise ValueError("unexpected media status")
                    buf = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        buf.extend(chunk)
                        if len(buf) > 12 * 1024 * 1024:
                            raise ValueError("image too large")
                    return bytes(buf)
            raise ValueError("too many media redirects")
