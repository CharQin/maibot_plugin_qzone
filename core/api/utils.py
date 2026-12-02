from collections.abc import Sequence


async def normalize_images(images: Sequence[bytes] | None) -> list[bytes]:
    """The host supplies verified image bytes, never local paths or user URLs."""
    if not all(isinstance(image, bytes) for image in images or ()):
        raise ValueError("只接受消息中的图片附件")
    return list(images or ())
