# 假会话脚本格式

每份 YAML 用 `node` 匹配节点名称、kind 或 `*`，`cases` 按顺序取第一个匹配项；
每项可按 `expect`、消息 `keywords` 与 `facts_type` 匹配，`steps` 为输出或工具调用。
`facts_type` 精确匹配派送 `facts.type`，例如 `expect: note` 加 `facts_type: guide_updated`
只接收判断方式更新回告，不会匹配普通请示回告；未写该字段则不限制事实类型。
工具调用写 `type: tool_call`，`data` 含 `name` 与 `arguments`；工具调用编号由假底座生成。
普通输出写 `type: text`，`data.text` 为文字。脚本末尾由假底座自动补 `turn_end`。

参数中的完整字符串支持 `$reply_place`、`$trace_id`、`$node_id`；
`$event_id_N` 取第 N 个事件 id，`$event_text_N` 取该事件第一段文字，N 从 0 起，越界报错；
`$event_ids` 展开为全部事件 id 的列表，可直接作为 `source_refs`。没有文字时展开为空字符串。
占位符可在嵌套字典或列表中使用，不做字符串内插，也不执行表达式。
`$facts` 取完整派送事实，`$facts.<点分路径>` 按字典键和从 0 起的列表下标取值，
例如 `$facts.guide.body` 取完整判断方式正文，`$facts.guide` 取含标题、来源及版本的整个 Guide。
没有 facts 时 `$facts` 为 `{}`；不存在的路径报错，不会调用方法或执行表达式。

`$tool_N.<点分路径>` 引用同一派送里前面第 N 次 `tool_call` 的返回结果，N 从 0 起，
文字步骤不计数。字典按键取值，列表按从 0 起的下标取值；例如 `$tool_0.data.files.0.id`。
它在执行到当前步骤时才展开，前一步工具结果已经返回并持久保存；不存在的步骤或路径会报清楚的错。
结果值可为字符串、数字、列表或字典，原样放入当前参数，不做表达式求值。
