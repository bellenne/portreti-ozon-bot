"""Серверная сторона контракта Folio ↔ FolioImageWorker (API v1) — для воркера изображений."""
import hmac
import logging
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .. import images
from ..db import SessionLocal
from ..models import utcnow
from ..settings_store import get_settings

router = APIRouter(prefix="/folio/image-worker")
log = logging.getLogger(__name__)

MAX_PREVIEW = 10 * 1024 * 1024


def _detail(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


def _auth(request: Request, cfg: dict) -> tuple[str | None, JSONResponse | None]:
    """Проверяет Bearer-ключ и UUID-заголовки. Возвращает (installation_id, ошибка)."""
    im = cfg["images"]
    key = im.get("worker_api_key") or ""
    header = request.headers.get("authorization", "")
    token = header[7:] if header.lower().startswith("bearer ") else ""
    if not im.get("enabled") or not key or not hmac.compare_digest(token.encode(), key.encode()):
        return None, _detail(401, "image_worker_unauthorized")
    try:
        worker = str(uuid.UUID(request.headers.get("x-folio-worker-id", "")))
        uuid.UUID(request.headers.get("x-folio-session-id", ""))
    except ValueError:
        return None, _detail(422, "image_worker_headers_invalid")
    return worker, None


@router.get("/next")
def next_job(request: Request):
    with SessionLocal() as db:
        cfg = get_settings(db)
        worker, err = _auth(request, cfg)
        if err:
            return err
        h = request.headers
        images.WORKER_SEEN.update(at=utcnow(), worker_id=worker, provider=h.get("x-folio-image-provider", ""),
                                  models=h.get("x-folio-image-models", ""),
                                  planner=h.get("x-folio-prompt-planner", ""))
        action = images.next_action(db, cfg, worker, planner=h.get("x-folio-prompt-planner") == "1")
    if action is None:
        return Response(status_code=204)
    return action


@router.get("/input/{token}/{index}")
def input_image(token: str, index: int):
    with SessionLocal() as db:
        path = images.input_photo(db, token, index)
    if not path:
        return _detail(404, "image_worker_input_unknown")
    return FileResponse(path)


MAX_PROOF = 15 * 1024 * 1024


@router.post("/jobs/{job_id}/placement-proof")
async def placement_proof(job_id: int, request: Request):
    with SessionLocal() as db:
        cfg = get_settings(db)
    worker, err = _auth(request, cfg)
    if err:
        return err
    form = await request.form()
    shot = form.get("screenshot")
    content = await shot.read(MAX_PROOF + 1) if shot is not None and hasattr(shot, "read") else None
    try:
        with SessionLocal() as db:
            proof = images.handle_placement_proof(db, job_id, worker, {k: form.get(k) for k in (
                "operation_id", "serial", "taken_at", "error")}, content or None)
            return {"ok": True, "proof_id": proof.id}
    except images.WorkerReportError as e:
        log.info("placement proof rejected: job=%s %s", job_id, e.detail)
        return _detail(e.status, e.detail)


@router.post("/jobs/{job_id}")
async def job_report(job_id: int, request: Request):
    with SessionLocal() as db:
        cfg = get_settings(db)
    worker, err = _auth(request, cfg)
    if err:
        return err
    ctype = request.headers.get("content-type", "")
    try:
        if ctype.startswith("application/json"):
            payload = await request.json()
            if isinstance(payload, list):
                payload = payload[0] if payload else {}
            if not isinstance(payload, dict) or payload.get("action") != "place_print_files":
                return _detail(422, "image_worker_payload_invalid")
            with SessionLocal() as db:
                state = images.handle_placement_report(db, job_id, worker, payload)
            return {"ok": True, "placement_state": state}
        form = await request.form()
        preview = form.get("preview")
        preview_bytes = None
        if preview is not None and hasattr(preview, "read"):
            preview_bytes = await preview.read(MAX_PREVIEW + 1)
        with SessionLocal() as db:
            images.handle_status(db, cfg, job_id, worker, str(form.get("worker_id", "")),
                                 str(form.get("status", "")), str(form.get("print_file", "")),
                                 str(form.get("error", "")), preview_bytes)
        return {"ok": True}
    except images.WorkerReportError as e:
        log.info("worker report rejected: job=%s %s", job_id, e.detail)
        return _detail(e.status, e.detail)
