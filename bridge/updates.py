"""Chat updates are separate deliveries, independent of the catch-up cursor."""

from __future__ import annotations

import hashlib


def change_id(original: int | str, *, text: str = "", revision=0, deleted=False) -> str:
    # An edit can share both its source ID and its timestamp with another edit.
    if deleted:
        return f"delete:{original}"
    digest = hashlib.sha256(f"{revision}:{text}".encode()).hexdigest()[:24]
    return f"edit:{original}:{digest}"


def is_change(key: int | str) -> bool:
    return isinstance(key, str) and key.startswith(("edit:", "delete:"))


def reply_text(text: str, preview: str = "", *, name: str = "", number=0) -> str:
    preview = " ".join(preview.split())
    if len(preview) > 72:
        preview = preview[:72].rstrip() + "…"
    if not preview:
        preview = f"сообщение #{number}" if number else "сообщение"
    who = " ".join(name.split())[:40]
    return f"[В ответ {who}: {preview}]\n{text}" if who else f"[В ответ на: {preview}]\n{text}"
