# 微信适配器（Hypo-WeChat）

从本机 Hypo-WeChat 服务读取消息和可用附件，转成原始事件送给核心。助手渠道按配置发送文字、附件和自定义表情。本人渠道只读。

## 使用个人配置包

把 [渠道示例](channels.example.yaml) 的列表追加到 `hypo-bot.yaml` 的 `channels.channels`，将 token 占位符换成独立环境变量引用并在启动环境设置。将 [适配器示例](wechat.example.yaml) 复制为配置包里的 `wechat.yaml`，核对每个 `channel_id` 都有对应的 `id`。单号时只保留所用账号的渠道和绑定，双号时两边都要登记 wechat_owner 与 wechat。本人号只读，助手号先保持 allow_send: false。

```yaml
adapters:
  wechat: {enabled: true, port: 18423, config_file: wechat.yaml}
```

保留已有的 `adapters.sim`。运行 `uv run hypo-bot doctor --profile "$profile"` 后由 `up` 启动。下文的分文件配置和独立启动命令仅供手工部署，避免重复启动同一适配器。

## 账号对应关系

| channel | Hypo-WeChat 账号 | 数据源 | self_account |
|---|---|---|---|
| `wechat_owner`（你的号） | `wechat-local` | local-reader，Windows 本地库 | 大号 `wxid_owner_example` |
| `wechat`（助手的号） | `wechat` | agent-wechat | 小号 `wxid_assistant_example` |

表中的 wxid 是合成示例。部署时将各渠道的 self_account 替换为对应账号自己的 wxid。

place 的写法和 seed 一致：私聊 `place.id` 是对方 wxid，群是 `<数字>@chatroom`，核心拼成 `wechat_owner:<id>`。发送者账号原样取 Hypo-WeChat 的 `senderId`；显示名按 备注 > 昵称 取，取不到时用 wxid。

## 分文件配置

以下示例用 `$private` 表示仓库外已有的私有部署目录，Core 与适配器均使用 `--config-dir "$private/config"`。仓库的分文件示例含演示令牌与 fixture，不能直接作为真实部署配置。请核对数据、初始资料与提示词路径。

1. 把 [channels.example.yaml](channels.example.yaml) 里的两个渠道并入 `$private/config/channels.yaml`。`token` 是核心和适配器之间的令牌，由你自己生成，不是 Hypo-WeChat 的令牌；分文件配置不会展开环境变量，请只在私有副本中填写。
2. 把 [wechat.example.yaml](wechat.example.yaml) 复制成 `$private/config/wechat.yaml`，按需调整：
   - `owner_accounts` / `owner_names`：哪些 wxid 被 @、哪些称呼出现在正文里，算提到本人（`mentions_owner`）。`wechat_owner` 自动包含它的 self_account。少于 2 个字的称呼（如单字“贺”）会被忽略，免得误中；@所有人（`mentions.all`）不算提到本人，也不算提到助手，只有明确 @ 到的 wxid 才算。
   - `assistant_accounts` / `assistant_names`：同理，算提到助手（`mentions_assistant`）。`wechat` 自动包含它的 self_account；agent-wechat 报告的 `mentions.self` 也算。
   - `include_places` / `exclude_places`：要读和静态排除的会话 id。大号与小号共群时，在大号配置 `suppress_places_when_channel_healthy.wechat` 列出共群 id。小号不健康时大号接收，`fallback_catchup_s` 控制补读窗口。
   - `start_from`：首次启动没有读取位置时，`latest` 只从现在开始收，`beginning` 从事件日志开头补读。
   - `forward_history`：默认 `false`，转发 `live`（含缺少 `origin` 的事件）和基线之后、仍在补收窗口内的 `catchup` 消息。`initial_import` 和其余历史事件只推进游标。改成 `true` 时也转发历史事件。
   - `recent_catchup_s`：普通补收按消息发送时间计算，默认 43200 秒（12 小时），设为 0 可关闭。只有游标的旧库从原位置续读，按窗口筛选。本人号在共群里的补收由 `fallback_catchup_s` 控制。
   - `attachment_pending_retry_delays_s`：收取和按需补查共用的附件重试间隔，默认 `[0.5, 1.5, 3.0]` 秒，累计最多 5 秒。设为空列表可关闭重试。
   - `allow_send`：仅助手渠道可开启，并需填写独立 `send_token_file` 和 `send_allowlist`（或显式设 `send_allow_all`）。顶层 `send_enabled` 为旧配置兼容字段。
