import io
import zipfile
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .. import agent, images, mes, schedule, services, uploads, wishes
from ..db import get_db
from ..models import IMAGE_JOB_STATUSES, ORDER_STATUSES, Attachment, ImageJob, Order, Placement, User, utcnow
from ..ozon import OzonError
from ..security import current_user
from ..settings_store import IMAGE_MODELS, get_settings
from ..web import flash, render

router = APIRouter()


DATE_FIELDS = {"created": "Создан", "shipment": "Отгрузка"}


def _day(value: str) -> date | None:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _local_midnight_utc(cfg: dict, day: date) -> datetime:
    """Начало дня в часовом поясе магазина → наивное UTC, как хранится в базе."""
    return schedule.to_utc(datetime.combine(day, time.min, tzinfo=schedule._tz(cfg)))


@router.get("/orders")
def orders_page(request: Request, status: str = "", q: str = "", test: int = 0, date_field: str = "created",
                date_from: str = "", date_to: str = "",
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    cfg = get_settings(db)
    query = db.query(Order).filter(Order.is_test.is_(bool(test)))
    if status:
        query = query.filter(Order.status == status)
    date_field = date_field if date_field in DATE_FIELDS else "created"
    d_from, d_to = _day(date_from), _day(date_to)
    if d_from and d_to and d_from > d_to:
        d_from, d_to = d_to, d_from
    if d_from or d_to:
        # «создан» — время заказа в Ozon (in_process_at), а для заказов из чата — время создания
        col = Order.shipment_date if date_field == "shipment" else func.coalesce(Order.in_process_at, Order.created_at)
        if d_from:
            query = query.filter(col >= _local_midnight_utc(cfg, d_from))
        if d_to:
            query = query.filter(col < _local_midnight_utc(cfg, d_to + timedelta(days=1)))
    today = schedule.to_local(cfg, utcnow()).date()
    quick = {"Сегодня": (today, today), "Завтра": (today + timedelta(days=1), today + timedelta(days=1)),
             "Вчера": (today - timedelta(days=1), today - timedelta(days=1)),
             "7 дней": (today - timedelta(days=6), today)}
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(or_(Order.posting_number.like(like), Order.product_name.like(like),
                                 Order.offer_id.like(like), Order.sku.like(like)))
    order_col = Order.shipment_date if (d_from or d_to) and date_field == "shipment" else Order.created_at
    orders = query.order_by(order_col.desc()).limit(500).all()
    req = [f["key"] for f in cfg["bot"].get("fields", []) if f.get("required")]
    progress = {o.id: (sum(services.field_filled((o.details or {}).get(k)) for k in req), len(req)) for o in orders}
    # чат заказа (или общий чат покупателя, если заказ его делит с другим своим заказом)
    by_posting = {o.posting_number: o for o in orders if o.posting_number}
    chat_of = {}
    for o in orders:
        src = o if o.chats else by_posting.get(o.shared_chat_posting)
        if src is None and o.shared_chat_posting:
            src = db.query(Order).filter_by(posting_number=o.shared_chat_posting).first()
        if src and src.chats:
            chat_of[o.id] = src.chats[0].id
    return render(request, "orders.html", orders=orders, status=status, q=q, test=test, cfg=cfg, progress=progress,
                  chat_of=chat_of, date_field=date_field, date_from=d_from.isoformat() if d_from else "",
                  date_to=d_to.isoformat() if d_to else "", date_fields=DATE_FIELDS, quick=quick)


def _get_order(db: Session, order_id: int) -> Order:
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(404, "Заказ не найден")
    return order


@router.get("/orders/{order_id}")
def order_page(order_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    other_files = [a for a in order.attachments if not a.is_client_photo]
    w, h, orientation = images.oriented_size(order, cfg)
    return render(request, "order.html", order=order, cfg=cfg, missing=services.missing_items(order, cfg),
                  chats=services.order_chats(db, order), default_inputs=images.default_inputs(order),
                  as_is=images.as_is_check(order, cfg),
                  other_files=other_files, default_wishes=wishes.quick(images.wish_text(order, cfg)),
                  default_w=w, default_h=h,
                  photo_orientation=orientation,
                  image_models=IMAGE_MODELS, image_problems=images.config_problems(cfg),
                  usable_photos=len(images.usable_photos(order)), JOB_STATUSES=IMAGE_JOB_STATUSES,
                  correction_base=images.correction_base(order), corrections_used=images.corrections_used(order),
                  printing_job=images.printing_job(order), mes_named=images.mes_named_placement(order),
                  mes_candidates=images.mes_named_candidates(order),
                  **_print_context(db, order))


def _print_context(db: Session, order: Order) -> dict:
    """Блок «Печать по картинам» и фото/макеты других заказов того же чата."""
    siblings = [o for o in services.order_group(db, order) if o.id != order.id]
    group = images.print_group(db, order)
    if sum(max(1, o.quantity or 1) for o in group) < 2:
        return {"siblings": siblings, "print_group": [], "group_layouts": []}
    rows = []
    for o in group:
        n = max(1, o.quantity or 1)
        saved = [s for s in (o.print_slots or []) if isinstance(s, list) and len(s) == 2]
        slots = (saved + [[None, 1]] * n)[:n]
        rows.append({"order": o, "slots": slots, "printing": images.printing_job(o)})
    layouts = sorted((j for o in group for j in o.layouts), key=lambda j: j.id, reverse=True)
    return {"siblings": siblings, "print_group": rows, "group_layouts": layouts}


@router.post("/orders/{order_id}/print-slots")
async def print_slots(order_id: int, request: Request, user: User = Depends(current_user),
                      db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    form = await request.form()
    sent, errors = [], []
    for o in images.print_group(db, order):
        if images.printing_job(o):
            continue
        slots = []
        for i in range(max(1, o.quantity or 1)):
            jid, copies = str(form.get(f"slot-{o.id}-{i}", "")), str(form.get(f"copies-{o.id}-{i}", "1"))
            slots.append([int(jid) if jid.isdigit() else None, max(1, min(int(copies) if copies.isdigit() else 1, 20))])
        if any(s[0] for s in slots):
            o.print_slots = slots
        db.commit()
        if form.get("save") or not all(s[0] for s in slots):
            continue
        try:
            images.place_slots(db, cfg, o, slots, user)
            sent.append(o.title)
        except images.ImageJobError as e:
            db.rollback()
            errors.append(str(e))
    for e in errors:
        flash(request, e, "error")
    if sent:
        flash(request, "В печать: " + ", ".join(sent))
    elif form.get("save"):
        flash(request, "Выбор макетов сохранён")
    elif not errors:
        flash(request, "Выберите макет для каждой картины заказа", "error")
    return RedirectResponse(f"/orders/{order.id}#print", status_code=303)


@router.post("/orders/{order_id}")
async def order_save(order_id: int, request: Request, user: User = Depends(current_user),
                     db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    form = await request.form()
    details = dict(order.details or {})
    for f in services.form_fields(cfg):
        key = f"field_{f['key']}"
        if key in form:
            details[f["key"]] = str(form[key]).strip()
    # Поля, которых больше нет в анкете, сохраняем как есть
    order.details = details
    status = str(form.get("status", order.status))
    if status in ORDER_STATUSES and status != order.status:
        order.status = status
        if status == "ready" and not order.completed_at:
            order.completed_at = utcnow()
    order.layout_approval = True  # согласование макета обязательно
    order.photos_done = form.get("photos_done") == "1"
    ori = str(form.get("orientation", ""))
    order.orientation = ori if ori in ("portrait", "landscape") else ""
    order.manager_notes = str(form.get("manager_notes", "")).strip()
    db.commit()
    flash(request, "Заказ сохранён")
    return RedirectResponse(f"/orders/{order.id}", status_code=303)


@router.post("/orders/{order_id}/photo/{att_id}/toggle")
def toggle_photo(order_id: int, att_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    att = db.get(Attachment, att_id)
    if not att or att.order_id != order_id:
        raise HTTPException(404)
    att.is_client_photo = not att.is_client_photo
    db.commit()
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


@router.post("/orders/{order_id}/photo/{att_id}/copy-to/{target_id}")
def copy_photo(order_id: int, att_id: int, target_id: int, request: Request, user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    att = db.get(Attachment, att_id)
    target = db.get(Order, target_id)
    if (not att or att.order_id != order_id or not target
            or target.id not in {o.id for o in services.order_group(db, order)} or target.id == order.id):
        raise HTTPException(404)
    if not att.local_path:
        flash(request, "Фото ещё не скачано — копировать нечего", "error")
    else:
        services.copy_photo(db, att, target, user)
        images.note_order(db, target, f"📎 {user.display_name}: фото из заказа {order.posting_number} "
                                      f"добавлено в этот заказ")
        db.commit()
        flash(request, f"Фото добавлено в заказ {target.posting_number}")
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


@router.post("/orders/{order_id}/ship")
def ship_order(order_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    try:
        if services.dry_run(cfg):
            raise services.ShipError("тестовый режим — в Ozon ничего не отправляется")
        text = services.ship_order(db, cfg, order)
        images.note_order(db, order, f"{text} — {user.display_name}")
        db.commit()
        flash(request, text)
    except services.ShipError as e:
        flash(request, f"Не удалось собрать заказ: {e}", "error")
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


@router.get("/orders/{order_id}/photos.zip")
def photos_zip(order_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for i, att in enumerate(order.client_photos, 1):
            p = services.attachment_path(att)
            if p:
                zf.write(p, f"{i:02d}_{p.name}")
        summary = services.order_summary(order, get_settings(db))
        if order.manager_notes:
            summary += f"\n\nЗаметки менеджера:\n{order.manager_notes}"
        zf.writestr("zakaz.txt", f"Заказ {order.title}\n{order.product_name}\n\n{summary}\n")
    buf.seek(0)
    name = (order.posting_number or f"order_{order.id}").replace("/", "_")
    return StreamingResponse(buf, media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})


@router.get("/media/{att_id}")
def media(att_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    att = db.get(Attachment, att_id)
    if not att:
        raise HTTPException(404)
    path = services.attachment_path(att)
    if not path and (att.on_moderation or att.blocked):
        # во время проверки Ozon отдаёт заглушку — не скачиваем и не сохраняем её
        raise HTTPException(404, "Изображение на проверке Ozon" if att.on_moderation else "Ozon не пропустил изображение")
    if not path and att.url and not att.download_failed and services.ozon_configured(get_settings(db)):
        ok = services.fetch_attachment(db, get_settings(db), att)
        db.commit()
        if not ok:
            raise HTTPException(502, f"Не удалось скачать файл из Ozon: {att.download_error}")
        path = services.attachment_path(att)
    if not path:
        raise HTTPException(404)
    return FileResponse(path, media_type=att.mime or None, filename=att.filename or path.name,
                        content_disposition_type="inline")


# ---------- макеты (FolioImageWorker) ----------

def _get_job(db: Session, order_id: int, job_id: int) -> ImageJob:
    job = db.get(ImageJob, job_id)
    if not job or job.order_id != order_id:
        raise HTTPException(404, "Задание не найдено")
    return job


def _float(v, default: float) -> float:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return default


@router.post("/orders/{order_id}/image-job")
async def image_job_create(order_id: int, request: Request, user: User = Depends(current_user),
                           db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    form = await request.form()
    w, h, _ = images.oriented_size(order, cfg)
    width, height = _float(form.get("width_cm"), w), _float(form.get("height_cm"), h)
    model = str(form.get("model", ""))
    try:
        if not (1 <= width <= 300 and 1 <= height <= 300):
            raise images.ImageJobError("Размер должен быть от 1 до 300 см")
        text = str(form.get("wishes", ""))
        instr = (wishes.to_instruction(cfg, text) if form.get("rewrite") == "1"
                 else (wishes.quick(text), "manual"))
        chosen = [str(x) for x in form.getlist("inputs")]
        if not chosen:
            raise images.ImageJobError("Выберите хотя бы одно изображение для нейросети")
        job = images.create_job(db, order, cfg, user, instruction=instr, inputs=chosen,
                                prompt=images.build_prompt(order, cfg, wishes=instr[0]),
                                width_cm=width, height_cm=height,
                                model=model if model in IMAGE_MODELS else None,
                                prompt_mode="vision" if form.get("prompt_mode") == "vision" else "direct",
                                skip_generation=form.get("skip_generation") == "1")
        flash(request, f"Задание #{job.id} поставлено в очередь воркера")
    except images.ImageJobError as e:
        flash(request, str(e), "error")
    return RedirectResponse(f"/orders/{order.id}#layout", status_code=303)


def _cancel_warning(order: Order) -> str:
    if images.printing_job(order):
        return "Макет уже отправлен в печать (MES / производство) — после отмены снимите его с производства вручную."
    if order.status in ("done", "placed"):
        return "Заказ уже сделан."
    return ""


@router.get("/orders/{order_id}/cancel")
def cancel_page(order_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    reasons, error = [], ""
    if order.is_test or not order.posting_number:
        error = "Это не заказ Ozon — отменять в Ozon нечего."
    elif order.status == "cancelled" or order.ozon_status == "cancelled":
        error = "Заказ уже отменён."
    elif not services.ozon_configured(cfg):
        error = "Не настроен доступ к Ozon."
    else:
        try:
            reasons = services.ozon_client(cfg).cancel_reasons(order.posting_number)
        except OzonError as e:
            error = f"Ozon не вернул причины отмены: {e}"
    return render(request, "order_cancel.html", order=order, reasons=reasons, error=error,
                  warning=_cancel_warning(order))


@router.post("/orders/{order_id}/cancel")
async def cancel_order(order_id: int, request: Request, user: User = Depends(current_user),
                       db: Session = Depends(get_db)):
    """Отмена отправления в Ozon менеджером; у нас — статус «Отменён», бот молчит, макеты в очереди снимаются."""
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    form = await request.form()
    reason = str(form.get("reason_id", ""))
    message = str(form.get("message", "")).strip()
    try:
        if order.is_test or not order.posting_number or not reason.isdigit():
            raise OzonError("Нельзя отменить: нет отправления Ozon или причины")
        reasons = {r["id"]: r["title"] for r in services.ozon_client(cfg).cancel_reasons(order.posting_number)}
        if int(reason) not in reasons:
            raise OzonError("Эта причина недоступна для отправления — обновите страницу")
        if reasons[int(reason)].lower().startswith("друг") and not message:
            raise OzonError("Для причины «Другое» нужен комментарий")
        services.ozon_client(cfg).cancel_posting(order.posting_number, int(reason), message)
    except OzonError as e:
        flash(request, f"Заказ не отменён: {e}", "error")
        return RedirectResponse(f"/orders/{order.id}/cancel", status_code=303)
    order.status = "cancelled"
    order.ozon_status = "cancelled"
    for job in order.image_jobs:
        if job.status in ("pending", "claimed"):
            job.status = "cancelled"
    text = (f"❌ {user.display_name} отменил заказ в Ozon. Причина: {reasons[int(reason)]}"
            + (f" — {message}" if message else ""))
    for ch in services.order_chats(db, order):
        services.add_note(db, ch, text)
        if ch.order_id == order.id:
            ch.mode, ch.needs_attention, ch.handoff_reason = "manager", False, ""
    order.manager_notes = (text + "\n" + (order.manager_notes or "")).strip()
    db.commit()
    flash(request, f"Заказ {order.posting_number} отменён в Ozon")
    return RedirectResponse(f"/orders/{order.id}", status_code=303)


@router.post("/orders/{order_id}/find-chat")
def find_chat(order_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Находит чат покупателя по номеру отправления (Ozon /v1/chat/start), привязывает и открывает его."""
    from ..models import Chat
    from ..worker import sync_chat_history

    order = _get_order(db, order_id)
    if existing := services.order_chats(db, order):
        return RedirectResponse(f"/chats/{existing[0].id}", status_code=303)
    cfg = get_settings(db)
    if not order.posting_number or not services.ozon_configured(cfg):
        flash(request, "У заказа нет отправления Ozon или не настроен доступ к Ozon", "error")
        return RedirectResponse(f"/orders/{order.id}", status_code=303)
    client = services.ozon_client(cfg)
    try:
        chat_id = client.start_chat(order.posting_number, allow_in_dry_run=True)
    except OzonError as e:
        flash(request, f"Ozon не дал чат: {e}", "error")
        return RedirectResponse(f"/orders/{order.id}", status_code=303)
    chat = db.query(Chat).filter_by(ozon_chat_id=chat_id).first() if chat_id else None
    if not chat_id:
        flash(request, "Ozon не вернул чат по этому отправлению", "error")
        return RedirectResponse(f"/orders/{order.id}", status_code=303)
    if chat and chat.order and chat.order.posting_number and chat.order_id != order.id:
        order.shared_chat_posting = chat.order.posting_number  # чат покупателя уже ведёт другой его заказ
        services.add_note(db, chat, f"🔗 У покупателя ещё заказ {order.posting_number} ({order.quantity or 1} шт)")
        db.commit()
        flash(request, f"Это общий чат покупателя — он привязан к заказу {chat.order.posting_number}")
        return RedirectResponse(f"/chats/{chat.id}", status_code=303)
    if not chat:
        chat = Chat(ozon_chat_id=chat_id, source="ozon", chat_type="BUYER_SELLER", mode="manager")
        db.add(chat)
        db.flush()
    services.link_chat_to_posting(db, chat, order.posting_number)
    services.add_note(db, chat, f"🔗 {user.display_name}: чат найден по отправлению {order.posting_number}")
    chat.processed_upto_id = max((m.id for m in chat.messages), default=0)
    db.commit()
    try:
        sync_chat_history(db, cfg, chat, client)
        chat.processed_upto_id = max((m.id for m in chat.messages), default=0)  # старое бот не разбирает
        db.commit()
    except OzonError:
        pass
    return RedirectResponse(f"/chats/{chat.id}", status_code=303)


@router.post("/orders/{order_id}/photos/upload")
async def photos_upload(order_id: int, request: Request, user: User = Depends(current_user),
                        db: Session = Depends(get_db)):
    """Менеджер добавляет фото клиента: файлами и/или ссылками (по одной в строке)."""
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    form = await request.form()
    items, errors = [], []
    for f in form.getlist("files")[:uploads.MAX_FILES]:
        if getattr(f, "filename", ""):
            content = await f.read(uploads.MAX_BYTES + 1)
            if len(content) > uploads.MAX_BYTES:
                errors.append(f"{f.filename}: больше 25 МБ")
            elif not services.looks_like_image(content, f.content_type or ""):
                errors.append(f"{f.filename}: не изображение")
            else:
                items.append((f.filename, content, f.content_type or ""))
    links = [x.strip() for x in str(form.get("urls", "")).splitlines() if x.strip()][:uploads.MAX_FILES]
    for url in links:
        try:
            content, mime, name = uploads.fetch_url(cfg, url)
            items.append((name, content, mime))
        except uploads.UploadError as e:
            errors.append(f"{url[:60]}: {e}")
    try:
        if items:
            n = uploads.add_photos(db, order, items, user, "загрузка менеджером")
            flash(request, f"Добавлено фото: {n}" + (". Не получилось: " + "; ".join(errors) if errors else ""),
                  "warn" if errors else "ok")
            chat = images.order_chat(order)
            if chat:
                agent.photos_settled(db, cfg, chat)  # если бот только ждал фото — завершит сбор
        else:
            flash(request, "Ничего не добавлено. " + "; ".join(errors or ["Выберите файлы или вставьте ссылки"]), "error")
    except uploads.UploadError as e:
        flash(request, str(e), "error")
    return RedirectResponse(f"/orders/{order.id}", status_code=303)


@router.post("/orders/{order_id}/wishes/preview")
async def wishes_preview(order_id: int, request: Request, user: User = Depends(current_user),
                         db: Session = Depends(get_db)):
    """Что уйдёт нейросети: пожелания/правки после обработки ИИ (для просмотра перед отправкой)."""
    _get_order(db, order_id)
    form = await request.form()
    kind = "correction" if form.get("kind") == "correction" else "create"
    text, source = wishes.to_instruction(get_settings(db), str(form.get("text", "")), kind)
    return {"text": text, "source": source}


@router.post("/orders/{order_id}/image-job-correction")
async def image_job_correction(order_id: int, request: Request, user: User = Depends(current_user),
                               db: Session = Depends(get_db)):
    order = _get_order(db, order_id)
    cfg = get_settings(db)
    form = await request.form()
    try:
        ref = str(form.get("input", ""))
        base_id = ref[2:] if ref.startswith("j:") else ""
        job = images.create_correction_job(db, order, cfg, str(form.get("correction", "")), user,
                                           prompt=str(form.get("prompt", "")).strip() or None,
                                           rewrite=form.get("rewrite") == "1",
                                           input_ref=ref if ref.startswith("a:") else None,
                                           base_job_id=int(base_id) if base_id.isdigit() else None)
        flash(request, f"Доработка #{job.id} поставлена в очередь воркера")
    except images.ImageJobError as e:
        flash(request, str(e), "error")
    return RedirectResponse(f"/orders/{order.id}#layout", status_code=303)


@router.post("/orders/{order_id}/image-job/{job_id}/{action}")
async def image_job_action(order_id: int, job_id: int, action: str, request: Request,
                           user: User = Depends(current_user), db: Session = Depends(get_db)):
    job = _get_job(db, order_id, job_id)
    cfg = get_settings(db)
    form = await request.form()
    try:
        if action == "cancel":
            images.cancel_job(db, job)
            flash(request, "Задание отменено")
        elif action == "send":
            images.send_layout(db, cfg, job, user, str(form.get("text", "")).strip() or None)
            flash(request, "Макет отправлен клиенту")
        elif action == "place":
            copies = str(form.get("copies", "1"))
            images.approve_and_place(db, cfg, job, user, "вручную", copies=int(copies) if copies.isdigit() else 1)
            flash(request, f"Макет #{job.id} отправлен в печать")
        elif action == "replace-print":
            rid = str(form.get("replace", ""))
            images.place_with_mes_names(db, cfg, job, user, int(rid) if rid.isdigit() else None)
            flash(request, f"Макет #{job.id} отправлен в печать под именем из MES")
        elif action == "approve":
            images.mark_approved(db, job, user, "вручную")
            flash(request, f"Макет #{job.id} отмечен согласованным")
        else:
            raise HTTPException(404)
    except images.ImageJobError as e:
        flash(request, str(e), "error")
    return RedirectResponse(f"/orders/{order_id}#layout", status_code=303)


@router.post("/orders/{order_id}/placement/{placement_id}/withdraw")
def placement_withdraw(order_id: int, placement_id: int, request: Request, user: User = Depends(current_user),
                       db: Session = Depends(get_db)):
    p = db.get(Placement, placement_id)
    if not p or order_id not in (p.job.order_id, p.target_order.id):
        raise HTTPException(404)
    try:
        images.withdraw_placement(db, p, user)
        flash(request, "Отмечено: макет снят с печати. Теперь можно отправить в печать другой вариант.")
    except images.ImageJobError as e:
        flash(request, str(e), "error")
    return RedirectResponse(f"/orders/{order_id}#layout", status_code=303)


@router.post("/orders/{order_id}/placement/{placement_id}/retry")
def placement_retry(order_id: int, placement_id: int, request: Request, user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    p = db.get(Placement, placement_id)
    if not p or order_id not in (p.job.order_id, p.target_order.id):
        raise HTTPException(404)
    try:
        images.retry_placement(db, p)
        flash(request, "Размещение повторяется")
    except images.ImageJobError as e:
        flash(request, str(e), "error")
    return RedirectResponse(f"/orders/{order_id}#layout", status_code=303)


@router.post("/orders/{order_id}/placement/{placement_id}/mes-retry")
def placement_mes_retry(order_id: int, placement_id: int, request: Request, rebuild: int = 0,
                        user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = db.get(Placement, placement_id)
    if not p or order_id not in (p.job.order_id, p.target_order.id):
        raise HTTPException(404)
    try:
        mes.retry(db, get_settings(db), p, rebuild=bool(rebuild))
        flash(request, "Запрос в MES будет отправлен повторно")
    except mes.MesError as e:
        flash(request, str(e), "error")
    return RedirectResponse(f"/orders/{order_id}#layout", status_code=303)


@router.get("/placement-proofs/{proof_id}")
def proof_image(proof_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from ..config import MEDIA_DIR
    from ..models import PlacementProof

    proof = db.get(PlacementProof, proof_id)
    path = (MEDIA_DIR / proof.path) if proof and proof.path else None
    if not path or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/jpeg", content_disposition_type="inline",
                        filename=f"dostavka_{proof.filename or proof_id}.jpg")


@router.get("/image-jobs/{job_id}/preview")
def job_preview(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    job = db.get(ImageJob, job_id)
    path = images.preview_file(job) if job else None
    if not path:
        raise HTTPException(404)
    return FileResponse(path, media_type="image/jpeg", content_disposition_type="inline",
                        filename=f"maket_{job_id}.jpg")
