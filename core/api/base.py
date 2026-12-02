from abc import ABC, abstractmethod
from collections.abc import Sequence

from ..model import Comment, Post
from .response import ApiResponse


class QzoneBackend(ABC):
    """QQ Space operations shared by the web and OneBot backends."""

    @abstractmethod
    async def get_uin(self) -> int: ...

    @abstractmethod
    async def get_nickname(self) -> str: ...

    @abstractmethod
    async def list_posts(self, target_id: str, pos: int, num: int) -> list[Post]: ...

    @abstractmethod
    async def list_recent_posts(self, pos: int, num: int) -> list[Post]: ...

    @abstractmethod
    async def post_detail(self, post: Post) -> Post: ...

    @abstractmethod
    async def list_visitors(self) -> str: ...

    @abstractmethod
    async def publish(
        self, post: Post, *, images: Sequence[str | bytes] | None = None
    ) -> ApiResponse: ...

    @abstractmethod
    async def like(self, post: Post) -> ApiResponse: ...

    @abstractmethod
    async def comment(self, post: Post, content: str) -> ApiResponse: ...

    @abstractmethod
    async def reply(
        self,
        post: Post,
        comment: Comment,
        content: str,
        *,
        reply_uin: int | None = None,
        reply_nick: str | None = None,
        comment_uin: int | None = None,
    ) -> ApiResponse: ...

    @abstractmethod
    async def delete(self, tid: str) -> ApiResponse: ...

    @abstractmethod
    async def close(self) -> None: ...
