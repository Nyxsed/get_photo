"""Дополнительный импорт фото из HTML-архива лайков VK (``vk_archive/photo``).

В архиве лежат страницы ``likes0.html``, ``likes1.html`` … со списком
понравившихся фотографий. Каждая запись — ``div class='item__main'`` со
ссылкой вида ``https://vk.ru/photo-126980565_457333164``.

Страницы просматриваются от меньшего номера к большему, ссылки внутри — по
порядку. Как только встречается ссылка, которая уже есть в журнале, обход
архива прекращается целиком: страницы идут от новых к старым, значит дальше
всё уже скачано раньше.

Сами страницы не содержат адресов CDN, поэтому размеры фото запрашиваются у
VK API (``photos.getById``), а дальше работает обычная загрузка по общим
правилам: лучший размер, ``*.part`` → rename, журнал, повторы и отложенные.

После успешной обработки архив удаляется целиком; при ошибках остаётся для
повтора, как JSON-выгрузки PostScan.
"""

from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from .api import AUTH_ERROR_CODES, RATE_LIMIT_CODES, VkApiError, VkClient
from .downloader import DownloadError, PhotoDownloader
from .state import StateStore
from .sync import download_photo, register_failure

log = logging.getLogger(__name__)

#: Запись архива: div с классом ``item__main`` и его содержимое.
_ITEM_RE = re.compile(
    r"<div\b[^>]*\bclass\s*=\s*[\"'][^\"']*\bitem__main\b[^\"']*[\"'][^>]*>(.*?)</div>",
    re.IGNORECASE | re.DOTALL,
)
#: Ссылка на фото: домен vk.ru/vk.com, владелец может быть отрицательным.
_PHOTO_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)?vk\.(?:ru|com)/photo(-?\d+)_(\d+)",
    re.IGNORECASE,
)


@dataclass
class ArchiveStats:
    """Итоги обработки HTML-архива лайков."""

    #: Сколько файлов просмотрено.
    files: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    #: Отложенные фото, пропущенные без попытки загрузки.
    deferred: int = 0
    #: Неудачи этого запуска по отложенным фото (входят в ``failed``).
    failed_deferred: int = 0
    failures: list[str] = field(default_factory=list)

    def summary(self) -> str:
        text = (
            f"файлов: {self.files}, новых: {self.downloaded}, "
            f"пропущено: {self.skipped}, ошибок: {self.failed}"
        )
        if self.deferred:
            text += f", отложенных: {self.deferred}"
        return text


def _decode(raw: bytes) -> str:
    """Прочитать HTML: архив сохраняется в windows-1251, но UTF-8 тоже понимаем."""
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp1251", errors="replace")


def _archive_files(directory: Path) -> list[Path]:
    """``likes*.html`` в порядке номеров: likes0, likes1, …, likes10."""

    def sort_key(path: Path) -> tuple[int, str]:
        match = re.search(r"(\d+)", path.stem)
        # Файл без номера — в конец, чтобы не сбить порядок.
        return (int(match.group(1)) if match else 1 << 62, path.name)

    return sorted(
        (path for path in directory.glob("likes*.html") if path.is_file()),
        key=sort_key,
    )


def photo_ids(html: str) -> list[str]:
    """Id фото (``<owner_id>_<id>``) из всех ``div class='item__main'`` по порядку."""
    ids: list[str] = []
    for block in _ITEM_RE.findall(html):
        match = _PHOTO_RE.search(block)
        if match:
            ids.append(f"{match.group(1)}_{match.group(2)}")
    return ids


def _fetch_photo(client: VkClient, photo_id: str) -> dict | None:
    """Запросить у VK фото по id из журнала (``-126980565_457333164``)."""
    response = client.call("photos.getById", photos=photo_id)
    if isinstance(response, dict):
        items = response.get("items") or []
    elif isinstance(response, list):
        items = response
    else:
        items = []
    for photo in items:
        if not isinstance(photo, dict):
            continue
        if f"{photo.get('owner_id')}_{photo.get('id')}" == photo_id:
            return photo
    return items[0] if items else None


