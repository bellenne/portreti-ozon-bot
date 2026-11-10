import mimetypes
import threading
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .. import services, worker
from ..db import get_db
from ..models import Attachment, Chat, Message, Order, User, utcnow
from ..ozon import OzonError
from ..security import current_user
from ..settings_store import get_settings
from ..web import flash, render, templates

router = APIRouter(prefix="/chats")

FILTERS = {"all": "Портреты", "attention": "Требуют внимания", "bot": "Ведёт бот", "manager": "У менеджера",
           "unlinked": "Без отправления", "other": "Прочие", "finished": "Завершённые", "test": "Тестовые"}
# заказ завершён: у нас «Готово»/«Отменён» или Ozon уже доставил / отменил
FINISHED = Order.status.in_(["done", "cancelled"]) | Order.ozon_status.in_(
    ["delivered", "cancelled", "not_accepted", "client_arbitration", "arbitration"])
BUYER = Chat.chat_type.ilike("%buyer%")


def _chat_query(db: Session, f: str, q: str, hide_finished: bool = False):
    """По умолчанию — только чаты о портретах: привязанные к отправлению или где Ozon указал товар-портрет.
    Тестовые, чаты о других товарах, служебные и без отправления — отдельными фильтрами."""
    query = db.query(Chat).outerjoin(Order, Chat.order_id == Order.id)
    portrait = (Chat.source == "ozon") & (Order.posting_number.isnot(None) | (Chat.product_kind == "portrait"))
    hidden = (FINISHED | (Order.status == "placed")) if hide_finished else FINISHED  # галочка: и «в производстве»
    if f == "test":
        query = query.filter(Chat.source == "test")
    elif f == "other":
        query = query.filter(Chat.source == "ozon", ~portrait, (Chat.product_kind == "other") | ~BUYER)
    elif f == "unlinked":
        query = query.filter(Chat.source == "ozon", ~portrait, Chat.product_kind != "other", BUYER)
    elif f == "finished":
        query = query.filter(portrait, hidden)
    elif not q:  # поиск ищет по всем чатам
        # готовые и отменённые скрываем, но если клиент написал и нужен ответ — показываем
        query = query.filter(portrait, ~hidden if hide_finished else (~FINISHED | Chat.needs_attention.is_(True)))
    if f == "attention":
        query = query.filter(Chat.needs_attention.is_(True))
    elif f in ("bot", "manager"):
        query = query.filter(Chat.mode == f)
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(Chat.ozon_chat_id.like(like), Chat.last_message_preview.like(like),
                Order.posting_number.like(like), Order.product_name.like(like)))
    return query.order_by(Chat.needs_attention.desc(), Chat.last_message_at.desc().nullslast(), Chat.id.desc())


def _get_chat(db: Session, chat_id: int) -> Chat:
    chat = db.get(Chat, chat_id)
    if not chat:
        raise HTTPException(404, "Чат не найден")
    return chat


