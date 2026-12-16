# 日常使用与运维

从仓库根目录运行命令。先将 `profile` 设为自己的配置包路径，例如 `profile="$HOME/.config/hypo-bot/personal"`。

## 命令速查

`up/status/down/logs` 管理 Core 和已启用的 `sim`、`wechat`、`qq`、`qqbot` 适配器。Telegram、上游消息服务、邮件适配器与巡检进程分别启动、查看日志和停止。未配置真实渠道时，助手不会提供不可用的微信、个人 QQ 或 QQ Bot 工具。

| 命令 | 用途 |
| --- | --- |
| `uv run hypo-bot init --profile "$profile" --template grad-student` | 创建外部配置包。也可选 `undergrad` 或 `office-worker`。 |
| `uv run hypo-bot doctor --profile "$profile"` | 检查配置、初始资料、端口及所需依赖。 |
| `uv run hypo-bot up --profile "$profile"` | 启动 Core 与已启用的适配器，并自动托管 `console_web/dist` 控制台。 |
| `uv run hypo-bot status --profile "$profile"` | 查看 PID、端口和健康状态。 |
| `uv run hypo-bot down --profile "$profile"` | 停止此配置启动的服务。 |
| `uv run hypo-bot logs --profile "$profile" --tail 100` | 查看每份当前日志的末尾。 |
| `uv run hypo-bot logs --profile "$profile" --bundle ./support.tar.gz` | 生成本地日志和诊断包。分享前请查看内容。 |
| `uv run hypo-bot eval run --backend fake --profile "$profile" --out /tmp/eval` | 用模拟后端运行回归，跳过依赖真实模型的场景，生成可审阅的 `review.md`。 |

省略 `--backend` 默认使用 `real`，需要 Pi、非 fake 判定器及模型访问权限。真实模型请求可能传出内容并产生费用。

运行数据默认写入 `$profile/data`。用 `--data-dir` 改位置时，在启停、状态和日志命令中指定同一目录。新配置包使用 `hypo-bot.yaml`（同时兼容旧名 `hypo-agent.yaml` 和 `hypo-agent` 命令），提示词在 `prompts/`，初始资料在 `seed/`。

### 如何判断启动成功

Core 和 Sim 默认使用 18420 和 18421。端口冲突时，在同一终端设置 `HYPO_CORE_PORT` 和 `HYPO_SIM_PORT`，按新端口访问控制台。上游返回 401/403 时，核对只读令牌的来源、权限和账号。Core 与适配器之间的渠道令牌不能代替上游令牌。