3. Hypo-WeChat 令牌**不写进任何配置**，按 Hypo-WeChat 客户端原有方式找，先找到的生效：`wechat.yaml` 的 `token_file` 路径 → 环境变量 `HYPO_WECHAT_TOKEN_FILE` → `HYPO_WECHAT_TOKEN` → 客户端配置（`HYPO_WECHAT_CLIENT_CONFIG`，默认 `~/.config/hypo-wechat/client.toml`）里的 `token_file`。地址同理：`url` → `HYPO_WECHAT_URL` → 客户端配置 → `http://127.0.0.1:6180`。建议使用仅有 `read,media` 权限的令牌文件。

## 自定义表情

助手渠道通过 `outbox.send` 发送自定义表情。内容项填 `{"type":"sticker","sticker_id":"目录编号"}`，也可用绝对 `local_path`，或传账号已有的 `source`（`{"kind":"saved","stickerId":"…"}` 或 `{"kind":"pack","packId":"…","stickerId":"…"}`）。本机来源需要渠道启用 `allow_send_files` 和上游 `media` 权限。上游返回 `needs_review` 时，适配器保留原任务编号和各段受理情况，停止自动查询和后续分段发送。请人工核对微信会话后再决定是否补发。

默认目录为核心数据目录下的 `stickers/catalog.yaml`，根键为 `stickers`，文件来源的路径相对于目录文件。可参考 [stickers.example.yaml](../../config/stickers.example.yaml) 配置群圈子、正式场所及自动选择的冷却和阈值。自动配图另需运行环境配置 Gemini Decisions API 密钥。核心可用 `capability.call` 的 `stickers.pending` 查看待确认项，按本人指示用 `stickers.update` 更新用法和作用域。自制 PNG 或 GIF 放在 `stickers/custom/`，通过 `stickers.register` 登记。

```yaml
stickers:
  - id: thinking
    source: {kind: file, path: custom/thinking.gif}
    literal: 芯片上方冒出一缕烟
    usage_note: 自嘲想了半天仍卡在原地
    scopes: [team_group]
    origin_place: null
    creator: self_made
    needs_owner_note: false
```

通过 `capability.call` 调用 `stickers.cloud`。助手发送令牌需同时具备 `read`、`media`、`send` 权限。适配器与核心共用配置目录及数据目录，`cloud_index.json` 与目录文件同级。索引失效时按原目录权限发送本地文件。

- `{"action":"reconcile"}` 同步收藏和已加专辑，返回命中条数、收藏数及配额。手机端变更后会自动合并通知并在后台对账。
- `{"action":"save","evt_id":"…"}` 收藏可见消息中的表情，也可用 `sticker_id` 指定目录项。同账号优先直接收藏原消息，跨号或自制图使用文件。`cloud_saved_quota` 默认 250，满额保留本地版本。
- `{"action":"move","sticker_id":"…","after_id":"…"}` 使用微信收藏编号，省略 `after_id` 移到首位。`remove` 只移出微信收藏，保留本地文件和使用范围。

## 启动

```bash
uv run python -m adapters.wechat --config-dir "$private/config" --wechat-config "$private/config/wechat.yaml" \
  --data-dir "$private/wechat" --core-url http://127.0.0.1:18420 --port 18423
```

适配器只监听 127.0.0.1，关闭了 access log。读取位置和待送事件存在 `--data-dir` 下的 `adapter.db`，不碰核心的数据库。

