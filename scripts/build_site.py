"""Site Build: render the published docs into _site/ and check every internal link.

Usage: uv run python scripts/build_site.py [--self-test]
"""

from __future__ import annotations

import argparse
import html
import json
import posixpath
import re
import shutil
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

SITE_URL = "https://basiliskin.github.io/agentic-data-ops/"
GITHUB_BLOB = "https://github.com/Basiliskin/agentic-data-ops/blob/main/"
GITHUB_RAW = "https://raw.githubusercontent.com/Basiliskin/agentic-data-ops/main/"
GOATCOUNTER_CODE = "adops"

ROOT = Path(__file__).resolve().parents[1]
SITE_SRC = ROOT / "site"
OUT = ROOT / "_site"
STYLE_ORDER = ["base.css", "theme.css", "docs.css", "landing.css", "replay.css", "compare.css"]
NOT_COPIED = {"templates", "styles", "replay", "index.html", "llms-summary.md"}
LANDING = "index.html"
REPLAY_SOURCE = SITE_SRC / "replay" / "drift-demo.json"
OVERVIEW_IMAGE = "assets/agentic-dataops-platform-overview.png"

PUBLISHED_FOLDERS = ["docs/playbooks", "docs/adr"]
PUBLISHED_FILES = ["GLOSSARY.md"]
OUTPUT_OVERRIDES = {"GLOSSARY.md": "docs/glossary.html"}
DOCS_INDEX = "docs/index.html"
WHY_HEADING = "Why it's built this way"


@dataclass(frozen=True)
class Page:
    source: str
    output: str
    title: str
    text: str


def published_sources() -> list[str]:
    sources = list(PUBLISHED_FILES)
    for folder in PUBLISHED_FOLDERS:
        sources += sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / folder).glob("*.md"))
    return sources


def output_for(source: str) -> str:
    return OUTPUT_OVERRIDES.get(source, source.removesuffix(".md") + ".html")


def github_slug(text: str) -> str:
    kept = "".join(c for c in text.lower() if c.isalnum() or c in " -_")
    return kept.replace(" ", "-")


def page_url(output: str) -> str:
    return SITE_URL + output.removesuffix("index.html")


def relative(from_output: str, to_output: str) -> str:
    return posixpath.relpath(to_output, posixpath.dirname(from_output) or ".")


def _plain_text(inline: Token) -> str:
    return "".join(
        child.content for child in inline.children or [] if child.type in {"text", "code_inline"}
    )


def _is_external(target: str) -> bool:
    parts = urlsplit(target)
    return bool(parts.scheme or parts.netloc) or target.startswith("#") or not target


class Renderer:
    def __init__(self, outputs: dict[str, str]) -> None:
        self.outputs = outputs
        self.md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])

    def rewrite(self, source: str, output: str, target: str, image: bool = False) -> str:
        if _is_external(target):
            return target
        path, _, fragment = target.partition("#")
        repo_path = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
        if repo_path.startswith("../"):
            return target
        anchor = f"#{fragment}" if fragment else ""
        if repo_path in self.outputs:
            return relative(output, self.outputs[repo_path]) + anchor
        base = GITHUB_RAW if image else GITHUB_BLOB
        return base + repo_path + anchor

    def render(self, source: str, output: str, markdown: str) -> tuple[str, str]:
        tokens = self.md.parse(markdown)
        title = ""
        seen: dict[str, int] = {}
        for index, token in enumerate(tokens):
            if token.type == "heading_open":
                text = _plain_text(tokens[index + 1])
                title = title or (text if token.tag == "h1" else "")
                slug = github_slug(text)
                count = seen.get(slug, 0)
                seen[slug] = count + 1
                token.attrSet("id", f"{slug}-{count}" if count else slug)
            for child in token.children or []:
                if child.type == "link_open":
                    child.attrSet("href", self.rewrite(source, output, str(child.attrGet("href"))))
                elif child.type == "image":
                    src = str(child.attrGet("src"))
                    child.attrSet("src", self.rewrite(source, output, src, image=True))
        body = self.md.renderer.render(tokens, self.md.options, {})
        return title or posixpath.basename(source), body


class LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if value is None:
                continue
            if name in {"id", "name"}:
                self.ids.add(value)
            elif name in {"href", "src"}:
                self.links.append(value)


def check_links(out: Path) -> list[str]:
    parsed: dict[str, LinkCollector] = {}
    for page in sorted(out.rglob("*.html")):
        collector = LinkCollector()
        collector.feed(page.read_text(encoding="utf-8"))
        parsed[page.relative_to(out).as_posix()] = collector

    misses = []
    for page, collector in parsed.items():
        for link in collector.links:
            parts = urlsplit(link)
            if parts.scheme or parts.netloc:
                continue
            target = page
            if parts.path:
                target = posixpath.normpath(posixpath.join(posixpath.dirname(page), parts.path))
                if parts.path.endswith("/"):
                    target = posixpath.join(target, "index.html")
            if target.startswith("../") or not (out / target).is_file():
                misses.append(f"{page}: {link} (no file {target})")
            elif parts.fragment and parts.fragment not in parsed[target].ids:
                misses.append(f"{page}: {link} (no #{parts.fragment} in {target})")
    return misses


class SiteBuilder:
    def __init__(self) -> None:
        self.sources = published_sources()
        self.outputs = {source: output_for(source) for source in self.sources}
        self.outputs["docs/index.md"] = DOCS_INDEX
        self.renderer = Renderer(self.outputs)
        self.template = Template((SITE_SRC / "templates" / "doc.html").read_text(encoding="utf-8"))
        self.has_landing = (SITE_SRC / "index.html").is_file()

    def nav(self, output: str) -> str:
        items = [("Docs", DOCS_INDEX, ""), (WHY_HEADING, DOCS_INDEX, github_slug(WHY_HEADING))]
        if self.has_landing:
            items.insert(0, ("Home", "index.html", ""))
            items.append(("Compare", "index.html", "compare"))
        return " ".join(
            f'<a href="{relative(output, target)}{"#" + anchor if anchor else ""}">'
            f"{html.escape(label)}</a>"
            for label, target, anchor in items
        )

    def wrap(self, output: str, title: str, body: str, description: str) -> str:
        root = relative(output, "index.html").removesuffix("index.html")
        home = "index.html" if self.has_landing else DOCS_INDEX
        return self.template.substitute(
            title=html.escape(title),
            description=html.escape(description, quote=True),
            canonical=page_url(output),
            root=root,
            home=relative(output, home),
            nav=self.nav(output),
            goatcounter=goatcounter_tag(),
            content=body,
        )

    def write_page(self, source: str, markdown: str) -> Page:
        output = self.outputs[source]
        title, body = self.renderer.render(source, output, markdown)
        description = f"adops documentation: {title}"
        target = OUT / output
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.wrap(output, title, body, description), encoding="utf-8")
        return Page(source, output, title, markdown)

    def write_landing(self) -> None:
        page = (SITE_SRC / LANDING).read_text(encoding="utf-8")
        fills = {
            "site_url": SITE_URL,
            "nav": self.nav(LANDING),
            "json_ld": json_ld(),
            "goatcounter": goatcounter_tag(),
            "replay": replay_transcript(json.loads(REPLAY_SOURCE.read_text(encoding="utf-8"))),
        }
        for name, value in fills.items():
            page = page.replace("{{" + name + "}}", value)
        leftover = re.search(r"\{\{\w+\}\}", page)
        if leftover:
            raise SystemExit(f"site/{LANDING}: unfilled placeholder {leftover.group()}")
        image = OUT / OVERVIEW_IMAGE
        image.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / OVERVIEW_IMAGE, image)
        (OUT / LANDING).write_text(page, encoding="utf-8")

    def docs_index_markdown(self, pages: list[Page]) -> str:
        def entries(folder: str) -> list[str]:
            return [
                f"- [{p.title}]({posixpath.relpath(p.source, 'docs')})"
                for p in pages
                if p.source.startswith(folder + "/")
            ]

        glossary = next(p for p in pages if p.source == "GLOSSARY.md")
        lines = ["# adops docs", "", "## Playbooks", "", *entries("docs/playbooks"), ""]
        lines += ["## Glossary", "", f"- [{glossary.title}](../GLOSSARY.md)", ""]
        lines += [f"## {WHY_HEADING}", "", "Architecture decision records.", ""]
        lines += entries("docs/adr")
        return "\n".join(lines) + "\n"

    def build(self) -> list[Page]:
        if OUT.exists():
            shutil.rmtree(OUT)
        OUT.mkdir()
        copy_static()
        write_styles()
        pages = [
            self.write_page(source, (ROOT / source).read_text(encoding="utf-8"))
            for source in self.sources
        ]
        self.write_page("docs/index.md", self.docs_index_markdown(pages))
        if self.has_landing:
            self.write_landing()
        write_text_files(pages)
        return pages


