import asyncio
import logging
from http.cookies import SimpleCookie
from time import monotonic

from ...config import PluginConfig

logger = logging.getLogger(__name__)


class QzoneContext:
    """统一封装 Qzone 请求所需的所有动态参数"""

    def __init__(self, uin: int, skey: str, p_skey: str):
        self.uin = uin
        self.skey = skey
        self.p_skey = p_skey

    @property
    def gtk2(self) -> str:
        """动态计算 gtk2"""
        hash_val = 5381
        for ch in self.p_skey:
            hash_val += (hash_val << 5) + ord(ch)
        return str(hash_val & 0x7FFFFFFF)

    def cookies(self) -> dict[str, str]:
        return {
            "uin": f"o{self.uin}",
            "skey": self.skey,
            "p_skey": self.p_skey,
        }

    def headers(self) -> dict[str, str]:
        return {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36",
            "referer": f"https://user.qzone.qq.com/{self.uin}",
            "origin": "https://user.qzone.qq.com",
            "Connection": "keep-alive",
        }


class QzoneSession:
    """QQ 登录上下文"""

    DOMAIN = "user.qzone.qq.com"

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self._ctx: QzoneContext | None = None
        self._last_refresh_at: float = 0.0
        self._lock = asyncio.Lock()

    async def get_ctx(self) -> QzoneContext:
        async with self._lock:
            if not self._ctx or self._is_cookie_expired():
                self._ctx = await self._refresh_ctx_locked()
            return self._ctx

    async def get_uin(self) -> int:
        ctx = await self.get_ctx()
        return ctx.uin

    async def get_nickname(self) -> str:
        ctx = await self.get_ctx()
        uin = str(ctx.uin)
        if not self.cfg.client:
            return uin
        try:
            info = await self.cfg.client.call_action("get_login_info")
            return info.get("nickname") or uin
        except Exception:  # noqa: BLE001 - host adapter boundary
            return uin

    async def invalidate(self) -> None:
        async with self._lock:
            self._ctx = None
            self._last_refresh_at = 0.0

    async def login(self) -> QzoneContext:
        logger.info("正在登录 QQ 空间")
        async with self._lock:
            self._ctx = await self._refresh_ctx_locked()
            logger.info(f"登录成功，uin={self._ctx.uin}")
            return self._ctx

    async def _refresh_ctx_locked(self) -> QzoneContext:
        payload = await self.cfg.client.call_action("get_cookies", domain=self.DOMAIN)
        cookies_str = ""
        if isinstance(payload, dict):
            cookies_str = str(payload.get("cookies") or "").strip()
        if not cookies_str:
            raise RuntimeError("get_cookies 未返回可用 Cookie")

        c = {k: v.value for k, v in SimpleCookie(cookies_str).items()}
        uin_text = c.get("uin", "0")
        uin_raw = uin_text[1:] if uin_text[:1].lower() == "o" else uin_text
        uin = int(uin_raw) if uin_raw.isdigit() else 0
        if not uin:
            raise RuntimeError("Cookie 中缺少合法 uin")

        if not (c.get("p_skey") or c.get("skey")):
            raise RuntimeError("空间 Cookie 缺少登录凭据，请检查适配器账号")
        self._last_refresh_at = monotonic()
        return QzoneContext(
            uin=uin,
            skey=c.get("skey", ""),
            p_skey=c.get("p_skey", "") or c.get("skey", ""),
        )

    def _is_cookie_expired(self) -> bool:
        ttl = max(int(self.cfg.connection.cookie_ttl), 0)
        if ttl <= 0:
            return False
        if self._last_refresh_at <= 0:
            return True
        return monotonic() - self._last_refresh_at >= ttl
