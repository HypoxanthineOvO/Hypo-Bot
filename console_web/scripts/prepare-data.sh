#!/usr/bin/env bash
# 为自查和评审准备数据：按默认顺序跑七个场景，再用“现场”配置补出
# 等你答复、留到晚间、等待判断、未经判断几种进行中的状态，
# 以及一条配置写错的系统记录、一条修改判断方式的请示（带改动前后全文）
# 和一次“想法群有新成员加入”（等级降为公开，并生成一条待答复的请示）。
# 新成员进群放在最后，并选想法群，不影响 GPU 项目群里其他演示的答复。
#
# 用法（仓库根目录）：
#   bash console_web/scripts/prepare-data.sh [数据目录]                 # 结束时判断器保持不可用
#   bash console_web/scripts/prepare-data.sh --judge-up [数据目录]      # 结束时恢复判断器
#   bash console_web/scripts/prepare-data.sh judge-up                   # 只恢复判断器
#
# 结束时核心与模拟渠道保持运行，两者都用现场配置。
# 端口和目录可用环境变量改（括号里是默认值），开发时可以另开一组，不影响正在看的演示：
#   HYPO_CORE_PORT（18420）  HYPO_SIM_PORT（18421）  HYPO_LIVE_DIR（/tmp/hypo-web-live）
#   数据目录：命令行参数，或 HYPO_DATA_DIR（/tmp/hypo-web-data）
# 例：HYPO_CORE_PORT=18430 HYPO_SIM_PORT=18431 HYPO_LIVE_DIR=/tmp/hypo-web-dev-live \
#     bash console_web/scripts/prepare-data.sh /tmp/hypo-web-dev-data
# 页面服务要指向同一组：HYPO_CONFIG_DIR=<现场配置目录>/config CONSOLE_WEB_PORT=<端口> pnpm --dir console_web dev
# 不加 --judge-up 时判断器处于不可用状态：页面顶部会提示“判断器暂时不可用”，
# 学弟最后那条提问停在“等待判断”，这是为了能看到这一状态，不是系统出错。
# 看完后运行 `bash console_web/scripts/prepare-data.sh judge-up` 恢复，那条提问会补判并继续处理。
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
TOKEN=$(grep console_token config/runtime.yaml | awk '{print $2}')
QQ=$(grep -A4 'id: sim_qq$' config/channels.yaml | grep token: | awk '{print $2}')
CORE_PORT=${HYPO_CORE_PORT:-18420}
SIM_PORT=${HYPO_SIM_PORT:-18421}
LIVE=${HYPO_LIVE_DIR:-/tmp/hypo-web-live}
export HYPO_CORE_PORT=$CORE_PORT HYPO_SIM_PORT=$SIM_PORT
core() { curl -s -X POST "http://127.0.0.1:$CORE_PORT$1" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d "$2"; echo; }

if [ "${1:-}" = "judge-up" ]; then
  core /v1/debug/judge '{"available": true}'
  exit 0
fi
JUDGE_UP=0
if [ "${1:-}" = "--judge-up" ]; then JUDGE_UP=1; shift; fi
DATA=${1:-${HYPO_DATA_DIR:-/tmp/hypo-web-data}}
LOG=$(dirname "$DATA")/$(basename "$DATA")-logs

stop_port() {
  local pid
  pid=$(ss -ltnp 2>/dev/null | grep ":$1 " | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2 || true)
  if [ -n "$pid" ]; then kill "$pid"; sleep 1; fi
}
wait_port() { for _ in $(seq 50); do curl -s -o /dev/null "http://127.0.0.1:$1/" && return; sleep 0.2; done; }
start_core() {
  mkdir -p "$LOG"
  nohup uv run python -m hypo_agent --config-dir "$LIVE/config" --data-dir "$DATA" > "$LOG/core.log" 2>&1 &
  wait_port "$CORE_PORT"
}
start_sim() {
  mkdir -p "$LOG"
  nohup uv run python -m adapters.sim --config-dir "$LIVE/config" --data-dir "$DATA/sim" --port "$SIM_PORT" \
    --core-url "http://127.0.0.1:$CORE_PORT" > "$LOG/sim.log" 2>&1 &
  wait_port "$SIM_PORT"
}
say_as() {  # 场所id 场所名 账号 显示名 内容 [提到助手 true/false]
  curl -s -X POST http://127.0.0.1:$SIM_PORT/sim_qq/v1/simulate -H "Authorization: Bearer $QQ" -H 'Content-Type: application/json' \
    -d "{\"place\":{\"id\":\"$1\",\"kind\":\"group\",\"title\":\"$2\"},\"sender\":{\"account\":\"$3\",\"display_name\":\"$4\"},\"text\":\"$5\",\"mentions_assistant\":${6:-false}}"
  echo
}
member_joined() {  # 场所id 场所名
  curl -s -X POST http://127.0.0.1:$SIM_PORT/sim_qq/v1/simulate/member_joined -H "Authorization: Bearer $QQ" -H 'Content-Type: application/json' \
    -d "{\"place\":{\"id\":\"$1\",\"kind\":\"group\",\"title\":\"$2\"}}"
  echo
}

stop_port "$CORE_PORT"; stop_port "$SIM_PORT"
rm -rf "$DATA" "$LOG"
uv run python console_web/scripts/live_env.py "$LIVE" > /dev/null
uv run python -m scenarios --keep-data "$DATA"

start_sim; start_core
# 等你答复：等级不够的人要项目文件
say_as project-group "GPU 项目群" visitor-qq 小李 "能把 GPU 项目文件发我一份吗"
# 留到晚间：想法群三条
for t in "想法：把 GPU 校准步骤画出来" "想法：保存每次实验的来源" "想法：之后写一篇总结"; do
  say_as ideas-group 想法群 owner-qq 你本人 "$t"
done
sleep 6
# 等待判断：判断器停摆时的提问；控制台对主任说话照常处理
core /v1/debug/judge '{"available": false}'
say_as project-group "GPU 项目群" junior-qq 学弟小王 "GPU 模拟器下周能交付吗"
# 未经判断：判断器不可用时，提到助手的消息不等补判，直接交给绑定的节点
say_as project-group "GPU 项目群" junior-qq 学弟小王 "@助手 校准脚本能先发我看看吗" true
sleep 4
core /v1/console/say '{"text": "帮我记一下：判断器停了也要能找到我"}'
sleep 2
# 配置写错：改坏一项再改回，核心保留旧配置并在系统记录里写明哪个文件哪一项
cp "$LIVE/config/routing.yaml" "$LIVE/routing.yaml.bak"
printf 'direct_threshold: 高\n' >> "$LIVE/config/routing.yaml"
sleep 4
cp "$LIVE/routing.yaml.bak" "$LIVE/config/routing.yaml"
sleep 2
# 改判断方式：对主任说要改项目进展的判断方式，生成一条带改动前后全文的请示
core /v1/console/say '{"text": "帮我改一下项目进展的判断方式：追问日期时说明还在等哪一步，服务器只说在等哪台、不说型号"}'
sleep 3
# 新成员进群：想法群的可见等级降为公开，并请示是否恢复（放在最后）
member_joined ideas-group 想法群
sleep 2
if [ "$JUDGE_UP" = 1 ]; then
  core /v1/debug/judge '{"available": true}'
  echo "数据已准备好：$DATA（判断器已恢复）"
else
  echo "数据已准备好：$DATA"
  echo "判断器现在处于不可用状态，用来展示“等待判断”。恢复：bash console_web/scripts/prepare-data.sh judge-up"
fi
