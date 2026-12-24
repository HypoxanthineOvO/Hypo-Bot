"""Local-time evidence for family care. Calendar entries are context until verified."""
from datetime import datetime, time, timedelta
import re

from .state import parse_time, question_key
from .works_client.works import LOCAL_ZONE, item_status

PREPARATION = re.compile(
    r"办赛|筹备|评审|预约|预定|报名|填表|填报|登记|联系|教练沟通|草稿|草拟|报名表|问卷|填.*表|备忘|文案|计划|准备|预订|订票|买票|排期|取消|请假|候补|提醒|拟定|安排|申请|打算|可能|想去|想问|什么时候|几点|多久|能不能|是不是|要不要|吗|将要|还没|没有|尚未|没能|没去|没打|未去|别去|不要|要去|如果|假如|[?？]"
)
SPORTS = {
    "普拉提": r"普拉提|pilates", "打球": r"打(?:了|完)?(?:一场|个|会儿)?球|篮球|羽毛球|乒乓|网球|足球|校队训练|球赛",
    "跑步": r"跑步|跑完|跑了\d+公里", "游泳": r"游泳|游完泳", "健身": r"健身", "骑行": r"骑行", "散步": r"散步",
}
MILESTONE = re.compile(r"获奖|交付|答辩通过|毕业(?!论文|设计)|录取|发表|验收通过|顺利完赛|论文接收|论文被接收|拿到奖")
FINISHED = re.compile(r"打完|打了|上完|上了|跑完|游完|结束了|完成了|练完|练了|骑完|回来啦|回来了|(?:去了?|刚)(?:打球|上普拉提|跑步|游泳|健身|骑行|散步)了|散了步")
TRAVEL = re.compile(r"出差|飞往|飞回|航班|飞机|乘机|起飞|列车|返程|回程|高铁|火车|抵达|落地|出发|[→✈]|->|[\u4e00-\u9fff]{2}[-至到][\u4e00-\u9fff]{2}")
CITIES = "上海 北京 南京 武汉 西安 杭州 苏州 深圳 广州 成都 重庆 天津 长沙 合肥 青岛 宁波 厦门 福州 济南 珠海 无锡 郑州 昆明 大连 沈阳 南昌 香港 哈尔滨".split()


def local(stamp):
    return parse_time(stamp).astimezone(LOCAL_ZONE)


def sport(text):
    return next((name for name, pattern in SPORTS.items() if re.search(pattern, text, re.I)), None)


def cities(text, config):
    known = set(CITIES + list(config.member_cities.values()) + [config.city]) - {""}
    return re.findall("|".join(map(re.escape, sorted(known, key=len, reverse=True))), text)


def owner_home(config):
    return config.member_cities.get("本人") or config.member_cities.get("主人") or config.city


def works_context(works, since, at, config, clean):
    _, data = works.plan()
    rows = []
    for section in ("tasks", "events", "deadlines"):
        for item in data[section]:
            if item_status(item) in ("skipped", "abandoned"):
                continue
            title = clean(item.get("title"))
            if not title:
                continue
            day = datetime.fromisoformat(item["date"]).date()
            try:
                start = datetime.combine(day, time.fromisoformat(item.get("time") or "00:00"), LOCAL_ZONE)
                end_day = datetime.fromisoformat(item.get("endDate") or item["date"]).date()
                end = datetime.combine(end_day, time.fromisoformat(item["end"]), LOCAL_ZONE) if item.get("end") else None
                if end and end < start:
                    end += timedelta(days=1)
            except (ValueError, TypeError):
                start, end = datetime.combine(day, time(), LOCAL_ZONE), None
            location = clean(item.get("location") or item.get("place"))
            city = clean(item.get("city"))
            places = cities(title, config) or cities(location, config)
            travel = bool((TRAVEL.search(title) or places and re.search("飞|回|去|前往|—", title))
                          and not PREPARATION.search(title))
            if travel and places:
                city = places[-1]
            elif travel and "返程" in title:
                city = city or owner_home(config)
            if day > at.date() + timedelta(days=5) or (
                (end or start).date() < since.date() and not (travel and day >= at.date() - timedelta(days=14))
            ):
                continue
            rows.append(dict(section=section, title=title, status=item_status(item), date=item["date"],
                             start=start.isoformat(), end=end.isoformat() if end else None,
                             location=location, city=city or (places[-1] if places else ""), travel=travel))
    return sorted(rows, key=lambda r: r["start"])


