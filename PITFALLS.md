# Hypo-Agent 踩坑手册

## 测试指南

准备改动时，可用下面的 `PF-*` 条目定位相关风险，再沿收件、存储、判断和出站找到实际入口，确定测试范围。

- 修复已知故障时，添加能复现问题的回归测试。
- 同一种风险用参数化矩阵覆盖。遇到限值，测刚低于、等于和刚高于。遇到重试，核对原编号、持久化状态和实际副作用次数。
- 安全出口双向验收。拦私密信息时核对目标端零发送，也要核对符合权限的正常群回复、表情、插话和图片能到达适配器。
- 下面的「测试」是仓内检索名。「待补测试」标出矩阵里还缺的用例。

## 附件、媒体与出站

### PF-01 微信缩略图抢在原图前面

**现象与原因**　截图小字看不清。附件列表先出现缩略图，第一次下载就交给了模型，高清件稍后才就绪。
**边界**　首收和补查按原图、高清、标准、缩略图排序。测首次列表为空、原图未就绪、409、瞬断、永久失败后降级，以及视频正片和封面各自重试。对比实际交付的字节。
**测试**　`test_preferred_variants_on_ingest_and_refetch`、`test_pending_primary_waits_before_selecting_fallback`、`test_retry_reuses_completed_video_body_when_thumbnail_is_pending`。

### PF-02 表情包发出后丢帧、丢透明或被拒

**现象与原因**　本地能打开的表情在微信里变成静图或黑底。文件后缀、容器、透明通道、帧时序与渠道限额各有约束。
**边界**　测 GIF87a/89a、单帧和多帧、透明和不等长帧、静态和动态 WebP、APNG、带方向的 JPEG、伪后缀、缺文件尾、截断和空件。检查源 25 MiB / 600 帧与成品 1 MiB / 240 像素 / 200 帧 / 10 秒的边界，独立解码确认帧时序与透明度。
**测试**　`test_custom_registration_enforces_size_and_freezes_retry_payload`。**待补测试**　`test_sticker_normalization_by_container_frames_and_limits`。

### PF-03 尾随表情失败，文字跟着重发

**现象与原因**　文字已经送达，后面的表情失败后重试整条申请，群里出现重复文字。
**边界**　对比纯表情和文字加表情。覆盖本地预检失败、上游拒绝、排队、超时和重试。文字已有回执时沿用原结果，未知结果查原编号，纯表情失败给出明确状态。
**测试**　`test_sticker_review_queries_original_task_without_reposting`、`test_outbox_does_not_resubmit_same_explicit_sticker_with_edited_text`。**待补测试**　`test_optional_sticker_and_required_sticker_receipts`。

### PF-04 图片归档了，模型没有收到像素

**现象与原因**　归档里有图片，模型回答却像在猜。Pi 和 ACP 交付图片的方式、大小和张数限制不同。
**边界**　测 8191/8192/8193 解码字节、暂存失败、首轮只取本次前四个唯一图片、单图 4 MiB / 总量 8 MiB、GIF、模型拒图。核对原生图片块或可读取的暂存路径，拒图后仅在无写副作用时退为文本重试。
**测试**　`pi_host/test/core-mcp-bridge.test.ts` 的 `ACP keeps images at or below 8192 decoded bytes inline` 和 `ACP reports an unloaded image when staging fails`，以及 `pi_host/test/host.test.ts` 的 ACP 图片预取与重试用例。

### PF-05 QQ 只发文件时只剩文件名

**现象与原因**　中文名文档没有正文，第一个文件超时还拖住后续文件。下载地址有多种写法，且同条消息内的文件共享时间和字节预算。
**边界**　测纯文件、多个文件中首件超时、中文名、HTTPS／双斜线／无协议头、非法地址或端口、重定向、403、两级预算。核对成功文件原字节、失败件仍有提示、下载请求无机器人鉴权头、日志无签名参数。
**测试**　`test_file_only_message_downloads_and_pushes_bytes`、`test_transport_failure_does_not_block_second_file`、`test_cdn_failures_are_logged_without_credentials`。

### PF-06 文件预览乱码、空列错位或崩溃

**现象与原因**　预览读错 CSV 或表格列，遇到坏编码、残缺容器或根目录外路径时也曾给出错误正文。文本解码、表格坐标、容器和文件路径各需验证。
**边界**　测 UTF-8、BOM、坏编码及前后空列，覆盖 CSV/Markdown/JSON、DOCX/XLSX/PPTX/PDF、音视频、损坏容器、越界路径和预览限长。失败时正文为空，文件引用和标签保留。音视频返回元数据。
**测试**　`test_registered_attachment_preview_boundaries`、`test_office_preview_formats_and_limits`、`test_registered_pdf_preview_uses_an_available_extractor`、`test_wechat_event_to_registered_file_and_late_refetch`。

