# Hypo-Bot

Hypo-Bot 是运行在本机的个人助理，内置 Core、控制台、模拟器（Sim）、工作流和邮件工具，可按需接入真实模型、微信、邮箱等渠道。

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

打开 [本机控制台](http://127.0.0.1:18420/)，点「发消息」→「扮成别人」发一条模拟消息，即可在「日志」里看完整处理流程。体验后执行 `uv run hypo-bot down --profile "$profile"` 停止（默认端口 `18420` / `18421`，可用 `HYPO_CORE_PORT` / `HYPO_SIM_PORT` 覆盖）。

## 交给 AI 帮你配好并建档

把 [AI 配置采访指南](onboarding/AI_INTERVIEW_GUIDE.md) 直接交给 Claude Code、Codex 或 Antigravity。它会按 4 组菜单逐项问你，带你完成：
1. 建立独立的个人配置包（建议先完成采访、写好资料再首次启动）；
2. 按需接入真实模型和微信等渠道；
3. 扫描并挑选要跟进的群聊、联系人和互动开关。

## 文档目录

完整内容按专题整理在 `docs/` 中，按需要点进去看即可：

| 想做什么 | 打开这页 |
| --- | --- |
| 浏览全部指南与配置示例 | [文档总目录](docs/README.md) |
| 切换到真实模型（Pi / Google AI Ultra / 代理） | [真实模型配置](docs/SETUP_REAL_MODEL.md) |
| 接入微信、Telegram、QQ Bot 等渠道 | [聊天渠道接入](docs/CHANNELS.md) |
| 配置提醒、Worker、ACP 与巡检 | [工作流指南](docs/WORKFLOWS.md) |
| 命令速查、邮件、插件与安全运维 | [使用与运维](docs/OPERATIONS.md) |

## 版本历史与开源协议

- 版本演进见 [CHANGELOG.md](CHANGELOG.md)
- 本项目采用 **GNU Affero General Public License v3.0 (AGPL-3.0)** 开源协议，详见 [LICENSE](LICENSE)。
