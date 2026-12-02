"""ungm_notices custom collector. Offline: synthetic pages under tests/data/pages."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from blackkite.collectors.http import FetchError
from blackkite.collectors.registry import build_collector, validate_config
from blackkite.collectors.ungm import (
    UngmNoticesCollector,
    UngmNoticesOptions,
    format_dd_mon_yyyy,
    parse_deadline,
    parse_notice_row,
    parse_published,
)
from blackkite.db.models import Source
from tests.fakes import FakeWeb, make_client

PAGES = Path(__file__).parent / "data" / "pages"
H = "www.ungm.org"
CFG = {"collector": "ungm_notices", "options": {"countries": [2462]}}
TOKEN_PAGE = (PAGES / "ungm-notice-page.html").read_text()
RESULTS_PAGE = (PAGES / "ungm-search-results.html").read_text()


def source(config=CFG) -> Source:
    return Source(
        id=uuid.uuid4(),
        name="UNGM",
        home_url="https://www.ungm.org",
        streams=["tender"],
        kind="original",
        collector_type="custom",
        config=config,
        rate_limit=5.0,
    )


def ungm_web(
    token_page: str = TOKEN_PAGE,
    search_pages: list[str] | None = None,
    *,
    set_cookie: bool = True,
) -> FakeWeb:
    """FakeWeb serving the UNGM notice page and search results.

    ``search_pages`` is a list of HTML bodies, one per PageIndex (0, 1, ...).
    If None, page 0 returns the default fixture and page 1 returns empty.
    """
    if search_pages is None:
        search_pages = [RESULTS_PAGE, ""]
    page_iter = iter(search_pages)

    web = FakeWeb()

    def notice_handler(req: httpx.Request):
        resp = httpx.Response(200, text=token_page, headers={
            "content-type": "text/html; charset=utf-8",
        })
        if set_cookie:
            resp = httpx.Response(200, text=token_page, headers={
                "content-type": "text/html; charset=utf-8",
                "set-cookie": ".AspNet.Session=abc123; path=/; HttpOnly",
            })
        return resp

    web.add(H, "/Public/Notice", notice_handler)

    def search_handler(req: httpx.Request):
        body = next(page_iter, "")
        return httpx.Response(200, text=body, headers={
            "content-type": "text/html; charset=utf-8",
        })

    web.add(H, "/Public/Notice/Search", search_handler)
    return web


# --- parse_deadline -----------------------------------------------------------


def test_parse_deadline_positive_offset():
    result = parse_deadline("09-Dec-2026 17:00 (GMT 1.00)")
    assert result == "2026-12-09T17:00:00+01:00"


def test_parse_deadline_negative_offset():
    result = parse_deadline("15-Dec-2026 23:59 (GMT -5.00)")
    assert result == "2026-12-15T23:59:00-05:00"


def test_parse_deadline_zero_offset():
    result = parse_deadline("01-Jan-2027 08:00 (GMT 0.00)")
    assert result == "2027-01-01T08:00:00+00:00"


def test_parse_deadline_half_hour_offset():
    result = parse_deadline("01-Jan-2027 08:00 (GMT 5.30)")
    assert result == "2027-01-01T08:00:00+05:30"


def test_parse_deadline_no_match_returns_cleaned():
    assert parse_deadline("some other date format") == "some other date format"


def test_parse_deadline_none_returns_none():
    assert parse_deadline(None) is None
    assert parse_deadline("") is None


def test_parse_deadline_gmt_5_30_gives_plus_0530():
    assert parse_deadline("09-Dec-2026 17:00 (GMT 5.30)") == "2026-12-09T17:00:00+05:30"


def test_parse_deadline_gmt_5_45():
    assert parse_deadline("01-Jan-2027 08:00 (GMT 5.45)") == "2027-01-01T08:00:00+05:45"


def test_parse_deadline_gmt_negative_3_30():
    assert parse_deadline("01-Jan-2027 12:00 (GMT -3.30)") == "2027-01-01T12:00:00-03:30"


def test_parse_deadline_gmt_2_no_minutes():
    assert parse_deadline("01-Jan-2027 08:00 (GMT 2)") == "2027-01-01T08:00:00+02:00"


def test_parse_deadline_gmt_2_00():
    assert parse_deadline("01-Jan-2027 08:00 (GMT 2.00)") == "2027-01-01T08:00:00+02:00"


def test_parse_deadline_gmt_0_is_utc():
    result = parse_deadline("01-Jan-2027 08:00 (GMT 0)")
    assert result == "2027-01-01T08:00:00+00:00"


def test_parse_deadline_single_digit_minutes_pads():
    """'GMT 5.3' -> +05:30 (trailing zero dropped by UNGM)."""
    assert parse_deadline("01-Jan-2027 08:00 (GMT 5.3)") == "2027-01-01T08:00:00+05:30"


def test_parse_deadline_out_of_range_offset():
    assert parse_deadline("01-Jan-2027 08:00 (GMT 15.00)") == "01-Jan-2027 08:00 (GMT 15.00)"
    assert parse_deadline("01-Jan-2027 08:00 (GMT 5.61)") == "01-Jan-2027 08:00 (GMT 5.61)"


# --- parse_published ----------------------------------------------------------


def test_parse_published_valid():
    assert parse_published("01-Dec-2026") == "2026-12-01"
    assert parse_published("28-Nov-2026") == "2026-11-28"


def test_parse_published_invalid_returns_cleaned():
    assert parse_published("not a date") == "not a date"


def test_parse_published_none():
    assert parse_published(None) is None
    assert parse_published("") is None


# --- parse_notice_row ---------------------------------------------------------


def test_parse_rows_from_fixture():
    from selectolax.lexbor import LexborHTMLParser

    tree = LexborHTMLParser(RESULTS_PAGE)
    rows = tree.css("div.tableRow.dataRow")
    assert len(rows) == 3

    parsed = [parse_notice_row(r) for r in rows]
    assert all(p is not None for p in parsed)

    p0 = parsed[0]
    assert p0["id"] == "78901"
    assert p0["title"] == "Supply of Medical Equipment for Rwanda"
    assert p0["url"] == "https://www.ungm.org/Public/Notice/78901"
    assert p0["deadline"] == "2026-12-09T17:00:00+01:00"
    assert p0["published"] == "2026-12-01"
    assert p0["agency"] == "UNICEF"
    assert p0["notice_type"] == "RFP"
    assert p0["reference"] == "UNGM/RFP/2026/001"
    assert p0["beneficiary"] == "Rwanda"

    p1 = parsed[1]
    assert p1["id"] == "78902"
    assert p1["title"] == "IT Consulting Services"
    assert p1["deadline"] == "2026-12-15T23:59:00-05:00"
    assert p1["published"] == "2026-11-28"
    assert p1["agency"] == "UNDP"
    assert p1["notice_type"] == "ITB"
    assert p1["reference"] == "UNDP/ITB/2026/042"
    assert p1["beneficiary"] == "Multiple destinations"

    p2 = parsed[2]
    assert p2["id"] == "78903"
    assert p2["deadline"] == "2026-12-20T12:00:00+02:00"
    assert p2["agency"] == "WFP"


def test_parse_row_no_id_returns_none():
    from selectolax.lexbor import LexborHTMLParser

    html = '<div class="tableRow dataRow"><div class="resultCell resultTitle"><span class="ungm-title">Test</span></div></div>'
    tree = LexborHTMLParser(html)
    row = tree.css_first("div.tableRow.dataRow")
    assert parse_notice_row(row) is None


def test_parse_row_no_title_returns_none():
    from selectolax.lexbor import LexborHTMLParser

    html = '<div class="tableRow dataRow" data-noticeid="99"><div class="resultCell resultTitle"></div></div>'
    tree = LexborHTMLParser(html)
    row = tree.css_first("div.tableRow.dataRow")
    assert parse_notice_row(row) is None


# --- collector flow -----------------------------------------------------------


def test_collector_fetches_token_and_posts_with_correct_headers():
    fixed_now = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    web = ungm_web()
    captured_posts = []

    original_search = web.routes[(H, "/Public/Notice/Search")]

    def search_with_capture(req: httpx.Request):
        captured_posts.append(req)
        return original_search(req)

    web.add(H, "/Public/Notice/Search", search_with_capture)

    client = make_client(web)
    opts = UngmNoticesOptions(countries=[2462])
    collector = UngmNoticesCollector(client, opts, now=lambda: fixed_now)
    items = collector.fetch(source())

    assert len(items) == 3

    assert len(captured_posts) >= 1
    post_req = captured_posts[0]
    assert post_req.headers.get("requestverificationtoken") == "test-token-abc123"
    assert post_req.headers.get("x-requested-with") == "XMLHttpRequest"
    assert post_req.headers.get("origin") == "https://www.ungm.org"
    assert post_req.headers.get("referer") == "https://www.ungm.org/Public/Notice"

    body = json.loads(post_req.content)
    assert body["Countries"] == ["2462"]
    assert body["IsActive"] is True
    assert body["PageSize"] == 15
    assert body["SortField"] == "Deadline"
    assert body["SortAscending"] is True
    assert body["isPicker"] is False
    assert body["IsSustainable"] is False
    assert body["NoticeDisplayType"] is None
    assert body["PublishedTo"] == "02-Dec-2026"
    assert body["DeadlineFrom"] == "02-Dec-2026"
    assert body["Title"] == ""
    assert body["Agencies"] == []
    assert body["TypeOfCompetitions"] == []


def test_collector_items_have_correct_fields():
    web = ungm_web()
    client = make_client(web)
    items = build_collector("custom", client).fetch(source())

    by_url = {i.url: i for i in items}
    item = by_url["https://www.ungm.org/Public/Notice/78901"]

    assert item.title == "Supply of Medical Equipment for Rwanda"
    assert item.organisation == "UNICEF"
    assert item.listed_deadline == "2026-12-09T17:00:00+01:00"
    assert item.listed_published == "2026-12-01"
    assert item.extra["notice_id"] == "78901"
    assert item.extra["notice_type"] == "RFP"
    assert item.extra["reference"] == "UNGM/RFP/2026/001"
    assert item.extra["beneficiary"] == "Rwanda"
    assert item.snippet is not None and "UNICEF" in item.snippet

    multi = by_url["https://www.ungm.org/Public/Notice/78902"]
    assert multi.extra["beneficiary"] == "Multiple destinations"


def test_paging_stops_on_empty_page():
    web = ungm_web(search_pages=[RESULTS_PAGE, ""])
    captured = []

    def search_handler(req: httpx.Request):
        captured.append(req)
        body = json.loads(req.content)
        page_idx = body["PageIndex"]
        if page_idx == 0:
            return httpx.Response(200, text=RESULTS_PAGE, headers={
                "content-type": "text/html",
            })
        return httpx.Response(200, text="<div>no results</div>", headers={
            "content-type": "text/html",
        })

    web.add(H, "/Public/Notice/Search", search_handler)

    client = make_client(web)
    items = build_collector("custom", client).fetch(source())
    assert len(items) == 3
    assert len(captured) == 2


def test_paging_respects_max_pages():
    cfg = {
        "collector": "ungm_notices",
        "options": {"countries": [2462], "max_pages": 1},
    }
    captured = []

    def search_handler(req: httpx.Request):
        captured.append(req)
        return httpx.Response(200, text=RESULTS_PAGE, headers={
            "content-type": "text/html",
        })

    web = ungm_web()
    web.add(H, "/Public/Notice/Search", search_handler)
    client = make_client(web)
    items = build_collector("custom", client).fetch(source(cfg))
    assert len(items) == 3
    assert len(captured) == 1


def test_400_response_raises_fetch_error():
    """A 400 means the anti-forgery token was rejected."""
    def search_handler(req: httpx.Request):
        return httpx.Response(400, text="Bad Request")

    web = ungm_web()
    web.add(H, "/Public/Notice/Search", search_handler)
    client = make_client(web)
    with pytest.raises(FetchError, match="400"):
        build_collector("custom", client).fetch(source())


def test_missing_token_logs_error_and_returns_empty(caplog):
    no_token_page = "<html><body><form></form></body></html>"
    web = ungm_web(token_page=no_token_page)
    captured = []
    web.add(H, "/Public/Notice/Search", lambda req: (captured.append(1), httpx.Response(200))[1])
    client = make_client(web)
    items = build_collector("custom", client).fetch(source())
    assert items == []
    assert captured == []
    assert "requestverificationtoken" in caplog.text.lower() or "token" in caplog.text.lower()


def test_config_validation():
    validated = validate_config("custom", CFG)
    assert validated["collector"] == "ungm_notices"
    assert validated["options"]["countries"] == [2462]
    assert validated["options"]["active_only"] is True
    assert validated["options"]["page_size"] == 15
    assert validated["options"]["max_pages"] == 10


def test_config_rejects_bad_options():
    bad = {"collector": "ungm_notices", "options": {"max_pages": 100}}
    with pytest.raises(ValueError, match="max pages"):
        validate_config("custom", bad)


def test_all_http_is_mocked():
    """Every request goes through FakeWeb; nothing reaches the real internet."""
    web = ungm_web()
    client = make_client(web)
    build_collector("custom", client).fetch(source())
    for req in web.requests:
        assert req.headers["host"] == H


# --- format_dd_mon_yyyy -------------------------------------------------------


def test_format_dd_mon_yyyy():
    assert format_dd_mon_yyyy(datetime(2026, 1, 5)) == "05-Jan-2026"
    assert format_dd_mon_yyyy(datetime(2026, 12, 25)) == "25-Dec-2026"
    assert format_dd_mon_yyyy(datetime(2027, 6, 1)) == "01-Jun-2027"


# --- error handling -----------------------------------------------------------


def test_302_redirect_raises_fetch_error():
    web = ungm_web()

    def redirect_handler(req: httpx.Request):
        return httpx.Response(302, headers={
            "location": "/Home/InternalError",
        })

    web.add(H, "/Public/Notice/Search", redirect_handler)
    client = make_client(web)
    with pytest.raises(FetchError, match="302"):
        build_collector("custom", client).fetch(source())


def test_non_200_raises_fetch_error():
    web = ungm_web()

    def error_handler(req: httpx.Request):
        return httpx.Response(403, text="Access Denied: you are blocked")

    web.add(H, "/Public/Notice/Search", error_handler)
    client = make_client(web)
    with pytest.raises(FetchError, match="403"):
        build_collector("custom", client).fetch(source())


def test_500_response_raises_fetch_error():
    web = ungm_web()

    def error_handler(req: httpx.Request):
        return httpx.Response(500, text="Internal Server Error")

    web.add(H, "/Public/Notice/Search", error_handler)
    client = make_client(web)
    with pytest.raises(FetchError, match="500"):
        build_collector("custom", client).fetch(source())


def test_transport_error_raises_fetch_error():
    """A network error during the search POST surfaces as FetchError."""
    web = ungm_web()

    def exploding_handler(req: httpx.Request):
        raise httpx.ConnectError("connection refused")

    web.add(H, "/Public/Notice/Search", exploding_handler)
    client = make_client(web)
    with pytest.raises(FetchError):
        build_collector("custom", client).fetch(source())


def test_empty_search_result_returns_no_items():
    """A valid empty result set (no data rows) returns [] without raising."""
    empty_html = '<div class="tableContainer"><div class="tableRow headerRow">...</div></div>'
    web = ungm_web(search_pages=[empty_html])
    client = make_client(web)
    items = build_collector("custom", client).fetch(source())
    assert items == []
