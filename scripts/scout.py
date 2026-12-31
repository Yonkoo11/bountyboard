from __future__ import annotations

"""
scout.py — Automated opportunity discovery for BountyBoard.

Sources:
  - ETHGlobal (events API)
  - Devpost (JSON search API)
  - Devfolio (server-rendered listings)
  - Major League Hacking (season listings)
  - HackList (curated cross-check feed)

Scores each opportunity against BountyBoard themes.
Deduplicates via DB URLs + seen_urls.json fallback.
Notifies via notify.py on completion or failure.

Usage:
    python scripts/scout.py                    # full scout
    python scripts/scout.py --dry-run          # preview, no writes
    python scripts/scout.py --source ethglobal # single source
"""

import json
import logging
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional

REPO_DIR        = Path(__file__).parent.parent
CANDIDATES_FILE = REPO_DIR / "data" / "scout_candidates.json"
SOURCE_HEALTH_FILE = REPO_DIR / "data" / "source_health.json"
LAST_RUN_FILE = REPO_DIR / "data" / "last_run.json"
LOGS_DIR        = REPO_DIR / "logs"
TODAY_ISO       = date.today().isoformat()

sys.path.insert(0, str(REPO_DIR))
import db
from scripts.notify import send as notify

# ── Logging ───────────────────────────────────────────────────────────────────

LOGS_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOGS_DIR / f"scout_{TODAY_ISO}.log"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("scout")


# ── Scoring ───────────────────────────────────────────────────────────────────

PHRASE_WEIGHTS: dict[str, int] = {
    # Core BountyBoard themes — highest weight
    "ai agent":             3,
    "zero knowledge proof": 3,
    "verifiable compute":   3,
    "trustless ai":         3,
    "truth verif":          3,
    # High value
    "zkp":                  2,
    "zkml":                 2,
    "attestation":          2,
    "verifiable":           2,
    "llm agent":            2,
    "truth verification":   2,
    "ethglobal":            2,
    "zero knowledge":       2,
    "zk proof":             2,
    "ai agents":            2,
    # Mid value
    "artificial intelligence": 1,
    "machine learning":     1,
    "blockchain":           1,
    "web3":                 1,
    "chainlink":            1,
    "filecoin":             1,
    "starknet":             1,
    "on-chain":             1,
    "oracle":               1,
    "privacy":              1,
    "data integrity":       1,
    "hackathon":            1,
    "protocol labs":        1,
    "solana":               1,
    "ipfs":                 1,
    "decentralized":        1,
    "autonomous":           1,
    "llm":                  1,
    "proof":                1,
}
NEG_PHRASES: dict[str, int] = {
    "defi only":    -2,
    "nft only":     -2,
    "play-to-earn": -2,
    "meme coin":    -2,
    "gaming":       -1,
    "metaverse":    -1,
    "nft":          -1,
}


def score_opportunity(title: str, description: str,
                      prize_usd: int = 0, deadline: Optional[str] = None) -> int:
    text = (title + " " + description).lower()
    score = 0
    for phrase, weight in PHRASE_WEIGHTS.items():
        if phrase in text:
            score += weight
    for phrase, weight in NEG_PHRASES.items():
        if phrase in text:
            score += weight
    # Boost for prize size
    if prize_usd >= 100_000:
        score += 2
    elif prize_usd >= 50_000:
        score += 1
    # Boost for near deadline (urgency)
    if deadline:
        try:
            dl = datetime.strptime(deadline, "%Y-%m-%d").date()
            days_left = (dl - date.today()).days
            if 0 < days_left <= 30:
                score += 1
        except ValueError:
            pass
    return max(0, min(10, score))


# ── Date helpers ───────────────────────────────────────────────────────────────

def _normalize_date(raw: str) -> Optional[str]:
    if not raw:
        return None
    # ISO 8601 / datetime variants — fromisoformat handles YYYY-MM-DD, YYYY-MM-DDTHH:MM:SS, etc.
    try:
        return datetime.fromisoformat(raw[:19].rstrip("Z")).strftime("%Y-%m-%d")
    except ValueError:
        pass
    # Unix timestamp (int)
    try:
        ts = int(raw)
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (ValueError, TypeError, OSError):
        pass

    # Pre-process for fuzzy parsing:
    # 1. Strip ordinal suffixes: "3rd" → "3", "21st" → "21"
    clean = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", raw)
    # Event cards can place the event name between a date range and its year:
    # "September 4—16 ETHOnline 2026". The last day is the deadline.
    embedded_range = re.search(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)"
        r"\s+\d{1,2}\s*[–—-]\s*(\d{1,2})\b.*?\b(20\d{2})\b",
        clean,
        re.IGNORECASE,
    )
    if embedded_range:
        try:
            return datetime.strptime(
                f"{embedded_range.group(1)} {embedded_range.group(2)} {embedded_range.group(3)}",
                "%B %d %Y",
            ).strftime("%Y-%m-%d")
        except ValueError:
            pass
    # 2. Date ranges: "Mar 31 - Apr 06, 2026" or "Mar 14 - 15, 2026" → use end date
    #    Split on dash/endash surrounded by spaces
    parts = re.split(r"\s*[–—-]\s*", clean, maxsplit=1)
    if len(parts) == 2:
        end_part = parts[1].strip()
        # Same-month range: end part is just "15, 2026" — prepend month from start
        if re.match(r"^\d{1,2}[,\s]", end_part):
            month_m = re.search(
                r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?"
                r"|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b",
                parts[0], re.IGNORECASE)
            if month_m:
                end_part = month_m.group(0) + " " + end_part
        clean = end_part

    # Long month name: "March 8, 2026" or "March 8 2026"
    m = re.search(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)"
        r"\s+(\d{1,2}),?\s+(20\d{2})\b", clean, re.IGNORECASE
    )
    if m:
        try:
            return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").strftime("%Y-%m-%d")
        except ValueError:
            pass

    # Abbreviated month: "Mar 08, 2026" or "Mar 8 2026"
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\.?\s+(\d{1,2}),?\s+(20\d{2})\b",
        clean, re.IGNORECASE
    )
    if m:
        try:
            return datetime.strptime(
                f"{m.group(1)[:3].capitalize()} {int(m.group(2)):02d} {m.group(3)}", "%b %d %Y"
            ).strftime("%Y-%m-%d")
        except ValueError:
            pass

    log.warning(f"Could not parse date: '{raw}'")
    return None


