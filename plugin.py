"""QQ 空间插件：基于饰乐的 astrbot_plugin_qzone 适配到 MaiBot 1.4 / SDK 2。"""

import asyncio
import base64
import random
import sys
from pathlib import Path

# Non-runtime dependencies shipped in the ZIP; host packages keep precedence.
_VENDOR_DIR = Path(__file__).resolve().parent / "_vendor"
if _VENDOR_DIR.is_dir() and str(_VENDOR_DIR) not in sys.path:
    sys.path.append(str(_VENDOR_DIR))

from maibot_sdk import API, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import HookMode, ToolParameterInfo, ToolParamType

from .core.adapter import AdapterClient
from .core.config import HOST_DEFAULT_MODEL, PluginConfig, Settings
from .core.llm_action import LLMAction
from .core.messages import (
    COMMAND,
    COMMAND_RE,
    QQ,
    IncomingImages,
    command_parts,
    feed_args,
)
from .core.post_selections import PostSelections
from .core.schedule import ScheduleRunner, build_schedule_expression
from .core.service import QzoneService

PLUGIN_ID = "local.maibot-qzone"
ADMIN_COMMANDS = {"查看访客", "写说说", "发说说", "删说说"}
HELP = (
    "QQ 空间｜从 1 开始编号\n"
    "看说说 / 赞说说 / 评说说 [@QQ号] [序号或范围]\n"
    "回评 [短编号] [评论索引]（评论从 0 开始，-1 表示最后一条）\n"
    "管理员：查看访客、发说说 <正文或图片>、写说说 [主题]、删说说 <短编号>\n"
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
            except Exception as exc:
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
        description="读取管理员发帖附图",
    )
    async def capture_images(
        self, message=None, plugin_id="", matched_groups=None, **kwargs
    ):
        msg = message or {}
        sender = str(
            (msg.get("message_info") or {}).get("user_info", {}).get("user_id") or ""
        )
        if (
            plugin_id == PLUGIN_ID
            and self.service
            and msg.get("platform") == "qq"
            and sender in self.config.plugin.admins
            and (matched_groups or {}).get("verb") == "发说说"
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
            except Exception as exc:
                # HTTP exceptions can contain signed URLs; never echo them into chat.
                self.ctx.logger.warning(
                    "空间命令 %s 失败：%s", verb, type(exc).__name__
                )
                answer = "QQ 空间请求失败，请检查适配器登录状态、空间访问权限和网络。"
            if answer:
                await self.ctx.send.text(answer, stream_id)
        return True, None, True

    async def _run(self, verb, args, scope, message):
        service, stream = self.service, scope[1]
        if verb == "查看访客":
            return await service.view_visitor()
        if verb in ("发说说", "写说说"):
            if verb == "发说说":
                images = await self.incoming.collect(self.ctx, message, stream)
                post = await service.publish_post(text=args, images=images)
            else:
                post = await service.generate_and_publish(topic=args, umo=stream)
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
            parts = args.split()
            if len(parts) > 2:
                raise ValueError("用法：回评 [短编号] [评论索引]")
            post = await service.get_post_detail(
                self.selections.resolve(scope, parts[0] if parts else 1)
            )
            uin = await service.get_uin()
            comments = [c for c in post.comments if c.uin != uin]
            if not comments:
                return "没有可回复的评论"
            try:
                comment = comments[int(parts[1]) if len(parts) == 2 else -1]
            except (IndexError, ValueError):
                raise ValueError(
                    f"评论索引无效：共有 {len(comments)} 条可回复评论，从 0 开始"
                ) from None
            reply = await service.reply_to_comment(post, comment, umo=stream)
            return f"已回复 {comment.nickname}：{reply.content}"
        view = verb in ("看说说", "查看说说")
        comment = verb in ("评说说", "读说说", "评论说说")
        if not (view or comment or verb == "赞说说"):
            return HELP
        target, pos, count = feed_args(args, self.config.display.count if view else 1)
        posts = await service.query_feeds(
            target_id=target,
            pos=pos,
            num=count,
            with_detail=view,
            no_self=comment,
            no_commented=comment,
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
                if comment:
                    result = await service.comment_post(post, once=True, umo=stream)
                    status = (
                        (
                            ("已评论并点赞：" if result[1] else "已评论：")
                            + result[0].content
                        )
                        if result
                        else "已跳过重复评论"
                    )
                else:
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
            except Exception as exc:
                self.ctx.logger.warning("空间卡片回退文字：%s", type(exc).__name__)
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
            except Exception:
                return {"content": "空间查询失败，请检查适配器和访问权限"}

    async def _notify(self, text):
        if stream := self.config.schedule.notify_stream:
            await self.ctx.send.text(text, stream)

    async def _scheduled_publish(self):
        async with self.lock:
            post = await self.service.generate_and_publish()
            await self._notify("定时说说已发布：" + post.text)

    async def _auto_comment(self, target=None, stream=None):
        posts = await self.service.query_feeds(
            target_id=target, num=1 if target else 5, no_self=True, no_commented=True
        )
        for post in posts:
            if str(post.uin) in self.config.comment.ignore_users:
                continue
            if await self.service.comment_post(post, once=True, umo=stream):
                await self._notify(f"已自动评论 {post.name or post.uin} 的说说")

    async def _scheduled_comment(self):
        async with self.lock:
            await self._auto_comment()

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
                except Exception as exc:
                    self.ctx.logger.warning("空间自动评论失败：%s", type(exc).__name__)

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
            except Exception:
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
            except Exception:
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
