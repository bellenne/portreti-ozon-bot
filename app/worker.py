"""Фоновый воркер: синхронизация с Ozon и запуск бота по новым сообщениям."""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import timedelta

from sqlalchemy import func
from sqlalchemy.orm import load_only

from . import agent, images, mes, reminders, services
from .db import SessionLocal
from .models import Attachment, Chat, Message, Order, price_amount, utcnow
from .ozon import OzonError, parse_dt
from .settings_store import get_settings

log = logging.getLogger(__name__)

STATUS: dict = {
    "running": False,
    "last_chats_sync": None,
    "last_orders_sync": None,
    "last_bot_run": None,
    "last_error": "",
    "last_error_at": None,
}

def _author(user_type: str) -> str:
    t = user_type.lower()
    if "customer" in t or "buyer" in t:
        return "customer"
    if "seller" in t:
        return "seller"
    return "support"


def _set_error(msg: str) -> None:
    STATUS["last_error"] = msg
    STATUS["last_error_at"] = utcnow()
    log.warning(msg)


# ---------- чаты Ozon ----------

def _store_ozon_message(db, chat: Chat, m: dict, cfg: dict) -> Message | None:
    author = _author(m["user_type"])
    exists = db.query(Message.id).filter_by(chat_id=chat.id, ozon_message_id=m["message_id"]).first()
    if exists:
        return None
    if author == "seller":
        # Наше же сообщение, отправленное через API: привязываем id, а не дублируем
        since = (m["created_at"] or utcnow()) - timedelta(minutes=30)
        local = (db.query(Message)
                 .filter(Message.chat_id == chat.id, Message.ozon_message_id.is_(None),
                         Message.author.in_(["bot", "manager"]), Message.created_at >= since,
                         Message.send_status != "dry_run")
                 .order_by(Message.id).all())
        for loc in local:
            if (" ".join((loc.text or "").split()) == " ".join((m["text"] or "").split())
                    or (not m["text"] and loc.attachments)):
                loc.ozon_message_id = m["message_id"]
                return None
    msg = Message(chat_id=chat.id, ozon_message_id=m["message_id"], author=author, text=m["text"] or "",
                  created_at=m["created_at"] or utcnow(), raw=m["raw"])
    db.add(msg)
    db.flush()
    mod = m.get("moderation", "")
    for url in m["files"]:
        db.add(Attachment(message_id=msg.id, order_id=chat.order_id, url=url,
                          is_client_photo=author == "customer", moderation=mod,
                          moderation_since=utcnow() if mod == "pending" else None))
    if mod == "pending" and m["files"]:
        services.add_note(db, chat, f"🕓 Ozon скрыл {len(m['files'])} фото на время проверки — скачаем, "
                                    "когда проверка закончится")
    db.flush()
    db.refresh(msg)
    services.touch_chat(chat, msg)

    ctx = m.get("context") or {}
    order_number = ctx.get("order_number") or ctx.get("posting_number")
    if not chat.order or not chat.order.posting_number:
        for number in [order_number] + ORDER_NO_RE.findall(m["text"] or "" if author == "customer" else ""):
            if number and services.link_chat_to_posting(db, chat, str(number)):
                break
    services.classify_chat(chat, services.portrait_skus(db, cfg))
    sku = str(ctx.get("sku") or "")
    flt = product_filter(cfg)
    order_ok = bool(chat.order and chat.order.posting_number)  # заказ загружен — значит прошёл фильтр
    if sku and flt and norm_article(sku) not in flt and not order_ok and chat.mode == "bot":
        chat.mode = "off"
        services.add_note(db, chat, f"Товар SKU {sku} не входит в список товаров бота — бот отключён для чата")
    return msg


def sync_chat_history(db, cfg: dict, chat: Chat, client) -> int:
    last_known = int(chat.last_ozon_message_id) if chat.last_ozon_message_id.isdigit() else 0
    collected: list[dict] = []
    cursor = None
    for _ in range(10):
        page = client.chat_history(chat.ozon_chat_id, from_message_id=cursor, limit=50)
        msgs = page["messages"]
        if not msgs:
            break
        collected.extend(msgs)
        ids = [int(x["message_id"]) for x in msgs if x["message_id"].isdigit()]
        if not ids or min(ids) <= last_known or not page["has_next"]:
            break
        cursor = str(min(ids))
    new = [m for m in collected if not m["message_id"].isdigit() or int(m["message_id"]) > last_known]
    new.sort(key=lambda x: int(x["message_id"]) if x["message_id"].isdigit() else 0)
    added = 0
    for m in new:
        if _store_ozon_message(db, chat, m, cfg):
            added += 1
    if new:
        top = max((x["message_id"] for x in new if x["message_id"].isdigit()), key=int, default="")
        if top:
            chat.last_ozon_message_id = top
    db.commit()
    return added


