"""Быстрые проверки ядра без сети (python -m unittest discover -s tests)."""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import auth, cli  # noqa: E402
from scripts.api import VkApiError, VkClient  # noqa: E402
from scripts.archive_import import ArchiveStats  # noqa: E402
from scripts.downloader import DownloadError, PhotoDownloader, pick_best_size  # noqa: E402
from scripts.link_import import import_links  # noqa: E402
from scripts.state import StateError, StateStore  # noqa: E402
from scripts.sync import SyncStats, fetch_saved_photos  # noqa: E402


class PickBestSizeTests(unittest.TestCase):
    def test_prefers_type_over_area(self) -> None:
        sizes = [
            {"type": "x", "width": 900, "height": 900, "url": "x"},
            {"type": "w", "width": 2560, "height": 2048, "url": "w"},
            {"type": "m", "width": 75, "height": 56, "url": "m"},
        ]
        self.assertEqual(pick_best_size(sizes)["url"], "w")

    def test_unknown_type_falls_back_to_area(self) -> None:
        sizes = [
            {"type": "custom", "width": 10, "height": 10, "url": "small"},
            {"type": "custom", "width": 500, "height": 500, "url": "big"},
        ]
        self.assertEqual(pick_best_size(sizes)["url"], "big")

    def test_empty(self) -> None:
        self.assertIsNone(pick_best_size([]))
        self.assertIsNone(pick_best_size(None))

    def test_skips_entries_without_url(self) -> None:
        sizes = [{"type": "w", "width": 1, "height": 1}, {"type": "s", "width": 2, "height": 2, "url": "u"}]
        self.assertEqual(pick_best_size(sizes)["url"], "u")


class InterpretTests(unittest.TestCase):
    def test_raw_token(self) -> None:
        token = "vk1.a.AB12CD34EF56GH78IJ90KL"
        self.assertEqual(auth.interpret(f"  {token}  "), auth.UserInput("token", token))

    def test_token_in_url(self) -> None:
        parsed = auth.interpret("https://oauth.vk.ru/blank.html#access_token=vk1.a.XYZ&expires_in=0")
        self.assertEqual((parsed.kind, parsed.value), ("token", "vk1.a.XYZ"))

    def test_code_in_query(self) -> None:
        parsed = auth.interpret("https://oauth.vk.ru/blank.html?code=abc123&state=1")
        self.assertEqual((parsed.kind, parsed.value), ("code", "abc123"))

    def test_vk_id_redirect(self) -> None:
        parsed = auth.interpret(
            "https://oauth.vk.ru/blank.html?code=abc123&device_id=dev42&state=STATE123"
        )
        self.assertEqual(
            parsed, auth.UserInput("code", "abc123", "dev42", "STATE123")
        )

    def test_vk_id_payload(self) -> None:
        payload = '{"code":"abc123","state":"STATE123","type":"code_v2","device_id":"dev42"}'
        parsed = auth.interpret(
            "https://oauth.vk.ru/blank.html?payload=" + quote(payload, safe="")
        )
        self.assertEqual(
            parsed, auth.UserInput("code", "abc123", "dev42", "STATE123")
        )

    def test_vk2_token(self) -> None:
        token = "vk2.a.AB12CD34EF56GH78IJ90KL"
        self.assertEqual(auth.interpret(token), auth.UserInput("token", token))

    def test_code_in_fragment(self) -> None:
        """Пример из инструкции: https://oauth.vk.ru/blank.html#code=TOKEN."""
        parsed = auth.interpret("https://oauth.vk.ru/blank.html#code=TOKEN")
        self.assertEqual((parsed.kind, parsed.value), ("code", "TOKEN"))

    def test_html_snippet_with_token(self) -> None:
        page = '<a href="https://oauth.vk.ru/blank.html#access_token=vk1.a.AB12CD34EF56GH78IJ90KL&amp;expires_in=0">vk</a>'
        parsed = auth.interpret(page)
        self.assertEqual((parsed.kind, parsed.value), ("token", "vk1.a.AB12CD34EF56GH78IJ90KL"))

    def test_html_snippet_with_code(self) -> None:
        page = "<script>location.replace('https://oauth.vk.ru/blank.html#code=abc123');</script>"
        parsed = auth.interpret(page)
        self.assertEqual((parsed.kind, parsed.value), ("code", "abc123"))

    def test_bare_code(self) -> None:
        self.assertEqual(auth.interpret("  abc123  ").kind, "code")

    def test_empty_rejected(self) -> None:
        with self.assertRaises(auth.AuthError):
            auth.interpret("   ")


