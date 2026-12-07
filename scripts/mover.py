"""Перенос скачанных файлов в постоянную папку."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

#: По этим расширениям файл считается видео.
VIDEO_SUFFIXES = frozenset(
    {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".3gp", ".mpg", ".mpeg", ".wmv", ".flv"}
)


def _free_path(directory: Path, name: str) -> Path:
    """Путь в ``directory``, не занятый другим файлом: ``a.jpg`` → ``a (1).jpg``."""
    candidate = directory / name
    number = 0
    while candidate.exists():
        number += 1
        candidate = directory / f"{Path(name).stem} ({number}){Path(name).suffix}"
    return candidate


def move_files(source: Path, target: Path | None,
               video_target: Path | None = None) -> tuple[int, int]:
    """Перенести файлы из ``source`` в ``target``: (перенесено, ошибок).

    Видео уходят в ``video_target``, если он задан, иначе вместе с остальными.
    При ``target=None`` переносятся только видео.
    Недокачанные ``*.part`` и вложенные папки остаются на месте. Существующие
    файлы не перезаписываются.
    """
    moved = failed = 0
    for path in sorted(source.iterdir()):
        if not path.is_file() or path.suffix == ".part":
            continue
        is_video = path.suffix.lower() in VIDEO_SUFFIXES
        directory = (video_target or target) if is_video else target
        if directory is None or directory.resolve() == source.resolve():
            continue
        # Папка создаётся только когда в неё есть что переносить.
        directory.mkdir(parents=True, exist_ok=True)
        destination = _free_path(directory, path.name)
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
