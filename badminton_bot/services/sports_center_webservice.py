"""Service to interacte with Sports Center Website"""

import asyncio
import logging
import re
import ssl
import statistics
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from typing import Callable

import aiohttp
import certifi
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support import expected_conditions
from selenium.webdriver.support.ui import WebDriverWait
from yarl import URL

from badminton_bot.utils.errors import describe_error

# 登入頁的提醒視窗與元素都是延遲出現的。登入本身在開搶前三分鐘執行，等久一點不影響搶場地
LOGIN_WAIT_SECONDS = 10

# 載入頁面的上限。Selenium 預設等 300 秒，比登入到開搶的三分鐘還長，
# 網站一卡住就會直接錯過開搶
PAGE_LOAD_TIMEOUT_SECONDS = 30

SLOT_AVAILABLE = "可訂"
SLOT_TAKEN = "已訂"
SLOT_UNKNOWN = "未知"

# 連線池上限。aiohttp 是 HTTP/1.1，一條連線一次只跑一個請求；
# 開搶時最多 MAX_REQUESTS = 12 個請求同時送出，上限必須大於 12，
# 否則部分請求會在開放瞬間排隊等連線。多出的留給探測與偵察。
CONNECTION_LIMIT = 20

# DNS 快取存活秒數，讓開搶那一刻不必再解析一次。
DNS_CACHE_SECONDS = 300

# aiohttp 預設 15 秒，短於探測階段的隨機間隔（12~25 秒）。沿用預設值的話，
# 連線會在兩次探測之間被回收，每次探測都得重新握手 —— 量到的 RTT 會被
# 握手成本汙染，無法代表開搶時那條熱連線，連帶讓 RTT/2 的補償失準。
KEEPALIVE_TIMEOUT_SECONDS = 60

# 開搶之前的每一個請求（時鐘探測、預熱）都卡在關鍵路徑上，而 aiohttp 預設是
# total=300 秒。請求「卡住」不會拋出任何例外，try/except 攔不到，只有 timeout 攔得到；
# 一發卡住的探測就足以吃掉整段倒數，讓預熱與搶場地根本輪不到。
SESSION_TIMEOUT_SECONDS = 5.0
CONNECT_TIMEOUT_SECONDS = 3.0

# 搶場地的請求是在截止時刻之後才送出的，後面沒有任何排程在等它。
# 丟掉「到底有沒有搶到」的紀錄比多等一會兒更糟 —— 儀表是使用者唯一的回饋，
# 所以這一發單獨放寬上限。
BOOKING_TIMEOUT_SECONDS = 30.0


# 單程飛行時間的上限。台灣主機超過這個數，代表量到的不是網路飛行時間。
MAX_ONE_WAY_SECONDS = 0.2

# 握手包含 TCP 一個往返加 TLS 一個往返（TLS 1.3），也就是四段單程。
HANDSHAKE_ONE_WAY_TRIPS = 4


@dataclass(frozen=True)
class Court:
    """One bookable court: its display name and the site's venue id (QPid)."""

    name: str
    qpid: int


@dataclass
class HandshakeTiming:
    """Network flight time measured from connection setup, not from responses.

    Half the response time is the obvious flight-time estimate and it is wrong
    against a slow origin: this booking site was measured taking ~5 seconds to
    answer on an already-warmed connection, nearly all of it application work.
    A TCP/TLS handshake contains no application processing at all, so it is the
    one thing on the wire that measures the network alone.
    """

    handshake_samples: list[float] = field(default_factory=list)

    def record(self, seconds: float) -> None:
        """Record one connection setup, excluding DNS."""
        if seconds > 0:
            self.handshake_samples.append(seconds)

    @property
    def one_way_estimate(self) -> float:
        """Estimated one-way flight time in seconds, or 0.0 with no samples.

        Returns 0.0 rather than guessing when every connection was reused —
        no compensation is safer than a compensation built on nothing.
        """
        if not self.handshake_samples:
            return 0.0

        median = statistics.median(self.handshake_samples)
        return min(median / HANDSHAKE_ONE_WAY_TRIPS, MAX_ONE_WAY_SECONDS)