事件游标超出 Hypo-WeChat 日志范围（`gap`）时，适配器会一直报告不健康，不会自己跳过。确认后执行下面的命令清掉读取位置，下次启动再按 `start_from` 重新定位：

```bash
uv run python -m adapters.wechat --config-dir "$private/config" --wechat-config "$private/config/wechat.yaml" \
  --data-dir "$private/wechat" --reset-cursor
```

## 收消息怎么工作

- 每 `poll_interval_s` 秒拉一次 `GET /v1/events?after=<游标>`，处理 `message.created`、`message.recalled` 和 `attachment.updated`。系统通知和撤回作为被动事件归档。`attachment.updated` 带有可用附件且原消息仍在本地时，取回可用附件并以关联原消息的普通消息补记。重复更新按原消息和附件路径去重，补记沿用原消息的发送方向。
- 同一页的事件先存进待送队列，再推进游标。消息去重键为 `<channel_id>:<Hypo-WeChat 消息 id>`，撤回事件另加 `:recall`。核心按相同键确认重试。
- 核心没确认的事件留在队列里，下一轮重送（kit 的 `EventPusher`）。每次最多送 `push_batch_size` 条（默认 100）；每条送核心失败告警代表一次批次尝试，不是丢失的消息数。适配器不调用 Hypo-WeChat 的 ACK，读取位置只存在本地。
- 创建事件缺详情时按消息编号补查。详情仍不可用，或就绪附件下载遇到临时错误时，适配器把补查记录写入本地库，后续轮询继续处理。单条事件转换失败时，跳过该事件并照常推进游标。日志记录事件指纹和异常类型。补收超出窗口、附件更新尚无可用资产、原消息缺失或已撤回等情况会记录 INFO。
- Hypo-WeChat 返回 200 但不是 JSON 时记为 `invalid_response`；不可达、401、gap 等同理记进 `last_error`，健康报告不健康，下一轮照常重试。收取循环每一轮都兜住意外异常（`last_error` 记异常类型），不会因为一次异常永久停住。
- 自己发出的消息（`direction` 为 out/outgoing，或发送者等于 `self_account`）标 `from_self: true`。助手号上的这类消息由核心记为 `ignored`；你的号上的照常处理，这是接口设计 2.1 定的规矩。

## 收取与发送权限

- 适配器从 `GET /v1/accounts` 读取账号快照。只有采集正常且助手明确在线时，才跳过共群里的本人副本。状态未知或离线时，按群和服务器消息编号去重。
- `seen_from=owner` 永久只读。核心与适配器均检查渠道权限，收取客户端只允许读取接口。
- 助手渠道开启发送后，独立发送客户端只调用发送任务的提交与状态接口，以及好友申请的通过接口（本人大号 `wechat-local` 一律拒绝）。账号确认离线或任务明确未发出时，核心可将本人通知切到备选路由。建单响应丢失时，按保存的计划、原内容和原幂等键核对。同一发送编号换内容会被拒绝。

## 原库查询与指定引用

- 在 `capability.call` 中用 `wechat.messages`（可选 `query`）或 `wechat.search`（必填 `q`）查当前会话，也可指定 `place_key` 或可见的 `evt_id`。将结果中的 `nextCursor` 作为下次的 `cursor`。历史范围以 `source`、`coverage` 和 `searchScope` 为准，查询不会向核心补投事件。
- `wechat.message` 和 `wechat.context` 接受 `evt_id` 或会话内的原消息 `message_id`。前后文用 `before`、`after` 指定条数。只有单条消息访问权时，不能据此查询整段会话。
- `wechat.members` 查群成员。主主任可用 `wechat.contacts`、`wechat.conversations` 和 `wechat.resolve_target` 查联系人、未读数和名称候选，多个微信渠道要指定 `channel_id`。名称解析是读取客户端唯一允许的 POST。同名时先核实候选 ID。
- `outbox.send` 指定微信 `target.place` 后可传 `reply_to`（同一会话的可见事件编号或微信原消息编号）和 `mentions`（群成员 ID 列表）。仅首个非空文字段带指定引用和 @。指定引用失败会报告原因，只有自动引用图片的说明文字可以退回普通文字。

