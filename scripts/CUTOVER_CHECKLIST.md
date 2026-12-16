# 原地切换核对清单（Legacy → Hypo-Bot）

本清单用于将旧版部署平滑迁移至独立配置包架构的 `Hypo-Bot`。`scripts/cutover_from_legacy.py` 默认处于只读演习（dry-run）模式，仅在显式传入 `--execute` 时执行备份与迁移。

---

## 第一步：演习检查与拟真评测（旧服务继续运行）

1. 初始化目标配置包并填入你的配置文件与提示词：
   ```bash
   uv run hypo-bot init --profile ~/hypo-bot-prod --template grad-student
   # 编辑 ~/hypo-bot-prod/hypo-bot.yaml 与 ~/hypo-bot-prod/prompts/
   ```
2. 执行只读演习检查（不加 `--execute` 不会改动任何文件）：
   ```bash
   python3 scripts/cutover_from_legacy.py \
     --legacy-data-dir /path/to/legacy/data \
     --target-profile ~/hypo-bot-prod
   ```
3. 先用模板运行模拟回归（需要真实判定器或运行时的场景会跳过），打开 `review.md` 人工抽检回复体感：
   ```bash
   uv run hypo-bot eval run --backend fake --profile ~/hypo-bot-prod --tags chat,sticker,gate --out /tmp/l2-pre-cutover
   ```

4. 真实评测需配置 Pi、非 fake 判定器和模型凭据。改用 `--backend real`（默认值）及新的输出目录，确认模型可接收评测内容并核对费用。
5. 记录 Telegram、邮件适配器、Hypo-Mail、邮件与日程等巡检、systemd 定时器和自动恢复脚本的启停方式。逐个核对数据目录、端口、套接字和 Core 地址，切换前暂停可能重复投递、写库或拉起旧服务的实例。

---

## 第二步：停服 → 一致性迁移 → 启动新版

1. 停止旧版服务（例如 `systemctl --user stop <your-legacy-target>`）。
2. 执行一致性 SQLite 备份与数据迁移（会自动生成带时间戳的备份目录）：
   ```bash
   python3 scripts/cutover_from_legacy.py \
     --legacy-data-dir /path/to/legacy/data \
     --target-profile ~/hypo-bot-prod \
     --execute
   ```
3. 启动前体检并拉起新版 `Hypo-Bot`：
   ```bash
   uv run hypo-bot doctor --profile ~/hypo-bot-prod
   uv run hypo-bot up --profile ~/hypo-bot-prod
   uv run hypo-bot status --profile ~/hypo-bot-prod
   ```

4. 先验证模拟消息与归档，再逐项恢复独立服务并核对日志，避免同一账号被重复轮询。

---

## 第三步：回滚

先暂停新版独立服务，保留切换后新增的数据和发送记录。旧库不包含这些变更，恢复前核对差异，避免重复发送。

```bash
uv run hypo-bot down --profile ~/hypo-bot-prod
# 然后重新启动旧版服务
```
