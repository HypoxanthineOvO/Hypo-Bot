from copy import deepcopy
from datetime import datetime, timedelta
import asyncio
import json
import stat

import httpx
import pytest

from adapters.telegram.agenda.controller import AgendaController
from adapters.telegram.agenda.renderer import render
from adapters.telegram.agenda.store import AgendaStore, TICKET_TTL
from adapters.telegram.agenda.viewmodel import TZ, build_view, day_view
from adapters.telegram.agenda.works_client import (
    STATE_DEFAULTS, WorksClient, WorksConflict, WorksError, WorksState, fingerprint, item_changes,
)
from adapters.telegram.client import TelegramBotClient
from adapters.telegram.config import TelegramAgendaConfig

TODAY = "2026-11-23"
TOMORROW = "2026-11-24"
YESTERDAY = "2026-11-22"
OWNER, CHAT, THREAD = 42, -4321, 51
BOT_TOKEN = "123456789:synthetic_test_token-00000000"


def at(clock, day=TODAY):
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=TZ)


def task(identifier="t", **values):
    return {"id": identifier, "date": TODAY, "title": "整理", "done": False, "sub": [], **values}


def event(identifier="e", **values):
    return {"id": identifier, "date": TODAY, "title": "例会", "time": "10:00", "end": "11:00", **values}


def deadline(identifier="d", **values):
    return {"id": identifier, "date": TODAY, "showFrom": TODAY, "title": "提交", **values}


def plan(*, tasks=(), events=(), deadlines=(), subtasks=None, orders=None):
    return {"schemaVersion": 1, "projects": [], "settings": {
        "startDate": TODAY, "timezone": "Asia/Shanghai", "dayOrder": orders or {},
    }, "tasks": list(tasks), "events": list(events), "deadlines": list(deadlines), "subtasks": subtasks or {}}


def labels(markup):
    return [[button["text"] for button in row] for row in markup["inline_keyboard"]]


def snapshot_render(data, view, *, rich=True, now=None):
    state = WorksState(data, 7, "csrf")
    issued = {}

    def issue(label, payload):
        key = str(len(issued))
        issued[key] = payload
        return {"text": label, "callback_data": key}

    now = now or at("09:15")
    model = build_view(data, view, now)
    return render(model, state, issue, now, rich=rich), issued


def test_day_render_sections_processed_and_two_row_navigation():
    data = plan(
        tasks=[task(title="阅读 <报告>", important=True, sub=["s1", "s2"], reviewRequired=True),
               task("old", title="已读", done=True), task("abandoned", title="旧安排", abandoned=True)],
        events=[event(time="10:00", end="11:00", location="楼上"), event("away", title="线上会", skip=True)],
        deadlines=[deadline(), deadline("d2", date=TOMORROW), deadline("d3", date="2026-11-26")],
        subtasks={"s1": {"done": True, "text": "一"}, "s2": {"done": False, "text": "二"}},
    )
    view = day_view(TODAY)
    rich, _ = snapshot_render(data, view)
    html, _ = snapshot_render(data, view, rich=False)
    assert rich.plain == html.plain
    assert "时间轴\n⏳ 10:00–11:00 例会\n　📍 楼上\n今日待办\n★ 阅读 <报告> (1/2) [需验收]\n临近截止" in rich.plain
    assert all(value in rich.plain for value in ("🔥 今天", "⚡ 明天", "3天后", "▸ 已处理 3（完成 1 · 不去 1）"))
    assert all(value not in rich.plain for value in ("已读", "旧安排", "线上会", "0 项"))
    assert "&lt;报告&gt;" in html.html and "回复卡片发送「详情 1」" in html.html
    assert labels(rich.reply_markup) == labels(html.reply_markup) == [
        ["‹ 前一天", "今天", "后一天›"], ["未来 7 天", "已处理(3)▾", "刷新"],
    ]
    inline = [part for block in rich.rich_message["blocks"] if isinstance(block["text"], list) for part in block["text"]]
    assert sum(isinstance(part, dict) and part["button"]["text"] == "详情" for part in inline) == 2
    expanded, _ = snapshot_render(data, day_view(TODAY, processed=True))
    assert all(value in expanded.plain for value in ("✓ 已完成 已读", "⊘ 本次不去", "已放弃 旧安排"))
    assert "▸ 已处理" not in expanded.plain

    empty, _ = snapshot_render(plan(), view)
    assert "没有安排" in empty.plain and "时间轴" not in empty.plain and "已处理" not in empty.plain


