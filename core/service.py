import logging
import time
from collections.abc import Sequence

from .api import create_qzone_backend
from .config import PluginConfig
from .llm_action import LLMAction
from .model import Comment, Post
from .state import AutoCommentState

logger = logging.getLogger(__name__)


class QzoneService:
    """Coordinate QQ Space operations across the plugin's entry points."""

    def __init__(
        self,
        config: PluginConfig,
        llm: LLMAction,
        *,
        state: AutoCommentState | None = None,
    ):
        self.cfg = config
        self.backend = create_qzone_backend(config)
        self.llm = llm
        self.state = state
        self._recent_comments: dict[tuple[int, str], None] = {}
        self._commenting: set[tuple[int, str]] = set()

    async def close(self) -> None:
        """Release the backend's resources."""
        await self.backend.close()

    async def get_uin(self) -> int:
        return await self.backend.get_uin()

    async def get_account(self) -> tuple[int, str]:
        """Get the current QQ Space account.

        Returns:
            The QQ number and nickname of the signed-in account.
        """
        return await self.get_uin(), await self.backend.get_nickname()

    async def get_post_detail(self, post: Post) -> Post:
        """Fetch a post and its available comments.

        Args:
            post: Reference to the post to load.

        Returns:
            The current post details.
        """
        return await self.backend.post_detail(post)

    async def query_feeds(
        self,
        *,
        target_id: str | None = None,
        pos: int = 0,
        num: int = 1,
        with_detail: bool = False,
        no_self: bool = False,
        no_commented: bool = False,
        lookahead: int = 0,
    ) -> list[Post]:
        """Read posts at the requested positions, with optional lookahead.

        Args:
            target_id: QQ account to query, or None for the dynamic feed.
            pos: Zero-based start position.
            num: Number of usable posts requested.
            with_detail: Whether to load full post details.
            no_self: Whether to skip posts by the signed-in account.
            no_commented: Whether to skip posts already commented on by the account.
            lookahead: Maximum number of extra positions to try after the range.

        Returns:
            Usable posts in feed order.

        Raises:
            RuntimeError: If a feed request fails, or a query without lookahead
                finds an empty dynamic feed or no valid details.
        """
        matched: dict[str, Post] = {}
        for attempt in range(lookahead + 1):
            offset = pos if attempt == 0 else pos + num + attempt - 1
            count = num if attempt == 0 else 1
            if target_id:
                posts = await self.backend.list_posts(target_id, offset, count)
            else:
                posts = await self.backend.list_recent_posts(offset, count)
                if not posts and not lookahead:
                    raise RuntimeError("动态流暂无可见说说")
            raw_count = len(posts)
            if not posts:
                break
            if lookahead:
                posts = [post for post in posts if post.reference]
            if no_self:
                uin = await self.get_uin()
                posts = [post for post in posts if post.uin != uin]
            if with_detail:
                posts = await self._fill_post_detail(posts)
                if not posts and not lookahead:
                    raise RuntimeError("获取详情后无有效说说")
            if no_commented:
                posts = await self._filter_not_commented(posts, with_detail=with_detail)
            if not lookahead:
                return posts
            for post in posts:
                matched.setdefault(post.reference, post)
            if len(matched) >= num or raw_count < count:
                break
        return list(matched.values())[:num]

    @staticmethod
    def _has_comment_from_uin(post: Post, uin: int) -> bool:
        return any(comment.uin == uin for comment in post.comments)

    async def _fill_post_detail(self, posts: list[Post]) -> list[Post]:
        result: list[Post] = []
        last_error = None

        for post in posts:
            try:
                result.append(await self.get_post_detail(post))
            except RuntimeError as exc:
                last_error = exc
                logger.warning(
                    "Could not fetch QQ Space post %s: %s", post.reference, exc
                )

        if not result and last_error is not None:
            raise last_error
        return result

    async def _filter_not_commented(
        self, posts: list[Post], *, with_detail: bool
    ) -> list[Post]:
        uin = await self.get_uin()
        candidates = [
            post
            for post in posts
            if post.reference
            and (uin, post.reference) not in self._recent_comments
            and (uin, post.reference) not in self._commenting
            and not (self.state and self.state.is_post_commented(post.reference))
            and not self._has_comment_from_uin(post, uin)
        ]
        # Feed previews can omit earlier comments even when the preview is nonempty.
        if not with_detail:
            candidates = await self._fill_post_detail(candidates)
        result = []
        for post in candidates:
            if self._has_comment_from_uin(post, uin):
                if self.state and post.reference:
                    await self.state.mark_post_commented(post.reference)
                continue
            result.append(post)
        return result

    async def view_visitor(self) -> str:
        """查看访客"""
        return await self.backend.list_visitors()

    async def like_post(self, post: Post) -> None:
        """点赞帖子"""
        if not post.tid:
            raise ValueError("帖子 tid 为空")
        resp = await self.backend.like(post)
        if not resp.ok:
            raise RuntimeError(resp.message or "点赞失败")
        logger.info(f"已点赞 → {post.name}")

    async def comment_post(
        self,
        post: Post,
        *,
        content: str | None = None,
        umo: str | None = None,
        once: bool = False,
        like: bool | None = None,
    ) -> tuple[Comment, bool] | None:
        """Send a supplied or AI-generated comment, optionally followed by a like.

        Args:
            post: Post to comment on.
            content: Manual comment text. None requests AI generation.
            umo: Optional session identifier used to select the provider and persona.
            once: Skip a post already commented on by this account.
            like: Override the configured like behavior for deduplicated comments.

        Returns:
            The new comment and whether it was followed by a like, or None if skipped.

        Raises:
            ValueError: If the post has no remote reference or generation is empty.
            RuntimeError: If QQ Space refuses the comment.
        """
        if not post.reference:
            raise ValueError("缺少说说编号")

        uin = await self.get_uin()
        key = (uin, post.reference)
        if key in self._commenting or (
            once
            and (
                key in self._recent_comments
                or (self.state and self.state.is_post_commented(post.reference))
                or self._has_comment_from_uin(post, uin)
            )
        ):
            return None

        self._commenting.add(key)
        try:
            manual = content is not None
            if content is None:
                content = await self.llm.generate_comment(post, umo=umo)
            if not content or not content.strip():
                raise ValueError("评论内容不能为空" if manual else "生成评论内容为空")

            name = await self.backend.get_nickname()
            resp = await self.backend.comment(post, content)
            if not resp.ok:
                raise RuntimeError(resp.message or "评论失败")

            self._recent_comments.pop(key, None)
            self._recent_comments[key] = None
            if len(self._recent_comments) > 1024:
                del self._recent_comments[next(iter(self._recent_comments))]
            if self.state and post.reference:
                await self.state.mark_post_commented(post.reference)
            comment_id = resp.data.get("tid")
            comment = Comment(
                uin=uin,
                nickname=name,
                content=content,
                create_time=int(time.time()),
                tid=comment_id if comment_id != "" else None,
            )
            post.comments.append(comment)
            logger.info("Commented on QQ Space post %s", post.reference)
            liked = (
                like
                if like is not None
                else once and self.cfg.comment.like_when_comment
            )
            if liked:
                try:
                    await self.like_post(post)
                except Exception as exc:  # noqa: BLE001 - comment already succeeded
                    logger.warning(
                        "评论已发送，但附带点赞失败：%s", type(exc).__name__
                    )
                    liked = False
            return comment, liked
        finally:
            self._commenting.remove(key)

    async def reply_to_comment(
        self,
        post: Post,
        comment: Comment,
        *,
        content: str | None = None,
        umo: str | None = None,
    ) -> Comment:
        """Reply to a selected comment and append the reply under its root.

        Args:
            post: Post containing the reply target and parent comment.
            comment: Comment that will receive the reply.
            content: Manual reply text. None requests AI generation.
            umo: Optional session identifier used to select the provider and persona.

        Returns:
            The new reply with the remote ID when available.

        Raises:
            ValueError: If the post, comment, or reply content is invalid.
            RuntimeError: If the backend rejects the reply.
        """
        if not post.reference:
            raise ValueError("缺少说说编号")
        if comment.tid is None:
            raise ValueError("该评论缺少服务端评论 ID，无法精确回复")
        manual = content is not None
        if content is None:
            content = await self.llm.generate_reply(post, comment, umo=umo)
        if not content or not content.strip():
            raise ValueError("回复内容不能为空" if manual else "生成回复内容为空")

        # QQ Space attaches replies to the root comment and mentions a nested target.
        reply_target = comment
        reply_uin = None
        reply_nick = None
        target_comment_uin = None
        if comment.parent_tid is not None:
            main = next(
                (
                    c
                    for c in post.comments
                    if c.parent_tid is None
                    and str(c.tid) == str(comment.parent_tid)
                    and (comment.parent_uin is None or c.uin == comment.parent_uin)
                ),
                None,
            )
            if main is None:
                raise ValueError("未找到该楼中楼所属的主评论")
            reply_target = main
            reply_uin = comment.uin
            reply_nick = comment.nickname
            target_comment_uin = main.uin

        uin, name = await self.get_account()
        resp = await self.backend.reply(
            post,
            reply_target,
            content,
            reply_uin=reply_uin,
            reply_nick=reply_nick,
            comment_uin=target_comment_uin,
        )
        if not resp.ok:
            raise RuntimeError(resp.message or "回复失败")

        # The web backend can return the new ID in a nested response.
        inner = resp.data.get("data")
        reply_id = inner.get("tid") if isinstance(inner, dict) else None
        if reply_id in (None, ""):
            reply_id = resp.data.get("tid")
        reply = Comment(
            uin=uin,
            nickname=name,
            content=content,
            create_time=int(time.time()),
            tid=reply_id if reply_id != "" else None,
            parent_tid=reply_target.tid,
            parent_uin=reply_target.uin,
        )
        post.comments.append(reply)
        return reply

    async def generate_and_publish(
        self,
        *,
        group_id: str = "",
        topic: str | None = None,
        images: Sequence[str | bytes] | None = None,
        umo: str | None = None,
    ) -> Post:
        """Generate post text from the selected conversation and publish it.

        Args:
            group_id: Group whose conversation is used for generation.
            topic: Optional subject for the generated text.
            images: Images to publish with the generated text.
            umo: Optional session identifier used to select the provider and persona.

        Returns:
            The published post.

        Raises:
            ValueError: If generation produced no text and no images were supplied.
        """
        text = await self.llm.generate_post(group_id=group_id, topic=topic, umo=umo)
        if not text and not images:
            raise ValueError("说说生成失败")
        return await self.publish_post(text=text, images=images)

    async def publish_post(
        self,
        *,
        text: str | None = None,
        images: Sequence[str | bytes] | None = None,
    ) -> Post:
        """Publish text, images, or both through QQ Space.

        Args:
            text: Text to publish.
            images: Images to publish with the post.

        Returns:
            The published post with its remote ID when available.

        Raises:
            ValueError: If both text and images are missing.
            RuntimeError: If QQ Space rejects the post.
        """
        if not text and not images:
            raise ValueError("请提供说说正文或图片")

        uin, name = await self.get_account()
        post = Post(
            uin=uin,
            name=name,
            text=text or "",
            images=[image for image in images or () if isinstance(image, str)],
        )

        resp = await self.backend.publish(post, images=images)
        if not resp.ok:
            raise RuntimeError(resp.message or "发布说说失败")

        # Keep the remote ID for subsequent commands.
        tid = resp.data.get("tid")
        post.tid = str(tid) if tid else None
        post.create_time = resp.data.get("now", post.create_time)
        return post

    async def delete_post(self, post: Post) -> None:
        """Delete a post owned by the signed-in account.

        Args:
            post: Post to delete.

        Raises:
            ValueError: If the post lacks an ID or belongs to another account.
            RuntimeError: If the backend rejects deletion.
        """
        if not post.tid:
            raise ValueError("帖子 tid 为空")
        if post.uin != await self.get_uin():
            raise ValueError("只能删除自己发布的说说")
        resp = await self.backend.delete(post.tid)
        if not resp.ok:
            raise RuntimeError(resp.message or "删除说说失败")
