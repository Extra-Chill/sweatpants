"""Core logic for the web-render module (importable without the daemon).

Kept separate from ``main.py`` so it can be unit tested without a running
engine or a real Chromium. ``main.py`` is a thin Sweatpants adapter.

Safety model (this module must never act as an open proxy):

* Only http/https URLs on ports 80/443 are accepted.
* Every host is resolved and rejected if *any* address is loopback, private
  (RFC 1918), link-local, CGNAT, multicast, reserved, unspecified, IPv6 ULA or
  otherwise non-global. Bare IP literals are checked the same way.
* Fetch mode follows redirects manually and re-checks every hop.
* Browser mode route-intercepts every request and aborts blocked ones.
* Global concurrency caps (browser contexts / fetches) and a per-host rate
  limit live in process-wide state that survives per-job class reloads.
* Response bodies are capped.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import sys
import tempfile
import time
import types
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Optional
from urllib.parse import urljoin, urlsplit

import httpx

MODES = ("fetch", "browser")
DEFAULT_MODE = "fetch"
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 90.0
ALLOWED_PORTS = (80, 443)
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 10
BROWSER_CONCURRENCY = 2
FETCH_CONCURRENCY = 4
HOST_INTERVAL_SECONDS = 5.0
PROFILE_KEY_MAX_LEN = 64
REDIRECT_STATUSES = (301, 302, 303, 307, 308)

CHROME_VERSION = "131"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{CHROME_VERSION}.0.0.0 Safari/537.36"
)
VIEWPORT = {"width": 1366, "height": 768}
LOCALE = "en-US"
TIMEZONE = "America/New_York"


def _accept_encoding() -> str:
    try:  # httpx only decodes brotli when a brotli package is installed.
        import brotli  # noqa: F401

        return "gzip, deflate, br"
    except ImportError:
        return "gzip, deflate"


def fetch_headers() -> dict[str, str]:
    """Desktop Chrome navigation headers for fetch mode."""
    return {
        "User-Agent": USER_AGENT,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
            "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": _accept_encoding(),
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Sec-Ch-Ua": (
            f'"Google Chrome";v="{CHROME_VERSION}", "Chromium";v="{CHROME_VERSION}", '
            '"Not_A Brand";v="24"'
        ),
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }


class WebRenderError(Exception):
    """A render/fetch failure with a caller-safe message."""


class BlockedURLError(WebRenderError, ValueError):
    """The URL (or one of its redirect hops) is not allowed."""


class LimitTimeoutError(WebRenderError):
    """A concurrency or rate-limit slot was not available before the deadline."""


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RenderRequest:
    url: str
    mode: str
    timeout: float
    profile_key: Optional[str]


def sanitize_profile_key(value: Any) -> Optional[str]:
    """Reduce a profile key to ``[a-z0-9.-]``; ``None``/empty means no profile."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("profile_key must be a string")
    key = re.sub(r"[^a-z0-9.-]", "", value.lower()).strip(".-")
    key = key[:PROFILE_KEY_MAX_LEN].strip(".-")
    if not key:
        raise ValueError("profile_key has no usable characters ([a-z0-9.-])")
    return key


def normalize_inputs(inputs: dict[str, Any]) -> RenderRequest:
    """Validate raw job inputs. Raises ``ValueError`` with a clear message."""
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be an object")
    url = inputs.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url is required")
    url = url.strip()
    check_url_static(url)

    mode = inputs.get("mode") or DEFAULT_MODE
    if mode not in MODES:
        raise ValueError(f"mode must be one of: {', '.join(MODES)}")

    raw_timeout = inputs.get("timeout")
    if raw_timeout is None or raw_timeout == "":
        timeout = DEFAULT_TIMEOUT
    else:
        if isinstance(raw_timeout, bool):
            raise ValueError("timeout must be a number of seconds")
        try:
            timeout = float(raw_timeout)
        except (TypeError, ValueError):
            raise ValueError("timeout must be a number of seconds") from None
        if timeout != timeout or timeout <= 0:
            raise ValueError("timeout must be greater than 0")
        timeout = min(timeout, MAX_TIMEOUT)

    return RenderRequest(
        url=url,
        mode=mode,
        timeout=timeout,
        profile_key=sanitize_profile_key(inputs.get("profile_key")),
    )


# ---------------------------------------------------------------------------
# SSRF guard
# ---------------------------------------------------------------------------

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_EXTRA_BLOCKED = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "100.64.0.0/10",  # CGNAT
        "192.0.0.0/24",
        "198.18.0.0/15",
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved
        "255.255.255.255/32",
        "fc00::/7",  # ULA
        "fe80::/10",  # link-local
        "ff00::/8",  # multicast
        "2002::/16",  # 6to4 (can embed private v4)
        "2001::/32",  # Teredo
    )
)