def locations(config, family, timeline, moment):
    result = {("本人" if k == "主人" else k): v for k, v in config.member_cities.items()}
    if owner_home(config):
        result["本人"] = owner_home(config)
    changes = []
    for row in timeline:
        if row["travel"] and row["city"]:
            changes.append((local(row["start"]), "本人", row["city"]))
    for row in family:
        if row["speaker"] == "assistant":
            continue
        text = row["text"].partition("[引用：")[0].strip()
        if re.search(r"取消|没去|不去|可能|打算|昨天|上周|别|不要|不回|没回|吗|[?？]", text):
            continue
        for clause in re.split(r"[，,。！!；;\n]", text):
            # A city must be the object of this speaker's travel verb, not a nearby place name.
            match = re.match(
                r"^\s*(爸爸|妈妈|爸|妈|我)?(今天|明天|今晚|现在)?(?:已经|刚刚|刚|已|正|要)?"
                r"(?:从[一-龥]{2,4}?)?(?:出差去|出差到|去了|去|飞往|飞回|飞返|飞|回到|回|到了|到|在|抵达|落地)(.+)$",
                clause,
            )
            home = re.fullmatch(
                r"\s*(爸爸|妈妈|爸|妈|我)?(今天|明天|今晚|现在)?(?:已经|刚|已)?(?:回家了?|回来了|到家了)", clause
            )
            action = match or home
            if not action:
                continue
            who = action[1]
            name = who[0] * 2 if who and who != "我" else row["name"]
            when = local(row["at"])
            if action[2] == "明天":
                when = datetime.combine(when.date() + timedelta(days=1), time(), LOCAL_ZONE)
            if home and name in result:
                changes.append((when, name, result[name]))
            elif match:
                dest = cities(match[3], config)
                if dest and match[3].startswith(dest[0]):
                    changes.append((when, name, dest[0]))
    for when, name, city in sorted(changes, key=lambda change: change[0]):
        if when <= moment:
            result[name] = city
    return result


def in_transit(timeline, moment):
    return any(row["travel"] and row["end"] and local(row["start"]) <= moment < local(row["end"])
               for row in timeline)


def activity_topic(text, spoken):
    if PREPARATION.search(text) or (spoken and re.search(
            r"他|她|同学|朋友|爸爸|妈妈|你|别人|同事|室友|队友|据说|听说|没|未|明天|下周|将来|预计|等我|之后再|再去|说[：:]|[“”]", text)):
        return None
    if spoken and not re.search(
        r"^(?:我|刚|今天|昨天|昨晚|前天|已经|早上|上午|下午|晚上|终于|打完|上完|练完|跑完|游完|顺利|成功|普拉提|球打完|去打球|去上普拉提)", text
    ):
        return None
    topic = sport(text)
    if topic:
        return topic if not spoken or FINISHED.search(text) else None
    milestone = MILESTONE.search(text)
    if milestone:
        if not spoken or re.search(r"了|通过|成功|已|刚刚|拿到|顺利|完赛", text):
            return milestone[0]
    if re.search(r"已经抵达|刚到|已到达|落地了|刚落地|顺利抵达", text):
        return "抵达"
    return None


def activity_facts(config, family, spoken, timeline, since, at):
    facts = {}
    for row in timeline:
        topic = activity_topic(row["title"], False)
        if not topic or (row["section"] != "events" and row["status"] != "done"):
            continue
        if row["section"] == "events" and not row["end"]:
            continue
        start = local(row["start"])
        end = local(row["end"]) if row["end"] else start
        if end > at or (end <= since if row["end"] else end.date() < since.date()):
            continue
        if any(
            leg["travel"] and leg["end"] and start < local(leg["end"]) and local(leg["start"]) < end
            for leg in timeline
        ):
            continue
        actual = locations(config, family, timeline, end).get("本人")
        expected = row["city"] or owner_home(config)
        if actual and (not expected or actual != expected):
            continue
        facts[(end.date().isoformat(), topic)] = dict(
            at=end.isoformat(), text=row["title"], evidence="works", date_only=not row["end"]
        )
    for row in reversed(spoken):
        text = row["text"].partition("[引用：")[0]
        topic = activity_topic(text, True)
        if topic == "抵达" and not cities(text, config):
            continue
        if topic:
            stamp = local(row["at"])
            day = stamp.date() - timedelta(days=2 if "前天" in text else 1 if re.search("昨天|昨晚", text) else 0)
            key = day.isoformat(), topic
            previous = facts.get(key)
            occurred = previous["at"] if previous and not previous.get("date_only") else stamp.isoformat()
            facts[key] = dict(at=occurred, text=text, evidence="owner")
    return [dict(row, fact=["activity", day, topic, "本人"]) for (day, topic), row in facts.items()
            if not any(sport(msg["text"]) == topic or topic in msg["text"]
                       for msg in family if msg.get("kind") not in ("news", "push") and local(msg["at"]) >= local(row["at"]))]


def followups(family):
    return [dict(row, fact=["followup", local(row["at"]).date().isoformat(),
                            question_key(row["text"], None), row["name"]])
            for row in family if row["speaker"] == "family_member" and row["text"] and row["text"] != "[补收附件]"
            and not re.fullmatch(r"(好[的呀啊]?|谢谢.*|嗯+|收到|知道了|不用了|会开完了|散会了|到家了)[。！!]*", row["text"])]
