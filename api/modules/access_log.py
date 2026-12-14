"""One access-log line per request, in the format cioos-pacific-obs parses.

    <client> - - [<time>] "<method> <target> <proto>" <status> <bytes> "<referrer>" "<user agent>" <ms> <country> <peer>

The observability stack's agent reads the container's stdout, and its gateway
turns these lines into rows of `analytics.requests` (app `osta`) and the request
panels of the Operations dashboards. uvicorn's own access line has no bytes,
user agent, referrer or duration, and behind Cloudflare its address is
Cloudflare's, so it is switched off (`--no-access-log`) and this replaces it.

- **client** is Cloudflare's `CF-Connecting-IP`, "-" without it (local
  requests, a healthcheck). Anyone who reaches the published port directly,
  not through Cloudflare, can set that header, so it is trusted for usage
  counts only, never for access control. It must parse as an address, or it is
  logged as "-".
- **peer** is the TCP peer, which the gateway uses when client is "-".
- **target** is the path and query as sent. For the POST endpoints whose
  choices are in a JSON body, `variable` and `period` from that body are added
  to the logged query (`/timeseries?variable=anom&period=monthly`), so usage
  per variable is countable. Nothing else from the body is logged: never the
  coordinates.
- **bytes** is what was sent, after gzip, because this wraps `GZipMiddleware`.
- **ms** is the time to the last byte of the response.

Written as a plain ASGI middleware, not Starlette's `BaseHTTPMiddleware`, so
streamed and file responses pass through unbuffered.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import sys
import time

log = logging.getLogger("osta.access")
# Its own handler and no propagation: the line must start with the client
# address, so it can't carry basicConfig's "<time> INFO <name>:" prefix.
if not log.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False

# POST endpoints and the body fields added to their logged query.
BODY_PATHS = frozenset({"/timeseries", "/landTimeseries", "/regionTimeseries", "/monthlyRanking"})
BODY_FIELDS = ("variable", "period")
# The bodies are a few hundred bytes. A larger one is passed on unread.
MAX_BODY = 16 * 1024
# Only plain names are logged, so a body can't put text of its own in the line.
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_COUNTRY = re.compile(r"^[A-Z0-9]{2}$")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _header(scope: dict, name: bytes) -> str:
    for key, value in scope.get("headers", ()):
        if key == name:
            return value.decode("latin-1")
    return ""


def _client(scope: dict) -> str:
    value = _header(scope, b"cf-connecting-ip").strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return "-"


def _quoted(value: str) -> str:
    # The gateway reads these between double quotes, up to the next one.
    return value.replace('"', "'").replace("\n", " ").replace("\r", " ") or "-"


def _clf_time(epoch: float) -> str:
    t = time.gmtime(epoch)
    return f"{t.tm_mday:02d}/{_MONTHS[t.tm_mon - 1]}/{t.tm_year}:{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d} +0000"


def body_fields(body: bytes) -> list[tuple[str, str]]:
    """`variable` and `period` from a JSON body, when they are plain names."""
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    return [(k, data[k]) for k in BODY_FIELDS if isinstance(data.get(k), str) and _SAFE_VALUE.match(data[k])]


def target(scope: dict, extra: list[tuple[str, str]]) -> str:
    path = scope.get("raw_path") or scope.get("path", "/").encode()
    out = path.decode("latin-1")
    query = scope.get("query_string", b"").decode("latin-1")
    added = "&".join(f"{k}={v}" for k, v in extra)
    query = "&".join(q for q in (query, added) if q)
    if query:
        out += "?" + query
    # The gateway reads the target up to the first space.
    return re.sub(r"\s", "%20", out)


def line(scope: dict, extra: list[tuple[str, str]], start: float, status: int, sent: int, ms: int) -> str:
    peer = (scope.get("client") or ("-",))[0] or "-"
    country = _header(scope, b"cf-ipcountry").strip().upper()
    request = f'{scope.get("method", "-")} {target(scope, extra)} HTTP/{scope.get("http_version", "1.1")}'
    return (
        f'{_client(scope)} - - [{_clf_time(start)}] "{request}" {status} {sent} '
        f'"{_quoted(_header(scope, b"referer"))}" "{_quoted(_header(scope, b"user-agent"))}" '
        f"{ms} {country if _COUNTRY.match(country) else '-'} {peer}"
    )


class AccessLogMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.time()
        clock = time.perf_counter()
        status, sent = 0, 0
        extra: list[tuple[str, str]] = []
        app_receive = receive

        if scope.get("method") == "POST" and scope.get("path") in BODY_PATHS:
            # Read the body here, then hand the same messages to the app.
            messages, size = [], 0
            while True:
                message = await receive()
                messages.append(message)
                if message["type"] != "http.request":
                    break
                size += len(message.get("body", b""))
                if not message.get("more_body") or size > MAX_BODY:
                    break
            if size <= MAX_BODY and messages[-1]["type"] == "http.request" and not messages[-1].get("more_body"):
                extra = body_fields(b"".join(m.get("body", b"") for m in messages))

            async def app_receive():
                if messages:
                    return messages.pop(0)
                return await receive()

        async def send_logged(message):
            nonlocal status, sent
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                sent += len(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, app_receive, send_logged)
        except BaseException:
            # No response started: the server answers 500 (or the client left).
            status = status or 500
            raise
        finally:
            ms = int((time.perf_counter() - clock) * 1000)
            log.info(line(scope, extra, start, status, sent, ms))