def test_signature_ignores_global_and_hidden_changes_but_tracks_visible_buckets():
    data = plan(events=[event(), event("tomorrow", date=TOMORROW),
                        event("skipped", title="无须显示", skip=True)])
    view = day_view(TODAY)
    signature = build_view(data, view, at("08:59")).signature()
    changed = deepcopy(data)
    changed["events"][1]["title"] = "另一天改动"
    changed["events"][2]["title"] = "折叠项改名"
    changed["events"][0]["notes"] = "只有详情页可见"
    changed["updatedAt"] = "全局保存时间改变"
    assert build_view(changed, view, at("08:59:59")).signature() == signature
    upcoming = build_view(changed, view, at("09:00"))
    assert upcoming.signature() != signature
    assert upcoming.signature() == build_view(changed, view, at("09:59:59")).signature()
    running = build_view(data, view, at("10:00"))
    assert running.signature() != upcoming.signature()
    assert running.sections[0].rows[0].text.startswith("▶")
    assert build_view(data, view, at("11:00")).signature() == signature
    changed["events"][0]["title"] = "改名"
    assert build_view(changed, view, at("08:59")).signature() != signature


def test_pagination_detail_and_week_keyboard_shapes():
    data = plan(tasks=[task(f"t{i}", title=f"事项 {i}") for i in range(11)], events=[event()])
    view = day_view(TODAY)
    first, _ = snapshot_render(data, view)
    second, _ = snapshot_render(data, day_view(TODAY, page=1))
    assert len(labels(first.reply_markup)) == 3
    assert "下一页 ›" in labels(first.reply_markup)[2]
    assert "事项 10" in second.plain and "例会" not in second.plain
    assert len(labels(snapshot_render(plan(tasks=data["tasks"][:10]), view)[0].reply_markup)) == 2

    for ref, secondary in [("task:t0", "★ 重要"), ("event:e", "⊘ 本次不去")]:
        detail = {"mode": "detail", "ref": ref, "date": TODAY, "back": view}
        card, actions = snapshot_render(data, detail)
        assert labels(card.reply_markup) == [
            ["✓ 标为已完成", secondary], ["→ 推到明天", "→ 推到后天", "📅 选日期"], ["← 返回当天", "⋯ 更多"],
        ]
        assert not any("删除" in row for row in labels(card.reply_markup))
        assert actions[card.reply_markup["inline_keyboard"][1][0]["callback_data"]]["operation"] == {
            "action": "move", "date": TOMORROW,
        }
        more, _ = snapshot_render(data, {**detail, "mode": "more"})
        assert "删除这条安排" in labels(more.reply_markup)[0]
        delete, actions = snapshot_render(data, {**detail, "mode": "delete"})
        assert labels(delete.reply_markup) == [["确认删除", "取消"]]
        assert actions[delete.reply_markup["inline_keyboard"][0][0]["callback_data"]]["operation"]["confirmed"]
    week, _ = snapshot_render(data, {"mode": "week", "date": TODAY})
    assert [len(row) for row in labels(week.reply_markup)] == [4, 3, 2]
    assert "未来 7 天" in week.plain and "另有 9 项" in week.plain


