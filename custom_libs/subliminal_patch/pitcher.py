# coding=utf-8

from __future__ import absolute_import
import os
import threading
import time
import logging
import json
import base64
import requests
from collections.abc import Callable
from subliminal.cache import region
from dogpile.cache.api import NO_VALUE
from python_anticaptcha import AnticaptchaClient, NoCaptchaTaskProxylessTask, NoCaptchaTask, AnticaptchaException
from deathbycaptcha import SocketClient as DBCClient, DEFAULT_TOKEN_TIMEOUT
import six
from six.moves import range
from urllib import parse
from subliminal.exceptions import ConfigurationError


logger = logging.getLogger(__name__)


class CaptchaCancelled(BaseException):
    """The caller's time ran out or it gave up, so no further paid step is taken.

    A BaseException on purpose: the retry loops below catch Exception, and a cancelled solve must
    not be retried.
    """


class PitcherRegistry(object):
    pitchers = []
    pitchers_by_key = {}

    def register(self, cls):
        idx = len(self.pitchers)
        self.pitchers.append(cls)
        key = "%s_%s" % (cls.name, cls.needs_proxy)
        key_by_source = "%s_%s" % (cls.source, cls.needs_proxy)
        self.pitchers_by_key[key] = idx
        self.pitchers_by_key[key_by_source] = idx
        return cls

    def get_pitcher(self, name_or_site=None, with_proxy=False):
        name_or_site = name_or_site or os.environ.get("ANTICAPTCHA_CLASS")
        if not name_or_site:
            raise ConfigurationError("AntiCaptcha class not given, exiting")

        key = "%s_%s" % (name_or_site, with_proxy)

        if key not in self.pitchers_by_key:
            raise Exception("Pitcher %s not found (proxy: %s)" % (name_or_site, with_proxy))

        return self.pitchers[self.pitchers_by_key.get(key)]


registry = pitchers = PitcherRegistry()


# Seconds to stop solving with a pitcher after one of its solve attempts fails
PITCHER_COOLDOWN_SECONDS = 15 * 60


class SolveCooldown(object):
    """Cooldown gate for the solve attempts of one pitcher.

    After a failed solve, no further solves are attempted with that pitcher
    until the cooldown expires. Shared by every instance of the same pitcher.
    """

    def __init__(self, cooldown_seconds: float, clock: Callable[[], float] = time.time) -> None:
        """Create a cooldown.

        :param cooldown_seconds: Seconds to block solves after a failure.
        :param clock: Callable returning the current time in seconds.
        """
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._cooldown_until = 0.0
        self._lock = threading.Lock()

    def is_available(self) -> bool:
        """Check whether a solve may be attempted now.

        :return: True if no cooldown is active, False otherwise.
        """
        with self._lock:
            return self._clock() >= self._cooldown_until

    def report_failure(self) -> None:
        """Start the cooldown after a failed solve.

        :return: None
        """
        with self._lock:
            self._cooldown_until = self._clock() + self._cooldown_seconds

    def report_success(self) -> None:
        """Clear any active cooldown after a successful solve.

        :return: None
        """
        with self._lock:
            self._cooldown_until = 0.0


_solve_cooldowns: dict[str, SolveCooldown] = {}
_solve_cooldowns_lock = threading.Lock()


def get_solve_cooldown(name: str) -> SolveCooldown:
    """Return the shared solve cooldown for a pitcher name, creating it if needed.

    :param name: The pitcher's ``name`` attribute.
    :return: The cooldown shared by all instances of that pitcher.
    """
    with _solve_cooldowns_lock:
        if name not in _solve_cooldowns:
            _solve_cooldowns[name] = SolveCooldown(PITCHER_COOLDOWN_SECONDS)
        return _solve_cooldowns[name]


