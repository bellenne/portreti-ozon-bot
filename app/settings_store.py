"""Настройки, редактируемые из интерфейса. Хранятся в таблице settings по разделам."""
import copy
from pathlib import Path

from sqlalchemy.orm import Session

from .models import Setting

DEFAULT_FIELDS = [
    {"key": "persons", "label": "Кто на портрете",
     "question": "Кто должен быть на портрете (сколько человек/животных и кто именно на каком фото)?",
     "required": True},
    {"key": "composition", "label": "Композиция / поза",
     "question": "Как расположить героев: по пояс, в полный рост, кто где стоит?", "required": True},
    {"key": "background", "label": "Фон",
     "question": "Какой фон нужен: как на фото, однотонный, другой (какой)?", "required": True},
    {"key": "clothes", "label": "Одежда / изменения",
     "question": "Нужно ли поменять одежду, причёску или убрать/добавить детали?", "required": False},
    {"key": "inscription", "label": "Надпись",
     "question": "Нужна ли надпись на портрете? Если да — какая?", "required": False},
    {"key": "wishes", "label": "Доп. пожелания",
     "question": "Есть ли ещё пожелания?", "required": False},
]

_PROMPTS = Path(__file__).parent / "prompts"
# Рабочие промпты нейросети: создание макета ({background} — пожелания клиента) и доработка
# готового превью ({correction} — правки клиента). Лимит воркера — 4000 символов вместе с подстановкой.
CREATE_PROMPT = (_PROMPTS / "create.txt").read_text(encoding="utf-8").strip()
CORRECTION_PROMPT = (_PROMPTS / "correction.txt").read_text(encoding="utf-8").strip()

LEGACY_PROMPT = (
    "Создай художественный портрет по фотографиям клиента для печати на холсте.\n"
    "Товар: {product}\n"
    "Пожелания клиента:\n{details}\n"
    "{notes}"
    "Сохрани сходство лиц, позы, повороты головы и выражения лиц. "
    "Без водяных знаков и лишнего текста, если надпись не указана в пожеланиях."
)

IMAGE_MODELS = {
    "seedream-5-0-lite": "Seedream 5.0 Lite (4K)",
    "seedream-4.5": "Seedream 4.5 (4K)",
    "seedream-5-0-flash": "Seedream 5.0 Flash (2K)",
    "hy-image-v3.5-preview": "HY Image 3.5 (4K)",
}

DEFAULTS: dict[str, dict] = {
    "ozon": {
        "client_id": "",
        "api_key": "",
        "base_url": "https://api-seller.ozon.ru",
        "poll_enabled": True,
        "poll_interval": 20,          # сек, опрос чатов
        "orders_sync_enabled": True,
        "orders_sync_interval": 300,  # сек
        "orders_days": 14,
        "product_filter": [],         # SKU / артикулы (offer_id), пусто = все товары
        "mark_read": True,
        # Тестовый режим: читаем чаты и заказы, бот решает, но в Ozon ничего не отправляется,
        # сообщения не отмечаются прочитанными, макеты и заказы MES не создаются.
        "dry_run": True,
        "webhook_enabled": False,
        "webhook_token": "",
    },
    "llm": {
        "base_url": "http://localhost:11434/v1",
        "model": "qwen3.5:4b",
        "api_key": "",
        "temperature": 0.3,
        "max_tokens": 700,
        "timeout": 120,
        "json_mode": True,
        "disable_thinking": True,
        "history_messages": 24,
    },
    "bot": {
        "enabled": False,
        "shop_name": "Мастерская портретов",
        "shop_info": "Мы рисуем портреты по фотографиям клиентов. Срок изготовления 3–5 рабочих дней после согласования.",
        "product_info": "",
        "min_photos": 1,
        "fields": DEFAULT_FIELDS,
        "ask_layout_approval": True,
        "debounce_seconds": 15,
        "max_bot_replies": 40,
        "handoff_keywords": ["менеджер", "оператор", "живой человек", "позовите человека", "жалоба",
                             "возврат", "верните деньги", "отменить заказ", "отмена заказа"],
        "greeting": ("Здравствуйте! Спасибо за заказ портрета 🎨 Пришлите, пожалуйста, сюда в чат фотографии, "
                     "по которым нужно нарисовать портрет."),
        "handoff_message": "Передаю ваш вопрос менеджеру, он ответит вам в ближайшее время.",
        "complete_message": ("Спасибо! Все данные получены:\n{summary}\n\nЗаказ передан художнику. "
                             "Если захотите что-то изменить — просто напишите сюда."),
        # Фото, которые Ozon скрыл «на время проверки»
        "moderation_wait_hours": 6,   # через сколько часов проверки сообщить менеджеру
        "max_blocked_photos": 3,      # сколько отклонённых Ozon фото допустимо, прежде чем звать менеджера
        "photo_blocked_message": ("Ozon не пропустил одно из ваших фото после автоматической проверки, "
                                  "и оно до нас не дошло 😔 Пришлите, пожалуйста, его ещё раз или другое фото."),
        "auto_start_chat": False,     # писать первым при новом заказе
        "handle_unknown_product": True,
        "extra_rules": "",
        "ignore_before": "",          # ISO-время включения бота: более старые сообщения не обрабатываются
    },
    "images": {
        "enabled": False,
        "public_base_url": "",        # публичный HTTPS-адрес бота, тот же хост, что в ссылке опроса воркера
        "worker_api_key": "",         # общий ключ бота и воркера (WORKER_API_KEY)
        "model": "seedream-5-0-lite",
        "prompt_mode": "direct",
        "prompt_template": CREATE_PROMPT,
        "correction_template": CORRECTION_PROMPT,
        "auto_correction": True,      # правки клиента к макету сразу отправлять на доработку
        "max_corrections": 3,         # сколько доработок по заказу, дальше — менеджер
        "sizes": [],                  # строки "артикул=30x40"
        "default_size": "30x40",
        "auto_generate": True,        # ставить в генерацию, когда бот собрал данные
        "auto_send_layout": False,    # отправлять макет клиенту без проверки менеджером
        "auto_place_without_approval": False,  # сразу в печать, если согласование не нужно
        "layout_message": "Макет вашего портрета готов! Посмотрите, пожалуйста: всё нравится или нужно что-то поправить?",
        "approved_message": "Спасибо! Макет согласован, передаём портрет в печать.",
        "filename_template": "{posting}_{job}_{n}",
        "print_ext": ".jpg",
    },
    "mes": {
        "enabled": False,
        "base_url": "https://customcraft-mes.ru",
        "token": "",                  # ключ folio.send_token из MES → Администрирование → API Ключи
        "shop_id": 0,                 # ID магазина в MES
        "source": "ozon",
        "item_prefix": "portreti",    # order.item_id = <префикс>-<id заказа бота>
        "timeout": 30,
    },
    "general": {
        "timezone": "Europe/Moscow",
    },
}

SECRET_KEYS = {("ozon", "api_key"), ("llm", "api_key"), ("images", "worker_api_key"), ("mes", "token")}


def get_settings(db: Session) -> dict:
    result = copy.deepcopy(DEFAULTS)
    for row in db.query(Setting).all():
        if row.key in result and isinstance(row.value, dict):
            result[row.key].update(row.value)
    return result


def save_section(db: Session, section: str, values: dict) -> None:
    row = db.get(Setting, section)
    current = dict(row.value) if row and isinstance(row.value, dict) else {}
    current.update(values)
    if row:
        row.value = current
    else:
        db.add(Setting(key=section, value=current))
    db.commit()