class SimulatedAgenda:
    def __init__(self, path, data, *, clock, settings, archive=None):
        self.now = clock
        self.data = data
        self.revision = 7
        self.last_message_id = 100
        self.calls = []
        self.messages = {}
        self.answers = []
        self.sent = []
        self.answer = asyncio.Event()
        self.puts = []
        self.conflict = None
        self.deleted = set()
        self.interrupted_edits = set()
        self.uncertain_delivery = False
        self.send_failures = []
        self.receipt_overrides = {}
        self.works = WorksClient("http://localhost:4173", transport=httpx.MockTransport(self.works_handler))
        self.bot = TelegramBotClient(BOT_TOKEN, transport=httpx.MockTransport(self.telegram_handler))
        self.config = TelegramAgendaConfig(enabled=True, owner_user_id=OWNER, **settings)
        self.path = path
        self.store = AgendaStore(path)
        self.controller = self._controller(archive)

    def _controller(self, archive):
        return AgendaController(self.config, self.bot, self.works, self.store, asyncio.Lock(),
            channel_id="tg", chat_id=CHAT, thread_id=THREAD, clock=lambda: self.now, archive=archive)

    def restart(self):
        self.store.close()
        self.store = AgendaStore(self.path)
        self.controller = self._controller(self.controller.archive)

    def works_handler(self, request):
        assert request.url.host == "127.0.0.1"
        self.calls.append(request.method + " " + request.url.path)
        if request.method == "GET":
            assert request.url.path == "/api/state"
            return httpx.Response(200, json={"revision": self.revision, "data": self.data, "csrf": "synthetic-csrf"})
        assert request.method == "PUT" and request.url.path == "/api/changes"
        assert request.headers["X-Works-CSRF"] == "synthetic-csrf"
        body = json.loads(request.content)
        self.puts.append(body)
        assert body["baseRevision"] == self.revision
        assert len(body["opId"]) == 22
        if self.conflict:
            return self.conflict
        for delta in body["changes"]:
            collection, identifier, *keys = delta["path"]
            if collection == "settings":
                parent, field = self.data["settings"][identifier], keys[0]
            else:
                parent = next(item for item in self.data[collection] if item["id"] == identifier)
                field = keys[0]
            if field == "$state":
                assert delta["before"]["value"] == {key: parent.get(key, default)
                                                    for key, default in STATE_DEFAULTS.items()}
                parent.update(delta["after"]["value"])
            else:
                assert delta["before"]["value"] == parent[field]
                parent[field] = delta["after"]["value"]
        self.revision += 1
        return httpx.Response(200, json={"data": self.data, "revision": self.revision, "opId": body["opId"],
            "applied": [change["path"] for change in body["changes"]], "conflicts": []})

    def telegram_handler(self, request):
        method = request.url.path.rsplit("/", 1)[1]
        payload = json.loads(request.content)
        self.calls.append(method)
        if method == "answerCallbackQuery":
            self.answers.append(payload)
            self.answer.set()
            return self.ok(True)
        if method == "editMessageText":
            message_id = payload["message_id"]
            if message_id in self.deleted:
                return httpx.Response(400, json={"ok": False, "description": "message to edit not found"})
            if message_id in self.interrupted_edits:
                self.interrupted_edits.remove(message_id)
                raise httpx.ReadTimeout("synthetic edit timeout", request=request)
        else:
            assert method in ("sendRichMessage", "sendMessage")
            assert payload["message_thread_id"] == THREAD
            if self.send_failures:
                failure = self.send_failures.pop(0)
                if isinstance(failure, type):
                    raise failure("synthetic connect failure", request=request)
                return httpx.Response(failure, json={"ok": False, "error_code": failure})
            self.last_message_id += 1
            message_id = self.last_message_id
            self.sent.append(message_id)
            if self.uncertain_delivery:
                raise httpx.ReadTimeout("synthetic read timeout", request=request)
        assert payload["chat_id"] == CHAT
        self.messages[message_id] = payload
        receipt = {"message_id": message_id, "chat": {"id": CHAT}, "message_thread_id": THREAD,
                   **({"rich_message": payload["rich_message"]} if "rich_message" in payload else {})}
        for key, value in self.receipt_overrides.items():
            if value is None:
                receipt.pop(key, None)
            else:
                receipt[key] = value
        return self.ok(receipt)

    @staticmethod
    def ok(result):
        return httpx.Response(200, json={"ok": True, "result": result})

    def ticket(self, message_id, label):
        current = self.messages[message_id]
        buttons = [button for row in current["reply_markup"]["inline_keyboard"] for button in row]
        if "rich_message" in current:
            for block in current["rich_message"]["blocks"]:
                if isinstance(block["text"], list):
                    buttons.extend(part["button"] for part in block["text"] if isinstance(part, dict))
        return next(button["callback_data"] for button in buttons if button["text"] == label)

    def query(self, message_id, token, *, owner=OWNER, chat=CHAT, thread=THREAD):
        return {"id": f"cb{len(self.answers) + 1}", "data": token, "from": {"id": owner},
                "message": {"message_id": message_id, "chat": {"id": chat}, "message_thread_id": thread}}

    async def click(self, message_id, label):
        await self.controller.handle_callback(self.query(message_id, self.ticket(message_id, label)))

    async def close(self):
        self.store.close()
        await self.works.aclose()
        await self.bot.aclose()


