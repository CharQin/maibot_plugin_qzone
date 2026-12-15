"""MaiBot 配置模型与单次加载所需的运行时依赖。"""

import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from maibot_sdk import Field, PluginConfigBase
from pydantic import model_validator

from .adapter import AdapterClient

DEFAULT_POST_PROMPT = "## 找出一个你感兴趣的主题来写一句吐槽或感慨，注意精简"
DEFAULT_COMMENT_PROMPT = (
    "生成一句简短、直接、贴题、犀利的评论, 不要解释、不做自我描述、不分选项"
)
DEFAULT_REPLY_PROMPT = (
    "这条帖子收到了一条评论，请回复此条评论, 不要解释、不做自我描述、不分选项"
)
_LEGACY_DEFAULT_REPLY_PROMPTS = {
    "结合说说正文，简短回复指定评论。",
    DEFAULT_REPLY_PROMPT,
}
HOST_DEFAULT_MODEL = "__host_default__"
LATEST_CONFIG_VERSION = "1.0.10"
TARGET_SCOPE_TYPE = Literal["friends_and_groups", "friends_only", "groups_only"]
TARGET_SCOPE_CHOICES = {
    "friends_and_groups": "好友与所有群成员",
    "friends_only": "仅好友",
    "groups_only": "仅群成员",
}
REPEAT_TYPE = Literal[
    "daily",
    "weekdays",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]
REPEAT_CHOICES = {
    "daily": "每天",
    "weekdays": "仅工作日（周一至周五）",
    "monday": "每周一",
    "tuesday": "每周二",
    "wednesday": "每周三",
    "thursday": "每周四",
    "friday": "每周五",
    "saturday": "每周六",
    "sunday": "每周日",
}


def _ui_field(
    default: Any = None,
    *,
    label: str,
    hint: str,
    widget: str | None = None,
    placeholder: str | None = None,
    choices: dict[str, str] | None = None,
    hidden: bool = False,
    step: float | None = None,
    rows: int | None = None,
    group: str | None = None,
    **constraints: Any,
):
    """构建带中文 WebUI 元数据的普通字段。"""
    extra: dict[str, Any] = {"label": label, "hint": hint}
    if widget:
        extra["x-widget"] = widget
    if placeholder:
        extra["placeholder"] = placeholder
    if hidden:
        extra["hidden"] = True
    if step is not None:
        extra["step"] = step
    if rows is not None:
        extra["rows"] = rows
    if group:
        extra["group"] = group
    if choices:
        extra["i18n"] = {
            "zh-CN": {f"choice:{value}": text for value, text in choices.items()}
        }
    return Field(default, description=hint, json_schema_extra=extra, **constraints)


def _ui_list_field(
    *,
    label: str,
    hint: str,
    widget: str | None = None,
    placeholder: str | None = None,
):
    """构建带中文 WebUI 元数据的字符串列表字段。"""
    extra: dict[str, Any] = {"label": label, "hint": hint}
    if widget:
        extra["x-widget"] = widget
    if placeholder:
        extra["placeholder"] = placeholder
    return Field(default_factory=list, description=hint, json_schema_extra=extra)


class General(PluginConfigBase):
    """插件总开关、配置版本和管理员权限。"""

    __ui_label__ = "基础设置"
    __ui_icon__ = "settings"
    __ui_order__ = 0

    enabled: bool = _ui_field(
        True,
        label="启用插件",
        hint="关闭后聊天命令、自动评论和定时任务都会停止。",
        widget="switch",
    )
    config_version: str = _ui_field(
        LATEST_CONFIG_VERSION,
        label="配置版本",
        hint="配置结构版本，由插件自动维护，请勿手动修改。",
        hidden=True,
    )
    admins: list[str] = _ui_list_field(
        label="管理员 QQ 号",
        hint="允许直接发帖、删帖、查看访客和审核稿件的 QQ 号，不是群号。写说说与读说说均需审核。",
        placeholder="输入 QQ 号后按回车",
    )
    review_notify_stream: str = _ui_field(
        "",
        label="审核通知聊天流",
        hint="新稿件提交后额外通知到的聊天流；留空则只在提交会话中提示，管理员也可随时发送“审核列表”查看。",
        widget="chat-stream",
    )


