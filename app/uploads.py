"""Фото, которые менеджер добавляет в заказ сам: файлом или по ссылке (Ozon, Google Диск, Яндекс Диск, прямая ссылка).

Нужны, когда Ozon не отдаёт фото клиента через API или клиент прислал ссылку на облако.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import parse_qs, quote, urljoin, urlparse

import httpx
from sqlalchemy.orm import Session

from . import services
from .models import Attachment, Message, Order, User

MAX_BYTES = 25 * 1024 * 1024
MAX_FILES = 10
_GDRIVE_FILE = re.compile(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:[^#]*&)?id=)([\w-]{10,})")
_GDRIVE_FOLDER = re.compile(r"drive\.google\.com/drive/(?:u/\d+/)?folders/")
_YADISK = re.compile(r"^(?:disk\.yandex\.\w+|yadi\.sk)$")


class UploadError(Exception):
    pass


def _check_host(url: str) -> None:
    """Не даём скачивать с внутренних адресов (localhost, локальная сеть, метаданные облака)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise UploadError("Нужна ссылка http(s) без логина и пароля")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
    except socket.gaierror as e:
        raise UploadError(f"Адрес {p.hostname} не найден") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise UploadError("Ссылка ведёт во внутреннюю сеть — так скачивать нельзя")


def normalize_url(url: str) -> str:
    """Ссылку «поделиться» превращает в прямую ссылку на файл."""
    url = url.strip()
    if _GDRIVE_FOLDER.search(url):
        raise UploadError("Это папка Google Диска. Откройте фото в папке и скопируйте ссылку на сам файл "
                          "(или скачайте фото и загрузите файлом).")
    m = _GDRIVE_FILE.search(url)
    if m:
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    host = (urlparse(url).hostname or "").lower()
    if _YADISK.match(host):
        api = "https://cloud-api.yandex.net/v1/disk/public/resources/download?public_key=" + quote(url, safe="")
        try:
            r = httpx.get(api, timeout=20)
            href = r.json().get("href") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError) as e:
            raise UploadError(f"Яндекс Диск не ответил: {e}") from e
        if not href:
            raise UploadError("Яндекс Диск не отдал файл: ссылка должна быть публичной и вести на один файл")
        return href
    return url


def _download(url: str) -> tuple[bytes, str]:
    for _ in range(6):  # редиректы проверяем по одному: каждый адрес должен быть внешним
        _check_host(url)
        with httpx.stream("GET", url, timeout=40, follow_redirects=False,
                          headers={"User-Agent": "Mozilla/5.0 portreti-bot"}) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers.get("location", ""))
                continue
            if r.status_code >= 400:
                raise UploadError(f"Сервер ответил {r.status_code}")
            chunks, size = [], 0
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise UploadError("Файл больше 25 МБ")
                chunks.append(chunk)
            return b"".join(chunks), r.headers.get("content-type", "").split(";")[0]
    raise UploadError("Слишком много переадресаций")


def fetch_url(cfg: dict, url: str) -> tuple[bytes, str, str]:
    """Скачивает изображение по ссылке. Возвращает (данные, mime, имя файла)."""
    host = (urlparse(url.strip()).hostname or "").lower()
    if host.endswith("ozon.ru") and services.ozon_configured(cfg):
        # файл из чата Ozon — нужна авторизация продавца
        try:
            content, mime = services.ozon_client(cfg).download(url.strip())
        except Exception as e:  # noqa: BLE001
            raise UploadError(f"Ozon не отдал файл: {e}") from e
    else:
        content, mime = _download(normalize_url(url))
    if not services.looks_like_image(content, mime):
        hint = " (похоже на веб-страницу — нужна ссылка на сам файл)" if content[:200].lstrip()[:1] == b"<" else ""
        raise UploadError(f"По ссылке не изображение{hint}")
    name = urlparse(url).path.rsplit("/", 1)[-1] or "photo"
    q = parse_qs(urlparse(url).query)
    if "id" in q:
        name = q["id"][0]
    return content, mime, name[:80]


def _mime(content: bytes, mime: str) -> str:
    """Тип по содержимому: облака часто отдают application/octet-stream."""
    head = content[:16]
    if head.startswith(bytes([0xFF, 0xD8, 0xFF])):
        return "image/jpeg"
    if head.startswith(bytes([0x89]) + b"PNG"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":
        return "image/heic"
    return mime if (mime or "").startswith("image/") else "image/jpeg"


def add_photos(db: Session, order: Order, items: list[tuple[str, bytes, str]], user: User, source: str) -> int:
    """Добавляет фото в заказ как фото клиента. items — (имя, данные, mime)."""
    from .images import order_chat

    chat = order_chat(order) or services.shared_chat(db, order)
    if not chat:
        raise UploadError("У заказа нет чата — сначала привяжите чат к заказу")
    for_order = f" для заказа {order.posting_number}" if chat.order_id != order.id else ""
    good = [(n, c, _mime(c, m)) for n, c, m in items if services.looks_like_image(c, m)]
    if not good:
        raise UploadError("Нет изображений (JPG, PNG, WEBP, HEIC)")
    note = Message(chat_id=chat.id, author="system", send_status="local", user_id=user.id,
                   text=f"📎 {user.display_name} добавил фото клиента{for_order} ({source}): {len(good)} шт.")
    db.add(note)
    db.flush()
    for name, content, mime in good:
        att = Attachment(message_id=note.id, order_id=order.id, filename=name or "", mime=mime,
                         is_client_photo=True, origin="manager")
        db.add(att)
        db.flush()
        services.store_attachment_bytes(att, chat, content, mime or "image/jpeg")
    db.commit()
    return len(good)
