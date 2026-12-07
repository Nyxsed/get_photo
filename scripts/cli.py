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
from .archive_import import ArchiveStats, import_archive
from .downloader import PhotoDownloader
from .link_import import LinkStats, import_links
from .mover import move_files
from .state import StateError, StateStore
from .tg_client import TelegramError, TelegramSession
from .tg_sync import MediaDownloader, fetch_saved_media
from .sync import SyncStats, fetch_saved_photos

log = logging.getLogger(__name__)


#: Порядок пунктов меню.
SOURCES = ("links", "archive", "vk", "telegram")
#: Что качать без опции ``--source`` и без консоли (планировщик, CI).
DEFAULT_SOURCES = ("links", "archive", "vk")
SOURCE_TITLES = {
    "links": "links — JSON-выгрузки PostScan",
    "archive": "архив — HTML-архив лайков VK",
    "vk": "VK — альбом «Сохранённые фото»",
    "telegram": "Telegram — «Избранное»",
}


def available_sources(links_dir: Path, archive_dir: Path) -> list[str]:
    """Источники, из которых есть что качать: links и архив — только с файлами."""
    has_files = {
        "links": any(Path(links_dir).glob("*.json")),
        "archive": any(Path(archive_dir).glob("likes*.html")),
    }
    return [name for name in SOURCES if has_files.get(name, True)]


def ask_sources(available: list[str]) -> list[str]:
    """Меню выбора: номера через запятую или пробел, Enter — всё."""
    print("Откуда качать?")
    for number, name in enumerate(available, 1):
        print(f"  {number}. {SOURCE_TITLES[name]}")
    while True:
        answer = input("Номера через запятую (Enter — всё): ")
        parts = answer.replace(",", " ").split()
        if not parts:
            return list(available)
        valid = {str(number): name for number, name in enumerate(available, 1)}
        if all(part in valid for part in parts):
            chosen = {valid[part] for part in parts}
            return [name for name in available if name in chosen]
        print(f"Нужны номера от 1 до {len(available)}.")


def _select_sources(args: argparse.Namespace) -> list[str]:
    """Выбранные источники, без links и архива, в которых нет файлов."""
    available = available_sources(args.links_dir, args.archive_dir)
    if args.no_links and "links" in available:
        available.remove("links")
    if args.no_archive and "archive" in available:
        available.remove("archive")

    if args.source is None:
        if sys.stdin and sys.stdin.isatty():
            return ask_sources(available)
        return [name for name in available if name in DEFAULT_SOURCES]

    for name in args.source:
        if name not in available:
            log.warning("Источник %s пропущен: нет файлов или отключён.", name)
    return [name for name in available if name in args.source]


def _page_size(raw: str) -> int:
    value = int(raw)
    if not 1 <= value <= 50:
        raise argparse.ArgumentTypeError("страница photos.get: от 1 до 50")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="get_photo",
        description="Скачивает фото из VK, JSON-выгрузок PostScan и HTML-архива лайков, "
                    "фото и видео из «Избранного» Telegram.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--source", nargs="+", choices=SOURCES, default=None,
                        help="откуда качать, можно несколько; без опции спросит в консоли "
                             "(без консоли — links, archive, vk)")
    parser.add_argument("--images-dir", type=Path, default=None,
                        help=f"куда складывать файлы (vk: {config.IMAGES_DIR}, telegram: {config.TG_MEDIA_DIR})")
    parser.add_argument("--links-dir", type=Path, default=config.LINKS_DIR,
                        help="папка с JSON-выгрузками PostScan: их картинки качаются дополнительно "
                             f"по urlBig, обработанные JSON удаляются (только vk; {config.LINKS_DIR})")
    parser.add_argument("--no-links", action="store_true",
                        help="не обрабатывать JSON-выгрузки из папки ссылок (только vk)")
    parser.add_argument("--archive-dir", type=Path, default=config.ARCHIVE_PHOTO_DIR,
                        help="папка с HTML-архивом лайков (likes*.html); после успешной "
                             "обработки удаляется, отсутствие — шаг пропускается "
                             f"(только vk; {config.ARCHIVE_PHOTO_DIR})")
    parser.add_argument("--no-archive", action="store_true",
                        help="не обрабатывать HTML-архив лайков (только vk)")
    parser.add_argument("--state-file", type=Path, default=None,
                        help=f"журнал уже скачанного — источник правды; удали его, чтобы перекачать всё "
                             f"(vk: {config.STATE_FILE}, telegram: {config.TG_STATE_FILE})")
    parser.add_argument("--limit", type=int, default=0, metavar="N",
                        help="скачать не больше N новых фото (0 — без ограничения)")
    parser.add_argument("--max-pages", type=int, default=0, metavar="N",
                        help="максимум страниц API (0 — до конца списка; только vk)")
    parser.add_argument("--page-size", type=_page_size, default=config.PAGE_SIZE,
                        help="размер страницы API (только vk)")
    parser.add_argument("--stop-after-known", type=int, default=1, metavar="N",
                        help="остановиться на N-м известном фото подряд (1 — сразу, 0 — пройти всё)")
    parser.add_argument("--full-scan", action="store_true",
                        help="пройти весь список, не останавливаясь на уже скачанных фото")
    parser.add_argument("--retry-deferred", action="store_true",
                        help="снова попробовать отложенные фото (пройти весь список)")
    parser.add_argument("--dry-run", action="store_true",
                        help="ничего не скачивать, только показать план")
    parser.add_argument("--no-open", action="store_true",
                        help="не открывать папку с фото в проводнике после загрузки и не предлагать перенос")
    parser.add_argument("--token", default=None,
                        help="готовый access_token VK (иначе VK_TOKEN или запрос в консоли)")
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


