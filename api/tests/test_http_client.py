"""Collector HTTP client: UA, robots, delay, conditional GET, retry, limits. Offline."""

import json

import httpx
import pytest

from blackkite.collectors.base import CollectorError
from blackkite.collectors.http import (
    DbHttpCache,
    FetchError,
    ResponseTooLarge,
    RobotsDisallowed,
)
from blackkite.config import Settings, user_agent
from blackkite.sources.urlsafety import UnsafeURL
from tests.fakes import FakeClock, FakeWeb, make_client

H = "site.example"


def test_user_agent_names_the_bot_and_contact():
    s = Settings(bot_contact_url="https://example.com/bot", _env_file=None)
    assert user_agent(s) == "BlackkiteBot/0.1 (+https://example.com/bot)"


def test_sends_honest_user_agent_and_checks_robots_first():
    web = FakeWeb()
    web.html(H, "/list", "<p>hi</p>")
    c = make_client(web)
    r = c.get(f"https://{H}/list")
    assert r.text == "<p>hi</p>"
    assert web.paths() == ["/robots.txt", "/list"]
    assert all(
        q.headers["user-agent"] == "BlackkiteBot/0.1 (+https://example.com/bot)"
        for q in web.requests
    )


def test_robots_disallow_is_obeyed_and_cached_per_host():
    web = FakeWeb()
    web.add(
        H,
        "/robots.txt",
        httpx.Response(200, text="User-agent: *\nDisallow: /private\n"),
    )
    web.html(H, "/public", "ok")
    c = make_client(web)
    c.get(f"https://{H}/public")
    with pytest.raises(RobotsDisallowed):
        c.get(f"https://{H}/private/x")
    c.get(f"https://{H}/public")
    assert web.paths().count("/robots.txt") == 1
    assert "/private/x" not in web.paths()


def test_robots_rules_for_our_token():
    web = FakeWeb()
    web.add(
        H,
        "/robots.txt",
        httpx.Response(200, text="User-agent: BlackkiteBot\nDisallow: /\n"),
    )
    with pytest.raises(RobotsDisallowed):
        make_client(web).get(f"https://{H}/anything")


def test_robots_unreachable_means_disallow_all():
    web = FakeWeb()
    web.add(H, "/robots.txt", httpx.Response(503))
    web.html(H, "/list", "x")
    with pytest.raises(RobotsDisallowed):
        make_client(web).get(f"https://{H}/list")


def test_robots_429_means_disallow_all_until_the_cache_expires():
    from blackkite.collectors.http import ROBOTS_TTL_SECONDS

    web = FakeWeb()
    answers = [httpx.Response(429), httpx.Response(200, text="User-agent: *\n")]
    web.add(H, "/robots.txt", lambda req: answers.pop(0))
    web.html(H, "/list", "x")
    clock = FakeClock()
    c = make_client(web, clock)
    with pytest.raises(RobotsDisallowed):
        c.get(f"https://{H}/list")
    with pytest.raises(RobotsDisallowed):  # cached: robots.txt not asked again
        c.get(f"https://{H}/list")
    assert web.paths(H) == ["/robots.txt"]
    clock.now += ROBOTS_TTL_SECONDS + 1
    assert c.get(f"https://{H}/list").content == b"x"
    assert web.paths(H) == ["/robots.txt", "/robots.txt", "/list"]


def test_per_host_delay_is_never_under_one_second():
    web = FakeWeb()
    web.html(H, "/a", "a")
    web.html(H, "/b", "b")
    clock = FakeClock()
    c = make_client(web, clock, default_delay=0.0)
    c.get(f"https://{H}/a", delay=0.1)
    c.get(f"https://{H}/b", delay=0)
    assert clock.sleeps == [1.0, 1.0]


