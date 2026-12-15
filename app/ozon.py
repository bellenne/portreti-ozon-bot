"""Минимальный клиент Ozon Seller API: чаты и отправления FBS/rFBS.

Документация: https://docs.ozon.ru/api/seller/ (раздел «Чаты» и «Обработка заказов FBS и rFBS»).
"""
from __future__ import annotations

import base64
import logging
import re
from datetime import datetime, timezone

import httpx

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s)\]\"'<>]+")
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")


class OzonError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def parse_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def split_message_data(data) -> tuple[str, list[str]]:
    """Разбирает поле data сообщения Ozon на текст и ссылки на файлы."""
    if isinstance(data, str):
        data = [data]
    texts, files = [], []
    for item in data or []:
        if not isinstance(item, str):
            continue
        found = MD_IMAGE_RE.findall(item)
        rest = MD_IMAGE_RE.sub("", item)
        for url in URL_RE.findall(rest):
            if "/chat/file/" in url or re.search(r"\.(jpe?g|png|webp|gif|heic|pdf)(\?|$)", url, re.I):
                found.append(url)
                rest = rest.replace(url, "")
        files.extend(found)
        if rest.strip():
            texts.append(rest.strip())
    return "\n".join(texts), files


_MOD_OK = {"SUCCESS", "SUCCEEDED", "OK", "PASSED", "APPROVED", "ACCEPTED", "MODERATED", "ALLOWED", "DONE"}
_MOD_NONE = {"", "NONE", "UNSPECIFIED", "UNKNOWN", "NULL"}


def moderation_status(raw) -> str:
    """Нормализует moderate_image_status сообщения чата: "" | pending | ok | blocked.

    Пока Ozon проверяет изображение, покупатель и продавец видят заглушку «Скрыли изображение
    на время проверки», а файл недоступен или отдаётся размытым.
    """
    s = str(raw or "").strip().upper()
    if s in _MOD_NONE:
        return ""
    if s in _MOD_OK:
        return "ok"
    if any(x in s for x in ("FAIL", "REJECT", "DECLIN", "BLOCK", "BAN", "DENI", "FORBID")):
        return "blocked"
    return "pending"  # MODERATION, ON_MODERATION, IN_PROGRESS, PENDING, … — ждём


class OzonDryRun(OzonError):
    """Попытка изменить что-то в Ozon в тестовом режиме."""


