# Hypo-Bot 文档目录

初次使用先跑通 Sim，再按需要选择真实模型、消息渠道和工作流。命令默认从仓库根目录运行。

| 页面 | 适合谁看 | 解决什么问题 |
| --- | --- | --- |
| [快速体验](../README.md) | 新用户 | 安装、构建控制台、启动 Sim 和发送第一条消息 |
| [AI 采访建档](../onboarding/AI_INTERVIEW_GUIDE.md) | 本人和代配助手 | 四组采访、主人账号、选群、互动偏好、隐私和资料补差 |
| [切换到真实模型](SETUP_REAL_MODEL.md) | 已跑通 Sim 的用户 | Pi SDK、独立登录、兼容接口、代理与回复验证 |
| [接入聊天渠道](CHANNELS.md) | 想接入聊天平台的用户 | 公开与受邀渠道、Mac 单机接入和权限范围 |
| [工作流](WORKFLOWS.md) | 需要提醒或委派任务的用户 | 定时任务、Worker、ACP 和巡检 |
| [日常使用与运维](OPERATIONS.md) | 使用者和维护者 | 命令、日志、夜间自治、分层规则、语音、邮件、插件和安全 |
| [Media-Radar 接入](MEDIA_RADAR_INTEGRATION_NOTES.md) | 需要媒体理解的用户 | 独立浏览器配置、启动服务与验证 |
| [版本历史](../CHANGELOG.md) | 升级用户 | 核对版本变化 |

## 适配器和配置参考

| 主题 | 适用场景与入口 |
| --- | --- |
| 模型 | 配置提供商时参考 [Pi 字段示例](../config/runtime.pi.example.yaml) |
| 消息 | 逐个配置 [Telegram](../adapters/telegram/README.md)、[官方 QQ Bot](../adapters/qqbot/README.md)、[微信](../adapters/wechat/README.md)或[个人 QQ](../adapters/qq/README.md) |
| 邮件 | 选择[只读归档与同步](../adapters/readonly_real/README.md)或[主人专用发信](../adapters/mail_send/README.md)，参考[邮件能力示例](mail.capabilities.example.yaml) |
| 扩展 | 插件开发者查看[能力接入](../hypo_agent/capability/README.md)和[媒体能力示例](media-radar.capabilities.example.yaml) |
| 语音 | 客户端开发者查看[语音回合 API](../architecture/voice-turns.md) |
