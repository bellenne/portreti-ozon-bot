"""Перенос незавершённых заказов из старого бота (bellenne-one / folio) в новый.

Вход — папка экспорта: export.json + media/<id> (фото клиентов и превью макетов).
По умолчанию только показывает план; с --apply записывает. Повторный запуск безопасен:
уже перенесённые заказы пропускаются (метка в заметках менеджера).

    python scripts/import_old_folio.py /tmp/folio_export           # план
    python scripts/import_old_folio.py /tmp/folio_export --apply   # перенос
"""
from __future__ import annotations

import json
import re
import secrets
import sys
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import services  # noqa: E402
from app.config import MEDIA_DIR  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import Attachment, Chat, ImageJob, Message, Order, Placement, utcnow  # noqa: E402
from app.ozon import parse_dt  # noqa: E402

MARK = "[перенесено из старого бота]"
EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/heic": ".heic"}


def approval_from(text: str) -> bool | None:
    """Старый бот хранил ответ про согласование в поле wishes («Согласование нужно» / «Без согласования»)."""
    t = (text or "").lower()
    if not t:
        return None
    if "без соглас" in t or re.search(r"не\s+нуж", t):
        return False
    if re.search(r"соглас|нужн|нуж|да\b|показ|посмотр|макет", t):
        return True
    return None


def plan_for(o: dict) -> dict:
    """Во что превращается старый статус."""
    placed = next((j for j in o["jobs"] if j["placement_state"] == "completed"), None)
    has_jobs = bool(o["jobs"])
    if placed:
        mes_id = next((h["external_order_id"] for h in placed["webhooks"] if h.get("external_order_id")), "")
        # закрытый старым ботом заказ — в чате остаётся бот: на «спасибо» ответит, вопросы передаст менеджеру
        return {"order": "placed", "chat": "bot" if o["status"] == "closed" else "manager", "attention": False,
                "job": placed["id"],
                "why": f"макет уже в производстве (старый бот отправил в MES{' #' + mes_id if mes_id else ''} и печать)"}
    if o["status"] == "waiting_approval":
        return {"order": "layout_sent", "chat": "bot", "attention": False, "job": o["jobs"][-1]["id"],
                "why": "макет отправлен клиенту, ждём согласования — ответ разберёт новый бот"}
    if o["status"] == "waiting_integration" or (o["status"] == "needs_manager" and has_jobs):
        reason = o["node_message"].replace("{posting}", "").strip() or o["node_title"] or "заказ из старого бота у менеджера"
        if o["status"] == "waiting_integration":
            reason = "макет готов — проверьте и отправьте клиенту"
        return {"order": "layout_ready", "chat": "manager", "attention": True, "job": None,
                "why": "перенесено: " + reason.splitlines()[0][:200]}
    if o["status"] == "needs_manager":
        return {"order": "collecting", "chat": "manager", "attention": True, "job": None,
                "why": "перенесено: заказ у менеджера"}
    return {"order": "collecting", "chat": "bot" if o["chat_mode"] != "manual" else "manager", "attention": False,
            "job": None, "why": "сбор данных продолжит новый бот"}


def store_media(src: Path, mime: str, chat: Chat, att: Attachment) -> None:
    services.store_attachment_bytes(att, chat, src.read_bytes(), mime or "image/jpeg")


def save_preview(src: Path, job_id: int) -> str:
    folder = MEDIA_DIR / "previews"
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / f"old_{job_id}_{src.name}.jpg"
    dst.write_bytes(src.read_bytes())
    return str(dst.relative_to(MEDIA_DIR).as_posix())


