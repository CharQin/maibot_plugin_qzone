"""Call the already connected QQ adapter without persisting credentials."""

from typing import Any

_API_RESOLUTION_ERRORS = (
    "未找到 API",
    "API 名称不唯一",
    "未找到 API 提供方插件",
    "未公开，禁止跨插件调用",
    "当前不可用",
)


class AdapterClient:
    def __init__(self, ctx, adapter: str):
        self.api = ctx.api
        self.adapter = adapter
        self._resolved_api_name: str | None = None

    def _candidate_api_names(self) -> tuple[str, ...]:
        candidates = [
            f"maibot-team.{self.adapter}-adapter.adapter.napcat.action.call",
            "local.snowluma-legacy.adapter.napcat.action.call",
            "adapter.napcat.action.call",
        ]
        if self._resolved_api_name:
            candidates.insert(0, self._resolved_api_name)
        return tuple(dict.fromkeys(candidates))

    @staticmethod
    def _is_api_resolution_error(response: Any) -> bool:
        if not isinstance(response, dict) or response.get("success") is not False:
            return False
        error = str(response.get("error") or "")
        return any(marker in error for marker in _API_RESOLUTION_ERRORS)

    async def _call_raw(self, action: str, **params: Any) -> Any:
        resolution_errors: list[str] = []
        for api_name in self._candidate_api_names():
            try:
                response = await self.api.call(
                    api_name,
                    version="1",
                    action_name=action,
                    params=params,
                )
            except Exception:  # noqa: BLE001 - host adapter boundary
                raise RuntimeError(
                    f"无法调用 {self.adapter} 的 {action}，请检查适配器和 API 授权"
                ) from None

            if self._is_api_resolution_error(response):
                resolution_errors.append(str(response.get("error") or api_name))
                continue

            self._resolved_api_name = api_name
            return self._extract_data(response, action)

        detail = resolution_errors[-1] if resolution_errors else "未找到适配器操作 API"
        raise RuntimeError(
            f"{self.adapter} 接口 {action} 不可用，请检查适配器、连接和 API 授权"
            f"（{detail}）"
        ) from None

    async def call_action(self, action: str, **params: Any) -> dict:
        data = await self._call_raw(action, **params)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise RuntimeError(f"OneBot 动作 {action} 返回格式异常")  # noqa: TRY004
        return data

    async def call_action_list(self, action: str, **params: Any) -> list[dict]:
        data = await self._call_raw(action, **params)
        if data is None:
            return []
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("data", "list", "items", "friends", "groups", "members"):
                nested = data.get(key)
                if isinstance(nested, list):
                    return [item for item in nested if isinstance(item, dict)]
            return []
        raise RuntimeError(f"OneBot 动作 {action} 返回格式异常")

    def _extract_data(self, response: Any, action: str) -> Any:
        if not isinstance(response, dict) or response.get("success") is False:
            raise RuntimeError(
                f"{self.adapter} 接口 {action} 不可用，请检查适配器、连接和 API 授权"
            )
        code = response.get("retcode")
        if response.get("status") == "failed" or code not in (0, "0"):
            raise RuntimeError(
                f"OneBot 动作 {action} 失败（返回码 {code}），请确认对端支持此动作"
            )
        return response.get("data")
