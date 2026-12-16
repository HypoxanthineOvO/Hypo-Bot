# 助手控制台（H2）

给你本人长期用的页面，六个视图：

- **架构**（首页）：活的架构图。每一块写名称、一句说明、类型、核心还是可插拔、做到哪了、未解决的问题、近 24 小时处理和失败；上方是会话底座、判断器和各渠道的情况，下方是系统记录。点一块就看它的记录。
- **日志**：每一批消息走到了哪儿（收发室 → 总机 → 主任／部门 → 出口 → 发出），以及逐步的实际数据，点开看判断的全部选项和概率、出口逐类别的检查、能力的参数和返回。
- **请示**：待答复的请示，可直接答复；改判断方式和人设的请示并排显示改动前后。
- **晚间汇总**：今晚要发给你的汇总预览。
- **没回就催**：查看哪些回复已到期、提醒是否送达，以及本人何时回复。演习模式记录提醒而不发出。
- **群知识**：从标了 knowledge_capture 的群里按规则整理出的服务器型号、故障、售后进展、联系人和项目进度、待办，全部未确认；你确认或驳回只改这里的状态，不发任何消息。

另有“对主任说”和“扮成别人发消息”两个入口。

## 安装

需要 Node.js 20 以上和 pnpm。在仓库根目录执行：

```bash
pnpm --dir console_web install
```

## 启动

在仓库根目录的两个终端内分别启动演示核心和模拟渠道。

```bash
uv run python -m hypo_agent --data-dir data-demo
uv run python -m adapters.sim --data-dir data-demo/sim
```

再启动控制台。

```bash
pnpm --dir console_web dev
```

打开 http://127.0.0.1:18422/ 。

页面服务默认只让本机打开。要让内网里的其他设备也能打开，用：

```bash
CONSOLE_WEB_HOST=0.0.0.0 pnpm --dir console_web dev
```

这样内网里任何能连到这台机器的人都能打开页面，并能用“发消息”和答复请示；页面本身不要求登录。

页面服务把 `/api/core/*` 转给核心，把 `/api/sim/<渠道>/*` 转给模拟渠道的对应前缀，并在转发时加上令牌；浏览器端代码里没有令牌。地址和令牌默认从仓库的 `config/runtime.yaml`（`host`、`port`、`console_token`）和 `config/channels.yaml`（各渠道 `endpoint`、`token`）读取，也可以用环境变量覆盖：

| 变量 | 作用 | 默认 |
|---|---|---|
| `CONSOLE_WEB_HOST` / `CONSOLE_WEB_PORT` | 页面服务监听地址 | `127.0.0.1` / `18422` |
| `HYPO_CONFIG_DIR` | 读取演示配置的目录 | `../config` |
| `HYPO_CORE_URL` | 核心地址 | 由 `runtime.yaml` 得出 |
| `HYPO_CONSOLE_TOKEN` | 控制台令牌 | `runtime.yaml` 的 `console_token` |
| `HYPO_SIM_URL` | 模拟渠道地址，替换各渠道 `endpoint` 的主机和端口 | 用 `channels.yaml` 原值 |
| `HYPO_TOKEN_<渠道 id 大写>` | 某个渠道的令牌，如 `HYPO_TOKEN_SIM_QQ` | `channels.yaml` 的 `token` |

## 构建

```bash
pnpm --dir console_web build      # 产物在 console_web/dist/
pnpm --dir console_web preview    # 在 18422 上带同样的代理运行构建产物
```

静态产物放到别的服务器上时，同样只转发页面用到的接口并加令牌：核心的 `GET /v1/console/{traces, traces/<批次>, stream, overview, facets, asks, digest, followups, knowledge}` 与 `POST /v1/console/{say, asks/<请示>/answer, knowledge/<条目>/{confirm,reject}}`，模拟渠道的 `GET /v1/simulate/presets` 与 `POST /v1/simulate`，以及 `GET /api/sim-channels`。页面服务自带的代理就是这样做的，其余 `/api` 请求一律返回 404。

## 准备演示数据

```bash
bash console_web/scripts/prepare-data.sh              # 在仓库根目录运行
```

脚本按默认顺序跑完七个场景（数据放在 `/tmp/hypo-web-data`），然后启动核心（18420）和模拟渠道（18421），并补出几种进行中的状态：等你答复的请示、留到晚间的想法、判断器停摆时等待判断的提问，以及一条配置写错的系统记录。核心用的是 `/tmp/hypo-web-live` 下的现场配置，打开了测试钩子，`seed_dir` 指向从 [fixtures/seed-demo](<../fixtures/seed-demo/>) 复制的演示资料。

脚本结束时**判断器处于不可用状态**：页面顶部会提示“判断器暂时不可用”，最后那条提问停在“等待判断”。这是为了能看到这一状态，不是系统出错。看完后恢复：

```bash
bash console_web/scripts/prepare-data.sh judge-up     # 恢复判断器，那条提问会补判并继续处理
bash console_web/scripts/prepare-data.sh --judge-up   # 或者准备数据时直接在结束时恢复
```

## 自查截图

```bash
pnpm --dir console_web exec playwright install chromium   # 首次
cd console_web && node scripts/review.mjs
```

[截图脚本](scripts/review.mjs)逐个页面状态在 1440、1280、1024 三种宽度截图，存到 `review/自查/<宽度>/`。第一个宽度会真的发一条“对主任说”和一条模拟消息，设 `SEND=0` 可跳过；设 `ANSWER=1` 会在页面上答复一条待答复的请示，并截下答复后的请示列表和关联批次。

## 实时更新的恢复

页面开着时如果核心换了数据（例如重新运行 `prepare-data.sh`）或重启，页面会先带着上次读到的位置重连；核心不认识这个位置时，页面改为从头连接，并把列表、请示、汇总、运行情况重新取一遍，不需要手动刷新。核心确实连不上时，顶部显示“实时更新已断开，正在重连”和“立即重连”。实时流空闲 45 秒会自动换一条连接，用来发现已经换掉的核心。

两种情况的检查脚本（仓库根目录运行，需要页面服务在 18422 运行）：`node console_web/scripts/check-reset.mjs`（重新生成数据后页面自己恢复）和 `node console_web/scripts/check-down.mjs`（停掉核心后出现断开提示，核心回来后提示消失）。
