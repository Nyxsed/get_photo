"""Получение access_token VK.

Токен запрашивается при каждом запуске и **никуда не сохраняется** —
ни в token.json, ни в кеш на диске. Это упрощает жизнь: украденный файл с
токеном больше не лежит рядом со скриптом.

Поддерживаются любые варианты ввода во время запуска:

1. готовый токен (``vk1.a...``) — сохраняется только в памяти;
2. полная ссылка из адресной строки — ``#access_token=...``, ``?access_token=...``,
   а также ``#code=...`` / ``?code=...`` (как в
   ``https://oauth.vk.ru/blank.html#code=XXXX``);
3. фрагмент HTML-страницы, где встречается такой токен;
4. короткий ``code`` — обменивается на токен через
   ``https://oauth.vk.ru/access_token``.

Плюс переменная окружения ``VK_TOKEN`` для неинтерактивного запуска (CI, cron).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Callable
from urllib.parse import unquote, urlencode

import requests

from . import config
from .api import redact

HtmlOut = Callable[[str], None]

#: Ищем параметры где угодно в тексте — в query (``?...``), в fragment (``#...``),
#: в атрибуте HTML-страницы. Кавычки и угловые скобки — границы значения.
_PARAM = r"[?&#]{name}=([^&\s#'\"<>]+)"
_TOKEN_IN_TEXT = re.compile(_PARAM.format(name="access_token"), re.IGNORECASE)
_CODE_IN_TEXT = re.compile(_PARAM.format(name="code"), re.IGNORECASE)
#: Токен VK начинается с ``vk1.`` — ловим его в любом месте строки.
_RAW_TOKEN = re.compile(r"vk1\.[A-Za-z0-9._~+/=-]{20,}")


class AuthError(RuntimeError):
    """Не удалось получить токен (нет secret, VK вернул ошибку, пустой ввод)."""


@dataclass(frozen=True)
class UserInput:
    """Результат разбора того, что пользователь вставил в консоль."""

    kind: str  # "token" | "code"
    value: str


def build_authorize_url() -> str:
    """Ссылка, по которой пользователь подтверждает доступ приложения."""
    params = {
        "client_id": config.CLIENT_ID,
        "scope": ",".join(config.SCOPES),
        "redirect_uri": config.REDIRECT_URI,
        "display": "page",
        # Без client_secret обменять code нечем — сразу просим токен.
        "response_type": "code" if config.CLIENT_SECRET else "token",
        "v": config.API_VERSION,
    }
    return f"{config.AUTHORIZE_URL}?{urlencode(params)}"


def interpret(raw: str) -> UserInput:
    """Разобрать строку из консоли в токен или одноразовый ``code``.

    Принимается всё, что реально копируют из браузера:

    * ``vk1.a....`` — готовый токен;
    * ссылка целиком, включая фрагмент: ``#access_token=...`` или ``#code=...``;
    * ``?code=...`` из адресной строки;
    * кусок HTML/разметки, где встречается токен (``href="...#access_token=..."``).
    """
    text = (raw or "").strip()
    if not text:
        raise AuthError("Пустой ввод — вставь ссылку из адресной строки, code или access_token.")

    # 1. Готовый токен в любом месте строки: ссылка, HTML, просто текст.
    match = _RAW_TOKEN.search(text)
    if match:
        return UserInput("token", match.group(0))

    # 2. Токен без префикса vk1., но явно названный access_token (старый формат).
    match = _TOKEN_IN_TEXT.search(text)
    if match:
        return UserInput("token", unquote(match.group(1)))

    # 3. Одноразовый code — и в query (?code=...), и во фрагменте (#code=...).
    match = _CODE_IN_TEXT.search(text)
    if match:
        return UserInput("code", unquote(match.group(1)))

    # 4. Строка без разметки: длинный токен без пробелов либо code.
    if len(text) >= 64 and " " not in text and "<" not in text:
        return UserInput("token", text)

    return UserInput("code", text)


def exchange_code(code: str, session: requests.Session | None = None) -> str:
    """Обменять короткий code на access_token (шаг 2 OAuth)."""
    if not config.CLIENT_SECRET:
        raise AuthError(
            "Для обмена code нужен client_secret: задай переменную окружения "
            "VK_CLIENT_SECRET или передай готовый access_token."
        )

    http = session or requests.Session()
    try:
        response = http.get(
            config.TOKEN_URL,
            params={
                "client_id": config.CLIENT_ID,
                "client_secret": config.CLIENT_SECRET,
                "redirect_uri": config.REDIRECT_URI,
                "code": code.strip(),
            },
            timeout=config.REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        # from None: в исходном исключении есть URL с client_secret.
        raise AuthError(f"Ошибка запроса при обмене code: {redact(exc)}") from None
    except ValueError as exc:
        raise AuthError("VK вернул не-JSON при обмене code.") from exc

    token = payload.get("access_token")
    if not token:
        reason = payload.get("error_description") or payload.get("error") or payload
        raise AuthError(f"VK не выдал токен: {reason}")
    return str(token)


def get_token(
    prompt: Callable[[str], str] = input,
    out: HtmlOut = print,
    session: requests.Session | None = None,
    attempts: int = 3,
) -> str:
    """Получить токен: из ``VK_TOKEN`` или спросив пользователя в консоли."""
    env_token = (os.environ.get("VK_TOKEN") or "").strip()
    if env_token:
        out("Использую токен из переменной окружения VK_TOKEN.")
        return env_token

    out("1. Открой ссылку в браузере и разреши доступ приложению:")
    out(build_authorize_url())
    out("   После подтверждения браузер уйдёт на oauth.vk.ru/blank.html")
    kind = "code" if config.CLIENT_SECRET else "access_token"
    out(f"   (например, https://oauth.vk.ru/blank.html#{kind}=XXXX).")
    out("   Скопируй адрес из адресной строки целиком — код или токен найдём сами.")

    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            raw = prompt("2. Вставь ссылку из адресной строки (или code/access_token): ")
        except EOFError:
            raise AuthError("Нет ввода из консоли: задай VK_TOKEN или передай --token.") from None
        try:
            parsed = interpret(raw)
            if parsed.kind == "token":
                return parsed.value
            return exchange_code(parsed.value, session)
        except AuthError as exc:
            last_error = exc
            out(f"   Не получилось ({exc}). Попытка {attempt} из {attempts}.")

    raise AuthError(f"Токен не получен: {last_error}")
