from fastapi import APIRouter, Depends, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import services
from ..db import get_db
from ..images import WORKER_SEEN
from ..models import Chat, ImageJob, Order, User
from ..security import current_user, verify_password
from ..settings_store import get_settings
from ..web import render
from ..worker import STATUS

router = APIRouter()


@router.get("/")
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    cfg = get_settings(db)
    by_status = dict(db.query(Order.status, func.count(Order.id))
                     .filter(Order.is_test.is_(False)).group_by(Order.status).all())
    attention = (db.query(Chat).filter(Chat.needs_attention.is_(True))
                 .order_by(Chat.last_message_at.desc().nullslast()).limit(15).all())
    stats = {
        "chats": db.query(Chat).filter(Chat.source == "ozon").count(),
        "bot_chats": db.query(Chat).filter(Chat.mode == "bot", Chat.source == "ozon").count(),
        "attention": db.query(Chat).filter(Chat.needs_attention.is_(True)).count(),
    }
    default_pw = user.is_admin and verify_password("admin", user.password_hash)
    return render(request, "dashboard.html", by_status=by_status, attention=attention, stats=stats,
                  worker=STATUS, cfg=cfg, ozon_ok=services.ozon_configured(cfg), default_pw=default_pw,
                  image_worker=WORKER_SEEN,
                  image_queue=db.query(ImageJob).filter(ImageJob.status.in_(["pending", "claimed"])).count())
