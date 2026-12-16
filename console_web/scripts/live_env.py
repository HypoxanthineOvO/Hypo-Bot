"""为自查准备一套“现场”配置：在仓库演示配置上打开测试钩子，
并换上请示来回、想法群两个场景的假会话，使页面上能实时做出
等你答复、留到晚间、等待判断这些状态。只写到输出目录，不改仓库文件。

用法（仓库根目录）：
  uv run python console_web/scripts/live_env.py /tmp/hypo-web-live
  uv run python -m hypo_agent --config-dir /tmp/hypo-web-live/config --data-dir /tmp/hypo-web-data

端口可用环境变量改（默认核心 18420、模拟渠道 18421）：HYPO_CORE_PORT、HYPO_SIM_PORT。
"""
import os
import shutil
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
out = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/hypo-web-live")
config, fixtures = out / "config", out / "fixtures"
shutil.rmtree(out, ignore_errors=True)
shutil.copytree(ROOT / "config", config)
shutil.copytree(ROOT / "fixtures", fixtures)
for case in ("ask_roundtrip", "ideas"):
    shutil.copytree(ROOT / "scenarios" / case / "fixtures" / "sessions", fixtures / "sessions", dirs_exist_ok=True)

# 主任：收到“改判断方式”的话时提议修改项目进展的判断方式（会生成一条带新旧全文的请示），其余照常答复
GUIDE_BODY = (
    "回答项目进展时，现查执行会话，说明阶段、状态和时间。\n"
    "不承诺未确认的完成日期；对方追问日期时，说明还在等哪一步。\n"
    "学弟问到服务器安排时，可以说明在等哪台机器，不说具体型号。"
)
(fixtures / "sessions" / "director.yaml").write_text(yaml.safe_dump({"node": "主任", "cases": [
    {"expect": "reply", "keywords": ["判断方式"], "steps": [
        {"type": "tool_call", "data": {"name": "archive.write", "arguments": {
            "kind": "guide", "data": {"id": "project-guidance", "title": "项目进展判断方式",
                                      "applies_to": "nd_00000000000000000000000002", "body": GUIDE_BODY},
            "source_refs": "$event_ids"}}},
        {"type": "text", "data": {"text": "已把新的判断方式交给你确认。"}}]},
    {"expect": "note", "steps": [{"type": "text", "data": {"text": "已知悉。"}}]},
    {"expect": "reply", "steps": [{"type": "tool_call", "data": {"name": "outbox.send", "arguments": {
        "target": {"place": "$reply_place"}, "content": [{"type": "text", "text": "收到。这是主任的演示答复。"}]}}}]},
]}, allow_unicode=True))

(fixtures / "judge.yaml").write_text(yaml.safe_dump({
    "default": {"choice": "question", "confidence": 0.96},
    "rules": [
        {"keywords": ["想法"], "choice": "idea", "confidence": 0.98},
        {"keywords": ["约课", "周三"], "choice": "booking", "confidence": 0.96},
        {"keywords": ["帮我", "记一下"], "choice": "task", "confidence": 0.97},
        {"keywords": ["GPU", "文件", "付款"], "choice": "question", "confidence": 0.97},
    ],
}, allow_unicode=True))


def edit(name, fn):
    path = config / f"{name}.yaml"
    data = yaml.safe_load(path.read_text())
    fn(data)
    path.write_text(yaml.safe_dump(data, allow_unicode=True))


CORE_PORT = int(os.environ.get("HYPO_CORE_PORT", 18420))
SIM_PORT = int(os.environ.get("HYPO_SIM_PORT", 18421))


def point_channels(d):
    for c in d["channels"]:
        c["endpoint"] = f"http://127.0.0.1:{SIM_PORT}/{c['id']}"


edit("runtime", lambda d: d.update(test_hooks=True, port=CORE_PORT, fixtures_dir=str(fixtures),
                                   seed_dir=str((fixtures / "seed-demo").resolve())))
edit("channels", point_channels)
edit("judges", lambda d: d.update(fixture=str(fixtures / "judge.yaml")))
edit("gate", lambda d: d.update(ask_ttl_s=3600))
edit("routing", lambda d: d["rhythm"].update(window_s=2, max_wait_s=10, cooldown_s=0))
print(config)
