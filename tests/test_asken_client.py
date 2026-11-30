"""あすけんクライアントのテスト。ネットワークには出ず、セッションを偽物に差し替える。"""
import json
import logging
import os

import pytest
from requests.cookies import RequestsCookieJar

import asken_client
from asken_client import (
    AskenClient,
    AskenParseError,
    LoginError,
    MealRecord,
    VerificationRequired,
)

LOGIN_URL = "https://www.asken.jp/login"
LOGIN_PAGE = '<form><input name="_csrfToken" value="tok123"></form>'
LOGGED_IN_PAGE = '<a href="/logout">ログアウト</a>'
VERIFY_URL = "https://www.asken.jp/login/verify"
VERIFY_PAGE = (
    '<form><input name="_csrfToken" value="vtok456">'
    '<input name="LoginVerification[code]"></form>'
)
VERIFY_PAGE_WITH_LOGOUT_TEXT = VERIFY_PAGE + "<a>ログアウト</a>"
CODE = "482915"

MEAL_PAGE = """
<script>
V2WspMeal.eatDatas = {
  "h1": {"menu_id": "1", "menu_name": "ご飯",
         "menu_quantity": "1", "energy": "156"},
  "h2": {"menu_id": "2", "menu_name": "味噌汁",
         "menu_quantity": "1", "energy": "40"}
};
</script>
<img src="/meal_photo/my_photo/aaa111/original">
<img src="/meal_photo/my_photo/aaa111/thumb">
<img src="/meal_photo/my_photo/bbb222/original">
"""

EMPTY_MEAL_PAGE = "<script>V2WspMeal.eatDatas = {};</script>"


class FakeResponse:
    def __init__(self, text="", content=b"", url="", history=None):
        self.text = text
        self.content = content
        self.url = url
        self.history = history or []

    def raise_for_status(self):
        pass


def login_page():
    return FakeResponse(LOGIN_PAGE, url=LOGIN_URL)


class FakeSession:
    def __init__(self, get_responses=(), post_responses=()):
        self.headers = {}
        self.cookies = RequestsCookieJar()
        self.get_responses = list(get_responses)
        self.post_responses = list(post_responses)
        self.get_calls = []
        self.post_calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return self.get_responses.pop(0)

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self.post_responses.pop(0)

    def close(self):
        self.closed = True


def make_client(session, **kwargs):
    client = AskenClient("user@example.com", "s3cret-pass", **kwargs)
    client.session = session
    return client


def verify_page():
    return FakeResponse(VERIFY_PAGE, url=VERIFY_URL, history=[FakeResponse()])


def test_login_posts_credentials_with_csrf_token():
    session = FakeSession(
        get_responses=[login_page()],
        post_responses=[FakeResponse(LOGGED_IN_PAGE)],
    )

    make_client(session).login()

    url, kwargs = session.post_calls[0]
    assert url == "https://www.asken.jp/login"
    assert kwargs["data"] == {
        "_csrfToken": "tok123",
        "CustomerMember[email]": "user@example.com",
        "CustomerMember[passwd_plain]": "s3cret-pass",
        "CustomerMember[autologin]": "0",
    }


def test_login_skips_post_when_already_logged_in():
    session = FakeSession(
        get_responses=[
            FakeResponse(
                LOGGED_IN_PAGE,
                url="https://www.asken.jp/",
                history=[FakeResponse()],
            )
        ],
    )

    make_client(session).login()

    assert session.post_calls == []


def test_login_without_csrf_token_raises():
    session = FakeSession(
        get_responses=[FakeResponse("<html></html>", url=LOGIN_URL)],
    )

    with pytest.raises(LoginError, match="CSRF token not found on login page"):
        make_client(session).login()


def test_login_without_logout_link_raises_without_leaking_credentials():
    session = FakeSession(
        get_responses=[login_page()],
        post_responses=[FakeResponse("<html>failed</html>")],
    )

    with pytest.raises(LoginError) as excinfo:
        make_client(session).login()

    assert str(excinfo.value) == (
        "Login failed (no logout link found in response)"
    )


def test_fetch_meal_parses_items_and_deduplicated_photos():
    session = FakeSession(get_responses=[FakeResponse(MEAL_PAGE)])

    meal = make_client(session).fetch_meal("lunch", "2026-10-23")

    assert session.get_calls[0][0] == (
        "https://www.asken.jp/wsp/meal/lunch/2026-10-23"
    )
    assert meal == MealRecord(
        meal_type="lunch",
        meal_label="昼食",
        items=[
            {
                "item_hash": "h1",
                "menu_id": "1",
                "menu_name": "ご飯",
                "quantity": "1",
                "energy_kcal": "156",
            },
            {
                "item_hash": "h2",
                "menu_id": "2",
                "menu_name": "味噌汁",
                "quantity": "1",
                "energy_kcal": "40",
            },
        ],
        photo_urls=[
            "/meal_photo/my_photo/aaa111/fit_380x380",
            "/meal_photo/my_photo/bbb222/fit_380x380",
        ],
    )