class Pitcher(object):
    name = None
    source = None
    needs_proxy = False
    tries = 3
    job = None
    client = None
    client_key = None
    website_url = None
    website_key = None
    website_name = None
    solve_time = None
    success = False

    # Optional limits a caller that has a deadline sets: a time.monotonic() value and an Event.
    # Past either, no new task is created and a wait ends. Providers that set neither are unchanged.
    deadline = None
    cancel = None

    def __init__(self, website_name, website_url, website_key, tries=3, client_key=None, deadline=None,
                 cancel=None, *args, **kwargs):
        self.tries = tries
        self.deadline = deadline
        self.cancel = cancel
        self.client_key = client_key or os.environ.get("ANTICAPTCHA_ACCOUNT_KEY")
        if not self.client_key:
            raise Exception("AntiCaptcha key not given, exiting")

        self.website_name = website_name
        self.website_key = website_key
        self.website_url = website_url
        self.success = False
        self.solve_time = None

    def get_client(self):
        raise NotImplementedError

    def get_job(self):
        raise NotImplementedError

    def _remaining(self):
        """Seconds left before the deadline, or None when there is none."""
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())

    def _check_live(self):
        remaining = self._remaining()
        if (self.cancel is not None and self.cancel.is_set()) or (
            remaining is not None and remaining <= 0
        ):
            raise CaptchaCancelled()

    def _sleep(self, seconds):
        """Sleep, but no longer than the deadline, and wake early when cancelled."""
        remaining = self._remaining()
        wait = seconds if remaining is None else min(seconds, remaining)
        if self.cancel is not None:
            self.cancel.wait(wait)
        else:
            time.sleep(wait)
        self._check_live()

    def _capped(self, seconds):
        """``seconds``, cut to what is left before the deadline."""
        remaining = self._remaining()
        return seconds if remaining is None else max(1, min(seconds, remaining))

    def _throw(self):
        self.client = self.get_client()
        self.job = self.get_job()

    def throw(self):
        """Attempt a solve, gated by the cooldown shared by this pitcher's instances.

        :return: The solver result, or None if the solve failed or is in cooldown.
        """
        cooldown = get_solve_cooldown(self.name)
        if not cooldown.is_available():
            logger.debug("%s: %s solving is in cooldown, skipping", self.website_name, self.name)
            return None

        t = time.time()
        try:
            data = self._throw()
        except Exception:
            cooldown.report_failure()
            raise

        if data:
            cooldown.report_success()
            self.solve_time = time.time() - t
            logger.info("%s: Solving took %ss", self.website_name, int(self.solve_time))
        else:
            cooldown.report_failure()
            logger.warning(
                "%s: %s solve failed, pausing it for %ss",
                self.website_name,
                self.name,
                PITCHER_COOLDOWN_SECONDS,
            )
        return data


@registry.register
class AntiCaptchaProxyLessPitcher(Pitcher):
    name = "AntiCaptchaProxyLess"
    source = "anti-captcha.com"
    host = "api.anti-captcha.com"
    language_pool = "en"
    tries = 5
    use_ssl = True
    is_invisible = False

    def __init__(self, website_name, website_url, website_key, tries=3, host=None, language_pool=None,
                 use_ssl=True, is_invisible=False, *args, **kwargs):
        super(AntiCaptchaProxyLessPitcher, self).__init__(website_name, website_url, website_key, tries=tries, *args,
                                                          **kwargs)
        self.host = host or self.host
        self.language_pool = language_pool or self.language_pool
        self.use_ssl = use_ssl
        self.is_invisible = is_invisible

    def get_client(self):
        client = AnticaptchaClient(self.client_key, self.language_pool, self.host, self.use_ssl)
        # Each request to the vendor ends by the deadline too, not only the waits between them.
        client.response_timeout = self._capped(getattr(client, "response_timeout", 5))
        return client

    def get_job(self):
        task = NoCaptchaTaskProxylessTask(website_url=self.website_url, website_key=self.website_key,
                                          is_invisible=self.is_invisible)
        return self.client.createTask(task)

    def _throw(self):
        for i in range(self.tries):
            try:
                self._check_live()
                super(AntiCaptchaProxyLessPitcher, self)._throw()
                remaining = self._remaining()
                self.job.join(maximum_time=None if remaining is None else max(1, int(remaining)),
                              on_check=lambda _elapsed, _status: self._check_live())
                ret = self.job.get_solution_response()
                if ret:
                    self.success = True
                    return ret
            except AnticaptchaException as e:
                if i >= self.tries - 1:
                    logger.error("%s: Captcha solving finally failed. Exiting", self.website_name)
                    return

                if e.error_code == 'ERROR_ZERO_BALANCE':
                    logger.error("%s: No balance left on captcha solving service. Exiting", self.website_name)
                    return

                elif e.error_code == 'ERROR_NO_SLOT_AVAILABLE':
                    logger.info("%s: No captcha solving slot available, retrying", self.website_name)
                    self._sleep(5.0)
                    continue

                elif e.error_code == 'ERROR_KEY_DOES_NOT_EXIST':
                    logger.error("%s: Bad AntiCaptcha API key", self.website_name)
                    return

                elif e.error_id is None and e.error_code == 250:
                    # timeout
                    if i < self.tries:
                        logger.info("%s: Captcha solving timed out, retrying", self.website_name)
                        self._sleep(1.0)
                        continue
                    else:
                        logger.error("%s: Captcha solving timed out three times; bailing out", self.website_name)
                        return
                raise