### PF-07 大文件或长文续发时重复前半段

**现象与原因**　长文第二段遭限流，重试时第一段又出现。段序号与确认进度没有对齐，暂存失败也可能留下不完整文件。
**边界**　测目录、非普通文件、100 MiB 限制、复制中断和四类 QQ 上传。测 2000 字分段、第二段限流、重启与同编号换内容。核对拼回原文，续发沿用未确认段的原序号。
**测试**　`test_inline_upload_for_every_media_type`、`test_definite_retry_continues_only_unsent_parts_across_restart`、`test_daily_limit_is_terminal_and_large_files_rejected_locally`。

## 收件、消息顺序与恢复

### PF-08 消息尚未存稳，游标已前进

**现象与原因**　网络抖动或重启后永久漏了几条。整页还在入队，读取游标却已提交。
**边界**　测好／坏／好混页、入队失败、跳过记录与游标写失败、确认丢失、跨页重复、翻页没有新游标。持久化失败时重读同页，已收事件凭去重键只入核心一次。
**测试**　`test_mixed_page_rereads_without_duplicates`、`test_cursor_write_failure_rereads_page_once`、`test_push_resends_until_explicit_partial_acknowledgement`。

### PF-09 初次上线或重连时，旧消息抢答、新消息漏接

**现象与原因**　助手对过去的群聊突然回话，离线期间的新消息却没动静。按抓取时间判新旧会把历史当实时，双账号补收也可能重复或漏过。
**边界**　测首装基线和同秒、旧库游标、原发时间旧而入库新、时间窗端点、主账号掉线补位及恢复、双视角去重和同名群。以原发时间判定补收资格。
**测试**　`test_recent_assistant_dm_catchup_after_persisted_baseline`、`test_legacy_cursor_resumes_catchup_with_configured_window`、`test_shared_group_owner_fallback_and_catchup`。

### PF-10 积压消息乱序，把一段话切成几批

**现象与原因**　用户连发几句，助手收到几个碎批次并各自回复。补收按到达顺序切批，迟到消息挤进了错误的时间窗。
**边界**　测实时和积压乱序、间隔等于或超过阈值、跨推送插入开放批之前／之中／之后、重启后插入。核对原发相邻的积压消息同批，已经关闭的批次保留原边界。
**测试**　`test_backlog_of_twenty_is_split_by_original_time`、`test_realtime_messages_batch_as_before`、`test_late_message_between_closed_batches_after_restart_leaves_old_batches_alone`。

### PF-11 本人已经回复，助手还在重复提醒

**现象与原因**　本人已经答复群里的建议，助手后来又提醒同一件事或发一句附和。异步队列没有看到原话题已闭环。
**边界**　他人发言后，助手先看过或已回复，再让本人在群里或私聊直接回应。覆盖同一时刻的原问和回复、回复后新问题、已有待提醒项，核对旧提醒消失且新问题仍可跟进。
**测试**　`test_owner_reply_found_behind_many_group_messages`、`test_owner_reply_at_same_instant_after_question_counts`、`test_new_question_after_owner_reply_is_not_swallowed`。**待补测试**　`test_async_followup_suppresses_reminder_after_owner_replies`。

### PF-12 引用助手后有人闲聊，回复对象被盖掉

**现象与原因**　甲引用助手问正事，乙随后换话题，助手回复了乙。批次末尾消息覆盖了已识别的点名和被回复人。
**边界**　覆盖授权／静默群、纯图、显式 @、引用助手后接闲聊、同群已有在途派送。保留引用人和必要上下文，普通任务优先，同群在途时不叠加插话。
**测试**　`test_initial_tags_sets_to_assistant_when_group_reply_targets_assistant`、`test_only_opted_in_authorized_unmentioned_assistant_view_is_eligible`、`test_in_flight_delivery_at_same_place_blocks_chime_in`。**待补测试**　`test_group_quote_reply_survives_later_chatter`。

### PF-13 思考或发送中断，重试造成漏回或重复发送

**现象与原因**　读图中断后问题无人回复，或发送回执丢失后重启又发一遍。运行时混淆了可安全重跑的阶段与外部结果未知的阶段。
**边界**　测工具前、只读工具后、写副作用后中断，主动插话中断，以及外发已受理但回执丢失。安全重跑沿用派送编号增加尝试次数，发送结果未知按原编号对账并退避。
**测试**　`pi_host/test/host.test.ts` 的 `restart retries interrupted read-only IM reply and task deliveries`、`test_periodic_reconcile_respects_persisted_backoff_and_manual_reconcile_bypasses_it`、`test_stuck_send_fails_after_six_hours_without_resending`。

## 判断器、配置与安全出口

### PF-14 单题坏答案让整批判断走偏