@pytest.fixture
async def simulation(tmp_path):
    instances = []

    def create(data, *, when="09:00", archive=None, **settings):
        sim = SimulatedAgenda(tmp_path / f"agenda{len(instances)}.db", data,
                              clock=at(when), settings=settings, archive=archive)
        instances.append(sim)
        return sim

    yield create
    for sim in instances:
        await sim.close()


async def test_callback_three_factor_auth_message_binding_and_immediate_ack(simulation):
    sim = simulation(plan(tasks=[task()]))
    await sim.controller.tick()
    message_id = sim.sent[0]
    token = sim.ticket(message_id, "详情")
    sim.calls.clear()
    for options in ({"owner": 1}, {"chat": 1}, {"thread": 1}):
        await sim.controller.handle_callback(sim.query(message_id, token, **options))
    await sim.controller.handle_callback(sim.query(message_id + 1, token))
    assert sim.calls == ["answerCallbackQuery"] * 4
    assert all(answer["show_alert"] for answer in sim.answers[:3])
    assert "过期" in sim.answers[3]["text"]

    sim.calls.clear()
    sim.answer.clear()
    async with sim.controller.lock:
        callback = asyncio.create_task(sim.controller.handle_callback(sim.query(message_id, token)))
        await asyncio.wait_for(sim.answer.wait(), timeout=1)
        assert sim.calls == ["answerCallbackQuery"]
    await callback
    assert sim.calls == ["answerCallbackQuery", "GET /api/state", "editMessageText"]


async def test_ticket_ttl_and_sqlite_permissions(simulation):
    sim = simulation(plan(tasks=[task(time="09:30")]))
    await sim.controller.tick()
    message_id = sim.sent[-1]
    token = sim.ticket(message_id, "✓ 已完成")
    assert token.startswith("ag:") and 16 <= len(token[3:]) <= 24
    assert stat.S_IMODE(sim.path.stat().st_mode) == 0o600
    scope = sim.controller.scope
    issued = sim.now.timestamp()
    assert sim.store.ticket(scope, message_id, token, issued + TICKET_TTL - 1)
    assert sim.store.ticket(scope, message_id, token, issued + TICKET_TTL) is None
    sim.now += timedelta(hours=48)
    await sim.controller.handle_callback(sim.query(message_id, token))
    assert "过期" in sim.answers[-1]["text"] and not sim.puts


async def test_push_to_tomorrow_preserves_manual_order_links_and_deadline(simulation):
    data = plan(
        tasks=[task("t", deadline="2026-12-01", important=True), task("t2"),
               task("t3", date=TOMORROW), task("t4", date=TOMORROW)],
        deadlines=[deadline(taskId="t")],
        orders={TODAY: ["task:t", "task:t2"], TOMORROW: ["task:t4", "task:t3"], YESTERDAY: ["event:past"]},
    )
    sim = simulation(data)
    await sim.controller.tick()
    message_id = sim.sent[0]
    await sim.click(message_id, "详情")
    sim.revision += 1  # An unrelated revision leaves this item's expected fingerprint valid.
    await sim.click(message_id, "→ 推到明天")
    assert data["tasks"][0]["date"] == TOMORROW and data["tasks"][0]["deadline"] == "2026-12-01"
    assert data["tasks"][0]["important"] and data["deadlines"] == [deadline(taskId="t")]
    assert data["settings"]["dayOrder"] == {
        TODAY: ["task:t2"], TOMORROW: ["task:t4", "task:t3", "task:t"], YESTERDAY: ["event:past"],
    }
    assert sim.puts[0]["baseRevision"] == 8
    assert sim.store.live(sim.controller.scope, TODAY).view == day_view(TODAY)


