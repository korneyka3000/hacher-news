"""Спул незалитых выпусков: страховка курированного (платного) контента.

Если запись в БД не удалась (например, Neon не проснулся), выпуск остаётся на
диске в `state/pending/<YYYY-MM-DD>.json` и дозаливается при следующем запуске.
Без этого контент терялся бы навсегда: в логе только заголовки, в seen.json — id.
"""

from __future__ import annotations

import json
from dataclasses import asdict, fields
from datetime import date
from pathlib import Path

from .logging_setup import get_logger
from .models import CuratedItem

log = get_logger(__name__)

_ITEM_FIELDS = {f.name for f in fields(CuratedItem)}


class DigestSpool:
    """Файловое хранилище выпусков, ожидающих заливки в БД."""

    def __init__(self, state_dir: Path) -> None:
        self.dir = state_dir / "pending"

    def _path(self, digest_date: date) -> Path:
        return self.dir / f"{digest_date.isoformat()}.json"

    def save(self, items: list[CuratedItem], digest_date: date) -> None:
        """Атомарно кладёт выпуск в спул (перезаписывая прежний за ту же дату)."""
        if not items:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self._path(digest_date)
        tmp = path.with_suffix(path.suffix + ".tmp")
        payload = [asdict(it) for it in items]
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)  # атомарная замена
        log.info("Выпуск за %s сохранён в спул (%d историй).", digest_date, len(items))

    def load_all(self) -> list[tuple[date, list[CuratedItem]]]:
        """Все зависшие выпуски, от старых к новым. Битые файлы пропускает."""
        if not self.dir.exists():
            return []
        out: list[tuple[date, list[CuratedItem]]] = []
        for path in sorted(self.dir.glob("*.json")):
            try:
                digest_date = date.fromisoformat(path.stem)
                raw = json.loads(path.read_text(encoding="utf-8"))
                items = [
                    CuratedItem(**{k: v for k, v in d.items() if k in _ITEM_FIELDS}) for d in raw
                ]
            except (ValueError, OSError, TypeError) as exc:
                log.warning("Пропускаю битый файл спула %s (%s).", path, exc)
                continue
            if items:
                out.append((digest_date, items))
        return out

    def discard(self, digest_date: date) -> None:
        """Удаляет файл спула после успешной заливки."""
        self._path(digest_date).unlink(missing_ok=True)
