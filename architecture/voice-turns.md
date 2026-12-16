# 主人语音回合 API

接口接收客户端转写后的文本，返回可播报的文字。录音、识别与语音合成由客户端负责。请求具有主人权限，只向受信任的设备提供控制台令牌，避免将令牌放在 URL 或日志里。

三个接口都使用 `Authorization: Bearer <console_token>`。成功返回 HTTP 200。认证失败返回 401。参数格式错误和无效续读位置返回 400。GET 查不到语音回合时返回 404。UUID 已被旧的非语音记录占用时返回 409。错误使用 Core 的统一 JSON 格式。客户端调用原始 `/v1/voice/turns` 路径。

## 提交

`POST /v1/voice/turns` 接收 JSON。

| 字段 | 约定 |
| --- | --- |
| `text` | 必填文本。去除首尾空白后须有 1 至 8000 个字符。 |
| `device_id` | 必填。1 至 64 个 ASCII 字母、数字、下划线或连字符，区分大小写。 |
| `request_id` | 可省略或传 null。UUID，由客户端生成并在重试时重用，省略时由 Core 分配。 |
| `conversation_hint` | 可省略或传 null。最多 256 字符，作为本地元数据保存。会话范围由设备 ID 决定。 |

SQLite 提交完成后返回 `turn_id`、`evt_id`、`bat_id`、`request_id` 和固定的 `status: "accepted"`。`turn_id` 等于 `evt_id`，`request_id` 以规范 UUID 字符串返回。同一 UUID 在 Core 内全局幂等，以第一次成功落盘的载荷为准。重发会得到相同的受理响应，包括回合已结束时。客户端需要可靠重试时，应在首次提交前生成 UUID。

## 读取

`GET /v1/voice/turns/{turn_id}` 返回下列字段。

| 字段 | 约定 |
| --- | --- |
| `turn_id`、`evt_id`、`bat_id`、`request_id` | 与提交时的 ID 一致。 |
| `status` | `accepted` 已落盘，`running` 正在处理，`replied` 已有首条符合条件的答复，`failed` 批次已结束且没有符合条件的答复。 |
| `snd_id`、`text` | `replied` 时为首条答复的发送 ID 和文本。其余状态为 null。文本沿用 Core 的账号脱敏。 |
| `elapsed_ms` | 从入站接收时刻到读取时的整数毫秒数。已回复时以 A4 投递确认为终点，失败时以首次写入的批次终态时间为终点。两种终态的耗时均可续读。 |
| `error` | `failed` 时为 `turn_failed`（批次失败）或 `no_reply`（批次结束但缺少合格答复），其余为 null。 |

`GET /v1/voice/turns/{turn_id}/events` 使用 `text/event-stream`。事件序列是 `accepted → reply → done` 或 `accepted → failed → done`。每条的 `data` 是上表的 JSON 对象，事件名也是该回合内的 SSE `id`。`accepted` 的 `elapsed_ms` 固定为 0，`done` 重复上一条终态数据并关闭流。客户端只在 `reply` 上播报，可按 `snd_id` 去重。长连接空闲时会收到 `: heartbeat` 注释。

按当前回合的 `Last-Event-ID` 续读。无该头时从 `accepted` 重放，`accepted` 后续读终态及 `done`，`reply` 或 `failed` 后续读 `done`，`done` 后返回空流。重启后从 SQLite 和 A4 流水账恢复。语音答复必须是原始派送对本设备会话的、经 Gate 允许且 A4 确认投递的 `say`，内容全部为文本。快速确认、过程播报、附件、其他批次或会话的发送、运行时草稿均被排除。若主任先用合格的 `say` 说明进度，该消息即为桥收到的这一轮答复，后台工作可继续。

## 路由和耗时

语音文本以 `ctx.owner()` 的身份进入 `console:voice:<device_id>`。每个请求单独成批，提交后直接调用 Switchboard 的正常调度，Core worker 可在重启后重新拾取。B1 仍识别和记录主人身份，B2 记录直达主任的显式跳过。已转写文本无需 A2，主人直达时 B3 本来就不再向判断器请求归属。专用路径也跳过通用跟进分类和自动确认，并隔离批次合并。原有主任节点、会话复用、上下文注入、行为钩子、记忆、工具权限与 Gate 继续生效。语音提示要求简短中文纯文本，并避免通过 `home.speaker.say` 重复播报。

交接记录抽样的 8 个历史 `console:owner` 批次都以 `window` 关闭。5 个符合投递口径的批次最短 49.080 秒、中位 63.554 秒、最大 141.879 秒。交接记录中的全局参数为 `window_s=2`、`max_wait_s=6`、`cooldown_s=10`，普通入口在冷却生效时将窗口翻倍。窗口解释了部分等待。15 秒的快速确认计时独立于主任派送。除了可由轻量问候直接处理的消息，B2 另有判断输入准备、模型请求及可能的退避。B3 对明确发给助手的主人消息无需归属模型请求。历史样本只有端到端计时。

语音路径移除攒批计时和 B2 模型往返。受理请求直接唤起批次处理，省去 Core worker 的调度轮询，通常空闲时为 200 毫秒，有待重试批次时最多 1 秒。Console SSE 原有 250 毫秒轮询，语音 SSE 在 A4 写入后通知订阅者，另以 50 毫秒查询间隔补查。SSE 可以在 Pi 的整轮输出完成前交付已通过 Gate 的完整答复。

剩余耗时取决于 SQLite 与上下文准备、共享主任队列上的在途派送，以及模型和所需工具。Core 会检查 Pi 会话状态、启动指纹及已有派送状态。稳定配置下复用主任会话，冷启动、会话重建、ACP 连接、模型回退和故障重试仍可能抬高延迟。原生 Pi 主任会话默认使用 `medium` 思考档。语音派送请求 `low`，结束后恢复会话原有档位。模型首个 `outbox.send` 之前的推理、工具和权限审批均在答复关键路径上。Pi 的输出队列轮询仍有 10 至 150 毫秒休眠，生产 MCP 工具调用直接写入 Core，语音 SSE 不依赖这条轮询。使用 events 工具后端时，写入仍依赖该后端消费工具调用。当前验证使用隔离的假 Runtime 和真实 Core 入站、Gate、outbound、HTTP 路由，没有测量生产冷暖会话的耗时下限。
