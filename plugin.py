"""麦麦QQ空间插件（MaiBot 1.4 / SDK 2）。"""

import asyncio
import base64
import random
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# Non-runtime dependencies shipped in the ZIP; host packages keep precedence.
_VENDOR_DIR = Path(__file__).resolve().parent / "_vendor"
if _VENDOR_DIR.is_dir() and str(_VENDOR_DIR) not in sys.path:
    sys.path.append(str(_VENDOR_DIR))

from maibot_sdk import API, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import HookMode, ToolParameterInfo, ToolParamType

from .core.adapter import AdapterClient
from .core.config import HOST_DEFAULT_MODEL, PluginConfig, Settings
from .core.errors import safe_error_text
from .core.llm_action import LLMAction
from .core.messages import (
    COMMAND,
    COMMAND_RE,
    QQ,
    IncomingImages,
    command_parts,
    feed_args,
)
from .core.model import Comment, Post
from .core.post_selections import PostSelections
from .core.renderer.resource_fetcher import ResourceFetcher
from .core.review import ReviewItem, ReviewStore
from .core.schedule import ScheduleRunner, build_schedule_expression
from .core.service import QzoneService
from .core.state import AutoCommentState

PLUGIN_ID = "local.maibot-qzone"
_SELF_QQ_ALIASES = {"self", "me", "bot", "自己", "我", "本人", "我的"}
_PERM_ERROR_MARKERS = (
    "无权限",
    "私密",
    "不可见",
    "拒绝访问",
    "受限",
    "forbidden",
    "permission",
    "空响应",
    "403",
)

REVIEW_ADMIN_COMMANDS = {
    "审核列表",
    "查看稿件",
    "审稿",
    "过稿",
    "通过稿件",
    "通过审核",
    "拒稿",
    "拒绝稿件",
    "拒绝审核",
    "改稿",
    "编辑稿件",
    "重写",
    "重生成",
}
ADMIN_COMMANDS = {"查看访客", "发说说", "删说说", *REVIEW_ADMIN_COMMANDS}
HELP = (
    "麦麦QQ空间｜从 1 开始编号\n"
    "看说说 / 赞说说 [@QQ号] [序号或范围]\n"
    "写说说 [主题]：AI 结合近期聊天生成后提交管理员审核\n"
    "评说说 / 读说说 [@QQ号] [序号或范围/随机]：生成评论后提交管理员审核\n"
    "回评 [短编号] [评论索引]：生成回复后提交管理员审核\n"
    "撤稿 <编号>：撤回自己尚未审核的稿件\n"
    "管理员：审核列表、查看稿件 <编号>、过稿 <编号>、拒稿 <编号> [理由]、改稿 <编号> <新内容>、重写 <编号> [补充要求]\n"
    "管理员还可直接发说说、删说说和查看访客。\n"
    "短编号取自你在本会话最近一次看帖或发帖，15 分钟内有效。"
)


def _is_permission_error(message: str) -> bool:
    lower = str(message or "").lower()
    return any(marker in lower for marker in _PERM_ERROR_MARKERS)


