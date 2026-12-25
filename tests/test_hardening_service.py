"""Cookie scoping, response redaction, page-load limits and login verdicts. All offline."""

import asyncio

import pytest
from selenium.common.exceptions import TimeoutException
from yarl import URL

from badminton_bot.services.sports_center_webservice import (
    PAGE_LOAD_TIMEOUT_SECONDS,
    Court,
)
from badminton_bot.services.zhongshan_sports_center_webservice import (
    ZhongshanSportsCenterWebService,
)
from badminton_bot.services.zhongzheng_sports_center_webservice import (
    ZhongzhengSportsCenterWebService,
)
from tests.test_sports_center_webservice import (
    RecordingSession,
    _FakeDriver,
    _FakeElement,
    build_without_browser,
)

SERVICE_CLASSES = [ZhongshanSportsCenterWebService, ZhongzhengSportsCenterWebService]
CHROME = "badminton_bot.services.sports_center_webservice.webdriver.Chrome"
LOGIN_WAIT = "badminton_bot.services.sports_center_webservice.LOGIN_WAIT_SECONDS"


class TestCookiesStayOnTheBookingSite:
    """網站若轉址到別的主機或 http，登入 cookie 不能跟著送出去。"""

    @staticmethod
    def _cookies_sent_to(service_cls, url: str) -> dict[str, str]:
        service = build_without_browser(service_cls)

        async def scenario():
            async with service.create_session(
                cookies={"ASP.NET_SessionId": "SECRET"}, referer="https://example.invalid/"
            ) as session:
                sent = session.cookie_jar.filter_cookies(URL(url))
                return {name: morsel.value for name, morsel in sent.items()}

        return asyncio.run(scenario())

    @pytest.mark.parametrize("service_cls", SERVICE_CLASSES)
    def test_the_booking_site_receives_them(self, service_cls):
        service = build_without_browser(service_cls)
        for url in (
            service_cls.login_page_url,
            service._generate_booking_url(2026, 9, 17, 20, 1196),
        ):
            assert self._cookies_sent_to(service_cls, url) == {"ASP.NET_SessionId": "SECRET"}

    @pytest.mark.parametrize("service_cls", SERVICE_CLASSES)
    def test_another_host_does_not(self, service_cls):
        assert self._cookies_sent_to(service_cls, "https://example.com/") == {}

    @pytest.mark.parametrize("service_cls", SERVICE_CLASSES)
    def test_plain_http_does_not(self, service_cls):
        url = URL(service_cls.login_page_url).with_scheme("http")
        assert self._cookies_sent_to(service_cls, str(url)) == {}


class TestResultCodeIsMatchedWhole:
    @pytest.mark.parametrize("service_cls", SERVICE_CLASSES)
    @pytest.mark.parametrize("code", ["10", "20"])
    def test_a_longer_code_is_unknown(self, service_cls, code):
        service = build_without_browser(service_cls)
        with pytest.raises(RuntimeError, match=code):
            service._is_booking_success(text=f"PT=1&X={code}")


class TestUnreadableResponseIsNotDumped:
    """log 會傳給作者，看不懂的頁面只記摘要，不記內文。"""

    def test_only_a_summary_is_recorded(self, caplog):
        body = "<span id='lab_Name'>王小明</span>" + "x" * 5000
        service = build_without_browser(ZhongzhengSportsCenterWebService)

        async def scenario():
            ready = asyncio.Event()
            ready.set()
            return await service.booking_courts(
                session=RecordingSession(body=body, status=503),
                booking_url="https://example.invalid/book",
                hour=20,
                ready_event=ready,
                court=Court("羽球7-4", 1199),
            )

        attempt = asyncio.run(scenario())
        assert attempt.success is None
        for text in (attempt.error, caplog.text):
            assert "王小明" not in text
            assert "HTTP 503" in text
            assert str(len(body)) in text


class _LoadingDriver:
    """Chrome 開得起來，但登入頁載入時拋出指定的錯誤。"""

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.limit: float | None = None
        self.quit_calls = 0

    def set_page_load_timeout(self, seconds: float) -> None:
        self.limit = seconds

    def get(self, url: str) -> None:
        assert self.limit is not None, "載入頁面之前就要設好上限"
        if self.error:
            raise self.error

    def quit(self) -> None:
        self.quit_calls += 1


class TestPageLoadLimit:
    """Selenium 預設等 300 秒，比登入到開搶的三分鐘還長。"""

    def test_the_limit_is_set_before_loading(self, monkeypatch):
        driver = _LoadingDriver()
        monkeypatch.setattr(CHROME, lambda options=None: driver)
        service = ZhongzhengSportsCenterWebService("A123456789", "secret")
        assert driver.limit == PAGE_LOAD_TIMEOUT_SECONDS
        assert PAGE_LOAD_TIMEOUT_SECONDS <= 60
        service._quit_driver()

    def test_a_slow_page_still_gets_a_login_attempt(self, monkeypatch, caplog):
        """逾時可能只是某張圖卡住，表單已經能用；交給 login() 自己判斷。"""
        driver = _LoadingDriver(TimeoutException("timeout"))
        monkeypatch.setattr(CHROME, lambda options=None: driver)
        service = ZhongzhengSportsCenterWebService("A123456789", "secret")
        assert "登入頁" in caplog.text
        assert driver.quit_calls == 0
        service._quit_driver()

    def test_any_other_failure_closes_chrome(self, monkeypatch):
        driver = _LoadingDriver(OSError("chromedriver 連不上"))
        monkeypatch.setattr(CHROME, lambda options=None: driver)
        with pytest.raises(OSError):
            ZhongzhengSportsCenterWebService("A123456789", "secret")
        assert driver.quit_calls == 1


class _NoWelcomeDriver(_FakeDriver):
    """送出後沒有歡迎訊息；錯誤欄位的文字由測試決定。"""

    def __init__(self, error_text: str) -> None:
        super().__init__(alert_texts=("一", "二"))
        self.elements["showerror3"] = _FakeElement(error_text)
        self._delayed_selectors["//span[@id='lab_Name']"] = 10**6


class TestLoginRejected:
    """只有網站真的說帳密有錯，才能叫使用者檢查帳密。"""

    @staticmethod
    def _login(monkeypatch, error_text):
        monkeypatch.setattr(LOGIN_WAIT, 0.2)
        service = build_without_browser(ZhongzhengSportsCenterWebService)
        service._driver = _NoWelcomeDriver(error_text)
        service._SportsCenterWebService__is_login = False
        service._SportsCenterWebService__username = "A123456789"
        service._SportsCenterWebService__password = "secret"
        service.login()
        service._quit_driver()
        return service

    def test_an_error_message_from_the_site_is_a_rejection(self, monkeypatch):
        service = self._login(monkeypatch, "帳號或密碼錯誤")
        assert service.login_status is False
        assert service.login_rejected is True

    def test_silence_from_the_site_is_not(self, monkeypatch, caplog):
        service = self._login(monkeypatch, "")
        assert service.login_status is False
        assert service.login_rejected is False
        assert "沒有等到登入結果" in caplog.text
