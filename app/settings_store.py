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
    "flux-3-image-klein": "Flux 3 Image Klein (4K)",  # нужен воркер с поддержкой этой модели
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
        # в тестовом режиме тоже искать чаты новых заказов через /v1/chat/start (приветствие не отправляется)
        "link_via_start_chat": False,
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
        "confirm_all_photos": False,  # спрашивать «это все фото?» и ждать подтверждения (тормозит заказы)
        "fields": DEFAULT_FIELDS,
        "ask_layout_approval": True,
        "debounce_seconds": 15,
        "max_bot_replies": 40,
        "handoff_keywords": ["менеджер", "оператор", "живой человек", "позовите человека", "жалоба",
                             "возврат", "верните деньги", "отменить заказ", "отмена заказа"],
        "greeting": ("Здравствуйте! Спасибо за заказ портрета 🎨 Пришлите, пожалуйста, сюда в чат фотографии, "
                     "по которым нужно нарисовать портрет."),
        "handoff_message": "Передаю ваш вопрос менеджеру, он ответит вам в ближайшее время.",
        # в нерабочее время вместо handoff_message; {schedule} — график, {when} — когда менеджер ответит
        # {now} — «Рабочий день менеджера закончился» / «…ещё не начался» / «Сегодня у менеджера выходной»
        "offhours_message": ("{now}, сейчас он не может с вами связаться. "
                             "Менеджер работает {schedule} и ответит вам {when}."),
        "complete_message": ("Спасибо! Все данные получены:\n{summary}\n\nЗаказ передан художнику. "
                             "Если захотите что-то изменить — просто напишите сюда."),
        # Фото не в пропорциях картины (квадратное на 30×40 и т.п.) — предупредить клиента один раз
        "proportion_notice_enabled": True,
        "proportion_message": ("Обратите внимание: ваше фото {photo}, а картина {canvas} — {size}. Чтобы "
                               "изображение поместилось без растягивания, края фона {sides} будут аккуратно "
                               "дорисованы под размер картины. Если хотите другую ориентацию картины "
                               "(вертикальную или горизонтальную) — напишите."),
        # Заказ на несколько картин (кол-во > 1 или несколько заказов покупателя в одном чате) — вести менеджеру
        "multi_to_manager": True,
        # Напоминания клиенту, который не отвечает, пока бот собирает данные
        "reminders_enabled": True,
        "reminder_after_hours": 3,    # через сколько часов молчания напоминать (и между напоминаниями)
        "reminder_max": 3,            # сколько напоминаний; после последнего — чат менеджеру
        "reminder_from": "10:00",     # писать клиентам только в это время (часовой пояс магазина)
        "reminder_to": "20:00",
        "reminder_message": ("Здравствуйте! Напоминаем о вашем заказе портрета 🎨 Чтобы мы могли передать его "
                             "в работу, осталось:\n{todo}\n\nОтветьте, пожалуйста, здесь в чате."),
        "reminder_message_repeat": ("Здравствуйте! Мы всё ещё ждём от вас ответ по заказу портрета — без этого "
                                    "не сможем начать работу:\n{todo}\n\nЕсли есть вопросы, напишите, "
                                    "мы поможем."),
        # Фото, которые Ozon скрыл «на время проверки»
        "moderation_wait_hours": 6,   # через сколько часов проверки сообщить менеджеру
        "max_blocked_photos": 3,      # сколько отклонённых Ozon фото допустимо, прежде чем звать менеджера
        "photo_blocked_message": ("Ozon не пропустил одно из ваших фото после автоматической проверки, "
                                  "и оно до нас не дошло 😔 Пришлите, пожалуйста, его ещё раз или другое фото."),
        "auto_start_chat": False,     # писать первым при новом заказе
        "handle_unknown_product": True,
        "extra_rules": "",
        "ignore_before": "",          # ISO-время включения бота: более старые сообщения не обрабатываются
        # переезд со старого бота: заказы, принятые Ozon раньше этого момента (UTC, ISO), ведёт старый бот
        "takeover_from": "",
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
        "rewrite_wishes": True,       # пожелания и правки клиента переписывать ИИ в инструкцию для нейросети
        # Фото «как есть» (без генерации): пожеланий нет, фото одно, разрешение и пропорции подходят.
        # Разрешение: фото as_is_photo_px годится для макета до as_is_layout_px по длинной стороне (и пропорционально).
        "auto_as_is": True,
        "as_is_photo_px": 2500,
        "as_is_layout_px": 3500,
        "as_is_max_crop": 8,          # %, сколько можно обрезать при подгонке пропорций (воркер обрезает, не дорисовывает)
        "wishes_prompt": "",          # своя инструкция для этого (пусто — prompts/wishes.txt)
        "max_corrections": 3,         # сколько доработок по заказу, дальше — менеджер
        "sizes": [],                  # строки "артикул=30x40"
        "default_size": "30x40",
        "auto_generate": True,        # ставить в генерацию, когда бот собрал данные
        "auto_send_layout": False,    # отправлять макет клиенту без проверки менеджером
        "auto_place_without_approval": False,  # сразу в печать, если согласование не нужно
        # {hours} — часы на согласование, {deadline} — срок («завтра до 12:00»), {schedule} — рабочее время
        "layout_message": ("Ваш макет готов! 🎨 Пожалуйста, внимательно проверьте его и напишите, всё ли устраивает "
                           "или что поправить.\n\n⏰ На согласование отводится {hours} ч рабочего времени "
                           "({schedule}) — {deadline}. Если до этого времени ответа не будет, макет автоматически "
                           "уйдёт в печать."),
        "approval_hours": 6,          # рабочих часов на согласование макета
        "auto_print_on_timeout": True,  # без ответа клиента к сроку — в печать
        "timeout_message": "Время на согласование макета истекло — отправили ваш портрет в печать. Спасибо за заказ!",
        "approved_message": "Спасибо! Макет согласован, передаём портрет в печать.",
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
        # рабочее время менеджеров (в часовом поясе выше); вне его клиенту говорим, когда ответят
        "work_start": "09:00",
        "work_end": "18:00",
        "work_days": [1, 2, 3, 4, 5],  # 1 — понедельник … 7 — воскресенье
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