`up` 若提示健康检查失败，先看各服务的健康数量。进程仍受托管时，稍后用 `status` 复查，再用 `logs` 定位。需要重新启动时先执行 `down`。运行中的数据库更新见[增量建档](../onboarding/AI_INTERVIEW_GUIDE.md#已有数据库时增量建档)。

## 核心能力

- **[工作流](WORKFLOWS.md)** 支持 Worker 执行任务、ACP 接入外部代理、定时提醒与独立巡检。未配置 Telegram 时，巡检结果可只归档到 Core。
- **邮件**可直接查询本机归档。按需配置 [Hypo-Mail 同步与附件](../adapters/readonly_real/README.md) 或 [主人专用 SMTP 发信](../adapters/mail_send/README.md)。默认没有发信账号。

- **夜间自治**默认关闭。启用外部配置包里的 `gate.night_autonomous.enabled` 后，可设置免打扰时间窗，并允许已核验熟人提出的合规、可逆请求按现有权限推进。普通通知可进入静默记录或汇总。
- **分层规则**按全局、节点、会话和标签匹配。共享边界可写入全局规则，群聊约定可绑定会话或标签，运行时根据本轮会话选取相关规则。
- **语音回合**提供独立的低延迟创建、状态查询和 SSE 接口。客户端收到 `reply` 事件即可播报。见 [语音 API](../architecture/voice-turns.md)。
- **运维巡检**可单独调度 `python -m hypo_agent.ops_notify.coding_watch` 和 `python -m hypo_agent.ops_notify.agenda_watch`，分别读取编程会话和 Hypo-Works 日程。编程巡检可用 `HYPO_FLEET_SCRIPTS` 指向外部探测模块所在目录。systemd 用户服务巡检脚本默认检查核心单元，可用 `HYPO_WATCHDOG_UNITS` 指定需检查的单元列表。首次运行 [巡检脚本](../scripts/service_watchdog.py) 时先预览，核对单元和数据库路径后再决定是否允许自动恢复服务。

```bash
uv run python scripts/service_watchdog.py --dry-run --core-db "$profile/data/core.db"
```

## 可选生态插件

按需安装下列组件，再把接入配置写入外部配置包。

| 组件 | 用途与接入方式 | 项目或接入文档 |
| --- | --- | --- |
| Media-Radar | 媒体理解、文章阅读、去重与分享文案 | [接入说明](MEDIA_RADAR_INTEGRATION_NOTES.md) |
| Hypo-Mail | 提供 IMAP 只读同步、SQLite 归档和附件读取。Hypo-Bot 通过可选 `hypo-mail` CLI 请求账号和同步 | [本机服务](../adapters/readonly_real/README.md) |
| Hypo-Map | 通过独立 CLI 或 stdio MCP 提供地点、路线、天气与个人地点库 | 安装后用 `hypo-map --help` 查看入口，在 Agent 客户端接入 |
| PassBridge | 将本机凭据注入获授权的进程，供工作节点和独立插件按需调用 | [工作节点](WORKFLOWS.md) · [SMTP 凭据](../adapters/mail_send/README.md) |

### 邮件接入

`uv run python -m hypo_agent.ops_notify.mail_cli search` 与 `read` 可直接查询归档。用 `--archive-db` 或 `HYPO_MAIL_ARCHIVE_DB` 选择归档，默认是 `~/.local/share/hypo-agent/mail_archive.db`。

安装 Hypo-Mail 后，把 `hypo-mail` 放进 `PATH`，或用 `HYPO_MAIL_CLI` 指向可执行文件。配置邮件账号由 Hypo-Mail 负责。本体会把归档和策略路径交给插件，再从同一个归档读取数据。未指定 `HYPO_MAIL_ORIGIN` 且插件缺席时，`accounts`、`sync` 和 `search --live` 的同步状态返回 `available: false`，已有归档照常查询。

`mail_watch` 仅在显式配置代理时使用代理。SMTP 优先采用显式 `account`，回复时其次用原邮件账号。仅配置一个账号时可自动选用，多个账号仍无法确定时会提示指定。

## 安全与隐私提示

真实接入会在本机处理消息和名录。模型开启后，请确认模型提供商会收到哪些内容。初次接入建议保留演习模式（`gate.dry_run: true`）并逐群确认发言权限。演习模式不会阻止读取、模型请求或独立脚本联网。控制台只绑定本机。新配置包会生成独立的本机控制台令牌，可用 `HYPO_CONSOLE_TOKEN` 覆盖。旧配置包若留空，请在 `hypo-bot.yaml` 的 `runtime.console_token` 设置独立随机值并让 Core 加载后再在线建档。配置包、归档、附件、日志、诊断包与扫描名录请留在私有目录，分享前检查并脱敏。

## 持续调整个人偏好

[采访指南](../onboarding/AI_INTERVIEW_GUIDE.md)按四组菜单选择身份模板与风格、工作流和邮件及聊天渠道、互动功能、隐私与演习模式。表情包、主动插话、群友生图额度提醒和轻量情绪 Demo 都能逐项选择现在配置、沿用默认值或先关闭。以后可以让 AI 调整某个群的规则、表情包开关或提醒档位，已有数据库的资料需要增量导入并复核。