class Connection(PluginConfigBase):
    """选择 QQ 适配器、空间接口后端和网络超时。"""

    __ui_label__ = "连接设置"
    __ui_icon__ = "link"
    __ui_order__ = 1

    adapter: Literal["snowluma", "napcat"] = _ui_field(
        "snowluma",
        label="QQ 适配器",
        hint="选择当前登录该 QQ 的适配器插件。通常使用 SnowLuma；仅启用 NapCat 插件版时选择 NapCat。",
        widget="select",
        choices={
            "snowluma": "SnowLuma 适配器",
            "napcat": "NapCat 插件版适配器",
        },
    )
    backend: Literal["web", "onebot"] = _ui_field(
        "web",
        label="空间接口后端",
        hint="网页 Cookie 模式兼容性最好；OneBot 扩展模式要求协议端实现 QQ 空间专用动作。",
        widget="select",
        choices={
            "web": "网页 Cookie 模式（推荐）",
            "onebot": "OneBot 空间扩展模式",
        },
    )
    cookie_ttl: int = _ui_field(
        1800,
        label="登录缓存时间（秒）",
        hint="复用适配器登录状态的秒数；填 0 表示仅缓存到登录失效为止。",
        widget="number",
        ge=0,
    )
    timeout: int = _ui_field(
        15,
        label="请求超时时间（秒）",
        hint="单次访问 QQ 空间接口的最长等待时间。",
        widget="number",
        ge=3,
        le=60,
    )


class Display(PluginConfigBase):
    """控制聊天中默认查看的说说数量和图文卡片。"""

    __ui_label__ = "显示设置"
    __ui_icon__ = "image"
    __ui_order__ = 2

    count: int = _ui_field(
        3,
        label="默认查看条数",
        hint="发送“看说说”且未指定数量时，默认读取的说说条数。",
        widget="number",
        ge=1,
        le=10,
    )
    cards: bool = _ui_field(
        False,
        label="显示图文卡片",
        hint="开启后发送渲染后的图文卡片；渲染失败会自动回退为文字。",
        widget="switch",
    )


