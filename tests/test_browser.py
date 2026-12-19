"""PlaywrightBrowser の、実ブラウザなしで検証できる振る舞いのテスト。

チャレンジ通過の実挙動など、実ブラウザが要るものは実機検証で確認する。
"""

import unittest
from unittest import mock

from playwright.sync_api import Error as PlaywrightError

from browser import FetchError, PlaywrightBrowser

LOGIN_URL = "https://www.asken.jp/login"


class _Response:
    def __init__(self, page, status, body=b""):
        self.request = mock.Mock(is_navigation_request=lambda: True)
        self.frame = page.main_frame
        self.status = status
        self._body = body

    def body(self):
        return self._body


class _Page:
    def __init__(self, statuses):
        self.main_frame = object()
        self.url = "about:blank"
        self.statuses = list(statuses)
        self.handler = None
        self.goto_error = None
        self.on_wait = None
        self.content_errors = []

    def set_default_timeout(self, ms):
        pass

    def on(self, event, handler):
        self.handler = handler

    def goto(self, url, wait_until):
        if self.goto_error:
            raise self.goto_error
        self.url = url
        response = _Response(self, self.statuses.pop(0))
        self.handler(response)
        return response

    def wait_for_load_state(self, state):
        pass

    def wait_for_timeout(self, ms):
        if self.on_wait:
            self.on_wait()

    def content(self):
        if self.content_errors:
            raise self.content_errors.pop(0)
        return f"<html>{self.url}</html>"

    def close(self):
        pass


class _Context:
    def __init__(self, page, state):
        self.page = page
        self.state = state

    def new_page(self):
        return self.page

    def storage_state(self):
        if self.state is PlaywrightError:
            raise PlaywrightError("context closed")
        return self.state


class _Launcher:
    """`sync_playwright` の代役。起動回数と、起動時に渡された状態を記録する。"""

    def __init__(self, statuses=(200,), context_state=None):
        self.statuses = statuses
        self.context_state = context_state
        self.launches = 0
        self.passed_states = []
        self.pages = []

    def __call__(self):
        launcher = self
        browser = mock.Mock()

        def new_context(storage_state):
            launcher.passed_states.append(storage_state)
            page = _Page(launcher.statuses)
            launcher.pages.append(page)
            return _Context(page, launcher.context_state)

        browser.new_context = new_context
        pw = mock.Mock()
        pw.chromium.launch = lambda **kwargs: (
            setattr(launcher, "launches", launcher.launches + 1) or browser
        )
        return mock.Mock(start=lambda: pw)


def _make(launcher, state=None):
    return PlaywrightBrowser(
        "/usr/bin/chromium",
        state,
        timeout_seconds=1,
        start_playwright=launcher,
    )


class OriginRestrictionTest(unittest.TestCase):
    def test_asken以外のURLはgetで拒否する(self):
        launcher = _Launcher()
        browser = _make(launcher)

        with self.assertRaises(FetchError) as ctx:
            browser.get("https://example.com/x")

        self.assertEqual(
            str(ctx.exception),
            "Refusing to open URL outside https://www.asken.jp: "
            "https://example.com/x",
        )
        self.assertEqual(launcher.launches, 0)

    def test_askenに見せかけたURLはget_bytesで拒否する(self):
        browser = _make(_Launcher())

        with self.assertRaises(FetchError) as ctx:
            browser.get_bytes("https://www.asken.jp.evil.example/p.jpg")

        self.assertEqual(
            str(ctx.exception),
            "Refusing to open URL outside https://www.asken.jp: "
            "https://www.asken.jp.evil.example/p.jpg",
        )