def test_fetch_meal_returns_empty_record_for_empty_meal():
    session = FakeSession(get_responses=[FakeResponse(EMPTY_MEAL_PAGE)])

    meal = make_client(session).fetch_meal("sweets", "2026-10-23")

    assert meal == MealRecord(
        meal_type="sweets", meal_label="間食", items=[], photo_urls=[]
    )
    assert meal.has_content is False


@pytest.mark.parametrize(
    "page",
    [
        "<html>maintenance</html>",
        "<script>V2WspMeal.init();</script>",
    ],
)
def test_fetch_meal_raises_when_page_structure_is_unexpected(page):
    session = FakeSession(get_responses=[FakeResponse(page)])

    with pytest.raises(AskenParseError) as excinfo:
        make_client(session).fetch_meal("dinner", "2026-10-23")

    assert str(excinfo.value) == (
        "V2WspMeal.eatDatas not found on meal page: dinner 2026-10-23"
    )


def test_fetch_meal_rejects_unknown_meal_type():
    session = FakeSession()

    with pytest.raises(ValueError, match="Unknown meal type: 'brunch'"):
        make_client(session).fetch_meal("brunch", "2026-10-23")

    assert session.get_calls == []


def test_total_energy_ignores_non_numeric_values():
    meal = MealRecord(
        meal_type="lunch",
        meal_label="昼食",
        items=[
            {"energy_kcal": "100"},
            {"energy_kcal": "abc"},
            {"energy_kcal": None},
            {"energy_kcal": 50},
        ],
    )

    assert meal.total_energy_kcal == 150


def test_download_photo_returns_bytes():
    photo = FakeResponse(content=b"\xff\xd8jpeg")
    session = FakeSession(get_responses=[photo])

    data = make_client(session).download_photo(
        "/meal_photo/my_photo/aaa111/fit_380x380"
    )

    assert data == b"\xff\xd8jpeg"
    assert session.get_calls[0][0] == (
        "https://www.asken.jp/meal_photo/my_photo/aaa111/fit_380x380"
    )


def test_context_manager_closes_session():
    client = AskenClient("u", "p")
    session = FakeSession()
    client.session = session

    with client:
        pass

    assert session.closed is True


def test_meal_types_and_labels_are_consistent():
    assert set(asken_client.MEAL_TYPES) == set(asken_client.MEAL_LABEL)


# --- 本人認証 (メール認証コード) ---


@pytest.fixture
def paths(tmp_path):
    return dict(
        cookie_path=tmp_path / "session_cookies.json",
        code_path=tmp_path / "verification_code.txt",
    )


def logged_in_response():
    return FakeResponse(LOGGED_IN_PAGE, url="https://www.asken.jp/")


def test_login_without_code_raises_verification_required_without_post(paths):
    session = FakeSession(get_responses=[verify_page()])

    with pytest.raises(VerificationRequired) as excinfo:
        make_client(session, **paths).login()

    assert str(excinfo.value) == (
        f"Email verification code required: write it to {paths['code_path']}"
    )
    assert session.post_calls == []


def test_login_submits_code_from_file_and_deletes_it(paths):
    paths["code_path"].write_text(f" {CODE}\n", encoding="utf-8")
    session = FakeSession(
        get_responses=[verify_page()],
        post_responses=[logged_in_response()],
    )

    make_client(session, **paths).login()

    url, kwargs = session.post_calls[0]
    assert url == "https://www.asken.jp/login/verify"
    assert kwargs["data"] == {
        "_csrfToken": "vtok456",
        "LoginVerification[code]": CODE,
    }
    assert not paths["code_path"].exists()


def test_login_treats_empty_code_file_as_missing(paths):
    paths["code_path"].write_text("  \n", encoding="utf-8")
    session = FakeSession(get_responses=[verify_page()])

    with pytest.raises(VerificationRequired, match="code required"):
        make_client(session, **paths).login()

    assert session.post_calls == []


def test_login_post_redirected_to_verification_saves_cookies_and_waits(paths):
    session = FakeSession(
        get_responses=[login_page()],
        post_responses=[verify_page()],
    )
    session.cookies.set(
        "sid", "cookie-secret", domain="www.asken.jp", path="/"
    )

    with pytest.raises(VerificationRequired, match="code required"):
        make_client(session, **paths).login()

    saved = json.loads(paths["cookie_path"].read_text(encoding="utf-8"))
    assert [
        (c["name"], c["value"], c["domain"], c["path"]) for c in saved
    ] == [("sid", "cookie-secret", "www.asken.jp", "/")]
    assert len(session.post_calls) == 1


