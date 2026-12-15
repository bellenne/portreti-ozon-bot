"""Общая бизнес-логика: сообщения, вложения, заказы."""
from __future__ import annotations

import logging
import mimetypes
import re
from datetime import timedelta
from pathlib import Path

from sqlalchemy import or_
from sqlalchemy.orm import Session

from .config import MEDIA_DIR
from .models import Attachment, Chat, Message, Order, User, utcnow
from .ozon import OzonClient, OzonError

log = logging.getLogger(__name__)


def ozon_client(cfg: dict) -> OzonClient:
    o = cfg["ozon"]
    return OzonClient(o.get("client_id", ""), o.get("api_key", ""), o.get("base_url") or "https://api-seller.ozon.ru",
                      read_only=dry_run(cfg))


def dry_run(cfg: dict) -> bool:
    return bool(cfg["ozon"].get("dry_run"))


def ozon_configured(cfg: dict) -> bool:
    return bool(cfg["ozon"].get("client_id") and cfg["ozon"].get("api_key"))


# ---------- о каком товаре чат ----------

def portrait_skus(db: Session, cfg: dict) -> set[str]:
    """SKU портретов: из загруженных заказов (они уже отфильтрованы по товарам бота) и числовых строк фильтра."""
    skus = {str(s) for (s,) in db.query(Order.sku).filter(Order.sku.isnot(None), Order.sku != "").distinct()}
    skus |= {str(x).strip() for x in cfg["ozon"].get("product_filter", []) if str(x).strip().isdigit()}
    return skus


def classify_chat(chat: Chat, skus: set[str]) -> str:
    """portrait / other / "" — по привязке к заказу и по SKU, который Ozon указывает в сообщениях."""
    if chat.source != "ozon":
        return chat.product_kind or ""
    if chat.order and chat.order.posting_number:
        chat.product_kind = "portrait"
        return chat.product_kind
    seen = {str(((m.raw or {}).get("context") or {}).get("sku") or "") for m in chat.messages
            if isinstance(m.raw, dict)} - {"", "0"}
    if seen & skus:
        chat.product_kind = "portrait"
    elif seen and chat.product_kind != "portrait":
        chat.product_kind = "other"
    return chat.product_kind or ""


# ---------- заказы на несколько картин ----------

def multi_reason(db: Session, order: Order | None) -> str:
    """Почему заказ лучше вести менеджеру: несколько картин в отправлении или у покупателя несколько заказов
    в одном чате (бот ведёт один портрет на чат). Пусто — бот справится сам."""
    if not order or not order.posting_number:
        return ""
    parts = []
    if (order.quantity or 1) > 1:
        parts.append(f"в заказе {order.quantity} картины")
    others = db.query(Order).filter(Order.shared_chat_posting == order.posting_number).all()
    if order.shared_chat_posting:
        others.append(db.query(Order).filter_by(posting_number=order.shared_chat_posting).first())
    others = [o for o in others if o and o.id != order.id and not order_finished(o)]
    if others:
        parts.append("у покупателя ещё " + ", ".join(f"{o.posting_number} ({o.quantity or 1} шт)" for o in others))
    return "; ".join(parts)


def order_chats(db: Session, order: Order) -> list[Chat]:
    """Чаты заказа: свои или общий чат покупателя (если заказ делит чат с другим своим заказом)."""
    if order.chats:
        return list(order.chats)
    if order.shared_chat_posting:
        other = db.query(Order).filter_by(posting_number=order.shared_chat_posting).first()
        return list(other.chats) if other else []
    return []


def order_finished(order: Order | None) -> bool:
    """Заказ закончен: у нас «Готово»/«Отменён» или Ozon уже отменил / доставил."""
    return bool(order) and (order.status in ("done", "cancelled")
                            or order.ozon_status in ("cancelled", "delivered", "not_accepted"))


