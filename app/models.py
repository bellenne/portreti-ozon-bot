from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


ROLES = {"admin": "Администратор", "manager": "Менеджер"}

ORDER_STATUSES = {
    "new": "Новый",
    "collecting": "Сбор данных",
    "ready": "Данные собраны",
    "generating": "Генерация макета",
    "layout_ready": "Макет готов (проверка)",
    "layout_sent": "Макет на согласовании",
    "approved": "Макет согласован",
    "placed": "Файл в производстве",
    "done": "Готов",
    "cancelled": "Отменён",
}

CHAT_MODES = {"bot": "Бот", "manager": "Менеджер", "off": "Без бота"}

AUTHORS = {
    "customer": "Клиент",
    "bot": "Бот",
    "manager": "Менеджер",
    "seller": "Продавец (Ozon)",
    "support": "Ozon",
    "system": "Система",
}


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(128), default="")
    password_hash: Mapped[str] = mapped_column(String(256))
    role: Mapped[str] = mapped_column(String(16), default="manager")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def display_name(self) -> str:
        return self.full_name or self.username


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)


def price_amount(value) -> float:
    """Цена из Ozon: v3 — строка «830.00», v4 — {"amount": "830", "currency": "RUB"}."""
    if isinstance(value, dict):
        value = value.get("amount")
    if isinstance(value, str) and value.startswith("{"):  # старые записи: str(dict)
        import ast
        try:
            value = ast.literal_eval(value).get("amount")
        except (ValueError, SyntaxError, AttributeError):
            return 0.0
    return float(str(value or 0).replace(",", "."))


