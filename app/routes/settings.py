import re
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .. import images, mes, services
from ..db import get_db
from ..llm import LLMClient, LLMError, extract_json
from ..models import User, utcnow
from ..ozon import OzonError
from ..security import require_admin
from ..settings_store import IMAGE_MODELS, get_settings, save_section
from ..web import flash, render, set_timezone

router = APIRouter(prefix="/settings")

TABS = {"ozon": "Ozon", "llm": "ИИ-модель", "bot": "Бот и анкета", "images": "Воркер изображений", "mes": "MES", "general": "Общие"}


def _takeover(value: str, cfg: dict) -> str:
    """Дата переезда из поля datetime-local (время магазина) → ISO UTC."""
    from datetime import datetime

    from .. import schedule
    if not value:
        return ""
    try:
        local = datetime.fromisoformat(value).replace(tzinfo=schedule._tz(cfg))
    except ValueError:
        return ""
    return schedule.to_utc(local).isoformat()


def _hours(value: str, default: float = 6) -> float:
    try:
        return max(0.5, float(str(value).replace(",", ".")))
    except ValueError:
        return default


def _lines(value: str) -> list[str]:
    return [x.strip() for x in re.split(r"[\n,;]+", value or "") if x.strip()]


def _lines_keep(value: str) -> list[str]:
    return [x.strip() for x in (value or "").splitlines() if x.strip()]


def _int(v, default: int) -> int:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


@router.get("")
def settings_page(request: Request, tab: str = "ozon", admin: User = Depends(require_admin),
                  db: Session = Depends(get_db)):
    if tab not in TABS:
        tab = "ozon"
    cfg = get_settings(db)
    if not cfg["ozon"].get("webhook_token"):
        save_section(db, "ozon", {"webhook_token": secrets.token_urlsafe(16)})
        cfg = get_settings(db)
    if not cfg["images"].get("worker_api_key"):
        save_section(db, "images", {"worker_api_key": secrets.token_urlsafe(32)})
        cfg = get_settings(db)
    webhook_url = str(request.base_url).rstrip("/") + "/ozon/push/" + cfg["ozon"]["webhook_token"]
    return render(request, "settings.html", cfg=cfg, tab=tab, tabs=TABS, webhook_url=webhook_url,
                  image_models=IMAGE_MODELS, poll_url=images.poll_url(cfg), worker_seen=images.WORKER_SEEN,
                  image_problems=images.config_problems(cfg), mes_problems=mes.configured(cfg),
                  takeover_local=_takeover_local(cfg))


def _takeover_local(cfg: dict) -> str:
    from .. import schedule
    from ..ozon import parse_dt
    t = parse_dt(cfg["bot"].get("takeover_from"))
    return schedule.to_local(cfg, t).strftime("%Y-%m-%dT%H:%M") if t else ""


