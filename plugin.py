"""QQ 空间插件：基于饰乐的 astrbot_plugin_qzone 适配到 MaiBot 1.4 / SDK 2。"""

import asyncio
import base64
import random
import sys
from datetime import datetime
from pathlib import Path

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
from .core.review import ReviewItem, ReviewStore
from .core.schedule import ScheduleRunner, build_schedule_expression
from .core.service import QzoneService

PLUGIN_ID = "local.maibot-qzone"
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
}
ADMIN_COMMANDS = {"查看访客", "发说说", "删说说", *REVIEW_ADMIN_COMMANDS}
HELP = (
    "QQ 空间｜从 1 开始编号\n"
    "看说说 / 赞说说 [@QQ号] [序号或范围]\n"
    "写说说 [主题]：AI 生成后提交管理员审核\n"
    "评说说 / 读说说 [@QQ号] [序号]：生成评论后提交管理员审核\n"
    "回评 [短编号] [评论索引]：生成回复后提交管理员审核\n"
    "撤稿 <编号>：撤回自己尚未审核的稿件\n"
    "管理员：审核列表、查看稿件 <编号>、过稿 <编号>、拒稿 <编号> [理由]\n"
    "管理员还可直接发说说、删说说和查看访客。\n"
    "短编号取自你在本会话最近一次看帖或发帖，15 分钟内有效。"
)