class AI(PluginConfigBase):
    """AI 写说说、评论、回评及聊天上下文设置。"""

    __ui_label__ = "AI 设置"
    __ui_icon__ = "bot"
    __ui_order__ = 3

    model: str = _ui_field(
        "",
        label="默认 AI 模型",
        hint="各场景未单独指定模型时使用的兜底模型任务；留空使用宿主默认模型。",
        widget="input",
        placeholder="留空使用宿主默认模型",
    )
    post_model: str = _ui_field(
        "",
        label="写说说模型",
        hint="手动和定时写说说时独立使用的模型任务；留空则跟随「默认 AI 模型」。",
        widget="input",
        placeholder="留空跟随默认 AI 模型",
    )
    comment_model: str = _ui_field(
        "",
        label="评论说说模型",
        hint="评论他人说说时独立使用的模型任务；留空则跟随「默认 AI 模型」。",
        widget="input",
        placeholder="留空跟随默认 AI 模型",
    )
    post_prompt: str = _ui_field(
        DEFAULT_POST_PROMPT,
        label="自动写帖提示词",
        hint="AI 生成 QQ 空间说说时使用的提示词（支持 {current_time} / {scene}）。",
        widget="textarea",
        rows=5,
    )
    comment_prompt: str = _ui_field(
        DEFAULT_COMMENT_PROMPT,
        label="评论提示词",
        hint="AI 给他人说说写评论时使用的提示词（支持 {current_time} / {scene}）。",
        widget="textarea",
        rows=4,
    )
    reply_prompt: str = _ui_field(
        DEFAULT_REPLY_PROMPT,
        label="旧版回评提示词",
        hint="已迁移至「回评设置」，仅供旧配置兼容。",
        widget="textarea",
        rows=4,
        hidden=True,
    )
    history_stream: str = _ui_field(
        "",
        label="参考聊天流",
        hint="写说说时参考的单个聊天流；未开启「全选所有聊天流」且留空时，手动写说说默认读取当前会话。",
        widget="chat-stream",
    )
    history_all_streams: bool = _ui_field(
        False,
        label="全选所有聊天流",
        hint="开启后，手动和定时写说说都会从全部活跃聊天流中均衡取样；优先于上方单个聊天流。",
        widget="switch",
    )
    history_ignore_streams: list[str] = _ui_list_field(
        label="写说说忽略聊天流",
        hint="抓取聊天记录时跳过这些聊天流（例如审核通知群、测试群）。",
        widget="chat-stream",
    )
    history_days: int = _ui_field(
        2,
        label="聊天记录回溯天数",
        hint="写说说时回溯最近几天的聊天记录，范围 1～7 天。",
        widget="number",
        step=1,
        ge=1,
        le=7,
    )
    history_count: int = _ui_field(
        0,
        label="参考消息条数",
        hint="AI 写说说时最多引用的聊天消息总数，范围 0～1000；0 表示不读取聊天记录。",
        widget="number",
        step=1,
        ge=0,
        le=1000,
    )
    enable_vision_comment: bool = _ui_field(
        True,
        label="评论时看图（多模态）",
        hint="开启后，AI 评论带图说说时会先下载配图并交给视觉模型理解画面，不支持或失败时自动降级为纯文本评论。",
        widget="switch",
    )
    vision_model: str = _ui_field(
        "",
        label="看图模型",
        hint="评论/回评带图说说时使用的视觉模型任务（例如 vlm）；留空自动优先使用宿主 vlm 任务或对应场景模型。",
        widget="input",
        placeholder="留空自动选择（优先 vlm）",
    )
    vision_max_images: int = _ui_field(
        3,
        label="单条说说最多看图数",
        hint="评论带图说说时最多向视觉模型发送几张图片，范围 1～9。",
        widget="number",
        step=1,
        ge=1,
        le=9,
    )
    allow_view_tool: bool = _ui_field(
        False,
        label="允许 AI 主动查看空间",
        hint="允许麦麦在 QQ 会话中自行调用工具读取说说并记住短编号。",
        widget="switch",
    )
    allow_action_tools: bool = _ui_field(
        False,
        label="允许 AI 主动操作空间",
        hint="允许麦麦在对话中主动调用点赞、评论、发说说、删说说工具（删说说始终仅限管理员）。",
        widget="switch",
    )
    tool_require_review: bool = _ui_field(
        True,
        label="AI 工具发帖与评论需审核",
        hint="开启后，AI 调用发帖/评论工具会先进入管理员审核队列；关闭时评论直接发送、发帖仅限管理员直发。",
        widget="switch",
    )


class CommentSettings(PluginConfigBase):
    """自动浏览并评论好友与群成员说说。"""

    __ui_label__ = "自动评论"
    __ui_icon__ = "message-circle"
    __ui_order__ = 4

    target_scope: TARGET_SCOPE_TYPE = _ui_field(
        "friends_and_groups",
        label="自动评论目标范围",
        hint="定时自动评论随机选人的范围，支持好友以及所有群聊成员；遇到无权限访问的空间会自动静默跳过。",
        widget="select",
        choices=TARGET_SCOPE_CHOICES,
    )
    user_cooldown_days: int = _ui_field(
        7,
        label="同一人自动查看间隔（天）",
        hint="同一 QQ 号在该天数内最多被自动查看一次，默认 7 天（一周）；手动指令触发不受限制。",
        widget="number",
        step=1,
        ge=1,
        le=30,
    )
    post_pos_min: int = _ui_field(
        1,
        label="随机查看说说起始序号",
        hint="自动查看某人空间时，从第几条说说开始随机抽取（1 表示最新一条）。",
        widget="number",
        step=1,
        ge=1,
        le=50,
    )
    post_pos_max: int = _ui_field(
        5,
        label="随机查看说说结束序号",
        hint="自动查看某人空间时，最多随机抽到第几条说说；每次仅随机查看 1 条，已评论过的不再查看。",
        widget="number",
        step=1,
        ge=1,
        le=50,
    )
    max_per_run: int = _ui_field(
        1,
        label="每次定时评论人数",
        hint="每次定时评论触发时，随机挑选并成功评论的人数上限，默认 1 人。",
        widget="number",
        step=1,
        ge=1,
        le=10,
    )
    like_when_comment: bool = _ui_field(
        True,
        label="评论时自动点赞",
        hint="AI 评论他人说说时，同时给该说说点赞。",
        widget="switch",
    )
    read_prob_permille: int = _ui_field(
        0,
        label="随机评论概率（‰）",
        hint="收到聊天消息时触发评论发言人空间的千分率：20 表示 20‰（2%），0 表示关闭。",
        widget="slider",
        ge=0,
        le=1000,
        step=1,
    )
    read_prob: float = _ui_field(
        0,
        label="旧版随机评论概率",
        hint="仅供旧配置自动迁移，请勿手动修改。",
        widget="number",
        ge=0,
        le=1,
        hidden=True,
    )
    watch_streams: list[str] = _ui_list_field(
        label="触发评论的聊天流",
        hint="只有这些聊天流中的消息才会触发随机评论；留空不触发消息随机评论。",
        widget="chat-stream",
    )
    ignore_users: list[str] = _ui_list_field(
        label="自动评论忽略名单",
        hint="不自动查看和评论这些 QQ 号的空间。",
        placeholder="输入 QQ 号后按回车",
    )
    ignore_groups: list[str] = _ui_list_field(
        label="自动评论忽略群聊",
        hint="从群成员中随机挑选空间目标时，跳过这些群号。",
        placeholder="输入群号后按回车",
    )


