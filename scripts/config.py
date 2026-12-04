"""Настройки проекта.

Здесь и только здесь собраны константы и пути. Секреты читаются из переменных
окружения, чтобы их было удобно держать вне репозитория:

* ``VK_CLIENT_ID``     — id приложения в сервисе авторизации VK ID;
* ``VK_CLIENT_SECRET`` — сервисный ключ конфиденциального приложения (необязателен);
* ``VK_REDIRECT_URI``  — доверенный redirect URL из настроек приложения;
* ``VK_TOKEN``         — готовый access_token: позволяет запускать без вопросов в консоли;
* ``VK_API_VERSION``   — версия API;
* ``MOVE_DIR``         — куда переносить скачанное после просмотра;
* ``TG_API_ID`` / ``TG_API_HASH`` — ключи приложения Telegram (https://my.telegram.org).
"""

from __future__ import annotations

import os
from pathlib import Path

# --- Пути -------------------------------------------------------------------
# config.py лежит в scripts/, значит корень проекта — на уровень выше.
PROJECT_ROOT: Path = Path(__file__).resolve().parents[1]

DATA_DIR: Path = PROJECT_ROOT / "data"
IMAGES_DIR: Path = PROJECT_ROOT / "vk_images"
STATE_FILE: Path = DATA_DIR / "downloaded.json"

#: Куда предлагать перенос скачанного. Пустая переменная ``MOVE_DIR`` отключает вопрос.
MOVE_DIR: str = os.environ.get("MOVE_DIR", r"F:\img")

# --- VK ID OAuth ------------------------------------------------------------
#: Приложение создано в сервисе авторизации VK ID (id.vk.ru).
CLIENT_ID: str = os.environ.get("VK_CLIENT_ID", "54941731")
#: Сервисный ключ — нужен только конфиденциальным приложениям при обмене code.
CLIENT_SECRET: str = os.environ.get("VK_CLIENT_SECRET", "")

#: Должен символ в символ совпадать с «Доверенным redirect URL» в кабинете VK ID.
REDIRECT_URI: str = os.environ.get("VK_REDIRECT_URI", "https://oauth.vk.ru/blank.html")
#: Для fave.getPhotos нужен доступ к фотографиям.
SCOPES: tuple[str, ...] = ("photos",)

AUTHORIZE_URL: str = "https://id.vk.ru/authorize"
TOKEN_URL: str = "https://id.vk.ru/oauth2/auth"

# --- VK API -----------------------------------------------------------------
API_VERSION: str = os.environ.get("VK_API_VERSION", "5.199")
API_BASE: str = "https://api.vk.ru/method"

#: (connect, read) в секундах — без таймаута запрос может висеть бесконечно.
REQUEST_TIMEOUT: tuple[float, float] = (10.0, 60.0)

#: Сколько раз повторять запрос при сетевых сбоях и rate limit.
MAX_RETRIES: int = 5

#: Сколько раз повторять загрузку файла при временных сбоях (паузы 2, 4, 8 c).
DOWNLOAD_RETRIES: int = 3

#: После скольких неудачных запусков фото откладывается и не мешает снять метку.
DEFER_AFTER_RUNS: int = 3

#: Максимальный размер страницы fave.getPhotos по документации VK — 50.
PAGE_SIZE: int = 50

# --- Telegram («Избранное» = чат «Saved Messages») ---------------------------
TG_API_ID: str = os.environ.get("TG_API_ID", "")
TG_API_HASH: str = os.environ.get("TG_API_HASH", "")

TG_MEDIA_DIR: Path = PROJECT_ROOT / "tg_media"
TG_STATE_FILE: Path = DATA_DIR / "telegram_downloaded.json"
#: Telethon сам допишет ``.session``. Файл даёт доступ к аккаунту — держим в data/.
TG_SESSION: Path = DATA_DIR / "telegram"
