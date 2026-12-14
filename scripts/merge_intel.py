#!/usr/bin/env python3
"""
CSSLTD CYBER BRIEFING — intel merger.

Reads the council fragments (data/intel/*.md), drops anything already published
in the feed or seen on a previous run (so every issue carries UNIQUE findings),
verifies each URL actually resolves, and writes:

    data/intel.json     clean, validated findings grouped by beat
    data/seen_intel.json hash ledger for cross-run uniqueness
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
INTEL_DIR = DATA / "intel"

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

BEAT_OF = {
    "athena": "ransomware",
    "vulcan": "exploits",
    "iris": "darkweb",
    "prometheus": "actors",
    "orion": "defense",
}


def norm(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", t.lower())).strip()


def hsh(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "ignore")).hexdigest()[:16]


# A WAF (Cloudflare, Akamai, Imperva) answers a bot with a 403 challenge page
# instead of the article. The host is alive and serves the page to real
# browsers, so counting that as a dead URL silently drops good findings.
# These markers identify an interstitial rather than a genuine 404/410.
BOT_WALL_MARKERS = (
    "just a moment",
    "cf-mitigated",
    "challenge-platform",
    "attention required",
    "enable javascript and cookies",
    "checking your browser",
    "checking your browser before accessing",
    "request unsuccessful. incapsula",
    "access denied | akamai",
    "access to this page has been denied",
    # SEC.gov blocks any UA without a declared company name/contact and
    # answers 403 "Your Request Originates from an Undeclared Automated
    # Tool". The filing is real — it only needs a declared UA.
    "undeclared automated tool",
)


def wayback_ok(url: str) -> bool:
    """Ask the Wayback Machine whether the URL ever existed.

    Used as the tie-breaker for bot-walled hosts: Cloudflare answers a 403
    challenge for a real article AND for a path that never existed, so the
    status code alone cannot tell them apart. A snapshot means the page is
    real; no snapshot means the URL is genuinely dead.
    """
    api = "https://archive.org/wayback/available?url=" + urllib.parse.quote(url, safe="")
    try:
        req = urllib.request.Request(api, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=25, context=CTX) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return False
    return bool(data.get("archived_snapshots", {}).get("closest"))


def site_api_ok(url: str) -> bool:
    """Ask the site's own API/feed whether the article exists.

    A bot-walled host answers 403 for a real article AND for a path that
    never existed, and a freshly published article often has no Wayback
    snapshot yet (the archive lags by days). The site's own WordPress REST
    API and RSS feed are not behind the wall, so they can confirm the
    article: a slug that resolves to a post, or the exact URL appearing in
    the feed, means the page is real.
    """
    p = urllib.parse.urlsplit(url)
    host, path = p.netloc, p.path
    if not host or not path:
        return False

    slug = path.rstrip("/").split("/")[-1]
    if slug:
        api = f"https://{host}/wp-json/wp/v2/posts?slug={urllib.parse.quote(slug)}&per_page=1"
        try:
            req = urllib.request.Request(api, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15, context=CTX) as r:
                data = json.loads(r.read().decode("utf-8", "ignore"))
            if isinstance(data, list) and data:
                link = (data[0] or {}).get("link", "") if isinstance(data[0], dict) else ""
                if not link or urllib.parse.urlsplit(link).path.rstrip("/") == path.rstrip("/"):
                    return True
        except Exception:
            pass

    try:
        req = urllib.request.Request(f"https://{host}/feed/", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
            body = r.read(800000).decode("utf-8", "ignore").lower()
        needle = (host + path.rstrip("/") + "/").lower()
        if needle and needle in body:
            return True
    except Exception:
        pass
    return False


def url_ok(url: str) -> bool:
    """True when a real reader would reach the page.

    2xx/3xx resolves. A 403 whose body is a bot-wall interstitial means the
    host is up but urllib is not a browser, so the URL is re-checked against
    the Wayback Machine and the site's own API/feed before being accepted —
    Cloudflare serves the same challenge for dead paths. A timeout or a
    dropped connection is not proof of death either: slow hosts (Sophos)
    time out while serving the page fine, so those fall through to the same
    tie-breakers. Genuine 404/410 and unresolvable hosts fail.
    """
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
            return 200 <= r.status < 400
    except urllib.error.HTTPError as e:
        if 200 <= e.code < 400:
            return True
        if e.code in (403, 401, 429):
            try:
                body = e.read().decode("utf-8", "ignore").lower()
            except Exception:
                body = ""
            if any(m in body for m in BOT_WALL_MARKERS):
                return wayback_ok(url) or site_api_ok(url)
            if e.code == 429:
                # Throttled, not gone.
                return wayback_ok(url) or site_api_ok(url)
        return False
    except Exception:
        # Timeout / reset / TLS wobble: the host may be slow, not dead.
        return wayback_ok(url) or site_api_ok(url)


def main() -> int:
    feed = json.loads((DATA / "feed.json").read_text())
    feed_titles = set()
    feed_urls = set()
    for bucket in feed.get("buckets", {}).values():
        for it in bucket:
            feed_titles.add(norm(it.get("title", ""))[:70])
            feed_urls.add(it.get("url", "").split("?")[0].rstrip("/"))

    seen_path = DATA / "seen_intel.json"
    seen = json.loads(seen_path.read_text()) if seen_path.exists() else {}

    out: list[dict] = []
    dropped = {"duplicate": 0, "url_dead": 0, "bad_format": 0}
    for f in sorted(INTEL_DIR.glob("*.md")):
        if f.name.lower() == "readme.md":
            continue
        agent = f.stem
        for ln in f.read_text().splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            if "|" not in ln:
                continue  # the agent's verdict line, not a finding
            parts = [p.strip() for p in ln.split("|")]
            if len(parts) < 6:
                dropped["bad_format"] += 1
                continue
            ticker, title, source, url, date, comment = parts[:6]
            if not url.startswith("http"):
                dropped["bad_format"] += 1
                continue
            key = hsh(norm(title) + "|" + url.split("?")[0])
            if key in seen:
                dropped["duplicate"] += 1
                continue
            # not already published in the feed under a similar title
            nt = norm(title)
            if any(nt[:55] and nt[:55] in ft for ft in feed_titles):
                dropped["duplicate"] += 1
                continue
            if url.split("?")[0].rstrip("/") in feed_urls:
                dropped["duplicate"] += 1
                continue
            if not url_ok(url):
                dropped["url_dead"] += 1
                continue
            seen[key] = {"first_seen": dt.datetime.now(dt.timezone.utc).isoformat(), "title": title[:160]}
            out.append(
                {
                    "agent": agent,
                    "beat": BEAT_OF.get(agent, "redteam"),
                    "ticker": ticker,
                    "title": title,
                    "source": source,
                    "url": url,
                    "date": date,
                    "comment": comment,
                    "hash": key,
                }
            )

    seen_path.write_text(json.dumps(seen, indent=1, ensure_ascii=False))
    payload = {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(),
        "findings": out,
        "dropped": dropped,
    }
    (DATA / "intel.json").write_text(json.dumps(payload, indent=1, ensure_ascii=False))
    print(json.dumps({"kept": len(out), "dropped": dropped}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
