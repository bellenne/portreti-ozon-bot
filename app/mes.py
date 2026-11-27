"""Создание заказа в CustomCraft MES: POST /api/v1/folio/orders (контракт docs/folio-webhook.md, ред. 20.10.2026).

Бот выступает отправителем Folio: после согласования макета создаёт позицию в MES, получает
зарезервированные имена печатных файлов (print_files) и передаёт их воркеру в place_print_files.
Тело запроса и Idempotency-Key сохраняются до первой отправки и при повторах не меняются.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import timedelta
from pathlib import PurePath

import httpx
from sqlalchemy.orm import Session

from .models import Placement, utcnow

log = logging.getLogger(__name__)

PATH = "/api/v1/folio/orders"
WORKER_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".tif": "image/tiff", ".tiff": "image/tiff"}
BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class MesError(Exception):
    def __init__(self, message: str, code: str = "", retry: bool = False):
        super().__init__(message)
        self.code, self.retry = code, retry


def configured(cfg: dict) -> list[str]:
    """Список проблем настройки (пусто — можно отправлять)."""
    m = cfg["mes"]
    problems = []
    if not (m.get("base_url") or "").startswith("https://"):
        problems.append("не задан HTTPS-адрес MES")
    if len(m.get("token") or "") < 32:
        problems.append("не задан токен folio.send_token (не короче 32 символов)")
    if int(m.get("shop_id") or 0) < 1:
        problems.append("не указан ID магазина MES")
    return problems


def order_number_of(order) -> str:
    if order.order_number:
        return order.order_number
    # Номер отправления Ozon = <номер заказа>-<N>
    pn = order.posting_number or ""
    return pn.rsplit("-", 1)[0] if pn.count("-") >= 2 else pn


def build_payload(cfg: dict, job, order=None, quantity: int | None = None, item_no: int = 1) -> dict:
    """item_no — номер картины в заказе: каждая картина — своя позиция MES (свой item_id, размер, макет).
    Первая картина сохраняет прежний item_id без суффикса."""
    order = order or job.order
    m = cfg["mes"]
    if order.is_test or not order.posting_number:
        raise MesError("заказ не связан с отправлением Ozon", "LOCAL")
    if not order.offer_id:
        raise MesError("у заказа нет артикула (offer_id)", "LOCAL")
    ext = (cfg["images"].get("print_ext") or ".jpg").lower()
    ext = ext if ext in WORKER_EXTS else ".jpg"

    def num(v: float):
        return int(v) if float(v).is_integer() else round(float(v), 2)

    return {
        "version": 1,
        "order": {
            "source": m.get("source") or "ozon",
            "shop_id": int(m["shop_id"]),
            "order_number": order_number_of(order)[:255],
            "posting_number": order.posting_number[:255],
            "item_id": (f"{m.get('item_prefix') or 'portreti'}-{order.id}"
                        + (f"-{item_no}" if item_no > 1 else ""))[:255],
            "offer_id": order.offer_id[:255],
            "width_cm": num(job.width_cm),
            "height_cm": num(job.height_cm),
            "quantity": max(1, int(quantity or order.quantity or 1)),
        },
        "print_file": {
            "id": job.worker_id,  # UUID макета = UUID задания воркера
            "filename": f"{order.offer_id}-print{ext}"[:255],
            "mime_type": MIME[ext],
        },
    }


def parse_files(data: dict, quantity: int) -> list[dict]:
    files = data.get("print_files")
    if not isinstance(files, list) or not files:
        raise MesError("MES не вернул print_files", "BAD_RESPONSE")
    result, seen = [], set()
    for n, f in enumerate(files, 1):
        if not isinstance(f, dict):
            raise MesError("некорректный элемент print_files", "BAD_RESPONSE")
        filename, layout_key = f.get("filename"), f.get("layout_key")
        if not isinstance(filename, str) or not isinstance(layout_key, str) or not filename:
            raise MesError("в print_files нет filename/layout_key", "BAD_RESPONSE")
        suffix = PurePath(filename).suffix
        if filename.rsplit(".", 1)[0] != layout_key or suffix.lower() not in WORKER_EXTS:
            raise MesError(f"имя «{filename}» не подходит воркеру (нужно <layout_key>.jpg/.png/.tif)",
                           "BAD_RESPONSE")
        if BAD_NAME.search(filename) or filename.endswith((" ", ".")) or filename.casefold() in seen:
            raise MesError(f"недопустимое или повторяющееся имя файла «{filename}»", "BAD_RESPONSE")
        seen.add(filename.casefold())
        # serial воркера должен быть уникален; serial MES сохраняем отдельно
        result.append({"serial": n, "mes_serial": f.get("serial"), "instance_code": str(f.get("instance_code") or ""),
                       "layout_key": layout_key, "filename": filename, "status": "pending"})
    if len(result) < quantity:
        log.warning("MES вернул %s файлов при quantity=%s", len(result), quantity)
    return result


def send(cfg: dict, payload: dict, key: str) -> dict:
    m = cfg["mes"]
    url = m["base_url"].rstrip("/") + PATH
    headers = {"Authorization": f"Bearer {m['token']}", "Accept": "application/json",
               "Idempotency-Key": key}
    try:
        r = httpx.post(url, json=payload, headers=headers, timeout=float(m.get("timeout") or 30))
    except httpx.HTTPError as e:
        raise MesError(f"сеть: {e}", "NETWORK", retry=True) from e
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code in (200, 202) and isinstance(data, dict) and data.get("accepted") is True:
        return data
    err = (data or {}).get("error") if isinstance(data, dict) else None
    code = (err or {}).get("code") or f"HTTP_{r.status_code}"
    message = (err or {}).get("message") or (r.text[:300] if r.text else "")
    retry = r.status_code >= 500 and code != "CONFIGURATION_ERROR" or r.status_code == 429
    raise MesError(f"MES {r.status_code} {code}: {message}", code, retry=retry)


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(15 * 2 ** min(attempts - 1, 6), 900))


def start(db: Session, cfg: dict, placement: Placement, job=None, order=None, item_no: int | None = None) -> None:
    """Готовит запрос в MES (тело и ключ фиксируются один раз). Количество — по числу выбранных файлов.
    При пересборке тела номер позиции берётся из прежнего item_id, чтобы позиция не сменилась."""
    if item_no is None:
        old = str((placement.mes_payload or {}).get("order", {}).get("item_id") or "")
        base = f"{cfg['mes'].get('item_prefix') or 'portreti'}-{(order or placement.target_order).id}-"
        rest = old[len(base):] if old.startswith(base) else ""
        item_no = int(rest) if rest.isdigit() else 1
    placement.mes_payload = build_payload(cfg, job or placement.job, order or placement.target_order,
                                          len(placement.slot_jobs or []) or None, item_no)
    placement.mes_idempotency_key = str(uuid.uuid4())
    placement.status = "mes"
    placement.mes_attempts = 0
    placement.mes_next_at = None
    placement.mes_error = placement.mes_error_code = ""


def process_one(db: Session, cfg: dict, placement: Placement) -> None:
    from . import images  # избегаем циклического импорта

    order = placement.target_order
    try:
        if problems := configured(cfg):
            raise MesError("MES не настроен: " + "; ".join(problems), "LOCAL")
        data = send(cfg, placement.mes_payload, placement.mes_idempotency_key)
        files = parse_files(data, int(placement.mes_payload["order"]["quantity"]))
    except MesError as e:
        placement.mes_attempts += 1
        placement.mes_error, placement.mes_error_code = str(e)[:1000], e.code
        if e.retry:
            placement.mes_next_at = utcnow() + _backoff(placement.mes_attempts)
            if placement.mes_attempts in (1, 5):
                images.note_order(db, order, f"⏳ MES временно недоступен, повторяем: {e}")
        else:
            placement.status = "mes_failed"
            images.note_order(db, order, f"⚠ MES не принял заказ: {e}", attention=True,
                              reason="ошибка создания заказа в MES")
        db.commit()
        return
    placement.mes_order_id = str(data.get("external_order_id") or "")
    placement.mes_error = placement.mes_error_code = ""
    placement.files = files
    placement.pending_serials = [f["serial"] for f in files]
    placement.status = "pending"  # теперь воркер получит place_print_files с именами MES
    slots = placement.slot_jobs or []
    owner = {f["serial"]: (slots[i] if i < len(slots) else placement.job_id) for i, f in enumerate(files)}
    if any(jid != placement.job_id for jid in owner.values()):
        _split(db, placement, owner)
    dup = " (повтор, заказ уже был)" if data.get("duplicate") else ""
    images.note_order(db, order, f"🏭 Заказ MES #{placement.mes_order_id}{dup}; файлы: "
                                 + ", ".join(f"{f['filename']} ← макет #{owner[f['serial']]}" for f in files))
    db.commit()


def _split(db: Session, placement: Placement, owner: dict) -> None:
    """Файлы одного заказа MES с разными макетами: каждому макету — своё размещение (воркер копирует один файл)."""
    from .models import ImageJob

    by_job: dict[int, list] = {}
    for f in placement.files:
        by_job.setdefault(owner[f["serial"]], []).append(f)
    mine = by_job.pop(placement.job_id, [])
    if not mine:  # первый файл не за этим макетом — размещение берёт макет первого файла
        jid = next(iter(by_job))
        mine = by_job.pop(jid)
        job = db.get(ImageJob, jid)
        placement.job_id, placement.worker_instance_id = jid, job.claimed_by
    placement.files, placement.pending_serials = mine, [f["serial"] for f in mine]
    for jid, fs in by_job.items():
        job = db.get(ImageJob, jid)
        db.add(Placement(job_id=jid, order_id=placement.order_id, operation_id=str(uuid.uuid4()),
                         claim_token=str(uuid.uuid4()), layout_version=f"job-{jid}-mes-{placement.mes_order_id}"[:64],
                         worker_instance_id=job.claimed_by, files=fs, pending_serials=[f["serial"] for f in fs],
                         status="pending", mes_order_id=placement.mes_order_id))


def process_queue(cfg: dict) -> int:
    from .db import SessionLocal

    now = utcnow()
    done = 0
    with SessionLocal() as db:
        ids = [p.id for p in db.query(Placement.id, Placement.mes_next_at)
               .filter(Placement.status == "mes").all()
               if p.mes_next_at is None or p.mes_next_at <= now]
    for pid in ids:
        with SessionLocal() as db:
            p = db.get(Placement, pid)
            if p and p.status == "mes":
                process_one(db, cfg, p)
                done += 1
    return done


def retry(db: Session, cfg: dict, placement: Placement, rebuild: bool) -> None:
    """Повтор после ошибки. rebuild — пересобрать тело с новым ключом (если MES отверг поля, позиция не создана)."""
    if placement.status != "mes_failed":
        raise MesError("Повторить можно только после ошибки MES")
    if rebuild:
        start(db, cfg, placement)
    else:
        placement.status = "mes"
        placement.mes_next_at = None
    db.commit()
