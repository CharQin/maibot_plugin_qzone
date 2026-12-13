"""持久化自动评论冷却、已评论/已回复记录以及定时发帖递增概率状态。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from time import time

MAX_TRACKED_USERS = 20000
MAX_TRACKED_POSTS = 5000
MAX_TRACKED_REPLIES = 5000


class AutoCommentState:
    """持久化插件运行状态：用户周冷却、无权限缓存、已评说说、已回评论、发帖递增计数。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.visited_users: dict[str, float] = {}
        self.no_perm_users: dict[str, float] = {}
        self.commented_posts: dict[str, float] = {}
        self.replied_comments: dict[str, float] = {}
        self.publish_miss_count: int = 0
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf8"))
            if not isinstance(raw, dict):
                return
            self.visited_users = self._parse_ts_map(raw.get("visited_users"))
            self.no_perm_users = self._parse_ts_map(raw.get("no_perm_users"))
            self.commented_posts = self._parse_ts_map(raw.get("commented_posts"))
            self.replied_comments = self._parse_ts_map(raw.get("replied_comments"))
            self.publish_miss_count = max(0, int(raw.get("publish_miss_count") or 0))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    @staticmethod
    def _parse_ts_map(value: object) -> dict[str, float]:
        if not isinstance(value, dict):
            return {}
        result: dict[str, float] = {}
        for k, v in value.items():
            key = str(k or "").strip()
            if not key:
                continue
            try:
                ts = float(v)
            except (TypeError, ValueError):
                continue
            if ts > 0:
                result[key] = ts
        return result

    @staticmethod
    def _trim(mapping: dict[str, float], limit: int) -> None:
        if len(mapping) <= limit:
            return
        ordered = sorted(mapping.items(), key=lambda item: item[1])
        for key, _ in ordered[: len(mapping) - limit]:
            mapping.pop(key, None)

    def _save_sync(self) -> None:
        self._trim(self.visited_users, MAX_TRACKED_USERS)
        self._trim(self.no_perm_users, MAX_TRACKED_USERS)
        self._trim(self.commented_posts, MAX_TRACKED_POSTS)
        self._trim(self.replied_comments, MAX_TRACKED_REPLIES)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            payload = {
                "visited_users": self.visited_users,
                "no_perm_users": self.no_perm_users,
                "commented_posts": self.commented_posts,
                "replied_comments": self.replied_comments,
                "publish_miss_count": self.publish_miss_count,
            }
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf8",
            )
            temp.replace(self.path)
        except OSError:
            pass

    async def save(self) -> None:
        await asyncio.to_thread(self._save_sync)

    # ---------- 用户冷却（默认一周内同一人最多自动查看一次） ----------
    def is_user_in_cooldown(
        self, uin: str | int, *, cooldown_days: int = 7, now: float | None = None
    ) -> bool:
        key = str(uin).strip()
        if not key:
            return False
        days = max(0, int(cooldown_days or 0))
        if days <= 0:
            return False
        current = time() if now is None else now
        window = days * 86400.0
        last_visit = self.visited_users.get(key, 0.0)
        if last_visit > 0 and current - last_visit < window:
            return True
        no_perm_at = self.no_perm_users.get(key, 0.0)
        return no_perm_at > 0 and current - no_perm_at < max(window, 7 * 86400.0)

    async def mark_visited(self, uin: str | int, *, now: float | None = None) -> None:
        key = str(uin).strip()
        if not key:
            return
        self.visited_users[key] = time() if now is None else now
        await self.save()

    async def mark_no_perm(self, uin: str | int, *, now: float | None = None) -> None:
        key = str(uin).strip()
        if not key:
            return
        ts = time() if now is None else now
        self.no_perm_users[key] = ts
        self.visited_users[key] = ts
        await self.save()

    # ---------- 已评论说说永久防重 ----------
    def is_post_commented(self, post_reference: str) -> bool:
        ref = str(post_reference or "").strip()
        return bool(ref and ref in self.commented_posts)

    async def mark_post_commented(
        self, post_reference: str, *, now: float | None = None
    ) -> None:
        ref = str(post_reference or "").strip()
        if not ref:
            return
        self.commented_posts[ref] = time() if now is None else now
        await self.save()

    # ---------- 已回复评论防重 ----------
    @staticmethod
    def reply_key(post_reference: str, comment_tid: int | str | None) -> str:
        ref = str(post_reference or "").strip()
        cid = str(comment_tid if comment_tid is not None else "").strip()
        return f"{ref}:{cid}" if ref and cid else ""

    def is_comment_replied(
        self, post_reference: str, comment_tid: int | str | None
    ) -> bool:
        key = self.reply_key(post_reference, comment_tid)
        return bool(key and key in self.replied_comments)

    async def mark_comment_replied(
        self,
        post_reference: str,
        comment_tid: int | str | None,
        *,
        now: float | None = None,
    ) -> None:
        key = self.reply_key(post_reference, comment_tid)
        if not key:
            return
        self.replied_comments[key] = time() if now is None else now
        await self.save()

    # ---------- 定时发帖递增概率 ----------
    def effective_publish_prob(self, base_prob: int, step_prob: int) -> int:
        base = max(1, min(100, int(base_prob or 100)))
        step = max(0, min(100, int(step_prob or 0)))
        return min(100, base + self.publish_miss_count * step)

    async def record_publish_miss(self) -> int:
        self.publish_miss_count += 1
        await self.save()
        return self.publish_miss_count

    async def reset_publish_miss(self) -> None:
        if self.publish_miss_count != 0:
            self.publish_miss_count = 0
            await self.save()
