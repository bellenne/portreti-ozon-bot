"""Приём push-уведомлений Ozon (необязательно: по умолчанию работает опрос API)."""
import logging
import threading

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import worker
from ..db import SessionLocal
from ..models import utcnow
from ..settings_store import get_settings

router = APIRouter()
log = logging.getLogger(__name__)


def _err(code: str, message: str, status: int):
    return JSONResponse({"error": {"code": code, "message": message, "details": None}}, status_code=status)


@router.post("/ozon/push/{token}")
async def ozon_push(token: str, request: Request):
    with SessionLocal() as db:
        cfg = get_settings(db)
    oz = cfg["ozon"]
    if not oz.get("webhook_enabled") or not oz.get("webhook_token") or token != oz["webhook_token"]:
        return _err("ERROR_UNKNOWN", "forbidden", 403)
    try:
        data = await request.json()
    except ValueError:
        return _err("ERROR_PARAMETER_VALUE_MISSED", "invalid json", 400)
    mtype = data.get("message_type", "")
    if mtype == "TYPE_PING":
        return {"version": "1.0", "name": "portreti-bot", "time": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")}
    if mtype in ("TYPE_NEW_MESSAGE", "TYPE_UPDATE_MESSAGE", "TYPE_MESSAGE_READ") and data.get("chat_id"):
        chat_id = str(data["chat_id"])

        def run():
            try:
                worker.sync_single_chat(chat_id)
                if worker.worker:
                    worker.worker.wake()
            except Exception as e:  # noqa: BLE001
                log.warning("push sync failed: %s", e)
        threading.Thread(target=run, daemon=True).start()
    elif mtype.startswith("TYPE_NEW_POSTING") or mtype.startswith("TYPE_POSTING"):
        if worker.worker:
            worker.worker._next_orders = 0.0
            worker.worker.wake()
    return {"result": True}
