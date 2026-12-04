"""Получение access_token VK.

Есть два режима (``VK_AUTH_FLOW``):

* ``legacy`` (по умолчанию) — Implicit Flow старого Standalone-приложения
  (``https://oauth.vk.ru/authorize``). Возвращает ``vk1``-токен, который умеет
  вызывать методы VK API, включая ``fave.getPhotos``;
* ``vkid`` — OAuth 2.0 + PKCE сервиса VK ID (``https://id.vk.ru``). Возвращает
  ``vk2``-токен: он годится только для входа, методы VK API им недоступны.

В режиме ``vkid``:

1. генерируются ``code_verifier``, ``code_challenge`` и ``state``;
2. пользователь открывает ссылку, подтверждает доступ и возвращается на
   доверенный ``redirect_uri``;
3. из адресной строки берутся ``code``, ``device_id`` и ``state``;
4. ``code`` меняется на ``access_token`` вместе с ``code_verifier``.

Токен запрашивается при каждом запуске и **никуда не сохраняется** —
ни в token.json, ни в кеш на диске. Это упрощает жизнь: украденный файл с
токеном больше не лежит рядом со скриптом.

Поддерживаются любые варианты ввода во время запуска:

1. готовый токен (``vk1.a...`` / ``vk2.a...``) — сохраняется только в памяти;
2. полная ссылка из адресной строки — ``?code=...&device_id=...``,
   ``#access_token=...``, а также ``payload=...`` (JSON от VK ID SDK);
3. фрагмент HTML-страницы, где встречается такой токен;
4. короткий ``code`` — но без ``device_id`` обменять его нельзя, поэтому
   лучше копировать адрес целиком.

Плюс переменная окружения ``VK_TOKEN`` для неинтерактивного запуска (CI, cron).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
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
_DEVICE_IN_TEXT = re.compile(_PARAM.format(name="device_id"), re.IGNORECASE)
_STATE_IN_TEXT = re.compile(_PARAM.format(name="state"), re.IGNORECASE)
_PAYLOAD_IN_TEXT = re.compile(_PARAM.format(name="payload"), re.IGNORECASE)
#: Токен VK начинается с ``vk1.`` или ``vk2.`` — ловим его в любом месте строки.
_RAW_TOKEN = re.compile(r"vk[12]\.[A-Za-z0-9._~+/=-]{20,}")


class AuthError(RuntimeError):
    """Не удалось получить токен (нет ввода, VK вернул ошибку, пустой ввод)."""


@dataclass(frozen=True)
class UserInput:
    """Результат разбора того, что пользователь вставил в консоль."""

    kind: str  # "token" | "code"
    value: str
    device_id: str = ""
    state: str = ""


def generate_pkce() -> tuple[str, str]:
    """Вернуть пару ``(code_verifier, code_challenge)`` по RFC 7636 (S256)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def generate_state() -> str:
    """Случайная строка состояния: VK ID требует не короче 32 символов."""
    return secrets.token_urlsafe(24)


def using_vkid() -> bool:
    """Выбран ли VK ID PKCE-режим (``VK_AUTH_FLOW=vkid``)."""
    return config.AUTH_FLOW == "vkid"