@pytest.mark.parametrize(("kind", "action", "status"), [
    ("task", "✓ 已完成", "done"), ("event", "⊘ 不去了", "skip"),
])
async def test_reminder_actions_remove_keyboard_and_refresh_live(simulation, kind, action, status):
    item = task(time="09:30", important=True, reviewRequired=True) if kind == "task" else event(
        time="09:30", important=True)
    sim = simulation(plan(**{kind + "s": [item]}))
    await sim.controller.tick()
    live_id, reminder_id = sim.sent
    reminder_labels = ["✓ 已完成", "⏳ 15分后再提醒", "→ 推到明天" if kind == "task" else "⊘ 不去了"]
    assert labels(sim.messages[reminder_id]["reply_markup"]) == [reminder_labels]
    assert not sim.messages[reminder_id]["disable_notification"]
    sim.calls.clear()
    await sim.click(reminder_id, action)
    assert sim.calls == ["answerCallbackQuery", "GET /api/state", "PUT /api/changes",
                         "editMessageText", "editMessageText"]
    assert sim.answers[-1]["text"] == "正在保存…"
    assert labels(sim.messages[reminder_id]["reply_markup"]) == []
    assert any("已标为" in block["text"] for block in sim.messages[reminder_id]["rich_message"]["blocks"])
    assert labels(sim.messages[live_id]["reply_markup"])[1][1] == "已处理(1)▾"
    assert item[status] and item["important"]
    assert not (item["skip"] and item["done"])
    if kind == "task":
        assert item["completedBy"] == "user" and item["reviewRequired"]


async def test_reminder_edit_is_retried_after_restart_without_reapplying_action(simulation):
    sim = simulation(plan(tasks=[task(time="09:30")]))
    await sim.controller.tick()
    reminder_id = sim.sent[-1]
    sim.interrupted_edits.add(reminder_id)
    token = sim.ticket(reminder_id, "✓ 已完成")
    await sim.controller.handle_callback(sim.query(reminder_id, token))
    assert len(sim.puts) == 1 and labels(sim.messages[reminder_id]["reply_markup"])
    sim.restart()
    await sim.controller.handle_callback(sim.query(reminder_id, token))
    await sim.controller.tick()
    assert len(sim.puts) == 1 and labels(sim.messages[reminder_id]["reply_markup"]) == []
    assert not sim.store.pending_edits(sim.controller.scope)


@pytest.mark.parametrize("change", ["done", "skip", "moved", "deleted", None])
async def test_snooze_rereads_at_due_and_sends_only_if_still_pending(simulation, change):
    item = event(time="09:30")
    sim = simulation(plan(events=[item]))
    await sim.controller.tick()
    reminder_id = sim.sent[-1]
    await sim.click(reminder_id, "⏳ 15分后再提醒")
    assert not sim.puts
    assert labels(sim.messages[reminder_id]["reply_markup"]) == []
    assert "15 分钟" in sim.answers[-1]["text"]
    sim.now = at("09:14:59")
    await sim.controller.tick()
    assert len(sim.sent) == 2
    if change == "moved":
        item["date"] = TOMORROW
    elif change == "deleted":
        sim.data["events"].clear()
    elif change is not None:
        item[change] = True
    sim.now = at("09:15")
    sim.calls.clear()
    await sim.controller.tick()
    await sim.controller.tick()
    assert sim.calls.count("GET /api/state") == 2
    assert not sim.store.due_snoozes(sim.controller.scope, sim.now.timestamp())
    assert len(sim.sent) == (3 if change is None else 2)


@pytest.mark.parametrize("conflict", [409, 200])
async def test_work_conflict_is_never_retried_or_overwritten(simulation, conflict):
    item = task(time="09:30", important=True)
    sim = simulation(plan(tasks=[item]))
    sim.conflict = httpx.Response(conflict, json={"conflicts": [{"reason": "changed"}]})
    await sim.controller.tick()
    reminder_id = sim.sent[-1]
    token = sim.ticket(reminder_id, "✓ 已完成")
    await sim.controller.handle_callback(sim.query(reminder_id, token))
    await sim.controller.handle_callback(sim.query(reminder_id, token))
    assert item["done"] is False and len(sim.puts) == 1
    assert "冲突" in sim.messages[sim.sent[-1]]["text"]
    assert "已处理" in sim.answers[-1]["text"]


