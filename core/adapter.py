"""Call the already connected QQ adapter. Never persist or expose login cookies."""

from typing import Any


class AdapterClient:
    def __init__(self, ctx, adapter: str):
        self.api = ctx.api
        self.adapter = adapter

    async def call_action(self, action: str, **params: Any) -> dict:
        endpoint = f"maibot-team.{self.adapter}-adapter.adapter.napcat.action.call"
        try:
            response = await self.api.call(
                endpoint, version="1", action_name=action, params=params
            )
        except Exception:  # noqa: BLE001 - host adapter boundary
            raise RuntimeError(
                f"无法调用 {self.adapter} 的 {action}，请检查适配器和 API 授权"
            ) from None
        if not isinstance(response, dict) or response.get("success") is False:
            raise RuntimeError(
                f"{self.adapter} 接口 {action} 不可用，请检查适配器、连接和 API 授权"
            )
        code = response.get("retcode")
        if response.get("status") == "failed" or code not in (0, "0"):
            raise RuntimeError(
                f"OneBot 动作 {action} 失败（返回码 {code}），请确认对端支持此动作"
            )
        data = response.get("data")
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise RuntimeError(f"OneBot 动作 {action} 返回格式异常")  # noqa: TRY004
        return data