def test_robots_crawl_delay_raises_host_delay():
    web = FakeWeb()
    web.add(
        H, "/robots.txt", httpx.Response(200, text="User-agent: *\nCrawl-delay: 30\n")
    )
    web.html(H, "/a", "a")
    web.html(H, "/b", "b")
    clock = FakeClock()
    c = make_client(web, clock)
    c.get(f"https://{H}/a", delay=2)
    c.get(f"https://{H}/b", delay=2)
    # Crawl-delay (30) beats the source's 2 s, from the request after robots.txt on.
    assert clock.sleeps == [30, 30]


def test_per_host_delay_between_requests():
    web = FakeWeb()
    web.html(H, "/a", "a")
    web.html(H, "/b", "b")
    web.html("other.example", "/c", "c")
    clock = FakeClock()
    c = make_client(web, clock)
    c.get(f"https://{H}/a", delay=10)  # robots, then a
    c.get("https://other.example/c", delay=10)  # other host: robots then c
    c.get(f"https://{H}/b", delay=10)
    # b: 20 s have passed since a (the wait for c counted), so no further sleep.
    assert clock.sleeps == [10, 10]


def test_conditional_get_uses_etag_and_returns_cached_body():
    web = FakeWeb()
    seen = []

    def page(req: httpx.Request):
        seen.append(dict(req.headers))
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            text="<p>v1</p>",
            headers={
                "etag": '"v1"',
                "last-modified": "Mon, 23 Nov 2026 10:00:00 GMT",
                "content-type": "text/html",
            },
        )

    web.add(H, "/list", page)
    c = make_client(web)
    first = c.get(f"https://{H}/list")
    second = c.get(f"https://{H}/list")
    assert not first.from_cache and second.from_cache
    assert second.text == "<p>v1</p>" and second.status == 200
    assert seen[1]["if-none-match"] == '"v1"'
    assert seen[1]["if-modified-since"] == "Mon, 23 Nov 2026 10:00:00 GMT"


def test_db_cache_round_trip(Sessions):
    from blackkite.collectors.http import CachedResponse

    cache = DbHttpCache(Sessions)
    assert cache.get("https://a.example/") is None
    cache.put("https://a.example/", CachedResponse('"1"', None, "text/html", b"one"))
    cache.put("https://a.example/", CachedResponse('"2"', None, "text/html", b"two"))
    got = cache.get("https://a.example/")
    assert got is not None and got.etag == '"2"' and got.content == b"two"


def test_retries_once_on_5xx_then_gives_up():
    web = FakeWeb()
    calls = []

    def flaky(req):
        calls.append(1)
        return httpx.Response(502)

    web.add(H, "/list", flaky)
    clock = FakeClock()
    c = make_client(web, clock, retry_backoff=7)
    with pytest.raises(FetchError, match="HTTP 502"):
        c.get(f"https://{H}/list")
    assert len(calls) == 2
    assert 7 in clock.sleeps


def test_retry_on_5xx_can_succeed():
    web = FakeWeb()
    answers = iter([httpx.Response(500), httpx.Response(200, text="ok")])
    web.add(H, "/list", lambda req: next(answers))
    assert make_client(web).get(f"https://{H}/list").text == "ok"


def test_never_retries_4xx():
    web = FakeWeb()
    calls = []

    def gone(req):
        calls.append(1)
        return httpx.Response(429)

    web.add(H, "/list", gone)
    with pytest.raises(FetchError, match="HTTP 429"):
        make_client(web).get(f"https://{H}/list")
    assert len(calls) == 1


def test_retries_once_on_connect_error():
    web = FakeWeb()
    calls = []

    def down(req):
        calls.append(1)
        raise httpx.ConnectError("refused", request=req)

    web.add(H, "/list", down)
    with pytest.raises(FetchError, match="cannot connect"):
        make_client(web).get(f"https://{H}/list")
    assert len(calls) == 2


def test_fetch_errors_are_collector_errors():
    assert issubclass(FetchError, CollectorError)
    assert issubclass(UnsafeURL, CollectorError)