async def test_works_rejects_stale_item_and_future_base_revision_before_put(simulation):
    item = task()
    sim = simulation(plan(tasks=[item]))
    args = {"ref": "task:t", "expected": fingerprint(item), "base_revision": sim.revision,
            "operation": {"action": "done", "value": True}, "op_id": "a" * 22}
    with pytest.raises(WorksConflict):
        await sim.works.apply(**{**args, "base_revision": sim.revision + 1})
    item["title"] = "其他页面已改名"
    with pytest.raises(WorksConflict):
        await sim.works.apply(**args)
    assert not sim.puts


def test_changes_group_state_and_delete_keeps_shared_subtasks_and_deadlines():
    obsolete = task(sub=["shared"], deadline=TOMORROW, done=True)
    important = event(done=True, important=True)
    data = plan(tasks=[obsolete, task("other", sub=["shared"])], events=[important],
                deadlines=[deadline(taskId="t"), deadline("unlinked", date=TOMORROW)],
                subtasks={"shared": {"text": "共同进度", "done": True}}, orders={TODAY: ["task:t", "event:e"]})
    changes = item_changes(data, "event:e", {"action": "attendance", "value": True})
    assert len(changes) == 1 and changes[0]["path"] == ["events", "e", "$state"]
    assert changes[0]["after"]["value"]["skip"] and not changes[0]["after"]["value"]["done"]
    assert "important" not in changes[0]["after"]["value"]

    with pytest.raises(WorksError, match="已放弃"):
        item_changes(plan(tasks=[task(abandoned=True)]), "task:t", {"action": "done", "value": True})
    with pytest.raises(WorksError, match="本次不去"):
        item_changes(plan(events=[event(skip=True)]), "event:e", {"action": "done", "value": True})
    with pytest.raises(WorksError, match="确认"):
        item_changes(data, "task:t", {"action": "delete"})

    deleted = item_changes(data, "task:t", {"action": "delete", "confirmed": True})
    assert {tuple(change["path"]) for change in deleted} == {
        ("tasks", "t"), ("deadlines", "d", "taskId"), ("deadlines", "d", "resolved"),
        ("settings", "dayOrder", TODAY),
    }
    assert deleted[0]["before"]["value"]["sub"] == ["shared"]
    assert deleted[1]["after"] == {"exists": True, "value": None}
    assert deleted[2]["after"]["value"] is True
    assert deleted[3]["after"]["value"] == ["event:e"]


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_morning_persists_one_slot_across_restart(simulation, ambiguous):
    sim = simulation(plan(tasks=[task()]), when="09:45:59")
    sim.uncertain_delivery = ambiguous
    await sim.controller.tick()
    sim.restart()
    await sim.controller.tick()
    row = sim.store.db.execute("SELECT slot, state FROM ag_deliveries").fetchone()
    assert row == (f"daily:{TODAY}", "uncertain" if ambiguous else "sent")
    assert len(sim.sent) == 1


@pytest.mark.parametrize("failures,expected,attempts", [
    ([httpx.ConnectError], "sent", 2),
    ([httpx.ConnectTimeout], "sent", 2),
    ([httpx.PoolTimeout], "sent", 2),
    ([httpx.ConnectError] * 4, "failed", 3),
    ([429], "sent", 1),
    ([503], "uncertain", 1),
    ([403], "failed", 1),
])
async def test_reminder_retries_only_transient_failures_up_to_limit(simulation, failures, expected, attempts):
    sim = simulation(plan(events=[event(time="09:30")]), when="09:10", daily_hour=8)
    sim.send_failures = failures[:]
    for _ in range(5):
        await sim.controller.tick()
        sim.now += timedelta(seconds=6)
        sim.restart()
    state = sim.store.db.execute("SELECT state, attempts FROM ag_deliveries WHERE slot LIKE 'reminder:%'").fetchone()
    assert state == (expected, attempts)
    assert sim.calls.count("sendRichMessage") == attempts + failures.count(429)