def build_handshake_tracer(
    timing: HandshakeTiming,
) -> aiohttp.TraceConfig:
    """Wire aiohttp's tracing so every fresh connection reports its setup cost.

    Args:
        timing (HandshakeTiming): the collector to fill.

    Returns:
        aiohttp.TraceConfig: attach this to the session.
    """
    trace = aiohttp.TraceConfig()

    async def _on_dns_start(session, context, params):
        context.dns_started_at = time.perf_counter()

    async def _on_dns_end(session, context, params):
        started_at = getattr(context, "dns_started_at", None)
        if started_at is not None:
            context.dns_seconds = time.perf_counter() - started_at

    async def _on_connection_start(session, context, params):
        context.connection_started_at = time.perf_counter()

    async def _on_connection_end(session, context, params):
        started_at = getattr(context, "connection_started_at", None)
        if started_at is None:
            return

        # connection_create 包含 DNS，扣掉才是純粹的 TCP + TLS 握手
        elapsed = time.perf_counter() - started_at
        timing.record(elapsed - getattr(context, "dns_seconds", 0.0))

    trace.on_dns_resolvehost_start.append(_on_dns_start)
    trace.on_dns_resolvehost_end.append(_on_dns_end)
    trace.on_connection_create_start.append(_on_connection_start)
    trace.on_connection_create_end.append(_on_connection_end)

    return trace


@dataclass
class WarmUpResult:
    """What one warm-up request revealed about the connection."""

    url: str
    ok: bool
    connection: str | None = None
    keep_alive: str | None = None


@dataclass
class BookingAttempt:
    """One booking request, with the timings needed to tune the next run."""

    hour: int
    url: str
    sent_epoch: float
    rtt: float
    server_date: str | None
    success: bool | None
    error: str | None
    court_name: str = ""
    qpid: int = 0


# Selenium 與 aiohttp 共用同一個 UA，否則登入與搶場地會用不同身分出現在對方的 log 裡。
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)


def build_tls_context() -> ssl.SSLContext:
    """Build a TLS context that verifies the site's certificate against certifi.

    Returns:
        ssl.SSLContext: verifies both the certificate chain and the hostname.
    """
    # 連線帶著登入 cookie，不驗憑證的話同網段（例如公共 Wi-Fi）的人就能冒充網站偷走它。
    # 用 certifi 自帶的清單，而不是系統預設路徑：打包版在球友電腦上不一定找得到後者。
    return ssl.create_default_context(cafile=certifi.where())


def build_cookie_jar(cookies: dict[str, str], site_url: str) -> aiohttp.CookieJar:
    """Hold the login cookies so that only the booking site, over HTTPS, gets them.

    Cookies handed straight to ClientSession belong to no host, so a redirect
    would carry them to whatever server it points at.

    Args:
        cookies (dict[str, str]): the authenticated cookies from Selenium.
        site_url (str): any URL on the booking site.

    Returns:
        aiohttp.CookieJar: attach this to the session.
    """
    scoped = SimpleCookie()
    for name, value in cookies.items():
        scoped[name] = value
        scoped[name]["path"] = "/"
        scoped[name]["secure"] = True

    jar = aiohttp.CookieJar()
    jar.update_cookies(scoped, response_url=URL(site_url))
    return jar


def parse_booking_result(text: str) -> bool:
    """Read the platform's PT=1&X=<code> verdict out of a booking response.

    Args:
        text (str): the response body.

    Raises:
        RuntimeError: neither verdict is present. The message summarises the
            page without quoting it: it ends up in log files that friends send
            to the author, and the page may carry the member's details.

    Returns:
        bool: True when booked, False when the slot was refused.
    """
    codes = set(re.findall(r"PT=1&X=(\d+)", text))
    if "2" in codes:
        return False
    if "1" in codes:
        return True

    found = "、".join(sorted(codes)) or "無"
    raise RuntimeError(f"搶場地未知的結果（回應 {len(text)} 字元，結果代碼：{found}）")


