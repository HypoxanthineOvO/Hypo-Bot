# Telegram 双向适配器

通过 Bot API 长轮询接收消息，按白名单发送。只使用本机控制台或让巡检归档到 Core 时可以跳过。启动器不管理此进程。

1. 将[渠道示例](channels.example.yaml)的列表合入外部配置包的 `channels.channels`，将 `self_account` 改为机器人 ID。Core 与适配器启动环境都要设置相同的 `HYPO_TG_CHANNEL_TOKEN`，供本机通信使用。
2. 将[适配器配置](telegram.example.yaml)复制到配置包的 `telegram.yaml`，填写允许的聊天 ID。将 Bot API 令牌以 `TELEGRAM_BOT_TOKEN` 变量写入 `token_env_file` 指向的私有文件（权限 0600）。可在该文件设置 `TELEGRAM_PROXY_URL`，配置中的 `proxy_url` 优先。路径可用绝对路径或 `~`。
3. 启动 Core 后在独立终端运行下列命令。沿用创建配置包时的 `profile`，若修改过端口也要同步修改地址。一个机器人只运行一个轮询实例。

```bash
uv run python -m adapters.telegram --config-dir "$profile" \
  --telegram-config "$profile/telegram.yaml" --data-dir "$profile/data/telegram" \
  --core-url http://127.0.0.1:18420 --port 18425
```

先保留 `allow_send: false`，从允许的聊天发入测试消息，在 Core 流水账核对会话和发言人。聊天白名单不能证明发言人是主人。核对人员登记、群权限和演习设置后再开启发送。需要话题映射时，`topics_file` 使用 JSON，例如 `{"chat_id":-1001234567890,"topics":{"schedule":{"thread_id":12,"name":"日程"}}}`。按需启用日程或事项看板，涉及 Core 私有接口时需另配控制台令牌。