class OzonClient:
    def __init__(self, client_id: str, api_key: str, base_url: str = "https://api-seller.ozon.ru",
                 timeout: float = 30, read_only: bool = False):
        if not client_id or not api_key:
            raise OzonError("Не заданы Client-Id и Api-Key Ozon")
        self.base_url = base_url.rstrip("/")
        self.headers = {"Client-Id": str(client_id).strip(), "Api-Key": api_key.strip(),
                        "Content-Type": "application/json"}
        self.timeout = timeout
        self.read_only = read_only

    def _write(self, what: str) -> None:
        if self.read_only:
            raise OzonDryRun(f"Тестовый режим: {what} в Ozon не выполняется")

    # --- низкий уровень ---
    def _post(self, path: str, payload: dict) -> dict:
        try:
            r = httpx.post(self.base_url + path, json=payload, headers=self.headers, timeout=self.timeout)
        except httpx.HTTPError as e:
            raise OzonError(f"Сетевая ошибка {path}: {e}") from e
        if r.status_code >= 400:
            raise OzonError(f"Ozon {path} → {r.status_code}: {r.text[:500]}", r.status_code)
        try:
            return r.json()
        except ValueError:
            return {}

    def download(self, url: str) -> tuple[bytes, str]:
        headers = {k: v for k, v in self.headers.items() if k != "Content-Type"}
        # Заголовки авторизации отправляем только на домены Ozon / адрес API
        host = httpx.URL(url).host
        if not (host.endswith("ozon.ru") or host == httpx.URL(self.base_url).host):
            headers = {}
        r = httpx.get(url, headers=headers, timeout=60, follow_redirects=True)
        if r.status_code >= 400:
            raise OzonError(f"Скачивание {url} → {r.status_code}", r.status_code)
        return r.content, r.headers.get("content-type", "").split(";")[0]

    # --- чаты ---
    def chat_list(self, unread_only: bool = False, limit: int = 100, cursor: str | None = None) -> dict:
        """Возвращает {"chats": [...нормализовано...], "cursor": str|None, "has_next": bool}."""
        payload = {"filter": {"chat_status": "All", "unread_only": unread_only}, "limit": limit}
        if cursor:
            payload["cursor"] = cursor
        try:
            data = self._post("/v3/chat/list", payload)
        except OzonError as e:
            if e.status != 404:
                raise
            payload.pop("cursor", None)
            data = self._post("/v2/chat/list", {**payload, "offset": 0})
        chats = []
        for item in data.get("chats", []):
            chat = item.get("chat", item)
            chats.append({
                "chat_id": str(chat.get("chat_id") or chat.get("id") or ""),
                "chat_type": chat.get("chat_type", ""),
                "chat_status": chat.get("chat_status", ""),
                "created_at": parse_dt(chat.get("created_at")),
                "unread_count": int(item.get("unread_count") or 0),
                "last_message_id": str(item.get("last_message_id") or ""),
            })
        return {"chats": [c for c in chats if c["chat_id"]], "cursor": data.get("cursor"),
                "has_next": bool(data.get("has_next"))}

    def chat_history(self, chat_id: str, from_message_id: str | None = None, limit: int = 50,
                     direction: str = "Backward") -> dict:
        payload: dict = {"chat_id": chat_id, "direction": direction, "limit": limit}
        if from_message_id:
            payload["from_message_id"] = int(from_message_id) if str(from_message_id).isdigit() else from_message_id
        data = self._post("/v3/chat/history", payload)
        msgs = []
        for m in data.get("messages", []):
            text, files = split_message_data(m.get("data"))
            user = m.get("user") or {}
            msgs.append({
                "message_id": str(m.get("message_id")),
                "user_type": str(user.get("type", "")),
                "user_id": str(user.get("id", "")),
                "created_at": parse_dt(m.get("created_at")),
                "text": text,
                "files": files,
                "context": m.get("context") or {},
                "moderation": moderation_status(m.get("moderate_image_status")),
                "raw": m,
            })
        return {"messages": msgs, "has_next": bool(data.get("has_next"))}

    def send_message(self, chat_id: str, text: str) -> dict:
        self._write("отправка сообщения")
        return self._post("/v1/chat/send/message", {"chat_id": chat_id, "text": text})

    def send_file(self, chat_id: str, name: str, content: bytes) -> dict:
        self._write("отправка файла")
        return self._post("/v1/chat/send/file", {
            "chat_id": chat_id, "name": name, "base64_content": base64.b64encode(content).decode()})

    def mark_read(self, chat_id: str, from_message_id: str) -> None:
        self._write("отметка о прочтении")
        payload = {"chat_id": chat_id}
        if from_message_id:
            payload["from_message_id"] = int(from_message_id) if from_message_id.isdigit() else from_message_id
        self._post("/v2/chat/read", payload)

    def cancel_reasons(self, posting_number: str) -> list[dict]:
        """Причины, по которым продавец может отменить это FBS-отправление: [{id, title}]."""
        data = self._post("/v1/posting/fbs/cancel-reason", {"related_posting_numbers": [posting_number]})
        for item in data.get("result") or data.get("Result") or []:  # Ozon отвечает ключом «Result»
            if str(item.get("posting_number")) == posting_number:
                return [{"id": int(r["id"]), "title": r.get("title") or str(r["id"])}
                        for r in item.get("reasons") or [] if r.get("id") is not None]
        return []

    def cancel_posting(self, posting_number: str, reason_id: int, message: str = "") -> None:
        """Отмена FBS-отправления продавцом (POST /v2/posting/fbs/cancel)."""
        self._write("отмена заказа")
        payload = {"posting_number": posting_number, "cancel_reason_id": int(reason_id)}
        if message:
            payload["cancel_reason_message"] = message[:500]
        data = self._post("/v2/posting/fbs/cancel", payload)
        if data.get("result") is False:
            raise OzonError("Ozon не подтвердил отмену")

    def start_chat(self, posting_number: str, allow_in_dry_run: bool = False) -> str:
        """Чат с покупателем по отправлению: существующий или новый (Ozon возвращает chat_id)."""
        if not allow_in_dry_run:
            self._write("создание чата")
        data = self._post("/v1/chat/start", {"posting_number": posting_number})
        return str((data.get("result") or {}).get("chat_id") or data.get("chat_id") or "")

    # --- отправления ---
    def get_posting(self, posting_number: str) -> dict:
        """Текущее состояние отправления: статус, товары (sku, quantity), требования."""
        res = self._post("/v3/posting/fbs/get", {"posting_number": posting_number, "with": {}})
        return res.get("result", res)

    def ship_posting(self, posting_number: str, packages: list[list[dict]]) -> list[str]:
        """«Собрать» -> статус «Ожидает отгрузки».

        packages: коробки, в каждой [{"product_id": <SKU Ozon>, "quantity": n}]. Несколько коробок —
        Ozon делит отправление на несколько (у каждого своя этикетка). Возвращает номера отправлений.
        """
        self._write("сборка заказа")
        res = self._post("/v4/posting/fbs/ship", {
            "posting_number": posting_number,
            "packages": [{"products": products} for products in packages],
            "with": {"additional_data": False},
        })
        return [str(x) for x in res.get("result", [])]

    def fbs_postings(self, since: datetime, to: datetime, limit: int = 100, cursor: str = "") -> dict:
        """Отправления FBS/rFBS за период. Возвращает {"postings", "cursor", "has_next"}.

        Ozon снял /v3/posting/fbs/list (пагинация offset) — используем /v4 (пагинация cursor),
        а v3 оставляем запасным вариантом для аккаунтов, где v4 ещё нет.
        """
        fmt = "%Y-%m-%dT%H:%M:%S.000Z"
        flt = {"since": since.strftime(fmt), "to": to.strftime(fmt)}
        try:
            data = self._post("/v4/posting/fbs/list", {
                "filter": flt, "limit": limit, "cursor": cursor or "", "sort_dir": "DESC",
                "with": {"analytics_data": False, "financial_data": False},
            })
        except OzonError as e:
            if e.status != 404:
                raise
            offset = int(cursor) if str(cursor).isdigit() else 0
            data = self._post("/v3/posting/fbs/list", {
                "dir": "DESC", "filter": flt, "limit": limit, "offset": offset,
                "with": {"analytics_data": False, "financial_data": False},
            })
            result = data.get("result") or {}
            postings = result.get("postings", [])
            return {"postings": postings, "cursor": str(offset + len(postings)),
                    "has_next": bool(result.get("has_next"))}
        result = data.get("result") if isinstance(data.get("result"), dict) else data
        postings = result.get("postings") or []
        next_cursor = str(result.get("cursor") or data.get("cursor") or "")
        has_next = result.get("has_next", data.get("has_next"))
        if has_next is None:
            has_next = bool(next_cursor) and len(postings) >= limit
        return {"postings": postings, "cursor": next_cursor, "has_next": bool(has_next) and bool(next_cursor)}