class StateStoreTests(unittest.TestCase):
    def test_roundtrip_and_sorted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "state.json"
            store = StateStore(path)
            self.assertEqual(store.load(), set())
            store.add("-1_2")
            store.add("3_4")
            store.save()
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw, sorted(["-1_2", "3_4"]))
            self.assertEqual(StateStore(path).load(), {"-1_2", "3_4"})

    def test_broken_file_is_moved_aside(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not json", encoding="utf-8")
            store = StateStore(path)
            self.assertEqual(store.load(), set())
            self.assertTrue(path.with_suffix(".json.broken").exists())


class FakeResponse:
    def __init__(self, chunks: list[bytes], status: int = 200) -> None:
        self._chunks = chunks
        self.status_code = status
        self.headers = {"Content-Length": str(sum(map(len, chunks)))}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError("http error")

    def iter_content(self, size: int):
        yield from self._chunks

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


class FakeSession:
    def __init__(self, response) -> None:
        self._response = response

    def get(self, *args, **kwargs):
        return self._response


class DownloaderTests(unittest.TestCase):
    def test_writes_file_and_leaves_no_part(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = FakeSession(FakeResponse([b"abc", b"def"]))
            downloader = PhotoDownloader(Path(tmp), session=session)
            path = downloader.download("-1_2", "http://example/photo.jpg")
            self.assertEqual(path.read_bytes(), b"abcdef")
            self.assertFalse(path.with_name(path.name + ".part").exists())
            self.assertTrue(path.is_file())

    def test_empty_body_raises(self) -> None:
        from scripts.downloader import DownloadError

        with tempfile.TemporaryDirectory() as tmp:
            downloader = PhotoDownloader(
                Path(tmp), session=FakeSession(FakeResponse([])), max_retries=0
            )
            with self.assertRaises(DownloadError):
                downloader.download("-1_3", "http://example/empty.jpg")
            self.assertEqual(list(Path(tmp).iterdir()), [])


class FakeVkClient:
    """Отдаёт заранее заданные страницы photos.get."""

    def __init__(self, pages: list[list[dict]]) -> None:
        self.pages = pages
        self.calls: list[int] = []

    def call(self, method: str, **params):
        self.calls.append(params["offset"])
        index = len(self.calls) - 1
        items = self.pages[index] if index < len(self.pages) else []
        return {"items": items}


class FakeDownloader:
    def __init__(self) -> None:
        self.downloaded: list[str] = []

    def download(self, photo_id: str, url: str) -> None:
        self.downloaded.append(photo_id)


def _photo(owner_id: int, photo_id: int) -> dict:
    return {
        "owner_id": owner_id,
        "id": photo_id,
        "sizes": [{"type": "w", "width": 100, "height": 100, "url": f"http://cdn/{photo_id}.jpg"}],
    }


class SyncTests(unittest.TestCase):
    def test_downloads_everything_on_first_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            client = FakeVkClient([[_photo(1, 1), _photo(1, 2)]])
            downloader = FakeDownloader()

            stats = fetch_saved_photos(client, downloader, state, page_size=2)

            self.assertEqual(downloader.downloaded, ["1_1", "1_2"])
            self.assertEqual(stats.downloaded, 2)
            self.assertEqual(StateStore(Path(tmp) / "state.json").load(), {"1_1", "1_2"})

    def test_stops_at_first_known(self) -> None:
        """Список идёт от новых к старым: дошли до скачанного — дальше не листаем."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = StateStore(path)
            state.save({"1_2"})
            client = FakeVkClient([[_photo(1, 1), _photo(1, 2), _photo(1, 3)]])
            downloader = FakeDownloader()

            stats = fetch_saved_photos(client, downloader, state, page_size=3)

            self.assertEqual(downloader.downloaded, ["1_1"])
            self.assertEqual(stats.skipped, 1)
            self.assertEqual(client.calls, [0])  # вторая страница не запрашивалась
            self.assertEqual(StateStore(path).load(), {"1_1", "1_2"})

    def test_stops_without_extra_page_when_first_item_known(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            state.save({"1_1"})
            client = FakeVkClient([[_photo(1, 1)], [_photo(1, 2)]])
            downloader = FakeDownloader()

            stats = fetch_saved_photos(client, downloader, state, page_size=1)

            self.assertEqual(downloader.downloaded, [])
            self.assertEqual(stats.skipped, 1)
            self.assertEqual(client.calls, [0])

    def test_full_scan_ignores_holes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            state.save({"1_1", "1_2"})
            client = FakeVkClient([[_photo(1, 1), _photo(1, 2), _photo(1, 3)]])
            downloader = FakeDownloader()

            stats = fetch_saved_photos(client, downloader, state, page_size=3, stop_after_known=0)

            self.assertEqual(downloader.downloaded, ["1_3"])
            self.assertEqual(stats.skipped, 2)

    def test_known_is_skipped_even_if_file_absent(self) -> None:
        """Папку vk_images чистят вручную — журнал важнее содержимого папки."""
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp) / "vk_images"
            state = StateStore(Path(tmp) / "state.json")
            state.save({"1_1"})
            client = FakeVkClient([[_photo(1, 1)]])
            downloader = PhotoDownloader(images, session=FakeSession(FakeResponse([b"x"])))

            stats = fetch_saved_photos(client, downloader, state, page_size=1)

            self.assertEqual(stats.skipped, 1)
            self.assertEqual(stats.downloaded, 0)
            self.assertFalse(images.exists())

    def test_limit_stops_early(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            client = FakeVkClient([[_photo(1, 1), _photo(1, 2), _photo(1, 3)]])
            downloader = FakeDownloader()

            stats = fetch_saved_photos(client, downloader, state, page_size=3, limit=2)

            self.assertEqual(downloader.downloaded, ["1_1", "1_2"])
            self.assertEqual(stats.downloaded, 2)
            self.assertEqual(StateStore(Path(tmp) / "state.json").load(), {"1_1", "1_2"})

    def test_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = StateStore(path)
            client = FakeVkClient([[_photo(1, 1)]])
            downloader = FakeDownloader()

            stats = fetch_saved_photos(client, downloader, state, page_size=1, dry_run=True)

            self.assertEqual(downloader.downloaded, [])
            self.assertEqual(stats.downloaded, 1)
            self.assertEqual(StateStore(path).load(), set())

    def test_error_keeps_going_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            client = FakeVkClient([[_photo(1, 1), _photo(1, 2)]])
            downloader = FakeDownloader()
            original = downloader.download

            def broken(photo_id: str, url: str) -> None:
                if photo_id == "1_1":
                    from scripts.downloader import DownloadError

                    raise DownloadError("boom")
                original(photo_id, url)

            downloader.download = broken  # type: ignore[method-assign]

            stats = fetch_saved_photos(client, downloader, state, page_size=2)

            self.assertEqual(stats.failed, 1)
            self.assertEqual(stats.downloaded, 1)
            self.assertEqual(StateStore(Path(tmp) / "state.json").load(), {"1_2"})


class PagedVkClient:
    """Три фото, отдаются по offset, как настоящий API."""

    def call(self, method: str, **params):
        photos = [_photo(1, i) for i in (1, 2, 3)]
        return {"items": photos[params["offset"]:params["offset"] + params["count"]]}


class FlakyDownloader:
    def __init__(self, bad: str = "", error: type[BaseException] = DownloadError) -> None:
        self.bad, self.error = bad, error
        self.downloaded: list[str] = []

    def download(self, photo_id: str, url: str) -> None:
        if photo_id == self.bad:
            raise self.error(photo_id)
        self.downloaded.append(photo_id)


class TempStateCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"


class ResumeTests(TempStateCase):
    """Пропуски прошлого запуска должны докачиваться обычным запуском."""

    def run_sync(self, downloader, **kwargs):
        return fetch_saved_photos(PagedVkClient(), downloader, StateStore(self.path), **kwargs)

    def assert_resumed(self, expected: list[str]) -> None:
        second = FlakyDownloader()
        self.run_sync(second)
        self.assertEqual(second.downloaded, expected)
        self.assertFalse(StateStore(self.path).is_incomplete())

    def test_after_limit(self) -> None:
        self.run_sync(FlakyDownloader(), limit=1)
        self.assert_resumed(["1_2", "1_3"])

    def test_after_download_error(self) -> None:
        self.run_sync(FlakyDownloader(bad="1_2"))
        self.assert_resumed(["1_2"])

    def test_after_interrupt(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self.run_sync(FlakyDownloader(bad="1_2", error=KeyboardInterrupt))
        self.assert_resumed(["1_2", "1_3"])

    def test_after_max_pages(self) -> None:
        self.run_sync(FlakyDownloader(), page_size=1, max_pages=1)
        self.assert_resumed(["1_2", "1_3"])

    def test_marker_survives_repeated_limit(self) -> None:
        self.run_sync(FlakyDownloader(), limit=1)
        self.run_sync(FlakyDownloader(), limit=1)
        self.assert_resumed(["1_3"])

    def test_clean_run_leaves_no_marker(self) -> None:
        self.run_sync(FlakyDownloader())
        self.assertFalse(StateStore(self.path).is_incomplete())

    def test_dry_run_creates_no_files(self) -> None:
        self.run_sync(FlakyDownloader(), dry_run=True)
        self.assertEqual(list(self.path.parent.iterdir()), [])


class StateSafetyTests(TempStateCase):
    def test_wrong_format_is_backed_up(self) -> None:
        self.path.write_text('{"ids": ["9_9"]}', encoding="utf-8")
        store = StateStore(self.path)
        self.assertEqual(store.load(), set())
        store.save()
        backup = self.path.with_name("state.json.broken")
        self.assertEqual(backup.read_text(encoding="utf-8"), '{"ids": ["9_9"]}')

    def test_backups_are_not_overwritten(self) -> None:
        for text in ("first", "second"):
            self.path.write_text(text, encoding="utf-8")
            StateStore(self.path).load()
        self.assertEqual(self.path.with_name("state.json.broken").read_text(), "first")
        self.assertEqual(self.path.with_name("state.json.broken.1").read_text(), "second")

    def test_bom_is_accepted(self) -> None:
        self.path.write_text('["1_1"]', encoding="utf-8-sig")
        self.assertEqual(StateStore(self.path).load(), {"1_1"})

    def test_read_error_does_not_touch_journal(self) -> None:
        self.path.write_text('["1_1"]', encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaises(StateError):
                StateStore(self.path).load()
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


class LeakySession:
    """Отвечает ошибкой requests, в тексте которой есть URL с секретами."""

    def _fail(self, *args, **kwargs):
        raise requests.ConnectionError(
            "url: /x?client_secret=TOPSECRET&code=ONECODE&access_token=TOKEN123"
        )

    get = post = _fail


class SecretTests(unittest.TestCase):
    def assert_clean(self, error: BaseException) -> None:
        for secret in ("TOPSECRET", "ONECODE", "TOKEN123"):
            self.assertNotIn(secret, str(error))
        self.assertTrue(error.__suppress_context__)

    def test_api_error_is_redacted(self) -> None:
        with self.assertRaises(VkApiError) as caught:
            VkClient("t", max_retries=0, session=LeakySession()).call("photos.get")
        self.assert_clean(caught.exception)

    def test_exchange_error_is_redacted(self) -> None:
        with mock.patch.object(auth.config, "CLIENT_SECRET", "x"):
            with self.assertRaises(auth.AuthError) as caught:
                auth.exchange_code(
                    "abc",
                    device_id="dev42",
                    code_verifier="verifier",
                    state="STATE123",
                    session=LeakySession(),
                )
        self.assert_clean(caught.exception)

    def test_authorize_url_uses_pkce(self) -> None:
        with mock.patch.object(auth.config, "AUTH_FLOW", "vkid"):
            url = auth.build_authorize_url("challenge", "STATE123")
        self.assertIn("response_type=code", url)
        self.assertIn("code_challenge=challenge", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn(f"client_id={auth.config.CLIENT_ID}", url)

    def test_legacy_authorize_url_requests_token(self) -> None:
        with mock.patch.object(auth.config, "AUTH_FLOW", "legacy"):
            with mock.patch.object(auth.config, "CLIENT_SECRET", ""):
                url = auth.build_authorize_url()
        self.assertIn("response_type=token", url)
        self.assertIn("oauth.vk.ru/authorize", url)

    def test_no_console_input(self) -> None:
        def closed(_: str) -> str:
            raise EOFError

        with mock.patch.dict("os.environ", {"VK_TOKEN": ""}):
            with self.assertRaises(auth.AuthError):
                auth.get_token(prompt=closed, out=lambda _: None)


def _http_response(status: int, body: bytes = b"data") -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.raw = io.BytesIO(body)
    return response


class SequenceSession:
    """На каждый вызов отдаёт следующий ответ или бросает следующую ошибку."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def get(self, *args, **kwargs):
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class DownloadRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        patcher = mock.patch("scripts.downloader.time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def download(self, session) -> Path:
        return PhotoDownloader(self.directory, session=session, max_retries=3).download("1_1", "u")

    def test_recovers_after_temporary_failures(self) -> None:
        session = SequenceSession(
            requests.ConnectionError("reset"), _http_response(503), _http_response(200)
        )
        self.assertEqual(self.download(session).read_bytes(), b"data")
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [2, 4])

    def test_empty_and_short_bodies_are_retried(self) -> None:
        short = FakeResponse([b"ab"])
        short.headers = {"Content-Length": "5"}
        session = SequenceSession(FakeResponse([]), short, FakeResponse([b"abcde"]))
        self.assertEqual(self.download(session).read_bytes(), b"abcde")

    def check_final_error(self, make_outcome, calls: int, photo_fault: bool) -> None:
        session = SequenceSession(*[make_outcome() for _ in range(4)])
        with self.assertRaises(DownloadError) as caught:
            self.download(session)
        self.assertEqual(session.calls, calls)
        self.assertEqual(caught.exception.photo_fault, photo_fault)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_network_error_is_not_blamed_on_photo(self) -> None:
        self.check_final_error(lambda: requests.Timeout("slow"), calls=4, photo_fault=False)

    def test_unavailable_server_is_not_blamed_on_photo(self) -> None:
        self.check_final_error(lambda: _http_response(503), calls=4, photo_fault=False)

    def test_not_found_is_not_retried(self) -> None:
        self.check_final_error(lambda: _http_response(404), calls=1, photo_fault=True)

    def test_internal_error_is_retried_and_blamed(self) -> None:
        self.check_final_error(lambda: _http_response(500), calls=4, photo_fault=True)

    def test_disk_error_is_not_retried_or_blamed(self) -> None:
        with mock.patch.object(Path, "open", side_effect=OSError("disk full")):
            self.check_final_error(lambda: _http_response(200), calls=1, photo_fault=False)


class BrokenPhotoDownloader(FlakyDownloader):
    """Фото ``bad`` падает; ``photo_fault`` — идёт ли неудача в счёт."""

    def __init__(self, bad: str = "1_2", photo_fault: bool = True) -> None:
        super().__init__()
        self.broken, self.photo_fault = bad, photo_fault

    def download(self, photo_id: str, url: str) -> None:
        if photo_id == self.broken:
            raise DownloadError(photo_id, photo_fault=self.photo_fault)
        super().download(photo_id, url)


class DeferTests(TempStateCase):
    """Вечно битое фото через несколько запусков перестаёт держать метку."""

    def run_sync(self, downloader=None, client=None, **kwargs):
        downloader = downloader or BrokenPhotoDownloader()
        client = client or PagedVkClient()
        return fetch_saved_photos(client, downloader, StateStore(self.path), **kwargs)

    def counts(self) -> dict[str, int]:
        return StateStore(self.path).load_failures()

    def incomplete(self) -> bool:
        return StateStore(self.path).is_incomplete()

    def defer(self) -> None:
        for _ in range(3):
            self.run_sync()

    def test_deferred_on_third_run(self) -> None:
        for expected in (1, 2):
            self.run_sync()
            self.assertEqual(self.counts(), {"1_2": expected})
            self.assertTrue(self.incomplete())
        stats = self.run_sync()
        self.assertEqual(stats.failed, 1)
        self.assertFalse(self.incomplete())

    def test_deferred_is_not_attempted(self) -> None:
        self.defer()
        stats = self.run_sync(stop_after_known=0)
        self.assertEqual((stats.failed, stats.deferred), (0, 1))
        self.assertEqual(self.counts(), {"1_2": 3})
        self.assertFalse(self.incomplete())

    def test_network_failures_are_not_counted(self) -> None:
        for _ in range(4):
            self.run_sync(BrokenPhotoDownloader(photo_fault=False))
        self.assertEqual(self.counts(), {})
        self.assertTrue(self.incomplete())

    def test_other_failure_still_keeps_marker(self) -> None:
        """В запуске, где одно фото отложено, другое упало по сети."""

        class TwoBroken(BrokenPhotoDownloader):
            def download(self, photo_id: str, url: str) -> None:
                if photo_id == "1_3":
                    raise DownloadError(photo_id)
                super().download(photo_id, url)

        for _ in range(3):
            self.run_sync(TwoBroken())
        self.assertEqual(self.counts(), {"1_2": 3})
        self.assertTrue(self.incomplete())

    def test_success_clears_counter(self) -> None:
        self.run_sync()
        self.run_sync(FlakyDownloader())
        self.assertEqual(self.counts(), {})
        self.assertFalse(StateStore(self.path).failures_path.exists())

    def test_retry_deferred_downloads_recovered_photo(self) -> None:
        self.defer()
        downloader = FlakyDownloader()
        self.run_sync(downloader, retry_deferred=True)
        self.assertEqual(downloader.downloaded, ["1_2"])
        self.assertEqual(self.counts(), {})

    def test_failed_retry_does_not_restore_marker(self) -> None:
        self.defer()
        for photo_fault in (True, False):
            stats = self.run_sync(
                BrokenPhotoDownloader(photo_fault=photo_fault), retry_deferred=True
            )
            self.assertEqual(stats.failed, 1)
            self.assertFalse(self.incomplete())

    def test_photo_without_sizes_is_deferred(self) -> None:
        for _ in range(3):
            self.run_sync(client=FakeVkClient([[{"owner_id": 1, "id": 9}]]))
        self.assertEqual(self.counts(), {"1_9": 3})
        self.assertFalse(self.incomplete())

    def test_repeated_in_one_run_counts_once(self) -> None:
        self.run_sync(client=FakeVkClient([[_photo(1, 2)], [_photo(1, 2)]]))
        self.assertEqual(self.counts(), {"1_2": 1})

    def test_dry_run_does_not_count(self) -> None:
        self.run_sync(client=FakeVkClient([[{"owner_id": 1, "id": 9}]]), dry_run=True)
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_broken_failures_file_is_backed_up(self) -> None:
        for text in ("{not json", '["1_2"]'):
            StateStore(self.path).failures_path.write_text(text, encoding="utf-8")
            self.assertEqual(self.counts(), {})
        self.assertEqual(len(list(self.path.parent.glob("*.failed.broken*"))), 2)


class DownloaderEdgeTests(unittest.TestCase):
    def test_compressed_response_is_accepted(self) -> None:
        response = FakeResponse([b"abcdef"])
        response.headers = {"Content-Length": "3", "Content-Encoding": "gzip"}
        with tempfile.TemporaryDirectory() as tmp:
            path = PhotoDownloader(Path(tmp), session=FakeSession(response)).download("1_1", "u")
            self.assertEqual(path.read_bytes(), b"abcdef")

    def test_rename_error_leaves_no_part(self) -> None:
        session = FakeSession(FakeResponse([b"x"]))
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("os.replace", side_effect=PermissionError("busy")):
                with self.assertRaises(DownloadError):
                    PhotoDownloader(Path(tmp), session=session).download("1_1", "u")
            self.assertEqual(list(Path(tmp).iterdir()), [])


class LinkImportTests(unittest.TestCase):
    """Картинки из JSON-выгрузок PostScan в vk_links/."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.links = self.root / "vk_links"
        self.links.mkdir()
        self.state = StateStore(self.root / "state.json")

    def write(self, name: str, photos: list[dict], **extra) -> Path:
        path = self.links / name
        path.write_text(
            json.dumps({"app": "PostScan", "photos": photos, **extra}), encoding="utf-8"
        )
        return path

    def import_links(self, downloader=None, **kwargs):
        return import_links(
            downloader or FakeDownloader(), self.state, self.links, **kwargs
        )

    def test_downloads_urlbig_and_removes_processed_json(self) -> None:
        path = self.write("postscan_1.json", [
            {"ownerId": -1, "contentId": 10, "urlBig": "https://cdn/10.jpg"},
            {"ownerId": -1, "contentId": 11, "urlBig": "https://cdn/11.jpg"},
        ])
        downloader = FakeDownloader()

        stats = self.import_links(downloader)

        self.assertEqual(downloader.downloaded, ["-1_10", "-1_11"])
        self.assertEqual((stats.files, stats.downloaded, stats.failed), (1, 2, 0))
        self.assertEqual((stats.removed, stats.kept), (1, 0))
        self.assertFalse(path.exists())
        self.assertEqual(StateStore(self.state.path).load(), {"-1_10", "-1_11"})

    def test_known_photo_is_skipped_but_json_is_removed(self) -> None:
        self.state.save({"-1_10"})
        path = self.write("a.json", [
            {"ownerId": -1, "contentId": 10, "urlBig": "https://cdn/10.jpg"},
        ])
        downloader = FakeDownloader()

        stats = self.import_links(downloader)

        self.assertEqual(downloader.downloaded, [])
        self.assertEqual((stats.skipped, stats.removed), (1, 1))
        self.assertFalse(path.exists())

    def test_failed_download_keeps_json(self) -> None:
        path = self.write("a.json", [
            {"ownerId": 1, "contentId": 2, "urlBig": "https://cdn/2.jpg"},
        ])

        stats = self.import_links(FlakyDownloader(bad="1_2"))

        self.assertTrue(path.exists())
        self.assertEqual((stats.failed, stats.removed, stats.kept), (1, 0, 1))
        self.assertEqual(len(stats.failures), 1)
        self.assertEqual(self.state.load(), set())

    def test_broken_json_is_kept(self) -> None:
        path = self.links / "broken.json"
        path.write_text("{not json", encoding="utf-8")

        stats = self.import_links()

        self.assertTrue(path.exists())
        self.assertEqual((stats.failed, stats.kept), (1, 1))

    def test_unexpected_format_is_not_deleted(self) -> None:
        path = self.links / "other.json"
        path.write_text('{"smth": 1}', encoding="utf-8")

        stats = self.import_links()

        self.assertTrue(path.exists())
        self.assertEqual((stats.failed, stats.kept), (1, 1))

    def test_dry_run_deletes_and_writes_nothing(self) -> None:
        path = self.write("a.json", [
            {"ownerId": 1, "contentId": 2, "urlBig": "https://cdn/2.jpg"},
        ])
        downloader = FakeDownloader()

        stats = self.import_links(downloader, dry_run=True)

        self.assertEqual(downloader.downloaded, [])
        self.assertEqual(stats.downloaded, 1)
        self.assertTrue(path.exists())
        self.assertFalse(self.state.path.exists())

    def test_entries_without_urlbig_are_skipped(self) -> None:
        path = self.write("a.json", [
            {"ownerId": 1, "contentId": 3, "title": "видео"},
            {"ownerId": 1, "contentId": 4, "urlBig": "ftp://cdn/4.jpg"},
        ])

        stats = self.import_links()

        self.assertEqual((stats.skipped, stats.removed), (2, 1))
        self.assertFalse(path.exists())

    def test_missing_ids_fall_back_to_url_hash(self) -> None:
        path = self.write("a.json", [
            {"urlBig": "https://cdn/4.jpg?sign=1"},
            {"urlBig": "https://cdn/4.jpg?sign=2"},
        ])
        downloader = FakeDownloader()

        stats = self.import_links(downloader)

        self.assertEqual(len(downloader.downloaded), 1)
        self.assertTrue(downloader.downloaded[0].startswith("postscan_"))
        self.assertEqual((stats.downloaded, stats.skipped), (1, 1))
        self.assertFalse(path.exists())

    def test_plain_list_format(self) -> None:
        path = self.links / "list.json"
        path.write_text(
            json.dumps([{"ownerId": 1, "contentId": 5, "urlBig": "https://cdn/5.jpg"}]),
            encoding="utf-8",
        )
        downloader = FakeDownloader()

        stats = self.import_links(downloader)

        self.assertEqual(downloader.downloaded, ["1_5"])
        self.assertFalse(path.exists())
        self.assertEqual(stats.files, 1)

    def test_other_files_are_ignored(self) -> None:
        notes = self.links / "notes.txt"
        notes.write_text("не трогать", encoding="utf-8")

        stats = self.import_links()

        self.assertEqual(stats.files, 0)
        self.assertTrue(notes.exists())


class VkRunCase(unittest.TestCase):
    """Общая подготовка запуска: временные папки, журнал и JSON-выгрузка."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.links = self.root / "links"
        self.links.mkdir()
        self.state_path = self.root / "state.json"
        self.json_path = self.links / "postscan.json"
        self.json_path.write_text(
            json.dumps({"photos": [
                {"ownerId": 1, "contentId": 2, "urlBig": "https://cdn/2.jpg"},
                {"ownerId": 1, "contentId": 3, "urlBig": "https://cdn/3.jpg"},
            ]}),
            encoding="utf-8",
        )
        self.downloader = FakeDownloader()
        self.downloader.directory = self.root / "images"

    def args(self, *extra: str) -> argparse.Namespace:
        return cli.build_parser().parse_args([
            "--token", "t",
            "--images-dir", str(self.root / "images"),
            "--state-file", str(self.state_path),
            "--links-dir", str(self.links),
            "--archive-dir", str(self.root / "archive"),
            *extra,
        ])

    def patch_photo_downloader(self):
        return mock.patch.object(cli, "PhotoDownloader", return_value=self.downloader)


class LinksAlwaysTests(VkRunCase):
    """JSON-выгрузки обрабатываются, даже если VK-этап завершился ошибкой."""

    def test_links_downloaded_when_api_fails(self) -> None:
        error = VkApiError(5, "invalid access_token")
        with self.patch_photo_downloader(), \
                mock.patch.object(cli, "VkClient", return_value=object()), \
                mock.patch.object(cli, "fetch_saved_photos", side_effect=error):
            with self.assertRaises(VkApiError):
                cli._run(self.args())

        self.assertEqual(self.downloader.downloaded, ["1_2", "1_3"])
        self.assertFalse(self.json_path.exists())
        self.assertEqual(StateStore(self.state_path).load(), {"1_2", "1_3"})

    def test_links_downloaded_when_token_is_unavailable(self) -> None:
        args = cli.build_parser().parse_args([
            "--images-dir", str(self.root / "images"),
            "--state-file", str(self.state_path),
            "--links-dir", str(self.links),
            "--no-archive",
        ])
        with self.patch_photo_downloader(), \
                mock.patch.object(cli.auth, "get_token", side_effect=auth.AuthError("нет токена")):
            with self.assertRaises(auth.AuthError):
                cli._run(args)

        self.assertEqual(self.downloader.downloaded, ["1_2", "1_3"])
        self.assertFalse(self.json_path.exists())

    def test_links_error_does_not_hide_api_error(self) -> None:
        error = VkApiError(5, "invalid access_token")
        with self.patch_photo_downloader(), \
                mock.patch.object(cli, "VkClient", return_value=object()), \
                mock.patch.object(cli, "fetch_saved_photos", side_effect=error), \
                mock.patch.object(cli, "import_links", side_effect=OSError("диск")):
            with self.assertRaises(VkApiError):
                cli._run(self.args())

    def test_main_reports_api_error_but_keeps_downloads(self) -> None:
        error = VkApiError(5, "invalid access_token")
        with self.patch_photo_downloader(), \
                mock.patch.object(cli, "VkClient", return_value=object()), \
                mock.patch.object(cli, "fetch_saved_photos", side_effect=error):
            code = cli.main([
                "--token", "t",
                "--images-dir", str(self.root / "images"),
                "--state-file", str(self.state_path),
                "--links-dir", str(self.links),
                "--no-archive",
                "--no-open",
            ])

        self.assertEqual(code, 1)
        self.assertEqual(self.downloader.downloaded, ["1_2", "1_3"])
        self.assertFalse(self.json_path.exists())

    def test_links_processed_after_successful_api_run(self) -> None:
        stats = SyncStats(downloaded=1)
        with self.patch_photo_downloader(), \
                mock.patch.object(cli, "VkClient", return_value=object()), \
                mock.patch.object(cli, "fetch_saved_photos", return_value=stats):
            got_stats, archive, links, directory, state = cli._run(self.args())

        self.assertIs(got_stats, stats)
        self.assertEqual(archive.files, 0)
        self.assertEqual(links.downloaded, 2)
        self.assertEqual(state.load(), {"1_2", "1_3"})
        self.assertFalse(self.json_path.exists())
        self.assertEqual(directory, self.root / "images")

    def test_no_links_skips_json_on_api_error(self) -> None:
        error = VkApiError(5, "invalid access_token")
        with self.patch_photo_downloader(), \
                mock.patch.object(cli, "VkClient", return_value=object()), \
                mock.patch.object(cli, "fetch_saved_photos", side_effect=error):
            with self.assertRaises(VkApiError):
                cli._run(self.args("--no-links"))

        self.assertEqual(self.downloader.downloaded, [])
        self.assertTrue(self.json_path.exists())


class ArchiveIntegrationTests(VkRunCase):
    """HTML-архив лайков встроен в общий запуск по VK."""

    def test_archive_processed_after_successful_api_run(self) -> None:
        stats = SyncStats(downloaded=1)
        archive = ArchiveStats(files=1, downloaded=2)
        with self.patch_photo_downloader(), \
                mock.patch.object(cli, "VkClient", return_value=object()), \
                mock.patch.object(cli, "fetch_saved_photos", return_value=stats), \
                mock.patch.object(cli, "import_archive", return_value=archive) as import_archive:
            got_stats, got_archive, links, _, _ = cli._run(self.args())

        self.assertIs(got_stats, stats)
        self.assertIs(got_archive, archive)
        self.assertEqual(links.downloaded, 2)
        import_archive.assert_called_once()
        self.assertEqual(import_archive.call_args.args[3], self.root / "archive")

    def test_no_archive_skips_the_step(self) -> None:
        stats = SyncStats()
        with self.patch_photo_downloader(), \
                mock.patch.object(cli, "VkClient", return_value=object()), \
                mock.patch.object(cli, "fetch_saved_photos", return_value=stats), \
                mock.patch.object(cli, "import_archive") as import_archive:
            _, archive, _, _, _ = cli._run(self.args("--no-archive"))

        self.assertEqual(archive.files, 0)
        import_archive.assert_not_called()

    def test_archive_failure_does_not_hide_api_error(self) -> None:
        error = VkApiError(5, "invalid access_token")
        with self.patch_photo_downloader(), \
                mock.patch.object(cli, "VkClient", return_value=object()), \
                mock.patch.object(cli, "fetch_saved_photos", side_effect=error), \
                mock.patch.object(cli, "import_archive", side_effect=OSError("диск")):
            with self.assertRaises(VkApiError):
                cli._run(self.args())

        # JSON-выгрузки всё равно обработаны.
        self.assertEqual(self.downloader.downloaded, ["1_2", "1_3"])


if __name__ == "__main__":
    unittest.main()
