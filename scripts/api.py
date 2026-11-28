"""Минимальный клиент VK API поверх requests.

Задачи модуля:

* единая точка формирования запросов (версия, токен, таймауты);
* ретраи с экспоненциальной паузой на сетевых ошибках, 5xx и rate limit;
* понятные исключения вместо ``raise Exception(dict)``;
* никакой мутации словаря аргументов вызывающей стороны.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import requests

from . import config

log = logging.getLogger(__name__)

#: 6 — too many requests per second, 9 — flood control, 10 — internal server error.
RATE_LIMIT_CODES = frozenset({6, 9, 10})
#: 5 — user authorization failed, 15/16/17 — доступ запрещён.
AUTH_ERROR_CODES = frozenset({5, 15, 16, 17})


_SECRET_PARAM = re.compile(r"\b(access_token|client_secret|code)=[^&\s'\"]+")


def redact(text: object) -> str:
    """Скрыть секреты в тексте: ``requests`` кладёт URL с параметрами в ошибки."""
    return _SECRET_PARAM.sub(r"\1=***", str(text))


class VkApiError(RuntimeError):
    """VK ответил полем ``error`` в теле ответа."""

    def __init__(self, code: int | None, message: str, method: str = ""):
        suffix = f" (метод {method})" if method else ""
        super().__init__(f"VK API error {code}: {message}{suffix}")
        self.code = code
        self.message = message
        self.method = method


class VkClient:
    """Обёртка над одним пользовательским токеном."""

    def __init__(
        self,
        token: str,
        version: str = config.API_VERSION,
        timeout: tuple[float, float] = config.REQUEST_TIMEOUT,
        max_retries: int = config.MAX_RETRIES,
        session: requests.Session | None = None,
    ) -> None:
        if not token:
            raise ValueError("Пустой access_token")
        self.token = token
        self.version = version
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = session or requests.Session()

    def call(self, method: str, **params: Any) -> Any:
        """Вызвать метод API и вернуть содержимое ``response``."""
        payload = {key: value for key, value in params.items() if value is not None}
        payload["access_token"] = self.token
        payload["v"] = self.version
        url = f"{config.API_BASE}/{method}"

        attempt = 0
        while True:
            attempt += 1
            try:
                # POST: токен уходит в теле запроса и не попадает в URL.
                response = self.session.post(url, data=payload, timeout=self.timeout)
                response.raise_for_status()
                body = response.json()
            except (requests.RequestException, json.JSONDecodeError) as exc:
                if attempt > self.max_retries:
                    raise VkApiError(None, f"сеть/ответ: {redact(exc)}", method) from None
                self._sleep(attempt, f"сетевая ошибка: {redact(exc)}")
                continue

            error = body.get("error")
            if error:
                code = error.get("error_code")
                message = error.get("error_msg", "unknown error")
                if code in RATE_LIMIT_CODES and attempt <= self.max_retries:
                    self._sleep(attempt, f"rate limit (code {code})")
                    continue
                raise VkApiError(code, message, method)

            return body.get("response", {})

    @staticmethod
    def _sleep(attempt: int, reason: str) -> None:
        delay = min(2 ** attempt, 30)
        log.warning("Повтор через %s c: %s", delay, reason)
        time.sleep(delay)