def test_size_limit_declared_and_streamed():
    web = FakeWeb()
    web.add(H, "/big", httpx.Response(200, content=b"x" * 2000))
    web.add(H, "/stream", httpx.Response(200, content=iter([b"x" * 600] * 4)))
    c = make_client(web, max_bytes=1000)
    with pytest.raises(ResponseTooLarge, match="2000 bytes"):
        c.get(f"https://{H}/big")  # Content-Length says too big: refused up front
    with pytest.raises(ResponseTooLarge, match="exceeds"):
        c.get(f"https://{H}/stream")  # no Content-Length: cut off while streaming


def test_redirects_followed_and_each_hop_checked():
    web = FakeWeb()
    web.add(H, "/old", httpx.Response(301, headers={"location": "/new"}))
    web.html(H, "/new", "moved")
    web.add(H, "/evil", httpx.Response(302, headers={"location": "http://10.0.0.1/"}))
    web.add(H, "/loop", httpx.Response(302, headers={"location": "/loop"}))
    c = make_client(web)
    r = c.get(f"https://{H}/old")
    assert r.text == "moved" and r.url == f"https://{H}/new"
    with pytest.raises(UnsafeURL):
        c.get(f"https://{H}/evil")
    with pytest.raises(FetchError, match="too many redirects"):
        c.get(f"https://{H}/loop")


def test_redirect_to_robots_disallowed_path_refused():
    web = FakeWeb()
    web.add(
        H, "/robots.txt", httpx.Response(200, text="User-agent: *\nDisallow: /no\n")
    )
    web.add(H, "/yes", httpx.Response(302, headers={"location": "/no"}))
    with pytest.raises(RobotsDisallowed):
        make_client(web).get(f"https://{H}/yes")
    assert "/no" not in web.paths()


def test_hostname_resolving_private_never_requested():
    web = FakeWeb()
    c = make_client(web, resolver=lambda h, p: ["127.0.0.1"])
    with pytest.raises(UnsafeURL):
        c.get("https://intranet.example/")
    assert web.requests == []


def test_default_rate_limit_setting_is_at_least_one_second():
    from pydantic import ValidationError

    from blackkite.config import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, default_rate_limit=0.5)
    assert Settings(_env_file=None, default_rate_limit=1).default_rate_limit == 1.0


def _compressed(encoding: str, data: bytes) -> bytes:
    import gzip
    import zlib

    if encoding == "gzip":
        return gzip.compress(data)
    if encoding == "deflate":
        return zlib.compress(data)
    c = zlib.compressobj(wbits=-zlib.MAX_WBITS)  # raw deflate, no zlib header
    return c.compress(data) + c.flush()


def _encoded(encoding: str, data: bytes, chunk: int = 512):
    body = _compressed(encoding, data)
    header = "deflate" if encoding == "raw-deflate" else encoding

    def handler(_req):
        parts = [body[i : i + chunk] for i in range(0, len(body), chunk)]
        return httpx.Response(
            200,
            headers={"content-encoding": header, "content-type": "text/html"},
            stream=httpx.ByteStream(b"".join(parts)),
        )

    return handler


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
def test_compressed_bodies_are_decoded(encoding):
    web = FakeWeb()
    page = b"<p>" + b"cold rooms " * 200 + b"</p>"
    web.add(H, "/z", _encoded(encoding, page))
    r = make_client(web).get(f"https://{H}/z")
    assert r.content == page
    assert "content-encoding" not in r.headers
    assert web.requests[-1].headers["accept-encoding"] == "gzip, deflate"


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_decompression_bomb_is_cut_off_while_decoding(encoding, monkeypatch):
    import zlib

    from blackkite.collectors import http as mod

    # 50 MB of zeros compresses to ~50 kB, under the raw limit.
    bomb = b"\0" * 50_000_000
    web = FakeWeb()
    web.add(H, "/bomb", _encoded(encoding, bomb, chunk=64_000))
    seen = []
    real = zlib.decompressobj

    class Spy:
        def __init__(self, *a):
            self.d = real(*a)

        def decompress(self, data, max_length=0):
            assert 0 < max_length <= 1_000_001  # every step is bounded
            out = self.d.decompress(data, max_length)
            seen.append(len(out))
            return out

        def __getattr__(self, name):  # unconsumed_tail, eof, unused_data, flush
            return getattr(self.d, name)

    monkeypatch.setattr(mod.zlib, "decompressobj", Spy)
    c = make_client(web, max_bytes=1_000_000)
    with pytest.raises(ResponseTooLarge, match="exceeds"):
        c.get(f"https://{H}/bomb")
    assert max(seen) <= 1_000_001 and sum(seen) <= 1_000_001


