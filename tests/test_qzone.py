"""Offline tests: real MaiBot SDK, fake Host RPC and no QQ requests."""

import base64
import importlib.util
import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_VENDOR_DIR = _PLUGIN_ROOT / "_vendor"
if str(_VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(_VENDOR_DIR))
if "maibot_qzone" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "maibot_qzone",
        _PLUGIN_ROOT / "__init__.py",
        submodule_search_locations=[str(_PLUGIN_ROOT)],
    )
    _pkg = importlib.util.module_from_spec(_spec)
    sys.modules["maibot_qzone"] = _pkg
    _spec.loader.exec_module(_pkg)

from aiohttp import web
from maibot_qzone.core.api.response import ApiResponse
from maibot_qzone.core.api.web.parser import QzoneParser
from maibot_qzone.core.config import Settings
from maibot_qzone.core.errors import safe_error_text
from maibot_qzone.core.messages import COMMAND_RE, command_parts, feed_args
from maibot_qzone.core.model import Comment, Post
from maibot_qzone.core.schedule import apply_schedule_offset, build_schedule_expression
from maibot_qzone.plugin import PLUGIN_ID, create_plugin
from maibot_sdk.config import generate_plugin_config_schema
from maibot_sdk.context import PluginContext, PluginPaths
from pydantic import ValidationError