class ReplySettings(PluginConfigBase):
    """回复自己说说下评论的提示词与自动回评设置。"""

    __ui_label__ = "回评设置"
    __ui_icon__ = "reply"
    __ui_order__ = 5

    reply_model: str = _ui_field(
        "",
        label="回评模型",
        hint="回复评论时独立使用的模型任务（手动回评与自动回评共用）；留空则跟随「默认 AI 模型」。",
        widget="input",
        placeholder="留空跟随默认 AI 模型",
    )
    reply_prompt: str = _ui_field(
        DEFAULT_REPLY_PROMPT,
        label="回评提示词",
        hint="AI 回复说说评论时使用的提示词（手动回评与自动回评共用，支持 {current_time} / {scene}）。",
        widget="textarea",
        rows=4,
    )
    auto_reply_enabled: bool = _ui_field(
        False,
        label="启用自动回评",
        hint="开启后，按下方间隔自动检查自己近期说说下的新评论并生成回复。",
        widget="switch",
    )
    auto_reply_require_review: bool = _ui_field(
        True,
        label="自动回评需管理员审核",
        hint="开启后，自动生成的回复先进入审核队列并推送审核卡片，管理员过稿后才发送；关闭则直接回复。",
        widget="switch",
    )
    check_interval_minutes: int = _ui_field(
        30,
        label="检查新评论间隔（分钟）",
        hint="自动回评定时检查自己说说评论区的间隔分钟数，范围 5～1440。",
        widget="number",
        step=1,
        ge=5,
        le=1440,
    )
    check_post_count: int = _ui_field(
        3,
        label="检查自己最近说说条数",
        hint="每次自动回评检查自己最近的几条说说，范围 1～10。",
        widget="number",
        step=1,
        ge=1,
        le=10,
    )
    ignore_users: list[str] = _ui_list_field(
        label="自动回评忽略名单",
        hint="不自动回复这些 QQ 号留下的评论。",
        placeholder="输入 QQ 号后按回车",
    )


