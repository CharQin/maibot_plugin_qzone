from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from ..config import PluginConfig
from ..model import Post, extract_and_replace_nickname, remove_em_tags
from .card_data import CommentEntry, QzoneCard
from .card_renderer import CardRenderer
from .resource_fetcher import ResourceFetcher


class QzoneCardRenderer:
    """Prepare QQ Space posts and system messages for card rendering."""

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.fetcher = ResourceFetcher(config)
        self.renderer = CardRenderer(config)
        self._resources_loaded = False

    async def _ensure_resources_loaded(self) -> None:
        if self._resources_loaded:
            return
        await asyncio.to_thread(self.renderer.load_resources)
        self._resources_loaded = True

    async def render_post(
        self,
        post: Post,
        *,
        local_images: Sequence[bytes] = (),
    ) -> Path | None:
        """Prepare and render a QQ Space post card.

        Args:
            post: QQ Space post to render.
            local_images: In-memory images to embed, such as queued review images.

        Returns:
            Path to the rendered PNG, or None if rendering failed.
        """
        await self._ensure_resources_loaded()

        local_paths: list[Path] = []
        try:
            self.cfg.temp_dir.mkdir(parents=True, exist_ok=True)
            for raw in local_images:
                path = self.cfg.temp_dir / f"local_image_{uuid4().hex}.bin"
                await asyncio.to_thread(path.write_bytes, raw)
                local_paths.append(path)

            avatar = None
            if post.avatar_url:
                avatar = await self.fetcher.fetch_url_to_cache(
                    post.avatar_url, prefix="avatar_url", suffix=".jpg"
                )
            if avatar is None and post.uin:
                avatar = await self.fetcher.fetch_avatar_to_cache(post.uin)

            images: list[Path] = []
            for index, url in enumerate(post.images):
                path = await self.fetcher.fetch_url_to_cache(
                    url, prefix=f"image_{index}", suffix=".jpg"
                )
                if path is not None:
                    images.append(path)
            images.extend(local_paths)

            comments: list[CommentEntry] = []
            for comment in post.comments:
                nickname = remove_em_tags(comment.nickname).strip()
                content = remove_em_tags(
                    extract_and_replace_nickname(comment.content).strip()
                ).strip()
                if nickname or content:
                    comments.append(CommentEntry(nickname=nickname, content=content))

            card = QzoneCard(
                author_name=post.show_name or post.name,
                avatar=avatar,
                timestamp=post.create_time,
                text=remove_em_tags(post.text),
                images=images,
                comments=comments,
                extra_info=post.extra_text,
            )
            if post.rt_con:
                card.repost = QzoneCard(
                    author_name="转发内容", text=remove_em_tags(post.rt_con)
                )
            return await self.renderer.render_card(card)
        finally:
            for path in local_paths:
                path.unlink(missing_ok=True)

    async def render_text(self, text: str) -> Path | None:
        if not text.strip():
            return None

        await self._ensure_resources_loaded()
        return await self.renderer.render_card(
            QzoneCard(author_name="系统消息", text=text)
        )