def _is_future(deadline_str: Optional[str]) -> bool:
    if not deadline_str:
        return True  # rolling — include
    try:
        return datetime.strptime(deadline_str, "%Y-%m-%d").date() >= date.today()
    except ValueError:
        return True


# ── Rate-limited requests ─────────────────────────────────────────────────────

_last_request_time: float = 0.0
FETCH_FAILURES: list[str] = []

def _fetch(url: str, **kwargs) -> Optional["requests.Response"]:  # type: ignore[name-defined]
    global _last_request_time
    import requests
    last_error: Exception | None = None
    custom_headers = kwargs.pop("headers", {})
    for attempt in range(1, 4):
        elapsed = time.time() - _last_request_time
        if elapsed < 2.0:
            time.sleep(2.0 - elapsed)
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
                "Accept": "application/json, text/html,*/*",
            }
            headers.update(custom_headers)
            resp = requests.get(url, timeout=12, headers=headers, **kwargs)
            _last_request_time = time.time()
            resp.raise_for_status()
            return resp
        except Exception as error:
            last_error = error
            _last_request_time = time.time()
            log.warning(f"Request attempt {attempt}/3 failed for {url}: {error}")
    FETCH_FAILURES.append(f"{url}: {last_error}")
    return None


# ── Source: ETHGlobal ─────────────────────────────────────────────────────────

def fetch_ethglobal() -> list[dict]:
    log.info("Fetching ETHGlobal events...")
    resp = _fetch("https://ethglobal.com/events")
    if not resp:
        return []
    try:
        from bs4 import BeautifulSoup  # type: ignore[import-untyped]
    except ImportError:
        log.warning("beautifulsoup4 not installed — skipping ETHGlobal")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    results = []
    seen_hrefs: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        if not href.startswith("/events/") or href in seen_hrefs:
            continue
        seen_hrefs.add(href)
        url   = f"https://ethglobal.com{href}"
        raw_title = a.get_text(" ", strip=True)
        if "hackathon" not in raw_title.lower():
            continue

        title_match = re.search(
            r"(ETHOnline\s+20\d{2}|ETHGlobal\s+[A-Za-z]+(?:\s+20\d{2})?)",
            raw_title,
        )
        if not title_match:
            continue
        title = title_match.group(1)

        # Look for date in nearby text
        parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
        deadline = _normalize_date(parent_text[:200]) if parent_text else None

        results.append({
            "source":    "ethglobal",
            "url":       url,
            "name":      title,
            "description": f"ETHGlobal hackathon: {title}. {parent_text[:200]}",
            "deadline":  deadline,
            "prize_usd": 0,
            "prize_note": "ETHGlobal prize pool (TBD)",
        })

    log.info(f"ETHGlobal: {len(results)} entries")
    return results


# ── Source: Devpost ────────────────────────────────────────────────────────────

def fetch_devpost() -> list[dict]:
    log.info("Fetching Devpost hackathons...")
    results = []
    seen: set[str] = set()

    # Ingest broadly. Relevance belongs in ranking, not discovery. Query both
    # lifecycle states because an event can start accepting submissions before
    # the old "upcoming"-only search sees it.
    for status in ("open", "upcoming"):
        page = 1
        while True:
            resp = _fetch(
                "https://devpost.com/api/hackathons",
                params={
                    "challenge_type[]": "online",
                    "status[]": status,
                    "page": page,
                },
            )
            if not resp:
                break
            try:
                data = resp.json()
            except Exception:
                log.warning(f"Devpost returned invalid JSON for {status=} {page=}")
                break

            items = data.get("hackathons", [])
            for item in items:
                url   = str(item.get("url", ""))
                title = str(item.get("title", ""))
                themes = item.get("themes") or []
                desc  = " ".join(str(theme) for theme in themes)
                if not url or not title or url in seen:
                    continue
                seen.add(url)
                raw_prize = item.get("prize_amount", 0) or 0
                prize = int(raw_prize) if str(raw_prize).isdigit() else _usd_amount(str(raw_prize))
                deadline = _normalize_date(str(item.get("submission_period_dates", "") or ""))
                results.append({
                    "source":     "devpost",
                    "url":        url,
                    "name":       title,
                    "description": desc,
                    "deadline":   deadline,
                    "prize_usd":  prize,
                    "prize_note": f"${prize:,}" if prize else "",
                })

            meta = data.get("meta") or {}
            total_count = int(meta.get("total_count") or len(items))
            per_page = int(meta.get("per_page") or len(items) or 1)
            if not items or page * per_page >= total_count:
                break
            page += 1
            if page > 25:
                log.warning(f"Devpost pagination exceeded safety cap for {status=}")
                break

    log.info(f"Devpost: {len(results)} entries")
    return results


# ── Source: Devfolio ──────────────────────────────────────────────────────────

def _containing_card(link, marker: str, max_levels: int = 8):
    """Return the smallest ancestor whose text contains a card marker."""
    node = link
    for _ in range(max_levels):
        node = node.parent
        if node is None:
            return None
        if marker.lower() in node.get_text(" ", strip=True).lower():
            return node
    return None


