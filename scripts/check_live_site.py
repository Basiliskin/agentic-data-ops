"""Live Site check: every sitemap page and every on-site asset they reference must return 200.

Usage: uv run python scripts/check_live_site.py <site-url> [--expect-dir _site]

Redirects count as failures, so an asset that only resolves through a redirect is reported.
With --expect-dir, the sitemap must list at least as many pages as the built folder holds.
"""

from __future__ import annotations

import argparse
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag, urljoin

SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
FIXED_FILES = ("sitemap.xml", "robots.txt", "llms.txt", "llms-full.txt")
TIMEOUT_SECONDS = 20


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


class _LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name in ("href", "src") and value:
                self.links.append(value)


def fetch(url: str) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": "adops-live-site-check"})
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, b""
    except urllib.error.URLError as error:
        print(f"ERR  {url}  {error.reason}")
        return 0, b""


def sitemap_pages(xml: bytes, base: str) -> list[str]:
    """Sitemap URLs moved onto base, so a local copy of the Site can be checked too."""
    locs = [loc.text.strip() for loc in ET.fromstring(xml).iter(f"{SITEMAP_NS}loc") if loc.text]
    if not locs:
        return []
    root = min(locs, key=len)
    return [base + loc.removeprefix(root) if loc.startswith(root) else loc for loc in locs]


def site_links(page_url: str, html: str, base: str) -> tuple[set[str], set[str]]:
    """Return (on-site URLs, same-host URLs that escape the site root)."""
    collector = _LinkCollector()
    collector.feed(html)
    host = base.split("/", 3)[:3]
    inside: set[str] = set()
    escaped: set[str] = set()
    for link in collector.links:
        url = urldefrag(urljoin(page_url, link)).url
        if url.startswith(base):
            inside.add(url)
        elif url.split("/", 3)[:3] == host:
            escaped.add(url)
    return inside, escaped


def built_page_count(site_dir: Path) -> int:
    return sum(1 for _ in site_dir.rglob("*.html"))


def check(base: str, expect_dir: Path | None) -> list[str]:
    base = base if base.endswith("/") else base + "/"
    status, body = fetch(base + "sitemap.xml")
    if status != 200:
        return [f"sitemap.xml returned {status}"]
    pages = sitemap_pages(body, base)
    problems: list[str] = []
    if not pages:
        problems.append("sitemap.xml lists no pages")
    if expect_dir is not None and len(pages) < built_page_count(expect_dir):
        problems.append(
            f"sitemap.xml lists {len(pages)} pages but {expect_dir} holds "
            f"{built_page_count(expect_dir)}"
        )

    results: dict[str, int] = {}
    assets: set[str] = {base + name for name in FIXED_FILES}
    for page in pages:
        status, body = fetch(page)
        results[page] = status
        if status == 200:
            inside, escaped = site_links(page, body.decode("utf-8", "replace"), base)
            assets |= inside
            problems += [f"{page} links outside the site root: {url}" for url in sorted(escaped)]

    for url in sorted(assets - results.keys()):
        results[url] = fetch(url)[0]

    for url, status in results.items():
        print(f"{status}  {url}")
        if status != 200:
            problems.append(f"{url} returned {status}")
    print(f"checked {len(pages)} sitemap pages and {len(results) - len(pages)} other files")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("site_url")
    parser.add_argument("--expect-dir", type=Path, help="built Site folder to compare page count")
    args = parser.parse_args(argv)
    problems = check(args.site_url, args.expect_dir)
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
