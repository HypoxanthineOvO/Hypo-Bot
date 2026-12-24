"""Fetch only city names and extract actionable, dated changes from forecasts."""
import asyncio
from datetime import datetime, time, timedelta
import json
import logging
import re

import httpx

from .family_evidence import locations, local
from .works_client.works import LOCAL_ZONE

log = logging.getLogger(__name__)
HAZARD = re.compile(r"(?<!无)(?<!没)(?<!不下)(?<!不会下)(?<!没有)[雨雪]|大风|台风|雷暴|冰雹|寒潮|暴降|骤降|大幅升温|明显降温|[6-9]级风")


async def fetch(config, city, transport):
    if config.weather_url:
        url = httpx.URL(config.weather_url).copy_merge_params({"city": city})
        async with httpx.AsyncClient(timeout=3, trust_env=False, transport=transport) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 65536:
                        raise ValueError("forecast too large")
                    body.extend(chunk)
                text = body.decode().strip()
                return json.loads(text) if text.startswith(("{", "[")) else {"summary": text}
    proc = await asyncio.create_subprocess_exec(config.weather_command, "weather", city, "--all",
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise ValueError("weather command failed")
    return json.loads(output)


def signals(text):
    patterns = {"rain": r"雨", "snow": r"雪", "wind": r"风|雷暴|冰雹",
                "cooling": r"下降|降温|寒潮|暴降|骤降", "warming": r"上升|升温"}
    return [key for key, pattern in patterns.items() if re.search(pattern, text)]


def changes(payload, today, clean, baseline=None):
    data = payload.get("data", payload)
    if data.get("summary"):
        summary = clean(data["summary"])
        if HAZARD.search(summary):
            yield data.get("date") or (today + timedelta(days=int("明天" in summary))).isoformat(), summary, None
        return
    forecast = data.get("forecasts", [data])[0]
    previous = None
    for row in sorted(forecast["casts"], key=lambda r: r["date"]):
        day = datetime.fromisoformat(row["date"]).date()
        weather = clean(row.get("dayweather")) + "转" + clean(row.get("nightweather"))
        high = int(row["daytemp"]) if row.get("daytemp") is not None else None
        wind = max((int(n) for field in ("daypower", "nightpower")
                    for n in re.findall(r"\d+", str(row.get(field, "")))), default=0)
        prior = previous[1] if previous and (day - previous[0]).days == 1 else None
        if prior is None and baseline and baseline["day"] == day.isoformat():
            prior = baseline["prior"]
        delta = high - prior if high is not None and prior is not None else 0
        previous = day, high
        if abs(delta) >= 5:
            weather += f"，最高温较前日{'上升' if delta > 0 else '下降'}{abs(delta)}℃"
        if wind >= 6:
            weather += f"，风力达{wind}级"
        if HAZARD.search(weather) or wind >= 6 or abs(delta) >= 5:
            yield day.isoformat(), weather, prior


async def weather_context(config, family, timeline, at, transport, clean, baselines=None):
    if not (config.weather_url or config.weather_command):
        return []
    targets = {}
    for day in (at.date(), at.date() + timedelta(days=1)):
        if day > at.date() and at.hour < 18:
            continue
        morning = datetime.combine(day, time(8), LOCAL_ZONE)
        if at >= morning + timedelta(minutes=41):
            continue
        stops = [morning] + [local(r["start"]) for r in timeline if r["travel"] and r["date"] == day.isoformat()
                             and local(r["start"]) > morning]
        for moment in stops:
            for name, city in locations(config, family, timeline, moment).items():
                if city and re.fullmatch(r"[\u4e00-\u9fff]{2,10}|\d{6}", city):
                    targets.setdefault(city, {}).setdefault(day.isoformat(), set()).add(name)

    async def query(city):
        try:
            async with asyncio.timeout(4):
                data = await fetch(config, city, transport)
            return [dict(fact=["weather", day, "变天", city], members=sorted(targets[city][day]), text=text,
                         prior=prior, signals=signals(text))
                    for day, text, prior in changes(data, at.date(), clean, (baselines or {}).get(city))
                    if day in targets[city]]
        except (TimeoutError, OSError, ValueError, httpx.HTTPError, httpx.InvalidURL, KeyError,
                IndexError, AttributeError, TypeError) as exc:
            log.warning("family weather unavailable (%s)", type(exc).__name__)
            return []

    return [item for group in await asyncio.gather(*(query(city) for city in targets)) for item in group]
