"""Доступ к «Избранному» Telegram (чат «Saved Messages») через Telethon.

Bot API чужие чаты не читает, поэтому нужен вход как пользователь (MTProto):
ключи ``TG_API_ID``/``TG_API_HASH`` с https://my.telegram.org и один раз —
телефон, код из Telegram и, если включён, пароль 2FA. Дальше работает файл
сессии ``data/telegram.session``: он равен доступу к аккаунту, не коммитьте его.

Telethon импортируется лениво, чтобы режим VK не требовал эту библиотеку.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from . import config
from .auth import AuthError
from .downloader import DownloadError

log = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    """Telegram не дал войти или прочитать историю «Избранного»."""


@dataclass(frozen=True)
class MediaItem:
    """Одно фото или видео из «Избранного»."""

    #: id сообщения — уникален в пределах чата и не меняется.
    key: str
    kind: str  # "photo" | "video"
    #: Расширение с точкой (``.jpg``, ``.mp4``).
    ext: str
    #: Ожидаемый размер в байтах; 0 — неизвестен (для фото Telegram его не гарантирует).
    size: int
    #: Исходное сообщение Telethon — нужно только для скачивания.
    message: Any = None


def classify(message: Any) -> MediaItem | None:
    """Вернуть :class:`MediaItem`, если в сообщении фото или видео, иначе ``None``.

    Фото, отправленное «файлом», и видео-документы тоже считаются.
    Остальные файлы (pdf, аудио, архивы) пропускаются.
    """
    file = getattr(message, "file", None)
    if file is None:
        return None

    mime = (getattr(file, "mime_type", None) or "").lower()
    if getattr(message, "photo", None):
        kind, size, fallback = "photo", 0, ".jpg"
    elif mime.startswith("image/"):
        kind, size, fallback = "photo", int(file.size or 0), ".jpg"
    elif mime.startswith("video/"):
        kind, size, fallback = "video", int(file.size or 0), ".mp4"
    else:
        return None

    ext = getattr(file, "ext", None) or fallback
    return MediaItem(key=str(message.id), kind=kind, ext=ext, size=size, message=message)


class TelegramSession:
    """Подключение к Telegram: перебор медиа «Избранного» и их скачивание."""

    def __init__(self, api_id: str = config.TG_API_ID, api_hash: str = config.TG_API_HASH,
                 session_path: Path = config.TG_SESSION,
                 phone: str = config.TG_PHONE) -> None:
        if not api_id or not api_hash:
            raise AuthError(
                "Не заданы TG_API_ID и TG_API_HASH: создайте приложение на "
                "https://my.telegram.org (API development tools)."
            )
        try:
            api_id_number = int(api_id)
        except ValueError:
            raise AuthError("TG_API_ID должен быть числом.") from None
        try:
            # Синхронный режим: методы клиента блокируют и возвращают обычные итераторы.
            from telethon.sync import TelegramClient
        except ImportError:
            raise AuthError("Не установлен telethon: pip install -r requirements.txt") from None

        self._phone = phone
        Path(session_path).parent.mkdir(parents=True, exist_ok=True)
        self._client = TelegramClient(str(session_path), api_id_number, api_hash)

    def __enter__(self) -> "TelegramSession":
        from telethon import errors

        try:
            # Если сессии ещё нет, start() спросит код и пароль 2FA,
            # а телефон — только когда он не задан в настройках.
            self._client.start(**({"phone": self._phone} if self._phone else {}))
        except (errors.RPCError, ConnectionError, TimeoutError) as exc:
            raise TelegramError(f"не удалось войти: {exc}") from exc
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._client.disconnect()

    def iter_media(self) -> Iterator[MediaItem]:
        """Фото и видео от новых к старым (так отдаёт Telegram)."""
        from telethon import errors

        try:
            for message in self._client.iter_messages("me"):
                item = classify(message)
                if item is not None:
                    yield item
        except (errors.RPCError, ConnectionError, TimeoutError) as exc:
            raise TelegramError(f"не удалось прочитать «Избранное»: {exc}") from exc

    def fetch(self, item: MediaItem, handle: BinaryIO) -> None:
        """Записать содержимое ``item`` в открытый файл."""
        from telethon import errors

        try:
            self._client.download_media(item.message, file=handle)
        except errors.FloodWaitError as exc:
            raise DownloadError(f"{item.key}: Telegram просит подождать {exc.seconds} c",
                                retryable=True) from exc
        except errors.RPCError as exc:
            # Telegram ответил, но этот файл отдать не смог.
            raise DownloadError(f"{item.key}: {exc}", photo_fault=True) from exc
        except (ConnectionError, TimeoutError, asyncio.TimeoutError) as exc:
            # Раньше OSError: ConnectionError — его наследник, но это сеть, а не диск.
            raise DownloadError(f"{item.key}: сеть: {exc}", retryable=True) from exc
