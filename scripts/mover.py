"""Перенос скачанных файлов в постоянную папку."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)


def _free_path(directory: Path, name: str) -> Path:
    """Путь в ``directory``, не занятый другим файлом: ``a.jpg`` → ``a (1).jpg``."""
    candidate = directory / name
    number = 0
    while candidate.exists():
        number += 1
        candidate = directory / f"{Path(name).stem} ({number}){Path(name).suffix}"
    return candidate


def move_files(source: Path, target: Path) -> tuple[int, int]:
    """Перенести файлы из ``source`` в ``target``: (перенесено, ошибок).

    Недокачанные ``*.part`` и вложенные папки остаются на месте. Существующие
    файлы не перезаписываются.
    """
    if target.resolve() == source.resolve():
        return 0, 0
    target.mkdir(parents=True, exist_ok=True)

    moved = failed = 0
    for path in sorted(source.iterdir()):
        if not path.is_file() or path.suffix == ".part":
            continue
        destination = _free_path(target, path.name)
        try:
            shutil.move(path, destination)
        except OSError as exc:
            failed += 1
            log.error("Не перенесён %s: %s", path.name, exc)
            # Между дисками move — это копия: недописанную убираем, оригинал цел.
            if path.exists():
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    log.warning("Осталась неполная копия: %s", destination)
            continue
        moved += 1
    return moved, failed