async def test_lost_reminder_receipt_stays_uncertain_across_ticks_and_restart(simulation, caplog):
    sim = simulation(plan(events=[event(time="09:30")]), when="09:10", daily_hour=8)
    sim.uncertain_delivery = True
    await sim.controller.tick()
    sim.uncertain_delivery = False
    for _ in range(4):
        sim.now += timedelta(seconds=30)
        sim.restart()
        await sim.controller.tick()
    assert len(sim.sent) == 1
    assert sim.store.db.execute("SELECT state, retry_at FROM ag_deliveries").fetchone() == ("uncertain", None)
    assert "reason=ReadTimeout http_status=None state=uncertain" in caplog.text


async def test_prior_retry_without_confirmed_non_delivery_is_not_replayed(simulation, caplog):
    sim = simulation(plan(events=[event(time="09:30")]), when="09:10", daily_hour=8)
    sim.uncertain_delivery = True
    await sim.controller.tick()
    with sim.store.db:
        sim.store.db.execute("PRAGMA user_version = 0")
        sim.store.db.execute("UPDATE ag_deliveries SET state='retry', retry_at=?", (sim.now.timestamp(),))
    sim.uncertain_delivery = False
    sim.restart()
    sim.now += timedelta(seconds=30)
    await sim.controller.tick()
    assert len(sim.sent) == 1
    assert sim.store.db.execute("SELECT state FROM ag_deliveries").fetchone() == ("uncertain",)
    assert "reason=legacy_retry_unconfirmed count=1" in caplog.text


@pytest.mark.parametrize("receipt,state", [
    ({"chat": None, "message_thread_id": None, "rich_message": None}, "sent"),
    ({"chat": {"id": 7}}, "uncertain"),
    ({"message_thread_id": 1}, "uncertain"),
])
async def test_receipt_tickets_use_message_id_and_reject_wrong_destination(simulation, receipt, state):
    sim = simulation(plan(events=[event(time="09:30")]), when="09:10", daily_hour=8)
    sim.receipt_overrides = receipt
    await sim.controller.tick()
    message, = sim.sent
    token = sim.ticket(message, "✓ 已完成")
    stored = sim.store.ticket(sim.controller.scope, message, token, sim.now.timestamp())
    assert (stored is not None) == (state == "sent")
    assert sim.store.db.execute("SELECT state FROM ag_deliveries").fetchone() == (state,)


@pytest.mark.parametrize("lag,sent", [(420, True), (1801, False)])
async def test_snooze_catchup_and_expiry_are_bounded(simulation, caplog, lag, sent):
    sim = simulation(plan(events=[event(time="09:30")]), when="09:10", daily_hour=8)
    await sim.controller.tick()
    await sim.click(sim.sent[-1], "⏳ 15分后再提醒")
    sim.now += timedelta(minutes=15, seconds=lag)
    before = len(sim.sent)
    await sim.controller.tick()
    await sim.controller.tick()
    assert len(sim.sent) == before + int(sent)
    assert not sim.store.due_snoozes(sim.controller.scope, sim.now.timestamp())
    assert ("reason=catchup_elapsed" in caplog.text) is not sent


async def test_interrupted_morning_slot_blocks_a_second_send_after_restart(simulation):
    sim = simulation(plan())
    slot = f"daily:{TODAY}"
    assert sim.store.reserve(sim.controller.scope, slot, sim.now.timestamp())
    sim.restart()
    await sim.controller.tick()
    assert sim.store.db.execute("SELECT state FROM ag_deliveries WHERE slot=?", (slot,)).fetchone() == ("uncertain",)
    assert not sim.sent


async def test_morning_window_ends_and_yesterdays_card_is_never_edited(simulation):
    sim = simulation(plan(tasks=[task()]), when="09:46")
    await sim.controller.tick()
    assert not sim.sent
    sim.now = at("23:59:50")
    await sim.controller.handle_message("day", update_id=1)
    old = sim.sent[0]
    token = sim.ticket(old, "刷新")
    sim.now = at("00:00:01", TOMORROW)
    sim.data["tasks"][0]["title"] = "改了昨天"
    sim.calls.clear()
    await sim.controller.tick()
    await sim.controller.handle_callback(sim.query(old, token))
    assert "过期" in sim.answers[-1]["text"]
    assert "editMessageText" not in sim.calls
    assert sim.store.live(sim.controller.scope, TODAY) is None