def is_blocked_ip(ip: "str | ipaddress.IPv4Address | ipaddress.IPv6Address") -> bool:
    """True if ``ip`` is anything other than a public unicast address."""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_blocked_ip(ip.ipv4_mapped)
        if ip in _NAT64:
            return is_blocked_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return True
    return any(ip.version == net.version and ip in net for net in _EXTRA_BLOCKED)


def _ip_literal(host: str):
    try:
        return ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
    except ValueError:
        return None


def check_url_static(url: str) -> tuple[str, int]:
    """Check scheme/port/host shape and IP literals without DNS.

    Returns ``(host, port)``. Raises ``BlockedURLError``.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise BlockedURLError(f"invalid URL: {exc}") from None
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise BlockedURLError("only http and https URLs are allowed")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise BlockedURLError("URL has no host")
    if parts.username is not None or parts.password is not None:
        raise BlockedURLError("URLs with credentials are not allowed")
    if port is None:
        port = 443 if scheme == "https" else 80
    if port not in ALLOWED_PORTS:
        raise BlockedURLError(f"port {port} is not allowed (only 80/443)")
    literal = _ip_literal(host)
    if literal is not None:
        if is_blocked_ip(literal):
            raise BlockedURLError(f"address {literal} is in a blocked range")
    elif host == "localhost" or host.endswith(".localhost"):
        raise BlockedURLError("localhost is not allowed")
    else:
        # Reject legacy numeric forms (e.g. 2130706433, 0x7f.1) that some
        # resolvers interpret as IPv4 literals.
        try:
            socket.inet_aton(host)
        except OSError:
            pass
        else:
            raise BlockedURLError(f"ambiguous numeric host {host} is not allowed")
    return host, port


Resolver = Callable[[str, int], Awaitable[list[str]]]


async def default_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise WebRenderError(f"DNS resolution failed for {host}: {exc}") from None
    return sorted({info[4][0] for info in infos})


async def check_url(url: str, resolver: Optional[Resolver] = None) -> str:
    """Full SSRF check: static checks plus DNS. Returns the host."""
    host, port = check_url_static(url)
    if _ip_literal(host) is not None:
        return host
    addresses = await (resolver or default_resolver)(host, port)
    if not addresses:
        raise BlockedURLError(f"{host} did not resolve")
    for address in addresses:
        if is_blocked_ip(address):
            raise BlockedURLError(f"{host} resolves to blocked address {address}")
    return host


# ---------------------------------------------------------------------------
# Concurrency and rate limits
# ---------------------------------------------------------------------------

class Limiter:
    """Loop-agnostic concurrency + per-host rate limiter.

    Uses plain counters and short polling rather than asyncio primitives so a
    single instance can be shared process-wide regardless of which event loop
    (or which per-job module class load) is using it.
    """

    def __init__(
        self,
        browser_slots: int = BROWSER_CONCURRENCY,
        fetch_slots: int = FETCH_CONCURRENCY,
        host_interval: float = HOST_INTERVAL_SECONDS,
        poll_interval: float = 0.05,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.slots = {"browser": browser_slots, "fetch": fetch_slots}
        self.in_use = {"browser": 0, "fetch": 0}
        self.host_interval = host_interval
        self.poll_interval = poll_interval
        self.clock = clock
        self._host_next: dict[str, float] = {}
        self._profiles: set[str] = set()

    def _try_acquire(self, mode: str, host: str, profile: Optional[str]) -> bool:
        now = self.clock()
        if self.in_use[mode] >= self.slots[mode]:
            return False
        if self._host_next.get(host, 0.0) > now:
            return False
        if profile is not None and profile in self._profiles:
            return False
        self.in_use[mode] += 1
        self._host_next[host] = now + self.host_interval
        if profile is not None:
            self._profiles.add(profile)
        return True

    @asynccontextmanager
    async def acquire(
        self,
        mode: str,
        host: str,
        deadline: float,
        profile: Optional[str] = None,
    ) -> AsyncIterator[None]:
        """Wait for a ``mode`` slot, the host's rate window and the profile.

        Raises ``LimitTimeoutError`` if not granted before ``deadline``
        (a ``clock()`` value).
        """
        if mode not in self.slots:
            raise ValueError(f"unknown mode: {mode}")
        host = host.lower()
        while not self._try_acquire(mode, host, profile):
            if self.clock() >= deadline:
                raise LimitTimeoutError(
                    f"timed out waiting for a {mode} slot / rate limit for {host}"
                )
            await asyncio.sleep(self.poll_interval)
        try:
            yield
        finally:
            self.in_use[mode] -= 1
            if profile is not None:
                self._profiles.discard(profile)


_STATE_KEY = "_sweatpants_web_render_state"


def shared_limiter() -> Limiter:
    """Process-wide limiter, stashed on ``sys.modules`` so it survives reloads.

    The stash is a file-less module object, so the engine's reload (which
    drops sys.modules entries whose ``__file__`` lives in the modules dir)
    leaves it alone.
    """
    state = sys.modules.get(_STATE_KEY)
    if state is None:
        state = types.ModuleType(_STATE_KEY)
        sys.modules[_STATE_KEY] = state
    # Duck-typed: after a reload the stashed object is an instance of the
    # *previous* Limiter class, which must still be reused.
    if not callable(getattr(getattr(state, "limiter", None), "acquire", None)):
        state.limiter = Limiter()
    return state.limiter


# ---------------------------------------------------------------------------
# Fetch mode
# ---------------------------------------------------------------------------

@dataclass
class RenderResult:
    status_code: int
    final_url: str
    html: str
    mode: str
    elapsed_ms: int
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "final_url": self.final_url,
            "html": self.html,
            "mode": self.mode,
            "elapsed_ms": self.elapsed_ms,
            "truncated": self.truncated,
        }


def _remaining(deadline: float, clock: Callable[[], float] = time.monotonic) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise WebRenderError("timed out")
    return remaining


async def fetch(
    url: str,
    timeout: float,
    *,
    resolver: Optional[Resolver] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    max_body: int = MAX_BODY_BYTES,
    deadline: Optional[float] = None,
) -> RenderResult:
    """Plain HTTP GET with Chrome headers, following redirects with SSRF checks."""
    started = time.monotonic()
    deadline = deadline if deadline is not None else started + timeout
    current = url
    client_kwargs: dict[str, Any] = {
        "follow_redirects": False,
        "headers": fetch_headers(),
        "trust_env": False,  # never pick up a proxy: the point is this host's IP
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            for _ in range(MAX_REDIRECTS + 1):
                await check_url(current, resolver)
                request_timeout = httpx.Timeout(_remaining(deadline))
                async with client.stream("GET", current, timeout=request_timeout) as response:
                    location = response.headers.get("location")
                    if response.status_code in REDIRECT_STATUSES and location:
                        current = urljoin(str(response.url), location.strip())
                        continue
                    body = bytearray()
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        room = max_body - len(body)
                        if len(chunk) > room:
                            body.extend(chunk[:room])
                            truncated = True
                            break
                        body.extend(chunk)
                    encoding = response.charset_encoding or "utf-8"
                    try:
                        html = bytes(body).decode(encoding, errors="replace")
                    except LookupError:
                        html = bytes(body).decode("utf-8", errors="replace")
                    return RenderResult(
                        status_code=response.status_code,
                        final_url=str(response.url),
                        html=html,
                        mode="fetch",
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                        truncated=truncated,
                    )
            raise WebRenderError(f"too many redirects (>{MAX_REDIRECTS})")
    except httpx.TimeoutException:
        raise WebRenderError(f"fetch timed out after {timeout:g}s") from None
    except httpx.HTTPError as exc:
        raise WebRenderError(f"fetch failed: {type(exc).__name__}: {exc}") from None


# ---------------------------------------------------------------------------
# Browser mode
# ---------------------------------------------------------------------------

_CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "cf-browser-verification",
    "cf_chl_",
    "/cdn-cgi/challenge-platform",
    "challenge-platform",
    "cf-turnstile",
    "attention required! | cloudflare",
    "sec-if-cpt-container",  # Akamai bot manager interstitial
    "_abck",
    "please enable js and disable any ad blocker",
    "too many requests",
    "ddos protection by",
    "verifying you are human",
)


def looks_like_challenge(status: Optional[int], html: str) -> bool:
    """Heuristic: is this a bot challenge/interstitial rather than the page?"""
    text = (html or "").lower()
    stripped = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>|\s+", "", text, flags=re.S)
    if not stripped:
        return True
    if status in (403, 429, 503) and len(text) < 20000:
        return True
    return any(marker in text for marker in _CHALLENGE_MARKERS) and len(text) < 200000


def profiles_root() -> Path:
    try:
        from sweatpants.config import get_settings

        data_dir = Path(get_settings().data_dir)
    except Exception:  # pragma: no cover - standalone use
        data_dir = Path("/var/lib/sweatpants")
    return data_dir / "web-render" / "profiles"


async def render_browser(
    request: RenderRequest,
    *,
    resolver: Optional[Resolver] = None,
    deadline: Optional[float] = None,
    max_body: int = MAX_BODY_BYTES,
    log: Optional[Callable[[str], Awaitable[None]]] = None,
) -> RenderResult:
    """Render with headless Chromium (persistent per-profile context, no proxy)."""
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import TimeoutError as PlaywrightTimeout
    from playwright.async_api import async_playwright

    started = time.monotonic()
    deadline = deadline if deadline is not None else started + request.timeout
    await check_url(request.url, resolver)

    host_verdicts: dict[str, Optional[str]] = {}

    async def guard(route, req) -> None:
        target = req.url
        scheme = urlsplit(target).scheme.lower()
        if scheme in ("data", "blob", "about"):
            await route.continue_()
            return
        try:
            key = target if scheme not in ("http", "https") else (
                f"{scheme}://{urlsplit(target).netloc.lower()}"
            )
            if key not in host_verdicts:
                try:
                    await check_url(target, resolver)
                    host_verdicts[key] = None
                except WebRenderError as exc:
                    host_verdicts[key] = str(exc)
            if host_verdicts[key] is not None:
                if log:
                    await log(f"Blocked browser request to {target}: {host_verdicts[key]}")
                await route.abort("blockedbyclient")
                return
            await route.continue_()
        except PlaywrightError:
            pass  # page/context already gone

    tmp_dir: Optional[tempfile.TemporaryDirectory] = None
    if request.profile_key:
        user_data_dir = profiles_root() / request.profile_key
        user_data_dir.mkdir(parents=True, exist_ok=True)
    else:
        tmp_dir = tempfile.TemporaryDirectory(prefix="web-render-")
        user_data_dir = Path(tmp_dir.name)

    main_status: dict[str, Optional[int]] = {"status": None}
    try:
        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                str(user_data_dir),
                headless=True,
                user_agent=USER_AGENT,
                viewport=VIEWPORT,
                locale=LOCALE,
                timezone_id=TIMEZONE,
                args=["--no-proxy-server", "--disable-blink-features=AutomationControlled"],
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            try:
                await context.route("**/*", guard)
                page = context.pages[0] if context.pages else await context.new_page()

                def on_response(response) -> None:
                    try:
                        if (
                            response.request.is_navigation_request()
                            and response.frame == page.main_frame
                        ):
                            main_status["status"] = response.status
                    except PlaywrightError:
                        pass

                page.on("response", on_response)
                try:
                    response = await page.goto(
                        request.url,
                        wait_until="load",
                        timeout=_remaining(deadline) * 1000,
                    )
                except PlaywrightTimeout:
                    raise WebRenderError(
                        f"navigation timed out after {request.timeout:g}s"
                    ) from None
                except PlaywrightError as exc:
                    raise WebRenderError(f"navigation failed: {exc}") from None
                if response is not None and main_status["status"] is None:
                    main_status["status"] = response.status

                try:
                    await page.wait_for_load_state(
                        "networkidle", timeout=max(_remaining(deadline) * 1000 - 500, 1)
                    )
                except (PlaywrightTimeout, WebRenderError):
                    pass

                html = await page.content()
                while looks_like_challenge(main_status["status"], html):
                    if deadline - time.monotonic() <= 1.0:
                        break
                    await page.wait_for_timeout(1000)
                    try:
                        await page.wait_for_load_state("load", timeout=1000)
                    except PlaywrightTimeout:
                        pass
                    try:
                        html = await page.content()
                    except PlaywrightError:
                        # Mid-navigation; try again on the next tick.
                        continue

                encoded = html.encode("utf-8")
                truncated = len(encoded) > max_body
                if truncated:
                    html = encoded[:max_body].decode("utf-8", errors="ignore")
                return RenderResult(
                    status_code=int(main_status["status"] or 0),
                    final_url=page.url,
                    html=html,
                    mode="browser",
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    truncated=truncated,
                )
            finally:
                await context.close()
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def render(
    request: RenderRequest,
    *,
    limiter: Optional[Limiter] = None,
    resolver: Optional[Resolver] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    log: Optional[Callable[[str], Awaitable[None]]] = None,
) -> RenderResult:
    """Run one render under the shared caps. Queue time counts toward timeout."""
    limiter = limiter or shared_limiter()
    deadline = time.monotonic() + request.timeout
    host = await check_url(request.url, resolver)
    profile = request.profile_key if request.mode == "browser" else None
    async with limiter.acquire(request.mode, host, deadline, profile=profile):
        if request.mode == "fetch":
            return await fetch(
                request.url,
                request.timeout,
                resolver=resolver,
                transport=transport,
                deadline=deadline,
            )
        return await render_browser(request, resolver=resolver, deadline=deadline, log=log)