def build_browser_headers(referer: str) -> dict[str, str]:
    """Assemble the headers an ordinary browser would send on this navigation.

    aiohttp's default User-Agent announces itself as a Python script. Note the
    trade-off: the TLS fingerprint and header order still say Python, so on a
    site with fingerprinting this is a claim that can be caught out. On a local
    sports centre's ASP.NET system that is very unlikely, and looking ordinary
    in the access log is worth more.

    Args:
        referer (str): the page this request would have been clicked from.

    Returns:
        dict[str, str]: headers for the aiohttp session.
    """
    return {
        "User-Agent": BROWSER_USER_AGENT,
        "Referer": referer,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }


class BrowserUnavailable(RuntimeError):
    """本機找不到可用的 Chrome，或瀏覽器無法啟動。"""


def build_chrome_options() -> Options:
    """Build the headless Chrome options shared by login and the self-check."""
    options = webdriver.ChromeOptions()

    # run chrome browser without UI
    options.add_argument("--headless")

    # 模擬真實瀏覽器。必須用 --user-agent= 這個旗標，
    # 直接丟裸字串進去 Chrome 不會當成 UA 設定。
    options.add_argument(f"--user-agent={BROWSER_USER_AGENT}")

    return options


def check_browser() -> None:
    """Start headless Chrome on about:blank and quit, never touching a booking site.

    Raises:
        BrowserUnavailable: Chrome cannot be started or driven.
    """
    driver = None
    try:
        driver = webdriver.Chrome(options=build_chrome_options())
        driver.get("about:blank")
    except Exception as exc:
        # 給使用者看的訊息只有一句話，真正的原因（版本不符、權限…）要留在 log 裡
        logging.exception("瀏覽器自我檢查失敗")
        raise BrowserUnavailable(
            "找不到可用的 Google Chrome，請先安裝 Chrome 並確認網路連線"
        ) from exc
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                logging.warning("關閉自我檢查用的瀏覽器失敗")


