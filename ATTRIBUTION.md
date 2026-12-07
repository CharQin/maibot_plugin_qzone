# 来源与适配声明

本仓库是 MaiBot 平台的 QQ 空间插件，**不是饰乐原作 AstrBot 插件的官方 MaiBot 版本**。

## 原作项目

- 项目名称：`astrbot_plugin_qzone`
- 原作者：饰乐
- 原作版本：3.3.0
- 原作仓库：https://github.com/Zhalstar/astrbot_plugin_qzone
- 原作许可证：GNU Affero General Public License v3.0（AGPL-3.0）

## 本适配版

- 适配仓库：https://github.com/CharQin/maibot_plugin_qzone
- 适配者：CharQin

本版本基于上述原作进行 MaiBot 1.4 / maibot-plugin-sdk 2 适配，主要修改包括：

- 将 AstrBot 插件接口迁移为 MaiBot 插件 SDK；
- 将宿主依赖改为 MaiBot 提供，并将其余非宿主依赖随插件包附带；
- 将 WebUI 配置项、提示和选项汉化；
- 增加宿主模型自动读取、全部聊天流和历史聊天参考；
- 调整自动评论概率和可视化定时任务配置；
- 参考原作校园墙投稿机制，为 AI 写帖、读说说和回评增加管理员审核、通过、拒绝与撤回流程；
- 保留原作的 QQ 空间协议处理、数据模型、卡片代码及资源。

适配版继续遵循 AGPL-3.0。原项目的版权和许可声明不因适配而改变。第三方依赖声明见 `THIRD_PARTY_NOTICES.md`。