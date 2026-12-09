"""Per-posting details (pay, work auth, term, job function) from Simplify.

The Simplify GitHub feeds only carry title / location / terms. Pay, citizenship
and sponsorship rules, and the job description live on each posting's page.
We fetch each posting once, keep only the small derived fields, and cache them
in details-cache.json so later runs only fetch new postings.
"""

from __future__ import annotations

import html
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import requests

from pay import pay_from_fields, pay_from_structured, pay_from_text
from scrapers.filters import auth_labels_from_text, terms_from_description

ROOT = Path(__file__).parent
CACHE_PATH = ROOT / "details-cache.json"
DETAIL_URL = "https://api.simplify.jobs/v2/job-posting/:id/{id}/company"
HEADERS = {"User-Agent": "WiE-Coop-Listings/1.0 (github; educational)"}
TIMEOUT = 20
PAGE_TIMEOUT = 15
WORKERS = 8
RETRY_FAILED_AFTER = 6 * 60 * 60
CACHE_VERSION = 4

# Simplify enums (checked against posting text).
_SEASONS = {1: "Winter", 2: "Spring", 3: "Summer", 4: "Fall"}
_PERIODS = {1: "hr", 2: "wk", 3: "mo", 4: "yr"}
_REQUIREMENTS = {
    1: "US work auth",
    2: "US citizenship",
    3: "US clearance",
    4: "Canada work auth",
    5: "Canadian citizen/PR",
}

def _plain_text(raw: str | None) -> str:
    text = raw or ""
    for _ in range(2):  # some ATS double-escape (&amp;#xa;)
        text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _pay_label(posting: dict, text: str) -> tuple[str, str]:
    """(pay, source): Simplify's salary fields, else the description text."""
    fields = pay_from_fields(
        posting.get("min_salary"), posting.get("max_salary"),
        posting.get("salary_period"), posting.get("currency_type"),
    )
    if fields:
        return fields, "fields"
    found = pay_from_text(text)
    return found, ("text" if found else "")


def extract(posting: dict) -> dict:
    """Keep only the small fields the boards need."""
    text = _plain_text(posting.get("description"))
    for key in ("requirements", "additional_requirements_text"):
        extra = posting.get(key)
        if isinstance(extra, list):
            text += " " + " ".join(str(item) for item in extra if isinstance(item, str))

    auth: list[str] = []
    for code in posting.get("additional_requirements") or []:
        label = _REQUIREMENTS.get(code)
        if label and label not in auth:
            auth.append(label)
    h1b = posting.get("sponsors_h1b")
    for label in auth_labels_from_text(text):
        if label not in auth:
            auth.append(label)

    seasons = []
    for item in posting.get("seasons") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2 and item[0] in _SEASONS:
            seasons.append(f"{_SEASONS[item[0]]} {item[1]}")

    pay, pay_src = _pay_label(posting, text)
    return {
        "v": CACHE_VERSION,
        "fetched": int(time.time()),
        "pay": pay,
        "pay_src": pay_src,
        "auth": auth,
        "sponsors_h1b": h1b,
        "seasons": seasons,
        "desc_terms": terms_from_description(text),
        "functions": [f.get("title") for f in posting.get("functions") or [] if f.get("title")],
    }