def fetch_devfolio() -> list[dict]:
    """Discover remote-capable hackathons from Devfolio's public catalog."""
    log.info("Fetching Devfolio hackathons...")
    resp = _fetch("https://devfolio.co/explore")
    if not resp:
        return []
    try:
        from bs4 import BeautifulSoup  # type: ignore[import-untyped]
    except ImportError:
        log.warning("beautifulsoup4 not installed — skipping Devfolio")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    results: list[dict] = []
    seen: set[str] = set()
    for link in soup.find_all("a", href=True):
        heading = link.find("h3")
        url = str(link.get("href") or "").strip()
        if not heading or not url.startswith(("https://", "http://")) or url in seen:
            continue
        card = _containing_card(link, "Apply now")
        if card is None:
            continue
        card_text = " ".join(card.get_text(" ", strip=True).split())
        # The user's profile is remote-only. Reject explicit offline-only cards
        # here so they never add noise to the personal radar.
        is_online = bool(re.search(r"\bOnline\b", card_text, re.IGNORECASE))
        is_offline = bool(re.search(r"\bOffline\b", card_text, re.IGNORECASE))
        if is_offline and not is_online:
            continue
        status_match = re.search(r"\b(Open|Upcoming)\b", card_text, re.IGNORECASE)
        if not status_match:
            continue
        seen.add(url)
        name = heading.get_text(" ", strip=True)
        starts = re.search(r"\bStarts\s+(\d{2}/\d{2}/\d{2,4})\b", card_text, re.IGNORECASE)
        start_date = None
        if starts:
            try:
                start_date = datetime.strptime(starts.group(1), "%d/%m/%y").strftime("%Y-%m-%d")
            except ValueError:
                try:
                    start_date = datetime.strptime(starts.group(1), "%d/%m/%Y").strftime("%Y-%m-%d")
                except ValueError:
                    pass
        results.append({
            "source": "devfolio",
            "url": url,
            "name": name,
            "description": card_text[:500],
            "deadline": None,
            "start_date": start_date,
            "format": "online" if is_online else "unknown",
            "prize_usd": 0,
            "prize_note": "",
        })

    log.info(f"Devfolio: {len(results)} remote-capable entries")
    return results


# ── Source: Major League Hacking ──────────────────────────────────────────────

def fetch_mlh() -> list[dict]:
    """Discover digital events from MLH's official season listing."""
    season_year = date.today().year
    log.info(f"Fetching MLH {season_year} digital events...")
    resp = _fetch(f"https://www.mlh.com/seasons/{season_year}/events")
    if not resp:
        return []
    try:
        from bs4 import BeautifulSoup  # type: ignore[import-untyped]
    except ImportError:
        log.warning("beautifulsoup4 not installed — skipping MLH")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    results: list[dict] = []
    seen: set[str] = set()
    date_pattern = re.compile(
        r"\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s+"
        r"\d{1,2}\s*[–—-]\s*(\d{1,2})\b",
        re.IGNORECASE,
    )
    for link in soup.find_all("a", href=True):
        text = " ".join(link.get_text(" ", strip=True).split())
        url = str(link.get("href") or "").strip()
        if not url.startswith(("https://", "http://")) or url in seen:
            continue
        if not re.search(r"\bDigital\b", text, re.IGNORECASE):
            continue
        date_match = date_pattern.search(text)
        if not date_match:
            continue
        deadline = _normalize_date(
            f"{date_match.group(1).title()} {date_match.group(2)} {season_year}"
        )
        if not _is_future(deadline):
            continue
        # The event name is the text between an optional location prefix and
        # the date. MLH URLs carry a clean, stable fallback name.
        before_date = text[:date_match.start()].strip(" ,")
        slug = re.sub(r"^\d+-", "", url.split("?", 1)[0].rstrip("/").split("/")[-1])
        fallback = " ".join(word.capitalize() for word in slug.split("-") if word)
        name = fallback or before_date or "MLH digital event"
        seen.add(url)
        results.append({
            "source": "mlh",
            "url": url,
            "name": name,
            "description": text[:500],
            "deadline": deadline,
            "format": "online",
            "location": "Worldwide",
            "prize_usd": 0,
            "prize_note": "",
        })

    log.info(f"MLH: {len(results)} future digital entries")
    return results


def fetch_lablab() -> list[dict]:
    """Discover lablab events through a text mirror when its WAF blocks bots."""
    log.info("Fetching lablab.ai hackathons...")
    resp = _fetch(
        "https://r.jina.ai/http://lablab.ai/ai-hackathons",
        headers={"User-Agent": "curl/8.0", "Accept": "text/plain"},
    )
    if not resp:
        return []
    results: list[dict] = []
    seen: set[str] = set()
    for line in resp.text.splitlines():
        if "lablab.ai/ai-hackathons/" not in line or "## " not in line or re.search(r"\bFinished\b", line, re.IGNORECASE):
            continue
        link_match = re.search(r"\]\((https?://lablab\.ai/ai-hackathons/[^)]+)\)", line)
        title_match = re.search(r"Image\s+\d+:\s+([^]]+)\]", line) or re.search(
            r"##\s+(.+?)(?:\s+[🌎💻⏱️📅🏆]|\s{2,})", line
        )
        if not link_match or not title_match:
            continue
        url = link_match.group(1).replace("http://", "https://", 1)
        text = re.sub(r"!\[[^]]*\]\([^)]*\)", "", line)
        text = re.sub(r"\s+", " ", text).strip()
        if url in seen or not re.search(r"\b(?:Online|Hybrid|online build)\b", text, re.IGNORECASE):
            continue
        seen.add(url)
        submission_match = re.search(
            r"(?:submitted by end of day on|submissions? (?:close|ends?)(?: on)?)\s*"
            r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+"
            r"(\d{1,2})",
            text,
            re.IGNORECASE,
        )
        year_match = re.search(r"\b(20\d{2})\b", text)
        deadline = _normalize_date(
            f"{submission_match.group(1)} {submission_match.group(2)}, {year_match.group(1)}"
            if submission_match and year_match else text
        )
        prize = _usd_amount(text)
        title = title_match.group(1).strip()
        description = text.split("##", 1)[-1].strip()
        if description.startswith(title):
            description = description[len(title):].strip()
        results.append({
            "source": "lablab",
            "url": url,
            "name": title,
            "description": description[:700],
            "deadline": deadline,
            "format": "hybrid" if re.search(r"\bHybrid\b", text, re.IGNORECASE) else "online",
            "prize_usd": prize,
            "prize_note": f"${prize:,}" if prize else "",
        })
    log.info(f"lablab.ai: {len(results)} current remote-capable entries")
    return results


# ── Source: HackList coverage cross-check ─────────────────────────────────────

