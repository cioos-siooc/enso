"""The API's access line (api/modules/access_log.py), against a bare ASGI app.

The line is parsed by cioos-pacific-obs's gateway; GATEWAY is a copy of its
pattern (central/gateway/analytics/common.yaml, transform/analytics_parse), so
a format change that the gateway can't read fails here first.
"""

import asyncio
import json
import logging
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))

from modules.access_log import AccessLogMiddleware, body_fields  # noqa: E402

GATEWAY = re.compile(
    r'^(?:\[ACCESS:?\] )?(?P<client>\S+) \S+ \S+ \[(?P<ts>[^\]]+)\] "(?P<method>[A-Z]+) (?P<target>\S+)[^"]*" '
    r'(?P<status>\d{3}) (?P<bytes>\d+|-)(?: "(?P<referrer>[^"]*)" "(?P<user_agent>[^"]*)")?'
    r"(?: (?P<duration_ms>\d+|-))?(?: (?P<country>[A-Z0-9]{2}|-))?(?: (?P<peer>\S+))?\s*$"
)


def make_app(status=200, body=b"hello", seen=None, fail=False):
    async def app(scope, receive, send):
        if seen is not None:
            chunks = []
            while True:
                message = await receive()
                chunks.append(message.get("body", b""))
                if not message.get("more_body"):
                    break
            seen.append(b"".join(chunks))
        if fail:
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": body[:2], "more_body": True})
        await send({"type": "http.response.body", "body": body[2:]})

    return app


def call(app, method="GET", path="/state", query=b"", headers=(), body_parts=(b"",)):
    scope = {
        "type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": query,
        "http_version": "1.1", "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("172.18.0.5", 51234),
    }
    parts = list(body_parts)

    async def receive():
        chunk = parts.pop(0) if parts else b""
        return {"type": "http.request", "body": chunk, "more_body": bool(parts)}

    async def send(message):
        pass

    asyncio.run(AccessLogMiddleware(app)(scope, receive, send))


@pytest.fixture
def lines():
    """The lines the middleware logs, caught on its own logger (it doesn't propagate)."""
    caught = []
    handler = logging.Handler()
    handler.emit = lambda record: caught.append(record.getMessage())
    log = logging.getLogger("osta.access")
    log.addHandler(handler)
    yield caught
    log.removeHandler(handler)


def logged(lines):
    assert len(lines) == 1
    match = GATEWAY.match(lines[0])
    assert match, lines[0]
    return match.groupdict()


def test_line_has_every_field_the_gateway_reads(lines):
    call(make_app(), query=b"x=1", headers=[
        ("CF-Connecting-IP", "203.0.113.9"), ("CF-IPCountry", "ca"),
        ("Referer", "https://osta.cioospacific.ca/"), ("User-Agent", 'Mozilla/5.0 "quoted"'),
    ])
    f = logged(lines)
    assert f["client"] == "203.0.113.9"
    assert f["method"] == "GET" and f["target"] == "/state?x=1"
    assert f["status"] == "200" and f["bytes"] == "5"
    assert f["referrer"] == "https://osta.cioospacific.ca/"
    assert f["user_agent"] == "Mozilla/5.0 'quoted'"
    assert f["duration_ms"].isdigit()
    assert f["country"] == "CA" and f["peer"] == "172.18.0.5"
    assert re.match(r"^\d{2}/[A-Z][a-z]{2}/\d{4}:\d{2}:\d{2}:\d{2} \+0000$", f["ts"])


def test_without_cloudflare_headers_client_and_country_are_dashes(lines):
    call(make_app(), headers=[("CF-Connecting-IP", "not an address"), ("CF-IPCountry", "Canada")])
    f = logged(lines)
    assert f["client"] == "-" and f["country"] == "-" and f["peer"] == "172.18.0.5"
    assert f["referrer"] == "-" and f["user_agent"] == "-"


def test_post_body_adds_variable_and_period_but_never_coordinates(lines):
    payload = json.dumps({"lat": 48.4, "lon": 236.6, "variable": "anom", "period": "monthly"}).encode()
    seen = []
    # Split in two, so the replay of a multi-message body is tested too.
    call(make_app(seen=seen), method="POST", path="/timeseries", body_parts=(payload[:10], payload[10:]))
    assert seen == [payload]  # the app still gets the whole body
    f = logged(lines)
    assert f["target"] == "/timeseries?variable=anom&period=monthly"
    assert "48.4" not in f["target"] and "236" not in f["target"]


def test_other_posts_and_odd_bodies_log_the_path_only():
    assert body_fields(b"not json") == []
    assert body_fields(b"[1, 2]") == []
    assert body_fields(b'{"variable": "a b\\" injected", "period": 7}') == []
    assert body_fields(b'{"variable": "land_tmax_anom"}') == [("variable", "land_tmax_anom")]


def test_a_failing_app_is_logged_as_500(lines):
    try:
        call(make_app(fail=True))
    except RuntimeError:
        pass
    f = logged(lines)
    assert f["status"] == "500" and f["bytes"] == "0"


def test_spaces_in_the_target_cannot_split_the_line(lines):
    call(make_app(), path="/region/a b")
    assert logged(lines)["target"] == "/region/a%20b"
