import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from selenium.common.exceptions import TimeoutException

import gui_scraper


class FakeDriver:
    def __init__(self, current_url="https://novalpie.cc/book/6/"):
        self.current_url = current_url
        self.page_source = ""
        self.get_calls = []
        self.quit_calls = 0

    def get(self, url):
        self.get_calls.append(url)
        self.current_url = url

    def quit(self):
        self.quit_calls += 1


class AlwaysTimeoutWait:
    def __init__(self, driver, timeout):
        self.driver = driver
        self.timeout = timeout

    def until(self, condition):
        raise TimeoutException("not ready")


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeButton:
    def __init__(self):
        self.states = []

    def configure(self, **kwargs):
        self.states.append(kwargs)


class FakeApiDriver(FakeDriver):
    def __init__(self, result, current_url="https://novalpie.cc/book/6/"):
        super().__init__(current_url=current_url)
        self.result = result
        self.script_calls = 0
        self.last_script = ""
        self.last_payload = None

    def execute_async_script(self, script, payload):
        self.script_calls += 1
        self.last_script = script
        self.last_payload = payload
        return self.result


class EchoBatchApiDriver(FakeDriver):
    def __init__(self, current_url="https://novalpie.cc/book/6/"):
        super().__init__(current_url=current_url)
        self.script_calls = 0
        self.payloads = []

    def execute_async_script(self, script, payload):
        self.script_calls += 1
        self.payloads.append(payload)
        return {
            "ok": True,
            "chapters": [
                {
                    **chapter,
                    "apiResult": {"content": f"text-{chapter['id']}", "images": []},
                }
                for chapter in payload["chapters"]
            ],
        }