def _usd_amount(raw: str) -> int:
    """Extract a conservative USD amount from a human prize label."""
    # The unit must stand alone: "$37,500 milestone" is not $37.5 billion.
    match = re.search(
        r"\$[^0-9]{0,40}([0-9][0-9,]*(?:\.\d+)?)(?:\s*(k|m|mn|thousand|million)\b)?",
        raw or "",
        re.IGNORECASE,
    )
    if not match:
        return 0
    amount = float(match.group(1).replace(",", ""))
    suffix = (match.group(2) or "").lower()
    if suffix in ("k", "thousand"):
        amount *= 1_000
    elif suffix in ("m", "mn", "million"):
        amount *= 1_000_000
    return int(amount)


def _hacklist_records(html: str) -> list[dict]:
    """Return the hackathon records embedded in HackList's Next.js page data.

    Since the October 2026 redesign the visible cards link to HackList's own
    detail pages; the organizer URL exists only in this embedded data.
    """
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', html)
    try:
        payload = "".join(json.loads(f'"{chunk}"') for chunk in chunks)
    except json.JSONDecodeError:
        return []
    decoder = json.JSONDecoder()
    records: list[dict] = []
    for match in re.finditer(r'\{"key":"hackathons:', payload):
        try:
            record, _ = decoder.raw_decode(payload, match.start())
        except json.JSONDecodeError:
            continue
        records.append(record)
    return records


def _hacklist_item(record: dict) -> Optional[dict]:
    """Convert one embedded record to an unverified lead, or None to skip it."""
    name = str(record.get("title") or "").strip()
    url = str(record.get("applyUrl") or "").strip()
    if not name or not url.startswith(("https://", "http://")):
        return None
    raw_format = str(record.get("format") or "").lower()
    if "hybrid" in raw_format:
        format_label = "hybrid"
    elif re.search(r"online|virtual|remote", raw_format):
        format_label = "online"
    elif re.search(r"in-person|in person|offline", raw_format):
        # The profile is remote-only, as for Devfolio, MLH and lablab.
        return None
    else:
        format_label = ""
    deadline = str(record.get("deadline") or "")[:10]
    prize_label = str(record.get("amount") or "").replace("$$", "$").strip()
    # "Not published (1st edition awarded $400,000)" is not a current prize.
    unstated = re.match(r"(?:not|no)\b", prize_label, re.IGNORECASE)
    organizer = str(record.get("organizer") or "").strip()
    return {
        "source": "hacklist",
        "url": url,
        "name": name,
        "description": str(record.get("description") or "").strip(),
        "deadline": deadline if re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline) else None,
        "prize_usd": 0 if unstated else _usd_amount(prize_label),
        "prize_note": prize_label,
        "format": format_label,
        # Internal-only aliases improve cross-platform entity resolution.
        "_name_aliases": [f"{organizer} {name}"] if organizer else [],
    }


def _hacklist_articles(html: str) -> list[dict]:
    """Read the pre-October 2026 layout: one article per opportunity."""
    try:
        from bs4 import BeautifulSoup  # type: ignore[import-untyped]
    except ImportError:
        log.warning("beautifulsoup4 not installed — skipping HackList")
        return []

    soup = BeautifulSoup(html, "html.parser")
    results: list[dict] = []
    seen: set[str] = set()
    for article in soup.find_all("article"):
        heading = article.find("h3")
        apply_link = article.find("a", href=True)
        if not heading or not apply_link:
            continue
        name = heading.get_text(" ", strip=True)
        url = str(apply_link.get("href") or "").strip()
        if not name or not url.startswith(("https://", "http://")) or url in seen:
            continue
        seen.add(url)

        paragraphs = [
            element.get_text(" ", strip=True)
            for element in article.find_all("p")
            if element.get_text(" ", strip=True)
        ]
        description = max(paragraphs, key=len, default="")
        article_text = article.get_text(" ", strip=True)
        format_label = ""
        if re.search(r"\b(?:online|virtual|remote)\b", article_text, re.IGNORECASE):
            format_label = "online"
        if re.search(r"\b(?:in-person|in person|offline)\b", article_text, re.IGNORECASE):
            format_label = "hybrid" if format_label else "in-person"
        organizer = paragraphs[0] if paragraphs and paragraphs[0] != description else ""
        aria_label = str(article.get("aria-label") or "")
        prize_label = ""
        if aria_label.startswith(f"{name},"):
            prize_label = aria_label[len(name) + 1:].split(". View details", 1)[0].strip()
            prize_label = re.sub(r"\.\s*Spotlight$", "", prize_label).strip()

        results.append({
            "source": "hacklist",
            "url": url,
            "name": name,
            "description": description,
            # Countdown text is presentation data, not canonical evidence.
            # Leave the deadline unknown until the linked source confirms it.
            "deadline": None,
            "prize_usd": _usd_amount(prize_label),
            "prize_note": prize_label,
            "format": format_label,
            # Internal-only aliases improve cross-platform entity resolution.
            "_name_aliases": [f"{organizer} {name}"] if organizer else [],
        })

    return results


def fetch_hacklist() -> list[dict]:
    """Use HackList as a discovery cross-check, never as canonical evidence.

    We retain the organizer's Apply URL while keeping the record unverified
    until BountyBoard checks that source. Grants, programs and bounties on the
    same page are left out: this feed is a hackathon cross-check.
    """
    log.info("Fetching HackList cross-check feed...")
    resp = _fetch("https://hacklist.io/")
    if not resp:
        return []
    results: list[dict] = []
    seen: set[str] = set()
    for record in _hacklist_records(resp.text):
        item = _hacklist_item(record)
        if item and item["url"] not in seen:
            seen.add(item["url"])
            results.append(item)
    if not results:
        results = _hacklist_articles(resp.text)
    if not results:
        log.warning("HackList answered but no hackathon was readable; its page layout may have changed")
    log.info(f"HackList: {len(results)} entries")
    return results


# ── Source: DoraHacks ─────────────────────────────────────────────────────────

