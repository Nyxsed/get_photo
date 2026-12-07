"""Проверки Telegram-части без сети и без входа в аккаунт."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import cli  # noqa: E402
from scripts.auth import AuthError  # noqa: E402
from scripts.downloader import DownloadError  # noqa: E402
from scripts.mover import move_files  # noqa: E402
from scripts.state import StateStore  # noqa: E402
from scripts.tg_client import MediaItem, TelegramSession, classify  # noqa: E402
from scripts.tg_sync import MediaDownloader, fetch_saved_media  # noqa: E402


def _msg(msg_id: int, photo: bool = False, mime: str = "", ext: str | None = None, size: int = 0):
    file = SimpleNamespace(mime_type=mime or ("image/jpeg" if photo else None), ext=ext, size=size)
    return SimpleNamespace(id=msg_id, photo=object() if photo else None, file=file)


class ClassifyTests(unittest.TestCase):
    def test_photo(self) -> None:
        item = classify(_msg(5, photo=True, ext=".jpg"))
        self.assertEqual((item.key, item.kind, item.ext, item.size), ("5", "photo", ".jpg", 0))

    def test_video_keeps_size_and_ext(self) -> None:
        item = classify(_msg(6, mime="video/mp4", ext=".mp4", size=1000))
        self.assertEqual((item.kind, item.ext, item.size), ("video", ".mp4", 1000))

    def test_image_sent_as_file_is_photo(self) -> None:
        self.assertEqual(classify(_msg(7, mime="image/png", ext=".png", size=10)).kind, "photo")

    def test_fallback_extension(self) -> None:
        self.assertEqual(classify(_msg(8, mime="video/x-weird")).ext, ".mp4")

    def test_other_files_and_text_skipped(self) -> None:
        self.assertIsNone(classify(_msg(9, mime="application/pdf")))
        self.assertIsNone(classify(SimpleNamespace(id=10, photo=None, file=None)))


def _item(n: int, size: int = 0, kind: str = "photo", ext: str = ".jpg") -> MediaItem:
    return MediaItem(key=str(n), kind=kind, ext=ext, size=size)


class FakeFetch:
    """Пишет заданные байты; ``fail`` — очередь исключений по порядку вызовов."""

    def __init__(self, data: bytes = b"data", fail: list | None = None) -> None:
        self.data = data
        self.fail = list(fail or [])
        self.calls: list[str] = []

    def __call__(self, item, handle) -> None:
        self.calls.append(item.key)
        if self.fail:
            error = self.fail.pop(0)
            if error is not None:
                raise error
        handle.write(self.data)


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = StateStore(self.root / "data" / "tg.json")
        patcher = mock.patch("scripts.tg_sync.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_sync(self, items, fetch=None, **kwargs):
        fetch = fetch or FakeFetch()
        downloader = MediaDownloader(self.root / "media", fetch)
        return fetch_saved_media(iter(items), downloader, self.state, **kwargs), fetch


class MediaDownloaderTests(TempCase):
    def test_writes_final_file_without_part(self) -> None:
        downloader = MediaDownloader(self.root / "m", FakeFetch(b"abc"))
        path = downloader.download(_item(1, size=3, kind="video", ext=".mp4"))
        self.assertEqual(path.name, "1.mp4")
        self.assertEqual(path.read_bytes(), b"abc")
        self.assertEqual(list((self.root / "m").glob("*.part")), [])

    def test_size_mismatch_retries_then_fails(self) -> None:
        fetch = FakeFetch(b"ab")
        downloader = MediaDownloader(self.root / "m", fetch, max_retries=2)
        with self.assertRaises(DownloadError) as ctx:
            downloader.download(_item(1, size=5))
        self.assertTrue(ctx.exception.photo_fault)
        self.assertEqual(len(fetch.calls), 3)
        self.assertEqual(list((self.root / "m").iterdir()), [])

    def test_network_error_retried_then_ok(self) -> None:
        fetch = FakeFetch(fail=[DownloadError("net", retryable=True), None])
        path = MediaDownloader(self.root / "m", fetch).download(_item(2))
        self.assertTrue(path.exists())
        self.assertEqual(len(fetch.calls), 2)

    def test_rpc_error_not_retried(self) -> None:
        fetch = FakeFetch(fail=[DownloadError("gone", photo_fault=True)])
        with self.assertRaises(DownloadError):
            MediaDownloader(self.root / "m", fetch).download(_item(3))
        self.assertEqual(len(fetch.calls), 1)

    def test_empty_file_is_photo_fault(self) -> None:
        with self.assertRaises(DownloadError) as ctx:
            MediaDownloader(self.root / "m", FakeFetch(b""), max_retries=0).download(_item(4))
        self.assertTrue(ctx.exception.photo_fault)


class SyncTests(TempCase):
    def test_downloads_and_journals(self) -> None:
        stats, _ = self.run_sync([_item(3), _item(2), _item(1)])
        self.assertEqual(stats.downloaded, 3)
        self.assertEqual(self.state.load(), {"1", "2", "3"})
        self.assertFalse(self.state.is_incomplete())

    def test_stops_on_first_known_without_reading_rest(self) -> None:
        self.state.add("2")
        consumed: list[str] = []

        def items():
            for n in (3, 2, 1):
                consumed.append(str(n))
                yield _item(n)

        downloader = MediaDownloader(self.root / "media", FakeFetch())
        stats = fetch_saved_media(items(), downloader, self.state)
        self.assertEqual((stats.downloaded, stats.skipped), (1, 1))
        self.assertEqual(consumed, ["3", "2"])
        self.assertFalse(self.state.is_incomplete())

    def test_full_scan_goes_past_known(self) -> None:
        self.state.add("2")
        stats, _ = self.run_sync([_item(3), _item(2), _item(1)], stop_after_known=0)
        self.assertEqual((stats.downloaded, stats.skipped), (2, 1))

    def test_limit_leaves_incomplete_marker(self) -> None:
        stats, _ = self.run_sync([_item(3), _item(2), _item(1)], limit=1)
        self.assertEqual(stats.downloaded, 1)
        self.assertTrue(self.state.is_incomplete())
        # Следующий запуск обязан пройти мимо известного 3 и забрать остальное.
        stats, _ = self.run_sync([_item(3), _item(2), _item(1)])
        self.assertEqual(stats.downloaded, 2)
        self.assertFalse(self.state.is_incomplete())

    def test_failure_keeps_marker_and_counts(self) -> None:
        fetch = FakeFetch(fail=[DownloadError("gone", photo_fault=True)])
        stats, _ = self.run_sync([_item(2), _item(1)], fetch)
        self.assertEqual((stats.downloaded, stats.failed), (1, 1))
        self.assertEqual(self.state.load_failures(), {"2": 1})
        self.assertTrue(self.state.is_incomplete())

    def test_defers_after_repeated_failures(self) -> None:
        for _ in range(3):
            self.state = StateStore(self.root / "data" / "tg.json")
            self.run_sync([_item(1)], FakeFetch(fail=[DownloadError("x", photo_fault=True)]))
        self.state = StateStore(self.root / "data" / "tg.json")
        stats, fetch = self.run_sync([_item(1)])
        self.assertEqual((stats.deferred, fetch.calls), (1, []))
        self.assertFalse(self.state.is_incomplete())

    def test_dry_run_changes_nothing(self) -> None:
        stats, fetch = self.run_sync([_item(1)], dry_run=True)
        self.assertEqual((stats.downloaded, fetch.calls), (1, []))
        self.assertFalse(self.state.path.exists())
        self.assertFalse(self.state.is_incomplete())

    def test_interrupt_saves_progress(self) -> None:
        def items():
            yield _item(2)
            raise KeyboardInterrupt

        downloader = MediaDownloader(self.root / "media", FakeFetch())
        with self.assertRaises(KeyboardInterrupt):
            fetch_saved_media(items(), downloader, self.state)
        self.assertEqual(StateStore(self.state.path).load(), {"2"})
        self.assertTrue(self.state.is_incomplete())


class SessionConfigTests(unittest.TestCase):
    def test_requires_keys(self) -> None:
        with self.assertRaises(AuthError):
            TelegramSession(api_id="", api_hash="")
        with self.assertRaises(AuthError):
            TelegramSession(api_id="abc", api_hash="hash")


class SourceMenuTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_links_and_archive_need_files(self) -> None:
        self.assertEqual(cli.available_sources(self.root / "l", self.root / "a"), ["vk", "telegram"])
        (self.root / "l").mkdir()
        (self.root / "l" / "x.json").write_text("{}", encoding="utf-8")
        (self.root / "a").mkdir()
        (self.root / "a" / "likes0.html").write_text("", encoding="utf-8")
        self.assertEqual(cli.available_sources(self.root / "l", self.root / "a"), list(cli.SOURCES))

    def test_menu_multiple_choice_after_bad_input(self) -> None:
        with mock.patch("builtins.input", side_effect=["9", "2, 1"]), mock.patch("builtins.print"):
            self.assertEqual(cli.ask_sources(["vk", "telegram"]), ["vk", "telegram"])

    def test_menu_enter_means_all(self) -> None:
        with mock.patch("builtins.input", return_value=""), mock.patch("builtins.print"):
            self.assertEqual(cli.ask_sources(["vk", "telegram"]), ["vk", "telegram"])

    def test_links_only_needs_no_token(self) -> None:
        args = cli.build_parser().parse_args([
            "--source", "links", "--links-dir", str(self.root),
            "--images-dir", str(self.root / "i"), "--state-file", str(self.root / "s.json"),
        ])
        with mock.patch.object(cli.auth, "get_token") as get_token:
            cli._run(args)
        get_token.assert_not_called()


class MoveVideoTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "src"
        self.source.mkdir()
        for name in ("1.jpg", "2.MP4", "3.mp4.part"):
            (self.source / name).write_bytes(b"x")

    def names(self, folder: str) -> list[str]:
        return sorted(path.name for path in (self.root / folder).glob("*"))

    def test_video_goes_to_own_folder(self) -> None:
        self.assertEqual(move_files(self.source, self.root / "img", self.root / "vid"), (2, 0))
        self.assertEqual((self.names("img"), self.names("vid")), (["1.jpg"], ["2.MP4"]))
        self.assertEqual(self.names("src"), ["3.mp4.part"])

    def test_without_video_folder_everything_goes_together(self) -> None:
        self.assertEqual(move_files(self.source, self.root / "img"), (2, 0))
        self.assertEqual(self.names("img"), ["1.jpg", "2.MP4"])

    def test_only_video_folder_leaves_photos(self) -> None:
        self.assertEqual(move_files(self.source, None, self.root / "vid"), (1, 0))
        self.assertEqual(self.names("src"), ["1.jpg", "3.mp4.part"])


if __name__ == "__main__":
    unittest.main()
