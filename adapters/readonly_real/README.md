# 邮件归档与本机能力服务

已有 SQLite 归档可以直接查询，无需启动适配器。默认库为 `~/.local/share/hypo-agent/mail_archive.db`，可用 `HYPO_MAIL_ARCHIVE_DB` 或全局选项 `--archive-db` 改路径。

```bash
uv run python -m hypo_agent.ops_notify.mail_cli search "会议" --days 14
uv run python -m hypo_agent.ops_notify.mail_cli read "<搜索结果中的邮件 ID>"
```

需要同步时，将 Hypo-Mail 配置好账号后放入 PATH，或设置 `HYPO_MAIL_CLI`。用 `accounts` 核对账号，`sync` 同步，`search --live` 先同步再查。设置 `HYPO_MAIL_ORIGIN` 后，`accounts`、`sync` 和 `search --live` 优先连接本机 HTTP 服务，普通查询和读取仍使用本机归档。缺少同步插件时检查 `available`，已有归档仍可查询。独立的 `mail_watch` 只在显式配置时使用代理。

## 让助手查询

复制[服务配置](mail.example.yaml)为外部配置包的 `mail.yaml`，核对归档路径。在仓库根目录运行，`profile` 使用绝对路径。

```bash
install -d -m 700 "$profile/data/mail-service"
uv run python -m adapters.readonly_real --config "$profile/mail.yaml" \
  --socket "$profile/data/mail-service/service.sock" --state-dir "$profile/data/mail-service"
```

把[能力示例](../../docs/mail.capabilities.example.yaml)中需要的条目追加到 `hypo-bot.yaml` 的 `capabilities.capabilities`，替换套接字绝对路径，保留首项定义的共享锚点。服务只在同用户私有 Unix 套接字上接收调用，状态目录保存调用记录。此进程需单独管理，名称中的 readonly 不限制已启用的写操作。

- 本机归档只需 `mail.search` 和 `mail.read`。先搜索已知主题，再用返回的 ID 读取。
- 启用 `mail_origin` 后查询改走 Hypo-Mail HTTP，可再登记账号、同步、附件列表和下载。实时搜索也需要此服务。核对附件缓存与 Core 的 files 目录，下载时只给文件名或部件编号之一。
- 默认没有 SMTP 账号。只有明确需要[主人专用发信](../mail_send/README.md)时才配置账号并登记 `mail.send`。不要把套接字共享给其他用户。
