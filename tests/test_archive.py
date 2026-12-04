"""Проверки импорта из HTML-архива лайков (``vk_archive/photo``)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.api import VkApiError  # noqa: E402
from scripts.archive_import import _archive_files, import_archive, photo_ids  # noqa: E402
from scripts.state import StateStore  # noqa: E402


def _html(*ids: str) -> str:
    items = "".join(
        f"<div class=\"item\"><div class='item__main'>"
        f"<a href=\"https://vk.ru/photo{pid}\">https://vk.ru/photo{pid}</a>"
        f"</div></div>"
        for pid in ids
    )
    return f"<!DOCTYPE html><html><body>{items}</body></html>"


class FakeClient:
    """Отдаёт фото с одним размером; ``missing`` — id, которых нет в ответе."""

    def __init__(self, missing: set[str] | None = None, errors: dict[str, Exception] | None = None) -> None:
        self.missing = missing or set()
        self.errors = errors or {}
        self.calls: list[str] = []

    def call(self, method: str, **params):
        photo_id = params["photos"]
        self.calls.append(photo_id)
        if photo_id in self.errors:
            raise self.errors[photo_id]
        if photo_id in self.missing:
            return []
        owner, content = photo_id.rsplit("_", 1)
        return [{
            "owner_id": int(owner),
            "id": int(content),
            "sizes": [{"type": "w", "width": 100, "height": 100,
                       "url": f"https://cdn/{content}.jpg"}],
        }]


class FakeDownloader:
    def __init__(self) -> None:
        self.downloaded: list[tuple[str, str]] = []

    def download(self, photo_id: str, url: str) -> None:
        self.downloaded.append((photo_id, url))


class TempArchiveCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / "archive"
        self.archive.mkdir()
        self.state = StateStore(self.root / "state.json")

    def write(self, name: str, *ids: str, encoding: str = "cp1251") -> Path:
        path = self.archive / name
        path.write_bytes(_html(*ids).encode(encoding))
        return path


class ParseTests(unittest.TestCase):
    def test_links_are_taken_in_order_with_signed_owner(self) -> None:
        ids = photo_ids(_html("-1_10", "2_20", "-3_30"))
        self.assertEqual(ids, ["-1_10", "2_20", "-3_30"])

    def test_text_and_href_do_not_duplicate(self) -> None:
        self.assertEqual(photo_ids(_html("-1_10")), ["-1_10"])

    def test_vk_com_and_other_domains(self) -> None:
        html = (
            "<div class='item__main'><a href=\"https://vk.com/photo-1_2\">x</a></div>"
            "<div class='item__main'><a href=\"https://m.vk.ru/photo3_4\">x</a></div>"
            "<div class='item__main'><a href=\"https://example/photo5_6\">x</a></div>"
        )
        self.assertEqual(photo_ids(html), ["-1_2", "3_4"])

    def test_files_are_sorted_numerically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for name in ("likes10.html", "likes2.html", "likes0.html", "likes1.html"):
                (directory / name).write_text("", encoding="utf-8")
            (directory / "other.html").write_text("", encoding="utf-8")
            names = [path.name for path in _archive_files(directory)]
        self.assertEqual(names, ["likes0.html", "likes1.html", "likes2.html", "likes10.html"])


class ImportTests(TempArchiveCase):
    def run_import(self, client: FakeClient | None = None, downloader: FakeDownloader | None = None,
                   **kwargs):
        downloader = downloader or FakeDownloader()
        client = client or FakeClient()
        stats = import_archive(downloader, self.state, client, self.archive, **kwargs)
        return stats, downloader, client

    def test_known_link_stops_the_whole_archive(self) -> None:
        self.state.save({"-1_3"})
        self.write("likes0.html", "-1_1", "-1_2", "-1_3", "-1_4")
        self.write("likes1.html", "-1_5", "-1_6")

        stats, downloader, client = self.run_import()

        # Известная ссылка в likes0 остановила обход: likes1 уже не читается.
        self.assertEqual([pid for pid, _ in downloader.downloaded], ["-1_1", "-1_2"])
        self.assertEqual(client.calls, ["-1_1", "-1_2"])
        self.assertEqual(stats.files, 1)
        self.assertEqual((stats.downloaded, stats.skipped, stats.failed), (2, 1, 0))
        self.assertEqual(self.state.load(), {"-1_1", "-1_2", "-1_3"})

    def test_known_link_in_later_file_stops_there(self) -> None:
        self.state.save({"-1_5"})
        self.write("likes0.html", "-1_1", "-1_2")
        self.write("likes1.html", "-1_3", "-1_4", "-1_5", "-1_6")
        self.write("likes2.html", "-1_7")

        stats, downloader, _ = self.run_import()

        self.assertEqual([pid for pid, _ in downloader.downloaded],
                         ["-1_1", "-1_2", "-1_3", "-1_4"])
        self.assertEqual(stats.files, 2)
        self.assertEqual((stats.downloaded, stats.skipped), (4, 1))
        self.assertEqual(self.state.load(), {"-1_1", "-1_2", "-1_3", "-1_4", "-1_5"})

    def test_known_first_link_downloads_nothing(self) -> None:
        self.state.save({"-1_1"})
        self.write("likes0.html", "-1_1", "-1_2")
        self.write("likes1.html", "-1_3")

        stats, downloader, client = self.run_import()

        self.assertEqual(downloader.downloaded, [])
        self.assertEqual(client.calls, [])
        self.assertEqual((stats.files, stats.downloaded, stats.skipped), (1, 0, 1))

    def test_repeated_link_is_downloaded_once(self) -> None:
        self.write("likes0.html", "-1_1", "-1_1")
        self.write("likes1.html", "-1_1")

        stats, downloader, _ = self.run_import()

        self.assertEqual([pid for pid, _ in downloader.downloaded], ["-1_1"])
        self.assertEqual((stats.downloaded, stats.skipped), (1, 2))

    def test_deferred_photo_is_skipped(self) -> None:
        self.state.record_failure("-1_2")
        self.state.record_failure("-1_2")
        self.state.record_failure("-1_2")
        self.state.save_failures()
        self.write("likes0.html", "-1_1", "-1_2", "-1_3")

        stats, downloader, _ = self.run_import()

        self.assertEqual([pid for pid, _ in downloader.downloaded], ["-1_1", "-1_3"])
        self.assertEqual((stats.deferred, stats.failed), (1, 0))

    def test_retry_deferred_attempts_again(self) -> None:
        self.state.record_failure("-1_2")
        self.state.record_failure("-1_2")
        self.state.record_failure("-1_2")
        self.state.save_failures()
        self.write("likes0.html", "-1_2")

        stats, downloader, _ = self.run_import(retry_deferred=True)

        self.assertEqual([pid for pid, _ in downloader.downloaded], ["-1_2"])
        self.assertEqual(stats.deferred, 0)
        self.assertEqual(self.state.load_failures(), {})

    def test_dry_run_does_not_call_api_or_write_state(self) -> None:
        self.write("likes0.html", "-1_1", "-1_2")

        stats, downloader, client = self.run_import(dry_run=True)

        self.assertEqual(downloader.downloaded, [])
        self.assertEqual(client.calls, [])
        self.assertEqual(stats.downloaded, 2)
        self.assertFalse(self.state.path.exists())

    def test_missing_directory_is_a_noop(self) -> None:
        stats = import_archive(FakeDownloader(), self.state, FakeClient(), self.root / "absent")
        self.assertEqual(stats.files, 0)

    def test_photo_absent_from_response_is_a_failure(self) -> None:
        self.write("likes0.html", "-1_1", "-1_2")
        client = FakeClient(missing={"-1_1"})

        stats, downloader, _ = self.run_import(client)

        self.assertEqual([pid for pid, _ in downloader.downloaded], ["-1_2"])
        self.assertEqual((stats.failed, stats.downloaded), (1, 1))
        self.assertEqual(len(stats.failures), 1)
        self.assertEqual(self.state.load(), {"-1_2"})

    def test_temporary_api_error_is_not_counted_as_photo_fault(self) -> None:
        self.write("likes0.html", "-1_1")
        client = FakeClient(errors={"-1_1": VkApiError(None, "сеть")})

        stats, _, _ = self.run_import(client)

        self.assertEqual(stats.failed, 1)
        self.assertEqual(self.state.load_failures(), {})

    def test_photo_api_error_is_counted(self) -> None:
        self.write("likes0.html", "-1_1")
        client = FakeClient(errors={"-1_1": VkApiError(100, "invalid photo id")})

        stats, _, _ = self.run_import(client)

        self.assertEqual(stats.failed, 1)
        self.assertEqual(self.state.load_failures(), {"-1_1": 1})

    def test_auth_error_stops_the_whole_archive(self) -> None:
        self.write("likes0.html", "-1_1", "-1_2")
        client = FakeClient(errors={"-1_1": VkApiError(5, "invalid access_token")})

        with self.assertRaises(VkApiError):
            self.run_import(client)

        # Прогресс до ошибки не теряется: журнал записан в finally.
        self.assertTrue(self.state.path.exists())

    def test_utf8_html_is_read(self) -> None:
        self.write("likes0.html", "-1_1", encoding="utf-8")

        stats, downloader, _ = self.run_import()

        self.assertEqual(stats.downloaded, 1)
        self.assertEqual(downloader.downloaded[0][0], "-1_1")

    def test_successful_processing_removes_archive(self) -> None:
        self.write("likes0.html", "-1_1")

        self.run_import()

        self.assertFalse(self.archive.exists())

    def test_stop_at_known_also_removes_archive(self) -> None:
        self.state.save({"-1_1"})
        self.write("likes0.html", "-1_1", "-1_2")

        stats, _, _ = self.run_import()

        self.assertEqual((stats.downloaded, stats.skipped), (0, 1))
        self.assertFalse(self.archive.exists())

    def test_default_layout_removes_empty_vk_archive(self) -> None:
        parent = self.root / "vk_archive"
        directory = parent / "photo"
        directory.mkdir(parents=True)
        (directory / "likes0.html").write_bytes(_html("-1_1").encode("cp1251"))

        stats = import_archive(FakeDownloader(), self.state, FakeClient(), directory)

        self.assertEqual(stats.failed, 0)
        self.assertFalse(parent.exists())

    def test_failures_keep_archive_for_retry(self) -> None:
        self.write("likes0.html", "-1_1")
        client = FakeClient(missing={"-1_1"})

        stats, _, _ = self.run_import(client)

        self.assertEqual(stats.failed, 1)
        self.assertTrue(self.archive.exists())

    def test_dry_run_keeps_archive(self) -> None:
        self.write("likes0.html", "-1_1")

        self.run_import(dry_run=True)

        self.assertTrue(self.archive.exists())


if __name__ == "__main__":
    unittest.main()
