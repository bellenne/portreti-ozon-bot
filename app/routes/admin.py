"""Админские инструменты: повторная отправка файла заказа в печать."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .. import images
from ..db import get_db
from ..models import Order, Placement, User
from ..security import require_admin
from ..web import flash, render

router = APIRouter()

PLACEMENT_STATUSES = {"mes": "создаётся заказ в MES", "mes_failed": "ошибка MES", "pending": "воркер копирует файл",
                      "finished": "в папке печати", "failed": "ошибка размещения", "withdrawn": "снят с печати"}


def find_orders(db: Session, number: str) -> list[Order]:
    number = number.strip()
    if not number:
        return []
    exact = db.query(Order).filter((Order.posting_number == number) | (Order.order_number == number)).all()
    return exact or db.query(Order).filter(Order.posting_number.like(f"{number}-%")).limit(20).all()


@router.get("/admin/reprint")
def reprint_page(request: Request, q: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db)):
    orders = find_orders(db, q)
    return render(request, "admin_reprint.html", q=q, orders=orders, statuses=PLACEMENT_STATUSES,
                  seen=images.WORKER_SEEN)


@router.post("/admin/reprint/{placement_id}")
def reprint(placement_id: int, request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    p = db.get(Placement, placement_id)
    if not p:
        raise HTTPException(404)
    order = p.target_order
    try:
        images.reprint_placement(db, p, user)
        flash(request, f"{order.title}: файлы поставлены воркеру на повторное размещение — "
                       + ", ".join(f["filename"] for f in p.files))
    except images.ImageJobError as e:
        flash(request, f"{order.title}: {e}", "error")
    return RedirectResponse(f"/admin/reprint?q={order.posting_number or ''}", status_code=303)
