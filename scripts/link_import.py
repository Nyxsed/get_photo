"""Дополнительный импорт картинок из JSON-выгрузок PostScan (``vk_links/*.json``).

Браузерное расширение PostScan складывает в ``vk_links`` файлы вида
``postscan_data_<дата>.json`` со списком фото и ссылками на CDN. Запуск по VK
обрабатывает их отдельно от API:

* качается только ``urlBig`` — самый крупный вариант;
* id картинки — ``<ownerId>_<contentId>``: тот же формат, что у VK API, поэтому
  журнал общий и уже скачанное повторно не качается;
* JSON удаляется, когда все его картинки скачаны или уже были в журнале;
  файл с ошибками остаётся, чтобы следующий запуск повторил неудачные ссылки.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config
from .downloader import DownloadError, PhotoDownloader
from .state import StateStore

log = logging.getLogger(__name__)

#: Ключи, под которыми выгрузка может хранить список фото.
ENTRIES_KEYS: tuple[str, ...] = ("photos", "items", "data")


@dataclass
class LinkStats:
    """Итоги обработки JSON-выгрузок."""

    #: Сколько JSON-файлов обработано.
    files: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    #: Сколько JSON-файлов удалено после успешной обработки.
    removed: int = 0
    #: Сколько JSON-файлов оставлено из-за ошибок.
    kept: int = 0
    failures: list[str] = field(default_factory=list)

    def summary(self) -> str:
        text = (
            f"файлов: {self.files}, новых: {self.downloaded}, "
            f"пропущено: {self.skipped}, ошибок: {self.failed}"
        )
        if self.removed:
            text += f", удалено JSON: {self.removed}"
        if self.kept:
            text += f", оставлено JSON: {self.kept}"
        return text


def _read_entries(path: Path) -> list[dict[str, Any]]:
    """Прочитать список картинок из JSON-выгрузки.

    Понимает формат PostScan (``{"photos": [...]}``), голый список и словарь
    с ключом ``items``/``data``. Незнакомый формат — :class:`ValueError`:
    файл останется на месте, а не будет молча удалён.
    """
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict):
        for key in ENTRIES_KEYS:
            value = raw.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        raise ValueError("не найден список фото (ожидался ключ photos/items/data)")
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    raise ValueError("ожидался JSON-объект или список")


def _url_big(entry: dict[str, Any]) -> str | None:
    """Ссылка из тега ``urlBig``; прочие варианты не используем."""
    url = entry.get("urlBig")
    if not isinstance(url, str):
        return None
    url = url.strip()
    return url if url.startswith(("http://", "https://")) else None


def _photo_id(entry: dict[str, Any], url: str) -> str:
    """id в формате журнала: ``<ownerId>_<contentId>``.

    Если владельца или id фото в выгрузке нет, берём устойчивый хеш адреса без
    параметров: повторный запуск по той же ссылке получит тот же id.
    """
    owner = entry.get("ownerId")
    content = entry.get("contentId")
    if owner is not None and content is not None:
        return f"{owner}_{content}"
    base = url.split("?", 1)[0]
    digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]
    return f"postscan_{digest}"


def import_links(
    downloader: PhotoDownloader,
    state: StateStore,
    links_dir: Path = config.VK_LINKS_DIR,
    stats: LinkStats | None = None,
    dry_run: bool = False,
) -> LinkStats:
    """Скачать картинки из всех ``*.json`` в ``links_dir`` и удалить удачные файлы.

    Файл считается обработанным, когда каждая его картинка либо скачана, либо уже
    есть в журнале, либо не содержит ``urlBig`` (не картинка). Такой JSON
    удаляется. Если что-то не скачалось или файл не читается, JSON остаётся:
    следующий запуск повторит только неудачное — скачанное пропустит журнал.

    :param dry_run: только показать план; ничего не скачивать и не удалять.
    """
    stats = stats or LinkStats()
    directory = Path(links_dir)
    if not directory.is_dir():
        log.debug("Папки с JSON-выгрузками нет: %s", directory)
        return stats

    # Новые фото в начале списка могут встретиться дважды — качаем один раз за запуск.
    attempted: set[str] = set()
    for path in sorted(directory.glob("*.json")):
        if not path.is_file():
            continue

        stats.files += 1
        failed_before = stats.failed
        try:
            entries = _read_entries(path)
        except (OSError, ValueError) as exc:
            stats.failed += 1
            stats.kept += 1
            stats.failures.append(f"{path.name}: {exc}")
            log.error("Не читается %s: %s", path, exc)
            continue

        log.info("JSON-выгрузка %s: картинок %s", path.name, len(entries))
        for entry in entries:
            url = _url_big(entry)
            if url is None:
                stats.skipped += 1
                log.debug("%s: запись без urlBig пропущена", path.name)
                continue
            photo_id = _photo_id(entry, url)
            if photo_id in state or photo_id in attempted:
                stats.skipped += 1
                continue
            attempted.add(photo_id)

            if dry_run:
                log.info("[dry-run] скачал бы %s (urlBig)", photo_id)
                stats.downloaded += 1
                continue

            try:
                downloader.download(photo_id, url)
            except DownloadError as exc:
                stats.failed += 1
                stats.failures.append(str(exc))
                log.error("Не скачано из %s: %s", path.name, exc)
                continue

            state.add(photo_id)
            state.clear_failure(photo_id)
            stats.downloaded += 1

        if dry_run:
            continue
        if stats.failed == failed_before:
            try:
                path.unlink()
            except OSError as exc:
                stats.failed += 1
                stats.failures.append(f"{path.name}: не удалось удалить: {exc}")
                log.error("Не удалось удалить %s: %s", path, exc)
            else:
                stats.removed += 1
                log.info("JSON обработан и удалён: %s", path.name)
        else:
            stats.kept += 1
            log.warning("В %s есть ошибки — файл оставлен, повтор при следующем запуске.", path.name)

    if not dry_run:
        state.save()
    return stats