def test_login_rejected_code_raises_and_deletes_code_file(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    session = FakeSession(
        get_responses=[verify_page()],
        post_responses=[
            FakeResponse(VERIFY_PAGE_WITH_LOGOUT_TEXT, url=VERIFY_URL)
        ],
    )

    with pytest.raises(VerificationRequired) as excinfo:
        make_client(session, **paths).login()

    assert str(excinfo.value) == "Email verification code was rejected"
    assert not paths["code_path"].exists()


def test_login_does_not_treat_verification_page_as_logged_in(paths):
    session = FakeSession(
        get_responses=[
            FakeResponse(
                VERIFY_PAGE_WITH_LOGOUT_TEXT,
                url=VERIFY_URL,
                history=[FakeResponse()],
            )
        ],
    )

    with pytest.raises(VerificationRequired):
        make_client(session, **paths).login()

    assert session.post_calls == []


def test_login_without_code_path_raises_verification_required():
    session = FakeSession(get_responses=[verify_page()])

    with pytest.raises(
        VerificationRequired, match="^Email verification code required$"
    ):
        make_client(session).login()


def test_login_verification_page_without_csrf_token_raises(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    page = FakeResponse(
        '<input name="LoginVerification[code]">', url=VERIFY_URL
    )
    session = FakeSession(get_responses=[page])

    with pytest.raises(
        LoginError, match="CSRF token not found on verification page"
    ):
        make_client(session, **paths).login()


def test_verification_never_leaks_secrets(paths, caplog):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    session = FakeSession(
        get_responses=[verify_page()],
        post_responses=[FakeResponse(VERIFY_PAGE, url=VERIFY_URL)],
    )
    session.cookies.set(
        "sid", "cookie-secret", domain="www.asken.jp", path="/"
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(VerificationRequired) as excinfo:
            make_client(session, **paths).login()

    for secret in (CODE, "s3cret-pass", "cookie-secret", "vtok456"):
        assert secret not in str(excinfo.value)
        assert secret not in caplog.text


def test_successful_verification_logs_without_code(paths, caplog):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    session = FakeSession(
        get_responses=[verify_page()],
        post_responses=[logged_in_response()],
    )

    with caplog.at_level(logging.INFO):
        make_client(session, **paths).login()

    assert "Email verification completed" in caplog.text
    assert CODE not in caplog.text


def test_successful_login_saves_cookies_with_mode_0600(paths):
    session = FakeSession(
        get_responses=[login_page()],
        post_responses=[FakeResponse(LOGGED_IN_PAGE)],
    )
    session.cookies.set("sid", "v", domain="www.asken.jp", path="/")

    make_client(session, **paths).login()

    assert os.stat(paths["cookie_path"]).st_mode & 0o777 == 0o600


def test_cookie_file_leftover_tmp_is_reset_to_mode_0600(paths):
    leftover = paths["cookie_path"].with_suffix(".json.tmp")
    leftover.write_text("stale", encoding="utf-8")
    leftover.chmod(0o644)
    session = FakeSession(
        get_responses=[login_page()],
        post_responses=[FakeResponse(LOGGED_IN_PAGE)],
    )

    make_client(session, **paths).login()

    assert os.stat(paths["cookie_path"]).st_mode & 0o777 == 0o600


def test_cookies_are_restored_on_construction(paths):
    paths["cookie_path"].write_text(
        json.dumps(
            [
                {
                    "name": "sid",
                    "value": "restored",
                    "domain": "www.asken.jp",
                    "path": "/",
                    "secure": True,
                    "expires": None,
                }
            ]
        ),
        encoding="utf-8",
    )

    client = AskenClient("user@example.com", "s3cret-pass", **paths)

    cookie = next(iter(client.session.cookies))
    assert (cookie.name, cookie.value, cookie.domain, cookie.path) == (
        "sid",
        "restored",
        "www.asken.jp",
        "/",
    )
    assert cookie.secure is True


def test_restored_cookies_skip_post_when_already_logged_in(paths):
    session = FakeSession(
        get_responses=[
            FakeResponse(
                LOGGED_IN_PAGE,
                url="https://www.asken.jp/",
                history=[FakeResponse()],
            )
        ],
    )

    make_client(session, **paths).login()

    assert session.post_calls == []


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"\xff\xfe\x00",
        b'{"name": "sid"}',
        b'["sid", 1]',
        b'[{"name": "sid"}]',
        b'[{"name": 1, "value": "v", "domain": "d", "path": "/"}]',
    ],
)
def test_invalid_cookie_file_is_ignored(paths, content):
    paths["cookie_path"].write_bytes(content)

    client = AskenClient("user@example.com", "s3cret-pass", **paths)

    assert list(client.session.cookies) == []


def test_valid_cookie_entries_survive_invalid_siblings(paths):
    paths["cookie_path"].write_text(
        json.dumps(
            [
                {"name": "bad"},
                {
                    "name": "sid",
                    "value": "ok",
                    "domain": "www.asken.jp",
                    "path": "/",
                },
            ]
        ),
        encoding="utf-8",
    )

    client = AskenClient("user@example.com", "s3cret-pass", **paths)

    assert [c.name for c in client.session.cookies] == ["sid"]


def test_no_files_are_written_without_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    session = FakeSession(
        get_responses=[login_page()],
        post_responses=[FakeResponse(LOGGED_IN_PAGE)],
    )

    make_client(session).login()

    assert list(tmp_path.iterdir()) == []


# --- 認証コードの待機後の本人認証 (complete_verification) ---


def test_code_ready_reflects_the_code_file(paths):
    client = AskenClient("user@example.com", "s3cret-pass", **paths)
    assert client.code_ready is False

    paths["code_path"].write_text(CODE, encoding="utf-8")

    assert client.code_ready is True


def test_code_ready_is_false_without_code_path():
    assert AskenClient("user@example.com", "s3cret-pass").code_ready is False


def test_complete_verification_gets_verify_page_and_posts_code_only(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    session = FakeSession(
        get_responses=[verify_page()],
        post_responses=[logged_in_response()],
    )

    make_client(session, **paths).complete_verification()

    assert [url for url, _ in session.get_calls] == [
        "https://www.asken.jp/login/verify"
    ]
    assert [(url, kw["data"]) for url, kw in session.post_calls] == [
        (
            "https://www.asken.jp/login/verify",
            {"_csrfToken": "vtok456", "LoginVerification[code]": CODE},
        )
    ]
    assert not paths["code_path"].exists()


def test_complete_verification_saves_cookies_and_clears_awaiting(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    session = FakeSession(
        get_responses=[verify_page()],
        post_responses=[logged_in_response()],
    )
    session.cookies.set("sid", "v", domain="www.asken.jp", path="/")
    client = make_client(session, **paths)
    client.awaiting_code = True

    client.complete_verification()

    assert client.awaiting_code is False
    assert os.stat(paths["cookie_path"]).st_mode & 0o777 == 0o600


def test_complete_verification_without_code_raises_without_post(paths):
    session = FakeSession(get_responses=[verify_page()])
    client = make_client(session, **paths)

    with pytest.raises(VerificationRequired, match="code required"):
        client.complete_verification()

    assert session.post_calls == []
    assert client.awaiting_code is True


def test_complete_verification_rejected_code_stops_awaiting(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    session = FakeSession(
        get_responses=[verify_page()],
        post_responses=[FakeResponse(VERIFY_PAGE, url=VERIFY_URL)],
    )
    client = make_client(session, **paths)

    with pytest.raises(
        VerificationRequired, match="^Email verification code was rejected$"
    ):
        client.complete_verification()

    assert client.awaiting_code is False
    assert not paths["code_path"].exists()


def test_complete_verification_returns_when_already_authenticated(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    session = FakeSession(
        get_responses=[
            FakeResponse(
                LOGGED_IN_PAGE,
                url="https://www.asken.jp/",
                history=[FakeResponse()],
            )
        ],
    )

    make_client(session, **paths).complete_verification()

    assert session.post_calls == []
    assert paths["code_path"].read_text(encoding="utf-8") == CODE


def test_complete_verification_keeps_code_when_session_has_expired(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    session = FakeSession(get_responses=[login_page()])

    with pytest.raises(LoginError) as excinfo:
        make_client(session, **paths).complete_verification()

    assert str(excinfo.value) == "Verification page not available"
    assert session.post_calls == []
    assert paths["code_path"].read_text(encoding="utf-8") == CODE


def test_login_sets_awaiting_code_only_while_the_code_is_missing(paths):
    session = FakeSession(
        get_responses=[verify_page(), verify_page()],
        post_responses=[logged_in_response()],
    )
    client = make_client(session, **paths)

    with pytest.raises(VerificationRequired):
        client.login()
    assert client.awaiting_code is True

    paths["code_path"].write_text(CODE, encoding="utf-8")
    client.login()

    assert client.awaiting_code is False
