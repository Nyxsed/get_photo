"""Скачивание файлов и выбор размера фотографии.

Ключевые решения:

* файл пишется сначала в ``*.part`` и только потом переименовывается —
  прерванная загрузка не оставит «полуджипег», который потом будет считаться
  скачанным;
* размер выбирается по типу (``w``, ``z``, ``y`` …), а не только по площади:
  у VK площадь не всегда монотонна из-за кадрирования;
* качается потоком, чанками по 64 КиБ, с таймаутом;
* временные сбои (обрыв, таймаут, 5xx, неполный файл) повторяются с паузой.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Iterable

import requests

from . import config

log = logging.getLogger(__name__)

#: Порядок предпочтения типов размеров VK (от лучшего к худшему).
SIZE_PRIORITY: tuple[str, ...] = (
    "w",  # ~2560x2048
    "z",  # ~1280x1024
    "y",  # ~807x605
    "r",  # ~510x382
    "x",  # ~604x453
    "q",  # ~400x300
    "p",  # ~320x240
    "o",  # ~240x180
    "s",  # ~130x97
    "m",  # ~75x56
)

CHUNK_SIZE = 64 * 1024


#: Эти статусы говорят о перегрузке или сбое сервера, а не о конкретном фото.
TEMPORARY_STATUSES = frozenset({408, 429, 502, 503, 504})


class DownloadError(RuntimeError):
    """Файл не удалось скачать или сохранить.

    :param retryable: есть смысл сразу попробовать ещё раз.
    :param photo_fault: сервер ответил, но этот файл отдать не смог. Только такие
        неудачи идут в счёт «вечно битых»: обрыв сети или полный диск
        не должны отправлять исправные фото в отложенные.
    """

    def __init__(self, message: str, *, retryable: bool = False, photo_fault: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.photo_fault = photo_fault


def _request_error(photo_id: str, exc: requests.RequestException) -> DownloadError:
    response = getattr(exc, "response", None)
    if isinstance(exc, requests.HTTPError) and response is not None:
        status = response.status_code
        temporary = status in TEMPORARY_STATUSES
        return DownloadError(
            f"{photo_id}: {exc}",
            retryable=temporary or status >= 500,
            photo_fault=not temporary,
        )
    # Ответа нет или он оборвался на середине — дело в сети.
    return DownloadError(f"{photo_id}: {exc}", retryable=True)


def pick_best_size(sizes: Iterable[dict[str, Any]] | None) -> dict[str, Any] | None:
    """Выбрать самый качественный вариант из ``photo["sizes"]``."""
    variants = [item for item in (sizes or []) if item.get("url")]
    if not variants:
        return None

    def sort_key(item: dict[str, Any]) -> tuple[int, int]:
        size_type = str(item.get("type", ""))
        rank = SIZE_PRIORITY.index(size_type) if size_type in SIZE_PRIORITY else len(SIZE_PRIORITY)
        area = int(item.get("width", 0)) * int(item.get("height", 0))
        return rank, -area

    return min(variants, key=sort_key)


class PhotoDownloader:
    """Сохраняет фотографии в локальную папку."""

    def __init__(
        self,
        directory: Path = config.IMAGES_DIR,
        timeout: tuple[float, float] = config.REQUEST_TIMEOUT,
        session: requests.Session | None = None,
        max_retries: int = config.DOWNLOAD_RETRIES,
    ) -> None:
        self.directory = Path(directory)
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = session or requests.Session()

    def target_path(self, photo_id: str) -> Path:
        return self.directory / f"{photo_id}.jpg"

    def download(self, photo_id: str, url: str) -> Path:
        """Скачать ``url`` в ``<photo_id>.jpg``, повторяя при временных сбоях."""
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._download_once(photo_id, url)
            except DownloadError as exc:
                if not exc.retryable or attempt > self.max_retries:
                    raise
                delay = min(2 ** attempt, 30)
                log.warning("Повтор через %s c: %s", delay, exc)
                time.sleep(delay)

    def _download_once(self, photo_id: str, url: str) -> Path:
        """Одна попытка загрузки. Возвращает путь к файлу."""
        self.directory.mkdir(parents=True, exist_ok=True)
        final_path = self.target_path(photo_id)
        tmp_path = final_path.with_name(final_path.name + ".part")

        try:
            with self.session.get(url, stream=True, timeout=self.timeout) as response:
                response.raise_for_status()
                expected = int(response.headers.get("Content-Length") or 0)
                # При сжатии Content-Length — размер до распаковки, сравнивать не с чем.
                if response.headers.get("Content-Encoding", "identity") != "identity":
                    expected = 0
                written = 0
                with tmp_path.open("wb") as handle:
                    for chunk in response.iter_content(CHUNK_SIZE):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        written += len(chunk)
        except requests.RequestException as exc:
            tmp_path.unlink(missing_ok=True)
            raise _request_error(photo_id, exc) from exc
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(f"{photo_id}: ошибка записи {final_path}: {exc}") from exc

        if written == 0:
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(
                f"{photo_id}: пустой ответ (0 байт)", retryable=True, photo_fault=True
            )
        if expected and written != expected:
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(
                f"{photo_id}: неполный файл {written}/{expected} байт",
                retryable=True,
                photo_fault=True,
            )

        try:
            os.replace(tmp_path, final_path)
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            raise DownloadError(f"{photo_id}: не удалось сохранить {final_path}: {exc}") from exc
        log.info("Скачано: %s (%.1f КБ)", final_path.name, written / 1024)
        return final_path
