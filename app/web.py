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


_cfg_cache: dict = {"at": 0.0, "cfg": None}


def _cfg() -> dict:
    """Настройки для шаблонов (кэш на пару секунд — список чатов вызывает это на каждый чат)."""
    import time

    from .db import SessionLocal
    from .settings_store import get_settings

    if time.monotonic() - _cfg_cache["at"] > 3 or _cfg_cache["cfg"] is None:
        with SessionLocal() as db:
            _cfg_cache["cfg"], _cfg_cache["at"] = get_settings(db), time.monotonic()
    return _cfg_cache["cfg"]


def _legacy(chat) -> bool:
    from .services import legacy_chat
    return legacy_chat(chat, _cfg())


def _static_v(name: str) -> str:
    """Версия статического файла по времени изменения — браузер не держит старый CSS/JS после обновления."""
    try:
        return str(int((Path(__file__).parent / "static" / name).stat().st_mtime))
    except OSError:
        return "1"


def _form_fields(cfg: dict) -> list[dict]:
    from .services import form_fields

    return form_fields(cfg)


def _review_count() -> int:
    from .images import review_count

    try:
        return review_count()
    except Exception:  # noqa: BLE001 — счётчик в меню не должен ронять страницу
        return 0


templates.env.globals.update(ORDER_STATUSES=ORDER_STATUSES, CHAT_MODES=CHAT_MODES, ROLES=ROLES, dry_run=_dry_run,
                             review_count=_review_count, form_fields=_form_fields,
                             static_v=_static_v,
                             legacy=_legacy)


def render(request: Request, name: str, **ctx):
    ctx.setdefault("user", getattr(request.state, "user", None))
    flash = request.session.pop("flash", None) if "session" in request.scope else None
    ctx.setdefault("flash", flash)
    return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, text: str, kind: str = "ok") -> None:
    request.session["flash"] = {"text": text, "kind": kind}