class Schedule(PluginConfigBase):
    """定时发帖、定时评论及执行结果通知。"""

    __ui_label__ = "定时任务"
    __ui_icon__ = "clock"
    __ui_order__ = 6

    timezone: str = _ui_field(
        "Asia/Shanghai",
        label="时区",
        hint="定时任务使用的 IANA 时区，例如 Asia/Shanghai。",
        widget="input",
        placeholder="Asia/Shanghai",
    )
    publish_enabled: bool = _ui_field(
        False,
        label="启用定时发帖",
        hint="开启后按下方频率和时间自动生成说说（默认进入管理员审核，也可关闭审核直发）。",
        widget="switch",
        group="定时发帖",
    )
    publish_require_review: bool = _ui_field(
        True,
        label="定时发帖需管理员审核",
        hint="开启后，定时生成的说说先进入审核队列并推送审核卡片，管理员过稿后才发布；关闭则直接发布。",
        widget="switch",
        group="定时发帖",
    )
    publish_repeat: REPEAT_TYPE = _ui_field(
        "daily",
        label="发帖日期",
        hint="每天、仅工作日，或直接选择每周的具体一天。",
        widget="select",
        choices=REPEAT_CHOICES,
        group="定时发帖",
    )
    publish_hour: int = _ui_field(
        20,
        label="发帖小时",
        hint="使用 24 小时制，范围为 0～23。",
        widget="number",
        ge=0,
        le=23,
        group="定时发帖",
    )
    publish_minute: int = _ui_field(
        0,
        label="发帖分钟",
        hint="范围为 0～59。",
        widget="number",
        ge=0,
        le=59,
        group="定时发帖",
    )
    publish_jitter_minutes: int = _ui_field(
        0,
        label="发帖时间漂移（±分钟）",
        hint="在设定时间前后随机偏移 0～N 分钟（例如填 30 表示 ±30 分钟内随机触发）；0 表示准点。",
        widget="number",
        step=1,
        ge=0,
        le=120,
        group="定时发帖",
    )
    publish_base_prob: int = _ui_field(
        100,
        label="定时发帖基础概率（%）",
        hint="每次到达定时发帖时间时的基础触发概率（1～100%）；填 100 表示每次必触发。",
        widget="number",
        step=1,
        ge=1,
        le=100,
        group="定时发帖",
    )
    publish_prob_step: int = _ui_field(
        0,
        label="未触发时递增概率（%）",
        hint="本次定时发帖未命中概率时，下次触发概率增加的百分点（0～100%），上限 100%；触发一次后恢复为基础概率。",
        widget="number",
        step=1,
        ge=0,
        le=100,
        group="定时发帖",
    )
    publish_offset_before: int = _ui_field(
        0,
        label="旧版最多提前（秒）",
        hint="已简化为「发帖时间漂移（±分钟）」，仅供旧配置自动迁移。",
        widget="number",
        step=1,
        ge=0,
        le=3600,
        hidden=True,
    )
    publish_offset_after: int = _ui_field(
        0,
        label="旧版最多延后（秒）",
        hint="已简化为「发帖时间漂移（±分钟）」，仅供旧配置自动迁移。",
        widget="number",
        step=1,
        ge=0,
        le=3600,
        hidden=True,
    )
    comment_enabled: bool = _ui_field(
        False,
        label="启用定时评论",
        hint="开启后按下方频率和时间自动浏览并评论好友说说。",
        widget="switch",
        group="定时评论",
    )
    comment_require_review: bool = _ui_field(
        False,
        label="自动评论需管理员审核",
        hint="开启后，定时评论与随机触发评论先进入审核队列，管理员过稿后才发送；关闭则直接评论。",
        widget="switch",
        group="定时评论",
    )
    comment_repeat: REPEAT_TYPE = _ui_field(
        "daily",
        label="评论日期",
        hint="每天、仅工作日，或直接选择每周的具体一天。",
        widget="select",
        choices=REPEAT_CHOICES,
        group="定时评论",
    )
    comment_hour: int = _ui_field(
        12,
        label="评论小时",
        hint="使用 24 小时制，范围为 0～23。",
        widget="number",
        ge=0,
        le=23,
        group="定时评论",
    )
    comment_minute: int = _ui_field(
        0,
        label="评论分钟",
        hint="范围为 0～59。",
        widget="number",
        ge=0,
        le=59,
        group="定时评论",
    )
    comment_jitter_minutes: int = _ui_field(
        0,
        label="评论时间漂移（±分钟）",
        hint="在设定评论时间前后随机偏移 0～N 分钟（例如填 30 表示 ±30 分钟内随机触发）；0 表示准点。",
        widget="number",
        step=1,
        ge=0,
        le=120,
        group="定时评论",
    )
    publish_frequency: Literal["daily", "weekdays", "weekly"] = _ui_field(
        "daily",
        label="旧版发帖频率",
        hint="仅供旧配置自动迁移，请使用上方“发帖日期”。",
        widget="input",
        hidden=True,
    )
    publish_weekday: Literal["1", "2", "3", "4", "5", "6", "0"] = _ui_field(
        "1",
        label="旧版每周发帖日",
        hint="仅供旧配置自动迁移，请使用上方“发帖日期”。",
        widget="input",
        hidden=True,
    )
    publish_cron: str = _ui_field(
        "",
        label="旧版定时发帖表达式",
        hint="仅供旧配置兼容，请在上方选择日期和时间。",
        widget="input",
        hidden=True,
    )
    comment_frequency: Literal["daily", "weekdays", "weekly"] = _ui_field(
        "daily",
        label="旧版评论频率",
        hint="仅供旧配置自动迁移，请使用上方“评论日期”。",
        widget="input",
        hidden=True,
    )
    comment_weekday: Literal["1", "2", "3", "4", "5", "6", "0"] = _ui_field(
        "1",
        label="旧版每周评论日",
        hint="仅供旧配置自动迁移，请使用上方“评论日期”。",
        widget="input",
        hidden=True,
    )
    comment_cron: str = _ui_field(
        "",
        label="旧版定时评论表达式",
        hint="仅供旧配置兼容，请在上方选择日期和时间。",
        widget="input",
        hidden=True,
    )
    notify_stream: str = _ui_field(
        "",
        label="操作通知聊天流",
        hint="自动发帖或评论成功后发送通知的聊天流；留空不通知。",
        widget="chat-stream",
    )


