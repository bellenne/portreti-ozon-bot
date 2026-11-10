"""Напоминания «зависшим» клиентам: бот спросил, клиент молчит.

Работает только для чатов, где бот собирает данные (заказ «Новый» / «Сбор данных»), последнее сообщение —
от магазина и клиент не отвечает дольше заданного времени. В напоминании — что именно осталось прислать
или ответить. После последнего напоминания чат помечается для менеджера.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from . import schedule, services
from .db import SessionLocal
from .models import Chat, Order, utcnow
from .ozon import parse_dt

log = logging.getLogger(__name__)

# отправления Ozon, по которым ещё есть смысл собирать данные
ACTIVE_OZON = {"", "awaiting_registration", "awaiting_approve", "awaiting_packaging", "awaiting_deliver",
               "acceptance_in_progress"}


def client_todo(order: Order, cfg: dict) -> list[str]:
    """Что осталось сделать клиенту — понятными ему словами (вопросы анкеты, а не названия полей)."""
    bot = cfg["bot"]
    todo = []
    min_photos = int(bot.get("min_photos", 1) or 0)
    if services.photos_count(order) < min_photos:
        todo.append("Прислать сюда в чат фото для портрета")
    elif bot.get("confirm_all_photos") and min_photos and not order.photos_done:
        todo.append("Подтвердить, что все фото отправлены")
    for f in bot.get("fields", []):
        if f.get("required") and not services.field_filled((order.details or {}).get(f["key"])):
            todo.append(f.get("question") or f["label"])
    if bot.get("ask_layout_approval", True) and order.layout_approval is None:
        todo.append("Нужно ли перед печатью согласовать с вами макет?")
    return todo


def _in_window(cfg: dict) -> bool:
    b = cfg["bot"]
    start, end = schedule._hm(b.get("reminder_from"), "10:00"), schedule._hm(b.get("reminder_to"), "20:00")
    now = schedule.to_local(cfg, utcnow()).time()
    return start <= now < end


def due(chat: Chat, cfg: dict) -> bool:
    """Пора ли напомнить в этом чате."""
    b = cfg["bot"]
    order = chat.order
    if chat.mode != "bot" or not order or order.status not in ("new", "collecting"):
        return False
    if services.legacy_chat(chat, cfg):
        return False
    if not (chat.is_test or b.get("enabled")) or (order.ozon_status or "") not in ACTIVE_OZON:
        return False
    if chat.reminders_sent >= int(b.get("reminder_max", 3) or 0):
        return False
    talk = [m for m in chat.messages if m.author != "system"]
    if not talk or talk[-1].author != "bot":
        # напоминаем только о вопросе, который задал сам бот: если последним писал клиент, менеджер
        # или старый бот/сотрудник из кабинета Ozon («Продавец»), напоминание неуместно
        return False
    started = parse_dt(b.get("ignore_before"))
    if started and talk[-1].created_at < started:
        return False  # вопрос задан до включения бота
    since = max(talk[-1].created_at, chat.last_reminder_at or talk[-1].created_at)
    return utcnow() - since >= timedelta(hours=float(b.get("reminder_after_hours", 3) or 3))


def remind(db, cfg: dict, chat: Chat) -> bool:
    b = cfg["bot"]
    todo = client_todo(chat.order, cfg)
    if not todo:
        return False
    first = chat.reminders_sent == 0
    template = (b.get("reminder_message") if first else b.get("reminder_message_repeat")) or b.get("reminder_message")
    text = template.replace("{todo}", "\n".join(f"• {t}" for t in todo))
    services.send_text(db, cfg, chat, text, "bot")
    chat.reminders_sent += 1
    chat.last_reminder_at = utcnow()
    services.add_note(db, chat, f"⏰ Напоминание {chat.reminders_sent} из {int(b.get('reminder_max', 3))}: "
                                "клиент не отвечает")
    if chat.reminders_sent >= int(b.get("reminder_max", 3) or 0):
        chat.needs_attention = True
        chat.handoff_reason = "клиент не отвечает на напоминания"
    db.commit()
    return True


def process(cfg: dict) -> int:
    """Вызывается воркером: рассылает напоминания, если пора."""
    if not cfg["bot"].get("reminders_enabled") or not _in_window(cfg):
        return 0
    sent = 0
    with SessionLocal() as db:
        ids = [c.id for c in db.query(Chat.id).join(Order, Chat.order_id == Order.id)
               .filter(Chat.mode == "bot", Order.status.in_(["new", "collecting"])).all()]
    for cid in ids:
        with SessionLocal() as db:
            chat = db.get(Chat, cid)
            if chat and due(chat, cfg):
                try:
                    sent += remind(db, cfg, chat)
                except Exception:  # noqa: BLE001
                    log.exception("Напоминание в чат %s не отправлено", cid)
    if sent:
        log.info("Отправлено напоминаний: %s", sent)
    return sent
