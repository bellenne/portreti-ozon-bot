"""Привязка чатов к отправлениям по данным старого бота (bellenne-one / folio).

Вход — JSON {"chats": {ozon_chat_id: [posting, ...]}, "items": {posting: {...}}}, выгруженный из старой БД.
Портретное отправление → заказ (создаётся, если его нет: старые доставленные/отменённые — сразу закрытыми)
и чат привязывается к нему. Отправление другого товара → чат помечается «прочие».
По умолчанию только план; --apply записывает. Повторный запуск безопасен.
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import services  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import Chat, Order  # noqa: E402
from app.ozon import parse_dt  # noqa: E402
from app.settings_store import get_settings  # noqa: E402
from app.worker import norm_article, product_filter  # noqa: E402

DONE = {"delivered": "done", "delivering": "done", "driver_pickup": "done", "sent_by_seller": "done",
        "cancelled": "cancelled", "not_accepted": "cancelled"}


def run(path: Path, apply: bool) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    stats = Counter()
    with SessionLocal() as db:
        cfg = get_settings(db)
        flt, skus = product_filter(cfg), services.portrait_skus(db, cfg)
        for ext, postings in data["chats"].items():
            chat = db.query(Chat).filter_by(ozon_chat_id=ext).first()
            if not chat:
                stats["чата нет в новом боте"] += 1
                continue
            if chat.order and chat.order.posting_number:
                stats["уже привязан"] += 1
                continue
            posting = postings[-1]
            it = data["items"].get(posting) or {}
            portrait = (norm_article(it.get("offer_id")) in flt or str(it.get("sku") or "") in skus
                        or str(it.get("offer_id") or "").startswith("ПРТ"))
            if not portrait:
                stats["другой товар → «Прочие»"] += 1
                if apply:
                    chat.product_kind = "other"
                continue
            order = db.query(Order).filter_by(posting_number=posting).first()
            stats["портрет: привязываем" + ("" if order else " (заказ создаём)")] += 1
            if not apply:
                continue
            if not order:
                status = DONE.get(it.get("external_status") or "", "new")
                order = Order(posting_number=posting, order_number=it.get("order_number") or "",
                              offer_id=it.get("offer_id") or "", sku=str(it.get("sku") or ""),
                              product_name=it.get("name") or "", quantity=int(it.get("quantity") or 1),
                              price=str(it.get("price") or ""), ozon_status=it.get("external_status") or "",
                              in_process_at=parse_dt(it.get("order_started_at")), status=status)
                db.add(order)
                db.flush()
            services.link_chat_to_posting(db, chat, posting)
            chat.product_kind = "portrait"
            # старую переписку бот не разбирает задним числом
            chat.processed_upto_id = max((m.id for m in chat.messages), default=0)
            services.add_note(db, chat, f"🔗 Чат привязан к отправлению {posting} (по данным старого бота)")
            db.commit()
        if apply:
            db.commit()
    for k, v in stats.items():
        print(f"{k}: {v}")
    print("Готово." if apply else "Это план. Для записи запустите с --apply.")


if __name__ == "__main__":
    run(Path(sys.argv[1]), "--apply" in sys.argv[2:])