class QzonePlugin(MaiBotPlugin):
    config_model = Settings

    def __init__(self):
        super().__init__()
        self._lifecycle_lock = asyncio.Lock()
        self.lock = self._lifecycle_lock
        self._review_lock = asyncio.Lock()
        self._publish_lock = asyncio.Lock()
        self._auto_comment_lock = asyncio.Lock()
        self._auto_reply_lock = asyncio.Lock()
        self.service = None
        self.jobs = None
        self.renderer = None
        self.selections = PostSelections()
        self.incoming = IncomingImages()
        self.reviews = None
        self.state = None
        self.auto_task = None
        self.available_models: list[str] = []
        self._stream_names: dict[str, str] = {}

    async def _load_available_models(self) -> None:
        try:
            models = await self.ctx.llm.get_available_models()
            self.available_models = sorted(
                {str(model).strip() for model in models if str(model).strip()}
            )
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.available_models = []
            self.ctx.logger.warning("读取宿主模型列表失败：%s", type(exc).__name__)

    async def _load_locked(self) -> None:
        if self.service is not None:
            return
        cfg = self.config
        await self._load_available_models()
        if not cfg.plugin.enabled:
            return
        self.runtime = PluginConfig(
            cfg.connection,
            cfg.comment,
            AdapterClient(self.ctx, cfg.connection.adapter),
            self.ctx.paths.data_dir,
            self.ctx.paths.runtime_dir,
        )
        self.runtime.temp_dir.mkdir(parents=True, exist_ok=True)
        self.reviews = ReviewStore(self.ctx.paths.data_dir / "review")
        if self.reviews.load_error:
            self.ctx.logger.warning(self.reviews.load_error)
        self.state = AutoCommentState(self.ctx.paths.data_dir / "auto_comment_state.json")
        self.fetcher = ResourceFetcher(self.runtime)
        self.service = QzoneService(
            self.runtime,
            LLMAction(
                self.ctx,
                cfg.ai,
                timezone_name=cfg.schedule.timezone,
                reply_prompt=cfg.reply.reply_prompt,
                reply_model=cfg.reply.reply_model,
                fetcher=self.fetcher,
                available_models=self.available_models,
            ),
            state=self.state,
        )
        self.jobs = ScheduleRunner(
            self.ctx.logger,
            state_path=self.ctx.paths.data_dir / "schedule_state.json",
        )
        publish_expression = (
            build_schedule_expression(
                enabled=cfg.schedule.publish_enabled,
                repeat=cfg.schedule.publish_repeat,
                hour=cfg.schedule.publish_hour,
                minute=cfg.schedule.publish_minute,
            )
            if cfg.schedule.publish_enabled
            else ""
        )
        comment_expression = (
            build_schedule_expression(
                enabled=cfg.schedule.comment_enabled,
                repeat=cfg.schedule.comment_repeat,
                hour=cfg.schedule.comment_hour,
                minute=cfg.schedule.comment_minute,
            )
            if cfg.schedule.comment_enabled
            else ""
        )
        jitter_sec = max(0, int(cfg.schedule.publish_jitter_minutes or 0)) * 60
        offset_before = jitter_sec or int(cfg.schedule.publish_offset_before or 0)
        offset_after = jitter_sec or int(cfg.schedule.publish_offset_after or 0)
        comment_jitter_sec = max(0, int(cfg.schedule.comment_jitter_minutes or 0)) * 60

        for expr, job, name, before_sec, after_sec in (
            (
                publish_expression,
                self._scheduled_publish,
                "空间定时发帖",
                offset_before,
                offset_after,
            ),
            (
                comment_expression,
                self._scheduled_comment,
                "空间定时评论",
                comment_jitter_sec,
                comment_jitter_sec,
            ),
        ):
            self.jobs.start(
                expr,
                cfg.schedule.timezone,
                job,
                name,
                offset_before=before_sec,
                offset_after=after_sec,
            )

        if cfg.reply.auto_reply_enabled:
            self.jobs.start_interval(
                cfg.reply.check_interval_minutes,
                cfg.schedule.timezone,
                self._scheduled_auto_reply,
                "空间自动回评",
            )

    async def _unload_locked(self) -> None:
        if self.jobs:
            await self.jobs.stop()
        if self.auto_task:
            self.auto_task.cancel()
            await asyncio.gather(self.auto_task, return_exceptions=True)
        if self.service:
            await self.service.close()
        self.service = self.jobs = self.renderer = self.auto_task = None
        self.reviews = None
        self.state = None
        self.fetcher = None
        self.selections = PostSelections()
        self.incoming = IncomingImages()
        self._stream_names.clear()

    async def on_load(self):
        async with self._lifecycle_lock:
            await self._load_locked()

    async def on_unload(self):
        async with self._lifecycle_lock:
            await self._unload_locked()

    async def on_config_update(self, scope, config_data, version):
        if scope == "self":  # Runner 已应用新配置；原子重载，不出现空窗。
            async with self._lifecycle_lock:
                await self._unload_locked()
                await self._load_locked()

    def get_webui_config_schema(self, **kwargs):
        """使用 on_load 缓存的宿主模型列表为所有场景模型字段生成下拉框。"""
        schema = super().get_webui_config_schema(**kwargs)
        if not self.available_models:
            return schema
        sections = schema.get("sections", {})
        if not isinstance(sections, dict):
            return schema
        targets = (
            ("ai", "model", "宿主默认模型"),
            ("ai", "post_model", "跟随默认 AI 模型"),
            ("ai", "comment_model", "跟随默认 AI 模型"),
            ("ai", "vision_model", "自动选择（优先 vlm）"),
            ("reply", "reply_model", "跟随默认 AI 模型"),
        )
        for section_name, field_name, default_label in targets:
            section_fields = sections.get(section_name, {}).get("fields", {})
            field = (
                section_fields.get(field_name)
                if isinstance(section_fields, dict)
                else None
            )
            if not isinstance(field, dict):
                continue
            current = ""
            if self._plugin_config_instance is not None:
                section_cfg = getattr(self.config, section_name, None)
                current = str(getattr(section_cfg, field_name, "") or "").strip()
            choices = [HOST_DEFAULT_MODEL]
            choices.extend(self.available_models)
            if current and current not in choices:
                choices.append(current)
            field["ui_type"] = "select"
            field["choices"] = choices
            field["multiple"] = False
            field["i18n"] = {
                "zh-CN": {
                    f"choice:{HOST_DEFAULT_MODEL}": default_label,
                    **{f"choice:{model}": model for model in self.available_models},
                }
            }
        return schema

    def _format_time(self, timestamp: int) -> str:
        if not timestamp or timestamp <= 0:
            return "未知时间"
        try:
            zone = ZoneInfo(self.config.schedule.timezone)
            return datetime.fromtimestamp(timestamp, zone).strftime("%Y-%m-%d %H:%M")
        except Exception:  # noqa: BLE001 - fallback to local tz
            return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")

    async def _get_streams_list(self) -> list[dict]:
        try:
            raw = await self.ctx.chat.get_all_streams(platform="qq")
        except TypeError:
            raw = await self.ctx.chat.get_all_streams()
        except Exception:  # noqa: BLE001 - plugin boundary
            return []
        if isinstance(raw, dict):
            raw = raw.get("streams") or []
        return [s for s in raw if isinstance(s, dict)] if isinstance(raw, list) else []

    async def _stream_display_name(self, stream_id: str) -> str:
        sid = str(stream_id or "").strip()
        if not sid:
            return "未指定会话"
        if sid in self._stream_names:
            return self._stream_names[sid]
        for stream in await self._get_streams_list():
            item_id = str(
                stream.get("stream_id") or stream.get("session_id") or ""
            ).strip()
            if not item_id:
                continue
            label = (
                str(stream.get("group_name") or "").strip()
                or str(stream.get("user_cardname") or "").strip()
                or str(stream.get("user_nickname") or "").strip()
            )
            if label:
                self._stream_names[item_id] = label
        if sid in self._stream_names:
            return self._stream_names[sid]
        return sid if len(sid) <= 16 else f"{sid[:10]}..."

    async def _assert_account(self, account):
        if not QQ.fullmatch(account) or account != str(await self.service.get_uin()):
            raise ValueError("本会话的 QQ 与插件连接的空间账号不一致，请检查适配器配置")

    @HookHandler(
        "chat.command.before_execute",
        name="qzone_image_input",
        description="保存待审核写帖附图和管理员直接发帖附图",
    )
    async def capture_images(
        self, message=None, plugin_id="", matched_groups=None, **kwargs
    ):
        msg = message or {}
        sender = str(
            (msg.get("message_info") or {}).get("user_info", {}).get("user_id") or ""
        )
        verb = (matched_groups or {}).get("verb")
        if (
            plugin_id == PLUGIN_ID
            and self.service
            and msg.get("platform") == "qq"
            and (
                verb == "写说说"
                or (verb == "发说说" and sender in self.config.plugin.admins)
            )
        ):
            self.incoming.remember(msg)
        return {"action": "continue"}

    @Command(
        "qzone_command",
        description="查看及管理麦麦QQ空间；发送 /空间帮助 查看用法",
        pattern=COMMAND,
        intercept_message_level=1,
        timeout_ms=180000,
    )
    async def command(
        self,
        stream_id="",
        user_id="",
        platform="",
        matched_groups=None,
        message=None,
        **kwargs,
    ):
        if platform != "qq" or not stream_id or not QQ.fullmatch(str(user_id)):
            return False, None, False
        msg = message or {}
        verb, args = command_parts(matched_groups or {}, msg)
        try:
            service = self.service
            if not service:
                answer = "麦麦QQ空间插件未启用"
            elif verb == "空间帮助":
                answer = HELP
            elif (
                verb in ADMIN_COMMANDS
                and str(user_id) not in self.config.plugin.admins
            ):
                answer = "仅限空间管理员使用，请在插件配置 plugin.admins 中设置 QQ 号。"
            else:
                scope = (str(msg.get("account_id") or ""), stream_id, str(user_id))
                await self._assert_account(scope[0])
                answer = await self._run(verb, args, scope, msg)
        except (ValueError, RuntimeError) as exc:
            answer = str(exc)
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            # HTTP exceptions can contain signed URLs; never echo them into chat.
            self.ctx.logger.warning(
                "空间命令 %s 失败：%s", verb, safe_error_text(exc)
            )
            answer = "QQ 空间请求失败，请检查适配器登录状态、空间访问权限和网络。"
        if answer:
            await self.ctx.send.text(answer, stream_id)
        return True, None, True

    @staticmethod
    def _requester_name(message, user_id):
        info = (message.get("message_info") or {}).get("user_info") or {}
        for key in ("user_cardname", "user_nickname", "user_name", "nickname", "card"):
            val = str(info.get(key) or "").strip()
            if val:
                return val
        return str(user_id)

    @staticmethod
    def _review_id_arg(args):
        parts = str(args or "").strip().split(maxsplit=1)
        if not parts:
            return None
        return parts[0].lstrip("#") or None

    def _review_preview(
        self, item: ReviewItem, title: str, *, stream_label: str = ""
    ) -> str:
        created = self._format_time(item.created_at)
        kind = {"publish": "发帖", "comment": "评论", "reply": "回复"}.get(
            item.kind, item.kind
        )
        lines = [
            f"{title}｜稿件#{item.id}",
            f"类型：{kind}",
            f"提交人：{item.requester_name}（{item.requester_id}）",
            f"提交时间：{created}",
            f"来源会话：{stream_label or item.stream_id or '定时任务'}",
        ]
        if item.kind == "publish":
            if item.topic:
                lines.append(f"主题：{item.topic}")
            lines.append(f"正文：\n{item.content or '（纯图片）'}")
            if item.image_count:
                lines.append(f"图片：{item.image_count} 张")
        else:
            try:
                post = Post.model_validate(item.post or {})
            except Exception:  # noqa: BLE001 - plugin boundary
                post = Post()
            lines.extend(
                [
                    f"目标：{post.name or post.uin}（{post.uin}）",
                    f"原说说：\n{(post.text or post.rt_con or '（无正文）')[:1200]}",
                ]
            )
            if item.kind == "reply":
                try:
                    target_comment = Comment.model_validate(item.target_comment or {})
                except Exception:  # noqa: BLE001 - plugin boundary
                    target_comment = Comment(
                        uin=0,
                        nickname="未知",
                        content="",
                        create_time=0,
                    )
                lines.append(
                    f"被回复评论：\n{target_comment.nickname}：{target_comment.content}"
                )
                lines.append(f"拟回复：\n{item.content}")
            else:
                lines.append(f"拟评论：\n{item.content}")
        if item.last_error:
            lines.append(f"上次失败：{item.last_error}")
        lines.append(
            f"处理：过稿 {item.id} / 拒稿 {item.id} [理由] / 改稿 {item.id} <新内容> / 重写 {item.id}"
        )
        return "\n".join(lines)

    def _review_card_post(
        self, item: ReviewItem, title: str, *, stream_label: str = ""
    ) -> Post:
        created = self._format_time(item.created_at)
        kind = {"publish": "发帖", "comment": "评论", "reply": "回复"}.get(
            item.kind, item.kind
        )
        details = [
            f"{title}｜稿件#{item.id}",
            f"类型：{kind}",
            f"提交人：{item.requester_name}（{item.requester_id}）",
            f"提交时间：{created}",
            f"来源会话：{stream_label or item.stream_id or '定时任务'}",
        ]

        if item.kind == "publish":
            if item.topic:
                details.append(f"主题：{item.topic}")
            if item.image_count:
                details.append(f"图片：{item.image_count} 张")
            if item.last_error:
                details.append(f"上次失败：{item.last_error}")
            details.append(
                f"审核操作：过稿 {item.id} / 拒稿 {item.id} / 改稿 {item.id} / 重写 {item.id}"
            )
            return Post(
                name=item.requester_name or item.requester_id,
                text=item.content or "（纯图片投稿）",
                create_time=item.created_at,
                extra_text="\n".join(details),
            )

        try:
            post = Post.model_validate(item.post or {})
        except Exception:  # noqa: BLE001 - plugin boundary
            post = Post(create_time=item.created_at)
        details.append(f"目标：{post.name or post.uin}（{post.uin}）")
        if item.kind == "reply":
            try:
                target_comment = Comment.model_validate(item.target_comment or {})
            except Exception:  # noqa: BLE001 - plugin boundary
                target_comment = Comment(
                    uin=0,
                    nickname="未知",
                    content="",
                    create_time=0,
                )
            details.extend(
                [
                    f"被回复评论：\n{target_comment.nickname}：{target_comment.content}",
                    f"拟回复：\n{item.content}",
                ]
            )
        else:
            details.append(f"拟评论：\n{item.content}")
        if item.last_error:
            details.append(f"上次失败：{item.last_error}")
        details.append(
            f"审核操作：过稿 {item.id} / 拒稿 {item.id} / 改稿 {item.id} / 重写 {item.id}"
        )

        # 审核卡片复用原说说内容，但不重新请求头像和图片；审核图片单独嵌入。
        return post.model_copy(
            update={
                "name": post.name or "原说说",
                "uin": 0,
                "avatar_url": None,
                "images": [],
                "videos": [],
                "extra_text": "\n".join(details),
            }
        )

    async def _send_review_preview(self, item: ReviewItem, stream: str, title: str):
        if not stream:
            return
        images = []
        if item.image_count:
            try:
                images = await self.reviews.read_images(item)
            except ValueError as exc:
                await self.ctx.send.text(str(exc), stream)
                return

        stream_label = await self._stream_display_name(item.stream_id)
        path = None
        try:
            from .core.renderer import QzoneCardRenderer

            if self.renderer is None:
                self.renderer = QzoneCardRenderer(self.runtime)
            preview = self._review_card_post(item, title, stream_label=stream_label)
            path = await self.renderer.render_post(preview, local_images=images)
            if path:
                encoded = base64.b64encode(
                    await asyncio.to_thread(path.read_bytes)
                ).decode("ascii")
                await self.ctx.send.text(f"{title}｜稿件#{item.id}", stream)
                if await self.ctx.send.image(encoded, stream):
                    return
                self.ctx.logger.warning("审核卡片发送返回失败，回退文字详情")
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.ctx.logger.warning(
                "审核卡片渲染失败，回退文字：%s", safe_error_text(exc)
            )
        finally:
            if path:
                path.unlink(missing_ok=True)

        await self.ctx.send.text(
            self._review_preview(item, title, stream_label=stream_label), stream
        )

    def _review_notify_target(self) -> str:
        return (
            str(self.config.plugin.review_notify_stream or "").strip()
            or str(self.config.schedule.notify_stream or "").strip()
        )

    async def _announce_review(self, item: ReviewItem, stream: str):
        if stream:
            await self._send_review_preview(item, stream, "已提交管理员审核")
        notify_stream = str(self.config.plugin.review_notify_stream or "").strip()
        if notify_stream and notify_stream != stream:
            try:
                await self._send_review_preview(item, notify_stream, "收到新稿件")
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                self.ctx.logger.warning(
                    "审核通知发送失败：%s", type(exc).__name__
                )

    async def _notify_review_origin(self, item: ReviewItem, text: str, current_stream: str):
        if item.stream_id and item.stream_id != current_stream:
            try:
                await self.ctx.send.text(text, item.stream_id)
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                self.ctx.logger.warning(
                    "审核结果通知发送失败：%s", type(exc).__name__
                )

    def _comment_pos_bounds(self) -> tuple[int, int]:
        pos_min = max(1, int(self.config.comment.post_pos_min or 1))
        pos_max = max(pos_min, int(self.config.comment.post_pos_max or pos_min))
        return pos_min, pos_max

    async def _queue_publish(self, args, scope, message):
        stream = scope[1]
        images = await self.incoming.collect(self.ctx, message, stream)
        text = await self.service.llm.generate_post(topic=args or None, umo=stream)
        if not text.strip() and not images:
            raise ValueError("说说生成失败，本次未提交审核")
        async with self._review_lock:
            item = await self.reviews.add(
                kind="publish",
                requester_id=scope[2],
                requester_name=self._requester_name(message, scope[2]),
                stream_id=stream,
                content=text,
                topic=args,
                images=images,
            )
        await self._announce_review(item, stream)

    async def _queue_comments(self, args, scope, message):
        """手动指令触发评说说：不受一周单人冷却限制，支持指定具体序号或“随机”。"""
        stream = scope[1]
        raw_args = str(args or "").strip()
        parts = raw_args.split()
        is_random = bool(parts and parts[-1] == "随机")
        if is_random:
            target_part = " ".join(parts[:-1]).strip()
            target, _, _ = feed_args(target_part, 1)
            pos_min, pos_max = self._comment_pos_bounds()
            pool = await self.service.query_feeds(
                target_id=target,
                pos=pos_min - 1,
                num=pos_max - pos_min + 1,
                with_detail=False,
                no_self=True,
                no_commented=False,
                lookahead=0,
            )
            candidates = [
                p
                for p in pool
                if p.reference
                and not (self.state and self.state.is_post_commented(p.reference))
            ]
            if not candidates:
                return "所选范围没有可提交评论的说说"
            picked = await self.service.get_post_detail(random.choice(candidates))
            uin = await self.service.get_uin()
            if self.service._has_comment_from_uin(picked, uin):
                if self.state and picked.reference:
                    await self.state.mark_post_commented(picked.reference)
                return "随机抽到的说说已经评论过了，请重试或指定序号"
            posts = [picked]
        else:
            target, pos, count = feed_args(raw_args, 1)
            posts = await self.service.query_feeds(
                target_id=target,
                pos=pos,
                num=count,
                with_detail=True,
                no_self=True,
                no_commented=True,
                lookahead=0,
            )
        if not posts:
            return "所选范围没有可提交评论的说说"
        for post in posts:
            existing = self.reviews.find_pending_target(
                kind="comment",
                post_reference=post.reference,
            )
            if existing:
                await self._send_review_preview(
                    existing, stream, "该说说已有待审核评论"
                )
                continue
            content = await self.service.llm.generate_comment(post, umo=stream)
            async with self._review_lock:
                existing = self.reviews.find_pending_target(
                    kind="comment",
                    post_reference=post.reference,
                )
                if existing:
                    await self._send_review_preview(
                        existing, stream, "该说说已有待审核评论"
                    )
                    continue
                item = await self.reviews.add(
                    kind="comment",
                    requester_id=scope[2],
                    requester_name=self._requester_name(message, scope[2]),
                    stream_id=stream,
                    content=content,
                    post=post.model_dump(mode="json"),
                )
            await self._announce_review(item, stream)

    async def _queue_reply(self, args, scope, message):
        stream = scope[1]
        parts = args.split()
        if len(parts) > 2:
            raise ValueError("用法：回评 [短编号] [评论索引]")
        post = await self.service.get_post_detail(
            self.selections.resolve(scope, parts[0] if parts else 1)
        )
        uin = await self.service.get_uin()
        comments = [comment for comment in post.comments if comment.uin != uin]
        if not comments:
            return "没有可回复的评论"
        try:
            target_comment = comments[int(parts[1]) if len(parts) == 2 else -1]
        except (IndexError, ValueError):
            raise ValueError(
                f"评论索引无效：共有 {len(comments)} 条可回复评论，从 0 开始"
            ) from None
        existing = self.reviews.find_pending_target(
            kind="reply",
            post_reference=post.reference,
            comment_tid=target_comment.tid,
        )
        if existing:
            await self._send_review_preview(existing, stream, "该评论已有待审核回复")
            return
        content = await self.service.llm.generate_reply(
            post, target_comment, umo=stream
        )
        async with self._review_lock:
            existing = self.reviews.find_pending_target(
                kind="reply",
                post_reference=post.reference,
                comment_tid=target_comment.tid,
            )
            if existing:
                await self._send_review_preview(existing, stream, "该评论已有待审核回复")
                return
            item = await self.reviews.add(
                kind="reply",
                requester_id=scope[2],
                requester_name=self._requester_name(message, scope[2]),
                stream_id=stream,
                content=content,
                post=post.model_dump(mode="json"),
                target_comment=target_comment.model_dump(mode="json"),
            )
        await self._announce_review(item, stream)

    async def _review_list(self):
        pending = self.reviews.list_pending()
        if not pending:
            return "当前没有待审核稿件"
        lines = [f"待审核稿件 {len(pending)} 条："]
        for item in pending[-20:]:
            label = {"publish": "发帖", "comment": "评论", "reply": "回复"}.get(
                item.kind, item.kind
            )
            subject = item.content.replace("\n", " ")[:48]
            lines.append(
                f"#{item.id}【{label}】{item.requester_name}：{subject or '（图片）'}"
            )
        if len(pending) > 20:
            lines.append("仅显示最近 20 条，请用“查看稿件 <编号>”查看详情。")
        return "\n".join(lines)

    async def _review_view(self, args, stream):
        item = self.reviews.get_pending(self._review_id_arg(args))
        await self._send_review_preview(item, stream, "待审核稿件")

    async def _review_edit(self, args, scope):
        parts = str(args or "").strip().split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            raise ValueError("用法：改稿 <编号> <新内容>")
        async with self._review_lock:
            item = self.reviews.get_pending(parts[0].lstrip("#"))
            updated = await self.reviews.update_content(item, parts[1].strip())
        await self._send_review_preview(updated, scope[1], "已更新待审稿件")

    async def _review_rewrite(self, args, scope):
        parts = str(args or "").strip().split(maxsplit=1)
        item = self.reviews.get_pending(parts[0].lstrip("#") if parts else None)
        extra_hint = parts[1].strip() if len(parts) > 1 else ""
        if item.kind == "publish":
            topic = item.topic
            if extra_hint:
                topic = f"{topic}（修改要求：{extra_hint}）" if topic else extra_hint
            new_content = await self.service.llm.generate_post(
                topic=topic or None,
                umo=item.stream_id or scope[1],
            )
        elif item.kind == "comment":
            post = Post.model_validate(item.post or {})
            if extra_hint:
                post = post.model_copy(
                    update={"text": f"{post.text}\n（修改要求：{extra_hint}）"}
                )
            new_content = await self.service.llm.generate_comment(
                post, umo=item.stream_id or scope[1]
            )
        else:
            post = Post.model_validate(item.post or {})
            target_comment = Comment.model_validate(item.target_comment or {})
            if extra_hint:
                target_comment = target_comment.model_copy(
                    update={
                        "content": f"{target_comment.content}（修改要求：{extra_hint}）"
                    }
                )
            new_content = await self.service.llm.generate_reply(
                post, target_comment, umo=item.stream_id or scope[1]
            )
        async with self._review_lock:
            current = self.reviews.get_pending(item.id)
            updated = await self.reviews.update_content(current, new_content)
        await self._send_review_preview(updated, scope[1], "已重新生成稿件")

    async def _review_approve(self, args, scope):
        async with self._review_lock:
            item = self.reviews.get_pending(self._review_id_arg(args))
            try:
                if item.kind == "publish":
                    images = await self.reviews.read_images(item)
                    post = await self.service.publish_post(
                        text=item.content, images=images
                    )
                    self.selections.remember(scope, [post])
                    await self.reviews.mark(item, "approved", cleanup_images=True)
                    text = f"已通过稿件#{item.id}并发布\n{post.text}"
                elif item.kind == "comment":
                    post = Post.model_validate(item.post or {})
                    result = await self.service.comment_post(
                        post,
                        content=item.content,
                        umo=item.stream_id,
                        once=True,
                    )
                    if result:
                        action = "已评论并点赞" if result[1] else "已评论"
                        text = f"已通过稿件#{item.id}并{action}：{result[0].content}"
                        await self.reviews.mark(item, "approved")
                    else:
                        text = f"稿件#{item.id}未重复发送：该说说已有本账号评论"
                        await self.reviews.mark(
                            item,
                            "approved",
                            reason="该说说已有本账号评论，未重复发送",
                        )
                else:
                    post = Post.model_validate(item.post or {})
                    target_comment = Comment.model_validate(item.target_comment or {})
                    reply = await self.service.reply_to_comment(
                        post,
                        target_comment,
                        content=item.content,
                        umo=item.stream_id,
                    )
                    if self.state and post.reference:
                        await self.state.mark_comment_replied(
                            post.reference, target_comment.tid
                        )
                    text = f"已通过稿件#{item.id}并回复 {target_comment.nickname}：{reply.content}"
                    await self.reviews.mark(item, "approved")
            except Exception as exc:
                err_msg = safe_error_text(exc)
                self.ctx.logger.warning("审核稿件#%s执行失败：%s", item.id, err_msg)
                await self.reviews.record_error(item, err_msg)
                raise
        await self._notify_review_origin(
            item, "您的稿件已通过。\n" + text, scope[1]
        )
        return text

    async def _review_reject(self, args, scope):
        parts = str(args or "").strip().split(maxsplit=1)
        async with self._review_lock:
            item = self.reviews.get_pending(parts[0].lstrip("#") if parts else None)
            reason = parts[1].strip() if len(parts) > 1 else ""
            await self.reviews.mark(
                item, "rejected", reason=reason, cleanup_images=True
            )
        text = f"已拒绝稿件#{item.id}"
        if reason:
            text += f"\n理由：{reason}"
        user_text = f"您的稿件#{item.id}未通过。"
        if reason:
            user_text += f"\n理由：{reason}"
        await self._notify_review_origin(item, user_text, scope[1])
        return text

    async def _review_withdraw(self, args, scope):
        async with self._review_lock:
            item = await self.reviews.withdraw(self._review_id_arg(args), scope[2])
        return f"已撤回稿件#{item.id}"

    async def _run(self, verb, args, scope, message):
        service, stream = self.service, scope[1]
        if verb == "审核列表":
            return await self._review_list()
        if verb in ("查看稿件", "审稿"):
            return await self._review_view(args, stream)
        if verb in ("过稿", "通过稿件", "通过审核"):
            return await self._review_approve(args, scope)
        if verb in ("拒稿", "拒绝稿件", "拒绝审核"):
            return await self._review_reject(args, scope)
        if verb in ("改稿", "编辑稿件"):
            return await self._review_edit(args, scope)
        if verb in ("重写", "重生成"):
            return await self._review_rewrite(args, scope)
        if verb == "撤稿":
            return await self._review_withdraw(args, scope)
        if verb == "查看访客":
            return await service.view_visitor()
        if verb == "写说说":
            return await self._queue_publish(args, scope, message)
        if verb == "发说说":
            images = await self.incoming.collect(self.ctx, message, stream)
            post = await service.publish_post(text=args, images=images)
            self.selections.remember(scope, [post])
            return (
                "已发布（短编号 1）\n" + post.text
                if post.tid
                else "已发布，但服务端没有返回可供删除的编号。"
            )
        if verb == "删说说":
            post = self.selections.resolve(scope, args)
            await service.delete_post(post)
            self.selections.discard(post)
            return "已删除说说"
        if verb in ("回评", "回复评论"):
            return await self._queue_reply(args, scope, message)
        comment = verb in ("评说说", "读说说", "评论说说")
        if comment:
            return await self._queue_comments(args, scope, message)
        view = verb in ("看说说", "查看说说")
        if not (view or verb == "赞说说"):
            return HELP
        target, pos, count = feed_args(
            args, self.config.display.count if view else 1
        )
        posts = await service.query_feeds(
            target_id=target,
            pos=pos,
            num=count,
            with_detail=view,
            lookahead=0,
        )
        if view:
            self.selections.remember(scope, posts)
        if not posts:
            return "所选范围没有可操作的说说"
        if view:
            for index, post in enumerate(posts, 1):
                await self._show_post(stream, index, post)
            return None
        results = []
        for post in posts:
            try:
                await service.like_post(post)
                status = "已点赞"
            except (ValueError, RuntimeError) as exc:
                status = str(exc)
            results.append(f"{post.name or post.uin}：{status}")
        return "\n".join(results)

    async def _show_post(self, stream, index, post):
        label = f"【短编号 {index}】"
        if self.config.display.cards:
            path = None
            try:
                from .core.renderer import QzoneCardRenderer

                if self.renderer is None:
                    self.renderer = QzoneCardRenderer(self.runtime)
                preview = post.model_copy(update={"extra_text": label})
                path = await self.renderer.render_post(preview)
                if path:
                    encoded = base64.b64encode(
                        await asyncio.to_thread(path.read_bytes)
                    ).decode("ascii")
                    if await self.ctx.send.image(encoded, stream):
                        return
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                self.ctx.logger.warning("空间卡片回退文字：%s", safe_error_text(exc))
            finally:
                if path:
                    path.unlink(missing_ok=True)
        await self.ctx.send.text(f"{label}\n{post.to_str()[:3500]}", stream)

    async def _resolve_tool_scope(
        self, platform: str, stream_id: str, user_id: str
    ) -> tuple[str, str, str]:
        if not self.service or platform != "qq" or not stream_id:
            raise ValueError("当前会话不可用空间工具")
        streams = await self._get_streams_list()
        route = next(
            (
                s
                for s in streams
                if (s.get("stream_id") or s.get("session_id")) == stream_id
            ),
            {},
        )
        account_id = str(route.get("account_id") or "")
        await self._assert_account(account_id)
        return (account_id, stream_id, str(user_id or "ai_tool"))

    @Tool(
        "qzone_view",
        description="读取 QQ 空间说说并返回可用于后续评论/点赞/删除的短编号。查自己的空间可传 self，查好友动态留空。",
        platforms=["qq"],
        parameters=[
            ToolParameterInfo(
                name="qq",
                param_type=ToolParamType.STRING,
                description="目标 QQ 号；查自己可填 self，留空查询好友动态",
                required=False,
            ),
            ToolParameterInfo(
                name="pos",
                param_type=ToolParamType.INTEGER,
                description="从 0 开始的查询起点，0 表示最新一条",
                required=False,
            ),
            ToolParameterInfo(
                name="count",
                param_type=ToolParamType.INTEGER,
                description="读取条数（1～5，默认 1）",
                required=False,
            ),
            ToolParameterInfo(
                name="selection",
                param_type=ToolParamType.INTEGER,
                description="可选：直接定位本会话最近查看或发布的短编号（从 1 开始）",
                required=False,
            ),
            ToolParameterInfo(
                name="like",
                param_type=ToolParamType.BOOLEAN,
                description="是否顺带点赞（仅允许对单条明确选定的说说点赞，需开启主动操作工具）",
                required=False,
            ),
        ],
    )
    async def view_tool(
        self,
        qq="",
        pos=0,
        count=1,
        selection=0,
        like=False,
        platform="",
        stream_id="",
        user_id="",
        **kwargs,
    ):
        if (
            not self.service
            or not self.config.ai.allow_view_tool
            or platform != "qq"
            or not stream_id
        ):
            return {"content": "此会话未启用空间查询工具"}

        want_like = bool(like)
        if want_like and not self.config.ai.allow_action_tools:
            return {"content": "此会话未启用空间主动操作工具，无法点赞"}

        try:
            scope = await self._resolve_tool_scope(platform, stream_id, user_id)
            sel = int(selection or 0)
            if sel > 0:
                posts = [
                    await self.service.get_post_detail(
                        self.selections.resolve(scope, sel)
                    )
                ]
                first_number = sel
            else:
                raw_qq = str(qq or "").strip().lstrip("@").strip()
                try:
                    start_pos = max(0, int(pos or 0))
                except (TypeError, ValueError):
                    return {"content": "pos 必须是非负整数"}
                try:
                    num = max(1, min(5, int(count or 1)))
                except (TypeError, ValueError):
                    num = 1
                if want_like and num != 1:
                    return {"content": "请先查看说说，再通过短编号或单条查询点赞"}

                if raw_qq.lower() in _SELF_QQ_ALIASES:
                    target_id = str(await self.service.get_uin())
                elif raw_qq:
                    if not QQ.fullmatch(raw_qq):
                        return {"content": "QQ 号无效"}
                    target_id = raw_qq
                else:
                    target_id = None

                posts = await self.service.query_feeds(
                    target_id=target_id,
                    pos=start_pos,
                    num=num,
                    with_detail=True,
                )
                if not posts:
                    return {"content": "没有可见说说"}
                self.selections.remember(scope, posts)
                first_number = 1

            liked_note = ""
            if want_like:
                await self.service.like_post(posts[0])
                liked_note = "（已点赞）"

            blocks = [
                f"【短编号 {idx}】{liked_note if idx == first_number else ''}\n{post.to_str()}"
                for idx, post in enumerate(posts, first_number)
            ]
            return {"content": "\n\n".join(blocks)[:3500]}
        except (ValueError, RuntimeError) as exc:
            return {"content": f"空间查询失败：{exc}"}
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.ctx.logger.warning("空间查询工具失败：%s", safe_error_text(exc))
            return {"content": "空间查询失败，请检查适配器和访问权限"}

    @Tool(
        "qzone_comment",
        description="对指定短编号的 QQ 空间说说发表一级评论（先用 qzone_view 获取短编号）。",
        platforms=["qq"],
        parameters=[
            ToolParameterInfo(
                name="selection",
                param_type=ToolParamType.INTEGER,
                description="本会话最近查看或发布的说说短编号（从 1 开始）",
                required=True,
            ),
            ToolParameterInfo(
                name="comment_text",
                param_type=ToolParamType.STRING,
                description="评论正文；留空时由插件结合说说图文自动生成",
                required=False,
            ),
        ],
    )
    async def comment_tool(
        self,
        selection=1,
        comment_text="",
        platform="",
        stream_id="",
        user_id="",
        **kwargs,
    ):
        if (
            not self.service
            or not self.config.ai.allow_action_tools
            or platform != "qq"
            or not stream_id
        ):
            return {"content": "此会话未启用空间主动操作工具"}
        try:
            scope = await self._resolve_tool_scope(platform, stream_id, user_id)
            post = await self.service.get_post_detail(
                self.selections.resolve(scope, selection)
            )
            manual_text = str(comment_text or "").strip()
            if self.config.ai.tool_require_review:
                existing = self.reviews.find_pending_target(
                    kind="comment", post_reference=post.reference
                )
                if existing:
                    return {
                        "content": f"该说说已有待审核评论（稿件#{existing.id}）：{existing.content}"
                    }
                content = manual_text or await self.service.llm.generate_comment(
                    post, umo=stream_id
                )
                async with self._review_lock:
                    item = await self.reviews.add(
                        kind="comment",
                        requester_id=str(user_id or "ai_tool"),
                        requester_name=f"AI工具({user_id or '麦麦'})",
                        stream_id=stream_id,
                        content=content,
                        post=post.model_dump(mode="json"),
                    )
                await self._announce_review(item, stream_id)
                return {
                    "content": f"评论已提交管理员审核（稿件#{item.id}）：{content}"
                }

            result = await self.service.comment_post(
                post,
                content=manual_text or None,
                umo=stream_id,
                once=False,
                like=False,
            )
            if result is None:
                return {"content": "该说说已有评论正在发送"}
            return {"content": f"已评论短编号 {selection}：{result[0].content}"}
        except (ValueError, RuntimeError) as exc:
            return {"content": f"评论说说失败：{exc}"}
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.ctx.logger.warning("空间评论工具失败：%s", safe_error_text(exc))
            return {"content": "评论说说失败，请检查适配器和访问权限"}

    @Tool(
        "qzone_publish",
        description="发布一条 QQ 空间说说（开启审核时提交管理员审核，关闭审核时仅限管理员直接发布）。",
        platforms=["qq"],
        parameters=[
            ToolParameterInfo(
                name="text",
                param_type=ToolParamType.STRING,
                description="要发布的说说正文内容",
                required=True,
            ),
        ],
    )
    async def publish_tool(
        self,
        text="",
        platform="",
        stream_id="",
        user_id="",
        **kwargs,
    ):
        if (
            not self.service
            or not self.config.ai.allow_action_tools
            or platform != "qq"
            or not stream_id
        ):
            return {"content": "此会话未启用空间主动操作工具"}
        body = str(text or "").strip()
        if not body:
            return {"content": "请提供说说正文"}
        try:
            scope = await self._resolve_tool_scope(platform, stream_id, user_id)
            if self.config.ai.tool_require_review:
                async with self._review_lock:
                    item = await self.reviews.add(
                        kind="publish",
                        requester_id=str(user_id or "ai_tool"),
                        requester_name=f"AI工具({user_id or '麦麦'})",
                        stream_id=stream_id,
                        content=body,
                        topic="AI对话发帖",
                    )
                await self._announce_review(item, stream_id)
                return {
                    "content": f"说说已提交管理员审核（稿件#{item.id}），管理员过稿后将自动发布。"
                }

            if str(user_id) not in self.config.plugin.admins:
                return {"content": "仅限空间管理员直接通过 AI 工具发说说"}
            post = await self.service.publish_post(text=body)
            self.selections.remember(scope, [post])
            return {"content": f"已发布说说（短编号 1）：{post.text}"}
        except (ValueError, RuntimeError) as exc:
            return {"content": f"发布说说失败：{exc}"}
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.ctx.logger.warning("空间发帖工具失败：%s", safe_error_text(exc))
            return {"content": "发布说说失败，请检查适配器和访问权限"}

    @Tool(
        "qzone_delete",
        description="删除机器人发布的一条 QQ 空间说说（仅限管理员，使用短编号）。",
        platforms=["qq"],
        parameters=[
            ToolParameterInfo(
                name="selection",
                param_type=ToolParamType.INTEGER,
                description="要删除的说说短编号（从 1 开始，来自 qzone_view 或 qzone_publish）",
                required=True,
            ),
        ],
    )
    async def delete_tool(
        self,
        selection=1,
        platform="",
        stream_id="",
        user_id="",
        **kwargs,
    ):
        if (
            not self.service
            or not self.config.ai.allow_action_tools
            or platform != "qq"
            or not stream_id
        ):
            return {"content": "此会话未启用空间主动操作工具"}
        if str(user_id) not in self.config.plugin.admins:
            return {"content": "仅限空间管理员可删除说说"}
        try:
            scope = await self._resolve_tool_scope(platform, stream_id, user_id)
            post = self.selections.resolve(scope, selection)
            await self.service.delete_post(post)
            self.selections.discard(post)
            return {"content": f"已删除短编号 {selection} 的说说"}
        except (ValueError, RuntimeError) as exc:
            return {"content": f"删除说说失败：{exc}"}
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.ctx.logger.warning("空间删帖工具失败：%s", safe_error_text(exc))
            return {"content": "删除说说失败，请检查适配器和访问权限"}

    async def _notify(self, text):
        stream = self.config.schedule.notify_stream
        if not stream:
            return
        try:
            await self.ctx.send.text(text, stream)
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.ctx.logger.warning("空间通知发送失败：%s", safe_error_text(exc))

    async def _scheduled_publish(self):
        if not self.service:
            return
        try:
            async with self._publish_lock:
                base_prob = int(self.config.schedule.publish_base_prob or 100)
                step_prob = int(self.config.schedule.publish_prob_step or 0)
                effective_prob = (
                    self.state.effective_publish_prob(base_prob, step_prob)
                    if self.state
                    else max(1, min(100, base_prob))
                )
                if effective_prob < 100:
                    roll = random.randint(1, 100)
                    if roll > effective_prob:
                        misses = (
                            await self.state.record_publish_miss()
                            if self.state
                            else 0
                        )
                        next_prob = (
                            self.state.effective_publish_prob(base_prob, step_prob)
                            if self.state
                            else effective_prob
                        )
                        self.ctx.logger.info(
                            "定时发帖本次未触发（判定 %s > %s%%），已连续跳过 %s 次，下次概率提升至 %s%%",
                            roll,
                            effective_prob,
                            misses,
                            next_prob,
                        )
                        return

                if self.config.schedule.publish_require_review:
                    text = await self.service.llm.generate_post(topic=None, umo=None)
                    if not text or not text.strip():
                        raise ValueError("定时说说生成失败，未提交审核")
                    notify_stream = self._review_notify_target()
                    async with self._review_lock:
                        item = await self.reviews.add(
                            kind="publish",
                            requester_id="schedule",
                            requester_name="定时任务",
                            stream_id=notify_stream,
                            content=text,
                            topic="定时发帖",
                        )
                    if self.state:
                        await self.state.reset_publish_miss()
                    if notify_stream:
                        await self._send_review_preview(
                            item, notify_stream, "定时说说待审核"
                        )
                    else:
                        self.ctx.logger.warning(
                            "定时说说已加入审核队列（稿件#%s），但未配置审核通知聊天流",
                            item.id,
                        )
                else:
                    post = await self.service.generate_and_publish()
                    if self.state:
                        await self.state.reset_publish_miss()
                    await self._notify("定时说说已发布：" + post.text)
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            reason = safe_error_text(exc)
            self.ctx.logger.warning("空间定时发帖失败：%s", reason)
            await self._notify("定时说说发布失败：" + reason)

    async def _collect_auto_comment_candidates(self, self_uin: int) -> list[str] | None:
        """收集好友及所有群成员作为随机自动评论候选池；若协议端不支持则返回 None 以便回退动态流。"""
        scope = str(self.config.comment.target_scope or "friends_and_groups")
        ignore_users = {str(u).strip() for u in self.config.comment.ignore_users if str(u).strip()}
        ignore_groups = {str(g).strip() for g in self.config.comment.ignore_groups if str(g).strip()}
        cooldown_days = int(self.config.comment.user_cooldown_days or 7)
        self_str = str(self_uin)

        discovered: set[str] = set()
        any_source_succeeded = False

        if scope in ("friends_and_groups", "friends_only"):
            try:
                friends = await self.runtime.client.call_action_list("get_friend_list")
                any_source_succeeded = True
                for item in friends:
                    uid = str(item.get("user_id") or "").strip()
                    if QQ.fullmatch(uid):
                        discovered.add(uid)
            except Exception as exc:  # noqa: BLE001 - optional OneBot list
                self.ctx.logger.debug("获取好友列表失败：%s", safe_error_text(exc))

        if scope in ("friends_and_groups", "groups_only"):
            try:
                groups = await self.runtime.client.call_action_list("get_group_list")
                any_source_succeeded = True
                group_ids = [
                    str(g.get("group_id") or "").strip()
                    for g in groups
                    if str(g.get("group_id") or "").strip()
                    and str(g.get("group_id") or "").strip() not in ignore_groups
                ]
                sem = asyncio.Semaphore(6)

                async def fetch_members(gid: str) -> list[str]:
                    async with sem:
                        try:
                            gid_param = int(gid) if gid.isdigit() else gid
                            members = await self.runtime.client.call_action_list(
                                "get_group_member_list", group_id=gid_param
                            )
                        except Exception:  # noqa: BLE001 - skip failed group
                            return []
                        return [
                            str(m.get("user_id") or "").strip()
                            for m in members
                            if QQ.fullmatch(str(m.get("user_id") or "").strip())
                        ]

                member_lists = await asyncio.gather(
                    *(fetch_members(gid) for gid in group_ids)
                )
                for member_ids in member_lists:
                    discovered.update(member_ids)
            except Exception as exc:  # noqa: BLE001 - optional OneBot list
                self.ctx.logger.debug("获取群成员列表失败：%s", safe_error_text(exc))

        if not any_source_succeeded:
            return None

        candidates = [
            uid
            for uid in discovered
            if uid != self_str
            and uid not in ignore_users
            and not (
                self.state
                and self.state.is_user_in_cooldown(uid, cooldown_days=cooldown_days)
            )
        ]
        random.shuffle(candidates)
        return candidates

    async def _submit_auto_comment_post(
        self, post: Post, *, stream=None, source: str = "auto"
    ) -> bool:
        """执行单条说说的自动评论（直发或进入审核队列）。"""
        label = post.name or str(post.uin)
        require_review = bool(self.config.schedule.comment_require_review)
        notify_stream = self._review_notify_target()
        requester_name = "定时评论" if source == "schedule" else "自动评论"

        if require_review:
            if self.reviews.find_pending_target(
                kind="comment", post_reference=post.reference
            ):
                return False
            content = await self.service.llm.generate_comment(post, umo=stream)
            async with self._review_lock:
                if self.reviews.find_pending_target(
                    kind="comment", post_reference=post.reference
                ):
                    return False
                item = await self.reviews.add(
                    kind="comment",
                    requester_id=source,
                    requester_name=requester_name,
                    stream_id=notify_stream,
                    content=content,
                    post=post.model_dump(mode="json"),
                )
            if notify_stream:
                await self._send_review_preview(
                    item, notify_stream, f"{requester_name}待审核"
                )
            else:
                self.ctx.logger.warning(
                    "%s已加入审核队列（稿件#%s），但未配置审核通知聊天流",
                    requester_name,
                    item.id,
                )
            return True

        result = await self.service.comment_post(post, once=True, umo=stream)
        if result:
            await self._notify(f"已自动评论 {label} 的说说：{result[0].content}")
            return True
        return False

    async def _auto_comment_user(
        self, target_id: str, *, stream=None, source: str = "auto"
    ) -> tuple[str, str]:
        """自动随机查看指定用户的 1 条说说并评论，严格遵守单人冷却、无权限静默跳过与已评防重。"""
        cooldown_days = int(self.config.comment.user_cooldown_days or 7)
        if self.state and self.state.is_user_in_cooldown(
            target_id, cooldown_days=cooldown_days
        ):
            return "skip_cooldown", ""

        pos_min, pos_max = self._comment_pos_bounds()
        self_uin = await self.service.get_uin()

        try:
            posts = await self.service.backend.list_posts(target_id, 0, pos_max)
        except Exception as exc:  # noqa: BLE001 - isolate per-user error
            reason = safe_error_text(exc)
            if _is_permission_error(reason):
                if self.state:
                    await self.state.mark_no_perm(target_id)
                self.ctx.logger.info("自动评论跳过无权限空间：QQ %s", target_id)
                return "skip_no_perm", ""
            return "error", f"{target_id}：{reason}"

        # 已成功访问过该用户空间，记录冷却（默认 7 天内不再自动查看该用户）。
        if self.state:
            await self.state.mark_visited(target_id)

        window = posts[pos_min - 1 : pos_max]
        candidates = [
            post
            for post in window
            if post.reference
            and post.uin != self_uin
            and not (self.state and self.state.is_post_commented(post.reference))
            and not self.reviews.find_pending_target(
                kind="comment", post_reference=post.reference
            )
        ]
        if not candidates:
            return "skip_empty", ""

        # 每次只随机查看并处理 1 条说说。
        picked = random.choice(candidates)
        try:
            detail = await self.service.get_post_detail(picked)
        except Exception as exc:  # noqa: BLE001 - isolate per-user error
            reason = safe_error_text(exc)
            if _is_permission_error(reason):
                if self.state:
                    await self.state.mark_no_perm(target_id)
                self.ctx.logger.info("自动评论跳过无权限说说：QQ %s", target_id)
                return "skip_no_perm", ""
            return "error", f"{picked.name or target_id}：{reason}"

        if self.service._has_comment_from_uin(detail, self_uin):
            if self.state and detail.reference:
                await self.state.mark_post_commented(detail.reference)
            return "skip_empty", ""

        try:
            acted = await self._submit_auto_comment_post(
                detail, stream=stream, source=source
            )
        except Exception as exc:  # noqa: BLE001 - isolate per-user error
            reason = safe_error_text(exc)
            label = detail.name or str(detail.uin)
            self.ctx.logger.warning("自动评论 %s 失败：%s", label, reason)
            return "error", f"{label}：{reason}"
        return ("commented", detail.name or target_id) if acted else ("skip_empty", "")

    async def _auto_comment(self, target=None, stream=None, *, source: str = "auto"):
        if target:
            status, detail = await self._auto_comment_user(
                str(target), stream=stream, source=source
            )
            if status == "commented":
                return 1, []
            if status == "error" and detail:
                return 0, [detail]
            return 0, []

        self_uin = await self.service.get_uin()
        max_per_run = max(1, int(self.config.comment.max_per_run or 1))
        candidates = await self._collect_auto_comment_candidates(self_uin)

        if candidates is not None:
            commented = 0
            failures = []
            max_attempts = max(20, max_per_run * 15)
            for uid in candidates[:max_attempts]:
                if commented >= max_per_run:
                    break
                status, detail = await self._auto_comment_user(
                    uid, stream=stream, source=source
                )
                if status == "commented":
                    commented += 1
                elif status == "error" and detail:
                    failures.append(detail)
            return commented, failures

        # 回退路径：若协议端未实现好友/群成员列表接口，则回退好友动态流并仍遵守周冷却与已评防重。
        posts = await self.service.query_feeds(
            target_id=None,
            num=max(5, max_per_run),
            no_self=True,
            no_commented=True,
            lookahead=4,
        )
        cooldown_days = int(self.config.comment.user_cooldown_days or 7)
        commented = 0
        failures = []
        seen_users: set[str] = set()
        for post in posts:
            if commented >= max_per_run and source == "schedule":
                break
            uid = str(post.uin)
            label = post.name or uid
            if (
                uid in self.config.comment.ignore_users
                or uid in seen_users
                or (
                    self.state
                    and self.state.is_user_in_cooldown(uid, cooldown_days=cooldown_days)
                )
            ):
                continue
            seen_users.add(uid)
            try:
                acted = await self._submit_auto_comment_post(
                    post, stream=stream, source=source
                )
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                reason = safe_error_text(exc)
                failures.append(f"{label}：{reason}")
                self.ctx.logger.warning("自动评论 %s 失败：%s", label, reason)
                continue
            if self.state:
                await self.state.mark_visited(uid)
            if acted:
                commented += 1
        return commented, failures

    async def _scheduled_comment(self):
        if not self.service:
            return
        try:
            async with self._auto_comment_lock:
                commented, failures = await self._auto_comment(source="schedule")
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            reason = safe_error_text(exc)
            self.ctx.logger.warning("空间定时评论失败：%s", reason)
            await self._notify("定时评论失败：" + reason)
            return
        if failures:
            detail = "\n".join(failures[:3])
            await self._notify(
                f"定时评论完成：成功 {commented} 条，失败 {len(failures)} 条\n{detail}"
            )

    @staticmethod
    def _has_self_reply(post: Post, target: Comment, self_uin: int) -> bool:
        root_tid = target.parent_tid if target.parent_tid is not None else target.tid
        for item in post.comments:
            if item.uin != self_uin or item.parent_tid is None:
                continue
            if str(item.parent_tid) != str(root_tid):
                continue
            if target.parent_tid is None:
                return True
            if str(target.uin) in item.content or (
                target.nickname and target.nickname in item.content
            ):
                return True
        return False

    async def _scheduled_auto_reply(self):
        """定期检查自己近期说说下的新评论，自动回复或推送审核。"""
        if not self.service or not self.config.reply.auto_reply_enabled:
            return
        try:
            async with self._auto_reply_lock:
                self_uin = await self.service.get_uin()
                post_count = max(1, min(10, int(self.config.reply.check_post_count or 3)))
                ignore_users = {
                    str(u).strip()
                    for u in self.config.reply.ignore_users
                    if str(u).strip()
                }
                posts = await self.service.query_feeds(
                    target_id=str(self_uin),
                    pos=0,
                    num=post_count,
                    with_detail=True,
                    lookahead=0,
                )
                require_review = bool(self.config.reply.auto_reply_require_review)
                notify_stream = self._review_notify_target()

                for post in posts:
                    if not post.reference:
                        continue
                    for comment in post.comments:
                        if (
                            comment.uin == self_uin
                            or comment.tid is None
                            or str(comment.uin) in ignore_users
                        ):
                            continue
                        if self.state and self.state.is_comment_replied(
                            post.reference, comment.tid
                        ):
                            continue
                        if self._has_self_reply(post, comment, self_uin):
                            if self.state:
                                await self.state.mark_comment_replied(
                                    post.reference, comment.tid
                                )
                            continue
                        if self.reviews.find_pending_target(
                            kind="reply",
                            post_reference=post.reference,
                            comment_tid=comment.tid,
                        ):
                            continue

                        try:
                            content = await self.service.llm.generate_reply(
                                post, comment
                            )
                            if require_review:
                                async with self._review_lock:
                                    if self.reviews.find_pending_target(
                                        kind="reply",
                                        post_reference=post.reference,
                                        comment_tid=comment.tid,
                                    ):
                                        continue
                                    item = await self.reviews.add(
                                        kind="reply",
                                        requester_id="auto_reply",
                                        requester_name="自动回评",
                                        stream_id=notify_stream,
                                        content=content,
                                        post=post.model_dump(mode="json"),
                                        target_comment=comment.model_dump(mode="json"),
                                    )
                                if notify_stream:
                                    await self._send_review_preview(
                                        item, notify_stream, "自动回评待审核"
                                    )
                            else:
                                reply = await self.service.reply_to_comment(
                                    post, comment, content=content
                                )
                                if self.state:
                                    await self.state.mark_comment_replied(
                                        post.reference, comment.tid
                                    )
                                await self._notify(
                                    f"已自动回复 {comment.nickname} 的评论：{reply.content}"
                                )
                        except Exception as exc:  # noqa: BLE001 - isolate per comment
                            self.ctx.logger.warning(
                                "自动回评 %s 失败：%s",
                                comment.nickname or comment.uin,
                                safe_error_text(exc),
                            )
        except Exception as exc:  # noqa: BLE001 - task boundary
            self.ctx.logger.warning("空间自动回评检查失败：%s", safe_error_text(exc))

    @HookHandler(
        "chat.receive.after_process",
        name="qzone_message",
        mode=HookMode.OBSERVE,
        description="按配置概率评论发言人的空间，不阻塞消息处理",
    )
    async def observe(self, message=None, **kwargs):
        msg = message or {}
        stream = msg.get("session_id")
        user = str(
            (msg.get("message_info") or {}).get("user_info", {}).get("user_id") or ""
        )
        account = str(msg.get("account_id") or "")
        cfg = self.config.comment
        probability = max(0, min(1000, int(cfg.read_prob_permille or 0)))
        cooldown_days = int(cfg.user_cooldown_days or 7)
        if (
            not self.service
            or msg.get("platform") != "qq"
            or stream not in cfg.watch_streams
            or msg.get("is_notify")
            or user == account
            or not QQ.fullmatch(user)
            or user in cfg.ignore_users
            or (
                self.state
                and self.state.is_user_in_cooldown(user, cooldown_days=cooldown_days)
            )
            or COMMAND_RE.match(str(msg.get("processed_plain_text") or "").strip())
            or probability <= 0
            or random.randrange(1000) >= probability
            or (self.auto_task and not self.auto_task.done())
        ):
            return

        async def run():
            async with self._auto_comment_lock:
                try:
                    await self._assert_account(account)
                    await self._auto_comment(user, stream, source="auto")
                except Exception as exc:  # noqa: BLE001 - plugin boundary
                    self.ctx.logger.warning(
                        "空间自动评论失败：%s", safe_error_text(exc)
                    )

        self.auto_task = asyncio.create_task(run())

    @API("webui_feed", description="只读预览好友最近的动态", version="1")
    async def webui_feed(self):
        if not self.service:
            return {"status": "插件未启用", "posts": []}
        try:
            posts = await self.service.query_feeds(num=self.config.display.count)
            return {
                "status": f"共 {len(posts)} 条动态",
                "posts": [
                    {
                        "author": p.name or str(p.uin),
                        "content": p.text or p.rt_con or "[图文动态]",
                    }
                    for p in posts
                ],
            }
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.ctx.logger.warning(
                "WebUI 空间动态读取失败：%s", safe_error_text(exc)
            )
            return {
                "status": "未能读取好友动态，请检查连接状态和空间权限",
                "posts": [],
            }

    @API("webui_status", description="查看适配器连接、空间账号与审核状态", version="1")
    async def webui_status(self):
        if not self.service:
            account = "插件未启用"
        else:
            try:
                uin, name = await self.service.get_account()
                account = f"{name}（{uin}）"
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                self.ctx.logger.warning(
                    "WebUI 空间账号读取失败：%s", safe_error_text(exc)
                )
                account = "未连接，请检查 QQ 适配器、插件配置和登录状态"
        adapter_label = (
            "SnowLuma 适配器"
            if self.config.connection.adapter == "snowluma"
            else "NapCat 插件版适配器"
        )
        backend_label = (
            "网页 Cookie 模式"
            if self.config.connection.backend == "web"
            else "OneBot 空间扩展模式"
        )
        pending_count = len(self.reviews.list_pending()) if self.reviews else 0
        schedule_summary = self.jobs.get_summary() if self.jobs else "未启用定时任务"

        if not self.config.schedule.publish_enabled:
            prob_status = "未启用定时发帖"
        else:
            base_prob = int(self.config.schedule.publish_base_prob or 100)
            step_prob = int(self.config.schedule.publish_prob_step or 0)
            misses = self.state.publish_miss_count if self.state else 0
            eff = (
                self.state.effective_publish_prob(base_prob, step_prob)
                if self.state
                else base_prob
            )
            if step_prob > 0:
                prob_status = f"当前 {eff}%（基础 {base_prob}%，+{step_prob}%/次，已累计跳过 {misses} 次）"
            else:
                prob_status = f"{eff}%"

        return {
            "account": account,
            "backend": backend_label,
            "adapter": adapter_label,
            "pending_reviews": f"{pending_count} 条待审" if pending_count else "0 条",
            "schedule_status": schedule_summary,
            "publish_prob_status": prob_status,
        }


def create_plugin():
    return QzonePlugin()
