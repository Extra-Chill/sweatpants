"""web-render unit tests: no network, no daemon, no Chromium (unless opted in)."""
import asyncio
import importlib
import os
import sys
import time

import httpx
import pytest
import web_render_core as core
from web_render_core import (
    BlockedURLError,
    Limiter,
    LimitTimeoutError,
    RenderRequest,
    WebRenderError,
)

PUBLIC = "93.184.216.34"
DNS = {
    "example.com": [PUBLIC],
    "www.example.com": [PUBLIC],
    "other.example": ["151.101.1.1"],
    "internal.example": ["10.0.0.5"],
    "mixed.example": [PUBLIC, "127.0.0.1"],
    "metadata.example": ["169.254.169.254"],
    "ula.example": ["fd00::1"],
}


async def fake_resolver(host, port):
    if host not in DNS:
        raise WebRenderError(f"DNS resolution failed for {host}")
    return DNS[host]


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------- URLs

@pytest.mark.parametrize("url", [
    "ftp://example.com/",
    "file:///etc/passwd",
    "javascript:alert(1)",
    "gopher://example.com/",
    "http://example.com:8080/",
    "https://example.com:22/",
    "http://user:pw@example.com/",
    "http://localhost/",
    "http://foo.localhost/",
    "http://127.0.0.1/",
    "http://10.1.2.3/",
    "http://172.16.0.1/",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data",
    "http://100.64.0.1/",
    "http://224.0.0.1/",
    "http://0.0.0.0/",
    "http://240.0.0.1/",
    "http://[::1]/",
    "http://[fc00::1]/",
    "http://[fd12:3456::1]/",
    "http://[fe80::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://[64:ff9b::a00:1]/",
    "http://2130706433/",
    "http://0x7f.1/",
    "http:///nohost",
])
def test_static_check_rejects(url):
    with pytest.raises(BlockedURLError):
        core.check_url_static(url)


@pytest.mark.parametrize("url", [
    "https://example.com/",
    "http://example.com/path?q=1",
    "http://example.com:443/",
    "https://example.com:80/",
    f"http://{PUBLIC}/",
    "http://[2606:4700:4700::1111]/",
])
def test_static_check_accepts(url):
    core.check_url_static(url)


@pytest.mark.parametrize("host", ["internal.example", "mixed.example",
                                  "metadata.example", "ula.example"])
def test_dns_resolution_to_blocked_range_is_rejected(host):
    with pytest.raises(BlockedURLError):
        run(core.check_url(f"https://{host}/", fake_resolver))


def test_dns_public_host_passes():
    assert run(core.check_url("https://example.com/", fake_resolver)) == "example.com"


# ------------------------------------------------------------------- inputs

def test_normalize_defaults():
    req = core.normalize_inputs({"url": " https://example.com/ "})
    assert req == RenderRequest("https://example.com/", "fetch", 30.0, None)


@pytest.mark.parametrize("inputs,message", [
    ({}, "url is required"),
    ({"url": ""}, "url is required"),
    ({"url": 5}, "url is required"),
    ({"url": "https://example.com", "mode": "curl"}, "mode"),
    ({"url": "https://example.com", "timeout": 0}, "timeout"),
    ({"url": "https://example.com", "timeout": -5}, "timeout"),
    ({"url": "https://example.com", "timeout": "soon"}, "timeout"),
    ({"url": "https://example.com", "timeout": True}, "timeout"),
    ({"url": "https://example.com", "profile_key": "!!!"}, "profile_key"),
    ({"url": "https://example.com", "profile_key": ".."}, "profile_key"),
    ({"url": "http://127.0.0.1/"}, "blocked"),
])
def test_normalize_rejects(inputs, message):
    with pytest.raises(ValueError, match=message):
        core.normalize_inputs(inputs)


def test_normalize_clamps_timeout_and_sanitizes_profile():
    req = core.normalize_inputs({
        "url": "https://example.com", "mode": "browser", "timeout": "500",
        "profile_key": "../Rickshaw Stop/../x_y.COM",
    })
    assert req.timeout == core.MAX_TIMEOUT
    assert req.mode == "browser"
    assert req.profile_key == "rickshawstop..xy.com"
    assert "/" not in req.profile_key


# -------------------------------------------------------------- fetch mode

class FakeSite:
    """httpx MockTransport handler recording requests."""

    def __init__(self, routes):
        self.routes = routes
        self.seen = []

    def __call__(self, request):
        self.seen.append(request)
        key = f"{request.url.host}{request.url.path}"
        status, headers, body = self.routes.get(key, (404, {}, b"missing"))
        return httpx.Response(status, headers=headers, content=body)

    def transport(self):
        return httpx.MockTransport(self)