@router.post("/{section}")
async def settings_save(section: str, request: Request, admin: User = Depends(require_admin),
                        db: Session = Depends(get_db)):
    form = await request.form()
    cfg = get_settings(db)
    cur = cfg.get(section)
    if cur is None:
        return RedirectResponse("/settings", status_code=303)
    g = lambda k, d="": str(form.get(k, d)).strip()  # noqa: E731
    b = lambda k: form.get(k) == "1"  # noqa: E731

    if section == "ozon":
        values = {
            "client_id": g("client_id"),
            "base_url": g("base_url") or "https://api-seller.ozon.ru",
            "poll_enabled": b("poll_enabled"),
            "poll_interval": max(5, _int(form.get("poll_interval"), 20)),
            "orders_sync_enabled": b("orders_sync_enabled"),
            "orders_sync_interval": max(60, _int(form.get("orders_sync_interval"), 300)),
            "orders_days": max(1, _int(form.get("orders_days"), 14)),
            "product_filter": _lines(g("product_filter")),
            "mark_read": b("mark_read"),
            "webhook_enabled": b("webhook_enabled"),
            "dry_run": b("dry_run"),
            "link_via_start_chat": b("link_via_start_chat"),
        }
        if g("api_key"):
            values["api_key"] = g("api_key")
    elif section == "llm":
        try:
            temperature = float(g("temperature", "0.3").replace(",", "."))
        except ValueError:
            temperature = 0.3
        values = {
            "base_url": g("base_url"),
            "model": g("model"),
            "temperature": temperature,
            "max_tokens": max(100, _int(form.get("max_tokens"), 700)),
            "timeout": max(10, _int(form.get("timeout"), 120)),
            "history_messages": max(4, _int(form.get("history_messages"), 24)),
            "json_mode": b("json_mode"),
            "disable_thinking": b("disable_thinking"),
        }
        if g("api_key"):
            values["api_key"] = g("api_key")
        if form.get("clear_api_key") == "1":
            values["api_key"] = ""
    elif section == "bot":
        fields = []
        keys = form.getlist("f_key")
        labels = form.getlist("f_label")
        questions = form.getlist("f_question")
        required = set(form.getlist("f_required"))
        seen = set()
        for i, key in enumerate(keys):
            key = re.sub(r"[^a-z0-9_]", "", str(key).strip().lower())
            label = str(labels[i]).strip() if i < len(labels) else ""
            if not key or key in seen or not label:
                continue
            seen.add(key)
            fields.append({"key": key, "label": label,
                           "question": str(questions[i]).strip() if i < len(questions) else label,
                           "required": str(i) in required})
        values = {
            "enabled": b("enabled"),
            # при включении бота старые сообщения не обрабатываем
            "ignore_before": (cur.get("ignore_before") if cur.get("enabled") and b("enabled")
                              else (utcnow().isoformat() if b("enabled") else "")),
            "takeover_from": _takeover(g("takeover_from"), cfg),
            "shop_name": g("shop_name"),
            "shop_info": g("shop_info"),
            "product_info": g("product_info"),
            "min_photos": max(0, _int(form.get("min_photos"), 1)),
            "confirm_all_photos": b("confirm_all_photos"),
            "fields": fields,
            "ask_layout_approval": b("ask_layout_approval"),
            "debounce_seconds": max(0, _int(form.get("debounce_seconds"), 15)),
            "max_bot_replies": max(1, _int(form.get("max_bot_replies"), 40)),
            "handoff_keywords": _lines(g("handoff_keywords")),
            "greeting": g("greeting"),
            "handoff_message": g("handoff_message"),
            "offhours_message": g("offhours_message"),
            "multi_to_manager": b("multi_to_manager"),
            "proportion_notice_enabled": b("proportion_notice_enabled"),
            "proportion_message": g("proportion_message"),
            "reminders_enabled": b("reminders_enabled"),
            "reminder_after_hours": _hours(g("reminder_after_hours"), 3),
            "reminder_max": max(0, _int(form.get("reminder_max"), 3)),
            "reminder_from": g("reminder_from") or "10:00",
            "reminder_to": g("reminder_to") or "20:00",
            "reminder_message": g("reminder_message"),
            "reminder_message_repeat": g("reminder_message_repeat"),
            "complete_message": g("complete_message"),
            "moderation_wait_hours": max(1, _int(form.get("moderation_wait_hours"), 6)),
            "max_blocked_photos": max(1, _int(form.get("max_blocked_photos"), 3)),
            "photo_blocked_message": g("photo_blocked_message"),
            "auto_start_chat": b("auto_start_chat"),
            "extra_rules": g("extra_rules"),
        }
    elif section == "images":
        model = g("model")
        values = {
            "enabled": b("enabled"),
            "public_base_url": g("public_base_url").rstrip("/"),
            "model": model if model in IMAGE_MODELS else "seedream-5-0-lite",
            "prompt_mode": "vision" if g("prompt_mode") == "vision" else "direct",
            "prompt_template": g("prompt_template")[:4000],
            "correction_template": g("correction_template")[:4000],
            "auto_correction": b("auto_correction"),
            "rewrite_wishes": b("rewrite_wishes"),
            "auto_as_is": b("auto_as_is"),
            "as_is_photo_px": max(100, _int(form.get("as_is_photo_px"), 2500)),
            "as_is_layout_px": max(100, _int(form.get("as_is_layout_px"), 3500)),
            "as_is_max_crop": max(0, min(50, _int(form.get("as_is_max_crop"), 8))),
            "wishes_prompt": g("wishes_prompt")[:4000],
            "max_corrections": max(0, _int(form.get("max_corrections"), 3)),
            "sizes": [x for x in _lines_keep(g("sizes")) if "=" in x],
            "default_size": g("default_size") or "30x40",
            "auto_generate": b("auto_generate"),
            "auto_send_layout": b("auto_send_layout"),
            "auto_place_without_approval": b("auto_place_without_approval"),
            "layout_message": g("layout_message"),
            "approval_hours": _hours(g("approval_hours")),
            "auto_print_on_timeout": b("auto_print_on_timeout"),
            "timeout_message": g("timeout_message"),
            "approved_message": g("approved_message"),
            "print_ext": g("print_ext") if g("print_ext") in (".jpg", ".png", ".tif") else ".jpg",
        }
        if form.get("regenerate_key") == "1":
            values["worker_api_key"] = secrets.token_urlsafe(32)
    elif section == "mes":
        values = {
            "enabled": b("enabled"),
            "base_url": g("base_url").rstrip("/") or "https://customcraft-mes.ru",
            "shop_id": max(0, _int(form.get("shop_id"), 0)),
            "source": "wb" if g("source") == "wb" else "ozon",
            "item_prefix": re.sub(r"[^\w\-]", "", g("item_prefix")) or "portreti",
            "timeout": max(5, _int(form.get("timeout"), 30)),
        }
        if g("token"):
            values["token"] = g("token")
    elif section == "general":
        import re as _re
        hm = lambda k, d: g(k) if _re.fullmatch(r"\d{1,2}:\d{2}", g(k)) else d  # noqa: E731
        values = {"timezone": g("timezone") or "Europe/Moscow", "work_start": hm("work_start", "09:00"),
                  "work_end": hm("work_end", "18:00"),
                  "work_days": sorted({int(d) for d in form.getlist("work_days") if str(d).isdigit()}) or [1, 2, 3, 4, 5]}
        set_timezone(values["timezone"])
    else:
        values = {}
    save_section(db, section, values)
    flash(request, "Настройки сохранены")
    return RedirectResponse(f"/settings?tab={section}", status_code=303)


@router.post("/test/ozon")
def test_ozon(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    cfg = get_settings(db)
    try:
        client = services.ozon_client(cfg)
        chats = client.chat_list(limit=5)
        msg = f"Чаты: OK (получено {len(chats['chats'])})."
        try:
            p = client.fbs_postings(utcnow() - timedelta(days=3), utcnow(), limit=5)
            msg += f" Отправления FBS: OK ({len(p['postings'])} за 3 дня)."
        except OzonError as e:
            msg += f" Отправления FBS: ошибка — {e}"
        return {"ok": True, "message": msg}
    except OzonError as e:
        return {"ok": False, "message": str(e)}


@router.post("/test/llm")
def test_llm(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    cfg = get_settings(db)
    try:
        client = LLMClient(cfg["llm"])
        raw = client.chat([
            {"role": "system", "content": "Отвечай только JSON."},
            {"role": "user", "content": 'Верни JSON {"reply": "<поздоровайся с клиентом одним предложением>"}'},
        ])
        try:
            reply = extract_json(raw).get("reply", raw)
        except ValueError:
            reply = raw
        return {"ok": True, "message": f"Модель ответила: {str(reply)[:300]}"}
    except LLMError as e:
        return {"ok": False, "message": str(e)}