def _gzip_members_handler(body: bytes):
    def handler(_req):
        return httpx.Response(
            200,
            headers={"content-encoding": "gzip", "content-type": "text/html"},
            stream=httpx.ByteStream(body),
        )

    return handler


def test_multi_member_gzip_body_is_decoded_in_full():
    import gzip

    parts = [b"<p>first notice</p>", b"<p>second notice</p>", b"<p>third</p>"]
    body = b"".join(gzip.compress(p) for p in parts) + b"\0" * 8  # zero padding
    web = FakeWeb()
    web.add(H, "/multi", _gzip_members_handler(body))
    assert make_client(web).get(f"https://{H}/multi").content == b"".join(parts)


def test_multi_member_gzip_is_still_bounded():
    import gzip

    # Each member is small, but together they decode past the limit.
    member = gzip.compress(b"\0" * 400_000)
    web = FakeWeb()
    web.add(H, "/multibomb", _gzip_members_handler(member * 5))
    c = make_client(web, max_bytes=1_000_000)
    with pytest.raises(ResponseTooLarge, match="exceeds"):
        c.get(f"https://{H}/multibomb")


def test_garbage_after_a_gzip_member_is_an_error():
    import gzip

    body = gzip.compress(b"<p>ok</p>") + b"not gzip at all"
    web = FakeWeb()
    web.add(H, "/junk", _gzip_members_handler(body))
    with pytest.raises(FetchError, match="bad compressed body"):
        make_client(web).get(f"https://{H}/junk")


def test_unknown_content_encoding_is_refused():
    web = FakeWeb()
    web.add(
        H,
        "/br",
        lambda _r: httpx.Response(
            200, headers={"content-encoding": "br"}, stream=httpx.ByteStream(b"xx")
        ),
    )
    with pytest.raises(FetchError, match="unsupported content-encoding"):
        make_client(web).get(f"https://{H}/br")


def test_client_fetcher_reports_the_final_url():
    from blackkite.collectors.http import ClientFetcher

    web = FakeWeb()
    web.add(H, "/t/1", httpx.Response(302, headers={"location": "/notices/2026/1"}))
    web.html(H, "/notices/2026/1", "<p>notice</p>")
    ctype, body, final = ClientFetcher(make_client(web)).get(f"https://{H}/t/1")
    assert final == f"https://{H}/notices/2026/1"
    assert body == b"<p>notice</p>" and ctype.startswith("text/html")


def test_per_call_size_cap_lowers_but_never_raises_the_client_cap():
    web = FakeWeb()
    web.html(H, "/big", "x" * 5000)
    c = make_client(web, max_bytes=10_000)
    with pytest.raises(ResponseTooLarge):
        c.get(f"https://{H}/big", max_bytes=1000)
    assert len(c.get(f"https://{H}/big", max_bytes=1_000_000).content) == 5000
    c2 = make_client(web, max_bytes=100)
    with pytest.raises(ResponseTooLarge):
        c2.get(f"https://{H}/big", max_bytes=1_000_000)


def test_robots_allowed_and_pace_for_requests_made_elsewhere():
    web = FakeWeb()
    web.add(
        H,
        "/robots.txt",
        httpx.Response(200, text="User-agent: *\nDisallow: /private\n"),
    )
    clock = FakeClock()
    c = make_client(web, clock)
    assert c.robots_allowed(f"https://{H}/list", delay=3.0)
    assert not c.robots_allowed(f"https://{H}/private/x", delay=3.0)
    assert web.paths() == ["/robots.txt"]  # cached
    with pytest.raises(UnsafeURL):
        c.robots_allowed("http://127.0.0.1/")
    c.pace(f"https://{H}/list", delay=3.0)  # robots.txt was fetched just now
    assert clock.sleeps == [3.0]
    c.pace(f"https://{H}/next", delay=3.0)
    assert clock.sleeps == [3.0, 3.0]