def test_fetch_plain_page_with_chrome_headers():
    site = FakeSite({"example.com/": (200, {"content-type": "text/html; charset=utf-8"},
                                      "<html>héllo</html>".encode())})
    result = run(core.fetch("https://example.com/", 5, resolver=fake_resolver,
                            transport=site.transport()))
    assert result.status_code == 200
    assert result.html == "<html>héllo</html>"
    assert result.final_url == "https://example.com/"
    assert result.mode == "fetch"
    assert result.truncated is False
    headers = site.seen[0].headers
    assert "Chrome/" in headers["user-agent"]
    assert headers["accept-language"].startswith("en-US")


def test_fetch_follows_public_redirects():
    site = FakeSite({
        "example.com/": (301, {"location": "https://www.example.com/home"}, b""),
        "www.example.com/home": (302, {"location": "/final"}, b""),
        "www.example.com/final": (200, {}, b"<p>done</p>"),
    })
    result = run(core.fetch("http://example.com/", 5, resolver=fake_resolver,
                            transport=site.transport()))
    assert result.status_code == 200
    assert result.final_url == "https://www.example.com/final"
    assert len(site.seen) == 3


@pytest.mark.parametrize("location", [
    "http://internal.example/admin",
    "http://127.0.0.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/",
    "http://example.com:8420/",
    "file:///etc/passwd",
    "http://mixed.example/",
])
def test_fetch_redirect_to_blocked_destination_is_refused(location):
    site = FakeSite({"example.com/": (302, {"location": location}, b"")})
    with pytest.raises(BlockedURLError):
        run(core.fetch("https://example.com/", 5, resolver=fake_resolver,
                       transport=site.transport()))
    assert len(site.seen) == 1  # the blocked hop was never requested


def test_fetch_too_many_redirects():
    site = FakeSite({"example.com/": (302, {"location": "/"}, b"")})
    with pytest.raises(WebRenderError, match="too many redirects"):
        run(core.fetch("https://example.com/", 5, resolver=fake_resolver,
                       transport=site.transport()))


def test_fetch_caps_body():
    site = FakeSite({"example.com/": (200, {}, b"a" * 5000)})
    result = run(core.fetch("https://example.com/", 5, resolver=fake_resolver,
                            transport=site.transport(), max_body=1000))
    assert len(result.html) == 1000
    assert result.truncated is True


def test_fetch_upstream_error_status_is_returned_not_raised():
    site = FakeSite({"example.com/": (403, {}, b"denied")})
    result = run(core.fetch("https://example.com/", 5, resolver=fake_resolver,
                            transport=site.transport()))
    assert result.status_code == 403
    assert result.html == "denied"