OZON_STATUSES = {
    "mixed": "У отправлений разные статусы",
    "awaiting_registration": "Ожидает регистрации", "acceptance_in_progress": "Идёт приёмка",
    "awaiting_approve": "Ожидает подтверждения", "awaiting_packaging": "Ожидает упаковки",
    "awaiting_deliver": "Ожидается отправка", "arbitration": "Арбитраж", "client_arbitration": "Арбитраж клиента",
    "delivering": "Доставляется", "driver_pickup": "У водителя", "delivered": "Доставлен",
    "cancelled": "Отменён", "not_accepted": "Не принят на сортировке", "sent_by_seller": "Отправлен продавцом",
}


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    posting_number: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    order_number: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    # Номера отдельных упаковок заказа и последние статусы из Ozon.
    split_postings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    ozon_status: Mapped[str] = mapped_column(String(64), default="")
    product_name: Mapped[str] = mapped_column(Text, default="")
    offer_id: Mapped[str] = mapped_column(String(128), default="")
    sku: Mapped[str] = mapped_column(String(64), default="")
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    price: Mapped[str] = mapped_column(String(32), default="")
    in_process_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    shipment_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    status: Mapped[str] = mapped_column(String(32), default="new", index=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)  # ответы анкеты: key -> value
    photos_done: Mapped[bool] = mapped_column(Boolean, default=False)
    # какой вариант макета согласован (клиентом в чате или менеджером вручную)
    approved_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # бот переспросил «отправляем в печать?» — ждём явного «да»
    approve_asked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # ориентация картины по просьбе клиента или менеджера: "" — по фото, portrait | landscape
    orientation: Mapped[str] = mapped_column(String(16), default="")
    # у покупателя один чат на несколько заказов: здесь — отправление, к которому привязан общий чат
    shared_chat_posting: Mapped[str] = mapped_column(String(64), default="")
    # выбор менеджера для печати: [[id макета, копий], …] — по картине заказа
    print_slots: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # о каком сочетании «фото + холст» клиента уже предупредили, что пропорции будут подогнаны
    proportion_notice: Mapped[str] = mapped_column(String(64), default="")
    layout_approval: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=True)  # всегда обязательно
    manager_notes: Mapped[str] = mapped_column(Text, default="")
    is_test: Mapped[bool] = mapped_column(Boolean, default=False)
    raw: Mapped[dict] = mapped_column(JSON, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    chats: Mapped[list["Chat"]] = relationship(back_populates="order")
    attachments: Mapped[list["Attachment"]] = relationship(back_populates="order", order_by="Attachment.id")
    image_jobs: Mapped[list["ImageJob"]] = relationship(back_populates="order", order_by="ImageJob.id")
    # размещения в печать ЭТОГО заказа (макет может быть из другого заказа того же чата)
    placements: Mapped[list["Placement"]] = relationship(back_populates="order", order_by="Placement.id")

    @property
    def status_label(self) -> str:
        return ORDER_STATUSES.get(self.status, self.status)

    @property
    def package_labels(self) -> dict[str, str]:
        return {number: OZON_STATUSES.get(status, status)
                for number, status in (self.split_postings or {}).items()}

    @property
    def overdue(self):
        """На сколько просрочена отгрузка (timedelta) — только пока заказ ещё не отгружен."""
        if not self.shipment_date or self.ozon_status not in ("awaiting_packaging", "awaiting_deliver",
                                                              "awaiting_registration", "awaiting_approve"):
            return None
        late = utcnow() - self.shipment_date
        return late if late.total_seconds() > 0 else None

    @property
    def overdue_label(self) -> str:
        late = self.overdue
        if not late:
            return ""
        mins = int(late.total_seconds() // 60)
        d, h, m = mins // 1440, mins % 1440 // 60, mins % 60
        return " ".join(x for x in (f"{d} д" if d else "", f"{h} ч" if h else "", f"{m} мин" if not d and m else "") if x) or "<1 мин"

    @property
    def speed_tariff(self) -> dict | None:
        """Тариф Ozon за скорость отгрузки: сейчас и следующая ступень. Наценка — по сути штраф за просрочку."""
        t = (self.raw or {}).get("tariffication") if isinstance(self.raw, dict) else None
        fact = (self.raw or {}).get("tariffication_fact") if isinstance(self.raw, dict) else None
        if not isinstance(t, dict) and not isinstance(fact, dict):
            return None

        def step(kind, rate, charge):
            amount = price_amount(charge) if charge else 0.0
            name = {"discount": "скидка", "no_discount": "без скидки", "commission": "наценка"}.get(kind or "", kind or "")
            sign = "−" if kind == "discount" else "+" if kind == "commission" else ""
            return {"kind": kind or "", "name": name, "rate": rate or 0, "amount": amount,
                    "label": f"{name} {rate}%" + (f" ({sign}{amount:g} ₽)" if amount else "") if rate else name}

        if isinstance(fact, dict) and fact:
            f = step(fact.get("tariff_type") or fact.get("current_tariff_type"),
                     fact.get("tariff_rate") or fact.get("current_tariff_rate"),
                     fact.get("tariff_charge") or fact.get("current_tariff_charge"))
            return {"now": f, "next": None, "next_at": None, "final": True}
        cur = step(t.get("current_tariff_type"), t.get("current_tariff_rate"), t.get("current_tariff_charge"))
        nxt = (step(t.get("next_tariff_type"), t.get("next_tariff_rate"), t.get("next_tariff_charge"))
               if t.get("next_tariff_type") else None)
        from .ozon import parse_dt
        return {"now": cur, "next": nxt, "next_at": parse_dt(t.get("next_tariff_starts_at")), "final": False}

    @property
    def ozon_status_label(self) -> str:
        return OZON_STATUSES.get(self.ozon_status or "", self.ozon_status or "")

    @property
    def total(self) -> float | None:
        """Сумма отправления: цена × количество по всем товарам (из данных Ozon)."""
        products = (self.raw or {}).get("products") if isinstance(self.raw, dict) else None
        try:
            if products:
                return sum(price_amount(p.get("price")) * int(p.get("quantity") or 1) for p in products)
            if self.price:
                return price_amount(self.price) * (self.quantity or 1)
        except (TypeError, ValueError):
            return None
        return None

    @property
    def total_label(self) -> str:
        t = self.total
        if t is None:
            return "—"
        return (f"{t:,.0f}" if float(t).is_integer() else f"{t:,.2f}").replace(",", " ") + " ₽"

    @property
    def client_photos(self) -> list["Attachment"]:
        return [a for a in self.attachments if a.is_client_photo]

    @property
    def photos_from_client(self) -> list["Attachment"]:
        return [a for a in self.client_photos if a.origin != "manager"]

    @property
    def photos_from_manager(self) -> list["Attachment"]:
        return [a for a in self.client_photos if a.origin == "manager"]

    @property
    def layouts(self) -> list["ImageJob"]:
        """Готовые макеты с превью (исходные и доработки)."""
        return [j for j in self.image_jobs if j.status == "completed" and j.preview_path]

    @property
    def photos_received(self) -> list["Attachment"]:
        """Фото, которые клиент прислал и которые не отклонены Ozon (в т.ч. ещё на проверке)."""
        return [a for a in self.client_photos if not a.blocked and not a.download_failed]

    @property
    def photos_waiting(self) -> list["Attachment"]:
        return [a for a in self.client_photos if a.waiting]

    @property
    def photos_on_moderation(self) -> list["Attachment"]:
        return [a for a in self.client_photos if a.on_moderation]

    @property
    def photos_blocked(self) -> list["Attachment"]:
        return [a for a in self.client_photos if a.blocked]

    @property
    def last_image_job(self) -> "ImageJob | None":
        return self.image_jobs[-1] if self.image_jobs else None

    @property
    def title(self) -> str:
        return self.posting_number or (f"Тестовый #{self.id}" if self.is_test else f"Без отправления #{self.id}")


class Chat(Base):
    __tablename__ = "chats"

    id: Mapped[int] = mapped_column(primary_key=True)
    ozon_chat_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    source: Mapped[str] = mapped_column(String(16), default="ozon")  # ozon | test
    chat_type: Mapped[str] = mapped_column(String(64), default="")
    ozon_status: Mapped[str] = mapped_column(String(32), default="")
    mode: Mapped[str] = mapped_column(String(16), default="bot")  # bot | manager | off
    handoff_reason: Mapped[str] = mapped_column(Text, default="")
    needs_attention: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    assigned_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True)

    unread_count: Mapped[int] = mapped_column(Integer, default=0)
    last_ozon_message_id: Mapped[str] = mapped_column(String(64), default="")
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    last_customer_message_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_message_preview: Mapped[str] = mapped_column(String(255), default="")
    processed_upto_id: Mapped[int] = mapped_column(Integer, default=0)  # локальный Message.id
    bot_replies: Mapped[int] = mapped_column(Integer, default=0)
    bot_errors: Mapped[int] = mapped_column(Integer, default=0)
    # напоминания молчащему клиенту (сбрасываются, когда клиент пишет)
    reminders_sent: Mapped[int] = mapped_column(Integer, default=0)
    # кто ведёт чат при переезде со старого бота: "" — по дате переезда, new — новый бот, old — старый
    owner: Mapped[str] = mapped_column(String(8), default="")
    # о каком товаре чат: portrait — портрет (привязан к заказу или Ozon указал SKU портрета), other — другой товар,
    # "" — неизвестно (Ozon не сообщил товар, отправление не найдено)
    product_kind: Mapped[str] = mapped_column(String(16), default="", index=True)
    last_reminder_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    order: Mapped[Order | None] = relationship(back_populates="chats")
    assigned_user: Mapped[User | None] = relationship()
    messages: Mapped[list["Message"]] = relationship(
        back_populates="chat", order_by="Message.id", cascade="all, delete-orphan"
    )

    @property
    def mode_label(self) -> str:
        return CHAT_MODES.get(self.mode, self.mode)

    @property
    def is_test(self) -> bool:
        return self.source == "test"

    @property
    def is_buyer_chat(self) -> bool:
        return self.is_test or "buyer" in (self.chat_type or "").lower() or not self.chat_type


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("chat_id", "ozon_message_id", name="uq_chat_ozon_msg"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    ozon_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    author: Mapped[str] = mapped_column(String(16))  # customer|bot|manager|seller|support|system
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    send_status: Mapped[str] = mapped_column(String(16), default="ok")  # ok | error | local
    error: Mapped[str] = mapped_column(Text, default="")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)

    chat: Mapped[Chat] = relationship(back_populates="messages")
    user: Mapped[User | None] = relationship()
    attachments: Mapped[list["Attachment"]] = relationship(
        back_populates="message", order_by="Attachment.id", cascade="all, delete-orphan"
    )

    @property
    def author_label(self) -> str:
        if self.author == "manager" and self.user:
            return self.user.display_name
        return AUTHORS.get(self.author, self.author)

    @property
    def is_outgoing(self) -> bool:
        return self.author in ("bot", "manager", "seller")


class Attachment(Base):
    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    url: Mapped[str] = mapped_column(Text, default="")
    local_path: Mapped[str] = mapped_column(Text, default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    mime: Mapped[str] = mapped_column(String(128), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    is_client_photo: Mapped[bool] = mapped_column(Boolean, default=False)
    # откуда фото: "" — от клиента (из чата Ozon или из старого бота), manager — загрузил менеджер
    origin: Mapped[str] = mapped_column(String(16), default="")
    download_error: Mapped[str] = mapped_column(Text, default="")
    download_attempts: Mapped[int] = mapped_column(Integer, default=0)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Модерация изображений Ozon: "" (нет данных) | pending (скрыто на время проверки) | ok | blocked
    moderation: Mapped[str] = mapped_column(String(16), default="")
    moderation_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    moderation_alerted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    message: Mapped[Message] = relationship(back_populates="attachments")
    order: Mapped[Order | None] = relationship(back_populates="attachments")

    @property
    def is_image(self) -> bool:
        if self.mime:
            return self.mime.startswith("image/")
        name = (self.filename or self.url).lower()
        return name.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".bmp")) or "/chat/file/" in name

    MAX_DOWNLOAD_ATTEMPTS = 8

    @property
    def on_moderation(self) -> bool:
        return self.moderation == "pending"

    @property
    def blocked(self) -> bool:
        return self.moderation == "blocked"

    @property
    def download_failed(self) -> bool:
        return not self.local_path and (self.download_attempts or 0) >= self.MAX_DOWNLOAD_ATTEMPTS

    @property
    def waiting(self) -> bool:
        """Файл ещё не у нас: Ozon проверяет изображение или скачивание не завершено."""
        return not self.local_path and not self.blocked and not self.download_failed and bool(self.url)


IMAGE_JOB_STATUSES = {
    "pending": "В очереди бота",
    "claimed": "Передано воркеру",
    "queued": "В очереди воркера",
    "generating": "Генерация",
    "composing": "Сборка макета",
    "completed": "Готово",
    "failed": "Ошибка",
    "unknown": "Неизвестный исход (проверить вручную)",
    "cancelled": "Отменено",
}


class ImageJob(Base):
    """Задание для FolioImageWorker (id — номер задания в терминах Folio API)."""
    __tablename__ = "image_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    worker_id: Mapped[str] = mapped_column(String(36), unique=True)  # UUID задания у воркера
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    prompt: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(64), default="")
    prompt_mode: Mapped[str] = mapped_column(String(16), default="direct")
    width_cm: Mapped[float] = mapped_column(default=30)
    height_cm: Mapped[float] = mapped_column(default=40)
    skip_generation: Mapped[bool] = mapped_column(Boolean, default=False)
    offer_label: Mapped[str] = mapped_column(String(128), default="")
    order_label: Mapped[str] = mapped_column(String(128), default="")
    input_token: Mapped[str] = mapped_column(String(64), unique=True)
    input_attachment_ids: Mapped[list] = mapped_column(JSON, default=list)
    # create — макет по фото клиента; correction — доработка превью задания base_job_id по правкам клиента
    kind: Mapped[str] = mapped_column(String(16), default="create")
    # номер задания у воркера, если он не совпадает с нашим id (задания, перенесённые из старого бота)
    wire_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    base_job_id: Mapped[int | None] = mapped_column(ForeignKey("image_jobs.id"), nullable=True)
    correction: Mapped[str] = mapped_column(Text, default="")
    # что именно подставлено в промпт вместо пожеланий/правок (после обработки ИИ) и как получено
    instruction: Mapped[str] = mapped_column(Text, default="")
    instruction_source: Mapped[str] = mapped_column(String(8), default="")  # rule | llm | raw | manual
    claimed_by: Mapped[str] = mapped_column(String(36), default="")  # X-Folio-Worker-Id
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    print_file: Mapped[str] = mapped_column(Text, default="")
    preview_path: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    layout_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    approval_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # UTC

    order: Mapped[Order] = relationship(back_populates="image_jobs")
    placements: Mapped[list["Placement"]] = relationship(back_populates="job", order_by="Placement.id")
    base_job: Mapped["ImageJob | None"] = relationship(remote_side="ImageJob.id")

    # Воркер хранит номер задания как уникальный, а в его базе уже есть номера старого бота (1…~200),
    # поэтому новые задания идут со сдвигом и с ними не пересекаются.
    WIRE_OFFSET = 1_000_000

    @property
    def worker_number(self) -> int:
        """Номер, под которым задание знает воркер (поле id в заданиях и URL отчётов)."""
        return self.wire_id or (self.id + self.WIRE_OFFSET)

    @property
    def is_correction(self) -> bool:
        return self.kind == "correction"

    @property
    def input_count(self) -> int:
        """Сколько изображений получает воркер: выбранные менеджером или превью базового макета (доработка)."""
        return len(self.input_attachment_ids or []) or (1 if self.is_correction else 0)

    @property
    def status_label(self) -> str:
        return IMAGE_JOB_STATUSES.get(self.status, self.status)

    @property
    def is_active(self) -> bool:
        return self.status in ("pending", "claimed", "queued", "generating", "composing")


