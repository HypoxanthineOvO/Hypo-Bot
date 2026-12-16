# 给 AI 的配置采访指南（1 / 2 / 3 / 4 菜单式引导）

把这份指南直接交给你使用的 Claude Code、Codex 或 Antigravity。AI 会按下面的 4 组结构化问题逐项和你确认，帮你建立独立的外部配置包并完成接入。

> **给 AI 的执行原则**：
> - 不要省略问题，按 **1 / 2 / 3 / 4** 分组逐项给用户清晰选项（**现在就配 / 按默认打开 / 先默认关闭**），让用户自己拍板。
> - 账号登录、群内发言许可、模型选择和对外发送必须由用户本人确认。
> - 告诉用户：**现在选「先默认关闭」或「按默认」完全没关系**——后续任何时候，只要直接对 AI 说“帮我把 XX 群的表情包打开 / 改一下对导师的回复风格 / 给某某加个提醒”，AI 都可以直接改配置包里的对应文件。

---

## 第 1 组：身份模板与基础风格

先按 [README](../README.md) 确认依赖已安装、控制台已构建，然后问用户选择哪套起步模板并初始化仓库外的配置包：

- `grad-student`：导师、组会、课题和课业
- `undergrad`：课程、作业、社团和同学协作
- `office-worker`：项目、客户和日报

```bash
profile="$HOME/.config/hypo-bot/personal"
uv run hypo-bot init --profile "$profile" --template grad-student
```