class Host:
    def __init__(self):
        self.actions = []
        self.sent = []
        self.sent_images = []
        self.calls = []
        self.api_names = []
        self.accepted_api_names = None
        self.history = None
        self.llm_failures_remaining = 0
        self.llm_prompts = []
        self.recent_messages = {
            "group": [
                {"message_id": "m1", "timestamp": 1, "raw_message": [{"type": "text", "data": "群里聊了天气"}]}
            ]
        }
        self.streams = [{"account_id": "10000", "stream_id": "group"}]
        self.cookie = "uin=o10000; skey=dummy; p_skey=test"
        self.manifest = json.loads(
            (Path(__file__).resolve().parents[1] / "_manifest.json").read_text(
                encoding="utf8"
            )
        )

    async def rpc(self, method, plugin_id, payload, **kwargs):
        assert method == "cap.call" and plugin_id == PLUGIN_ID
        cap, args = payload["capability"], payload["args"]
        assert cap in self.manifest["capabilities"], cap
        self.calls.append(cap)
        if cap == "send.text":
            self.sent.append(args["text"])
            return {"success": True}
        if cap == "send.image":
            self.sent_images.append(args["image_base64"])
            return {"success": True}
        if cap == "api.call":
            api_name = str(args["api_name"])
            self.api_names.append(api_name)
            if (
                self.accepted_api_names is not None
                and api_name not in self.accepted_api_names
            ):
                return {"success": False, "error": f"未找到 API 提供方插件: {api_name}"}
            assert api_name.endswith("adapter.napcat.action.call")
            a, params = args["args"]["action_name"], args["args"]["params"]
            self.actions.append((a, params))
            data = {
                "get_login_info": {"user_id": 10000, "nickname": "麦麦"},
                "get_cookies": {"cookies": self.cookie},
                "send_qzone_msg": {"tid": "new"},
                "delete_qzone_msg": {},
                "like_qzone": {},
                "get_qzone_feeds": {
                    "feeds": [{"uin": 22222, "tid": "a", "content": "春天"}]
                },
                "get_qzone_msg_list": {"msglist": [{"tid": "a", "content": "春天"}]},
                "get_qzone_msg_detail": {
                    "tid": params.get("tid"),
                    "content": "春天",
                    "comments": [
                        {
                            "uin": 33333,
                            "name": "访客",
                            "comment_id": "c",
                            "time": 1,
                            "content": "好看",
                        },
                        {
                            "uin": 10000,
                            "name": "麦麦",
                            "comment_id": "c2",
                            "time": 2,
                            "content": "谢谢",
                        },
                    ]
                    if params.get("tid") == "new"
                    else [],
                },
                "comment_qzone": {"comment_id": "c3"},
            }[a]
            return {
                "success": True,
                "result": {"status": "ok", "retcode": 0, "data": data},
            }
        if cap == "personality.get_current":
            return {"success": True, "result": {"personality": "温和"}}
        if cap == "llm.get_available_models":
            return {"success": True, "models": ["default", "writer"]}
        if cap == "llm.generate":
            self.llm_prompts.append(args.get("prompt"))
            if self.llm_failures_remaining > 0:
                self.llm_failures_remaining -= 1
                return {"success": False}
            return {"success": True, "response": "阳光很好。"}
        if cap == "message.get_by_id":
            return {"success": True, "message": self.history}
        if cap in ("message.get_recent", "message.get_by_time_in_chat"):
            return {
                "success": True,
                "messages": self.recent_messages.get(args.get("chat_id"), []),
            }
        if cap == "chat.get_all_streams":
            return {"success": True, "streams": self.streams}
        raise AssertionError(cap)


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.host = Host()
        self.plugin = create_plugin()
        self.plugin._set_context(
            PluginContext(
                PLUGIN_ID,
                self.host.rpc,
                PluginPaths(Path(self.temp.name), Path(self.temp.name) / "tmp"),
            )
        )
        self.cfg = self.plugin.build_default_config()
        self.cfg["plugin"]["admins"] = ["12345"]
        self.cfg["connection"]["backend"] = "onebot"
        self.plugin.set_plugin_config(self.cfg)
        await self.plugin.on_load()
        self.addAsyncCleanup(self.plugin.on_unload)

    async def cmd(
        self,
        text,
        user="12345",
        stream="group",
        platform="qq",
        account="10000",
        segments=None,
    ):
        group = COMMAND_RE.fullmatch(text).groupdict()
        m = {
            "account_id": account,
            "message_id": "55",
            "session_id": stream,
            "platform": platform,
            "message_info": {"user_info": {"user_id": user}},
            "raw_message": segments
            if segments is not None
            else [{"type": "text", "data": text}],
        }
        await self.plugin.capture_images(m, PLUGIN_ID, group)
        m["raw_message"] = [
            {k: v for k, v in seg.items() if k != "binary_data_base64"}
            for seg in m["raw_message"]
        ]
        return await self.plugin.command(stream, user, platform, group, m)

    async def reload(self):
        self.plugin.set_plugin_config(self.cfg)
        await self.plugin.on_config_update("self", self.cfg, "1.0.0")

    async def test_denied_before_network(self):
        for verb in [
            "发说说 测试",
            "删说说 1",
            "查看访客",
            "审核列表",
            "过稿 1",
            "拒稿 1",
        ]:
            await self.cmd(verb, user="33333")
            self.assertIn("管理员", self.host.sent[-1])
        self.assertFalse(self.host.actions)
        self.assertEqual(
            await self.cmd("/空间帮助", platform="telegram"), (False, None, False)
        )
        await self.cmd("/空间帮助")
        self.assertIn("短编号", self.host.sent[-1])

    async def test_account_mismatch(self):
        await self.cmd("发说说 测试", account="99999")
        self.assertIn("不一致", self.host.sent[-1])
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))

    async def test_publish_select_delete_scope(self):
        await self.cmd("发说说 测试")
        self.assertIn("已发布", self.host.sent[-1])
        await self.cmd("删说说 1", stream="another")
        self.assertIn("失效", self.host.sent[-1])
        await self.cmd("删说说 1")
        self.assertEqual(dict(self.host.actions)["delete_qzone_msg"], {"tid": "new"})
        await self.cmd("删说说 1")
        self.assertIn("失效", self.host.sent[-1])
        await self.cmd("看说说")
        await self.cmd("删说说 1")
        self.assertIn("只能删除自己", self.host.sent[-1])

    async def test_view_like_ai_comment_dedup(self):
        await self.cmd("查看说说 @22222 1")
        self.assertIn("短编号 1", self.host.sent[-1])
        self.assertIn("春天", self.host.sent[-1])
        await self.cmd("赞说说 @22222 1")
        self.assertIn("已点赞", self.host.sent[-1])
        await self.cmd("评说说 1")
        self.assertIn("已提交管理员审核", self.host.sent[-1])
        self.assertEqual(
            [k for k, _ in self.host.actions].count("comment_qzone"), 0
        )
        await self.cmd("过稿 1")
        self.assertIn("已评论并点赞", self.host.sent[-1])
        self.assertIn("阳光很好", self.host.sent[-1])
        await self.cmd("读说说 1")
        self.assertIn("没有可提交评论", self.host.sent[-1])
        self.assertEqual([k for k, _ in self.host.actions].count("comment_qzone"), 1)

    async def test_write_and_reply_excludes_self(self):
        await self.cmd("写说说 春天")
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))
        await self.cmd("过稿 1")
        self.assertEqual(
            dict(self.host.actions)["send_qzone_msg"]["content"], "阳光很好。"
        )
        await self.cmd("回复评论 1 -1")
        self.assertIn("已提交管理员审核", self.host.sent[-1])
        self.assertEqual(len(self.host.sent_images), 2)
        self.assertNotIn("comment_qzone", dict(self.host.actions))
        await self.cmd("过稿 2")
        self.assertIn("回复 访客", self.host.sent[-1])
        self.assertEqual(dict(self.host.actions)["comment_qzone"]["comment_id"], "c")

    async def test_non_admin_submissions_reject_and_withdraw(self):
        await self.cmd("写说说 春天", user="33333")
        self.assertIn("已提交管理员审核", self.host.sent[-1])
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))

        await self.cmd("审核列表")
        self.assertIn("#1", self.host.sent[-1])
        await self.cmd("拒稿 1 内容需要调整")
        self.assertIn("已拒绝稿件#1", self.host.sent[-1])
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))

        await self.cmd("写说说 春天", user="33333")
        await self.cmd("撤稿 2", user="44444")
        self.assertIn("只能撤回自己", self.host.sent[-1])
        await self.cmd("撤稿 2", user="33333")
        self.assertIn("已撤回稿件#2", self.host.sent[-1])
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))

    async def test_ai_generation_retries_transient_failure(self):
        self.host.llm_failures_remaining = 1
        await self.cmd("写说说 春天", user="33333")
        self.assertEqual(len(self.host.llm_prompts), 2)
        self.assertIn("已提交管理员审核", self.host.sent[-1])
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))

    async def test_auto_comment_isolates_failures_and_keeps_going(self):
        self.cfg["schedule"]["notify_stream"] = "group"
        await self.reload()
        posts = [
            Post(uin=22222, tid="a", name="甲", text="第一条"),
            Post(uin=33333, tid="b", name="乙", text="第二条"),
        ]
        comment = Comment(
            uin=10000,
            nickname="麦麦",
            content="阳光很好。",
            create_time=1,
        )
        query = AsyncMock(return_value=posts)
        comment_post = AsyncMock(
            side_effect=[RuntimeError("生成评论失败"), (comment, False)]
        )
        with (
            patch.object(self.plugin.service, "query_feeds", new=query),
            patch.object(self.plugin.service, "comment_post", new=comment_post),
        ):
            commented, failures = await self.plugin._auto_comment()
        self.assertEqual(commented, 1)
        self.assertEqual(failures, ["甲：生成评论失败"])
        self.assertEqual(query.await_args.kwargs["lookahead"], 4)
        self.assertIn("已自动评论 乙 的说说：阳光很好。", self.host.sent)

    async def test_scheduled_publish_failure_is_reported(self):
        self.cfg["schedule"]["notify_stream"] = "group"
        self.cfg["schedule"]["publish_require_review"] = False
        await self.reload()
        failure = RuntimeError("模型暂时不可用")
        with patch.object(
            self.plugin.service,
            "generate_and_publish",
            new=AsyncMock(side_effect=failure),
        ):
            await self.plugin._scheduled_publish()
        self.assertIn("定时说说发布失败：模型暂时不可用", self.host.sent)

    async def test_duplicate_pending_comment_is_not_queued_twice(self):
        await self.cmd("查看说说 @22222 1", user="33333")
        await self.cmd("读说说 1", user="33333")
        prompts_before = len(self.host.llm_prompts)
        await self.cmd("读说说 1", user="33333")
        self.assertIn("已有待审核评论", self.host.sent[-1])
        self.assertEqual(len(self.host.llm_prompts), prompts_before)
        await self.cmd("审核列表")
        self.assertIn("待审核稿件 1 条", self.host.sent[-1])

    async def test_review_queue_survives_reload(self):
        await self.cmd("写说说 持久化", user="33333")
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))
        await self.reload()
        await self.cmd("审核列表")
        self.assertIn("#1", self.host.sent[-1])
        await self.cmd("过稿 1")
        self.assertEqual(
            dict(self.host.actions)["send_qzone_msg"]["content"], "阳光很好。"
        )

    async def test_non_admin_comment_waits_for_approval(self):
        await self.cmd("查看说说 @22222 1", user="33333")
        images_before = len(self.host.sent_images)
        await self.cmd("读说说 1", user="33333")
        self.assertIn("已提交管理员审核", self.host.sent[-1])
        self.assertEqual(len(self.host.sent_images), images_before + 1)
        self.assertEqual(
            [k for k, _ in self.host.actions].count("comment_qzone"), 0
        )
        await self.cmd("过稿 1")
        self.assertIn("已评论并点赞", self.host.sent[-1])
        self.assertEqual(
            [k for k, _ in self.host.actions].count("comment_qzone"), 1
        )

    async def test_queued_write_preserves_images(self):
        img = {
            "type": "image",
            "binary_data_base64": base64.b64encode(b"queued-img").decode(),
        }
        await self.cmd(
            "写说说 带图",
            user="33333",
            segments=[
                {"type": "text", "data": "写说说 带图"},
                img,
            ],
        )
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))
        self.assertEqual(len(self.host.sent_images), 1)
        await self.cmd("过稿 1")
        self.assertEqual(
            dict(self.host.actions)["send_qzone_msg"]["images"],
            ["base64://cXVldWVkLWltZw=="],
        )

    async def test_review_messages_are_rendered_as_png_cards(self):
        from io import BytesIO

        from PIL import Image

        buffer = BytesIO()
        Image.new("RGB", (48, 32), (34, 120, 200)).save(buffer, format="PNG")
        img = {
            "type": "image",
            "binary_data_base64": base64.b64encode(buffer.getvalue()).decode(),
        }
        await self.cmd(
            "写说说 图文审核",
            user="33333",
            segments=[{"type": "text", "data": "写说说 图文审核"}, img],
        )
        self.assertEqual(len(self.host.sent_images), 1)
        self.assertEqual(self.host.sent[-1], "已提交管理员审核｜稿件#1")
        with Image.open(BytesIO(base64.b64decode(self.host.sent_images[0]))) as card:
            self.assertEqual(card.format, "PNG")
            self.assertGreater(card.width, 100)
            self.assertGreater(card.height, 100)

        await self.cmd("查看稿件 1")
        self.assertEqual(len(self.host.sent_images), 2)
        self.assertEqual(self.host.sent[-1], "待审核稿件｜稿件#1")

    async def test_review_card_failure_falls_back_to_complete_text(self):
        with patch(
            "maibot_qzone.core.renderer.qzone_renderer.QzoneCardRenderer.render_post",
            new=AsyncMock(return_value=None),
        ):
            await self.cmd("写说说 回退测试", user="33333")
        self.assertEqual(self.host.sent_images, [])
        self.assertIn("已提交管理员审核｜稿件#1", self.host.sent[-1])
        self.assertIn("正文：\n阳光很好。", self.host.sent[-1])
        self.assertIn("处理：过稿 1", self.host.sent[-1])

    async def test_missing_review_image_never_posts_text_only(self):
        img = {
            "type": "image",
            "binary_data_base64": base64.b64encode(b"lost").decode(),
        }
        await self.cmd(
            "写说说 带图",
            user="33333",
            segments=[{"type": "text", "data": "写说说 带图"}, img],
        )
        item = self.plugin.reviews.list_pending()[0]
        (self.plugin.reviews.image_dir / item.images[0]).unlink()
        images_sent = len(self.host.sent_images)
        await self.cmd("查看稿件 1")
        self.assertIn("审核图片已丢失", self.host.sent[-1])
        self.assertEqual(len(self.host.sent_images), images_sent)
        await self.cmd("过稿 1")
        self.assertIn("审核图片已丢失", self.host.sent[-1])
        self.assertEqual(len(self.host.sent_images), images_sent)
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))

    async def test_images_replied_and_inline(self):
        img = {"type": "image", "binary_data_base64": base64.b64encode(b"img").decode()}
        self.host.history = {"session_id": "group", "raw_message": [img]}
        await self.cmd(
            "发说说 合照[图片]",
            segments=[
                {"type": "reply", "data": {"target_message_id": "44"}},
                {"type": "text", "data": "发说说 合照"},
                img,
            ],
        )
        self.assertEqual(
            dict(self.host.actions)["send_qzone_msg"],
            {"content": "合照", "images": ["base64://aW1n", "base64://aW1n"]},
        )

    async def test_bad_image_never_posts_text_only(self):
        await self.cmd(
            "发说说 文字[图片]",
            segments=[
                {"type": "text", "data": "发说说 文字"},
                {"type": "image", "data": "filename"},
            ],
        )
        self.assertIn("未发布", self.host.sent[-1])
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))

    async def test_jobs_and_hook(self):
        self.assertEqual(self.plugin.jobs.tasks, [])
        self.cfg["schedule"].update(
            publish_enabled=True,
            publish_repeat="daily",
            publish_hour=12,
            publish_minute=0,
        )
        self.cfg["comment"].update(
            read_prob_permille=1000, watch_streams=["group"]
        )
        await self.reload()
        tasks = self.plugin.jobs.tasks.copy()
        self.assertEqual(len(tasks), 1)
        msg = {
            "account_id": "10000",
            "platform": "qq",
            "session_id": "group",
            "message_info": {"user_info": {"user_id": "22222"}},
        }
        await self.plugin.observe(message=msg)
        await self.plugin.auto_task
        self.assertIn("comment_qzone", dict(self.host.actions))
        await self.plugin.on_unload()
        self.assertTrue(tasks[0].cancelled())

    async def test_tool_opt_in_and_route(self):
        self.assertIn(
            "未启用",
            (await self.plugin.view_tool(platform="qq", stream_id="group"))["content"],
        )
        self.cfg["ai"]["allow_view_tool"] = True
        await self.reload()
        self.assertIn(
            "失败",
            (await self.plugin.view_tool(platform="qq", stream_id="other"))["content"],
        )
        self.assertIn(
            "春天",
            (await self.plugin.view_tool(platform="qq", stream_id="group"))["content"],
        )

    async def test_web_backend_loopback_and_cookie_refresh(self):
        self.cfg["connection"]["backend"] = "web"
        await self.reload()
        state = []

        async def visit(request):
            state.append((request.cookies.get("p_skey"), request.query["g_tk"]))
            if len(state) == 1:
                self.host.cookie = "uin=o10000; skey=dummy; p_skey=renewed"
                return web.json_response({"code": -1}, status=401)
            return web.json_response({"code": 0, "data": {"items": []}})

        app = web.Application()
        app.router.add_get("/visitor", visit)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        server = web.TCPSite(runner, "127.0.0.1", 0)
        await server.start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/visitor"
        with patch.object(self.plugin.service.backend, "VISITOR_URL", url):
            await self.cmd("查看访客")
            self.assertIn("暂无访客", self.host.sent[-1])
        self.assertEqual([s[0] for s in state], ["test", "renewed"])
        self.assertNotEqual(state[0][1], state[1][1])
        sess = self.plugin.service.backend._session
        await self.plugin.on_unload()
        self.assertTrue(sess.closed)

    async def test_web_get_retries_but_write_does_not(self):
        self.cfg["connection"]["backend"] = "web"
        await self.reload()
        visitor_calls = 0
        like_calls = 0

        async def handle(request):
            nonlocal visitor_calls, like_calls
            if request.path == "/visitor":
                visitor_calls += 1
                if visitor_calls == 1:
                    return web.Response(status=502, text="bad gateway")
                return web.json_response({"code": 0, "data": {"items": []}})
            if request.path == "/list":
                return web.json_response(
                    {
                        "code": 0,
                        "msglist": [
                            {
                                "uin": 22222,
                                "tid": "a",
                                "content": "春天",
                                "create_time": 1,
                            }
                        ],
                    }
                )
            if request.path == "/like":
                like_calls += 1
                return web.Response(status=502, text="bad gateway")
            raise AssertionError(request.path)

        app = web.Application()
        app.router.add_route("*", "/{path}", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        server = web.TCPSite(runner, "127.0.0.1", 0)
        await server.start()
        root = f"http://127.0.0.1:{runner.addresses[0][1]}"
        with patch.multiple(
            self.plugin.service.backend,
            VISITOR_URL=root + "/visitor",
            LIST_URL=root + "/list",
            DOLIKE_URL=root + "/like",
        ):
            await self.cmd("查看访客")
            self.assertIn("暂无访客", self.host.sent[-1])
            self.assertEqual(visitor_calls, 2)

            await self.cmd("赞说说 @22222 1")
            self.assertIn("服务暂时不可用", self.host.sent[-1])
            self.assertEqual(like_calls, 1)

    async def test_web_publish_view_delete(self):
        self.cfg["connection"]["backend"] = "web"
        await self.reload()
        calls = []

        async def handle(request):
            data = dict(await request.post())
            calls.append((request.path, data))
            item = {"uin": 10000, "tid": "web-id", "content": "晴天", "name": "麦麦"}
            result = {
                "/publish": {"tid": "web-id"},
                "/list": {"msglist": [item]},
                "/detail": item,
                "/delete": {},
            }[request.path]
            return web.json_response({"code": 0, **result})

        app = web.Application()
        app.router.add_route("*", "/{path}", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        server = web.TCPSite(runner, "127.0.0.1", 0)
        await server.start()
        root = f"http://127.0.0.1:{runner.addresses[0][1]}"
        with patch.multiple(
            self.plugin.service.backend,
            EMOTION_URL=root + "/publish",
            LIST_URL=root + "/list",
            DETAIL_URL=root + "/detail",
            DELETE_URL=root + "/delete",
        ):
            await self.cmd("/发说说 晴天")
            self.assertIn("已发布", self.host.sent[-1])
            await self.cmd("看说说 @10000 1")
            self.assertIn("晴天", self.host.sent[-1])
            await self.cmd("删说说 1")
            self.assertIn("已删除", self.host.sent[-1])
        self.assertEqual(calls[0][1]["con"], "晴天")
        self.assertEqual(calls[-1][1]["feedsKey"], "web-id")

    async def test_real_card_renderer_without_remote_media(self):
        from maibot_qzone.core.model import Post
        from maibot_qzone.core.renderer import QzoneCardRenderer
        from PIL import Image

        renderer = QzoneCardRenderer(self.plugin.runtime)
        path = await renderer.render_post(Post(text="晴天", extra_text="【短编号 1】"))
        self.assertIsNotNone(path)
        with Image.open(path) as image:
            self.assertEqual(image.format, "PNG")
            self.assertGreater(image.width, 100)

    async def test_legacy_snowluma_api_endpoint_fallback(self):
        self.host.accepted_api_names = {
            "local.snowluma-legacy.adapter.napcat.action.call",
            "adapter.napcat.action.call",
        }
        status = await self.plugin.webui_status()
        self.assertIn("10000", status["account"])
        self.assertEqual(
            self.host.api_names[0],
            "maibot-team.snowluma-adapter.adapter.napcat.action.call",
        )
        self.assertEqual(
            self.plugin.runtime.client._resolved_api_name,
            "local.snowluma-legacy.adapter.napcat.action.call",
        )
        self.assertIn(
            "local.snowluma-legacy.adapter.napcat.action.call",
            self.host.api_names,
        )

    async def test_webui_and_expired_selection(self):
        status = await self.plugin.webui_status()
        self.assertIn("10000", status["account"])
        self.assertEqual(status["adapter"], "SnowLuma 适配器")
        self.assertEqual(status["backend"], "OneBot 空间扩展模式")
        self.assertEqual(
            (await self.plugin.webui_feed())["posts"][0]["content"], "春天"
        )
        with patch("maibot_qzone.core.post_selections.monotonic", return_value=1):
            await self.cmd("发说说 一条")
        with patch("maibot_qzone.core.post_selections.monotonic", return_value=902):
            await self.cmd("删说说 1")
            self.assertIn("失效", self.host.sent[-1])

    async def test_all_stream_history_and_model_selector(self):
        self.host.streams = [
            {"account_id": "10000", "stream_id": "group"},
            {"account_id": "10000", "stream_id": "private"},
        ]
        self.host.recent_messages = {
            "group": [
                {"message_id": "g1", "timestamp": 2, "raw_message": [{"type": "text", "data": "群聊素材"}]}
            ],
            "private": [
                {"message_id": "p1", "timestamp": 1, "raw_message": [{"type": "text", "data": "私聊素材"}]}
            ],
        }
        self.cfg["ai"].update(history_all_streams=True, history_count=2)
        await self.reload()
        await self.plugin.service.generate_and_publish()
        material = self.host.llm_prompts[-1][-1]["content"]
        self.assertIn("群聊素材", material)
        self.assertIn("私聊素材", material)

        schema = self.plugin.get_webui_config_schema()
        model_field = schema["sections"]["ai"]["fields"]["model"]
        self.assertEqual(model_field["ui_type"], "select")
        self.assertEqual(
            model_field["choices"], ["__host_default__", "default", "writer"]
        )

    def test_parser_skips_bad_items_without_losing_page(self):
        parsed = QzoneParser.parse_feeds(
            [
                {"uin": "bad", "tid": "broken", "content": "坏数据"},
                {
                    "uin": "22222",
                    "tid": "a",
                    "content": "春天",
                    "created_time": 1,
                    "pic": [{"url2": "https://img.example/a.jpg"}],
                    "video": [{"url1": None, "url3": ""}],
                    "rt_con": "转发正文",
                    "commentlist": [],
                },
            ]
        )
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].text, "春天")
        self.assertEqual(parsed[0].images, ["https://img.example/a.jpg"])
        self.assertEqual(parsed[0].rt_con, "转发正文")

        recent = QzoneParser.parse_recent_feeds(
            {
                "data": {
                    "data": [
                        {
                            "appid": 311,
                            "uin": 22222,
                            "key": "a",
                            "nickname": "甲",
                            "abstime": 1,
                            "html": "<div class='f-info'>春天</div>",
                        },
                        {
                            "appid": 311,
                            "uin": "bad",
                            "key": "broken",
                            "abstime": 1,
                            "html": "<div class='f-info'>坏数据</div>",
                        },
                    ]
                }
            }
        )
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0].tid, "a")

    def test_api_response_handles_string_codes_and_scalar_data(self):
        success = ApiResponse.from_raw({"code": "0", "data": "ok"}, data_key="data")
        self.assertTrue(success.ok)
        self.assertEqual(success.code, 0)
        self.assertEqual(success.data, {"value": "ok"})

        failure = ApiResponse.from_raw(
            {"code": "-1", "data": "failed", "msg": "权限不足"}
        )
        self.assertFalse(failure.ok)
        self.assertEqual(failure.code, -1)
        self.assertEqual(failure.message, "权限不足")

    def test_safe_error_text_hides_unknown_exceptions(self):
        self.assertEqual(safe_error_text(RuntimeError("登录失效")), "登录失效")
        self.assertEqual(safe_error_text(OSError("C:/secret/path")), "OSError")

    def test_http_dependencies_are_vendored(self):
        root = Path(__file__).resolve().parents[1]
        for package in ("httpx", "httpcore", "h11", "certifi", "anyio", "idna"):
            self.assertTrue((root / "_vendor" / package).exists(), package)
        self.assertIn("httpx", (root / "requirements.txt").read_text(encoding="utf8"))

    def test_history_count_accepts_400(self):
        settings = Settings.model_validate({"ai": {"history_count": 400}})
        self.assertEqual(settings.ai.history_count, 400)
        with self.assertRaises(ValidationError):
            Settings.model_validate({"ai": {"history_count": 1001}})

    def test_legacy_config_migration_and_new_schedule(self):
        settings = Settings.model_validate(
            {
                "plugin": {"config_version": "1.0.2"},
                "comment": {"read_prob": 0.35},
                "schedule": {
                    "publish_cron": "15 7 * * 1-5",
                    "comment_cron": "0 12 * * 0",
                },
            }
        )
        self.assertEqual(settings.plugin.config_version, "1.0.8")
        self.assertEqual(settings.comment.read_prob_permille, 350)
        self.assertTrue(settings.schedule.publish_enabled)
        self.assertEqual(settings.schedule.publish_repeat, "weekdays")
        self.assertEqual((settings.schedule.publish_hour, settings.schedule.publish_minute), (7, 15))
        self.assertTrue(settings.schedule.comment_enabled)
        self.assertEqual(settings.schedule.comment_repeat, "sunday")
        self.assertEqual(
            build_schedule_expression(
                enabled=True,
                repeat="monday",
                hour=20,
                minute=5,
            ),
            "5 20 * * 1",
        )

        v106 = Settings.model_validate(
            {"plugin": {"config_version": "1.0.6"}}
        )
        self.assertEqual(v106.plugin.config_version, "1.0.8")

        v107 = Settings.model_validate(
            {"plugin": {"config_version": "1.0.7"}}
        )
        self.assertEqual(v107.plugin.config_version, "1.0.8")
        self.assertTrue(v107.schedule.publish_require_review)

        v103 = Settings.model_validate(
            {
                "plugin": {"config_version": "1.0.3"},
                "schedule": {
                    "publish_frequency": "daily",
                    "publish_weekday": "1",
                    "comment_frequency": "weekly",
                    "comment_weekday": "2",
                },
            }
        )
        self.assertEqual(v103.plugin.config_version, "1.0.8")
        self.assertEqual(v103.schedule.publish_repeat, "daily")
        self.assertEqual(v103.schedule.comment_repeat, "tuesday")

        v104 = Settings.model_validate(
            {
                "plugin": {"config_version": "1.0.4"},
                "schedule": {
                    "publish_repeat": "friday",
                    "publish_frequency": "daily",
                    "publish_weekday": "1",
                },
            }
        )
        self.assertEqual(v104.plugin.config_version, "1.0.8")
        self.assertEqual(v104.schedule.publish_repeat, "friday")
        self.assertEqual(v104.schedule.publish_offset_before, 0)
        self.assertEqual(v104.schedule.publish_offset_after, 0)

    def test_publish_schedule_offset(self):
        due = datetime(2026, 12, 2, 20, 0, tzinfo=UTC)
        calls = []

        def randint(low, high):
            calls.append((low, high))
            return -17

        shifted = apply_schedule_offset(
            due,
            before_seconds=30,
            after_seconds=60,
            randint=randint,
        )
        self.assertEqual(calls, [(-30, 60)])
        self.assertEqual(shifted, due - timedelta(seconds=17))
        self.assertEqual(
            apply_schedule_offset(due, before_seconds=0, after_seconds=0),
            due,
        )

    def test_chinese_config_schema(self):
        schema = generate_plugin_config_schema(type(self.plugin).config_model)
        sections = schema["sections"]
        self.assertEqual(sections["plugin"]["title"], "基础设置")
        self.assertEqual(sections["connection"]["title"], "连接设置")
        self.assertEqual(sections["display"]["title"], "显示设置")
        self.assertEqual(sections["ai"]["title"], "AI 设置")
        self.assertEqual(sections["comment"]["title"], "自动评论")
        self.assertEqual(sections["schedule"]["title"], "定时任务")

        plugin_fields = sections["plugin"]["fields"]
        self.assertEqual(plugin_fields["review_notify_stream"]["label"], "审核通知聊天流")
        connection = sections["connection"]["fields"]
        self.assertEqual(connection["adapter"]["label"], "QQ 适配器")
        self.assertEqual(connection["backend"]["label"], "空间接口后端")
        self.assertEqual(
            connection["adapter"]["i18n"]["zh-CN"]["choice:snowluma"],
            "SnowLuma 适配器",
        )
        self.assertEqual(
            sections["comment"]["fields"]["read_prob_permille"]["label"],
            "随机评论概率（‰）",
        )
        self.assertEqual(
            sections["schedule"]["fields"]["publish_enabled"]["label"],
            "启用定时发帖",
        )
        self.assertEqual(
            sections["schedule"]["fields"]["publish_repeat"]["label"],
            "发帖日期",
        )
        self.assertEqual(
            sections["schedule"]["fields"]["publish_repeat"]["i18n"]["zh-CN"]["choice:daily"],
            "每天",
        )
        self.assertEqual(
            sections["schedule"]["fields"]["publish_offset_before"]["label"],
            "最多提前（秒）",
        )
        self.assertEqual(
            sections["schedule"]["fields"]["publish_offset_after"]["label"],
            "最多延后（秒）",
        )
        self.assertTrue(sections["schedule"]["fields"]["publish_frequency"]["hidden"])
        self.assertTrue(sections["schedule"]["fields"]["publish_weekday"]["hidden"])
        self.assertTrue(sections["schedule"]["fields"]["publish_cron"]["hidden"])
        for section in sections.values():
            for field in section["fields"].values():
                self.assertRegex(field["label"], r"[\u4e00-\u9fff]")

    async def test_comment_survives_like_failure_without_false_retry(self):
        post = Post(uin=22222, tid="a", name="甲", text="春天")
        with patch.object(
            self.plugin.service,
            "like_post",
            new=AsyncMock(side_effect=RuntimeError("点赞接口失败")),
        ):
            result = await self.plugin.service.comment_post(
                post, content="好看", once=True
            )
        self.assertIsNotNone(result)
        self.assertFalse(result[1])
        self.assertEqual(
            [name for name, _ in self.host.actions].count("comment_qzone"), 1
        )

    async def test_onebot_pagination_skips_malformed_and_duplicate_items(self):
        backend = self.plugin.service.backend
        with patch.object(
            backend,
            "_call",
            new=AsyncMock(
                side_effect=[
                    {
                        "msglist": [
                            {"tid": None, "content": "坏条目"},
                            {"tid": "a", "content": "第一条", "time": 1},
                        ],
                        "total": "3",
                    },
                    {
                        "msglist": [{"tid": "b", "content": "第二条", "time": 2}],
                        "total": "3",
                    },
                ]
            ),
        ):
            posts = await backend.list_posts("22222", 0, 2)
        self.assertEqual([post.tid for post in posts], ["a", "b"])

        with patch.object(
            backend,
            "_call",
            new=AsyncMock(
                side_effect=[
                    {
                        "feeds": [
                            {"uin": 22222, "tid": "a", "content": "第一条"},
                            {"uin": 22222, "tid": "a", "content": "重复"},
                            {"uin": "bad", "tid": "broken"},
                        ],
                        "has_more": True,
                        "next_cursor": "next",
                    },
                    {
                        "feeds": [
                            {"uin": 33333, "tid": "b", "content": "第二条"}
                        ],
                        "has_more": False,
                    },
                ]
            ),
        ):
            recent = await backend.list_recent_posts(0, 2)
        self.assertEqual([post.tid for post in recent], ["a", "b"])

    def test_range_and_structured_mention(self):
        message = {
            "account_id": "10000",
            "raw_message": [
                {"type": "at", "data": {"target_user_id": "10000"}},
                {"type": "text", "data": " /看说说 "},
                {"type": "at", "data": {"target_user_id": "22222"}},
                {"type": "text", "data": " 2~4"},
            ],
        }
        verb, args = command_parts({"verb": "看说说", "args": "@群友 2~4"}, message)
        self.assertEqual((verb, feed_args(args, 1)), ("看说说", ("22222", 1, 3)))
        self.assertEqual(feed_args("1-3", 1), (None, 0, 3))
        for bad in ("0", "3~1", "1~200", "@某人 1", "-1", "201", "@0 1"):
            with self.assertRaises(ValueError):
                feed_args(bad, 1)

    async def test_manual_write_reads_configured_streams_and_keeps_newest_tail(self):
        self.host.streams = [
            {"account_id": "10000", "stream_id": "admin_grp", "group_name": "审核群"},
            {"account_id": "10000", "stream_id": "active_grp", "group_name": "交流群"},
        ]
        long_old = "旧消息" * 3500
        self.host.recent_messages = {
            "admin_grp": [
                {
                    "message_id": "a1",
                    "timestamp": 100,
                    "raw_message": [{"type": "text", "data": "定时说说已发布：干扰"}],
                }
            ],
            "active_grp": [
                {
                    "message_id": "m0",
                    "timestamp": 10,
                    "message_info": {"user_info": {"user_nickname": "甲"}},
                    "raw_message": [{"type": "text", "data": long_old}],
                },
                {
                    "message_id": "m1",
                    "timestamp": 20,
                    "is_command": True,
                    "raw_message": [{"type": "text", "data": "/看说说"}],
                },
                {
                    "message_id": "m2",
                    "timestamp": 30,
                    "message_info": {
                        "user_info": {"user_cardname": "小明"},
                        "group_info": {"group_name": "交流群"},
                    },
                    "raw_message": [{"type": "text", "data": "今天下雪了好漂亮"}],
                },
            ],
        }
        self.cfg["ai"].update(
            history_all_streams=True,
            history_ignore_streams=["admin_grp"],
            history_count=20,
        )
        await self.reload()
        await self.cmd("写说说", user="12345", stream="admin_grp")
        material = self.host.llm_prompts[-1][-1]["content"]
        self.assertIn("小明: 今天下雪了好漂亮", material)
        self.assertNotIn("定时说说已发布", material)
        self.assertNotIn("/看说说", material)

    async def test_scheduled_publish_and_comment_push_to_review_queue(self):
        self.cfg["plugin"]["review_notify_stream"] = "admin_grp"
        self.cfg["schedule"]["publish_require_review"] = True
        self.cfg["schedule"]["comment_require_review"] = True
        await self.reload()

        await self.plugin._scheduled_publish()
        self.assertNotIn("send_qzone_msg", dict(self.host.actions))
        self.assertTrue(any("定时说说待审核" in s for s in self.host.sent))
        self.assertEqual(len(self.plugin.reviews.list_pending()), 1)

        # 不加空格的 过稿1、改稿、重写 等命令均可正常识别
        await self.cmd("改稿1 修改后的说说正文")
        self.assertEqual(self.plugin.reviews.get_pending(1).content, "修改后的说说正文")
        await self.cmd("重写#1 更温柔一点")
        self.assertEqual(self.plugin.reviews.get_pending(1).content, "阳光很好。")
        await self.cmd("过稿1")
        self.assertEqual(
            dict(self.host.actions)["send_qzone_msg"]["content"], "阳光很好。"
        )

        # 自动评论进入审核队列且不直接发送 comment_qzone
        posts = [Post(uin=22222, tid="p99", name="乙", text="今天天气真好")]
        with patch.object(
            self.plugin.service, "query_feeds", new=AsyncMock(return_value=posts)
        ):
            commented, failures = await self.plugin._auto_comment(source="schedule")
        self.assertEqual((commented, failures), (1, []))
        self.assertNotIn("comment_qzone", dict(self.host.actions))
        self.assertTrue(any("定时评论待审核" in s for s in self.host.sent))

    async def test_requester_name_uses_maibot_fields_and_qzone_view_accepts_self(self):
        self.cfg["ai"]["allow_view_tool"] = True
        await self.reload()
        m = {
            "account_id": "10000",
            "message_id": "88",
            "session_id": "group",
            "platform": "qq",
            "message_info": {
                "user_info": {
                    "user_id": "12345",
                    "user_nickname": "三尺白绫",
                    "user_cardname": "白绫名片",
                }
            },
            "raw_message": [{"type": "text", "data": "写说说 测试昵称"}],
        }
        group = COMMAND_RE.fullmatch("写说说 测试昵称").groupdict()
        await self.plugin.command(
            stream_id="group",
            user_id="12345",
            platform="qq",
            matched_groups=group,
            message=m,
        )
        item = self.plugin.reviews.get_pending(1)
        self.assertEqual(item.requester_name, "白绫名片")

        result = await self.plugin.view_tool(
            qq="self", count=2, platform="qq", stream_id="group"
        )
        self.assertIn("春天", result["content"])

    async def test_query_feeds_stops_lookahead_when_recent_feed_exhausted(self):
        self.plugin.service.backend.list_recent_posts = AsyncMock(
            return_value=[Post(uin=10000, tid="self1", name="麦麦", text="自己")]
        )
        posts = await self.plugin.service.query_feeds(
            num=5, no_self=True, no_commented=False, lookahead=4
        )
        self.assertEqual(posts, [])
        self.assertEqual(self.plugin.service.backend.list_recent_posts.await_count, 1)

    async def test_hidden_legacy_cron_never_runs_when_disabled_and_manifest_name(self):
        self.cfg["schedule"]["publish_enabled"] = False
        self.cfg["schedule"]["publish_cron"] = "0 */6 * * *"
        await self.reload()
        self.assertEqual(self.plugin.jobs.tasks, [])
        self.assertEqual(self.host.manifest["name"], "麦麦QQ空间")
        status = await self.plugin.webui_status()
        self.assertIn("pending_reviews", status)
        self.assertIn("schedule_status", status)


if __name__ == "__main__":
    unittest.main()
