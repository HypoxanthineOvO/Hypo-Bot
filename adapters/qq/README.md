# QQ 双号适配器（Hypo-QQ）

从本机 Hypo-QQ 服务读 QQ 消息，转成原始事件送给核心。对核心提供 `POST /v1/send`、`GET /v1/send/{snd_id}`、`GET /v1/capabilities`、`GET /v1/health` 和 `GET /v1/qq/attachments`。`qq_owner` 永久只读。`qq` 可按白名单发送和撤回，默认只读。

适配器沿用[微信适配器](../wechat/README.md)的轮询和投递结构，按 Hypo-QQ 的会话 ID 和消息字段映射事件。

## 使用个人配置包

把 [渠道示例](channels.example.yaml) 的列表追加到 `hypo-bot.yaml` 的 `channels.channels`，将 token 占位符换成独立环境变量引用并在启动环境设置。将 [适配器示例](qq.example.yaml) 复制为配置包里的 `qq.yaml`，核对每个 `channel_id` 都有对应的 `id`。同一渠道编号只能绑定一次。使用小号接收时，勿同时为旧 qqbot 登记 qq。

```yaml
adapters:
  qq: {enabled: true, port: 18434, config_file: qq.yaml}
```

保留已有的 `adapters.sim`。运行 `uv run hypo-bot doctor --profile "$profile"` 后由 `up` 启动。下文的分文件配置和独立启动命令仅供手工部署，避免重复启动同一适配器。

## 账号对应关系

| channel | Hypo-QQ 账号 | 数据源 | self_account |
|---|---|---|---|
| `qq_owner`（你的号） | `qq-local` | Windows QQNT 本地库只读 | 本人 QQ 稳定 ID（占位，见下） |
| `qq`（助手） | `qq-small` | Milky 1.3 | 助手 QQ 号（字符串） |

共群在大号绑定的 `suppress_places_when_channel_healthy.qq` 中逐一列出。助手在 `GET /v1/accounts` 中为 `online`、采集为 `live` 或 `catchup` 且推送正常时，大号跳过这些群。离线时大号接管实时消息，补收只保留最近 `fallback_catchup_s` 秒内符合故障时间范围的消息，默认 120 秒。小号读不到的群不要加入此列表。

配置共群后，每轮读取本地 `GET /v1/health`。助手采集离开 `live` 或 `catchup`、隧道异常时，大号当轮接管。启动和助手采集或隧道状态变化时立即查询 `GET /v1/accounts`，状态稳定时每隔 60～120 秒随机刷新一次。若仅账号接口显示离线，要到下次刷新才能发现。查询失败时大号当轮接管，15～30 秒后随机重试，期间状态变化会立即重试。

已有库新增小号时，适配器先定位日志末尾，单独保存渠道和账号的起点。大号仍从原游标续读。首次建库按 `start_from` 执行，切号时无需清除游标。

`self_account` 填该账号自己发消息时的 `senderId`；配置示例中用的是占位符。

`place.id` 保留 Hypo-QQ 的 `conversationId`（群聊为 `group:<群号>`，私聊为 `c2c:<uid>`）。例如，核心将 `qq_owner` 渠道的 `group:1004452001` 记为 `qq_owner:group:1004452001`。群聊、私聊优先按前缀判定；前缀不认识才查会话列表（`/v1/accounts/{id}/conversations`）的 `kind`，仍不能判定时记录日志并跳过该条。发送者账号取 `senderId`，显示名优先用备注，其次用昵称，都没有时用 ID。

## 分文件配置

以下示例用 `$private` 表示仓库外已有的私有部署目录，Core 与适配器均使用 `--config-dir "$private/config"`。仓库的分文件示例含演示令牌与 fixture，不能直接作为真实部署配置。请核对数据、初始资料与提示词路径。

1. 把 [channels.example.yaml](channels.example.yaml) 里的 `qq_owner` 和 `qq` 渠道并入 `$private/config/channels.yaml`。`token` 是核心和适配器之间的令牌，由你自己生成，不是 Hypo-QQ 的令牌；分文件配置不会展开环境变量，请只在私有副本中填写。
2. 把 [qq.example.yaml](qq.example.yaml) 复制成 `$private/config/qq.yaml`，按需调整：
   - `owner_accounts` / `owner_names`：判定提到本人（`mentions_owner`）。Hypo-QQ 从 QQNT 的 @ 元素解出结构化 `mentions`（`users` / `userIds` / `uids` 及 `self`），适配器用 `owner_accounts` 匹配被 @ 的 ID，`seen_from: owner` 的渠道自动包含自己的 `self_account`；另外按 `owner_names` 中的称呼匹配正文，少于 2 个字的称呼会被忽略。@所有人本身不算点名。
   - `assistant_accounts` / `assistant_names`：同理，判定提到助手（`mentions_assistant`）。`seen_from: assistant` 的渠道自动包含自己的 `self_account`，数据源报告的 `mentions.self` 和引用助手的消息也算。
   - `include_places` / `exclude_places`：要读和不读的会话 ID（包含 `group:` 或 `c2c:` 前缀）。
   - `start_from`：首次启动没有读取位置时，`latest`（默认）只从现在开始收，`beginning` 从事件日志开头补读。
   - `forward_history`：默认 `false`，转发 `live`（含缺少 `origin` 的事件）和补收窗口内的 `catchup`。改成 `true` 时也转发 `initial_import` 和其余历史事件。
   - `recent_catchup_s`：补收窗口默认 1800 秒，允许配置为 0 至 86400 秒，设为 0 可关闭。按事件的 `occurredAt` 计算，缺失时用消息的 `timestamp`。无时区的时间按 UTC 解析。超过窗口或比当前时间快 60 秒以上时，记录 INFO 并推进游标。
   - `send_enabled`：兼容字段，不能单独授权。保持默认 `false`。
