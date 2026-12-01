"""Командная строка: ``python run.py [опции]`` или ``python -m scripts``."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import requests

from . import __version__, auth, config
from .api import VkApiError, VkClient, redact
from .downloader import PhotoDownloader
from .state import StateError, StateStore
from .sync import fetch_fave_photos

log = logging.getLogger(__name__)


def _page_size(raw: str) -> int:
    value = int(raw)
    if not 1 <= value <= 50:
        raise argparse.ArgumentTypeError("страница fave.getPhotos: от 1 до 50")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vk_get_photo",
        description="Скачивает фотографии из «Избранного» VK в локальную папку.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--images-dir", type=Path, default=config.IMAGES_DIR,
                        help="куда складывать фотографии")
    parser.add_argument("--state-file", type=Path, default=config.STATE_FILE,
                        help="журнал уже скачанных фото — источник правды; удали его, чтобы перекачать всё")
    parser.add_argument("--limit", type=int, default=0, metavar="N",
                        help="скачать не больше N новых фото (0 — без ограничения)")
    parser.add_argument("--max-pages", type=int, default=0, metavar="N",
                        help="максимум страниц API (0 — до конца списка)")
    parser.add_argument("--page-size", type=_page_size, default=config.PAGE_SIZE,
                        help="размер страницы API")
    parser.add_argument("--stop-after-known", type=int, default=1, metavar="N",
                        help="остановиться на N-м известном фото подряд (1 — сразу, 0 — пройти всё)")
    parser.add_argument("--full-scan", action="store_true",
                        help="пройти весь список, не останавливаясь на уже скачанных фото")
    parser.add_argument("--retry-deferred", action="store_true",
                        help="снова попробовать отложенные фото (пройти весь список)")
    parser.add_argument("--dry-run", action="store_true",
                        help="ничего не скачивать, только показать план")
    parser.add_argument("--no-open", action="store_true",
                        help="не открывать папку с фото в проводнике после загрузки")
    parser.add_argument("--token", default=None,
                        help="готовый access_token (иначе VK_TOKEN или запрос в консоли)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="подробный лог")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        stream=sys.stdout,
        force=True,
    )
    # На DEBUG urllib3 пишет URL запроса с параметрами, включая client_secret и code.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _open_folder(directory: Path) -> None:
    """Открыть папку в проводнике Windows; на других системах ничего не делать."""
    if sys.platform != "win32":
        return
    try:
        os.startfile(directory)
    except OSError as exc:
        # Фото уже скачаны: из-за проводника запуск неудачным не считаем.
        log.warning("Не удалось открыть папку %s: %s", directory, exc)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)

    if args.limit < 0 or args.max_pages < 0 or args.stop_after_known < 0:
        log.error("Отрицательные значения в --limit/--max-pages/--stop-after-known недопустимы.")
        return 2

    try:
        token = args.token or auth.get_token()
        client = VkClient(token)
        downloader = PhotoDownloader(args.images_dir)
        state = StateStore(args.state_file)

        log.info("Журнал: %s (%s записей)", state.path, len(state))
        log.info("Папка с фото: %s", downloader.directory)

        stats = fetch_fave_photos(
            client=client,
            downloader=downloader,
            state=state,
            page_size=args.page_size,
            max_pages=args.max_pages,
            limit=args.limit,
            stop_after_known=0 if args.full_scan else args.stop_after_known,
            dry_run=args.dry_run,
            retry_deferred=args.retry_deferred,
        )
    except KeyboardInterrupt:
        log.error("Прервано пользователем.")
        return 130
    except auth.AuthError as exc:
        log.error("Авторизация не удалась: %s", exc)
        return 1
    except VkApiError as exc:
        log.error("%s", exc)
        if exc.code in (5, 15, 16, 17):
            log.error("Похоже, токен недействителен или нет прав — получи новый.")
        return 1
    except requests.RequestException as exc:
        log.error("Сетевая ошибка: %s", redact(exc))
        return 1
    except (StateError, OSError) as exc:
        # Ниже RequestException: он сам является наследником OSError.
        log.error("Ошибка работы с файлами: %s", exc)
        return 1

    log.info("Итог: %s", stats.summary())
    if stats.deferred or stats.failed_deferred:
        log.info("Отложенные фото (счётчик от %s) — в %s",
                 config.DEFER_AFTER_RUNS, state.failures_path)
    if stats.failures:
        log.warning("Первые ошибки:")
        for message in stats.failures[:10]:
            log.warning("  - %s", message)
    # При --dry-run счётчик downloaded растёт, хотя файлы не скачиваются.
    if stats.downloaded and not args.dry_run and not args.no_open:
        _open_folder(downloader.directory)
    return 0 if stats.failed == 0 else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
