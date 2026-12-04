"""Сценарий синхронизации «Избранного» Telegram с локальной папкой.

Логика та же, что в :mod:`scripts.sync` для VK: обход от новых к старым,
остановка на первом известном id, метка незавершённости, отложенные «вечно
битые» файлы. Журнал и папка свои (``telegram_downloaded.json``, ``tg_media/``).
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import BinaryIO, Callable, Iterable

from . import config
from .downloader import DownloadError
from .state import StateStore
from .sync import SyncStats, register_failure
from .tg_client import MediaItem

log = logging.getLogger(__name__)

Fetch = Callable[[MediaItem, BinaryIO], None]


class MediaDownloader:
    """Пишет медиа в ``<id>.<ext>`` через ``*.part`` и повторяет при временных сбоях."""

    def __init__(self, directory: Path, fetch: Fetch,
                 max_retries: int = config.DOWNLOAD_RETRIES) -> None:
        self.directory = Path(directory)
        self.fetch = fetch
        self.max_retries = max_retries

    def target_path(self, item: MediaItem) -> Path:
        return self.directory / f"{item.key}{item.ext}"

    def download(self, item: MediaItem) -> Path:
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._download_once(item)
            except DownloadError as exc:
                if not exc.retryable or attempt > self.max_retries:
                    raise
                delay = min(2 ** attempt, 30)
                log.warning("Повтор через %s c: %s", delay, exc)
                time.sleep(delay)

    def _download_once(self, item: MediaItem) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        final_path = self.target_path(item)
        tmp_path = final_path.with_name(final_path.name + ".part")

        try:
            with tmp_path.open("wb") as handle:
                self.fetch(item, handle)
            written = tmp_path.stat().st_size
        except DownloadError:
            tmp_path.unlink(missing_ok=True)
            raise
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(f"{item.key}: ошибка записи {final_path}: {exc}") from exc

        if written == 0:
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(f"{item.key}: пустой файл (0 байт)", retryable=True, photo_fault=True)
        if item.size and written != item.size:
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(
                f"{item.key}: неполный файл {written}/{item.size} байт",
                retryable=True, photo_fault=True,
            )

        try:
            os.replace(tmp_path, final_path)
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(f"{item.key}: не удалось сохранить {final_path}: {exc}") from exc
        log.info("Скачано: %s (%s, %.1f КБ)", final_path.name, item.kind, written / 1024)
        return final_path


def fetch_saved_media(
    items: Iterable[MediaItem],
    downloader: MediaDownloader,
    state: StateStore,
    stats: SyncStats | None = None,
    limit: int = 0,
    stop_after_known: int = 1,
    dry_run: bool = False,
    defer_after: int = config.DEFER_AFTER_RUNS,
    retry_deferred: bool = False,
) -> SyncStats:
    """Скачать медиа, которых нет в журнале.

    ``items`` — ленивый итератор от новых к старым: при остановке на известном
    id остальная история не запрашивается. Параметры как у
    :func:`scripts.sync.fetch_saved_photos`.
    """
    stats = stats or SyncStats()
    known = state.load()
    failures = state.load_failures()
    consecutive_known = 0
    complete = False
    if stop_after_known and state.is_incomplete():
        log.info("Прошлый обход не завершён — проверяю всю историю.")
        stop_after_known = 0
    if retry_deferred:
        stop_after_known = 0

    try:
        for item in items:
            if item.key in known:
                stats.skipped += 1
                consecutive_known += 1
                if stop_after_known and consecutive_known >= stop_after_known:
                    log.info("Сообщение %s уже скачано — обработка завершена.", item.key)
                    complete = True
                    return stats
                continue

            if failures.get(item.key, 0) >= defer_after and not retry_deferred:
                stats.deferred += 1
                continue

            consecutive_known = 0
            _download_one(downloader, state, stats, item, dry_run, defer_after)
            if limit and stats.downloaded >= limit:
                log.info("Достигнут лимит новых файлов (%s).", limit)
                return stats
        else:
            complete = True
    finally:
        if not dry_run:
            state.save()
            state.save_failures()
            if complete and stats.failed == stats.failed_deferred:
                state.mark_complete()
    return stats


def _download_one(
    downloader: MediaDownloader,
    state: StateStore,
    stats: SyncStats,
    item: MediaItem,
    dry_run: bool,
    defer_after: int,
) -> None:
    if dry_run:
        log.info("[dry-run] скачал бы %s (%s%s)", item.key, item.kind, item.ext)
        stats.downloaded += 1
        return

    # Метка ставится до загрузки: если запуск оборвётся, следующий пройдёт всё.
    state.mark_incomplete()
    try:
        downloader.download(item)
    except DownloadError as exc:
        register_failure(state, stats, item.key, exc, dry_run, defer_after)
        return

    state.add(item.key)
    state.clear_failure(item.key)
    stats.downloaded += 1
