# 官方 QQ Bot 适配器

适配器通过腾讯 QQ Bot v2 WebSocket 接收群聊和单聊消息，通过 REST 发送消息。默认监听 `127.0.0.1:18436`，渠道编号为 `qq`。

## 使用个人配置包

把 [渠道示例](channels.example.yaml) 的列表追加到 `hypo-bot.yaml` 的 `channels.channels`，将 token 占位符换成独立环境变量引用并在启动环境设置。将 [适配器示例](qqbot.example.yaml) 复制为配置包里的 `qqbot.yaml`，核对每个 `channel_id` 都有对应的 `id`。官方 QQ Bot v2 使用应用 OpenID，不能用个人 QQ 号替代。先保持白名单为空，核对授权范围后再开放。

```yaml
adapters:
  qqbot: {enabled: true, port: 18436, config_file: qqbot.yaml}
```

保留已有的 `adapters.sim`。运行 `uv run hypo-bot doctor --profile "$profile"` 后由 `up` 启动。下文的分文件配置和独立启动命令仅供手工部署，避免重复启动同一适配器。

## 分文件配置与启动

1. 下文 `$profile` 表示仓库外的私有分文件配置目录。将 `qqbot.example.yaml` 复制到配置目录并命名为 `qqbot.yaml`，将 `channels.example.yaml` 中的 `qq` 条目合入核心的 `channels.yaml`。核心和适配器使用相同的渠道令牌。`self_account` 填写 QQ 事件中机器人对应的账号标识，本机器人在群内的其他 OpenID 可填入 `bot_member_openids`。
2. 通过进程环境或 `credentials_env_file` 配置 `QQ_APP_ID` 和 `QQ_CLIENT_SECRET`。示例应用「MyAssistant」使用占位值 `QQ_APP_ID=1000000000`。环境变量优先，env 文件的相对路径基于 `qqbot.yaml` 所在目录。
3. 将允许收发消息的群和用户 OpenID 分别填入 `allowed_groups` 和 `allowed_users`。示例默认拒绝所有会话。两个 `allow_all_*` 都启用时，发送目标须有已知的会话类型，可由入站消息或显式白名单确定。
4. 共享附件目录默认跟随启动器传入的 `--files-dir`。仅当需要覆盖它时才设置 `core_files_dir`，确保适配器和核心访问同一目录。相对路径基于启动目录。适配器自身的 `--data-dir` 保存独立的 `adapter.db`，同一数据目录使用一个适配器进程。

```bash
uv run python -m adapters.qqbot --config-dir "$profile" --qqbot-config "$profile/qqbot.yaml" \
  --data-dir "$profile/data/qqbot" --core-url http://127.0.0.1:18420 --host 127.0.0.1 --port 18436
```

`--qqbot-config` 省略时读取 `--config-dir` 中的 `qqbot.yaml`。发送、状态查询、能力和健康接口位于 `/qq/v1/`，均需附带 `Authorization: Bearer <channel.token>`。`GET /qq/v1/health/detail` 显示网关就绪情况、待推送数量和错误分类。

## 消息行为

- 文本最长 2,000 字符一段，长消息由适配器按发送编号顺序投递。启用 `markdown_support` 时优先发送 QQ 原生 Markdown，平台明确拒绝该格式时降级一次。超过单段限制的 Markdown 先整体转为纯文本，再分段，保留链接地址。
- 附件支持图片、视频、音频和普通文件。核心可提供带 `path`、文件名及 MIME 的 `file` 条目，QQ 发送接口也接受 `image`、`video`、`audio`、`voice` 类型。相对路径和绝对路径都须解析到 `core_files_dir` 内。HTTP(S) URL 交给 QQ 抓取，本地文件默认在 5 MiB 以内内联上传，超过 5 MiB 至 100 MiB 分片上传。旧配置中超过 5 MiB 的内联上限会自动下调。实际可发送的格式、大小和上限受 QQ 平台及应用权限约束。[腾讯 QQ Bot SDK](https://github.com/tencent-connect/qqbot-nodejs/blob/main/USAGE.md)
- 入站附件从 QQ 媒体 CDN 下载到核心文件目录。每一跳均校验 HTTPS、域名后缀和公网地址，最多跟随三次重定向。每条入站消息共用 20 MiB 和 25 秒的下载预算，连接和读空闲分别限 5 秒和 15 秒。下载失败时保留可用的附件元信息，`qq_attachment_download_failed` 记录原因、域名和 HTTP 状态。
- 同一消息重投时只补收缺失附件，每个补收附件单独发送给核心，用 `reply_to` 关联原消息。适配器重启后优先从已处理的网关序号恢复，恢复失败时重新登录。
- 被动回复窗口从原发时间与接收时间中较早的时刻算起，最长 3,600 秒。每条触发消息单聊可回复 4 次，群聊 5 次。`direct_passive_reply_ttl_s` 和 `group_passive_reply_ttl_s` 可分别缩短窗口，`max_passive_replies` 可下调额度。额度用完或明确过期后尝试主动发送。[腾讯消息发送文档](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/server-inter/message/send-receive/send.md)
- 同一 `snd_id` 固定触发消息和显示引用。部分送达后，状态查询返回 409，只有 `retryable=true` 时才按原渠道、原编号续发剩余段。请求超时且结果不明、平台报告消息重复或丢失回执时，状态查询返回 503，避免重复投递。

## 引用、点名、状态与撤回

`POST /qq/v1/send` 的 `reply_to` 可填同会话已登记的入站或出站平台消息 ID，也支持带渠道前缀的入站编号。只有显式指定引用时，首段才显示引用。缺少引用索引会返回 400。群聊的 `mentions` 填本群已见过的发言者 `member_openid` 列表，首段须为文字。真 @ 使用原生 Markdown，未启用或降级时只发送正文，段回执中的 `mentions_applied` 为 `false`。

| 接口 | 用途 |
| --- | --- |
| `GET /qq/v1/status` | 查询机器人账号、网关和推送队列 |
| `GET /qq/v1/groups/{group_openid}/status` | 查询群名、入群状态、主动推送许可及接收模式。`only_mention` 表示只接收点名，连接情况看 `gateway_ready` |
| `GET /qq/v1/users/{user_openid}/info` | 查询白名单用户资料 |
| `GET /qq/v1/send/{snd_id}/detail` | 查询总段数、已确认段数、平台消息 ID、引用索引、发送和撤回时间。旧版记录只能恢复最后一段回执 |
| `DELETE /qq/v1/send/{snd_id}` | 逐段撤回本机器人两分钟内发送的消息，逐段返回结果。已撤回段不重复请求，过期段返回 `expired` |

```bash
.venv/bin/pytest -q adapters/qqbot/tests/
```