def move_chat_to_order(db: Session, chat: Chat, new: Order, cfg: dict) -> None:
    """Перенести общий чат покупателя на его новый заказ (старый закончен). Фото и макеты старого заказа остаются
    у него; старую переписку бот не разбирает; если картина одна — чат снова ведёт бот."""
    old = chat.order
    chat.order = new
    new.shared_chat_posting = ""
    if old is not None and old.posting_number:
        old.shared_chat_posting = new.posting_number  # из старого заказа можно перейти в чат
    chat.processed_upto_id = max((m.id for m in chat.messages), default=0)
    add_note(db, chat, f"🔁 Чат перенесён на новый заказ {new.posting_number}: прежний заказ "
                       f"{old.posting_number if old else '—'} {'отменён' if old and old.status == 'cancelled' else 'завершён'}")
    if chat.handoff_reason.startswith("несколько картин") and not (
            cfg["bot"].get("multi_to_manager", True) and multi_reason(db, new)):
        chat.mode, chat.needs_attention, chat.handoff_reason = "bot", True, "чат перенесён на новый заказ"
    db.flush()


def order_group(db: Session, order: Order) -> list[Order]:
    """Заказы одного чата покупателя: владелец чата и заказы, которые переписываются в нём же."""
    key = order.shared_chat_posting or order.posting_number
    if not key:
        return [order]
    found = (db.query(Order).filter((Order.posting_number == key) | (Order.shared_chat_posting == key))
             .order_by(Order.id).all())
    return found if order in found else [order, *found]


def shared_chat(db: Session, order: Order) -> Chat | None:
    """Чат покупателя, в котором переписывается заказ без своего чата."""
    for o in order_group(db, order):
        if o.chats:
            return sorted(o.chats, key=lambda c: c.last_message_at or c.created_at)[-1]
    return None


def copy_photo(db: Session, att: Attachment, target: Order, user) -> Attachment:
    """Копия фото в другой заказ того же чата (файл общий, в исходном заказе фото остаётся)."""
    same = [a for a in target.attachments if a.local_path and a.local_path == att.local_path and a.is_client_photo]
    if same:
        return same[0]
    copy = Attachment(message_id=att.message_id, order_id=target.id, url=att.url, local_path=att.local_path,
                      filename=att.filename, mime=att.mime, size=att.size, is_client_photo=True, origin="manager")
    db.add(copy)
    db.flush()
    return copy


def flag_multi(db: Session, chat: Chat, reason: str) -> None:
    """Передать менеджеру без сообщения клиенту (менеджер напишет сам)."""
    if chat.mode == "manager" and chat.handoff_reason.startswith("несколько картин"):
        return
    chat.mode = "manager"
    chat.needs_attention = True
    chat.handoff_reason = f"несколько картин: {reason}"[:500]
    add_note(db, chat, f"👥 Заказ на несколько картин ({reason}) — бот такие не ведёт, ведите вручную")


# ---------- переезд со старого бота ----------

def legacy_chat(chat: Chat, cfg: dict) -> bool:
    """True — чат ведёт старый бот (заказ принят до даты переезда), новый бот в нём молчит."""
    from .ozon import parse_dt

    if chat.is_test or chat.owner == "new":
        return False
    if chat.owner == "old":
        return True
    cut = parse_dt(cfg["bot"].get("takeover_from"))
    if not cut:
        return False
    order = chat.order
    if order and order.posting_number:
        return (order.in_process_at or order.created_at) < cut
    return (chat.created_at or utcnow()) < cut  # чат ещё не привязан: старый чат — у старого бота


# ---------- сообщения ----------

def touch_chat(chat: Chat, msg: Message) -> None:
    chat.last_message_at = msg.created_at
    preview = msg.text or ("📎 вложение" if msg.attachments else "")
    if msg.author not in ("system",):
        chat.last_message_preview = preview.replace("\n", " ")[:250]
    if msg.author == "customer":
        chat.last_customer_message_at = msg.created_at
        chat.reminders_sent = 0  # клиент ответил — счётчик напоминаний заново
        if chat.handoff_reason == "клиент не отвечает на напоминания":
            chat.needs_attention, chat.handoff_reason = False, ""


def add_note(db: Session, chat: Chat, text: str) -> Message:
    """Служебная заметка в чате (клиенту не отправляется)."""
    msg = Message(chat_id=chat.id, author="system", text=text, send_status="local")
    db.add(msg)
    db.flush()
    return msg


def send_text(db: Session, cfg: dict, chat: Chat, text: str, author: str, user: User | None = None) -> Message:
    msg = Message(chat_id=chat.id, author=author, user_id=user.id if user else None, text=text)
    db.add(msg)
    if chat.source == "ozon" and dry_run(cfg):
        msg.send_status = "dry_run"
    elif chat.source == "ozon":
        try:
            ozon_client(cfg).send_message(chat.ozon_chat_id, text)
        except OzonError as e:
            msg.send_status, msg.error = "error", str(e)
            log.warning("Не удалось отправить сообщение в чат %s: %s", chat.ozon_chat_id, e)
    else:
        msg.send_status = "local"
    db.flush()
    touch_chat(chat, msg)
    db.commit()
    return msg


