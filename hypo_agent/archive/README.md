# 档案召回与修改

这里保存的是对话原话、对象和判断依据。邮件正文由[邮件归档](../../adapters/readonly_real/README.md)独立管理。个人配置包的 `seed/archive.yaml` 可留空，首次初始化后通过档案工具或种子补差更新。

搜索纠正记录时按时间排序，保留微秒精度。同一秒内连续纠正也能区分先后。普通原话按数据库行号向后读取，行号只用于内部续读，查阅单条记录仍使用档案 ID。

## 查档和纠正

- `archive.search` 可用 `all_words: true` 按空白拆词，逐词做不区分大小写的字符串匹配；不传时沿用 `runtime.archive_search_all_words`。`object_id`、`person_id`、`place_key` 同时填写时取交集。筛选依据卡片自身编号、原话的挂靠、判断简述的关联、节点的场所配置，以及来源事件的发言人或所在场所。仅按编号筛选时填 `query: ""`。
- `archive.search/read` 对有来源的条目返回 `source_refs`。原话指向 Event；对象卡、人物卡和 Guide 返回已存引用；没有引用的档案不编造出处。原话和对象卡的 `freshness` 标注长期事实、状态快照或未分类，并在有观察时间时显示日期和天数。默认搜索跳过陈旧、过期及被替代的记录。用 `include_stale: true` 查历史，或按编号直接读取。
- 写对象卡或原话时，可在 `data` 中用 `temporal_kind` 标明 `stable_fact`、`ephemeral_state` 或 `status_snapshot`，用 `as_of` 和 `expires_at` 指定带时区的观察时间和有效期。没有显式有效期时，状态快照在观察满 30 天之后仅供查历史。替换对象卡时，更新旧条目的 `data.superseded_by`，填新对象编号。需要当前状态时查询一手来源。
- 本人明确纠正已归档的旧原话时，主任/经理可调用 `archive.write(kind="correction", data={"supersedes": "qt_…"}, source_refs=["evt_…"])`。来源必须是本次派送里已保存且晚于旧原话的本人文字消息。核心保存该消息原话，继承旧原话挂靠，单独记录先后关系。旧原话按编号或历史搜索读取，标为 `superseded` 并在替代记录可见时附 `superseded_by`。匹配的有效纠正排在其他档案前。

## 写入标签与回滚

对象卡每次更新都保留旧版标签，并合并核心登记的节点、当次派送、会话已读及来源标签。原话与纠正不覆盖旧记录；新原话的标签和正文一起提交，标签存于 `archive_quote_labels:<quote_id>`，读取时与事件附件及挂靠标签取并集。现有数据库无需迁移；没有可追溯标签的存量内容仍需人工复核。

判断方式会直接分发到会话，截止观察也没有独立的标签字段；这两类写入不接收本次派送、已读或来源中的受限内容，也不接受带硬限制的节点基线。

新版可以直接读取没有时效字段的旧库。写入 `temporal_kind`、`as_of`、`expires_at` 或 `superseded_by` 后，旧版读取含这些字段的记录会报 `extra_forbidden`。回滚前先核对活动记录、历史版本和种子数据。有新版时效字段时，回滚需使用写入前的兼容备份，或先单独准备并验证兼容的数据副本。

回退到尚未读取原话独立来源标签的版本时，这些标签不会参与权限检查。回滚期间应暂停对外扩大发送，保留原有标签元数据。

## 判断方式和人设的修改

主任可提出任意适用范围的 Guide；部门经理只能提出适用于自己的 Guide，不能通过修改 applies_to 接管原有全局或其他节点的 Guide。发言人不能写档案。

`archive.write(kind="guide")` 必须提供 source_refs。来源须是库中本人的 Quote，或控制台/本人登记渠道账号发出的 Event，并有原话正文。Guide 的 version、confirmed_at、source_refs 由核心填写，不采用 data 自报的确认信息。

## 暂存与确认

提议不写入活动 Guide，因此 read/search 和 Bootstrap 在批准前只看见旧版本。

- `guide_proposal:<ask_id>`：待确认的完整草案及基准 Guide 快照。同意后核对当前快照；拒绝、过期或处理完成后删除此暂存。
- `guide_request:<ask_id>`：首次请求指纹、稳定的 Guide id、拟版本及工具响应。用于工具结果保存前中断后的重放，不重新建请示或改写草案。
- `guide_resolution:<ask_id>`：已处理结果（applied/rejected/stale）、实际版本、固定 note 编号和入队完成记录。它不包含未获批准的正文。

工具服务可在自己的事务内以稳定 ask_id、notify=False 调用。提议入口不另外开启事务，只经 gate.ask 持久化请示；工具提交后负责发通知。直接调用时 notify=True 沿用出口通知流程。

同意时，在一个事务内保存旧版本、写入新 Guide、记录 F4 流水账、持久化所有匹配且已有会话的 active 节点的 note；随后事务外 runtime.deliver 入队。重读 note 的 facts 为 `{type: "guide_updated", guide: <完整 Guide JSON>}`，不带对外答复的 person/reply_place/origin_dlv_id。没有会话的不唤醒，新建或重建时由 Bootstrap 读取当前版本。

## 重放结果

- 尚未答复：返回首次 waiting_ask，Guide id、ask_id 和拟版本均不变。
- 已同意且换版完成：返回 applied 和此次实际生效的版本，即使后来又有更新也不伪报为最新版。
- 已拒绝或过期：返回 forbidden，“这次修改没有被同意，没有生效”。
- 等待期间基准版本发生变化：不覆盖新版，记流水账并给提议节点一条冲突 note；重放返回 duplicate，“这条判断方式在此期间已被改过，这次修改没有生效”。

hook 可重复调用。换版及固定编号 note 一起提交；入队失败由出口恢复 hook 重试，不重复换版或生成新 note。已成功入队的 note 不再次调用 deliver。

F4 的写入明细使用稳定字段：kind=archive_write、record_type（quote/object/guide）、id、title、text_summary（最多240字）、attached_to、applies_to、source_refs、before_version、version、status。判断方式的成功换版与拒绝/冲突记录都按同一格式写明；全文保存在 Guide 版本与确认请示，不塞进一行 summary。