def _offer_move(directory: Path) -> bool:
    """Спросить о переносе файлов в ``MOVE_DIR`` / ``MOVE_VIDEO_DIR``; False — не удался."""
    # Без консоли (планировщик, CI) спрашивать некого.
    if not (config.MOVE_DIR or config.MOVE_VIDEO_DIR) or not sys.stdin or not sys.stdin.isatty():
        return True
    target = Path(config.MOVE_DIR) if config.MOVE_DIR else None
    video_target = Path(config.MOVE_VIDEO_DIR) if config.MOVE_VIDEO_DIR else None
    places = [str(target)] if target else []
    if video_target:
        places.append(f"видео — в {video_target}")
    question = f"Переносить в {', '.join(places)}?" if target else f"Переносить {places[0]}?"
    try:
        answer = input(f"{question} [y/N]: ")
    except (EOFError, KeyboardInterrupt):
        print()
        return True
    if answer.strip().lower() not in ("y", "yes", "д", "да"):
        return True

    try:
        moved, failed = move_files(directory, target, video_target)
    except OSError as exc:
        log.error("Не удалось перенести файлы: %s", exc)
        return False
    log.info("Перенесено файлов: %s, ошибок: %s", moved, failed)
    return failed == 0


def _import_links(args: argparse.Namespace, downloader: PhotoDownloader,
                  state: StateStore) -> LinkStats:
    """Обработать JSON-выгрузки (если не отключены) и записать итог в лог."""
    if args.no_links:
        return LinkStats()
    log.info("Папка JSON-выгрузок: %s", args.links_dir)
    links = import_links(downloader, state, args.links_dir, dry_run=args.dry_run)
    if links.files:
        log.info("JSON-выгрузки: %s", links.summary())
    return links


def _import_archive(args: argparse.Namespace, downloader: PhotoDownloader,
                    state: StateStore, client: VkClient | None) -> ArchiveStats:
    """Обработать HTML-архив лайков (если есть папка и не отключено)."""
    if args.no_archive:
        return ArchiveStats()
    if client is None:
        log.warning("Архив лайков не обработан: нет клиента VK (токен недоступен).")
        return ArchiveStats()
    log.info("Папка архива лайков: %s", args.archive_dir)
    archive = import_archive(
        downloader, state, client, args.archive_dir,
        dry_run=args.dry_run, retry_deferred=args.retry_deferred,
    )
    if archive.files:
        log.info("Архив лайков: %s", archive.summary())
    return archive


