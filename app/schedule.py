"""Рабочее время менеджеров: когда они на связи и как считать срок согласования макета.

Время в БД — UTC без зоны; расписание задаётся в часовом поясе магазина («Настройки → Общие»).
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .models import utcnow

DAY_NAMES = {1: "пн", 2: "вт", 3: "ср", 4: "чт", 5: "пт", 6: "сб", 7: "вс"}
DAY_ACC = {1: "в понедельник", 2: "во вторник", 3: "в среду", 4: "в четверг", 5: "в пятницу", 6: "в субботу",
           7: "в воскресенье"}


def _tz(cfg: dict) -> ZoneInfo:
    try:
        return ZoneInfo(cfg["general"].get("timezone") or "Europe/Moscow")
    except Exception:  # noqa: BLE001
        return ZoneInfo("Europe/Moscow")


def _hm(value: str, default: str) -> time:
    try:
        h, m = (value or default).split(":")
        return time(int(h), int(m))
    except (ValueError, AttributeError):
        h, m = default.split(":")
        return time(int(h), int(m))


def _cfg(cfg: dict) -> tuple[time, time, set[int]]:
    g = cfg["general"]
    start, end = _hm(g.get("work_start"), "09:00"), _hm(g.get("work_end"), "18:00")
    days = {int(d) for d in (g.get("work_days") or [1, 2, 3, 4, 5]) if str(d).isdigit() and 1 <= int(d) <= 7}
    if end <= start:
        end = time(23, 59)
    return start, end, days or {1, 2, 3, 4, 5}


def to_local(cfg: dict, utc_dt: datetime) -> datetime:
    return utc_dt.replace(tzinfo=timezone.utc).astimezone(_tz(cfg))


def to_utc(local_dt: datetime) -> datetime:
    return local_dt.astimezone(timezone.utc).replace(tzinfo=None)


def is_work_time(cfg: dict, utc_dt: datetime | None = None) -> bool:
    start, end, days = _cfg(cfg)
    loc = to_local(cfg, utc_dt or utcnow())
    return loc.isoweekday() in days and start <= loc.time() < end


def next_work_start(cfg: dict, utc_dt: datetime | None = None) -> datetime:
    """Ближайшее начало рабочего времени (локальное время). Если сейчас рабочее — текущий момент."""
    start, end, days = _cfg(cfg)
    loc = to_local(cfg, utc_dt or utcnow())
    if loc.isoweekday() in days and start <= loc.time() < end:
        return loc
    day = loc if loc.time() < start else loc + timedelta(days=1)
    for _ in range(8):
        if day.isoweekday() in days:
            return day.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        day += timedelta(days=1)
    return loc


def add_work_hours(cfg: dict, utc_dt: datetime, hours: float) -> datetime:
    """Момент, когда пройдёт `hours` рабочих часов начиная с utc_dt (нерабочее время не считается)."""
    start, end, days = _cfg(cfg)
    left = timedelta(hours=hours)
    cur = next_work_start(cfg, utc_dt)
    for _ in range(400):
        day_end = cur.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
        if cur + left <= day_end:
            return to_utc(cur + left)
        left -= day_end - cur
        cur = next_work_start(cfg, to_utc(day_end))
    return to_utc(cur + left)


def schedule_text(cfg: dict) -> str:
    start, end, days = _cfg(cfg)
    d = sorted(days)
    if d == list(range(d[0], d[-1] + 1)) and len(d) > 1:
        span = f"{DAY_NAMES[d[0]]}–{DAY_NAMES[d[-1]]}"
    else:
        span = ", ".join(DAY_NAMES[x] for x in d)
    return f"{span} с {start:%H:%M} до {end:%H:%M}".replace(" 0", " ")


def human_when(cfg: dict, local_dt: datetime, prep: str = "в") -> str:
    """«сегодня в 15:30», «завтра в 9:00», «в понедельник в 9:00», «12.11 в 9:00»."""
    now = to_local(cfg, utcnow())
    hhmm = f"{local_dt:%H:%M}".lstrip("0") if local_dt.hour >= 10 else f"{local_dt.hour}:{local_dt:%M}"
    delta = (local_dt.date() - now.date()).days
    if delta == 0:
        day = "сегодня"
    elif delta == 1:
        day = "завтра"
    elif delta < 7:
        day = DAY_ACC[local_dt.isoweekday()]
    else:
        day = f"{local_dt:%d.%m}"
    return f"{day} {prep} {hhmm}"


def manager_back_text(cfg: dict) -> str:
    return human_when(cfg, next_work_start(cfg), "с")


def deadline_text(cfg: dict, deadline_utc: datetime) -> str:
    return human_when(cfg, to_local(cfg, deadline_utc), "до")


def offhours_reason(cfg: dict) -> str:
    """«Рабочий день менеджера закончился» / «…ещё не начался» / «Сегодня у менеджера выходной»."""
    start, end, days = _cfg(cfg)
    loc = to_local(cfg, utcnow())
    if loc.isoweekday() not in days:
        return "Сегодня у менеджера выходной"
    return "Рабочий день менеджера ещё не начался" if loc.time() < start else "Рабочий день менеджера закончился"