def send_file(db: Session, cfg: dict, chat: Chat, filename: str, content: bytes, mime: str,
              author: str, user: User | None = None, text: str = "") -> Message:
    msg = Message(chat_id=chat.id, author=author, user_id=user.id if user else None, text=text)
    db.add(msg)
    db.flush()
    att = Attachment(message_id=msg.id, order_id=chat.order_id, filename=filename, mime=mime)
    db.add(att)
    db.flush()
    store_attachment_bytes(att, chat, content, mime)
    if chat.source == "ozon" and dry_run(cfg):
        msg.send_status = "dry_run"
    elif chat.source == "ozon":
        try:
            client = ozon_client(cfg)
            client.send_file(chat.ozon_chat_id, filename, content)
            if text:
                client.send_message(chat.ozon_chat_id, text)
        except OzonError as e:
            msg.send_status, msg.error = "error", str(e)
    else:
        msg.send_status = "local"
    db.refresh(msg)
    touch_chat(chat, msg)
    db.commit()
    return msg


# ---------- вложения ----------

def _safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\-]+", "_", name, flags=re.U).strip("._")
    return name[:80] or "file"


def store_attachment_bytes(att: Attachment, chat: Chat, content: bytes, mime: str) -> None:
    folder = MEDIA_DIR / f"chat_{chat.id}"
    folder.mkdir(parents=True, exist_ok=True)
    ext = Path(att.filename).suffix if att.filename else ""
    if not ext:
        ext = mimetypes.guess_extension(mime or "") or ".bin"
        if ext == ".jpe":
            ext = ".jpg"
    if not att.filename:
        att.filename = f"photo_{att.id}{ext}"
    path = folder / f"{att.id}_{_safe_name(Path(att.filename).stem)}{ext}"
    path.write_bytes(content)
    att.local_path = str(path.relative_to(MEDIA_DIR).as_posix())
    att.mime = mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    att.size = len(content)
    att.download_error = ""


def attachment_path(att: Attachment) -> Path | None:
    if not att.local_path:
        return None
    p = (MEDIA_DIR / att.local_path).resolve()
    if MEDIA_DIR.resolve() not in p.parents or not p.exists():
        return None
    return p


IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"BM", b"II*\x00", b"MM\x00*")


def looks_like_image(content: bytes, mime: str) -> bool:
    head = content[:16]
    if head.startswith(IMAGE_MAGIC) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP") or head[4:12] in (
            b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypavif"):
        return True
    return (mime or "").startswith("image/") and not head.lstrip().startswith((b"<", b"{"))


def _retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 2 ** max(attempts - 1, 0), 3600))


def fetch_attachment(db: Session, cfg: dict, att: Attachment) -> bool:
    """Скачивает вложение из Ozon. Ошибка → повтор позже с нарастающей паузой."""
    try:
        content, mime = ozon_client(cfg).download(att.url)
        if att.is_image and not looks_like_image(content, mime):
            raise OzonError(f"вместо изображения пришло {mime or 'неизвестное содержимое'} ({len(content)} байт)")
        store_attachment_bytes(att, att.message.chat, content, mime)
        att.retry_at = None
        return True
    except Exception as e:  # noqa: BLE001
        att.download_attempts += 1
        att.download_error = str(e)[:500]
        att.retry_at = utcnow() + _retry_delay(att.download_attempts)
        if att.download_attempts == att.MAX_DOWNLOAD_ATTEMPTS:
            chat = att.message.chat
            add_note(db, chat, f"⚠ Не удалось скачать файл из Ozon после {att.download_attempts} попыток: "
                               f"{att.download_error}. Попросите клиента прислать его ещё раз.")
            chat.needs_attention = True
        return False