def _history_since(client, ozon_chat_id: str, min_id: int) -> dict[str, dict]:
    """Последние сообщения чата вплоть до min_id (по убыванию, не больше 10 страниц)."""
    result: dict[str, dict] = {}
    cursor = None
    for _ in range(10):
        page = client.chat_history(ozon_chat_id, from_message_id=cursor, limit=100)
        msgs = page["messages"]
        for x in msgs:
            result[x["message_id"]] = x
        ids = [int(x["message_id"]) for x in msgs if x["message_id"].isdigit()]
        if not ids or min(ids) <= min_id or not page["has_next"]:
            break
        cursor = str(min(ids))
    return result


def refresh_moderation(cfg: dict) -> dict[int, dict]:
    """Перечитывает сообщения, чьи изображения Ozon скрыл на время проверки, и обновляет их статус.

    Возвращает {chat_id: {"released": n, "blocked": n}} для чатов, где проверка завершилась.
    """
    client = services.ozon_client(cfg)
    wait = timedelta(hours=float(cfg["bot"].get("moderation_wait_hours", 6) or 6))
    events: dict[int, dict] = {}
    with SessionLocal() as db:
        chat_ids = [r[0] for r in (db.query(Message.chat_id).join(Attachment)
                                   .filter(Attachment.moderation == "pending").distinct().all())]
    for chat_id in chat_ids:
        with SessionLocal() as db:
            chat = db.get(Chat, chat_id)
            atts = [a for m in chat.messages for a in m.attachments if a.on_moderation and m.ozon_message_id]
            if not atts or chat.source != "ozon":
                continue
            min_id = min(int(a.message.ozon_message_id) for a in atts if a.message.ozon_message_id.isdigit())
            try:
                fresh = _history_since(client, chat.ozon_chat_id, min_id)
            except OzonError as e:
                _set_error(f"Проверка модерации фото, чат {chat.ozon_chat_id}: {e}")
                continue
            ev = {"released": 0, "blocked": 0}
            for att in atts:
                item = fresh.get(att.message.ozon_message_id)
                if not item:
                    continue
                status = item.get("moderation", "")
                files = item.get("files") or []
                idx = att.message.attachments.index(att)
                if idx < len(files) and files[idx] != att.url:
                    att.url = files[idx]  # после проверки Ozon может выдать новую ссылку
                if status == "pending":
                    continue
                att.moderation = status or "ok"
                if att.blocked:
                    ev["blocked"] += 1
                else:
                    att.download_attempts, att.retry_at, att.download_error = 0, None, ""
                    if att.local_path:  # на всякий случай: скачанное во время проверки могло быть заглушкой
                        att.local_path = ""
                    ev["released"] += 1
            # слишком долгая проверка — сообщаем менеджеру один раз
            stuck = [a for a in atts if a.on_moderation and not a.moderation_alerted
                     and a.moderation_since and utcnow() - a.moderation_since > wait]
            if stuck:
                for a in stuck:
                    a.moderation_alerted = True
                services.add_note(db, chat, f"⚠ {len(stuck)} фото клиента дольше {wait.total_seconds() / 3600:g} ч "
                                            "на проверке Ozon. Проверьте чат в кабинете Ozon или попросите "
                                            "клиента прислать фото ещё раз.")
                chat.needs_attention = True
                chat.handoff_reason = chat.handoff_reason or "фото клиента долго на проверке Ozon"
            db.commit()
            if ev["released"] or ev["blocked"]:
                events[chat_id] = ev
    return events