def _legacy_cron_values(expression: Any) -> dict[str, Any] | None:
    """把旧版常见的五段 cron 转成直观的频率和时间字段。"""
    parts = str(expression or "").strip().split()
    if len(parts) != 5:
        return None
    minute, hour, day_of_month, month, day_of_week = parts
    if not (re.fullmatch(r"\d{1,2}", minute) and re.fullmatch(r"\d{1,2}", hour)):
        return None
    minute_value, hour_value = int(minute), int(hour)
    if not (0 <= minute_value <= 59 and 0 <= hour_value <= 23):
        return None
    if day_of_month != "*" or month != "*":
        return None

    normalized_dow = day_of_week.lower()
    aliases = {
        "mon-fri": "1-5",
        "monday-friday": "1-5",
        "mon": "1",
        "tue": "2",
        "wed": "3",
        "thu": "4",
        "fri": "5",
        "sat": "6",
        "sun": "0",
    }
    normalized_dow = aliases.get(normalized_dow, normalized_dow)
    if normalized_dow == "*":
        frequency, weekday = "daily", "1"
    elif normalized_dow == "1-5":
        frequency, weekday = "weekdays", "1"
    elif normalized_dow in {"0", "7", "1", "2", "3", "4", "5", "6"}:
        frequency = "weekly"
        weekday = "0" if normalized_dow == "7" else normalized_dow
    else:
        return None
    return {
        "enabled": True,
        "frequency": frequency,
        "weekday": weekday,
        "hour": hour_value,
        "minute": minute_value,
    }


def _version_tuple(version: Any) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", str(version or ""))[:3])


def _migrate_v109_fields(migrated: dict[str, Any]) -> None:
    """将旧版提前/延后秒数合并为 ±分钟漂移，并将 ai.reply_prompt 迁至 reply.reply_prompt。"""
    schedule = migrated.get("schedule")
    if isinstance(schedule, dict):
        try:
            jitter_val = int(schedule.get("publish_jitter_minutes") or 0)
            before_sec = max(0, int(schedule.get("publish_offset_before") or 0))
            after_sec = max(0, int(schedule.get("publish_offset_after") or 0))
        except (TypeError, ValueError):
            jitter_val = before_sec = after_sec = 0
        max_sec = max(before_sec, after_sec)
        if jitter_val == 0 and max_sec > 0:
            schedule["publish_jitter_minutes"] = max(1, min(120, round(max_sec / 60)))
            schedule["publish_offset_before"] = 0
            schedule["publish_offset_after"] = 0

    ai = migrated.get("ai")
    if isinstance(ai, dict):
        old_reply = str(ai.get("reply_prompt") or "").strip()
        if old_reply and old_reply not in _LEGACY_DEFAULT_REPLY_PROMPTS:
            reply = migrated.setdefault("reply", {})
            if isinstance(reply, dict):
                cur_reply = str(reply.get("reply_prompt") or "").strip()
                if not cur_reply or cur_reply in _LEGACY_DEFAULT_REPLY_PROMPTS:
                    reply["reply_prompt"] = old_reply
                    ai["reply_prompt"] = DEFAULT_REPLY_PROMPT


