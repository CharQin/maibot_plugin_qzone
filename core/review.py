"""持久化的管理员审核队列。

写说说与读说说先生成待审稿件，管理员通过后才执行真实的 QQ 空间操作。
图片保存在插件数据目录中，避免消息处理结束后二进制内容丢失。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import time
from typing import Literal
from uuid import uuid4

ReviewKind = Literal["publish", "comment", "reply"]
ReviewStatus = Literal["pending", "approved", "rejected", "withdrawn"]
MAX_STORED_ITEMS = 1000


@dataclass(slots=True)
class ReviewItem:
    """一条待审或已处理的投稿。"""

    id: int
    kind: ReviewKind
    requester_id: str
    requester_name: str
    stream_id: str
    content: str
    created_at: int
    topic: str = ""
    post: dict | None = None
    target_comment: dict | None = None
    images: list[str] = field(default_factory=list)
    image_count: int = 0
    status: ReviewStatus = "pending"
    reason: str = ""
    decided_at: int | None = None
    last_error: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> ReviewItem:
        kind = str(data.get("kind") or "")
        status = str(data.get("status") or "pending")
        if kind not in {"publish", "comment", "reply"}:
            raise ValueError("未知稿件类型")
        if status not in {"pending", "approved", "rejected", "withdrawn"}:
            raise ValueError("未知稿件状态")
        return cls(
            id=int(data["id"]),
            kind=kind,  # type: ignore[arg-type]
            requester_id=str(data.get("requester_id") or ""),
            requester_name=str(data.get("requester_name") or ""),
            stream_id=str(data.get("stream_id") or ""),
            content=str(data.get("content") or ""),
            created_at=int(data.get("created_at") or 0),
            topic=str(data.get("topic") or ""),
            post=data.get("post") if isinstance(data.get("post"), dict) else None,
            target_comment=(
                data.get("target_comment")
                if isinstance(data.get("target_comment"), dict)
                else None
            ),
            images=[str(name) for name in data.get("images") or []],
            image_count=int(data.get("image_count") or 0),
            status=status,  # type: ignore[arg-type]
            reason=str(data.get("reason") or ""),
            decided_at=(
                int(data["decided_at"]) if data.get("decided_at") is not None else None
            ),
            last_error=str(data.get("last_error") or ""),
        )

    def to_dict(self) -> dict:
        return asdict(self)


class ReviewStore:
    """使用一个小型 JSON 文件保存审核队列和待发布图片。"""

    def __init__(self, data_dir: Path | str) -> None:
        self.root = Path(data_dir)
        self.path = self.root / "review_queue.json"
        self.image_dir = self.root / "review_images"
        self.root.mkdir(parents=True, exist_ok=True)
        self.image_dir.mkdir(parents=True, exist_ok=True)
        self._items: dict[int, ReviewItem] = {}
        self._next_id = 1
        self.load_error = ""
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf8"))
            raw_items = data.get("items") if isinstance(data, dict) else []
            for raw in raw_items or []:
                if not isinstance(raw, dict):
                    continue
                item = ReviewItem.from_dict(raw)
                self._items[item.id] = item
            self._next_id = max(
                int(data.get("next_id") or 1),
                max(self._items, default=0) + 1,
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            backup = self.path.with_suffix(f".corrupt-{int(time())}")
            try:
                self.path.replace(backup)
            except OSError:
                pass
            self._items = {}
            self._next_id = 1
            self.load_error = f"审核队列损坏，已备份到 {backup.name}：{exc}"
        else:
            self.load_error = ""

    def _save_sync(self) -> None:
        temp = self.path.with_suffix(".tmp")
        payload = {
            "next_id": self._next_id,
            "items": [item.to_dict() for item in self._items.values()],
        }
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf8"
        )
        temp.replace(self.path)

    def _add_sync(
        self,
        *,
        kind: ReviewKind,
        requester_id: str,
        requester_name: str,
        stream_id: str,
        content: str,
        topic: str = "",
        post: dict | None = None,
        target_comment: dict | None = None,
        images: Sequence[bytes] = (),
    ) -> ReviewItem:
        names = []
        try:
            for raw in images:
                name = f"{uuid4().hex}.bin"
                (self.image_dir / name).write_bytes(raw)
                names.append(name)
            item = ReviewItem(
                id=self._next_id,
                kind=kind,
                requester_id=str(requester_id),
                requester_name=str(requester_name or requester_id),
                stream_id=str(stream_id),
                content=str(content),
                created_at=int(time()),
                topic=str(topic),
                post=post,
                target_comment=target_comment,
                images=names,
                image_count=len(names),
            )
            self._items[item.id] = item
            self._next_id += 1
            self._trim_processed_items_sync()
            self._save_sync()
            return item
        except Exception:
            for name in names:
                try:
                    (self.image_dir / name).unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    def _trim_processed_items_sync(self) -> None:
        """已完成记录最多保留 1000 条，待审核稿件永不自动删除。"""
        if len(self._items) <= MAX_STORED_ITEMS:
            return
        completed = sorted(
            (item for item in self._items.values() if item.status != "pending"),
            key=lambda item: item.id,
        )
        for item in completed:
            if len(self._items) <= MAX_STORED_ITEMS:
                break
            self._cleanup_images_sync(item)
            self._items.pop(item.id, None)

    async def add(
        self,
        *,
        kind: ReviewKind,
        requester_id: str,
        requester_name: str,
        stream_id: str,
        content: str,
        topic: str = "",
        post: dict | None = None,
        target_comment: dict | None = None,
        images: Sequence[bytes] = (),
    ) -> ReviewItem:
        return await asyncio.to_thread(
            self._add_sync,
            kind=kind,
            requester_id=requester_id,
            requester_name=requester_name,
            stream_id=stream_id,
            content=content,
            topic=topic,
            post=post,
            target_comment=target_comment,
            images=images,
        )

    def _resolve_id(self, value: int | str | None) -> int:
        if isinstance(value, str):
            value = value.strip().lstrip("#").strip()
        if value in (None, ""):
            pending = self.list_pending()
            if not pending:
                raise ValueError("当前没有待审核稿件")
            return pending[-1].id
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError("稿件编号必须是正整数") from None
        if number <= 0:
            raise ValueError("稿件编号必须是正整数")
        return number

    def get_pending(self, value: int | str | None = None) -> ReviewItem:
        number = self._resolve_id(value)
        item = self._items.get(number)
        if item is None:
            raise ValueError(f"稿件#{number}不存在")
        if item.status != "pending":
            labels = {
                "approved": "已通过",
                "rejected": "已拒绝",
                "withdrawn": "已撤回",
            }
            raise ValueError(
                f"稿件#{number}已处理（{labels.get(item.status, item.status)}）"
            )
        return item

    def find_pending_target(
        self,
        *,
        kind: ReviewKind,
        requester_id: str | None = None,
        post_reference: str,
        comment_tid: str | None = None,
    ) -> ReviewItem | None:
        """查找针对同一目标的待审稿件，避免重复生成和重复评论。"""
        for item in self.list_pending():
            if item.kind != kind:
                continue
            if requester_id is not None and item.requester_id != str(requester_id):
                continue
            if kind == "reply":
                target = item.target_comment or {}
                if str(target.get("tid") or "") != str(comment_tid or ""):
                    continue
            post = item.post or {}
            reference = f"{post.get('uin') or ''}:{post.get('tid') or ''}"
            if reference == post_reference:
                return item
        return None

    def list_pending(self) -> list[ReviewItem]:
        return sorted(
            (item for item in self._items.values() if item.status == "pending"),
            key=lambda item: item.id,
        )

    def _read_images_sync(self, item: ReviewItem) -> list[bytes]:
        result = []
        root = self.image_dir.resolve()
        for name in item.images:
            path = (self.image_dir / name).resolve()
            if path.parent != root:
                raise ValueError("审核图片路径无效")
            try:
                result.append(path.read_bytes())
            except OSError as exc:
                raise ValueError("审核图片已丢失，请拒绝该稿件后重新提交") from exc
        return result

    async def read_images(self, item: ReviewItem) -> list[bytes]:
        return await asyncio.to_thread(self._read_images_sync, item)

    def _cleanup_images_sync(self, item: ReviewItem) -> None:
        for name in item.images:
            try:
                (self.image_dir / name).unlink(missing_ok=True)
            except OSError:
                pass
        item.images = []

    async def mark(
        self,
        item: ReviewItem,
        status: ReviewStatus,
        *,
        reason: str = "",
        last_error: str = "",
        cleanup_images: bool = False,
    ) -> ReviewItem:
        return await asyncio.to_thread(
            self._mark_sync,
            item,
            status,
            reason=reason,
            last_error=last_error,
            cleanup_images=cleanup_images,
        )

    def _mark_sync(
        self,
        item: ReviewItem,
        status: ReviewStatus,
        *,
        reason: str = "",
        last_error: str = "",
        cleanup_images: bool = False,
    ) -> ReviewItem:
        current = self._items.get(item.id)
        if current is None:
            raise ValueError(f"稿件#{item.id}不存在")
        current.status = status
        current.reason = reason
        current.last_error = last_error
        current.decided_at = int(time())
        if cleanup_images:
            self._cleanup_images_sync(current)
        self._save_sync()
        return current

    async def update_content(self, item: ReviewItem, content: str) -> ReviewItem:
        return await asyncio.to_thread(self._update_content_sync, item, content)

    def _update_content_sync(self, item: ReviewItem, content: str) -> ReviewItem:
        current = self._items.get(item.id)
        if current is None:
            raise ValueError(f"稿件#{item.id}不存在")
        if current.status != "pending":
            raise ValueError(f"稿件#{item.id}已处理，无法修改")
        current.content = str(content)
        current.last_error = ""
        self._save_sync()
        return current

    async def record_error(self, item: ReviewItem, last_error: str) -> ReviewItem:
        return await asyncio.to_thread(self._record_error_sync, item, last_error)

    def _record_error_sync(self, item: ReviewItem, last_error: str) -> ReviewItem:
        current = self._items.get(item.id)
        if current is None:
            return item
        current.last_error = str(last_error or "")[:300]
        self._save_sync()
        return current

    def _withdraw_sync(self, value: int | str | None, requester_id: str) -> ReviewItem:
        item = self.get_pending(value)
        if item.requester_id != str(requester_id):
            raise ValueError("只能撤回自己提交的稿件")
        item.status = "withdrawn"
        item.reason = "投稿者撤回"
        item.decided_at = int(time())
        self._cleanup_images_sync(item)
        self._save_sync()
        return item

    async def withdraw(self, value: int | str | None, requester_id: str) -> ReviewItem:
        return await asyncio.to_thread(self._withdraw_sync, value, requester_id)