def download_pending_attachments(db: Session, cfg: dict, limit: int = 20) -> set[int]:
    """Скачивает новые вложения. Возвращает id чатов, где фото клиента стали доступны или окончательно не скачались."""
    if not ozon_configured(cfg):
        return set()
    now = utcnow()
    pending = (db.query(Attachment)
               .filter(Attachment.local_path == "", Attachment.url != "",
                       Attachment.moderation.notin_(["pending", "blocked"]),
                       Attachment.download_attempts < Attachment.MAX_DOWNLOAD_ATTEMPTS,
                       or_(Attachment.retry_at.is_(None), Attachment.retry_at <= now))
               .order_by(Attachment.id).limit(limit).all())
    changed: set[int] = set()
    for att in pending:
        ok = fetch_attachment(db, cfg, att)
        if att.is_client_photo and (ok or att.download_failed):
            changed.add(att.message.chat_id)
        db.commit()
    return changed


# ---------- заказы ----------

def ensure_order(db: Session, chat: Chat, cfg: dict) -> Order:
    if chat.order:
        return chat.order
    order = Order(is_test=chat.is_test, status="new",
                  product_name=cfg["bot"].get("product_info", "")[:200] if chat.is_test else "")
    db.add(order)
    db.flush()

    chat.order = order
    # Привязываем уже полученные фото клиента
    for msg in chat.messages:
        for att in msg.attachments:
            if att.order_id is None:
                att.order = order
                att.is_client_photo = msg.author == "customer" and att.is_image
    db.commit()
    return order


def merge_orders(db: Session, src: Order, dst: Order) -> None:
    """Переносит собранные в чате данные из временного заказа src в заказ Ozon dst."""
    details = dict(dst.details or {})
    for k, v in (src.details or {}).items():
        if v and not details.get(k):
            details[k] = v
    dst.details = details
    dst.photos_done = dst.photos_done or src.photos_done
    dst.layout_approval = True
    order_rank = list(ORDER_FLOW)
    if order_rank.index(src.status) > order_rank.index(dst.status):
        dst.status = src.status
    if src.manager_notes:
        dst.manager_notes = (dst.manager_notes + "\n" + src.manager_notes).strip()
    for att in list(src.attachments):
        att.order = dst
    for chat in list(src.chats):
        chat.order = dst
    # макеты, сделанные по временному заказу, переходят в заказ Ozon (иначе удаление падает на NOT NULL)
    for job in list(src.image_jobs):
        job.order = dst
    for pl in list(src.placements):
        pl.order = dst
    db.flush()
    db.expire(src)
    db.delete(src)


ORDER_FLOW = ["new", "collecting", "ready", "generating", "layout_ready", "layout_sent", "approved", "placed", "done",
              "cancelled"]


def link_chat_to_posting(db: Session, chat: Chat, number: str) -> Order | None:
    """Привязывает чат к заказу Ozon по номеру отправления или заказа."""
    number = (number or "").strip()
    if not number:
        return None
    target = (db.query(Order).filter(Order.posting_number == number).first()
              or db.query(Order).filter(Order.order_number == number).first()
              or db.query(Order).filter(Order.posting_number.like(f"{number}-%")).first())
    if not target or chat.order_id == target.id:
        return target
    current = chat.order
    if current and current.posting_number is None:
        merge_orders(db, current, target)
    chat.order = target
    for msg in chat.messages:
        for att in msg.attachments:
            if att.order_id is None or (current is not None and att.order_id == current.id):
                att.order = target
    db.commit()
    return target


def photos_count(order: Order) -> int:
    """Фото, присланные клиентом (включая скрытые Ozon на время проверки, без отклонённых)."""
    return len(order.photos_received)


def field_filled(value) -> bool:
    return bool(str(value or "").strip())


CATCH_ALL_RE = re.compile(r"пожелан|коммент|wish|note|дополн|доп\.", re.I)
# Поле для пожеланий, о которых клиента не спрашивают: бот записывает их, если клиент сам о них пишет
WISHES_FIELD = {"key": "wishes", "label": "Пожелания", "question": "", "required": False, "silent": True}


def catch_all_field(fields: list[dict]) -> dict | None:
    return next((f for f in fields if CATCH_ALL_RE.search(f["key"] + " " + f["label"])), None)


def form_fields(cfg: dict) -> list[dict]:
    """Поля анкеты из настроек + скрытое поле «Пожелания», если своего поля для пожеланий в анкете нет."""
    fields = list(cfg["bot"].get("fields", []))
    if not catch_all_field(fields) and not any(f["key"] == WISHES_FIELD["key"] for f in fields):
        fields.append(dict(WISHES_FIELD))
    return fields