def _migrate_legacy_config(data: Any) -> Any:
    """把旧版 cron、概率和拆分式星期设置迁移到最新配置结构。"""
    if not isinstance(data, dict):
        return data
    migrated = deepcopy(data)
    plugin = migrated.get("plugin")
    if not isinstance(plugin, dict):
        return migrated
    version = _version_tuple(plugin.get("config_version"))
    if version >= (1, 0, 10):
        _migrate_v109_fields(migrated)
        return migrated
    if version >= (1, 0, 9):
        _migrate_v109_fields(migrated)
        plugin["config_version"] = LATEST_CONFIG_VERSION
        return migrated

    if version < (1, 0, 4):
        comment = migrated.get("comment")
        if (
            isinstance(comment, dict)
            and version < (1, 0, 3)
            and "read_prob" in comment
        ):
            try:
                old_probability = float(comment.get("read_prob") or 0)
            except (TypeError, ValueError):
                old_probability = 0
            comment["read_prob_permille"] = max(
                0, min(1000, round(old_probability * 1000))
            )
            comment["read_prob"] = 0

        schedule = migrated.get("schedule")
        if isinstance(schedule, dict):
            if version < (1, 0, 3):
                for prefix in ("publish", "comment"):
                    parsed = _legacy_cron_values(schedule.get(f"{prefix}_cron"))
                    if parsed is None:
                        continue
                    schedule[f"{prefix}_enabled"] = parsed["enabled"]
                    schedule[f"{prefix}_frequency"] = parsed["frequency"]
                    schedule[f"{prefix}_weekday"] = parsed["weekday"]
                    schedule[f"{prefix}_hour"] = parsed["hour"]
                    schedule[f"{prefix}_minute"] = parsed["minute"]
                    schedule[f"{prefix}_cron"] = ""

            weekday_names = {
                "1": "monday",
                "2": "tuesday",
                "3": "wednesday",
                "4": "thursday",
                "5": "friday",
                "6": "saturday",
                "0": "sunday",
            }
            for prefix in ("publish", "comment"):
                frequency = str(schedule.get(f"{prefix}_frequency") or "daily")
                weekday = str(schedule.get(f"{prefix}_weekday") or "1")
                if frequency == "weekdays":
                    repeat = "weekdays"
                elif frequency == "weekly":
                    repeat = weekday_names.get(weekday, "monday")
                else:
                    repeat = "daily"
                schedule[f"{prefix}_repeat"] = repeat

    _migrate_v109_fields(migrated)
    plugin["config_version"] = LATEST_CONFIG_VERSION
    return migrated


class Settings(PluginConfigBase):
    """麦麦QQ空间插件的全部可配置项。"""

    plugin: General = Field(default_factory=General)
    connection: Connection = Field(default_factory=Connection)
    display: Display = Field(default_factory=Display)
    ai: AI = Field(default_factory=AI)
    comment: CommentSettings = Field(default_factory=CommentSettings)
    reply: ReplySettings = Field(default_factory=ReplySettings)
    schedule: Schedule = Field(default_factory=Schedule)

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_fields(cls, data: Any) -> Any:
        return _migrate_legacy_config(data)


@dataclass
class PluginConfig:
    connection: Connection
    comment: CommentSettings
    client: AdapterClient
    data_dir: Path
    temp_dir: Path
    emoji_cdn = (
        "https://cdn.jsdelivr.net/npm/emoji-datasource-facebook@14.0.0/img/facebook/64/"
    )
    emoji_style = "FACEBOOK"