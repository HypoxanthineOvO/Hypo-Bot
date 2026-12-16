# 从控制台安排工作

任务、提醒和巡检可独立使用，无需接入即时通信。模板中的 fake 后端适合检查消息流。要让模型实际规划和执行工作，先在个人配置包中配置运行时、模型和相应的执行环境。可参考 [Pi 示例](../config/runtime.pi.example.yaml)，真实模型可能接收任务内容。

## 提醒和重复任务

例如向主任说明「明天上午九点提醒我检查会议材料，只在控制台通知」。核对任务列表里的截止时间、时区和通知目的地。一次性任务使用 `task.open` 的 `due`，重复任务再指定 `repeat_every_s`（60 秒至 30 天）和可选的 `repeat_until`。要取消重复，用 `task.update` 的 `clear_repeat`。只修改提醒时间无需重新创建任务。

固定日程可在个人配置包中按[定时配置](../config/schedule.yaml)登记。以下示例按 `runtime.timezone` 在每天 23:30 触发汇总。Core 需持续运行。

```yaml
schedule:
  items:
    - id: nightly_digest
      cron: '30 23 * * *'
      to: core
      payload: {type: digest}
```

## Worker 与 ACP

需要实际执行时，说明输入目录、产物、允许的操作和完成条件。先用只读任务验证，例如「检查指定目录里的文档链接，只报告问题」。主任用 `worker.spawn` 提交标题、简报和执行器，返回的 `tsk_id` 用于跟踪任务。用 `worker.inject` 补充说明后，通过 `task.list` 核对结果。进入队列只表示已接收。

- 执行器默认使用 `readonly` 模式。Pi Worker 在此模式下只提供 read 和 Bash 工具，Bash 仍以宿主用户权限运行，能写文件和访问网络。系统会拦截部分破坏性命令。非本人任务还会过滤凭据工具相关的环境变量，并拦截 PassBridge 和旧版 Vault 命令。这些过滤无法隔离宿主环境。需要本地或远程机器时在 `executors.machines` 登记，模板未预设远程主机。按实际操作核对文件权限和写入授权。
- 对接支持 ACP 的代理时，参考 [runtime.yaml](../config/runtime.yaml) 中的 `acp_providers`，在个人配置的 `runtime` 下填写提供方前缀、可信程序路径、参数和环境。使用匹配的模型前缀，例如 `local-acp/<模型名>`。外部代理需单独安装。
- PassBridge 是可选的外部依赖。安装后，本人任务可通过 `passbridge env … -- <command>` 给获授权的子进程注入凭据。只登记别名，不把值写进简报、配置或日志。外部程序使用宿主机权限，演习开关无法隔离其文件与网络访问。

## 独立巡检

按需要选择命令，先预览。编程巡检读取会话和探测模块（`HYPO_FLEET_SCRIPTS`），日程巡检读取 Hypo-Works（`HYPO_WORKS_URL`），邮件巡检使用[邮件配置](../adapters/readonly_real/README.md)。预览仍可能访问数据源。

```bash
uv run python -m hypo_agent.ops_notify.coding_watch --dry-run
uv run python -m hypo_agent.ops_notify.agenda_watch --dry-run
uv run python -m hypo_agent.ops_notify.mail_watch --once --dry-run
uv run python scripts/service_watchdog.py --dry-run --core-db "$profile/data/core.db"
```

确认 Core 地址（`HYPO_AGENT_CORE_URL`）和控制台令牌来源（如 `HYPO_CONSOLE_TOKEN_FILE`）。未配置 Telegram 时允许只归档到 Core，无需等待聊天回执。需要双向聊天时按 [Telegram 说明](../adapters/telegram/README.md) 独立启动。巡检可由系统定时器调度，避免多个实例重复通知。

最后一条只适用于 systemd 用户服务。按实际部署设置 `HYPO_WATCHDOG_UNITS` 和数据库路径，去掉 `--dry-run` 后可能重启服务。切换配置前先检查定时器，参见[切换清单](../scripts/CUTOVER_CHECKLIST.md)。
