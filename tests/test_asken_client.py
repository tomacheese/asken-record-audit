"""あすけんクライアントのテスト。ブラウザもネットワークも使わず、`Browser` をフェイクに差し替える。"""
import json
import logging
import os

import pytest

import asken_client
from asken_client import (
    AskenClient,
    AskenParseError,
    LoginError,
    MealRecord,
    VerificationRequired,
)
from browser import FetchError
from fake_browser import FakeBrowser, factory_for, page

LOGIN_URL = "https://www.asken.jp/login"
LOGIN_PAGE = '<form><input name="_csrfToken" value="tok123"></form>'
LOGGED_IN_PAGE = '<a href="/logout">ログアウト</a>'
TOP_URL = "https://www.asken.jp/"
VERIFY_URL = "https://www.asken.jp/login/verify"
VERIFY_PAGE = (
    '<form><input name="_csrfToken" value="vtok456">'
    '<input name="LoginVerification[code]"></form>'
)
VERIFY_PAGE_WITH_LOGOUT_TEXT = VERIFY_PAGE + "<a>ログアウト</a>"
CODE = "482915"
STATE = {"cookies": [{"name": "sid", "value": "cookie-secret"}]}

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


def login_page():
    return page(LOGIN_URL, LOGIN_PAGE)


def verify_page():
    return page(VERIFY_URL, VERIFY_PAGE)


def logged_in_page():
    return page(TOP_URL, LOGGED_IN_PAGE)


def make_client(browser, **kwargs):
    return AskenClient(
        "user@example.com",
        "s3cret-pass",
        browser_factory=factory_for(browser),
        **kwargs,
    )


@pytest.fixture
def paths(tmp_path):
    return dict(
        cookie_path=tmp_path / "session_cookies.json",
        code_path=tmp_path / "verification_code.txt",
    )


def test_login_submits_credentials_only():
    browser = FakeBrowser(
        pages={LOGIN_URL: login_page()}, submits=[logged_in_page()]
    )

    make_client(browser).login()

    assert browser.submitted == [
        {
            "CustomerMember[email]": "user@example.com",
            "CustomerMember[passwd_plain]": "s3cret-pass",
        }
    ]


def test_login_skips_submit_when_already_logged_in():
    browser = FakeBrowser(pages={LOGIN_URL: logged_in_page()})

    make_client(browser).login()

    assert browser.submitted == []


def test_login_does_not_treat_logout_text_on_login_url_as_logged_in():
    browser = FakeBrowser(
        pages={LOGIN_URL: page(LOGIN_URL, LOGIN_PAGE + "<a>ログアウト</a>")},
        submits=[logged_in_page()],
    )

    make_client(browser).login()

    assert len(browser.submitted) == 1


def test_login_without_csrf_token_raises():
    browser = FakeBrowser(pages={LOGIN_URL: page(LOGIN_URL, "<html></html>")})

    with pytest.raises(LoginError) as excinfo:
        make_client(browser).login()

    assert str(excinfo.value) == "CSRF token not found on login page"


def test_login_without_logout_link_raises_without_leaking_credentials():
    browser = FakeBrowser(
        pages={LOGIN_URL: login_page()},
        submits=[page(TOP_URL, "<html>failed</html>")],
    )

    with pytest.raises(LoginError) as excinfo:
        make_client(browser).login()

    assert str(excinfo.value) == (
        "Login failed (no logout link found in response)"
    )


def test_fetch_error_during_login_propagates():
    browser = FakeBrowser(pages={LOGIN_URL: FetchError("HTTP 403 at /login")})

    with pytest.raises(FetchError, match="HTTP 403 at /login"):
        make_client(browser).login()