## 好友申请

- 只对开启发送的助手渠道处理 `friend_request.updated`：按 `payload.sourceData.requestId` 用只读令牌拉详情，只有 `direction=incoming` 且 `actionable=true` 的申请才提醒。
- 提醒按 `(channel_id, request_id, version)` 落盘去重（`wechat_friend_requests`），再以渠道令牌 POST 到核心 `/v1/channels/{channel_id}/friend-requests`，核心转成交主主任的内部事件；核心未确认的提醒下一轮重送。
- 拉详情失败记 warning 并写入 `wechat_friend_request_retry` 按退避重试，不阻塞普通消息，也不当作已处理。
- 适配器路由（渠道令牌保护）：`GET /{channel}/v1/contact-requests`、`GET /{channel}/v1/contact-requests/{request_id}`、`POST /{channel}/v1/contact-requests/{request_id}/accept`（体 `{"expectedVersion": "..."}`，可带 `Idempotency-Key`，缺省时按渠道、申请和版本生成稳定键）、`GET /{channel}/v1/operations/{operation_id}`。上游 409 保留具体错误码。遇到 `stale_contact_request` 时重新查看版本并请本人确认，遇到 `idempotency_conflict` 时先核对原操作。
- `wechat.contact_requests.list` 可传 `direction`、`actionable`、`cursor`，返回 `next_cursor`。传 `operation_id` 可查已有操作。调用成功后核对 `state` 和 `final`，排队中不要重复提交，失败时查看 `failure_code` 和原始 `operation`。
- 核心侧只有主主任可见 `wechat.contact_requests.list` / `wechat.contact_requests.accept`；通过必须出自本人私聊派送，群聊分道、群友和内部自动流程一律拒绝。

## 日志与凭据

- `httpx`、`httpcore` 的日志级别调到 WARNING，并挂上脱敏过滤器：先格式化再替换 `Bearer …` 和 `token=` / `key=` / `secret=` 等查询参数的值。
- 送核心失败时，告警记录 UTC 时间、渠道、错误码、失败类型（如 `ReadTimeout`、`ConnectError`、`http_status`、`invalid_json`）、可用的 HTTP 状态、耗时和该批事件数。
- 告警的 `event_refs` 是该次实际尝试提交的事件指纹，不含明文消息 id。对账时可在本机用同一渠道令牌和两个库的 `dedup_key` 调用 `adapters.wechat.push.diagnostic_id`，再核对适配器的确认状态和核心的入库记录。重试时指纹不变，轮换渠道令牌后重新计算的指纹会变。日志不写令牌、消息正文、异常详情或响应体。

## 健康检查

`GET /{channel}/v1/health` 的 `ok` 取决于令牌、最近的事件拉取结果和对应账号的状态。账号需要登录、断线或启用的读取隧道未连接时，`ok` 为 `false`。

## 已知限制

- 只有 Hypo-WeChat 提供可下载内容的附件能保存原件。附件待下载、仅有元数据或账号未获授权时，核心保留占位和状态，供后续补拉。
- 引用回复保留上游消息编号和可用的引用摘要。链接优先显示上游提供的标题和 URL。
- 不报告新成员加入（`reports_members: false`），也不处理消息编辑。
- 会话名和联系人名靠分页列表缓存，每个账号最多 5 分钟刷新一次。新会话第一条消息的名字可能暂时用 id 代替。
- 首次启动 `start_from: latest` 时，要先翻完整个事件日志来定位（每页 1000 条）。
- 单进程同时服务两个渠道，Hypo-WeChat 不可达时两个渠道一起报告不健康。