def sync_chats(cfg: dict) -> None:
    client = services.ozon_client(cfg)
    with SessionLocal() as db:
        cursor = None
        seen = 0
        for _ in range(5):
            page = client.chat_list(limit=100, cursor=cursor)
            for c in page["chats"]:
                seen += 1
                chat = db.query(Chat).filter_by(ozon_chat_id=c["chat_id"]).first()
                if not chat:
                    is_buyer = "buyer" in c["chat_type"].lower() or not c["chat_type"]
                    chat = Chat(ozon_chat_id=c["chat_id"], source="ozon", chat_type=c["chat_type"],
                                mode="bot" if is_buyer else "off", created_at=c["created_at"] or utcnow())
                    db.add(chat)
                    db.flush()
                chat.ozon_status = c["chat_status"]
                chat.chat_type = c["chat_type"] or chat.chat_type
                chat.unread_count = c["unread_count"]
                if c["last_message_id"] and c["last_message_id"] != chat.last_ozon_message_id:
                    try:
                        sync_chat_history(db, cfg, chat, client)
                    except OzonError as e:
                        _set_error(f"История чата {chat.ozon_chat_id}: {e}")
                db.commit()
            cursor = page["cursor"]
            if not page["has_next"] or not cursor:
                break
    STATUS["last_chats_sync"] = utcnow()


def sync_single_chat(ozon_chat_id: str) -> None:
    with SessionLocal() as db:
        cfg = get_settings(db)
        chat = db.query(Chat).filter_by(ozon_chat_id=ozon_chat_id).first()
        if not chat:
            chat = Chat(ozon_chat_id=ozon_chat_id, source="ozon", mode="bot")
            db.add(chat)
            db.commit()
        sync_chat_history(db, cfg, chat, services.ozon_client(cfg))


# ---------- отправления (заказы) ----------

def norm_article(value) -> str:
    """Артикул для сравнения: без регистра и пробелов, кириллические х/Х/х → латинская x (30х40 = 30x40)."""
    return str(value or "").strip().casefold().replace("х", "x").replace(" ", "")


def product_filter(cfg: dict) -> set[str]:
    return {norm_article(s) for s in cfg["ozon"].get("product_filter", []) if str(s).strip()}


def _product_matches(products: list[dict], flt: set[str]) -> bool:
    if not flt:
        return True
    # артикул без суффикса размера тоже наш: в фильтре «ПРТ-001_40x60», а в Ozon товар «ПРТ-001» (и наоборот)
    bases = {f.split("_", 1)[0] for f in flt}
    for p in products:
        offer = norm_article(p.get("offer_id"))
        if norm_article(p.get("sku")) in flt or offer in flt:
            return True
        if offer and (offer in bases or offer.split("_", 1)[0] in flt):
            return True
    return False


def sync_orders(cfg: dict) -> None:
    client = services.ozon_client(cfg)
    flt = product_filter(cfg)
    to = utcnow()
    since = to - timedelta(days=int(cfg["ozon"].get("orders_days", 14)))
    new_orders: list[int] = []
    with SessionLocal() as db:
        cursor = ""
        for _ in range(50):
            page = client.fbs_postings(since, to, limit=100, cursor=cursor)
            # После разделения у заказа остаётся одна анкета, один чат и исходный состав.
            parents = (db.query(Order).options(load_only(Order.split_postings, Order.status, Order.ozon_status))
                       .filter(Order.split_postings.isnot(None)))
            split = {number: parent for parent in parents for number in (parent.split_postings or {})}
            for p in page["postings"]:
                number = p.get("posting_number")
                if number in split:
                    parent = split[number]
                    parent.split_postings = {**parent.split_postings, number: p.get("status", "")}
                    statuses = set(parent.split_postings.values())
                    if len(statuses) == 1:
                        parent.ozon_status = next(iter(statuses))
                    elif "awaiting_deliver" in statuses:
                        parent.ozon_status = "awaiting_deliver"
                    else:
                        parent.ozon_status = "mixed"
                    if parent.ozon_status == "cancelled" and parent.status != "done":
                        parent.status = "cancelled"
                    continue
                products = p.get("products") or []
                if not p.get("posting_number") or not _product_matches(products, flt):
                    continue
                order = db.query(Order).filter_by(posting_number=p["posting_number"]).first()
                if order and order.split_postings:
                    continue  # исходный номер мог быть заменён при разделении
                if not order:
                    order = Order(posting_number=p["posting_number"], status="new")
                    db.add(order)
                    db.flush()
                    new_orders.append(order.id)
                order.order_number = p.get("order_number") or order.order_number
                order.ozon_status = p.get("status", "")
                order.product_name = "; ".join(f"{x.get('name', '')} ×{x.get('quantity', 1)}" for x in products)
                if products:
                    order.offer_id = str(products[0].get("offer_id", ""))
                    order.sku = str(products[0].get("sku", ""))
                    order.price = f"{price_amount(products[0].get('price')):g}"
                order.quantity = sum(int(x.get("quantity", 1) or 1) for x in products) or 1
                order.in_process_at = parse_dt(p.get("in_process_at"))
                order.shipment_date = parse_dt(p.get("shipment_date"))
                order.raw = p
                if order.ozon_status == "cancelled" and order.status not in ("done",):
                    order.status = "cancelled"
            db.commit()
            if not page["has_next"] or not page["cursor"] or page["cursor"] == cursor:
                break
            cursor = page["cursor"]

    relink_chats()
    start_order_chats(cfg, client)
    STATUS["last_orders_sync"] = utcnow()


