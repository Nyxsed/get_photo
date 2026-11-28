"""Сценарий синхронизации «Избранного» с локальной папкой."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import config
from .api import VkClient
from .downloader import DownloadError, PhotoDownloader, pick_best_size
from .state import StateStore

log = logging.getLogger(__name__)


@dataclass
class SyncStats:
    """Итоги одного запуска."""

    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    pages: int = 0
    failures: list[str] = field(default_factory=list)

    @property
    def considered(self) -> int:
        return self.downloaded + self.skipped + self.failed

    def summary(self) -> str:
        return (
            f"страниц: {self.pages}, новых: {self.downloaded}, "
            f"пропущено: {self.skipped}, ошибок: {self.failed}"
        )


def fetch_fave_photos(
    client: VkClient,
    downloader: PhotoDownloader,
    state: StateStore,
    stats: SyncStats | None = None,
    page_size: int = config.PAGE_SIZE,
    max_pages: int = 0,
    limit: int = 0,
    stop_after_known: int = 1,
    dry_run: bool = False,
) -> SyncStats:
    """Пройти по ``fave.getPhotos`` и скачать фото, которых нет в журнале.

    Список «Избранного» отдаётся от новых к старым, поэтому по умолчанию
    обход прекращается на первом же фото, которое уже есть в журнале:
    всё, что ниже, скачано в прошлые запуски.

    Это верно, только если прошлый обход не оставил пропусков. Поэтому перед
    загрузкой ставится метка незавершённости. Снимается она, когда обход без
    ошибок дошёл до штатной остановки или до конца списка. Если метка уже
    стоит (был лимит, сбой, Ctrl+C), список проходится целиком.

    Источник правды — журнал ``data/downloaded.json``, а не содержимое папки:
    ``vk_images/`` можно чистить вручную, и это не приведёт к повторной загрузке.
    Чтобы перекачать всё заново, удалите журнал.

    :param max_pages: 0 — без ограничения (все страницы).
    :param limit: 0 — без ограничения; иначе остановиться после N новых фото.
    :param stop_after_known: остановиться на N-м по счёту известном фото подряд
        (по умолчанию 1 — сразу на первом; 0 — пройти список до конца).
    :param dry_run: только показать, что было бы скачано.
    """
    stats = stats or SyncStats()
    known = state.load()
    consecutive_known = 0
    offset = 0
    complete = False
    if stop_after_known and state.is_incomplete():
        log.info("Прошлый обход не завершён — проверяю весь список.")
        stop_after_known = 0

    try:
        while True:
            payload = client.call("fave.getPhotos", count=page_size, offset=offset)
            items = payload.get("items") or []
            if not items:
                log.debug("Страница пустая, обход завершён (offset=%s).", offset)
                complete = True
                break

            stats.pages += 1
            log.debug("Страница %s: %s фото (offset=%s).", stats.pages, len(items), offset)

            for photo in items:
                photo_id = f"{photo.get('owner_id')}_{photo.get('id')}"

                if photo_id in known:
                    stats.skipped += 1
                    consecutive_known += 1
                    if stop_after_known and consecutive_known >= stop_after_known:
                        log.info("Фото %s уже скачано — обработка завершена.", photo_id)
                        complete = True
                        return stats
                else:
                    consecutive_known = 0
                    if not dry_run:
                        state.mark_incomplete()
                    _download_one(downloader, state, stats, photo, photo_id, dry_run=dry_run)

                if limit and stats.downloaded >= limit:
                    log.info("Достигнут лимит новых фото (%s).", limit)
                    return stats

            offset += len(items)
            if max_pages and stats.pages >= max_pages:
                log.info("Достигнут лимит страниц (%s).", max_pages)
                break
    finally:
        # Сохраняем прогресс даже при Ctrl+C: журнал — единственный источник правды.
        if not dry_run:
            state.save()
            # Метку снимаем только после успешной записи журнала.
            if complete and not stats.failed:
                state.mark_complete()
    return stats


def _download_one(
    downloader: PhotoDownloader,
    state: StateStore,
    stats: SyncStats,
    photo: dict,
    photo_id: str,
    dry_run: bool,
) -> None:
    best = pick_best_size(photo.get("sizes"))
    if best is None:
        stats.failed += 1
        message = f"{photo_id}: нет доступных размеров"
        stats.failures.append(message)
        log.error(message)
        return

    if dry_run:
        log.info(
            "[dry-run] скачал бы %s (%sx%s, тип %s)",
            photo_id,
            best.get("width"),
            best.get("height"),
            best.get("type", "?"),
        )
        stats.downloaded += 1
        return

    try:
        downloader.download(photo_id, str(best["url"]))
    except DownloadError as exc:
        stats.failed += 1
        stats.failures.append(str(exc))
        log.error("Не скачано: %s", exc)
        return

    state.add(photo_id)
    stats.downloaded += 1