class SportsCenterWebService(ABC):
    sport_center_name: str
    login_page_url: str
    booking_window_days: int
    courts: tuple[Court, ...]

    # 登入後要不要用列表頁的 Date 標頭量伺服器時鐘。回應時間超過 0.3 秒左右就不可能收斂，
    # 這種網站要設成 False，省下注定失敗的請求，直接用 NTP
    probes_server_clock: bool = True

    # 網站明確拒絕了這組帳密。和「網站沒回應」分開，才不會叫人去檢查沒有錯的密碼
    login_rejected: bool = False

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

        if cls is SportsCenterWebService:
            return

        required_attrs = [
            "sport_center_name",
            "login_page_url",
            "booking_window_days",
            "courts",
        ]

        for attr in required_attrs:
            if attr not in cls.__dict__:
                raise TypeError(f"{cls.__name__} must define class attribute '{attr}'")

    def __init__(self, username: str, password: str) -> None:
        cls = type(self)
        self.__is_login = False
        self.__username = username
        self.__password = password
        options = self.get_default_chrome_options()

        logging.info("開啟 Chrome 瀏覽器")
        self._driver = webdriver.Chrome(options=options)

        logging.info("開啟%s登入頁", cls.sport_center_name)
        try:
            self._driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT_SECONDS)
            self._driver.get(cls.login_page_url)
        except WebDriverException as error:
            # 逾時可能只是某個圖檔卡住，表單已經能用；真的不能用的話 login() 會判定失敗
            logging.warning("登入頁沒有完整載入：%s", describe_error(error))
        except BaseException:
            # __init__ 拋出時 __exit__ 不會被呼叫，Chrome 得在這裡關
            self._quit_driver()
            raise

    def get_default_chrome_options(self) -> Options:
        """Setting default chrome browser options and return

        Returns:
            Options: Chrome options object
        """
        return build_chrome_options()

    def _quit_driver(self) -> None:
        """Quit Chrome once; later calls (e.g. from __del__) are no-ops."""
        # 瀏覽器有可能還沒開起來就失敗，這時不需要（也無法）關閉，
        # 否則 __del__ 拋出的 AttributeError 會蓋掉原本真正的錯誤
        driver = getattr(self, "_driver", None)
        if driver is None:
            return

        self._driver = None
        logging.info("關閉瀏覽器")
        try:
            driver.quit()
        except Exception:
            # 搶完之後才在收尾時拋出，會把搶場地的結果蓋掉
            logging.warning("關閉瀏覽器失敗", exc_info=True)

    def __del__(self) -> None:
        self._quit_driver()

    def __enter__(self):
        # __enter__ 拋出時 __exit__ 不會被呼叫，Chrome 得在這裡關
        try:
            self.login()
        except BaseException:
            self._quit_driver()
            raise
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        # 離開時一定關掉 Chrome，不能等垃圾回收：取消時 traceback 會讓物件多活一陣子
        try:
            self.logout()
        except Exception:
            # 登出失敗不能往外拋：搶完之後拋出來會蓋掉搶場地的結果（或取消）
            logging.warning("登出失敗", exc_info=True)
        finally:
            self._quit_driver()

    def login(self) -> None:
        """輸入帳密並且登入網路預約平台"""
        if self.__is_login:
            cls = type(self)
            welcome_message = self._get_login_user_name_from_website()
            logging.error(
                "%s，您已經登入%s網路預約系統", welcome_message, cls.sport_center_name
            )

            return

        # 登入途中任何失敗（提醒視窗沒出現、找不到元素…）都當成沒登入：
        # 讓引擎拋 LoginFailed，並由 __exit__ 照常關掉 Chrome
        try:
            self.__is_login = self._submit_login()
        except Exception:
            logging.exception("登入過程發生錯誤，視為登入失敗")
            self.__is_login = False

    def _submit_login(self) -> bool:
        """Dismiss the reminders, fill in the form and submit it.

        Returns:
            bool: whether the site greeted us as logged in.
        """
        # 兩個提醒視窗是頁面載入完才跳出來的（實測約 0.5 ~ 1 秒），所以要輪詢等待。
        # 不能用 lambda d: d.switch_to.alert，WebDriverWait 預設只忽略 NoSuchElementException，
        # alert 還沒跳出時丟的 NoAlertPresentException 會直接往外拋，等於只看了一次就放棄。
        for order in ("第一", "第二"):
            alert = WebDriverWait(self._driver, timeout=LOGIN_WAIT_SECONDS).until(
                expected_conditions.alert_is_present()
            )
            logging.debug("%s個彈出視窗訊息： %s", order, alert.text)
            alert.accept()

        # 詐騙提醒的 SweetAlert2 視窗是兩個 alert 關掉之後才渲染出來的（實測只差約 50 毫秒），
        # find_element 沒有隱含等待，立刻找會 NoSuchElementException
        checkbox = self._wait_for_element(
            self._find_checkbox_element, require_displayed=True
        )
        checkbox.click()

        logging.info("登入中...")
        username_input_box = self._find_username_input_box_element()
        password_input_box = self._find_password_input_box_element()
        username_input_box.send_keys(self.__username)
        password_input_box.send_keys(self.__password)

        try:
            self._driver.execute_script("DoSubmit()")

            # DoSubmit() 會重新導向頁面，歡迎訊息不會馬上出現在 DOM 裡，
            # 不等的話會誤判成登入失敗
            welcome_message = self._wait_for_element(
                self._get_login_user_name_from_website
            )
        except Exception:
            message = self._get_login_failed_message().text.strip()
            self.login_rejected = bool(message)
            logging.error("%s", message or "沒有等到登入結果，網站也沒有顯示錯誤訊息")
            return False

        logging.info("%s 登入成功!", welcome_message.text)
        return True

    def _wait_for_element(
        self,
        find_element_func: Callable[[], WebElement],
        require_displayed: bool = False,
    ) -> WebElement:
        """輪詢等待延遲渲染的元素出現後回傳

        WebDriverWait 預設就會忽略 NoSuchElementException，所以元素還沒渲染出來時會繼續等。

        Args:
            find_element_func (Callable[[], WebElement]): 回傳目標元素的函式
            require_displayed (bool, optional): 是否要等到元素可見（要點擊的元素才需要）。
                Defaults to False.

        Returns:
            WebElement: 已經出現的目標元素
        """

        def _found(driver) -> WebElement | bool:
            element = find_element_func()
            if require_displayed and not element.is_displayed():
                return False

            return element

        return WebDriverWait(self._driver, timeout=LOGIN_WAIT_SECONDS).until(_found)

    @abstractmethod
    def _get_login_user_name_from_website(self) -> str:
        pass

    @abstractmethod
    def _find_checkbox_element(self) -> WebElement:
        pass

    @abstractmethod
    def _find_username_input_box_element(self) -> WebElement:
        pass

    @abstractmethod
    def _find_password_input_box_element(self) -> WebElement:
        pass

    @abstractmethod
    def _get_login_failed_message(self) -> WebElement:
        pass

    def logout(self) -> None:
        """登出網路預約平台"""
        if not self.__is_login:
            logging.error("已是登出狀態")

            return

        logout_button = self._get_logout_button()
        # 點擊登出按鈕，觸發 onclick 事件
        logout_button.click()
        # 等待頁面加載或跳轉
        self._driver.implicitly_wait(
            5
        )  # TODO 可以調整等待時間，或者使用 WebDriverWait 來精確控制

        if self._is_logout_success():
            logging.info("登出成功")
            self.__is_login = False
        else:
            logging.info("登出失敗")

    @abstractmethod
    def _get_logout_button(self) -> WebElement:
        pass

    @abstractmethod
    def _is_logout_success(self) -> bool:
        pass

    @property
    def login_status(self) -> bool:
        return self.__is_login

    def get_cookies(self) -> dict[str, str] | None:
        """取得登入後 session 中的 cookies

        Returns:
            dict[str, str] | None: 未登入的話回傳空，有登入則回傳所有 cookies
        """
        if not self.__is_login:
            logging.error("未登入，無法取得 cookies")

        cookies = self._driver.get_cookies()
        return {cookie["name"]: cookie["value"] for cookie in cookies}

    def create_session(
        self, cookies: dict[str, str], referer: str
    ) -> aiohttp.ClientSession:
        """Build the session the race runs on.

        An explicit connector is what makes warming up worthwhile: the default
        one would drop the pooled connection between probes.

        Args:
            cookies (dict[str, str]): the authenticated cookies from Selenium.
            referer (str): the page the booking requests would be clicked from.

        The session-wide timeout guards the pre-deadline path: a request that
        stalls raises nothing, so only a deadline can stop it eating the
        countdown. The booking request overrides it with a longer one of its own.

        Returns:
            aiohttp.ClientSession: a session with pooled, browser-looking requests.
        """
        self.handshake_timing = HandshakeTiming()
        connector = aiohttp.TCPConnector(
            limit=CONNECTION_LIMIT,
            ttl_dns_cache=DNS_CACHE_SECONDS,
            keepalive_timeout=KEEPALIVE_TIMEOUT_SECONDS,
            ssl=build_tls_context(),
        )

        return aiohttp.ClientSession(
            connector=connector,
            cookie_jar=build_cookie_jar(cookies, type(self).login_page_url),
            headers=build_browser_headers(referer=referer),
            trace_configs=[build_handshake_tracer(self.handshake_timing)],
            timeout=aiohttp.ClientTimeout(
                total=SESSION_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS
            ),
        )

    async def warm_up(self, session, count: int) -> list[WarmUpResult]:
        """Open read-only assets so `count` hot connections wait in the pool.

        Everything the booking request would otherwise pay for at the opening
        instant — DNS, the TCP handshake, the TLS handshake — happens here.

        Args:
            session: the aiohttp session.
            count (int): how many connections to warm, one per booking request
                (never fewer than two).

        Returns:
            list[WarmUpResult]: one entry per warm-up URL, in URL order.
        """
        urls = self._generate_warm_up_urls(count)

        async def _open(url: str) -> WarmUpResult:
            try:
                async with session.get(url) as response:
                    # 一定要把 body 讀完，aiohttp 才會把連線還回連線池 ——
                    # 沒讀完的連線會被關掉，預熱就白做了。
                    # 用 read() 而不是 text()：預熱抓的是圖片，拿位元組去解
                    # UTF-8 會直接拋例外，而我們根本不需要內容。
                    await response.read()
                    return WarmUpResult(
                        url=url,
                        ok=True,
                        connection=response.headers.get("Connection"),
                        keep_alive=response.headers.get("Keep-Alive"),
                    )
            except Exception as error:
                logging.warning("預熱請求失敗（%s）：%s", url, describe_error(error))
                return WarmUpResult(url=url, ok=False)

        results = await asyncio.gather(*(_open(url) for url in urls))

        for result in results:
            if result.ok:
                logging.info(
                    "預熱完成：Connection=%s Keep-Alive=%s",
                    result.connection or "（無）",
                    result.keep_alive or "（無）",
                )
                if (result.connection or "").lower() == "close":
                    logging.warning(
                        "伺服器要求關閉連線，預熱無效，開搶時仍需重新握手"
                    )

        return list(results)

    async def fetch_list_page(
        self, session, year: int, month: int, day: int, timeout_seconds: float
    ) -> str | None:
        """Fetch the read-only list page, for inspecting slot state.

        Split out from warm-up because this page is slow (4-5 seconds measured)
        and warm-up sits in a ten-second window. Never raises: an inspection
        failing must not cost the booking.

        Args:
            session: the aiohttp session.
            year (int): target booking year.
            month (int): target booking month.
            day (int): target booking day.
            timeout_seconds (float): this request's own limit. The session-wide
                five seconds is shorter than the page itself takes, so relying
                on it guarantees a timeout.

        Returns:
            str | None: the page body, or None if it could not be fetched.
        """
        url = self._generate_list_page_url(year=year, month=month, day=day)
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=timeout_seconds)
            ) as response:
                return await response.text()
        except Exception as error:
            logging.warning("取得場地列表頁失敗：%s", describe_error(error))
            return None

    async def booking_courts(
        self,
        session,
        booking_url: str,
        hour: int,
        ready_event: asyncio.Event,
        court: Court,
    ) -> BookingAttempt:
        """Fire one pre-built booking request the moment the event is set.

        The URL is built and this coroutine is scheduled well before the
        deadline, so the only work left at the opening instant is the send.

        Never raises. An unrecognised response is recorded in the result rather
        than thrown, because one request blowing up must not take the other
        booking down with it.

        Args:
            session: the aiohttp session.
            booking_url (str): the URL assembled ahead of time.
            hour (int): the hour being booked, for logging.
            ready_event (asyncio.Event): released at the send instant.
            court (Court): the court being booked, recorded in the result.

        Returns:
            BookingAttempt: the outcome and its timings.
        """
        await ready_event.wait()

        sent_epoch = time.time()
        started = time.perf_counter()

        try:
            async with session.get(
                booking_url, timeout=aiohttp.ClientTimeout(total=BOOKING_TIMEOUT_SECONDS)
            ) as response:
                text = await response.text()
                rtt = time.perf_counter() - started
                server_date = response.headers.get("Date")
                status = response.status
        except Exception as error:
            logging.error("%s %d 點的場地請求失敗：%s", court.name, hour, describe_error(error))
            return BookingAttempt(
                hour=hour,
                url=booking_url,
                sent_epoch=sent_epoch,
                rtt=time.perf_counter() - started,
                server_date=None,
                success=None,
                error=describe_error(error),
                court_name=court.name,
                qpid=court.qpid,
            )

        try:
            success = self._is_booking_success(text=text)
            error = None
        except RuntimeError as runtime_error:
            success = None
            error = f"HTTP {status}：{runtime_error}"
            logging.error(
                "%s %d 點的場地回應無法判讀：%s", court.name, hour, error
            )

        if success is True:
            logging.info("%s %d ~ %d 點的場地預約成功", court.name, hour, hour + 1)
        elif success is False:
            logging.info("%s %d ~ %d 點的場地預約失敗", court.name, hour, hour + 1)

        return BookingAttempt(
            hour=hour,
            url=booking_url,
            sent_epoch=sent_epoch,
            rtt=rtt,
            server_date=server_date,
            success=success,
            error=error,
            court_name=court.name,
            qpid=court.qpid,
        )

    @abstractmethod
    def _generate_booking_url(
        self, year: int, month: int, day: int, hour: int, qpid: int
    ) -> str:
        pass

    @abstractmethod
    def _is_booking_success(self, text: str) -> bool:
        pass

    @abstractmethod
    def _generate_list_page_url(self, year: int, month: int, day: int) -> str:
        """唯讀的場地列表頁（StepFlag=2）。探測、預熱與狀態偵察都用這一頁。"""

    def parse_slot_state(self, html: str, hour: int, qpid: int) -> str:
        """Read the target court's state for one hour off the read-only list page.

        A bookable cell carries the site's own click handler, Step3Action(QPid,
        QTime); a cell already taken does not. Both centres run the same ASP.NET
        platform, so one parser serves them both. The hour is matched with an
        optional leading zero because the two sites pad it differently.

        The distinction that matters is between "taken" and "unknown": before
        the booking window opens the page may not render that day at all, and
        reporting that as taken would be a lie.

        Args:
            html (str): the list page body.
            hour (int): the hour to look up.
            qpid (int): the court's venue id.

        Returns:
            str: SLOT_AVAILABLE, SLOT_TAKEN or SLOT_UNKNOWN.
        """
        bookable = re.compile(
            rf"Step3Action\(\s*{qpid}\s*,\s*0?{hour}\s*\)"
        )
        # 我們的場地出現在頁面上（任何時段皆可），才有資格說「已訂」；
        # 只是字串裡湊巧出現這個數字不算 —— 中山的 QPid=84 太短，
        # 很容易在圖檔名或 id 裡撞到，那會謊報成已訂。
        mentioned = re.compile(rf"Step3Action\(\s*{qpid}\s*,")

        if bookable.search(html):
            return SLOT_AVAILABLE

        if mentioned.search(html):
            return SLOT_TAKEN

        return SLOT_UNKNOWN

    def parse_available_courts(self, html: str, hour: int) -> list[int]:
        """Every court id still bookable at this hour, read off the list page.

        Deliberately data-driven rather than checked against a hardcoded court
        table: only two court ids on this platform were ever confirmed, and the
        question this answers — how many courts survived the opening instant —
        is exactly the one a stale table would get wrong.

        An empty list means the hour was swept clean, which is what a real
        millisecond race looks like. Several courts still free means the race
        was not lost on timing at all.

        Args:
            html (str): the list page body.
            hour (int): the hour to inspect.

        Returns:
            list[int]: bookable court ids, sorted and deduplicated.
        """
        bookable = re.compile(rf"Step3Action\(\s*(\d+)\s*,\s*0?{hour}\s*\)")

        return sorted({int(qpid) for qpid in bookable.findall(html)})

    @abstractmethod
    def _static_asset_urls(self) -> tuple[str, ...]:
        """靜態資源網址（互不相同），用來預熱連線。由 Cloudflare 邊緣直接回，不碰應用伺服器。"""

    def _generate_warm_up_urls(self, count: int) -> tuple[str, ...]:
        """URLs to open concurrently, leaving one hot connection per request.

        One connection per booking request because HTTP/1.1 runs one request
        per connection. Every URL is *different* because a browser loading a
        page in parallel is ordinary traffic, whereas the same URL fetched
        many times at once is not.

        Static assets rather than the list page: warming up needs the
        connection, not the content, and the list page was measured taking
        4-5 seconds. An edge-served asset answers in tens of milliseconds.

        Args:
            count (int): number of booking requests about to be fired.

        Returns:
            tuple[str, ...]: max(2, min(count, assets available)) asset URLs.
        """
        assets = self._static_asset_urls()
        return assets[: max(2, min(count, len(assets)))]