ACTIVE_POSTING = {"awaiting_registration", "awaiting_approve", "awaiting_packaging", "awaiting_deliver",
                  "acceptance_in_progress"}


# Ozon иногда переводит заказ в «Ожидается отправка» (awaiting_deliver) раньше, чем мы его сделали, —
# такие заказы тоже наши: пишем первыми, пока мы по заказу ещё ничего не начали
GREET_POSTING = ACTIVE_POSTING


def start_order_chats(cfg: dict, client, limit: int = 30) -> int:
    """Новые заказы: по номеру отправления находим чат покупателя и пишем первым.

    /v1/chat/start возвращает чат отправления (если его ещё нет — Ozon его открывает).
    Приветствие пишем, только если в чате ещё никто ничего не писал. В тестовом режиме чат ищем,
    только если это разрешено в настройках, а приветствие записываем без отправки.
    """
    if not cfg["bot"].get("auto_start_chat"):
        return 0
    if services.dry_run(cfg) and not cfg["ozon"].get("link_via_start_chat"):
        return 0
    started = 0
    with SessionLocal() as db:
        for waiting in (db.query(Order).filter(Order.ozon_status.in_(ACTIVE_POSTING), ~Order.chats.any(),
                                               Order.shared_chat_posting != "").all()):
            owner = db.query(Order).filter_by(posting_number=waiting.shared_chat_posting).first()
            if owner and owner.chats and services.order_finished(owner) and not services.order_finished(waiting):
                services.move_chat_to_order(db, owner.chats[0], waiting, cfg)
                db.commit()
        orders = (db.query(Order).filter(Order.posting_number.isnot(None), Order.ozon_status.in_(ACTIVE_POSTING),
                                         ~Order.chats.any(), Order.shared_chat_posting == "")
                  .order_by(Order.id.desc()).limit(limit).all())
        cut = parse_dt(cfg["bot"].get("takeover_from"))
        for order in orders:
            if cut and (order.in_process_at or order.created_at) < cut:
                continue  # заказ до переезда ведёт старый бот
            try:
                chat_id = client.start_chat(order.posting_number, allow_in_dry_run=True)
            except OzonError as e:
                _set_error(f"Чат отправления {order.posting_number}: {e}")
                continue
            if not chat_id:
                continue
            chat = db.query(Chat).filter_by(ozon_chat_id=chat_id).first()
            if (chat and chat.order and chat.order.posting_number and chat.order_id != order.id
                    and services.order_finished(chat.order)):
                services.move_chat_to_order(db, chat, order, cfg)  # прежний заказ закончен — чат нужен новому
                db.commit()
                started += 1
                continue
            if chat and chat.order and chat.order.posting_number and chat.order_id != order.id:
                # у покупателя один чат на несколько заказов: запоминаем связь, ведёт менеджер
                order.shared_chat_posting = chat.order.posting_number
                order.manager_notes = (f"Чат покупателя общий с заказом {chat.order.posting_number}\n"
                                       + (order.manager_notes or "")).strip()
                services.add_note(db, chat, f"🔗 У покупателя ещё заказ {order.posting_number} "
                                            f"({order.quantity or 1} шт) — переписка в этом же чате")
                if bot_multi := (cfg["bot"].get("multi_to_manager", True) and services.multi_reason(db, chat.order)):
                    services.flag_multi(db, chat, bot_multi)
                db.commit()
                continue
            if not chat:
                chat = Chat(ozon_chat_id=chat_id, source="ozon", chat_type="BUYER_SELLER", mode="bot")
                db.add(chat)
                db.flush()
            services.link_chat_to_posting(db, chat, order.posting_number)
            db.commit()
            try:
                sync_chat_history(db, cfg, chat, client)
            except OzonError as e:
                _set_error(f"История чата {chat_id}: {e}")
            db.refresh(chat)
            talked = any(m.author in ("customer", "seller", "bot", "manager") for m in chat.messages)
            bot = cfg["bot"]
            if talked:
                services.add_note(db, chat, f"🔗 Чат найден по отправлению {order.posting_number} — переписка уже "
                                            "идёт, приветствие не нужно")
            elif bot.get("multi_to_manager", True) and (multi := services.multi_reason(db, order)):
                services.flag_multi(db, chat, multi)  # не здороваемся: заказ на несколько картин ведёт менеджер
            elif (bot.get("enabled") and bot.get("greeting") and order.ozon_status in GREET_POSTING
                  and order.status in ("new", "collecting")):
                services.add_note(db, chat, f"🔗 Новый заказ {order.posting_number}: чат найден, пишем первыми")
                services.send_text(db, cfg, chat, bot["greeting"], "bot")
                chat.bot_replies += 1
                order.status = "collecting"
            else:
                services.add_note(db, chat, f"🔗 Чат найден по отправлению {order.posting_number}")
            db.commit()
            started += 1
    if started:
        log.info("Чатов найдено по отправлениям: %s", started)
    return started