def package_version() -> str:
    init = (ROOT / "src" / "adops" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"', init, re.MULTILINE)
    if not match:
        raise SystemExit("src/adops/__init__.py: no __version__")
    return match.group(1)


def json_ld() -> str:
    data = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": "adops",
        "description": (
            "Open-source, self-hosted ELT tool: sync from Postgres, MySQL/MariaDB, "
            "SQL Server or MongoDB, dbt transforms, data quality checks, Dagster schedules "
            "and reverse ETL in one install."
        ),
        "applicationCategory": "DeveloperApplication",
        "operatingSystem": "macOS, Linux",
        "softwareVersion": package_version(),
        "license": "https://spdx.org/licenses/Apache-2.0.html",
        "url": SITE_URL,
        "downloadUrl": "https://pypi.org/project/adops/",
        "sameAs": [
            "https://github.com/Basiliskin/agentic-data-ops",
            "https://pypi.org/project/adops/",
        ],
        "offers": {"@type": "Offer", "price": 0, "priceCurrency": "USD"},
    }
    body = json.dumps(data, indent=1, ensure_ascii=False).replace("</", "<\\/")
    return f'<script type="application/ld+json">\n{body}\n</script>'


def line_class(text: str) -> str:
    if text.startswith("$ "):
        return "cmd"
    if " failed" in text or "Breaking Change" in text:
        return "fail"
    if " passed" in text or text.endswith(": pass"):
        return "ok"
    return "out"


def replay_transcript(events: list[list[float | str]]) -> str:
    lines = []
    for seconds, text in events:
        assert isinstance(text, str)
        lines.append(
            f'<span class="line {line_class(text)}" data-t="{float(seconds):g}">'
            f"{html.escape(text, quote=False)}</span>"
        )
    return "\n".join(lines)


def goatcounter_tag() -> str:
    return (
        f'<script data-goatcounter="https://{GOATCOUNTER_CODE}.goatcounter.com/count" '
        'async src="https://gc.zgo.at/count.js"></script>'
    )


def copy_static() -> None:
    for item in sorted(SITE_SRC.iterdir()):
        if item.name in NOT_COPIED:
            continue
        if item.is_dir():
            shutil.copytree(item, OUT / item.name)
        else:
            shutil.copy2(item, OUT / item.name)


def write_styles() -> None:
    parts = [(SITE_SRC / "styles" / name).read_text(encoding="utf-8") for name in STYLE_ORDER]
    css = "\n".join(parts)
    if "@import" in css:
        raise SystemExit("site/styles must not use @import")
    (OUT / "styles.css").write_text(css, encoding="utf-8")


