"""Общие объекты веб-слоя: шаблоны и фильтры."""
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates

from .models import CHAT_MODES, ORDER_STATUSES, ROLES

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

_tz = {"value": ZoneInfo("Europe/Moscow")}


def set_timezone(name: str) -> None:
    try:
        _tz["value"] = ZoneInfo(name)
    except Exception:  # noqa: BLE001
        pass


def fmt_dt(value: datetime | None, fmt: str = "%d.%m.%Y %H:%M") -> str:
    if not value:
        return "—"
    return value.replace(tzinfo=timezone.utc).astimezone(_tz["value"]).strftime(fmt)


templates.env.filters["dt"] = fmt_dt
def _dry_run() -> bool:
    from .db import SessionLocal
    from .settings_store import get_settings

    with SessionLocal() as db:
        return bool(get_settings(db)["ozon"].get("dry_run"))


templates.env.globals.update(ORDER_STATUSES=ORDER_STATUSES, CHAT_MODES=CHAT_MODES, ROLES=ROLES, dry_run=_dry_run)


def render(request: Request, name: str, **ctx):
    ctx.setdefault("user", getattr(request.state, "user", None))
    flash = request.session.pop("flash", None) if "session" in request.scope else None
    ctx.setdefault("flash", flash)
    return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, text: str, kind: str = "ok") -> None:
    request.session["flash"] = {"text": text, "kind": kind}
