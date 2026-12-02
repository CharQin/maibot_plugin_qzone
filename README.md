# QQ 空间 · MaiBot 版

把麦麦已经登录的 QQ 用于看说说、点赞、评论和发布图文。基于饰乐的 `astrbot_plugin_qzone` 3.3.0 移植，不依赖 AstrBot，也不需要单独开启 OneBot HTTP 服务或填写 Cookie。当前安装包版本为 `1.0.6`，已把非宿主依赖随 ZIP 一起打包，并将 MaiBot WebUI 中的配置分区、字段标题、提示文字和下拉选项完整汉化。

> **来源声明：** 本插件是基于 **饰乐** 的 [`astrbot_plugin_qzone`](https://github.com/Zhalstar/astrbot_plugin_qzone) 3.3.0 适配而来的 MaiBot 版本，并非原作的官方 MaiBot 版本。完整说明见 [`ATTRIBUTION.md`](ATTRIBUTION.md)。

## 安装与第一次验证

1. 本版面向 **MaiBot 1.4.9 / maibot-plugin-sdk 2.23.0 / Python 3.12+**，不是老式 `BasePlugin` 插件。先确认麦麦已经可以通过 **SnowLuma** 或 **NapCat 插件版适配器**收发 QQ 消息。仅有 QQ 官方机器人适配器不够。
2. 把插件目录放到**当前麦麦实例**的 `plugins/` 下。最终应直接看到 `plugins/maibot_qzone/plugin.py` 和同层的 `_manifest.json`，不要多套一层目录。GitHub 源码仓库的根目录本身就是插件目录，克隆后可将仓库文件夹改名为 `maibot_qzone`；安装 ZIP 解压后已经自带 `maibot_qzone` 文件夹。
3. 重启麦麦，在 WebUI 的插件管理页找到「QQ 空间」。`aiofiles`、`apilmoji`、`croniter`、`beautifulsoup4`、`json5` 等非宿主自带依赖已经放在安装包的 `_vendor/` 中，由插件启动时自动加入模块路径；安装 ZIP 后无需执行 `pip install`，也不会再进入宿主依赖准备队列。仅 `aiohttp`、`pydantic` 和 `Pillow` 使用 MaiBot 自带环境，并已在 `_manifest.json` 中声明。SDK 随对应版本的麦麦提供。
4. 在插件配置中选择 `connection.adapter`：SnowLuma 填 `snowluma`（默认），NapCat 填 `napcat`。`connection.backend` 先保留 `web`。把允许发帖、删帖、看访客的**操作者 QQ 号**填入 `plugin.admins`，不要填群号。留空时无人能执行这些管理命令。
5. 在 QQ 聊天里先发 `/空间帮助`（不联网），再发 `/看说说 @自己的QQ号 1`（将文字换成实际数字）。WebUI 的「QQ 空间连接」可核对麦麦实际连接的账号；「QQ 空间好友动态」提供只读预览。

配置可在 WebUI 修改，也可编辑首次加载后生成的 `config.toml`。包内 `config.example.toml` 是完整默认值示例。**不要把带有真实账号配置的文件公开发布。**

## 依赖打包说明

正常安装**不需要**运行 `requirements.txt`。该文件只供开发调试或手动安装源码时参考；安装包内的 `_vendor/` 已包含跨平台纯 Python 依赖及其许可证。升级或手动搬运插件时必须保留整个 `_vendor/` 目录，不能只复制 `plugin.py`。

`_vendor/` 中的版本固定在项目验证过的组合，避免不同服务器解析到不同版本。宿主自带的依赖始终优先，插件只在宿主缺少对应模块时才从 `_vendor/` 加载。

## 命令

`/` 可省略。未指定目标时读好友动态；文本 `@12345678` 和真实 QQ 提及均可用。若宿主开启了“含 @ 的命令必须提及机器人”，请在最前面也 @麦麦，或使用文本 `@QQ号`。

| 操作 | 示例 | 谁可以用 |
| --- | --- | --- |
| 看说说／查看说说 | `/看说说`、`/看说说 @12345678 2~4` | 能使用此插件的 QQ 用户 |
| 赞说说 | `/赞说说 1` | 同上 |
| 评说说／评论说说／读说说 | `/评说说 @12345678 1`，用麦麦人设生成评论，跳过自己和已评论的帖子 | 同上 |
| 回评／回复评论 | `/回评 1 -1`，给选中帖子的最后一条非本人评论生成回复 | 同上 |
| 查看访客 | `/查看访客`（需 `web` 后端） | `plugin.admins` |
| 直接发帖 | `/发说说 周末散步`，可在同条消息附图，也可引用本会话中的图片；纯图也可发 | `plugin.admins` |
| AI 写帖并立即发布 | `/写说说 春天的第一场雨` | `plugin.admins` |
| 删自己发的帖 | `/删说说 1` | `plugin.admins` |

**两个编号不要混用：**查询位置从 **1** 开始，`2~4` 含首尾；卡片或文字前的「短编号」针对这次查询结果重新从 1 编号。回评、删帖用短编号，它只属于当前账号、会话和操作者，15 分钟过期，重新看帖或发帖会替换旧编号。**评论索引**从 **0** 开始，`-1` 是最后一条。无法读取附图时会提示并取消发布，而不会默默只发正文。最多 9 张图，合计 8 MiB。

## 后端、AI 和自动行为

- **`web`（推荐先试）**：通过适配器公开 API 获取 `user.qzone.qq.com` 的登录 Cookie，临时保存在内存中。账号必须能访问相应说说；并非所有协议端都能提供有效 `p_skey`。遇到「接口不可用」请先确认适配器插件名称、在线状态、公开动作 API 是否启用。
- **`onebot`**：仅用于确实实现空间扩展的协议端（如 `get_qzone_feeds`、`get_qzone_msg_detail`、`send_qzone_msg`）。普通消息可用不代表空间扩展可用；缺少详情接口时请切回 `web`。该模式没有访客接口。
- **模型与卡片**：插件加载后会自动读取麦麦当前配置的模型任务，`ai.model` 在配置页中显示为下拉框；选择“宿主默认模型”或留空即使用默认模型。评论、回复、写帖使用麦麦当前人设。默认纯文字；打开 `display.cards` 启用原版图文卡片，渲染或发图失败自动回退文字。图片和头像缓存位于宿主分配的插件数据目录。
- **定时任务**：默认完全关闭。配置页不再要求填写五段 cron，只需打开“启用定时发帖/定时评论”，在“发帖日期/评论日期”中直接选择“每天、仅工作日、每周一……每周日”其中之一，再设置小时和分钟；不再额外显示可能冲突的星期字段。定时发帖还可设置“最多提前（秒）”和“最多延后（秒）”，每次触发时在该范围内随机偏移，默认 `0` 表示准点。旧版 `publish_cron` / `comment_cron` 会在升级时自动转换成新选项。默认时区 `Asia/Shanghai`。`schedule.notify_stream` 填**麦麦聊天流 ID**可推送成功通知，不是 QQ 群号。配置热更新或卸载会取消旧任务。
- **概率读说说**：使用千分率配置，`comment.read_prob_permille = 20` 表示 20‰（即 2%），`1000` 表示 100%。同时选择 `comment.watch_streams`（聊天流列表）才会触发；旧版 0～1 概率会自动换算。可用 `comment.ignore_users` 排除指定 QQ。默认不监听发言去评论。`comment.like_when_comment` 控制评论时是否顺带点赞。
- **隐私和权限**：空间内容使用的是机器人账号的可见范围。请在麦麦的插件使用权限里限定可以查阅或互动的群聊和用户。`ai.allow_view_tool` 默认关闭，开启后模型可以在对应 QQ 账号的会话里自行读取说说。`ai.history_count` 默认 0，可设置范围为 0～1000；设为正数会把近期聊天作为**公开发帖**的创作素材，请只在得到许可的会话启用。定时发帖可选择 `ai.history_stream` 指定单聊，或打开 `ai.history_all_streams` 从全部活跃聊天流综合取样。

## 与 AstrBot 版的区别

不是直接加载原插件：原 AstrBot 管理页面和外部插件 API 没有照搬。麦麦版 WebUI 只读，写操作走 QQ 命令；不向模型开放可绕过聊天权限的发布、删帖工具。需要 AI 发帖时由管理员显式发送 `/写说说`。不迁移两个宿主之间的配置、账号缓存或定时任务。

## 验证与来源

在仓库根目录执行 `python -m unittest discover -s tests -v`。测试使用真实 SDK、模拟宿主 RPC 和本地 HTTP 服务，不需要或使用任何 QQ 凭据。覆盖双后端、鉴权、编号、发帖及删帖、回复、图片、定时任务和卡片渲染。真实 QQ 接口结果仍取决于账号权限、登录状态及协议端实现。

- 原项目：[饰乐 / astrbot_plugin_qzone](https://github.com/Zhalstar/astrbot_plugin_qzone)，移植保留协议处理、数据模型、卡片代码及资源；许可证见 `LICENSE`。本适配仓库：[CharQin / maibot_plugin_qzone](https://github.com/CharQin/maibot_plugin_qzone)；Manifest 的 `repository` 指向本适配仓库，`homepage` 指向原作。
- 移植依据：[MaiBot v1.4.9](https://github.com/Mai-with-u/MaiBot/tree/v1.4.9)、[SnowLuma 适配器](https://github.com/Mai-with-u/MaiBot-SnowLuma-Adapter)、[NapCat 适配器](https://github.com/Mai-with-u/MaiBot-Napcat-Adapter)。