def write_text_files(pages: list[Page]) -> None:
    summary = (SITE_SRC / "llms-summary.md").read_text(encoding="utf-8").rstrip() + "\n"

    def links(folder: str) -> list[str]:
        return [
            f"- [{p.title}]({page_url(p.output)})" for p in pages if p.source.startswith(folder)
        ]

    llms = [summary, "## Start here", "", f"- [adops home page]({SITE_URL})", ""]
    llms += ["## Playbooks", "", *links("docs/playbooks/"), ""]
    llms += ["## Reference", "", *links("GLOSSARY.md"), ""]
    llms += [f"## {WHY_HEADING}", "", *links("docs/adr/"), ""]
    (OUT / "llms.txt").write_text("\n".join(llms), encoding="utf-8")

    full = [summary]
    for page in pages:
        full += ["", "---", "", f"Source: {page_url(page.output)}", "", page.text.rstrip()]
    (OUT / "llms-full.txt").write_text("\n".join(full) + "\n", encoding="utf-8")

    urls = sorted(page_url(p.relative_to(OUT).as_posix()) for p in OUT.rglob("*.html"))
    sitemap = ['<?xml version="1.0" encoding="UTF-8"?>']
    sitemap.append('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">')
    sitemap += [f"  <url><loc>{html.escape(url)}</loc></url>" for url in urls]
    sitemap.append("</urlset>")
    (OUT / "sitemap.xml").write_text("\n".join(sitemap) + "\n", encoding="utf-8")

    robots = f"User-agent: *\nAllow: /\n\nSitemap: {SITE_URL}sitemap.xml\n"
    (OUT / "robots.txt").write_text(robots, encoding="utf-8")


def check_published_set(builder: SiteBuilder) -> list[str]:
    allowed = set(builder.outputs.values())
    allowed |= {p.relative_to(SITE_SRC).as_posix() for p in SITE_SRC.rglob("*.html")}
    built = {p.relative_to(OUT).as_posix() for p in OUT.rglob("*.html")}
    return [f"{path}: not in the published set" for path in sorted(built - allowed)]


def self_test() -> list[str]:
    outputs = {
        "docs/playbooks/promotion.md": "docs/playbooks/promotion.html",
        "docs/playbooks/upgrade-a-server.md": "docs/playbooks/upgrade-a-server.html",
    }
    markdown = (
        "# Step 4 — Switch the Server\n\n"
        "[init](../../src/adops/__init__.py) [roadmap](../roadmaps/x.md) "
        "[up](upgrade-a-server.md#rebuild-the-server-at-the-merged-commit) "
        "[web](https://example.com/a.md) [here](#step-4--switch-the-server)\n"
    )
    _, body = Renderer(outputs).render(
        "docs/playbooks/promotion.md", "docs/playbooks/promotion.html", markdown
    )
    expected = [
        'id="step-4--switch-the-server"',
        f'href="{GITHUB_BLOB}src/adops/__init__.py"',
        f'href="{GITHUB_BLOB}docs/roadmaps/x.md"',
        'href="upgrade-a-server.html#rebuild-the-server-at-the-merged-commit"',
        'href="https://example.com/a.md"',
        'href="#step-4--switch-the-server"',
    ]
    return [f"self-test: expected {item}" for item in expected if item not in body]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--self-test", action="store_true", help="run only the self-test")
    args = parser.parse_args(argv)

    failures = self_test()
    if args.self_test or failures:
        print("\n".join(failures) or "self-test: ok")
        return 1 if failures else 0

    builder = SiteBuilder()
    pages = builder.build()
    failures = check_published_set(builder) + check_links(OUT)
    for failure in failures:
        print(failure)
    if failures:
        print(f"Site Build: {len(failures)} problem(s) in {OUT}", file=sys.stderr)
        return 1
    print(f"Site Build: {len(pages) + 1} Docs Pages in {OUT}, self-test ok, 0 broken links")
    return 0


if __name__ == "__main__":
    sys.exit(main())