**现象与原因**　少答一题、选项越界或概率不成分布，路由仍采用了结果。主路依赖完整的结构化合约，备路还要处理额外文字和残缺输出。
**边界**　测主路缺答、重答、未知选项、布尔概率、总和偏差和并列最高。备路测 `<think>`、Markdown 围栏、解释前缀、截断 JSON、`noul` 请求无选项、Chat 响应无 `choices`。主路坏一题拒整批，备路产出必须可完整校验。
**测试**　`test_real_distribution_is_complete_consistent_and_never_invented`、`test_judge_chat_fallback_handles_wrappers_or_moves_to_next_route`。

### PF-15 判断器抖动时，私聊被群聊积压堵住

**现象与原因**　主路短暂不可用后，普通群聊和本人私聊一起停滞。处理队列没有按消息优先级区分等待与降级。
**边界**　测单次瞬断、主路冷却和恢复、备路可用、全部失败、普通群积压后的私聊或点名、迟到旧响应。核对合格优先消息按配置降级派送，普通群恢复后补判，已经派送的消息不重复交付。
**测试**　`test_primary_recovers_after_cooldown_while_fallback_kept_judge_healthy`、`test_owner_private_half_open_recovery_and_400_not_marked_all_down_and_mixed_batch_immediate`。

### PF-16 权限标签丢失，或安全出口误拦正常消息

**现象与原因**　开启标签分级（`enforce_label_levels`）时，读过受限档案的会话换个说法就可能泄漏；Gate 也曾把正常群回复和表情一起拦住。读档、来源、附件和旧发送的标签需要随请求传递，Gate 还需区分接收方与内容。
**边界**　测读档、更正、跨场所、附件、重启、本人目标和外部目标，标签分级开和关两种配置都测。硬凭据和禁止外传类别的外部请求目标零发送，可分享 Key 和疑似凭据须等待特别授权。检查只谈到“密码”而无具体值的群回复、合规表情、授权群插话及图片仍可发送。
**测试**　`test_gate_blocks_leaks_and_preserves_legitimate_group_egress`、`test_gate_detail_keeps_multiple_real_label_sources_and_seen_only_label`、`test_file_is_expanded_before_real_outbound_calls_adapter`。

### PF-17 先截断再脱敏，联系人被切成两截

**现象与原因**　微信号、手机号或邮箱正好跨过长度上限，留下的半截不再符合脱敏规则。
**边界**　先脱敏，再由 `TextBudget` / `fit_text` 按段落和关键事实预算裁剪，末尾带 `[已截断，原文 N 字…]`。让微信号、带空格／连字符／地区码的手机号和邮箱同时出现在开头段和结尾段，中间用长段落撑过上限。核对实际 Judge 请求不超预算、没有残片，开头段和带日期的结尾段仍在，入库原文不变。附件正文走出站凭据审查。
**测试**　`test_judge_wire_redacts_contacts_before_budget_fitting`、`test_full_decisions_request_sanitizes_custom_fields_and_redacts_text`、`test_gate_blocks_leaks_and_preserves_legitimate_group_egress`。

### PF-18 配置改回原值仍显示出错，或在途消息中途换规则

**现象与原因**　坏 YAML 改回去后控制台仍显示失败，新阈值也曾影响正在处理的旧批次。内容相同与从故障恢复是两个独立状态。
**边界**　测必选文件缺失、半写 YAML、坏→原值、坏→新值、相同内容重复加载、在途批和新批。失败保留旧快照，恢复原值清故障且保留版本，恢复到新值只升一次。
**测试**　`test_bad_reload_recovers_without_advancing_version_twice`、`test_watch_accepts_valid_rejects_invalid`、`test_running_threshold_reload_applies_to_next_batch`。

### PF-19 端口被无关进程占用，检查误报服务就绪

**现象与原因**　TCP 能连，业务接口却返回 404 或错误协议。只看端口连通性会把其他监听进程当成目标服务。
**边界**　让无关进程先占端口，核对就绪检查识别目标协议和服务身份。覆盖下游就绪滞后、在途任务排空、新任务打断排空窗口和排空超时，超时保留在途工作。
**测试**　`test_stack_lifecycle_with_a_real_simulated_message`。**待补测试**　`test_startup_identity_drain_and_cutover_order`。

## 架构边界棘轮

`uv run pytest tests/test_architecture_boundaries.py tests/test_pitfalls_adversarial.py` 是本手册首批对抗矩阵和架构门禁的验证入口。

架构守门扫描 `hypo_agent/` 和 `adapters/` 的生产 Python 静态导入，函数内和条件分支中的导入也计入。现有违规按源文件和目标模块冻结。新增越层导入或新增处于包级循环中的导入都会失败。

修复存量违规后，运行 `python3 tests/test_architecture_boundaries.py --update-baseline`，也可执行 `HYPO_UPDATE_ARCHITECTURE_BASELINE=1 uv run pytest tests/test_architecture_boundaries.py`。两种方式都只从基线移除已解决项。
