"""Decode MaiBot command payloads, keeping structured mentions and media separate."""

import base64
import re
from collections import OrderedDict
from time import monotonic

COMMAND = (
    r"^/?(?P<verb>空间帮助|查看访客|审核列表|查看稿件|审稿|通过稿件|通过审核|过稿|"
    r"拒绝稿件|拒绝审核|拒稿|改稿|编辑稿件|重写|重生成|撤稿|看说说|查看说说|赞说说|"
    r"评说说|评论说说|读说说|发说说|写说说|删说说|回评|回复评论)"
    r"(?=$|\s|\[|@|[0-9]|#)\s*(?P<args>[\s\S]*)$"
)
COMMAND_RE = re.compile(COMMAND)
QQ = re.compile(r"[1-9][0-9]{0,11}")
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGES = 9


def command_parts(groups, message):
    # processed_plain_text contains nicknames and image captions, neither is a post body.
    pieces = []
    for seg in message.get("raw_message", []):
        if seg.get("type") == "text":
            pieces.append(str(seg.get("data") or ""))
        elif seg.get("type") == "at":
            data = seg.get("data")
            target = str(data.get("target_user_id") or "") if isinstance(data, dict) else ""
            if not "".join(pieces).strip() and target == str(message.get("account_id")):
                continue
            if target:
                pieces.append(f" @{target} ")
    raw = COMMAND_RE.fullmatch("".join(pieces).strip())
    if raw and raw["verb"] == groups.get("verb"):
        return raw["verb"], raw["args"].strip()
    return groups.get("verb", ""), (groups.get("args") or "").strip()


def feed_args(args, default_count):
    m = re.fullmatch(
        r"(?:@([1-9][0-9]{0,11})(?:\s+|$))?(?:([0-9]{1,4})(?:\s*[~-]\s*([0-9]{1,4}))?)?",
        args,
    )
    if not m:
        raise ValueError("用法：看说说 [@QQ号] [序号或范围]，例如 看说说 @12345 1~3")
    start = int(m[2]) if m[2] else 1
    end = int(m[3]) if m[3] else (start if m[2] else default_count)
    if not 1 <= start <= end <= 200 or end - start >= 10:
        raise ValueError("从 1 开始编号，最多查到第 200 条，每次最多选 10 条")
    return m[1], start - 1, end - start + 1


def image_parts(message):
    return [s for s in message.get("raw_message", []) if s.get("type") == "image"]


def decode_images(segments):
    if len(segments) > MAX_IMAGES:
        raise ValueError("每条说说最多 9 张图片")
    images = []
    size = 0
    for seg in segments:
        encoded = seg.get("binary_data_base64")
        if not isinstance(encoded, str) or not encoded:
            raise ValueError("未能读取消息中的图片，请重新发送图片；本次未发布")
        if len(encoded) > ((MAX_IMAGE_BYTES - size + 2) // 3) * 4:
            raise ValueError("本条说说的图片合计超过 8 MiB")
        try:
            img = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise ValueError("消息图片格式无效；本次未发布") from None
        size += len(img)
        if size > MAX_IMAGE_BYTES:
            raise ValueError("本条说说的图片合计超过 8 MiB")
        images.append(img)
    return images


class IncomingImages:
    """Commands omit binary data; the pre-command hook still has it. Single-use, bounded."""

    def __init__(self):
        self.items = OrderedDict()

    @staticmethod
    def key(message):
        return tuple(
            str(message.get(k) or "")
            for k in ("account_id", "session_id", "message_id")
        )

    def remember(self, message):
        key = self.key(message)
        segments = image_parts(message)
        if all(key) and segments:
            try:
                data = decode_images(segments)
            except ValueError as exc:
                data = str(exc)
            self.items[key] = (monotonic(), data)
            self.items.move_to_end(key)
            while len(self.items) > 4:
                self.items.popitem(last=False)

    async def collect(self, ctx, message, stream):
        images = []
        entry = self.items.pop(self.key(message), None)
        if image_parts(message):
            if entry and monotonic() - entry[0] < 120:
                if isinstance(entry[1], str):
                    raise ValueError(entry[1])
                images = entry[1]
            elif all(s.get("binary_data_base64") for s in image_parts(message)):
                images = decode_images(image_parts(message))
            else:
                raise ValueError(
                    "当前消息图片不可用，请开启插件的图片暂存 Hook 或引用已收到的图片；本次未发布"
                )
        reply = next(
            (
                s["data"].get("target_message_id")
                for s in message.get("raw_message", [])
                if s.get("type") == "reply" and isinstance(s.get("data"), dict)
            ),
            None,
        )
        if reply:
            original = await ctx.message.get_by_id(
                str(reply), stream_id=stream, include_binary_data=True
            )
            if not isinstance(original, dict) or original.get("session_id") != stream:
                raise ValueError("无法在当前会话读取引用消息；本次未发布")
            images.extend(decode_images(image_parts(original)))
        if len(images) > MAX_IMAGES or sum(map(len, images)) > MAX_IMAGE_BYTES:
            raise ValueError("每条说说最多 9 张图片，合计不能超过 8 MiB")
        return images