# номер заказа/отправления Ozon в тексте клиента: 0122581625-0235 или 92662541-0161-1
ORDER_NO_RE = re.compile(r"(?<![\d-])\d{8,10}-\d{4}(?:-\d{1,2})?(?![\d-])")


def relink_chats() -> int:
    """Привязывает к отправлениям чаты, которые пришли раньше, чем загрузились заказы.

    Ozon не сообщает номер отправления в списке чатов: берём его из context сообщений
    (order_number / posting_number) или из номера, который клиент написал сам.
    """
    linked = 0
    with SessionLocal() as db:
        chats = (db.query(Chat).outerjoin(Order, Chat.order_id == Order.id)
                 .filter(Chat.source == "ozon", (Chat.order_id.is_(None)) | (Order.posting_number.is_(None))).all())
        for chat in chats:
            numbers = []
            for msg in reversed(chat.messages):
                ctx = (msg.raw or {}).get("context") if isinstance(msg.raw, dict) else None
                numbers += [str(ctx.get(k)) for k in ("posting_number", "order_number") if ctx and ctx.get(k)]
                if msg.author == "customer":
                    numbers += ORDER_NO_RE.findall(msg.text or "")
            for number in dict.fromkeys(numbers):
                if services.link_chat_to_posting(db, chat, number):
                    services.add_note(db, chat, f"🔗 Чат привязан к отправлению {chat.order.posting_number}")
                    db.commit()
                    linked += 1
                    break
        skus = None
        for chat in db.query(Chat).filter(Chat.source == "ozon", Chat.product_kind != "portrait").all():
            skus = skus if skus is not None else services.portrait_skus(db, get_settings(db))
            before = chat.product_kind
            if services.classify_chat(chat, skus) != before:
                db.commit()
    if linked:
        log.info("Привязано чатов к отправлениям: %s", linked)
    return linked


# ---------- бот ----------

def _before_bot_start(cfg: dict, chat: Chat) -> bool:
    since = parse_dt(cfg["bot"].get("ignore_before"))
    return bool(since and chat.last_customer_message_at and chat.last_customer_message_at < since)


