from dataclasses import dataclass
from typing import Any

from .constants import QZONE_CODE_OK, QZONE_CODE_UNKNOWN, QZONE_INTERNAL_META_KEY


def normalize_code(value: object) -> int | object:
    """把 CGI 常见的数字字符串返回码统一成 int。"""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped.lstrip("+-").isdigit():
            try:
                return int(stripped)
            except ValueError:
                return value
    return value


@dataclass(slots=True)
class ApiResponse:
    """
    统一接口响应结果
    """

    ok: bool
    code: int
    message: str | None
    data: dict[str, Any]
    raw: dict[str, Any]

    @classmethod
    def from_raw(
        cls,
        raw: dict[str, Any],
        *,
        code_key: str = "code",
        msg_key: str | tuple[str, ...] = ("message", "msg"),
        data_key: str | None = None,
        success_code: int = QZONE_CODE_OK,
    ) -> "ApiResponse":
        # 解析 code；QQ 空间部分接口会返回 "0"、"-3000" 等字符串。
        code = normalize_code(raw.get(code_key, QZONE_CODE_UNKNOWN))

        # 解析 message。data 在点赞等接口中可能是字符串，不能直接调用 .get()。
        message = None
        raw_data = raw.get("data")
        if isinstance(msg_key, tuple):
            for key in msg_key:
                if raw.get(key) not in (None, ""):
                    message = raw.get(key)
                    break
        else:
            if raw.get(msg_key) not in (None, ""):
                message = raw.get(msg_key)
            elif isinstance(raw_data, dict) and raw_data.get(msg_key) not in (None, ""):
                message = raw_data.get(msg_key)

        # 成功
        if code == success_code:
            if data_key is None:
                data: dict[str, Any] = dict(raw)
                data.pop(QZONE_INTERNAL_META_KEY, None)
            else:
                selected = raw.get(data_key, {})
                data = selected if isinstance(selected, dict) else {"value": selected}
            return cls(
                ok=True,
                code=int(code),
                message=None,
                data=data,
                raw=raw,
            )

        # 失败
        if message is None:
            message = code
        return cls(
            ok=False,
            code=int(code) if isinstance(code, int) else QZONE_CODE_UNKNOWN,
            message=str(message),
            data={},
            raw=raw,
        )

    # -------------------------
    # Python 语义增强
    # -------------------------
    def __bool__(self) -> bool:
        return self.ok

    def __repr__(self) -> str:
        if self.ok:
            return f"<ApiResponse ok code={self.code}>"
        return f"<ApiResponse fail code={self.code} message={self.message!r}>"

    # -------------------------
    # 使用辅助
    # -------------------------
    def unwrap(self) -> dict[str, Any]:
        if not self.ok:
            raise RuntimeError(f"{self.code}: {self.message}")
        return self.data or {}

    def get(self, key: str, default: Any = None) -> Any:
        """
        安全访问 data 内字段
        """
        if not self.ok or not self.data:
            return default
        return self.data.get(key, default)

    # -------------------------
    # 调试
    # -------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "data": self.data,
            "raw": self.raw,
        }
