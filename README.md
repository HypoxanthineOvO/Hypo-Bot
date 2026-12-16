# Hypo-Bot

Hypo-Bot 是运行在本机的个人助理。默认安装包含 Core、本机控制台、模拟器（Sim）、工作流和邮件工具。你可以先用模拟消息试用，再按需配置真实模型、邮箱和聊天渠道。

## 用本机模拟器快速体验

在 Linux、macOS 或 WSL 的仓库根目录安装依赖并构建控制台（需要 Python 3.12+、uv、Node.js 24+ 和 pnpm）：

```bash
uv sync
pnpm --dir console_web install --frozen-lockfile
pnpm --dir console_web build
```

模板采用 fake 后端和演习模式，无需设置环境变量。Core 和 Sim 默认端口为 18420 和 18421，可用 `HYPO_CORE_PORT` 和 `HYPO_SIM_PORT` 覆盖。

```bash
profile="$HOME/.config/hypo-bot/demo"
uv run hypo-bot init --profile "$profile" --template grad-student
uv run hypo-bot doctor --profile "$profile"
uv run hypo-bot up --profile "$profile"
```

打开 [本机控制台](http://127.0.0.1:18420/)，点「发消息」→「扮成别人」即可发送模拟消息并在「日志」中观察完整处理流程。

体验后运行 `uv run hypo-bot down --profile "$profile"`，再用独立目录建立个人配置包。

## 切换到真实模型（Pi SDK 1.10.0 / Google AI Ultra 与代理）

1. 在仓库根目录运行 `npm ci --prefix pi_host`，再参考 [Pi 配置示例](config/runtime.pi.example.yaml) 将 `backend: pi`、`pi_auto_start: true` 和 `models` 合入个人配置包的 `runtime.yaml`。
2. 使用 Google AI Ultra 时，运行 `PI_CODING_AGENT_DIR="$HOME/.config/hypo-agent/pi" pi_host/node_modules/.bin/pi`，在 Pi 中输入 `/login google-ai-ultra`。在 `runtime.yaml` 设置 `auth_path: ~/.config/hypo-agent/pi/auth.json`，让服务使用这份独立登录凭据。把要使用 Ultra 的角色模型改为 `google-ai-ultra/gemini-4-hydrogen`。其余角色若沿用示例中的兼容接口，需另配服务地址和凭据。
3. 需要代理时，在启动服务的环境中设置 `HYPO_PI_PROXY`，也可以用 `HTTPS_PROXY` 和 `NO_PROXY` 指定代理及直连地址。用个人配置包启动后，先在 Sim 里发一条消息验证回复。

## 个性化配置

把 [给 AI 的配置采访指南](onboarding/AI_INTERVIEW_GUIDE.md) 直接交给你的 AI 助手（Claude Code、Codex 或 Antigravity），让它按 **1 / 2 / 3 / 4 结构化菜单**逐项问你，帮你完成：
1. 身份模板选择（`grad-student` / `undergrad` / `office-worker`）与回复风格设定；
2. 选择工作流与邮件功能，按需接入聊天渠道，只扫描选中的本机名录；
3. 表情包、主动插话、轻量情绪 Demo 等互动模块逐项选配（现在配 / 按默认 / 先关闭）；
4. 隐私边界、演习模式与首次启动检查。

配置完成后，以后随时可以让 AI 按你的想法调整某个群的规则、开关表情包或修改提醒档位。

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

## 核心能力

- **[工作流](docs/WORKFLOWS.md)** 支持 Worker 执行任务、ACP 接入外部代理、定时提醒与独立巡检。未配置 Telegram 时，巡检结果可只归档到 Core。
- **邮件**可直接查询本机归档。按需配置 [Hypo-Mail 同步与附件](adapters/readonly_real/README.md) 或 [主人专用 SMTP 发信](adapters/mail_send/README.md)。默认没有发信账号。

- **夜间自治**默认关闭。启用外部配置包里的 `gate.night_autonomous.enabled` 后，可设置免打扰时间窗，并允许已核验熟人提出的合规、可逆请求按现有权限推进。普通通知可进入静默记录或汇总。
- **分层规则**按全局、节点、会话和标签匹配。共享边界可写入全局规则，群聊约定可绑定会话或标签，运行时根据本轮会话选取相关规则。
- **语音回合**提供独立的低延迟创建、状态查询和 SSE 接口。客户端收到 `reply` 事件即可播报。见 [语音 API](architecture/voice-turns.md)。
- **运维巡检**可单独调度 `python -m hypo_agent.ops_notify.coding_watch` 和 `python -m hypo_agent.ops_notify.agenda_watch`，分别读取编程会话和 Hypo-Works 日程。编程巡检可用 `HYPO_FLEET_SCRIPTS` 指向外部探测模块所在目录。systemd 用户服务巡检脚本默认检查核心单元，可用 `HYPO_WATCHDOG_UNITS` 指定需检查的单元列表。首次运行 [巡检脚本](scripts/service_watchdog.py) 时先预览，核对单元和数据库路径后再决定是否允许自动恢复服务。

```bash
uv run python scripts/service_watchdog.py --dry-run --core-db "$profile/data/core.db"
```

## 接入渠道

| 公开零门槛体验（无需仓库邀请） | 受邀协作者私仓渠道 |
| --- | --- |
| [Sim 模拟器](#用本机模拟器快速体验) 随基础安装提供，无需账号 | [Hypo-WeChat](https://github.com/HypoxanthineOvO/Hypo-WeChat) 通过[微信适配器](adapters/wechat/README.md) 收发消息和附件 |
| [Telegram](adapters/telegram/README.md) 配置机器人后独立启动，支持双向收发 | [Hypo-QQ](https://github.com/HypoxanthineOvO/Hypo-QQ) 通过[只读适配器](adapters/qq/README.md) 读取本地 QQ 消息和附件 |
| [官方 QQ Bot v2](adapters/qqbot/README.md) 使用独立应用，按 OpenID 白名单收发 | |

Hypo-WeChat 和 Hypo-QQ 目前是私有仓库，未受邀访客打开仓库链接会看到 404。可以直接使用左栏的公开渠道体验，官方 QQ Bot 可独立接入。

## 可选生态插件

按需安装下列组件，再把接入配置写入外部配置包。

| 组件 | 用途与接入方式 | 项目或接入文档 |
| --- | --- | --- |
| Media-Radar | 媒体理解、文章阅读、去重与分享文案 | [接入说明](docs/MEDIA_RADAR_INTEGRATION_NOTES.md) |
| Hypo-Mail | 提供 IMAP 只读同步、SQLite 归档和附件读取。Hypo-Bot 通过可选 `hypo-mail` CLI 请求账号和同步 | [本机服务](adapters/readonly_real/README.md) |
| Hypo-Map | 通过独立 CLI 或 stdio MCP 提供地点、路线、天气与个人地点库 | 安装后用 `hypo-map --help` 查看入口，在 Agent 客户端接入 |
| PassBridge | 将本机凭据注入获授权的进程，供工作节点和独立插件按需调用 | [工作节点](docs/WORKFLOWS.md) · [SMTP 凭据](adapters/mail_send/README.md) |

### 邮件接入

`uv run python -m hypo_agent.ops_notify.mail_cli search` 与 `read` 可直接查询归档。用 `--archive-db` 或 `HYPO_MAIL_ARCHIVE_DB` 选择归档，默认是 `~/.local/share/hypo-agent/mail_archive.db`。

安装 Hypo-Mail 后，把 `hypo-mail` 放进 `PATH`，或用 `HYPO_MAIL_CLI` 指向可执行文件。配置邮件账号由 Hypo-Mail 负责。本体会把归档和策略路径交给插件，再从同一个归档读取数据。未指定 `HYPO_MAIL_ORIGIN` 且插件缺席时，`accounts`、`sync` 和 `search --live` 的同步状态返回 `available: false`，已有归档照常查询。

`mail_watch` 仅在显式配置代理时使用代理。SMTP 优先采用显式 `account`，回复时其次用原邮件账号。仅配置一个账号时可自动选用，多个账号仍无法确定时会提示指定。

## 安全与隐私提示

真实接入会在本机处理消息和名录。模型开启后，请确认模型提供商会收到哪些内容。初次接入建议保留演习模式（`gate.dry_run: true`）并逐群确认发言权限。演习模式不会阻止读取、模型请求或独立脚本联网。控制台只绑定本机，真实部署请设置独立令牌。配置包、归档、附件、日志、诊断包与扫描名录请留在私有目录，分享前检查并脱敏。

## 版本历史与开源协议

- 版本演进见 [CHANGELOG.md](CHANGELOG.md)
- 本项目采用 **GNU Affero General Public License v3.0 (AGPL-3.0)** 开源协议，详见 [LICENSE](LICENSE)。