def fetch_dorahacks() -> list[dict]:
    log.info("Fetching DoraHacks...")
    results = []
    # DoraHacks REST API — paginated via next cursor
    page_size = 24
    url_base = "https://dorahacks.io/api/hackathon/"
    page = 1
    while True:
        resp = _fetch(url_base, params={"page_size": page_size, "page": page, "type": 0})
        if not resp:
            break
        try:
            data = resp.json()
        except Exception:
            break

        items = data.get("results", []) if isinstance(data, dict) else data
        if not items:
            break

        for item in items:
            uname    = item.get("uname", "") or str(item.get("id", ""))
            url      = f"https://dorahacks.io/hackathon/{uname}/detail"
            title    = str(item.get("title", "")).strip()
            desc     = str(item.get("description", "")).strip()
            prize    = item.get("bonus_price", 0) or 0
            deadline = _normalize_date(str(item.get("end_time", "") or ""))
            if not title:
                continue
            results.append({
                "source":     "dorahacks",
                "url":        url,
                "name":       title,
                "description": desc,
                "deadline":   deadline,
                "prize_usd":  int(prize) if str(prize).isdigit() else 0,
                "prize_note": f"${prize}" if prize else "",
            })

        # Stop if fewer results than requested or no next page
        if len(items) < page_size or not data.get("next"):
            break
        page += 1
        if page > 5:  # max 5 pages = 120 results
            break

    log.info(f"DoraHacks: {len(results)} entries")
    return results


# ── Source: Gitcoin ────────────────────────────────────────────────────────────

def fetch_gitcoin() -> list[dict]:
    log.info("Fetching Gitcoin Grants Stack rounds...")
    results = []
    # Try multiple chain IDs: Ethereum (1), Optimism (10), Arbitrum (42161), Base (8453)
    chain_ids = ["1", "10", "42161", "8453"]
    seen: set[str] = set()
    for chain_id in chain_ids:
        resp = _fetch(
            "https://grants-stack-indexer-v2.gitcoin.co/data/rounds.json",
            params={"chainId": chain_id},
        )
        if not resp:
            # Try alternate endpoint
            resp = _fetch("https://grants-stack.gitcoin.co/api/v1/rounds",
                          params={"chainId": chain_id, "status": "active"})
        if not resp:
            continue
        try:
            data = resp.json()
        except Exception:
            continue

        items = data if isinstance(data, list) else data.get("rounds", []) or data.get("data", [])
        for item in items:
            # Extract metadata — structure varies by API version
            meta   = item.get("roundMetadata") or item.get("metadata") or {}
            name   = str(meta.get("name") or item.get("name") or "").strip()
            desc   = str(meta.get("description") or meta.get("eligibility", {}).get("description") or "").strip()
            app_end = str(item.get("applicationsEndTime") or item.get("roundEndTime") or "")
            prize  = item.get("matchAmount") or item.get("matchingFunds") or 0
            try:
                prize = int(float(str(prize).replace(",", ""))) if prize else 0
            except (ValueError, TypeError):
                prize = 0
            round_id = str(item.get("id") or item.get("roundId") or "")
            url = f"https://explorer.gitcoin.co/#/round/{chain_id}/{round_id}" if round_id else ""
            if not name or not url or url in seen:
                continue
            seen.add(url)
            deadline = _normalize_date(app_end[:19] if app_end else "")
            results.append({
                "source":      "gitcoin",
                "url":         url,
                "name":        name,
                "description": desc,
                "deadline":    deadline,
                "prize_usd":   prize,
                "prize_note":  f"${prize:,} matching" if prize else "Gitcoin grants round",
            })

    log.info(f"Gitcoin: {len(results)} entries")
    return results


# ── Source: Solana Foundation ──────────────────────────────────────────────────

def fetch_solana() -> list[dict]:
    log.info("Fetching Solana Foundation hackathons...")
    resp = _fetch("https://solana.com/hackathon")
    if not resp:
        return []
    try:
        from bs4 import BeautifulSoup  # type: ignore[import-untyped]
    except ImportError:
        log.warning("beautifulsoup4 not installed — skipping Solana")
        return []

    soup    = BeautifulSoup(resp.text, "html.parser")
    results = []
    seen_hrefs: set[str] = set()

    for a in soup.find_all("a", href=True):
        href  = str(a["href"])
        title = a.get_text(strip=True)
        if not title or len(title) < 5:
            continue
        # The landing page includes years of winner announcements and generic
        # ecosystem links. Only retain a dated, current hackathon listing.
        parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
        combined = f"{title} {parent_text}".lower()
        if "hackathon" not in combined or "winner" in combined:
            continue
        if href in seen_hrefs:
            continue
        seen_hrefs.add(href)
        url = href if href.startswith("http") else f"https://solana.com{href}"
        deadline = _normalize_date(parent_text[:200]) if parent_text else None
        if not deadline or not _is_future(deadline):
            continue
        results.append({
            "source":      "solana",
            "url":         url,
            "name":        f"Solana {title}",
            "description": f"Solana Foundation event: {title}. {parent_text[:300]}",
            "deadline":    deadline,
            "prize_usd":   0,
            "prize_note":  "Solana Foundation prize pool (TBD)",
        })

    log.info(f"Solana: {len(results)} entries")
    return results


# ── Source: Twitter/X signals (best-effort) ────────────────────────────────────

def fetch_twitter_signals() -> list[dict]:
    """Best-effort DuckDuckGo search for hackathon announcements on Twitter/X.
    Returns low-confidence candidates only (score floor of 3).
    Skips gracefully if DuckDuckGo rate-limits."""
    log.info("Fetching Twitter/X signals via DuckDuckGo...")
    results = []
    queries = [
        '"hackathon" "AI agent" site:twitter.com OR site:x.com',
        '"hackathon" "zero knowledge" site:twitter.com OR site:x.com',
    ]
    seen_urls: set[str] = set()

    for query in queries:
        resp = _fetch(
            "https://html.duckduckgo.com/html/",
            params={"q": query, "kl": "us-en"},
        )
        if not resp:
            log.info("DuckDuckGo: rate-limited or blocked — skipping Twitter/X source")
            return results

        try:
            from bs4 import BeautifulSoup  # type: ignore[import-untyped]
        except ImportError:
            return results

        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.select("a.result__a"):
            href  = str(a.get("href") or "")
            title = a.get_text(strip=True)
            if not href or not title:
                continue
            if "twitter.com" not in href and "x.com" not in href:
                continue
            if href in seen_urls:
                continue
            seen_urls.add(href)
            snippet_el = a.find_next("a", class_="result__snippet")
            desc = snippet_el.get_text(strip=True) if snippet_el else title
            results.append({
                "source":      "twitter",
                "url":         href,
                "name":        title[:80],
                "description": desc[:400],
                "deadline":    None,
                "prize_usd":   0,
                "prize_note":  "",
            })

    log.info(f"Twitter/X signals: {len(results)} entries")
    return results