class WaitUntilReadyTests(unittest.TestCase):
    def test_existing_book_page_is_not_reloaded_while_polling(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        driver = FakeDriver()
        session.driver = driver

        with patch.object(gui_scraper, "WebDriverWait", AlwaysTimeoutWait), \
            patch.object(gui_scraper.time, "time", side_effect=[0, 1, 2, 121]), \
            patch.object(gui_scraper.time, "sleep", return_value=None):
            with self.assertRaises(TimeoutError):
                session.wait_until_ready("https://novalpie.cc/book/6/", lambda message: None)

        self.assertEqual([], driver.get_calls)

    def test_book_page_can_continue_to_api_when_chapter_buttons_are_missing(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        driver = FakeDriver()
        driver.page_source = "<html><body><h1>Book title</h1></body></html>"
        session.driver = driver

        with patch.object(gui_scraper, "WebDriverWait", AlwaysTimeoutWait), \
            patch.object(gui_scraper.time, "time", side_effect=[0, 1, 121]), \
            patch.object(gui_scraper.time, "sleep", return_value=None), \
            patch.object(session, "sync_token_to_file", return_value="token"), \
            patch.object(session, "save_cookies", return_value=1):
            context = session.wait_until_ready("https://novalpie.cc/book/6/", lambda message: None)

        self.assertEqual("6", context.novel_id)
        self.assertEqual([], driver.get_calls)


class TokenFileTests(unittest.TestCase):
    def test_load_valid_auth_token_rejects_expired_jwt(self):
        expired_token = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjEsInN1YiI6IjEifQ.sig"
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "novalpie_auth_token.txt"
            path.write_text(expired_token, encoding="utf-8")

            token = gui_scraper.load_valid_auth_token(path)

        self.assertEqual("", token)

    def test_open_browser_stops_before_automated_login_when_token_missing(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)

        with patch.object(gui_scraper, "resolve_auth_token_for_gui", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "网站承认的 Token"):
                session.open_browser("https://novalpie.cc/book/6/")

        self.assertIsNone(session.driver)

    def test_open_browser_closes_automated_login_redirect(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        driver = FakeDriver(current_url="https://novalpie.cc/login")
        driver.page_source = "<html>Turnstile</html>"

        with patch.object(gui_scraper, "resolve_auth_token_for_gui", return_value="token"), \
            patch.object(gui_scraper, "create_novalpie_driver", return_value=driver), \
            patch.object(gui_scraper.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "没被站点接受"):
                session.open_browser("https://novalpie.cc/book/6/")

        self.assertEqual(1, driver.quit_calls)
        self.assertIsNone(session.driver)

    def test_scan_browser_profiles_finds_novalpie_auth_token_in_leveldb(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTksInN1YiI6IjEifQ.sig"
        with TemporaryDirectory() as tmp:
            leveldb = Path(tmp) / "Edge" / "Default" / "Local Storage" / "leveldb"
            leveldb.mkdir(parents=True)
            (leveldb / "000003.log").write_bytes(
                b"https://novalpie.cc\x00auth_token\x00" + token.encode("ascii") + b"\x00"
            )

            found = gui_scraper.find_auth_token_in_browser_profiles([Path(tmp) / "Edge"])

        self.assertEqual(token, found)

    def test_import_browser_auth_token_saves_scanned_token(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTksInN1YiI6IjEifQ.sig"
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "Edge"
            leveldb = root / "Default" / "Local Storage" / "leveldb"
            target = Path(tmp) / "novalpie_auth_token.txt"
            leveldb.mkdir(parents=True)
            (leveldb / "000003.log").write_bytes(
                b"https://novalpie.cc\x00auth_token\x00" + token.encode("ascii") + b"\x00"
            )

            imported = gui_scraper.import_browser_auth_token([root], target)

            self.assertEqual(token, imported)
            self.assertEqual(token, target.read_text(encoding="utf-8"))

    def test_resolve_auth_token_uses_existing_valid_token_before_browser_scan(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTksInN1YiI6IjEifQ.sig"
        with TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "novalpie_auth_token.txt"
            token_path.write_text(token, encoding="utf-8")

            with patch.object(gui_scraper, "is_auth_token_accepted_by_site", return_value=True):
                resolved = gui_scraper.resolve_auth_token_for_gui([], token_path)

        self.assertEqual(token, resolved)

    def test_browser_profile_scan_can_require_server_accepted_token(self):
        rejected = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTksInN1YiI6IjEifQ.rejected"
        accepted = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTksInN1YiI6IjEifQ.accepted"
        with TemporaryDirectory() as tmp:
            leveldb = Path(tmp) / "Edge" / "Default" / "Local Storage" / "leveldb"
            leveldb.mkdir(parents=True)
            (leveldb / "000003.log").write_bytes(
                b"https://novalpie.cc\x00auth_token\x00"
                + rejected.encode("ascii")
                + b"\x00"
                + accepted.encode("ascii")
                + b"\x00"
            )

            with patch.object(gui_scraper, "is_auth_token_accepted_by_site", side_effect=lambda token, **kwargs: token == accepted):
                found = gui_scraper.find_auth_token_in_browser_profiles([Path(tmp) / "Edge"], require_accepted=True)

        self.assertEqual(accepted, found)

    def test_scan_browser_profiles_ignores_other_domains(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTksInN1YiI6IjEifQ.sig"
        with TemporaryDirectory() as tmp:
            leveldb = Path(tmp) / "Edge" / "Default" / "Local Storage" / "leveldb"
            leveldb.mkdir(parents=True)
            (leveldb / "000003.log").write_bytes(
                b"https://example.com\x00auth_token\x00" + token.encode("ascii") + b"\x00"
            )

            found = gui_scraper.find_auth_token_in_browser_profiles([Path(tmp) / "Edge"])

        self.assertEqual("", found)

    def test_save_auth_token_strips_whitespace_and_persists_token(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "novalpie_auth_token.txt"

            token = gui_scraper.save_auth_token_value("  eyJ.example-token  \n", path)

            self.assertEqual("eyJ.example-token", token)
            self.assertEqual("eyJ.example-token", path.read_text(encoding="utf-8"))

    def test_save_auth_token_rejects_empty_value(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "novalpie_auth_token.txt"

            with self.assertRaises(ValueError):
                gui_scraper.save_auth_token_value("   \n", path)

            self.assertFalse(path.exists())


class GuiAuthFlowTests(unittest.TestCase):
    def _fake_app(self):
        logs = []
        app = SimpleNamespace(
            session=gui_scraper.NovalpieSession(log=lambda message: None),
            url_var=FakeVar("https://novalpie.cc/book/6/"),
            status_var=FakeVar(),
            auth_hint_var=FakeVar(),
            token_var=FakeVar(),
            _enqueue_log=logs.append,
            _refresh_token_display=lambda token=None: None,
        )
        return app, logs

    def test_normal_login_button_opens_login_even_when_token_already_valid(self):
        app, logs = self._fake_app()

        with patch.object(gui_scraper, "load_valid_auth_token", return_value="token"), \
            patch.object(gui_scraper, "load_accepted_auth_token", return_value="token"), \
            patch.object(gui_scraper.webbrowser, "open") as open_browser, \
            patch.object(gui_scraper.messagebox, "showerror") as show_error:
            gui_scraper.ScraperApp._open_normal_login_browser(app)

        show_error.assert_not_called()
        open_browser.assert_called_once_with("https://novalpie.cc/login")
        self.assertEqual("已打开普通浏览器登录页", app.status_var.value)
        self.assertTrue(any("Token 已通过网站校验" in message for message in logs))

    def test_normal_login_button_opens_login_when_token_missing(self):
        app, _ = self._fake_app()

        with patch.object(gui_scraper, "load_valid_auth_token", return_value=""), \
            patch.object(gui_scraper, "load_accepted_auth_token", return_value=""), \
            patch.object(gui_scraper.webbrowser, "open") as open_browser, \
            patch.object(gui_scraper.messagebox, "showerror") as show_error:
            gui_scraper.ScraperApp._open_normal_login_browser(app)

        show_error.assert_not_called()
        open_browser.assert_called_once_with("https://novalpie.cc/login")
        self.assertEqual("已打开普通浏览器登录页", app.status_var.value)

    def test_busy_state_only_needs_start_button(self):
        button = FakeButton()
        app = SimpleNamespace(start_button=button)

        gui_scraper.ScraperApp._set_busy(app, True)
        gui_scraper.ScraperApp._set_busy(app, False)

        self.assertEqual([{"state": gui_scraper.tk.DISABLED}, {"state": gui_scraper.tk.NORMAL}], button.states)


class EpubImageTests(unittest.TestCase):
    def test_download_image_content_retries_transient_failures(self):
        scraper = gui_scraper.NovalpieScraper(gui_scraper.NovalpieSession(log=lambda message: None), log=lambda message: None)
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 32
        transient_response = SimpleNamespace(ok=False, status_code=503, content=b"", headers={})
        success_response = SimpleNamespace(ok=True, status_code=200, content=jpeg, headers={"content-type": "image/jpeg"})

        with patch.object(gui_scraper, "load_novalpie_auth_token", return_value="token"), \
            patch.object(gui_scraper, "load_novalpie_cookies", return_value={}), \
            patch.object(gui_scraper.requests, "get", side_effect=[TimeoutError("timeout"), transient_response, success_response]) as get, \
            patch.object(gui_scraper.time, "sleep", return_value=None) as sleep:
            result = scraper._download_image_content("https://example.com/image.file", "https://novalpie.cc/book/6/a")

        self.assertEqual((jpeg, "image/jpeg", "jpg"), result)
        self.assertEqual(3, get.call_count)
        self.assertEqual(2, sleep.call_count)

    def test_scrape_saves_cover_with_detected_extension_before_epub(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        session.driver = FakeDriver()
        scraper = gui_scraper.NovalpieScraper(session, log=lambda message: None)
        context = session.parse_context("https://novalpie.cc/book/6/")
        chapters = [{"id": "a", "title": "A", "order": 0, "url": "https://novalpie.cc/book/6/a"}]
        contents = [{"id": "a", "title": "A", "content": "alpha", "images": [], "order": 0, "url": "https://novalpie.cc/book/6/a"}]
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 32

        with TemporaryDirectory() as tmp:
            with patch.object(session, "wait_until_ready", return_value=context), \
                patch.object(scraper, "_extract_book_title", return_value="Book"), \
                patch.object(scraper, "_extract_expected_count", return_value=1), \
                patch.object(scraper, "_extract_cover_url", return_value="https://example.com/cover.file"), \
                patch.object(scraper, "_collect_chapters", return_value=chapters), \
                patch.object(scraper, "_fetch_all_chapters", return_value=contents), \
                patch.object(scraper, "_download_image_content", return_value=(png, "image/png", "png")) as download_cover, \
                patch.object(scraper, "_download_binary", return_value=False), \
                patch.object(scraper, "_save_epub", return_value={"expected": 0, "linked": 0, "assets": 0, "failed": 0}) as save_epub:
                scraper.scrape(
                    "https://novalpie.cc/book/6/",
                    Path(tmp),
                    expected_chapters=0,
                    workers=1,
                    delay=0,
                    export_txt=False,
                    export_epub=True,
                    export_json=False,
                    progress=lambda message: None,
                )

            cover_path = save_epub.call_args.args[3]

        download_cover.assert_called_once_with("https://example.com/cover.file", referer=context.detail_url)
        self.assertEqual(".png", cover_path.suffix)
        self.assertTrue(cover_path.name.endswith("_cover.png"))

    def test_epub_image_writer_dedupes_urls_and_links_all_placeholders(self):
        scraper = gui_scraper.NovalpieScraper(gui_scraper.NovalpieSession(log=lambda message: None), log=lambda message: None)
        chapters = [
            {
                "id": "a",
                "title": "A",
                "content": "one\n[IMAGE_a_1]",
                "images": [{"url": "https://example.com/same.file", "placeholder": "[IMAGE_a_1]"}],
                "url": "https://novalpie.cc/book/6/a",
            },
            {
                "id": "b",
                "title": "B",
                "content": "two\n[IMAGE_b_1]",
                "images": [{"url": "https://example.com/same.file", "placeholder": "[IMAGE_b_1]"}],
                "url": "https://novalpie.cc/book/6/b",
            },
        ]
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 32
        messages = []
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "book.epub"
            with patch.object(scraper, "_download_image_content", return_value=(jpeg, "image/jpeg", "jpg")) as download:
                stats = scraper._save_epub("Book", chapters, output, cover_path=None, progress=messages.append)

            with zipfile.ZipFile(output) as archive:
                names = archive.namelist()
                images = [name for name in names if "/images/" in name]
                chapter_html = "\n".join(
                    archive.read(name).decode("utf-8", errors="ignore")
                    for name in names
                    if name.endswith(".xhtml") and "chapter_" in name
                )

        self.assertEqual({"expected": 2, "linked": 2, "assets": 1, "failed": 0}, stats)
        self.assertEqual(1, download.call_count)
        self.assertEqual(1, len(images))
        self.assertEqual(2, chapter_html.count("<img "))
        self.assertTrue(any("EPUB 图片下载: 1" in message for message in messages))
        self.assertTrue(any("EPUB 图片进度: 1/1" in message for message in messages))

    def test_epub_image_writer_serially_recovers_parallel_failures(self):
        scraper = gui_scraper.NovalpieScraper(gui_scraper.NovalpieSession(log=lambda message: None), log=lambda message: None)
        chapters = [
            {
                "id": "a",
                "title": "A",
                "content": "one\n[IMAGE_a_1]",
                "images": [{"url": "https://example.com/flaky.file", "placeholder": "[IMAGE_a_1]"}],
                "url": "https://novalpie.cc/book/6/a",
            }
        ]
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 32
        messages = []

        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "book.epub"
            with patch.object(scraper, "_download_image_content", side_effect=[None, (jpeg, "image/jpeg", "jpg")]) as download:
                stats = scraper._save_epub("Book", chapters, output, cover_path=None, progress=messages.append)

            with zipfile.ZipFile(output) as archive:
                names = archive.namelist()
                chapter_html = "\n".join(
                    archive.read(name).decode("utf-8", errors="ignore")
                    for name in names
                    if name.endswith(".xhtml") and "chapter_" in name
                )

        self.assertEqual({"expected": 1, "linked": 1, "assets": 1, "failed": 0}, stats)
        self.assertEqual(2, download.call_count)
        self.assertIn("<img ", chapter_html)
        self.assertTrue(any("EPUB 图片补拉" in message for message in messages))

    def test_epub_writer_embeds_cover_when_available(self):
        scraper = gui_scraper.NovalpieScraper(gui_scraper.NovalpieSession(log=lambda message: None), log=lambda message: None)
        chapters = [
            {
                "id": "a",
                "title": "A",
                "content": "alpha",
                "images": [],
                "url": "https://novalpie.cc/book/6/a",
            }
        ]
        messages = []
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 32

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cover = root / "Book_cover.png"
            cover.write_bytes(png)
            output = root / "book.epub"

            stats = scraper._save_epub("Book", chapters, output, cover_path=cover, progress=messages.append)

            with zipfile.ZipFile(output) as archive:
                names = archive.namelist()
                opf = archive.read("EPUB/content.opf").decode("utf-8", errors="ignore")

        self.assertEqual({"expected": 0, "linked": 0, "assets": 0, "failed": 0}, stats)
        self.assertTrue(any(name.endswith("Book_cover.png") for name in names))
        self.assertIn('idref="cover"', opf)
        self.assertTrue(any("EPUB 封面写入: 已写入" in message for message in messages))


class FastFetchTests(unittest.TestCase):
    def test_fetch_all_chapters_uses_single_browser_api_batch_when_available(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        session.driver = FakeApiDriver(
            {
                "ok": True,
                "chapters": [
                    {"id": "a", "title": "A", "content": "alpha", "images": [], "order": 0},
                    {"id": "b", "title": "B", "content": "beta", "images": [], "order": 1},
                ],
            }
        )
        scraper = gui_scraper.NovalpieScraper(session, log=lambda message: None)
        context = session.parse_context("https://novalpie.cc/book/6/")
        chapters = [
            {"id": "a", "title": "A", "order": 0, "url": "https://novalpie.cc/book/6/a"},
            {"id": "b", "title": "B", "order": 1, "url": "https://novalpie.cc/book/6/b"},
        ]

        with patch.object(scraper, "_fetch_all_chapters_with_selenium", side_effect=AssertionError("slow path used")):
            results = scraper._fetch_all_chapters(context, chapters, workers=6, delay=0.15, progress=lambda message: None)

        self.assertEqual(["a", "b"], [item["id"] for item in results])
        self.assertEqual(["alpha", "beta"], [item["content"] for item in results])
        self.assertEqual(1, session.driver.script_calls)

    def test_fast_fetch_batches_large_books_and_reports_progress(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        session.driver = EchoBatchApiDriver()
        scraper = gui_scraper.NovalpieScraper(session, log=lambda message: None)
        context = session.parse_context("https://novalpie.cc/book/6/")
        chapters = [
            {"id": str(index), "title": f"T{index}", "order": index - 1, "url": f"https://novalpie.cc/book/6/{index}"}
            for index in range(1, 26)
        ]
        messages = []

        results = scraper._fetch_all_chapters_via_browser_api(context, chapters, workers=4, delay=0.15, progress=messages.append)

        self.assertEqual(25, len(results))
        self.assertGreater(session.driver.script_calls, 1)
        self.assertTrue(all(len(payload["chapters"]) <= 12 for payload in session.driver.payloads))
        self.assertTrue(any("快速正文 1-12/25" in message for message in messages))
        self.assertTrue(any("快速正文进度: 25/25" in message for message in messages))

    def test_fast_fetch_uses_jittered_pacing_without_fake_ip_headers(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        session.driver = FakeApiDriver(
            {
                "ok": True,
                "chapters": [
                    {"id": "a", "title": "A", "content": "alpha", "images": [], "order": 0},
                ],
            }
        )
        scraper = gui_scraper.NovalpieScraper(session, log=lambda message: None)
        context = session.parse_context("https://novalpie.cc/book/6/")
        chapters = [{"id": "a", "title": "A", "order": 0, "url": "https://novalpie.cc/book/6/a"}]

        scraper._fetch_all_chapters_via_browser_api(context, chapters, workers=4, delay=0.5, progress=lambda message: None)

        payload = session.driver.last_payload
        self.assertEqual(500, payload["baseDelayMs"])
        self.assertGreaterEqual(payload["jitterMs"], 500)
        self.assertNotIn("forwarded", str(payload).lower())
        self.assertNotIn("client-ip", str(payload).lower())
        self.assertIn("rateLimitUntil", session.driver.last_script)

    def test_selenium_fallback_caps_browser_worker_count(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        session.driver = FakeApiDriver({"ok": False, "error": "api unavailable"})
        scraper = gui_scraper.NovalpieScraper(session, log=lambda message: None)
        context = session.parse_context("https://novalpie.cc/book/6/")
        chapters = [{"id": "a", "title": "A", "order": 0, "url": "https://novalpie.cc/book/6/a"}]
        messages = []

        with patch.object(scraper, "_fetch_all_chapters_with_selenium", return_value=[]) as slow_path:
            scraper._fetch_all_chapters(context, chapters, workers=24, delay=0.15, progress=messages.append)

        self.assertEqual(6, slow_path.call_args.args[2])
        self.assertTrue(any("限制为 6" in message for message in messages))

    def test_rate_limited_fast_fetch_does_not_fall_back_to_selenium(self):
        session = gui_scraper.NovalpieSession(log=lambda message: None)
        session.driver = FakeApiDriver(
            {
                "ok": True,
                "chapters": [
                    {
                        "id": "a",
                        "title": "A",
                        "order": 0,
                        "url": "https://novalpie.cc/book/6/a",
                        "apiError": {"status": 429, "message": "请求过于频繁，请稍后再试"},
                    }
                ],
            }
        )
        scraper = gui_scraper.NovalpieScraper(session, log=lambda message: None)
        context = session.parse_context("https://novalpie.cc/book/6/")
        chapters = [{"id": "a", "title": "A", "order": 0, "url": "https://novalpie.cc/book/6/a"}]

        with patch.object(scraper, "_fetch_all_chapters_with_selenium", side_effect=AssertionError("slow path used")):
            with self.assertRaises(RuntimeError):
                scraper._fetch_all_chapters(context, chapters, workers=24, delay=0.15, progress=lambda message: None)


if __name__ == "__main__":
    unittest.main()