def _remove_archive(directory: Path, stats: ArchiveStats) -> None:
    """Удалить папку архива целиком; пустую ``vk_archive`` рядом — тоже."""
    try:
        shutil.rmtree(directory)
        # По умолчанию архив — vk_archive/photo: убираем и опустевший vk_archive.
        if directory.parent.name == "vk_archive":
            try:
                directory.parent.rmdir()
            except OSError:
                pass
    except OSError as exc:
        stats.failed += 1
        stats.failures.append(f"{directory}: не удалось удалить архив: {exc}")
        log.error("Не удалось удалить архив %s: %s", directory, exc)
    else:
        log.info("Архив лайков обработан и удалён: %s", directory)


def _download_one(
    client: VkClient,
    downloader: PhotoDownloader,
    state: StateStore,
    stats: ArchiveStats,
    photo_id: str,
    defer_after: int,
) -> None:
    """Запросить размеры у VK и скачать фото по общим правилам."""
    try:
        photo = _fetch_photo(client, photo_id)
    except VkApiError as exc:
        # Нет доступа/токен — бессмысленно продолжать весь архив.
        if exc.code in AUTH_ERROR_CODES:
            raise
        # Код None — сеть/ответ после ретраев VkClient, это не вина фото.
        temporary = exc.code is None or exc.code in RATE_LIMIT_CODES
        register_failure(
            state, stats, photo_id,
            DownloadError(f"{photo_id}: {exc}", photo_fault=not temporary),
            dry_run=False, defer_after=defer_after,
        )
        return

    if photo is None:
        register_failure(
            state, stats, photo_id,
            DownloadError(f"{photo_id}: фото не найдено в ответе VK", photo_fault=True),
            dry_run=False, defer_after=defer_after,
        )
        return

    download_photo(downloader, state, stats, photo, photo_id, dry_run=False,
                   defer_after=defer_after)


def import_archive(
    downloader: PhotoDownloader,
    state: StateStore,
    client: VkClient,
    archive_dir: Path = config.VK_ARCHIVE_PHOTO_DIR,
    stats: ArchiveStats | None = None,
    dry_run: bool = False,
    defer_after: int = config.DEFER_AFTER_RUNS,
    retry_deferred: bool = False,
) -> ArchiveStats:
    """Скачать фото из ``likes*.html`` и остановиться на первой известной ссылке.

    Журнал — источник правды: ссылка, которая уже в нём, останавливает обход
    всего архива (страницы идут от новых к старым). Повторы внутри запуска и
    отложенные фото пропускаются.

    После успешной обработки (все фото скачаны или уже были в журнале, ошибок
    нет) папка архива удаляется целиком. Если что-то не скачалось, она
    остаётся: следующий запуск повторит неудачное (скачанное пропустит журнал).

    :param archive_dir: папка с ``likes*.html``; если её нет — шаг пропускается.
    :param dry_run: только показать план; API не запрашивается, архив не удаляется.
    :param retry_deferred: снова пробовать отложенные.
    """
    stats = stats or ArchiveStats()
    directory = Path(archive_dir)
    if not directory.is_dir():
        log.debug("Папки с HTML-архивом лайков нет: %s", directory)
        return stats

    files = _archive_files(directory)
    if not files:
        log.debug("В %s нет файлов likes*.html", directory)
        return stats

    failures = state.load_failures()
    attempted: set[str] = set()
    stopped = False
    completed = False
    try:
        for path in files:
            stats.files += 1
            try:
                ids = photo_ids(_decode(path.read_bytes()))
            except OSError as exc:
                stats.failed += 1
                stats.failures.append(f"{path.name}: {exc}")
                log.error("Не читается %s: %s", path, exc)
                continue

            log.info("Архив лайков %s: ссылок %s", path.name, len(ids))
            for photo_id in ids:
                if photo_id in attempted:
                    stats.skipped += 1
                    continue
                attempted.add(photo_id)

                if photo_id in state:
                    stats.skipped += 1
                    log.info("%s уже скачано — обход архива завершён.", photo_id)
                    stopped = True
                    break

                if failures.get(photo_id, 0) >= defer_after and not retry_deferred:
                    stats.deferred += 1
                    continue

                if dry_run:
                    log.info("[dry-run] скачал бы %s (архив лайков)", photo_id)
                    stats.downloaded += 1
                    continue

                _download_one(client, downloader, state, stats, photo_id, defer_after)

            if stopped:
                break
        completed = True
    finally:
        if not dry_run:
            state.save()
            state.save_failures()
            if completed and stats.failed == 0:
                _remove_archive(directory, stats)
            elif completed:
                log.warning("В архиве лайков есть ошибки — папка оставлена, "
                            "повтор при следующем запуске: %s", directory)
    return stats
