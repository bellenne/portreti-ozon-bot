"""ИИ-агент: ведёт диалог с клиентом и собирает данные для портрета.

Детерминированная часть (подсчёт фото, проверка полноты, ключевые слова для передачи менеджеру,
лимиты) выполняется кодом, а модель отвечает только за текст ответа и извлечение данных
из реплик клиента. Это делает поведение маленькой модели (Qwen 3.5 4B) предсказуемым.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from . import images, schedule, services
from .llm import LLMClient, LLMError, extract_json
from .models import Chat, Message, Order, utcnow

log = logging.getLogger(__name__)

DISCRETION = "на усмотрение художника"
# признаки того, что модель записала не ответ клиента, а вопрос/варианты/заглушку
_NOT_ANSWER = re.compile(r"\?|нужен выбор|на выбор|не указан|не заполн|уточн|неизвестн|не выбран|не решил|"
                         r"предлож|вариант|^\s*(null|none|-|—)\s*$", re.I)
_DISCRETION_RE = re.compile(r"усмотрен|на ваш (вкус|выбор)|придумайте|сами реш|как лучше|доверя|на свой вкус|"
                            r"фантази|выбор за вами|на ваше решение|без разницы|не важно какой|любой фон", re.I)
# «оставьте как есть / оригинальный фон» и т.п. — ответ «как на фото»
_AS_IS_SAID = re.compile(r"остав\w*|как есть|оригинал\w*|не меня\w*|без изменени|как на фото|исходн|прежн|старый фон", re.I)
_AS_IS_VALUE = re.compile(r"как на (фото|оригинал)|как есть|оригинал|без изменени|исходн|остав|прежн|старый", re.I)
# «пожеланий нет»
_NO_WISHES = re.compile(r"пожелани\w*\s+(больше\s+)?нет|без\s+пожелани|больше\s+ничего|ничего\s+(больше\s+)?не\s+нужно|"
                        r"нет\s+пожелани|других\s+пожелани\w*\s+нет|больше\s+нет", re.I)
# отмена, возврат, жалоба — всегда к менеджеру
_CANCEL = re.compile(r"отмен|возврат|верн\w*\s+(мне\s+)?(деньг|средств|оплат)|жалоб|претензи|обман|мошен", re.I)
# ссылки (кроме файлов Ozon) бот открыть не может
# файл-документ в чате Ozon: «[IMG_123.jpg (418.392KB)]()» — картинкой не открывается
_DOC_FILE = re.compile(r"\[[^\]]+\.(jpe?g|png|heic|webp|pdf)\s*\([^)]*[kmgкмг]b\)\]\(\s*\)", re.I)
_LINK = re.compile(r"https?://(?![^\s)]*ozon\.ru)[^\s)\]]+", re.I)
_WORD = re.compile(r"[a-zа-яё0-9]+", re.I)

YES = {"да", "yes", "true", "нужно", "нужен", "надо", "1"}
NO = {"нет", "no", "false", "не нужно", "не надо", "не нужен", "0"}


@dataclass
class Decision:
    reply: str = ""
    extracted: dict = field(default_factory=dict)
    photos_done: bool | None = None
    layout_approval: bool | None = None
    handoff: bool = False
    handoff_reason: str = ""
    layout_accepted: bool | None = None
    layout_changes: str = ""


def _as_bool(v) -> bool | None:
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in YES:
        return True
    if s in NO:
        return False
    return None


def parse_decision(data: dict, field_keys: set[str]) -> Decision:
    extracted = {}
    raw = data.get("extracted") or {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in field_keys and v not in (None, "", [], {}):
                extracted[k] = v if isinstance(v, str) else (", ".join(map(str, v)) if isinstance(v, list) else str(v))
    return Decision(
        reply=str(data.get("reply") or "").strip(),
        extracted=extracted,
        photos_done=_as_bool(data.get("photos_done")),
        layout_approval=_as_bool(data.get("layout_approval")),
        handoff=bool(_as_bool(data.get("handoff"))),
        handoff_reason=str(data.get("handoff_reason") or "").strip(),
        layout_accepted=_as_bool(data.get("layout_accepted")),
        layout_changes=str(data.get("layout_changes") or "").strip(),
    )


_STOP = {"как", "что", "это", "для", "или", "так", "вот", "все", "всё", "мне", "нам", "вам", "вас", "его", "она",
          "они", "оно", "там", "тут", "уже", "еще", "ещё", "можно", "нужно", "надо", "хочу", "хотим", "пожалуйста",
          "спасибо", "здравствуйте", "добрый", "день", "будет", "быть", "есть", "чтобы", "только", "очень"}


def _stems(text: str) -> set[str]:
    # грубая основа слова: отрезаем окончание (мама/мамы → мам, фоном → фон)
    return {w.lower()[:max(3, min(5, len(w) - 2))] for w in _WORD.findall(text or "")
            if (len(w) >= 3 or w.isdigit()) and w.lower() not in _STOP}


def clean_extracted(extracted: dict, fields: list[dict], customer_texts: list[str]) -> tuple[dict, list[str]]:
    """Отбрасывает «ответы», которых клиент не давал: вопросы, варианты, текст анкеты, слова не из переписки.

    Маленькая модель иногда записывает в поле собственный вопрос («нужен выбор: как на фото или …»)
    или додумывает. Значение принимается, только если его слова есть в сообщениях клиента
    (или клиент явно оставил выбор мастеру).
    """
    questions = {f["key"]: f.get("question", "") for f in fields}
    said = " ".join(customer_texts)
    said_stems = _stems(said)
    kept, dropped = {}, []
    for key, value in extracted.items():
        v = str(value).strip()
        if _DISCRETION_RE.search(v) and _DISCRETION_RE.search(said):
            kept[key] = DISCRETION
            continue
        if _AS_IS_VALUE.search(v) and _AS_IS_SAID.search(said) and not _NOT_ANSWER.search(v):
            kept[key] = v
            continue
        stems = _stems(v)
        q_stems = _stems(questions.get(key, ""))
        grounded = bool(stems & said_stems) or v.lower() in {"нет", "не нужно", "не нужна", "без надписи"} and bool(
            re.search(r"\bнет\b|не нуж|без ", said, re.I))
        copied_question = bool(stems) and stems <= q_stems and not stems <= said_stems
        if not v or _NOT_ANSWER.search(v) or not grounded or copied_question:
            dropped.append(f"{key}={v}")
            continue
        kept[key] = v
    return kept, dropped


# ---------- промпт ----------

def build_system_prompt(cfg: dict, order: Order) -> str:
    bot = cfg["bot"]
    details = order.details or {}
    n_photos = services.photos_count(order)
    min_photos = int(bot.get("min_photos", 1) or 0)
    completed = order.status not in ("new", "collecting")
    awaiting_layout = order.status == "layout_sent"

    lines = [
        f"Ты — вежливый помощник магазина «{bot.get('shop_name') or 'Мастерская портретов'}» в чате Ozon "
        "с покупателем. Магазин рисует портреты по фотографиям.",
    ]
    if bot.get("shop_info"):
        lines.append(f"Информация о магазине: {bot['shop_info']}")
    product = order.product_name or bot.get("product_info") or ""
    if product:
        lines.append(f"Товар в заказе: {product}")
    im = cfg.get("images", {})
    hours = f"{float(im.get('approval_hours', 6) or 6):g}"
    work = schedule.schedule_text(cfg)
    approval = (f"Согласование макета: готовый макет присылаем в этот чат, на ответ отводится {hours} ч рабочего "
                f"времени ({work})")
    approval += (", если клиент не ответит — макет автоматически уходит в печать." if im.get("auto_print_on_timeout")
                 else ".")
    lines.append(approval)
    try:
        cw, ch_, ori = images.oriented_size(order, cfg)
        shape = {"square": "квадратное", "landscape": "горизонтальное", "portrait": "вертикальное"}.get(ori)
        lines.append(f"Картина: {'вертикальная' if ch_ > cw else 'горизонтальная'} {cw:g}×{ch_:g} см"
                     + (f", фото клиента {shape}" if shape else "")
                     + ". Клиент может выбрать вертикальную или горизонтальную картину того же размера; если "
                     "пропорции фото не совпадают с картиной, края фона аккуратно дорисовываются без растягивания.")
    except Exception:  # noqa: BLE001
        pass
    lines.append(f"Менеджер работает {work}. Сейчас " + ("рабочее время." if schedule.is_work_time(cfg) else
                 f"нерабочее время, менеджер ответит {schedule.manager_back_text(cfg)}."))
    lines.append("")

    if awaiting_layout:
        lines += [
            "КЛИЕНТУ ОТПРАВЛЕН МАКЕТ ПОРТРЕТА на согласование"
            + (f" (срок ответа — {schedule.deadline_text(cfg, order.last_image_job.approval_deadline)})"
               if order.last_image_job and order.last_image_job.approval_deadline else "")
            + ". Определи по ответу клиента:",
            "- клиент согласовал макет (нравится, всё хорошо, согласовано, можно печатать) → layout_accepted=true, "
            "в reply коротко поблагодари;",
            "- клиент просит что-то изменить → layout_accepted=false, в layout_changes перечисли все правки "
            "своими словами, в reply скажи, что правки записаны и дизайнер посмотрит, как это можно сделать, "
            "и если получится — реализует (ничего не обещай: без «сделаем», «конечно», «без проблем»);",
            "- клиент хочет оставить своё оригинальное фото без обработки («оставьте оригинал», «как на фото») — "
            "это НЕ согласование: layout_accepted=false;",
            "- клиент задаёт вопрос или ответ непонятен → layout_accepted=null; если не можешь ответить — handoff=true.",
            "",
        ]
    elif completed:
        lines += [
            "ДАННЫЕ ЗАКАЗА УЖЕ СОБРАНЫ и переданы в работу. Если клиент благодарит или прощается — ответь коротко.",
            "Если клиент хочет что-то изменить, уточнить, прислал новые фото или задаёт любой вопрос — "
            "поставь handoff=true.",
            "",
        ]
    else:
        lines.append("ТВОЯ ЗАДАЧА — собрать у клиента данные для заказа. Текущее состояние:")
        photo_state = f"получено {n_photos} шт. (нужно минимум {min_photos})"
        if order.photos_done:
            photo_state += ", клиент подтвердил, что все фото отправлены"
        lines.append(f"1. Фотографии: {photo_state}.")
        on_check = len(order.photos_on_moderation)
        if on_check:
            lines.append(f"   Из них {on_check} шт. Ozon скрыл на время автоматической проверки (у клиента они "
                         "выглядят как «Скрыли изображение на время проверки»). Это нормально: фото до нас дойдут "
                         "после проверки. НЕ проси прислать их повторно — продолжай собирать остальные данные.")
        blocked = len(order.photos_blocked)
        if blocked:
            lines.append(f"   {blocked} фото Ozon не пропустил после проверки — они до нас не дошли и не считаются.")
        lines.append("2. Вопросы анкеты (key — описание — текущее значение):")
        for f in services.form_fields(cfg):
            val = details.get(f["key"])
            if f.get("silent"):
                lines.append(f"   - {f['key']} — пожелания клиента по макету (НЕ спрашивай о них, только записывай, "
                             f"если клиент сам написал) — {val if services.field_filled(val) else 'пусто'}")
                continue
            mark = "обязательно" if f.get("required") else "необязательно, спроси один раз, «нет» — тоже ответ"
            lines.append(f"   - {f['key']} — {f['question']} ({mark}) — "
                         f"{val if services.field_filled(val) else 'НЕ ЗАПОЛНЕНО'}")
        missing = services.missing_items(order, cfg)
        if missing:
            lines.append("Ещё не собрано: " + "; ".join(missing) + ".")
        lines.append("")

    lines += [
        "ПРАВИЛА:",
        "- Пиши по-русски, коротко и дружелюбно (1–3 предложения). Задавай не больше 1–2 вопросов за раз.",
        "- Не переспрашивай то, что уже заполнено. Сначала попроси фото, потом задавай вопросы анкеты.",
        "- Согласование макета обязательно для каждого заказа: готовый макет всегда присылаем сюда в чат на проверку. "
        "НЕ спрашивай, нужно ли согласование. Если клиент просит без согласования или «сразу в печать» — вежливо "
        "объясни, что макет всё равно пришлём на проверку перед печатью, это быстро.",
        ("- Фото клиент присылает прямо в этот чат. Когда фото пришли, уточни, все ли это фото. "
         "photos_done=true ставь только когда клиент подтвердил, что больше фото не будет."
         if bot.get("confirm_all_photos") else
         "- Фото клиент присылает прямо в этот чат. Если фото уже есть — НЕ спрашивай, все ли это фото, "
         "переходи к вопросам анкеты."),
    ]
    if order.photos_on_moderation:  # иначе модель приплетает «проверку Ozon» к любым проблемам с фото
        lines.append("- Если клиент спрашивает, почему его фото «скрыты на время проверки», объясни: это "
                     "автоматическая проверка Ozon, фото станут доступны после неё, присылать заново не нужно.")
    lines += [
        "- Ты НЕ видишь фотографии. Никогда не оценивай их качество, содержание и не пиши, что фото «подходят» "
        "или «их достаточно».",
        "- Сообщай клиенту только факты из «Информации о магазине». Не придумывай цены, сроки, способы доставки, "
        "скидки, гарантии и услуги.",
        "- Пожелания клиента по макету (фон, стиль, надпись, коллаж из нескольких фото, убрать/добавить людей, "
        "поменять одежду, ретушь и т.п.) ЗАПИСЫВАЙ в анкету, но НИЧЕГО НЕ ОБЕЩАЙ: не пиши «сделаем», «конечно», "
        "«без проблем», «получится», «всё будет», «уберём», «добавим», «заменим» и НЕ пересказывай пожелания "
        "в ответе (можно ошибиться в деталях). Отвечай примерно так: «Записали ваши пожелания. Дизайнер посмотрит, "
        "как это можно сделать, и если получится — реализует». Так же отвечай, если клиент спрашивает, можно ли "
        "так сделать. Менеджера (handoff) из-за пожеланий по макету не зови.",
        "- Исключение: если в «Информации о магазине» прямо сказано, что так НЕ делаем (например, коллаж или "
        "надпись), — вежливо скажи об этом своими словами по информации о магазине, ничего не записывай и "
        "менеджера не зови.",
        "- Ссылки (Google Диск, Яндекс Диск, облака) ты открыть не можешь. Если клиент прислал ссылку вместо фото — "
        "попроси прислать фото прямо в этот чат как изображение (не ссылкой и не файлом-документом).",
        "- Не здоровайся повторно, если магазин уже писал клиенту.",
        "- handoff=true, если: клиент просит менеджера/человека; недоволен или жалуется; хочет отменить, "
        "вернуть или изменить заказ; просит сделать срочно или успеть к определённой дате; спрашивает то, "
        "чего нет в информации выше (кроме пожеланий по макету — на них отвечай по правилу выше); "
        "ты не понимаешь, что он хочет.",
        "- Никогда не говори, что ты нейросеть или бот, если клиент не спрашивает прямо.",
    ]
    if bot.get("extra_rules"):
        lines.append(f"- {bot['extra_rules']}")
    fields = services.form_fields(cfg)
    slots = ", ".join(f'"{f["key"]}": null' for f in fields)
    field_map = "; ".join(f'{f["key"]} = {f["label"]}' for f in fields)
    catch_all = services.catch_all_field(fields)
    lines += [
        "",
        "КАК ЗАПОЛНЯТЬ extracted:",
        f"- Поля анкеты (ключ = смысл): {field_map}. Других ключей не используй.",
        "- Записывай только то, что клиент САМ ответил, коротко и его словами. Никогда не записывай вопросы, "
        "варианты на выбор, свои предложения или текст вопросов анкеты.",
        "- Клиент часто отвечает сразу на несколько вопросов или на вопрос, который ему ещё не задавали. "
        "Проверь КАЖДОЕ поле анкеты: если в новых сообщениях клиента есть ответ на него — заполни это поле, "
        "даже если спрашивали о другом. Например, если клиент написал «фон синий» — заполни поле фона.",
    ]
    if catch_all:
        lines.append(f"- Все пожелания клиента по макету, для которых нет своего поля (убрать/добавить людей или "
                     f"предметы, поза, одежда, ретушь, надпись, стиль и т.п.), запиши в поле {catch_all['key']} — "
                     f"коротко, словами клиента. Только новые пожелания из последних сообщений.")
    lines += [
        "- Если клиент спрашивает, сомневается, просит совета или выбирает между вариантами — поле оставь null, "
        "а в reply предложи 2–3 конкретных варианта и спроси, какой ему ближе.",
        f"- Если клиент оставляет выбор вам («на ваше усмотрение», «на ваш вкус», «придумайте сами», "
        f"«как лучше», «доверяю вам») — запиши «{DISCRETION}» и подтверди это в reply.",
        "- В reply не спрашивай о том, что клиент уже сообщил.",
        "",
        "Ответь ТОЛЬКО JSON-объектом без пояснений, строго такого вида:",
        '{"reply": "текст ответа клиенту", "extracted": {' + slots + '}, "photos_done": null, '
        '"handoff": false, "handoff_reason": ""}',
        "В extracted замени null на значение только для полей, на которые клиент ответил в новых сообщениях.",
        "photos_done: true, false или null (если клиент об этом не сказал).",
    ]
    if awaiting_layout:
        lines.append('Дополнительно добавь в JSON поля "layout_accepted": true|false|null и "layout_changes": "".')
    return "\n".join(lines)


def build_transcript(messages: list[Message], limit: int) -> str:
    lines = []
    for m in messages[-limit:]:
        if m.author == "system" or m.send_status == "dry_run":
            continue  # тестовые ответы бота клиент не видел
        who = "Клиент" if m.author == "customer" else "Магазин"
        text = (m.text or "").strip()
        photos = sum(1 for a in m.attachments if a.is_image or a.on_moderation or a.blocked)
        others = len(m.attachments) - photos
        parts = []
        if photos:
            note = ""
            if any(a.on_moderation for a in m.attachments):
                note = ", Ozon скрыл их на время проверки"
            elif any(a.blocked for a in m.attachments):
                note = ", Ozon не пропустил их после проверки"
            parts.append(f"[прислал фото: {photos} шт.{note}]" if m.author == "customer"
                         else f"[отправлено фото: {photos}]")
        if others:
            parts.append(f"[файл: {others} шт.]")
        if text:
            parts.append(text[:1000])
            if m.author == "customer" and _LINK.search(text):
                parts.append("[это ссылка, а не фото — открыть её мы не можем]")
            if m.author == "customer" and _DOC_FILE.search(text) and not photos:
                parts.append("[клиент прислал файл-документ, он не открывается — нужно прислать как обычное фото]")
        if parts:
            lines.append(f"{who}: {' '.join(parts)}")
    return "\n".join(lines)


def ask_llm(cfg: dict, order: Order, chat: Chat) -> Decision:
    client = LLMClient(cfg["llm"])
    system = build_system_prompt(cfg, order)
    transcript = build_transcript(chat.messages, int(cfg["llm"].get("history_messages", 24)))
    user = f"Переписка (последние сообщения):\n{transcript}\n\nСформируй JSON-ответ на последние сообщения клиента."
    keys = {f["key"] for f in services.form_fields(cfg)}
    last_err: Exception | None = None
    for attempt in range(2):
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        if attempt:
            msgs.append({"role": "user", "content": "Ответ должен быть ТОЛЬКО валидным JSON-объектом."})
        try:
            raw = client.chat(msgs)
            decision = parse_decision(extract_json(raw), keys)
            if decision.reply or decision.handoff:
                return decision
            last_err = ValueError(f"Пустой ответ модели: {raw[:200]}")
        except (LLMError, ValueError) as e:
            last_err = e
            log.warning("LLM attempt %s failed: %s", attempt + 1, e)
            if isinstance(e, LLMError):
                break
    raise LLMError(str(last_err))


# ---------- основной цикл обработки чата ----------

def handoff(db: Session, cfg: dict, chat: Chat, reason: str, notify_client: bool = True) -> None:
    chat.mode = "manager"
    chat.needs_attention = True
    chat.handoff_reason = reason
    services.add_note(db, chat, f"Передано менеджеру: {reason}")
    db.commit()
    off = cfg["bot"].get("offhours_message")
    if off and not schedule.is_work_time(cfg):
        # нерабочее время / выходные: честно говорим, когда менеджер ответит (даже если бот уже ответил)
        services.send_text(db, cfg, chat, off.replace("{schedule}", schedule.schedule_text(cfg))
                                             .replace("{when}", schedule.manager_back_text(cfg))
                                             .replace("{now}", schedule.offhours_reason(cfg)), "bot")
        services.add_note(db, chat, "🌙 Нерабочее время — клиенту сказали, когда ответит менеджер")
        db.commit()
    elif notify_client and cfg["bot"].get("handoff_message"):
        services.send_text(db, cfg, chat, cfg["bot"]["handoff_message"], "bot")


def _discretion_fallback(chat: Chat, new_msgs: list[Message], fields: list[dict], details: dict) -> dict:
    """«На ваше усмотрение» / «фон оставьте»: модель иногда подтверждает это в ответе, но не заполняет поле.

    Поле берём из слов клиента («фон на ваше усмотрение») или из последнего заданного ему вопроса.
    «Оставить как есть» применяем только к полю, названному клиентом (иначе «оставьте морщины» стало бы фоном).
    """
    text = " ".join(m.text or "" for m in new_msgs)
    if not _DISCRETION_RE.search(text):
        if _AS_IS_SAID.search(text):
            said = _stems(text)
            for f in fields:
                if not services.field_filled(details.get(f["key"])) and _stems(f["label"]) & said \
                        and re.search(r"фон", f["label"], re.I):
                    return {f["key"]: "как на фото"}
        return {}
    empty = [f for f in fields if not services.field_filled(details.get(f["key"]))]
    said = _stems(text)
    target = next((f for f in empty if _stems(f["label"]) & said), None)
    if not target:
        first_new = min(m.id for m in new_msgs)
        asked = [m for m in chat.messages if m.id < first_new and m.is_outgoing]
        if asked:
            q = _stems(asked[-1].text)
            scored = sorted(empty, key=lambda f: -len(_stems(f.get("question", "") + " " + f["label"]) & q))
            if scored and _stems(scored[0].get("question", "") + " " + scored[0]["label"]) & q:
                target = scored[0]
    return {target["key"]: DISCRETION} if target else {}


_MORE_PHOTOS = re.compile(r"(ещ[её]|сейчас|потом|позже)\s+(\w+\s+)?(фото|пришл|отправл|скин)|не\s+все\s+фото|"
                          r"ещ[её]\s+(одн|пар|нескольк)", re.I)


def _no_wishes_fallback(new_msgs: list[Message], fields: list[dict], details: dict, extracted: dict) -> dict:
    """«Пожеланий нет» → поле пожеланий = «нет», если оно пустое (иначе обязательное поле держит заказ)."""
    text = " ".join(m.text or "" for m in new_msgs)
    if not _NO_WISHES.search(text):
        return {}
    for f in fields:
        if re.search(r"пожелан|коммент|wish|дополн|доп\.", f["key"] + " " + f["label"], re.I):
            if not services.field_filled(details.get(f["key"])) and f["key"] not in extracted:
                return {f["key"]: "нет"}
    return {}


_ALL_PHOTOS = re.compile(r"(все|всё)\s+фото|фото\w*\s+(все|всё)|больше\s+(фото\w*\s+)?(нет|не\s+будет)|"
                         r"это\s+(все|всё)|только\s+(эт|одн)|других\s+(фото\w*\s+)?нет|"
                         r"фото\w*\s+(одн|одна|одно)\b|(одн[ао]|одна)\s+фото", re.I)
_YES = re.compile(r"(^|\W)(да|все|всё|ага|угу|верно|именно|да,)(\W|$)", re.I)


def _confirms_all_photos(chat: Chat, new_msgs: list[Message]) -> bool:
    """Клиент сам сказал, что фото больше не будет: явно или ответом «да/все» на вопрос про фото."""
    text = " ".join(m.text or "" for m in new_msgs)
    if _ALL_PHOTOS.search(text):
        return True
    first_new = min(m.id for m in new_msgs)
    seen = [m for m in chat.messages if m.id < first_new and m.is_outgoing and m.send_status != "dry_run"]
    if not seen:  # в тестовом режиме клиент видит только ответы сотрудников; если их нет — смотрим ответ бота
        seen = [m for m in chat.messages if m.id < first_new and m.is_outgoing]
    asked = bool(seen) and "фото" in (seen[-1].text or "").lower()
    return asked and bool(_YES.search(text))


def _keyword_hit(texts: list[str], keywords: list[str]) -> str | None:
    joined = " ".join(texts).lower()
    for kw in keywords:
        kw = kw.strip().lower()
        if kw and kw in joined:
            return kw
    return None


def process_chat(db: Session, cfg: dict, chat: Chat) -> None:
    new_msgs = [m for m in chat.messages if m.id > chat.processed_upto_id and m.author == "customer"]
    if not new_msgs:
        return
    upto = max(m.id for m in chat.messages)

    order = services.ensure_order(db, chat, cfg)
    multi = services.multi_reason(db, order) if cfg["bot"].get("multi_to_manager", True) else ""
    if multi and chat.mode == "bot" and not chat.is_test:
        # несколько картин (или несколько заказов в чате) — бот ведёт только по одному портрету
        chat.processed_upto_id = max(m.id for m in chat.messages)
        db.commit()
        handoff(db, cfg, chat, f"несколько картин: {multi}")
        return
    # фото из новых сообщений клиента → в заказ
    for m in new_msgs:
        for att in m.attachments:
            if att.order_id != order.id:
                att.order = order
            if att.is_image or att.on_moderation or att.blocked:
                att.is_client_photo = True
    want = _orientation_request(" ".join(m.text or "" for m in new_msgs))
    if want and want != order.orientation:
        order.orientation = want
        services.add_note(db, chat, f"🔄 Клиент просит {'вертикальную' if want == 'portrait' else 'горизонтальную'}"
                                    " картину")
    db.commit()
    db.refresh(order)  # актуальный список фото

    if chat.mode != "bot":
        chat.processed_upto_id = upto
        chat.needs_attention = True
        db.commit()
        return

    bot = cfg["bot"]
    kw = _keyword_hit([m.text for m in new_msgs], bot.get("handoff_keywords", []))
    if not kw:
        hit = _CANCEL.search(" ".join(m.text or "" for m in new_msgs))
        kw = hit.group(0) if hit else None
    if kw:
        chat.processed_upto_id = upto
        handoff(db, cfg, chat, f"клиент написал «{kw}»")
        return
    if chat.bot_replies >= int(bot.get("max_bot_replies", 40)):
        chat.processed_upto_id = upto
        handoff(db, cfg, chat, "превышен лимит ответов бота")
        return

    was_complete = order.status not in ("new", "collecting")
    awaiting_layout = order.status == "layout_sent"
    db.commit()  # не держим транзакцию во время запроса к модели
    try:
        decision = ask_llm(cfg, order, chat)
    except LLMError as e:
        chat.bot_errors += 1
        chat.processed_upto_id = upto
        handoff(db, cfg, chat, f"ошибка ИИ: {e}"[:500])
        return

    # здороваемся только первым сообщением магазина (и в шаблонах приветствия/напоминаний)
    if decision.reply and any(m.is_outgoing for m in chat.messages):
        decision.reply = strip_greeting(decision.reply)

    # применяем извлечённые данные (только подтверждённые словами клиента)
    customer_texts = [m.text for m in chat.messages if m.author == "customer" and m.text][-12:]
    fields = services.form_fields(cfg)
    decision.extracted, dropped = clean_extracted(decision.extracted, fields, customer_texts)
    if dropped:
        services.add_note(db, chat, "Бот не записал (клиент этого не говорил): " + "; ".join(dropped))
    if not decision.extracted:
        decision.extracted = _discretion_fallback(chat, new_msgs, fields, order.details or {})
    decision.extracted.update(_no_wishes_fallback(new_msgs, fields, order.details or {},
                                                  decision.extracted))
    catch_all = services.catch_all_field(fields)
    if catch_all and catch_all["key"] in decision.extracted:  # пожелания накапливаем, а не перезаписываем
        decision.extracted[catch_all["key"]] = services.merge_wishes(
            str((order.details or {}).get(catch_all["key"]) or ""), decision.extracted[catch_all["key"]])
    if decision.extracted:
        details = dict(order.details or {})
        details.update(decision.extracted)
        order.details = details
    if decision.photos_done and not _confirms_all_photos(chat, new_msgs):
        decision.photos_done = None  # модель решила за клиента — ждём явного подтверждения
    if decision.photos_done is False and not _MORE_PHOTOS.search(" ".join(m.text or "" for m in new_msgs)):
        decision.photos_done = None  # «ещё не все фото» клиент не говорил
    decision.layout_approval = None  # согласование обязательно всегда — слова клиента о нём не меняют заказ
    if decision.photos_done is not None and services.photos_count(order) > 0:
        order.photos_done = decision.photos_done
    if awaiting_layout:
        decision.layout_approval = None  # на этом этапе вопрос о согласовании уже решён
        decision.extracted = {}  # пожелания после отправки макета — это правки, а не тихая смена анкеты
    if decision.layout_approval is not None:
        order.layout_approval = decision.layout_approval
    chat.processed_upto_id = upto
    if decision.extracted or decision.photos_done is not None or decision.layout_approval is not None:
        changes = [f"{k}={v}" for k, v in decision.extracted.items()]
        if decision.photos_done is not None:
            changes.append(f"фото_все={decision.photos_done}")
        if decision.layout_approval is not None:
            changes.append(f"согласование={decision.layout_approval}")
        services.add_note(db, chat, "Бот записал: " + "; ".join(changes))
    db.commit()

    if awaiting_layout and not decision.handoff and decision.layout_accepted is not None:
        _layout_answer(db, cfg, chat, order, decision, new_msgs)
        return

    if decision.handoff:
        if decision.reply and not bot.get("handoff_message"):
            services.send_text(db, cfg, chat, decision.reply, "bot")
        handoff(db, cfg, chat, decision.handoff_reason or "решение ИИ")
        return

    if not was_complete and not services.missing_items(order, cfg):
        if not order.photos_waiting:
            _complete(db, cfg, chat, order)
            return
        # Всё собрано, но фото ещё на проверке Ozon или скачиваются — завершим, когда они придут
        if not chat.handoff_reason.startswith("ждём фото"):
            services.add_note(db, chat, f"🕓 Данные собраны, ждём {len(order.photos_waiting)} фото "
                                        "(проверка Ozon / скачивание)")
            chat.handoff_reason = "ждём фото после проверки Ozon"

    if order.status == "new":
        order.status = "collecting"
    if decision.reply:
        services.send_text(db, cfg, chat, decision.reply, "bot")
        chat.bot_replies += 1
    db.commit()
    proportion_notice(db, cfg, chat, order)


def _complete(db: Session, cfg: dict, chat: Chat, order: Order) -> None:
    services.mark_completed(order)
    chat.needs_attention = True
    chat.handoff_reason = "данные собраны — можно брать в работу"
    services.add_note(db, chat, "✅ Все данные собраны, заказ готов к работе")
    db.commit()
    text = cfg["bot"].get("complete_message") or "Спасибо! Все данные получены.\n{summary}"
    services.send_text(db, cfg, chat, text.replace("{summary}", services.order_summary(order, cfg)), "bot")
    chat.bot_replies += 1
    db.commit()
    proportion_notice(db, cfg, chat, order)
    _auto_generate(db, cfg, chat, order)


_PORTRAIT = re.compile(r"вертикал|книжн", re.I)
_LANDSCAPE = re.compile(r"горизонтал|альбомн", re.I)


def _orientation_request(text: str) -> str:
    """«сделайте вертикально» → portrait, «горизонтально» → landscape (берём последнее упоминание)."""
    last = ""
    for m in re.finditer(r"вертикал\w*|книжн\w*|горизонтал\w*|альбомн\w*", text or "", re.I):
        last = "portrait" if _PORTRAIT.match(m.group(0)) else "landscape"
    return last


def proportion_notice(db: Session, cfg: dict, chat: Chat, order: Order) -> None:
    """Один раз (на каждое сочетание фото и холста) говорим клиенту, что края будут дорисованы."""
    bot = cfg["bot"]
    if not bot.get("proportion_notice_enabled", True) or not bot.get("proportion_message"):
        return
    try:
        info = images.proportion_mismatch(order, cfg)
    except Exception:  # noqa: BLE001
        log.exception("Не удалось проверить пропорции фото")
        return
    if not info or order.proportion_notice == info["key"]:
        return
    text = bot["proportion_message"]
    for k in ("photo", "canvas", "size", "sides"):
        text = text.replace("{" + k + "}", info[k])
    services.send_text(db, cfg, chat, text, "bot")
    services.add_note(db, chat, f"📐 Фото {info['photo']}, картина {info['canvas']} {info['size']} — клиента "
                                "предупредили, что края будут дорисованы")
    order.proportion_notice = info["key"]
    db.commit()


_GREETING = re.compile(
    r"^\s*(здравствуйте|здраствуйте|здравствуй|добрый\s+(день|вечер)|доброе\s+утро|доброй\s+ночи|"
    r"доброго\s+(дня|времени\s+суток)|приветствую(\s+вас)?|привет)(?![а-яёa-z])"
    # «, Анна!» — имя только с заглавной и перед знаком препинания (не «, спасибо за фото»)
    r"(?-i:\s*,?\s*[А-ЯЁA-Z][а-яёa-z]+(?=\s*[!.,]))?\s*[!.,)]*\s*", re.I)


def strip_greeting(text: str) -> str:
    """Убирает «Здравствуйте!» / «Добрый день, Анна!» в начале ответа модели (переписка уже идёт)."""
    rest = _GREETING.sub("", text or "", count=1)
    if rest == text or not rest.strip():
        return text
    return rest[0].upper() + rest[1:]


def _bot_active(cfg: dict, chat: Chat) -> bool:
    return (chat.mode == "bot" and (chat.is_test or bool(cfg["bot"].get("enabled")))
            and not services.legacy_chat(chat, cfg))


def _has_unprocessed(chat: Chat) -> bool:
    return any(m.author == "customer" and m.id > chat.processed_upto_id for m in chat.messages)


def photos_settled(db: Session, cfg: dict, chat: Chat | None) -> None:
    """Фото клиента скачались (в т.ч. после проверки Ozon): если остального хватает — завершаем сбор."""
    if not chat or not chat.order or not _bot_active(cfg, chat) or _has_unprocessed(chat):
        return  # новые сообщения клиента обработает process_chat
    order = chat.order
    db.refresh(order)
    if order.status not in ("new", "collecting") or order.photos_waiting:
        return
    if not services.missing_items(order, cfg):
        _complete(db, cfg, chat, order)
        return
    if chat.handoff_reason.startswith("ждём фото"):
        chat.handoff_reason = ""
        db.commit()
    proportion_notice(db, cfg, chat, order)  # фото пришло позже ответа бота


def photos_blocked(db: Session, cfg: dict, chat: Chat | None, count: int) -> None:
    """Ozon не пропустил фото клиента после проверки: просим прислать заново или зовём менеджера."""
    if not chat:
        return
    order = chat.order
    services.add_note(db, chat, f"🚫 Ozon не пропустил {count} фото клиента после проверки")
    if not order or order.status not in ("new", "collecting") or not _bot_active(cfg, chat):
        chat.needs_attention = True
        chat.handoff_reason = chat.handoff_reason or "Ozon не пропустил фото клиента"
        db.commit()
        return
    db.refresh(order)
    limit = int(cfg["bot"].get("max_blocked_photos", 3) or 3)
    if len(order.photos_blocked) >= limit:
        db.commit()
        handoff(db, cfg, chat, f"Ozon не пропустил {len(order.photos_blocked)} фото клиента")
        return
    order.photos_done = False
    db.commit()
    text = cfg["bot"].get("photo_blocked_message")
    if text:
        services.send_text(db, cfg, chat, text, "bot")
        chat.bot_replies += 1
        db.commit()


def _auto_generate(db: Session, cfg: dict, chat: Chat, order: Order) -> None:
    im = cfg.get("images", {})
    if not (im.get("enabled") and im.get("auto_generate")):
        return
    if services.dry_run(cfg) and not chat.is_test:
        services.add_note(db, chat, "🧪 Тестовый режим: в боевом режиме макет ушёл бы в генерацию")
        db.commit()
        return
    try:
        images.create_job(db, order, cfg)
        chat.needs_attention = False
        chat.handoff_reason = ""
        db.commit()
    except images.ImageJobError as e:
        services.add_note(db, chat, f"⚠ Макет не поставлен в генерацию: {e}")
        chat.needs_attention = True
        db.commit()


_EARLIER_VARIANT = re.compile(r"перв\w*\s+(вариант|макет)|втор\w*\s+(вариант|макет)|предыдущ|прошл\w*\s+(вариант|макет)|"
                              r"не\s+последн|тот\s+(вариант|макет)|прежн\w*\s+(вариант|макет)|старый\s+(вариант|макет)|"
                              r"(вариант|макет)\s*(№|#)?\s*[1-9]\b|самый\s+первый|раньше\s+был\w*\s+лучше", re.I)


# Согласование макета — необратимое действие (заказ в MES, файл в печать), поэтому решаем по словам клиента,
# а не по догадке модели: вопрос или любые пожелания — не согласование.
_APPROVE_WORDS = re.compile(
    r"соглас|подходит|устраива|нравит|отличн|замечательн|супер|класс|прекрасн|шикарн|идеальн|печата|в\s+печать|"
    r"утвержда|вс[её]\s+(хорошо|отлично|супер|ок|верно)|оставляем|^\W*(да|ок|окей|ага|угу|хорошо)\b", re.I)
_CHANGE_WORDS = re.compile(
    r"измен|помен|замен|убер|убра|добав|передел|поправ|исправ|светлее|темнее|ярче|бледн|не\s+нрав|не\s+то\b|"
    r"не\s+подход|друг(ой|ую|ого|ие)\b|цветн|ч[её]рно-?бел|надпис|можно\s+ли|а\s+можно|если\s+можно|нужен|нужна|"
    r"нужно|хочу|хотел|лучше\s+бы|только\s+(фон|лицо|глаза)|фон\b", re.I)
# «оставьте оригинал» в ответ на макет — клиент хочет своё фото без обработки: это правка, а не согласование
_ORIGINAL = re.compile(r"оригинал|исходн\w*\s*(фото|снимок|вариант|изображен)?|как\s+(на|в)\s+(моём\s+|моем\s+)?(фото|"
                       r"снимке)|как\s+было|без\s+(обработк|ретуш|нейросет)|не\s+обрабатыва", re.I)
ORIGINAL_REPLY = ("Поняли вас! Подготовим вариант по вашему оригинальному фото без обработки и пришлём его сюда "
                  "на проверку.")
ORIGINAL_HANDOFF_REPLY = ("Поняли вас! Передали дизайнеру: он посмотрит, как сделать макет по вашему оригинальному "
                          "фото, и пришлёт его сюда на проверку.")
_YES_ONLY = re.compile(r"^\W*(да|да,?\s*(всё|все)?\s*верно|верно|подтверждаю|отправляйте|печатайте|ок|окей|согласен|"
                       r"согласна|согласовано|да,?\s*отправляйте|да,?\s*печатайте)\W*$", re.I)
CONFIRM_ASK = ("Правильно понимаю, что макет согласован и его можно отправлять в печать? Если всё верно — "
               "ответьте «да». Если нужны изменения — напишите, что поправить.")


def _clear_approval(text: str) -> bool:
    return "?" not in text and bool(_APPROVE_WORDS.search(text)) and not _CHANGE_WORDS.search(text)


def _answers_layout(chat: Chat, new_msgs: list[Message]) -> bool:
    """Клиент отвечает именно на макет: последнее, что он видел от магазина, — сам макет."""
    first = min(m.id for m in new_msgs)
    seen = [m for m in chat.messages if m.id < first and m.is_outgoing and m.send_status != "dry_run"]
    if not seen:
        return False
    last = seen[-1]
    return any(a.is_image for a in last.attachments) or "макет" in (last.text or "").lower() and "готов" in (
        last.text or "").lower()


def _keep_original(db: Session, cfg: dict, chat: Chat, order: Order, text: str) -> None:
    """Клиент просит оставить его фото как есть: макет без нейросети, если фото подходит, иначе — менеджеру."""
    order.approve_asked_at = None
    stamp = f"Клиент просит оригинальное фото без обработки: {text.strip()}"
    order.manager_notes = (order.manager_notes + "\n" + stamp).strip()
    ok, why = images.as_is_check(order, cfg, ignore_wishes=True)
    if ok and cfg.get("images", {}).get("enabled") and not (services.dry_run(cfg) and not chat.is_test):
        try:
            job = images.create_job(db, order, cfg, skip_generation=True)
            services.add_note(db, chat, f"🖼 Клиент хочет оригинал — задание #{job.id} «как есть», без нейросети ({why})")
            services.send_text(db, cfg, chat, ORIGINAL_REPLY, "bot")
            chat.bot_replies += 1
            db.commit()
            return
        except images.ImageJobError as e:
            why = str(e)
    order.status = "ready"
    services.add_note(db, chat, f"Клиент хочет оригинальное фото без обработки, автоматически «как есть» нельзя: {why}")
    db.commit()
    services.send_text(db, cfg, chat, ORIGINAL_HANDOFF_REPLY, "bot")
    chat.bot_replies += 1
    handoff(db, cfg, chat, f"клиент хочет оригинал без обработки — сделайте макет «как есть» ({why})"[:500],
            notify_client=False)


def _layout_answer(db: Session, cfg: dict, chat: Chat, order: Order, decision: Decision,
                   new_msgs: list[Message]) -> None:
    job = order.last_image_job
    variants = [j for j in order.image_jobs if j.status == "completed"]
    text = " ".join(m.text or "" for m in new_msgs)
    if _ORIGINAL.search(text):
        _keep_original(db, cfg, chat, order, text)
        return
    if decision.layout_accepted and len(variants) > 1 and _EARLIER_VARIANT.search(text):
        # «давайте первый вариант» — бот не угадывает, какой; выбирает менеджер в заказе
        services.add_note(db, chat, "Клиент выбрал не последний вариант макета — выберите его в заказе "
                                    "кнопкой «🖨 В печать этот вариант»")
        order.status = "layout_sent"
        db.commit()
        if decision.reply:
            services.send_text(db, cfg, chat, decision.reply, "bot")
            chat.bot_replies += 1
        handoff(db, cfg, chat, "клиент выбрал не последний вариант макета", notify_client=not decision.reply)
        return
    if decision.layout_accepted:
        asked = order.approve_asked_at is not None
        sure = (_YES_ONLY.match(text.strip()) or _clear_approval(text)) if asked else (
            _clear_approval(text) and _answers_layout(chat, new_msgs))
        if not sure:
            if "?" in text or _CHANGE_WORDS.search(text):
                # вопрос или пожелания — не согласование; в печать не отправляем, отвечает менеджер
                services.add_note(db, chat, "Бот не принял это за согласование: в сообщении вопрос или пожелания")
                order.approve_asked_at = None
                db.commit()
                handoff(db, cfg, chat, "вопрос или пожелания по отправленному макету")
                return
            # непонятно, о макете ли речь — переспрашиваем прямо
            order.approve_asked_at = utcnow()
            services.send_text(db, cfg, chat, CONFIRM_ASK, "bot")
            chat.bot_replies += 1
            services.add_note(db, chat, "Бот переспросил, можно ли отправлять макет в печать")
            db.commit()
            return
        order.approve_asked_at = None
        text = cfg["images"].get("approved_message") or decision.reply
        if text:
            services.send_text(db, cfg, chat, text, "bot")
            chat.bot_replies += 1
        try:
            if not job:
                raise images.ImageJobError("нет задания с макетом")
            images.approve_and_place(db, cfg, job, None, "клиент согласовал в чате")
        except images.ImageJobError as e:
            order.status = "approved"
            services.add_note(db, chat, f"⚠ Клиент согласовал макет, но файл не отправлен в печать: {e}")
            chat.needs_attention = True
            chat.handoff_reason = "макет согласован — отправьте файл в печать"
        db.commit()
        return
    # правки — словами клиента (пересказ модели теряет детали), пересказ — запасной вариант
    changes = "\n".join(m.text.strip() for m in new_msgs if (m.text or "").strip()) or decision.layout_changes
    stamp = f"Правки клиента к макету{' #' + str(job.id) if job else ''}: {changes}"
    order.manager_notes = (order.manager_notes + "\n" + stamp).strip()
    db.commit()
    im = cfg.get("images", {})
    if im.get("enabled") and im.get("auto_correction", True) and changes:
        if services.dry_run(cfg) and not chat.is_test:
            services.add_note(db, chat, f"🧪 Тестовый режим: в боевом режиме макет ушёл бы на доработку: {changes}")
        else:
            try:
                images.create_correction_job(db, order, cfg, changes)
                text = decision.reply or ("Спасибо! Записали правки. Дизайнер посмотрит, как это можно сделать, "
                                         "и если получится — реализует. Обновлённый макет пришлём в этот чат.")
                services.send_text(db, cfg, chat, text, "bot")
                chat.bot_replies += 1
                db.commit()
                return
            except images.ImageJobError as e:
                services.add_note(db, chat, f"⚠ Доработка не запущена автоматически: {e}")
    order.status = "ready"
    db.commit()
    if decision.reply:
        services.send_text(db, cfg, chat, decision.reply, "bot")
        chat.bot_replies += 1
    handoff(db, cfg, chat, f"клиент просит правки макета: {changes}"[:500], notify_client=not decision.reply)