3. Hypo-QQ 令牌**不写进任何配置**，按 Hypo-QQ 客户端约定查找，先找到的生效：`qq.yaml` 的 `token_file` 路径 → 环境变量 `HYPO_QQ_TOKEN_FILE` → `HYPO_QQ_TOKEN` → 客户端配置（`HYPO_QQ_CLIENT_CONFIG`，默认 `~/.config/hypo-qq/client.toml`）里的 `token_file`。地址同理：`url` → `HYPO_QQ_URL` → 客户端配置 → `http://127.0.0.1:6280`。地址必须是 HTTP(S) 回环地址，主机仅允许 `127.0.0.0/8`、`[::1]` 或 `localhost`。

## 启动

命令行默认端口为 18424，示例使用 18434，与渠道 endpoint 和配置包保持一致。

```bash
uv run python -m adapters.qq --config-dir "$private/config" --qq-config "$private/config/qq.yaml" \
  --data-dir "$private/qq" --core-url http://127.0.0.1:18420 --port 18434
```

适配器只监听 127.0.0.1，关闭了 access log。读取位置和待送事件存在 `--data-dir` 下的 `adapter.db`，不碰核心的数据库。

事件游标超出 Hypo-QQ 日志范围（`gap`）时，适配器会一直报告不健康，不会自己跳过。确认后执行下面的命令清掉读取位置，下次启动再按 `start_from` 重新定位：

```bash
uv run python -m adapters.qq --config-dir "$private/config" --qq-config "$private/config/qq.yaml" \
  --data-dir "$private/qq" --reset-cursor
```

## 收消息怎么工作

- 每 `poll_interval_s` 秒拉一次 `GET /v1/events?after=<游标>`，处理 `message.created`、`message.updated` 和 `message.recalled`。
- 同一页的事件入队和游标更新在同一个 SQLite 事务中提交。查重、入队或写游标失败时，整页回滚并报告不健康，下一轮从未推进的游标重试。重读时按 `<channel_id>:<Hypo-QQ 消息 id>` 去重，撤回事件的去重键另加 `:recall`。
- 同页先索引原消息，在账号、会话和数据库代次内解析引用。找不到唯一原件时仅保留引用摘要。已收消息发生正文或媒体变化时，按上游 `eventId` 补一条被动更正。更正和已收原件的撤回不受原消息补收窗口限制。
- 名录按账号缓存，群名片另按群区分，消息自带名片优先。翻页时快照换代会从头重读一次，失败后保留旧缓存并等待 60 秒再试。
- 核心没确认的事件留在队列里，下一轮重送（kit 的 `EventPusher`）。每次最多送 `push_batch_size` 条（默认 100），送核心失败时记一条 warning，只写渠道和错误码。适配器不调用 Hypo-QQ 的 ACK，读取位置只存在本地。
- 单条事件无法转换（如缺少消息时间或字段类型不对）时，只跳过这一条；日志写事件 ID 和异常类型，不写正文。被跳过的消息不会再送，也不会补。
- Hypo-QQ 返回 200 但不是 JSON 时记为 `invalid_response`；不可达、401、gap 等同理记进 `last_error`，健康报告不健康，下一轮照常重试。收取循环每一轮都兜住意外异常，不会因为一次异常永久停住。
- 自己发出的消息（`direction` 为 out/outgoing，或发送者等于 `self_account`）标 `from_self: true`。助手号上的这类消息由核心记为 `ignored`；你的号上的照常处理，这是接口设计 2.1 定的规矩。
- 图片、自定义表情、语音、视频、视频封面和文件可用时，适配器将原件保存到核心共用的 `files/<channel_id>/`。单附件默认限 25 MiB，可通过 `attachment_max_bytes` 配置。Hypo-QQ 报告 `pending` 且 `reason` 或 `detail` 为 `cdn_on_demand` 时，适配器照常请求附件内容，由 Hypo-QQ 从官方 QQ CDN 按需拉取后保存。其他 `pending` 或无法获取的附件不下载，消息正文照常交付。

## 原库查询