def merge_wishes(old: str, new: str) -> str:
    """Пожелания накапливаются: новое дописываем к прежнему, если модель не повторила его сама."""
    old, new = (old or "").strip(), (new or "").strip()
    if not old or old.lower() in ("нет", "-") or old.lower() in new.lower():
        return new
    if new.lower() in ("нет", "-") or new.lower() in old.lower():
        return old
    return f"{old}; {new}"


def _shipping_requirements(posting: dict) -> list[str]:
    """Что Ozon требует заполнить перед сборкой (непустые списки в requirements)."""
    req = posting.get("requirements") or {}
    names = {
        "products_requiring_mandatory_mark": "маркировка «Честный знак»",
        "products_requiring_gtd": "номер ГТД",
        "products_requiring_country": "страна производства",
        "products_requiring_change_country": "смена страны производства",
        "products_requiring_rnpt": "РНПТ",
        "products_requiring_jw_uin": "УИН ювелирного изделия",
        "products_requiring_imei": "IMEI",
        "products_requiring_weight": "вес",
    }
    return [ru for key, ru in names.items() if req.get(key)]


class ShipError(Exception):
    pass


def ship_order(db: Session, cfg: dict, order: Order) -> str:
    """Собирает заказ в Ozon (awaiting_packaging → awaiting_deliver). Возвращает текст для заметки."""
    if order.is_test or not order.posting_number:
        raise ShipError("заказ не связан с отправлением Ozon")
    if order.ozon_status != "awaiting_packaging":
        raise ShipError(f"в Ozon статус «{order.ozon_status_label or order.ozon_status or '—'}», "
                        f"собрать можно только из «Ожидает сборки»")
    try:
        client = ozon_client(cfg)
        posting = client.get_posting(order.posting_number)
        status = posting.get("status")
        if status != "awaiting_packaging":
            if status:
                order.ozon_status = status
                db.commit()
            raise ShipError(f"Сборка остановлена. Статус в Ozon — {status or 'не получен'}")
        need = _shipping_requirements(posting)
        if need:
            raise ShipError("Заполните данные в Ozon — " + ", ".join(need))
        try:
            products = posting.get("products") or []
            if any(int(p["quantity"]) <= 0 or int(p["sku"]) <= 0 for p in products):
                raise ValueError
            packages = [[{"product_id": int(p["sku"]), "quantity": 1}]
                        for p in products for _ in range(int(p["quantity"]))]
        except (KeyError, TypeError, ValueError) as e:
            raise ShipError("Некорректный SKU или количество товара в Ozon") from e
        if not packages:
            raise ShipError("В отправлении Ozon нет товаров")
        numbers = client.ship_posting(order.posting_number, packages)
    except OzonError as e:
        raise ShipError(str(e)) from e
    if len(numbers) != len(packages) or len(set(numbers)) != len(packages) or not all(numbers):
        raise ShipError(f"Запрошено отправлений — {len(packages)}. Ozon вернул — "
                        f"{', '.join(numbers) or 'нет номеров'}. Проверьте сборку в Ozon")
    order.ozon_status = "awaiting_deliver"
    if len(numbers) > 1:
        order.split_postings = dict.fromkeys(numbers, "awaiting_deliver")
    db.commit()
    return f"📦 Запрос на сборку принят Ozon. Отправления — {', '.join(numbers)}"


def missing_items(order: Order, cfg: dict) -> list[str]:
    bot = cfg["bot"]
    missing = []
    min_photos = int(bot.get("min_photos", 1) or 0)
    if photos_count(order) < min_photos:
        missing.append(f"фото (получено {photos_count(order)} из минимум {min_photos})")
    elif bot.get("confirm_all_photos") and not order.photos_done and min_photos > 0:
        missing.append("подтверждение, что все фото отправлены")
    for f in bot.get("fields", []):
        if f.get("required") and not field_filled((order.details or {}).get(f["key"])):
            missing.append(f["label"])
    return missing


def order_summary(order: Order, cfg: dict) -> str:
    lines = [f"• Фото: {photos_count(order)} шт."]
    for f in form_fields(cfg):
        v = (order.details or {}).get(f["key"])
        if field_filled(v):
            lines.append(f"• {f['label']}: {v}")
    return "\n".join(lines)


def mark_completed(order: Order) -> None:
    order.status = "ready"
    order.completed_at = utcnow()