# ── Source health tracking ─────────────────────────────────────────────────────

def _update_source_health(source_counts: dict[str, int]) -> dict[str, dict]:
    """Persist per-source result counts and alert if a source appears dead."""
    try:
        data: dict[str, dict] = {}
        if SOURCE_HEALTH_FILE.exists():
            data = json.loads(SOURCE_HEALTH_FILE.read_text())
    except Exception:
        data = {}

    now = datetime.now().isoformat(timespec="seconds")
    for src, count in source_counts.items():
        entry = data.get(src, {"count": 0, "history": []})
        entry["last_run"] = now
        entry["count"]    = count
        history            = entry.get("history", [])
        history.append(count)
        entry["history"]  = history[-10:]  # keep last 10
        data[src] = entry

        # Alert if source returned 0 but historically returns results
        avg = sum(history[:-1]) / len(history[:-1]) if len(history) > 1 else 0
        if count == 0 and avg > 5:
            notify(
                f"Scout — source '{src}' returned 0 results",
                f"Historical average: {avg:.1f}. Source may be down.",
                level="warning",
            )
            log.warning(f"Source '{src}' returned 0 (avg was {avg:.1f})")

    try:
        SOURCE_HEALTH_FILE.parent.mkdir(exist_ok=True)
        SOURCE_HEALTH_FILE.write_text(json.dumps(data, indent=2))
    except Exception as e:
        log.warning(f"Could not write source health: {e}")
    return data


def _write_run_manifest(
    source_counts: dict[str, int],
    errors: list[str],
    stats: dict[str, int],
) -> None:
    """Persist evidence about the scan independently of site generation."""
    manifest = {
        "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_counts": source_counts,
        "source_errors": errors,
        "stats": stats,
        "degraded_sources": sorted(src for src, count in source_counts.items() if count == 0),
    }
    LAST_RUN_FILE.write_text(json.dumps(manifest, indent=2) + "\n")


# ── Name-based dedup ────────────────────────────────────────────────────────────

def _name_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower())[:30].strip("-")


def _item_name_slugs(item: dict) -> set[str]:
    """Return primary and source-provided alias slugs for entity resolution."""
    names = [str(item.get("name") or ""), *item.get("_name_aliases", [])]
    return {_name_slug(name) for name in names if _name_slug(name)}


def _build_name_slugs(existing_ids: set[str], candidates: list[dict]) -> set[str]:
    """Build set of name slugs from existing DB IDs and candidates."""
    slugs: set[str] = set()
    for eid in existing_ids:
        slugs.add(eid[:30].strip("-"))
    for c in candidates:
        name = c.get("name", "")
        if name:
            slugs.add(_name_slug(name))
    return slugs


def _candidate_urls(candidates: list[dict]) -> set[str]:
    """Return canonical non-empty URLs already retained in the candidate pool."""
    return {
        str(candidate.get("url", "")).strip()
        for candidate in candidates
        if str(candidate.get("url", "")).strip()
    }


def _candidate_from_item(item: dict, score: int, *, scout_date: str = TODAY_ISO) -> dict:
    """Retain a plausible lead while making its uncertainty explicit."""
    candidate = dict(item)
    candidate.update({
        "category": candidate.get("category") or "hackathon",
        "theme_fit": score,
        "scout_date": scout_date,
        "last_checked_at": candidate.get("last_checked_at") or scout_date,
        "verification_status": candidate.get("verification_status") or "unverified",
        "application_status": candidate.get("application_status") or "unknown",
        "award_type": candidate.get("award_type") or "unknown",
    })
    return candidate


# ── Source: Exa (via stableenrich.dev) ────────────────────────────────────────

EXA_QUERIES = [
    "blockchain hackathon 2026 prize",
    "web3 AI agent hackathon grant accelerator 2026",
    "crypto developer bounty program 2026",
]