@registry.register
class AntiCaptchaPitcher(AntiCaptchaProxyLessPitcher):
    name = "AntiCaptcha"
    proxy = None
    needs_proxy = True
    user_agent = None
    cookies = None

    def __init__(self, *args, **kwargs):
        self.proxy = self.parse_url(kwargs.pop("proxy"))
        self.user_agent = kwargs.pop("user_agent")
        cookies = kwargs.pop("cookies", {})
        if isinstance(cookies, dict):
            self.cookies = ";".join(["%s=%s" % (k, v) for k, v in six.iteritems(cookies)])

        super(AntiCaptchaPitcher, self).__init__(*args, **kwargs)

    @staticmethod
    def parse_url(url):
        parsed = parse.urlparse(url)
        return dict(
            proxy_type=parsed.scheme,
            proxy_address=parsed.hostname,
            proxy_port=parsed.port,
            proxy_login=parsed.username,
            proxy_password=parsed.password,
        )

    def get_job(self):
        task = NoCaptchaTask(website_url=self.website_url, website_key=self.website_key, **self.proxy,
                             user_agent=self.user_agent, cookies=self.cookies, is_invisible=self.is_invisible)
        return self.client.createTask(task)


@registry.register
class DBCProxyLessPitcher(Pitcher):
    name = "DeathByCaptchaProxyLess"
    source = "deathbycaptcha.com"
    username = None
    password = None

    def __init__(self, website_name, website_url, website_key,
                 timeout=DEFAULT_TOKEN_TIMEOUT, tries=3, *args, **kwargs):
        # The account the caller built is the one used; only without one does the environment apply.
        super(DBCProxyLessPitcher, self).__init__(
            website_name, website_url, website_key, tries=tries,
            **{name: kwargs[name] for name in ("client_key", "deadline", "cancel") if name in kwargs})

        self.username, self.password = self.client_key.split(":", 1)
        self.timeout = timeout

    def get_client(self):
        return DBCClient(self.username, self.password)

    def get_job(self):
        pass

    @property
    def payload_dict(self):
        return {
            "googlekey": self.website_key,
            "pageurl": self.website_url
        }

    def _throw(self):
        super(DBCProxyLessPitcher, self)._throw()
        payload = json.dumps(self.payload_dict)
        for i in range(self.tries):
            try:
                self._check_live()
                #balance = self.client.get_balance()
                data = self.client.decode(timeout=self._capped(self.timeout), type=4, token_params=payload)
                if data and data["is_correct"] and data["text"]:
                    self.success = True
                    return data["text"]
            except:
                raise


@registry.register
class DBCPitcher(DBCProxyLessPitcher):
    name = "DeathByCaptcha"
    proxy = None
    needs_proxy = True
    proxy_type = "HTTP"

    def __init__(self, *args, **kwargs):
        self.proxy = kwargs.pop("proxy")
        super(DBCPitcher, self).__init__(*args, **kwargs)

    @property
    def payload_dict(self):
        payload = super(DBCPitcher, self).payload_dict
        payload.update({
            "proxytype": self.proxy_type,
            "proxy": self.proxy
        })
        return payload


