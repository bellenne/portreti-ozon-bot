"""Макеты на одобрение: менеджер проверяет готовый макет и отправляет клиенту или на доработку."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .. import images, services
from ..db import get_db
from ..models import ImageJob, User
from ..security import current_user
from ..settings_store import get_settings
from ..web import flash, render

router = APIRouter()


@router.get("/review")
def review_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    cfg = get_settings(db)
    jobs = images.review_queue(db)
    return render(request, "review.html", jobs=jobs, cfg=cfg,
                  chat_of={j.id: (images.order_chat(j.order) or services.shared_chat(db, j.order)) for j in jobs},
                  summary={j.id: services.order_summary(j.order, cfg) for j in jobs},
                  corrections={j.id: images.corrections_used(j.order) for j in jobs})


def _job(db: Session, job_id: int) -> ImageJob:
    job = db.get(ImageJob, job_id)
    if not job:
        raise HTTPException(404, "Макет не найден")
    return job


@router.post("/review/{job_id}/send")
async def review_send(job_id: int, request: Request, user: User = Depends(current_user),
                      db: Session = Depends(get_db)):
    job = _job(db, job_id)
    form = await request.form()
    try:
        if job.layout_sent_at:
            raise images.ImageJobError(f"Макет #{job.id} уже отправлен клиенту")
        images.send_layout(db, get_settings(db), job, user, str(form.get("text", "")).strip() or None)
        flash(request, f"Макет #{job.id} ({job.order.title}) одобрен и отправлен клиенту на согласование")
    except images.ImageJobError as e:
        flash(request, f"{job.order.title}: {e}", "error")
    return RedirectResponse("/review", status_code=303)


@router.post("/review/{job_id}/rework")
async def review_rework(job_id: int, request: Request, user: User = Depends(current_user),
                        db: Session = Depends(get_db)):
    job = _job(db, job_id)
    form = await request.form()
    try:
        new = images.create_correction_job(db, job.order, get_settings(db), str(form.get("correction", "")), user,
                                           base_job_id=job.id, rewrite=form.get("rewrite") == "1")
        flash(request, f"{job.order.title}: макет #{job.id} отправлен на доработку (задание #{new.id})")
    except images.ImageJobError as e:
        flash(request, f"{job.order.title}: {e}", "error")
    return RedirectResponse("/review", status_code=303)
