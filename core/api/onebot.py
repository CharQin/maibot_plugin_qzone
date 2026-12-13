import base64
from collections.abc import Sequence
from typing import Any

from ..config import PluginConfig
from ..model import Comment, Post
from .base import QzoneBackend
from .response import ApiResponse
from .utils import normalize_images


class OneBotQzoneAPI(QzoneBackend):
    """Use QQ Space extension actions provided by the OneBot implementation."""

    def __init__(self, config: PluginConfig):
        self.cfg = config

    async def _call(self, action: str, **params: Any) -> dict[str, Any]:
        data = await self.cfg.client.call_action(action, **params)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise RuntimeError(f"{action}: OneBot 返回格式异常")  # noqa: TRY004
        return data

    async def get_uin(self) -> int:
        info = await self._call("get_login_info")
        user_id = str(info.get("user_id") or "")
        if not user_id.isascii() or not user_id.isdecimal() or int(user_id) <= 0:
            raise RuntimeError("OneBot 未返回已登录账号的 QQ 号")
        return int(user_id)

    async def get_nickname(self) -> str:
        info = await self._call("get_login_info")
        return str(info.get("nickname") or info.get("user_id") or "")

    async def list_posts(self, target_id: str, pos: int, num: int) -> list[Post]:
        posts: list[Post] = []
        offset = pos
        while len(posts) < num:
            data = await self._call(
                "get_qzone_msg_list",
                target_uin=int(target_id),
                pos=offset,
                num=min(100, num - len(posts)),
            )
            items = data.get("msglist")
            if not isinstance(items, list):
                raise RuntimeError("OneBot 说说列表返回格式异常")  # noqa: TRY004
            if not items:
                break
            for item in items:
                if not isinstance(item, dict) or not item.get("tid"):
                    continue
                posts.append(
                    Post(
                        uin=int(target_id),
                        tid=str(item["tid"]),
                        name=target_id,
                        text=str(item.get("content") or ""),
                        images=item.get("images") or [],
                        create_time=item.get("time") or 0,
                    )
                )
                if len(posts) >= num:
                    break
            offset += len(items)
            try:
                total = int(data.get("total") or offset)
            except (TypeError, ValueError):
                total = offset
            if offset >= total:
                break
        return posts[:num]

    async def list_recent_posts(self, pos: int, num: int) -> list[Post]:
        posts: list[Post] = []
        params: dict[str, Any] = {}
        seen_cursors: set[str] = set()
        seen_posts: set[tuple[int, str]] = set()
        while len(posts) < pos + num:
            data = await self._call(
                "get_qzone_feeds", count=min(50, pos + num), **params
            )
            items = data.get("feeds")
            if not isinstance(items, list):
                raise RuntimeError("OneBot 好友动态返回格式异常")  # noqa: TRY004
            if not items:
                break
            for item in items:
                if (
                    not isinstance(item, dict)
                    or not item.get("tid")
                    or not item.get("uin")
                ):
                    continue
                try:
                    key = (int(item["uin"]), str(item["tid"]))
                except (TypeError, ValueError):
                    continue
                if key in seen_posts:
                    continue
                seen_posts.add(key)
                posts.append(
                    Post(
                        uin=key[0],
                        tid=key[1],
                        name=str(item.get("nickname") or ""),
                        text=str(item.get("content") or ""),
                        images=item.get("images") or [],
                        create_time=item.get("time") or 0,
                    )
                )
            cursor = data.get("next_cursor")
            if not data.get("has_more") or not cursor:
                break
            cursor_key = str(cursor)
            if cursor_key in seen_cursors:
                raise RuntimeError("OneBot 好友动态分页游标重复")
            seen_cursors.add(cursor_key)
            params["cursor"] = cursor
        return posts[pos : pos + num]

    async def post_detail(self, post: Post) -> Post:
        """Load post text and all available pages of top-level comments.

        Args:
            post: Post reference with any metadata fetched from the list.

        Returns:
            Updated post with the comments and their inline replies.

        Raises:
            RuntimeError: If the returned detail does not match the reference.
        """
        comments: list[Comment] = []
        seen: set[tuple[int, str]] = set()
        pos = 0
        while True:
            data = await self._call(
                "get_qzone_msg_detail",
                target_uin=post.uin,
                tid=post.tid,
                pos=pos,
                num=100,
            )
            items = data.get("comments")
            if (
                not isinstance(items, list)
                or data.get("tid") != post.tid
                or not isinstance(data.get("content"), str)
            ):
                raise RuntimeError("OneBot 说说详情返回格式异常")
            new_page = False
            for item in items:
                parent = self._comment(item)
                if (parent.uin, item["comment_id"]) in seen:
                    continue
                seen.add((parent.uin, item["comment_id"]))
                new_page = True
                comments.append(parent)
                for reply in item.get("replies") or []:
                    comments.append(self._comment(reply, parent=parent))
            pos += len(items)
            if pos >= data.get("comment_num", pos) or not new_page:
                break
        return post.model_copy(update={"text": data["content"], "comments": comments})

    @staticmethod
    def _comment(item: dict[str, Any], parent: Comment | None = None) -> Comment:
        return Comment(
            uin=item["uin"],
            nickname=item["name"],
            content=item["content"],
            create_time=item["time"],
            tid=item["comment_id"],
            parent_tid=parent.tid if parent else None,
            parent_uin=parent.uin if parent else None,
        )

    async def list_visitors(self) -> str:
        raise RuntimeError("OneBot QQ 空间扩展未提供访客接口，请使用 web 后端查看")

    async def publish(
        self, post: Post, *, images: Sequence[str | bytes] | None = None
    ) -> ApiResponse:
        sources = post.images if images is None else images
        if not post.text and not sources:
            raise ValueError("请提供说说正文或图片")
        upload_images = []
        for source in sources:
            if isinstance(source, str) and source.startswith(
                ("https://", "http://", "base64://")
            ):
                upload_images.append(source)
                continue
            normalized = await normalize_images([source])
            if not normalized:
                raise RuntimeError("无法读取要发布的图片")
            upload_images.append(
                f"base64://{base64.b64encode(normalized[0]).decode('ascii')}"
            )
        # The action requires a nonempty content field, including for image posts.
        data = await self._call(
            "send_qzone_msg", content=post.text or " ", images=upload_images
        )
        if not data.get("tid"):
            raise RuntimeError("OneBot 未返回新发布说说的编号")
        return ApiResponse.from_raw(
            {"code": 0, "tid": data["tid"], "now": data.get("time", post.create_time)}
        )

    async def like(self, post: Post) -> ApiResponse:
        await self._call(
            "like_qzone",
            tid=post.tid,
            target_uin=post.uin,
            abstime=post.create_time,
        )
        return ApiResponse.from_raw({"code": 0})

    async def comment(self, post: Post, content: str) -> ApiResponse:
        data = await self._call(
            "comment_qzone", tid=post.tid, target_uin=post.uin, content=content
        )
        return ApiResponse.from_raw({"code": 0, "tid": data.get("comment_id")})

    async def reply(
        self,
        post: Post,
        comment: Comment,
        content: str,
        *,
        reply_uin: int | None = None,
        reply_nick: str | None = None,
        comment_uin: int | None = None,
    ) -> ApiResponse:
        if comment.tid is None:
            raise ValueError("评论 ID 无效，无法回复")
        params: dict[str, Any] = {}
        if reply_uin is not None:
            params.update(reply_uin=reply_uin, reply_name=reply_nick or str(reply_uin))
        data = await self._call(
            "comment_qzone",
            tid=post.tid,
            target_uin=post.uin,
            content=content,
            comment_id=str(comment.tid),
            comment_uin=comment_uin or comment.uin,
            **params,
        )
        return ApiResponse.from_raw({"code": 0, "tid": data.get("comment_id")})

    async def delete(self, tid: str) -> ApiResponse:
        await self._call("delete_qzone_msg", tid=tid)
        return ApiResponse.from_raw({"code": 0})

    async def close(self) -> None:
        """The shared OneBot client is owned by the MaiBot adapter."""