async def test_live_sync_dedup_ticket_keepalive_and_missing_message(simulation):
    sim = simulation(plan(tasks=[task(), task("tomorrow", date=TOMORROW)]), when="00:00")
    await sim.controller.handle_message("day", update_id=1)
    message_id = sim.sent[0]
    original = sim.ticket(message_id, "刷新")
    sim.data["tasks"][1]["title"] = "无须刷新"
    sim.now = at("17:59:59")
    await sim.controller.tick()
    assert "editMessageText" not in sim.calls
    sim.now = at("18:00")
    await sim.controller.tick()
    assert sim.calls.count("editMessageText") == 1
    assert original != sim.ticket(message_id, "刷新")
    sim.deleted.add(message_id)
    sim.data["tasks"][0]["title"] = "刷新遇到已删除消息"
    await sim.controller.tick()
    await sim.controller.tick()
    assert sim.calls.count("editMessageText") == 2
    assert sim.store.live(sim.controller.scope, TODAY) is None


async def test_archive_retries_without_resending_to_telegram(simulation):
    attempts = []

    async def deliver(key, body):
        attempts.append((key, body))
        return len(attempts) == 2

    sim = simulation(plan(tasks=[task(title="<真实的标题>")]), archive=deliver)
    await sim.controller.tick()
    for _ in range(3):
        await sim.controller._flush_archive()
    assert len(sim.sent) == 1 and attempts[0] == attempts[1] and len(attempts) == 2
    assert attempts[0][0].endswith(f"daily:{TODAY}") and "<真实的标题>" in attempts[0][1]


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:4173", "http://128.0.0.1:4173", "http://127.0.0.1.example.org",
    "http://user@127.0.0.1:4173", "http://127.0.0.1:4173/api/state", "http://127.0.0.1:4173?",
])
def test_works_rejects_non_loopback_or_non_origin_url(url):
    with pytest.raises(ValueError, match="loopback"):
        WorksClient(url)


async def test_works_client_disables_environment_proxy_and_redirects(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://example.invalid:8080")
    seen = []

    def response(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://example.invalid/api/state"})

    client = WorksClient("http://localhost:4173", transport=httpx.MockTransport(response))
    try:
        assert not client._http.trust_env
        with pytest.raises(WorksError):
            await client.read()
    finally:
        await client.aclose()
    assert seen == ["http://127.0.0.1:4173/api/state"]


def test_escaped_day_week_and_detail_use_one_card_budget():
    long = "<&😀" * 3000
    children = {str(i): {"done": False, "text": long} for i in range(30)}
    data = plan(events=[event(str(i), title=long, location=long, sub=list(children), notes=long) for i in range(11)],
                subtasks=children)
    for view in (day_view(TODAY), {"mode": "week", "date": TODAY},
                 {"mode": "delete", "date": TODAY, "ref": "event:0", "back": day_view(TODAY)}):
        card, _ = snapshot_render(data, view, rich=False)
        assert len(card.html.encode("utf-16-le")) <= 8192
        assert len(card.plain.encode("utf-16-le")) <= 8192
        if view["mode"] == "delete":
            assert "删除这条安排？" in card.plain


async def test_bad_clock_does_not_stop_reminders_and_snooze_read_failure_keeps_ticket(simulation, monkeypatch):
    sim = simulation(plan(events=[event("bad", time="25:88"), event(time="09:30")]))
    await sim.controller.tick()
    assert len(sim.sent) == 2
    message_id = sim.sent[-1]
    token = sim.ticket(message_id, "⏳ 15分后再提醒")

    async def fail():
        raise WorksError("读取失败")

    with monkeypatch.context() as patch:
        patch.setattr(sim.works, "read", fail)
        await sim.controller.handle_callback(sim.query(message_id, token))
    assert sim.controller._ticket(message_id, token)
    await sim.controller.handle_callback(sim.query(message_id, token))
    assert not sim.controller._ticket(message_id, token)
    assert len(sim.store.due_snoozes(sim.controller.scope, at("09:16").timestamp())) == 1