def test_fetch_transport_error_is_clear():
    def boom(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(WebRenderError, match="fetch failed"):
        run(core.fetch("https://example.com/", 5, resolver=fake_resolver,
                       transport=httpx.MockTransport(boom)))


def test_render_fetch_end_to_end_under_limiter():
    site = FakeSite({"example.com/": (200, {}, b"ok")})
    req = core.normalize_inputs({"url": "https://example.com/", "timeout": 5})
    limiter = Limiter(host_interval=0)
    result = run(core.render(req, limiter=limiter, resolver=fake_resolver,
                             transport=site.transport()))
    assert result.as_dict()["html"] == "ok"
    assert set(result.as_dict()) >= {"status_code", "final_url", "html", "mode", "elapsed_ms"}
    assert limiter.in_use == {"browser": 0, "fetch": 0}


def test_render_rejects_private_before_any_request():
    site = FakeSite({})
    req = RenderRequest("https://internal.example/", "fetch", 5, None)
    with pytest.raises(BlockedURLError):
        run(core.render(req, limiter=Limiter(), resolver=fake_resolver,
                        transport=site.transport()))
    assert site.seen == []


# ----------------------------------------------------------------- limiter

def test_limiter_caps_concurrency():
    limiter = Limiter(fetch_slots=2, host_interval=0, poll_interval=0.005)
    active = {"now": 0, "max": 0}

    async def job(i):
        async with limiter.acquire("fetch", f"h{i}.example", time.monotonic() + 5):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            await asyncio.sleep(0.05)
            active["now"] -= 1

    async def main():
        await asyncio.gather(*(job(i) for i in range(6)))

    run(main())
    assert active["max"] == 2
    assert limiter.in_use["fetch"] == 0


def test_limiter_browser_and_fetch_slots_are_independent():
    limiter = Limiter(browser_slots=1, fetch_slots=1, host_interval=0, poll_interval=0.005)

    async def main():
        async with limiter.acquire("browser", "a.example", time.monotonic() + 1):
            async with limiter.acquire("fetch", "b.example", time.monotonic() + 1):
                return True

    assert run(main())


def test_limiter_per_host_rate_limit_queues():
    limiter = Limiter(host_interval=0.3, poll_interval=0.01)

    async def main():
        start = time.monotonic()
        async with limiter.acquire("fetch", "example.com", start + 5):
            pass
        async with limiter.acquire("fetch", "other.example", start + 5):
            other = time.monotonic() - start
        async with limiter.acquire("fetch", "EXAMPLE.com", start + 5):
            same = time.monotonic() - start
        return other, same

    other, same = run(main())
    assert other < 0.2  # different host is not delayed
    assert same >= 0.29  # same host waited for its window


def test_limiter_times_out_when_rate_limited():
    limiter = Limiter(host_interval=10, poll_interval=0.01)

    async def main():
        async with limiter.acquire("fetch", "example.com", time.monotonic() + 1):
            pass
        async with limiter.acquire("fetch", "example.com", time.monotonic() + 0.1):
            pass

    with pytest.raises(LimitTimeoutError):
        run(main())


def test_limiter_times_out_when_slots_full_and_releases_on_error():
    limiter = Limiter(browser_slots=1, host_interval=0, poll_interval=0.01)

    async def main():
        async with limiter.acquire("browser", "a.example", time.monotonic() + 1):
            with pytest.raises(LimitTimeoutError):
                async with limiter.acquire("browser", "b.example", time.monotonic() + 0.1):
                    pass
        with pytest.raises(RuntimeError):
            async with limiter.acquire("browser", "c.example", time.monotonic() + 1):
                raise RuntimeError("inside")
        assert limiter.in_use["browser"] == 0

    run(main())


def test_limiter_profile_is_exclusive():
    limiter = Limiter(browser_slots=2, host_interval=0, poll_interval=0.01)

    async def main():
        async with limiter.acquire("browser", "a.example", time.monotonic() + 1, profile="p"):
            with pytest.raises(LimitTimeoutError):
                async with limiter.acquire("browser", "b.example", time.monotonic() + 0.1,
                                           profile="p"):
                    pass
        async with limiter.acquire("browser", "b.example", time.monotonic() + 1, profile="p"):
            pass

    run(main())


def test_shared_limiter_survives_module_reload():
    first = core.shared_limiter()
    sys.modules.pop("web_render_core")
    reloaded = importlib.import_module("web_render_core")
    try:
        assert reloaded is not core
        assert reloaded.shared_limiter() is first
    finally:
        sys.modules["web_render_core"] = core


# ------------------------------------------------------------------ adapter

class FakeContext:
    job_id = "job-1"
    is_cancelled = False

    def __init__(self):
        self.logs = []

    async def log(self, message, level="INFO"):
        self.logs.append(message)


def _load_main():
    sys.modules.pop("main", None)
    return importlib.import_module("main")


def test_adapter_validate_inputs():
    main = _load_main()
    main.WebRender.validate_inputs({"url": "https://example.com"})
    with pytest.raises(ValueError):
        main.WebRender.validate_inputs({"url": "http://10.0.0.1/"})


def test_adapter_yields_single_result(monkeypatch):
    main = _load_main()

    async def fake_render(request, log=None):
        return core.RenderResult(200, request.url, "<html/>", request.mode, 12)

    monkeypatch.setattr(main, "render", fake_render)

    async def collect():
        module = main.WebRender(FakeContext())
        return [r async for r in module.run({"url": "https://example.com/"}, {})]

    results = run(collect())
    assert results == [{"status_code": 200, "final_url": "https://example.com/",
                        "html": "<html/>", "mode": "fetch", "elapsed_ms": 12,
                        "truncated": False}]


def test_adapter_failure_is_clear(monkeypatch):
    main = _load_main()

    async def failing(request, log=None):
        raise WebRenderError("navigation failed: net::ERR_NAME_NOT_RESOLVED")

    monkeypatch.setattr(main, "render", failing)

    async def collect():
        module = main.WebRender(FakeContext())
        return [r async for r in module.run({"url": "https://example.com/"}, {})]

    with pytest.raises(RuntimeError, match="web-render fetch failed for https://example.com/"):
        run(collect())


# ---------------------------------------------------------------- browser

def test_challenge_detection():
    assert core.looks_like_challenge(200, "")
    assert core.looks_like_challenge(200, "<html><body>   </body></html>")
    assert core.looks_like_challenge(403, "<html>blocked</html>")
    assert core.looks_like_challenge(429, "<html>slow down</html>")
    assert core.looks_like_challenge(200, "<title>Just a moment...</title><p>x</p>")
    assert not core.looks_like_challenge(200, "<html><h1>Events</h1></html>")


@pytest.mark.skipif(not os.environ.get("WEB_RENDER_BROWSER_TESTS"),
                    reason="set WEB_RENDER_BROWSER_TESTS=1 to run real Chromium tests")
def test_real_browser_render(tmp_path, monkeypatch):
    monkeypatch.setenv("SWEATPANTS_DATA_DIR", str(tmp_path))
    req = core.normalize_inputs({"url": "https://example.com/", "mode": "browser",
                                 "timeout": 45, "profile_key": "test"})
    result = run(core.render(req, limiter=Limiter(host_interval=0)))
    assert result.status_code == 200
    assert "Example Domain" in result.html
    assert (tmp_path / "web-render" / "profiles" / "test").is_dir()