def run(folder: Path, apply: bool) -> None:
    data = json.loads((folder / "export.json").read_text(encoding="utf-8"))
    mime = data.get("mime", {})
    media = folder / "media"
    with SessionLocal() as db:
        for o in data["orders"]:
            p = plan_for(o)
            order = db.query(Order).filter_by(posting_number=o["posting"]).first()
            chat = db.query(Chat).filter_by(ozon_chat_id=o["chat_ext"]).first() if o["chat_ext"] else None
            if order and MARK in (order.manager_notes or ""):
                print(f"= {o['posting']}: уже перенесён, пропуск")
                continue
            busy = chat and chat.order_id and order and chat.order_id != order.id and chat.order and chat.order.posting_number
            print(f"{'+' if apply else '~'} {o['posting']:<20} {o['status']:<19} → заказ «{p['order']}», чат {p['chat']}"
                  f"{' ⚠ внимание' if p['attention'] else ''} | фото {len(o['photos'])}, макетов {len(o['jobs'])}"
                  f"{'' if order else ' | заказа нет — создаём'}{'' if chat else ' | чата нет — создаём'}"
                  f"{' | ⚠ чат занят другим заказом' if busy else ''} | {p['why']}")
            if not apply:
                continue

            if not order:
                order = Order(posting_number=o["posting"], order_number=o["order_number"] or "", status="new")
                db.add(order)
            order.offer_id = order.offer_id or (o["offer_id"] or "")
            order.sku = order.sku or str(o["sku"] or "")
            order.product_name = order.product_name or (o["name"] or "")
            order.quantity = order.quantity or int(o["quantity"] or 1)
            order.ozon_status = order.ozon_status or o["ozon_status"]
            order.in_process_at = order.in_process_at or parse_dt(o["order_started_at"])
            if not order.price and o.get("price"):
                order.price = str(o["price"])
            db.flush()
            if not chat and o["chat_ext"]:
                chat = Chat(ozon_chat_id=o["chat_ext"], source="ozon", chat_type="BUYER_SELLER", mode="bot")
                db.add(chat)
                db.flush()
            if chat and not busy:
                chat.order = order
                db.flush()
            target_chat = chat if chat and chat.order_id == order.id else None

            # данные анкеты: фон — ответ клиента как есть; ответ про согласование — в layout_approval
            details = dict(order.details or {})
            bg = str(o["fields"].get("background") or "").strip()
            if bg and not details.get("background"):
                details["background"] = bg
            if p["order"] != "collecting" and not details.get("wishes"):
                details["wishes"] = "нет"  # макет уже делали — анкета больше не нужна
            order.details = details
            if order.layout_approval is None:
                order.layout_approval = approval_from(str(o["fields"].get("wishes") or ""))

            # фото клиента и превью — служебной заметкой в чате (как ручная загрузка)
            if target_chat:
                note = Message(chat_id=target_chat.id, author="system", send_status="local",
                               text=f"📦 Заказ перенесён из старого бота (там: {o['status']}). {p['why']}")
                db.add(note)
                db.flush()
                for mid in o["photos"]:
                    src = media / mid
                    if not src.exists():
                        continue
                    att = Attachment(message_id=note.id, order_id=order.id, mime=mime.get(mid) or "image/jpeg",
                                     filename=f"old_{mid[:8]}{EXT.get(mime.get(mid) or '', '.jpg')}", is_client_photo=True)
                    db.add(att)
                    db.flush()
                    store_media(src, mime.get(mid), target_chat, att)
                if o["photos"]:
                    order.photos_done = True

            # варианты макета: готовые задания воркера с превью и печатным файлом
            new_ids = {}
            for j in o["jobs"]:
                if db.query(ImageJob.id).filter_by(worker_id=j["worker_id"]).first():
                    continue
                src = media / (j["preview_media_id"] or "-")
                job = ImageJob(
                    order_id=order.id, worker_id=j["worker_id"], wire_id=j["id"], status="completed", kind="create",
                    prompt=(j["prompt"] or "")[:4000], model=j["model"] or "", prompt_mode=j["prompt_mode"] or "direct",
                    width_cm=float(j["width_cm"] or 30), height_cm=float(j["height_cm"] or 40),
                    skip_generation=bool(j["skip_generation"]), offer_label=order.offer_id or "",
                    order_label=order.posting_number or "", input_token=secrets.token_urlsafe(32),
                    input_attachment_ids=[], claimed_by=j["owner_id"] or "", print_file=j["print_file"] or "",
                    preview_path=save_preview(src, j["id"]) if src.exists() else "",
                    instruction="(макет из старого бота)", instruction_source="raw",
                    created_at=parse_dt(j["created_at"]) or utcnow(), completed_at=parse_dt(j["updated_at"]),
                )
                db.add(job)
                db.flush()
                new_ids[j["id"]] = job
                if j["placement_state"] == "completed":
                    results = json.loads(j["placement_results"] or "{}")
                    files = []
                    for f in json.loads(j["placement_files"] or "[]"):
                        r = results.get(str(f.get("serial"))) or {}
                        files.append({**f, "status": r.get("status") or "completed", "saved_path": r.get("saved_path", "")})
                    mes_id = next((h["external_order_id"] for h in j["webhooks"] if h.get("external_order_id")), "")
                    db.add(Placement(job_id=job.id, operation_id=j["placement_id"] or str(uuid.uuid4()),
                                     claim_token=str(uuid.uuid4()), layout_version=f"old-{j['id']}",
                                     worker_instance_id=j["owner_id"] or "", files=files, pending_serials=[],
                                     status="finished", mes_order_id=str(mes_id)))

            # статус заказа и чата
            chosen = new_ids.get(p["job"]) if p["job"] else None
            order.status = p["order"]
            if p["order"] == "placed" and chosen:
                order.approved_job_id = chosen.id
            if p["order"] == "layout_sent":
                last = chosen or (list(new_ids.values())[-1] if new_ids else None)
                if last:
                    last.layout_sent_at = utcnow()
                    last.approval_deadline = None  # срок старого бота не переносим: в печать без ответа не уходит
            if target_chat:
                target_chat.mode = p["chat"]
                target_chat.owner = "new"
                target_chat.needs_attention = p["attention"]
                target_chat.handoff_reason = p["why"] if p["attention"] else ""
                # старую переписку не разбираем задним числом — бот отвечает только на новые сообщения
                target_chat.processed_upto_id = max((m.id for m in target_chat.messages), default=0)
            order.manager_notes = (f"{MARK} статус в старом боте: {o['status']}; {p['why']}\n"
                                   + (order.manager_notes or "")).strip()
            db.commit()
    print("\nГотово." if apply else "\nЭто план. Для переноса запустите с --apply.")


if __name__ == "__main__":
    run(Path(sys.argv[1]), "--apply" in sys.argv[2:])