def _run(args: argparse.Namespace) -> tuple[SyncStats, ArchiveStats, LinkStats, Path, StateStore]:
    """Выполнить обход выбранного источника: статистика, папка и журнал.

    Сбой VK-этапа (токен, API, сеть) не мешает дополнительным источникам:
    архив лайков и JSON-выгрузки обрабатываются в любом случае (архиву нужен
    токен — без него он пропускается), а исключение уходит наверх уже после
    них. Ctrl+C прерывает всё сразу.
    """
    sources = args.source or DEFAULT_SOURCES
    telegram = "telegram" in sources
    images_dir = args.images_dir or (config.TG_MEDIA_DIR if telegram else config.IMAGES_DIR)
    state_file = args.state_file or (config.TG_STATE_FILE if telegram else config.STATE_FILE)
    state = StateStore(state_file)
    stop_after_known = 0 if args.full_scan else args.stop_after_known
    archive = ArchiveStats()
    links = LinkStats()

    log.info("Журнал: %s (%s записей)", state.path, len(state))
    log.info("Папка: %s", images_dir)

    if telegram:
        with TelegramSession() as session:
            downloader = MediaDownloader(images_dir, session.fetch)
            stats = fetch_saved_media(
                session.iter_media(), downloader, state,
                limit=args.limit, stop_after_known=stop_after_known,
                dry_run=args.dry_run, retry_deferred=args.retry_deferred,
            )
        return stats, archive, links, downloader.directory, state

    downloader = PhotoDownloader(images_dir)
    stats = SyncStats()
    client: VkClient | None = None
    failure: BaseException | None = None
    try:
        if "vk" in sources or "archive" in sources:
            client = VkClient(args.token or auth.get_token())
        if "vk" in sources:
            stats = fetch_saved_photos(
                client=client,
                downloader=downloader,
                state=state,
                page_size=args.page_size,
                max_pages=args.max_pages,
                limit=args.limit,
                stop_after_known=stop_after_known,
                dry_run=args.dry_run,
                retry_deferred=args.retry_deferred,
            )
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # дополнительные источники надо обработать, даже если VK упал
        failure = exc

    if failure is not None:
        log.warning("VK-этап завершился ошибкой — всё равно обрабатываю архив лайков и JSON-выгрузки.")
    try:
        if "archive" in sources:
            archive = _import_archive(args, downloader, state, client)
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # не затираем исходную ошибку VK и идём к JSON
        log.error("Архив лайков обработать не удалось: %s", exc)
        if failure is None:
            failure = exc

    try:
        if "links" in sources:
            links = _import_links(args, downloader, state)
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # не затираем исходную ошибку VK
        if failure is None:
            raise
        log.error("JSON-выгрузки обработать не удалось: %s", exc)

    if failure is not None:
        raise failure
    return stats, archive, links, downloader.directory, state


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)

    if args.limit < 0 or args.max_pages < 0 or args.stop_after_known < 0:
        log.error("Отрицательные значения в --limit/--max-pages/--stop-after-known недопустимы.")
        return 2

    try:
        sources = _select_sources(args)
    except (EOFError, KeyboardInterrupt):
        log.error("Прервано пользователем.")
        return 130
    if not sources:
        log.warning("Качать нечего.")
        return 0

    groups = [[name for name in sources if name != "telegram"]]
    if "telegram" in sources:
        groups.append(["telegram"])
    groups = [group for group in groups if group]

    result = 0
    for group in groups:
        options = argparse.Namespace(**{**vars(args), "source": group})
        # Свои папка и журнал из командной строки — только для первой группы:
        # VK и Telegram не должны писать в один журнал.
        if group == ["telegram"] and len(groups) > 1:
            options.images_dir = options.state_file = None
        code = _run_group(options)
        if code == 130:
            return code
        result = max(result, code)
    return result


def _run_group(args: argparse.Namespace) -> int:
    """Скачать одну группу источников, вывести итог и вернуть код возврата."""
    try:
        stats, archive, links, directory, state = _run(args)
    except KeyboardInterrupt:
        log.error("Прервано пользователем.")
        return 130
    except auth.AuthError as exc:
        log.error("Авторизация не удалась: %s", exc)
        return 1
    except TelegramError as exc:
        log.error("Telegram: %s", exc)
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
    if stats.failures or archive.failures:
        log.warning("Первые ошибки:")
        for message in (stats.failures + archive.failures)[:10]:
            log.warning("  - %s", message)
    if links.kept:
        log.warning("JSON-выгрузки с ошибками оставлены в %s — повтор при следующем запуске.",
                    args.links_dir)
    # При --dry-run счётчик downloaded растёт, хотя файлы не скачиваются.
    if (stats.downloaded or archive.downloaded or links.downloaded) \
            and not args.dry_run and not args.no_open:
        _open_folder(directory)
        if not _offer_move(directory):
            return 1
    return 0 if stats.failed == 0 and archive.failed == 0 and links.failed == 0 else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
