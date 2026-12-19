"""AskenClient のテスト用 Browser。実ブラウザもネットワークも使わない。"""

from browser import Page


class FakeBrowser:
    """URL ごとの応答 (または例外) と、送信結果の列を返す。呼び出しは記録する。"""

    def __init__(self, pages=None, submits=(), photos=None):
        self.pages = dict(pages or {})
        self.submits = list(submits)
        self.photos = dict(photos or {})
        self.get_urls = []
        self.submitted = []
        self.state = {"cookies": []}
        self.closed = False

    def get(self, url):
        self.get_urls.append(url)
        return self._resolve(self.pages[url])

    def submit_form(self, fields):
        self.submitted.append(fields)
        return self._resolve(self.submits.pop(0))

    def get_bytes(self, url):
        return self._resolve(self.photos[url])

    def storage_state(self):
        return self.state

    def close(self):
        self.closed = True

    @staticmethod
    def _resolve(result):
        if isinstance(result, Exception):
            raise result
        return result


def page(url, text):
    return Page(url=url, text=text)


def factory_for(browser):
    """AskenClient の browser_factory。受け取った保存済み状態を記録する。"""
    passed = []

    def factory(state):
        passed.append(state)
        return browser

    factory.passed = passed
    return factory