class GetTest(unittest.TestCase):
    def test_最終URLと本文を返す(self):
        browser = _make(_Launcher())

        page = browser.get(LOGIN_URL)

        self.assertEqual(page.url, LOGIN_URL)
        self.assertEqual(page.text, f"<html>{LOGIN_URL}</html>")

    def test_チャレンジ202が通過するまで待つ(self):
        launcher = _Launcher(statuses=(202,))
        browser = _make(launcher)
        original_start = browser._ensure_started

        def start_and_arm_challenge():
            original_start()
            page = launcher.pages[0]
            page.on_wait = lambda: page.handler(_Response(page, 200))

        browser._ensure_started = start_and_arm_challenge

        page = browser.get(LOGIN_URL)

        self.assertEqual(page.url, LOGIN_URL)

    def test_チャレンジ後のリダイレクト3xxの間も待つ(self):
        launcher = _Launcher(statuses=(202,))
        browser = _make(launcher)
        original_start = browser._ensure_started
        later = [302, 200]

        def start_and_arm():
            original_start()
            page = launcher.pages[0]
            page.on_wait = lambda: page.handler(_Response(page, later.pop(0)))

        browser._ensure_started = start_and_arm

        page = browser.get(LOGIN_URL)

        self.assertEqual(later, [])
        self.assertEqual(page.url, LOGIN_URL)

    def test_遷移の確定待ちで本文を取れなければやり直す(self):
        launcher = _Launcher()
        browser = _make(launcher)
        original_start = browser._ensure_started

        def start_and_arm():
            original_start()
            launcher.pages[0].content_errors = [
                PlaywrightError(
                    "Page.content: Unable to retrieve content because the "
                    "page is navigating and changing the content."
                )
            ]

        browser._ensure_started = start_and_arm

        page = browser.get(LOGIN_URL)

        self.assertEqual(page.text, f"<html>{LOGIN_URL}</html>")

    def test_チャレンジが終わらなければFetchError(self):
        browser = _make(_Launcher(statuses=(202,)))

        with mock.patch("browser.time.monotonic", side_effect=[0, 0.5, 2]):
            with self.assertRaises(FetchError) as ctx:
                browser.get(LOGIN_URL)

        self.assertEqual(
            str(ctx.exception),
            "Challenge did not clear within 1 seconds at /login",
        )

    def test_403はFetchErrorでブラウザは再起動しない(self):
        launcher = _Launcher(statuses=(403, 200))
        browser = _make(launcher)

        with self.assertRaises(FetchError) as ctx:
            browser.get(LOGIN_URL)
        browser.get(LOGIN_URL)

        self.assertEqual(str(ctx.exception), "HTTP 403 at /login")
        self.assertEqual(launcher.launches, 1)


class RecoveryTest(unittest.TestCase):
    def test_Playwrightのエラーでresetし次の呼び出しで再起動する(self):
        launcher = _Launcher()
        browser = _make(launcher)
        browser.get(LOGIN_URL)
        launcher.pages[0].goto_error = PlaywrightError("Target closed")

        with self.assertRaises(FetchError) as ctx:
            browser.get(LOGIN_URL)
        browser.get(LOGIN_URL)

        self.assertIn(
            "Browser failed while opening /login", str(ctx.exception)
        )
        self.assertEqual(launcher.launches, 2)

    def test_再起動は最後に得たstorage_stateを使う(self):
        launcher = _Launcher(context_state={"cookies": ["fresh"]})
        browser = _make(launcher, {"cookies": ["initial"]})
        browser.get(LOGIN_URL)
        browser.storage_state()
        launcher.pages[0].goto_error = PlaywrightError("Target closed")
        with self.assertRaises(FetchError):
            browser.get(LOGIN_URL)

        browser.get(LOGIN_URL)

        self.assertEqual(
            launcher.passed_states,
            [{"cookies": ["initial"]}, {"cookies": ["fresh"]}],
        )


class StorageStateTest(unittest.TestCase):
    def test_未起動なら渡された状態をそのまま返す(self):
        browser = _make(_Launcher(), {"cookies": ["initial"]})

        self.assertEqual(browser.storage_state(), {"cookies": ["initial"]})

    def test_未起動で状態もなければNone(self):
        self.assertIsNone(_make(_Launcher()).storage_state())

    def test_読み取りに失敗しても例外を出さず最後の状態を返す(self):
        browser = _make(
            _Launcher(context_state=PlaywrightError),
            {"cookies": ["initial"]},
        )
        browser.get(LOGIN_URL)

        self.assertEqual(browser.storage_state(), {"cookies": ["initial"]})


if __name__ == "__main__":
    unittest.main()


class SubmitFormSecretTest(unittest.TestCase):
    def test_fillの失敗でも例外に入力値を含めない(self):
        launcher = _Launcher()
        browser = _make(launcher)
        browser.get(LOGIN_URL)
        page = launcher.pages[0]
        locator = mock.Mock()
        locator.count.return_value = 1
        locator.fill.side_effect = PlaywrightError(
            'Locator.fill: Timeout 1500ms exceeded.\nCall log:\n'
            '  - fill("S3cretPassw0rd!")'
        )
        page.locator = lambda selector: locator

        with self.assertRaises(FetchError) as ctx:
            browser.submit_form({"pw": "S3cretPassw0rd!"})

        self.assertEqual(
            str(ctx.exception),
            "Browser failed while submitting a form on /login: "
            "Locator.fill: Timeout 1500ms exceeded.",
        )
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)
