import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import worker as worker_mod
from .config import ADMIN_PASSWORD, ADMIN_USERNAME, SECRET_KEY, WORKER_ENABLED
from .db import Base, SessionLocal, engine
from .models import User
from .routes import admin, auth, chats, dashboard, folio, orders, review, settings, users, webhook
from .security import LoginRequired, hash_password
from .settings_store import get_settings
from .web import render, set_timezone

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("portreti")


def _add_missing_columns() -> None:
    """Добавляет новые колонки в существующие таблицы (простая миграция для SQLite)."""
    from sqlalchemy import JSON, Boolean, DateTime, Integer, inspect, text

    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                ddl_type = col.type.compile(dialect=engine.dialect)
                if isinstance(col.type, DateTime) or col.nullable:
                    default = "NULL"
                elif isinstance(col.type, (Integer, Boolean)):
                    default = "0"
                elif isinstance(col.type, JSON):
                    default = "'{}'"
                else:
                    default = "''"
                conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {ddl_type} DEFAULT {default}'))
                log.info("Миграция: %s.%s", table.name, col.name)
        if insp.has_table("placements"):  # размещения до появления order_id — заказ их макета
            conn.execute(text("UPDATE placements SET order_id = (SELECT order_id FROM image_jobs "
                              "WHERE image_jobs.id = placements.job_id) WHERE order_id IS NULL"))


def init_db() -> None:
    Base.metadata.create_all(engine)
    _add_missing_columns()
    with SessionLocal() as db:
        if not db.query(User).first():
            db.add(User(username=ADMIN_USERNAME, full_name="Администратор", role="admin",
                        password_hash=hash_password(ADMIN_PASSWORD)))
            db.commit()
            log.warning("Создан администратор «%s». Смените пароль после входа!", ADMIN_USERNAME)
        set_timezone(get_settings(db)["general"].get("timezone", "Europe/Moscow"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if WORKER_ENABLED:
        worker_mod.worker = worker_mod.Worker()
        worker_mod.worker.start()
    yield
    if worker_mod.worker:
        worker_mod.worker.stop_event.set()
        worker_mod.worker.wake()


app = FastAPI(title="Портреты — бот для чатов Ozon", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, session_cookie="portreti_session",
                   max_age=14 * 24 * 3600, same_site="lax")
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

for r in (auth.router, dashboard.router, chats.router, orders.router, review.router, admin.router, users.router,
          settings.router,
          webhook.router, folio.router):
    app.include_router(r)


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, exc: LoginRequired):
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    if request.url.path.startswith(("/api/", "/ozon/")) or request.headers.get("x-requested-with") == "fetch":
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": False, "error": exc.detail}, status_code=exc.status_code)
    resp = render(request, "error.html", code=exc.status_code, detail=exc.detail)
    resp.status_code = exc.status_code
    return resp


@app.get("/health", response_class=HTMLResponse)
def health():
    return "ok"
