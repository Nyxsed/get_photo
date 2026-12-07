"""Настройки проекта.

Здесь и только здесь собраны константы и пути. Секреты читаются из переменных
окружения или файла ``config/.env`` (папка ``config/`` не в git).
Переменные окружения важнее ``.env``.

* ``VK_CLIENT_ID``     — id приложения VK;
* ``VK_AUTH_FLOW``     — ``vkid`` (vk2) или ``legacy`` (vk1, VK API);
* ``VK_CLIENT_SECRET`` — client_secret / service_token (необязателен);
* ``VK_REDIRECT_URI``  — redirect URI из настроек приложения;
* ``VK_TOKEN``         — готовый access_token: позволяет запускать без вопросов в консоли;
* ``VK_API_VERSION``   — версия API;
* ``MOVE_DIR``         — куда переносить скачанное после просмотра;
* ``MOVE_VIDEO_DIR``   — отдельная папка для переноса видео;
* ``TG_API_ID`` / ``TG_API_HASH`` — ключи приложения Telegram (https://my.telegram.org);
* ``TG_PHONE``         — телефон Telegram для первого входа.
"""

from __future__ import annotations

import os
from pathlib import Path

# --- Пути -------------------------------------------------------------------
# config.py лежит в scripts/, значит корень проекта — на уровень выше.
PROJECT_ROOT: Path = Path(__file__).resolve().parents[1]


def load_env_file(path: Path) -> None:
    """Прочитать ``KEY=VALUE`` из файла; уже заданные переменные не меняются."""
    try:
        # utf-8-sig: Блокнот и PowerShell 5 пишут файл с BOM.
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if not sep or key.startswith("#"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


load_env_file(PROJECT_ROOT / "config" / ".env")

DATA_DIR: Path = PROJECT_ROOT / "data"
IMAGES_DIR: Path = PROJECT_ROOT / "images"
STATE_FILE: Path = DATA_DIR / "downloaded.json"

#: JSON-выгрузки PostScan со ссылками на картинки (обрабатываются дополнительно).
LINKS_DIR: Path = PROJECT_ROOT / "links"

#: HTML-архив лайков VK (``archive/photo/likes0.html`` …).
ARCHIVE_DIR: Path = PROJECT_ROOT / "archive"
ARCHIVE_PHOTO_DIR: Path = ARCHIVE_DIR / "photo"

#: Куда предлагать перенос скачанного. Пустая переменная ``MOVE_DIR`` отключает вопрос.
MOVE_DIR: str = os.environ.get("MOVE_DIR", r"F:\img")
#: Куда переносить видео. Пусто — туда же, куда и остальное (``MOVE_DIR``).
MOVE_VIDEO_DIR: str = os.environ.get("MOVE_VIDEO_DIR", "").strip()

# --- VK OAuth ---------------------------------------------------------------
#: ``legacy`` — Implicit Flow (vk1-токен, работает с photos.get);
#: ``vkid``   — VK ID PKCE (vk2-токен, VK API его здесь не принимает).
AUTH_FLOW: str = os.environ.get("VK_AUTH_FLOW", "legacy").strip().lower()

#: Приложение, которое в legacy-режиме выдаёт vk1-токен.
CLIENT_ID: str = os.environ.get("VK_CLIENT_ID") or "54941881"
#: client_secret для обмена code в legacy-режиме / service_token для VK ID.
CLIENT_SECRET: str = os.environ.get("VK_CLIENT_SECRET", "")

#: Должен совпадать с redirect URI, разрешённым для приложения.
REDIRECT_URI: str = os.environ.get("VK_REDIRECT_URI", "https://oauth.vk.ru/blank.html")
#: Для photos.get нужен доступ к фотографиям.
SCOPES: tuple[str, ...] = ("photos",)

AUTHORIZE_URL: str = "https://oauth.vk.ru/authorize"
TOKEN_URL: str = "https://oauth.vk.ru/access_token"
VKID_AUTHORIZE_URL: str = "https://id.vk.ru/authorize"
VKID_TOKEN_URL: str = "https://id.vk.ru/oauth2/auth"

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

#: Служебный альбом «Сохранённые фото» (id из photos.getAlbums с need_system=1).
SAVED_ALBUM_ID: int = -15

#: Размер страницы photos.get (API допускает и больше).
PAGE_SIZE: int = 50

# --- Telegram («Избранное» = чат «Saved Messages») ---------------------------
TG_API_ID: str = os.environ.get("TG_API_ID", "")
TG_API_HASH: str = os.environ.get("TG_API_HASH", "")
#: Телефон для первого входа (``+7...``); пусто — спросит в консоли.
TG_PHONE: str = os.environ.get("TG_PHONE", "").strip()

TG_MEDIA_DIR: Path = PROJECT_ROOT / "tg_media"
TG_STATE_FILE: Path = DATA_DIR / "telegram_downloaded.json"
#: Telethon сам допишет ``.session``. Файл даёт доступ к аккаунту — держим в data/.
TG_SESSION: Path = DATA_DIR / "telegram"
