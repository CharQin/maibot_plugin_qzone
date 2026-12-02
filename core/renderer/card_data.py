from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class CommentEntry:
    nickname: str
    content: str


@dataclass(slots=True)
class QzoneCard:
    """Content and local images for a QQ Space card."""

    author_name: str
    avatar: Path | None = None
    text: str = ""
    timestamp: int | None = None
    images: list[Path] = field(default_factory=list)
    comments: list[CommentEntry] = field(default_factory=list)
    extra_info: str | None = None
    repost: QzoneCard | None = None
