"""asken.jp へアクセスするためのヘッドレス Chromium の境界。

asken.jp は bot 対策として JavaScript チャレンジを返すため、`requests` では
ページを取得できない。ここではブラウザの操作を `Browser` プロトコルに閉じ込め、
呼び出し側 (`asken_client`) は実ブラウザとフェイクのどちらでも動くようにする。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable, Protocol
from urllib.parse import urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

logger = logging.getLogger(__name__)

ALLOWED_ORIGIN = "https://www.asken.jp"
# チャレンジのページは HTTP 202 で返り、通過後にリダイレクト (3xx) を経て
# 本来のページへ遷移する。最終ページの応答が届くまでは遷移の途中として扱う。
CHALLENGE_STATUS = 202
DEFAULT_TIMEOUT_SECONDS = 60
_POLL_INTERVAL_SECONDS = 0.5


class FetchError(RuntimeError):
    """ブラウザ経由の取得に失敗したときに送出する。次のサイクルで再試行できる。"""


@dataclass(frozen=True)
class Page:
    """ナビゲーション後の最終 URL と本文。"""

    url: str
    text: str


class Browser(Protocol):
    """`AskenClient` が必要とするブラウザ操作。単一スレッドから直列に使う。"""

    def get(self, url: str) -> Page:
        """URL を開き、チャレンジの通過を待って最終 URL と本文を返す。

        4xx/5xx、チャレンジが制限時間内に終わらない場合、
        `https://www.asken.jp` 以外の URL の場合は `FetchError`。
        """
        ...

    def submit_form(self, fields: dict[str, str]) -> Page:
        """開いているページの入力欄 (`name` 属性) へ値を入れてフォームを送信する。

        hidden の `_csrfToken` はページ内にあるため渡さない。入力欄が無ければ `FetchError`。
        """
        ...

    def get_bytes(self, url: str) -> bytes:
        """URL の本文をバイト列で返す。`get` / `submit_form` が見るページは変えない。"""
        ...

    def storage_state(self) -> dict | None:
        """永続化用のセッション状態を返す。ブラウザが使えなくても例外を出さない。"""
        ...

    def close(self) -> None:
        """ブラウザを閉じる。"""
        ...


def _is_transient(status: int | None) -> bool:
    return status == CHALLENGE_STATUS or (
        status is not None and 300 <= status < 400
    )


def _check_origin(url: str) -> None:
    if url != ALLOWED_ORIGIN and not url.startswith(ALLOWED_ORIGIN + "/"):
        raise FetchError(
            f"Refusing to open URL outside {ALLOWED_ORIGIN}: {url}"
        )


class PlaywrightBrowser:
    """Playwright 経由の `Browser`。最初の呼び出しで Chromium を遅延起動する。

    Playwright のエラー (クラッシュ・タイムアウト) は `FetchError` に変換して内部状態を
    捨て、次の呼び出しで最後に得た `storage_state` から再起動する。
    """

    def __init__(
        self,
        executable_path: str,
        storage_state: dict | None = None,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        start_playwright: Callable = sync_playwright,
    ):
        self._executable_path = executable_path
        self._last_state = storage_state
        self._timeout_seconds = timeout_seconds
        self._start_playwright = start_playwright
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._nav_status: int | None = None

    def _ensure_started(self) -> None:
        if self._page is not None:
            return
        logger.info("Launching Chromium")
        self._playwright = self._start_playwright().start()
        self._browser = self._playwright.chromium.launch(
            executable_path=self._executable_path,
            headless=False,
            args=["--headless=new"],
        )
        self._context = self._browser.new_context(
            storage_state=self._last_state
        )
        self._page = self._context.new_page()
        self._page.set_default_timeout(self._timeout_seconds * 1000)
        self._page.on("response", self._record_navigation_status)

    def _record_navigation_status(self, response) -> None:
        if (
            response.request.is_navigation_request()
            and response.frame == self._page.main_frame
        ):
            self._nav_status = response.status

    def _release_resources(self) -> None:
        """ブラウザを閉じる。壊れた可能性があるときも使い、次の呼び出しで再起動させる。"""
        for release in (
            getattr(self._browser, "close", None),
            getattr(self._playwright, "stop", None),
        ):
            if release is None:
                continue
            try:
                release()
            except PlaywrightError as exc:
                logger.warning(
                    "Failed to release browser resource (%s)",
                    type(exc).__name__,
                )
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None

    def _wait_for_settled_page(self, url_path: str) -> None:
        """チャレンジ (HTTP 202) を通過し、最終ページの読み込みが終わるまで待つ。"""
        deadline = time.monotonic() + self._timeout_seconds
        if self._nav_status == CHALLENGE_STATUS:
            logger.info("Waiting for challenge to clear on %s", url_path)
        while _is_transient(self._nav_status):
            if time.monotonic() >= deadline:
                raise FetchError(
                    f"Challenge did not clear within "
                    f"{self._timeout_seconds} seconds at {url_path}"
                )
            # time.sleep ではイベントが処理されず、チャレンジ通過後の応答を受け取れない。
            self._page.wait_for_timeout(_POLL_INTERVAL_SECONDS * 1000)
        self._page.wait_for_load_state("load")
        if self._nav_status is not None and self._nav_status >= 400:
            raise FetchError(f"HTTP {self._nav_status} at {url_path}")

    def _snapshot(self) -> Page:
        """最終ページの本文を返す。応答の受信直後は遷移の確定待ちのため、制限時間までやり直す。"""
        deadline = time.monotonic() + self._timeout_seconds
        while True:
            try:
                return Page(url=self._page.url, text=self._page.content())
            except PlaywrightError as exc:
                if (
                    "page is navigating" not in str(exc)
                    or time.monotonic() >= deadline
                ):
                    raise
                self._page.wait_for_timeout(_POLL_INTERVAL_SECONDS * 1000)

    def get(self, url: str) -> Page:
        _check_origin(url)
        path = urlparse(url).path
        try:
            self._ensure_started()
            self._nav_status = None
            self._page.goto(url, wait_until="load")
            self._wait_for_settled_page(path)
            return self._snapshot()
        except PlaywrightError as exc:
            self._release_resources()
            raise FetchError(
                f"Browser failed while opening {path}: {exc}"
            ) from exc

    def submit_form(self, fields: dict[str, str]) -> Page:
        page_path = "(browser not started)"
        try:
            self._ensure_started()
            page_path = urlparse(self._page.url).path
            for name, value in fields.items():
                locator = self._page.locator(f'[name="{name}"]')
                if locator.count() == 0:
                    raise FetchError(
                        f'Form field "{name}" not found on {page_path}'
                    )
                locator.fill(value)
            first = self._page.locator(f'[name="{next(iter(fields))}"]')
            self._nav_status = None
            with self._page.expect_navigation(wait_until="load"):
                first.evaluate("el => el.form.requestSubmit()")
            self._wait_for_settled_page(page_path)
            return self._snapshot()
        except PlaywrightError as exc:
            self._release_resources()
            # Playwright のエラー文の Call log には fill() に渡した値が含まれる。
            # 資格情報をログと例外メッセージに出さないよう、1 行目だけを残して原因も切る。
            summary = str(exc).split("\n", 1)[0]
            raise FetchError(
                f"Browser failed while submitting a form on {page_path}: "
                f"{summary}"
            ) from None

    def get_bytes(self, url: str) -> bytes:
        _check_origin(url)
        path = urlparse(url).path
        try:
            self._ensure_started()
            tab = self._context.new_page()
            try:
                response = tab.goto(url, wait_until="load")
                if response is None or response.status >= 400:
                    status = "none" if response is None else response.status
                    raise FetchError(f"HTTP status {status} at {path}")
                return response.body()
            finally:
                tab.close()
        except PlaywrightError as exc:
            self._release_resources()
            raise FetchError(
                f"Browser failed while downloading {path}: {exc}"
            ) from exc

    def storage_state(self) -> dict | None:
        if self._context is not None:
            try:
                self._last_state = self._context.storage_state()
            except PlaywrightError as exc:
                logger.warning(
                    "Failed to read browser storage state (%s)",
                    type(exc).__name__,
                )
        return self._last_state

    def close(self) -> None:
        self._release_resources()
