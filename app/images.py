"""Связка с FolioImageWorker.

Бот реализует серверную сторону контракта Folio ↔ FolioImageWorker (API v1):
воркер сам опрашивает GET /folio/image-worker/next, скачивает фото по ссылкам с токеном
и присылает статусы/превью на POST /folio/image-worker/jobs/{id}. После согласования макета
бот выдаёт тому же воркеру действие place_print_files.
"""
from __future__ import annotations

import logging
import re
import secrets
import uuid
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from . import mes, schedule, services, wishes
from .config import MEDIA_DIR
from .models import Chat, ImageJob, Order, Placement, PlacementProof, User, utcnow
from .settings_store import IMAGE_MODELS

log = logging.getLogger(__name__)

POLL_PATH = "/folio/image-worker/next"
SIZE_RE = re.compile(r"(\d{2,3}(?:[.,]\d)?)\s*[xхX×*]\s*(\d{2,3}(?:[.,]\d)?)")

# Последнее обращение воркера (для страницы обзора и настроек)
WORKER_SEEN: dict = {"at": None, "worker_id": "", "provider": "", "models": "", "planner": ""}


class ImageJobError(Exception):
    pass


# ---------- настройки ----------

def poll_url(cfg: dict) -> str:
    base = (cfg["images"].get("public_base_url") or "").rstrip("/")
    return base + POLL_PATH if base else ""


def config_problems(cfg: dict) -> list[str]:
    im = cfg["images"]
    problems = []
    base = urlparse(im.get("public_base_url") or "")
    if base.scheme != "https" or not base.hostname:
        problems.append("не задан публичный HTTPS-адрес бота")
    if not im.get("worker_api_key"):
        problems.append("не задан общий ключ воркера")
    if im.get("model") not in IMAGE_MODELS:
        problems.append("выбрана неизвестная модель")
    return problems


def parse_size(text: str) -> tuple[float, float] | None:
    m = SIZE_RE.search(text or "")
    if not m:
        return None
    w, h = (float(x.replace(",", ".")) for x in m.groups())
    if 1 <= w <= 300 and 1 <= h <= 300:
        return w, h
    return None


def size_for_order(order: Order, cfg: dict) -> tuple[float, float]:
    im = cfg["images"]
    keys = {order.offer_id, order.sku} - {""}
    for line in im.get("sizes", []):
        if "=" not in line:
            continue
        key, value = (x.strip() for x in line.split("=", 1))
        if key in keys and (size := parse_size(value)):
            return size
    for text in (order.product_name, order.offer_id):
        if size := parse_size(text):
            return size
    return parse_size(im.get("default_size", "")) or (30.0, 40.0)


