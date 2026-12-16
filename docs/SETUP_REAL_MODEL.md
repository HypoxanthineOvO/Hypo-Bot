# 从模拟后端切换到真实模型

先按[快速体验](../README.md)跑通 Sim。建议两种顺畅顺序二选一：
- **先测模型再建档**：用 `$HOME/.config/hypo-bot/demo` 测通真实模型，再按[采访指南](../onboarding/AI_INTERVIEW_GUIDE.md)初始化并建好 `personal` 配置包；
- **先采访再首次启动**：在 `personal` 里完成全部采访与 `seed/` 资料后再首次 `up`。

> 注意：`personal` 一旦首次启动就会初始化数据库，之后再改 `seed/` 不会靠重启自动导入，需走[增量建档](../onboarding/AI_INTERVIEW_GUIDE.md#已有数据库时增量建档)。真实请求会把消息发往所选模型提供商并产生费用，首次测试只用虚构消息。

## 安装 Pi SDK 1.10.0

使用 Node.js 24+，在仓库根目录安装：

```bash
profile="$HOME/.config/hypo-bot/personal" # 若只试模型可先用 demo
npm ci --prefix pi_host
```

参考 [Pi 示例](../config/runtime.pi.example.yaml)，将所需字段合入 **`$profile/hypo-bot.yaml` 已有的 `runtime` 段**。保留原端口、控制台令牌、提示词和 seed 路径——单文件配置包不会读取旁边的 `runtime.yaml`。

> macOS 提示：本机 Unix Socket 路径上限为 104 字节，建议保持简短的配置包路径（如 `$HOME/.config/hypo-bot/personal`），避免会话目录路径过长。

## 使用独立的 Google AI Ultra 登录

在本机交互式登录，保管好独立目录里的凭据。

```bash
PI_CODING_AGENT_DIR="$HOME/.config/hypo-agent/pi" pi_host/node_modules/.bin/pi
```

在 Pi 内输入 `/login google-ai-ultra`，完成登录后退出。以下示例让三个角色共用这份登录，请按账号实际可用的模型调整。

```yaml
runtime:
  backend: pi
  pi_auto_start: true
  auth_path: ~/.config/hypo-agent/pi/auth.json
  models:
    director: google-ai-ultra/gemini-4-hydrogen
    manager: google-ai-ultra/gemini-4-hydrogen
    chat: google-ai-ultra/gemini-4-hydrogen
```

也可用 `HYPO_PI_AUTH_PATH` 指定登录文件。若部分角色使用示例中的兼容接口，另设 `pi_cpa_base_url`、`pi_cpa_models`（不含提供商前缀），通过 `HYPO_PI_CPA_API_KEY` 或私有 `pi_cpa_key_file` 提供凭据。Pi 和 `judges` 分开配置，真实判定器还需核对其模型、接口和凭据来源。

## 代理与验收

如需代理，在启动服务的终端设置 `HYPO_PI_PROXY`，它优先于 `HTTPS_PROXY` 和 `HTTP_PROXY`。用 `NO_PROXY` 补充直连地址，Pi 默认直连本机回环地址。

若该配置已运行，先用 `uv run hypo-bot down --profile "$profile"` 停止。保留 `gate.dry_run: true`，再执行以下命令。

```bash
uv run hypo-bot doctor --profile "$profile"
uv run hypo-bot up --profile "$profile"
uv run hypo-bot status --profile "$profile"
uv run hypo-bot logs --profile "$profile" --tail 100
```

确认 Core 和 Sim 健康，在控制台发送一条虚构问题，核对日志中的模型调用和实际回复。`doctor` 检查启动条件，模型访问权限要靠这次调用验证。若失败，检查 `$profile/data/logs/pi_host.log`、账号可用模型、代理和登录文件路径。同一个会话目录只能运行一个 Pi Host，进程退出会自动释放锁。
