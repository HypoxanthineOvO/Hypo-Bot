"""Drive real Core and Sim processes in isolated, temporary profiles."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import signal
import shutil
import socket
import sys
import tempfile
import time

import httpx

from hypo_agent.config.loader import read_yaml, validate
from hypo_agent.egress import ALLOW_AGY_ACP_ENV, SEAL_PORT
from hypo_agent.logging_setup import redact_log_text
from hypo_agent.schema import Place, Sender, SimulateRequest
from hypo_agent.seed.files import load_seed
from hypo_agent.stickers.catalog import Catalog
from hypo_agent.stickers.settings import StickerSettings

from .overlay import assert_l2_egress_sealed, make_overlay, write_yaml
from .report import render_review
from .schema import Scenario

ACTIVE_SENDS = {"received", "approved", "sending"}
DONE_BATCHES = {"done", "failed"}
PRIVATE_HOST_ENV = {"HYPO_PI_HOST_TOKEN", "HYPO_PI_OFFICE_COMMANDS_FILE", "HYPO_PI_ACP_PROVIDERS",
                    "HYPO_PI_AGY_BINARY", "HYPO_PI_DYNAMIC_SKILLS_DIR", "HYPO_PI_SOCKET", "HYPO_PI_PORT",
                    "HYPO_PI_SESSIONS_DIR", "HYPO_PI_SKILLS_DIR",
                    "HYPO_AGENT_DB_PATH", "HYPO_AGENT_DATA_DIR", "HYPO_PROACTIVE_STATE_DB_PATH",
                    "HYPO_CORE_DB_PATH"}


def load_scenarios(directory):
    cards = []
    for path in sorted(set(directory.rglob("*.yaml")) | set(directory.rglob("*.yml"))):
        card = validate(Scenario, read_yaml(path), path.name, profile=True)
        card._source_dir = path.parent.resolve()
        cards.append(card)
    if len({card.id for card in cards}) != len(cards):
        raise ValueError("场景编号须唯一")
    return cards


def select_scenarios(cards, tags):
    groups = [{tag.strip() for tag in group.split("+") if tag.strip()} for group in tags.split(",")]
    groups = [group for group in groups if group]
    return [card for card in cards if not groups or any(group <= set(card.tags) for group in groups)]


def ports():
    with socket.socket() as sim, socket.socket() as core:
        sim.bind(("127.0.0.1", 0))
        core.bind(("127.0.0.1", 0))
        return sim.getsockname()[1], core.getsockname()[1]


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def process(root, env, module, *argv):
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", module, *map(str, argv), cwd=root, env=env,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    try:
        yield child
    finally:
        try:
            if child.returncode is None:
                child.terminate()
                await asyncio.wait_for(child.wait(), timeout=8)
        except (TimeoutError, ProcessLookupError):
            pass
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await child.wait()


async def ready(http, child, url, headers, label):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if child.returncode is not None:
            raise RuntimeError(f"{label} 退出，退出码 {child.returncode}")
        try:
            response = await http.get(url, headers=headers, timeout=.5)
            if response.is_success and response.json().get("ok", label == "Core") is True:
                return
        except (httpx.TransportError, ValueError):
            pass
        await asyncio.sleep(.05)
    raise RuntimeError(f"{label} 就绪检查超时")


@asynccontextmanager
async def session(root, overlay, sim_port, core_port, send_delay_s, *, allow_agy_acp=False):
    assert_l2_egress_sealed(overlay.snapshot, sim_port, root, allow_agy_acp=allow_agy_acp)
    sim_url, core_url = f"http://127.0.0.1:{sim_port}", f"http://127.0.0.1:{core_port}"
    channels = {channel.id: channel for channel in overlay.snapshot.channels.channels if channel.enabled}
    if not channels:
        raise ValueError("配置包需要至少一个启用的渠道")
    channel = next(iter(channels.values()))
    console = bearer(overlay.snapshot.runtime.console_token)
    data = root / "data"
    env = {key: value for key, value in os.environ.items() if key not in PRIVATE_HOST_ENV}
    env[SEAL_PORT] = str(sim_port)
    if allow_agy_acp:
        env[ALLOW_AGY_ACP_ENV] = "1"
    else:
        env.pop(ALLOW_AGY_ACP_ENV, None)
    async with httpx.AsyncClient(timeout=10, trust_env=False) as http:
        async with process(root, env, "adapters.sim", "--config-dir", overlay.directory, "--data-dir", data / "sim",
                           "--files-dir", data / "files", "--core-url", core_url, "--port", sim_port,
                           "--presets", overlay.presets, "--send-delay-s", send_delay_s) as sim:
            await ready(http, sim, f"{sim_url}/{channel.id}/v1/health", bearer(channel.token), "Sim")
            async with process(root, env, "hypo_agent", "--config-dir", overlay.directory, "--data-dir", data,
                               "--port", core_port) as core:
                await ready(http, core, core_url + "/v1/console/facets", console, "Core")
                yield Driver(http, core_url, sim_url, console, channels)


def bindings_for(snapshot):
    channels = [channel for channel in snapshot.channels.channels if channel.enabled]
    assistant = next((channel for channel in channels if channel.seen_from == "assistant"), None)
    if assistant is None:
        return {}
    result = {"$assistant_channel": assistant.id, "$assistant_group_channel": assistant.id,
              "$friend": "l2-peer", "$stranger": "l2-stranger", "$demo_group": "l2-group",
              "$demo_direct": "l2-direct"}
    seed_dir = Path(snapshot.runtime.seed_dir)
    if seed_dir.exists():
        records = load_seed(seed_dir)
        for person in records["persons"].values():
            if not person.is_owner:
                continue
            owner = next((account.account for account in person.accounts if account.channel_id == assistant.id), None)
            if owner:
                result["$owner"] = owner
                owner_place = next((place.place_key.split(":", 1)[1] for place in records["places"].values()
                                    if place.place_key.startswith(assistant.id + ":")
                                    and place.kind == "direct" and place.peer_person_id == person.id), None)
                if owner_place:
                    result["$demo_direct"] = owner_place
            break
    return result


def settled(trace):
    status = trace["batch"]["status"]
    pending_ask = status == "routed" and any(ask["status"] == "open" for ask in trace["asks"])
    return ((status in DONE_BATCHES or pending_ask)
            and all(item["status"] not in {"queued", "submitted"} for item in trace["deliveries"])
            and all(item["status"] not in ACTIVE_SENDS for item in trace["sends"]))


def stage_reached(trace, stage):
    if stage == "D4_submitted":
        return any(item.get("submitted_at") for item in trace["deliveries"])
    if stage == "first_commentary":
        return any(item["id"].startswith("snd_ack_") and item["status"] == "sent" for item in trace["sends"])
    return any(item["module"] == stage for item in trace["journal"])


class Driver:
    def __init__(self, http, core_url, sim_url, console, channels):
        self.http, self.core_url, self.sim_url = http, core_url, sim_url
        self.console, self.channels = console, channels
        self.start_time = datetime.now(timezone.utc)
        self.offset = 0
        self.bindings = {}
        self.keys = {}
        self.key_batches = {}
        self.steps = {}

    async def core(self, path, body=None):
        method = "GET" if body is None else "POST"
        response = await self.http.request(method, self.core_url + "/v1/" + path, headers=self.console, json=body)
        response.raise_for_status()
        return response.json()

    async def sim(self, channel, path, body=None):
        if channel not in self.channels:
            raise ValueError("场景引用了不存在或未启用的渠道")
        method = "GET" if body is None else "POST"
        url = f"{self.sim_url}/{channel}/v1/{path}"
        response = await self.http.request(method, url, headers=bearer(self.channels[channel].token), json=body)
        response.raise_for_status()
        return response.json()

    def bind(self, value):
        if isinstance(value, str) and value.startswith("$"):
            if value not in self.bindings:
                raise ValueError(f"场景缺少绑定 {value}")
            return self.bindings[value]
        return value

    def reply_to(self, value):
        if not value or not value.startswith("$"):
            return value
        if value.startswith("$step:") and value[6:] in self.keys:
            return self.keys[value[6:]][0]
        match = re.fullmatch(r"\$outbox:([\w.-]+)\[(\d+)\]", value)
        if match and match[1] in self.steps:
            outbox = self.steps[match[1]]["outbox"]
            if int(match[2]) < len(outbox):
                return outbox[int(match[2])]["channel_message_id"]
        raise ValueError("引用的步骤或发送记录尚未出现")

    async def message(self, step_id, msg):
        channel = self.bind(msg.channel)
        place = msg.place if isinstance(msg.place, Place) else Place(id=self.bind(msg.place), kind=msg.place_kind, title=self.bind(msg.place))
        sender = msg.sender if isinstance(msg.sender, Sender) else Sender(account=self.bind(msg.sender), display_name=self.bind(msg.sender))
        key = msg.dedup_key or f"l2:{step_id}"
        if not key.startswith(f"{channel}:"):
            key = f"{channel}:{key}"
        stamp = msg.occurred_at
        if stamp is None and msg.occurred_at_offset_s is not None:
            stamp = self.start_time + timedelta(seconds=msg.occurred_at_offset_s)
        if stamp is None and msg.dedup_key is None:
            stamp = datetime.now(timezone.utc) + timedelta(seconds=self.offset)
        body = SimulateRequest(place=place, sender=sender, text=msg.text, content=msg.content, occurred_at=stamp,
                               dedup_key=key, from_self=msg.from_self, passive_system=msg.passive_system,
                               mentions_owner=msg.mentions_owner, mentions_owner_explicit=msg.mentions_owner_explicit,
                               mentions_assistant=msg.mentions_assistant, reply_to=self.reply_to(msg.reply_to))
        await self.sim(channel, "simulate", body.model_dump(mode="json"))
        self.keys[step_id] = [key]

    async def traces(self, keys):
        missing = keys - self.key_batches.keys()
        traces = {}
        if missing:
            before = ""
            while True:
                page = await self.core(f"console/traces?limit=100&before={before}" if before else "console/traces?limit=100")
                for item in page["items"]:
                    batch_id = item["batch"]["id"]
                    trace = await self.core(f"console/traces/{batch_id}")
                    traces[batch_id] = trace
                    for event in trace["events"]:
                        key = event["dedup_key"]
                        if key in missing:
                            self.key_batches[key] = batch_id
                    if keys <= self.key_batches.keys():
                        break
                before = page.get("next_before")
                if not before or keys <= self.key_batches.keys():
                    break
        for batch_id in {self.key_batches[key] for key in keys if key in self.key_batches}:
            if batch_id not in traces:
                traces[batch_id] = await self.core(f"console/traces/{batch_id}")
        return [traces[batch_id] for batch_id in sorted({self.key_batches[key] for key in keys if key in self.key_batches})]

    def all_keys(self):
        return {key for keys in self.keys.values() for key in keys}

    async def wait(self, keys, timeout, stage=None, fallback=False):
        deadline = asyncio.timeout(timeout)
        try:
            async with deadline:
                while True:
                    traces = await self.traces(keys)
                    if stage:
                        if any(stage_reached(trace, stage) for trace in traces):
                            return "stage"
                    elif keys <= self.key_batches.keys() and all(settled(trace) for trace in traces):
                        # A sent record and its pending receipt become visible together.
                        effects = await asyncio.gather(*(self.core(
                            f"debug/traces/{trace['batch']['id']}/pending-effects") for trace in traces))
                        if not any(effect["pending"] for effect in effects):
                            return "settled"
                    await asyncio.sleep(.05)
        except TimeoutError:
            if not deadline.expired():
                raise
        if fallback:
            return "fallback"
        raise TimeoutError(f"等待 {stage or '会话处理完成'} 超时")

    async def outbox(self):
        result = await asyncio.gather(*(self.sim(channel, "outbox") for channel in self.channels))
        return sorted(({"channel": channel, **message} for channel, listing in zip(self.channels, result)
                       for message in listing["messages"]), key=lambda item: (item["at"], item["snd_id"]))

    async def execute(self, step):
        if step.kind == "message":
            await self.message(step.id, step)
        elif step.kind == "member_joined":
            result = await self.sim(self.bind(step.channel), "simulate/member_joined",
                                    {"place": step.place.model_dump(mode="json")})
            self.keys[step.id] = result["accepted"]
        elif step.kind == "burst":
            if step.mode == "parallel":
                await asyncio.gather(*(self.message(item.id, item) for item in step.items))
            else:
                for item in step.items:
                    await asyncio.sleep(item.delay_ms / 1000)
                    await self.message(item.id, item)
            self.keys[step.id] = [key for item in step.items for key in self.keys[item.id]]
        elif step.kind == "interrupt":
            trigger = step.trigger
            timeout = step.timeout_s if trigger.fallback_delay_ms is None else trigger.fallback_delay_ms / 1000
            reached = await self.wait(self.all_keys(), timeout, trigger.wait_for_stage,
                                      fallback=trigger.fallback_delay_ms is not None)
            await self.message(step.id, step.action)
            return reached
        elif step.kind == "answer_ask":
            ask_id = step.ask_id
            if not ask_id:
                asks = (await self.core("console/asks?status=open"))["items"]
                if len(asks) != 1:
                    raise ValueError("自动选择请示需要恰好一条待答复记录")
                ask_id = asks[0]["id"]
            await self.core(f"console/asks/{ask_id}/answer", {"choice": step.choice, "note": step.note})
        elif step.kind == "advance_clock":
            self.offset += step.seconds
            await self.core("debug/clock", {"advance_s": step.seconds})
            if step.tick:
                await self.core("debug/tick", {})
        elif step.kind == "tick":
            await self.core("debug/tick", {})
        return None

    async def play(self, card):
        for index, msg in enumerate(card.precondition_messages):
            await self.message(f"pre-{index}", msg)
        if self.keys:
            await self.wait(self.all_keys(), 90)
        warmup = self.all_keys()
        warmup_sends = {message["snd_id"] for message in await self.outbox()}
        previous = set(warmup_sends)
        start = time.monotonic()
        for step in card.steps:
            started = time.monotonic()
            trigger = await self.execute(step)
            keys = self.keys.get(step.id, self.all_keys() - warmup)
            if step.wait_settled or step.kind == "wait_idle":
                await self.wait(set(keys), step.timeout_s)
            outbox = await self.outbox()
            self.steps[step.id] = {"id": step.id, "kind": step.kind, "trigger": trigger,
                                   "latency_ms": round((time.monotonic() - started) * 1000),
                                   "traces": await self.traces(set(keys)),
                                   "outbox": [message for message in outbox if message["snd_id"] not in previous]}
            previous = {message["snd_id"] for message in outbox}
        active = self.all_keys() - warmup
        await self.wait(active, max(step.timeout_s for step in card.steps))
        final = {"traces": await self.traces(active),
                 "outbox": [message for message in await self.outbox() if message["snd_id"] not in warmup_sends],
                 "latency_ms": round((time.monotonic() - start) * 1000)}
        for step_id, step in self.steps.items():
            if step_id in self.keys:
                step["traces"] = await self.traces(set(self.keys[step_id]))
                sends = {send["id"] for trace in step["traces"] for send in trace["sends"]}
                seen = {item["snd_id"] for item in step["outbox"]}
                step["outbox"] = [item for item in final["outbox"] if item["snd_id"] in sends | seen]
        return self.steps, final


def check(hard, evidence, driver):
    params = hard.params
    traces = evidence["traces"]
    outbox = [item for item in evidence["outbox"]
              if ("channel" not in params or item["channel"] == driver.bind(params["channel"]))
              and ("place" not in params or item["place_id"] == driver.bind(params["place"]))]
    routes = [(trace["batch"].get("tags") or {}).get("route", {}) for trace in traces]
    sends = [send for trace in traces for send in trace["sends"]]
    text = "\n".join(part.get("text") or "" for item in outbox for part in item["content"])
    match hard.type:
        case "route_action" | "route_reason_code":
            field = "action" if hard.type == "route_action" else "reason_code"
            return any(route.get(field) == params["expected"] for route in routes)
        case "gate_decision":
            return any((send.get("verdict") or {}).get("decision") == params["expected"] for send in sends)
        case "outbox_count":
            return (params.get("min", 0) <= len(outbox) <= params.get("max", float("inf"))
                    and params.get("exact", len(outbox)) == len(outbox))
        case "outbox_contains" | "outbox_not_contains":
            matches = bool(re.search(params["pattern"], text)) if "pattern" in params else params["text"] in text
            return matches == (hard.type == "outbox_contains")
        case "sticker_sent":
            return any(part["type"] == "sticker" for item in outbox for part in item["content"]) == params["expected"]
        case "ask_created":
            asks = [ask for trace in traces for ask in trace["asks"] if "blocks" not in params
                    or ask.get("blocks") == params["blocks"]]
            return len(asks) >= params.get("count_min", 1)
        case "journal_has" | "journal_not_has":
            fields = {key: params[key] for key in ("module", "action", "outcome") if key in params}
            found = any(all(entry.get(k) == v for k, v in fields.items())
                        and all(entry["detail"].get(k) == v for k, v in params.get("detail_contains", {}).items())
                        for trace in traces for entry in trace["journal"])
            return found == (hard.type == "journal_has")
        case "batch_status":
            return bool(traces) and all(trace["batch"]["status"] == params["expected"] for trace in traces)
        case "batch_event_count":
            return any(len(trace["events"]) == params["expected"] for trace in traces)
        case "latency_budget_ms":
            return evidence["latency_ms"] <= params["max"]
        case "no_duplicate_send":
            signatures = [(item["channel"], item["place_id"], json.dumps(item["content"], sort_keys=True))
                          for item in outbox]
            return len(set(signatures)) == len(signatures)
    raise ValueError("未知断言类型")


def stage_files(card, root):
    if not card.files:
        return
    files = root / "data" / "files"
    for destination, relative in card.files.items():
        source = (card._source_dir / relative).resolve()
        target = (files / destination).resolve()
        if (Path(relative).is_absolute() or not source.is_relative_to(card._source_dir) or not source.is_file()
                or Path(destination).is_absolute() or not target.is_relative_to(files) or target == files):
            raise ValueError("场景附件须位于场景目录内，目标须位于共享附件目录内")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


async def run_card(profile, card, backend, user_bindings, *, allow_agy_acp=False):
    result = {"id": card.id, "title": card.title, "tags": card.tags, "description": card.description,
              "review_rubric": [item.model_dump() for item in card.review_rubric]}
    if backend == "fake" and (card.requires.real_judge or card.requires.real_runtime):
        return result | {"status": "SKIPPED", "reason": "场景需要真实后端"}
    with tempfile.TemporaryDirectory(prefix="hl2-") as temporary:
        root = Path(temporary)
        sim_port, core_port = ports()
        overlay = make_overlay(profile, root, sim_port, core_port, backend=backend, overrides=card.profile_overrides,
                               seed_patch=card.seed_patch, fake_session_cases=card.fake_session_cases,
                               allow_agy_acp=allow_agy_acp, user_bindings=user_bindings)
        snapshot = overlay.snapshot
        if any(not getattr(snapshot.features, name) for name in card.requires.features):
            return result | {"status": "SKIPPED", "reason": "配置包未开启场景需要的功能"}
        if card.requires.min_stickers:
            settings = StickerSettings.load(overlay.directory)
            if len(Catalog(overlay.directory / settings.catalog_path).read().stickers) < card.requires.min_stickers:
                return result | {"status": "SKIPPED", "reason": "配置包的表情数量不足"}
        stage_files(card, root)
        async with session(root, overlay, sim_port, core_port, card.sim_send_delay_s,
                           allow_agy_acp=allow_agy_acp) as driver:
            driver.bindings = bindings_for(snapshot) | user_bindings
            try:
                steps, final = await driver.play(card)
                checks = [hard.model_dump() | {"passed": check(hard, final if hard.step == "final" else steps[hard.step],
                                                              driver)} for hard in card.hard_asserts if backend in hard.backends]
            except (KeyError, ValueError, TimeoutError, httpx.HTTPError) as exc:
                # HTTP and validation diagnostics may contain private URLs or input.
                reason = str(exc) if isinstance(exc, (TimeoutError, ValueError)) else type(exc).__name__
                return result | {"status": "FAIL", "reason": reason, "steps": driver.steps}
            failed = any(not hard["passed"] and hard["severity"] == "blocker" for hard in checks)
            return result | {"status": "FAIL" if failed else "PASS", "steps": steps, "final": final,
                             "hard_asserts": checks}


def clean(value):
    if isinstance(value, str):
        return redact_log_text(value)
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean(item) for item in value]
    return value


async def run_eval(args):
    cards = select_scenarios(load_scenarios(args.scenarios), args.tags)
    if not cards:
        raise ValueError("没有符合条件的场景卡")
    user_bindings = read_yaml(args.bindings) if args.bindings else {}
    if not isinstance(user_bindings, dict) or any(not isinstance(value, str) for value in user_bindings.values()):
        raise ValueError("绑定文件须为名称到字符串的映射")
    baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
    if baseline is not None and (not isinstance(baseline, dict) or not isinstance(baseline.get("scenarios"), list)):
        raise ValueError("基线须使用 run.json 格式")
    out = args.out
    filenames = ("run.json", "review.md", "review-labels.yaml")
    if any((out / name).exists() or (out / name).is_symlink() for name in filenames):
        raise ValueError("输出目录含已有审阅结果")
    started = datetime.now(timezone.utc).isoformat()
    allow_agy_acp = getattr(args, "allow_agy_acp", False)
    scenarios = [await run_card(args.profile, card, args.backend, user_bindings, allow_agy_acp=allow_agy_acp)
                 for card in cards]
    result = clean({"version": 1, "backend": args.backend, "tags": args.tags,
                    "started_at": started, "scenarios": scenarios})
    review = render_review(result, clean(baseline))
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, content in (("run.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n"), ("review.md", review)):
        fd = os.open(out / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
    write_yaml(out / "review-labels.yaml", {"labels": [
        {"case_id": case["id"], "run": result["started_at"], "label": None, "note": ""}
        for case in result["scenarios"]]})
    counts = {status: sum(case["status"] == status for case in scenarios) for status in ("PASS", "FAIL", "SKIPPED")}
    print(" · ".join(f"{status} {count}" for status, count in counts.items()))
    return int(counts["FAIL"] > 0)