@router.get("")
def chats_page(request: Request, f: str = "all", q: str = "", user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    chats = _chat_query(db, f, q, bool(request.session.get("hide_finished"))).limit(200).all()
    return render(request, "chats.html", chats=chats, chat=None, f=f, q=q, filters=FILTERS)


@router.post("/prefs")
async def chat_prefs(request: Request, user: User = Depends(current_user)):
    """Галочка «скрыть все завершённые» — запоминается в сессии пользователя."""
    form = await request.form()
    request.session["hide_finished"] = form.get("hide_finished") == "1"
    back = str(form.get("back") or "/chats")
    return RedirectResponse(back if back.startswith("/chats") else "/chats", status_code=303)


@router.get("/_list", response_class=HTMLResponse)
def chats_list_partial(request: Request, f: str = "all", q: str = "", active: int = 0,
                       user: User = Depends(current_user), db: Session = Depends(get_db)):
    chats = _chat_query(db, f, q, bool(request.session.get("hide_finished"))).limit(200).all()
    return templates.TemplateResponse(request, "_chat_list.html",
                                      {"chats": chats, "active_id": active, "f": f, "q": q})


def _mark_read_async(cfg: dict, chat: Chat) -> None:
    last = max((m.ozon_message_id for m in chat.messages if m.ozon_message_id and m.ozon_message_id.isdigit()),
               key=int, default="")
    if not last or chat.source != "ozon" or not services.ozon_configured(cfg) or services.dry_run(cfg):
        return

    def run():
        try:
            services.ozon_client(cfg).mark_read(chat.ozon_chat_id, last)
        except OzonError:
            pass
    threading.Thread(target=run, daemon=True).start()


@router.get("/{chat_id}")
def chat_page(chat_id: int, request: Request, f: str = "all", q: str = "", user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    cfg = get_settings(db)
    if chat.unread_count:
        chat.unread_count = 0
        db.commit()
        if cfg["ozon"].get("mark_read"):
            _mark_read_async(cfg, chat)
    chats = _chat_query(db, f, q, bool(request.session.get("hide_finished"))).limit(200).all()
    users = db.query(User).filter(User.is_active.is_(True)).order_by(User.username).all()
    return render(request, "chats.html", chats=chats, chat=chat, f=f, q=q, filters=FILTERS, cfg=cfg,
                  missing=services.missing_items(chat.order, cfg) if chat.order else None, users=users)


@router.get("/{chat_id}/_messages", response_class=HTMLResponse)
def messages_partial(chat_id: int, request: Request, after: int = 0, user: User = Depends(current_user),
                     db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    msgs = (db.query(Message).filter(Message.chat_id == chat.id, Message.id > after)
            .order_by(Message.id).all())
    resp = templates.TemplateResponse(request, "_messages.html", {"messages": msgs})
    resp.headers["X-Chat-Mode"] = chat.mode
    resp.headers["X-Chat-State"] = f"{chat.mode}|{int(chat.needs_attention)}|{chat.order_id or 0}|" \
                                   f"{chat.order.status if chat.order else ''}"
    return resp


@router.post("/{chat_id}/send")
async def send(chat_id: int, request: Request, text: str = Form(""), file: UploadFile | None = File(None),
               user: User = Depends(current_user), db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    cfg = get_settings(db)
    text = text.strip()
    if file is not None and file.filename:
        content = await file.read()
        if len(content) > 10 * 1024 * 1024:
            return JSONResponse({"ok": False, "error": "Файл больше 10 МБ"}, status_code=400)
        mime = file.content_type or mimetypes.guess_type(file.filename)[0] or "application/octet-stream"
        msg = services.send_file(db, cfg, chat, file.filename, content, mime, "manager", user, text)
    elif text:
        msg = services.send_text(db, cfg, chat, text, "manager", user)
    else:
        return JSONResponse({"ok": False, "error": "Пустое сообщение"}, status_code=400)
    # Менеджер вступил в диалог — бот замолкает в этом чате
    if chat.mode == "bot":
        chat.mode = "manager"
        services.add_note(db, chat, f"{user.display_name} ответил(а) вручную — бот отключён в чате")
    chat.needs_attention = False
    if not chat.assigned_user_id:
        chat.assigned_user_id = user.id
    db.commit()
    if msg.send_status == "error":
        return JSONResponse({"ok": False, "error": msg.error}, status_code=502)
    return {"ok": True}


@router.post("/{chat_id}/mode")
def set_mode(chat_id: int, request: Request, mode: str = Form(...), user: User = Depends(current_user),
             db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    if mode not in ("bot", "manager", "off"):
        raise HTTPException(400)
    if mode != chat.mode:
        chat.mode = mode
        if mode == "bot":
            chat.handoff_reason = ""
            chat.needs_attention = False
            chat.bot_replies = 0
        services.add_note(db, chat, f"{user.display_name}: режим чата → {chat.mode_label}")
        db.commit()
    return RedirectResponse(f"/chats/{chat.id}", status_code=303)


@router.post("/{chat_id}/owner")
def set_owner(chat_id: int, owner: str = Form(...), user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    """Переезд: передать чат новому боту или оставить старому."""
    chat = _get_chat(db, chat_id)
    if owner not in ("new", "old", ""):
        raise HTTPException(400)
    chat.owner = owner
    if owner == "new":
        # новый бот начинает с текущего момента: старую переписку задним числом не разбирает
        chat.processed_upto_id = max((m.id for m in chat.messages), default=0)
        chat.mode, chat.handoff_reason, chat.needs_attention, chat.bot_replies = "bot", "", False, 0
    services.add_note(db, chat, f"{user.display_name}: " + {"new": "чат передан новому боту",
                                                            "old": "чат оставлен старому боту",
                                                            "": "кто ведёт чат — по дате переезда"}[owner])
    db.commit()
    return RedirectResponse(f"/chats/{chat.id}", status_code=303)


@router.post("/{chat_id}/resolve")
def resolve(chat_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    chat.needs_attention = False
    db.commit()
    return RedirectResponse(f"/chats/{chat.id}", status_code=303)


@router.post("/{chat_id}/assign")
def assign(chat_id: int, user_id: int = Form(0), user: User = Depends(current_user), db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    chat.assigned_user_id = user_id or None
    db.commit()
    return RedirectResponse(f"/chats/{chat.id}", status_code=303)


@router.post("/{chat_id}/link")
def link(chat_id: int, request: Request, posting_number: str = Form(...), user: User = Depends(current_user),
         db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    order = services.link_chat_to_posting(db, chat, posting_number)
    if order:
        services.add_note(db, chat, f"{user.display_name} привязал(а) чат к заказу {order.title}")
        db.commit()
        flash(request, f"Чат привязан к заказу {order.title}")
    else:
        flash(request, "Заказ с таким номером не найден (сначала он должен синхронизироваться из Ozon)", "error")
    return RedirectResponse(f"/chats/{chat.id}", status_code=303)


@router.post("/{chat_id}/create-order")
def create_order(chat_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    services.ensure_order(db, chat, get_settings(db))
    return RedirectResponse(f"/chats/{chat.id}", status_code=303)


# ---------- тестовые чаты (песочница) ----------

@router.post("/test/new")
def new_test_chat(user: User = Depends(current_user), db: Session = Depends(get_db)):
    cfg = get_settings(db)
    chat = Chat(ozon_chat_id=f"test-{uuid.uuid4().hex[:10]}", source="test", chat_type="Buyer_Seller",
                mode="bot", last_message_at=utcnow())
    db.add(chat)
    db.flush()
    services.ensure_order(db, chat, cfg)
    if cfg["bot"].get("greeting"):
        services.send_text(db, cfg, chat, cfg["bot"]["greeting"], "bot")
        chat.order.status = "collecting"
        db.commit()
    return RedirectResponse(f"/chats/{chat.id}", status_code=303)


@router.post("/{chat_id}/client")
async def client_message(chat_id: int, text: str = Form(""), files: list[UploadFile] = File(default=[]),
                         user: User = Depends(current_user), db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    if not chat.is_test:
        raise HTTPException(400, "Только для тестовых чатов")
    msg = Message(chat_id=chat.id, author="customer", text=text.strip(), send_status="local")
    db.add(msg)
    db.flush()
    for f in files:
        if not f.filename:
            continue
        content = await f.read()
        mime = f.content_type or mimetypes.guess_type(f.filename)[0] or "application/octet-stream"
        att = Attachment(message_id=msg.id, order_id=chat.order_id, filename=f.filename, mime=mime,
                         is_client_photo=mime.startswith("image/"))
        db.add(att)
        db.flush()
        services.store_attachment_bytes(att, chat, content, mime)
    db.flush()
    db.refresh(msg)
    if not msg.text and not msg.attachments:
        db.rollback()
        return JSONResponse({"ok": False, "error": "Пустое сообщение"}, status_code=400)
    services.touch_chat(chat, msg)
    db.commit()
    if worker.worker:
        worker.worker.wake()
    return {"ok": True}


@router.post("/{chat_id}/delete")
def delete_chat(chat_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    chat = _get_chat(db, chat_id)
    if not chat.is_test:
        raise HTTPException(400, "Удалять можно только тестовые чаты")
    order = chat.order
    paths = [services.attachment_path(a) for m in chat.messages for a in m.attachments]
    db.delete(chat)
    db.flush()
    if order and order.is_test:
        db.expire(order)
        if not order.chats:
            db.delete(order)
    db.commit()
    for p in paths:
        if p:
            p.unlink(missing_ok=True)
    return RedirectResponse("/chats?f=test", status_code=303)


@router.post("/sync/now")
def sync_now(request: Request, user: User = Depends(current_user)):
    if worker.worker:
        worker.worker.wake(force_sync=True)
    flash(request, "Синхронизация с Ozon запущена")
    return RedirectResponse(request.headers.get("referer") or "/chats", status_code=303)
