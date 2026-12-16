# QQ 适配器（Hypo-QQ，只收不发）

从本机 Hypo-QQ 服务读 QQ 消息，转成原始事件送给核心。对核心提供 `POST /v1/send`、`GET /v1/send/{snd_id}`、`GET /v1/capabilities`、`GET /v1/health` 和 `GET /v1/qq/attachments`。本版本**只收不发**：所有渠道都报告 `read_only`，发送接口一律拒绝。

适配器沿用[微信适配器](../wechat/README.md)的轮询和投递结构，按 Hypo-QQ 的会话 ID 和消息字段映射事件。

## 使用个人配置包

把 [渠道示例](channels.example.yaml) 的列表追加到 `hypo-bot.yaml` 的 `channels.channels`，将 token 占位符换成独立环境变量引用并在启动环境设置。将 [适配器示例](qq.example.yaml) 复制为配置包里的 `qq.yaml`，核对每个 `channel_id` 都有对应的 `id`。个人 QQ 只读，保留 send_enabled: false。官方机器人另用 qqbot。

```yaml
adapters:
  qq: {enabled: true, port: 18424, config_file: qq.yaml}
```

保留已有的 `adapters.sim`。运行 `uv run hypo-bot doctor --profile "$profile"` 后由 `up` 启动。下文的分文件配置和独立启动命令仅供手工部署，避免重复启动同一适配器。

## 账号对应关系

| channel | Hypo-QQ 账号 | 数据源 | self_account |
|---|---|---|---|
| `qq_owner`（你的号） | `qq-local` | Windows QQNT 本地库只读 | 本人 QQ 稳定 ID（占位，见下） |

本适配器接本人大号。助手的 QQ 官方机器人由 [QQ Bot 适配器](../qqbot/README.md) 收发，渠道编号为 `qq`。若改为经 Hypo-QQ 的 `qq-bot-official` 账号只读采集机器人消息，可在核心登记 `seen_from: assistant` 的渠道并在 `qq.yaml` 添加绑定，渠道编号不要与 `qq` 重复。

`self_account` 填该账号自己发消息时的 `senderId`；配置示例中用的是占位符。

`place.id` 保留 Hypo-QQ 的 `conversationId`（群聊为 `group:<群号>`，私聊为 `c2c:<uid>`）。例如，核心将 `qq_owner` 渠道的 `group:1000000021` 记为 `qq_owner:group:1000000021`。群聊、私聊优先按前缀判定；前缀不认识才查会话列表（`/v1/accounts/{id}/conversations`）的 `kind`，仍不能判定时记录日志并跳过该条。发送者账号取 `senderId`，显示名优先用备注，其次用昵称，都没有时用 ID。

## 分文件配置

以下示例用 `$private` 表示仓库外已有的私有部署目录，Core 与适配器均使用 `--config-dir "$private/config"`。仓库的分文件示例含演示令牌与 fixture，不能直接作为真实部署配置。请核对数据、初始资料与提示词路径。

1. 把 [channels.example.yaml](channels.example.yaml) 里的 `qq_owner` 渠道并入 `$private/config/channels.yaml`。`token` 是核心和适配器之间的令牌，由你自己生成，不是 Hypo-QQ 的令牌；分文件配置不会展开环境变量，请只在私有副本中填写。
2. 把 [qq.example.yaml](qq.example.yaml) 复制成 `$private/config/qq.yaml`，按需调整：
   - `owner_accounts` / `owner_names`：判定提到本人（`mentions_owner`）。Hypo-QQ 从 QQNT 的 @ 元素解出结构化 `mentions`（`users` / `userIds` / `uids` 及 `self`），适配器用 `owner_accounts` 匹配被 @ 的 ID，`seen_from: owner` 的渠道自动包含自己的 `self_account`；另外按 `owner_names` 中的称呼匹配正文，少于 2 个字的称呼会被忽略。@所有人本身不算点名。
   - `assistant_accounts` / `assistant_names`：同理，判定提到助手（`mentions_assistant`）。`seen_from: assistant` 的渠道自动包含自己的 `self_account`，数据源报告的 `mentions.self` 和引用助手的消息也算。
   - `include_places` / `exclude_places`：要读和不读的会话 ID（包含 `group:` 或 `c2c:` 前缀）。
   - `start_from`：首次启动没有读取位置时，`latest`（默认）只从现在开始收，`beginning` 从事件日志开头补读。
   - `forward_history`：默认 `false`，转发 `live`（含缺少 `origin` 的事件）和补收窗口内的 `catchup`。改成 `true` 时也转发 `initial_import` 和其余历史事件。
   - `recent_catchup_s`：补收窗口默认 1800 秒，允许配置为 0 至 86400 秒，设为 0 可关闭。按事件的 `occurredAt` 计算，缺失时用消息的 `timestamp`。无时区的时间按 UTC 解析。超过窗口或比当前时间快 60 秒以上时，记录 INFO 并推进游标。
   - `send_enabled`：只能是 `false`，写 `true` 时配置校验直接失败。
3. Hypo-QQ 令牌**不写进任何配置**，按 Hypo-QQ 客户端约定查找，先找到的生效：`qq.yaml` 的 `token_file` 路径 → 环境变量 `HYPO_QQ_TOKEN_FILE` → `HYPO_QQ_TOKEN` → 客户端配置（`HYPO_QQ_CLIENT_CONFIG`，默认 `~/.config/hypo-qq/client.toml`）里的 `token_file`。地址同理：`url` → `HYPO_QQ_URL` → 客户端配置 → `http://127.0.0.1:6280`。地址必须是 HTTP(S) 回环地址，主机仅允许 `127.0.0.0/8`、`[::1]` 或 `localhost`。

## 启动

微信适配器用 18423，本适配器用**18424**（互不冲突）：

```bash
uv run python -m adapters.qq --config-dir "$private/config" --qq-config "$private/config/qq.yaml" \
  --data-dir "$private/qq" --core-url http://127.0.0.1:18420 --port 18424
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

## 只读限制

1. **没有发送代码**：`POST /v1/send` 直接返回 403 `forbidden`（消息里写明 read_only），不记录、不排队，也不调用 Hypo-QQ。`GET /v1/send/{snd_id}` 一律返回 `not_seen`。
2. **能力**：所有渠道都报告 `read_only: true`、`can_send: false`、`can_send_file: false`、`can_send_voice: false`。按接口设计，核心不向 read_only 渠道发消息。
3. **配置开关**：`send_enabled` 的类型只允许 `false`，写成 `true` 时启动失败。即使在内存里强行改成 true，也没有任何代码会读它去发送。
4. **传输层拦截**：连接 Hypo-QQ 的 httpx 客户端外面包了 `ReadOnlyTransport`。只允许 GET 读取和 `POST /v1/accounts/{account}/resolve-target` 只读解析。发送、ACK 和 webhook 请求均在发出之前被拒绝。
5. **不持有机器人凭据**：适配器只持有 Hypo-QQ 的只读令牌，没有 QQ 官方机器人的 AppSecret，也无从替它发送。

测试会断言：几种配置下发送都被拒绝，收件轮询全部使用 GET，解析名称不会调用任何写接口。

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
