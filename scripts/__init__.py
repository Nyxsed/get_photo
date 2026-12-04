"""vk_get_photo — скачивание сохранённых фотографий VK.

Пакет разбит по зонам ответственности:

* :mod:`scripts.config`     — константы и пути (единственное место с настройками);
* :mod:`scripts.auth`       — получение access_token (код → токен) без сохранения на диск;
* :mod:`scripts.api`        — тонкий клиент VK API (таймауты, ретраи, ошибки);
* :mod:`scripts.state`      — журнал уже скачанных фото (data/downloaded.json);
* :mod:`scripts.downloader` — атомарная запись файлов и выбор лучшего размера;
* :mod:`scripts.sync`       — сценарий обхода photos.get (сохранённые фото) и пропуск известных;
* :mod:`scripts.link_import` — картинки из JSON-выгрузок PostScan (``vk_links``) по ``urlBig``;
* :mod:`scripts.archive_import` — фото из HTML-архива лайков (``vk_archive/photo``);
* :mod:`scripts.tg_client`  — «Избранное» Telegram через Telethon (вход, перебор, скачивание);
* :mod:`scripts.tg_sync`    — обход «Избранного» Telegram по той же схеме, что и для VK;
* :mod:`scripts.cli`        — разбор аргументов командной строки и вывод.
"""

__version__ = "2.3.0"

__all__ = ("__version__",)