def test_fetch_meal_parses_items_and_deduplicated_photos():
    url = "https://www.asken.jp/wsp/meal/lunch/2026-10-23"
    browser = FakeBrowser(pages={url: page(url, MEAL_PAGE)})

    meal = make_client(browser).fetch_meal("lunch", "2026-10-23")

    assert browser.get_urls == [url]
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
    url = "https://www.asken.jp/wsp/meal/sweets/2026-10-23"
    browser = FakeBrowser(pages={url: page(url, EMPTY_MEAL_PAGE)})

    meal = make_client(browser).fetch_meal("sweets", "2026-10-23")

    assert meal == MealRecord(
        meal_type="sweets", meal_label="間食", items=[], photo_urls=[]
    )
    assert meal.has_content is False


@pytest.mark.parametrize(
    "text",
    [
        "<html>maintenance</html>",
        "<script>V2WspMeal.init();</script>",
        LOGIN_PAGE,
    ],
)
def test_fetch_meal_raises_when_page_structure_is_unexpected(text):
    url = "https://www.asken.jp/wsp/meal/dinner/2026-10-23"
    browser = FakeBrowser(pages={url: page(url, text)})

    with pytest.raises(AskenParseError) as excinfo:
        make_client(browser).fetch_meal("dinner", "2026-10-23")

    assert str(excinfo.value) == (
        "V2WspMeal.eatDatas not found on meal page: dinner 2026-10-23"
    )


def test_fetch_meal_rejects_unknown_meal_type():
    browser = FakeBrowser()

    with pytest.raises(ValueError, match="Unknown meal type: 'brunch'"):
        make_client(browser).fetch_meal("brunch", "2026-10-23")

    assert browser.get_urls == []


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
    path = "/meal_photo/my_photo/aaa111/fit_380x380"
    browser = FakeBrowser(
        photos={f"https://www.asken.jp{path}": b"\xff\xd8jpeg"}
    )

    assert make_client(browser).download_photo(path) == b"\xff\xd8jpeg"


def test_context_manager_closes_browser():
    browser = FakeBrowser()

    with make_client(browser):
        pass

    assert browser.closed is True


def test_meal_types_and_labels_are_consistent():
    assert set(asken_client.MEAL_TYPES) == set(asken_client.MEAL_LABEL)


# --- 本人認証 (メール認証コード) ---


def test_login_without_code_raises_verification_required_without_submit(
    paths,
):
    browser = FakeBrowser(pages={LOGIN_URL: verify_page()})
    client = make_client(browser, **paths)

    with pytest.raises(VerificationRequired) as excinfo:
        client.login()

    assert str(excinfo.value) == (
        f"Email verification code required: write it to {paths['code_path']}"
    )
    assert client.awaiting_code is True
    assert browser.submitted == []


def test_login_without_code_path_raises_verification_required():
    browser = FakeBrowser(pages={LOGIN_URL: verify_page()})

    with pytest.raises(VerificationRequired) as excinfo:
        make_client(browser).login()

    assert str(excinfo.value) == "Email verification code required"


def test_login_submits_code_from_file_and_deletes_it(paths):
    paths["code_path"].write_text(f" {CODE}\n", encoding="utf-8")
    browser = FakeBrowser(
        pages={LOGIN_URL: verify_page()}, submits=[logged_in_page()]
    )
    client = make_client(browser, **paths)

    client.login()

    assert browser.submitted == [{"LoginVerification[code]": CODE}]
    assert not paths["code_path"].exists()
    assert client.awaiting_code is False


def test_login_treats_empty_code_file_as_missing(paths):
    paths["code_path"].write_text("  \n", encoding="utf-8")
    browser = FakeBrowser(pages={LOGIN_URL: verify_page()})

    with pytest.raises(VerificationRequired, match="code required"):
        make_client(browser, **paths).login()

    assert browser.submitted == []


def test_login_submit_redirected_to_verification_saves_state_and_waits(paths):
    browser = FakeBrowser(
        pages={LOGIN_URL: login_page()}, submits=[verify_page()]
    )
    browser.state = STATE

    with pytest.raises(VerificationRequired, match="code required"):
        make_client(browser, **paths).login()

    saved = json.loads(paths["cookie_path"].read_text(encoding="utf-8"))
    assert saved == {"storage_state": STATE}
    assert len(browser.submitted) == 1