def load_cache() -> dict:
    if not CACHE_PATH.exists():
        return {}
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cache(cache: dict, keep_ids: set[str]) -> None:
    pruned = {key: cache[key] for key in sorted(cache) if key in keep_ids}
    CACHE_PATH.write_text(
        json.dumps(pruned, indent=0, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _needs_fetch(entry: dict | None, now: float) -> bool:
    if not entry:
        return True
    if entry.get("error"):
        return now - int(entry.get("fetched") or 0) > RETRY_FAILED_AFTER
    return entry.get("v") != CACHE_VERSION


def _fetch_one(session: requests.Session, listing_id: str) -> tuple[str, dict]:
    try:
        response = session.get(DETAIL_URL.format(id=listing_id), headers=HEADERS, timeout=TIMEOUT)
        if response.status_code == 404:
            return listing_id, {"v": CACHE_VERSION, "fetched": int(time.time()), "missing": True}
        response.raise_for_status()
        return listing_id, extract(response.json())
    except (requests.RequestException, ValueError) as exc:
        return listing_id, {"error": str(exc)[:200], "fetched": int(time.time())}


def fetch_missing(listings: list[dict], cache: dict, budget: int = 600) -> int:
    """Fetch details for listings not yet cached (newest first). Returns fetch count."""
    now = time.time()
    todo = []
    for listing in sorted(listings, key=lambda item: -int(item.get("date_posted") or 0)):
        listing_id = listing.get("id")
        if not listing_id or str(listing.get("source")) != "simplify":
            continue
        if _needs_fetch(cache.get(listing_id), now):
            todo.append(listing_id)
    todo = todo[:budget]
    if not todo:
        return 0
    with requests.Session() as session, ThreadPoolExecutor(WORKERS) as pool:
        for listing_id, entry in pool.map(lambda i: _fetch_one(session, i), todo):
            cache[listing_id] = entry
    return len(todo)


# ---------------------------------------------------------------------------
# Fallback: the company's own posting page
# ---------------------------------------------------------------------------
# Every posting's own Apply page is read once (not only when Simplify has no pay),
# because Simplify's copy sometimes drops or garbles the pay section. Which source wins
# when they disagree is decided by best_pay() below. robots.txt is respected; a site that refuses
# (401/403) is not asked again for that posting. Each run spends at most
# PAGE_TIME_LIMIT seconds on this, newest postings first, so new jobs are never held up.

PAGE_BUDGET = 400
PAGE_WORKERS = 6
PAGE_TIME_LIMIT = 90
PAGE_RETRY_AFTER = 6 * 60 * 60
# Bump when page reading changes, so every page is read again with the new logic.
PAGE_VERSION = 3
# Next.js sites (ByteDance, TikTok, ...) embed internal references like "$13" or "$L4"
# in their page data. They are not money and must be removed before looking for pay.
_NEXT_REF = re.compile(r'"\$[A-Za-z@]?[0-9a-fA-F]+"')
_robots: dict[str, RobotFileParser] = {}
_robots_lock = threading.Lock()


def _allowed(url: str) -> bool:
    parts = urlparse(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return False
    base = f"{parts.scheme}://{parts.netloc}"
    with _robots_lock:
        parser = _robots.get(base)
    if parser is None:
        parser = RobotFileParser()
        try:
            response = requests.get(base + "/robots.txt", headers=HEADERS, timeout=10)
            parser.parse(response.text.splitlines() if response.status_code == 200 else [])
        except requests.RequestException:
            parser.parse([])
        with _robots_lock:
            _robots[base] = parser
    return parser.can_fetch(HEADERS["User-Agent"], url)


def _workday_api(url: str) -> str | None:
    """Workday pages are rendered by script; the same posting is public JSON at /wday/cxs/."""
    parts = urlparse(url)
    if "myworkdayjobs.com" not in parts.netloc:
        return None
    path = [piece for piece in parts.path.split("/") if piece]
    if path and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", path[0]):
        path = path[1:]
    if len(path) < 2:
        return None
    tenant = parts.netloc.split(".")[0]
    return f"https://{parts.netloc}/wday/cxs/{tenant}/{path[0]}/{'/'.join(path[1:])}"


def _unescape_embedded(raw: str) -> str:
    return (
        raw.replace("\\u0024", "$")
        .replace("\\u002F", "/")
        .replace("\\u002f", "/")
        .replace("\\/", "/")
        .replace('\\"', '"')
    )


_SCRIPT = re.compile(r"<script\b[^>]*>([\s\S]*?)</script>", re.IGNORECASE)
_NOT_SHOWN = re.compile(r"<(style|noscript|template|svg)\b[\s\S]*?</\1>", re.IGNORECASE)


def _page_sources(url: str) -> tuple[dict[str, str], int]:
    """The posting page split by how much to trust it, most reliable first:

    structured  pay stored as data fields (schema.org baseSalary, ATS min/max objects)
    visible     the text a reader sees (scripts and tag attributes removed)
    embedded    text inside the page's scripts, for sites that draw the page with JavaScript
    """
    api = _workday_api(url)
    target = api or url
    if not _allowed(target):
        return {}, -1
    response = requests.get(
        target,
        headers={**HEADERS, "Accept": "application/json" if api else "text/html"},
        timeout=PAGE_TIMEOUT,
    )
    if response.status_code != 200:
        return {}, response.status_code
    if api:
        info = (response.json() or {}).get("jobPostingInfo") or {}
        return {"visible": _plain_text(info.get("jobDescription"))}, 200
    raw = response.text
    scripts = " ".join(_SCRIPT.findall(raw))
    if "__next_f" in raw:
        scripts = _NEXT_REF.sub('""', scripts)
    shown = _NOT_SHOWN.sub(" ", _SCRIPT.sub(" ", raw))
    return {
        "structured": _unescape_embedded(raw),
        "visible": _plain_text(shown),
        "embedded": _plain_text(_unescape_embedded(scripts)),
    }, 200


def _pay_from_sources(sources: dict[str, str]) -> tuple[str, str]:
    for name, reader in (("structured", pay_from_structured), ("visible", pay_from_text), ("embedded", pay_from_text)):
        text = sources.get(name)
        found = reader(text) if text else ""
        if found:
            return found, name
    return "", ""


def _page_pay_one(listing: dict) -> tuple[str, dict]:
    listing_id = listing["id"]
    now = int(time.time())
    tries = int(listing.get("_page_tries") or 0) + 1
    try:
        sources, status = _page_sources(listing.get("url") or "")
    except (requests.RequestException, ValueError) as exc:
        return listing_id, {"page_checked": now, "page_status": f"error: {str(exc)[:80]}", "page_tries": tries}
    page_pay, page_src = _pay_from_sources(sources)
    return listing_id, {
        "page_checked": now,
        "page_status": status,
        "page_pay": page_pay,
        "page_src": page_src,
        "page_tries": tries,
        "page_v": PAGE_VERSION,
    }


def _page_needs_check(entry: dict, now: float) -> bool:
    if entry.get("error") or entry.get("missing"):
        return False
    checked = entry.get("page_checked")
    if not checked or entry.get("page_v") != PAGE_VERSION:
        return True
    status = entry.get("page_status")
    # Temporary failures (timeouts, rate limits, 5xx): retried on the next runs, then every 6 hours.
    temporary = status == 429 or (isinstance(status, int) and status >= 500) or str(status).startswith("error")
    if not temporary:
        return False
    return int(entry.get("page_tries") or 0) < 3 or now - int(checked) > PAGE_RETRY_AFTER


def fetch_page_pay(listings: list[dict], cache: dict, budget: int = PAGE_BUDGET) -> int:
    """Read pay from each posting's own page (newest first, time-boxed)."""
    now = time.time()
    todo = []
    for listing in sorted(listings, key=lambda item: -int(item.get("date_posted") or 0)):
        entry = cache.get(listing.get("id") or "")
        if entry and listing.get("url") and _page_needs_check(entry, now):
            stale = entry.get("page_v") != PAGE_VERSION
            todo.append({**listing, "_page_tries": 0 if stale else entry.get("page_tries") or 0})
    todo = todo[:budget]
    if not todo:
        return 0
    deadline = time.time() + PAGE_TIME_LIMIT
    done = 0
    pool = ThreadPoolExecutor(PAGE_WORKERS)
    futures = [pool.submit(_page_pay_one, listing) for listing in todo]
    try:
        for future in as_completed(futures, timeout=max(1, deadline - time.time())):
            listing_id, update = future.result()
            cache[listing_id].update(update)
            done += 1
    except FuturesTimeout:
        pass  # the rest are checked on the next run
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return done


# Which pay to trust when sources disagree (lower wins). Data fields and the text a
# reader sees on the company's page beat Simplify; Simplify's own salary fields beat
# text dug out of a page's scripts, which can hold stale or unrelated numbers.
_PAY_RANK = {
    "page:structured": 0,
    "page:visible": 1,
    "simplify:fields": 2,
    "simplify:": 2.5,       # cached before sources were recorded
    "page:embedded": 3,
    "page:": 3,             # cached before sources were recorded
    "simplify:text": 4,
}


def best_pay(entry: dict) -> str:
    page_pay, simplify_pay = entry.get("page_pay") or "", entry.get("pay") or ""
    if page_pay.startswith("$") and simplify_pay.startswith("CA$"):
        # Canadian pages often write plain "$"; Simplify knows it is CAD.
        page_pay = page_pay.replace("$", "CA$")
    options = []
    if page_pay:
        options.append((_PAY_RANK.get("page:" + (entry.get("page_src") or ""), 3), page_pay))
    if simplify_pay:
        options.append((_PAY_RANK.get("simplify:" + (entry.get("pay_src") or ""), 2.5), simplify_pay))
    return min(options)[1] if options else ""


def apply_details(listings: list[dict], cache: dict) -> None:
    """Copy cached detail fields onto listings (no network)."""
    for listing in listings:
        entry = cache.get(listing.get("id") or "")
        if not entry or entry.get("error") or entry.get("missing"):
            continue
        listing["detail_pay"] = best_pay(entry)
        listing["detail_auth"] = list(entry.get("auth") or [])
        listing["detail_h1b"] = entry.get("sponsors_h1b")
        listing["detail_seasons"] = list(entry.get("seasons") or [])
        listing["detail_desc_terms"] = entry.get("desc_terms") or ""
        listing["functions"] = list(entry.get("functions") or [])
