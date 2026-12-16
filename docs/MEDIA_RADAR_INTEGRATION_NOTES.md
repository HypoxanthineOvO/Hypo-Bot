# 将 Hypo-Media-Radar 接入 Hypo-Bot

将[示例](media-radar.capabilities.example.yaml)的列表追加到外部 `hypo-bot.yaml` 的 `capabilities.capabilities`。分文件部署使用 `capabilities.yaml` 的 `capabilities`。核对服务地址、媒体路径和外部模型的数据范围，启动器不会安装或拉起此服务。

安装并配置外部服务后，可以在配置包中选配这五项能力。五项能力共用本机 HTTP 传输。视频分析生成供片段精查使用的 `analysis_id`。公众号阅读返回单篇文章，群聊文案能力只生成文案和配图信息。

`radar.event.dedup` 默认将新事件和进展登记到 Media-Radar 的本地 SQLite 索引。传入 `record_if_unique: false` 只计算去重结果。五项能力都自动放行。去重登记保留 `effect: write`，部署方按其能力策略启用 `gate: free`，示例地址为 `http://127.0.0.1:18890`。若全局、渠道或会话启用了演习模式，去重调用会返回 `{"dry_run": true}`，并跳过后端调用。

## 为公众号阅读建立独立 Chrome profile

在装有 WebBridge 扩展的图形环境启动专用 Chrome。首次使用空目录作为 `--user-data-dir`，仅在这个 profile 安装并启用 WebBridge 扩展。保持 Chrome 同步、微信和公众号后台均未登录。

```bash
radar_chrome="${XDG_DATA_HOME:-$HOME/.local/share}/hypo-media-radar/chrome"
install -d -m 700 "$radar_chrome"
google-chrome --user-data-dir="$radar_chrome" about:blank
```

在该实例打开 `chrome://version`，确认 Profile Path 位于 `$radar_chrome` 下。核对桥接服务的扩展只连接这个 Chrome 实例。WebBridge session 只区分标签页，浏览器 profile 由 Chrome 实例决定。在专用端点用 `list_tabs` 检查响应。若回包带 `profileDir` 或 `userDataDir`，与专用实例的路径核对。空标签列表只能说明该 session 当前没有标签，仍需在部署端核对 Chrome 进程和扩展连接。

```bash
curl --noproxy '*' -fsS http://127.0.0.1:10086/command \
  -H 'Content-Type: application/json' \
  -d '{"action":"list_tabs","args":{},"session":"hypo-mediaradar-wxread_check"}'
```

CLI 启动的 Media-Radar 固定使用默认匿名模式，连接 `http://127.0.0.1:10086`。若日常浏览器已占用该端点，使用单独的回环 WebBridge 端点，并在部署方的 Python 启动配置中把 `MediaRadarConfig.wechat.webbridge_endpoint` 指向专用端点，通过 `MediaRadarEngine(config)` 和 `hypo_media_radar.service.http_app.create_app(engine)` 建立应用。有独立 profile 目录但希望由服务校验目录时，可将 `wechat.profile_slot.mode` 设为 `assistant_isolated`，并填写绝对路径 `wechat.profile_slot.profile_dir`。仅当桥接方缺少路径元数据且部署方已核实其独占该浏览器时，才设置 `wechat.verified_isolated_bridge=true`。

核实浏览器隔离后再登记 `wechat.article.read`。匿名模式检测到微信登录态，或阅读遇到验证码、风控跳转时，读取返回 `needs_human` 并进入持久冷却。排查后用 `hypo-media-radar wechat reset-cooldown --state-dir "$radar_state" --confirm` 恢复。

## 启动本地服务

下面的 CLI 示例假设默认 WebBridge 端点已经指向专用浏览器。在服务主机准备独立的状态目录和媒体目录。

```bash
radar_state="${XDG_STATE_HOME:-$HOME/.local/state}/hypo-media-radar"
radar_media="$HOME/media-radar-input"
install -d -m 700 "$radar_state" "$radar_media"
hypo-media-radar serve --host 127.0.0.1 --port 18890 \
  --state-dir "$radar_state" --allow-local-root "$radar_media"
```

共享主机上可改用同用户私有 Unix socket。将启动命令中的 `--host 127.0.0.1 --port 18890` 换成 `--unix-socket "/run/user/$(id -u)/hypo-media-radar/service.sock"`。在 [能力配置](media-radar.capabilities.example.yaml) 的 `&media_radar_transport` 块填写同一绝对路径作为 `unix_socket`，保留 `endpoint`。套接字的父目录权限为 `0700`，服务创建的套接字权限为 `0600`。

## 在外部配置包中启用

1. 在待部署的 `/path/to/profile` 配置副本中确认布局。若有 `hypo-bot.yaml`，把仓库 [能力配置](media-radar.capabilities.example.yaml) 中从 `media.video.analyze` 到 `radar.share.present` 的五个列表项合入 `capabilities.capabilities`。旧版单文件 `hypo-agent.yaml` 采用相同位置。
2. 若生产使用拆分文件，把相同列表项合入 `capabilities.yaml` 顶层的 `capabilities` 列表。保留生产已有能力，按 ID 更新已有同名条目，并让传输锚点及其引用位于同一 YAML 文档。仓库示例中的 fixture 条目用于演示，生产 `live` 档位使用真实传输。
3. 使用含本次改动的 Hypo-Bot，在部署所用环境中校验配置副本。将下方参数换成副本目录，命令通过时才应用到线上配置。

```bash
python - /path/to/staged-config <<'PY'
import sys
from hypo_agent.config.capability_profile import check_capabilities
from hypo_agent.config.loader import load

snapshot = load(sys.argv[1])
problems = check_capabilities(snapshot, profile="live")
if problems:
    raise SystemExit("\n".join(problems))
print("live 配置校验通过")
PY
```

## 验证调用和状态查询

`/health` 应列出五项能力，`POST /call` 应返回 `rendered_message`，按同一调用编号查询应返回 `state: ok` 和相同结果。使用 Unix socket 时，给下列 `curl` 命令加 `--unix-socket "/run/user/$(id -u)/hypo-media-radar/service.sock"`，保留 URL。

```bash
radar_url=http://127.0.0.1:18890
radar_cap_id="radar-smoke-$(date +%s)-$$"
curl --noproxy '*' -fsS "$radar_url/health"
curl --noproxy '*' -fsS "$radar_url/call" -H 'Content-Type: application/json' \
  -d "{\"capability_id\":\"radar.share.present\",\"cap_id\":\"$radar_cap_id\",\"args\":{\"item\":{\"title\":\"雷达联调样例\"}}}"
curl --noproxy '*' -fsS "$radar_url/calls/$radar_cap_id"
```

在 Hypo-Agent 中用 `capability.list` 核对五个 ID，再用 `capability.call` 验证端到端链路。

- 用短视频调用 `media.video.analyze`，取返回的 `analysis_id` 和视频内的起止秒数调用 `media.video.inspect`，检查字幕片段和关键帧索引。
- 在演习模式未启用的联调会话中调用 `radar.event.dedup`，传入测试条目和 `record_if_unique: false`，确认直接返回去重结果。要验证默认登记行为，在独立联调状态目录用一个新条目省略该参数调用，再用新调用编号重复提交同一条目，确认得到 `duplicate`。
- 在核实隔离的 Chrome 上用一条公开转发文章验证 `wechat.article.read`。用 `radar.share.present` 检查文案和配图返回值。

能力 HTTP 传输超时时，可用原调用编号查询 `GET /calls/{cap_id}`。状态仍为 `running` 时继续查询，返回 `unknown` 时核实原调用结果。