def build_authorize_url(code_challenge: str = "", state: str = "") -> str:
    """Ссылка, по которой пользователь подтверждает доступ приложению."""
    if using_vkid():
        params = {
            "response_type": "code",
            "client_id": config.CLIENT_ID,
            # offline — право только старого OAuth, в VK ID его нет.
            "scope": " ".join(s for s in config.SCOPES if s != "offline"),
            "redirect_uri": config.REDIRECT_URI,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{config.VKID_AUTHORIZE_URL}?{urlencode(params)}"

    # Legacy Implicit Flow: токен приходит сразу во фрагменте адреса.
    params = {
        "client_id": config.CLIENT_ID,
        "scope": ",".join(config.SCOPES),
        "redirect_uri": config.REDIRECT_URI,
        "display": "page",
        "response_type": "code" if config.CLIENT_SECRET else "token",
        "v": config.API_VERSION,
    }
    return f"{config.AUTHORIZE_URL}?{urlencode(params)}"


def _extract(text: str, pattern: re.Pattern[str]) -> str:
    match = pattern.search(text)
    return unquote(match.group(1)) if match else ""


def _from_payload(text: str) -> UserInput | None:
    """Разобрать ``payload`` — URL-encoded JSON, который возвращает VK ID SDK."""
    raw = _extract(text, _PAYLOAD_IN_TEXT)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("code"):
        return None
    return UserInput(
        "code",
        str(data["code"]),
        str(data.get("device_id") or ""),
        str(data.get("state") or ""),
    )


def interpret(raw: str) -> UserInput:
    """Разобрать строку из консоли в токен или одноразовый ``code``.

    Принимается всё, что реально копируют из браузера:

    * ``vk1.a....`` / ``vk2.a....`` — готовый токен;
    * ссылка целиком, включая query и фрагмент;
    * ``payload`` от VK ID SDK;
    * кусок HTML/разметки, где встречается токен или код.
    """
    text = (raw or "").strip()
    if not text:
        raise AuthError("Пустой ввод — вставь ссылку из адресной строки, code или access_token.")

    # 1. Готовый токен в любом месте строки: ссылка, HTML, просто текст.
    match = _RAW_TOKEN.search(text)
    if match:
        return UserInput("token", match.group(0))

    # 2. Токен без префикса vk1./vk2., но явно названный access_token.
    token = _extract(text, _TOKEN_IN_TEXT)
    if token:
        return UserInput("token", token)

    # 3. payload от VK ID SDK: JSON внутри URL-encoded параметра.
    payload = _from_payload(text)
    if payload:
        return payload

    # 4. Одноразовый code — и в query (?code=...), и во фрагменте (#code=...).
    code = _extract(text, _CODE_IN_TEXT)
    if code:
        return UserInput(
            "code",
            code,
            _extract(text, _DEVICE_IN_TEXT),
            _extract(text, _STATE_IN_TEXT),
        )

    # 5. Строка без разметки: длинный токен без пробелов либо code.
    if len(text) >= 64 and " " not in text and "<" not in text:
        return UserInput("token", text)

    return UserInput("code", text)


def exchange_code(
    code: str,
    *,
    device_id: str = "",
    code_verifier: str = "",
    state: str = "",
    session: requests.Session | None = None,
) -> str:
    """Обменять короткий code на access_token (шаг 2 OAuth)."""
    if not using_vkid():
        return _exchange_legacy(code, session)
    return _exchange_vkid(
        code,
        device_id=device_id,
        code_verifier=code_verifier,
        state=state,
        session=session,
    )


def _exchange_legacy(code: str, session: requests.Session | None) -> str:
    """Authorization Code Flow старого Standalone-приложения."""
    if not config.CLIENT_SECRET:
        raise AuthError(
            "Для обмена code нужен client_secret: задай переменную окружения "
            "VK_CLIENT_SECRET или вставь готовый access_token."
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


def _exchange_vkid(
    code: str,
    *,
    device_id: str,
    code_verifier: str,
    state: str,
    session: requests.Session | None,
) -> str:
    """Обмен code в сервисе VK ID (PKCE)."""
    if not device_id:
        raise AuthError(
            "В ссылке нет device_id — скопируй адрес из адресной строки целиком "
            "(он выглядит как https://oauth.vk.ru/blank.html?code=...&device_id=...&state=...)."
        )

    form = {
        "grant_type": "authorization_code",
        "code": code.strip(),
        "code_verifier": code_verifier,
        "client_id": config.CLIENT_ID,
        "device_id": device_id,
        "redirect_uri": config.REDIRECT_URI,
        "state": state,
    }
    # Конфиденциальное приложение обязано прислать сервисный ключ.
    if config.CLIENT_SECRET:
        form["service_token"] = config.CLIENT_SECRET

    http = session or requests.Session()
    try:
        response = http.post(
            config.VKID_TOKEN_URL,
            data=form,
            timeout=config.REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        # from None: в исходном исключении есть URL с секретами.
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

    if not using_vkid():
        out("1. Открой ссылку в браузере и разреши доступ приложению:")
        out(build_authorize_url())
        out(f"   После подтверждения браузер уйдёт на {config.REDIRECT_URI}")
        kind = "code" if config.CLIENT_SECRET else "access_token"
        out(f"   (например, {config.REDIRECT_URI}#{kind}=XXXX).")
        out("   Скопируй адрес из адресной строки целиком — токен или код найдём сами.")
        return _ask(prompt, out, session, attempts)

    verifier, challenge = generate_pkce()
    state = generate_state()

    out("1. Открой ссылку в браузере и разреши доступ приложению:")
    out(build_authorize_url(challenge, state))
    out(f"   После подтверждения браузер уйдёт на {config.REDIRECT_URI}")
    out("   Скопируй адрес из адресной строки целиком — code, device_id и state найдём сами.")
    return _ask(prompt, out, session, attempts, verifier=verifier, state=state)


def _ask(
    prompt: Callable[[str], str],
    out: HtmlOut,
    session: requests.Session | None,
    attempts: int,
    *,
    verifier: str = "",
    state: str = "",
) -> str:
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
            if state and parsed.state and parsed.state != state:
                raise AuthError("state не совпал: ссылка получена не для этого запуска.")
            return exchange_code(
                parsed.value,
                device_id=parsed.device_id,
                code_verifier=verifier,
                state=state,
                session=session,
            )
        except AuthError as exc:
            last_error = exc
            out(f"   Не получилось ({exc}). Попытка {attempt} из {attempts}.")

    raise AuthError(f"Токен не получен: {last_error}")