核心可按一个可见场所调用 `qq.messages`、`qq.search`、`qq.message`、`qq.context`。原库消息保留完整编号，结果不会触发收件。按可见事件查单条消息不会扩大到整个会话。收到 `INVALID_CURSOR` 时移除 cursor，从第一页重新查询。
`qq.members` 返回群内历史发言人。主主任还可以调用 `qq.contacts`、`qq.conversations`、`qq.resolve_target` 查整号名录与候选对象。

## 收发权限

大号永久只读，配置 `allow_send: true` 或 `send_token_file` 会导致启动失败。采集和原库查询使用独立的 `ReadOnlyTransport`，仅允许 GET 读取和指定账号的只读名称解析。

小号的配置校验要求 `allow_send: true` 同时指定独立的 `send_token_file` 与 `send_allowlist`（或显式 `send_allow_all: true`）。白名单填写 `group:群号` 或 `c2c:QQ号`。图片、视频、文件、语音和贴纸还需 `allow_send_files: true`。示例默认关闭外发。要启用小号，请在私有副本中填写小号专用的发送令牌文件路径，替换白名单，并打开相应开关。发送令牌不能与采集令牌相同。

启用文件或本机贴纸前，在 **Hypo-QQ** 的 `qq-small` 账号下设置 `send_media_roots`，覆盖核心 `data/files` 和 `data/stickers` 的实际绝对路径。目录、上级路径和文件本身都不能是符号链接。QQ 私聊目标用 `c2c:<QQ号>`，引用与撤回用 `milky:friend:<QQ号>:<序号>`。

核心通过 `outbox.send` 指定 `qq:group:群号` 或 `qq:c2c:QQ号`。同会话 `reply_to` 和群内 `mentions` 附在首段非空文字。图片和视频使用 `file`，设 `as_file: true` 可按普通文件发送，音频设 `as_voice: true` 发语音。贴纸可使用目录中的本机图片或 QQ 收藏编号，链接使用 `link`。

`POST /qq/v1/send` 将分段计划和回执写入 `adapter.db`。同一 `snd_id` 改内容会返回 409。用 `GET /qq/v1/send/{snd_id}` 续查已提交任务，确认前段成功后才会继续发送。出现 `needs_review` 或提交结果不明时停止，须人工核对，切勿换编号重发。成功回执返回最后一段的消息编号，缺失时用任务编号标识受理记录。

核心 `qq.recall` 使用原 `snd_id` 调用 `POST /qq/v1/recall/{snd_id}`。逐段检查 `parts[].result`，`recalled` 表示已撤回，`no_message_id` 表示上游没有提供可撤回编号，例如部分文件。

## 日志与凭据

- `httpx`、`httpcore` 的日志级别调到 WARNING，并挂上脱敏过滤器：先格式化再替换 `Bearer …` 和 `token=` / `key=` / `secret=` 等查询参数的值。
- 适配器日志记录错误码、游标和补收跳过原因及延迟，省略消息正文和令牌。
- 令牌只放在内存里，用作请求头。

## 健康检查

`GET /{channel}/v1/health` 的 `ok` 同时满足以下条件时才为 true：找到了令牌；最近 `health_stale_s` 秒内成功读过事件；上一轮没有出错（不可达、401、gap 等都算出错）；Hypo-QQ `/v1/health` 报告的对应账号状态是 `live`、`catchup` 或 `initial_import`。隧道断开、服务不可达或核心推送未获确认时报告 `ok: false`。退避期内保留推送错误，确认送达后清除。用 `GET /{channel}/v1/health/detail` 分别查看采集、读取节点连接、隧道、待送数量和推送错误。

## 已知限制

- 收件附件沿用适配器 kit 的原子保存逻辑。
- 核心可用 `qq.attachment.fetch` 按可见消息的 `evt_id` 补拉附件。已登记的图片和视频封面可用 `archive.read` 查看。语音消息会保留上游提供的时长和转写。
- 引用找不到唯一原件时，保留可用的引用摘要。群聊优先使用当前消息中的群名片。
- 不报告新成员加入（`reports_members: false`）。仅对已收录的原件补充更正，保留原来的消息记录。
- 会话名和联系人名靠分页列表缓存，每个账号最多 5 分钟刷新一次。新会话第一条消息的标题可能暂时用会话 ID 代替；标准前缀仍能区分群聊和私聊。
- 首次启动 `start_from: latest` 时，要先翻完整个事件日志来定位（每页 1000 条）。
- 单进程同时服务多个渠道，Hypo-QQ 不可达时所有渠道一起报告不健康。

## 测试

```bash
uv run pytest adapters/qq
```

测试使用本地假 Hypo-QQ 服务，覆盖发送拒绝、回环地址校验、存储失败后回滚和重试、去重、游标越界、历史消息过滤，补收窗口、`cdn_on_demand` 附件按需下载，以及本地读取器的会话前缀、结构化 `mentions` 和文件段映射。