已有配置包直接沿用，避免用 `init --force` 覆盖个人资料。**建议先走完下面 4 组采访、写好 `seed/` 资料，再首次运行 `hypo-bot up --profile "$profile"`**（如果想提前验证真模型，先用 `demo` 目录；若 `personal` 已经启动过，后续修改需走文末的[增量建档](#已有数据库时增量建档)）。

**以 `$profile/hypo-bot.yaml` 为唯一主配置**，模型、时区和令牌都在其中的 `runtime` 段设置，旁边单独的 `runtime.yaml` 会被忽略。真实模型按 [真实模型配置](../docs/SETUP_REAL_MODEL.md) 操作。新包会自动生成本机控制台令牌，不要把它复制进对话或日志。

向用户依次确认以下 3 项：
1. **你的身份与称呼**：希望助手怎么称呼你？平时有哪些主要身份、最常需要跟进哪些事？
2. **助手的名字与说话风格**：助手叫什么？平时回复希望偏简短还是偏详细？什么情况下需要主动提醒你？
3. **模型与时区**：先用 fake 模拟，还是准备接入哪个模型提供商（在启动环境中配置对应环境变量，配置文件里只写 `"${ENV_VAR}"` 引用，绝不写明文密钥）？确认 `runtime.timezone`（默认 `Asia/Shanghai`）。

写入位置：
- 称呼与身份 → `prompts/identity.md`
- 回复风格 → `prompts/style.md`
- 隐私与行为边界 → `prompts/boundaries.md`
- 时区、提醒档位与基础运行参数 → `hypo-bot.yaml`

主配置里的提示词、初始资料和适配器配置文件路径以配置包根目录为基准。用 `"${ENV_VAR}"` 引用必需环境变量，用 `"${ENV_VAR:-default}"` 提供缺省值。

---

## 第 2 组：工作流、邮件与可选聊天渠道

1. 哪些事只要提醒，哪些交给 [Worker 或 ACP](../docs/WORKFLOWS.md)？确认时区、提醒时间、重复周期、执行范围和允许访问的目录。默认可留在控制台，巡检可只归档到 Core。
2. 邮件先跳过、只查[本机归档](../adapters/readonly_real/README.md)，还是接入 Hypo-Mail 同步？另问是否启用[主人专用 SMTP](../adapters/mail_send/README.md)，默认无账号。确认账号别名和代理需求，不索要密码。
3. 即时通信渠道可全部跳过，保留 Sim 即可。跳过时不扫描名录，直接确认职责节点，再进入第 3 组。

可选渠道（可多选）：
1. **微信**：克隆 [Hypo-WeChat](https://github.com/HypoxanthineOvO/Hypo-WeChat) 并按其说明安装登录，再参考 [微信接入说明](../adapters/wechat/README.md)。建议本人大号保持只读，另用助手小号测试发言。
2. **QQ（本地只读）**：克隆 [Hypo-QQ](https://github.com/HypoxanthineOvO/Hypo-QQ) 并按其说明安装登录，再参考 [QQ 只读接入说明](../adapters/qq/README.md) 读取本人号名录与消息。
3. **QQ 官方机器人**：参考 [QQ 官方机器人接入说明](../adapters/qqbot/README.md) 申请应用并配置群白名单（机器人使用独立 OpenID，按实际收到的事件核对）。
4. **[Telegram](../adapters/telegram/README.md)**：双向，独立启动，按聊天 ID 设置白名单，不加入 `adapters`。

前三种渠道将对应适配器示例复制到配置包（`wechat.yaml`、`qq.yaml` 或 `qqbot.yaml`），在 `hypo-bot.yaml` 的 `channels.channels` 和 `adapters` 中启用并保持 `channel_id` 一致。常见两种微信单号接法如下（均保留原有 Sim，合入已有配置即可；漏登记会报「适配器绑定了未登记的渠道」）：

- **Mac 单机挂微信助手号（推荐）**：`wechat.yaml` 里只保留 `channel_id: wechat`（指向 `Hypo-WeChat` 里的助手账号名如 `wechat`），删除 `wechat_owner`；`hypo-bot.yaml` 登记如下（`self_account` 填**助手号自己的 wxid**）：

```yaml
channels:
  channels:
    - id: wechat
      kind: real
      endpoint: http://127.0.0.1:18423/wechat
      token: "${HYPO_WECHAT_CHANNEL_TOKEN}"
      seen_from: assistant
      self_account: wxid_assistant_example
adapters:
  wechat:
    enabled: true
    port: 18423
    config_file: wechat.yaml
```

- **单本人只读号 / 双号**：只挂本人号时改为 `id: wechat_owner`、`seen_from: owner`、`self_account: <本人 wxid>`，并在 `wechat.yaml` 中清空 `assistant_accounts`；双号时从 [channels.example.yaml](../adapters/wechat/channels.example.yaml) 同时登记 `wechat_owner` 和 `wechat`。

### 首次绑定主人账号

在首次启动前，找到 `$profile/seed/persons.yaml` 中唯一的 `is_owner: true` 记录。保留原 ID、控制台和 Sim 账号，核对本人稳定的发送者 ID 后，向 `accounts` 追加真实渠道：

```yaml
accounts:
  - {channel_id: console, account: console-owner}
  - {channel_id: sim_wechat, account: owner-demo}
  # 单助手号：填助手号看到的「你本人大号的 wxid」（切勿填助手号自己的 wxid！）
  - {channel_id: wechat, account: wxid_owner_example}
  # 若同时接了本人只读号，再加一条：
  # - {channel_id: wechat_owner, account: wxid_owner_example}
```

注意区分三层 ID：`wechat.yaml` 里的 `channels[].account` 是 `Hypo-WeChat` 的服务账号名（如 `wechat`），`hypo-bot.yaml` 里的 `self_account` 是该渠道自身的 wxid，而 `persons.yaml` 主人记录里的 `account` 永远是**你本人**的 wxid。不能用昵称认人，也不能把同一渠道账号绑给多人。已有数据库请按文末流程更新。

`channels.channels[].token` 用于 Core 与适配器之间的通信。在启动环境中准备对应变量。上游只读令牌使用适配器文件里的 `token_file`，相对路径从配置包根目录起算。发送权限另行确认。**先完成选群，再启动适配器**，演习模式仍会读取消息。

### 扫描和选择会话

仅在用户选中微信或个人 QQ 且同意扫描时运行脚本，把本机已登录账号的群聊和联系人导出成带编号（`G01`、`P01`…）的采访清单：

```bash
# 仅微信。仅个人 QQ 时改用 --qq，两者都选才同时传 --wechat --qq。
uv run python onboarding/scan_channels.py --profile "$profile" --wechat --out-dir "$profile/interview"
```

带 `--profile` 时，省略渠道参数会扫描配置包启用的微信和个人 QQ 绑定。脚本沿用适配器的地址、服务账号和只读令牌。可用 `--wechat-url`、`--wechat-account`、`--wechat-token-file` 逐项覆盖，QQ 使用对应的 `--qq-*` 参数。每次扫描使用新输出目录。不带配置包和渠道参数时会尝试两个上游。仅选 QQ Bot 或 Telegram 时跳过扫描。

清单保存在 `$profile/interview/contacts-and-groups.md`（若服务可提供头像则同时保存到 `avatars/`，没有头像时按账号 ID 与名称核对即可）。

随后按编号分批向用户确认：
- **群聊**：这个群用于什么？你在群里是什么角色？哪些话题需要跟进？助手在群里的发言权限选哪档（`silent` 静默 / `unverified` 待核对 / `authorized` 已授权）？
- **联系人**：和对方的关系、账号归属以及提醒档位（研究生模板提供 `teacher`、`lenient_teacher`、`normal`；上班族模板提供 `boss`、`client`、`colleague`、`normal`）。
- **职责节点**：哪些工作需要单独设节点、节点负责哪些群、哪些事项由唯一主任（`kind: director`）统一协调？

**按每个服务账号收窄采集范围。** 在 `wechat.yaml` 或 `qq.yaml` 对应的 `channels[]` 绑定写入 `include_places`。微信例如 `include_places: ["demo-team@chatroom"]`，QQ 例如 `include_places: ["group:123456"]`。使用原始会话 ID，不加渠道前缀或采访编号，私聊也要核对会话 ID。**留空、缺省或写成 `[]` 都表示采集全部会话**（仍受排除列表限制）。若一个都不选，禁用该适配器或移除相应绑定。采集范围、群发言权限和发送白名单要分别确认。

将确认结果写入：

| 文件 | 登记内容 |
| --- | --- |
| `seed/persons.yaml` | 每人一条，记录 `accounts[].channel_id`、`accounts[].account`、`profile.relationship`、`profile.followup_tier`；保留一位 `is_owner: true`。 |
| `seed/rules_places.yaml` | 用 `place_key: "<channel_id>:<会话 ID>"` 登记群聊（QQ 群保留 `group:<群号>` 前缀），填 `title`、`kind: group`、`profile.purpose`、`speak_policy`。 |
| `seed/nodes.yaml` | 填 `id`、`name`、`kind`、`scope` 和 `places`（引用已登记的 `place_key` 或 `console:owner`），其他节点用 `parent_id` 关联主任。 |

---

## 第 3 组：互动与个性模块选配（逐项让用户选）

未接入群聊时可保留模板默认值。逐项列出下面 4 个模块，让用户对每一项选择：**「现在就配 / 按默认打开 / 先默认关闭」**。

1. **表情包（`stickers`）**：
   - 说明：正文会先即时发出，表情在后台异步补发，不拖慢回复速度；老师与正式场合会自动克制。
   - 若用户选择**现在就配**：请用户提供本地表情包目录（或由 AI 帮他整理标注），在主配置启用 `features.stickers: true`，并在独立的 `stickers.yaml` 中填写相对数据目录的 `catalog_path`。
2. **主动插话（`chime_in`）**：
   - 说明：分两层开关。全局开关 `features.chime_in` 默认开启（`true`）；单个群在 `seed/rules_places.yaml` 里的 `chime_in` 默认关闭（`false`），只有设为 `true` 且发言权限为 `authorized` 的群才会插话（双号时配在助手侧 `wechat:...` 群卡上）。
   - 询问哪些群允许开启主动插话，把这些群的 `chime_in` 设为 `true`；整体不想要时把 `features.chime_in` 设为 `false`。
3. **群友生图额度提醒（`peer_quota`）**：
   - 说明：群友快用完或已经用完当天的生图次数时，助手会顺口提醒。
   - 询问是否保留提醒。
4. **轻量情绪 Demo（`emotion_demo`）**：
   - 说明：默认关闭（`enabled: false`）。开启后严格避开老师和正式联系人，只在指定的熟人/同学群且联系人已确认时生效，可自定义口头禅或接梗/反呛风格。
   - 询问是否保持关闭，或选几个熟人群试试并定制风格。

---

## 第 4 组：隐私边界、试运行开关与启动验收

最后和用户确认安全边界：
1. **隐私红线**：哪些资料或会话只供本人查看、绝不对第三方泄露？写入 `prompts/boundaries.md`。
2. **试运行开关**：首次接入真实渠道可先设 `gate.dry_run: true`（模拟受控外发，读取和独立脚本仍可能联网），确认判断准确后关掉；各群能否发言由 `speak_policy` 逐群放开。对外内容里的私钥、密码等硬凭据始终拦下，可分享的 Key 会先请本人授权。
3. **后续随时调教提示**：提醒用户以后想加新群、开关表情包、改语气或调提醒档位，直接告诉 AI 即可，不需要手改全部配置；若资料库已经初始化，后续修改按[增量建档](#已有数据库时增量建档)操作。

配置完毕后执行体检与启动：

```bash
uv run hypo-bot doctor --profile "$profile"
uv run hypo-bot up --profile "$profile"
uv run hypo-bot status --profile "$profile"
```

启动后打开本机控制台（默认 `http://127.0.0.1:18420/`），确认渠道在线、消息正常流入流水账、未授权群按预期保持静默。

逐项核对用户选中的功能，未接入的服务无需启动。

- 在 Sim 发送一条虚构消息，检查日志。未接真实渠道时确认没有不可用的微信或 QQ 工具。
- 在真实模型环境核对一条测试提醒的时间和目标，确认 Worker 权限。独立巡检先预览，无 Telegram 时核对 Core 归档即可。
- 用已知主题搜索归档，核对邮件 ID。启用 SMTP 时只做连接验证和草稿预览，不向收件人发测试信。
- 分别核对已启用的适配器和独立 Telegram 进程。保留演习模式，复核白名单、通知目标和凭据文件权限后再请用户决定是否开放外发。

## 已有数据库时增量建档

首次初始化后，**重启不会重新导入 seed**。修改联系人、群规则或节点后先比较，再由本人确认写入。以下命令沿用前面的 `profile`。如果启动时指定了 `--data-dir`，把 `data` 换成完全相同的目录。在线操作要求 CLI 和 Core 使用相同的非空 `runtime.console_token`。旧包留空时，先设置独立随机令牌并让 Core 加载。鉴权失败时不会绕过运行中的 Core 直接写库。

### 增加资料或绑定账号

```bash
data="$profile/data"
uv run python -m hypo_agent.seed diff --config-dir "$profile" --data-dir "$data" --seed-dir "$profile/seed"
```

核对新增和冲突。普通 `apply` 导入新增条目，保留冲突的现有记录，不删除库中条目。确认后执行并复核。

```bash
uv run python -m hypo_agent.seed apply --config-dir "$profile" --data-dir "$data" --seed-dir "$profile/seed"
uv run python -m hypo_agent.seed diff --config-dir "$profile" --data-dir "$data" --seed-dir "$profile/seed"
```

已有主人新增账号属于整条记录的冲突。先用下方第一条命令导出到新的空目录，比对库内本人记录，合并现有账号和其他字段。本人明确确认后才用第二条命令覆盖指定记录，模板之外请替换实际 ID。该命令也会导入其余新增条目。

```bash
uv run python -m hypo_agent.seed export --config-dir "$profile" --data-dir "$data" "$profile/before-owner-update"
uv run python -m hypo_agent.seed apply --config-dir "$profile" --data-dir "$data" --seed-dir "$profile/seed" --take-file persons:p_demo_owner
uv run python -m hypo_agent.seed diff --config-dir "$profile" --data-dir "$data" --seed-dir "$profile/seed"
```

**新增主人账号还需本人核验。** 只有空库首装才直接信任初始账号。已有数据库中新增的主人账号会进入 `pending_accounts`，即使用了 `--take-file` 也不会自动取得权限。本人核对渠道和实际发送者 ID 后，通过已鉴权的本机控制台接口 `POST /v1/console/persons/{person_id}/accounts/verify` 提交 `channel_id` 和 `account`。不要在文件中手填 `confirmed_ref`。重新导出到另一空目录，确认该账号已从 `pending_accounts` 转入 `accounts`。

### 只覆盖已确认的采访字段

在独立目录 `$profile/interview-update/` 创建 `overrides.yaml`。不要放进 `seed/`，普通导入会把该目录下所有 YAML 当作列表资料读取。使用库中已有的人员 ID 或完整会话键，去掉不适用的条目。例如只更新关系和群用途。

```yaml
persons:
  p_demo_peer:
    profile: {relationship: 项目同事, followup_tier: normal}
places:
  "sim_wechat:demo-group":
    profile: {purpose: 项目进度沟通}
```

先看第一条命令的差异，逐项确认后再执行第二条。覆盖会保存旧版本。第三条复核该批字段应显示新增和冲突都是 0 条，其他「仅库里有」的记录会保留，再到控制台核对主人识别、群规则与提醒档位。将确认后的字段同步回个人 seed，避免今后普通比较重复提示冲突。

```bash
uv run python -m hypo_agent.seed diff --config-dir "$profile" --data-dir "$data" --seed-dir "$profile/interview-update" --interview-overrides
uv run python -m hypo_agent.seed apply --config-dir "$profile" --data-dir "$data" --seed-dir "$profile/interview-update" --interview-overrides
uv run python -m hypo_agent.seed diff --config-dir "$profile" --data-dir "$data" --seed-dir "$profile/interview-update" --interview-overrides
```
