"""Журнал уже скачанных фотографий.

Файл ``data/downloaded.json`` — обычный отсортированный список id вида
``"<owner_id>_<id>"``. Формат совместим со старым ``downloaded.json``,
поэтому существующая история не теряется.

Запись атомарная (временный файл + ``os.replace``), иначе при падении
посреди записи журнал можно потерять целиком.

Рядом с журналом может лежать пустой файл-метка ``*.incomplete``: он значит,
что прошлый обход оставил пропуски и останавливаться на известном фото нельзя.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


class StateError(RuntimeError):
    """Журнал нельзя безопасно прочитать: продолжать — значит рисковать им."""


class StateStore:
    """Чтение и запись множества id скачанных фото."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._ids: set[str] | None = None

    # --- чтение ---------------------------------------------------------
    def load(self) -> set[str]:
        """Загрузить id.

        Битый файл или чужой формат — сделать копию и начать с пустого журнала.
        Если файл не читается или копию сделать не вышло — :class:`StateError`.
        """
        if self._ids is not None:
            return self._ids

        ids: set[str] = set()
        if self.path.exists():
            try:
                # utf-8-sig: после ручной правки редактор мог добавить BOM.
                text = self.path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError as exc:
                self._backup(f"не UTF-8: {exc}")
            except OSError as exc:
                raise StateError(f"Не удалось прочитать журнал {self.path}: {exc}") from exc
            else:
                try:
                    raw = json.loads(text)
                except ValueError as exc:
                    self._backup(str(exc))
                else:
                    if isinstance(raw, list):
                        ids = {str(item) for item in raw}
                    else:
                        self._backup("неожиданный формат, ожидался список")

        log.debug("В журнале %s фото: %s", len(ids), self.path)
        self._ids = ids
        return ids

    def _backup(self, reason: str) -> None:
        """Скопировать испорченный журнал, не затирая прежние копии."""
        backup = self.path.with_name(self.path.name + ".broken")
        number = 0
        while backup.exists():
            number += 1
            backup = self.path.with_name(f"{self.path.name}.broken.{number}")
        try:
            shutil.copy2(self.path, backup)
        except OSError as exc:
            raise StateError(
                f"Журнал {self.path} испорчен ({reason}), а копию сделать не удалось: {exc}"
            ) from exc
        log.error("Не читается %s (%s). Копия: %s", self.path, reason, backup)

    # --- метка незавершённого обхода ------------------------------------
    @property
    def marker_path(self) -> Path:
        return self.path.with_name(self.path.name + ".incomplete")

    def is_incomplete(self) -> bool:
        return self.marker_path.exists()

    def mark_incomplete(self) -> None:
        self.marker_path.parent.mkdir(parents=True, exist_ok=True)
        self.marker_path.touch()

    def mark_complete(self) -> None:
        self.marker_path.unlink(missing_ok=True)

    # --- запись ---------------------------------------------------------
    def save(self, ids: set[str] | None = None) -> None:
        """Сохранить множество id (по умолчанию — загруженное в памяти)."""
        snapshot = set(self._ids or set()) if ids is None else set(ids)
        self.path.parent.mkdir(parents=True, exist_ok=True)

        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self.path.parent,
            prefix=self.path.name + ".",
            suffix=".tmp",
            delete=False,
        )
        tmp_path = Path(handle.name)
        try:
            with handle:
                json.dump(sorted(snapshot), handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise

        self._ids = snapshot
        log.debug("Журнал сохранён: %s (всего %s)", self.path, len(snapshot))

    # --- удобные операции ----------------------------------------------
    def add(self, photo_id: str) -> None:
        self.load().add(photo_id)

    def __contains__(self, photo_id: str) -> bool:
        return photo_id in self.load()

    def __len__(self) -> int:
        return len(self.load())
