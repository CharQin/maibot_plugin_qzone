from ..config import PluginConfig
from .base import QzoneBackend as QzoneBackend
from .onebot import OneBotQzoneAPI
from .response import ApiResponse as ApiResponse
from .web.client import QzoneHttpClient as QzoneHttpClient
from .web.parser import QzoneParser as QzoneParser
from .web.session import QzoneSession as QzoneSession
from .web.web_api import QzoneAPI as QzoneAPI

__all__ = [
    "QzoneAPI",
    "QzoneBackend",
    "QzoneHttpClient",
    "QzoneParser",
    "QzoneSession",
    "ApiResponse",
    "create_qzone_backend",
]


def create_qzone_backend(config: PluginConfig) -> QzoneBackend:
    """Create the QQ Space backend selected in the plugin configuration.

    Args:
        config: Plugin settings shared with the backend.

    Returns:
        The configured backend, defaulting to the web implementation.
    """
    if config.connection.backend == "onebot":
        return OneBotQzoneAPI(config)
    return QzoneAPI(QzoneSession(config), config)
