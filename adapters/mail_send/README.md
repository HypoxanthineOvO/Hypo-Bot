# 主人专用 SMTP 发信

发信由[本机能力服务](../readonly_real/README.md)调用，不需要启动另一个 SMTP 守护进程。同步邮箱不会自动开通发信。`mail_send.accounts` 默认为空。

1. 在[服务配置](../readonly_real/mail.example.yaml)中用实际账号列表替换空列表。每项使用唯一 `id`，填写主机、端口、`ssl` 或 `starttls`。将 `alias` 指向 PassBridge 中包含 `username` 和 `password` 的条目。仅在服务商允许时指定 `from_address`，否则用登录名。按需单独设置 HTTP CONNECT 代理 `proxy`。
2. 以下命令仅检查连接和 TLS，追加 `--auth` 会使用凭据验证登录，两者均不发信。将 work 换成实际账号 ID。

```bash
uv run python -m adapters.mail_send --config "$profile/mail.yaml" --verify work
```

3. 按[能力示例](../../docs/mail.capabilities.example.yaml)登记 `mail.send`，保留 `effect: write` 和 `gate: ask`。只有主任可按本人私聊指示调用。先用 `dry_run: true` 预览，核对收件人、抄送、主题、正文和附件，再决定是否授权真实发送。结果不明时先查原调用记录，避免重复发送。

显式 `account` 优先，其次是 `reply_to_mail_id` 对应的原邮件账号。仍未确定时，只有一个配置账号就自动选用，多个账号会提示显式指定。回复需要能从归档或邮件服务读到原信。

附件必须来自允许访问的文件。每项只填 `file_id` 或本机绝对路径 `local_path`，Core 校验权限后暂存并计算摘要。将服务的 `mail_files_dir` 指向 Core 数据目录下的 `files`。先预览并核对整封邮件的 20 MiB 限制。