def test_login_does_not_treat_verification_page_as_logged_in(paths):
    browser = FakeBrowser(
        pages={
            LOGIN_URL: page(VERIFY_URL, VERIFY_PAGE_WITH_LOGOUT_TEXT)
        }
    )

    with pytest.raises(VerificationRequired, match="code required"):
        make_client(browser, **paths).login()

    assert browser.submitted == []


def test_login_rejected_code_raises_and_deletes_code_file(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    browser = FakeBrowser(
        pages={LOGIN_URL: verify_page()},
        submits=[page(VERIFY_URL, VERIFY_PAGE_WITH_LOGOUT_TEXT)],
    )

    with pytest.raises(VerificationRequired) as excinfo:
        make_client(browser, **paths).login()

    assert str(excinfo.value) == "Email verification code was rejected"
    assert not paths["code_path"].exists()


def test_login_verification_page_without_csrf_token_raises(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    no_csrf = page(VERIFY_URL, "<input name='LoginVerification[code]'>")
    browser = FakeBrowser(pages={LOGIN_URL: no_csrf})

    with pytest.raises(LoginError) as excinfo:
        make_client(browser, **paths).login()

    assert str(excinfo.value) == "CSRF token not found on verification page"


def test_fetch_error_on_code_submit_keeps_session_and_deletes_code(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    browser = FakeBrowser(
        pages={LOGIN_URL: verify_page()}, submits=[FetchError("slow")]
    )
    browser.state = STATE

    with pytest.raises(FetchError, match="slow"):
        make_client(browser, **paths).login()

    saved = json.loads(paths["cookie_path"].read_text(encoding="utf-8"))
    assert saved == {"storage_state": STATE}
    assert not paths["code_path"].exists()
    assert browser.submitted == [{"LoginVerification[code]": CODE}]


def test_verification_never_leaks_secrets(paths, caplog):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    browser = FakeBrowser(
        pages={LOGIN_URL: verify_page()},
        submits=[page(VERIFY_URL, VERIFY_PAGE)],
    )
    caplog.set_level(logging.DEBUG, logger="asken-record-audit")

    with pytest.raises(VerificationRequired) as excinfo:
        make_client(browser, **paths).login()

    text = caplog.text + str(excinfo.value)
    for secret in (CODE, "s3cret-pass", "cookie-secret"):
        assert secret not in text


def test_successful_verification_logs_without_code(paths, caplog):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    browser = FakeBrowser(
        pages={LOGIN_URL: verify_page()}, submits=[logged_in_page()]
    )
    caplog.set_level(logging.INFO, logger="asken-record-audit")

    make_client(browser, **paths).login()

    assert "Email verification completed" in caplog.text
    assert CODE not in caplog.text


# --- セッション状態の保存と復元 ---


def test_successful_login_saves_state_with_mode_0600(paths):
    browser = FakeBrowser(
        pages={LOGIN_URL: login_page()}, submits=[logged_in_page()]
    )
    browser.state = STATE

    make_client(browser, **paths).login()

    saved = json.loads(paths["cookie_path"].read_text(encoding="utf-8"))
    assert saved == {"storage_state": STATE}
    assert os.stat(paths["cookie_path"]).st_mode & 0o777 == 0o600


def test_already_logged_in_login_saves_state(paths):
    browser = FakeBrowser(pages={LOGIN_URL: logged_in_page()})
    browser.state = STATE

    make_client(browser, **paths).login()

    saved = json.loads(paths["cookie_path"].read_text(encoding="utf-8"))
    assert saved == {"storage_state": STATE}


def test_none_storage_state_does_not_overwrite_saved_file(paths):
    paths["cookie_path"].write_text(
        json.dumps({"storage_state": STATE}), encoding="utf-8"
    )
    browser = FakeBrowser(pages={LOGIN_URL: logged_in_page()})
    browser.state = None

    make_client(browser, **paths).login()

    saved = json.loads(paths["cookie_path"].read_text(encoding="utf-8"))
    assert saved == {"storage_state": STATE}


def test_saved_state_is_passed_to_browser_factory(paths):
    paths["cookie_path"].write_text(
        json.dumps({"storage_state": STATE}), encoding="utf-8"
    )
    factory = factory_for(FakeBrowser())

    AskenClient("u", "p", browser_factory=factory, **paths)

    assert factory.passed == [STATE]


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '[{"name": "sid", "value": "v", "domain": "d", "path": "/"}]',
        '{"storage_state": []}',
        '{"other": {}}',
        "null",
    ],
)
def test_unusable_state_file_is_ignored(paths, content):
    paths["cookie_path"].write_text(content, encoding="utf-8")
    factory = factory_for(FakeBrowser())

    AskenClient("u", "p", browser_factory=factory, **paths)

    assert factory.passed == [None]


def test_missing_state_file_passes_none(paths):
    factory = factory_for(FakeBrowser())

    AskenClient("u", "p", browser_factory=factory, **paths)

    assert factory.passed == [None]


def test_no_files_are_written_without_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    browser = FakeBrowser(
        pages={LOGIN_URL: login_page()}, submits=[logged_in_page()]
    )

    make_client(browser).login()

    assert list(tmp_path.iterdir()) == []


# --- complete_verification ---


def test_code_ready_reflects_the_code_file(paths):
    client = make_client(FakeBrowser(), **paths)

    assert client.code_ready is False
    paths["code_path"].write_text(CODE, encoding="utf-8")
    assert client.code_ready is True


def test_code_ready_is_false_without_code_path():
    assert make_client(FakeBrowser()).code_ready is False


def test_complete_verification_gets_verify_page_and_posts_code_only(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    browser = FakeBrowser(
        pages={VERIFY_URL: verify_page()}, submits=[logged_in_page()]
    )
    browser.state = STATE

    make_client(browser, **paths).complete_verification()

    assert browser.get_urls == [VERIFY_URL]
    assert browser.submitted == [{"LoginVerification[code]": CODE}]
    saved = json.loads(paths["cookie_path"].read_text(encoding="utf-8"))
    assert saved == {"storage_state": STATE}


def test_complete_verification_clears_awaiting_when_already_authenticated(
    paths,
):
    browser = FakeBrowser(
        pages={
            LOGIN_URL: verify_page(),
            VERIFY_URL: logged_in_page(),
        }
    )
    client = make_client(browser, **paths)
    with pytest.raises(VerificationRequired):
        client.login()
    assert client.awaiting_code is True

    client.complete_verification()

    assert client.awaiting_code is False
    assert browser.submitted == []


def test_complete_verification_without_code_raises_without_submit(paths):
    browser = FakeBrowser(pages={VERIFY_URL: verify_page()})

    with pytest.raises(VerificationRequired, match="code required"):
        make_client(browser, **paths).complete_verification()

    assert browser.submitted == []


def test_complete_verification_rejected_code_stops_awaiting(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    browser = FakeBrowser(
        pages={VERIFY_URL: verify_page()},
        submits=[verify_page()],
    )
    client = make_client(browser, **paths)

    with pytest.raises(VerificationRequired, match="was rejected"):
        client.complete_verification()

    assert client.awaiting_code is False


def test_complete_verification_keeps_code_when_session_has_expired(paths):
    paths["code_path"].write_text(CODE, encoding="utf-8")
    browser = FakeBrowser(pages={VERIFY_URL: login_page()})

    with pytest.raises(LoginError) as excinfo:
        make_client(browser, **paths).complete_verification()

    assert str(excinfo.value) == "Verification page not available"
    assert paths["code_path"].read_text(encoding="utf-8") == CODE
    assert browser.submitted == []