class QzonePlugin(MaiBotPlugin):
    config_model = Settings

    def __init__(self):
        super().__init__()
        self.lock = asyncio.Lock()
        self.service = None
        self.jobs = None
        self.renderer = None
        self.selections = PostSelections()
        self.incoming = IncomingImages()
        self.reviews = None
        self.auto_task = None
        self.available_models: list[str] = []

    async def on_load(self):
        async with self.lock:
            if self.service is not None:
                return
            cfg = self.config
            if not cfg.plugin.enabled:
                return
            try:
                models = await self.ctx.llm.get_available_models()
                self.available_models = sorted(
                    {str(model).strip() for model in models if str(model).strip()}
                )
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                self.available_models = []
                self.ctx.logger.warning(
                    "读取宿主模型列表失败：%s", type(exc).__name__
                )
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
            self.service = QzoneService(self.runtime, LLMAction(self.ctx, cfg.ai))
            self.jobs = ScheduleRunner(self.ctx.logger)
            publish_expression = build_schedule_expression(
                enabled=cfg.schedule.publish_enabled,
                repeat=cfg.schedule.publish_repeat,
                hour=cfg.schedule.publish_hour,
                minute=cfg.schedule.publish_minute,
            ) or cfg.schedule.publish_cron
            comment_expression = build_schedule_expression(
                enabled=cfg.schedule.comment_enabled,
                repeat=cfg.schedule.comment_repeat,
                hour=cfg.schedule.comment_hour,
                minute=cfg.schedule.comment_minute,
            ) or cfg.schedule.comment_cron
            for expr, job, name, offset_before, offset_after in (
                (
                    publish_expression,
                    self._scheduled_publish,
                    "空间定时发帖",
                    cfg.schedule.publish_offset_before,
                    cfg.schedule.publish_offset_after,
                ),
                (comment_expression, self._scheduled_comment, "空间定时评论", 0, 0),
            ):
                self.jobs.start(
                    expr,
                    cfg.schedule.timezone,
                    job,
                    name,
                    offset_before=offset_before,
                    offset_after=offset_after,
                )

    async def on_unload(self):
        if self.jobs:
            await self.jobs.stop()
        if self.auto_task:
            self.auto_task.cancel()
            await asyncio.gather(self.auto_task, return_exceptions=True)
        async with self.lock:
            if self.service:
                await self.service.close()
            self.service = self.jobs = self.renderer = self.auto_task = None
            self.reviews = None
            self.selections = PostSelections()
            self.incoming = IncomingImages()

    async def on_config_update(self, scope, config_data, version):
        if scope == "self":  # Runner 已应用新配置；不沿用旧账号的登录态或短编号。
            await self.on_unload()
            await self.on_load()

    def get_webui_config_schema(self, **kwargs):
        """使用 on_load 缓存的宿主模型列表生成模型下拉框。"""
        schema = super().get_webui_config_schema(**kwargs)
        if not self.available_models:
            return schema
        field = schema.get("sections", {}).get("ai", {}).get("fields", {}).get("model")
        if not isinstance(field, dict):
            return schema
        current = ""
        if self._plugin_config_instance is not None:
            current = str(self.config.ai.model or "").strip()
        choices = [HOST_DEFAULT_MODEL]
        choices.extend(self.available_models)
        if current and current not in choices:
            choices.append(current)
        field["ui_type"] = "select"
        field["choices"] = choices
        field["multiple"] = False
        field["i18n"] = {
            "zh-CN": {
                f"choice:{HOST_DEFAULT_MODEL}": "宿主默认模型",
                **{f"choice:{model}": model for model in self.available_models},
            }
        }
        return schema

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
        description="查看及管理 QQ 空间；发送 /空间帮助 查看用法",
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
        async with self.lock:
            try:
                if not self.service:
                    answer = "QQ 空间插件未启用"
                elif verb == "空间帮助":
                    answer = HELP
                elif (
                    verb in ADMIN_COMMANDS
                    and str(user_id) not in self.config.plugin.admins
                ):
                    answer = (
                        "仅限空间管理员使用，请在插件配置 plugin.admins 中设置 QQ 号。"
                    )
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
        return str(
            info.get("user_name")
            or info.get("nickname")
            or info.get("card")
            or user_id
        )

    @staticmethod
    def _review_id_arg(args):
        parts = str(args or "").split(maxsplit=1)
        return parts[0] if parts else None

    @staticmethod
    def _review_preview(item: ReviewItem, title: str) -> str:
        created = datetime.fromtimestamp(item.created_at).strftime("%Y-%m-%d %H:%M")
        kind = {"publish": "发帖", "comment": "评论", "reply": "回复"}.get(
            item.kind, item.kind
        )
        lines = [
            f"{title}｜稿件#{item.id}",
            f"类型：{kind}",
            f"提交人：{item.requester_name}（{item.requester_id}）",
            f"提交时间：{created}",
            f"来源会话：{item.stream_id}",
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
        lines.append(f"处理：过稿 {item.id} / 拒稿 {item.id} [理由]")
        return "\n".join(lines)

    @staticmethod
    def _review_card_post(item, title):
        created = datetime.fromtimestamp(item.created_at).strftime("%Y-%m-%d %H:%M")
        kind = {"publish": "发帖", "comment": "评论", "reply": "回复"}.get(
            item.kind, item.kind
        )
        details = [
            f"{title}｜稿件#{item.id}",
            f"类型：{kind}",
            f"提交人：{item.requester_name}（{item.requester_id}）",
            f"提交时间：{created}",
            f"来源会话：{item.stream_id}",
        ]

        if item.kind == "publish":
            if item.topic:
                details.append(f"主题：{item.topic}")
            if item.image_count:
                details.append(f"图片：{item.image_count} 张")
            details.append(f"审核操作：过稿 {item.id} / 拒稿 {item.id} [理由]")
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
        details.append(f"审核操作：过稿 {item.id} / 拒稿 {item.id} [理由]")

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

    async def _send_review_preview(self, item, stream, title):
        images = []
        if item.image_count:
            try:
                images = await self.reviews.read_images(item)
            except ValueError as exc:
                await self.ctx.send.text(str(exc), stream)
                return

        path = None
        try:
            from .core.renderer import QzoneCardRenderer

            if self.renderer is None:
                self.renderer = QzoneCardRenderer(self.runtime)
            preview = self._review_card_post(item, title)
            path = await self.renderer.render_post(preview, local_images=images)
            if path:
                encoded = base64.b64encode(
                    await asyncio.to_thread(path.read_bytes)
                ).decode("ascii")
                await self.ctx.send.text(
                    f"{title}｜稿件#{item.id}", stream
                )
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

        await self.ctx.send.text(self._review_preview(item, title), stream)

    async def _announce_review(self, item, stream):
        await self._send_review_preview(item, stream, "已提交管理员审核")
        notify_stream = self.config.plugin.review_notify_stream
        if notify_stream and notify_stream != stream:
            try:
                await self._send_review_preview(item, notify_stream, "收到新稿件")
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                self.ctx.logger.warning(
                    "审核通知发送失败：%s", type(exc).__name__
                )

    async def _notify_review_origin(self, item, text, current_stream):
        if item.stream_id and item.stream_id != current_stream:
            try:
                await self.ctx.send.text(text, item.stream_id)
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                self.ctx.logger.warning(
                    "审核结果通知发送失败：%s", type(exc).__name__
                )

    async def _queue_publish(self, args, scope, message):
        stream = scope[1]
        images = await self.incoming.collect(self.ctx, message, stream)
        text = await self.service.llm.generate_post(topic=args or None, umo=stream)
        if not text.strip() and not images:
            raise ValueError("说说生成失败，本次未提交审核")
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
        stream = scope[1]
        target, pos, count = feed_args(args, 1)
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
                requester_id=scope[2],
                post_reference=post.reference,
            )
            if existing:
                await self._send_review_preview(
                    existing, stream, "该说说已有待审核评论"
                )
                continue
            content = await self.service.llm.generate_comment(post, umo=stream)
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
            requester_id=scope[2],
            post_reference=post.reference,
            comment_tid=target_comment.tid,
        )
        if existing:
            await self._send_review_preview(existing, stream, "该评论已有待审核回复")
            return
        content = await self.service.llm.generate_reply(
            post, target_comment, umo=stream
        )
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

    async def _review_approve(self, args, scope):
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
                text = f"已通过稿件#{item.id}并回复 {target_comment.nickname}：{reply.content}"
                await self.reviews.mark(item, "approved")
        except Exception as exc:
            self.ctx.logger.warning(
                "审核稿件#%s执行失败：%s", item.id, safe_error_text(exc)
            )
            raise
        await self._notify_review_origin(
            item, "您的稿件已通过。\n" + text, scope[1]
        )
        return text

    async def _review_reject(self, args, scope):
        parts = str(args or "").split(maxsplit=1)
        item = self.reviews.get_pending(parts[0] if parts else None)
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
        item = self.reviews.withdraw(self._review_id_arg(args), scope[2])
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

    @Tool(
        "qzone_view",
        description="按用户请求读取 QQ 空间近期说说，不执行写操作。",
        platforms=["qq"],
        parameters=[
            ToolParameterInfo(
                name="qq",
                param_type=ToolParamType.STRING,
                description="目标 QQ，留空查询好友动态",
                required=False,
            )
        ],
    )
    async def view_tool(self, qq="", platform="", stream_id="", **kwargs):
        if not self.config.ai.allow_view_tool or platform != "qq" or not stream_id:
            return {"content": "此会话未启用空间查询工具"}
        if qq and not QQ.fullmatch(str(qq)):
            return {"content": "QQ 号无效"}
        async with self.lock:
            try:
                streams = await self.ctx.chat.get_all_streams(platform="qq")
                route = next(
                    (
                        s
                        for s in streams
                        if isinstance(s, dict) and s.get("stream_id") == stream_id
                    ),
                    {},
                )
                await self._assert_account(str(route.get("account_id") or ""))
                posts = await self.service.query_feeds(
                    target_id=str(qq) or None, num=1, with_detail=True
                )
                return {
                    "content": posts[0].to_str()[:3000] if posts else "没有可见说说"
                }
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                self.ctx.logger.warning("空间查询工具失败：%s", safe_error_text(exc))
                return {"content": "空间查询失败，请检查适配器和访问权限"}

    async def _notify(self, text):
        stream = self.config.schedule.notify_stream
        if not stream:
            return
        try:
            await self.ctx.send.text(text, stream)
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            self.ctx.logger.warning("空间通知发送失败：%s", safe_error_text(exc))

    async def _scheduled_publish(self):
        try:
            async with self.lock:
                post = await self.service.generate_and_publish()
                await self._notify("定时说说已发布：" + post.text)
        except Exception as exc:  # noqa: BLE001 - plugin boundary
            reason = safe_error_text(exc)
            self.ctx.logger.warning("空间定时发帖失败：%s", reason)
            await self._notify("定时说说发布失败：" + reason)

    async def _auto_comment(self, target=None, stream=None):
        posts = await self.service.query_feeds(
            target_id=target,
            num=1 if target else 5,
            no_self=True,
            no_commented=True,
            lookahead=0 if target else 4,
        )
        commented = 0
        failures = []
        for post in posts:
            label = post.name or str(post.uin)
            if str(post.uin) in self.config.comment.ignore_users:
                continue
            try:
                result = await self.service.comment_post(
                    post, once=True, umo=stream
                )
            except Exception as exc:  # noqa: BLE001 - plugin boundary
                reason = safe_error_text(exc)
                failures.append(f"{label}：{reason}")
                self.ctx.logger.warning("自动评论 %s 失败：%s", label, reason)
                continue
            if result:
                commented += 1
                await self._notify(f"已自动评论 {label} 的说说")
        return commented, failures

    async def _scheduled_comment(self):
        try:
            async with self.lock:
                commented, failures = await self._auto_comment()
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
        if (
            not self.service
            or msg.get("platform") != "qq"
            or stream not in cfg.watch_streams
            or msg.get("is_notify")
            or user == account
            or not QQ.fullmatch(user)
            or user in cfg.ignore_users
            or COMMAND_RE.match(str(msg.get("processed_plain_text") or "").strip())
            or probability <= 0
            or random.randrange(1000) >= probability
            or (self.auto_task and not self.auto_task.done())
        ):
            return

        async def run():
            async with self.lock:
                try:
                    await self._assert_account(account)
                    await self._auto_comment(user, stream)
                except Exception as exc:  # noqa: BLE001 - plugin boundary
                    self.ctx.logger.warning(
                        "空间自动评论失败：%s", safe_error_text(exc)
                    )

        self.auto_task = asyncio.create_task(run())

    @API("webui_feed", description="只读预览好友最近的动态", version="1")
    async def webui_feed(self):
        async with self.lock:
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

    @API("webui_status", description="查看适配器连接和空间账号", version="1")
    async def webui_status(self):
        async with self.lock:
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
            return {
                "account": account,
                "backend": backend_label,
                "adapter": adapter_label,
            }


def create_plugin():
    return QzonePlugin()
