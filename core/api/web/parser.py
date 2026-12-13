# parser.py
import datetime
import json
import logging
import re
from typing import Any

import bs4
import json5

from ...model import Comment, Post
from ..constants import (
    QZONE_CODE_UNKNOWN,
    QZONE_MSG_EMPTY_RESPONSE,
    QZONE_MSG_INVALID_RESPONSE,
    QZONE_MSG_JSON_PARSE_ERROR,
    QZONE_MSG_NON_OBJECT_RESPONSE,
)

logger = logging.getLogger(__name__)


def _safe_cell(text: str, max_len: int = 30) -> str:
    """
    纯文本表格的安全单元格：
    - 无换行
    - 无 |
    - 不为空
    - 长度受限
    """
    if not text:
        return "-"
    text = str(text)
    text = text.replace("\n", " ").replace("|", "｜").strip()
    if len(text) > max_len:
        text = text[:max_len] + "…"
    return text or "-"


class QzoneParser:
    """QQ 空间响应解析器"""

    @staticmethod
    def _error_payload(message: str) -> dict[str, Any]:
        return {"code": QZONE_CODE_UNKNOWN, "message": message, "data": {}}

    @staticmethod
    def parse_response(text: str, *, debug: bool = False) -> dict[str, Any]:
        """
        解析 JSON / JSONP / 非标准 JSON
        """

        if debug:
            logger.debug(f"响应数据: {text}")

        if not text or not text.strip():
            logger.warning("响应内容为空")
            return QzoneParser._error_payload(QZONE_MSG_EMPTY_RESPONSE)

        if m := re.search(
            r"callback\s*\(\s*([^{]*(\{.*\})[^)]*)\s*\)",
            text,
            re.IGNORECASE | re.DOTALL,
        ):
            json_str = m.group(2)
        else:
            start = text.find("{")
            end = text.rfind("}")
            if start == -1 or end == -1 or end < start:
                logger.warning("响应内容缺少 JSON 片段")
                return QzoneParser._error_payload(QZONE_MSG_INVALID_RESPONSE)
            json_str = text[start : end + 1]

        json_str = json_str.replace("undefined", "null").strip()

        try:
            data = json5.loads(json_str)
        except (ValueError, json.JSONDecodeError) as e:
            logger.error(f"JSON 解析错误: {e}")
            return QzoneParser._error_payload(QZONE_MSG_JSON_PARSE_ERROR)

        if not isinstance(data, dict):
            logger.error("JSON 解析结果不是 dict")
            return QzoneParser._error_payload(QZONE_MSG_NON_OBJECT_RESPONSE)

        if debug:
            logger.debug(f"解析后数据: {data}")

        return data

    @staticmethod
    def parse_upload_result(payload: dict[str, Any]) -> tuple[str, str]:
        data = payload["data"]
        picbo = data["url"].split("&bo=", 1)[1]

        richval = ",{},{},{},{},{},{},,{},{}".format(
            data["albumid"],
            data["lloc"],
            data["sloc"],
            data["type"],
            data["height"],
            data["width"],
            data["height"],
            data["width"],
        )
        return picbo, richval

    @staticmethod
    def parse_visitors(data: dict[str, Any]) -> str:
        data = data.get("data") or {}
        items = data.get("items")

        if not isinstance(items, list) or not items:
            return "### 最近来访明细\n\n暂无访客记录"

        src_map: dict[int, str] = {
            0: "访问空间",
            13: "查看动态",
            32: "手机QQ",
            41: "国际版QQ/TIM",
        }

        lines: list[str] = []

        # ======================
        # 明细表格
        # ======================
        lines.append("\n### 最近来访明细\n")
        lines.append("| 时间 | 访客 | 来源 | 状态 | 带来了 |")
        lines.append("| --- | --- | --- | --- | --- |")

        for v in items:
            if not isinstance(v, dict):
                continue

            # 时间
            ts = v.get("time")
            ts_int = ts if isinstance(ts, int) and ts > 0 else 0
            dt = (
                datetime.datetime.fromtimestamp(ts_int).strftime("%m-%d %H:%M")
                if ts_int
                else "-"
            )

            # 访客
            name = v.get("name")
            visitor = _safe_cell(name if isinstance(name, str) else "匿名", 16)

            # 来源
            src_val = v.get("src")
            src_key = src_val if isinstance(src_val, int) else -1
            src = _safe_cell(src_map.get(src_key, f"未知({src_key})"), 12)

            # 状态
            status_parts: list[str] = []
            yellow = v.get("yellow")
            if isinstance(yellow, int) and yellow > 0:
                status_parts.append(f"LV{yellow}")
            if v.get("is_hide_visit"):
                status_parts.append("隐身")
            status = _safe_cell(" / ".join(status_parts), 12)

            # 备注（只允许一句）
            remark = "-"

            shuos = v.get("shuoshuoes")
            if isinstance(shuos, list):
                for s in shuos:
                    if isinstance(s, dict):
                        title = s.get("name")
                        if isinstance(title, str) and title.strip():
                            remark = _safe_cell(f"说说:{title}", 30)
                            break

            uins = v.get("uins")
            if remark == "-" and isinstance(uins, list):
                names = []
                for u in uins:
                    if isinstance(u, dict):
                        n = u.get("name")
                        if isinstance(n, str) and n.strip():
                            names.append(n)
                if names:
                    remark = _safe_cell("、".join(names), 30)

            lines.append(
                f"| {_safe_cell(dt, 16)} | {visitor} | {src} | {status} | {remark} |"
            )
        # ======================
        # 表格外统计（底下一行）
        # ======================
        today = data.get("todaycount", 0)
        total = data.get("totalcount", 0)
        lines.append(f"今日访客共 {today} 人， 最近30天访客共 {total} 人")

        return "\n".join(lines)

    @staticmethod
    def _dedupe_urls(values) -> list[str]:
        return list(dict.fromkeys(str(value) for value in values if value))

    @staticmethod
    def parse_feeds(msglist: list[dict]) -> list[Post]:
        """解析说说列表；单条异常数据不应导致整页结果丢失。"""
        if not isinstance(msglist, list):
            return []
        posts: list[Post] = []
        for msg in msglist:
            if not isinstance(msg, dict):
                continue
            try:
                image_urls = []
                pictures = msg.get("pic")
                if isinstance(pictures, list):
                    for image in pictures:
                        if not isinstance(image, dict):
                            continue
                        for key in ("url2", "url3", "url1", "smallurl"):
                            if url := image.get(key):
                                image_urls.append(url)
                                break

                video_urls = []
                videos = msg.get("video")
                if isinstance(videos, list):
                    for video in videos:
                        if not isinstance(video, dict):
                            continue
                        video_cover = video.get("url1") or video.get("pic_url")
                        if video_cover:
                            image_urls.append(video_cover)
                        if video_url := video.get("url3"):
                            video_urls.append(video_url)

                rt_raw = msg.get("rt_con")
                rt_con = (
                    str(rt_raw.get("content") or "")
                    if isinstance(rt_raw, dict)
                    else str(rt_raw or "")
                )
                try:
                    comments = Comment.build_list(msg.get("commentlist") or [])
                except (TypeError, ValueError):
                    comments = []
                post = Post(
                    tid=str(msg["tid"]) if msg.get("tid") else None,
                    uin=int(msg.get("uin") or 0),
                    name=str(msg.get("name") or ""),
                    avatar_url=msg.get("portrait"),
                    text=str(msg.get("content") or "").strip(),
                    images=QzoneParser._dedupe_urls(image_urls),
                    videos=QzoneParser._dedupe_urls(video_urls),
                    create_time=int(msg.get("created_time") or 0),
                    rt_con=rt_con,
                    comments=comments,
                    extra_text=msg.get("source_name"),
                )
                posts.append(post)
            except (TypeError, ValueError, KeyError) as exc:
                logger.warning("跳过无法解析的说说：%s", type(exc).__name__)
        return posts

    @staticmethod
    def parse_recent_feeds(data: dict) -> list[Post]:
        """解析最近说说列表；坏条目会被跳过而不是清空整页。"""
        if not isinstance(data, dict):
            return []
        outer = data.get("data")
        feeds = outer.get("data", []) if isinstance(outer, dict) else outer
        if not isinstance(feeds, list):
            return []

        posts: list[Post] = []
        for feed in feeds:
            if not isinstance(feed, dict) or not feed:
                continue
            try:
                if str(feed.get("appid", "")) != "311":
                    continue
                uin = str(feed.get("uin") or "")
                tid = str(feed.get("key") or "")
                if not uin or not tid:
                    logger.warning("跳过缺少 QQ 号或说说编号的好友动态")
                    continue
                html_content = str(feed.get("html") or "")
                if not html_content:
                    logger.warning("跳过没有 HTML 内容的好友动态")
                    continue

                soup = bs4.BeautifulSoup(html_content, "html.parser")
                for br in soup.find_all("br"):
                    br.replace_with("\n")
                text_div = soup.find("div", class_="f-info")
                text = (
                    "\n".join(
                        line.strip()
                        for line in text_div.get_text().splitlines()
                        if line.strip()
                    )
                    if text_div
                    else ""
                )

                rt_con = ""
                txt_box = soup.select_one("div.txt-box")
                if txt_box:
                    rt_con = txt_box.get_text(strip=True)
                    if "：" in rt_con:
                        rt_con = rt_con.split("：", 1)[1].strip()

                image_urls = []
                if img_box := soup.find("div", class_="img-box"):
                    for image in img_box.find_all("img"):
                        src = image.get("src")
                        if src and not str(src).startswith(
                            "http://qzonestyle.gtimg.cn"
                        ):
                            image_urls.append(src)
                image_tag = soup.select_one("div.video-img img")
                if image_tag and image_tag.get("src"):
                    image_urls.append(image_tag["src"])

                videos = []
                video_div = soup.select_one("div.img-box.f-video-wrap.play")
                if video_div and video_div.get("url3"):
                    videos.append(video_div["url3"])

                comments: list[Comment] = []
                for item in soup.select("li.comments-item.bor3"):
                    data_uin = str(item.get("data-uin", ""))
                    comment_tid = str(item.get("data-tid", ""))
                    nickname = str(item.get("data-nick", ""))
                    content_div = item.select_one("div.comments-content")
                    if content_div:
                        for operation in content_div.select("div.comments-op"):
                            operation.decompose()
                        raw_comment = content_div.get_text(" ", strip=True)
                        parts = re.split(r"[:：]", raw_comment, maxsplit=1)
                        content = parts[-1].strip()
                    else:
                        content = ""
                    time_span = item.select_one("span.state")
                    comment_time = (
                        time_span.get_text(strip=True) if time_span else ""
                    )

                    parent_tid = None
                    parent_div = item.find_parent("div", class_="mod-comments-sub")
                    if parent_div:
                        parent_item = parent_div.find_parent(
                            "li", class_="comments-item"
                        )
                        if parent_item:
                            parent_tid = str(parent_item.get("data-tid"))
                    comments.append(
                        Comment(
                            uin=int(data_uin) if data_uin.isdigit() else 0,
                            nickname=nickname,
                            content=content,
                            create_time=0,
                            create_time_str=comment_time,
                            tid=int(comment_tid) if comment_tid.isdigit() else None,
                            parent_tid=(
                                int(parent_tid)
                                if parent_tid and parent_tid.isdigit()
                                else None
                            ),
                        )
                    )

                posts.append(
                    Post(
                        tid=tid,
                        uin=int(uin),
                        name=str(feed.get("nickname") or ""),
                        avatar_url=feed.get("pic"),
                        text=text,
                        images=QzoneParser._dedupe_urls(image_urls),
                        videos=QzoneParser._dedupe_urls(videos),
                        create_time=int(feed.get("abstime") or 0),
                        rt_con=rt_con,
                        comments=comments,
                    )
                )
            except (TypeError, ValueError, KeyError) as exc:
                logger.warning("跳过无法解析的好友动态：%s", type(exc).__name__)
        logger.info("成功解析 %s 条最新说说", len(posts))
        return posts