# --- post_json ----------------------------------------------------------------


def test_post_json_sends_json_body_and_merges_headers():
    web = FakeWeb()
    captured = []

    def handler(req: httpx.Request):
        captured.append(req)
        return httpx.Response(200, text='{"ok": true}')

    web.add(H, "/api/search", handler)
    c = make_client(web)
    resp = c.post_json(
        f"https://{H}/api/search",
        {"Countries": [2462], "PageIndex": 0},
        {"X-Custom": "yes"},
    )
    assert resp.status == 200
    assert resp.json() == {"ok": True}
    req = captured[0]
    assert req.headers["content-type"] == "application/json"
    assert req.headers["x-custom"] == "yes"
    assert "BlackkiteBot" in req.headers["user-agent"]
    body = json.loads(req.content)
    assert body == {"Countries": [2462], "PageIndex": 0}


def test_post_json_robots_disallow_blocks_post():
    web = FakeWeb()
    web.add(
        H,
        "/robots.txt",
        httpx.Response(200, text="User-agent: *\nDisallow: /api/\n"),
    )
    captured = []
    web.add(H, "/api/search", lambda req: (captured.append(1), httpx.Response(200))[1])
    c = make_client(web)
    with pytest.raises(RobotsDisallowed):
        c.post_json(f"https://{H}/api/search", {})
    assert captured == []


def test_post_json_urlsafety_blocks_private_ip():
    web = FakeWeb()
    c = make_client(web, resolver=lambda h, p: ["127.0.0.1"])
    with pytest.raises(UnsafeURL):
        c.post_json("https://intranet.example/api", {})
    assert web.requests == []


def test_post_json_rate_limiter_is_shared_with_get():
    web = FakeWeb()
    web.html(H, "/page", "hi")
    web.add(H, "/api", httpx.Response(200, text="ok"))
    clock = FakeClock()
    c = make_client(web, clock, default_delay=10.0)
    c.get(f"https://{H}/page")
    c.post_json(f"https://{H}/api", {})
    assert any(s >= 10.0 for s in clock.sleeps)


def test_post_json_oversized_response_is_refused():
    web = FakeWeb()
    web.add(H, "/api", httpx.Response(200, content=b"x" * 2000))
    c = make_client(web, max_bytes=1000)
    with pytest.raises(ResponseTooLarge):
        c.post_json(f"https://{H}/api", {})


def test_post_json_retries_once_on_5xx_not_on_4xx():
    web = FakeWeb()
    calls_5xx = []

    def flaky_5xx(req):
        calls_5xx.append(1)
        return httpx.Response(502)

    web.add(H, "/api5", flaky_5xx)
    c = make_client(web)
    resp = c.post_json(f"https://{H}/api5", {})
    assert resp.status == 502
    assert len(calls_5xx) == 2

    calls_4xx = []

    def bad_req(req):
        calls_4xx.append(1)
        return httpx.Response(400)

    web2 = FakeWeb()
    web2.add(H, "/api4", bad_req)
    c2 = make_client(web2)
    resp2 = c2.post_json(f"https://{H}/api4", {})
    assert resp2.status == 400
    assert len(calls_4xx) == 1


def test_post_json_never_caches():
    web = FakeWeb()
    call_count = []

    def handler(req):
        call_count.append(1)
        return httpx.Response(
            200,
            text="ok",
            headers={"etag": '"v1"', "content-type": "application/json"},
        )

    web.add(H, "/api", handler)
    c = make_client(web)
    c.post_json(f"https://{H}/api", {"q": 1})
    c.post_json(f"https://{H}/api", {"q": 1})
    assert len(call_count) == 2
    assert c.cache.get(f"https://{H}/api") is None
