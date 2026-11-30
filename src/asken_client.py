"""asken.jp にログインし、食事記録と食事写真を取得するクライアント。

`requests` だけを使い、ブラウザ自動化は使わない。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from urllib.parse import urlparse

import requests

from storage import read_json, write_json_atomic

logger = logging.getLogger("asken-record-audit")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
BASE_URL = "https://www.asken.jp"
MEAL_TYPES = ["breakfast", "lunch", "dinner", "sweets"]
MEAL_LABEL = {
    "breakfast": "朝食",
    "lunch": "昼食",
    "dinner": "夕食",
    "sweets": "間食",
}

EAT_DATAS_RE = re.compile(r"V2WspMeal\.eatDatas\s*=\s*(\{.*?\});", re.DOTALL)
CSRF_RE = re.compile(r'name="_csrfToken"\s+value="([^"]+)"')
PHOTO_PATH_RE = re.compile(r"/meal_photo/my_photo/[^\"'\s]+")


class LoginError(RuntimeError):
    """asken.jp への認証に失敗したときに送出する。"""


class VerificationRequired(LoginError):
    """メール認証コードによる本人認証の待ち、またはコードの拒否のときに送出する。"""


class AskenParseError(RuntimeError):
    """取得したページの構造が想定と異なるときに送出する。"""


@dataclass
class MealRecord:
    """1 つの日付・食事区分における、メニュー項目と写真 URL。"""

    meal_type: str
    meal_label: str
    items: list[dict] = field(default_factory=list)
    photo_urls: list[str] = field(default_factory=list)

    @property
    def has_content(self) -> bool:
        """メニュー項目か写真が 1 つでも記録されているか。"""
        return bool(self.items) or bool(self.photo_urls)

    @property
    def total_energy_kcal(self) -> int:
        """メニュー項目のエネルギー (kcal) の合計。数値として解釈できない値は無視する。"""
        total = 0
        for item in self.items:
            try:
                total += int(item.get("energy_kcal") or 0)
            except (ValueError, TypeError):
                pass
        return total


class AskenClient:
    """asken.jp 向けの、セッション付きクライアント。"""

    def __init__(
        self,
        email: str,
        password: str,
        *,
        cookie_path: Path | None = None,
        code_path: Path | None = None,
    ):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA})
        self.email = email
        self.password = password
        self.cookie_path = cookie_path
        self.code_path = code_path
        self.awaiting_code = False
        self._restore_cookies()

    @property
    def code_ready(self) -> bool:
        """認証コードのファイルが置かれているか。通信はしない。"""
        return self.code_path is not None and self.code_path.exists()

    def __enter__(self) -> AskenClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self.session.close()

    def login(self) -> None:
        """asken.jp に認証し、失敗したら LoginError を送出する。

        すでに認証済みのセッションでは `GET /login` がトップページへリダイレクトされる。
        リダイレクトと、遷移先の「ログアウト」リンクの両方が揃ったときだけ、認証済みとみなす。
        メール認証コードによる本人認証のページは、認証済みの判定より先に判定する。
        認証コードは `code_path` のファイルから読み、送信の前にファイルを削除する。
        認証コードがない、または拒否されたときは VerificationRequired を送出する。
        本人認証のページで待っている間は、認証メールを再送しないよう資格情報を送り直さない。
        認証できたときは、`cookie_path` があれば Cookie を保存する。
        """
        self.awaiting_code = False
        r = self.session.get(f"{BASE_URL}/login", timeout=30)
        r.raise_for_status()
        if _is_verification_page(r):
            self._complete_verification(r)
            return
        redirected_away_from_login = (
            r.history and urlparse(r.url).path.rstrip("/") != "/login"
        )
        if redirected_away_from_login and _has_logout_link(r.text):
            self._save_cookies()
            return
        m = CSRF_RE.search(r.text)
        if not m:
            raise LoginError("CSRF token not found on login page")

        r2 = self.session.post(
            f"{BASE_URL}/login",
            data={
                "_csrfToken": m.group(1),
                "CustomerMember[email]": self.email,
                "CustomerMember[passwd_plain]": self.password,
                "CustomerMember[autologin]": "0",
            },
            timeout=30,
        )
        r2.raise_for_status()
        if _is_verification_page(r2):
            self._complete_verification(r2)
            return
        if not _has_logout_link(r2.text):
            raise LoginError("Login failed (no logout link found in response)")
        self._save_cookies()

    def complete_verification(self) -> None:
        """同じセッションで `/login/verify` を取得し、ファイルの認証コードを送る。

        資格情報は送り直さない。本人認証のページが得られず、認証済みでもなければ
        (セッションが失効したときなど) LoginError を送出し、コードのファイルは消さない。
        コードがない、または拒否されたときは VerificationRequired を送出する。
        """
        r = self.session.get(f"{BASE_URL}/login/verify", timeout=30)
        r.raise_for_status()
        if _is_verification_page(r):
            self._complete_verification(r)
        elif r.history and _has_logout_link(r.text):
            self.awaiting_code = False
            self._save_cookies()
        else:
            raise LoginError("Verification page not available")

    def _complete_verification(self, page: requests.Response) -> None:
        """本人認証のページに、ファイルの認証コードを送って認証を完了する。"""
        self._save_cookies()
        code = self._read_code()
        self.awaiting_code = not code
        if not code:
            if self.code_path is None:
                raise VerificationRequired("Email verification code required")
            raise VerificationRequired(
                "Email verification code required: write it to "
                f"{self.code_path}"
            )
        m = CSRF_RE.search(page.text)
        if not m:
            raise LoginError("CSRF token not found on verification page")

        r = self.session.post(
            f"{BASE_URL}/login/verify",
            data={"_csrfToken": m.group(1), "LoginVerification[code]": code},
            timeout=30,
        )
        r.raise_for_status()
        if _is_verification_page(r) or not _has_logout_link(r.text):
            raise VerificationRequired("Email verification code was rejected")
        logger.info("Email verification completed")
        self._save_cookies()

    def _read_code(self) -> str:
        """認証コードのファイルを読んで削除する。ファイルがなければ空文字列を返す。"""
        if self.code_path is None:
            return ""
        try:
            code = self.code_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""
        self.code_path.unlink(missing_ok=True)
        return code

    def _restore_cookies(self) -> None:
        """保存した Cookie を復元する。読めない、または形の違う項目は無視する。"""
        if self.cookie_path is None:
            return
        try:
            saved = read_json(self.cookie_path)
        except (OSError, UnicodeDecodeError):
            return
        if not isinstance(saved, list):
            return
        restored = 0
        for entry in saved:
            if not _is_cookie_entry(entry):
                continue
            self.session.cookies.set(
                entry["name"],
                entry["value"],
                domain=entry["domain"],
                path=entry["path"],
                secure=entry.get("secure", False),
                expires=entry.get("expires"),
            )
            restored += 1
        logger.debug("Restored %s saved cookies", restored)

    def _save_cookies(self) -> None:
        """セッションの Cookie を、本人だけが読める権限で保存する。"""
        if self.cookie_path is None:
            return
        cookies = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "secure": c.secure,
                "expires": c.expires,
            }
            for c in self.session.cookies
        ]
        write_json_atomic(self.cookie_path, cookies, mode=0o600)
        logger.debug("Saved session cookies")

    def fetch_meal(self, meal_type: str, date: str) -> MealRecord:
        """1 つの日付・食事区分のメニュー項目と写真 URL を取得する。

        記録のない食事のページにも `eatDatas` の代入は (空で) 存在する。
        見つからなければ構造の変化とみなして AskenParseError を送出する。
        """
        if meal_type not in MEAL_LABEL:
            raise ValueError(f"Unknown meal type: {meal_type!r}")
        r = self.session.get(
            f"{BASE_URL}/wsp/meal/{meal_type}/{date}", timeout=30
        )
        r.raise_for_status()
        m = EAT_DATAS_RE.search(r.text)
        if not m:
            raise AskenParseError(
                "V2WspMeal.eatDatas not found on meal page: "
                f"{meal_type} {date}"
            )

        items = [
            {
                "item_hash": item_hash,
                "menu_id": item.get("menu_id"),
                "menu_name": item.get("menu_name"),
                "quantity": item.get("menu_quantity"),
                "energy_kcal": item.get("energy"),
            }
            for item_hash, item in json.loads(m.group(1)).items()
        ]

        photo_urls: dict[str, str] = {}
        for path in sorted(set(PHOTO_PATH_RE.findall(r.text))):
            parts = path.rstrip("/").split("/")
            if len(parts) >= 5:
                photo_urls[parts[-2]] = "/".join(parts[:-1]) + "/fit_380x380"

        return MealRecord(
            meal_type=meal_type,
            meal_label=MEAL_LABEL[meal_type],
            items=items,
            photo_urls=list(photo_urls.values()),
        )

    def download_photo(self, url_path: str) -> bytes:
        """食事の写真をダウンロードし、生のバイト列を返す。"""
        r = self.session.get(f"{BASE_URL}{url_path}", timeout=30)
        r.raise_for_status()
        return r.content


def _has_logout_link(text: str) -> bool:
    return "ログアウト" in text or "logout" in text.lower()


def _is_verification_page(response: requests.Response) -> bool:
    on_verify_path = urlparse(response.url).path.rstrip("/") == "/login/verify"
    return on_verify_path or "LoginVerification[code]" in response.text


def _is_cookie_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    text_keys = ("name", "value", "domain", "path")
    if not all(isinstance(entry.get(k), str) for k in text_keys):
        return False
    return isinstance(entry.get("secure", False), bool) and isinstance(
        entry.get("expires"), (int, type(None))
    )
