"""Сценарий синхронизации альбома «Сохранённые фото» с локальной папкой."""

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
    #: Отложенные фото, пропущенные без попытки загрузки.
    deferred: int = 0
    #: Неудачи этого запуска по отложенным фото (входят в ``failed``).
    failed_deferred: int = 0
    pages: int = 0
    failures: list[str] = field(default_factory=list)

    @property
    def considered(self) -> int:
        return self.downloaded + self.skipped + self.failed + self.deferred

    def summary(self) -> str:
        text = f"новых: {self.downloaded}, пропущено: {self.skipped}, ошибок: {self.failed}"
        if self.pages:
            text = f"страниц: {self.pages}, " + text
        if self.deferred:
            text += f", отложенных: {self.deferred}"
        return text


def fetch_saved_photos(
    client: VkClient,
    downloader: PhotoDownloader,
    state: StateStore,
    stats: SyncStats | None = None,
    page_size: int = config.PAGE_SIZE,
    max_pages: int = 0,
    limit: int = 0,
    stop_after_known: int = 1,
    dry_run: bool = False,
    defer_after: int = config.DEFER_AFTER_RUNS,
    retry_deferred: bool = False,
) -> SyncStats:
    """Пройти по ``photos.get`` (альбом «Сохранённые фото») и скачать фото, которых нет в журнале.

    Альбом запрашивается с ``rev=1`` и отдаётся от новых к старым, поэтому по умолчанию
    обход прекращается на первом же фото, которое уже есть в журнале:
    всё, что ниже, скачано в прошлые запуски.

    Это верно, только если прошлый обход не оставил пропусков. Поэтому перед
    загрузкой ставится метка незавершённости. Снимается она, когда обход без
    ошибок дошёл до штатной остановки или до конца списка. Если метка уже
    стоит (был лимит, сбой, Ctrl+C), список проходится целиком.

    Фото, которое сервер не смог отдать ``defer_after`` запусков, откладывается:
    дальше оно пропускается и снять метку не мешает.

    Источник правды — журнал ``data/downloaded.json``, а не содержимое папки:
    ``vk_images/`` можно чистить вручную, и это не приведёт к повторной загрузке.
    Чтобы перекачать всё заново, удалите журнал.

    :param max_pages: 0 — без ограничения (все страницы).
    :param limit: 0 — без ограничения; иначе остановиться после N новых фото.
    :param stop_after_known: остановиться на N-м по счёту известном фото подряд
        (по умолчанию 1 — сразу на первом; 0 — пройти список до конца).
    :param dry_run: только показать, что было бы скачано.
    :param defer_after: после скольких неудачных запусков откладывать фото.
    :param retry_deferred: снова пробовать отложенные (список проходится целиком).
    """
    stats = stats or SyncStats()
    known = state.load()
    failures = state.load_failures()
    # Новые фото в начале списка сдвигают offset, и фото может встретиться дважды.
    attempted: set[str] = set()
    consecutive_known = 0
    offset = 0
    complete = False
    if stop_after_known and state.is_incomplete():
        log.info("Прошлый обход не завершён — проверяю весь список.")
        stop_after_known = 0
    if retry_deferred:
        # Отложенные могут лежать ниже уже скачанных.
        stop_after_known = 0

    try:
        while True:
            # Без owner_id метод берёт альбом владельца токена.
            payload = client.call(
                "photos.get",
                album_id=config.SAVED_ALBUM_ID,
                rev=1,
                photo_sizes=1,
                count=page_size,
                offset=offset,
            )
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
                elif photo_id not in attempted:
                    attempted.add(photo_id)
                    # Отложенное — не «известное» и не новое: счётчик не трогаем.
                    if failures.get(photo_id, 0) >= defer_after and not retry_deferred:
                        stats.deferred += 1
                    else:
                        consecutive_known = 0
                        if not dry_run:
                            state.mark_incomplete()
                        download_photo(
                            downloader, state, stats, photo, photo_id,
                            dry_run=dry_run, defer_after=defer_after,
                        )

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
            state.save_failures()
            # Метку снимаем только после успешной записи журнала и списка неудач.
            if complete and stats.failed == stats.failed_deferred:
                state.mark_complete()
    return stats


def download_photo(
    downloader: PhotoDownloader,
    state: StateStore,
    stats: SyncStats,
    photo: dict,
    photo_id: str,
    dry_run: bool,
    defer_after: int,
) -> None:
    """Скачать один элемент ответа VK (``photo``) по общим правилам.

    Выбирается лучший размер, файл пишется в журнал, неудачи учитываются так же,
    как при обходе ``photos.get``.
    """
    best = pick_best_size(photo.get("sizes"))
    if best is None:
        error = DownloadError(f"{photo_id}: нет доступных размеров", photo_fault=True)
        register_failure(state, stats, photo_id, error, dry_run, defer_after)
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
        register_failure(state, stats, photo_id, exc, dry_run, defer_after)
        return

    state.add(photo_id)
    state.clear_failure(photo_id)
    stats.downloaded += 1


def register_failure(
    state: StateStore,
    stats: SyncStats,
    photo_id: str,
    error: DownloadError,
    dry_run: bool,
    defer_after: int,
) -> None:
    stats.failed += 1
    stats.failures.append(str(error))
    log.error("Не скачано: %s", error)

    count = state.load_failures().get(photo_id, 0)
    if error.photo_fault and not dry_run:
        count = state.record_failure(photo_id)
        if count == defer_after:
            log.warning(
                "%s не скачивается %s-й запуск — откладываю. Повторить: --retry-deferred.",
                photo_id,
                count,
            )
    if count >= defer_after:
        stats.failed_deferred += 1