class Placement(Base):
    """Размещение печатных файлов в производственной папке воркера (action place_print_files)."""
    __tablename__ = "placements"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("image_jobs.id"), index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    # макет на каждый файл заказа MES по порядку (несколько картин / копии); файлы делятся между размещениями
    slot_jobs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    operation_id: Mapped[str] = mapped_column(String(36), unique=True)
    claim_token: Mapped[str] = mapped_column(String(36))
    layout_version: Mapped[str] = mapped_column(String(64))
    worker_instance_id: Mapped[str] = mapped_column(String(36))
    files: Mapped[list] = mapped_column(JSON, default=list)  # [{serial, instance_code, layout_key, filename, status, ...}]
    pending_serials: Mapped[list] = mapped_column(JSON, default=list)
    # mes — ждём имена файлов от MES | mes_failed | pending — выдано воркеру | finished | failed
    status: Mapped[str] = mapped_column(String(16), default="pending")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    # Заказ в MES (POST /api/v1/folio/orders). Запрос сохраняется до отправки и повторяется без изменений.
    mes_idempotency_key: Mapped[str] = mapped_column(String(36), default="")
    mes_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    mes_order_id: Mapped[str] = mapped_column(String(64), default="")
    mes_error: Mapped[str] = mapped_column(Text, default="")
    mes_error_code: Mapped[str] = mapped_column(String(32), default="")
    mes_attempts: Mapped[int] = mapped_column(Integer, default=0)
    mes_next_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    job: Mapped[ImageJob] = relationship(back_populates="placements")
    order: Mapped["Order"] = relationship(back_populates="placements")
    proofs: Mapped[list["PlacementProof"]] = relationship(back_populates="placement", order_by="PlacementProof.id")

    def proofs_for(self, serial: int) -> list["PlacementProof"]:
        return [x for x in self.proofs if x.serial == serial]

    @property
    def target_order(self) -> "Order":
        """Заказ, который печатается (по умолчанию — заказ макета)."""
        return self.order or self.job.order

    @property
    def status_label(self) -> str:
        return PLACEMENT_STATUSES.get(self.status, self.status)


class PlacementProof(Base):
    """Скриншот папки печати от воркера: файл размещения физически лежит в папке (или почему снимка нет)."""
    __tablename__ = "placement_proofs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    placement_id: Mapped[int] = mapped_column(ForeignKey("placements.id"), index=True)
    serial: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(255), default="")
    path: Mapped[str] = mapped_column(String(512), default="")  # относительно MEDIA_DIR; пусто — снимка нет
    error: Mapped[str] = mapped_column(Text, default="")
    taken_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # UTC
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    placement: Mapped[Placement] = relationship(back_populates="proofs")


PLACEMENT_STATUSES = {
    "mes": "создаём заказ в MES",
    "mes_failed": "ошибка MES",
    "pending": "воркер размещает файлы",
    "finished": "готово",
    "failed": "ошибка размещения",
    "withdrawn": "снят с печати вручную",
}