def fetch_exa() -> list[dict]:
    """Neural web search via stableenrich.dev Exa API (x402 micropayments).
    ~$0.027 per query (search + summaries). Catches hackathons announced on
    news sites, blogs, and smaller platforms that our scrapers miss."""
    log.info("Fetching Exa search results via stableenrich.dev...")
    results = []
    seen_urls: set[str] = set()

    for query in EXA_QUERIES:
        body = json.dumps({
            "query": query,
            "numResults": 15,
            "startPublishedDate": f"{date.today().year}-01-01",
            "contents": {
                "summary": {
                    "query": "Extract: hackathon name, organizer, deadline date, prize pool, accepted chains/languages, submission URL"
                },
            },
        })
        try:
            from scripts.cost_monitor import BudgetExceeded, agentcash_fetch
            data = agentcash_fetch(
                "https://stableenrich.dev/api/exa/search",
                body=body, estimated_cost=0.03,
            )
        except BudgetExceeded as e:
            log.warning(f"Exa budget exceeded: {e}")
            break
        except Exception as e:
            log.warning(f"Exa fetch error: {e}")
            continue

        items = data.get("data", {}).get("results", [])
        cost = data.get("data", {}).get("costDollars", {}).get("total", 0)
        log.info(f"Exa query '{query[:40]}': {len(items)} results (${cost:.3f})")

        for item in items:
            url = item.get("url", "").strip()
            title = item.get("title", "").strip()
            if not url or not title or url in seen_urls:
                continue
            seen_urls.add(url)

            summary = item.get("summary", "") or ""
            pub_date = _normalize_date(item.get("publishedDate", "") or "")

            # Extract prize from summary (look for $X,XXX or $XK patterns)
            prize_usd = 0
            prize_match = re.search(r"\$(\d[\d,]*(?:\.\d+)?)\s*(?:K|k)", summary)
            if prize_match:
                prize_usd = int(float(prize_match.group(1).replace(",", "")) * 1000)
            else:
                prize_match = re.search(r"\$(\d[\d,]+)", summary)
                if prize_match:
                    val = int(prize_match.group(1).replace(",", ""))
                    if val >= 1000:  # ignore small dollar amounts
                        prize_usd = val

            # Extract deadline from summary
            deadline = None
            dl_patterns = [
                r"deadline[:\s]+(?:is\s+)?(\w+ \d{1,2},?\s*\d{4})",
                r"(?:runs?|running)\s+(?:from\s+)?\w+ \d{1,2}[^,]*?(?:to|through|until)\s+(\w+ \d{1,2},?\s*\d{4})",
                r"(\w+ \d{1,2},?\s*\d{4})\s*(?:deadline|submission)",
            ]
            for pat in dl_patterns:
                m = re.search(pat, summary, re.IGNORECASE)
                if m:
                    deadline = _normalize_date(m.group(1))
                    if deadline:
                        break

            results.append({
                "source":     "exa",
                "url":        url,
                "name":       title[:100],
                "description": summary[:500],
                "deadline":   deadline,
                "prize_usd":  prize_usd,
                "prize_note": f"${prize_usd:,}" if prize_usd else "",
            })

    log.info(f"Exa: {len(results)} entries total")
    return results


# ── Find-Similar (competitive intelligence) ──────────────────────────────────

FIND_SIMILAR_URL = "https://stableenrich.dev/api/exa/find-similar"


def _run_find_similar(
    existing_urls: set[str],
    existing_ids: set[str],
    name_slugs: set[str],
    new_opps: list[dict],
) -> None:
    """Query Exa find-similar for top-prize opportunities. Adds results as needs_review."""
    from scripts.cost_monitor import BudgetExceeded, agentcash_fetch

    # Get top 3 active opportunities by prize (>$50K, with URLs)
    all_opps = db.get_all()
    top = sorted(
        [o for o in all_opps if o.get("prize_usd", 0) >= 50_000
         and o.get("url") and o.get("status") in ("active", "needs_review")],
        key=lambda o: o.get("prize_usd", 0),
        reverse=True,
    )[:3]

    if not top:
        log.info("Find-similar: no high-prize entries to query")
        return

    log.info(f"Find-similar: querying {len(top)} top-prize entries")
    found = 0

    for opp in top:
        body = json.dumps({
            "url": opp["url"],
            "numResults": 5,
            "startPublishedDate": f"{date.today().year}-01-01",
            "contents": {
                "summary": {
                    "query": "Extract: hackathon name, deadline date, prize pool"
                },
            },
        })

        try:
            data = agentcash_fetch(FIND_SIMILAR_URL, body=body, estimated_cost=0.01)
        except BudgetExceeded as e:
            log.warning(f"Find-similar budget exceeded: {e}")
            break
        except Exception as e:
            log.warning(f"Find-similar failed for {opp['name']}: {e}")
            continue

        items = data.get("data", {}).get("results", [])
        for item in items:
            url = item.get("url", "").strip()
            title = item.get("title", "").strip()
            if not url or not title or url in existing_urls:
                continue

            slug = _name_slug(title)
            if slug and slug in name_slugs:
                continue

            existing_urls.add(url)
            if slug:
                name_slugs.add(slug)

            opp_id = re.sub(r"[^a-z0-9]+", "-", title.lower())[:40].strip("-")
            if opp_id in existing_ids:
                opp_id = f"{opp_id}-similar"
            existing_ids.add(opp_id)

            summary = item.get("summary", "") or ""
            new_opp = {
                "id": opp_id,
                "name": title[:100],
                "category": "hackathon",
                "status": "needs_review",
                "url": url,
                "description": summary[:500],
                "notes": f"Found via find-similar from {opp['name']} on {TODAY_ISO}",
                "source": "exa_similar",
            }
            new_opps.append(new_opp)
            try:
                db.upsert(new_opp)
                found += 1
                log.info(f"[SIMILAR] {title} (from {opp['name']})")
            except Exception as e:
                log.warning(f"Failed to add similar: {e}")

    log.info(f"Find-similar: added {found} new entries")


# ── Sources registry ──────────────────────────────────────────────────────────