@registry.register
class CaptchaAIProxyLessPitcher(Pitcher):
    name = "CaptchaAIProxyLess"
    source = "captchaai.com"
    vendor_name = "CaptchaAI"
    host = "https://ocr.captchaai.com"
    timeout = 180

    def __init__(self, website_name, website_url, website_key, tries=3, host=None, user_agent=None,
                 cookies=None, is_invisible=False, *args, **kwargs):
        super(CaptchaAIProxyLessPitcher, self).__init__(website_name, website_url, website_key, tries=tries, *args,
                                                        **kwargs)
        self.host = host or self.host
        self.user_agent = user_agent
        self.cookies = cookies
        self.is_invisible = is_invisible

    def get_client(self):
        # CaptchaAI exposes a 2Captcha-compatible HTTP API (in.php/res.php), so a
        # plain requests session is all that is needed, for 2Captcha itself too.
        return requests.Session()

    def get_job(self):
        # The reCAPTCHA task is created in _throw() through the in.php endpoint.
        pass

    @property
    def in_params(self):
        params = {
            "key": self.client_key,
            "method": "userrecaptcha",
            "googlekey": self.website_key,
            "pageurl": self.website_url,
            "json": 1,
        }
        if self.is_invisible:
            params["invisible"] = 1
        if self.user_agent:
            params["userAgent"] = self.user_agent
        # self.cookies is accepted for call-site compatibility but deliberately
        # NOT transmitted: it holds the provider's live session cookies, and a
        # reCAPTCHA token task does not need them. Shipping a paid provider
        # session to the captcha vendor is an exposure, not a feature.
        return params

    def _throw(self):
        self.client = self.get_client()
        for i in range(self.tries):
            try:
                self._check_live()
                resp = self.client.post("%s/in.php" % self.host, data=self.in_params, timeout=self._capped(30))
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("status") != 1:
                    request = payload.get("request")
                    if request == "ERROR_ZERO_BALANCE":
                        logger.error("%s: No balance left on captcha solving service. Exiting", self.website_name)
                        return
                    elif request == "ERROR_NO_SLOT_AVAILABLE":
                        logger.info("%s: No captcha solving slot available, retrying", self.website_name)
                        self._sleep(5.0)
                        continue
                    elif request in ("ERROR_KEY_DOES_NOT_EXIST", "ERROR_WRONG_USER_KEY"):
                        logger.error("%s: Bad %s API key", self.website_name, self.vendor_name)
                        return
                    logger.error("%s: %s returned an error: %s", self.website_name, self.vendor_name, request)
                    if i >= self.tries - 1:
                        return
                    self._sleep(5.0)
                    continue

                job_id = payload.get("request")
                # The key travels in this URL's query string, so the log
                # redaction in app/logger.py must keep covering bare "key=".
                poll_failed = False
                deadline = time.time() + self._capped(self.timeout)
                while time.time() < deadline:
                    self._sleep(5.0)
                    res = self.client.get(
                        "%s/res.php" % self.host,
                        params={"key": self.client_key, "action": "get", "id": job_id, "json": 1},
                        timeout=self._capped(30),
                    )
                    res.raise_for_status()
                    res_payload = res.json()
                    if res_payload.get("status") == 1:
                        self.success = True
                        return res_payload.get("request")
                    if res_payload.get("request") == "CAPCHA_NOT_READY":
                        continue
                    logger.error("%s: %s returned an error: %s", self.website_name, self.vendor_name,
                                 res_payload.get("request"))
                    poll_failed = True
                    break
                if not poll_failed:
                    logger.info("%s: Captcha solving timed out, retrying", self.website_name)
            except Exception:
                if i >= self.tries - 1:
                    logger.error("%s: Captcha solving finally failed. Exiting", self.website_name,
                                 exc_info=True)
                    return
                logger.info("%s: Captcha solving failed, retrying", self.website_name)
                self._sleep(5.0)


@registry.register
class CaptchaAIPitcher(CaptchaAIProxyLessPitcher):
    name = "CaptchaAI"
    proxy = None
    needs_proxy = True
    proxy_type = "HTTP"

    def __init__(self, *args, **kwargs):
        # No default: a pitcher that declares needs_proxy must fail loudly
        # when constructed without one, like the other proxy pitchers.
        self.proxy = kwargs.pop("proxy")
        super(CaptchaAIPitcher, self).__init__(*args, **kwargs)

    @property
    def in_params(self):
        params = super(CaptchaAIPitcher, self).in_params
        if self.proxy:
            params.update({"proxy": self.proxy, "proxytype": self.proxy_type})
        return params


@registry.register
class TwoCaptchaProxyLessPitcher(CaptchaAIProxyLessPitcher):
    # 2Captcha is the API CaptchaAI copies (in.php/res.php, the same parameters and
    # replies), so only the host and the names differ.
    name = "TwoCaptchaProxyLess"
    source = "2captcha.com"
    vendor_name = "2Captcha"
    host = "https://2captcha.com"


@registry.register
class TwoCaptchaPitcher(TwoCaptchaProxyLessPitcher):
    name = "TwoCaptcha"
    proxy = None
    needs_proxy = True
    proxy_type = "HTTP"

    def __init__(self, *args, **kwargs):
        # No default: a pitcher that declares needs_proxy must fail loudly
        # when constructed without one, like the other proxy pitchers.
        self.proxy = kwargs.pop("proxy")
        super(TwoCaptchaPitcher, self).__init__(*args, **kwargs)

    @property
    def in_params(self):
        params = super(TwoCaptchaPitcher, self).in_params
        if self.proxy:
            params.update({"proxy": self.proxy, "proxytype": self.proxy_type})
        return params


def load_verification(site_name, session, callback=lambda x: None):
    ccks = region.get("%s_data" % site_name, expiration_time=15552000)  # 6m
    if ccks != NO_VALUE:
        cookies, user_agent = ccks
        logger.debug("%s: Re-using previous user agent: %s", site_name.capitalize(), user_agent)
        session.headers["User-Agent"] = user_agent
        try:
            session.cookies._cookies.update(cookies)
            return callback(region)
        except Exception:
            return False
    return False


def store_verification(site_name, session):
    region.set("%s_data" % site_name, (session.cookies._cookies, session.headers["User-Agent"]))
