# Hypo-Bot

运行在你自己机器上的**个人 AI 总管**——统一接管聊天群、私聊、邮件和后台任务，所有消息与记忆留在本地 SQLite，按人和群分层定规则，外发默认走演习与审批。

![Hypo-Bot 架构概览](docs/assets/hypo-bot-architecture.jpg)

**[5 分钟快速体验](#5-分钟快速体验) · [交给 AI 采访建档](onboarding/AI_INTERVIEW_GUIDE.md) · [文档总目录](docs/README.md)**

## 它能替你接手什么

- **分层大脑，长线跟事不串台**：微信、Telegram、QQ Bot、邮件和本机控制台的消息统一入账；顶层**主任（Director）**负责判断与调度，把不同领域的群聊和事项分给各自的**主管（Manager）**持续跟进，而不是拿一个聊天窗口硬塞所有上下文。
- **能聊天，更能直接派活干**：通过 Pi SDK 接入多模型（含 Google AI Ultra 独立额度池及各类兼容接口）。遇到查源码、跑脚本、改文档或跨机排查，直接委派给本机 Worker（Codex / ACP / 技能）执行并回传结果；闲时还能按额度自动推进独立分支开发和项目巡检。
- **熟人互动有分寸，外发边界可控**：每个群单独设静默、待核对或已授权；熟人群聊里可按需打开表情包、自然插话或轻量情绪风格，正式场合自动克制。首次接入默认开启演习模式，对外内容里的私钥和密码始终拦截。
- **不用手啃配置，AI 聊几分钟就能建档**：仓库内置四组菜单式采访指南，直接交给 Claude Code、Codex 或 Antigravity，问清你的身份、常驻群聊、联系人提醒档位和偏好，自动在仓库外生成独立个人配置包。

## 5 分钟快速体验

支持 **macOS / Linux / Windows (WSL)**（原生 PowerShell 暂不支持）。在仓库根目录安装依赖并构建控制台（需要 Python 3.12+、uv、Node.js 24+ 和 pnpm；macOS 若未装 `pnpm` 可先执行 `corepack enable pnpm` 或 `npm i -g pnpm`）：

```bash
uv sync
pnpm --dir console_web install --frozen-lockfile
pnpm --dir console_web build
```

默认模板使用模拟后端（`fake`）和演习模式，无需配置任何密钥：

```bash
profile="$HOME/.config/hypo-bot/demo"
uv run hypo-bot init --profile "$profile" --template grad-student
uv run hypo-bot doctor --profile "$profile"
uv run hypo-bot up --profile "$profile"
```

打开 [本机控制台](http://127.0.0.1:18420/)，点「发消息」→「扮成别人」发一条模拟消息，即可在「日志」里看到完整路由、判断与回复过程。体验后执行 `uv run hypo-bot down --profile "$profile"` 停止（默认端口 `18420` / `18421`，可用 `HYPO_CORE_PORT` / `HYPO_SIM_PORT` 覆盖）。

## 交给 AI 帮你配好并建档

把 [AI 配置采访指南](onboarding/AI_INTERVIEW_GUIDE.md) 直接交给你的 AI 助手，按下面顺序一次跑通：
1. 先用上面的 `demo` 跑通模拟体验（想提前试模型也可先在 `demo` 试通）；
2. 建立独立的 `personal` 配置包，按需接好真实模型与微信等渠道；
3. 让 AI 带你走完 4 组采访、写好个人资料与选群范围，再首次 `hypo-bot up` 投入日常使用。

## 文档目录

完整说明按专题收在 `docs/` 中，外层保持简洁，按需点进对应页面即可：

| 想做什么 | 打开这页 |
| --- | --- |
| 浏览全部指南、适配器与配置参考 | [文档总目录](docs/README.md) |
| 切换到真实模型（Pi / Google AI Ultra / 代理） | [真实模型配置](docs/SETUP_REAL_MODEL.md) |
| 接入微信、Telegram、QQ Bot 等渠道 | [聊天渠道接入](docs/CHANNELS.md) |
| 配置提醒、Worker、ACP 与巡检 | [工作流指南](docs/WORKFLOWS.md) |
| 命令速查、夜间自治、邮件、插件与安全运维 | [使用与运维](docs/OPERATIONS.md) |

## 当前状态与公开边界

当前公开版本 `v1.0.0-alpha.2`。按「开箱可用、需自配或选配、后续合入、不开源」列出实际边界，方便部署前对照：

| 类别 | 项目 | 当前状态与说明 |
| --- | --- | --- |
| 开箱可用 | 本机控制台与三套模拟模板 | 零密钥即可体验核心流程 |
| 开箱可用 | 微信接入（经 `Hypo-WeChat`） | 支持双向收发与只读模式 |
| 开箱可用 | Telegram | 支持双向收发；目前由独立适配器正常运行，尚未迁移至 `Hypo-Channel v1` 通用适配器 |
| 开箱可用 | QQ 官方机器人（QQBot v2） | 通过官方机器人接口接入 |
| 开箱可用 | 附件与文档读取 | 附件归档、图片原图按需拉取、PDF / PPTX / XLSX 等文档分页续读 |
| 开箱可用 | 大脑与外发管控 | 分层大脑（主任/主管/对话快路）、Gate 演习与外发审批 |
| 开箱可用 | 任务与渠道运维 | 定时提醒、Worker 派工与 ACP 外部代理、跨渠道自动兜底（`channel_failover`）、看门狗（`service_watchdog`） |
| 需自行配置 | 私有配置与名录 | 个人私有配置、真实群/人名录、私人提示词和 `executors.yaml` 机器列表刻意留空；首次部署请按 AI 采访建档指南或模板生成 |
| 需自行配置（可选插件） | 语音转写服务 | 主仓不内置转写服务，需自行接入后才能使用语音转文字 |
| 需自行部署（可选插件） | `Hypo-Mail` / `Hypo-Browser` / `Hypo-Failover` | IMAP 邮件同步、浏览器自动化、跨机容灾均为独立周边服务，不在主仓内置 |
| 后续版本合入 | 新一轮运行时优化 | 常驻 ACP 会话池与多机管理界面仍在主线测试收尾，计划 `alpha.3` 合入 |
| 不开源 | `Hypo-QQ` 私有无头内核 | 基于官方 Linux 客户端协议的非官方 QQ 小号无头接入有意保持私有；公开仓仅支持官方 QQ Bot 与标准通道协议接入 |

## 版本历史与开源协议

- 版本演进见 [CHANGELOG.md](CHANGELOG.md)
- 本项目采用 **GNU Affero General Public License v3.0 (AGPL-3.0)** 开源协议，详见 [LICENSE](LICENSE)。
