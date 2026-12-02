"""UNGM notice search collector (spec 4.5).

UNGM's public notice search returns results through a JSON POST that needs an
anti-forgery token and the session cookie set by the page GET.  The collector
GETs /Public/Notice, reads ``__RequestVerificationToken``, and POSTs to
/Public/Notice/Search page by page, parsing each ``div.tableRow.dataRow`` HTML
fragment row into a ``RawItem``.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field
from selectolax.lexbor import LexborHTMLParser, LexborNode

from blackkite.collectors.base import RawItem
from blackkite.collectors.common import MAX_SNIPPET, clean, utc_now
from blackkite.collectors.http import FetchClient, FetchError

log = logging.getLogger(__name__)

UNGM_BASE = "https://www.ungm.org"
NOTICE_PAGE = f"{UNGM_BASE}/Public/Notice"
SEARCH_URL = f"{NOTICE_PAGE}/Search"

_DEADLINE_RE = re.compile(
    r"(\d{2}-[A-Za-z]{3}-\d{4})\s+(\d{2}:\d{2})\s*"
    r"\(GMT\s*([+-]?)(\d{1,2})(?:[.:](\d{1,2}))?\)"
)
_PUBLISHED_FMT = "%d-%b-%Y"
_MONTHS_EN = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


# --- date helpers (pure, easy to test) ----------------------------------------


def format_dd_mon_yyyy(dt: datetime) -> str:
    """Format as dd-Mon-yyyy with fixed English month names (locale-independent)."""
    return f"{dt.day:02d}-{_MONTHS_EN[dt.month - 1]}-{dt.year:04d}"


def parse_deadline(text: str | None) -> str | None:
    """'09-Dec-2026 17:00 (GMT 1.00)' -> ISO 8601 with offset."""
    if not text:
        return None
    text = text.strip()
    m = _DEADLINE_RE.search(text)
    if not m:
        return clean(text, 100)
    date_str, time_str, sign_str, hours_str, minutes_str = m.groups()
    try:
        sign = -1 if sign_str == "-" else 1
        h = int(hours_str)
        if minutes_str is not None:
            mins = int(minutes_str) * 10 if len(minutes_str) == 1 else int(minutes_str)
        else:
            mins = 0
        if h > 14 or mins >= 60:
            return clean(text, 100)
        offset = timezone(timedelta(hours=h, minutes=mins) * sign)
        dt = datetime.strptime(f"{date_str} {time_str}", "%d-%b-%Y %H:%M")
        dt = dt.replace(tzinfo=offset)
        return dt.isoformat()
    except (ValueError, OverflowError):
        return clean(text, 100)


def parse_published(text: str | None) -> str | None:
    """'01-Dec-2026' -> '2026-12-01'."""
    if not text:
        return None
    text = text.strip()
    try:
        dt = datetime.strptime(text, _PUBLISHED_FMT)
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return clean(text, 100)


# --- row parsing (pure) ------------------------------------------------------


def _node_text(node: LexborNode | None) -> str | None:
    if node is None:
        return None
    text = node.text(deep=True)
    return clean(text) if text else None


def _direct_child_divs(parent: LexborNode) -> list[LexborNode]:
    out: list[LexborNode] = []
    child = parent.child
    while child is not None:
        if child.tag == "div":
            out.append(child)
        child = child.next
    return out


def _cell_index(cells: list[LexborNode], class_name: str) -> int | None:
    for i, cell in enumerate(cells):
        cls = cell.attributes.get("class") or ""
        if class_name in cls:
            return i
    return None


def parse_notice_row(row: LexborNode) -> dict[str, Any] | None:
    """Parse a single ``div.tableRow.dataRow`` into a dict of raw fields.

    Returns None for rows with no id or title (skipped with a debug log).
    """
    notice_id = row.attributes.get("data-noticeid")
    if not notice_id:
        return None

    title_node = row.css_first(".resultTitle .ungm-title")
    title = _node_text(title_node)
    if not title:
        return None

    url = f"{UNGM_BASE}/Public/Notice/{notice_id}"

    deadline_node = row.css_first(".deadline span")
    deadline = parse_deadline(_node_text(deadline_node))

    agency_node = row.css_first(".resultAgency span")
    agency = _node_text(agency_node)

    ref_node = row.css_first('.resultInfo1[data-description="Reference"] span')
    reference = _node_text(ref_node)

    cells = _direct_child_divs(row)
    deadline_idx = _cell_index(cells, "deadline")
    agency_idx = _cell_index(cells, "resultAgency")

    published: str | None = None
    if deadline_idx is not None and deadline_idx + 1 < len(cells):
        pub_cell = cells[deadline_idx + 1]
        published = parse_published(
            _node_text(pub_cell.css_first("span") or pub_cell)
        )

    notice_type: str | None = None
    if agency_idx is not None and agency_idx + 1 < len(cells):
        type_cell = cells[agency_idx + 1]
        notice_type = _node_text(type_cell.css_first("span") or type_cell)

    beneficiary: str | None = None
    if cells:
        last_cell = cells[-1]
        beneficiary = _node_text(last_cell.css_first("span") or last_cell)

    return {
        "id": notice_id,
        "title": title,
        "url": url,
        "deadline": deadline,
        "published": published,
        "agency": agency,
        "notice_type": notice_type,
        "reference": reference,
        "beneficiary": beneficiary,
    }


# --- options ------------------------------------------------------------------


class UngmNoticesOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    countries: list[int] = Field(
        default=[2462],
        description="UNGM country IDs to filter by (2462 = Rwanda).",
    )
    active_only: bool = Field(
        default=True,
        description="Only return active (open) notices.",
    )
    page_size: Annotated[int, Field(ge=1, le=50)] = Field(
        default=15,
        description="Results per page (UNGM default is 15).",
    )
    max_pages: Annotated[int, Field(ge=1, le=50)] = Field(
        default=10,
        description="Maximum pages to fetch per run.",
    )


# --- collector ----------------------------------------------------------------


class UngmNoticesCollector:
    name: ClassVar[str] = "ungm_notices"
    help: ClassVar[str] = (
        "UNGM public notice search, filtered by beneficiary country. "
        "Fetches the anti-forgery token, then POSTs page by page."
    )
    Options: ClassVar[type[BaseModel]] = UngmNoticesOptions

    def __init__(
        self,
        client: FetchClient,
        options: UngmNoticesOptions,
        *,
        preview: bool = False,
        now=utc_now,
    ) -> None:
        self.client = client
        self.options = options
        self.preview = preview
        self.now = now

    def fetch(self, source) -> list[RawItem]:
        opts = self.options

        token = self._get_token(source)

        post_headers = {
            "RequestVerificationToken": token,
            "X-Requested-With": "XMLHttpRequest",
            "Origin": UNGM_BASE,
            "Referer": NOTICE_PAGE,
        }

        items: list[RawItem] = []
        seen: set[str] = set()
        max_pages = 1 if self.preview else opts.max_pages

        today = format_dd_mon_yyyy(self.now())
        country_ids = [str(c) for c in opts.countries]

        for page_idx in range(max_pages):
            body = {
                "PageIndex": page_idx,
                "PageSize": opts.page_size,
                "Title": "",
                "Description": "",
                "Reference": "",
                "PublishedFrom": "",
                "PublishedTo": today,
                "DeadlineFrom": today,
                "DeadlineTo": "",
                "Countries": country_ids,
                "Agencies": [],
                "UNSPSCs": [],
                "NoticeTypes": [],
                "SortField": "Deadline",
                "SortAscending": True,
                "isPicker": False,
                "IsSustainable": False,
                "IsActive": opts.active_only,
                "NoticeDisplayType": None,
                "TypeOfCompetitions": [],
            }

            resp = self.client.post_json(
                SEARCH_URL, body, post_headers, delay=source.rate_limit,
            )

            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("location", "")
                if page_idx == 0:
                    raise FetchError(
                        f"UNGM search redirected (HTTP {resp.status}) to {location}"
                    )
                log.warning(
                    "UNGM search page %d redirected (HTTP %d) to %s; "
                    "returning %d items from earlier pages",
                    page_idx, resp.status, location, len(items),
                )
                break

            if resp.status != 200:
                snippet = re.sub(r"\s+", " ", resp.text[:200]).strip()
                if page_idx == 0:
                    raise FetchError(
                        f"UNGM search returned HTTP {resp.status}: {snippet}"
                    )
                log.warning(
                    "UNGM search page %d returned HTTP %d: %s; "
                    "returning %d items from earlier pages",
                    page_idx, resp.status, snippet, len(items),
                )
                break

            tree = LexborHTMLParser(resp.text)
            rows = tree.css("div.tableRow.dataRow")

            if not rows:
                break

            fetched_at = self.now()
            for row in rows:
                parsed = parse_notice_row(row)
                if parsed is None:
                    log.debug("UNGM row skipped: no id or title")
                    continue
                if parsed["id"] in seen:
                    continue
                seen.add(parsed["id"])
                items.append(self._to_raw_item(parsed, source.id, fetched_at))

        return items

    def _get_token(self, source) -> str:
        resp = self.client.get(
            NOTICE_PAGE, delay=source.rate_limit, use_cache=False,
        )
        tree = LexborHTMLParser(resp.text)
        token_input = tree.css_first(
            'input[name="__RequestVerificationToken"]'
        )
        if token_input is None:
            raise FetchError(
                "UNGM notice page has no __RequestVerificationToken"
            )
        value = (token_input.attributes.get("value") or "").strip()
        if not value:
            raise FetchError(
                "UNGM notice page has no __RequestVerificationToken"
            )
        return value

    @staticmethod
    def _to_raw_item(
        parsed: dict[str, Any], source_id, fetched_at: datetime,
    ) -> RawItem:
        snippet_parts = []
        if parsed["agency"]:
            snippet_parts.append(parsed["agency"])
        if parsed["reference"]:
            snippet_parts.append(f"Ref: {parsed['reference']}")
        if parsed["notice_type"]:
            snippet_parts.append(parsed["notice_type"])
        if parsed["deadline"]:
            snippet_parts.append(f"Deadline: {parsed['deadline']}")
        snippet = clean("; ".join(snippet_parts), MAX_SNIPPET)

        extra: dict[str, str] = {}
        extra["notice_id"] = parsed["id"]
        if parsed["notice_type"]:
            extra["notice_type"] = parsed["notice_type"]
        if parsed["reference"]:
            extra["reference"] = parsed["reference"]
        if parsed["beneficiary"]:
            extra["beneficiary"] = parsed["beneficiary"]

        return RawItem(
            source_id=source_id,
            url=parsed["url"],
            title=parsed["title"],
            fetched_at=fetched_at,
            organisation=parsed["agency"],
            listed_published=parsed["published"],
            listed_deadline=parsed["deadline"],
            snippet=snippet,
            extra=extra,
        )
