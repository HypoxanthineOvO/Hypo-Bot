# 能力传输

示例配置使用 `fixture`。登记 HTTP 或 MCP 能力时，在 `config/capabilities.yaml` 声明参数、结果、标签、传输和授权策略。

## 在个人配置包里登记

将示例的列表项追加到外部 `hypo-bot.yaml` 的 `capabilities.capabilities`，使用唯一 ID。分文件部署用 `capabilities.yaml` 的顶层列表 `capabilities`。仓库的 fixture 只供演示，live 配置使用真实传输。声明不会自动安装或启动后端。

- [邮件示例](../../docs/mail.capabilities.example.yaml)对应[本机服务](../../adapters/readonly_real/README.md)。仅查询归档时只选搜索和读取。启用同步、附件或 SMTP 前先核对服务端设置。
- [Media-Radar](../../docs/MEDIA_RADAR_INTEGRATION_NOTES.md) 单独部署。去重默认写索引，分享文案能力不代发消息。
- 写操作必须显式选择 `gate`。共享 Unix 套接字时使用绝对路径，保留 HTTP 端点和同一文档内的 YAML 锚点。

## HTTP

`transport.endpoint` 是能力适配服务的根地址。HTTP 可选 `transport.unix_socket` 使用同用户私有 Unix socket；此时 `endpoint` 只构造 HTTP 请求，无 TCP 连接。

- `POST /call`：JSON 为 `{capability_id, cap_id, args}`，返回业务结果对象。
- `GET /calls/{cap_id}`：返回 `{state, result?}`。`state` 为 `ok`、`failed`、`running`、`unknown` 或 `not_seen`；`ok` 必须带结果对象。
- 只有明确的 `not_seen` 才允许按原编号重做；404、超时、无效结果都不能解释为未执行。

## MCP

采用 Streamable HTTP；`transport.endpoint` 是 MCP 入口地址。

- 执行工具名等于能力 id，参数为 `{cap_id, args}`。
- 状态工具名为 `<能力 id>.status`，参数为 `{cap_id}`，返回上述状态对象。
- 结果可用 MCP 的 `structuredContent`，或内容块中的 JSON 对象。

两种传输都要求服务端保存 `cap_id` 的执行记录并去重。核心先提交 running 意图，调用完成后提交结果。重启时 running 转 unknown；声明可查询的先查询，查不到才重做。不支持查询的保留 unknown，生成给主任的系统事件，并经信息档通知本人。

## 调用明细

每条 X1 能力流水账均使用公共 CapabilityDetail：能力编号和名称、参数、结果摘要、完整返回、带显示名的信息类别、传输类型、状态。result_summary 是要点短句：课程数量、付款笔数与合计、项目阶段/状态/更新时间、附件数量与文件名；通常不超过400字。未返回结果时摘要为 null，失败原因放入结构化 error，不把报错冒充为业务返回。明细 labels 只表示已实际带回的内容类别：登记、准备调用、等待请示、拒绝、结果不明和纯演习回执均为空；完成或失败且确有业务返回时才填。CapCall 本身的声明标签保留用于权限检查，不受这个显示规则影响。

完成记录的 result 保留能力登记后的实际结构化返回；文件只列登记后的 name、size、mime，不含正文、路径、文件编号或来源标签。登记、准备调用和未确认完成的记录 result=null。返回的 UTF-8 JSON 超过8KiB时保留结构化前缀，写成 `{truncated: true, data: <裁剪后的结构>}`，并在摘要注明“完整返回已截断”。只截断流水账，不修改 CapCall 中的业务结果。

transport=fixture 明确表示样例数据，http/mcp 表示使用对应传输，不据此声称已经接入真实业务。首次登记在 meta 的 `capability_identity:<cap_id>` 保存能力名称与传输快照，配置删除后仍能解释恢复记录。升级前的历史调用若配置和快照均缺失，只能保留无 kind 的兼容明细并注明“无法确认传输来源”，不伪造 fixture/http/mcp。

## 附件

业务结果的 `files` 是对象数组。每项有 `name`、可选 `mime`，以及 `text`、`content_base64` 或核心附件区的 `path` 三者之一。传入的 `path` 与返回的 `FileRef.path` 都相对 `data/files/`，不带 `files/` 前缀。附件统一落盘到 `data/files/capability/<能力 id>/`，已有附件也复制到这个子目录；FileRef.size 按落盘文件计算。核心登记新的 FileRef，覆盖来源和标签，不采用服务端指定的文件 id。绝对路径、`..` 和越出附件区的链接都会拒绝；不会跟随外部下载链接。文件标签使用能力标签，省略 node_id 时绑定调用节点。

## 样例数据

`fixture` 的独立 SQLite 文件模拟业务端幂等存储，保存在核心测试数据目录，不修改样例 YAML。重建 FixtureTransport 后仍能查到已执行结果。同一 cap_id 的不同参数会报 duplicate。

Guide 的对话修改经 archive.write 提议，须本人确认后生效；详见[档案说明](../archive/README.md)。