SOURCES = {
    "ethglobal": fetch_ethglobal,
    "devpost":   fetch_devpost,
    "devfolio":  fetch_devfolio,
    "mlh":       fetch_mlh,
    "lablab":    fetch_lablab,
    "hacklist":  fetch_hacklist,
    # DoraHacks' anonymous API is WAF-protected. HackList is the active
    # cross-platform redundancy feed until DoraHacks publishes a stable API.
    # Gitcoin's former indexer is offline/historical-only and cannot prove
    # current rounds, so it is deliberately excluded from live monitoring.
    "solana":    fetch_solana,
    "twitter":   fetch_twitter_signals,
    "exa":       fetch_exa,
    # encode: JS SPA — cannot scrape without headless browser
}


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    dry_run = "--dry-run" in sys.argv
    source_filter: Optional[str] = None
    for i, arg in enumerate(sys.argv[1:], 1):
        if arg == "--source" and i < len(sys.argv) - 1:
            source_filter = sys.argv[i + 1]
        elif arg.startswith("--source="):
            source_filter = arg.split("=", 1)[1]

    # Load dedup state
    existing_urls = db.get_urls()
    existing_ids  = {o["id"] for o in db.get_all()}

    # Load candidates file
    CANDIDATES_FILE.parent.mkdir(exist_ok=True)
    if CANDIDATES_FILE.exists():
        with open(CANDIDATES_FILE) as f:
            candidates: list[dict] = json.load(f)
    else:
        candidates = []

    # TTL cleanup: remove expired + stale candidates before this run
    before_ttl = len(candidates)
    cutoff_date = date.today().isoformat()
    cutoff_scout = (
        datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        - __import__("datetime").timedelta(days=90)
    ).date().isoformat()
    candidates = [
        c for c in candidates
        if (not c.get("deadline") or c["deadline"] >= cutoff_date)
        and (
            not (c.get("last_checked_at") or c.get("scout_date"))
            or (c.get("last_checked_at") or c.get("scout_date")) >= cutoff_scout
        )
    ]
    if len(candidates) < before_ttl:
        log.info(f"TTL cleanup: removed {before_ttl - len(candidates)} stale candidates")

    # Build name slug dedup set
    name_slugs = _build_name_slugs(existing_ids, candidates)
    existing_urls.update(_candidate_urls(candidates))

    # Fetch all sources
    all_raw: list[dict] = []
    errors: list[str] = []
    source_counts: dict[str, int] = {}
    for src_name, fn in SOURCES.items():
        if source_filter and src_name != source_filter:
            continue
        try:
            failures_before = len(FETCH_FAILURES)
            results = fn()
            source_counts[src_name] = len(results)
            all_raw.extend(results)
            if len(FETCH_FAILURES) > failures_before:
                errors.append(f"{src_name}: {len(FETCH_FAILURES) - failures_before} request failure(s)")
        except Exception as e:
            msg = f"{src_name}: fetch failed: {e}"
            log.error(msg)
            errors.append(msg)
            source_counts[src_name] = 0

    # Update source health (skip if single-source filter run)
    if not source_filter:
        _update_source_health(source_counts)

    stats = {"new_review": 0, "candidate": 0, "skipped": 0, "already_seen": 0, "past": 0}
    new_opps: list[dict] = []
    new_candidates: list[dict] = []

    for item in all_raw:
        url = item.get("url", "").strip()
        if not url or url in existing_urls:
            stats["already_seen"] += 1
            continue

        existing_urls.add(url)

        # Name-based dedup (catches same event at different URLs)
        name = item.get("name", "")
        item_slugs = _item_name_slugs(item)
        matched_slug = next((slug for slug in item_slugs if slug in name_slugs), None)
        if matched_slug:
            log.debug(f"[DEDUP] '{name}' matches existing slug '{matched_slug}'")
            stats["already_seen"] += 1
            continue
        name_slugs.update(item_slugs)
        item.pop("_name_aliases", None)

        if not _is_future(item.get("deadline")):
            stats["past"] += 1
            continue

        s = score_opportunity(
            item.get("name", ""),
            item.get("description", ""),
            prize_usd=item.get("prize_usd", 0) or 0,
            deadline=item.get("deadline"),
        )
        # ETHGlobal events are always blockchain hackathons — floor at 4 (candidate)
        if item.get("source") == "ethglobal":
            s = max(s, 4)
        # Twitter signals are low-confidence — floor at 3 (candidate only, never auto-review)
        if item.get("source") == "twitter":
            s = min(s, 5)
        item["theme_fit"] = s

        if s >= 6:
            opp_id = re.sub(r"[^a-z0-9]+", "-", item["name"].lower())[:40].strip("-")
            if opp_id in existing_ids:
                opp_id = f"{opp_id}-{item['source']}"
            if opp_id in existing_ids:
                opp_id = f"{opp_id}-2"
            existing_ids.add(opp_id)

            new_opp = {
                "id":             opp_id,
                "name":           item["name"],
                "category":       "hackathon",
                "deadline":       item.get("deadline"),
                "start_date":     item.get("start_date"),
                "prize_usd":      item.get("prize_usd", 0),
                "prize_note":     item.get("prize_note", ""),
                "theme_fit":      s,
                "status":         "needs_review",
                "url":            url,
                "angle":          item.get("description", "")[:500],
                "notes":          f"Auto-discovered via {item['source']} on {TODAY_ISO}. Score: {s}/10.",
                "source":         item["source"],
                "calendar_synced": False,
                "verification_status": "unverified",
                "application_status": "unknown",
                "last_checked_at": TODAY_ISO,
                "award_type": "unknown",
                "format": item.get("format", ""),
                "location": item.get("location", ""),
            }
            new_opps.append(new_opp)
            stats["new_review"] += 1
            log.info(f"[REVIEW] {item['name']} (score={s}) from {item['source']}")

        else:
            # A trusted source and a future/unknown deadline are enough to keep
            # a lead on the radar. The score controls ranking, never inclusion.
            new_candidates.append(_candidate_from_item(item, s))
            stats["candidate"] += 1

    summary = (
        f"{stats['new_review']} new for review, "
        f"{stats['candidate']} candidates, "
        f"{stats['already_seen']} already seen, "
        f"{stats['past']} past deadline, "
        f"{stats['skipped']} below threshold"
    )
    log.info(f"Scout complete: {summary}")

    if errors:
        notify("Scout — source errors", "\n".join(errors), level="warning")

    if dry_run:
        log.info("[dry-run] No files written.")
        return

    if not source_filter:
        _write_run_manifest(source_counts, errors, stats)

    # Write new opportunities to DB
    for opp in new_opps:
        try:
            db.upsert(opp)
        except ValueError as e:
            log.warning(f"Skipped {opp.get('id', '?')}: {e}")

    # Append to candidates file (write back even if only TTL-cleaned)
    with open(CANDIDATES_FILE, "w") as f:
        json.dump(candidates + new_candidates, f, indent=2)

    # Find-similar: discover related opportunities from top-prize entries
    if not source_filter and not dry_run:
        _run_find_similar(existing_urls, existing_ids, name_slugs, new_opps)

    # Versioned daily backup
    try:
        db.backup()
    except Exception as e:
        log.warning(f"Backup failed: {e}")

    print(f"\nSummary: {summary}")
    if stats["new_review"] > 0:
        notify(
            "Scout found new opportunities",
            f"{stats['new_review']} new items need review.\nRun: python roster.py review",
            level="info",
        )
        print("Run: python roster.py review — to triage")
    elif not errors:
        notify("Scout complete — nothing new", summary, level="info")


if __name__ == "__main__":
    main()