def photo_size(path) -> tuple[int, int] | None:
    """Ширина и высота фото с учётом EXIF-поворота (телефоны часто пишут кадр «лёжа»)."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
            if im.getexif().get(0x0112) in (5, 6, 7, 8):  # поворот на 90° — меняем стороны
                w, h = h, w
    except Exception:  # noqa: BLE001 — HEIC без плагина, битый файл и т.п.
        return None
    return (w, h) if w and h else None


def photo_orientation(path) -> str | None:
    """landscape / portrait / square."""
    size = photo_size(path)
    if not size:
        return None
    w, h = size
    if abs(w - h) <= 0.03 * max(w, h):
        return "square"
    return "landscape" if w > h else "portrait"


def oriented_size(order: Order, cfg: dict, photos: list | None = None, first_path=None) -> tuple[float, float, str]:
    """Размер холста из артикула, повёрнутый под фото клиента: горизонтальное фото — горизонтальный холст.

    Возвращает (ширина, высота, ориентация фото или "").
    """
    w, h = size_for_order(order, cfg)
    photos = usable_photos(order) if photos is None else photos
    path = first_path or (services.attachment_path(photos[0]) if photos else None)
    ori = photo_orientation(path) if path else None
    want = order.orientation or ori  # просьба клиента/менеджера важнее формы фото
    if (want == "landscape" and w < h) or (want == "portrait" and w > h):
        w, h = h, w
    return w, h, ori or ""


def _photo_shape(ori: str, photo_ratio: float, canvas_ratio: float) -> str:
    """Как назвать фото клиенту: если ориентация та же, что у картины, — сравниваем «вытянутость»."""
    canvas_ori = "portrait" if canvas_ratio < 1 else "landscape" if canvas_ratio > 1 else "square"
    if ori and ori != canvas_ori:
        return {"square": "квадратное", "landscape": "горизонтальное", "portrait": "вертикальное"}[ori]
    # та же ориентация: насколько фото дальше от квадрата, чем картина
    more_elongated = abs(photo_ratio - 1) > abs(canvas_ratio - 1)
    return "более вытянутое" if more_elongated else "ближе к квадрату"


def proportion_mismatch(order: Order, cfg: dict) -> dict | None:
    """Фото и холст разных пропорций (квадратное фото на 30×40 и т.п.) — что и где будет дорисовано."""
    photos = usable_photos(order)
    path = services.attachment_path(photos[0]) if photos else None
    size = photo_size(path) if path else None
    if not size:
        return None
    w, h, ori = oriented_size(order, cfg, photos)
    photo_ratio, canvas_ratio = size[0] / size[1], w / h
    if abs(photo_ratio - canvas_ratio) / canvas_ratio < 0.12:  # 3:4 на 30×40 и т.п. — подходит
        return None
    return {
        "key": f"{photos[0].id}:{w:g}x{h:g}",
        "photo": _photo_shape(ori, photo_ratio, canvas_ratio),
        "canvas": "вертикальная" if h > w else "горизонтальная" if w > h else "квадратная",
        "size": f"{w:g}×{h:g} см",
        # фото шире холста → не хватает высоты → дорисовываем сверху и снизу
        "sides": "сверху и снизу" if photo_ratio > canvas_ratio else "по бокам",
    }


def layout_px(cm: float) -> int:
    """Размер видимой части макета в пикселях — как считает воркер (150 dpi)."""
    return round(cm / 2.54 * 150)


def as_is_check(order: Order, cfg: dict, refs: list | None = None,
                ignore_wishes: bool = False) -> tuple[bool, str]:
    """Можно ли сделать макет из фото «как есть», без нейросети. Возвращает (да/нет, пояснение)."""
    im = cfg["images"]
    from .wishes import is_no_change
    if not ignore_wishes and not is_no_change(wish_text(order, cfg)):
        return False, "у клиента есть пожелания — нужна обработка"
    photos = usable_photos(order) if refs is None else refs
    if len(photos) != 1:
        return False, f"фото для макета: {len(photos)}, «как есть» — только по одному фото"
    first = photos[0]
    path = (services.attachment_path(first) if not isinstance(first, str) else None)
    if path is None and isinstance(first, str):
        return False, "выбрано не фото клиента"
    size = photo_size(path) if path else None
    if not size:
        return False, "не удалось прочитать размер фото"
    pw, ph = size
    w_cm, h_cm, _ = oriented_size(order, cfg, [first] if not isinstance(first, str) else [])
    lw, lh = layout_px(w_cm), layout_px(h_cm)
    crop = 1 - min(pw / ph, lw / lh) / max(pw / ph, lw / lh)
    if crop * 100 > float(im.get("as_is_max_crop", 8) or 8):
        return False, f"пропорции фото {pw}×{ph} не совпадают с картиной {w_cm:g}×{h_cm:g} (пришлось бы обрезать {crop:.0%})"
    max_up = float(im.get("as_is_layout_px", 3500) or 3500) / float(im.get("as_is_photo_px", 2500) or 2500)
    scale = max(lw / pw, lh / ph)
    if scale > max_up:
        return False, (f"разрешения мало: фото {pw}×{ph}, макет {lw}×{lh} px — увеличение в {scale:.2f} раза "
                       f"(допустимо до {max_up:.2f})")
    return True, f"фото {pw}×{ph} px годится для {w_cm:g}×{h_cm:g} см ({lw}×{lh} px) без изменений"


PROMPT_LIMIT = 4000  # ограничение воркера на длину инструкции


def wish_text(order: Order, cfg: dict) -> str:
    """Пожелания клиента для {background}: ответы анкеты его словами («Фон: как на фото», «Доп. пожелания: нет»)."""
    from .agent import DISCRETION
    lines = []
    for f in services.form_fields(cfg):
        v = str((order.details or {}).get(f["key"]) or "").strip()
        if not v:
            continue
        if v == DISCRETION:
            v = "замените на ваше усмотрение (клиент доверил выбор)"
        lines.append(f"{f['label']}: {v}")
    return "\n".join(lines)


def _fill(template: str, values: dict[str, str]) -> str:
    """Подставляет значения, укорачивая их так, чтобы инструкция уложилась в лимит воркера."""
    room = PROMPT_LIMIT - len(template) - 10
    for key, value in values.items():
        if "{" + key + "}" in template:
            value = value if len(value) <= max(room, 0) else value[:max(room - 1, 0)] + "…"
            room -= len(value)
            template = template.replace("{" + key + "}", value)
    return template.strip()[:PROMPT_LIMIT]


def build_correction_prompt(cfg: dict, correction: str) -> str:
    from .settings_store import CORRECTION_PROMPT
    template = cfg["images"].get("correction_template") or CORRECTION_PROMPT
    return _fill(template, {"correction": correction.strip()})


def build_prompt(order: Order, cfg: dict, wishes: str | None = None) -> str:
    """Промпт создания. wishes — пожелания, введённые менеджером вручную (иначе — из анкеты)."""
    template = cfg["images"].get("prompt_template") or "{details}"
    if "{background}" in template:
        text = wish_text(order, cfg) if wishes is None else wishes.strip()
        return _fill(template, {"background": text, "product": order.product_name or ""})
    if wishes is not None:  # старый шаблон без {background}
        return _fill(template, {"details": wishes.strip() or "- без особых пожеланий",
                                "product": order.product_name or "портрет по фото", "notes": ""})
    lines = []
    for f in services.form_fields(cfg):
        v = (order.details or {}).get(f["key"])
        if services.field_filled(v) and str(v).strip().lower() not in ("нет", "не нужно", "-"):
            lines.append(f"- {f['label']}: {v}")
    notes = f"Дополнительно от менеджера: {order.manager_notes}\n" if order.manager_notes.strip() else ""
    text = (cfg["images"].get("prompt_template") or "{details}")
    text = (text.replace("{product}", order.product_name or "портрет по фото")
                .replace("{details}", "\n".join(lines) or "- без особых пожеланий")
                .replace("{notes}", notes))
    return text.strip()[:4000]


# ---------- фото ----------

def _image_kind(head: bytes) -> str | None:
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def usable_photos(order: Order) -> list:
    """Фото клиента, которые примет воркер (JPEG/PNG/WEBP, файл скачан), не больше 8."""
    result = []
    for att in order.client_photos:
        if att.blocked:
            continue
        path = services.attachment_path(att)
        if not path:
            continue
        with path.open("rb") as fh:
            if _image_kind(fh.read(16)):
                result.append(att)
    return result[:8]


def ref_path(db: Session, order: Order, ref) -> Path | None:
    """Файл изображения по ссылке: id вложения (число или «a:12») либо превью макета «j:5». Только из этого заказа."""
    from .models import Attachment
    ref = str(ref)
    if ref.startswith("j:") and ref[2:].isdigit():
        job = db.get(ImageJob, int(ref[2:]))
        return (preview_file(job) if job and job.status == "completed"
                and job.order_id in {o.id for o in services.order_group(db, order)} else None)
    num = ref[2:] if ref.startswith("a:") else ref
    if not num.isdigit():
        return None
    att = db.get(Attachment, int(num))
    if not att or att.blocked or att.order_id not in {o.id for o in services.order_group(db, order)}:
        return None
    path = services.attachment_path(att)
    if not path:
        return None
    with path.open("rb") as fh:
        return path if _image_kind(fh.read(16)) else None


def default_inputs(order: Order) -> list[str]:
    return [f"a:{a.id}" for a in usable_photos(order)]


# ---------- задания ----------

def create_job(db: Session, order: Order, cfg: dict, user: User | None = None, *, prompt: str | None = None,
               width_cm: float | None = None, height_cm: float | None = None, model: str | None = None,
               prompt_mode: str | None = None, skip_generation: bool | None = None,
               instruction: tuple[str, str] | None = None, inputs: list[str] | None = None) -> ImageJob:
    if problems := config_problems(cfg):
        raise ImageJobError("Воркер изображений не настроен: " + "; ".join(problems))
    db.flush()
    db.refresh(order)  # список заданий мог устареть в этой сессии
    active = [j for j in order.image_jobs if j.is_active]
    if active:
        raise ImageJobError(f"По заказу уже есть активное задание #{active[0].id}")
    # что отправить нейросети: выбранное менеджером (фото и/или макеты) или фото клиента по умолчанию
    refs = [r for r in (inputs or default_inputs(order)) if ref_path(db, order, r)][:8]
    if not refs:
        raise ImageJobError("Нет изображений для нейросети (нужны JPG/PNG/WEBP)" if inputs is None
                            else "Выбранные изображения недоступны — выберите другие")
    photos = refs
    w, h, orientation = oriented_size(order, cfg, [], first_path=ref_path(db, order, refs[0]))
    as_is_note = ""
    if skip_generation is None:  # бот решает сам: хорошее фото без пожеланий — без платной генерации
        skip_generation = False
        if cfg["images"].get("auto_as_is", True) and inputs is None:
            ok, why = as_is_check(order, cfg)
            skip_generation, as_is_note = ok, (why if ok else "")
    if prompt is None:
        # пожелания из анкеты → понятная инструкция для нейросети («как на фото» → «ничего не менять…»)
        instruction = instruction or wishes.to_instruction(cfg, wish_text(order, cfg))
        prompt = build_prompt(order, cfg, wishes=instruction[0])
    job = ImageJob(
        order_id=order.id,
        worker_id=str(uuid.uuid4()),
        status="pending",
        prompt=(prompt or build_prompt(order, cfg)).strip()[:4000],
        instruction=(instruction or ("", ""))[0][:2000], instruction_source=(instruction or ("", ""))[1],
        model=model or cfg["images"].get("model") or "seedream-5-0-lite",
        prompt_mode=prompt_mode or cfg["images"].get("prompt_mode") or "direct",
        width_cm=width_cm or w,
        height_cm=height_cm or h,
        skip_generation=skip_generation,
        offer_label=order.offer_id or "",
        order_label=order.posting_number or order.order_number or "",
        input_token=secrets.token_urlsafe(32),
        input_attachment_ids=[int(r[2:]) if r.startswith("a:") else r for r in refs],
        created_by_id=user.id if user else None,
    )
    if not job.prompt:
        raise ImageJobError("Пустая инструкция для генерации")
    db.add(job)
    order.status = "generating"
    db.flush()
    turned = {"landscape": ", фото горизонтальное", "portrait": ", фото вертикальное"}.get(orientation, "")
    note_order(db, order, f"🎨 Задание #{job.id} на макет поставлено в очередь воркера "
                          f"({job.width_cm:g}×{job.height_cm:g} см{turned}, фото: {len(photos)})"
                          + (f" — как есть, без генерации: {as_is_note}" if as_is_note else ""))
    db.commit()
    return job


def corrections_used(order: Order) -> int:
    return sum(1 for j in order.image_jobs if j.is_correction and j.status not in ("cancelled", "failed"))


def correction_base(order: Order) -> ImageJob | None:
    """Последний готовый макет с превью — его и дорабатываем."""
    done = [j for j in order.image_jobs if j.status == "completed" and j.preview_path]
    return done[-1] if done else None


def create_correction_job(db: Session, order: Order, cfg: dict, correction: str, user: User | None = None,
                          *, prompt: str | None = None, base_job_id: int | None = None,
                          rewrite: bool = True, input_ref: str | None = None) -> ImageJob:
    """Доработка последнего макета: на вход нейросети идёт его превью, инструкция — промпт доработки."""
    if problems := config_problems(cfg):
        raise ImageJobError("Воркер изображений не настроен: " + "; ".join(problems))
    db.flush()
    db.refresh(order)  # список заданий мог устареть в этой сессии
    if any(j.is_active for j in order.image_jobs):
        raise ImageJobError("По заказу уже есть активное задание")
    base = correction_base(order)
    if base_job_id:
        base = next((j for j in order.image_jobs if j.id == base_job_id and j.status == "completed"), None)
    if not base or not preview_file(base):
        raise ImageJobError("Нет готового макета для доработки")
    if not correction.strip() and not prompt:
        raise ImageJobError("Пустые правки")
    limit = int(cfg["images"].get("max_corrections", 3) or 0)
    if user is None and corrections_used(order) >= limit:
        raise ImageJobError(f"достигнут лимит доработок ({limit})")
    instr, source = (wishes.to_instruction(cfg, correction, "correction") if rewrite and not prompt
                     else (correction.strip(), "manual" if user else "raw"))
    job = ImageJob(
        order_id=order.id, worker_id=str(uuid.uuid4()), status="pending", kind="correction",
        base_job_id=base.id, correction=correction.strip()[:2000], instruction=instr[:2000], instruction_source=source,
        prompt=(prompt or build_correction_prompt(cfg, instr)).strip()[:PROMPT_LIMIT],
        model=base.model or cfg["images"].get("model") or "seedream-5-0-lite",
        prompt_mode=cfg["images"].get("prompt_mode") or "direct",
        width_cm=base.width_cm, height_cm=base.height_cm, skip_generation=False,
        offer_label=base.offer_label, order_label=base.order_label,
        input_token=secrets.token_urlsafe(32),
        # дорабатываем выбранное менеджером изображение (фото или другой макет) или превью базового макета
        input_attachment_ids=([int(input_ref[2:]) if input_ref.startswith("a:") else input_ref]
                              if input_ref and ref_path(db, order, input_ref) else []),
        created_by_id=user.id if user else None,
    )
    db.add(job)
    order.status = "generating"
    db.flush()
    note_order(db, order, f"✏️ Задание #{job.id}: доработка макета #{base.id} "
                          f"(доработка {corrections_used(order)} из {limit}): {job.correction[:300]}")
    db.commit()
    return job


def cancel_job(db: Session, job: ImageJob) -> None:
    if job.status not in ("pending", "claimed"):
        raise ImageJobError("Отменить можно только задание, которое воркер ещё не принял")
    job.status = "cancelled"
    if job.order.status == "generating":
        job.order.status = "ready"
    db.commit()


def order_chat(order: Order) -> Chat | None:
    chats = sorted(order.chats, key=lambda c: c.last_message_at or c.created_at)
    return chats[-1] if chats else None


def note_order(db: Session, order: Order, text: str, attention: bool = False, reason: str = "") -> None:
    chat = order_chat(order)
    if chat:
        services.add_note(db, chat, text)
        if attention:
            chat.needs_attention = True
            if reason:
                chat.handoff_reason = reason


# ---------- API воркера ----------

def job_payload(job: ImageJob, cfg: dict) -> dict:
    base = cfg["images"]["public_base_url"].rstrip("/")
    return {
        "action": "generate",
        "id": job.worker_number,
        "worker_id": job.worker_id,
        "prompt": job.prompt,
        "model": job.model,
        "prompt_mode": job.prompt_mode,
        "width_cm": job.width_cm,
        "height_cm": job.height_cm,
        "skip_generation": job.skip_generation,
        "offer_id": job.offer_label,
        "order_number": job.order_label,
        "image_urls": [f"{base}/folio/image-worker/input/{job.input_token}/{i}"
                       for i in range(job.input_count)],
    }


def placement_payload(p: Placement) -> dict:
    job = p.job
    return {
        "action": "place_print_files",
        "id": job.worker_number,
        "worker_id": job.worker_id,
        "worker_instance_id": p.worker_instance_id,
        "layout_version": p.layout_version,
        "operation_id": p.operation_id,
        "claim_token": p.claim_token,
        "source_print_file": job.print_file,
        "destination": {"kind": "worker_print_directory"},
        "print_files": [{k: f[k] for k in ("serial", "instance_code", "layout_key", "filename")} for f in p.files],
        "pending_serials": p.pending_serials,
        # для подписи на скриншоте доставки
        "external_order_id": p.mes_order_id or "",
        "posting_number": p.target_order.posting_number or "",
    }


REJECT_AFTER = 10 * 60  # сек: принятое задание воркер сразу подтверждает статусом queued


def _rejected(db: Session, job: ImageJob) -> None:
    job.status = "failed"
    job.error = (f"Воркер не принял задание: за {REJECT_AFTER // 60} мин не пришло ни одного статуса. "
                 f"Частая причина — воркер не знает модель «{job.model}» (обновите воркер или выберите другую "
                 f"модель) или отклонил параметры задания. Поставьте задание заново.")
    note_order(db, job.order, f"⚠ Задание #{job.id}: {job.error}", attention=True, reason="воркер не принял задание")
    log.warning("Задание %s (модель %s) не принято воркером %s — снято", job.id, job.model, job.claimed_by)
    db.commit()


def next_action(db: Session, cfg: dict, worker_installation: str, planner: bool) -> dict | None:
    # 1. Размещение для этой установки (повторный GET подтверждает захват)
    placement = (db.query(Placement).filter(Placement.worker_instance_id == worker_installation,
                                            Placement.status == "pending")
                 .order_by(Placement.id).first())
    if placement:
        return placement_payload(placement)
    # 2. Генерация: новое задание или уже выданное этой установке, по которому ещё нет статуса
    q = db.query(ImageJob).filter(
        (ImageJob.status == "pending")
        | ((ImageJob.status == "claimed") & (ImageJob.claimed_by == worker_installation)))
    if not planner:
        q = q.filter(ImageJob.prompt_mode == "direct")
    job = None
    for cand in q.order_by(ImageJob.id).all():
        if (cand.status == "claimed" and cand.claimed_at
                and (utcnow() - cand.claimed_at).total_seconds() > REJECT_AFTER):
            _rejected(db, cand)  # воркер забирает задание, но не принимает его — не держим очередь
            continue
        job = cand
        break
    if not job:
        return None
    if job.status == "pending":
        job.status = "claimed"
        job.claimed_by = worker_installation
        job.claimed_at = utcnow()
        db.commit()
    return job_payload(job, cfg)


def input_photo(db: Session, token: str, index: int) -> Path | None:
    job = db.query(ImageJob).filter(ImageJob.input_token == token).first()
    if not job or job.status in ("completed", "failed", "unknown", "cancelled"):
        return None
    if not 0 <= index < job.input_count:
        return None
    if not job.input_attachment_ids:  # доработка без выбора — превью базового макета
        return preview_file(job.base_job) if job.base_job else None
    return ref_path(db, job.order, job.input_attachment_ids[index])


class WorkerReportError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


FINAL = {"completed", "failed", "unknown"}
ORDER_OF = ["pending", "claimed", "queued", "generating", "composing", "completed"]


def handle_status(db: Session, cfg: dict, job_id: int, worker_installation: str, worker_id: str, status: str,
                  print_file: str, error: str, preview: bytes | None) -> None:
    # задание ищем по UUID воркера: номер в URL у перенесённых заданий — старый
    job = db.query(ImageJob).filter(ImageJob.worker_id == worker_id).first() if worker_id else None
    if not job or job.worker_number != job_id or job.status == "cancelled":
        raise WorkerReportError(404, "image_worker_job_unknown")
    if job.claimed_by and job.claimed_by != worker_installation:
        raise WorkerReportError(409, "image_worker_result_conflict")
    if status not in ("queued", "generating", "composing", "completed", "failed", "unknown"):
        raise WorkerReportError(422, "image_worker_status_invalid")
    if job.status in FINAL:
        if status == job.status:
            return  # повтор того же итогового результата
        raise WorkerReportError(409, "image_worker_result_conflict")
    if status in ORDER_OF and ORDER_OF.index(status) < ORDER_OF.index(job.status):
        return  # запоздавший промежуточный статус
    order = job.order

    if status == "completed":
        if not preview or not print_file:
            raise WorkerReportError(422, "image_worker_preview_required")
        if not preview.startswith(b"\xff\xd8\xff") or len(preview) > 10 * 1024 * 1024:
            raise WorkerReportError(422, "image_worker_preview_invalid")
        folder = MEDIA_DIR / "jobs" / str(job.id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "preview.jpg").write_bytes(preview)
        job.preview_path = f"jobs/{job.id}/preview.jpg"
        job.print_file = print_file
        job.completed_at = utcnow()
        job.status = "completed"
        job.claimed_by = job.claimed_by or worker_installation
        order.status = "layout_ready"
        note_order(db, order, f"🖼 Макет по заданию #{job.id} готов", attention=True,
                   reason="макет готов — проверьте и отправьте клиенту")
        db.commit()
        after_layout_ready(db, cfg, job)
        return

    job.status = status
    job.claimed_by = job.claimed_by or worker_installation
    if status in ("failed", "unknown"):
        job.error = (error or "").strip()[:1000]
        order.status = "ready"
        what = "ошибка генерации" if status == "failed" else "исход платного запроса неизвестен — проверьте вручную"
        note_order(db, order, f"⚠ Задание #{job.id}: {what}. {job.error}", attention=True,
                   reason=f"макет: {what}")
    db.commit()


def after_layout_ready(db: Session, cfg: dict, job: ImageJob) -> None:
    im = cfg["images"]
    order = job.order
    try:
        if im.get("auto_send_layout"):  # согласование обязательно: в печать только после ответа клиента или срока
            send_layout(db, cfg, job, None)
    except ImageJobError as e:
        note_order(db, order, f"⚠ {e}", attention=True)
        db.commit()


def review_queue(db: Session) -> list[ImageJob]:
    """Макеты, которые ждут проверки менеджером: последний готовый вариант заказа, клиенту ещё не отправлен."""
    orders = (db.query(Order).filter(Order.status == "layout_ready", Order.is_test.is_(False))
              .order_by(Order.shipment_date.asc().nullslast(), Order.id).all())
    result = []
    for order in orders:
        if any(j.is_active for j in order.image_jobs) or services.order_finished(order):
            continue
        done = [j for j in order.image_jobs if j.status == "completed" and j.preview_path]
        job = done[-1] if done else None
        if job and not job.layout_sent_at and not job.placements:
            result.append(job)
    return result


def review_count() -> int:
    from .db import SessionLocal

    with SessionLocal() as db:
        return len(review_queue(db))


def preview_file(job: ImageJob) -> Path | None:
    if not job.preview_path:
        return None
    p = (MEDIA_DIR / job.preview_path).resolve()
    return p if p.exists() and MEDIA_DIR.resolve() in p.parents else None


def send_layout(db: Session, cfg: dict, job: ImageJob, user: User | None, text: str | None = None) -> None:
    if job.status != "completed":
        raise ImageJobError("Макет ещё не готов")
    preview = preview_file(job)
    order = job.order
    chat = order_chat(order) or services.shared_chat(db, order)
    if not preview or not chat:
        raise ImageJobError("Нет превью или чата с клиентом")
    deadline = schedule.add_work_hours(cfg, utcnow(), float(cfg["images"].get("approval_hours", 6) or 6))
    body = text if text is not None else cfg["images"].get("layout_message", "")
    body = (body.replace("{hours}", f"{float(cfg['images'].get('approval_hours', 6) or 6):g}")
                .replace("{deadline}", schedule.deadline_text(cfg, deadline))
                .replace("{schedule}", schedule.schedule_text(cfg)))
    msg = services.send_file(db, cfg, chat, f"maket_{order.posting_number or order.id}.jpg", preview.read_bytes(),
                             "image/jpeg", "manager" if user else "bot", user, body)
    if msg.send_status == "error":
        raise ImageJobError(f"Не удалось отправить макет: {msg.error}")
    job.layout_sent_at = utcnow()
    job.approval_deadline = deadline
    order.status = "layout_sent"
    # ответ клиента на макет разбирает бот
    chat.mode = "bot"
    chat.needs_attention = False
    chat.handoff_reason = ""
    chat.processed_upto_id = max((m.id for m in chat.messages), default=0)
    services.add_note(db, chat, "Макет отправлен клиенту — бот ждёт согласования до "
                                f"{schedule.to_local(cfg, deadline):%d.%m %H:%M}")
    db.commit()


def process_approval_timeouts(cfg: dict) -> int:
    """Срок согласования (в рабочих часах) истёк, клиент молчит → макет в печать."""
    from .db import SessionLocal

    if services.dry_run(cfg) or not cfg["images"].get("auto_print_on_timeout"):
        return 0
    done = 0
    with SessionLocal() as db:
        ids = [j.id for j in db.query(ImageJob.id).filter(ImageJob.approval_deadline.isnot(None),
                                                         ImageJob.approval_deadline <= utcnow()).all()]
    for jid in ids:
        with SessionLocal() as db:
            job = db.get(ImageJob, jid)
            order, chat = job.order, order_chat(job.order)
            job_deadline, job.approval_deadline = job.approval_deadline, None  # проверяем один раз
            replied = chat and any(m.author == "customer" and m.created_at > (job.layout_sent_at or job_deadline)
                                   for m in chat.messages)
            if order.status != "layout_sent" or order.last_image_job is not job or job.placements:
                db.commit()
                continue
            if replied or not chat or chat.mode != "bot":
                note_order(db, order, "⏰ Срок согласования макета истёк, но клиент отвечал или чат у менеджера — "
                                      "решите вручную", attention=True, reason="истёк срок согласования макета")
                db.commit()
                continue
            try:
                approve_and_place(db, cfg, job, None, "клиент не ответил в срок согласования")
                if cfg["images"].get("timeout_message"):
                    services.send_text(db, cfg, chat, cfg["images"]["timeout_message"], "bot")
                done += 1
            except ImageJobError as e:
                note_order(db, order, f"⚠ Срок согласования истёк, но в печать не отправлено: {e}", attention=True,
                           reason="истёк срок согласования макета")
                db.commit()
    return done


def printing_job(order: Order) -> ImageJob | None:
    """Вариант, который уже отправлен в печать (размещается или размещён)."""
    for p in order.placements:
        if p.status in ("mes", "mes_failed", "pending", "finished"):
            return p.job
    return None


def mes_named_placement(order: Order) -> Placement | None:
    """Последнее размещение заказа с именами файлов от MES (заказ в MES уже создан)."""
    found = [p for p in order.placements
             if p.files and p.mes_order_id and p.status in ("finished", "failed", "withdrawn")]
    return max(found, key=lambda p: p.id) if found else None


def mes_named_candidates(order: Order) -> list[Placement]:
    """Картины заказа, уже получившие имена от MES: по каждому набору имён — последнее размещение."""
    latest: dict[tuple, Placement] = {}
    for pl in order.placements:
        if pl.files and pl.mes_order_id and pl.status in ("finished", "failed", "withdrawn"):
            key = tuple(sorted(f["filename"] for f in pl.files))
            if key not in latest or pl.id > latest[key].id:
                latest[key] = pl
    return sorted(latest.values(), key=lambda pl: [f["filename"] for f in pl.files])


def own_mes_placement(job: ImageJob) -> Placement | None:
    """Прежнее размещение этого же макета с именами MES — повторять надо его (воркер помнит операцию макета)."""
    own = [pl for pl in job.placements if pl.files and pl.mes_order_id and pl.status in ("finished", "failed", "withdrawn")]
    return max(own, key=lambda pl: pl.id) if own else None


def place_with_mes_names(db: Session, cfg: dict, job: ImageJob, user: User | None,
                         replace_id: int | None = None) -> Placement:
    """Отправить в печать макет job под именами, которые MES уже выдал по этому заказу.

    Новый заказ в MES не создаётся. Если этот макет уже печатался — повторяется его собственное размещение
    (то же имя файла, та же операция воркера). Если это другой макет — он занимает имя выбранной картины
    (replace_id; в заказе с одной картиной выбирать не нужно), прежнее размещение помечается снятым.
    Старый файл с этим именем нужно удалить из папки печати — воркер не перезаписывает файлы.
    """
    order = job.order
    if job.status != "completed" or not job.print_file:
        raise ImageJobError("Нет готового печатного файла")
    if not job.claimed_by:
        raise ImageJobError("Неизвестно, какой воркер делал макет")
    if [pl for pl in order.placements if pl.status in ("mes", "pending")]:
        raise ImageJobError("Размещение уже выполняется — дождитесь результата")
    who = user.display_name if user else "бот"
    names = lambda pl: ", ".join(f["filename"] for f in pl.files)  # noqa: E731

    own = own_mes_placement(job)
    if own is not None:
        # тот же макет: повторяем его размещение; другие макеты под этими именами снимаем
        mine = {f["filename"] for f in own.files}
        for pl in order.placements:
            if pl.id != own.id and pl.status != "withdrawn" and mine & {f["filename"] for f in pl.files or []}:
                pl.status = "withdrawn"
        if own.status == "withdrawn":
            own.status = "finished"
        keep = ("serial", "instance_code", "layout_key", "filename", "mes_serial")
        own.files = [{k: f[k] for k in keep if k in f} | {"status": "pending"} for f in own.files]
        own.pending_serials = [f["serial"] for f in own.files]
        own.claim_token = str(uuid.uuid4())
        own.status, own.error = "pending", ""
        order.status = "approved"
        order.approved_job_id = job.id
        note_order(db, order, f"🔁 {who}: в печать снова макет #{job.id} под его именем из заказа MES "
                              f"#{own.mes_order_id}: {names(own)}")
        db.commit()
        return own

    candidates = mes_named_candidates(order)
    if not candidates:
        raise ImageJobError("По заказу ещё нет имён файлов от MES — используйте обычную отправку в печать")
    if replace_id is not None:
        old = next((pl for pl in candidates if pl.id == replace_id), None)
        if old is None:
            raise ImageJobError("Выбранная картина не найдена — обновите страницу")
    elif len(candidates) == 1:
        old = candidates[0]
    else:
        raise ImageJobError(f"В заказе несколько картин — выберите, какую заменяет макет #{job.id}")
    if old.status != "withdrawn":
        old.status = "withdrawn"
    for pl in order.placements:  # неудачная попытка создать второй заказ в MES (обычно конфликт) больше не нужна
        if pl.status == "mes_failed":
            pl.status = "withdrawn"
    files = [{k: f[k] for k in ("serial", "instance_code", "layout_key", "filename") if k in f}
             | {"status": "pending", **({"mes_serial": f["mes_serial"]} if "mes_serial" in f else {})}
             for f in old.files]
    placement = Placement(job_id=job.id, order_id=order.id, operation_id=str(uuid.uuid4()),
                          claim_token=str(uuid.uuid4()),
                          layout_version=f"job-{job.id}-mes-{old.mes_order_id}", worker_instance_id=job.claimed_by,
                          files=files, pending_serials=[f["serial"] for f in files], status="pending",
                          mes_order_id=old.mes_order_id)
    db.add(placement)
    order.status = "approved"
    if len(candidates) == 1 or order.approved_job_id == old.job_id:
        order.approved_job_id = job.id
    note_order(db, order, f"🔁 {who}: в печать макет #{job.id} под именем заказа MES #{old.mes_order_id} "
                          f"(вместо макета #{old.job_id}): {names(placement)}"
                          ". Старый файл с этим именем должен быть удалён из папки печати.")
    db.commit()
    return placement


def withdraw_placement(db: Session, placement: Placement, user: User) -> None:
    """Менеджер снял макет с печати вручную (в MES и в папке производства) — можно печатать другой вариант."""
    if placement.status in ("mes", "pending"):
        raise ImageJobError("Размещение ещё выполняется — дождитесь результата")
    placement.status = "withdrawn"
    order = placement.target_order
    if order.approved_job_id == placement.job_id:
        order.approved_job_id = None
    if order.status in ("placed", "approved"):
        order.status = "layout_sent" if placement.job.layout_sent_at else "layout_ready"
    note_order(db, order, f"↩ {user.display_name}: макет #{placement.job_id} снят с печати вручную"
                          f"{' (заказ MES #' + placement.mes_order_id + ')' if placement.mes_order_id else ''} — "
                          "можно отправить в печать другой вариант")
    db.commit()


def mark_approved(db: Session, job: ImageJob, user: User | None, reason: str = "") -> None:
    """Отмечает вариант макета согласованным, не отправляя в печать (например, клиент согласовал не в чате)."""
    if job.status != "completed":
        raise ImageJobError("Согласовать можно только готовый макет")
    order = job.order
    printing = printing_job(order)
    if printing and printing.id != job.id:
        raise ImageJobError(f"В печать уже отправлен макет #{printing.id}")
    order.approved_job_id = job.id
    if order.status not in ("placed", "done"):
        order.status = "approved"
    who = user.display_name if user else "бот"
    note_order(db, order, f"✅ Макет #{job.id} отмечен согласованным ({who}{', ' + reason if reason else ''})")
    db.commit()


def approve_and_place(db: Session, cfg: dict, job: ImageJob, user: User | None, reason: str = "",
                      copies: int = 1) -> Placement:
    db.flush()
    db.refresh(job.order)
    printing = printing_job(job.order)
    if printing and printing.id != job.id:
        raise ImageJobError(f"В печать уже отправлен макет #{printing.id} — другой вариант отправить нельзя")
    if job.status != "completed" or not job.print_file:
        raise ImageJobError("Нет готового печатного файла")
    if not job.claimed_by:
        raise ImageJobError("Неизвестно, какой воркер делал макет")
    order = job.order
    mine = [p for p in order.placements if p.job_id == job.id]
    if any(p.status in ("mes", "mes_failed", "pending") for p in mine):
        raise ImageJobError("Размещение уже выполняется")
    if any(p.status == "finished" for p in mine):
        raise ImageJobError("Файлы уже размещены")
    if (order.quantity or 1) > 1:
        raise ImageJobError(f"В заказе {order.quantity} картины — выберите макет для каждой в блоке «Печать по картинам»")
    if user is None and len(print_group(db, order)) > 1:
        raise ImageJobError("В чате покупателя несколько заказов — макеты в печать выбирает менеджер")
    copies = max(1, min(int(copies or 1), 20))
    # Имена печатных файлов выдаёт только MES: без заказа в MES печатать нечего
    if order.is_test:
        raise ImageJobError("Тестовый заказ в печать не отправляется: по нему не создаётся заказ в MES")
    if not cfg.get("mes", {}).get("enabled"):
        raise ImageJobError("Отправка в печать идёт через MES (она выдаёт имена файлов) — включите MES в настройках")
    placement = Placement(job_id=job.id, order_id=order.id, operation_id=str(uuid.uuid4()),
                          claim_token=str(uuid.uuid4()), layout_version=f"job-{job.id}", worker_instance_id=job.claimed_by,
                          slot_jobs=[job.id] * copies if copies > 1 else None)
    try:
        mes.start(db, cfg, placement, job, order)  # пока заказ в MES не создан, воркер это размещение не получает
    except mes.MesError as e:
        raise ImageJobError(f"Нельзя создать заказ в MES: {e}") from e
    placement.files, placement.pending_serials = [], []
    what = "создаём заказ в MES, имена файлов выдаст MES"
    db.add(placement)
    order.status = "approved"
    order.approved_job_id = job.id
    who = user.display_name if user else "бот"
    variant = "" if job.id == (order.last_image_job.id if order.last_image_job else None) else " (не последний вариант)"
    extra = f"; копий: {copies}" if copies > 1 else ""
    note_order(db, order, f"✅ Макет #{job.id}{variant} согласован ({who}{', ' + reason if reason else ''}); {what}{extra}")
    db.commit()
    return placement


def print_group(db: Session, order: Order) -> list[Order]:
    """Заказы чата, которые ещё печатаются: этот и незавершённые заказы того же покупателя."""
    return [o for o in services.order_group(db, order) if o.id == order.id or not services.order_finished(o)]


def place_slots(db: Session, cfg: dict, order: Order, slots: list, user: User | None) -> Placement:
    """В печать заказ на несколько картин: slots — [[id макета, копий], …] по картине. Каждая картина — своя
    позиция MES (свой item_id, размер и макет); MES объединяет их в один заказ по номеру отправления."""
    n = max(1, int(order.quantity or 1))
    if len(slots) != n or not all(s and s[0] for s in slots):
        raise ImageJobError(f"{order.title}: выберите макет для каждой картины ({n} шт.)")
    if printing_job(order):
        raise ImageJobError(f"{order.title}: макет уже отправлен в печать")
    if order.is_test:
        raise ImageJobError("Тестовый заказ в печать не отправляется: по нему не создаётся заказ в MES")
    if not cfg.get("mes", {}).get("enabled"):
        raise ImageJobError("Отправка в печать идёт через MES (она выдаёт имена файлов) — включите MES в настройках")
    group = {o.id for o in services.order_group(db, order)}
    jobs: list[tuple[ImageJob, int]] = []
    for jid, copies in slots:
        job = db.get(ImageJob, int(jid))
        if not job or job.order_id not in group or job.status != "completed" or not job.print_file:
            raise ImageJobError(f"Макет #{jid} не готов или не из этого чата")
        if not job.claimed_by:
            raise ImageJobError(f"Макет #{jid}: неизвестно, какой воркер его делал")
        jobs.append((job, max(1, min(int(copies or 1), 20))))
    placements = []
    for i, (job, copies) in enumerate(jobs, 1):  # размеры картин могут различаться — у каждой позиции свой
        placement = Placement(job_id=job.id, order_id=order.id, operation_id=str(uuid.uuid4()),
                              claim_token=str(uuid.uuid4()), layout_version=f"job-{job.id}-order-{order.id}-{i}",
                              worker_instance_id=job.claimed_by, slot_jobs=[job.id] * copies)
        try:
            mes.start(db, cfg, placement, job, order, item_no=i)
        except mes.MesError as e:
            raise ImageJobError(f"Нельзя создать заказ в MES (картина {i}): {e}") from e
        placement.files, placement.pending_serials = [], []
        placements.append(placement)
    db.add_all(placements)
    order.status = "approved"
    order.approved_job_id = jobs[0][0].id
    order.print_slots = [[int(j), int(c or 1)] for j, c in slots]
    who = user.display_name if user else "бот"
    parts = [f"картина {i}: макет #{job.id} {job.width_cm:g}×{job.height_cm:g} см" + (f" ×{c}" if c > 1 else "")
             for i, (job, c) in enumerate(jobs, 1)]
    note_order(db, order, f"🖨 {who}: в печать {', '.join(parts)} — отдельными позициями MES ({len(jobs)}); "
                          "создаём заказ в MES")
    db.commit()
    return placements[0]


def reprint_placement(db: Session, placement: Placement, user: User) -> None:
    """Положить файлы размещения в папку печати ещё раз — той же операцией воркера, под теми же именами MES.

    Воркер помнит операцию: если файла в папке нет — копирует заново, если там тот же файл — просто подтверждает,
    если под этим именем лежит другой файл — сообщает ошибку. Новый заказ в MES не создаётся.
    """
    if placement.status not in ("finished", "failed"):
        raise ImageJobError("Повторить можно только завершённое размещение (или с ошибкой)")
    if not placement.files or not placement.operation_id:
        raise ImageJobError("У размещения нет файлов от MES")
    order = placement.target_order
    if any(p.status in ("mes", "pending") for p in order.placements):
        raise ImageJobError("По заказу уже выполняется размещение — дождитесь результата")
    keep = ("serial", "instance_code", "layout_key", "filename", "mes_serial")
    placement.files = [{k: f[k] for k in keep if k in f} | {"status": "pending"} for f in placement.files]
    placement.pending_serials = [f["serial"] for f in placement.files]
    placement.claim_token = str(uuid.uuid4())
    placement.status = "pending"
    placement.error = ""
    note_order(db, order, f"🔁 {user.display_name}: повторная отправка в печать — "
                          + ", ".join(f["filename"] for f in placement.files))
    db.commit()


def retry_placement(db: Session, placement: Placement) -> None:
    if placement.status != "failed":
        raise ImageJobError("Повторить можно только размещение с ошибкой")
    failed = [f["serial"] for f in placement.files if f.get("status") != "completed"]
    placement.pending_serials = failed
    placement.claim_token = str(uuid.uuid4())
    placement.status = "pending"
    placement.error = ""
    db.commit()


MAX_PROOF = 15 * 1024 * 1024


def handle_placement_proof(db: Session, job_id: int, worker_installation: str, form: dict,
                           content: bytes | None) -> PlacementProof:
    """Скриншот папки печати от воркера: сохраняем и пишем в заказ. Неудачный снимок — внимание менеджеру."""
    from datetime import datetime, timezone

    placement = db.query(Placement).filter(Placement.operation_id == str(form.get("operation_id") or "")).first()
    if (not placement or placement.job.worker_number != job_id
            or placement.worker_instance_id != worker_installation):
        raise WorkerReportError(404, "placement_operation_unknown")
    try:
        serial = int(form.get("serial") or 0)
    except ValueError:
        serial = 0
    file = next((f for f in placement.files if f.get("serial") == serial), None)
    if file is None:
        raise WorkerReportError(422, "placement_serial_unknown")
    if content is not None and (len(content) > MAX_PROOF or not content.startswith(b"\xff\xd8")):
        raise WorkerReportError(422, "placement_proof_invalid")
    try:
        taken = datetime.fromisoformat(str(form.get("taken_at") or ""))
        taken = (taken.astimezone(timezone.utc) if taken.tzinfo else taken).replace(tzinfo=None)
    except ValueError:
        taken = None
    proof = PlacementProof(placement_id=placement.id, serial=serial, filename=file.get("filename", ""),
                           error="" if content else (str(form.get("error") or "") or "воркер не прислал снимок")[:1000],
                           taken_at=taken)
    db.add(proof)
    db.flush()
    if content:
        rel = f"proofs/{placement.id}/{proof.id}.jpg"
        (MEDIA_DIR / rel).parent.mkdir(parents=True, exist_ok=True)
        (MEDIA_DIR / rel).write_bytes(content)
        proof.path = rel
    order = placement.target_order
    if proof.path:
        note_order(db, order, f"📸 Скрин доставки в папку печати: {proof.filename}")
    else:
        note_order(db, order, f"⚠ Нет скрина доставки {proof.filename}: {proof.error}. Файл размещён, "
                              f"но подтверждения снимком нет — проверьте экран машины воркера.",
                   attention=True, reason="нет скриншота доставки в папку печати")
    db.commit()
    return proof


def auto_ship(db: Session, order: Order) -> None:
    """Файлы заказа в печати → собираем заказ в Ozon. Ошибка не мешает печати: пишем в заказ, менеджер соберёт сам."""
    from .settings_store import get_settings

    cfg = get_settings(db)
    if not cfg["ozon"].get("auto_ship", True) or order.is_test or order.ozon_status != "awaiting_packaging":
        return
    if services.dry_run(cfg):
        note_order(db, order, "🧪 Тестовый режим: в боевом режиме заказ был бы собран в Ozon (ожидает отгрузки)")
        return
    try:
        note_order(db, order, services.ship_order(db, cfg, order))
    except services.ShipError as e:
        log.warning("Сборка заказа %s в Ozon не удалась: %s", order.posting_number, e)
        note_order(db, order, f"⚠ Не удалось собрать заказ в Ozon: {e}. Соберите его вручную "
                              f"(кнопка «📦 Собрать в Ozon» в заказе или в личном кабинете).",
                   attention=True, reason="заказ не собран в Ozon")


def handle_placement_report(db: Session, job_id: int, worker_installation: str, payload: dict) -> str:
    placement = db.query(Placement).filter(Placement.operation_id == str(payload.get("operation_id"))).first()
    if (not placement or placement.job.worker_number != job_id or placement.worker_instance_id != worker_installation
            or payload.get("layout_version") != placement.layout_version):
        raise WorkerReportError(404, "placement_operation_unknown")
    if payload.get("claim_token") != placement.claim_token or placement.status != "pending":
        raise WorkerReportError(409, "placement_claim_stale")
    files = {f["serial"]: dict(f) for f in placement.files}
    for item in payload.get("files") or []:
        serial = item.get("serial") if isinstance(item, dict) else None
        if serial not in files:
            raise WorkerReportError(422, "placement_serial_unknown")
        f = files[serial]
        f["status"] = "completed" if item.get("status") == "completed" else "failed"
        for key in ("saved_path", "size_bytes", "sha256", "error"):
            if key in item:
                f[key] = item[key]
    placement.files = [files[k] for k in sorted(files)]
    if payload.get("status") == "finished":
        done = all(f.get("status") == "completed" for f in placement.files)
        placement.status = "finished" if done else "failed"
        order = placement.target_order
        if done:
            # позиция другой картины, не принятая MES, тоже не даёт собрать заказ: её ещё нечем печатать
            all_done = not any(p.status in ("mes", "mes_failed", "pending", "failed")
                               for p in order.placements if p.id != placement.id)
            if all_done:
                order.status = "placed"  # все размещения заказа (макеты разных картин) закончены
            note_order(db, order, f"🖨 Файлы в производственной папке: "
                                  + ", ".join(f["filename"] for f in placement.files))
            if all_done:
                auto_ship(db, order)
        else:
            errors = "; ".join(f"{f['filename']}: {f.get('error', 'ошибка')}" for f in placement.files
                               if f.get("status") != "completed")
            placement.error = errors[:1000]
            note_order(db, order, f"⚠ Размещение не удалось: {errors}", attention=True,
                       reason="ошибка размещения печатного файла")
    db.commit()
    return placement.status