def process_pending(cfg: dict) -> None:
    debounce = timedelta(seconds=int(cfg["bot"].get("debounce_seconds", 15)))
    now = utcnow()
    with SessionLocal() as db:
        last_customer = (db.query(Message.chat_id, func.max(Message.id).label("mx"))
                         .filter(Message.author == "customer").group_by(Message.chat_id).subquery())
        rows = (db.query(Chat.id)
                .join(last_customer, last_customer.c.chat_id == Chat.id)
                .filter(last_customer.c.mx > Chat.processed_upto_id).all())
        chat_ids = [r[0] for r in rows]

    for chat_id in chat_ids:
        with SessionLocal() as db:
            chat = db.get(Chat, chat_id)
            if chat.last_customer_message_at and now - chat.last_customer_message_at < debounce:
                continue  # ждём, пока клиент допишет / дошлёт фото
            bot_active = chat.is_test or cfg["bot"].get("enabled")
            if bot_active and services.legacy_chat(chat, cfg):
                # заказ до переезда — его ведёт старый бот, новый не вмешивается
                chat.processed_upto_id = max(m.id for m in chat.messages)
                db.commit()
                continue
            if bot_active and not chat.is_test and _before_bot_start(cfg, chat):
                # переписка до включения бота: не отвечаем задним числом
                chat.processed_upto_id = max(m.id for m in chat.messages)
                db.commit()
                continue
            if not bot_active or not chat.is_buyer_chat:
                if chat.mode == "bot" and not chat.is_buyer_chat:
                    chat.mode = "off"
                chat.processed_upto_id = max(m.id for m in chat.messages)
                chat.needs_attention = chat.is_buyer_chat
                db.commit()
                continue
            try:
                agent.process_chat(db, cfg, chat)
            except Exception as e:  # noqa: BLE001
                db.rollback()
                _set_error(f"Бот, чат {chat_id}: {e!r}")
                log.exception("process_chat failed")
                chat = db.get(Chat, chat_id)
                chat.processed_upto_id = max(m.id for m in chat.messages)
                chat.mode, chat.needs_attention = "manager", True
                chat.handoff_reason = f"внутренняя ошибка бота: {e}"[:500]
                db.commit()
                continue
            if (chat.source == "ozon" and cfg["ozon"].get("mark_read") and chat.mode == "bot"
                    and not services.dry_run(cfg)):
                last = max((m.ozon_message_id for m in chat.messages
                            if m.author == "customer" and m.ozon_message_id and m.ozon_message_id.isdigit()),
                           key=int, default="")
                if last:
                    try:
                        services.ozon_client(cfg).mark_read(chat.ozon_chat_id, last)
                    except OzonError as e:
                        log.info("mark_read: %s", e)
    STATUS["last_bot_run"] = utcnow()


# ---------- поток ----------

class Worker(threading.Thread):
    def __init__(self):
        super().__init__(name="ozon-worker", daemon=True)
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self._next_chats = 0.0
        self._next_orders = 0.0
        self._next_moderation = 0.0
        self._next_reminders = 0.0

    def wake(self, force_sync: bool = False) -> None:
        if force_sync:
            self._next_chats = 0.0
        self.wake_event.set()

    def run(self) -> None:
        STATUS["running"] = True
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                _set_error(f"Воркер: {e!r}")
                log.exception("worker tick failed")
            self.wake_event.wait(3)
            self.wake_event.clear()
        STATUS["running"] = False

    def tick(self) -> None:
        with SessionLocal() as db:
            cfg = get_settings(db)
        now = time.monotonic()
        if services.ozon_configured(cfg):
            oz = cfg["ozon"]
            if oz.get("orders_sync_enabled") and now >= self._next_orders:
                self._next_orders = now + max(60, int(oz.get("orders_sync_interval", 300)))
                try:
                    sync_orders(cfg)
                except OzonError as e:
                    _set_error(f"Синхронизация заказов: {e}")
            if oz.get("poll_enabled") and now >= self._next_chats:
                self._next_chats = now + max(5, int(oz.get("poll_interval", 20)))
                try:
                    sync_chats(cfg)
                except OzonError as e:
                    _set_error(f"Синхронизация чатов: {e}")
            events: dict[int, dict] = {}
            if now >= self._next_moderation:
                self._next_moderation = now + 60
                try:
                    events = refresh_moderation(cfg)
                except OzonError as e:
                    _set_error(f"Проверка модерации фото: {e}")
            for chat_id, ev in events.items():
                if ev["blocked"]:
                    with SessionLocal() as db:
                        agent.photos_blocked(db, cfg, db.get(Chat, chat_id), ev["blocked"])
            with SessionLocal() as db:
                changed = services.download_pending_attachments(db, cfg)
            for chat_id in changed:
                with SessionLocal() as db:
                    try:
                        agent.photos_settled(db, cfg, db.get(Chat, chat_id))
                    except Exception as e:  # noqa: BLE001
                        _set_error(f"Бот, чат {chat_id}: {e!r}")
                        log.exception("photos_settled failed")
        process_pending(cfg)
        try:
            if not services.dry_run(cfg):
                mes.process_queue(cfg)  # заказы в MES после согласования макета
            images.process_approval_timeouts(cfg)  # клиент не ответил в срок согласования
            if now >= self._next_reminders:
                self._next_reminders = now + 300
                reminders.process(cfg)  # напоминания молчащим клиентам
        except Exception as e:  # noqa: BLE001
            _set_error(f"MES: {e!r}")


worker: Worker | None = None
