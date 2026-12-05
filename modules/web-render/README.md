# web-render

Fetch a public venue/listing page from the Sweatpants host's own IP, either as
plain HTTP or as a real headless Chromium render. Built so server-side scrapers
can escalate blocked fetches (403/429 from bot protection) without running a
browser on the web host. No proxy pool is used: the point is this host's IP.

## Calling it

Use the module-scoped synchronous run route with a signed token whose scope is
exactly `run:web-render` (it cannot start other modules or read other jobs):

```http
POST /modules/web-render/run
Authorization: Bearer <signed token, scope "run:web-render">

{"inputs": {"url": "https://example.com/", "mode": "browser", "timeout": 45,
            "profile_key": "example.com"},
 "max_duration": 100}
```

Health check: `GET /modules/web-render` with the same token.

Set `max_duration` above `timeout` (the engine default is 60 s, capped at 120 s);
otherwise the sync run may return 504 before the module's own timeout fires.

### Inputs

| Input | Notes |
|---|---|
| `url` | Required. `http`/`https`, port 80 or 443 only. |
| `mode` | `fetch` (default): plain HTTP with desktop Chrome UA/headers, follows redirects. `browser`: Playwright Chromium; waits for `load`, network idle, then for challenge pages (Cloudflare/Akamai/"Just a moment", 403/429 interstitials, empty bodies) to settle, bounded by `timeout`. |
| `timeout` | Seconds, default 30, max 90 (larger values clamp). Includes queue time. |
| `profile_key` | Browser mode. Sanitized to `[a-z0-9.-]`; uses a persistent Chromium profile at `<data_dir>/web-render/profiles/<key>` so challenge cookies persist. Without it a throwaway profile is used. |

Browser contexts use a real Chrome UA, 1366x768 viewport, locale `en-US`,
timezone `America/New_York` and `--no-proxy-server`.

### Output

One result:

```json
{"status_code": 200, "final_url": "https://example.com/", "html": "...",
 "mode": "browser", "elapsed_ms": 4120, "truncated": false}
```

Upstream error statuses (403, 429, ...) are returned, not raised. Navigation
or transport failures, blocked destinations and limit timeouts fail the job
with a clear `error`.

## Safety

- **Auth:** only reachable through token-authenticated engine routes.
- **SSRF guard:** hosts are resolved and rejected if any address is loopback,
  RFC 1918 private, link-local (incl. cloud metadata), CGNAT, multicast,
  reserved, unspecified, IPv6 ULA/loopback, or embeds one (IPv4-mapped, NAT64,
  6to4, Teredo). Bare IP literals, legacy numeric hosts, `localhost`, URL
  credentials and non-80/443 ports are rejected. Fetch mode re-checks every
  redirect hop; browser mode route-intercepts every request and aborts blocked
  ones. Residual risk: DNS rebinding between the check and connect is not
  pinned.
- **Caps:** 2 concurrent browser contexts, 4 concurrent fetches, one request
  per host per 5 s (queued until the timeout, then failed), one run per
  profile at a time, 5 MB body cap. The limiter lives on `sys.modules` so it is
  shared across per-job module class loads and engine reloads.

## Deployment

`deploy/scripts/deploy.sh` installs Playwright Chromium (and its system deps)
for the service user when this module is deployed or Chromium is missing.

## Tests

```bash
pip install -r requirements.txt && pip install '.[dev]'   # from the repo root
cd modules/web-render && python -m pytest tests -q
```

No network or Chromium is needed. Set `WEB_RENDER_BROWSER_TESTS=1` to also run
the real-browser test (requires `playwright install chromium`).
