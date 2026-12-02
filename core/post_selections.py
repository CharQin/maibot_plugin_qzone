from collections import OrderedDict
from time import monotonic

from .model import Post

_MAX_BATCHES = 256
_BATCH_TTL = 15 * 60
_SELECTION_ERROR = "说说编号无效或已失效，请先用「看说说」重新查看"

SelectionScope = tuple[str, str, str]
PostKey = tuple[int, str]


class PostSelections:
    """Store the latest numbered posts for each bot, conversation, and operator."""

    def __init__(self) -> None:
        self._batches: OrderedDict[
            SelectionScope, tuple[float, list[PostKey | None]]
        ] = OrderedDict()

    def remember(self, scope: SelectionScope, posts: list[Post]) -> None:
        """Replace a scope's numbered batch in display order.

        Args:
            scope: Event whose operator can select the posts.
            posts: Viewed or published posts.
        """
        self._batches[scope] = (
            monotonic() + _BATCH_TTL,
            [(post.uin, post.tid) if post.uin and post.tid else None for post in posts],
        )
        self._batches.move_to_end(scope)
        if len(self._batches) > _MAX_BATCHES:
            self._batches.popitem(last=False)

    def resolve(self, scope: SelectionScope, selection: int | float | str) -> Post:
        """Resolve a one-based number to a stable post reference.

        Args:
            scope: Event whose numbered batch to use.
            selection: Number supplied by a command or an LLM tool.

        Returns:
            Post with the selected owner and remote ID.

        Raises:
            ValueError: If the selection is invalid or unavailable.
        """
        if isinstance(selection, str) and selection.isdecimal():
            try:
                selection = int(selection)
            except ValueError:
                raise ValueError(_SELECTION_ERROR) from None
        if isinstance(selection, float) and selection.is_integer():
            selection = int(selection)
        if type(selection) is not int or selection < 1:
            raise ValueError(_SELECTION_ERROR)

        batch = self._batches.get(scope)
        if batch is None:
            raise ValueError(_SELECTION_ERROR)
        expires_at, posts = batch
        if monotonic() >= expires_at:
            del self._batches[scope]
            raise ValueError(_SELECTION_ERROR)
        if selection > len(posts) or (post_key := posts[selection - 1]) is None:
            raise ValueError(_SELECTION_ERROR)
        return Post(uin=post_key[0], tid=post_key[1])

    def discard(self, post: Post) -> None:
        """Clear a deleted post's slots without changing any other number.

        Args:
            post: Post successfully deleted from QQ Space.
        """
        post_key = (post.uin, post.tid)
        for _, posts in self._batches.values():
            for index, saved_key in enumerate(posts):
                if saved_key == post_key:
                    posts[index] = None
