"""Пожелания клиента → инструкция для нейросети, которая делает макет.

Клиент пишет «фон как на фото, пожеланий нет» — нейросети нужна однозначная команда «ничего не менять,
только подогнать под размер», иначе она начинает «улучшать». Простые случаи решаются кодом,
остальное переписывает текстовая модель (Qwen) по инструкции из prompts/wishes.txt.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from .llm import LLMClient, LLMError

log = logging.getLogger(__name__)

NO_CHANGE = "Ничего не менять. Только адаптировать фотографию под размеры картины без растягивания и сжатия."
REWRITE_PROMPT = (Path(__file__).parent / "prompts" / "wishes.txt").read_text(encoding="utf-8").strip()

_AS_IS = re.compile(r"^\W*(как\s+на\s+(фото|оригинал\w*|исходн\w*)|как\s+есть|оригинал\w*|исходн\w*|без\s+изменени\w*|"
                    r"ничего\s+не\s+(менять|меняйте|изменять)|оставить|оставьте|не\s+менять|прежн\w*|как\s+было)\W*$", re.I)
_NONE = re.compile(r"^\W*(нет|не\s+нужно|не\s+надо|без\s+пожелани\w*|пожеланий\s+нет|ничего|-|—|всё\s+устраивает|"
                   r"все\s+устраивает)\W*$", re.I)


def _value(line: str) -> str:
    return line.split(":", 1)[1].strip() if ":" in line else line.strip()


def is_no_change(text: str) -> bool:
    """Все пожелания — «как на фото» / «нет» / пусто."""
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return all(_AS_IS.match(_value(l)) or _NONE.match(_value(l)) or not _value(l) for l in lines)


def quick(text: str) -> str:
    """Быстрый вариант без модели: «ничего не менять» распознаётся сразу, остальное — как есть."""
    return NO_CHANGE if is_no_change(text) else (text or "").strip()


def to_instruction(cfg: dict, text: str, kind: str = "create", timeout: float = 90) -> tuple[str, str]:
    """Возвращает (инструкция, как получена: rule | llm | raw)."""
    text = (text or "").strip()
    if kind == "create" and is_no_change(text):
        return NO_CHANGE, "rule"
    if not text:
        return "", "raw"
    im = cfg.get("images", {})
    if not im.get("rewrite_wishes", True):
        return text, "raw"
    llm_cfg = dict(cfg["llm"])
    llm_cfg["timeout"] = min(float(llm_cfg.get("timeout", 120)), timeout)
    llm_cfg["max_tokens"] = 300
    llm_cfg["temperature"] = 0.2
    what = "Правки клиента к готовому макету" if kind == "correction" else "Пожелания клиента"
    try:
        out = LLMClient(llm_cfg).chat([
            {"role": "system", "content": im.get("wishes_prompt") or REWRITE_PROMPT},
            {"role": "user", "content": f"{what}:\n{text}"},
        ], json_mode=False)
    except LLMError as e:
        log.warning("Не удалось переписать пожелания: %s", e)
        return text, "raw"
    out = out.strip().strip("«»\"' \n")
    if not out or len(out) > 1200:
        return text, "raw"
    return out, "llm"
